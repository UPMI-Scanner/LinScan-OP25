#!/usr/bin/env python3
"""LinScan-OP25: Virtual Scanner & Activity Logger for Boatbod OP25."""

from __future__ import annotations

import argparse
import atexit
import csv
import datetime
import http.client
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

APP_DIR = Path(__file__).resolve().parent
REC_DIR = APP_DIR / "recordings"
CLIPS_DIR = REC_DIR / "clips"

from linscan_op25_audio import CallClipRecorder, ClipUI

DEFAULT_CFG = "config.json"
TSV_FILE = APP_DIR / "talkgroups.tsv"
RID_FILE = APP_DIR / "rids.tsv"
WHITE_FILE = APP_DIR / "white.tsv"
BLACK_FILE = APP_DIR / "black.tsv"
FAV_FILE = APP_DIR / "favorites.tsv"
NIGHT_FILE = FAV_FILE  # alias
ISO_SINK = "op25_isolated"
STATE_FILE = APP_DIR / "ui_state.json"
MAX_SUM_ROWS = 500
MAX_HIST_ROWS = 1000
MAX_UID_ROWS = 1500
OP25_URL = "http://127.0.0.1:8080"
CALL_GAP_SEC = 5.0
VOICE_ACTIVE_HOLD_SEC = 3.2
TSBK_STALL_TIMEOUT_SEC = 60.0

# Curated LCD color themes: (name, bg_hex, fg_hex, border_hex)
# First 12 preserve original indices for existing ui_state.json compatibility.
LCD_THEMES: list[tuple[str, str, str, str]] = [
    ("Classic Green", "#39FF14", "#000000", "#2a2a2a"),
    ("Classic Amber", "#FFA500", "#000000", "#2a2a2a"),
    ("Classic Cyan", "#00FFFF", "#000000", "#2a2a2a"),
    ("Gold", "#FFD700", "#000000", "#2a2a2a"),
    ("Sky Blue", "#87CEFA", "#000000", "#2a2a2a"),
    ("Coral Red", "#FF7F7F", "#000000", "#2a2a2a"),
    ("Mint Green", "#98FB98", "#000000", "#2a2a2a"),
    ("Lavender", "#DDA0DD", "#000000", "#2a2a2a"),
    ("Lime", "#D4E157", "#000000", "#2a2a2a"),
    ("Soft Pink", "#FFB6C1", "#000000", "#2a2a2a"),
    ("Paper White", "#F5F5F5", "#000000", "#2a2a2a"),
    ("Cool Silver", "#C0C0C0", "#000000", "#2a2a2a"),
    # Additional backlit classic scanner LCDs
    ("Uniden Blue", "#33A1FF", "#000000", "#1B4F72"),
    ("Retro Sage LCD", "#9BBC0F", "#0F380F", "#306230"),
    ("Indiglo Seafoam", "#B2F5EA", "#062825", "#1D4044"),
    ("Electric Turquoise", "#40E0D0", "#000000", "#134E4A"),
    ("Sunset Peach", "#FFAB76", "#1F0F00", "#5C2D0C"),
    ("Ice Blue", "#D6F1FF", "#001F3F", "#1E3A5F"),
    ("Magenta Glow", "#FF6EC7", "#1A0014", "#5E1747"),
    ("Backlit Yellow", "#FFF176", "#1A1A00", "#575300"),
    # Night / dark-mode high-contrast scanner LCDs
    ("Night Vision Green", "#071A0A", "#39FF14", "#164A1E"),
    ("Night Amber CRT", "#1A0F00", "#FFB000", "#5C3800"),
    ("Night Red Cockpit", "#1A0505", "#FF453A", "#5C1414"),
    ("Midnight Cyan", "#04151F", "#00E5FF", "#0D4A66"),
    ("Police Cruiser Blue", "#06142E", "#64B5F6", "#1A3B6E"),
    ("Stealth OLED White", "#0B0B0D", "#F0F4F8", "#333842"),
    ("Ultraviolet Night", "#140A24", "#D580FF", "#472178"),
    ("Tactical Olive", "#151D10", "#B8E986", "#3A4F2B"),
]

VOICE_RE = re.compile(r"(\d{1,2}:\d{2}:\d{2})\.\d+.*tg\((\d+)\)")
FREQ_RE = re.compile(r"freq\(([0-9.]+)\)")
UID_RE = re.compile(r"(?:src|uid|rid|srcaddr)[=:\(\s]+([0-9]+)")
TSBK_RE = re.compile(r"\btsbks\s+(\d+)", re.I)
TIME12_RE = re.compile(r"^(\d{1,2}):(\d{2}):(\d{2})\s*(AM|PM)$", re.I)
FREQ_VAL_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*mhz$", re.I)
CLIP_DUR_RE = re.compile(r"^▶\s*(\d+):(\d{2})$")

DNR_RE = re.compile(
    r"(\bdnr\b|conservation|forest|nat resources|fisheries|wildlife|park|\busfs\b|\bnps\b|warden)",
    re.I,
)
PD_RE = re.compile(
    r"(police|sheriff|\bpd\b|\blaw\b|narcotic|bomb|c\.i\.d|\bcid\b|fugitive|\bpost\b|\bmsp\b|"
    r"motor carrier|\besu\b|crime|sabre|\blein\b|homeland|postal|indian|\bmdoc\b|absconder|"
    r"correction|prison|jail)",
    re.I,
)
FIRE_RE = re.compile(
    r"(fire|\bems\b|ambulance|\bamb\b|rescue|\bmed\b|health|hosp|1st resp|\bsar\b|page|paging|"
    r"\bhazmat\b|\bemd\b|emergency|all call)",
    re.I,
)


def atomic_write(path: Path, text: str) -> None:
    """Write text atomically (flush + fsync + replace) to prevent corruption or partial OP25 reads."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    try:
        with open(tmp, "w", encoding="utf-8") as fp:
            fp.write(text)
            fp.flush()
            os.fsync(fp.fileno())
        tmp.replace(path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _safe_int(val: object, default: int = 0) -> int:
    try:
        return int(val)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _ensure_runtime_dirs() -> None:
    for d in (REC_DIR, CLIPS_DIR):
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    try:
        legacy_night = APP_DIR / "night_mode.tsv"
        if not FAV_FILE.exists() and legacy_night.exists():
            legacy_night.replace(FAV_FILE)
    except OSError:
        pass


def _resolve_app_file(raw: str | None, fallback: Path) -> Path:
    if not raw or not str(raw).strip():
        return fallback
    p = Path(str(raw).strip())
    return p if p.is_absolute() else (APP_DIR / p)


def load_op25_config(cfg: str) -> dict:
    """Read relevant paths, control channels, system metadata, and terminal URL from OP25 JSON config."""
    info = {
        "url": OP25_URL,
        "tsv_file": TSV_FILE,
        "rid_file": RID_FILE,
        "white_file": WHITE_FILE,
        "black_file": BLACK_FILE,
        "cc_mhz": [],
        "cc_hz": set(),
        "nac": "---",
        "wacn": "---",
        "sysid": "---",
        "sysname": "P25 Trunked System",
        "sdr_args": "",
    }
    cfg_path = _resolve_app_file(cfg, APP_DIR / DEFAULT_CFG)
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        return info

    tt = str(data.get("terminal", {}).get("terminal_type", ""))
    if tt.startswith("http:"):
        info["url"] = "http://" + tt.split("http:", 1)[1].strip()

    devices = data.get("devices") or []
    dev0 = devices[0] if devices and isinstance(devices[0], dict) else {}
    info["sdr_args"] = str(dev0.get("args", "")).strip()

    chans = data.get("channels") or []
    ch0 = chans[0] if chans and isinstance(chans[0], dict) else {}
    tchans = data.get("trunking", {}).get("chans") or []
    tc0 = tchans[0] if tchans and isinstance(tchans[0], dict) else {}

    raw_sys = str(tc0.get("sysname") or ch0.get("trunking_sysname") or "").strip()
    if raw_sys:
        info["sysname"] = raw_sys

    info["tsv_file"] = _resolve_app_file(tc0.get("tgid_tags_file"), TSV_FILE)
    info["rid_file"] = _resolve_app_file(tc0.get("rid_tags_file"), RID_FILE)
    info["white_file"] = _resolve_app_file(ch0.get("whitelist") or tc0.get("whitelist"), WHITE_FILE)
    info["black_file"] = _resolve_app_file(ch0.get("blacklist") or tc0.get("blacklist"), BLACK_FILE)

    cc_raw = str(tc0.get("control_channel_list", "")).strip()
    if cc_raw:
        mhz_list: list[str] = []
        hz_set: set[int] = set()
        for part in cc_raw.split(","):
            tok = part.strip()
            try:
                val = float(tok)
                if val > 1e6:
                    hz = int(round(val))
                    mhz_list.append(f"{hz / 1e6:.4f}")
                else:
                    hz = int(round(val * 1e6))
                    mhz_list.append(f"{val:.4f}")
                hz_set.add(hz)
            except ValueError:
                pass
        if mhz_list:
            info["cc_mhz"] = mhz_list
            info["cc_hz"] = hz_set

    for key, src_keys in (("nac", ("nac", "#nac")), ("wacn", ("wacn", "#wacn")), ("sysid", ("sysid", "#sysid"))):
        for sk in src_keys:
            if tc0.get(sk):
                sval = str(tc0[sk]).strip()
                info[key] = sval.upper().replace("0X", "0x")
                break

    return info


def load_op25_url(cfg: str) -> str:
    return load_op25_config(cfg)["url"]


def _skey(val: str) -> tuple[int, float, str]:
    """Natural sort key for Treeview columns (12-hr times, durations, MHz, #nums, ints, text)."""
    s = str(val).strip()
    if m := TIME12_RE.match(s):
        h, mi, sec = int(m.group(1)), int(m.group(2)), int(m.group(3))
        ampm = m.group(4).upper()
        if ampm == "AM":
            h = 0 if h == 12 else h
        else:
            h = h if h == 12 else h + 12
        return (0, float(h * 3600 + mi * 60 + sec), "")
    if m := CLIP_DUR_RE.match(s):
        return (0, float(int(m.group(1)) * 60 + int(m.group(2))), "")
    if m := FREQ_VAL_RE.match(s):
        return (0, float(m.group(1)), "")
    stripped = s.lstrip("#")
    if stripped.isdigit():
        return (0, float(stripped), "")
    if ":" in stripped and all(x.isdigit() for x in stripped.split(":")):
        total = sum(int(x) * (60**i) for i, x in enumerate(reversed(stripped.split(":"))))
        return (0, float(total), "")
    return (1, 0.0, s.lower())


def classify_dept(desc: str) -> tuple[str, str]:
    t = (desc or "").strip()
    if not t or t.lower().startswith("unknown"):
        return "other", "UNKNOWN / OTHER"
    if DNR_RE.search(t):
        return "dnr", "DNR / NATURAL RESOURCES"
    if PD_RE.search(t):
        return "law", "LAW ENFORCEMENT / PD"
    if FIRE_RE.search(t):
        return "fire", "FIRE / EMS / RESCUE"
    return "other", "PUBLIC WORKS / OTHER"


def load_tsv(path: Path) -> dict[str, str]:
    tags: dict[str, str] = {}
    if path.exists():
        for r in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            ln = r.strip().replace('"', "")
            if ln and not ln.lower().startswith("tgid") and not ln.startswith("#"):
                p = ln.split("\t") if "\t" in ln else ln.split(",", 1)
                if len(p) >= 2 and p[0].strip().isdigit():
                    tags[p[0].strip()] = p[1].strip()
    return tags


def fmt_12hr(t_str: str) -> str:
    try:
        h_s, m_s, s_s = t_str.split(":")
        h = int(h_s)
        h12 = h - 12 if h > 12 else (12 if h == 0 else h)
        return f"{h12}:{m_s}:{s_s} {'PM' if h >= 12 else 'AM'}"
    except Exception:
        return t_str


def fmt_freq(raw: str | float | int, default_mhz: str = "---") -> str:
    try:
        s = str(raw).strip()
        if not s:
            return f"{default_mhz} MHz" if default_mhz != "---" else "---"
        if "." in s:
            val = float(s)
            return f"{(val / 1e6 if val > 1e6 else val):.4f} MHz"
        if len(s) >= 8 and s.isdigit():
            return f"{int(s) / 1e6:.4f} MHz"
        return f"{s} MHz"
    except Exception:
        return f"{default_mhz} MHz" if default_mhz != "---" else "---"


def _fmt_hex(val: object, width: int = 3) -> str:
    try:
        n = int(val)  # type: ignore[arg-type]
        return f"0x{n:0{width}X}"
    except (TypeError, ValueError):
        return ""


def run_pretest(cfg: str = DEFAULT_CFG) -> bool:
    """Validate config, OP25 multi_rx.py, talkgroup table, SDR presence, and audio tools."""
    print("=== LINSCAN-OP25 STARTUP PRE-TEST ===")
    cfg_info = load_op25_config(cfg)
    cfg_path = _resolve_app_file(cfg, APP_DIR / DEFAULT_CFG)
    try:
        j_ok = bool(json.loads(cfg_path.read_text(encoding="utf-8")).get("channels"))
    except Exception:
        j_ok = False
    op25_ok = (APP_DIR / "multi_rx.py").exists()
    tsv_path: Path = cfg_info["tsv_file"]
    tsv_ok = tsv_path.exists() and tsv_path.stat().st_size > 0

    sers: list[str] = []
    usb_dir = Path("/sys/bus/usb/devices")
    if usb_dir.exists():
        for f in usb_dir.glob("*/serial"):
            try:
                sers.append(f.read_text(errors="ignore").strip())
            except OSError:
                pass
    lsusb_out = ""
    if shutil.which("lsusb"):
        try:
            lsusb_out = subprocess.run(["lsusb"], capture_output=True, text=True, timeout=3.0).stdout
        except Exception:
            pass

    sdr_args = str(cfg_info.get("sdr_args", ""))
    rtl_serial = ""
    if m_ser := re.search(r"\brtl=([^,\s]+)", sdr_args):
        cand = m_ser.group(1).strip()
        if cand and not cand.isdigit():
            rtl_serial = cand

    known_usb_ids = ("0bda:2838", "0bda:2832", "1d50:60a1", "1d50:6089", "1df7:", "1d50:6108")
    sdr_ok = (bool(rtl_serial) and rtl_serial in sers) or any(k in lsusb_out for k in known_usb_ids)

    pa_ok = False
    if shutil.which("pactl"):
        try:
            pa_ok = (
                subprocess.run(
                    ["pactl", "info"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2.0
                ).returncode
                == 0
            )
        except Exception:
            pa_ok = False

    ff_ok = bool(shutil.which("ffmpeg"))
    play_ok = bool(shutil.which("ffplay"))
    sdr_lbl = f"SDR ({sdr_args}) Ready" if sdr_args else "SDR Device Ready"
    checks = [
        (f"{cfg} Valid JSON", j_ok),
        ("Boatbod OP25 multi_rx.py Found", op25_ok),
        (f"{tsv_path.name} Non-Empty", tsv_ok),
        (sdr_lbl, sdr_ok),
        ("PulseAudio / PipeWire Ready", pa_ok),
        ("ffmpeg Available", ff_ok),
        ("ffplay Available", play_ok),
    ]
    for label, ok in checks:
        print(f"  [{'PASS' if ok else 'WARN'}] {label}")
    if not j_ok:
        print(f"  Tip: Copy config.example.json to {DEFAULT_CFG}, or run: ./linscan_op25.py <your_op25_config.json>")
    if not op25_ok:
        print("  Tip: Copy linscan_op25.py and linscan_op25_audio.py into Boatbod OP25's gr-op25_repeater/apps/ folder.")
    return j_ok and sdr_ok


class OP25Engine:
    """Supervises Boatbod OP25 multi_rx.py, HTTP telemetry, log rotation, and audio recording."""

    RETENTION_SEC = 259200  # 3 days

    def __init__(self, msg_q: queue.Queue, cfg: str = DEFAULT_CFG) -> None:
        self.msg_q = msg_q
        self.cfg = cfg
        self.cfg_info = load_op25_config(cfg)
        self.url: str = self.cfg_info["url"]
        parsed = urllib.parse.urlparse(self.url)
        self._http_host = parsed.hostname or "127.0.0.1"
        self._http_port = parsed.port or 8080
        self._http_path = parsed.path or "/"
        self._http_conn: http.client.HTTPConnection | None = None
        self._cmd_q: queue.Queue[tuple[str, int, int]] = queue.Queue(maxsize=64)

        self.op_lock = threading.Lock()
        self.rec_lock = threading.Lock()
        self._cmd_lock = threading.Lock()
        self.stop_evt = threading.Event()

        self.http_ok = True
        self.cc_stalled = False
        self.last_http_ok = time.monotonic()
        self.last_tsbk_adv = time.monotonic()
        self.voice_recent_until = 0.0

        self.date_s = datetime.date.today().strftime("%Y-%m-%d")
        self.start_s = datetime.datetime.now().strftime("%I-%M%p")
        self.log_path = APP_DIR / f"{self.date_s}_activity.log"
        self.wip_mp3 = REC_DIR / f"{self.date_s}_Recording_InProgress.mp3"

        self.op25_proc: subprocess.Popen | None = None
        self.rec_proc: subprocess.Popen | None = None
        self._pipe_th: threading.Thread | None = None
        self._http_th: threading.Thread | None = None
        self._cmd_th: threading.Thread | None = None

        self.tsbks = 0
        self.tsbk_rate = 0.0
        self.err_hz = 0
        self.enc = False
        self.emerg = False
        self.live_tdma: int | None = None
        self.live_site = ""
        self.op25_hold_tgid = 0
        self.live_cc_hz = next(iter(self.cfg_info["cc_hz"]), 0)
        self.live_nac: str = self.cfg_info["nac"]
        self.live_wacn: str = self.cfg_info["wacn"]
        self.live_sysid: str = self.cfg_info["sysid"]

        self.restarts = 0
        self.rec_restarts = 0
        self.rec_ok = False
        self._rec_started = False
        self.has_ffmpeg = bool(shutil.which("ffmpeg"))
        self._iso_mods: list[str] = []
        self.audio_iso = False
        self._iso_mon: str | None = None

        _ensure_runtime_dirs()
        self.clipper = CallClipRecorder(CLIPS_DIR, msg_q)

    def send_http(self, cmd: str, arg1: int = 0, arg2: int = 0) -> None:
        """Queue an OP25 control command to be delivered in order without blocking the UI."""
        item = (cmd, int(arg1), int(arg2))
        try:
            self._cmd_q.put_nowait(item)
        except queue.Full:
            try:
                self._cmd_q.get_nowait()
            except queue.Empty:
                pass
            try:
                self._cmd_q.put_nowait(item)
            except queue.Full:
                pass
        with self._cmd_lock:
            if self._cmd_th is None or not self._cmd_th.is_alive():
                self._cmd_th = threading.Thread(target=self._cmd_worker, name="op25-cmd", daemon=True)
                self._cmd_th.start()

    def _cmd_worker(self) -> None:
        while not self.stop_evt.is_set():
            try:
                cmd, arg1, arg2 = self._cmd_q.get(timeout=0.5)
            except queue.Empty:
                continue
            payload = json.dumps([{"command": cmd, "arg1": arg1, "arg2": arg2}]).encode("utf-8")
            for attempt in range(2):
                conn: http.client.HTTPConnection | None = None
                try:
                    conn = http.client.HTTPConnection(self._http_host, self._http_port, timeout=0.6)
                    conn.request(
                        "POST",
                        self._http_path,
                        body=payload,
                        headers={"Content-Type": "application/json", "Connection": "close"},
                    )
                    resp = conn.getresponse()
                    resp.read()
                    if resp.status == 200:
                        break
                except Exception:
                    if attempt == 0 and not self.stop_evt.is_set():
                        self.stop_evt.wait(0.15)
                finally:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass

    def _http_post_poll(self, payload: bytes) -> str:
        """Reuse a single HTTP/1.1 keep-alive connection for low-overhead polling."""
        for attempt in range(2):
            try:
                if self._http_conn is None:
                    self._http_conn = http.client.HTTPConnection(
                        self._http_host, self._http_port, timeout=0.5
                    )
                self._http_conn.request(
                    "POST",
                    self._http_path,
                    body=payload,
                    headers={"Content-Type": "application/json", "Connection": "keep-alive"},
                )
                resp = self._http_conn.getresponse()
                raw = resp.read().decode("utf-8", errors="ignore")
                if resp.status != 200:
                    raise OSError(f"HTTP {resp.status}")
                return raw
            except Exception:
                self._close_http_conn()
                if attempt == 1:
                    raise
        return ""

    def _close_http_conn(self) -> None:
        conn, self._http_conn = self._http_conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def _setup_iso_audio(self, force: bool = False) -> str:
        if self._iso_mon and not force:
            return self._iso_mon
        if not shutil.which("pactl"):
            self.audio_iso = False
            self._iso_mon = "default"
            return self._iso_mon
        try:
            def pa(*args: str) -> str:
                return subprocess.check_output(["pactl", *args], text=True, timeout=2.0).strip()

            try:
                real = pa("get-default-sink")
            except Exception:
                real = ""
            if ISO_SINK not in pa("list", "short", "sinks"):
                r = pa(
                    "load-module",
                    "module-null-sink",
                    f"sink_name={ISO_SINK}",
                    "sink_properties=device.description=OP25_Isolated",
                )
                if r.isdigit():
                    self._iso_mods.append(r)
            if f"source={ISO_SINK}.monitor" not in pa("list", "short", "modules"):
                lc = ["load-module", "module-loopback", f"source={ISO_SINK}.monitor", "latency_msec=40"]
                if real and real != ISO_SINK:
                    lc.append(f"sink={real}")
                r2 = pa(*lc)
                if r2.isdigit():
                    self._iso_mods.append(r2)
            self.audio_iso = True
            self._iso_mon = f"{ISO_SINK}.monitor"
            return self._iso_mon
        except Exception:
            self.audio_iso = False
            try:
                self._iso_mon = (
                    subprocess.check_output(["pactl", "get-default-sink"], text=True, timeout=2.0).strip()
                    + ".monitor"
                )
            except Exception:
                self._iso_mon = "default"
            return self._iso_mon

    def _teardown_iso_audio(self) -> None:
        if not shutil.which("pactl"):
            self._iso_mods.clear()
            return
        for mid in reversed(self._iso_mods):
            try:
                subprocess.run(
                    ["pactl", "unload-module", str(mid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=2.0,
                )
            except Exception:
                pass
        self._iso_mods.clear()
        self._iso_mon = None

    def _prune_old(self) -> None:
        now = time.time()
        protected = {self.wip_mp3, self.log_path}
        for pattern_dir, pat in ((APP_DIR, "*_activity.log"), (REC_DIR, "*.mp3"), (CLIPS_DIR, "*.mp3")):
            for f in pattern_dir.glob(pat):
                try:
                    if f not in protected and f.is_file() and (now - f.stat().st_mtime) > self.RETENTION_SEC:
                        f.unlink(missing_ok=True)
                except OSError:
                    pass

    def _kill_stale_op25(self) -> None:
        """Terminate any stale Python multi_rx.py specifically running this config."""
        if not shutil.which("pkill"):
            return
        pat = f"python.*multi_rx\\.py.*-c\\s+{re.escape(self.cfg)}(\\s|$)"
        try:
            subprocess.run(["pkill", "-f", pat], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2.0)
        except Exception:
            pass

    def start_op25(self) -> None:
        self.stop_op25()
        with self.op_lock:
            if self.stop_evt.is_set():
                return
            self._kill_stale_op25()
            time.sleep(0.3)
            if self.stop_evt.is_set():
                return
            self.log_path = APP_DIR / f"{datetime.date.today().strftime('%Y-%m-%d')}_activity.log"
            self._prune_old()
            self._setup_iso_audio()
            env = {**os.environ, "PULSE_SINK": ISO_SINK} if self.audio_iso else os.environ.copy()
            cmd = [sys.executable, "-u", "./multi_rx.py", "-v", "2", "-c", self.cfg]
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(APP_DIR),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="ignore",
                    bufsize=1,
                    env=env,
                )
            except OSError:
                self.op25_proc = None
                return
            self.op25_proc = proc
            self.last_http_ok = self.last_tsbk_adv = time.monotonic()
            self._pipe_th = threading.Thread(
                target=self._read_op25_pipe, args=(proc,), name="op25-logpipe", daemon=True
            )
            self._pipe_th.start()

    def _read_op25_pipe(self, proc: subprocess.Popen) -> None:
        """Zero-polling direct pipe reader with automatic midnight log rotation."""
        cur_day = ""
        log_fp = None
        stdout = proc.stdout
        if stdout is None:
            return
        try:
            for ln in stdout:
                today = datetime.date.today().strftime("%Y-%m-%d")
                if log_fp is None or today != cur_day:
                    if log_fp is not None:
                        try:
                            log_fp.close()
                        except Exception:
                            pass
                    cur_day = today
                    self.log_path = APP_DIR / f"{today}_activity.log"
                    try:
                        log_fp = open(self.log_path, "a", encoding="utf-8", buffering=1)
                    except OSError:
                        log_fp = None
                if log_fp is not None:
                    try:
                        log_fp.write(ln)
                    except OSError:
                        pass
                if "voice update" in ln or "voice preempt" in ln:
                    self.voice_recent_until = time.monotonic() + 4.0
                    try:
                        self.msg_q.put_nowait(ln.strip())
                    except queue.Full:
                        pass
        except Exception:
            pass
        finally:
            try:
                stdout.close()
            except Exception:
                pass
            if log_fp is not None:
                try:
                    log_fp.close()
                except Exception:
                    pass

    def stop_op25(self) -> None:
        with self.op_lock:
            proc, self.op25_proc = self.op25_proc, None
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
            except Exception:
                pass
        self._close_http_conn()

    def stop_rec(self) -> None:
        with self.rec_lock:
            proc, self.rec_proc = self.rec_proc, None
            self.rec_ok = False
            if proc and proc.poll() is None:
                try:
                    proc.send_signal(signal.SIGINT)
                    proc.wait(timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
            if self.wip_mp3.exists():
                try:
                    sz = self.wip_mp3.stat().st_size
                except OSError:
                    sz = 0
                if sz > 1024:
                    end_s = datetime.datetime.now().strftime("%I-%M%p")
                    dst = REC_DIR / f"{self.date_s}_{self.start_s}_to_{end_s}.mp3"
                    if dst.exists():
                        dst = REC_DIR / f"{self.date_s}_{self.start_s}_to_{end_s}_{int(time.time()) % 1000}.mp3"
                    try:
                        self.wip_mp3.replace(dst)
                    except OSError:
                        pass
                else:
                    self.wip_mp3.unlink(missing_ok=True)

    def start_rec(self) -> None:
        self.stop_rec()
        with self.rec_lock:
            if self.stop_evt.is_set():
                return
            self._rec_started = True
            self.date_s = datetime.date.today().strftime("%Y-%m-%d")
            self.start_s = datetime.datetime.now().strftime("%I-%M%p")
            self.wip_mp3 = REC_DIR / f"{self.date_s}_Recording_InProgress.mp3"
            self._prune_old()
            mon = self._setup_iso_audio()
            self.clipper.start(mon)
            self.has_ffmpeg = bool(shutil.which("ffmpeg"))
            if not self.has_ffmpeg:
                self.rec_ok = False
                return
            af = (
                "highpass=f=250,lowpass=f=3400,"
                "silenceremove=start_periods=1:start_threshold=-48dB:"
                "stop_periods=-1:stop_duration=2:stop_threshold=-48dB,"
                "dynaudnorm=f=150:g=15"
            )
            try:
                self.rec_proc = subprocess.Popen(
                    [
                        "ffmpeg",
                        "-nostdin",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-f",
                        "pulse",
                        "-i",
                        mon,
                        "-b:a",
                        "48k",
                        "-flush_packets",
                        "1",
                        "-af",
                        af,
                        "-y",
                        str(self.wip_mp3),
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                self.rec_ok = self.rec_proc.poll() is None
            except OSError:
                self.rec_proc = None
                self.rec_ok = False

    def start_all(self) -> None:
        self.start_op25()
        self.start_rec()
        self._cmd_th = threading.Thread(target=self._cmd_worker, name="op25-cmd", daemon=True)
        self._cmd_th.start()
        self._http_th = threading.Thread(target=self._http, name="op25-http", daemon=True)
        self._http_th.start()

    def _http(self) -> None:
        # Boatbod OP25 multi_rx.py expects command "update" (not "get_update")
        poll_body = b'[{"command": "update", "arg1": 0, "arg2": 0}]'
        last_op_rst = -999.0
        op_rst_cooldown = 12.0
        last_rec_rst = -999.0
        last_rate_t = time.monotonic()
        last_tsbk_n = 0
        while not self.stop_evt.is_set():
            now = time.monotonic()
            poll_interval = 0.25 if now < self.voice_recent_until else 0.50
            if self.stop_evt.wait(poll_interval):
                break
            now = time.monotonic()

            if datetime.date.today().strftime("%Y-%m-%d") != self.date_s:
                self.start_rec()

            if not self.has_ffmpeg or not self._rec_started:
                self.rec_ok = False
            elif self.rec_proc is None or self.rec_proc.poll() is not None:
                self.rec_ok = False
                if (now - last_rec_rst) > 5.0:
                    last_rec_rst = now
                    self.rec_restarts += 1
                    self.start_rec()
            else:
                self.rec_ok = True

            op_dead = self.op25_proc is not None and self.op25_proc.poll() is not None
            http_stalled = (now - self.last_http_ok) > 25.0
            tsbk_stalled = (
                self.op25_proc is not None
                and self.tsbks > 0
                and now >= self.voice_recent_until
                and (now - self.last_tsbk_adv) > TSBK_STALL_TIMEOUT_SEC
            )
            self.cc_stalled = tsbk_stalled
            if (op_dead or http_stalled or tsbk_stalled) and (now - last_op_rst) > op_rst_cooldown:
                last_op_rst = now
                op_rst_cooldown = min(op_rst_cooldown * 1.5, 60.0)
                self.restarts += 1
                self.http_ok = False
                self.tsbks = 0
                self.tsbk_rate = 0.0
                last_tsbk_n = 0
                self.start_op25()
                continue

            try:
                raw = self._http_post_poll(poll_body)
                if not raw:
                    continue
                self.last_http_ok = now
                self.http_ok = True
                n = self._process_http_json(raw)
                if n is not None:
                    dt = now - last_rate_t
                    if n != self.tsbks:
                        self.last_tsbk_adv = now
                        self.cc_stalled = False
                        op_rst_cooldown = 12.0
                    if dt >= 1.0:
                        if n >= last_tsbk_n:
                            self.tsbk_rate = (n - last_tsbk_n) / dt
                        else:
                            self.tsbk_rate = 0.0
                        last_tsbk_n = n
                        last_rate_t = now
                    self.tsbks = n
            except Exception:
                if (now - self.last_http_ok) > 3.0:
                    self.http_ok = False
                    self.tsbk_rate = 0.0

    def _process_http_json(self, raw: str) -> int | None:
        """Parse OP25 update response once, updating telemetry and emitting active voice calls."""
        try:
            items = json.loads(raw)
        except json.JSONDecodeError:
            return None
        if not isinstance(items, list):
            return None

        tsbk_count: int | None = None
        active_voice_tgs: set[int] = set()

        # Pass 1: extract trunk_update telemetry (TSBKs, NAC/WACN/SYSID, CC freq, active voice)
        for d in items:
            if not isinstance(d, dict) or d.get("json_type") != "trunk_update":
                continue
            for v in d.values():
                if not isinstance(v, dict):
                    continue
                if isinstance(v.get("tsbks"), int):
                    tsbk_count = v["tsbks"]
                elif top := v.get("top_line"):
                    if m := TSBK_RE.search(str(top)):
                        tsbk_count = int(m.group(1))
                if v.get("rxchan"):
                    try:
                        self.live_cc_hz = int(v["rxchan"])
                    except (TypeError, ValueError):
                        pass
                if v.get("nac") is not None:
                    if hx := _fmt_hex(v["nac"], 3):
                        self.live_nac = hx
                if v.get("wacn") is not None:
                    if hx := _fmt_hex(v["wacn"], 5):
                        self.live_wacn = hx
                if v.get("sysid") is not None:
                    if hx := _fmt_hex(v["sysid"], 3):
                        self.live_sysid = hx
                rfid = v.get("rfid")
                stid = v.get("stid")
                cs = str(v.get("callsign") or "").strip()
                if rfid is not None and stid is not None:
                    site_txt = f"Site {rfid}.{stid}"
                    self.live_site = f"{site_txt} ({cs})" if cs else site_txt
                elif cs:
                    self.live_site = cs
                fdata = v.get("frequency_data")
                if isinstance(fdata, dict):
                    for finfo in fdata.values():
                        if not isinstance(finfo, dict):
                            continue
                        if finfo.get("type") == "control" and tsbk_count is None and isinstance(finfo.get("counter"), int):
                            tsbk_count = finfo["counter"]
                        elif finfo.get("type") == "voice":
                            for tg_val in finfo.get("tgids") or []:
                                try:
                                    if tg_val is not None and int(tg_val) > 0:
                                        active_voice_tgs.add(int(tg_val))
                                except (TypeError, ValueError):
                                    pass

        # Pass 2: extract channel_update tuning error, encryption, hold state, and active voice
        cc_freqs = set(self.cfg_info["cc_hz"])
        if self.live_cc_hz:
            cc_freqs.add(self.live_cc_hz)

        for d in items:
            if not isinstance(d, dict) or d.get("json_type") != "channel_update":
                continue
            for v in d.values():
                if not isinstance(v, dict):
                    continue
                if v.get("error") is not None:
                    try:
                        self.err_hz = int(v["error"])
                    except (TypeError, ValueError):
                        pass
                self.enc = bool(v.get("encrypted", 0))
                self.emerg = bool(v.get("emergency", 0))
                tdma_val = v.get("tdma")
                self.live_tdma = int(tdma_val) if isinstance(tdma_val, int) else None
                hold_tg = _safe_int(v.get("hold_tgid"), 0)
                self.op25_hold_tgid = hold_tg

                tgid_raw = v.get("tgid")
                if not tgid_raw:
                    continue
                tgid_int = _safe_int(tgid_raw, 0)
                if tgid_int <= 0:
                    continue

                tag_s = str(v.get("tag") or "")
                if tag_s in ("Control Channel", "Idle"):
                    continue

                freq_hz = 0
                if v.get("freq"):
                    try:
                        freq_hz = int(round(float(v["freq"])))
                    except (TypeError, ValueError):
                        freq_hz = 0

                # Prevent phantom voice events while parked on the control channel in Hold mode
                if hold_tg and hold_tg == tgid_int and freq_hz in cc_freqs and tgid_int not in active_voice_tgs:
                    continue

                fq = f"{freq_hz / 1e6:.6f}" if freq_hz > 0 else ""
                nt = datetime.datetime.now().strftime("%H:%M:%S")
                srcaddr = _safe_int(v.get("srcaddr"), 0)
                srctag = str(v.get("srctag") or "").replace("|", " ").strip()
                emerg_flag = "1" if self.emerg else "0"
                self.voice_recent_until = time.monotonic() + 4.0
                try:
                    self.msg_q.put_nowait(f"HTTP|{nt}|{tgid_int}|{fq}|{srcaddr}|{emerg_flag}|{srctag}")
                except queue.Full:
                    pass

        return tsbk_count

    def shutdown(self) -> None:
        self.stop_evt.set()
        self.clipper.stop()
        self.stop_op25()
        self.stop_rec()
        self._teardown_iso_audio()
        for th in (self._http_th, self._cmd_th, self._pipe_th):
            if th and th.is_alive():
                th.join(timeout=1.5)


class LinScanApp(tk.Tk):
    """Main Tkinter virtual scanner UI for Boatbod OP25."""

    def __init__(self, cfg: str = DEFAULT_CFG, start_engine: bool = True) -> None:
        super().__init__()
        self.cfg = cfg
        self.cfg_info = load_op25_config(cfg)
        self.sysname: str = self.cfg_info["sysname"]
        self.tsv_file: Path = self.cfg_info["tsv_file"]
        self.rid_file: Path = self.cfg_info["rid_file"]
        self.white_file: Path = self.cfg_info["white_file"]
        self.black_file: Path = self.cfg_info["black_file"]
        self.default_cc_mhz: str = self.cfg_info["cc_mhz"][0] if self.cfg_info["cc_mhz"] else "---"

        self.title(f"LinScan-OP25 // {self.sysname}")
        self.geometry("1220x820")
        self.configure(bg="#0a0a0a")

        self.white_file.touch(exist_ok=True)
        self.black_file.touch(exist_ok=True)
        self.agencies = load_tsv(self.tsv_file)
        self.rids = load_tsv(self.rid_file)
        self.msg_q: queue.Queue[str] = queue.Queue(maxsize=500)
        self.eng = OP25Engine(self.msg_q, cfg)

        # Per-TG summary state
        self.counts: dict[str, int] = {}
        self.times: dict[str, str] = {}
        self.freqs: dict[str, str] = {}
        self.uids: dict[str, str] = {}
        self.tots: dict[str, float] = {}
        self.order: list[str] = []

        # Monotonic per-call state (eliminates clock-skew / midnight wraparound bugs)
        self._call_last_mono: dict[str, float] = {}
        self._call_start_mono: dict[str, float] = {}
        self._call_cid: dict[str, str] = {}
        self._call_uid: dict[str, str] = {}
        self._call_seen_uids: dict[str, set[str]] = {}

        self.total_calls = 0
        self.last_v = 0.0
        self.active_tg = ""
        self._sk = self._count_skips()

        w_ids = [
            ln.strip().split()[0]
            for ln in self.white_file.read_text(errors="ignore").splitlines()
            if ln.strip() and ln.strip().split()[0].isdigit()
        ]
        n_ids = [
            ln.split("#", 1)[0].strip().split()[0]
            for ln in (NIGHT_FILE.read_text(errors="ignore").splitlines() if NIGHT_FILE.exists() else [])
            if ln.split("#", 1)[0].strip() and ln.split("#", 1)[0].strip().split()[0].isdigit()
        ]
        self.night_on = bool(w_ids) and (len(w_ids) > 1 or (bool(n_ids) and set(w_ids) == set(n_ids)))
        self.hold_on = bool(w_ids) and not self.night_on
        self.hold_tg = w_ids[0] if self.hold_on else ""

        self.themes = LCD_THEMES
        self.colors = [bg for _, bg, _, _ in self.themes]
        self.c_idx = self._load_saved_theme_idx()
        self._theme_toast_until = 0.0
        self._fav_win: tk.Toplevel | None = None
        self._flt_job: str | None = None
        self._last_lcd_sz = (0, 0)
        self._ui_c: dict[str, tuple] = {}
        self._hidden: dict[ttk.Treeview, list[str]] = {}
        self._quitting = False

        self._build_ui()
        self._apply_lcd_theme(save=False, toast=False)
        self.bind_all("<Key>", self._on_key)
        self.protocol("WM_DELETE_WINDOW", self.on_quit)

        if start_engine:
            self.eng.start_all()
        self.after(100, self._poll)

    def _load_saved_theme_idx(self) -> int:
        try:
            st = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            name = st.get("c_name")
            if isinstance(name, str):
                for idx, (tname, *_rest) in enumerate(self.themes):
                    if tname == name:
                        return idx
            return int(st.get("c_idx", 0)) % len(self.themes)
        except Exception:
            return 0

    def _build_ui(self) -> None:
        self.fs = False
        self.seq = 0
        self.u_cnt: dict[str, int] = {}
        self.bind_all("<F11>", lambda _e: self.toggle_fs())

        top = tk.Frame(self, bg="#161616", bd=3, relief=tk.RAISED)
        top.pack(fill=tk.BOTH, expand=True, padx=10, pady=(8, 4))

        hdr = tk.Frame(top, bg="#161616")
        hdr.pack(fill=tk.X, padx=14, pady=4)
        tk.Label(
            hdr,
            text="P25 DIGITAL // LINSCAN-OP25",
            fg="#CCCCCC",
            bg="#161616",
            font=("sans-serif", 13, "bold"),
        ).pack(side=tk.LEFT)
        self.st_lbl = tk.Label(hdr, text="- SCANNING -", fg="#39FF14", bg="#161616", font=("monospace", 13, "bold"))
        self.st_lbl.pack(side=tk.RIGHT)
        self.info_lbl = tk.Label(
            hdr,
            text="CALLS: 0 | LOCKS: 0 | REC: ● VOX",
            fg="#CCCCCC",
            bg="#161616",
            font=("monospace", 12, "bold"),
        )
        self.info_lbl.pack(side=tk.RIGHT, padx=18)

        _tname, bg, fg, bdr = self.themes[self.c_idx]
        self.lcd = tk.Canvas(top, height=180, bg=bg, highlightthickness=3, highlightbackground=bdr)
        self.lcd.pack(fill=tk.BOTH, expand=True, padx=14, pady=6)
        cc_str = ", ".join(self.cfg_info["cc_mhz"]) if self.cfg_info["cc_mhz"] else "---"
        cc_disp = f"{cc_str} MHz" if cc_str != "---" else "---"
        def_freq_disp = f"{self.default_cc_mhz} MHz" if self.default_cc_mhz != "---" else "---"
        self.l_sys = self.lcd.create_text(
            18,
            12,
            text=f"{self.sysname} | NAC: {self.cfg_info['nac']} | WACN: {self.cfg_info['wacn']} | SYSID: {self.cfg_info['sysid']}",
            fill=fg,
            font=("monospace", 13, "bold"),
            anchor="nw",
        )
        self.l_tow = self.lcd.create_text(
            18,
            38,
            text=f"CONTROL CH: {cc_disp} | TSBKs: 0",
            fill=fg,
            font=("monospace", 12, "bold"),
            anchor="nw",
        )
        self.l_dep = self.lcd.create_text(18, 66, text=self.sysname, fill=fg, font=("monospace", 15, "bold"), anchor="nw")
        self.l_tag = self.lcd.create_text(18, 98, text="ID Scanning...", fill=fg, font=("monospace", 24, "bold"), anchor="nw")
        self.l_met = self.lcd.create_text(
            18,
            144,
            text=f"TGID: -----    UID: (---)    FREQ: {def_freq_disp}",
            fill=fg,
            font=("monospace", 13, "bold"),
            anchor="nw",
        )
        self.l_clk = self.lcd.create_text(820, 12, text="", fill=fg, font=("monospace", 12, "bold"), anchor="nw")
        self.l_sig = self.lcd.create_text(820, 38, text="SIGNAL: NO CARRIER", fill=fg, font=("monospace", 12, "bold"), anchor="nw")
        self.s_bars = [
            self.lcd.create_rectangle(820 + i * 28, 140 - (i + 1) * 11, 842 + i * 28, 140, outline=fg, width=2)
            for i in range(6)
        ]
        self._lcd_text_items = (
            self.l_sys,
            self.l_tow,
            self.l_dep,
            self.l_tag,
            self.l_met,
            self.l_clk,
            self.l_sig,
        )
        self.lcd.bind("<Configure>", self._rsz)

        dk = tk.Frame(top, bg="#161616")
        dk.pack(fill=tk.X, padx=14, pady=6)
        b_cf = {"font": ("sans-serif", 10, "bold"), "bg": "#111", "bd": 1, "height": 2}
        self.h_btn = tk.Button(
            dk,
            text=f"[H] HOLDING: {self.hold_tg}" if self.hold_on else "[H] HOLD TG",
            fg="#FFF",
            command=self.toggle_hold,
            **b_cf,
        )
        if self.hold_on:
            self.h_btn.config(bg="#990000")
        self.h_btn.pack(side=tk.LEFT, padx=3, expand=True, fill=tk.X)

        self.n_btn = tk.Button(
            dk,
            text="[F] FAVS: ON" if self.night_on else "[F] FAVORITES",
            fg="#FFD700",
            command=self.toggle_night,
            **b_cf,
        )
        if self.night_on:
            self.n_btn.config(bg="#003366")
        self.n_btn.pack(side=tk.LEFT, padx=3, expand=True, fill=tk.X)
        self.n_btn.bind("<Button-3>", lambda _e: self.edit_night())
        tk.Button(dk, text="[E]", fg="#FFD700", width=3, command=self.edit_night, **b_cf).pack(
            side=tk.LEFT, padx=(0, 3), fill=tk.Y
        )

        btn_specs = [
            ("[S] TEMP SKIP", "#FFA500", self.temp_skip),
            ("[X] LOCKOUT", "#FF6666", self.skip_tg),
            ("[C] CLR LOCK", "#FFFF66", self.clr_skips),
            ("[R] RELOAD", "#98FB98", self.reload_files),
            ("[L] CLEAR LOG", "#00FFFF", self.clr_log),
            ("EXPORT CSV", "#39FF14", self.exp_csv),
            ("FOLDER", "#00FFFF", self._open_folder),
            ("[B] LCD COLOR", "#FFF", self.cyc_color),
            ("FULLSCREEN", "#FFA500", self.toggle_fs),
            ("[Q] QUIT", "#FF4444", self.on_quit),
        ]
        self.color_btn: tk.Button | None = None
        for t, c, fn in btn_specs:
            btn = tk.Button(dk, text=t, fg=c, command=fn, **b_cf)
            btn.pack(side=tk.LEFT, padx=3, expand=True, fill=tk.X)
            if fn == self.cyc_color:
                self.color_btn = btn
                btn.bind("<Button-3>", self._show_color_menu)

        mid = tk.Frame(self, bg="#0a0a0a")
        mid.pack(fill=tk.BOTH, expand=True, padx=10, pady=(2, 8))
        st = ttk.Style()
        st.theme_use("default")
        st.configure("TNotebook", background="#0a0a0a", borderwidth=0)
        st.configure(
            "TNotebook.Tab",
            background="#222222",
            foreground="#CCCCCC",
            padding=[14, 6],
            font=("sans-serif", 11, "bold"),
        )
        st.map("TNotebook.Tab", background=[("selected", "#0066FF")], foreground=[("selected", "#FFFFFF")])
        st.configure(
            "Treeview",
            background="#FFFFFF",
            foreground="#000000",
            fieldbackground="#FFFFFF",
            rowheight=34,
            font=("sans-serif", 12, "bold"),
        )
        st.configure(
            "Treeview.Heading",
            background="#E0E0E0",
            foreground="#000000",
            font=("sans-serif", 11, "bold"),
            relief="raised",
        )
        st.map("Treeview", background=[("selected", "#0055FF")], foreground=[("selected", "#FFFFFF")])

        fb = tk.Frame(mid, bg="#0a0a0a")
        fb.pack(fill=tk.X, pady=(0, 3))
        tk.Label(fb, text="FILTER:", fg="#FFA500", bg="#0a0a0a", font=("monospace", 10, "bold")).pack(
            side=tk.LEFT, padx=4
        )
        self.flt_ent = tk.Entry(fb, width=22, bg="#181818", fg="#FFF", insertbackground="#FFF", font=("monospace", 10))
        self.flt_ent.pack(side=tk.LEFT)
        self.flt_ent.bind("<KeyRelease>", lambda _e: self._schedule_flt())
        tk.Button(
            fb,
            text="CLR",
            fg="#00FFFF",
            bg="#161616",
            bd=0,
            padx=6,
            font=("sans-serif", 9, "bold"),
            command=lambda: (self.flt_ent.delete(0, tk.END), self._apply_flt()),
        ).pack(side=tk.LEFT, padx=4)

        self.nb = ttk.Notebook(mid)
        self.nb.pack(fill=tk.BOTH, expand=True)
        self.nb.bind("<<NotebookTabChanged>>", lambda _e: self._apply_flt())

        cols1 = [
            ("time", "LAST SEEN", 115),
            ("sys", "SYSTEM", 175),
            ("dept", "DEPARTMENT", 165),
            ("chan", "CHANNEL", 230),
            ("freq", "FREQ / MOD", 130),
            ("tgid", "TGID", 80),
            ("uid", "LAST UID / ALIAS", 150),
            ("hits", "HITS", 70),
            ("dur", "TOTAL TIME", 95),
        ]
        cols2 = [
            ("time", "START TIME", 115),
            ("sys", "SYSTEM / NAC", 175),
            ("dept", "DEPARTMENT", 165),
            ("chan", "CHANNEL", 230),
            ("freq", "FREQ / MOD", 130),
            ("tgid", "TGID", 80),
            ("uid", "UID / ALIAS", 150),
            ("hits", "CALL #", 70),
            ("dur", "DURATION", 80),
            ("clip", "AUDIO", 105),
        ]
        cols3 = [
            ("time", "LAST SEEN", 115),
            ("uid", "UID (RAW)", 120),
            ("alias", "UID ALIAS (Double-Click)", 220),
            ("tgid", "LAST TGID", 95),
            ("chan", "LAST CHANNEL", 240),
            ("dept", "DEPARTMENT", 175),
            ("hits", "HITS", 80),
        ]
        self._tab_cols = (cols1, cols2, cols3)
        self.tree = self._mk_tab("SUMMARY / CHANNEL HITS", cols1)
        self.h_tree = self._mk_tab("CHRONOLOGICAL CALL HISTORY & AUDIO", cols2, sel="extended")
        self.u_tree = self._mk_tab("UID DATABASE & ALIASES (Double-Click to Tag)", cols3)
        self.tree.bind(
            "<Double-1>",
            lambda _e: self.toggle_hold(str(self.tree.selection()[0])) if self.tree.selection() else None,
        )
        self.tree.bind(
            "<Button-3>",
            lambda e: self.skip_tg(str(self.tree.identify_row(e.y))) if self.tree.identify_row(e.y) else None,
        )
        self.cui = ClipUI(self, fb)
        self.u_tree.bind("<Double-1>", self._tag_uid)

    def _open_folder(self) -> None:
        if not shutil.which("xdg-open"):
            return
        try:
            subprocess.Popen(["xdg-open", str(REC_DIR)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass

    def _mk_tab(self, title: str, cols: list[tuple[str, str, int]], sel: str = "browse") -> ttk.Treeview:
        f = tk.Frame(self.nb, bg="#FFFFFF")
        self.nb.add(f, text=f"  {title}  ")
        tr = ttk.Treeview(f, columns=[c[0] for c in cols], show="headings", selectmode=sel)
        st_s: dict[str, bool] = {}
        for cid, tx, w in cols:
            def _srt(c: str = cid, tv: ttk.Treeview = tr, sm: dict[str, bool] = st_s) -> None:
                rev = not sm.get(c, False)
                sm[c] = rev
                rs = [(tv.set(k, c), k) for k in tv.get_children("")]
                rs.sort(key=lambda x: _skey(x[0]), reverse=rev)
                for i, (_, k) in enumerate(rs):
                    tv.move(k, "", i)

            tr.heading(cid, text=tx, command=_srt)
            tr.column(cid, width=w, anchor="w" if cid in ("sys", "dept", "chan", "alias") else "center", stretch=True)
        tr.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb = tk.Scrollbar(f, command=tr.yview)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        tr.config(yscrollcommand=sb.set)
        for k, bg in [
            ("law", "#DCEBFF"),
            ("fire", "#FFE0E0"),
            ("dnr", "#DCF5DC"),
            ("other", "#FFF8D6"),
            ("emerg", "#FF9999"),
        ]:
            tr.tag_configure(k, background=bg, foreground="#000000")
        self._hidden[tr] = []
        return tr

    def _rsz(self, e: tk.Event) -> None:
        w, h = max(600, e.width), max(140, e.height)
        if (w, h) == self._last_lcd_sz:
            return
        self._last_lcd_sz = (w, h)
        sc = max(1.0, min(w / 1100.0, h / 180.0))
        for it, yp, fs in [
            (self.l_sys, 0.06, 13),
            (self.l_tow, 0.22, 12),
            (self.l_dep, 0.38, 15),
            (self.l_tag, 0.55, 24),
            (self.l_met, 0.81, 13),
        ]:
            self.lcd.coords(it, 18, int(h * yp))
            self.lcd.itemconfig(it, font=("monospace", int(fs * sc), "bold"))
        rx, by, bw, gap = max(520, w - int(275 * sc)), int(h * 0.78), int(22 * sc), int(28 * sc)
        self.lcd.coords(self.l_clk, rx, int(h * 0.06))
        self.lcd.coords(self.l_sig, rx, int(h * 0.22))
        self.lcd.itemconfig(self.l_clk, font=("monospace", int(12 * sc), "bold"))
        self.lcd.itemconfig(self.l_sig, font=("monospace", int(12 * sc), "bold"))
        for i, b in enumerate(self.s_bars):
            bh = int((i + 1) * 11 * sc)
            self.lcd.coords(b, rx + i * gap, by - bh, rx + i * gap + bw, by)

    def toggle_fs(self) -> None:
        self.fs = not self.fs
        self.attributes("-fullscreen", self.fs)

    def _tag_uid(self, _e: tk.Event) -> None:
        sel = self.u_tree.selection()
        if not sel:
            return
        u = str(sel[0])
        ans = simpledialog.askstring("Tag Radio UID", f"Enter Alias for UID {u}:", initialvalue=self.rids.get(u, ""), parent=self)
        if ans is None:
            return
        clean = ans.strip()
        if clean:
            self.rids[u] = clean
        else:
            self.rids.pop(u, None)
        body = "".join(f"{k}\t{v}\n" for k, v in sorted(self.rids.items(), key=lambda kv: _skey(kv[0])))
        try:
            atomic_write(self.rid_file, body)
        except OSError:
            pass
        alias_disp = self.rids.get(u, "(Double-Click to Tag)")
        if self.u_tree.exists(u):
            vals = list(self.u_tree.item(u, "values"))
            vals[2] = alias_disp
            self.u_tree.item(u, values=vals)
        self._refresh_uid_alias_rows(u)

    def _refresh_uid_alias_rows(self, raw_u: str) -> None:
        disp = self.rids.get(raw_u, raw_u)
        for tg, last_u in self.uids.items():
            if last_u == raw_u and self.tree.exists(tg):
                vals = list(self.tree.item(tg, "values"))
                vals[6] = disp
                self.tree.item(tg, values=vals)
        for cid, cu in list(self._call_uid.items()):
            if cu == raw_u and self.h_tree.exists(cid):
                vals = list(self.h_tree.item(cid, "values"))
                vals[6] = disp
                self.h_tree.item(cid, values=vals)

    def _apply_lcd_theme(self, save: bool = True, toast: bool = True) -> None:
        name, bg, fg, bdr = self.themes[self.c_idx]
        self.lcd.config(bg=bg, highlightbackground=bdr)
        for it in self._lcd_text_items:
            self.lcd.itemconfig(it, fill=fg)
        for i, b in enumerate(self.s_bars):
            self.lcd.itemconfig(b, outline=fg)
            self._ui_c.pop(f"b{i}", None)  # force bar fill refresh with new fg
        if toast:
            self._theme_toast_until = time.monotonic() + 2.5
            self._sl("info", self.info_lbl, text=f"LCD THEME ({self.c_idx + 1}/{len(self.themes)}): {name}")
        if save:
            try:
                atomic_write(STATE_FILE, json.dumps({"c_idx": self.c_idx, "c_name": name}))
            except OSError:
                pass

    def set_color(self, idx: int) -> None:
        self.c_idx = idx % len(self.themes)
        self._apply_lcd_theme(save=True, toast=True)

    def cyc_color(self, step: int = 1) -> None:
        self.set_color(self.c_idx + step)

    def _show_color_menu(self, e: tk.Event) -> None:
        menu = tk.Menu(self, tearoff=0, bg="#181818", fg="#FFFFFF", activebackground="#0066FF", activeforeground="#FFFFFF")
        for idx, (name, bg, fg, _bdr) in enumerate(self.themes):
            if idx == 12:
                menu.add_separator()
            elif idx == 20:
                menu.add_separator()
            mark = "● " if idx == self.c_idx else "   "
            menu.add_command(
                label=f"{mark}{idx + 1:02d}. {name}",
                background=bg,
                foreground=fg,
                activebackground=fg,
                activeforeground=bg,
                command=lambda i=idx: self.set_color(i),
            )
        try:
            menu.tk_popup(e.x_root, e.y_root)
        finally:
            menu.grab_release()

    def _active_tree(self) -> ttk.Treeview:
        return (self.tree, self.h_tree, self.u_tree)[self.nb.index(self.nb.select())]

    def _row_matches_filter(self, vals: tuple | list, q: str) -> bool:
        if not q:
            return True
        return q in " ".join(str(x) for x in vals).lower()

    def _schedule_flt(self) -> None:
        if self._flt_job is not None:
            try:
                self.after_cancel(self._flt_job)
            except Exception:
                pass
        self._flt_job = self.after(120, self._apply_flt)

    def _apply_flt(self) -> None:
        self._flt_job = None
        q = self.flt_ent.get().strip().lower()
        tr = self._active_tree()
        hidden = self._hidden.setdefault(tr, [])
        for iid in list(hidden):
            if tr.exists(iid):
                tr.reattach(iid, "", "end")
        hidden.clear()
        if not q:
            return
        for iid in list(tr.get_children("")):
            if not self._row_matches_filter(tr.item(iid, "values"), q):
                tr.detach(iid)
                hidden.append(iid)

    def _upsert_tree_row(
        self,
        tr: ttk.Treeview,
        iid: str,
        vals: tuple,
        tag: str,
        move_top: bool,
        max_rows: int,
        on_evict=None,
    ) -> None:
        """Insert or update a Treeview row while respecting any active filter and max row cap."""
        q = self.flt_ent.get().strip().lower() if tr is self._active_tree() else ""
        hidden = self._hidden.setdefault(tr, [])
        matches = self._row_matches_filter(vals, q)

        if tr.exists(iid):
            tr.item(iid, values=vals, tags=(tag,))
            if matches:
                if iid in hidden:
                    hidden.remove(iid)
                    tr.reattach(iid, "", 0 if move_top else "end")
                elif move_top:
                    tr.move(iid, "", 0)
            else:
                if iid not in hidden:
                    tr.detach(iid)
                    hidden.append(iid)
            return

        tr.insert("", 0, iid=iid, values=vals, tags=(tag,))
        if not matches:
            tr.detach(iid)
            hidden.append(iid)

        # Enforce row cap across visible + hidden items
        vis = list(tr.get_children(""))
        total = len(vis) + len(hidden)
        while total > max_rows:
            if hidden:
                old = hidden.pop()
            elif vis:
                old = vis.pop()
            else:
                break
            if tr.exists(old):
                tr.delete(old)
            if on_evict is not None:
                on_evict(old)
            total -= 1

    def _tgt(self) -> str:
        return str(self.tree.selection()[0]) if self.tree.selection() else (self.order[-1] if self.order else "")

    def edit_night(self) -> None:
        if self._fav_win is not None and self._fav_win.winfo_exists():
            self._fav_win.lift()
            self._fav_win.focus_force()
            return
        self.agencies = load_tsv(self.tsv_file)
        NIGHT_FILE.touch(exist_ok=True)
        cur = {
            tok[0]
            for ln in NIGHT_FILE.read_text(encoding="utf-8", errors="ignore").splitlines()
            if (tok := ln.split("#", 1)[0].strip().split()) and tok[0].isdigit()
        }
        win = tk.Toplevel(self)
        self._fav_win = win
        win.title("Favorites — Pick Favorite Talkgroups")
        win.geometry("620x560")
        win.configure(bg="#161616")
        win.transient(self)
        win.grab_set()

        top = tk.Frame(win, bg="#161616")
        top.pack(fill=tk.X, padx=10, pady=8)
        tk.Label(top, text="Search:", fg="#FFF", bg="#161616", font=("sans-serif", 11, "bold")).pack(side=tk.LEFT)
        q_var = tk.StringVar()
        ent = tk.Entry(top, textvariable=q_var, font=("sans-serif", 11), bg="#222", fg="#FFF", insertbackground="#FFF")
        ent.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=6)
        cnt_lbl = tk.Label(top, text="Selected: 0", fg="#39FF14", bg="#161616", font=("monospace", 11, "bold"))
        cnt_lbl.pack(side=tk.RIGHT, padx=4)

        mid = tk.Frame(win, bg="#111")
        mid.pack(fill=tk.BOTH, expand=True, padx=10, pady=4)
        cv = tk.Canvas(mid, bg="#111", highlightthickness=0)
        sb = tk.Scrollbar(mid, orient="vertical", command=cv.yview)
        box = tk.Frame(cv, bg="#111")
        box.bind("<Configure>", lambda _e: cv.configure(scrollregion=cv.bbox("all")))
        cv.create_window((0, 0), window=box, anchor="nw")
        cv.configure(yscrollcommand=sb.set)
        cv.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)

        win.bind("<Button-4>", lambda _e: cv.yview_scroll(-3, "units"))
        win.bind("<Button-5>", lambda _e: cv.yview_scroll(3, "units"))
        win.bind("<MouseWheel>", lambda e: cv.yview_scroll(int(-1 * (e.delta / 120)), "units"))
        win.bind("<Escape>", lambda _e: win.destroy())

        items = sorted(self.agencies.items(), key=lambda kv: (kv[0] not in cur, kv[1].lower()))
        vars_m = {tg: tk.BooleanVar(value=(tg in cur)) for tg, _ in items}
        shown: list[str] = []

        def upd_cnt(*_a) -> None:
            cnt_lbl.config(text=f"Selected: {sum(v.get() for v in vars_m.values())}")

        # Create checkbuttons once and toggle visibility on search (fast & low memory)
        widgets: list[tuple[str, str, tk.Checkbutton]] = []
        if not items:
            tk.Label(
                box,
                text=f"{self.tsv_file.name} is empty! Add talkgroups first.",
                fg="#FF6666",
                bg="#111",
                font=("sans-serif", 11, "bold"),
            ).pack(padx=12, pady=20)
        else:
            for tg, nm in items:
                cb = tk.Checkbutton(
                    box,
                    text=f"{tg:<7}  {nm}",
                    variable=vars_m[tg],
                    command=upd_cnt,
                    anchor="w",
                    bg="#111",
                    fg="#FFF",
                    selectcolor="#0055AA",
                    activebackground="#222",
                    activeforeground="#FFF",
                    font=("monospace", 11),
                )
                widgets.append((tg, f"{tg} {nm}".lower(), cb))

        def draw(*_a) -> None:
            shown.clear()
            f = q_var.get().strip().lower()
            for tg, hay, cb in widgets:
                if not f or f in hay:
                    shown.append(tg)
                    if not cb.winfo_ismapped():
                        cb.pack(fill=tk.X, padx=6, pady=1)
                else:
                    if cb.winfo_ismapped():
                        cb.pack_forget()
            cv.yview_moveto(0)
            upd_cnt()

        def save(activate: bool) -> None:
            sel = [(tg, nm) for tg, nm in items if vars_m[tg].get()]
            body = "# Favorite Talkgroups (managed by LinScan-OP25)\n" + "".join(f"{tg}\t# {nm}\n" for tg, nm in sel)
            try:
                atomic_write(NIGHT_FILE, body)
                if activate and sel:
                    atomic_write(self.white_file, "\n".join(tg for tg, _ in sel) + "\n")
                    self.night_on, self.hold_on, self.hold_tg = True, False, ""
                    self.h_btn.config(text="[H] HOLD TG", bg="#111")
                    self.n_btn.config(text=f"[F] FAVS ({len(sel)})", bg="#003366")
                    if self.eng.op25_hold_tgid:
                        self.eng.send_http("hold", 0)
                    self.eng.send_http("reload", 0)
                elif self.night_on:
                    atomic_write(self.white_file, ("\n".join(tg for tg, _ in sel) + "\n") if sel else "")
                    if not sel:
                        self.night_on = False
                        self.n_btn.config(text="[F] FAVORITES", bg="#111")
                    else:
                        self.n_btn.config(text=f"[F] FAVS ({len(sel)})", bg="#003366")
                    self.eng.send_http("reload", 0)
            except OSError as exc:
                messagebox.showerror("Save Failed", f"Could not write favorites/whitelist:\n{exc}", parent=win)
                return
            win.destroy()

        q_var.trace_add("write", draw)
        bot = tk.Frame(win, bg="#161616")
        bot.pack(fill=tk.X, padx=10, pady=8)
        b = {"font": ("sans-serif", 10, "bold"), "bg": "#111", "bd": 1, "height": 2}
        tk.Button(
            bot,
            text="SEL VISIBLE",
            fg="#00FFFF",
            command=lambda: ([vars_m[t].set(True) for t in shown], upd_cnt()),
            **b,
        ).pack(side=tk.LEFT, padx=2, expand=True, fill=tk.X)
        tk.Button(
            bot,
            text="CLEAR ALL",
            fg="#FFFF66",
            command=lambda: ([v.set(False) for v in vars_m.values()], upd_cnt()),
            **b,
        ).pack(side=tk.LEFT, padx=2, expand=True, fill=tk.X)
        tk.Button(bot, text="SAVE ONLY", fg="#FFF", command=lambda: save(False), **b).pack(
            side=tk.LEFT, padx=2, expand=True, fill=tk.X
        )
        tk.Button(bot, text="SAVE & FAVS ON", fg="#39FF14", command=lambda: save(True), **b).pack(
            side=tk.LEFT, padx=2, expand=True, fill=tk.X
        )
        tk.Button(bot, text="CANCEL", fg="#FF6666", command=win.destroy, **b).pack(
            side=tk.LEFT, padx=2, expand=True, fill=tk.X
        )
        draw()
        ent.focus_set()

    def toggle_night(self) -> None:
        try:
            NIGHT_FILE.touch(exist_ok=True)
        except OSError:
            pass
        if not self.night_on:
            ids: list[str] = []
            for ln in NIGHT_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
                tok = ln.split("#", 1)[0].strip().split()
                if tok and tok[0].isdigit():
                    ids.append(f"{tok[0]}\t{tok[1]}" if len(tok) > 1 and tok[1].isdigit() else tok[0])
            if not ids:
                self.edit_night()
                return
            try:
                atomic_write(self.white_file, "\n".join(ids) + "\n")
            except OSError:
                return
            self.night_on, self.hold_on, self.hold_tg = True, False, ""
            self.h_btn.config(text="[H] HOLD TG", bg="#111")
            self.n_btn.config(text=f"[F] FAVS ({len(ids)})", bg="#003366")
            if self.eng.op25_hold_tgid:
                self.eng.send_http("hold", 0)
        else:
            try:
                atomic_write(self.white_file, "")
            except OSError:
                return
            self.night_on, self.hold_on, self.hold_tg = False, False, ""
            self.n_btn.config(text="[F] FAVORITES", bg="#111")
        self.eng.send_http("reload", 0)

    def toggle_hold(self, tg: str = "") -> None:
        if not self.hold_on or (tg and tg != self.hold_tg):
            t = tg or self._tgt()
            if not t or not str(t).isdigit():
                return
            t_s = str(t)
            try:
                atomic_write(self.white_file, f"{t_s}\n")
            except OSError:
                return
            self.hold_tg = t_s
            self.hold_on = True
            self.night_on = False
            self.eng.send_http("reload", 0)
            self.eng.send_http("hold", int(self.hold_tg))
            self.n_btn.config(text="[F] FAVORITES", bg="#111")
            self.h_btn.config(text=f"[H] HOLDING: {self.hold_tg}", bg="#990000")
        else:
            try:
                atomic_write(self.white_file, "")
            except OSError:
                return
            self.hold_on = False
            self.hold_tg = ""
            if self.eng.op25_hold_tgid:
                self.eng.send_http("hold", 0)
            self.eng.send_http("reload", 0)
            self.h_btn.config(text="[H] HOLD TG", bg="#111")

    def temp_skip(self) -> None:
        self.eng.send_http("skip", 0)

    def skip_tg(self, tg: str = "") -> None:
        t = tg or self._tgt()
        if t and str(t).isdigit():
            t_s = str(t)
            cur = (
                [x.strip() for x in self.black_file.read_text(errors="ignore").splitlines() if x.strip()]
                if self.black_file.exists()
                else []
            )
            cur_ids = {x.split()[0] for x in cur}
            if t_s not in cur_ids:
                cur.append(t_s)
                try:
                    atomic_write(self.black_file, "\n".join(cur) + "\n")
                except OSError:
                    return
            # Avoid deadlocking OP25 by releasing Hold if locking out the held talkgroup
            if self.hold_on and self.hold_tg == t_s:
                try:
                    atomic_write(self.white_file, "")
                except OSError:
                    pass
                self.hold_on = False
                self.hold_tg = ""
                self.h_btn.config(text="[H] HOLD TG", bg="#111")
                if self.eng.op25_hold_tgid:
                    self.eng.send_http("hold", 0)
                self.eng.send_http("reload", 0)
            self.eng.send_http("lockout", int(t_s))
            self._sk = self._count_skips()

    def clr_skips(self) -> None:
        try:
            atomic_write(self.black_file, "")
        except OSError:
            return
        self._sk = 0
        self.eng.send_http("reload", 0)

    def reload_files(self) -> None:
        self.agencies = load_tsv(self.tsv_file)
        self.rids = load_tsv(self.rid_file)
        self._sk = self._count_skips()
        for tg in list(self.counts.keys()):
            if self.tree.exists(tg):
                vals = list(self.tree.item(tg, "values"))
                ag = self.agencies.get(tg, f"Unknown ({tg})")
                tag, dep = classify_dept(ag)
                vals[2] = dep
                vals[3] = ag
                raw_u = self.uids.get(tg, "---")
                vals[6] = self.rids.get(raw_u, raw_u)
                self.tree.item(tg, values=vals, tags=(tag,))
        for cid, raw_u in list(self._call_uid.items()):
            if self.h_tree.exists(cid):
                vals = list(self.h_tree.item(cid, "values"))
                tg = str(vals[5]) if len(vals) > 5 else ""
                if tg:
                    ag = self.agencies.get(tg, f"Unknown ({tg})")
                    tag, dep = classify_dept(ag)
                    if vals[2].startswith("EMERGENCY // "):
                        tag = "emerg"
                        dep = f"EMERGENCY // {dep}"
                    vals[2] = dep
                    vals[3] = ag
                else:
                    tag = self.h_tree.item(cid, "tags")[0] if self.h_tree.item(cid, "tags") else "other"
                vals[6] = self.rids.get(raw_u, raw_u)
                self.h_tree.item(cid, values=vals, tags=(tag,))
        for raw_u in list(self.u_cnt.keys()):
            if self.u_tree.exists(raw_u):
                vals = list(self.u_tree.item(raw_u, "values"))
                vals[2] = self.rids.get(raw_u, "(Double-Click to Tag)")
                self.u_tree.item(raw_u, values=vals)
        self.eng.send_http("reload", 0)

    def clr_log(self) -> None:
        self.cui.clear()
        for tr in (self.tree, self.h_tree, self.u_tree):
            for iid in list(self._hidden.get(tr, [])):
                if tr.exists(iid):
                    tr.delete(iid)
            self._hidden[tr] = []
            for iid in tr.get_children(""):
                tr.delete(iid)
        for d in (
            self.counts,
            self.times,
            self.freqs,
            self.uids,
            self.tots,
            self.u_cnt,
            self._call_last_mono,
            self._call_start_mono,
            self._call_cid,
            self._call_uid,
            self._call_seen_uids,
        ):
            d.clear()
        self.order.clear()
        self.total_calls = 0

    def exp_csv(self) -> None:
        tab_idx = self.nb.index(self.nb.select())
        names = ("LinScan_OP25_Summary.csv", "LinScan_OP25_History.csv", "LinScan_OP25_UIDs.csv")
        tr = (self.tree, self.h_tree, self.u_tree)[tab_idx]
        headers = [tx for _, tx, _ in self._tab_cols[tab_idx]]
        out = filedialog.asksaveasfilename(defaultextension=".csv", initialfile=names[tab_idx])
        if not out:
            return
        try:
            with open(out, "w", newline="", encoding="utf-8") as fp:
                w = csv.writer(fp)
                w.writerow(headers)
                for r in tr.get_children(""):
                    w.writerow(tr.item(r, "values"))
        except OSError as exc:
            messagebox.showerror("Export Failed", f"Could not write CSV:\n{exc}", parent=self)

    def _on_key(self, e: tk.Event) -> None:
        # Never hijack keys from modal child dialogs, text inputs, or Ctrl/Alt shortcuts
        try:
            if e.widget.winfo_toplevel() is not self:
                return
        except Exception:
            return
        if isinstance(e.widget, (tk.Entry, ttk.Entry, tk.Text)):
            return
        if getattr(e, "state", 0) & 0xC:  # Control or Alt pressed
            return
        raw_ch = e.char or ""
        if raw_ch == "B":
            self.cyc_color(-1)
            return
        k = raw_ch.lower()
        acts = {
            "h": self.toggle_hold,
            "f": self.toggle_night,
            "n": self.toggle_night,
            "e": self.edit_night,
            "s": self.temp_skip,
            "x": self.skip_tg,
            "c": self.clr_skips,
            "r": self.reload_files,
            "l": self.clr_log,
            "b": self.cyc_color,
            "q": self.on_quit,
        }
        if k in acts:
            acts[k]()

    def _evict_sum(self, old_tg: str) -> None:
        for d in (
            self.counts,
            self.times,
            self.freqs,
            self.uids,
            self.tots,
            self._call_last_mono,
            self._call_start_mono,
            self._call_cid,
        ):
            d.pop(old_tg, None)
        if old_tg in self.order:
            self.order.remove(old_tg)

    def _evict_hist(self, old_cid: str) -> None:
        self.cui.drop(old_cid)
        self._call_uid.pop(old_cid, None)
        self._call_seen_uids.pop(old_cid, None)

    def _parse(self, ln: str, now_mono: float | None = None) -> None:
        if ln.startswith("CLIP|"):
            self.cui.on_clip(ln)
            return

        event_uid = ""
        event_freq = ""
        event_emerg = False
        event_srctag = ""
        if ln.startswith("HTTP|"):
            parts = ln.split("|")
            if len(parts) < 5:
                return
            _, lt, tg, fq, u = parts[:5]
            if not tg.isdigit():
                return
            if fq:
                event_freq = fmt_freq(fq, self.default_cc_mhz)
            if u and u != "0":
                event_uid = u
            if len(parts) >= 6:
                event_emerg = parts[5] == "1"
            if len(parts) >= 7:
                event_srctag = parts[6].strip()
        else:
            m = VOICE_RE.search(ln)
            if not m:
                return
            lt, tg = m.group(1), m.group(2)
            fm, um = FREQ_RE.search(ln), UID_RE.search(ln)
            if fm:
                event_freq = fmt_freq(fm.group(1), self.default_cc_mhz)
            if um and um.group(1) != "0":
                event_uid = um.group(1)

        if event_uid and event_srctag and event_uid not in self.rids:
            self.rids[event_uid] = event_srctag

        now_m = time.monotonic() if now_mono is None else now_mono
        prev_m = self._call_last_mono.get(tg)
        dt_m = (now_m - prev_m) if prev_m is not None else (CALL_GAP_SEC + 1.0)
        new_c = prev_m is None or dt_m > CALL_GAP_SEC

        if new_c:
            self.counts[tg] = self.counts.get(tg, 0) + 1
            self.total_calls += 1
            self.seq += 1
            cid = f"c_{self.seq}"
            self._call_cid[tg] = cid
            self._call_start_mono[tg] = now_m
            self._call_uid[cid] = event_uid or "---"
            self._call_seen_uids[cid] = set()
        else:
            cid = self._call_cid[tg]
            if dt_m > 0:
                self.tots[tg] = self.tots.get(tg, 0.0) + dt_m
            if event_uid:
                self._call_uid[cid] = event_uid

        self._call_last_mono[tg] = now_m
        self.times[tg] = fmt_12hr(lt)
        if event_freq:
            self.freqs[tg] = event_freq
        if event_uid:
            self.uids[tg] = event_uid

        if tg in self.order:
            self.order.remove(tg)
        self.order.append(tg)
        self.last_v = now_m
        self.active_tg = tg

        ag = self.agencies.get(tg, f"Unknown ({tg})")
        tag, dep = classify_dept(ag)
        if event_emerg:
            tag = "emerg"
            dep = f"EMERGENCY // {dep}"

        tot_s = int(round(self.tots.get(tg, 0.0)))
        tot_dur = f"{tot_s // 60:02d}:{tot_s % 60:02d}"
        call_s = max(0, int(round(now_m - self._call_start_mono.get(tg, now_m))))
        call_dur = f"{call_s // 60:02d}:{call_s % 60:02d}"

        sum_raw_u = self.uids.get(tg, "---")
        sum_uid = self.rids.get(sum_raw_u, sum_raw_u)
        call_raw_u = self._call_uid.get(cid, "---")
        call_uid = self.rids.get(call_raw_u, call_raw_u)

        def_frq = f"{self.default_cc_mhz} MHz" if self.default_cc_mhz != "---" else "---"
        frq = self.freqs.get(tg, def_frq)
        cnt = str(self.counts[tg])

        vals = (self.times[tg], self.sysname, dep, ag, frq, tg, sum_uid, cnt, tot_dur)
        self._upsert_tree_row(self.tree, tg, vals, tag, move_top=True, max_rows=MAX_SUM_ROWS, on_evict=self._evict_sum)

        clip_lbl = self.cui.on_call(cid, tg, ag, tag)
        nac_disp = self.eng.live_nac or self.cfg_info["nac"]
        h_vals = (
            self.times[tg],
            f"{self.sysname} (NAC {nac_disp})",
            dep,
            ag,
            frq,
            tg,
            call_uid,
            f"#{self.total_calls}" if new_c else (self.h_tree.set(cid, "hits") if self.h_tree.exists(cid) else f"#{self.total_calls}"),
            call_dur,
            clip_lbl,
        )
        self._upsert_tree_row(self.h_tree, cid, h_vals, tag, move_top=False, max_rows=MAX_HIST_ROWS, on_evict=self._evict_hist)

        if call_raw_u != "---":
            seen = self._call_seen_uids.setdefault(cid, set())
            if call_raw_u not in seen:
                seen.add(call_raw_u)
                self.u_cnt[call_raw_u] = self.u_cnt.get(call_raw_u, 0) + 1
            u_vals = (
                self.times[tg],
                call_raw_u,
                self.rids.get(call_raw_u, "(Double-Click to Tag)"),
                tg,
                ag,
                dep,
                str(self.u_cnt.get(call_raw_u, 1)),
            )
            self._upsert_tree_row(
                self.u_tree,
                call_raw_u,
                u_vals,
                tag,
                move_top=True,
                max_rows=MAX_UID_ROWS,
                on_evict=lambda old_u: self.u_cnt.pop(old_u, None),
            )

        self._sc("dep", self.l_dep, text=dep)
        self._sc("tag", self.l_tag, text=ag[:36])
        self._sc("met", self.l_met, text=f"TGID: {tg:<7}  UID: {call_uid:<12}  FREQ: {frq}  HITS: #{cnt}")

    def _count_skips(self) -> int:
        if not self.black_file.exists():
            return 0
        return sum(1 for x in self.black_file.read_text(errors="ignore").splitlines() if x.strip())

    def _sc(self, key: str, item: int, **kw) -> None:
        val = tuple(sorted(kw.items()))
        if self._ui_c.get(key) != val:
            self._ui_c[key] = val
            self.lcd.itemconfig(item, **kw)

    def _sl(self, key: str, lbl: tk.Label, **kw) -> None:
        val = tuple(sorted(kw.items()))
        if self._ui_c.get(key) != val:
            self._ui_c[key] = val
            lbl.config(**kw)

    def _sync_lcd(self, act: bool) -> None:
        rate = self.eng.tsbk_rate
        err = self.eng.err_hz
        fg = self.themes[self.c_idx][2]
        if act:
            aerr = abs(err)
            if aerr <= 150:
                lvl = 6
            elif aerr <= 300:
                lvl = 5
            elif aerr <= 500:
                lvl = 4
            elif aerr <= 800:
                lvl = 3
            elif aerr <= 1200:
                lvl = 2
            else:
                lvl = 1
        else:
            lvl = 0
        for i, b in enumerate(self.s_bars):
            self._sc(f"b{i}", b, fill=fg if i < lvl else "")
        enc = " [ENC]" if self.eng.enc and act else ""
        emg = " [EMERG]" if self.eng.emerg and act else ""
        slot = f" [S{self.eng.live_tdma + 1}]" if (act and self.eng.live_tdma in (0, 1)) else ""
        if not self.eng.http_ok:
            sig = "SIGNAL: OP25 RESTARTING..."
        elif self.eng.cc_stalled:
            sig = "SIGNAL: CC STALL — RESTARTING..."
        elif act:
            sig = f"RX ACTIVE | ERR: {err:+d}Hz{slot}{enc}{emg}"
        elif rate > 0:
            sig = f"CC LOCK: {rate:.0f} TSBK/s | ERR: {err:+d}Hz"
        else:
            sig = "SIGNAL: NO CC LOCK"
        self._sc("sig", self.l_sig, text=sig)

    def _poll(self) -> None:
        if self._quitting:
            return
        try:
            self._poll_tick()
        except Exception:
            pass
        finally:
            if not self._quitting:
                try:
                    if self.winfo_exists():
                        self.after(100, self._poll)
                except tk.TclError:
                    pass

    def _poll_tick(self) -> None:
        drained = 0
        while drained < 100:
            try:
                ln = self.msg_q.get_nowait()
            except queue.Empty:
                break
            drained += 1
            try:
                self._parse(ln)
            except Exception:
                pass

        now_m = time.monotonic()
        self._sc("clk", self.l_clk, text=datetime.datetime.now().strftime("%Y-%m-%d %I:%M:%S %p"))
        self._sc(
            "sys",
            self.l_sys,
            text=f"{self.sysname} | NAC: {self.eng.live_nac} | WACN: {self.eng.live_wacn} | SYSID: {self.eng.live_sysid}",
        )
        cc_mhz = f"{self.eng.live_cc_hz / 1e6:.4f}" if self.eng.live_cc_hz else self.default_cc_mhz
        cc_disp = f"{cc_mhz} MHz" if cc_mhz != "---" else "---"
        site_part = f" | {self.eng.live_site}" if self.eng.live_site else ""
        rst = self.eng.restarts
        self._sc(
            "tow",
            self.l_tow,
            text=f"CONTROL CH: {cc_disp}{site_part} | TSBKs: {self.eng.tsbks}" + (f" | RST: {rst}" if rst else ""),
        )

        if now_m >= self._theme_toast_until:
            if not self.eng.has_ffmpeg:
                rec_s = "NO FFMPEG"
            elif self.eng.rec_ok:
                rec_s = "● ISO" if self.eng.audio_iso else "● LIVE"
            else:
                rec_s = "⚠ RESTARTING"
            self._sl("info", self.info_lbl, text=f"CALLS: {self.total_calls} | LOCKS: {self._sk} | REC: {rec_s}")

        dt = (now_m - self.last_v) if self.last_v > 0.0 else (VOICE_ACTIVE_HOLD_SEC + 1.0)
        act = dt <= VOICE_ACTIVE_HOLD_SEC
        self.cui.tick(act)
        self._sync_lcd(act)

        if not act:
            if self.hold_on and self.hold_tg:
                ag = self.agencies.get(self.hold_tg, f"TG {self.hold_tg}")
                _tag, dep = classify_dept(ag)
                self._sc("dep", self.l_dep, text=dep)
                self._sc("tag", self.l_tag, text=f"HOLD: {ag}"[:36])
                self._sc("met", self.l_met, text=f"TGID: {self.hold_tg:<7}  UID: (---)    FREQ: {cc_disp}")
            else:
                self._sc("dep", self.l_dep, text=self.sysname)
                self._sc("tag", self.l_tag, text="ID Scanning (Favorites)..." if self.night_on else "ID Scanning...")
                self._sc("met", self.l_met, text=f"TGID: -----    UID: (---)    FREQ: {cc_disp}")

        if act:
            st_tx, st_fg = ("- EMERGENCY -" if self.eng.emerg else "- VOICE ACTIVE -"), "#FF3333"
        elif self.hold_on:
            st_tx, st_fg = "- HOLDING -", "#FFFF00"
        elif self.night_on:
            st_tx, st_fg = "- FAVORITES -", "#00FFFF"
        else:
            st_tx, st_fg = "- SCANNING -", "#39FF14"
        self._sl("st", self.st_lbl, text=st_tx, fg=st_fg)

    def on_quit(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        try:
            self.cui.stop(silent=True)
        except Exception:
            pass
        try:
            self.eng.shutdown()
        except Exception:
            pass
        try:
            self.destroy()
        except tk.TclError:
            pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="LinScan-OP25 Virtual Scanner & Activity Logger for Boatbod OP25")
    parser.add_argument("cfg", nargs="?", default=DEFAULT_CFG, help=f"OP25 multi_rx.py JSON config filename (default: {DEFAULT_CFG})")
    parser.add_argument("--test", action="store_true", help="Run startup pre-test diagnostics and exit")
    args = parser.parse_args(argv)

    if args.test:
        return 0 if run_pretest(args.cfg) else 1

    run_pretest(args.cfg)
    app = LinScanApp(args.cfg)
    atexit.register(app.eng.shutdown)

    def _sig_handler(_signum, _frame) -> None:
        try:
            app.after_idle(app.on_quit)
        except Exception:
            app.eng.shutdown()
            sys.exit(0)

    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)
    app.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())

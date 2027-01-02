#!/usr/bin/env python3
"""Comprehensive headless automated test suite for LinScan-OP25 & linscan_op25_audio."""

from __future__ import annotations

import array
import http.server
import json
import math
import queue
import re
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import linscan_op25 as app_mod
import linscan_op25_audio as audio_mod


def _hex_to_rgb(h: str) -> tuple[int, int, int]:
    h = h.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _rel_luminance(rgb: tuple[int, int, int]) -> float:
    def _chan(c: int) -> float:
        s = c / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * _chan(r) + 0.7152 * _chan(g) + 0.0722 * _chan(b)


def _contrast_ratio(bg: str, fg: str) -> float:
    l1 = _rel_luminance(_hex_to_rgb(bg))
    l2 = _rel_luminance(_hex_to_rgb(fg))
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


class FakeTreeview:
    """In-memory stand-in for ttk.Treeview supporting attach/detach, tags, values, and sorting."""

    def __init__(self, cols: list[str]) -> None:
        self.cols = cols
        self._items: dict[str, dict] = {}
        self._attached: list[str] = []
        self._sel: list[str] = []

    def exists(self, iid: str) -> bool:
        return iid in self._items

    def insert(self, _parent: str, index, iid: str, values=(), tags=()) -> str:
        self._items[iid] = {"values": list(values), "tags": tuple(tags)}
        if index == 0:
            self._attached.insert(0, iid)
        else:
            self._attached.append(iid)
        return iid

    def item(self, iid: str, option: str | None = None, **kw):
        rec = self._items[iid]
        if kw:
            if "values" in kw:
                rec["values"] = list(kw["values"])
            if "tags" in kw:
                rec["tags"] = tuple(kw["tags"])
            return None
        if option == "values":
            return tuple(rec["values"])
        if option == "tags":
            return rec["tags"]
        return dict(rec)

    def set(self, iid: str, col: str, val=None):
        idx = self.cols.index(col)
        if val is None:
            return self._items[iid]["values"][idx]
        self._items[iid]["values"][idx] = val
        return None

    def get_children(self, _parent: str = "") -> tuple[str, ...]:
        return tuple(self._attached)

    def move(self, iid: str, _parent: str, index: int) -> None:
        if iid in self._attached:
            self._attached.remove(iid)
        self._attached.insert(index, iid)

    def detach(self, iid: str) -> None:
        if iid in self._attached:
            self._attached.remove(iid)

    def reattach(self, iid: str, _parent: str, index) -> None:
        if iid in self._attached:
            self._attached.remove(iid)
        if index == 0:
            self._attached.insert(0, iid)
        else:
            self._attached.append(iid)

    def delete(self, iid: str) -> None:
        self._items.pop(iid, None)
        if iid in self._attached:
            self._attached.remove(iid)
        if iid in self._sel:
            self._sel.remove(iid)

    def selection(self) -> tuple[str, ...]:
        return tuple(self._sel)

    def selection_set(self, items) -> None:
        self._sel = list(items)

    def see(self, _iid: str) -> None:
        pass

    def tag_configure(self, *_a, **_kw) -> None:
        pass

    def bind(self, *_a, **_kw) -> None:
        pass


class FakeCanvas:
    def __init__(self) -> None:
        self.cfg: dict = {}
        self.items: dict[int, dict] = {}
        self._next_id = 1

    def config(self, **kw) -> None:
        self.cfg.update(kw)

    def create_item(self, **kw) -> int:
        i = self._next_id
        self._next_id += 1
        self.items[i] = dict(kw)
        return i

    def itemconfig(self, item: int, **kw) -> None:
        self.items.setdefault(item, {}).update(kw)


class FakeWidget:
    def __init__(self, text: str = "") -> None:
        self.cfg: dict = {"text": text}
        self._val = text

    def config(self, **kw) -> None:
        self.cfg.update(kw)

    def get(self) -> str:
        return self._val

    def set_text(self, s: str) -> None:
        self._val = s

    def winfo_exists(self) -> bool:
        return True


class FakeNotebook:
    def __init__(self) -> None:
        self._idx = 0

    def select(self, idx: int | None = None) -> int:
        if idx is not None:
            self._idx = idx
        return self._idx

    def index(self, tab_id: int) -> int:
        return tab_id


class TestCoreHelpersAndThemes(unittest.TestCase):
    def test_lcd_themes_count_uniqueness_and_contrast(self) -> None:
        self.assertGreaterEqual(len(app_mod.LCD_THEMES), 24)
        orig_bgs = [
            "#39FF14", "#FFA500", "#00FFFF", "#FFD700", "#87CEFA", "#FF7F7F",
            "#98FB98", "#DDA0DD", "#D4E157", "#FFB6C1", "#F5F5F5", "#C0C0C0",
        ]
        self.assertEqual([t[1] for t in app_mod.LCD_THEMES[:12]], orig_bgs)

        names = [t[0] for t in app_mod.LCD_THEMES]
        self.assertEqual(len(names), len(set(names)), "Duplicate LCD theme names found")

        hex_re = re.compile(r"^#[0-9A-Fa-f]{6}$")
        for name, bg, fg, bdr in app_mod.LCD_THEMES:
            for col in (bg, fg, bdr):
                self.assertRegex(col, hex_re, f"Invalid hex color {col} in {name}")
            ratio = _contrast_ratio(bg, fg)
            self.assertGreaterEqual(
                ratio,
                4.5,
                f"LCD theme '{name}' ({bg} / {fg}) has low WCAG contrast ratio {ratio:.2f}",
            )

    def test_natural_sort_key(self) -> None:
        times = ["11:59:59 PM", "12:00:01 AM", "2:00:00 AM", "10:00:00 AM", "12:00:00 PM", "1:05:12 PM"]
        self.assertEqual(
            sorted(times, key=app_mod._skey),
            ["12:00:01 AM", "2:00:00 AM", "10:00:00 AM", "12:00:00 PM", "1:05:12 PM", "11:59:59 PM"],
        )
        freqs = ["853.9000 MHz", "851.1250 MHz", "774.2812 MHz"]
        self.assertEqual(
            sorted(freqs, key=app_mod._skey),
            ["774.2812 MHz", "851.1250 MHz", "853.9000 MHz"],
        )
        calls = ["#10", "#2", "#1", "#100"]
        self.assertEqual(sorted(calls, key=app_mod._skey), ["#1", "#2", "#10", "#100"])
        clips = ["▶ 1:05", "▶ 0:09", "▶ 0:42", "—"]
        self.assertEqual(sorted(clips, key=app_mod._skey), ["▶ 0:09", "▶ 0:42", "▶ 1:05", "—"])

    def test_fmt_12hr_and_freq(self) -> None:
        self.assertEqual(app_mod.fmt_12hr("00:05:09"), "12:05:09 AM")
        self.assertEqual(app_mod.fmt_12hr("12:00:00"), "12:00:00 PM")
        self.assertEqual(app_mod.fmt_12hr("15:30:45"), "3:30:45 PM")
        self.assertEqual(app_mod.fmt_freq("851012500"), "851.0125 MHz")
        self.assertEqual(app_mod.fmt_freq("851.012500"), "851.0125 MHz")
        self.assertEqual(app_mod.fmt_freq(851512500.0), "851.5125 MHz")
        self.assertEqual(app_mod.fmt_freq(""), "---")

    def test_classify_dept_and_example_tsv(self) -> None:
        self.assertEqual(app_mod.classify_dept("County Police Dispatch")[0], "law")
        self.assertEqual(app_mod.classify_dept("County Fire Dispatch")[0], "fire")
        self.assertEqual(app_mod.classify_dept("State Parks / Conservation")[0], "dnr")
        self.assertEqual(app_mod.classify_dept("Unknown (2104)")[0], "other")
        self.assertEqual(app_mod.classify_dept("Public Works / Roads")[0], "other")

        tags = app_mod.load_tsv(ROOT / "talkgroups.example.tsv")
        self.assertGreaterEqual(len(tags), 5)
        self.assertEqual(tags.get("1001"), "County Police Dispatch")
        self.assertEqual(tags.get("2001"), "County Fire Dispatch")

    def test_load_op25_config(self) -> None:
        cfg = app_mod.load_op25_config("config.example.json")
        self.assertEqual(cfg["url"], "http://127.0.0.1:8081")
        self.assertEqual(cfg["sysname"], "Local P25 System")
        self.assertEqual(cfg["sdr_args"], "rtl=0")
        self.assertEqual(cfg["tsv_file"].name, "talkgroups.tsv")
        self.assertEqual(cfg["rid_file"].name, "rids.tsv")
        self.assertEqual(cfg["nac"], "0x293")
        self.assertIn(851012500, cfg["cc_hz"])
        self.assertIn(851512500, cfg["cc_hz"])

    def test_load_op25_config_missing_file_defaults(self) -> None:
        cfg = app_mod.load_op25_config("nonexistent_system.json")
        self.assertEqual(cfg["sysname"], "P25 Trunked System")
        self.assertEqual(cfg["cc_mhz"], [])
        self.assertEqual(cfg["nac"], "---")

    def test_atomic_write(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "state.json"
            app_mod.atomic_write(p, '{"c_idx": 20}')
            self.assertEqual(p.read_text(encoding="utf-8"), '{"c_idx": 20}')
            self.assertEqual(list(Path(td).iterdir()), [p])


class TestAudioModule(unittest.TestCase):
    def _make_sine_pcm(self, dur_s: float, freq_hz: float = 800.0, amp: int = 8000) -> bytes:
        n = int(audio_mod.RATE * dur_s)
        samples = array.array(
            "h",
            (int(amp * math.sin(2.0 * math.pi * freq_hz * i / audio_mod.RATE)) for i in range(n)),
        )
        return samples.tobytes()

    def _make_silence(self, dur_s: float) -> bytes:
        return b"\x00\x00" * int(audio_mod.RATE * dur_s)

    def test_peak_and_trim_pcm(self) -> None:
        self.assertEqual(audio_mod._peak(b""), 0)
        self.assertEqual(audio_mod._peak(b"\x00"), 0)
        self.assertEqual(audio_mod._peak(array.array("h", [-1234, 500]).tobytes()), 1234)
        self.assertEqual(audio_mod.trim_pcm(self._make_silence(1.0)), (b"", 0.0))

        raw = self._make_silence(1.5) + self._make_sine_pcm(1.0) + self._make_silence(1.5)
        trimmed, dur = audio_mod.trim_pcm(raw, thresh=110, pad_s=0.3)
        self.assertGreater(len(trimmed), 0)
        self.assertAlmostEqual(dur, 1.6, delta=0.15)

    def test_clip_recorder_end_to_end_and_generation_guard(self) -> None:
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg not installed")
        with tempfile.TemporaryDirectory() as td:
            q: queue.Queue = queue.Queue()
            rec = audio_mod.CallClipRecorder(Path(td), q)
            rec.begin_call("c_1", "1001", "County Police Dispatch")
            pcm = self._make_silence(0.2) + self._make_sine_pcm(0.8) + self._make_silence(0.2)
            with rec._lock:
                rec._buf.extend(pcm)
            cid = rec.finish_call()
            self.assertEqual(cid, "c_1")

            msg = q.get(timeout=5.0)
            parts = msg.split("|", 3)
            self.assertEqual(parts[0], "CLIP")
            self.assertEqual(parts[1], "c_1")
            self.assertTrue(parts[2].startswith("▶ "), f"Unexpected clip label: {parts[2]}")
            clip_path = Path(parts[3])
            self.assertTrue(clip_path.exists())
            self.assertGreater(clip_path.stat().st_size, 300)

            rec.begin_call("c_2", "2001", "County Fire Dispatch")
            with rec._lock:
                rec._buf.extend(pcm)
            rec.finish_call()
            rec.bump_generation()
            time.sleep(0.4)
            self.assertTrue(q.empty(), "Stale clip message leaked after bump_generation()")


class _MockOP25State:
    def __init__(self) -> None:
        self.commands: list[dict] = []
        self.tsbks = 100
        self.mode = "idle"
        self.conn_count = 0


class TestOP25EngineProtocol(unittest.TestCase):
    def setUp(self) -> None:
        self.state = _MockOP25State()
        state = self.state

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args) -> None:
                pass

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                cmds = json.loads(body.decode("utf-8"))
                state.commands.extend(cmds)

                cmd_name = cmds[0].get("command") if cmds else ""
                if cmd_name == "update":
                    state.tsbks += 25
                    resp = self._build_update()
                elif cmd_name in ("hold", "reload", "skip", "lockout"):
                    resp = [{"json_type": "ok"}]
                else:
                    resp = []

                out = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def _build_update(self) -> list[dict]:
                trunk = {
                    "json_type": "trunk_update",
                    "0": {
                        "type": "p25",
                        "top_line": f"P25  System BEE00.100  Site 1.1  NAC 293  CC 851.012500  tsbks {state.tsbks}",
                        "nac": 0x293,
                        "wacn": 0xBEE00,
                        "sysid": 0x100,
                        "rxchan": 851012500,
                        "frequency_data": {
                            "851012500": {"type": "control", "counter": state.tsbks, "tgids": []},
                        },
                    },
                }
                if state.mode == "idle":
                    ch = {
                        "freq": 851012500,
                        "tgid": None,
                        "tag": "Control Channel",
                        "srcaddr": 0,
                        "encrypted": 0,
                        "hold_tgid": 0,
                        "error": -42,
                    }
                elif state.mode == "voice":
                    trunk["0"]["frequency_data"]["852000000"] = {"type": "voice", "tgids": [1001]}
                    ch = {
                        "freq": 852000000,
                        "tgid": 1001,
                        "tag": "County Police Dispatch",
                        "srcaddr": 100101,
                        "encrypted": 1,
                        "hold_tgid": 0,
                        "error": 15,
                    }
                elif state.mode == "hold_idle":
                    ch = {
                        "freq": 851012500,
                        "tgid": 1001,
                        "tag": "County Police Dispatch",
                        "srcaddr": 0,
                        "encrypted": 0,
                        "hold_tgid": 1001,
                        "error": -10,
                    }
                else:  # hold_voice
                    trunk["0"]["frequency_data"]["852125000"] = {"type": "voice", "tgids": [1001]}
                    ch = {
                        "freq": 852125000,
                        "tgid": 1001,
                        "tag": "County Police Dispatch",
                        "srcaddr": 100199,
                        "encrypted": 0,
                        "hold_tgid": 1001,
                        "error": 5,
                    }
                chan = {"json_type": "channel_update", "0": ch, "channels": ["0"]}
                return [trunk, chan]

        class ReuseServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        self.srv = ReuseServer(("127.0.0.1", 0), Handler)
        self.port = self.srv.server_address[1]
        self.srv_th = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.srv_th.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()

    def test_engine_http_update_telemetry_and_hold_filter(self) -> None:
        q: queue.Queue = queue.Queue()
        eng = app_mod.OP25Engine(q, "config.example.json")
        eng.url = f"http://127.0.0.1:{self.port}/"
        eng._http_host = "127.0.0.1"
        eng._http_port = self.port
        eng._http_path = "/"

        raw = eng._http_post_poll(b'[{"command": "update", "arg1": 0, "arg2": 0}]')
        n = eng._process_http_json(raw)
        self.assertEqual(n, 125)
        self.assertEqual(eng.err_hz, -42)
        self.assertEqual(eng.live_nac, "0x293")
        self.assertEqual(eng.live_wacn, "0xBEE00")
        self.assertEqual(eng.live_sysid, "0x100")
        self.assertEqual(eng.live_cc_hz, 851012500)
        self.assertTrue(q.empty())

        self.state.mode = "hold_idle"
        raw = eng._http_post_poll(b'[{"command": "update", "arg1": 0, "arg2": 0}]')
        eng._process_http_json(raw)
        self.assertEqual(eng.op25_hold_tgid, 1001)
        self.assertTrue(q.empty(), "Hold-mode idle on CC falsely emitted a voice call!")

        self.state.mode = "voice"
        raw = eng._http_post_poll(b'[{"command": "update", "arg1": 0, "arg2": 0}]')
        eng._process_http_json(raw)
        self.assertTrue(eng.enc)
        self.assertEqual(eng.err_hz, 15)
        msg = q.get_nowait()
        self.assertTrue(msg.startswith("HTTP|"))
        parts = msg.split("|")
        self.assertEqual(parts[2], "1001")
        self.assertEqual(parts[3], "852.000000")
        self.assertEqual(parts[4], "100101")

        self.state.mode = "hold_voice"
        raw = eng._http_post_poll(b'[{"command": "update", "arg1": 0, "arg2": 0}]')
        eng._process_http_json(raw)
        msg = q.get_nowait()
        parts = msg.split("|")
        self.assertEqual(parts[2], "1001")
        self.assertEqual(parts[3], "852.125000")
        self.assertEqual(parts[4], "100199")

        self.state.commands.clear()
        eng.send_http("reload", 0)
        eng.send_http("hold", 1001)
        time.sleep(0.25)
        cmd_seq = [(c["command"], c["arg1"]) for c in self.state.commands]
        self.assertEqual(cmd_seq, [("reload", 0), ("hold", 1001)])

        eng.shutdown()

    def test_pipe_reader_handles_voice_update_and_preempt(self) -> None:
        q: queue.Queue = queue.Queue()
        eng = app_mod.OP25Engine(q, "config.example.json")
        fake_lines = (
            "12/21/26 21:55:01.123456 [0] voice update:  tg(1001), rid(100101), freq(852.000000), slot(None), prio(3)\n"
            "12/21/26 21:55:03.654321 [0] voice preempt: tg(2001), rid(200101), freq(852.250000), slot(None), prio(1)\n"
            "12/21/26 21:55:04.000000 [0] control channel heartbeat\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", f"import sys; sys.stdout.write({fake_lines!r})"],
            stdout=subprocess.PIPE,
            text=True,
        )
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(app_mod, "APP_DIR", Path(td)):
                eng._read_op25_pipe(proc)
                proc.wait(timeout=2.0)
                self.assertEqual(q.qsize(), 2)
                self.assertIn("tg(1001)", q.get_nowait())
                self.assertIn("tg(2001)", q.get_nowait())
                logs = list(Path(td).glob("*_activity.log"))
                self.assertEqual(len(logs), 1)
                self.assertIn("voice preempt", logs[0].read_text(encoding="utf-8"))


class TestAppLogicHeadless(unittest.TestCase):
    """Tests LinScanApp call tracking, filtering, clearing, hold/fav sync, and LCD themes without X11."""

    def _make_stub_app(self, td: Path) -> app_mod.LinScanApp:
        app = object.__new__(app_mod.LinScanApp)
        app.cfg = "config.example.json"
        app.cfg_info = app_mod.load_op25_config("config.example.json")
        app.sysname = app.cfg_info["sysname"]
        app.tsv_file = ROOT / "talkgroups.example.tsv"
        app.rid_file = td / "rids.tsv"
        app.white_file = td / "white.tsv"
        app.black_file = td / "black.tsv"
        app.white_file.touch()
        app.black_file.touch()
        app.default_cc_mhz = app.cfg_info["cc_mhz"][0]
        app.agencies = app_mod.load_tsv(app.tsv_file)
        app.rids = {}
        app.msg_q = queue.Queue(maxsize=100)
        app.eng = app_mod.OP25Engine(app.msg_q, "config.example.json")
        app.eng.send_http = mock.MagicMock()

        app.counts, app.times, app.freqs, app.uids, app.tots = {}, {}, {}, {}, {}
        app.order = []
        app._call_last_mono, app._call_start_mono, app._call_cid = {}, {}, {}
        app._call_uid, app._call_seen_uids = {}, {}
        app.total_calls, app.last_v, app.active_tg, app._sk = 0, 0.0, "", 0
        app.seq, app.u_cnt = 0, {}
        app.night_on, app.hold_on, app.hold_tg = False, False, ""

        app.themes = app_mod.LCD_THEMES
        app.colors = [bg for _, bg, _, _ in app.themes]
        app.c_idx = 0
        app._theme_toast_until = 0.0
        app._ui_c = {}
        app._quitting = False

        app.lcd = FakeCanvas()
        app.l_sys = app.lcd.create_item(text="")
        app.l_tow = app.lcd.create_item(text="")
        app.l_dep = app.lcd.create_item(text="")
        app.l_tag = app.lcd.create_item(text="")
        app.l_met = app.lcd.create_item(text="")
        app.l_clk = app.lcd.create_item(text="")
        app.l_sig = app.lcd.create_item(text="")
        app.s_bars = [app.lcd.create_item(fill="", outline="#000") for _ in range(6)]
        app._lcd_text_items = (app.l_sys, app.l_tow, app.l_dep, app.l_tag, app.l_met, app.l_clk, app.l_sig)
        app.info_lbl = FakeWidget()
        app.st_lbl = FakeWidget()
        app.h_btn = FakeWidget()
        app.n_btn = FakeWidget()
        app.flt_ent = FakeWidget("")
        app.nb = FakeNotebook()

        app.tree = FakeTreeview(["time", "sys", "dept", "chan", "freq", "tgid", "uid", "hits", "dur"])
        app.h_tree = FakeTreeview(["time", "sys", "dept", "chan", "freq", "tgid", "uid", "hits", "dur", "clip"])
        app.u_tree = FakeTreeview(["time", "uid", "alias", "tgid", "chan", "dept", "hits"])
        app._hidden = {app.tree: [], app.h_tree: [], app.u_tree: []}

        cui = mock.MagicMock()
        cui.on_call.return_value = "● REC"
        app.cui = cui
        return app

    def test_monotonic_calls_per_call_duration_and_uid_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app = self._make_stub_app(Path(td))
            app._parse("HTTP|12:00:05|1001|852.000000|0", now_mono=100.0)
            app._parse("12/21/26 12:00:04.500 [0] voice update: tg(1001), rid(100101), freq(852.000000)", now_mono=102.0)
            app._parse("HTTP|12:00:08|1001|852.000000|100101", now_mono=104.0)

            self.assertEqual(app.total_calls, 1)
            self.assertEqual(app.counts["1001"], 1)
            self.assertEqual(app.u_cnt["100101"], 1)
            self.assertEqual(app.tree.set("1001", "sys"), "Local P25 System")
            self.assertEqual(app.h_tree.set("c_1", "sys"), "Local P25 System (NAC 0x293)")
            self.assertEqual(app.h_tree.set("c_1", "dur"), "00:04")
            self.assertEqual(app.tree.set("1001", "dur"), "00:04")

            app._parse("HTTP|12:00:25|1001|852.250000|0", now_mono=120.0)
            app._parse("HTTP|12:00:27|1001|852.250000|0", now_mono=122.0)

            self.assertEqual(app.total_calls, 2)
            self.assertEqual(app.counts["1001"], 2)
            self.assertEqual(app.h_tree.set("c_2", "uid"), "---")
            self.assertEqual(app.h_tree.set("c_2", "dur"), "00:02")
            self.assertEqual(app.tree.set("1001", "dur"), "00:06")

    def test_filter_and_clear_log_no_ghost_rows(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app = self._make_stub_app(Path(td))
            app._parse("HTTP|12:00:01|1001|852.000000|111", now_mono=10.0)  # Police
            app._parse("HTTP|12:00:02|2001|852.500000|222", now_mono=11.0)  # Fire

            app.flt_ent.set_text("fire")
            app._apply_flt()
            self.assertEqual(app.tree.get_children(""), ("2001",))
            self.assertEqual(app._hidden[app.tree], ["1001"])

            app._parse("HTTP|12:00:03|1001|852.000000|111", now_mono=12.0)
            self.assertEqual(app.tree.get_children(""), ("2001",))
            self.assertEqual(app._hidden[app.tree], ["1001"])

            app.clr_log()
            self.assertEqual(app.tree.get_children(""), ())
            self.assertEqual(app._hidden[app.tree], [])
            self.assertFalse(app.tree.exists("1001"))
            self.assertFalse(app.tree.exists("2001"))

    def test_hold_and_favorites_sync_and_color_cycling(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app = self._make_stub_app(Path(td))
            state_path = Path(td) / "ui_state.json"
            with mock.patch.object(app_mod, "STATE_FILE", state_path):
                app.set_color(20)
                self.assertEqual(app.lcd.cfg["bg"], "#071A0A")
                self.assertEqual(app.lcd.items[app.l_tag]["fill"], "#39FF14")
                saved = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["c_idx"], 20)
                self.assertEqual(saved["c_name"], "Night Vision Green")
                app.cyc_color(-1)
                self.assertEqual(app.c_idx, 19)

            app.toggle_hold("1001")
            self.assertTrue(app.hold_on)
            self.assertEqual(app.white_file.read_text(encoding="utf-8").strip(), "1001")
            calls = [c.args for c in app.eng.send_http.call_args_list]
            self.assertEqual(calls, [("reload", 0), ("hold", 1001)])

            app.eng.send_http.reset_mock()
            app.eng.op25_hold_tgid = 0
            app.toggle_hold()
            self.assertFalse(app.hold_on)
            self.assertEqual(app.white_file.read_text(encoding="utf-8"), "")
            self.assertEqual([c.args for c in app.eng.send_http.call_args_list], [("reload", 0)])

            app.toggle_hold("1001")
            app.eng.send_http.reset_mock()
            app.eng.op25_hold_tgid = 1001
            app.toggle_hold()
            self.assertEqual([c.args for c in app.eng.send_http.call_args_list], [("hold", 0), ("reload", 0)])

    def test_sync_lcd_dark_theme_bars_and_hotkeys_and_skips(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app = self._make_stub_app(Path(td))
            state_path = Path(td) / "ui_state.json"
            with mock.patch.object(app_mod, "STATE_FILE", state_path):
                app.set_color(20)
            app.eng.tsbk_rate = 38.0
            app.eng.err_hz = -12
            app.eng.enc = True
            app.eng.http_ok = True

            app._sync_lcd(act=False)
            for b in app.s_bars:
                self.assertEqual(app.lcd.items[b]["fill"], "")
            self.assertIn("CC LOCK: 38 TSBK/s", app.lcd.items[app.l_sig]["text"])

            app._sync_lcd(act=True)
            for b in app.s_bars:
                self.assertEqual(app.lcd.items[b]["fill"], "#39FF14")
            self.assertIn("RX ACTIVE", app.lcd.items[app.l_sig]["text"])
            self.assertIn("[ENC]", app.lcd.items[app.l_sig]["text"])

            app.eng.err_hz = 450
            app._sync_lcd(act=True)
            fills = [app.lcd.items[b]["fill"] for b in app.s_bars]
            self.assertEqual(fills, ["#39FF14"] * 4 + [""] * 2)

            child_ev = mock.MagicMock()
            child_ev.widget.winfo_toplevel.return_value = object()
            child_ev.char = "q"
            child_ev.state = 0
            app.on_quit = mock.MagicMock()
            app._on_key(child_ev)
            app.on_quit.assert_not_called()

            ctrl_ev = mock.MagicMock()
            ctrl_ev.widget.winfo_toplevel.return_value = app
            ctrl_ev.char = "l"
            ctrl_ev.state = 0x4
            app.clr_log = mock.MagicMock()
            app._on_key(ctrl_ev)
            app.clr_log.assert_not_called()

            app.skip_tg("1001")
            app.skip_tg("1001")
            self.assertEqual(app.black_file.read_text(encoding="utf-8").splitlines(), ["1001"])
            self.assertEqual(app._sk, 1)
            app.clr_skips()
            self.assertEqual(app.black_file.read_text(encoding="utf-8"), "")
            self.assertEqual(app._sk, 0)

    def test_live_http_loop_rate_and_keepalive(self) -> None:
        state = _MockOP25State()
        reqs = []

        class KeepAliveHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args) -> None:
                pass

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                reqs.append((self.connection.fileno(), body[0]["command"]))
                state.tsbks += 10
                out = json.dumps([
                    {
                        "json_type": "trunk_update",
                        "0": {"top_line": f"P25 NAC 293 tsbks {state.tsbks}", "rxchan": 851012500},
                    },
                    {"json_type": "channel_update", "0": {"freq": 851012500, "tgid": None, "error": 7}},
                ]).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        class ReuseServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        srv = ReuseServer(("127.0.0.1", 0), KeepAliveHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            q: queue.Queue = queue.Queue()
            eng = app_mod.OP25Engine(q, "config.example.json")
            eng._http_host = "127.0.0.1"
            eng._http_port = port
            eng._http_path = "/"
            eng.voice_recent_until = time.monotonic() + 3.0
            eng._http_th = threading.Thread(target=eng._http, daemon=True)
            eng._http_th.start()
            time.sleep(1.35)
            eng.shutdown()

            self.assertGreaterEqual(len(reqs), 3)
            self.assertTrue(all(cmd == "update" for _, cmd in reqs))
            self.assertEqual(len({fd for fd, _ in reqs}), 1)
            self.assertGreater(eng.tsbks, 100)
            self.assertGreater(eng.tsbk_rate, 0.0)
            self.assertEqual(eng.err_hz, 7)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_clip_stitch_no_duplicate_overlap_and_orphan_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            q: queue.Queue = queue.Queue()
            rec = audio_mod.CallClipRecorder(Path(td), q)
            # Fill pre-roll with 10 distinct 1024-byte chunks (~320 ms)
            for i in range(10):
                rec._pre.append(bytes([i + 1]) * audio_mod.CHUNK_BYTES)
            rec.begin_call("c_9", "1001", "Police")
            # Simulate finish_call immediately followed by resume within 10ms (0 gap chunks)
            with rec._lock:
                rec._last_done = ("c_9", b"A" * 4096, time.monotonic())
                rec._cid = None
            rec.begin_call("c_9", "1001", "Police")
            # Buffer must NOT duplicate the full 10-chunk pre-roll when gap is ~0s
            self.assertLess(len(rec._buf), 4096 + 2 * audio_mod.CHUNK_BYTES)

            # ClipUI.on_clip should unlink superseded partial MP3 when same cid gets a newer file
            cui = object.__new__(audio_mod.ClipUI)
            cui.ht = FakeTreeview(["time", "clip"])
            cui.ht.insert("", 0, iid="c_9", values=("12:00:00 PM", "● REC"))
            cui.clips = {}
            cui.txt = {}
            cui.tags = {}
            cui._cur = None
            p1 = Path(td) / "part1.mp3"
            p2 = Path(td) / "full.mp3"
            p1.write_bytes(b"1111")
            p2.write_bytes(b"22222222")
            cui.on_clip(f"CLIP|c_9|▶ 0:02|{p1}")
            self.assertTrue(p1.exists())
            cui.on_clip(f"CLIP|c_9|▶ 0:05|{p2}")
            self.assertFalse(p1.exists(), "Superseded partial clip should be removed")
            self.assertTrue(p2.exists())
            self.assertEqual(cui.clips["c_9"], p2)

    def test_site_callsign_emergency_tdma_and_srctag_telemetry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app = self._make_stub_app(Path(td))
            payload = json.dumps([
                {
                    "json_type": "trunk_update",
                    "0": {
                        "tsbks": 500,
                        "rxchan": 853900000,
                        "nac": 0x799,
                        "wacn": 0x92493,
                        "sysid": 0x796,
                        "rfid": 6,
                        "stid": 20,
                        "callsign": "WPUX231",
                        "frequency_data": {"851900000": {"type": "voice", "tgids": [1001]}},
                    },
                },
                {
                    "json_type": "channel_update",
                    "0": {
                        "freq": 851900000,
                        "tgid": 1001,
                        "tag": "County Police Dispatch",
                        "srcaddr": 6009429,
                        "srctag": "Station 80 Dispatch",
                        "encrypted": 0,
                        "emergency": 1,
                        "tdma": 0,
                        "hold_tgid": 0,
                        "error": 40,
                    },
                },
            ])
            app.eng._process_http_json(payload)
            self.assertEqual(app.eng.live_site, "Site 6.20 (WPUX231)")
            self.assertTrue(app.eng.emerg)
            self.assertEqual(app.eng.live_tdma, 0)

            msg = app.msg_q.get_nowait()
            app._parse(msg, now_mono=50.0)
            self.assertEqual(app.rids.get("6009429"), "Station 80 Dispatch")
            self.assertEqual(app.h_tree.item("c_1", "tags"), ("emerg",))
            self.assertIn("EMERGENCY //", app.h_tree.set("c_1", "dept"))

            app._sync_lcd(act=True)
            sig_txt = app.lcd.items[app.l_sig]["text"]
            self.assertIn("[S1]", sig_txt)
            self.assertIn("[EMERG]", sig_txt)

            app.eng.cc_stalled = True
            app._sync_lcd(act=False)
            self.assertIn("CC STALL", app.lcd.items[app.l_sig]["text"])

    def test_lockout_held_tg_releases_hold_and_reload_updates_history(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app = self._make_stub_app(Path(td))
            app._parse("HTTP|12:00:01|1001|852.000000|555111", now_mono=10.0)
            app.toggle_hold("1001")
            self.assertTrue(app.hold_on)
            self.assertEqual(app.hold_tg, "1001")

            # Locking out the currently held TG must clear Hold + white.tsv so OP25 doesn't deadlock
            app.eng.op25_hold_tgid = 1001
            app.eng.send_http.reset_mock()
            app.skip_tg("1001")
            self.assertFalse(app.hold_on)
            self.assertEqual(app.hold_tg, "")
            self.assertEqual(app.white_file.read_text(encoding="utf-8"), "")
            self.assertEqual(app.black_file.read_text(encoding="utf-8").strip(), "1001")
            sent = [c.args for c in app.eng.send_http.call_args_list]
            self.assertEqual(sent, [("hold", 0), ("reload", 0), ("lockout", 1001)])

            # Reloading rids.tsv must refresh UID aliases in Summary, History, and UID tabs
            app.rid_file.write_text("555111\tCar 12\n", encoding="utf-8")
            app.reload_files()
            self.assertEqual(app.tree.set("1001", "uid"), "Car 12")
            self.assertEqual(app.h_tree.set("c_1", "uid"), "Car 12")
            self.assertEqual(app.u_tree.set("555111", "alias"), "Car 12")

    def test_malformed_http_int_fields_do_not_crash_parser(self) -> None:
        q: queue.Queue = queue.Queue()
        eng = app_mod.OP25Engine(q, "config.example.json")
        payload = json.dumps([
            {
                "json_type": "channel_update",
                "0": {
                    "freq": 852000000,
                    "tgid": "1001",
                    "tag": "Dispatch",
                    "srcaddr": "---",
                    "hold_tgid": "None",
                    "error": "bad",
                },
            }
        ])
        eng._process_http_json(payload)
        msg = q.get_nowait()
        self.assertIn("|1001|852.000000|0|", msg)


if __name__ == "__main__":
    unittest.main(verbosity=2)

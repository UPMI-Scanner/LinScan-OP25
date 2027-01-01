#!/usr/bin/env python3
"""Per-call clip recording & sequential playback for LinScan-OP25."""

from __future__ import annotations

import array
import datetime
import queue
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
import tkinter as tk

RATE = 16000
CHUNK_BYTES = 1024  # 32 ms of 16 kHz mono s16le
MAX_PCM_BYTES = RATE * 2 * 180  # 180 s safety cap (~5.7 MB)
LAST_DONE_TTL = 8.0


def _peak(raw: bytes) -> int:
    n = len(raw) - (len(raw) % 2)
    if n < 2:
        return 0
    samples = array.array("h")
    samples.frombytes(raw[:n])
    lo, hi = min(samples), max(samples)
    return max(-lo, hi)


def trim_pcm(raw: bytes, thresh: int = 110, pad_s: float = 0.5) -> tuple[bytes, float]:
    """Trim leading and trailing silence from 16-bit mono PCM audio."""
    n = len(raw) - (len(raw) % 2)
    if n < 3200:
        return b"", 0.0
    samples = array.array("h")
    samples.frombytes(raw[:n])
    step = RATE // 10  # 100 ms windows
    n_win = len(samples) // step
    first = -1
    last = -1
    neg_thresh = -thresh
    for i in range(n_win):
        start = i * step
        win = samples[start : start + step]
        if max(win) >= thresh or min(win) <= neg_thresh:
            if first < 0:
                first = i
            last = i
    if first < 0:
        return b"", 0.0
    pad = int(pad_s * 10)
    a = max(0, (first - pad) * step)
    z = min(len(samples), (last + 1 + pad) * step)
    return samples[a:z].tobytes(), (z - a) / RATE


class CallClipRecorder:
    """Continuously buffers pre-roll audio and saves per-call MP3 clips."""

    def __init__(self, clips_dir: Path, msg_q: queue.Queue) -> None:
        self.clips_dir = clips_dir
        self.msg_q = msg_q
        self.clips_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._pre: deque[bytes] = deque(maxlen=36)  # ~1.15 s pre-roll
        self._started = 0.0
        self._last_snd = 0.0
        self._last_done: tuple[str, bytes, float] = ("", b"", 0.0)
        self._buf = bytearray()
        self._cid: str | None = None
        self._meta: tuple[str, str] = ("", "")
        self._mon = ""
        self._proc: subprocess.Popen | None = None
        self._th: threading.Thread | None = None
        self._sem = threading.Semaphore(2)
        self._generation = 0

    @property
    def active_cid(self) -> str | None:
        with self._lock:
            return self._cid

    def bump_generation(self) -> int:
        """Invalidate in-flight clip encodings from before a log clear."""
        with self._lock:
            self._generation += 1
            self._last_done = ("", b"", 0.0)
            return self._generation

    def start(self, mon: str) -> None:
        old_th: threading.Thread | None = None
        with self._lock:
            if self._th and self._th.is_alive() and self._mon == mon:
                return
            if self._th and self._th.is_alive():
                # Stop existing capture thread cleanly before switching monitor source
                self._stop.set()
                old_th = self._th
        if old_th is not None:
            self._kill()
            old_th.join(timeout=2.0)
        with self._lock:
            self._mon = mon
            self._pre.clear()
            self._stop.clear()
            self._th = threading.Thread(target=self._loop, name="clip-capture", daemon=True)
            self._th.start()

    def _kill(self) -> None:
        with self._lock:
            proc, self._proc = self._proc, None
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=0.5)
                except Exception:
                    pass

    def _cap_cmd(self, mon: str) -> list[str] | None:
        if shutil.which("parec"):
            return [
                "parec",
                "--raw",
                "--format=s16le",
                f"--rate={RATE}",
                "--channels=1",
                "--latency-msec=40",
                f"--device={mon}",
            ]
        if shutil.which("ffmpeg"):
            return [
                "ffmpeg",
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-fflags",
                "nobuffer",
                "-flags",
                "low_delay",
                "-f",
                "pulse",
                "-fragment_size",
                str(CHUNK_BYTES),
                "-i",
                mon,
                "-ac",
                "1",
                "-ar",
                str(RATE),
                "-f",
                "s16le",
                "-flush_packets",
                "1",
                "pipe:1",
            ]
        return None

    def _loop(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                mon = self._mon
            cmd = self._cap_cmd(mon)
            if cmd is None:
                self._stop.wait(5.0)
                continue
            proc: subprocess.Popen | None = None
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    bufsize=CHUNK_BYTES,
                )
                with self._lock:
                    self._proc = proc
                stdout = proc.stdout
                while not self._stop.is_set() and stdout is not None:
                    chunk = stdout.read(CHUNK_BYTES)
                    if not chunk:
                        break
                    # Fast path: skip peak calculation while idle (no active call)
                    with self._lock:
                        self._pre.append(chunk)
                        active = self._cid is not None
                        if active and len(self._buf) < MAX_PCM_BYTES:
                            self._buf.extend(chunk)
                        # Release stale _last_done buffer once TTL expires
                        if self._last_done[1] and (time.monotonic() - self._last_done[2]) > LAST_DONE_TTL:
                            self._last_done = ("", b"", 0.0)
                    if active and _peak(chunk) >= 140:
                        now = time.monotonic()
                        with self._lock:
                            if self._cid is not None:
                                self._last_snd = now
            except OSError:
                pass
            except Exception:
                pass
            finally:
                if proc is not None:
                    try:
                        if proc.stdout:
                            proc.stdout.close()
                    except Exception:
                        pass
                self._kill()
            if not self._stop.is_set():
                self._stop.wait(1.0)

    def begin_call(self, cid: str, tg: str, ag: str) -> str | None:
        prev = self.finish_call()
        now = time.monotonic()
        with self._lock:
            self._cid = cid
            self._meta = (tg, ag)
            self._started = now
            self._last_snd = 0.0
            lc, lr, lt = self._last_done
            if lc == cid and (now - lt) < LAST_DONE_TTL and lr:
                # Only append the non-overlapping tail of pre-roll since finish_call()
                # to avoid duplicating up to 1.15s of audio in stitched clips.
                gap_s = max(0.0, now - lt)
                chunk_dur = CHUNK_BYTES / (RATE * 2)
                keep_chunks = min(len(self._pre), int(gap_s / chunk_dur))
                tail = b"".join(list(self._pre)[-keep_chunks:]) if keep_chunks > 0 else b""
                self._buf = bytearray(lr[: MAX_PCM_BYTES - 65536] + tail)
            else:
                self._buf = bytearray(b"".join(self._pre))
            self._last_done = ("", b"", 0.0)
        return prev

    def maybe_finish(self, voice_active: bool, hangover: float = 2.2) -> str | None:
        if voice_active:
            return None
        with self._lock:
            if not self._cid:
                return None
            now = time.monotonic()
            if (now - self._started) < 2.5:
                return None
            if self._last_snd > 0.0 and (now - self._last_snd) < hangover:
                return None
        return self.finish_call()

    def finish_call(self) -> str | None:
        with self._lock:
            if not self._cid:
                return None
            cid = self._cid
            meta = self._meta
            raw = bytes(self._buf)
            gen = self._generation
            self._cid = None
            self._buf = bytearray()
            self._last_done = (cid, raw, time.monotonic())
        threading.Thread(
            target=self._encode,
            args=(cid, meta, raw, gen),
            name=f"clip-enc-{cid}",
            daemon=True,
        ).start()
        return cid

    def _emit(self, cid: str, lbl: str, pth: str = "", gen: int = 0) -> None:
        with self._lock:
            if gen != self._generation:
                return
        try:
            self.msg_q.put_nowait(f"CLIP|{cid}|{lbl}|{pth}")
        except queue.Full:
            pass

    def _encode(self, cid: str, meta: tuple[str, str], raw: bytes, gen: int) -> None:
        if not shutil.which("ffmpeg"):
            self._emit(cid, "—", gen=gen)
            return
        with self._sem:
            with self._lock:
                if gen != self._generation:
                    return
            pcm, dur = trim_pcm(raw)
            if not pcm or dur < 0.4:
                self._emit(cid, "—", gen=gen)
                return
            tg, ag = meta
            safe = re.sub(r"[^A-Za-z0-9_-]+", "_", ag).strip("_")[:28] or "call"
            ts = datetime.datetime.now().strftime("%Y-%m-%d_%I-%M-%S%p")
            dst = self.clips_dir / f"{ts}_TG{tg}_{safe}.mp3"
            if dst.exists():
                dst = self.clips_dir / f"{ts}_TG{tg}_{safe}_{int(time.time() * 10) % 1000}.mp3"
            af = "highpass=f=250,lowpass=f=3400,dynaudnorm=f=150:g=15"
            cmd = [
                "ffmpeg",
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "s16le",
                "-ar",
                str(RATE),
                "-ac",
                "1",
                "-i",
                "pipe:0",
                "-af",
                af,
                "-b:a",
                "48k",
                "-y",
                str(dst),
            ]
            try:
                r = subprocess.run(
                    cmd,
                    input=pcm,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=15,
                )
                if r.returncode == 0 and dst.exists() and dst.stat().st_size > 300:
                    s = max(1, int(round(dur)))
                    self._emit(cid, f"▶ {s // 60}:{s % 60:02d}", str(dst), gen=gen)
                    return
            except Exception:
                pass
            dst.unlink(missing_ok=True)
            self._emit(cid, "—", gen=gen)

    def stop(self) -> None:
        self._stop.set()
        self.finish_call()
        self._kill()
        with self._lock:
            self._last_done = ("", b"", 0.0)
            self._pre.clear()
            th = self._th
        if th and th.is_alive():
            th.join(timeout=1.5)


class ClipUI:
    """Manages call-history clip status cells and sequential ffplay playback."""

    def __init__(self, app, bar: tk.Frame) -> None:
        self.app = app
        self.ht = app.h_tree
        self.clips: dict[str, Path] = {}
        self.txt: dict[str, str] = {}
        self.tags: dict[str, str] = {}
        self._q: list[tuple[str, Path, str]] = []
        self._proc: subprocess.Popen | None = None
        self._cur: str | None = None
        self._idx = 0
        self._tot = 0
        self.ht.tag_configure("playing", background="#FFE600", foreground="#000000")
        self.ht.bind("<Double-1>", self._dbl)
        self.ht.bind("<Control-a>", lambda _e: (self.sel_all(), "break")[1])
        cf = {"bg": "#161616", "bd": 1, "padx": 8, "font": ("sans-serif", 9, "bold")}
        tk.Button(bar, text="■ STOP", fg="#FF5555", command=self.stop, **cf).pack(side=tk.RIGHT, padx=3)
        tk.Button(bar, text="▶ PLAY SEL", fg="#39FF14", command=self.play_sel, **cf).pack(side=tk.RIGHT, padx=3)
        tk.Button(bar, text="SELECT ALL", fg="#FFD700", command=self.sel_all, **cf).pack(side=tk.RIGHT, padx=3)
        self.lbl = tk.Label(
            bar,
            text="Ctrl/Shift-Click or Select All to play",
            fg="#00FFFF",
            bg="#0a0a0a",
            font=("monospace", 10, "bold"),
        )
        self.lbl.pack(side=tk.RIGHT, padx=10)

    def _set_lbl(self, text: str) -> None:
        try:
            if self.lbl.winfo_exists():
                self.lbl.config(text=text)
        except tk.TclError:
            pass

    def _set_cell(self, cid: str, val: str) -> None:
        self.txt[cid] = val
        try:
            if self.ht.exists(cid):
                self.ht.set(cid, "clip", val)
        except tk.TclError:
            pass

    def on_call(self, cid: str, tg: str, ag: str, tag: str) -> str:
        self.tags[cid] = tag
        if self.app.eng.clipper.active_cid != cid:
            prev = self.app.eng.clipper.begin_call(cid, tg, ag)
            if prev:
                self._set_cell(prev, "⏳ saving...")
            self.txt[cid] = "● REC"
        return self.txt.get(cid, "● REC")

    def on_clip(self, ln: str) -> None:
        parts = ln.split("|", 3)
        if len(parts) < 4:
            return
        _, cid, lbl, pth = parts
        try:
            if not self.ht.exists(cid):
                return
        except tk.TclError:
            return
        if pth:
            new_path = Path(pth)
            old_path = self.clips.get(cid)
            if old_path is not None and old_path != new_path:
                # Clean up superseded partial clip when a resumed call re-encodes full audio
                try:
                    if self._cur != cid:
                        old_path.unlink(missing_ok=True)
                except OSError:
                    pass
            self.clips[cid] = new_path
        self._set_cell(cid, lbl)

    def drop(self, cid: str) -> None:
        self.clips.pop(cid, None)
        self.txt.pop(cid, None)
        self.tags.pop(cid, None)

    def clear(self) -> None:
        self.app.eng.clipper.bump_generation()
        self.stop(silent=True)
        self.clips.clear()
        self.txt.clear()
        self.tags.clear()
        self._set_lbl("Ctrl/Shift-Click or Select All to play")

    def sel_all(self) -> None:
        self.app.nb.select(1)
        ok = [k for k in self.ht.get_children("") if k in self.clips and self.clips[k].exists()]
        if not ok:
            self._set_lbl("No saved call clips yet")
            return
        self.ht.selection_set(ok)
        self._set_lbl(f"{len(ok)} clip(s) selected — click ▶ PLAY SEL")

    def _dbl(self, _e: tk.Event) -> None:
        s = self.ht.selection()
        if s and s[0] in self.clips and self.clips[s[0]].exists():
            self.play_sel([s[0]])
        elif s:
            self._set_lbl("Audio clip not ready for that call")

    def play_sel(self, cids: list[str] | None = None) -> None:
        if not shutil.which("ffplay"):
            self._set_lbl("ffplay not found — install ffmpeg to play clips")
            return
        if cids is None:
            self.app.nb.select(1)
            cids = list(self.ht.selection())
        ok = [k for k in cids if k in self.clips and self.clips[k].exists()]
        if not ok:
            self._set_lbl("Select 1+ calls with ▶ audio first")
            return
        ok.sort(key=lambda k: int(k.split("_")[1]) if "_" in k and k.split("_")[1].isdigit() else 0)
        self.stop(silent=True)
        self._q = [
            (k, self.clips[k], f"{self.ht.set(k, 'time')} {self.ht.set(k, 'chan')[:22]}")
            for k in ok
        ]
        self._tot = len(self._q)
        self._idx = 0
        self._next()

    def _unmark(self) -> None:
        if self._cur:
            try:
                if self.ht.exists(self._cur):
                    self.ht.item(self._cur, tags=(self.tags.get(self._cur, "other"),))
            except tk.TclError:
                pass
        self._cur = None

    def _next(self) -> None:
        self._unmark()
        while self._q:
            cid, pth, lb = self._q.pop(0)
            self._idx += 1
            if not pth.exists():
                continue
            self._cur = cid
            try:
                if self.ht.exists(cid):
                    self.ht.item(cid, tags=("playing",))
                    self.ht.see(cid)
            except tk.TclError:
                pass
            self._set_lbl(f"▶ {self._idx}/{self._tot}: {lb}")
            try:
                self._proc = subprocess.Popen(
                    ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", str(pth)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return
            except OSError:
                self._proc = None
                self._unmark()
                self._set_lbl("Failed to launch ffplay")
                self._q.clear()
                return
        self._proc = None
        self._set_lbl("Playback finished")

    def stop(self, silent: bool = False) -> None:
        self._q.clear()
        proc, self._proc = self._proc, None
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=0.5)
                except Exception:
                    pass
        self._unmark()
        self._idx = 0
        self._tot = 0
        if not silent:
            self._set_lbl("Stopped")

    def tick(self, voice_active: bool) -> None:
        fc = self.app.eng.clipper.maybe_finish(voice_active)
        if fc:
            self._set_cell(fc, "⏳ saving...")
        if self._proc and self._proc.poll() is not None:
            self._proc = None
            self._next()

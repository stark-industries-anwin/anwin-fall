"""Windows Gemini Live client: always-on bidirectional mic audio + <=1 fps screen.

Connects to Freefall's local loopback brain WebSocket (`/v1/session`) using the
same mutual HMAC owner handshake and binary framing (`HEADER = struct.Struct(">BdI")`)
as the macOS app:

- Binary kind 1: change-gated JPEG screen frames (<= 1 fps, max 1280 px wide)
- Binary kind 2: raw 16 kHz mono PCM16LE mic audio streamed continuously (no local EnergyVAD)
- Binary kind 3: agent spoken reply PCM16LE 24 kHz mono audio (played when `speak=True`)
- JSON events: `live.start`, `live.stop`, `live.transcript`, `live.state`, `live.activity`,
  `computer.commands`, `computer.command.results`, `confirm.request`, `confirm.reply`, `say`

In `drive` mode, validated command lines execute via Freefall's own `WindowsBackend`
+ `Executor`, with an allowlisted shell-free launcher for `open` and a native Win32
topmost `MessageBoxW` prompt for `confirm.request`.
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import queue
import secrets
import shutil
import struct
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any, Callable

import mss
from PIL import Image, ImageChops
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from .act.executor import Executor
from .act.quartz import DryRunBackend
from .act.windows import WindowsBackend, ensure_dpi_aware
from .audio.vad import rms_dbfs
from .clock import SessionClock
from .commands import parse_line
from .live.base import resample_pcm16
from .server import OWNER_APP_ROLE, OWNER_BRAIN_ROLE, owner_proof
from .types import DisplayGeometry, Frame
from .windows_memory import LearnedMemory

HEADER = struct.Struct(">BdI")
IN_RATE = 24_000  # Server LiveAgent.feed_audio expects 24 kHz mono PCM16LE
OUT_RATE = 24_000
ECHO_TAIL_S = 0.9  # Keep mic muted briefly after speaker drains (covers DAC buffer + room echo)
MAX_FRAME_WIDTH = 1280
JPEG_QUALITY = 82
MIN_FRAME_INTERVAL_S = 1.0  # Gemini Live <= 1 fps cap
HEARTBEAT_FRAME_S = 4.0
CHANGE_THRESHOLD_FRAC = 0.003

# Shell-free allowlist for `open` in Live mode (never invokes cmd/powershell).
_SAFE_APPS: dict[str, list[str]] = {
    "notepad": ["notepad.exe"],
    "paint": ["mspaint.exe"],
    "mspaint": ["mspaint.exe"],
    "calculator": ["calc.exe"],
    "calc": ["calc.exe"],
    "explorer": ["explorer.exe"],
    "file explorer": ["explorer.exe"],
    "files": ["explorer.exe"],
    "task manager": ["taskmgr.exe"],
    "taskmgr": ["taskmgr.exe"],
    "snipping tool": ["snippingtool.exe"],
    "settings": ["explorer.exe", "ms-settings:"],
    "windows settings": ["explorer.exe", "ms-settings:"],
    "store": ["explorer.exe", "ms-windows-store:"],
    "photos": ["explorer.exe", "ms-photos:"],
    "camera": ["explorer.exe", "microsoft.windows.camera:"],
    "clock": ["explorer.exe", "ms-clock:"],
}

_BROWSER_PATHS: dict[str, tuple[str, list[str]]] = {
    "chrome": (
        "chrome.exe",
        [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
        ],
    ),
    "google chrome": (
        "chrome.exe",
        [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
        ],
    ),
    "edge": (
        "msedge.exe",
        [
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        ],
    ),
    "microsoft edge": (
        "msedge.exe",
        [
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        ],
    ),
    "firefox": (
        "firefox.exe",
        [
            r"C:\Program Files\Mozilla Firefox\firefox.exe",
            r"C:\Program Files (x86)\Mozilla Firefox\firefox.exe",
        ],
    ),
    "brave": (
        "brave.exe",
        [
            r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
            os.path.expandvars(r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\Application\brave.exe"),
        ],
    ),
    "vscode": (
        "code.cmd",
        [os.path.expandvars(r"%LOCALAPPDATA%\Programs\Microsoft VS Code\Code.exe")],
    ),
    "vs code": (
        "code.cmd",
        [os.path.expandvars(r"%LOCALAPPDATA%\Programs\Microsoft VS Code\Code.exe")],
    ),
    "word": (
        "WINWORD.EXE",
        [
            r"C:\Program Files\Microsoft Office\root\Office16\WINWORD.EXE",
            r"C:\Program Files (x86)\Microsoft Office\root\Office16\WINWORD.EXE",
        ],
    ),
    "microsoft word": (
        "WINWORD.EXE",
        [
            r"C:\Program Files\Microsoft Office\root\Office16\WINWORD.EXE",
            r"C:\Program Files (x86)\Microsoft Office\root\Office16\WINWORD.EXE",
        ],
    ),
    "ms word": (
        "WINWORD.EXE",
        [
            r"C:\Program Files\Microsoft Office\root\Office16\WINWORD.EXE",
            r"C:\Program Files (x86)\Microsoft Office\root\Office16\WINWORD.EXE",
        ],
    ),
    "winword": (
        "WINWORD.EXE",
        [
            r"C:\Program Files\Microsoft Office\root\Office16\WINWORD.EXE",
            r"C:\Program Files (x86)\Microsoft Office\root\Office16\WINWORD.EXE",
        ],
    ),
    "excel": (
        "EXCEL.EXE",
        [
            r"C:\Program Files\Microsoft Office\root\Office16\EXCEL.EXE",
            r"C:\Program Files (x86)\Microsoft Office\root\Office16\EXCEL.EXE",
        ],
    ),
    "microsoft excel": (
        "EXCEL.EXE",
        [
            r"C:\Program Files\Microsoft Office\root\Office16\EXCEL.EXE",
            r"C:\Program Files (x86)\Microsoft Office\root\Office16\EXCEL.EXE",
        ],
    ),
    "powerpoint": (
        "POWERPNT.EXE",
        [
            r"C:\Program Files\Microsoft Office\root\Office16\POWERPNT.EXE",
            r"C:\Program Files (x86)\Microsoft Office\root\Office16\POWERPNT.EXE",
        ],
    ),
    "ppt": (
        "POWERPNT.EXE",
        [
            r"C:\Program Files\Microsoft Office\root\Office16\POWERPNT.EXE",
            r"C:\Program Files (x86)\Microsoft Office\root\Office16\POWERPNT.EXE",
        ],
    ),
    "outlook": (
        "OUTLOOK.EXE",
        [
            r"C:\Program Files\Microsoft Office\root\Office16\OUTLOOK.EXE",
            r"C:\Program Files (x86)\Microsoft Office\root\Office16\OUTLOOK.EXE",
        ],
    ),
    "onenote": (
        "ONENOTE.EXE",
        [
            r"C:\Program Files\Microsoft Office\root\Office16\ONENOTE.EXE",
            r"C:\Program Files (x86)\Microsoft Office\root\Office16\ONENOTE.EXE",
        ],
    ),
}

_SAFE_FOLDERS: dict[str, str] = {
    "desktop": os.path.expandvars(r"%USERPROFILE%\Desktop"),
    "downloads": os.path.expandvars(r"%USERPROFILE%\Downloads"),
    "documents": os.path.expandvars(r"%USERPROFILE%\Documents"),
    "pictures": os.path.expandvars(r"%USERPROFILE%\Pictures"),
    "music": os.path.expandvars(r"%USERPROFILE%\Music"),
    "videos": os.path.expandvars(r"%USERPROFILE%\Videos"),
    "home": os.path.expandvars(r"%USERPROFILE%"),
}


def launch_allowlisted_app(target: str) -> tuple[bool, str]:
    """Open an allowlisted Windows app or user folder without invoking a shell."""
    raw = (target or "").strip().strip('"').strip("'")
    if not raw or any(ch in raw for ch in "\x00\r\n&|;`$<>"):
        return False, "bad_command: invalid app name"
    key = raw.lower()
    if key.startswith(("https://", "http://")):
        chrome = _resolve_browser("chrome")
        if chrome:
            subprocess.Popen([chrome, raw], close_fds=True)
            return True, ""
        return False, "open_failed: Chrome not found for URL"
    if key in _SAFE_APPS:
        cmd = _SAFE_APPS[key]
        subprocess.Popen(cmd, close_fds=True)
        return True, ""
    if key in _BROWSER_PATHS:
        exe = _resolve_browser(key)
        if exe:
            args = [exe]
            if key in {"word", "microsoft word", "ms word", "winword"}:
                args.extend(["/q", "/n"])  # skip splash & Start Screen, open blank doc directly
            elif key in {"excel", "microsoft excel"}:
                args.append("/e")  # skip Start Screen
            subprocess.Popen(args, close_fds=True)
            return True, ""
        return False, f"open_failed: {raw} not installed"
    if key in _SAFE_FOLDERS:
        folder = _SAFE_FOLDERS[key]
        if Path(folder).is_dir():
            subprocess.Popen(["explorer.exe", folder], close_fds=True)
            return True, ""
        return False, f"open_failed: folder not found ({folder})"
    # Safe fallback: search user folders / local drives for matching non-executable files or folders.
    from .windows_office import open_folder_or_file

    ok, msg = open_folder_or_file(raw)
    if ok:
        return True, ""
    return False, f"open_refused: {raw!r} is not in the safe Windows app allowlist ({msg})"


def _resolve_browser(key: str) -> str | None:
    exe_name, candidates = _BROWSER_PATHS[key]
    for path in candidates:
        if Path(path).is_file():
            return path
    found = shutil.which(exe_name)
    return found if found else None


def _foreground_pid() -> int:
    if sys.platform != "win32":
        return 0
    hwnd = ctypes.windll.user32.GetForegroundWindow()
    if not hwnd:
        return 0
    pid = ctypes.c_ulong(0)
    ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _would_close_self(cmd_verb: str, keys: list[str] | tuple[str, ...] | None) -> bool:
    if cmd_verb != "press" or not keys:
        return False
    norm = {str(k).strip().lower() for k in keys}
    is_close_chord = (
        ({"alt", "f4"}.issubset(norm))
        or ({"option", "f4"}.issubset(norm))
        or ({"ctrl", "q"}.issubset(norm))
        or ({"control", "q"}.issubset(norm))
    )
    return is_close_chord and _foreground_pid() == os.getpid()


def win32_confirm_dialog(title: str, detail: str) -> bool:
    """Native Win32 topmost Yes/No dialog (default No)."""
    if sys.platform != "win32":
        return False
    # MB_YESNO (0x4) | MB_ICONWARNING (0x30) | MB_DEFBUTTON2 (0x100) | MB_TOPMOST (0x40000) | MB_SETFOREGROUND (0x10000)
    flags = 0x4 | 0x30 | 0x100 | 0x40000 | 0x10000
    res = ctypes.windll.user32.MessageBoxW(None, detail, title, flags)
    return res == 6  # IDYES


def _frame_changed(prev: Image.Image | None, cur: Image.Image) -> bool:
    if prev is None or prev.size != cur.size:
        return True
    w = 160
    h = max(1, round(cur.height * w / cur.width))
    a = prev.convert("L").resize((w, h))
    b = cur.convert("L").resize((w, h))
    diff = ImageChops.difference(a, b).point(lambda v: 255 if v > 18 else 0)
    hist = diff.histogram()
    changed = hist[255] if len(hist) > 255 else 0
    return (changed / (w * h)) >= CHANGE_THRESHOLD_FRAC


def _primary_monitor_rect() -> tuple[int, int, int, int]:
    with mss.mss() as sct:
        mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
        return int(mon["left"]), int(mon["top"]), int(mon["width"]), int(mon["height"])


def _capture_jpeg() -> tuple[bytes, int, int, Image.Image]:
    with mss.mss() as sct:
        mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
        raw = sct.grab(mon)
        img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
    if img.width > MAX_FRAME_WIDTH:
        ratio = MAX_FRAME_WIDTH / img.width
        img = img.resize((MAX_FRAME_WIDTH, max(1, int(img.height * ratio))), Image.Resampling.BILINEAR)
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=JPEG_QUALITY, optimize=False)
    return buf.getvalue(), img.width, img.height, img


def _env_make(session_id: str, event_type: str, data: dict[str, Any]) -> str:
    return json.dumps(
        {
            "type": event_type,
            "id": "evt_" + uuid.uuid4().hex,
            "session": session_id,
            "ts": time.monotonic(),
            "data": data,
        }
    )


@dataclass
class LiveClientConfig:
    brain_url: str
    owner_token: str | None
    live_provider: str = "gemini-live:gemini-live-1"
    mode: str = "dry-run"
    speak: bool = True
    echo_guard: bool = True
    echo_tail_s: float = ECHO_TAIL_S
    auto_approve: bool = False
    mic_device: int | None = None
    send_audio: bool = True
    send_screen: bool = True


class WindowsLiveClient:
    """Runs one always-on Gemini Live session in a background thread."""

    def __init__(
        self,
        cfg: LiveClientConfig,
        *,
        on_log: Callable[[str, str], None],
        on_state: Callable[[str, str], None],
        on_meter: Callable[[float], None] | None = None,
        on_closed: Callable[[], None] | None = None,
        on_caption: Callable[[str, str, bool], None] | None = None,
    ) -> None:
        self.cfg = cfg
        self.on_log = on_log
        self.on_state = on_state
        self.on_meter = on_meter
        self.on_closed = on_closed
        self.on_caption = on_caption

        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ws = None
        self._session_id = ""
        self._seq = 0
        self._t0 = time.monotonic()
        self._clock = SessionClock()
        self._out_audio_q: queue.Queue[bytes] = queue.Queue(maxsize=1000)  # up to 40 s of reply audio
        self._out_stream = None
        self._playback_until = 0.0
        self._last_speaker_audio_t = 0.0
        self._playback_gen = 0
        self._speaking_state_shown = False
        self._last_meter_t = 0.0
        self._executor: Executor | None = None
        self._live_active = False
        self._last_frame: Frame | None = None
        self._memory = LearnedMemory()
        self._last_user_text = ""
        self._pending_batch_lines: list[str] = []
        self._pending_batch_ok = True
        self._capture_dims: tuple[int, int, int, int] = (0, 0, 1920, 1080)

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run_thread, name="freefall-win-live", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        loop = self._loop
        if loop and loop.is_running():
            loop.call_soon_threadsafe(lambda: None)
        self._clear_playback()

    def _is_echo_guarded(self, now: float | None = None) -> bool:
        """True while agent TTS is playing out loudspeakers (plus room/buffer tail)."""
        if not self.cfg.echo_guard or not self.cfg.speak:
            return False
        t = time.monotonic() if now is None else now
        if not self._out_audio_q.empty():
            return True
        tail = max(0.0, float(self.cfg.echo_tail_s))
        if self._playback_until > 0.0 and t < self._playback_until + tail:
            return True
        if self._last_speaker_audio_t > 0.0 and (t - self._last_speaker_audio_t) < tail:
            return True
        return False

    def _clear_playback(self) -> None:
        self._playback_gen += 1
        self._playback_until = 0.0
        self._last_speaker_audio_t = 0.0
        while True:
            try:
                self._out_audio_q.get_nowait()
            except queue.Empty:
                break
        if self._speaking_state_shown and self._live_active:
            self._speaking_state_shown = False
            self.on_state("Live: Listening", "#3fb950")

    def _now(self) -> float:
        return max(0.0, time.monotonic() - self._t0)

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _run_thread(self) -> None:
        try:
            asyncio.run(self._main())
        except Exception as exc:
            self.on_log(f"Live client error: {type(exc).__name__}: {exc}", "err")
        finally:
            self._clear_playback()
            if self._executor is not None:
                try:
                    self._executor.release_all()
                except Exception:
                    pass  # Best-effort key/button release on disconnect.
            if self.on_closed:
                self.on_closed()

    def _make_executor(self) -> Executor:
        if self.cfg.mode == "drive":
            return Executor(WindowsBackend(), self._clock, live=True)
        return Executor(DryRunBackend(), self._clock, live=False)

    async def _main(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._t0 = time.monotonic()
        if sys.platform == "win32":
            ensure_dpi_aware()
        self._executor = self._make_executor()

        left, top, width, height = _primary_monitor_rect()
        self._capture_dims = (left, top, width, height)
        nonce = secrets.token_hex(24) if self.cfg.owner_token else None
        create_data: dict[str, Any] = {
            "client": "freefall-windows-live/0.1",
            "platform": "windows",
            "modes": ["dry-run", "guide", "drive"],
            "mode": self.cfg.mode,
            "capture": "screen",
            "drive_consent": self.cfg.mode == "drive",
            "confirmations": not self.cfg.auto_approve,
            "displays": [{"id": 1, "x": left, "y": top, "w": width, "h": height, "scale": 1.0}],
            "capabilities": [],
        }
        if self.cfg.owner_token and nonce:
            create_data["owner_nonce"] = nonce
            create_data["owner_proof"] = owner_proof(self.cfg.owner_token, OWNER_APP_ROLE, nonce)

        self.on_state("Connecting Live...", "#d29922")
        self.on_log(f"Connecting Live session ({self.cfg.live_provider}, mode={self.cfg.mode})...", "info")

        async with connect(self.cfg.brain_url, max_size=16 * 1024 * 1024, open_timeout=8) as ws:
            self._ws = ws
            await ws.send(_env_make("", "session.create", create_data))
            async with asyncio.timeout(10):
                raw_created = await ws.recv()
            created_evt = json.loads(raw_created)
            if created_evt.get("type") != "session.created":
                raise RuntimeError(f"unexpected handshake reply: {created_evt}")
            self._session_id = str(created_evt.get("session") or created_evt.get("data", {}).get("session") or "")
            if self.cfg.owner_token and nonce:
                got_proof = created_evt.get("data", {}).get("owner_proof", "")
                expected = owner_proof(self.cfg.owner_token, OWNER_BRAIN_ROLE, nonce)
                if got_proof != expected:
                    raise RuntimeError("brain owner proof mismatch (refusing unverified brain)")
                self.on_log("Live brain verified (mutual HMAC).", "ok")

            # Send learned Windows shortcuts/recipes so Gemini Live starts already knowing them.
            mem_text = self._memory.format_for_prompt()
            if mem_text:
                await ws.send(_env_make(self._session_id, "memory.set", {"text": mem_text}))
                self.on_log(f"Loaded {self._memory.count()} learned recipe(s) into Gemini Live.", "info")

            # Send one initial frame before live.start so the Live agent immediately sees the screen.
            if self.cfg.send_screen:
                await self._send_frame_once(ws, left, top, width, height, None)

            await ws.send(
                _env_make(
                    self._session_id,
                    "live.start",
                    {"provider": self.cfg.live_provider, "speak": bool(self.cfg.speak)},
                )
            )

            tasks = [
                asyncio.create_task(self._recv_loop(ws)),
                asyncio.create_task(self._watch_stop(ws)),
            ]
            if self.cfg.send_screen:
                tasks.append(asyncio.create_task(self._screen_loop(ws, left, top, width, height)))
            if self.cfg.send_audio:
                tasks.append(asyncio.create_task(self._mic_loop(ws)))
            if self.cfg.speak:
                tasks.append(asyncio.create_task(self._speaker_loop()))
            if sys.platform == "win32":
                tasks.append(asyncio.create_task(self._esc_twice_loop(ws)))

            try:
                done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for t in pending:
                    t.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                for t in done:
                    exc = t.exception()
                    if exc and not isinstance(exc, (asyncio.CancelledError, ConnectionClosed)):
                        self.on_log(f"Live task error: {type(exc).__name__}: {exc}", "err")
            finally:
                with __import__("contextlib").suppress(Exception):
                    await ws.send(_env_make(self._session_id, "live.stop", {}))
                self._ws = None
                self.on_state("Live stopped", "#94a0b8")

    async def _watch_stop(self, ws) -> None:
        while not self._stop.is_set():
            await asyncio.sleep(0.05)

    async def _esc_twice_loop(self, ws) -> None:
        user32 = ctypes.windll.user32
        was_down = False
        last_press = -1e9
        while not self._stop.is_set():
            down = bool(user32.GetAsyncKeyState(0x1B) & 0x8000)  # VK_ESCAPE
            if down and not was_down:
                now = time.monotonic()
                if now - last_press <= 0.6:
                    self.on_log("Emergency stop: Esc pressed twice — ending Live session.", "warn")
                    self._clear_playback()
                    if self._executor:
                        self._executor.release_all()
                    try:
                        await ws.send(_env_make(self._session_id, "computer.input.nack", {"scope": "escape"}))
                    except Exception:
                        pass  # Socket may already be closing during escape stop.
                    self._stop.set()
                    return
                last_press = now
            was_down = down
            await asyncio.sleep(0.03)

    async def _send_frame_once(self, ws, left: int, top: int, width: int, height: int, prev_img):
        jpeg, fw, fh, img = await asyncio.to_thread(_capture_jpeg)
        seq = self._next_seq()
        ts = self._now()
        self._last_frame = Frame(
            width=fw,
            height=fh,
            display=DisplayGeometry(1, float(left), float(top), float(width), float(height), 1.0),
            jpeg=b"",
            seq=seq,
            t=ts,
        )
        await ws.send(HEADER.pack(1, ts, seq) + jpeg)
        await ws.send(
            _env_make(
                self._session_id,
                "media.frame.meta",
                {
                    "seq": seq,
                    "display": 1,
                    "scale": fw / max(width, 1),
                    "captured": ts,
                    "region": {"x": left, "y": top, "w": width, "h": height},
                },
            )
        )
        return img

    async def _screen_loop(self, ws, left: int, top: int, width: int, height: int) -> None:
        prev_img: Image.Image | None = None
        last_sent = time.monotonic()
        while not self._stop.is_set():
            await asyncio.sleep(MIN_FRAME_INTERVAL_S)
            if self._stop.is_set():
                return
            try:
                jpeg, fw, fh, img = await asyncio.to_thread(_capture_jpeg)
            except Exception as exc:
                self.on_log(f"Live screen capture error: {exc}", "warn")
                continue
            now = time.monotonic()
            if not _frame_changed(prev_img, img) and (now - last_sent) < HEARTBEAT_FRAME_S:
                continue
            prev_img = img
            last_sent = now
            seq = self._next_seq()
            ts = self._now()
            self._last_frame = Frame(
                width=fw,
                height=fh,
                display=DisplayGeometry(1, float(left), float(top), float(width), float(height), 1.0),
                jpeg=b"",
                seq=seq,
                t=ts,
            )
            await ws.send(HEADER.pack(1, ts, seq) + jpeg)
            await ws.send(
                _env_make(
                    self._session_id,
                    "media.frame.meta",
                    {
                        "seq": seq,
                        "display": 1,
                        "scale": fw / max(width, 1),
                        "captured": ts,
                        "region": {"x": left, "y": top, "w": width, "h": height},
                    },
                )
            )

    async def _mic_loop(self, ws) -> None:
        import sounddevice as sd

        loop = asyncio.get_running_loop()
        q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=64)
        capture_rate = IN_RATE
        try:
            sd.check_input_settings(device=self.cfg.mic_device, samplerate=capture_rate, channels=1, dtype="int16")
        except Exception:
            capture_rate = 16_000
        blocksize = capture_rate * 60 // 1000  # 60 ms raw PCM chunks

        def cb(indata, _frames, _time_info, _status):
            if self._stop.is_set():
                return
            raw = bytes(indata)
            now = time.monotonic()
            if self.on_meter and (now - self._last_meter_t) >= 0.08:
                self._last_meter_t = now
                self.on_meter(-90.0 if self._is_echo_guarded(now) else rms_dbfs(raw))
            try:
                loop.call_soon_threadsafe(q.put_nowait, raw)
            except Exception:
                pass  # Event loop may be shutting down while mic callback drains.

        guard_note = (
            f"echo guard ON ({self.cfg.echo_tail_s:.1f}s tail)"
            if self.cfg.echo_guard
            else "echo guard OFF (headphones)"
        )
        self.on_log(
            f"Live mic streaming started ({capture_rate} Hz -> {IN_RATE} Hz mono, server-side Gemini VAD, {guard_note}).",
            "ok",
        )
        with sd.RawInputStream(
            samplerate=capture_rate,
            channels=1,
            dtype="int16",
            blocksize=blocksize,
            device=self.cfg.mic_device,
            callback=cb,
        ):
            while not self._stop.is_set():
                try:
                    async with asyncio.timeout(0.2):
                        pcm = await q.get()
                except TimeoutError:
                    if self._speaking_state_shown and not self._is_echo_guarded() and self._live_active:
                        self._speaking_state_shown = False
                        self.on_state("Live: Listening", "#3fb950")
                    continue
                if capture_rate != IN_RATE:
                    pcm = resample_pcm16(pcm, capture_rate, IN_RATE)
                if self._is_echo_guarded():
                    if not self._speaking_state_shown:
                        self._speaking_state_shown = True
                        self.on_state("Live: Speaking...", "#a371f7")
                    # Send silence while loudspeakers play so Gemini never hears its own voice
                    # and its server-side VAD closes any active speech cleanly.
                    pcm = bytes(len(pcm))
                elif self._speaking_state_shown:
                    self._speaking_state_shown = False
                    if self._live_active:
                        self.on_state("Live: Listening", "#3fb950")
                await ws.send(HEADER.pack(2, self._now(), self._next_seq()) + pcm)

    async def _speaker_loop(self) -> None:
        import sounddevice as sd

        leftover = bytearray()
        seen_gen = self._playback_gen

        def cb(outdata, frames, _time_info, _status):
            nonlocal seen_gen
            gen = self._playback_gen
            if gen != seen_gen:
                leftover.clear()
                seen_gen = gen
            need = frames * 2  # mono int16
            buf = bytearray()
            if leftover:
                take = min(need, len(leftover))
                buf.extend(leftover[:take])
                del leftover[:take]
            while len(buf) < need:
                try:
                    chunk = self._out_audio_q.get_nowait()
                    buf.extend(chunk)
                except queue.Empty:
                    break
            has_audio = bool(buf)
            if len(buf) > need:
                leftover.extend(buf[need:])
                del buf[need:]
            elif len(buf) < need:
                buf.extend(b"\x00" * (need - len(buf)))
            if has_audio:
                self._last_speaker_audio_t = time.monotonic()
            outdata[:] = buf

        with sd.RawOutputStream(
            samplerate=OUT_RATE,
            channels=1,
            dtype="int16",
            blocksize=OUT_RATE * 40 // 1000,
            callback=cb,
        ):
            while not self._stop.is_set():
                await asyncio.sleep(0.1)

    async def _recv_loop(self, ws) -> None:
        while not self._stop.is_set():
            msg = await ws.recv()
            if isinstance(msg, bytes):
                if len(msg) > HEADER.size:
                    kind, _ts, _seq = HEADER.unpack_from(msg)
                    if kind == 3 and self.cfg.speak:
                        payload = msg[HEADER.size :]
                        if payload:
                            # Slice into uniform 40 ms chunks so speaker callback never drops tails
                            step = OUT_RATE * 2 * 40 // 1000
                            now = time.monotonic()
                            for i in range(0, len(payload), step):
                                chunk = payload[i : i + step]
                                prev_until = self._playback_until
                                self._playback_until = max(now, prev_until) + len(chunk) / (OUT_RATE * 2)
                                try:
                                    self._out_audio_q.put_nowait(chunk)
                                except queue.Full:
                                    self._playback_until = prev_until
                                    break
                            if self.cfg.echo_guard and not self._speaking_state_shown and not self._out_audio_q.empty():
                                self._speaking_state_shown = True
                                self.on_state("Live: Speaking...", "#a371f7")
                continue
            evt = json.loads(msg)
            etype = evt.get("type", "")
            d = evt.get("data") or {}
            if etype == "live.state":
                on = bool(d.get("on"))
                self._live_active = on
                prov = d.get("provider", self.cfg.live_provider)
                err = d.get("error")
                if on:
                    self.on_log(f"Gemini Live CONNECTED ({prov}, {d.get('fps', 1)} fps, barge-in ON).", "ok")
                    self.on_state("Live: Listening", "#3fb950")
                else:
                    msg_txt = f"Gemini Live stopped ({prov}): {err}" if err else f"Gemini Live stopped ({prov})."
                    self.on_log(msg_txt, "err" if err else "info")
                    self.on_state("Live stopped", "#94a0b8")
                    if err:
                        self._stop.set()
                        return
            elif etype == "live.transcript":
                role = d.get("role", "")
                text = (d.get("text") or "").strip()
                final = bool(d.get("final", False))
                if text:
                    if self.on_caption:
                        self.on_caption(role, text, final)
                    if role == "user":
                        self._last_user_text = text
                    if final:
                        if role == "user":
                            self._pending_batch_lines = []
                            self._pending_batch_ok = True
                            self.on_log(f"you: {text}", "say")
                        else:
                            self.on_log(f"gemini: {text}", "ok")
            elif etype == "live.activity":
                if d.get("interrupted"):
                    # Only cut off Gemini's voice on a real barge-in interrupt, never on background mic noise blips.
                    self._clear_playback()
                if self._is_echo_guarded():
                    continue
                if d.get("active"):
                    self.on_state("Live: Hearing you", "#4f8cff")
                elif self._live_active:
                    self.on_state("Live: Listening", "#3fb950")
            elif etype == "computer.label.updated":
                lbl = d.get("label", "")
                if lbl == "Working":
                    self.on_state("Live: Working...", "#4f8cff")
                elif lbl == "Listening" and self._live_active:
                    self.on_state("Live: Listening", "#3fb950")
            elif etype == "say":
                text = (d.get("text") or "").strip()
                if text:
                    self.on_log(f"say: {text}", "say")
            elif etype == "error":
                self.on_log(f"Live error ({d.get('code', 'err')}): {d.get('message', '')}", "err")
            elif etype == "confirm.request":
                cid = d.get("confirm_id", "")
                desc = d.get("summary") or d.get("line") or "Approve Anwin Fall action?"
                forced = bool(d.get("force", False))
                low_desc = desc.lower()
                is_close_only = (not forced) and any(
                    k in low_desc for k in ("alt+f4", "ctrl+w", "ctrl+q", "ctrl+f4", "option+f4", "quits or closes")
                )
                if self.cfg.auto_approve and not forced and is_close_only:
                    self.on_log(f"confirm auto-approved (close shortcut, self-close guard active): {desc}", "warn")
                    await ws.send(_env_make(self._session_id, "confirm.reply", {"confirm_id": cid, "approved": True}))
                    continue
                prev_hwnd = ctypes.windll.user32.GetForegroundWindow() if sys.platform == "win32" else 0
                approved = await asyncio.to_thread(win32_confirm_dialog, "Anwin Fall Live — Confirm Action", desc)
                self.on_log(f"confirm {'YES' if approved else 'NO'}: {desc}", "warn")
                if approved and sys.platform == "win32" and prev_hwnd:
                    # Restore focus to the app the user was working in before the popup appeared.
                    ctypes.windll.user32.SetForegroundWindow(prev_hwnd)
                    await asyncio.sleep(0.15)
                await ws.send(_env_make(self._session_id, "confirm.reply", {"confirm_id": cid, "approved": approved}))
            elif etype == "computer.commands":
                await self._exec_commands(ws, d.get("cmds") or [])

    async def _exec_commands(self, ws, cmds: list[dict[str, Any]]) -> None:
        results = []
        batch_all_ok = bool(cmds)
        for item in cmds:
            cmd_id = item.get("cmd_id", "")
            raw_line = item.get("line") or ""
            ok, err = await self._run_one_command(raw_line)
            if not ok:
                batch_all_ok = False
                self._pending_batch_ok = False
            elif raw_line:
                self._pending_batch_lines.append(raw_line)
            self.on_log(f"act {cmd_id}: {raw_line} -> {'ok' if ok else err}", "ok" if ok else "err")
            results.append({"cmd_id": cmd_id, "ok": ok, "error": err or None, "at": self._now()})
        await ws.send(_env_make(self._session_id, "computer.command.results", {"results": results}))
        # Push a fresh frame shortly after acting so Gemini Live sees instantly whether the step worked or needs a retry.
        if self.cfg.send_screen:
            await asyncio.sleep(0.35)
            try:
                l, t, w, h = self._capture_dims
                await self._send_frame_once(ws, l, t, w, h, None)
            except Exception:
                pass  # Post-action screenshot refresh is best-effort.
        if batch_all_ok and self._pending_batch_ok and self._last_user_text and self._pending_batch_lines:
            if self.cfg.mode == "drive":
                if self._memory.record(self._last_user_text, self._pending_batch_lines):
                    self.on_log(
                        f'learned: "{self._last_user_text[:60]}" ({len(self._pending_batch_lines)} step(s))', "info"
                    )

    async def _run_one_command(self, raw_line: str) -> tuple[bool, str]:
        try:
            cmd = parse_line(raw_line)
        except Exception as exc:
            return False, f"bad_command: {exc}"
        if cmd.verb == "open":
            if self.cfg.mode != "drive":
                return True, ""
            target = str(cmd.args.get("text") or cmd.args.get("target") or "")
            return await asyncio.to_thread(launch_allowlisted_app, target)
        if cmd.verb == "press":
            raw_keys = cmd.args.get("keys") or ([cmd.args["key"]] if "key" in cmd.args else [])
            if isinstance(raw_keys, str):
                raw_keys = [k.strip() for k in raw_keys.split("+")]
            if _would_close_self(cmd.verb, raw_keys):
                return False, "refused: blocked close shortcut aimed at Anwin Fall itself"
        assert self._executor is not None
        res = await self._executor.execute(cmd, self._last_frame)
        if res.error:
            return False, res.error
        return True, ""

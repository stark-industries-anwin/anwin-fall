"""Native Windows GUI for Freefall (tkinter + ttk).

Starts/stops the local loopback brain with an ephemeral FREEFALL_OWNER_TOKEN,
lets the user choose model/provider, capture scope (full screen or a live
Private-mode app window), mode (dry-run, guide, background, drive with an
explicit consent dialog), and runs `freefall-windows.exe` with live output.
"""

from __future__ import annotations

import ctypes
import os
import queue
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, scrolledtext, ttk
from urllib.parse import urlparse

from .audio.utterance import clean_transcript, heard_speech, is_stop
from .audio.vad import EnergyVAD
from .config import Config
from .windows_hotkey import (
    DEFAULT_TOGGLE_HOTKEY,
    TOGGLE_HOTKEYS,
    TOGGLE_TK_BINDS,
    ToggleHotkeyState,
    hotkey_is_down,
    safe_brain_env,
    safe_client_env,
)

DEFAULT_BRAIN_URL = "ws://127.0.0.1:8765/v1/session"

PROVIDER_PRESETS = [
    "gemini:gemini-3.8-flash",
    "gemini:gemini-4-hydrogen",
    "gemini:gemini-3.5-flash-lite",
    "fake:demo",
    "ollama:qwen2.5vl:3b",
    "ollama:gemma3:4b",
    "openai:gpt-4.1",
    "anthropic:claude-sonnet-4-20250514",
    "openrouter:google/gemini-3.5-flash-lite",
]

THINKING_PRESETS = ["default", "low", "medium", "high"]

STT_PRESETS = [
    "gemini:gemini-3.5-flash-lite",
    "parakeet:v3",
    "whisper:small",
    "openai:gpt-4o-mini-transcribe",
    "groq:whisper-large-v3-turbo",
]

PROVIDER_KEY_ENV = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
}

BG = "#111318"
CARD = "#1a1d26"
BORDER = "#2a2f3d"
TEXT = "#eef1f6"
MUTED = "#94a0b8"
ACCENT = "#4f8cff"
ACCENT_HOVER = "#6b9fff"
DANGER = "#e55353"
OK = "#3fb950"
WARN = "#d29922"


def find_client_exe(repo_root: Path) -> Path | None:
    """Locate the built freefall-windows.exe binary."""
    candidates = [
        repo_root / "bin" / "freefall-windows.exe",
        Path(r"C:\ft\release\freefall-windows.exe"),
        Path(r"C:\ft\debug\freefall-windows.exe"),
        repo_root / "clients" / "target" / "release" / "freefall-windows.exe",
        repo_root / "clients" / "target" / "debug" / "freefall-windows.exe",
        Path(r"C:\Program Files\Freefall\bin\freefall-windows.exe"),
    ]
    for p in candidates:
        try:
            if p.is_file():
                return p
        except OSError:
            continue
    found = shutil.which("freefall-windows")
    return Path(found) if found else None


def list_running_apps() -> list[str]:
    """Return sorted executable base names of visible top-level Windows apps."""
    if sys.platform != "win32":
        return []
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    SKIP = {
        "applicationframehost",
        "textinputhost",
        "shellexperiencehost",
        "startmenuexperiencehost",
        "searchhost",
        "windowsterminal",
        "systemsettings",
        "lockapp",
    }
    names: set[str] = set()

    EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def callback(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        pid = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == 0:
            return True
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if not handle:
            return True
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = ctypes.c_ulong(len(buf))
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                stem = Path(buf.value).stem
                if stem and stem.lower() not in SKIP:
                    names.add(stem)
        finally:
            kernel32.CloseHandle(handle)
        return True

    user32.EnumWindows(EnumWindowsProc(callback), 0)
    return sorted(names, key=str.lower)


def is_port_open(host: str, port: int, timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def enable_dark_titlebar(window: tk.Tk) -> None:
    if sys.platform != "win32":
        return
    try:
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
        value = ctypes.c_int(1)
        # DWMWA_USE_IMMERSIVE_DARK_MODE = 20 (Windows 11 / 10 20H1+)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(value), ctypes.sizeof(value))
    except Exception:
        pass


def is_windows_admin() -> bool:
    """Return True when the current Windows process holds Administrator rights."""
    if sys.platform != "win32":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


LOCAL_SPEECH_MODELS = [
    ("parakeet:v3", "Best English/EU accuracy (~600 MB)"),
    ("canary:180m-flash", "Smallest & fastest on CPU (~180 MB)"),
    ("whisper:small", "Multilingual Whisper Small (~250 MB)"),
    ("whisper:turbo", "Higher-accuracy Whisper Turbo (~550 MB)"),
]


class ScreenOverlay:
    """Click-through always-on-top screen border overlay (matches macOS Overlay.swift).

    Shows a subtle colored glow frame around the primary screen only while Freefall
    is actively recording, transcribing, thinking, or working. Never steals focus
    and passes all mouse clicks straight through to apps underneath.
    """

    TRANSPARENT_COLOR = "#010203"

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.win = tk.Toplevel(root)
        self.win.title("Freefall Overlay")
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.configure(bg=self.TRANSPARENT_COLOR)
        self.enabled = True
        self._visible = False

        sw = self.win.winfo_screenwidth()
        sh = self.win.winfo_screenheight()
        self.win.geometry(f"{sw}x{sh}+0+0")

        self.canvas = tk.Canvas(
            self.win,
            width=sw,
            height=sh,
            bg=self.TRANSPARENT_COLOR,
            highlightthickness=0,
            bd=0,
        )
        self.canvas.pack(fill="both", expand=True)
        self._border_rect = self.canvas.create_rectangle(2, 2, sw - 2, sh - 2, outline=ACCENT, width=4)
        self._pill_bg = self.canvas.create_rectangle(
            sw // 2 - 110, 6, sw // 2 + 110, 30, fill=CARD, outline=ACCENT, width=1
        )
        self._pill_text = self.canvas.create_text(sw // 2, 18, text="FREEFALL", fill=TEXT, font=("Segoe UI", 9, "bold"))

        if sys.platform == "win32":
            try:
                self.win.wm_attributes("-transparentcolor", self.TRANSPARENT_COLOR)
                self.win.update_idletasks()
                hwnd = ctypes.windll.user32.GetParent(self.win.winfo_id())
                GWL_EXSTYLE = -20
                WS_EX_LAYERED = 0x00080000
                WS_EX_TRANSPARENT = 0x00000020
                WS_EX_NOACTIVATE = 0x08000000
                WS_EX_TOOLWINDOW = 0x00000080
                style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
                ctypes.windll.user32.SetWindowLongW(
                    hwnd,
                    GWL_EXSTYLE,
                    style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW,
                )
            except Exception:
                pass
        self.win.withdraw()

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = enabled
        if not enabled:
            self.hide()

    def update(self, status_text: str, color: str) -> None:
        if not self.enabled:
            self.hide()
            return
        low = status_text.lower()
        active = any(
            k in low
            for k in ("listening", "recording", "hearing", "transcribing", "running", "auditing", "thinking", "working")
        )
        if not active:
            self.hide()
            return
        label = status_text.upper()
        if "RECORDING" in label or "HEARING" in label:
            label = "FREEFALL • RECORDING"
        elif "LISTENING" in label:
            label = "FREEFALL • LISTENING"
        elif "TRANSCRIBING" in label:
            label = "FREEFALL • TRANSCRIBING"
        elif "AUDITING" in label or "THINKING" in label:
            label = "FREEFALL • THINKING"
        else:
            label = "FREEFALL • WORKING"
        self.canvas.itemconfig(self._border_rect, outline=color)
        self.canvas.itemconfig(self._pill_bg, outline=color)
        self.canvas.itemconfig(self._pill_text, text=label, fill=color)
        if not self._visible:
            self.win.deiconify()
            self.win.attributes("-topmost", True)
            self._visible = True

    def hide(self) -> None:
        if self._visible:
            self.win.withdraw()
            self._visible = False

    def destroy(self) -> None:
        try:
            self.win.destroy()
        except Exception:
            pass


class SpeechModelsDialog:
    """GUI manager for on-device speech models (mirrors macOS SpeechModel.swift)."""

    def __init__(self, app: FreefallWindowsGUI) -> None:
        self.app = app
        self.win = tk.Toplevel(app.root)
        self.win.title("On-Device Speech Models")
        self.win.geometry("560x360")
        self.win.configure(bg=BG)
        self.win.transient(app.root)
        self.win.grab_set()
        self._busy = False
        self._rows: dict[str, tuple[tk.Label, ttk.Button, ttk.Button, ttk.Button]] = {}

        ttk.Label(self.win, text="On-Device Speech Models (Offline, No API Key)", font=("Segoe UI", 12, "bold")).pack(
            anchor="w", padx=16, pady=(14, 4)
        )
        ttk.Label(
            self.win,
            text="Runs locally on CPU via onnx-asr + onnxruntime.",
            foreground=MUTED,
            background=BG,
        ).pack(anchor="w", padx=16, pady=(0, 10))

        card = ttk.Frame(self.win, style="Card.TFrame", padding=12)
        card.pack(fill="both", expand=True, padx=16, pady=(0, 8))

        for spec, desc in LOCAL_SPEECH_MODELS:
            row = ttk.Frame(card, style="Card.TFrame")
            row.pack(fill="x", pady=5)
            info = ttk.Frame(row, style="Card.TFrame")
            info.pack(side="left", fill="x", expand=True)
            ttk.Label(info, text=spec, style="Card.TLabel", font=("Consolas", 10, "bold")).pack(anchor="w")
            ttk.Label(info, text=desc, style="Muted.TLabel").pack(anchor="w")

            status = tk.Label(row, text="...", bg=CARD, fg=MUTED, font=("Segoe UI", 9, "bold"), width=8)
            status.pack(side="left", padx=(6, 8))
            use_btn = ttk.Button(row, text="Use", style="Ghost.TButton", command=lambda s=spec: self._use(s))
            use_btn.pack(side="left", padx=(0, 4))
            inst_btn = ttk.Button(row, text="Install", style="Primary.TButton", command=lambda s=spec: self._install(s))
            inst_btn.pack(side="left", padx=(0, 4))
            rem_btn = ttk.Button(row, text="Remove", style="Danger.TButton", command=lambda s=spec: self._remove(s))
            rem_btn.pack(side="left")
            self._rows[spec] = (status, use_btn, inst_btn, rem_btn)

        bottom = tk.Frame(self.win, bg=BG)
        bottom.pack(fill="x", padx=16, pady=(0, 12))
        self.progress = ttk.Progressbar(bottom, mode="determinate", maximum=100)
        self.progress.pack(fill="x", pady=(0, 4))
        self.msg = tk.Label(bottom, text="Checking installed models...", bg=BG, fg=MUTED, font=("Segoe UI", 9))
        self.msg.pack(side="left")
        ttk.Button(bottom, text="Refresh", style="Ghost.TButton", command=self.refresh).pack(side="right")

        self.refresh()

    def _set_msg(self, text: str, color: str = MUTED) -> None:
        self.msg.configure(text=text, fg=color)

    def _set_controls(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        for _status, _use, inst_btn, rem_btn in self._rows.values():
            inst_btn.configure(state=state)
            rem_btn.configure(state=state)

    def refresh(self) -> None:
        def worker() -> None:
            statuses: dict[str, str] = {}
            try:
                proc = subprocess.run(
                    [sys.executable, "-B", "-m", "freefall.cli", "speech-model", "status"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
                )
                for line in proc.stdout.splitlines():
                    parts = line.strip().split()
                    if len(parts) == 2 and parts[0] in self._rows:
                        statuses[parts[0]] = parts[1]
            except Exception as exc:
                self.win.after(0, lambda e=exc: self._set_msg(f"Status error: {e}", DANGER))
                return

            def apply() -> None:
                for spec, (lbl, use_btn, inst_btn, rem_btn) in self._rows.items():
                    st = statuses.get(spec, "unknown")
                    if st == "ready":
                        lbl.configure(text="READY", fg=OK)
                        use_btn.configure(state="normal")
                        inst_btn.configure(state="disabled")
                        rem_btn.configure(state="normal")
                    else:
                        lbl.configure(text="missing", fg=MUTED)
                        use_btn.configure(state="disabled")
                        inst_btn.configure(state="normal")
                        rem_btn.configure(state="disabled")
                self._set_msg("Select a ready model or click Install.")

            if self.win.winfo_exists():
                self.win.after(0, apply)

        threading.Thread(target=worker, daemon=True).start()

    def _use(self, spec: str) -> None:
        self.app.stt_var.set(spec)
        self.app._stt_instance = None
        self.app._stt_spec = None
        self.app._emit(f"Voice STT switched to {spec}.", "ok")
        self._set_msg(f"Active Voice STT set to {spec}", OK)

    def _install(self, spec: str) -> None:
        if self._busy:
            return
        self._busy = True
        self._set_controls(False)
        self.progress["value"] = 0
        self._set_msg(f"Downloading {spec}...", ACCENT)

        def worker() -> None:
            ok = False
            err = ""
            try:
                proc = subprocess.Popen(
                    [sys.executable, "-B", "-m", "freefall.cli", "speech-model", "install", spec],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                    creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
                )
                if proc.stdout:
                    for line in proc.stdout:
                        line = line.strip()
                        if line.startswith("progress "):
                            try:
                                pct = float(line.split()[1]) * 100.0
                                self.win.after(0, lambda p=pct: self.progress.configure(value=p))
                                self.win.after(0, lambda p=pct: self._set_msg(f"Downloading {spec}: {p:.0f}%", ACCENT))
                            except ValueError:
                                pass
                        elif line == "ready":
                            ok = True
                        elif line.startswith("error "):
                            err = line[6:]
                proc.wait()
            except Exception as exc:
                err = str(exc)

            def done() -> None:
                self._busy = False
                if ok:
                    self.progress["value"] = 100
                    self._set_msg(f"{spec} is ready!", OK)
                    self.app._emit(f"Speech model {spec} installed.", "ok")
                else:
                    self._set_msg(f"Install failed: {err or 'unknown error'}", DANGER)
                self.refresh()

            if self.win.winfo_exists():
                self.win.after(0, done)

        threading.Thread(target=worker, daemon=True).start()

    def _remove(self, spec: str) -> None:
        if self._busy:
            return
        if not messagebox.askyesno("Remove Speech Model", f"Remove {spec} from disk?", parent=self.win):
            return
        self._busy = True
        self._set_controls(False)
        self._set_msg(f"Removing {spec}...", WARN)

        def worker() -> None:
            try:
                subprocess.run(
                    [sys.executable, "-B", "-m", "freefall.cli", "speech-model", "remove", spec],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
                )
            finally:

                def done() -> None:
                    self._busy = False
                    self._set_msg(f"Removed {spec}.", MUTED)
                    self.refresh()

                if self.win.winfo_exists():
                    self.win.after(0, done)

        threading.Thread(target=worker, daemon=True).start()


class FloatingHUD:
    """Always-on-top draggable floating Freefall pill showing live state and quick controls."""

    def __init__(self, app: FreefallWindowsGUI) -> None:
        self.app = app
        self.win = tk.Toplevel(app.root)
        self.win.title("Freefall HUD")
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.configure(bg=BORDER)

        sw = self.win.winfo_screenwidth()
        self.win.geometry(f"+{max(20, sw - 410)}+24")

        self._drag_x = 0
        self._drag_y = 0

        inner = tk.Frame(self.win, bg=CARD, padx=10, pady=7)
        inner.pack(padx=1, pady=1)

        # Status dot + label (draggable handle)
        self.dot = tk.Canvas(inner, width=11, height=11, bg=CARD, highlightthickness=0)
        self.dot.pack(side="left", padx=(0, 6))
        self.dot_id = self.dot.create_oval(1, 1, 10, 10, fill=MUTED, outline="")

        self.state_label = tk.Label(
            inner,
            text="Idle",
            bg=CARD,
            fg=TEXT,
            font=("Segoe UI", 9, "bold"),
            width=13,
            anchor="w",
        )
        self.state_label.pack(side="left", padx=(0, 8))

        # Quick controls: Mute/Unmute (mic), Start/Stop, Show GUI
        btn_style = dict(
            relief="flat",
            bd=0,
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
            padx=8,
            pady=3,
            takefocus=0,
        )
        self.mic_btn = tk.Button(
            inner,
            text="Muted",
            bg="#2b3142",
            fg=TEXT,
            activebackground="#3b435a",
            activeforeground=TEXT,
            command=app._toggle_listen,
            **btn_style,
        )
        self.mic_btn.pack(side="left", padx=(0, 5))

        self.action_btn = tk.Button(
            inner,
            text="Start",
            bg=ACCENT,
            fg="#ffffff",
            activebackground=ACCENT_HOVER,
            activeforeground="#ffffff",
            command=self._on_action,
            **btn_style,
        )
        self.action_btn.pack(side="left", padx=(0, 5))

        self.gui_btn = tk.Button(
            inner,
            text="GUI",
            bg="#252a37",
            fg=MUTED,
            activebackground="#32394a",
            activeforeground=TEXT,
            command=app._show_main_window,
            **btn_style,
        )
        self.gui_btn.pack(side="left")

        for widget in (inner, self.dot, self.state_label):
            widget.bind("<ButtonPress-1>", self._start_drag)
            widget.bind("<B1-Motion>", self._do_drag)

    def _start_drag(self, event: tk.Event) -> None:
        self._drag_x = event.x_root - self.win.winfo_x()
        self._drag_y = event.y_root - self.win.winfo_y()

    def _do_drag(self, event: tk.Event) -> None:
        x = event.x_root - self._drag_x
        y = event.y_root - self._drag_y
        self.win.geometry(f"+{x}+{y}")

    def _on_action(self) -> None:
        if self.app.client_proc and self.app.client_proc.poll() is None:
            self.app._stop_task()
        elif self.app.brain_proc and self.app.brain_proc.poll() is None:
            self.app._stop_brain()
        else:
            self.app._start_brain()

    def update(self, status_text: str, color: str, listening: bool, task_running: bool, brain_running: bool) -> None:
        short = status_text
        if status_text.startswith("Brain ready"):
            short = "Ready"
        elif status_text.startswith("Brain stopped"):
            short = "Idle"
        elif status_text.startswith("Hearing"):
            short = "Listening"
        elif status_text.startswith("Running"):
            short = "Working..."
        elif status_text.startswith("Auditing"):
            short = "Thinking..."
        self.state_label.configure(text=short[:15], fg=TEXT if color != MUTED else MUTED)
        self.dot.itemconfig(self.dot_id, fill=color)
        if listening:
            self.mic_btn.configure(text="Mic ON", bg=OK, fg="#0b150e")
        else:
            self.mic_btn.configure(text="Muted", bg="#2b3142", fg=TEXT)
        if task_running:
            self.action_btn.configure(text="Stop", bg=DANGER, fg="#ffffff")
        elif brain_running:
            self.action_btn.configure(text="Stop", bg="#5a2e33", fg="#ffffff")
        else:
            self.action_btn.configure(text="Start", bg=ACCENT, fg="#ffffff")

    def show(self) -> None:
        self.win.deiconify()
        self.win.lift()

    def hide(self) -> None:
        self.win.withdraw()

    def destroy(self) -> None:
        try:
            self.win.destroy()
        except Exception:
            pass


class FreefallWindowsGUI:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.is_admin = is_windows_admin()
        self.root.title("Freefall for Windows [ADMIN]" if self.is_admin else "Freefall for Windows")
        self.root.geometry("820x740")
        self.root.minsize(680, 580)
        self.root.configure(bg=BG)

        self.repo_root = Path(__file__).resolve().parents[2]
        self.brain_proc: subprocess.Popen[str] | None = None
        self.client_proc: subprocess.Popen[str] | None = None
        self.owner_token: str | None = None
        self.log_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self.drive_consent_given = False
        self.listening = False
        self.listen_stop = threading.Event()
        self.listen_thread: threading.Thread | None = None
        self._stt_instance = None
        self._stt_spec = None

        self.url_var = tk.StringVar(value=DEFAULT_BRAIN_URL)
        self.provider_var = tk.StringVar(value=PROVIDER_PRESETS[0])
        self.thinking_var = tk.StringVar(value="low")
        self.api_key_var = tk.StringVar(value="")
        self.stt_var = tk.StringVar(value=STT_PRESETS[0])
        self.voice_mode_var = tk.StringVar(value="toggle-listen")
        self.toggle_hotkey_var = tk.StringVar(value=DEFAULT_TOGGLE_HOTKEY)
        self.mode_var = tk.StringVar(value="dry-run")
        self.scope_var = tk.StringVar(value="fullscreen")
        self.app_var = tk.StringVar(value="notepad")
        self.seconds_var = tk.StringVar(value="300")
        self.max_turns_var = tk.StringVar(value="30")
        self.hide_pw_var = tk.BooleanVar(value=True)
        self.auto_approve_var = tk.BooleanVar(value=False)
        self.allow_system_tools_var = tk.BooleanVar(value=False)
        self.audit_resume_var = tk.BooleanVar(value=False)
        self.max_audit_passes_var = tk.StringVar(value="2")
        self.overlay_var = tk.BooleanVar(value=True)
        self.fake_var = tk.BooleanVar(value=False)
        self._active_goal: str | None = None
        self._audit_attempt: int = 0
        self._user_stopped: bool = False
        self.hud_visible = True
        self._hotkey_stop = threading.Event()
        self._hotkey_state = ToggleHotkeyState(active=False, debounce_s=0.25)

        self._setup_styles()
        self._build_ui()
        enable_dark_titlebar(self.root)
        # Prevent toggle/PTT shortcut from activating focused buttons or inserting a space.
        self._bind_hotkey_suppressors()
        self.overlay = ScreenOverlay(self.root)
        self.hud = FloatingHUD(self)
        self._refresh_apps()
        self._update_client_status()
        self._sync_hud("Brain stopped", MUTED)

        # Always watch the global toggle shortcut in toggle-listen mode so
        # pressing Ctrl+Space wakes the mic immediately and pressing it again stops it.
        threading.Thread(target=self._hotkey_loop, daemon=True).start()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(100, self._drain_log_queue)

    def _setup_styles(self) -> None:
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(".", background=BG, foreground=TEXT, fieldbackground=CARD, font=("Segoe UI", 10))
        style.configure("Card.TFrame", background=CARD)
        style.configure("TLabel", background=BG, foreground=TEXT)
        style.configure("Card.TLabel", background=CARD, foreground=TEXT)
        style.configure("Muted.TLabel", background=CARD, foreground=MUTED, font=("Segoe UI", 9))
        style.configure("Title.TLabel", background=BG, foreground=TEXT, font=("Segoe UI", 15, "bold"))
        style.configure("TRadiobutton", background=CARD, foreground=TEXT)
        style.map("TRadiobutton", background=[("active", CARD)])
        style.configure("TCheckbutton", background=CARD, foreground=TEXT)
        style.map("TCheckbutton", background=[("active", CARD)])
        style.configure("TEntry", fieldbackground="#0f1116", foreground=TEXT, insertcolor=TEXT)
        style.configure("TCombobox", fieldbackground="#0f1116", foreground=TEXT)
        style.configure("Primary.TButton", background=ACCENT, foreground="#ffffff", padding=(14, 7), borderwidth=0)
        style.map("Primary.TButton", background=[("active", ACCENT_HOVER), ("disabled", "#364156")])
        style.configure("Danger.TButton", background=DANGER, foreground="#ffffff", padding=(14, 7), borderwidth=0)
        style.map("Danger.TButton", background=[("active", "#f06868"), ("disabled", "#4a2c2c")])
        style.configure("Ghost.TButton", background="#252a37", foreground=TEXT, padding=(10, 5), borderwidth=0)
        style.map("Ghost.TButton", background=[("active", "#32394a")])

    def _build_ui(self) -> None:
        pad = {"padx": 16, "pady": 8}

        # Header
        header = tk.Frame(self.root, bg=BG)
        header.pack(fill="x", padx=16, pady=(14, 6))
        ttk.Label(header, text="Freefall", style="Title.TLabel").pack(side="left")
        if self.is_admin:
            tk.Label(
                header,
                text="  ADMIN MODE  ",
                bg=DANGER,
                fg="#ffffff",
                font=("Segoe UI", 8, "bold"),
                padx=4,
                pady=2,
            ).pack(side="left", padx=(8, 0))
        else:
            ttk.Label(header, text="  Windows Desktop Preview", foreground=MUTED, background=BG).pack(side="left")

        self.brain_btn = ttk.Button(
            header, text="Start Brain", style="Primary.TButton", command=self._toggle_brain, takefocus=False
        )
        self.brain_btn.pack(side="right")

        if not self.is_admin and sys.platform == "win32":
            self.admin_btn = ttk.Button(
                header,
                text="Restart as Admin",
                style="Ghost.TButton",
                command=self._restart_as_admin,
                takefocus=False,
            )
            self.admin_btn.pack(side="right", padx=(0, 8))

        self.hud_btn = ttk.Button(
            header, text="Hide HUD", style="Ghost.TButton", command=self._toggle_hud, takefocus=False
        )
        self.hud_btn.pack(side="right", padx=(0, 8))

        self.listen_btn = ttk.Button(
            header, text="Voice: OFF", style="Ghost.TButton", command=self._toggle_listen, takefocus=False
        )
        self.listen_btn.pack(side="right", padx=(0, 8))

        self.status_dot = tk.Canvas(header, width=12, height=12, bg=BG, highlightthickness=0)
        self.status_dot.pack(side="right", padx=(10, 6))
        self.dot_id = self.status_dot.create_oval(1, 1, 11, 11, fill=MUTED, outline="")
        self.status_label = tk.Label(header, text="Brain stopped", bg=BG, fg=MUTED, font=("Segoe UI", 9))
        self.status_label.pack(side="right")

        # Brain & Model card
        cfg_card = ttk.Frame(self.root, style="Card.TFrame", padding=12)
        cfg_card.pack(fill="x", **pad)
        cfg_card.columnconfigure(1, weight=1)
        cfg_card.columnconfigure(3, weight=1)

        ttk.Label(cfg_card, text="Model / Provider:", style="Card.TLabel").grid(
            row=0, column=0, sticky="w", padx=(0, 8), pady=4
        )
        self.provider_combo = ttk.Combobox(cfg_card, textvariable=self.provider_var, values=PROVIDER_PRESETS)
        self.provider_combo.grid(row=0, column=1, sticky="ew", padx=(0, 12), pady=4)

        ttk.Label(cfg_card, text="API Key (session only):", style="Card.TLabel").grid(
            row=0, column=2, sticky="w", padx=(0, 8), pady=4
        )
        ttk.Entry(cfg_card, textvariable=self.api_key_var, show="*").grid(row=0, column=3, sticky="ew", pady=4)

        ttk.Label(cfg_card, text="Brain URL:", style="Card.TLabel").grid(
            row=1, column=0, sticky="w", padx=(0, 8), pady=4
        )
        ttk.Entry(cfg_card, textvariable=self.url_var).grid(row=1, column=1, sticky="ew", padx=(0, 12), pady=4)

        ttk.Label(cfg_card, text="Voice STT:", style="Card.TLabel").grid(
            row=1, column=2, sticky="w", padx=(0, 8), pady=4
        )
        stt_box = ttk.Frame(cfg_card, style="Card.TFrame")
        stt_box.grid(row=1, column=3, sticky="ew", pady=4)
        self.stt_combo = ttk.Combobox(stt_box, textvariable=self.stt_var, values=STT_PRESETS)
        self.stt_combo.pack(side="left", fill="x", expand=True, padx=(0, 6))
        ttk.Button(stt_box, text="Models", style="Ghost.TButton", command=self._open_speech_models).pack(side="right")

        ttk.Label(cfg_card, text="Thinking Effort:", style="Card.TLabel").grid(
            row=2, column=0, sticky="w", padx=(0, 8), pady=4
        )
        self.thinking_combo = ttk.Combobox(
            cfg_card,
            textvariable=self.thinking_var,
            values=THINKING_PRESETS,
            state="readonly",
        )
        self.thinking_combo.grid(row=2, column=1, sticky="ew", padx=(0, 12), pady=4)

        self.client_status = ttk.Label(cfg_card, text="Client: checking...", style="Muted.TLabel")
        self.client_status.grid(row=2, column=2, columnspan=2, sticky="w", pady=(2, 0))

        ttk.Label(cfg_card, text="Voice Mode:", style="Card.TLabel").grid(
            row=3, column=0, sticky="w", padx=(0, 8), pady=4
        )
        self.voice_mode_combo = ttk.Combobox(
            cfg_card,
            textvariable=self.voice_mode_var,
            values=["toggle-listen", "push-to-talk", "auto-listen"],
            state="readonly",
        )
        self.voice_mode_combo.grid(row=3, column=1, sticky="ew", padx=(0, 12), pady=4)

        ttk.Label(cfg_card, text="Toggle Hotkey:", style="Card.TLabel").grid(
            row=3, column=2, sticky="w", padx=(0, 8), pady=4
        )
        hotkey_box = ttk.Frame(cfg_card, style="Card.TFrame")
        hotkey_box.grid(row=3, column=3, sticky="ew", pady=4)
        self.hotkey_combo = ttk.Combobox(
            hotkey_box,
            textvariable=self.toggle_hotkey_var,
            values=list(TOGGLE_HOTKEYS.keys()),
            state="readonly",
            width=18,
        )
        self.hotkey_combo.pack(side="left", padx=(0, 8))
        ttk.Label(
            hotkey_box,
            text="Press once to wake mic, again to turn off",
            style="Muted.TLabel",
        ).pack(side="left")

        # Session controls card
        ctrl_card = ttk.Frame(self.root, style="Card.TFrame", padding=12)
        ctrl_card.pack(fill="x", **pad)

        mode_row = ttk.Frame(ctrl_card, style="Card.TFrame")
        mode_row.pack(fill="x", pady=(0, 8))
        ttk.Label(mode_row, text="Mode:", style="Card.TLabel", width=8).pack(side="left")
        for m, label in [
            ("dry-run", "Dry-run (plan only)"),
            ("guide", "Guide"),
            ("background", "Background (app only)"),
            ("drive", "Drive (full control)"),
        ]:
            ttk.Radiobutton(mode_row, text=label, value=m, variable=self.mode_var).pack(side="left", padx=(0, 12))

        scope_row = ttk.Frame(ctrl_card, style="Card.TFrame")
        scope_row.pack(fill="x", pady=(0, 6))
        ttk.Label(scope_row, text="Scope:", style="Card.TLabel", width=8).pack(side="left")
        ttk.Radiobutton(scope_row, text="Full screen", value="fullscreen", variable=self.scope_var).pack(
            side="left", padx=(0, 10)
        )
        ttk.Radiobutton(scope_row, text="Private app:", value="private", variable=self.scope_var).pack(
            side="left", padx=(0, 6)
        )
        self.app_combo = ttk.Combobox(scope_row, textvariable=self.app_var, width=22)
        self.app_combo.pack(side="left", padx=(0, 6))
        ttk.Button(scope_row, text="Refresh", style="Ghost.TButton", command=self._refresh_apps).pack(
            side="left", padx=(0, 16)
        )
        ttk.Label(scope_row, text="Timeout (s):", style="Card.TLabel").pack(side="left", padx=(0, 6))
        ttk.Entry(scope_row, textvariable=self.seconds_var, width=5).pack(side="left", padx=(0, 10))
        ttk.Label(scope_row, text="Max turns:", style="Card.TLabel").pack(side="left", padx=(0, 4))
        ttk.Entry(scope_row, textvariable=self.max_turns_var, width=4).pack(side="left")

        opt_row = ttk.Frame(ctrl_card, style="Card.TFrame")
        opt_row.pack(fill="x")
        ttk.Checkbutton(
            opt_row,
            text="Hide password managers & fields",
            variable=self.hide_pw_var,
        ).pack(side="left", padx=(0, 14))
        ttk.Checkbutton(
            opt_row,
            text="Auto-approve non-critical",
            variable=self.auto_approve_var,
            command=self._on_auto_approve_toggle,
        ).pack(side="left", padx=(0, 12))
        ttk.Checkbutton(
            opt_row,
            text="Audit & resume until done",
            variable=self.audit_resume_var,
        ).pack(side="left", padx=(0, 6))
        ttk.Entry(opt_row, textvariable=self.max_audit_passes_var, width=3).pack(side="left", padx=(0, 12))
        ttk.Checkbutton(
            opt_row,
            text="Overlay",
            variable=self.overlay_var,
            command=self._toggle_overlay,
        ).pack(side="left", padx=(0, 12))
        ttk.Checkbutton(opt_row, text="Offline (--fake)", variable=self.fake_var).pack(side="left")

        admin_row = ttk.Frame(ctrl_card, style="Card.TFrame")
        admin_row.pack(fill="x", pady=(6, 0))
        ttk.Checkbutton(
            admin_row,
            text="Allow Admin / System Tools (Services, Regedit, Device Manager, Terminal — each asks first)",
            variable=self.allow_system_tools_var,
            command=self._on_allow_system_tools_toggle,
        ).pack(side="left")
        if self.is_admin:
            ttk.Label(
                admin_row,
                text="  • Running elevated (can control Admin windows & Settings)",
                foreground=DANGER,
                background=CARD,
                font=("Segoe UI", 9, "bold"),
            ).pack(side="left")

        # Prompt card
        prompt_card = ttk.Frame(self.root, style="Card.TFrame", padding=12)
        prompt_card.pack(fill="x", **pad)
        ttk.Label(
            prompt_card, text="Task Request (Ctrl+Enter to run, press Esc twice anytime to stop):", style="Muted.TLabel"
        ).pack(anchor="w", pady=(0, 6))
        self.prompt_text = tk.Text(
            prompt_card,
            height=3,
            bg="#0f1116",
            fg=TEXT,
            insertbackground=TEXT,
            relief="flat",
            font=("Segoe UI", 10),
            wrap="word",
        )
        self.prompt_text.pack(fill="x", pady=(0, 8))
        self.prompt_text.bind("<Control-Return>", lambda _e: self._run_task())

        btn_row = ttk.Frame(prompt_card, style="Card.TFrame")
        btn_row.pack(fill="x")
        self.run_btn = ttk.Button(btn_row, text="Run Task", style="Primary.TButton", command=self._run_task)
        self.run_btn.pack(side="left", padx=(0, 8))
        self.stop_btn = ttk.Button(
            btn_row, text="Stop", style="Danger.TButton", command=self._stop_task, state="disabled"
        )
        self.stop_btn.pack(side="left")
        ttk.Button(btn_row, text="Clear Log", style="Ghost.TButton", command=self._clear_log).pack(side="right")

        # Output log
        log_frame = ttk.Frame(self.root, style="Card.TFrame", padding=10)
        log_frame.pack(fill="both", expand=True, padx=16, pady=(4, 14))
        self.log = scrolledtext.ScrolledText(
            log_frame,
            bg="#0c0e13",
            fg=TEXT,
            relief="flat",
            font=("Consolas", 9),
            state="disabled",
            wrap="word",
        )
        self.log.pack(fill="both", expand=True)
        self.log.tag_config("info", foreground=MUTED)
        self.log.tag_config("ok", foreground=OK)
        self.log.tag_config("warn", foreground=WARN)
        self.log.tag_config("err", foreground=DANGER)
        self.log.tag_config("say", foreground="#79c0ff")

    def _emit(self, text: str, tag: str = "") -> None:
        self.log_queue.put((text, tag))

    def _drain_log_queue(self) -> None:
        while True:
            try:
                text, tag = self.log_queue.get_nowait()
            except queue.Empty:
                break
            self.log.configure(state="normal")
            self.log.insert("end", text + "\n", tag or "")
            self.log.see("end")
            self.log.configure(state="disabled")
        self.root.after(100, self._drain_log_queue)

    def _clear_log(self) -> None:
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")

    def _set_status(self, text: str, color: str) -> None:
        self.status_label.configure(text=text, fg=color)
        self.status_dot.itemconfig(self.dot_id, fill=color)
        self._sync_hud(text, color)

    def _sync_hud(self, text: str, color: str) -> None:
        hud = getattr(self, "hud", None)
        if hud:
            task_running = self.client_proc is not None and self.client_proc.poll() is None
            brain_running = self.brain_proc is not None and self.brain_proc.poll() is None
            hud.update(text, color, self.listening, task_running, brain_running)
        overlay = getattr(self, "overlay", None)
        if overlay:
            overlay.update(text, color)

    def _toggle_overlay(self) -> None:
        overlay = getattr(self, "overlay", None)
        if overlay:
            overlay.set_enabled(self.overlay_var.get())

    def _bind_hotkey_suppressors(self) -> None:
        for seq in TOGGLE_TK_BINDS.values():
            try:
                self.root.bind_all(seq, lambda _e: "break")
            except Exception:
                pass

    def _on_auto_approve_toggle(self) -> None:
        if not self.auto_approve_var.get():
            return
        admin_note = (
            "\n\nWARNING: Freefall is currently running as ADMINISTRATOR — auto-approve increases the risk "
            "from untrusted webpages or documents."
            if self.is_admin
            else ""
        )
        ok = messagebox.askyesno(
            "Enable Auto-Approve?",
            "This automatically approves non-critical actions (like typing and file actions).\n\n"
            "Critical actions (credentials, payments, signatures, closing apps, and admin tool launches) "
            "will STILL prompt with a confirmation dialog."
            f"{admin_note}\n\n"
            "Do you want to enable auto-approve for non-critical actions?",
            icon="warning",
            parent=self.root,
        )
        if not ok:
            self.auto_approve_var.set(False)

    def _on_allow_system_tools_toggle(self) -> None:
        if not self.allow_system_tools_var.get():
            return
        ok = messagebox.askyesno(
            "Allow Admin / System Tools?",
            "This allows Freefall to request opening allowlisted Windows admin & settings tools "
            "(Services, Device Manager, Event Viewer, Disk Management, Firewall, Regedit, "
            "PowerShell, Command Prompt, Windows Terminal, and Control Panel applets).\n\n"
            "Every launch will STILL require your Yes/No confirmation popup (default No), "
            "and no arbitrary shell commands are allowed.\n\n"
            "Enable for this session?",
            icon="warning",
            parent=self.root,
        )
        if not ok:
            self.allow_system_tools_var.set(False)

    def _restart_as_admin(self) -> None:
        if sys.platform != "win32":
            return
        ok = messagebox.askyesno(
            "Restart as Administrator?",
            "Running Freefall as Administrator lets it control elevated Windows 11 apps "
            "(Task Manager, Settings, Regedit, Services, etc.) and makes Esc+Esc work on admin windows.\n\n"
            "SECURITY WARNING: Only use Admin Mode while actively changing system settings. "
            "Avoid browsing untrusted websites/emails in Admin Mode due to prompt-injection risk.\n\n"
            "Restart with a Windows UAC prompt now?",
            icon="warning",
            parent=self.root,
        )
        if not ok:
            return
        try:
            # ShellExecuteW returns > 32 on success; 0..32 means cancelled/error.
            res = ctypes.windll.shell32.ShellExecuteW(
                None,
                "runas",
                sys.executable,
                "-m freefall.windows_gui",
                str(self.repo_root),
                1,
            )
            if int(res) > 32:
                self._on_close()
            else:
                self._emit("Administrator elevation cancelled or refused by Windows.", "warn")
        except Exception as exc:
            self._emit(f"Failed to restart as Administrator: {exc}", "err")

    def _play_chime(self, wake: bool) -> None:
        if sys.platform != "win32":
            return

        def beep() -> None:
            try:
                import winsound

                if wake:
                    winsound.Beep(660, 70)
                    winsound.Beep(880, 90)
                else:
                    winsound.Beep(660, 70)
                    winsound.Beep(440, 90)
            except Exception:
                pass

        threading.Thread(target=beep, daemon=True).start()

    def _open_speech_models(self) -> None:
        SpeechModelsDialog(self)

    def _toggle_hud(self) -> None:
        if self.hud_visible:
            self.hud.hide()
            self.hud_visible = False
            self.hud_btn.configure(text="Show HUD")
        else:
            self.hud.show()
            self.hud_visible = True
            self.hud_btn.configure(text="Hide HUD")

    def _show_main_window(self) -> None:
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def _refresh_apps(self) -> None:
        apps = list_running_apps()
        self.app_combo["values"] = apps
        if apps and self.app_var.get() not in apps:
            for preferred in ("Notepad", "notepad", "CalculatorApp", "chrome", "msedge"):
                if preferred in apps:
                    self.app_var.set(preferred)
                    break

    def _update_client_status(self) -> None:
        exe = find_client_exe(self.repo_root)
        if exe:
            self.client_status.configure(text=f"Client: {exe.name}", foreground=OK)
        else:
            self.client_status.configure(text="Client: freefall-windows.exe not built yet", foreground=WARN)

    def _parse_url(self) -> tuple[str, int]:
        parsed = urlparse(self.url_var.get().strip() or DEFAULT_BRAIN_URL)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 8765
        return host, port

    def _toggle_brain(self) -> None:
        if self.brain_proc and self.brain_proc.poll() is None:
            self._stop_brain()
        else:
            self._start_brain()

    def _start_brain(self) -> None:
        host, port = self._parse_url()
        if host not in {"127.0.0.1", "localhost", "::1"}:
            messagebox.showerror("Refused", "For safety, the GUI only starts the brain on loopback (127.0.0.1).")
            return
        if is_port_open(host, port):
            self._emit(f"A server is already listening on {host}:{port}; will connect to it.", "warn")
            self._set_status("External brain detected", WARN)
            return

        provider = self.provider_var.get().strip() or "fake:demo"
        vendor = provider.split(":", 1)[0].lower()
        api_key = self.api_key_var.get().strip()
        self.owner_token = secrets.token_hex(32)

        max_turns = self.max_turns_var.get().strip()
        if not max_turns or max_turns == "0":
            max_turns = "30"
        seconds = self.seconds_var.get().strip()
        if not seconds or seconds == "0":
            seconds = "300"
        thinking = self.thinking_var.get().strip().lower()
        env = safe_brain_env(
            os.environ,
            vendor=vendor,
            api_key=api_key,
            vendor_key_env=PROVIDER_KEY_ENV,
            owner_token=self.owner_token,
            max_turns=max_turns,
            seconds=seconds,
            thinking=thinking,
        )
        cmd = [
            sys.executable,
            "-B",
            "-m",
            "freefall.cli",
            "serve",
            "--host",
            host,
            "--port",
            str(port),
            "--provider",
            provider,
            "--only-named-hosted",
        ]
        self._emit(f"Starting brain on {host}:{port} with provider={provider} ...", "info")
        try:
            self.brain_proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=env,
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
        except Exception as exc:
            self._emit(f"Failed to start brain: {exc}", "err")
            self._set_status("Brain failed", DANGER)
            return

        self.brain_btn.configure(text="Stop Brain")
        self._set_status("Starting brain...", WARN)
        threading.Thread(target=self._watch_brain, args=(self.brain_proc, host, port), daemon=True).start()

    def _watch_brain(self, proc: subprocess.Popen[str], host: str, port: int) -> None:
        ready = False

        def check_ready() -> None:
            nonlocal ready
            for _ in range(120):
                if proc.poll() is not None:
                    return
                if is_port_open(host, port):
                    ready = True
                    self.root.after(0, lambda: self._set_status(f"Brain ready ({host}:{port})", OK))
                    self._emit(f"Brain is ready on ws://{host}:{port}/v1/session", "ok")
                    return
                threading.Event().wait(0.25)

        threading.Thread(target=check_ready, daemon=True).start()
        if proc.stdout:
            for line in proc.stdout:
                line = line.rstrip()
                if not line:
                    continue
                tag = "warn" if line.startswith("note:") else "info"
                self._emit(f"brain: {line}", tag)
        proc.wait()
        self.owner_token = None
        if not ready:
            self._emit(f"Brain exited before becoming ready (code {proc.returncode}).", "err")
        else:
            self._emit(f"Brain stopped (code {proc.returncode}).", "info")
        self.root.after(0, self._on_brain_stopped)

    def _on_brain_stopped(self) -> None:
        self.brain_btn.configure(text="Start Brain")
        self._set_status("Brain stopped", MUTED)

    def _stop_brain(self) -> None:
        proc = self.brain_proc
        self.brain_proc = None
        if proc and proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.close()
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                proc.kill()
        self._on_brain_stopped()

    def _run_task(self, override_text: str | None = None, is_audit: bool = False) -> None:
        if self.client_proc and self.client_proc.poll() is None:
            self._emit("A task is already running.", "warn")
            return
        exe = find_client_exe(self.repo_root)
        if not exe:
            messagebox.showerror(
                "Client Missing",
                "Could not find freefall-windows.exe.\n"
                "Build the hardened Windows 11 binary from source by running:\n"
                "  powershell -ExecutionPolicy Bypass -File .\\install_and_build.ps1",
            )
            return
        text = override_text if override_text is not None else self.prompt_text.get("1.0", "end").strip()
        if not text:
            messagebox.showwarning("Empty Request", "Enter a task request first.")
            return
        mode = self.mode_var.get()
        scope = self.scope_var.get()
        app_name = self.app_var.get().strip()
        if mode == "background" and scope != "private":
            messagebox.showwarning("Private App Needed", "Background mode requires selecting a Private app.")
            return
        if scope == "private" and not app_name:
            messagebox.showwarning("App Name Needed", "Select or enter an executable name (e.g. notepad).")
            return
        if mode == "drive" and not self.fake_var.get() and not self.drive_consent_given:
            ok = messagebox.askyesno(
                "Enable Drive Mode?",
                "Drive mode allows Freefall to move your mouse, click, and type real keyboard input.\n\n"
                "You can press Esc twice at any time to stop everything immediately.\n\n"
                "Do you want to allow Drive mode for this session?",
                icon="warning",
            )
            if not ok:
                return
            self.drive_consent_given = True

        seconds = self.seconds_var.get().strip()
        if not seconds or seconds == "0":
            seconds = "300"
        brain_url = self.url_var.get().strip() or DEFAULT_BRAIN_URL
        args = [
            str(exe),
            "--brain",
            brain_url,
            "--mode",
            mode,
            "--text",
            text,
            "--seconds",
            seconds,
            "--yes",
        ]
        if scope == "private":
            args.extend(["--private", app_name])
        if self.fake_var.get():
            args.append("--fake")
        if self.auto_approve_var.get():
            args.append("--auto-approve")
        else:
            args.append("--confirm-dialog")
        if self.allow_system_tools_var.get():
            args.append("--allow-system-tools")
        if not self.hide_pw_var.get():
            args.append("--show-password-managers")

        env = safe_client_env(os.environ, self.owner_token, brain_url)

        # Clear the task text field right away once a command is sent (text or voice).
        self.prompt_text.delete("1.0", "end")
        if not is_audit:
            self._active_goal = text
            self._audit_attempt = 0
            self._user_stopped = False

        label = f"[audit {self._audit_attempt}] " if is_audit else ""
        self._emit(
            f"\n> Running {label}[{mode}] ({scope}{' : ' + app_name if scope == 'private' else ''}): {text}", "ok"
        )
        self.run_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self._set_status("Auditing & resuming..." if is_audit else "Running task...", ACCENT)

        threading.Thread(target=self._exec_client, args=(args, env), daemon=True).start()

    def _exec_client(self, args: list[str], env: dict[str, str]) -> None:
        code = 1
        said_lines: list[str] = []
        error_lines: list[str] = []
        stopped_by_esc = False
        try:
            proc = subprocess.Popen(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=env,
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
            self.client_proc = proc
            if proc.stdout:
                for line in proc.stdout:
                    line = line.rstrip()
                    if not line:
                        continue
                    if line.startswith("say:"):
                        said_lines.append(line[4:].strip())
                        tag = "say"
                    elif line.startswith("stopped:"):
                        stopped_by_esc = True
                        tag = "warn"
                    elif line.startswith("error:") or "ok=false" in line:
                        error_lines.append(line)
                        tag = "err"
                    elif line.startswith("capture:") or line.startswith("log:"):
                        if "brain error" in line:
                            error_lines.append(line)
                        tag = "warn"
                    else:
                        tag = ""
                    self._emit(line, tag)
            code = proc.wait()
            tag = "ok" if code == 0 else "err"
            self._emit(f"[finished with exit code {code}]", tag)
        except Exception as exc:
            error_lines.append(str(exc))
            self._emit(f"Failed to run client: {exc}", "err")
        finally:
            self.client_proc = None
            self.root.after(0, lambda: self._on_task_finished(code, said_lines, error_lines, stopped_by_esc))

    def _should_audit_continue(
        self,
        said_lines: list[str],
        error_lines: list[str],
        stopped_by_esc: bool,
    ) -> bool:
        if not self.audit_resume_var.get() or self._user_stopped or stopped_by_esc:
            return False
        if not self._active_goal or self.fake_var.get():
            return False
        if self.mode_var.get() not in ("drive", "background"):
            return False
        try:
            max_passes = max(0, int(self.max_audit_passes_var.get().strip() or "0"))
        except ValueError:
            max_passes = 3
        if self._audit_attempt >= max_passes:
            return False
        # Stop if the model explicitly confirmed completion or refused.
        for s in said_lines:
            low = s.lower()
            if (
                low.startswith("done")
                or low.startswith("completed")
                or "already complete" in low
                or "task is complete" in low
                or "prompt injection" in low
            ):
                return False
        # Stop on hard API / network / brain errors so we don't spin on outages.
        hard_markers = (
            "unavailable",
            "high demand",
            "http 503",
            "http 429",
            "http 404",
            "http 401",
            "readtimeout",
            "cannot reach the brain",
            "os error 10054",
            "os error 10061",
            "missing_key",
            "bad_config",
            "no_target_app",
        )
        for e in error_lines:
            low = e.lower()
            if any(m in low for m in hard_markers):
                return False
        host, port = self._parse_url()
        if not is_port_open(host, port):
            return False
        return True

    def _on_task_finished(
        self,
        code: int = 0,
        said_lines: list[str] | None = None,
        error_lines: list[str] | None = None,
        stopped_by_esc: bool = False,
    ) -> None:
        if self._should_audit_continue(said_lines or [], error_lines or [], stopped_by_esc):
            goal = self._active_goal or ""
            self._audit_attempt += 1
            audit_prompt = (
                f'Original goal: "{goal}". '
                "First inspect the current screen and audit whether every part of this goal is completely finished. "
                "If it is already completely finished, stop immediately and reply starting with DONE: followed by a short summary. "
                "If anything is still incomplete, do NOT start from scratch — keep whatever apps or pages are already open "
                "and continue only the remaining steps from the current screen state until the goal is finished."
            )
            self._emit(
                f"[audit pass {self._audit_attempt}] Checking whether task is complete and resuming remaining steps...",
                "warn",
            )
            self.root.after(400, lambda p=audit_prompt: self._run_task(override_text=p, is_audit=True))
            return

        self._active_goal = None
        self._audit_attempt = 0
        self.run_btn.configure(state="normal")
        self.stop_btn.configure(state="disabled")
        if self.listening:
            self._set_status("Listening...", OK)
        elif self.brain_proc and self.brain_proc.poll() is None:
            host, port = self._parse_url()
            self._set_status(f"Brain ready ({host}:{port})", OK)
        else:
            self._set_status("Brain stopped", MUTED)

    def _stop_task(self) -> None:
        self._user_stopped = True
        self._active_goal = None
        self._audit_attempt = 0
        proc = self.client_proc
        if proc and proc.poll() is None:
            self._emit("Stopping task...", "warn")
            proc.terminate()

    def _toggle_listen(self) -> None:
        self.root.focus_set()
        if self.listening:
            self._stop_listening()
        else:
            self._start_listening()

    def _start_listening(self) -> None:
        try:
            import sounddevice  # noqa: F401
        except ImportError:
            messagebox.showerror(
                "Microphone Dependency Missing",
                'Install live microphone support with:\n  pip install -e ".[voice]"',
            )
            return
        self.listening = True
        self.listen_stop.clear()
        self._hotkey_state.force(True, time.monotonic())
        vmode = self.voice_mode_var.get().strip() or "toggle-listen"
        hotkey = self.toggle_hotkey_var.get().strip() or DEFAULT_TOGGLE_HOTKEY
        if vmode == "toggle-listen":
            self._play_chime(wake=True)
            self.listen_btn.configure(text=f"Mic ON ({hotkey})")
            self._set_status("Listening...", OK)
            self._emit(
                f"Mic AWAKE (STT={self.stt_var.get().strip()}). Listening continuously — press {hotkey} again to turn off.",
                "ok",
            )
            self.listen_thread = threading.Thread(target=self._listen_loop, daemon=True)
        elif vmode == "push-to-talk":
            self.listen_btn.configure(text="PTT: Ctrl+Space")
            self._set_status("Ready (Ctrl+Space)", OK)
            self._emit(
                f"Push-to-Talk ON (STT={self.stt_var.get().strip()}). Hold Ctrl+Space while speaking, release to send!",
                "ok",
            )
            self.listen_thread = threading.Thread(target=self._ptt_loop, daemon=True)
        else:
            self.listen_btn.configure(text="Auto Listen: ON")
            self._set_status("Listening...", OK)
            self._emit(
                f"Auto Listen ON (1.8s pause VAD, STT={self.stt_var.get().strip()}). Just speak!",
                "ok",
            )
            self.listen_thread = threading.Thread(target=self._listen_loop, daemon=True)
        self.listen_thread.start()

    def _stop_listening(self) -> None:
        was_listening = self.listening
        self.listening = False
        self.listen_stop.set()
        self._hotkey_state.force(False, time.monotonic())
        vmode = self.voice_mode_var.get().strip() or "toggle-listen"
        hotkey = self.toggle_hotkey_var.get().strip() or DEFAULT_TOGGLE_HOTKEY
        if was_listening and vmode == "toggle-listen":
            self._play_chime(wake=False)
            self._emit(f"Mic OFF. Press {hotkey} to wake up again.", "info")
        else:
            self._emit("Voice OFF.", "info")
        self.listen_btn.configure(text="Voice: OFF")
        if self.brain_proc and self.brain_proc.poll() is None:
            host, port = self._parse_url()
            self._set_status(f"Brain ready ({host}:{port})", OK)
        else:
            self._set_status("Brain stopped", MUTED)

    def _toggle_hotkey_down(self) -> bool:
        if sys.platform != "win32":
            return False
        user32 = ctypes.windll.user32
        spec = self.toggle_hotkey_var.get().strip() or DEFAULT_TOGGLE_HOTKEY
        return hotkey_is_down(spec, lambda vk: bool(user32.GetAsyncKeyState(vk) & 0x8000))

    def _hotkey_loop(self) -> None:
        """Global edge-triggered toggle shortcut watcher (press once to wake, again to turn off)."""
        while not self._hotkey_stop.is_set():
            vmode = self.voice_mode_var.get().strip() or "toggle-listen"
            if vmode == "toggle-listen":
                action = self._hotkey_state.poll(self._toggle_hotkey_down(), time.monotonic())
                if action == "wake":
                    self.root.after(0, self._wake_from_hotkey)
                elif action == "sleep":
                    self.root.after(0, self._sleep_from_hotkey)
            self._hotkey_stop.wait(0.03)

    def _wake_from_hotkey(self) -> None:
        if not self.listening:
            self._start_listening()

    def _sleep_from_hotkey(self) -> None:
        if self.listening:
            self._stop_listening()

    def _build_stt(self, spec: str):
        from .audio.stt import make_stt

        api_key = self.api_key_var.get().strip()
        cache_key = (spec, api_key)
        if self._stt_instance is not None and self._stt_spec == cache_key:
            return self._stt_instance
        cfg = Config(stt=spec)
        stt = make_stt(spec, cfg, api_key=api_key or None)
        self._stt_instance = stt
        self._stt_spec = cache_key
        return stt

    def _ptt_keys_down(self) -> bool:
        """True while Ctrl+Space is held anywhere on Windows (exact macOS defaultTalk)."""
        if sys.platform != "win32":
            return False
        user32 = ctypes.windll.user32
        VK_CONTROL = 0x11
        VK_SPACE = 0x20
        return bool((user32.GetAsyncKeyState(VK_CONTROL) & 0x8000) and (user32.GetAsyncKeyState(VK_SPACE) & 0x8000))

    def _transcribe_and_handle(self, pcm: bytes, rate: int, idle_status: str) -> None:
        import asyncio

        if self.listen_stop.is_set() or not pcm or not heard_speech(pcm, rate):
            if self.listening:
                self.root.after(0, lambda: self._set_status(idle_status, OK))
            return
        spec = self.stt_var.get().strip() or STT_PRESETS[0]
        self.root.after(0, lambda: self._set_status("Transcribing...", WARN))
        try:
            stt = self._build_stt(spec)
            raw = asyncio.run(stt.transcribe(pcm, rate)).strip()
        except Exception as exc:
            self._emit(f"Voice STT error ({spec}): {exc}", "err")
            if self.listening:
                self.root.after(0, lambda: self._set_status(idle_status, OK))
            return
        # If the user toggled the mic off while transcribing, discard this utterance.
        if self.listen_stop.is_set():
            return
        text = clean_transcript(raw)
        cleaned = text.strip(" .,!?;:").lower()
        is_noise_tag = (
            (cleaned.startswith("<") and cleaned.endswith(">"))
            or (cleaned.startswith("[") and cleaned.endswith("]"))
            or cleaned in {"yeah", "okay", "then", "hmm", "what", "noise", "silence", "inaudible"}
        )
        if not text or is_noise_tag:
            self.root.after(0, lambda: self._set_status(idle_status, OK))
            return
        if is_stop(text):
            self._emit(f"voice (stop): {text}", "warn")
            self.root.after(0, self._stop_task)
            self.root.after(0, lambda: self._set_status(idle_status, OK))
            return
        if len(cleaned) < 4:
            self.root.after(0, lambda: self._set_status(idle_status, OK))
            return
        self._emit(f"voice: {text}", "say")
        self.root.after(0, lambda t=text: self._submit_voice_text(t))

    def _ptt_loop(self) -> None:
        """Push-to-Talk: hold Ctrl+Space to record continuously; release to transcribe and execute."""
        import sounddevice as sd

        rate = 16000
        blocksize = rate * 30 // 1000
        recording = False
        buf = bytearray()

        def cb(indata, _frames, _time, _status):
            if recording:
                buf.extend(bytes(indata))

        try:
            with sd.RawInputStream(samplerate=rate, channels=1, dtype="int16", blocksize=blocksize, callback=cb):
                while not self.listen_stop.is_set():
                    down = self._ptt_keys_down()
                    if down and not recording:
                        buf.clear()
                        recording = True
                        self.root.after(0, lambda: self._set_status("Recording...", ACCENT))
                    elif not down and recording:
                        recording = False
                        pcm = bytes(buf)
                        buf.clear()
                        self._transcribe_and_handle(pcm, rate, "Ready (Ctrl+Space)")
                    self.listen_stop.wait(0.03)
        except Exception as exc:
            self._emit(f"Microphone error: {exc}", "err")
            self.root.after(0, self._stop_listening)

    def _listen_loop(self) -> None:
        import sounddevice as sd

        rate = 16000
        blocksize = rate * 30 // 1000  # 30 ms chunks, matching sources.CHUNK_MS
        # Keeps listening continuously across multiple utterances until toggled OFF.
        hangover_ms = 1800
        vad = EnergyVAD(
            rate=rate,
            start_ms=180,
            hangover_ms=hangover_ms,
            margin_db=14.0,
            noise_escape_ms=2800,
            max_utterance_s=45.0,
        )
        audio_q: queue.Queue[bytes] = queue.Queue()
        was_busy = False

        def cb(indata, _frames, _time, _status):
            if not self.listen_stop.is_set():
                audio_q.put(bytes(indata))

        try:
            with sd.RawInputStream(samplerate=rate, channels=1, dtype="int16", blocksize=blocksize, callback=cb):
                while not self.listen_stop.is_set():
                    try:
                        chunk = audio_q.get(timeout=0.1)
                    except queue.Empty:
                        continue
                    busy = self.client_proc is not None and self.client_proc.poll() is None
                    if busy:
                        was_busy = True
                        continue
                    if was_busy:
                        was_busy = False
                        while not audio_q.empty():
                            try:
                                audio_q.get_nowait()
                            except queue.Empty:
                                break
                        vad = EnergyVAD(
                            rate=rate,
                            start_ms=180,
                            hangover_ms=hangover_ms,
                            margin_db=14.0,
                            noise_escape_ms=2800,
                            max_utterance_s=45.0,
                        )
                        continue
                    for ev in vad.feed(chunk, emit_speech=False):
                        if self.listen_stop.is_set():
                            break
                        if ev.kind == "start":
                            self.root.after(0, lambda: self._set_status("Hearing speech...", ACCENT))
                        elif ev.kind == "end" and ev.pcm:
                            self._transcribe_and_handle(ev.pcm, rate, "Listening...")
        except Exception as exc:
            self._emit(f"Microphone error: {exc}", "err")
            self.root.after(0, self._stop_listening)

    def _submit_voice_text(self, text: str) -> None:
        self.prompt_text.delete("1.0", "end")
        self.prompt_text.insert("1.0", text)
        if not (self.brain_proc and self.brain_proc.poll() is None):
            host, port = self._parse_url()
            if not is_port_open(host, port):
                self._emit("Brain is not running — click Start Brain first (or wait after starting it).", "warn")
                if self.listening:
                    self._set_status("Listening...", OK)
                return
        self._run_task()

    def _on_close(self) -> None:
        self._hotkey_stop.set()
        self._stop_listening()
        self._stop_task()
        self._stop_brain()
        hud = getattr(self, "hud", None)
        if hud:
            hud.destroy()
        overlay = getattr(self, "overlay", None)
        if overlay:
            overlay.destroy()
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    FreefallWindowsGUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()

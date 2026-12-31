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
import re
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
from typing import Callable
from urllib.parse import urlparse

from .audio.utterance import clean_transcript, heard_speech, is_stop
from .audio.vad import EnergyVAD, rms_dbfs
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
from .windows_settings import GuiSettingsStore
from .windows_updater import (
    CHECK_INTERVAL_S as UPDATE_CHECK_INTERVAL_S,
    UpdaterError,
    UpdateInfo,
    apply_update_and_relaunch,
    check_and_stage_update,
    local_commit_sha,
)

DEFAULT_BRAIN_URL = "ws://127.0.0.1:8765/v1/session"
SYSTEM_DEFAULT_MIC = "System default"
NOISE_WORDS = {"yeah", "okay", "then", "hmm", "what", "noise", "silence", "inaudible"}
MIN_VOICE_CHARS = 3
# Tuned for noisy/virtual Windows microphones (e.g. AudioRelay) so VAD ends
# utterances promptly instead of hanging for 45s on background noise.
WIN_VAD_PARAMS = dict(
    start_ms=180,
    hangover_ms=900,
    margin_db=12.0,
    min_db=-32.0,
    noise_escape_ms=1000,
    noise_escape_db=8.0,
    noise_steady_db=10.0,
    max_utterance_s=12.0,
)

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

LIVE_PROVIDER_PRESETS = [
    "gemini-live:gemini-live-1",
    "gemini-live:gemini-4-live",
    "gemini-duplex:gemini-live-duplex-1",
    "fake:fixture",
]

PROVIDER_KEY_ENV = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
}

THEME_LABELS: dict[str, str] = {
    "iron-man": "Iron Man (Anwin Industries)",
    "studio": "Studio Dark",
}
THEME_KEYS_BY_LABEL: dict[str, str] = {label: key for key, label in THEME_LABELS.items()}

THEMES: dict[str, dict[str, str]] = {
    "iron-man": {
        "BG": "#0c0709",
        "CARD": "#160d10",
        "SURFACE_ALT": "#0f080a",
        "CARD_HOVER": "#261318",
        "BORDER": "#4a2222",
        "BORDER_FOCUS": "#f5b82e",
        "TEXT": "#faf4e8",
        "MUTED": "#c9b3a3",
        "SUBTLE": "#9c7b6c",
        "ACCENT": "#b91c1c",
        "ACCENT_HOVER": "#dc2626",
        "CYAN": "#38e8ff",
        "GOLD": "#f5b82e",
        "DANGER": "#ef4444",
        "DANGER_HOVER": "#f87171",
        "OK": "#22e58b",
        "WARN": "#f5b82e",
        "SAY": "#67e8f9",
        "BTN_ACTIVE": "#3a1b1f",
        "BTN_ACTIVE_BORDER": "#f5b82e",
        "BTN_DISABLED_BG": "#231418",
        "BANNER_BG": "#261216",
        "BADGE_BG": "#2d1a0d",
        "BADGE_FG": "#f5b82e",
        "BADGE_BORDER": "#7c5210",
        "BADGE_TEXT": "ANWIN HUD",
        "SUBTITLE_TEXT": "ANWIN INDUSTRIES  •  Voice & Screen Interface",
        "OVERLAY_TITLE": "ANWIN FALL // ANWIN INDUSTRIES",
        "HUD_TITLE": "HUD",
        "SECTION_RAIL": "#f5b82e",
        "TAB_ACTIVE_FG": "#f5b82e",
        "CARD_MICRO_FG": "#f5b82e",
        "MIC_ON_FG": "#042f2e",
        "METER_LOW": "#38e8ff",
        "CAPTION_GEMINI_LABEL": "#f5b82e",
        "CAPTION_GEMINI_TEXT": "#fef3c7",
        "CAPTION_GEMINI_LIVE": "#fde68a",
        "CAPTION_YOU_FINAL": "#ffffff",
        "CAPTION_YOU_LIVE": "#bae6fd",
        "TITLEBAR_BG": "#0c0709",
        "TITLEBAR_BORDER": "#f5b82e",
        "PRIMARY_BORDER": "#f5b82e",
    },
    "studio": {
        "BG": "#0a0e17",
        "CARD": "#111827",
        "SURFACE_ALT": "#0d1320",
        "CARD_HOVER": "#172033",
        "BORDER": "#1e293b",
        "BORDER_FOCUS": "#38bdf8",
        "TEXT": "#f1f5f9",
        "MUTED": "#94a3b8",
        "SUBTLE": "#64748b",
        "ACCENT": "#2563eb",
        "ACCENT_HOVER": "#3b82f6",
        "CYAN": "#38bdf8",
        "GOLD": "#f59e0b",
        "DANGER": "#ef4444",
        "DANGER_HOVER": "#f87171",
        "OK": "#22c55e",
        "WARN": "#f59e0b",
        "SAY": "#7dd3fc",
        "BTN_ACTIVE": "#23304a",
        "BTN_ACTIVE_BORDER": "#334155",
        "BTN_DISABLED_BG": "#1e293b",
        "BANNER_BG": "#0c2a4a",
        "BADGE_BG": "#172033",
        "BADGE_FG": "#38bdf8",
        "BADGE_BORDER": "#1e293b",
        "BADGE_TEXT": "STUDIO",
        "SUBTITLE_TEXT": "Windows 11 Voice & Screen Assistant",
        "OVERLAY_TITLE": "ANWIN FALL",
        "HUD_TITLE": "Studio",
        "SECTION_RAIL": "#38bdf8",
        "TAB_ACTIVE_FG": "#f1f5f9",
        "CARD_MICRO_FG": "#64748b",
        "MIC_ON_FG": "#052e16",
        "METER_LOW": "#22c55e",
        "CAPTION_GEMINI_LABEL": "#4ade80",
        "CAPTION_GEMINI_TEXT": "#bbf7d0",
        "CAPTION_GEMINI_LIVE": "#dcfce7",
        "CAPTION_YOU_FINAL": "#ffffff",
        "CAPTION_YOU_LIVE": "#bae6fd",
        "TITLEBAR_BG": "#0a0e17",
        "TITLEBAR_BORDER": "#1e293b",
        "PRIMARY_BORDER": "#2563eb",
    },
}

ACTIVE_THEME = "iron-man"


def apply_theme_palette(name: str) -> dict[str, str]:
    """Update module-level UI color constants for the chosen theme."""
    global ACTIVE_THEME
    key = (name or "iron-man").strip().lower()
    if key not in THEMES:
        key = "iron-man"
    ACTIVE_THEME = key
    palette = THEMES[key]
    globals().update(palette)
    return palette


apply_theme_palette("iron-man")


def _hex_to_colorref(color: str) -> int:
    """Convert '#rrggbb' to a Win32 COLORREF (0x00BBGGRR)."""
    h = color.lstrip("#")
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return (b << 16) | (g << 8) | r


def _draw_arc_reactor(canvas: tk.Canvas, pulse: float = 0.7) -> None:
    """Render a crisp vector Arc Reactor emblem on a 40x40 canvas."""
    import math

    canvas.delete("all")
    cx, cy = 20, 20
    # Outer anodized gold armor bezel
    canvas.create_oval(2, 2, 38, 38, fill="#090507", outline=GOLD, width=2)
    # Recessed dark ring & outer cyan glow
    canvas.create_oval(5, 5, 35, 35, fill="#06141b", outline="#155e75", width=2)
    outer_glow = "#7cf3ff" if pulse >= 0.75 else "#38e8ff"
    canvas.create_oval(7, 7, 33, 33, fill="#08202c", outline=outer_glow, width=2)
    # 10 radial palladium/cobalt coil segments
    for i in range(10):
        ang = math.radians(i * 36 - 90)
        x1 = cx + math.cos(ang) * 7
        y1 = cy + math.sin(ang) * 7
        x2 = cx + math.cos(ang) * 13
        y2 = cy + math.sin(ang) * 13
        canvas.create_line(x1, y1, x2, y2, fill=GOLD if i % 5 == 0 else "#0e7490", width=2)
    # Inner glowing core ring + hot white center
    core_fill = "#f0fdff" if pulse >= 0.75 else "#cffafe"
    canvas.create_oval(13, 13, 27, 27, fill="#0c4a6e", outline=CYAN, width=1.5)
    canvas.create_oval(15, 15, 25, 25, fill=core_fill, outline="#7cf3ff", width=1)


def _make_card(
    parent: tk.Widget,
    *,
    padx: int = 14,
    pady: int = 12,
    bg: str = CARD,
    border: str = BORDER,
) -> tuple[tk.Frame, tk.Frame]:
    """Create a crisp 1px-bordered card frame and return (outer, inner)."""
    outer = tk.Frame(parent, bg=border, bd=0, highlightthickness=0)
    inner = tk.Frame(outer, bg=bg, padx=padx, pady=pady, bd=0, highlightthickness=0)
    inner.pack(fill="both", expand=True, padx=1, pady=1)
    return outer, inner


def _load_logo_photo(repo_root: Path, size: int = 34):
    """Load assets/anwin-fall.ico as a PhotoImage via Pillow, or return None gracefully."""
    icon_path = repo_root / "assets" / "anwin-fall.ico"
    if not icon_path.is_file():
        return None
    try:
        from PIL import Image, ImageTk

        img = Image.open(icon_path).convert("RGBA").resize((size, size), Image.Resampling.LANCZOS)
        return ImageTk.PhotoImage(img)
    except Exception:
        return None  # Logo image is optional; fall back to crisp text emblem if Pillow is absent.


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


def find_free_loopback_port(preferred: int = 8765, max_tries: int = 50) -> int:
    """Return preferred loopback port if free, otherwise the next available port."""
    for port in range(preferred, preferred + max_tries):
        if not is_port_open("127.0.0.1", port, timeout=0.1):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                try:
                    s.bind(("127.0.0.1", port))
                    return port
                except OSError:
                    continue
    return preferred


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
        # Windows 11 custom titlebar caption & border tinting
        cap_col = ctypes.c_int(_hex_to_colorref(TITLEBAR_BG))
        bdr_col = ctypes.c_int(_hex_to_colorref(TITLEBAR_BORDER))
        txt_col = ctypes.c_int(_hex_to_colorref(TEXT))
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(cap_col), ctypes.sizeof(cap_col))
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(bdr_col), ctypes.sizeof(bdr_col))
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 36, ctypes.byref(txt_col), ctypes.sizeof(txt_col))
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


def list_input_devices() -> list[tuple[int, str]]:
    """Return available audio input devices as (index, display_name)."""
    try:
        import sounddevice as sd

        devices = sd.query_devices()
    except Exception:
        return []
    out: list[tuple[int, str]] = []
    seen_names: set[str] = set()
    for idx, dev in enumerate(devices):
        try:
            max_in = int(dev.get("max_input_channels", 0))
            name = str(dev.get("name", "")).strip()
        except Exception:
            continue
        if max_in <= 0 or not name:
            continue
        if name in seen_names:
            continue
        seen_names.add(name)
        out.append((idx, name))
    return out


def resolve_input_device(selected_name: str, devices: list[tuple[int, str]]) -> int | None:
    """Map a saved mic display name to its sounddevice index, or None for system default."""
    target = selected_name.strip()
    if not target or target == SYSTEM_DEFAULT_MIC:
        return None
    for idx, name in devices:
        if name == target:
            return idx
    low = target.lower()
    for idx, name in devices:
        if low in name.lower():
            return idx
    return None


def dbfs_to_level(db: float) -> float:
    """Map RMS dBFS (-65..-10) to a normalized 0.0..1.0 meter bar value."""
    return max(0.0, min(1.0, (db + 65.0) / 55.0))


def classify_voice_transcript(raw: str) -> tuple[str, str]:
    """Classify a raw STT transcript as ('command'|'stop'|'ignore', text_or_reason)."""
    text = clean_transcript(raw)
    if not text:
        return "ignore", f"empty or noise-only ({raw!r})" if raw.strip() else "empty transcript"
    cleaned = text.strip(" .,!?;:").lower()
    is_noise_tag = (
        (cleaned.startswith("<") and cleaned.endswith(">"))
        or (cleaned.startswith("[") and cleaned.endswith("]"))
        or cleaned in NOISE_WORDS
    )
    if is_noise_tag:
        return "ignore", f"noise tag ({text!r})"
    if is_stop(text):
        return "stop", text
    if len(cleaned) < MIN_VOICE_CHARS:
        return "ignore", f"too short ({text!r})"
    return "command", text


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
        self.win.title("Anwin Fall Overlay")
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.configure(bg=self.TRANSPARENT_COLOR)
        self.enabled = False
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
        self._border_rect = self.canvas.create_rectangle(2, 2, sw - 2, sh - 2, outline=CYAN, width=4)
        self._pill_bg = self.canvas.create_rectangle(
            sw // 2 - 145, 6, sw // 2 + 145, 30, fill=CARD, outline=GOLD, width=1
        )
        self._pill_text = self.canvas.create_text(
            sw // 2, 18, text=OVERLAY_TITLE, fill=TEXT, font=("Segoe UI", 9, "bold")
        )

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
                pass  # Optional click-through extended style may be unavailable on older Tk hosts.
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
            label = "ANWIN FALL • RECORDING"
        elif "LISTENING" in label:
            label = "ANWIN FALL • LISTENING"
        elif "TRANSCRIBING" in label:
            label = "ANWIN FALL • TRANSCRIBING"
        elif "AUDITING" in label or "THINKING" in label:
            label = "ANWIN FALL • THINKING"
        else:
            label = "ANWIN FALL • WORKING"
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
            pass  # Overlay window may already be destroyed during shutdown.


class SpeechModelsDialog:
    """GUI manager for on-device speech models (mirrors macOS SpeechModel.swift)."""

    def __init__(self, app: FreefallWindowsGUI) -> None:
        self.app = app
        self.win = tk.Toplevel(app.root)
        self.win.title("Anwin Fall — On-Device Speech Models")
        self.win.geometry("600x390")
        self.win.configure(bg=BG)
        self.win.transient(app.root)
        self.win.grab_set()
        enable_dark_titlebar(self.win)
        self._busy = False
        self._rows: dict[str, tuple[tk.Label, ttk.Button, ttk.Button, ttk.Button]] = {}

        hdr = tk.Frame(self.win, bg=BG, padx=18, pady=12)
        hdr.pack(fill="x")
        tk.Frame(hdr, bg=CYAN, width=3, height=34).pack(side="left", padx=(0, 10))
        hdr_txt = tk.Frame(hdr, bg=BG)
        hdr_txt.pack(side="left", fill="x", expand=True)
        tk.Label(
            hdr_txt,
            text="On-Device Speech Models",
            bg=BG,
            fg=TEXT,
            font=("Segoe UI", 13, "bold"),
            anchor="w",
        ).pack(anchor="w")
        tk.Label(
            hdr_txt,
            text="Offline CPU transcription via onnx-asr + onnxruntime (no API key needed)",
            bg=BG,
            fg=MUTED,
            font=("Segoe UI", 9),
            anchor="w",
        ).pack(anchor="w")

        tk.Frame(self.win, bg=BORDER, height=1).pack(fill="x")

        card_outer, card = _make_card(self.win, padx=14, pady=10)
        card_outer.pack(fill="both", expand=True, padx=18, pady=14)

        for idx, (spec, desc) in enumerate(LOCAL_SPEECH_MODELS):
            if idx > 0:
                tk.Frame(card, bg=BORDER, height=1).pack(fill="x", pady=4)
            row = tk.Frame(card, bg=CARD, pady=4)
            row.pack(fill="x")
            info = tk.Frame(row, bg=CARD)
            info.pack(side="left", fill="x", expand=True)
            tk.Label(info, text=spec, bg=CARD, fg=TEXT, font=("Consolas", 10, "bold"), anchor="w").pack(anchor="w")
            tk.Label(info, text=desc, bg=CARD, fg=MUTED, font=("Segoe UI", 8), anchor="w").pack(anchor="w")

            status = tk.Label(
                row,
                text="...",
                bg=SURFACE_ALT,
                fg=MUTED,
                font=("Segoe UI", 8, "bold"),
                width=9,
                pady=3,
            )
            status.pack(side="left", padx=(8, 10))
            use_btn = ttk.Button(row, text="Use", style="Ghost.TButton", command=lambda s=spec: self._use(s))
            use_btn.pack(side="left", padx=(0, 5))
            inst_btn = ttk.Button(row, text="Install", style="Primary.TButton", command=lambda s=spec: self._install(s))
            inst_btn.pack(side="left", padx=(0, 5))
            rem_btn = ttk.Button(row, text="Remove", style="Danger.TButton", command=lambda s=spec: self._remove(s))
            rem_btn.pack(side="left")
            self._rows[spec] = (status, use_btn, inst_btn, rem_btn)

        bottom = tk.Frame(self.win, bg=BG, padx=18, pady=12)
        bottom.pack(fill="x")
        self.progress = ttk.Progressbar(bottom, mode="determinate", maximum=100, style="Studio.Horizontal.TProgressbar")
        self.progress.pack(fill="x", pady=(0, 8))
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
                                pass  # Ignore malformed progress lines from CLI output.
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
    """Always-on-top draggable floating Anwin Fall pill showing live state and quick controls."""

    def __init__(self, app: FreefallWindowsGUI) -> None:
        self.app = app
        self.win = tk.Toplevel(app.root)
        self.win.title("Anwin Fall HUD")
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.configure(bg=BORDER_FOCUS)

        sw = self.win.winfo_screenwidth()
        self.win.geometry(f"+{max(20, sw - 430)}+24")

        self._drag_x = 0
        self._drag_y = 0

        inner = tk.Frame(self.win, bg=CARD, padx=11, pady=7)
        inner.pack(padx=1, pady=1)

        # Tiny brand accent bar + status dot + label (draggable handle)
        tk.Frame(inner, bg=SECTION_RAIL, width=2, height=18).pack(side="left", padx=(0, 8))
        self.dot = tk.Canvas(inner, width=10, height=10, bg=CARD, highlightthickness=0)
        self.dot.pack(side="left", padx=(0, 6))
        self.dot_id = self.dot.create_oval(1, 1, 9, 9, fill=MUTED, outline="")

        self.state_label = tk.Label(
            inner,
            text="Idle",
            bg=CARD,
            fg=TEXT,
            font=("Segoe UI", 9, "bold"),
            width=12,
            anchor="w",
        )
        self.state_label.pack(side="left", padx=(0, 8))

        # Quick controls: Mute/Unmute (mic), Start/Stop, Show GUI, Captions
        btn_style = dict(
            relief="flat",
            bd=0,
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
            padx=9,
            pady=4,
            takefocus=0,
        )
        self.mic_btn = tk.Button(
            inner,
            text="Muted",
            bg=CARD_HOVER,
            fg=TEXT,
            activebackground=BTN_ACTIVE,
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
            text=HUD_TITLE,
            bg=CARD_HOVER,
            fg=MUTED,
            activebackground=BTN_ACTIVE,
            activeforeground=TEXT,
            command=app._show_main_window,
            **btn_style,
        )
        self.gui_btn.pack(side="left", padx=(0, 5))

        self.cap_btn = tk.Button(
            inner,
            text="Text",
            bg=CARD_HOVER,
            fg=TEXT,
            activebackground=BTN_ACTIVE,
            activeforeground=TEXT,
            command=app._toggle_captions,
            **btn_style,
        )
        self.cap_btn.pack(side="left", padx=(0, 5))

        self.close_btn = tk.Button(
            inner,
            text="✕",
            bg=CARD_HOVER,
            fg=MUTED,
            activebackground=DANGER,
            activeforeground="#ffffff",
            relief="flat",
            bd=0,
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
            padx=6,
            pady=4,
            takefocus=0,
            command=app._hide_hud,
        )
        self.close_btn.pack(side="left")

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
        self.state_label.configure(text=short[:14], fg=TEXT if color != MUTED else MUTED)
        self.dot.itemconfig(self.dot_id, fill=color)
        self.win.configure(bg=color if color != MUTED else BORDER)
        if listening:
            self.mic_btn.configure(text="Mic ON", bg=OK, fg=MIC_ON_FG)
        else:
            self.mic_btn.configure(text="Muted", bg=CARD_HOVER, fg=TEXT)
        if task_running:
            self.action_btn.configure(text="Stop", bg=DANGER, fg="#ffffff")
        elif brain_running:
            self.action_btn.configure(text="Stop", bg="#7f1d1d", fg="#fecaca")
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
            pass  # HUD window may already be destroyed during shutdown.


class CaptionBar:
    """Floating transparent subtitle captions — only crisp outlined letters show on screen."""

    TRANSPARENT_COLOR = "#010203"
    SHADOW_COLOR = "#050608"

    def __init__(self, app: FreefallWindowsGUI) -> None:
        self.app = app
        self.win = tk.Toplevel(app.root)
        self.win.title("Anwin Fall Live Captions")
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.configure(bg=self.TRANSPARENT_COLOR)

        self._width = 760
        self._height = 96
        sw = self.win.winfo_screenwidth()
        sh = self.win.winfo_screenheight()
        x = max(20, (sw - self._width) // 2)
        y = max(40, sh - 150)
        self.win.geometry(f"{self._width}x{self._height}+{x}+{y}")

        self._drag_x = 0
        self._drag_y = 0

        self.canvas = tk.Canvas(
            self.win,
            width=self._width,
            height=self._height,
            bg=self.TRANSPARENT_COLOR,
            highlightthickness=0,
            bd=0,
        )
        self.canvas.pack(fill="both", expand=True)

        # Crisp drop-shadowed floating text (no box, no border — only letters show).
        self._you_text = "Waiting for speech..."
        self._gem_text = ""
        self._you_color = SAY
        self._gem_color = CAPTION_GEMINI_TEXT
        self._redraw()

        # Tiny floating close button (✕) in top-right corner.
        self.close_btn = tk.Button(
            self.win,
            text="✕",
            bg=CARD,
            fg=MUTED,
            activebackground=DANGER,
            activeforeground="#ffffff",
            relief="flat",
            bd=0,
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
            padx=6,
            pady=2,
            takefocus=0,
            command=app._hide_captions,
        )
        self.close_btn.place(x=self._width - 26, y=2)

        if sys.platform == "win32":
            try:
                self.win.wm_attributes("-transparentcolor", self.TRANSPARENT_COLOR)
                self.win.update_idletasks()
                hwnd = ctypes.windll.user32.GetParent(self.win.winfo_id()) or self.win.winfo_id()
                GWL_EXSTYLE = -20
                WS_EX_LAYERED = 0x00080000
                WS_EX_NOACTIVATE = 0x08000000
                WS_EX_TOOLWINDOW = 0x00000080
                style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
                ctypes.windll.user32.SetWindowLongW(
                    hwnd, GWL_EXSTYLE, style | WS_EX_LAYERED | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
                )
            except Exception:
                pass  # Optional extended window style may be unavailable on older Tk hosts.

        self.canvas.bind("<ButtonPress-1>", self._start_drag)
        self.canvas.bind("<B1-Motion>", self._do_drag)

    def _draw_outlined(self, x: int, y: int, text: str, fill: str, font: tuple, max_w: int) -> None:
        if not text:
            return
        # Soft 1px dark outline in 4 directions so letters stay legible over bright or dark apps.
        for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1), (1, 1)):
            self.canvas.create_text(
                x + dx,
                y + dy,
                text=text,
                fill=self.SHADOW_COLOR,
                font=font,
                anchor="nw",
                width=max_w,
            )
        self.canvas.create_text(x, y, text=text, fill=fill, font=font, anchor="nw", width=max_w)

    def _redraw(self) -> None:
        self.canvas.delete("all")
        max_w = self._width - 108
        if self._you_text:
            self._draw_outlined(6, 10, "You:", CYAN, ("Segoe UI", 11, "bold"), 60)
            self._draw_outlined(72, 10, self._you_text, self._you_color, ("Segoe UI", 11, "bold"), max_w)
        if self._gem_text:
            self._draw_outlined(6, 48, "Gemini:", CAPTION_GEMINI_LABEL, ("Segoe UI", 11, "bold"), 68)
            self._draw_outlined(72, 48, self._gem_text, self._gem_color, ("Segoe UI", 11, "bold"), max_w)

    def _start_drag(self, event: tk.Event) -> None:
        self._drag_x = event.x_root - self.win.winfo_x()
        self._drag_y = event.y_root - self.win.winfo_y()

    def _do_drag(self, event: tk.Event) -> None:
        x = event.x_root - self._drag_x
        y = event.y_root - self._drag_y
        self.win.geometry(f"+{x}+{y}")

    def set_text(self, role: str, text: str, final: bool = False) -> None:
        clean = " ".join((text or "").split())
        if not clean:
            return
        if len(clean) > 190:
            clean = "…" + clean[-189:]
        if role == "user":
            self._you_text = clean if final else (clean + " ▌")
            self._you_color = CAPTION_YOU_FINAL if final else CAPTION_YOU_LIVE
        else:
            self._gem_text = clean if final else (clean + " ▌")
            self._gem_color = CAPTION_GEMINI_TEXT if final else CAPTION_GEMINI_LIVE
        self._redraw()

    def show(self) -> None:
        self.win.deiconify()
        self.win.lift()
        self.win.attributes("-topmost", True)

    def hide(self) -> None:
        self.win.withdraw()

    def destroy(self) -> None:
        try:
            self.win.destroy()
        except Exception:
            pass  # Window may already be destroyed during shutdown.


class FreefallWindowsGUI:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.settings_store = GuiSettingsStore()
        saved = self.settings_store.load_settings()
        apply_theme_palette(str(saved.get("theme", "iron-man")))
        self.theme_var = tk.StringVar(value=THEME_LABELS.get(ACTIVE_THEME, THEME_LABELS["iron-man"]))
        self._pulse_timer_id: str | None = None
        self._pulse_step = 0
        self._reactor_canvas: tk.Canvas | None = None

        self.is_admin = is_windows_admin()
        self.root.title("Anwin Fall [ADMIN]" if self.is_admin else "Anwin Fall")
        self.root.geometry("960x720")
        self.root.minsize(780, 620)
        self.root.configure(bg=BG)

        self.repo_root = Path(__file__).resolve().parents[2]
        self._logo_img = _load_logo_photo(self.repo_root, size=34)
        self._tab_frames: dict[str, tk.Frame] = {}
        self._tab_buttons: dict[str, tk.Button] = {}
        self._tab_indicators: dict[str, tk.Frame] = {}
        self._active_tab = "dashboard"
        self._api_key_shown = False
        if sys.platform == "win32":
            icon_path = self.repo_root / "assets" / "anwin-fall.ico"
            if icon_path.is_file():
                try:
                    self.root.iconbitmap(default=str(icon_path))
                except Exception:
                    pass  # Window icon is cosmetic; keep default Tk icon if loading fails.

        self.brain_proc: subprocess.Popen[str] | None = None
        self.client_proc: subprocess.Popen[str] | None = None
        self.owner_token: str | None = None
        self.log_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self.ui_queue: queue.Queue[Callable[[], None]] = queue.Queue()
        self._stt_queue: queue.Queue[tuple[bytes, int, str]] = queue.Queue(maxsize=4)
        self._stt_worker_started = False
        self._starting_brain_for_task = False
        self._pending_save_id: str | None = None
        self._cfg_lock = threading.Lock()
        self._input_devices: list[tuple[int, str]] = []
        self.drive_consent_given = False
        self.listening = False
        self.listen_stop = threading.Event()
        self.listen_thread: threading.Thread | None = None
        self._stt_instance = None
        self._stt_spec = None
        self._last_meter_push = 0.0

        initial_url = saved["url"]
        try:
            parsed_url = urlparse(initial_url)
            init_host = parsed_url.hostname or "127.0.0.1"
            init_port = parsed_url.port or 8765
            if init_host in {"127.0.0.1", "localhost", "::1"} and is_port_open(init_host, init_port, timeout=0.1):
                free_port = find_free_loopback_port(init_port)
                initial_url = f"ws://127.0.0.1:{free_port}/v1/session"
        except Exception:
            pass  # Keep configured URL if probing a free port fails.
        self.url_var = tk.StringVar(value=initial_url)
        self.provider_var = tk.StringVar(value=saved["provider"])
        self.thinking_var = tk.StringVar(value=saved["thinking"])
        self.remember_key_var = tk.BooleanVar(value=saved["remember_api_key"])
        loaded_key = self.settings_store.load_api_key() if saved["remember_api_key"] else ""
        self.api_key_var = tk.StringVar(value=loaded_key)
        self.stt_var = tk.StringVar(value=saved["stt"])
        self.live_provider_var = tk.StringVar(value=saved.get("live_provider") or LIVE_PROVIDER_PRESETS[0])
        self.live_speak_var = tk.BooleanVar(value=bool(saved.get("live_speak", True)))
        self.live_echo_guard_var = tk.BooleanVar(value=bool(saved.get("live_echo_guard", True)))
        self.voice_mode_var = tk.StringVar(value=saved["voice_mode"])
        self.live_client = None
        from .windows_memory import LearnedMemory

        self.memory = LearnedMemory()
        self.toggle_hotkey_var = tk.StringVar(value=saved["toggle_hotkey"])
        self.mic_device_var = tk.StringVar(value=saved["mic_device"] or SYSTEM_DEFAULT_MIC)
        self.mode_var = tk.StringVar(value=saved["mode"])
        self.scope_var = tk.StringVar(value=saved["scope"])
        self.app_var = tk.StringVar(value=saved["app"])
        self.seconds_var = tk.StringVar(value=saved["seconds"])
        self.max_turns_var = tk.StringVar(value=saved["max_turns"])
        self.hide_pw_var = tk.BooleanVar(value=saved["hide_pw"])
        self.auto_approve_var = tk.BooleanVar(value=saved["auto_approve"])
        self.allow_system_tools_var = tk.BooleanVar(value=saved["allow_system_tools"])
        self.audit_resume_var = tk.BooleanVar(value=saved["audit_resume"])
        self.max_audit_passes_var = tk.StringVar(value=saved["max_audit_passes"])
        self.overlay_var = tk.BooleanVar(value=saved["overlay"])
        self.auto_update_var = tk.BooleanVar(value=bool(saved.get("auto_update", True)))
        self.fake_var = tk.BooleanVar(value=False)
        self._update_state_dir = self.settings_store.settings_path.parent / "updates"
        self._update_etag: str | None = None
        self._update_checking = False
        self._staged_update: UpdateInfo | None = None
        self._prompted_update_sha: str | None = None
        self._update_stop = threading.Event()
        self._update_timer_id: str | None = None
        self._active_goal: str | None = None
        self._audit_attempt: int = 0
        self._user_stopped: bool = False
        self.hud_visible = True
        self.captions_visible = True
        self._hotkey_stop = threading.Event()
        self._hotkey_state = ToggleHotkeyState(active=False, debounce_s=0.25)
        self._rt_cfg: dict[str, str] = {}
        self._sync_rt_cfg()

        self._setup_styles()
        self._build_ui()
        enable_dark_titlebar(self.root)
        # Prevent toggle/PTT shortcut from activating focused buttons or inserting a space.
        self._bind_hotkey_suppressors()
        self.overlay = ScreenOverlay(self.root)
        self.overlay.set_enabled(self.overlay_var.get())
        self.hud = FloatingHUD(self)
        self.captions = CaptionBar(self)
        self._refresh_apps()
        self._refresh_mics()
        self._update_client_status()
        self._update_key_status()
        self._update_dashboard_summary()
        self._sync_hud("Brain stopped", MUTED)
        self._install_setting_traces()

        if self.settings_store.settings_path.is_file():
            key_state = (
                "loaded from Windows DPAPI"
                if loaded_key
                else ("not saved" if not self.remember_key_var.get() else "empty")
            )
            self._emit(
                f"Loaded saved settings (mode={self.mode_var.get()}, provider={self.provider_var.get()}, "
                f"STT={self.stt_var.get()}, API key={key_state}).",
                "info",
            )
        if self.mode_var.get() == "dry-run":
            self._emit(
                "Tip: Mode is 'Dry-run (plan only)'. Select 'Drive (full control)' to let Anwin Fall click and type.",
                "warn",
            )

        # Always watch the global toggle shortcut in toggle-listen mode so
        # pressing Ctrl+Space wakes the mic immediately and pressing it again stops it.
        threading.Thread(target=self._hotkey_loop, daemon=True).start()

        # Check GitHub automatically shortly after startup (and periodically after).
        if self.auto_update_var.get():
            self._update_timer_id = self.root.after(3000, self._periodic_update_check)

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(20, self._drain_queues)

    def _setup_styles(self) -> None:
        style = ttk.Style(self.root)
        style.theme_use("clam")

        # Dark combobox dropdown popup styling (eliminates bright white Tk listboxes on Windows 11).
        self.root.option_add("*TCombobox*Listbox.background", SURFACE_ALT)
        self.root.option_add("*TCombobox*Listbox.foreground", TEXT)
        self.root.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
        self.root.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")
        self.root.option_add("*TCombobox*Listbox.font", ("Segoe UI", 9))

        style.configure(".", background=BG, foreground=TEXT, fieldbackground=SURFACE_ALT, font=("Segoe UI", 9))
        style.configure("Card.TFrame", background=CARD)
        style.configure("TLabel", background=BG, foreground=TEXT, font=("Segoe UI", 9))
        style.configure("Card.TLabel", background=CARD, foreground=TEXT, font=("Segoe UI", 9))
        style.configure("Muted.TLabel", background=CARD, foreground=MUTED, font=("Segoe UI", 9))
        style.configure("Hint.TLabel", background=CARD, foreground=SUBTLE, font=("Segoe UI", 8))
        style.configure("Section.TLabel", background=CARD, foreground=TEXT, font=("Segoe UI", 10, "bold"))
        style.configure("Title.TLabel", background=BG, foreground=TEXT, font=("Segoe UI", 15, "bold"))

        style.configure("TRadiobutton", background=CARD, foreground=TEXT, font=("Segoe UI", 9), indicatorsize=12)
        style.map(
            "TRadiobutton",
            background=[("active", CARD)],
            foreground=[("active", SECTION_RAIL), ("selected", TEXT)],
            indicatorcolor=[("selected", CYAN), ("!selected", SURFACE_ALT)],
        )
        style.configure("TCheckbutton", background=CARD, foreground=TEXT, font=("Segoe UI", 9), indicatorsize=13)
        style.map(
            "TCheckbutton",
            background=[("active", CARD)],
            foreground=[("active", SECTION_RAIL)],
            indicatorcolor=[("selected", CYAN if ACTIVE_THEME == "iron-man" else ACCENT), ("!selected", SURFACE_ALT)],
        )

        style.configure(
            "TEntry",
            fieldbackground=SURFACE_ALT,
            foreground=TEXT,
            insertcolor=CYAN,
            bordercolor=BORDER,
            lightcolor=BORDER,
            darkcolor=BORDER,
            padding=(8, 5),
        )
        style.map("TEntry", bordercolor=[("focus", BORDER_FOCUS)], lightcolor=[("focus", BORDER_FOCUS)])

        style.configure(
            "TCombobox",
            fieldbackground=SURFACE_ALT,
            background=CARD_HOVER,
            foreground=TEXT,
            arrowcolor=CYAN,
            bordercolor=BORDER,
            lightcolor=BORDER,
            darkcolor=BORDER,
            padding=(8, 4),
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", SURFACE_ALT), ("active", SURFACE_ALT)],
            foreground=[("readonly", TEXT)],
            bordercolor=[("focus", BORDER_FOCUS)],
            arrowcolor=[("active", SAY)],
        )

        style.configure(
            "Primary.TButton",
            background=ACCENT,
            foreground="#ffffff",
            font=("Segoe UI", 9, "bold"),
            padding=(16, 7),
            borderwidth=1 if ACTIVE_THEME == "iron-man" else 0,
            bordercolor=PRIMARY_BORDER,
            focusthickness=0,
        )
        style.map(
            "Primary.TButton",
            background=[("active", ACCENT_HOVER), ("disabled", BTN_DISABLED_BG)],
            bordercolor=[("active", GOLD if ACTIVE_THEME == "iron-man" else ACCENT_HOVER), ("disabled", BORDER)],
            foreground=[("disabled", SUBTLE)],
        )

        style.configure(
            "Danger.TButton",
            background=DANGER,
            foreground="#ffffff",
            font=("Segoe UI", 9, "bold"),
            padding=(14, 7),
            borderwidth=0,
            focusthickness=0,
        )
        style.map(
            "Danger.TButton",
            background=[("active", DANGER_HOVER), ("disabled", "#2c1d24")],
            foreground=[("disabled", "#7f5555")],
        )

        style.configure(
            "Ghost.TButton",
            background=CARD_HOVER,
            foreground=TEXT,
            font=("Segoe UI", 9),
            padding=(11, 6),
            borderwidth=1,
            bordercolor=BORDER,
            focusthickness=0,
        )
        style.map(
            "Ghost.TButton",
            background=[("active", BTN_ACTIVE)],
            bordercolor=[("active", BTN_ACTIVE_BORDER)],
        )

        style.configure(
            "Studio.Horizontal.TProgressbar",
            troughcolor=SURFACE_ALT,
            background=CYAN,
            bordercolor=GOLD if ACTIVE_THEME == "iron-man" else BORDER,
            lightcolor=CYAN,
            darkcolor=ACCENT,
            thickness=8,
        )

    def _section_title(self, parent: tk.Widget, title: str, subtitle: str | None = None) -> tk.Frame:
        bar = tk.Frame(parent, bg=CARD)
        bar.pack(fill="x", pady=(0, 10))
        tk.Frame(bar, bg=SECTION_RAIL, width=3, height=18 if not subtitle else 30).pack(side="left", padx=(0, 8))
        txt = tk.Frame(bar, bg=CARD)
        txt.pack(side="left", fill="x", expand=True)
        tk.Label(txt, text=title, bg=CARD, fg=TEXT, font=("Segoe UI", 10, "bold"), anchor="w").pack(anchor="w")
        if subtitle:
            tk.Label(txt, text=subtitle, bg=CARD, fg=MUTED, font=("Segoe UI", 8), anchor="w").pack(anchor="w")
        return bar

    def _switch_tab(self, name: str) -> None:
        if name not in self._tab_frames:
            return
        self._active_tab = name
        for key, frame in self._tab_frames.items():
            if key == name:
                frame.pack(fill="both", expand=True)
                self._tab_buttons[key].configure(fg=TAB_ACTIVE_FG, font=("Segoe UI", 9, "bold"))
                self._tab_indicators[key].configure(bg=CYAN)
            else:
                frame.pack_forget()
                self._tab_buttons[key].configure(fg=MUTED, font=("Segoe UI", 9))
                self._tab_indicators[key].configure(bg=BG)

    def _toggle_api_key_visibility(self) -> None:
        self._api_key_shown = not self._api_key_shown
        self.api_key_entry.configure(show="" if self._api_key_shown else "*")
        self.api_key_toggle_btn.configure(text="Hide" if self._api_key_shown else "Show")

    def _build_ui(self) -> None:
        # ── Top Brand Header Bar ────────────────────────────────────────────
        header = tk.Frame(self.root, bg=BG, padx=20, pady=12)
        header.pack(fill="x")

        brand = tk.Frame(header, bg=BG)
        brand.pack(side="left")
        if ACTIVE_THEME == "iron-man":
            reactor = tk.Canvas(brand, width=40, height=40, bg=BG, highlightthickness=0, bd=0)
            reactor.pack(side="left", padx=(0, 10))
            _draw_arc_reactor(reactor, pulse=0.85)
            self._reactor_canvas = reactor
            self._start_reactor_pulse()
        elif self._logo_img is not None:
            tk.Label(brand, image=self._logo_img, bg=BG, bd=0).pack(side="left", padx=(0, 10))
        else:
            emblem = tk.Canvas(brand, width=32, height=32, bg=BG, highlightthickness=0)
            emblem.pack(side="left", padx=(0, 10))
            emblem.create_oval(1, 1, 31, 31, fill=ACCENT, outline=CYAN, width=1)
            emblem.create_text(16, 16, text="AF", fill="#ffffff", font=("Segoe UI", 10, "bold"))

        title_stack = tk.Frame(brand, bg=BG)
        title_stack.pack(side="left")
        title_line = tk.Frame(title_stack, bg=BG)
        title_line.pack(anchor="w")
        tk.Label(title_line, text="Anwin Fall", bg=BG, fg=TEXT, font=("Segoe UI", 15, "bold")).pack(side="left")
        if self.is_admin:
            tk.Label(
                title_line,
                text="ADMIN",
                bg=DANGER,
                fg="#ffffff",
                font=("Segoe UI", 7, "bold"),
                padx=6,
                pady=2,
            ).pack(side="left", padx=(8, 0))
        else:
            badge_outer = tk.Frame(title_line, bg=BADGE_BORDER, bd=0)
            badge_outer.pack(side="left", padx=(8, 0))
            tk.Label(
                badge_outer,
                text=BADGE_TEXT,
                bg=BADGE_BG,
                fg=BADGE_FG,
                font=("Segoe UI", 7, "bold"),
                padx=6,
                pady=1,
            ).pack(padx=1, pady=1)
        tk.Label(
            title_stack,
            text=SUBTITLE_TEXT,
            bg=BG,
            fg=MUTED,
            font=("Segoe UI", 8),
        ).pack(anchor="w")

        # Right-side action cluster
        actions = tk.Frame(header, bg=BG)
        actions.pack(side="right")

        self.brain_btn = ttk.Button(
            actions, text="Start Brain", style="Primary.TButton", command=self._toggle_brain, takefocus=False
        )
        self.brain_btn.pack(side="right")

        if not self.is_admin and sys.platform == "win32":
            self.admin_btn = ttk.Button(
                actions,
                text="Admin",
                style="Ghost.TButton",
                command=self._restart_as_admin,
                takefocus=False,
            )
            self.admin_btn.pack(side="right", padx=(0, 6))

        self.hud_btn = ttk.Button(
            actions, text="Hide HUD", style="Ghost.TButton", command=self._toggle_hud, takefocus=False
        )
        self.hud_btn.pack(side="right", padx=(0, 6))

        self.cap_header_btn = ttk.Button(
            actions, text="Hide Text", style="Ghost.TButton", command=self._toggle_captions, takefocus=False
        )
        self.cap_header_btn.pack(side="right", padx=(0, 6))

        self.listen_btn = ttk.Button(
            actions, text="Voice: OFF", style="Ghost.TButton", command=self._toggle_listen, takefocus=False
        )
        self.listen_btn.pack(side="right", padx=(0, 10))

        # Bordered live Status Pill
        pill_outer = tk.Frame(actions, bg=BORDER, bd=0)
        pill_outer.pack(side="right", padx=(0, 12))
        pill = tk.Frame(pill_outer, bg=CARD, padx=10, pady=5)
        pill.pack(padx=1, pady=1)
        self.status_dot = tk.Canvas(pill, width=10, height=10, bg=CARD, highlightthickness=0)
        self.status_dot.pack(side="left", padx=(0, 6))
        self.dot_id = self.status_dot.create_oval(1, 1, 9, 9, fill=MUTED, outline="")
        self.status_label = tk.Label(pill, text="Brain stopped", bg=CARD, fg=MUTED, font=("Segoe UI", 8, "bold"))
        self.status_label.pack(side="left")

        # Signature brand hairline (Gold / Arc Reactor Cyan / Crimson for Iron Man)
        accent_bar = tk.Frame(self.root, bg=BORDER, height=2 if ACTIVE_THEME == "iron-man" else 1)
        accent_bar.pack(fill="x")
        if ACTIVE_THEME == "iron-man":
            tk.Frame(accent_bar, bg=GOLD, width=120, height=2).pack(side="left")
            tk.Frame(accent_bar, bg=CYAN, width=160, height=2).pack(side="left")
            tk.Frame(accent_bar, bg=ACCENT, width=60, height=2).pack(side="left")
        else:
            tk.Frame(accent_bar, bg=CYAN, width=180, height=1).pack(side="left")

        # ── Segmented Tab Navigation Bar ────────────────────────────────────
        nav = tk.Frame(self.root, bg=BG, padx=20)
        nav.pack(fill="x", pady=(6, 0))
        tabs = [
            ("dashboard", "Dashboard"),
            ("voice", "Voice & Models"),
            ("safety", "Safety & System"),
        ]
        for key, label in tabs:
            tab_wrap = tk.Frame(nav, bg=BG)
            tab_wrap.pack(side="left", padx=(0, 18))
            btn = tk.Button(
                tab_wrap,
                text=label,
                bg=BG,
                fg=TEXT if key == "dashboard" else MUTED,
                activebackground=BG,
                activeforeground=CYAN,
                relief="flat",
                bd=0,
                cursor="hand2",
                font=("Segoe UI", 9, "bold") if key == "dashboard" else ("Segoe UI", 9),
                padx=4,
                pady=7,
                takefocus=0,
                command=lambda k=key: self._switch_tab(k),
            )
            btn.pack()
            ind = tk.Frame(tab_wrap, bg=CYAN if key == "dashboard" else BG, height=2)
            ind.pack(fill="x")
            self._tab_buttons[key] = btn
            self._tab_indicators[key] = ind

        tk.Frame(self.root, bg=BORDER, height=1).pack(fill="x")

        # ── Auto-Update Ready Banner (hidden until an update is staged) ─────
        self.update_banner = tk.Frame(self.root, bg=BANNER_BG, padx=20, pady=8)
        tk.Frame(self.update_banner, bg=GOLD if ACTIVE_THEME == "iron-man" else CYAN, width=3, height=22).pack(
            side="left", padx=(0, 10)
        )
        self.update_banner_label = tk.Label(
            self.update_banner,
            text="Update ready",
            bg=BANNER_BG,
            fg=TEXT,
            font=("Segoe UI", 9, "bold"),
            anchor="w",
        )
        self.update_banner_label.pack(side="left", fill="x", expand=True)
        ttk.Button(
            self.update_banner,
            text="Later",
            style="Ghost.TButton",
            command=self._dismiss_update_banner,
            takefocus=False,
        ).pack(side="right")
        ttk.Button(
            self.update_banner,
            text="Install & Restart",
            style="Primary.TButton",
            command=self._install_staged_update,
            takefocus=False,
        ).pack(side="right", padx=(0, 8))

        # ── Main Content Host ───────────────────────────────────────────────
        self._content_host = tk.Frame(self.root, bg=BG, padx=20, pady=14)
        self._content_host.pack(fill="both", expand=True)
        host = self._content_host

        dash_tab = tk.Frame(host, bg=BG)
        voice_tab = tk.Frame(host, bg=BG)
        safety_tab = tk.Frame(host, bg=BG)
        self._tab_frames = {
            "dashboard": dash_tab,
            "voice": voice_tab,
            "safety": safety_tab,
        }

        self._build_dashboard_tab(dash_tab)
        self._build_voice_tab(voice_tab)
        self._build_safety_tab(safety_tab)
        self._switch_tab("dashboard")

    def _build_dashboard_tab(self, parent: tk.Frame) -> None:
        # 1. Command Composer Card
        comp_outer, comp = _make_card(parent, padx=16, pady=14)
        comp_outer.pack(fill="x", pady=(0, 12))

        comp_hdr = tk.Frame(comp, bg=CARD)
        comp_hdr.pack(fill="x", pady=(0, 8))
        tk.Frame(comp_hdr, bg=SECTION_RAIL, width=3, height=16).pack(side="left", padx=(0, 8))
        tk.Label(comp_hdr, text="Task Command", bg=CARD, fg=TEXT, font=("Segoe UI", 10, "bold")).pack(side="left")
        tk.Label(
            comp_hdr,
            text="Ctrl+Space mic  •  Ctrl+Enter run  •  Esc×2 stop",
            bg=SURFACE_ALT,
            fg=MUTED,
            font=("Segoe UI", 8),
            padx=8,
            pady=2,
        ).pack(side="right")

        prompt_box = tk.Frame(comp, bg=BORDER, padx=1, pady=1)
        prompt_box.pack(fill="x", pady=(0, 10))
        self.prompt_text = tk.Text(
            prompt_box,
            height=4,
            bg=SURFACE_ALT,
            fg=TEXT,
            insertbackground=CYAN,
            selectbackground=ACCENT,
            selectforeground="#ffffff",
            relief="flat",
            bd=0,
            padx=10,
            pady=8,
            font=("Segoe UI", 10),
            wrap="word",
        )
        self.prompt_text.pack(fill="x")
        self.prompt_text.bind("<Control-Return>", self._on_ctrl_enter)
        self.prompt_text.bind("<FocusIn>", lambda _e: prompt_box.configure(bg=BORDER_FOCUS))
        self.prompt_text.bind("<FocusOut>", lambda _e: prompt_box.configure(bg=BORDER))

        mode_bar = tk.Frame(comp, bg=CARD)
        mode_bar.pack(fill="x")
        tk.Label(mode_bar, text="Mode:", bg=CARD, fg=MUTED, font=("Segoe UI", 9, "bold")).pack(side="left", padx=(0, 8))
        for m, label in [
            ("dry-run", "Dry-run"),
            ("guide", "Guide"),
            ("background", "Background"),
            ("drive", "Drive"),
        ]:
            ttk.Radiobutton(mode_bar, text=label, value=m, variable=self.mode_var).pack(side="left", padx=(0, 12))

        self.stop_btn = ttk.Button(
            mode_bar, text="Stop", style="Danger.TButton", command=self._stop_task, state="disabled"
        )
        self.stop_btn.pack(side="right")
        self.run_btn = ttk.Button(mode_bar, text="Run Task", style="Primary.TButton", command=self._run_task)
        self.run_btn.pack(side="right", padx=(0, 8))

        # 2. Live Summary Strip (3 balanced cards)
        strip = tk.Frame(parent, bg=BG)
        strip.pack(fill="x", pady=(0, 12))
        strip.columnconfigure(0, weight=1, uniform="stat")
        strip.columnconfigure(1, weight=1, uniform="stat")
        strip.columnconfigure(2, weight=1, uniform="stat")

        # Card A: Active Model
        m_outer, m_card = _make_card(strip, padx=14, pady=10)
        m_outer.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        m_top = tk.Frame(m_card, bg=CARD)
        m_top.pack(fill="x")
        tk.Label(m_top, text="ACTIVE MODEL", bg=CARD, fg=CARD_MICRO_FG, font=("Segoe UI", 7, "bold")).pack(side="left")
        self.dash_key_badge = tk.Label(m_top, text="", bg=CARD, fg=MUTED, font=("Segoe UI", 7, "bold"))
        self.dash_key_badge.pack(side="right")
        self.dash_model_label = tk.Label(m_card, text="—", bg=CARD, fg=TEXT, font=("Segoe UI", 10, "bold"), anchor="w")
        self.dash_model_label.pack(fill="x", pady=(4, 0))
        tk.Button(
            m_card,
            text="Configure →",
            bg=CARD,
            fg=CYAN,
            activebackground=CARD,
            activeforeground=TEXT,
            relief="flat",
            bd=0,
            cursor="hand2",
            font=("Segoe UI", 8),
            anchor="w",
            padx=0,
            pady=0,
            takefocus=0,
            command=lambda: self._switch_tab("voice"),
        ).pack(anchor="w", pady=(2, 0))

        # Card B: Microphone & Voice Mode
        v_outer, v_card = _make_card(strip, padx=14, pady=10)
        v_outer.grid(row=0, column=1, sticky="nsew", padx=3)
        tk.Label(v_card, text="VOICE & MICROPHONE", bg=CARD, fg=CARD_MICRO_FG, font=("Segoe UI", 7, "bold")).pack(anchor="w")
        self.dash_voice_label = tk.Label(v_card, text="—", bg=CARD, fg=TEXT, font=("Segoe UI", 10, "bold"), anchor="w")
        self.dash_voice_label.pack(fill="x", pady=(4, 5))
        self.dash_mic_meter = tk.Canvas(
            v_card, height=8, bg=SURFACE_ALT, highlightthickness=1, highlightbackground=BORDER
        )
        self.dash_mic_meter.pack(fill="x")
        self._dash_mic_bar = self.dash_mic_meter.create_rectangle(0, 0, 0, 8, fill=OK, outline="")

        # Card C: Memory & Client
        c_outer, c_card = _make_card(strip, padx=14, pady=10)
        c_outer.grid(row=0, column=2, sticky="nsew", padx=(6, 0))
        c_top = tk.Frame(c_card, bg=CARD)
        c_top.pack(fill="x")
        tk.Label(c_top, text="MEMORY & CLIENT", bg=CARD, fg=CARD_MICRO_FG, font=("Segoe UI", 7, "bold")).pack(side="left")
        tk.Button(
            c_top,
            text="View / Add",
            bg=CARD,
            fg=CYAN,
            activebackground=CARD,
            activeforeground=TEXT,
            relief="flat",
            bd=0,
            cursor="hand2",
            font=("Segoe UI", 8),
            padx=0,
            pady=0,
            takefocus=0,
            command=self._open_memory_dialog,
        ).pack(side="right")
        self.dash_mem_label = tk.Label(
            c_card,
            text=f"{self.memory.count()} saved memories",
            bg=CARD,
            fg=TEXT,
            font=("Segoe UI", 10, "bold"),
            anchor="w",
        )
        self.dash_mem_label.pack(fill="x", pady=(4, 0))
        self.client_status = ttk.Label(c_card, text="Client: checking...", style="Hint.TLabel")
        self.client_status.pack(anchor="w", pady=(2, 0))

        # 3. Activity Console Card
        log_outer, log_card = _make_card(parent, padx=14, pady=12)
        log_outer.pack(fill="both", expand=True)

        log_hdr = tk.Frame(log_card, bg=CARD)
        log_hdr.pack(fill="x", pady=(0, 8))
        tk.Frame(log_hdr, bg=ACCENT, width=3, height=15).pack(side="left", padx=(0, 8))
        tk.Label(log_hdr, text="Activity Log", bg=CARD, fg=TEXT, font=("Segoe UI", 10, "bold")).pack(side="left")
        tk.Label(log_hdr, text="  •  auto-saved with API key redaction", bg=CARD, fg=SUBTLE, font=("Segoe UI", 8)).pack(
            side="left"
        )
        ttk.Button(log_hdr, text="Clear Log", style="Ghost.TButton", command=self._clear_log).pack(side="right")

        log_well = tk.Frame(log_card, bg=BORDER, padx=1, pady=1)
        log_well.pack(fill="both", expand=True)
        self.log = scrolledtext.ScrolledText(
            log_well,
            bg=SURFACE_ALT,
            fg=TEXT,
            relief="flat",
            bd=0,
            padx=10,
            pady=8,
            font=("Consolas", 9),
            state="disabled",
            wrap="word",
        )
        self.log.pack(fill="both", expand=True)
        self.log.tag_config("info", foreground=MUTED)
        self.log.tag_config("ok", foreground=OK)
        self.log.tag_config("warn", foreground=WARN)
        self.log.tag_config("err", foreground=DANGER)
        self.log.tag_config("say", foreground=SAY)

    def _build_voice_tab(self, parent: tk.Frame) -> None:
        # Card 1: Model & API Credentials
        cred_outer, cred = _make_card(parent, padx=16, pady=14)
        cred_outer.pack(fill="x", pady=(0, 12))
        self._section_title(
            cred,
            "Model & API Credentials",
            "Keys are encrypted per-user with Windows DPAPI and automatically redacted from logs.",
        )

        grid1 = tk.Frame(cred, bg=CARD)
        grid1.pack(fill="x")
        grid1.columnconfigure(1, weight=1)
        grid1.columnconfigure(3, weight=1)

        ttk.Label(grid1, text="Model / Provider", style="Muted.TLabel").grid(
            row=0, column=0, sticky="w", padx=(0, 10), pady=6
        )
        self.provider_combo = ttk.Combobox(grid1, textvariable=self.provider_var, values=PROVIDER_PRESETS)
        self.provider_combo.grid(row=0, column=1, sticky="ew", padx=(0, 18), pady=6)

        ttk.Label(grid1, text="Thinking Effort", style="Muted.TLabel").grid(
            row=0, column=2, sticky="w", padx=(0, 10), pady=6
        )
        self.thinking_combo = ttk.Combobox(
            grid1, textvariable=self.thinking_var, values=THINKING_PRESETS, state="readonly"
        )
        self.thinking_combo.grid(row=0, column=3, sticky="ew", pady=6)

        ttk.Label(grid1, text="API Key", style="Muted.TLabel").grid(row=1, column=0, sticky="w", padx=(0, 10), pady=6)
        key_row = tk.Frame(grid1, bg=CARD)
        key_row.grid(row=1, column=1, columnspan=3, sticky="ew", pady=6)
        self.api_key_entry = ttk.Entry(key_row, textvariable=self.api_key_var, show="*")
        self.api_key_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.api_key_toggle_btn = ttk.Button(
            key_row, text="Show", style="Ghost.TButton", command=self._toggle_api_key_visibility, width=6
        )
        self.api_key_toggle_btn.pack(side="left", padx=(0, 6))
        ttk.Button(key_row, text="Forget", style="Ghost.TButton", command=self._forget_api_key).pack(side="left")

        ttk.Label(grid1, text="Brain URL", style="Muted.TLabel").grid(row=2, column=0, sticky="w", padx=(0, 10), pady=6)
        ttk.Entry(grid1, textvariable=self.url_var).grid(row=2, column=1, sticky="ew", padx=(0, 18), pady=6)

        dpapi_box = tk.Frame(grid1, bg=CARD)
        dpapi_box.grid(row=2, column=2, columnspan=2, sticky="ew", pady=6)
        ttk.Checkbutton(
            dpapi_box,
            text="Remember key (DPAPI)",
            variable=self.remember_key_var,
            command=self._on_remember_key_toggle,
        ).pack(side="left", padx=(0, 10))
        self.key_status = ttk.Label(dpapi_box, text="", style="Muted.TLabel")
        self.key_status.pack(side="left")

        # Card 2: Voice & Audio
        voice_outer, voice = _make_card(parent, padx=16, pady=14)
        voice_outer.pack(fill="x")
        self._section_title(
            voice,
            "Voice & Audio",
            "Press your toggle hotkey once to wake the microphone, and again to turn it off.",
        )

        grid2 = tk.Frame(voice, bg=CARD)
        grid2.pack(fill="x")
        grid2.columnconfigure(1, weight=1)
        grid2.columnconfigure(3, weight=1)

        ttk.Label(grid2, text="Voice Mode", style="Muted.TLabel").grid(
            row=0, column=0, sticky="w", padx=(0, 10), pady=6
        )
        self.voice_mode_combo = ttk.Combobox(
            grid2,
            textvariable=self.voice_mode_var,
            values=["gemini-live", "toggle-listen", "push-to-talk", "auto-listen"],
            state="readonly",
        )
        self.voice_mode_combo.grid(row=0, column=1, sticky="ew", padx=(0, 18), pady=6)

        ttk.Label(grid2, text="Toggle Hotkey", style="Muted.TLabel").grid(
            row=0, column=2, sticky="w", padx=(0, 10), pady=6
        )
        self.hotkey_combo = ttk.Combobox(
            grid2,
            textvariable=self.toggle_hotkey_var,
            values=list(TOGGLE_HOTKEYS.keys()),
            state="readonly",
        )
        self.hotkey_combo.grid(row=0, column=3, sticky="ew", pady=6)

        ttk.Label(grid2, text="Voice STT", style="Muted.TLabel").grid(row=1, column=0, sticky="w", padx=(0, 10), pady=6)
        stt_box = tk.Frame(grid2, bg=CARD)
        stt_box.grid(row=1, column=1, sticky="ew", padx=(0, 18), pady=6)
        self.stt_combo = ttk.Combobox(stt_box, textvariable=self.stt_var, values=STT_PRESETS)
        self.stt_combo.pack(side="left", fill="x", expand=True, padx=(0, 6))
        ttk.Button(stt_box, text="Models", style="Ghost.TButton", command=self._open_speech_models).pack(side="right")

        ttk.Label(grid2, text="Live Model", style="Muted.TLabel").grid(
            row=1, column=2, sticky="w", padx=(0, 10), pady=6
        )
        self.live_provider_combo = ttk.Combobox(
            grid2, textvariable=self.live_provider_var, values=LIVE_PROVIDER_PRESETS
        )
        self.live_provider_combo.grid(row=1, column=3, sticky="ew", pady=6)

        ttk.Label(grid2, text="Microphone", style="Muted.TLabel").grid(
            row=2, column=0, sticky="w", padx=(0, 10), pady=6
        )
        mic_box = tk.Frame(grid2, bg=CARD)
        mic_box.grid(row=2, column=1, columnspan=2, sticky="ew", padx=(0, 18), pady=6)
        self.mic_combo = ttk.Combobox(mic_box, textvariable=self.mic_device_var, state="readonly")
        self.mic_combo.pack(side="left", fill="x", expand=True, padx=(0, 6))
        ttk.Button(mic_box, text="Refresh", style="Ghost.TButton", command=self._refresh_mics).pack(side="right")

        ttk.Checkbutton(
            grid2,
            text="Speak Gemini Live replies",
            variable=self.live_speak_var,
        ).grid(row=2, column=3, sticky="w", pady=6)

        ttk.Checkbutton(
            grid2,
            text="Mute mic while speaking (loudspeaker echo guard — uncheck for headphones)",
            variable=self.live_echo_guard_var,
        ).grid(row=3, column=1, columnspan=3, sticky="w", pady=(0, 4))

        meter_row = tk.Frame(voice, bg=CARD)
        meter_row.pack(fill="x", pady=(10, 0))
        tk.Label(meter_row, text="Mic Level", bg=CARD, fg=MUTED, font=("Segoe UI", 9)).pack(side="left", padx=(0, 10))
        self.mic_meter = tk.Canvas(
            meter_row, width=200, height=12, bg=SURFACE_ALT, highlightthickness=1, highlightbackground=BORDER
        )
        self.mic_meter.pack(side="left", fill="x", expand=True)
        self._mic_meter_bar = self.mic_meter.create_rectangle(0, 0, 0, 12, fill=OK, outline="")

    def _build_safety_tab(self, parent: tk.Frame) -> None:
        # Card 0: Appearance & Theme
        thm_outer, thm = _make_card(parent, padx=16, pady=12)
        thm_outer.pack(fill="x", pady=(0, 12))
        self._section_title(
            thm,
            "Appearance & Theme",
            "Switch between the Iron Man (Anwin Industries) and Studio Dark themes.",
        )
        thm_row = tk.Frame(thm, bg=CARD)
        thm_row.pack(fill="x")
        ttk.Label(thm_row, text="Theme:", style="Muted.TLabel", width=8).pack(side="left")
        self.theme_combo = ttk.Combobox(
            thm_row,
            textvariable=self.theme_var,
            values=list(THEME_LABELS.values()),
            state="readonly",
            width=26,
        )
        self.theme_combo.pack(side="left", padx=(0, 10))
        ttk.Button(
            thm_row,
            text="Apply & Restart",
            style="Primary.TButton",
            command=self._apply_theme_restart,
        ).pack(side="left")

        # Card 1: Privacy & Execution Controls
        priv_outer, priv = _make_card(parent, padx=16, pady=14)
        priv_outer.pack(fill="x", pady=(0, 12))
        self._section_title(
            priv,
            "Privacy & Execution",
            "Limit capture scope, guard password managers, and tune session safety limits.",
        )

        scope_row = tk.Frame(priv, bg=CARD)
        scope_row.pack(fill="x", pady=(0, 10))
        ttk.Label(scope_row, text="Scope:", style="Muted.TLabel", width=8).pack(side="left")
        ttk.Radiobutton(scope_row, text="Full screen", value="fullscreen", variable=self.scope_var).pack(
            side="left", padx=(0, 12)
        )
        ttk.Radiobutton(scope_row, text="Private app:", value="private", variable=self.scope_var).pack(
            side="left", padx=(0, 6)
        )
        self.app_combo = ttk.Combobox(scope_row, textvariable=self.app_var, width=24)
        self.app_combo.pack(side="left", padx=(0, 6))
        ttk.Button(scope_row, text="Refresh", style="Ghost.TButton", command=self._refresh_apps).pack(side="left")

        limits_row = tk.Frame(priv, bg=CARD)
        limits_row.pack(fill="x", pady=(0, 12))
        ttk.Label(limits_row, text="Timeout (s):", style="Muted.TLabel").pack(side="left", padx=(0, 6))
        ttk.Entry(limits_row, textvariable=self.seconds_var, width=7).pack(side="left", padx=(0, 18))
        ttk.Label(limits_row, text="Max turns:", style="Muted.TLabel").pack(side="left", padx=(0, 6))
        ttk.Entry(limits_row, textvariable=self.max_turns_var, width=6).pack(side="left", padx=(0, 18))
        ttk.Label(limits_row, text="Max audit passes:", style="Muted.TLabel").pack(side="left", padx=(0, 6))
        ttk.Entry(limits_row, textvariable=self.max_audit_passes_var, width=5).pack(side="left")

        tk.Frame(priv, bg=BORDER, height=1).pack(fill="x", pady=(0, 10))

        checks = tk.Frame(priv, bg=CARD)
        checks.pack(fill="x")
        checks.columnconfigure(0, weight=1)
        checks.columnconfigure(1, weight=1)
        ttk.Checkbutton(
            checks,
            text="Hide password managers & fields",
            variable=self.hide_pw_var,
        ).grid(row=0, column=0, sticky="w", pady=4)
        ttk.Checkbutton(
            checks,
            text="Auto-approve non-critical actions",
            variable=self.auto_approve_var,
            command=self._on_auto_approve_toggle,
        ).grid(row=0, column=1, sticky="w", pady=4)
        ttk.Checkbutton(
            checks,
            text="Audit & resume until done",
            variable=self.audit_resume_var,
        ).grid(row=1, column=0, sticky="w", pady=4)
        ttk.Checkbutton(
            checks,
            text="Screen glow overlay",
            variable=self.overlay_var,
            command=self._toggle_overlay,
        ).grid(row=1, column=1, sticky="w", pady=4)
        ttk.Checkbutton(
            checks,
            text="Offline mode (--fake)",
            variable=self.fake_var,
        ).grid(row=2, column=0, sticky="w", pady=4)

        # Card 2: Administrator & System Tools
        adm_outer, adm = _make_card(parent, padx=16, pady=14, border="#7f1d1d" if self.is_admin else BORDER)
        adm_outer.pack(fill="x", pady=(0, 12))
        self._section_title(
            adm,
            "Administrator & System Tools",
            "Opt-in access to Services, Regedit, Device Manager, Firewall, and terminals (each asks first).",
        )
        ttk.Checkbutton(
            adm,
            text="Allow Admin / System Tools (every launch requires Yes/No confirmation)",
            variable=self.allow_system_tools_var,
            command=self._on_allow_system_tools_toggle,
        ).pack(anchor="w")
        if self.is_admin:
            tk.Label(
                adm,
                text="Running elevated — Anwin Fall can interact with Administrator windows and Windows Settings.",
                bg="#2a1215",
                fg="#fca5a5",
                font=("Segoe UI", 8, "bold"),
                padx=10,
                pady=6,
                anchor="w",
            ).pack(fill="x", pady=(10, 0))
        elif sys.platform == "win32":
            adm_btn_row = tk.Frame(adm, bg=CARD)
            adm_btn_row.pack(fill="x", pady=(10, 0))
            ttk.Button(
                adm_btn_row,
                text="Restart as Administrator",
                style="Ghost.TButton",
                command=self._restart_as_admin,
            ).pack(side="left")

        # Card 3: Automatic GitHub Updates
        upd_outer, upd = _make_card(parent, padx=16, pady=12)
        upd_outer.pack(fill="x", pady=(0, 12))
        self._section_title(
            upd,
            "Automatic GitHub Updates",
            "Automatically checks stark-industries-anwin/anwin-fall, downloads verified updates, and asks to install.",
        )
        ttk.Checkbutton(
            upd,
            text="Auto-download updates in the background and prompt me to install",
            variable=self.auto_update_var,
            command=self._on_auto_update_toggle,
        ).pack(anchor="w")
        upd_row = tk.Frame(upd, bg=CARD)
        upd_row.pack(fill="x", pady=(8, 0))
        local_sha = local_commit_sha(self.repo_root, self._update_state_dir)
        initial_upd_txt = f"Installed: {local_sha[:7]}" if local_sha else "Installed: custom build"
        self.update_status_label = ttk.Label(upd_row, text=initial_upd_txt, style="Muted.TLabel")
        self.update_status_label.pack(side="left", padx=(0, 12))
        self.check_update_btn = ttk.Button(
            upd_row,
            text="Check for Updates Now",
            style="Ghost.TButton",
            command=self._manual_update_check,
        )
        self.check_update_btn.pack(side="right")

        # Card 4: Persistent Memory
        mem_outer, mem = _make_card(parent, padx=16, pady=12)
        mem_outer.pack(fill="x")
        self._section_title(
            mem,
            "Persistent Memory & Learned Shortcuts",
            "Preferences and instructions Anwin Fall remembers across restarts.",
        )
        mem_row = tk.Frame(mem, bg=CARD)
        mem_row.pack(fill="x")
        self.mem_label = ttk.Label(
            mem_row, text=f"Saved memories & shortcuts: {self.memory.count()}", style="Card.TLabel"
        )
        self.mem_label.pack(side="left", padx=(0, 12))
        ttk.Button(mem_row, text="View / Add", style="Primary.TButton", command=self._open_memory_dialog).pack(
            side="left", padx=(0, 8)
        )
        ttk.Button(mem_row, text="Clear All", style="Ghost.TButton", command=self._clear_memory).pack(side="left")

    def _on_ctrl_enter(self, _event: tk.Event) -> str:
        self._run_task()
        return "break"

    def _post_ui(self, fn: Callable[[], None]) -> None:
        """Schedule a callable on the Tk main thread without touching Tk from worker threads."""
        self.ui_queue.put(fn)

    def _emit(self, text: str, tag: str = "") -> None:
        self.log_queue.put((text, tag))

    def _scrub_log(self, text: str) -> str:
        out = text
        try:
            key = self.api_key_var.get().strip()
            if key and len(key) >= 8:
                out = out.replace(key, "[REDACTED]")
        except Exception:
            pass  # Log redaction must not break logging.
        out = re.sub(r"AIza[0-9A-Za-z_\-]{12,}", "[REDACTED]", out)
        out = re.sub(r"\bsk-[0-9A-Za-z_\-]{12,}", "[REDACTED]", out)
        return out

    def _drain_queues(self) -> None:
        # Drain thread-safe UI callbacks first.
        while True:
            try:
                fn = self.ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception as exc:
                self.log_queue.put((f"UI callback error: {exc}", "err"))
        # Drain log lines.
        while True:
            try:
                text, tag = self.log_queue.get_nowait()
            except queue.Empty:
                break
            self.log.configure(state="normal")
            self.log.insert("end", text + "\n", tag or "")
            self.log.see("end")
            self.log.configure(state="disabled")
            if text.startswith("learned:") or text.startswith("say: memory:") or text.startswith("memory:"):
                self._update_memory_label()
            try:
                log_path = Path.home() / ".freefall" / "gui.log"
                log_path.parent.mkdir(parents=True, exist_ok=True)
                ts = time.strftime("%Y-%m-%d %H:%M:%S")
                safe_line = self._scrub_log(str(text))
                with log_path.open("a", encoding="utf-8") as fh:
                    fh.write(f"[{ts}] [{tag or 'out'}] {safe_line}\n")
            except OSError:
                pass  # Log file writes are best-effort.
        self.root.after(20, self._drain_queues)

    def _sync_rt_cfg(self) -> None:
        """Capture Tk variable values into a plain dict safe for worker threads."""
        snapshot = {
            "provider": self.provider_var.get().strip(),
            "api_key": self.api_key_var.get().strip(),
            "stt": self.stt_var.get().strip(),
            "live_provider": self.live_provider_var.get().strip() or LIVE_PROVIDER_PRESETS[0],
            "voice_mode": self.voice_mode_var.get().strip() or "gemini-live",
            "toggle_hotkey": self.toggle_hotkey_var.get().strip() or DEFAULT_TOGGLE_HOTKEY,
            "mic_device": self.mic_device_var.get().strip() or SYSTEM_DEFAULT_MIC,
        }
        with self._cfg_lock:
            self._rt_cfg = snapshot

    def _get_rt_cfg(self) -> dict[str, str]:
        with self._cfg_lock:
            return dict(self._rt_cfg)

    def _current_settings_dict(self) -> dict[str, object]:
        mic = self.mic_device_var.get().strip()
        if mic == SYSTEM_DEFAULT_MIC:
            mic = ""
        return {
            "theme": THEME_KEYS_BY_LABEL.get(self.theme_var.get().strip(), "iron-man"),
            "url": self.url_var.get().strip() or DEFAULT_BRAIN_URL,
            "provider": self.provider_var.get().strip() or PROVIDER_PRESETS[0],
            "thinking": self.thinking_var.get().strip().lower() or "low",
            "stt": self.stt_var.get().strip() or STT_PRESETS[0],
            "live_provider": self.live_provider_var.get().strip() or LIVE_PROVIDER_PRESETS[0],
            "live_speak": bool(self.live_speak_var.get()),
            "live_echo_guard": bool(self.live_echo_guard_var.get()),
            "voice_mode": self.voice_mode_var.get().strip() or "gemini-live",
            "toggle_hotkey": self.toggle_hotkey_var.get().strip() or DEFAULT_TOGGLE_HOTKEY,
            "mic_device": mic,
            "mode": self.mode_var.get().strip() or "dry-run",
            "scope": self.scope_var.get().strip() or "fullscreen",
            "app": self.app_var.get().strip() or "notepad",
            "seconds": self.seconds_var.get().strip() or "300",
            "max_turns": self.max_turns_var.get().strip() or "30",
            "hide_pw": bool(self.hide_pw_var.get()),
            "auto_approve": bool(self.auto_approve_var.get()),
            "allow_system_tools": bool(self.allow_system_tools_var.get()),
            "audit_resume": bool(self.audit_resume_var.get()),
            "max_audit_passes": self.max_audit_passes_var.get().strip() or "2",
            "overlay": bool(self.overlay_var.get()),
            "remember_api_key": bool(self.remember_key_var.get()),
            "auto_update": bool(self.auto_update_var.get()),
        }

    def _save_settings(self, *, save_key: bool = True) -> None:
        self._sync_rt_cfg()
        try:
            self.settings_store.save_settings(self._current_settings_dict())
        except Exception as exc:
            self._emit(f"Could not save settings: {exc}", "warn")
        if save_key:
            if self.remember_key_var.get():
                key = self.api_key_var.get().strip()
                if key:
                    if self.settings_store.secure_storage_available:
                        try:
                            self.settings_store.save_api_key(key)
                        except Exception as exc:
                            self._emit(f"Could not save API key via Windows DPAPI: {exc}", "warn")
                else:
                    self.settings_store.delete_api_key()
            else:
                self.settings_store.delete_api_key()
        self._update_key_status()

    def _schedule_save_settings(self) -> None:
        self._sync_rt_cfg()
        self._update_dashboard_summary()
        if self._pending_save_id is not None:
            try:
                self.root.after_cancel(self._pending_save_id)
            except Exception:
                pass  # Pending timer may already have fired or been cancelled.
        self._pending_save_id = self.root.after(450, self._flush_scheduled_save)

    def _flush_scheduled_save(self) -> None:
        self._pending_save_id = None
        self._save_settings(save_key=True)

    def _install_setting_traces(self) -> None:
        vars_to_save = (
            self.theme_var,
            self.url_var,
            self.provider_var,
            self.thinking_var,
            self.api_key_var,
            self.stt_var,
            self.live_provider_var,
            self.live_speak_var,
            self.live_echo_guard_var,
            self.voice_mode_var,
            self.toggle_hotkey_var,
            self.mic_device_var,
            self.mode_var,
            self.scope_var,
            self.app_var,
            self.seconds_var,
            self.max_turns_var,
            self.hide_pw_var,
            self.auto_approve_var,
            self.allow_system_tools_var,
            self.audit_resume_var,
            self.max_audit_passes_var,
            self.overlay_var,
            self.remember_key_var,
            self.auto_update_var,
        )
        for v in vars_to_save:
            v.trace_add("write", lambda *_args: self._schedule_save_settings())

    def _update_dashboard_summary(self) -> None:
        model_lbl = getattr(self, "dash_model_label", None)
        if model_lbl is not None:
            raw_provider = self.provider_var.get().strip() or "—"
            short_model = raw_provider.split(":", 1)[1] if ":" in raw_provider else raw_provider
            model_lbl.configure(text=short_model[:28])
        voice_lbl = getattr(self, "dash_voice_label", None)
        if voice_lbl is not None:
            vmode = self.voice_mode_var.get().strip() or "gemini-live"
            hotkey = self.toggle_hotkey_var.get().strip() or DEFAULT_TOGGLE_HOTKEY
            voice_lbl.configure(text=f"{vmode}  ({hotkey})"[:30])

    def _update_key_status(self) -> None:
        label = getattr(self, "key_status", None)
        badge = getattr(self, "dash_key_badge", None)
        if not self.remember_key_var.get():
            text, badge_txt, color = "(session only)", "SESSION", MUTED
        elif not self.settings_store.secure_storage_available:
            text, badge_txt, color = "(DPAPI Windows-only)", "NO DPAPI", WARN
        elif self.settings_store.has_saved_api_key():
            text, badge_txt, color = "(saved encrypted)", "DPAPI ✓", OK
        else:
            text, badge_txt, color = "(not saved yet)", "KEY NEEDED", WARN if self.api_key_var.get().strip() else MUTED
        if label:
            label.configure(text=text, foreground=color)
        if badge:
            badge.configure(text=badge_txt, fg=color)
        self._update_dashboard_summary()

    def _on_remember_key_toggle(self) -> None:
        self._save_settings(save_key=True)
        if not self.remember_key_var.get():
            self._emit("Saved API key removed. Keys will stay in memory for this session only.", "info")

    def _forget_api_key(self) -> None:
        deleted = self.settings_store.delete_api_key()
        self.api_key_var.set("")
        self._sync_rt_cfg()
        self._update_key_status()
        msg = "Deleted saved DPAPI API key." if deleted else "Cleared API key field."
        self._emit(msg, "info")

    def _refresh_mics(self) -> None:
        self._input_devices = list_input_devices()
        names = [SYSTEM_DEFAULT_MIC] + [name for _idx, name in self._input_devices]
        self.mic_combo["values"] = names
        cur = self.mic_device_var.get().strip()
        if not cur or (cur != SYSTEM_DEFAULT_MIC and cur not in names):
            # Keep saved name visible if unplugged so user sees it, else default.
            if not cur:
                self.mic_device_var.set(SYSTEM_DEFAULT_MIC)

    def _set_mic_meter(self, db: float) -> None:
        level = dbfs_to_level(db)
        color = DANGER if db > -6.0 else (WARN if db > -20.0 else METER_LOW)
        for attr, bar_attr, height in (
            ("mic_meter", "_mic_meter_bar", 12),
            ("dash_mic_meter", "_dash_mic_bar", 8),
        ):
            meter = getattr(self, attr, None)
            bar_id = getattr(self, bar_attr, None)
            if not meter or bar_id is None:
                continue
            width = max(1, meter.winfo_width())
            meter.coords(bar_id, 0, 0, int(width * level), height)
            meter.itemconfig(bar_id, fill=color)

    def _open_memory_dialog(self) -> None:
        win = tk.Toplevel(self.root)
        win.title("Anwin Fall — Persistent Memory")
        win.geometry("580x400")
        win.configure(bg=BG)
        win.transient(self.root)
        enable_dark_titlebar(win)

        hdr = tk.Frame(win, bg=BG, padx=18, pady=12)
        hdr.pack(fill="x")
        tk.Frame(hdr, bg=SECTION_RAIL, width=3, height=32).pack(side="left", padx=(0, 10))
        hdr_txt = tk.Frame(hdr, bg=BG)
        hdr_txt.pack(side="left", fill="x", expand=True)
        tk.Label(hdr_txt, text="Persistent Memory", bg=BG, fg=TEXT, font=("Segoe UI", 13, "bold"), anchor="w").pack(
            anchor="w"
        )
        tk.Label(
            hdr_txt,
            text="Instructions & preferences Anwin Fall remembers across restarts.",
            bg=BG,
            fg=MUTED,
            font=("Segoe UI", 9),
            anchor="w",
        ).pack(anchor="w")

        tk.Frame(win, bg=BORDER, height=1).pack(fill="x")

        body_outer, body = _make_card(win, padx=12, pady=10)
        body_outer.pack(fill="both", expand=True, padx=18, pady=(14, 10))

        lst_well = tk.Frame(body, bg=BORDER, padx=1, pady=1)
        lst_well.pack(fill="both", expand=True)
        lst = tk.Listbox(
            lst_well,
            bg=SURFACE_ALT,
            fg=TEXT,
            selectbackground=ACCENT,
            selectforeground="#ffffff",
            relief="flat",
            bd=0,
            highlightthickness=0,
            font=("Segoe UI", 9),
        )
        lst.pack(fill="both", expand=True)

        def reload_list() -> None:
            lst.delete(0, "end")
            for n in self.memory.list_notes():
                lst.insert("end", n)
            self._update_memory_label()

        add_outer, add_row = _make_card(win, padx=10, pady=8)
        add_outer.pack(fill="x", padx=18, pady=(0, 14))
        entry_var = tk.StringVar()
        ent = ttk.Entry(add_row, textvariable=entry_var)
        ent.pack(side="left", fill="x", expand=True, padx=(0, 8))

        def do_add() -> None:
            ok, msg = self.memory.add_note(entry_var.get())
            if ok:
                entry_var.set("")
                reload_list()
                self._emit(f"memory: {msg}", "info")
            else:
                messagebox.showwarning("Memory", msg, parent=win)

        def do_remove() -> None:
            sel = lst.curselection()
            if not sel:
                return
            item = lst.get(sel[0])
            self.memory.remove_note(item)
            reload_list()

        ent.bind("<Return>", lambda _e: do_add())
        ttk.Button(add_row, text="Add", style="Primary.TButton", command=do_add).pack(side="left", padx=(0, 6))
        ttk.Button(add_row, text="Delete Selected", style="Ghost.TButton", command=do_remove).pack(side="left")
        reload_list()

    def _clear_memory(self) -> None:
        if messagebox.askyesno(
            "Clear Learned Memory", "Delete all saved instructions and learned shortcuts?", parent=self.root
        ):
            self.memory.clear()
            self._update_memory_label()
            self._emit("Cleared learned task memory.", "info")

    def _update_memory_label(self) -> None:
        count = self.memory.count()
        lbl = getattr(self, "mem_label", None)
        if lbl:
            lbl.configure(text=f"Saved memories & shortcuts: {count}")
        dash_lbl = getattr(self, "dash_mem_label", None)
        if dash_lbl:
            suffix = "memory" if count == 1 else "memories"
            dash_lbl.configure(text=f"{count} saved {suffix}")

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
                pass  # Platform Tk build may reject optional hotkey sequence.

    def _on_auto_approve_toggle(self) -> None:
        if not self.auto_approve_var.get():
            return
        admin_note = (
            "\n\nWARNING: Anwin Fall is currently running as ADMINISTRATOR — auto-approve increases the risk "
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
            "This allows Anwin Fall to request opening allowlisted Windows admin & settings tools "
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
            "Running Anwin Fall as Administrator lets it control elevated Windows 11 apps "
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
                pass  # Audio chimes are optional.

        threading.Thread(target=beep, daemon=True).start()

    def _open_speech_models(self) -> None:
        SpeechModelsDialog(self)

    def _hide_hud(self) -> None:
        hud = getattr(self, "hud", None)
        if hud:
            hud.hide()
        self.hud_visible = False
        btn = getattr(self, "hud_btn", None)
        if btn:
            btn.configure(text="Show HUD")

    def _toggle_hud(self) -> None:
        if self.hud_visible:
            self._hide_hud()
        else:
            self.hud.show()
            self.hud_visible = True
            self.hud_btn.configure(text="Hide HUD")

    def _toggle_captions(self) -> None:
        if self.captions_visible:
            self._hide_captions()
        else:
            self._show_captions()

    def _show_captions(self) -> None:
        cap = getattr(self, "captions", None)
        if cap:
            cap.show()
        self.captions_visible = True
        btn = getattr(self, "cap_header_btn", None)
        if btn:
            btn.configure(text="Hide Text")
        hud = getattr(self, "hud", None)
        if hud and hasattr(hud, "cap_btn"):
            hud.cap_btn.configure(text="Text", fg=TEXT)

    def _hide_captions(self) -> None:
        cap = getattr(self, "captions", None)
        if cap:
            cap.hide()
        self.captions_visible = False
        btn = getattr(self, "cap_header_btn", None)
        if btn:
            btn.configure(text="Show Text")
        hud = getattr(self, "hud", None)
        if hud and hasattr(hud, "cap_btn"):
            hud.cap_btn.configure(text="Text", fg=MUTED)

    def _update_caption(self, role: str, text: str, final: bool = False) -> None:
        cap = getattr(self, "captions", None)
        if cap:
            cap.set_text(role, text, final)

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

    def _check_provider_key(self) -> bool:
        provider = self.provider_var.get().strip() or "fake:demo"
        vendor = provider.split(":", 1)[0].lower()
        if vendor not in PROVIDER_KEY_ENV:
            return True
        env_name = PROVIDER_KEY_ENV[vendor]
        if self.api_key_var.get().strip() or os.environ.get(env_name, "").strip():
            return True
        self._emit(f"Missing API key for {provider} (enter your {vendor.title()} key or set {env_name}).", "err")
        messagebox.showwarning(
            "API Key Needed",
            f"Enter your API key for {provider} (or set {env_name}) before running a task.",
            parent=self.root,
        )
        return False

    def _check_stt_key_warning(self) -> bool:
        stt_spec = self.stt_var.get().strip() or STT_PRESETS[0]
        stt_vendor = stt_spec.split(":", 1)[0].lower()
        cloud_env = {
            "gemini": "GEMINI_API_KEY",
            "openai": "OPENAI_API_KEY",
            "groq": "GROQ_API_KEY",
            "deepseek": "DEEPSEEK_API_KEY",
        }
        if stt_vendor not in cloud_env:
            return True
        provider_vendor = (self.provider_var.get().strip() or "").split(":", 1)[0].lower()
        api_key = self.api_key_var.get().strip()
        env_name = cloud_env[stt_vendor]
        if api_key and stt_vendor == provider_vendor:
            return True
        if os.environ.get(env_name, "").strip():
            return True
        if api_key:
            msg = (
                f"Voice STT is set to {stt_spec}, but your Model/Provider is '{provider_vendor}'. "
                f"Switch Voice STT to '{provider_vendor}:...' (or a local model like parakeet:v3), "
                f"or set {env_name} in your environment."
            )
            self._emit(msg, "warn")
            messagebox.showwarning("STT API Key Mismatch", msg, parent=self.root)
            return False
        msg = f"Enter your API key (or set {env_name}) to use {stt_spec} for voice recognition."
        self._emit(msg, "err")
        messagebox.showwarning("STT API Key Needed", msg, parent=self.root)
        return False

    def _start_brain(self, *, require_key: bool = False) -> bool:
        self._save_settings(save_key=True)
        host, port = self._parse_url()
        if host not in {"127.0.0.1", "localhost", "::1"}:
            messagebox.showerror("Refused", "For safety, the GUI only starts the brain on loopback (127.0.0.1).")
            return False
        if is_port_open(host, port):
            if not (self.brain_proc and self.brain_proc.poll() is None):
                self._emit(f"A server is already listening on {host}:{port}; will connect to it.", "warn")
                self._set_status("External brain detected", WARN)
            return True
        if require_key and not self._check_provider_key():
            return False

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
            return False

        self.brain_btn.configure(text="Stop Brain")
        self._set_status("Starting brain...", WARN)
        threading.Thread(target=self._watch_brain, args=(self.brain_proc, host, port), daemon=True).start()
        return True

    def _watch_brain(self, proc: subprocess.Popen[str], host: str, port: int) -> None:
        ready = False

        def check_ready() -> None:
            nonlocal ready
            for _ in range(120):
                if proc.poll() is not None:
                    return
                if is_port_open(host, port):
                    ready = True
                    self._post_ui(lambda: self._set_status(f"Brain ready ({host}:{port})", OK))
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
        if self.brain_proc is proc:
            self.brain_proc = None
            self.owner_token = None
        if not ready:
            self._emit(f"Brain exited before becoming ready (code {proc.returncode}).", "err")
        else:
            self._emit(f"Brain stopped (code {proc.returncode}).", "info")
        self._post_ui(self._on_brain_stopped)

    def _on_brain_stopped(self) -> None:
        self.brain_btn.configure(text="Start Brain")
        if self.listening:
            self._set_status("Listening...", OK)
        else:
            self._set_status("Brain stopped", MUTED)

    def _stop_brain(self) -> None:
        proc = self.brain_proc
        self.brain_proc = None
        self.owner_token = None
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
            self._emit("A task is already running. Click Stop or press Esc twice first.", "warn")
            return
        if self._starting_brain_for_task:
            self._emit("Still starting the brain for the previous request — please wait a moment.", "warn")
            return
        self._save_settings(save_key=True)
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
        if not self.fake_var.get() and not self._check_provider_key():
            return
        if mode == "drive" and not self.fake_var.get() and not self.drive_consent_given:
            ok = messagebox.askyesno(
                "Enable Drive Mode?",
                "Drive mode allows Anwin Fall to move your mouse, click, and type real keyboard input.\n\n"
                "You can press Esc twice at any time to stop everything immediately.\n\n"
                "Do you want to allow Drive mode for this session?",
                icon="warning",
            )
            if not ok:
                return
            self.drive_consent_given = True

        # Auto-start the local brain if it isn't running yet (skip for --fake check).
        host, port = self._parse_url()
        if not self.fake_var.get() and not is_port_open(host, port):
            if not (self.brain_proc and self.brain_proc.poll() is None):
                self._emit("Brain is not running — auto-starting it now...", "info")
                if not self._start_brain(require_key=True):
                    return
            self._starting_brain_for_task = True
            self.run_btn.configure(state="disabled")
            self._set_status("Starting brain for task...", WARN)
            threading.Thread(
                target=self._wait_brain_then_run,
                args=(host, port, text, is_audit),
                daemon=True,
            ).start()
            return

        self._dispatch_client(exe, text, mode, scope, app_name, is_audit)

    def _wait_brain_then_run(self, host: str, port: int, text: str, is_audit: bool) -> None:
        ready = False
        for _ in range(100):  # up to 25 s
            if self._hotkey_stop.is_set():
                break
            proc = self.brain_proc
            if proc is not None and proc.poll() is not None:
                break
            if is_port_open(host, port):
                ready = True
                break
            threading.Event().wait(0.25)

        def finish() -> None:
            self._starting_brain_for_task = False
            self.run_btn.configure(state="normal")
            if not ready:
                self._emit("Could not start the brain in time — your prompt was kept so you can retry.", "err")
                self._set_status("Brain failed", DANGER)
                return
            exe = find_client_exe(self.repo_root)
            if not exe:
                self._emit("freefall-windows.exe is missing.", "err")
                return
            self._dispatch_client(
                exe, text, self.mode_var.get(), self.scope_var.get(), self.app_var.get().strip(), is_audit
            )

        self._post_ui(finish)

    def _dispatch_client(
        self,
        exe: Path,
        text: str,
        mode: str,
        scope: str,
        app_name: str,
        is_audit: bool,
    ) -> None:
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

        # Clear the task text field only once preconditions pass and dispatch begins.
        if not is_audit:
            self.prompt_text.delete("1.0", "end")
            self._active_goal = text
            self._audit_attempt = 0
            self._user_stopped = False

        label = f"[audit {self._audit_attempt}] " if is_audit else ""
        self._emit(
            f"\n> Running {label}[{mode}] ({scope}{' : ' + app_name if scope == 'private' else ''}): {text}", "ok"
        )
        if mode == "dry-run":
            self._emit("  (Dry-run only plans actions — switch Mode to Drive to click and type.)", "warn")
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
                        if "brain error" in line or "focus read failed" in line:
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
        self._post_ui(lambda: self._on_task_finished(code, said_lines, error_lines, stopped_by_esc))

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
        self._save_settings(save_key=True)
        if not self._check_stt_key_warning():
            return
        self._refresh_mics()
        self._sync_rt_cfg()
        if not self._stt_worker_started:
            self._stt_worker_started = True
            threading.Thread(target=self._stt_worker, daemon=True).start()
        # Drain any stale queued utterances before starting fresh.
        while not self._stt_queue.empty():
            try:
                self._stt_queue.get_nowait()
            except queue.Empty:
                break

        self.listening = True
        self.listen_stop.clear()
        self._hotkey_state.force(True, time.monotonic())
        rt = self._get_rt_cfg()
        vmode = rt["voice_mode"]
        hotkey = rt["toggle_hotkey"]
        stt_spec = rt["stt"] or STT_PRESETS[0]
        if vmode == "gemini-live":
            self._start_gemini_live(hotkey)
            return
        if vmode == "toggle-listen":
            self._play_chime(wake=True)
            self.listen_btn.configure(text=f"Mic ON ({hotkey})")
            self._set_status("Listening...", OK)
            self._emit(
                f"Mic AWAKE (STT={stt_spec}). Listening continuously — press {hotkey} again to turn off.",
                "ok",
            )
            self.listen_thread = threading.Thread(target=self._listen_loop, daemon=True)
        elif vmode == "push-to-talk":
            self.listen_btn.configure(text="PTT: Ctrl+Space")
            self._set_status("Ready (Ctrl+Space)", OK)
            self._emit(
                f"Push-to-Talk ON (STT={stt_spec}). Hold Ctrl+Space while speaking, release to send!",
                "ok",
            )
            self.listen_thread = threading.Thread(target=self._ptt_loop, daemon=True)
        else:
            self.listen_btn.configure(text="Auto Listen: ON")
            self._set_status("Listening...", OK)
            self._emit(
                f"Auto Listen ON ({WIN_VAD_PARAMS['hangover_ms'] / 1000:.1f}s pause VAD, STT={stt_spec}). Just speak!",
                "ok",
            )
            self.listen_thread = threading.Thread(target=self._listen_loop, daemon=True)
        self.listen_thread.start()

    def _start_gemini_live(self, hotkey: str) -> None:
        from .windows_live import LiveClientConfig, WindowsLiveClient

        mode = self.mode_var.get()
        live_spec = self.live_provider_var.get().strip() or LIVE_PROVIDER_PRESETS[0]
        is_fake_live = live_spec.startswith("fake:")
        if mode == "drive" and not is_fake_live and not self.drive_consent_given:
            ok = messagebox.askyesno(
                "Enable Drive Mode for Gemini Live?",
                "Gemini Live will hear your mic, see your screen (<=1 fps), and execute real mouse/keyboard "
                "actions.\n\nPress Esc twice at any time to stop immediately.\n\nAllow Drive mode?",
                icon="warning",
                parent=self.root,
            )
            if not ok:
                self.listening = False
                self._hotkey_state.force(False, time.monotonic())
                return
            self.drive_consent_given = True

        if not is_fake_live and not self.api_key_var.get().strip() and not os.environ.get("GEMINI_API_KEY", "").strip():
            self.listening = False
            self._hotkey_state.force(False, time.monotonic())
            messagebox.showwarning(
                "Gemini API Key Needed",
                "Enter your Google AI Studio (Gemini) API key to use Gemini Live mode.",
                parent=self.root,
            )
            return

        host, port = self._parse_url()
        if not is_port_open(host, port):
            if not self._start_brain(require_key=not is_fake_live):
                self.listening = False
                self._hotkey_state.force(False, time.monotonic())
                return

        selected_mic = self.mic_device_var.get().strip() or SYSTEM_DEFAULT_MIC
        mic_idx = resolve_input_device(selected_mic, list_input_devices())
        brain_url = self.url_var.get().strip() or DEFAULT_BRAIN_URL
        speak = bool(self.live_speak_var.get())
        echo_guard = bool(self.live_echo_guard_var.get())
        auto_approve = bool(self.auto_approve_var.get())

        self._play_chime(wake=True)
        self.listen_btn.configure(text=f"Live ON ({hotkey})")
        self._set_status("Connecting Live...", WARN)
        guard_txt = "speaker echo guard ON" if echo_guard else "barge-in ON (headphones)"
        self._emit(
            f"Starting Gemini Live ({live_spec}, mode={mode}, speak={'ON' if speak else 'OFF'}) — "
            f"server-side VAD, {guard_txt}. Press {hotkey} or Esc twice to stop.",
            "ok",
        )

        def launch_after_brain() -> None:
            for _ in range(40):
                if not self.listening or self.listen_stop.is_set():
                    return
                if is_port_open(host, port):
                    break
                time.sleep(0.2)
            if not is_port_open(host, port):
                self._emit("Brain did not become ready in time for Gemini Live.", "err")
                self._post_ui(self._stop_listening)
                return
            cfg = LiveClientConfig(
                brain_url=brain_url,
                owner_token=self.owner_token,
                live_provider=live_spec,
                mode=mode,
                speak=speak,
                echo_guard=echo_guard,
                auto_approve=auto_approve,
                mic_device=mic_idx,
                send_audio=True,
                send_screen=True,
            )
            client = WindowsLiveClient(
                cfg,
                on_log=lambda msg, tag="": self._emit(msg, tag),
                on_state=lambda txt, col: self._post_ui(lambda t=txt, c=col: self._set_status(t, c)),
                on_meter=lambda db: self._post_ui(lambda level=db: self._set_mic_meter(level)),
                on_closed=lambda: self._post_ui(self._on_live_closed),
                on_caption=lambda role, text, final: self._post_ui(
                    lambda r=role, tx=text, f=final: self._update_caption(r, tx, f)
                ),
            )
            self.live_client = client
            client.start()

        threading.Thread(target=launch_after_brain, daemon=True).start()

    def _on_live_closed(self) -> None:
        self.live_client = None
        if self.listening and (self._get_rt_cfg().get("voice_mode") == "gemini-live"):
            self._stop_listening()

    def _stop_listening(self) -> None:
        was_listening = self.listening
        self.listening = False
        self.listen_stop.set()
        self._hotkey_state.force(False, time.monotonic())
        lc = getattr(self, "live_client", None)
        if lc is not None:
            self.live_client = None
            lc.stop()
        rt = self._get_rt_cfg()
        vmode = rt["voice_mode"]
        hotkey = rt["toggle_hotkey"]
        if was_listening and vmode in ("toggle-listen", "gemini-live"):
            self._play_chime(wake=False)
            self._emit(f"Mic OFF. Press {hotkey} to wake up again.", "info")
        else:
            self._emit("Voice OFF.", "info")
        self.listen_btn.configure(text="Voice: OFF")
        self._set_mic_meter(-120.0)
        if self.brain_proc and self.brain_proc.poll() is None:
            host, port = self._parse_url()
            self._set_status(f"Brain ready ({host}:{port})", OK)
        else:
            self._set_status("Brain stopped", MUTED)

    def _toggle_hotkey_down(self) -> bool:
        if sys.platform != "win32":
            return False
        user32 = ctypes.windll.user32
        spec = self._get_rt_cfg().get("toggle_hotkey") or DEFAULT_TOGGLE_HOTKEY
        return hotkey_is_down(spec, lambda vk: bool(user32.GetAsyncKeyState(vk) & 0x8000))

    def _hotkey_loop(self) -> None:
        """Global edge-triggered toggle shortcut watcher (press once to wake, again to turn off)."""
        while not self._hotkey_stop.is_set():
            vmode = self._get_rt_cfg().get("voice_mode") or "gemini-live"
            if vmode in ("toggle-listen", "gemini-live"):
                action = self._hotkey_state.poll(self._toggle_hotkey_down(), time.monotonic())
                if action == "wake":
                    self._post_ui(self._wake_from_hotkey)
                elif action == "sleep":
                    self._post_ui(self._sleep_from_hotkey)
            self._hotkey_stop.wait(0.03)

    def _wake_from_hotkey(self) -> None:
        if not self.listening:
            self._start_listening()

    def _sleep_from_hotkey(self) -> None:
        if self.listening:
            self._stop_listening()

    def _build_stt(self, spec: str, api_key: str):
        from .audio.stt import make_stt

        cache_key = (spec, api_key)
        if self._stt_instance is not None and self._stt_spec == cache_key:
            return self._stt_instance
        cfg = Config(stt=spec)
        stt = make_stt(spec, cfg, api_key=api_key or None)
        self._stt_instance = stt
        self._stt_spec = cache_key
        return stt

    def _enqueue_utterance(self, pcm: bytes, rate: int, idle_status: str) -> None:
        try:
            self._stt_queue.put_nowait((pcm, rate, idle_status))
        except queue.Full:
            self._emit("voice: busy transcribing previous speech — skipped one utterance.", "warn")

    def _stt_worker(self) -> None:
        """Dedicated background worker so STT HTTP calls never block the mic audio loop."""
        while not self._hotkey_stop.is_set():
            try:
                pcm, rate, idle_status = self._stt_queue.get(timeout=0.2)
            except queue.Empty:
                continue
            self._transcribe_and_handle(pcm, rate, idle_status)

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

        if self.listen_stop.is_set() or not pcm:
            if self.listening:
                self._post_ui(lambda: self._set_status(idle_status, OK))
            return
        if not heard_speech(pcm, rate):
            self._emit("voice: ignored (too quiet — check microphone level or selected device).", "info")
            if self.listening:
                self._post_ui(lambda: self._set_status(idle_status, OK))
            return
        rt = self._get_rt_cfg()
        spec = rt.get("stt") or STT_PRESETS[0]
        api_key = rt.get("api_key") or ""
        self._post_ui(lambda: self._set_status("Transcribing...", WARN))
        t0 = time.monotonic()
        try:
            stt = self._build_stt(spec, api_key)
            raw = asyncio.run(stt.transcribe(pcm, rate)).strip()
        except Exception as exc:
            self._emit(f"Voice STT error ({spec}): {exc}", "err")
            if self.listening:
                self._post_ui(lambda: self._set_status(idle_status, OK))
            return
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        # If the user toggled the mic off while transcribing, discard this utterance.
        if self.listen_stop.is_set():
            return
        kind, value = classify_voice_transcript(raw)
        if kind == "ignore":
            self._emit(f"voice: ignored ({value}, {elapsed_ms} ms)", "info")
            if self.listening:
                self._post_ui(lambda: self._set_status(idle_status, OK))
            return
        if kind == "stop":
            self._emit(f"voice (stop, {elapsed_ms} ms): {value}", "warn")
            self._post_ui(self._stop_task)
            self._post_ui(lambda: self._set_status(idle_status, OK))
            return
        self._emit(f"voice ({elapsed_ms} ms): {value}", "say")
        self._post_ui(lambda t=value: self._submit_voice_text(t))

    def _open_mic_stream_args(self) -> tuple[int | None, str]:
        selected = self._get_rt_cfg().get("mic_device") or SYSTEM_DEFAULT_MIC
        devices = list_input_devices()
        idx = resolve_input_device(selected, devices)
        if selected != SYSTEM_DEFAULT_MIC and idx is None:
            self._emit(f"Microphone '{selected}' not found — falling back to system default.", "warn")
            return None, SYSTEM_DEFAULT_MIC
        if idx is not None:
            for dev_idx, name in devices:
                if dev_idx == idx:
                    return idx, name
        return idx, SYSTEM_DEFAULT_MIC

    def _maybe_update_meter(self, chunk: bytes) -> None:
        now = time.monotonic()
        if now - self._last_meter_push < 0.08:
            return
        self._last_meter_push = now
        db = rms_dbfs(chunk)
        self._post_ui(lambda level_db=db: self._set_mic_meter(level_db))

    def _ptt_loop(self) -> None:
        """Push-to-Talk: hold Ctrl+Space to record continuously; release to transcribe and execute."""
        import sounddevice as sd

        rate = 16000
        blocksize = rate * 30 // 1000
        recording = False
        buf = bytearray()
        dev_idx, dev_name = self._open_mic_stream_args()
        self._emit(f"Microphone opened: {dev_name} (16 kHz mono)", "info")

        def cb(indata, _frames, _time, _status):
            raw = bytes(indata)
            self._maybe_update_meter(raw)
            if recording:
                buf.extend(raw)

        try:
            with sd.RawInputStream(
                samplerate=rate,
                channels=1,
                dtype="int16",
                blocksize=blocksize,
                device=dev_idx,
                callback=cb,
            ):
                while not self.listen_stop.is_set():
                    down = self._ptt_keys_down()
                    if down and not recording:
                        buf.clear()
                        recording = True
                        self._post_ui(lambda: self._set_status("Recording...", ACCENT))
                    elif not down and recording:
                        recording = False
                        pcm = bytes(buf)
                        buf.clear()
                        self._enqueue_utterance(pcm, rate, "Ready (Ctrl+Space)")
                    self.listen_stop.wait(0.03)
        except Exception as exc:
            self._emit(f"Microphone error ({dev_name}): {exc}", "err")
            self._post_ui(self._stop_listening)

    def _listen_loop(self) -> None:
        import sounddevice as sd

        rate = 16000
        blocksize = rate * 30 // 1000  # 30 ms chunks, matching sources.CHUNK_MS
        vad = EnergyVAD(rate=rate, **WIN_VAD_PARAMS)
        audio_q: queue.Queue[bytes] = queue.Queue()
        was_busy = False
        dev_idx, dev_name = self._open_mic_stream_args()
        self._emit(f"Microphone opened: {dev_name} (16 kHz mono)", "info")

        def cb(indata, _frames, _time, _status):
            if not self.listen_stop.is_set():
                audio_q.put(bytes(indata))

        try:
            with sd.RawInputStream(
                samplerate=rate,
                channels=1,
                dtype="int16",
                blocksize=blocksize,
                device=dev_idx,
                callback=cb,
            ):
                while not self.listen_stop.is_set():
                    try:
                        chunk = audio_q.get(timeout=0.1)
                    except queue.Empty:
                        continue
                    self._maybe_update_meter(chunk)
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
                        vad = EnergyVAD(rate=rate, **WIN_VAD_PARAMS)
                        continue
                    for ev in vad.feed(chunk, emit_speech=False):
                        if self.listen_stop.is_set():
                            break
                        if ev.kind == "start":
                            self._post_ui(lambda: self._set_status("Hearing speech...", ACCENT))
                        elif ev.kind == "end" and ev.pcm:
                            self._enqueue_utterance(ev.pcm, rate, "Listening...")
        except Exception as exc:
            self._emit(f"Microphone error ({dev_name}): {exc}", "err")
            self._post_ui(self._stop_listening)

    def _submit_voice_text(self, text: str) -> None:
        if self.client_proc and self.client_proc.poll() is None:
            self._emit(f"A task is already running — say 'stop' first, then repeat: {text}", "warn")
            if self.listening:
                self._set_status("Listening...", OK)
            return
        if self._starting_brain_for_task:
            self._emit(f"Still starting the brain — please repeat in a moment: {text}", "warn")
            return
        self.prompt_text.delete("1.0", "end")
        self.prompt_text.insert("1.0", text)
        self._run_task()

    def _on_auto_update_toggle(self) -> None:
        enabled = self.auto_update_var.get()
        if enabled:
            self._emit("Automatic GitHub updates enabled.", "info")
            if self._update_timer_id is None:
                self._update_timer_id = self.root.after(1500, self._periodic_update_check)
        else:
            self._emit("Automatic GitHub updates paused (you can still check manually).", "info")
            if self._update_timer_id is not None:
                try:
                    self.root.after_cancel(self._update_timer_id)
                except Exception:
                    pass  # Timer may already have fired or been cancelled.
                self._update_timer_id = None

    def _periodic_update_check(self) -> None:
        self._update_timer_id = None
        if self._update_stop.is_set():
            return
        if self.auto_update_var.get():
            self._start_update_check(manual=False)
            self._update_timer_id = self.root.after(UPDATE_CHECK_INTERVAL_S * 1000, self._periodic_update_check)

    def _manual_update_check(self) -> None:
        self._start_update_check(manual=True)

    def _set_update_status(self, text: str, color: str = MUTED) -> None:
        lbl = getattr(self, "update_status_label", None)
        if lbl is not None:
            lbl.configure(text=text, foreground=color)

    def _start_update_check(self, *, manual: bool) -> None:
        if self._update_checking or self._update_stop.is_set():
            if manual:
                self._emit("update: Already checking for updates...", "info")
            return
        self._update_checking = True
        btn = getattr(self, "check_update_btn", None)
        if btn is not None:
            btn.configure(state="disabled")
        self._set_update_status("Checking GitHub...", CYAN)
        current_exe = find_client_exe(self.repo_root)
        etag = None if manual else self._update_etag

        def worker() -> None:
            try:
                info, new_etag, status = check_and_stage_update(
                    self.repo_root,
                    self._update_state_dir,
                    current_exe,
                    etag=etag,
                    progress_cb=lambda msg: self._emit(f"update: {msg}", "info"),
                )
                self._update_etag = new_etag
                if status == "update_ready" and info is not None:
                    self._post_ui(lambda i=info, m=manual: self._on_update_ready(i, manual=m))
                else:
                    local_sha = local_commit_sha(self.repo_root, self._update_state_dir)
                    short = f" ({local_sha[:7]})" if local_sha else ""
                    self._post_ui(lambda s=short: self._set_update_status(f"Up to date{s}", OK))
                    if manual:
                        self._emit(f"update: Anwin Fall is up to date{short}.", "ok")
            except UpdaterError as exc:
                self._post_ui(lambda e=str(exc): self._set_update_status(f"Check failed: {e}"[:64], WARN))
                if manual:
                    self._emit(f"update: {exc}", "warn")
            except Exception as exc:
                self._post_ui(lambda e=str(exc): self._set_update_status("Update check error", WARN))
                if manual:
                    self._emit(f"update: Unexpected error: {exc}", "warn")
            finally:

                def done() -> None:
                    self._update_checking = False
                    check_btn = getattr(self, "check_update_btn", None)
                    if check_btn is not None:
                        check_btn.configure(state="normal")

                self._post_ui(done)

        threading.Thread(target=worker, daemon=True).start()

    def _on_update_ready(self, info: UpdateInfo, *, manual: bool) -> None:
        self._staged_update = info
        self._set_update_status(f"Update ready: {info.short_sha}", CYAN)
        self._show_update_banner(info)
        self._emit(f"update: Downloaded and verified {info.summary_line}", "ok")
        if manual or self._prompted_update_sha != info.sha:
            self._prompted_update_sha = info.sha
            what_lines = []
            if info.has_git_update or info.source_zip is not None:
                what_lines.append("• Updated Anwin Fall app files")
            if info.has_binary_update and info.binary_path is not None:
                what_lines.append("• Verified freefall-windows.exe (SHA-256 matched)")
            details = "\n".join(what_lines) or "• New update"
            install_now = messagebox.askyesno(
                "Anwin Fall Update Ready",
                f"A new update was downloaded automatically from GitHub:\n\n"
                f"Commit: {info.short_sha}\n"
                f"{info.message}\n\n"
                f"{details}\n\n"
                "Your saved settings, DPAPI API key, and memories will be kept.\n"
                "Install now and restart Anwin Fall?",
                parent=self.root,
            )
            if install_now:
                self._install_staged_update()

    def _show_update_banner(self, info: UpdateInfo) -> None:
        banner = getattr(self, "update_banner", None)
        lbl = getattr(self, "update_banner_label", None)
        if banner is None or lbl is None:
            return
        lbl.configure(text=f"Update ready: {info.summary_line}"[:110])
        if not banner.winfo_ismapped():
            banner.pack(fill="x", before=self._content_host)

    def _dismiss_update_banner(self) -> None:
        banner = getattr(self, "update_banner", None)
        if banner is not None:
            banner.pack_forget()

    def _install_staged_update(self) -> None:
        info = self._staged_update
        if info is None:
            return
        if self._pending_save_id is not None:
            try:
                self.root.after_cancel(self._pending_save_id)
            except Exception:
                pass  # Timer may already have fired.
            self._pending_save_id = None
        self._save_settings(save_key=True)
        self._update_stop.set()
        self._hotkey_stop.set()
        self._stop_listening()
        self._stop_task()
        self._stop_brain()
        try:
            should_exit, msg = apply_update_and_relaunch(
                info,
                self.repo_root,
                self._update_state_dir,
                relaunch_admin=self.is_admin,
            )
        except UpdaterError as exc:
            self._update_stop.clear()
            messagebox.showerror("Update Failed", str(exc), parent=self.root)
            self._emit(f"update: Install failed — {exc}", "err")
            return
        except Exception as exc:
            self._update_stop.clear()
            messagebox.showerror("Update Failed", f"Could not install update: {exc}", parent=self.root)
            self._emit(f"update: Install error — {exc}", "err")
            return
        self._emit(f"update: {msg}", "ok")
        if should_exit:
            self._on_close()

    def _start_reactor_pulse(self) -> None:
        if self._reactor_canvas is None or ACTIVE_THEME != "iron-man":
            return

        def _tick() -> None:
            if self._reactor_canvas is None:
                return
            self._pulse_step = (self._pulse_step + 1) % 2
            _draw_arc_reactor(self._reactor_canvas, pulse=0.9 if self._pulse_step else 0.55)
            self._pulse_timer_id = self.root.after(750, _tick)

        self._pulse_timer_id = self.root.after(750, _tick)

    def _apply_theme_restart(self) -> None:
        self._save_settings(save_key=True)
        try:
            env = dict(os.environ)
            src_dir = str(self.repo_root / "src")
            if src_dir not in env.get("PYTHONPATH", ""):
                env["PYTHONPATH"] = src_dir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
            subprocess.Popen(
                [sys.executable, "-m", "freefall.windows_gui"],
                cwd=str(self.repo_root),
                env=env,
                close_fds=True,
            )
            self._on_close()
        except Exception as exc:
            self._emit(f"Theme saved — please restart Anwin Fall manually ({exc}).", "warn")

    def _on_close(self) -> None:
        if self._pulse_timer_id is not None:
            try:
                self.root.after_cancel(self._pulse_timer_id)
            except Exception:
                pass
            self._pulse_timer_id = None
        self._update_stop.set()
        if self._update_timer_id is not None:
            try:
                self.root.after_cancel(self._update_timer_id)
            except Exception:
                pass  # Update timer may already have fired during shutdown.
            self._update_timer_id = None
        if self._pending_save_id is not None:
            try:
                self.root.after_cancel(self._pending_save_id)
            except Exception:
                pass  # Pending timer may already have fired during shutdown.
            self._pending_save_id = None
        self._save_settings(save_key=True)
        self._hotkey_stop.set()
        self._stop_listening()
        self._stop_task()
        self._stop_brain()
        hud = getattr(self, "hud", None)
        if hud:
            hud.destroy()
        cap = getattr(self, "captions", None)
        if cap:
            cap.destroy()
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

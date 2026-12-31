"""Persistent settings and Windows DPAPI-encrypted API key storage for windows_gui.

Non-secret UI preferences are stored as JSON in:
  - Windows: %LOCALAPPDATA%\\Freefall\\gui_settings.json
  - Other OSes: ~/.config/freefall/windows_gui.json

API keys are NEVER written in plaintext. On Windows they are encrypted with the
current user's Windows DPAPI key (CryptProtectData / CryptUnprotectData via
crypt32.dll) and stored in %LOCALAPPDATA%\\Freefall\\api_key.dpapi.
"""

from __future__ import annotations

import ctypes
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from .windows_hotkey import DEFAULT_TOGGLE_HOTKEY, TOGGLE_HOTKEYS

SETTINGS_VERSION = 1
_DPAPI_ENTROPY = b"freefall-windows-gui-api-key-v1"
_CRYPTPROTECT_UI_FORBIDDEN = 0x01

VALID_MODES = {"dry-run", "guide", "background", "drive"}
VALID_SCOPES = {"fullscreen", "private"}
VALID_VOICE_MODES = {"gemini-live", "toggle-listen", "push-to-talk", "auto-listen"}
VALID_THINKING = {"default", "low", "medium", "high"}
VALID_THEMES = {"iron-man", "studio"}
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

DEFAULT_SETTINGS: dict[str, Any] = {
    "version": SETTINGS_VERSION,
    "theme": "iron-man",
    "url": "ws://127.0.0.1:8765/v1/session",
    "provider": "gemini:gemini-3.8-flash",
    "thinking": "low",
    "stt": "gemini:gemini-3.5-flash-lite",
    "live_provider": "gemini-live:gemini-live-1",
    "live_speak": True,
    "live_echo_guard": True,
    "voice_mode": "gemini-live",
    "toggle_hotkey": DEFAULT_TOGGLE_HOTKEY,
    "mode": "dry-run",
    "scope": "fullscreen",
    "app": "notepad",
    "seconds": "300",
    "max_turns": "30",
    "hide_pw": True,
    "auto_approve": False,
    "allow_system_tools": False,
    "audit_resume": False,
    "max_audit_passes": "2",
    "overlay": False,
    "mic_device": "",
    "remember_api_key": True,
    "auto_update": True,
}


def default_settings_dir(env: dict[str, str] | None = None, platform: str | None = None) -> Path:
    """Return the per-user Freefall GUI state directory."""
    plat = platform if platform is not None else sys.platform
    source_env = env if env is not None else os.environ
    if plat == "win32":
        local_app_data = source_env.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            return Path(local_app_data) / "Freefall"
        app_data = source_env.get("APPDATA", "").strip()
        if app_data:
            return Path(app_data) / "Freefall"
    xdg = source_env.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return Path(xdg) / "freefall"
    return Path.home() / ".config" / "freefall"


def _int_str(value: Any, default: str, lo: int, hi: int) -> str:
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    if n < lo or n > hi:
        return default
    return str(n)


def _is_loopback_ws_url(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    raw = value.strip()
    if not raw:
        return False
    try:
        parsed = urlparse(raw)
    except ValueError:
        return False
    if parsed.scheme not in {"ws", "wss"}:
        return False
    host = (parsed.hostname or "").lower()
    return host in LOOPBACK_HOSTS


def sanitize_settings(raw: Any) -> dict[str, Any]:
    """Validate and normalize loaded GUI settings, falling back safely on bad values."""
    out = dict(DEFAULT_SETTINGS)
    if not isinstance(raw, dict):
        return out

    if _is_loopback_ws_url(raw.get("url")):
        out["url"] = raw["url"].strip()

    for key in ("provider", "stt", "live_provider", "app", "mic_device"):
        val = raw.get(key)
        if isinstance(val, str):
            out[key] = val.strip()[:256]

    if not out["provider"]:
        out["provider"] = DEFAULT_SETTINGS["provider"]
    if not out["stt"]:
        out["stt"] = DEFAULT_SETTINGS["stt"]
    if not out["live_provider"]:
        out["live_provider"] = DEFAULT_SETTINGS["live_provider"]
    if isinstance(raw.get("live_speak"), bool):
        out["live_speak"] = raw["live_speak"]
    if isinstance(raw.get("live_echo_guard"), bool):
        out["live_echo_guard"] = raw["live_echo_guard"]

    thinking = str(raw.get("thinking", "")).strip().lower()
    if thinking in VALID_THINKING:
        out["thinking"] = thinking

    voice_mode = str(raw.get("voice_mode", "")).strip().lower()
    if voice_mode in VALID_VOICE_MODES:
        out["voice_mode"] = voice_mode

    hotkey = str(raw.get("toggle_hotkey", "")).strip()
    if hotkey in TOGGLE_HOTKEYS:
        out["toggle_hotkey"] = hotkey

    mode = str(raw.get("mode", "")).strip().lower()
    if mode in VALID_MODES:
        out["mode"] = mode

    scope = str(raw.get("scope", "")).strip().lower()
    if scope in VALID_SCOPES:
        out["scope"] = scope

    theme = str(raw.get("theme", "")).strip().lower()
    if theme in VALID_THEMES:
        out["theme"] = theme

    out["seconds"] = _int_str(raw.get("seconds"), DEFAULT_SETTINGS["seconds"], 1, 3600)
    out["max_turns"] = _int_str(raw.get("max_turns"), DEFAULT_SETTINGS["max_turns"], 1, 200)
    out["max_audit_passes"] = _int_str(raw.get("max_audit_passes"), DEFAULT_SETTINGS["max_audit_passes"], 0, 10)

    for bkey in (
        "hide_pw",
        "auto_approve",
        "allow_system_tools",
        "audit_resume",
        "overlay",
        "remember_api_key",
        "auto_update",
    ):
        if isinstance(raw.get(bkey), bool):
            out[bkey] = raw[bkey]

    return out


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_uint32),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


def _make_blob(data: bytes) -> tuple[_DataBlob, Any]:
    buf = ctypes.create_string_buffer(data, len(data))
    blob = _DataBlob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
    return blob, buf


def dpapi_supported() -> bool:
    """True on Windows where CryptProtectData / CryptUnprotectData are available."""
    return sys.platform == "win32"


def dpapi_protect(plaintext: bytes) -> bytes:
    """Encrypt bytes with the current Windows user's DPAPI key."""
    if sys.platform != "win32":
        raise OSError("Windows DPAPI is only available on Windows")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_blob, _in_buf = _make_blob(plaintext)
    entropy_blob, _ent_buf = _make_blob(_DPAPI_ENTROPY)
    out_blob = _DataBlob()
    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "Anwin Fall API Key",
        ctypes.byref(entropy_blob),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise ctypes.WinError()
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def dpapi_unprotect(ciphertext: bytes) -> bytes:
    """Decrypt bytes previously encrypted by dpapi_protect for this Windows user."""
    if sys.platform != "win32":
        raise OSError("Windows DPAPI is only available on Windows")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_blob, _in_buf = _make_blob(ciphertext)
    entropy_blob, _ent_buf = _make_blob(_DPAPI_ENTROPY)
    out_blob = _DataBlob()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        ctypes.byref(entropy_blob),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise ctypes.WinError()
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass  # Best-effort cleanup after a failed write.
        raise
    if sys.platform != "win32":
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass  # Filesystems without POSIX chmod still rely on per-user config dir.
    os.replace(tmp, path)


def _atomic_write_dpapi_blob(path: Path, ciphertext: bytes) -> None:
    """Atomically persist DPAPI-encrypted bytes (never called with plaintext)."""
    if not ciphertext:
        raise ValueError("refusing to write empty encrypted key blob")
    _atomic_write_bytes(path, ciphertext)


class GuiSettingsStore:
    """Loads and saves non-secret GUI settings JSON plus DPAPI-encrypted API key."""

    def __init__(
        self,
        directory: Path | None = None,
        *,
        protect: Callable[[bytes], bytes] | None = None,
        unprotect: Callable[[bytes], bytes] | None = None,
        secure_storage_available: bool | None = None,
    ) -> None:
        self.directory = directory if directory is not None else default_settings_dir()
        self.settings_path = self.directory / "gui_settings.json"
        self.key_path = self.directory / "api_key.dpapi"
        self._protect = protect if protect is not None else dpapi_protect
        self._unprotect = unprotect if unprotect is not None else dpapi_unprotect
        self._secure_available = secure_storage_available if secure_storage_available is not None else dpapi_supported()

    @property
    def secure_storage_available(self) -> bool:
        return self._secure_available

    def load_settings(self) -> dict[str, Any]:
        """Read and validate non-secret settings; returns defaults if missing or corrupt."""
        if not self.settings_path.is_file():
            return dict(DEFAULT_SETTINGS)
        try:
            raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return dict(DEFAULT_SETTINGS)
        return sanitize_settings(raw)

    def save_settings(self, settings: dict[str, Any]) -> None:
        """Persist validated non-secret settings JSON (never stores api_key)."""
        clean = sanitize_settings(settings)
        clean.pop("api_key", None)
        clean["version"] = SETTINGS_VERSION
        payload = (json.dumps(clean, indent=2, sort_keys=True) + "\n").encode("utf-8")
        _atomic_write_bytes(self.settings_path, payload)

    def has_saved_api_key(self) -> bool:
        return self.key_path.is_file()

    def load_api_key(self) -> str:
        """Return decrypted API key, or empty string if absent/unreadable."""
        if not self._secure_available or not self.key_path.is_file():
            return ""
        try:
            blob = self.key_path.read_bytes()
            if not blob:
                return ""
            return self._unprotect(blob).decode("utf-8").strip()
        except Exception:
            return ""

    def save_api_key(self, api_key: str) -> bool:
        """Encrypt and save the API key via DPAPI. Returns True if written."""
        key = api_key.strip()
        if not key:
            self.delete_api_key()
            return False
        if not self._secure_available:
            return False
        raw = key.encode("utf-8")
        ciphertext = self._protect(raw)
        if ciphertext == raw:
            raise ValueError("refusing to store unencrypted API key")
        _atomic_write_dpapi_blob(self.key_path, ciphertext)
        return True

    def delete_api_key(self) -> bool:
        """Delete the stored encrypted API key if present."""
        try:
            if self.key_path.is_file():
                self.key_path.unlink()
                return True
        except OSError:
            pass  # Missing or locked file is treated as already removed.
        return False

"""Tests for Windows 11 toggle-mic hotkey state machine and security hardening."""

from __future__ import annotations

import py_compile
import types
from pathlib import Path

from freefall import cli
from freefall.server import MIN_OWNER_TOKEN_LEN, is_valid_owner_token
from freefall.windows_hotkey import (
    VK_CONTROL,
    VK_MENU,
    VK_SHIFT,
    VK_SPACE,
    ToggleHotkeyState,
    hotkey_is_down,
    safe_brain_env,
    safe_client_env,
)


def test_toggle_hotkey_wake_sleep_debounce_and_repeat():
    state = ToggleHotkeyState(debounce_s=0.25)
    assert not state.active

    # Press down -> wake
    assert state.poll(True, 1.00) == "wake"
    assert state.active is True

    # Key held across polls -> no flicker
    assert state.poll(True, 1.05) is None
    assert state.poll(True, 1.50) is None
    assert state.active is True

    # Release -> no change
    assert state.poll(False, 1.60) is None
    assert state.active is True

    # Press again -> sleep
    assert state.poll(True, 1.90) == "sleep"
    assert state.active is False

    # Immediate re-press inside debounce window -> ignored
    assert state.poll(False, 1.95) is None
    assert state.poll(True, 2.00) is None
    assert state.active is False

    # After debounce window -> wakes again
    assert state.poll(False, 2.20) is None
    assert state.poll(True, 2.30) == "wake"
    assert state.active is True

    # Button sync via force()
    state.force(False, 3.0)
    assert state.active is False
    assert state.poll(True, 3.1) is None


def test_hotkey_is_down_checks_exact_modifiers():
    def keys(*pressed):
        return lambda vk: vk in pressed

    assert hotkey_is_down("Ctrl+Space", keys(VK_CONTROL, VK_SPACE))
    assert not hotkey_is_down("Ctrl+Space", keys(VK_CONTROL, VK_SHIFT, VK_SPACE))
    assert not hotkey_is_down("Ctrl+Space", keys(VK_CONTROL, VK_MENU, VK_SPACE))
    assert hotkey_is_down("Ctrl+Shift+Space", keys(VK_CONTROL, VK_SHIFT, VK_SPACE))
    assert not hotkey_is_down("Ctrl+Shift+Space", keys(VK_CONTROL, VK_SPACE))
    assert hotkey_is_down("Ctrl+Alt+Space", keys(VK_CONTROL, VK_MENU, VK_SPACE))
    assert hotkey_is_down("Alt+Space", keys(VK_MENU, VK_SPACE))
    assert not hotkey_is_down("Alt+Space", keys(VK_CONTROL, VK_MENU, VK_SPACE))


def test_safe_client_env_strips_api_keys_and_unrelated_secrets():
    base = {
        "PATH": "/usr/bin",
        "USERPROFILE": "C:\\TestHome",
        "GEMINI_API_KEY": "secret-gemini",
        "OPENAI_API_KEY": "secret-openai",
        "CUSTOM_TOKEN": "secret-token",
        "DB_PASSWORD": "secret-password",
        "FREEFALL_OWNER_TOKEN": "stale-token",
        "FREEFALL_OWNER_BRAIN": "ws://old",
    }
    env = safe_client_env(base, owner_token="t" * 64, brain_url="ws://127.0.0.1:8765/v1/session")
    assert env["PATH"] == "/usr/bin"
    assert env["USERPROFILE"] == "C:\\TestHome"
    assert "GEMINI_API_KEY" not in env
    assert "OPENAI_API_KEY" not in env
    assert "CUSTOM_TOKEN" not in env
    assert "DB_PASSWORD" not in env
    assert env["FREEFALL_OWNER_TOKEN"] == "t" * 64
    assert env["FREEFALL_OWNER_BRAIN"] == "ws://127.0.0.1:8765/v1/session"


def test_safe_brain_env_does_not_mutate_base_env():
    base = {"PATH": "/usr/bin"}
    env = safe_brain_env(
        base,
        vendor="gemini",
        api_key="my-test-key",
        vendor_key_env={"gemini": "GEMINI_API_KEY"},
        owner_token="x" * 64,
        max_turns="30",
        seconds="300",
        thinking="low",
    )
    assert "GEMINI_API_KEY" not in base
    assert env["GEMINI_API_KEY"] == "my-test-key"
    assert env["FREEFALL_OWNER_TOKEN"] == "x" * 64
    assert env["FREEFALL_EXIT_WITH_APP"] == "1"
    assert env["FREEFALL_MAX_TURNS"] == "30"
    assert env["FREEFALL_MAX_SECONDS"] == "300"
    assert env["FREEFALL_GEMINI_THINKING"] == "low"


def test_owner_token_length_and_cli_serve_rejects_short_token(monkeypatch):
    assert not is_valid_owner_token(None)
    assert not is_valid_owner_token("")
    assert not is_valid_owner_token("a" * (MIN_OWNER_TOKEN_LEN - 1))
    assert is_valid_owner_token("a" * MIN_OWNER_TOKEN_LEN)

    monkeypatch.setenv("FREEFALL_OWNER_TOKEN", "short")
    args = types.SimpleNamespace(
        config=None,
        provider="fake:demo",
        decider="local",
        max_turns=None,
        fps=None,
        display=None,
        stt=None,
        stt_language=None,
        runs_dir=None,
        pointer=None,
        app_provider=None,
        exclude_app=None,
        key_env=None,
        only_named_hosted=False,
        host="0.0.0.0",
        port=8765,
    )
    assert cli.cmd_serve(args) == 2


def test_windows_gui_compiles_cleanly():
    gui_path = Path(__file__).resolve().parents[1] / "src" / "freefall" / "windows_gui.py"
    py_compile.compile(str(gui_path), doraise=True)


def test_settings_store_roundtrip_and_never_writes_plaintext_key(tmp_path):
    from freefall.windows_settings import GuiSettingsStore, default_settings_dir, sanitize_settings

    # Windows path resolution uses LOCALAPPDATA.
    win_dir = default_settings_dir(env={"LOCALAPPDATA": r"C:\TestHome\AppData\Local"}, platform="win32")
    assert str(win_dir).endswith("Freefall")

    # Mock DPAPI wrapper to test encrypted storage behavior on any OS.
    store = GuiSettingsStore(
        tmp_path,
        protect=lambda b: b"ENC:" + b[::-1],
        unprotect=lambda b: b[4:][::-1] if b.startswith(b"ENC:") else (_ for _ in ()).throw(ValueError("bad")),
        secure_storage_available=True,
    )
    store.save_settings(
        {
            "provider": "gemini:gemini-3.8-flash",
            "mode": "drive",
            "scope": "fullscreen",
            "stt": "gemini:gemini-3.5-flash-lite",
            "mic_device": "USB Headset Mic",
            "api_key": "SUPER-SECRET-MUST-NOT-BE-IN-JSON",
            "seconds": "180",
            "max_turns": "40",
            "remember_api_key": True,
        }
    )
    raw_json = store.settings_path.read_text(encoding="utf-8")
    assert "SUPER-SECRET-MUST-NOT-BE-IN-JSON" not in raw_json

    loaded = store.load_settings()
    assert loaded["mode"] == "drive"
    assert loaded["mic_device"] == "USB Headset Mic"
    assert loaded["seconds"] == "180"
    assert loaded["max_turns"] == "40"

    assert store.save_api_key("my-gemini-key-123") is True
    assert b"my-gemini-key-123" not in store.key_path.read_bytes()
    assert store.load_api_key() == "my-gemini-key-123"

    # Bad values fall back safely (e.g. non-loopback brain URL, invalid mode/bounds).
    sanitized = sanitize_settings(
        {
            "url": "ws://evil.example.com:8765/v1/session",
            "mode": "godmode",
            "seconds": "-5",
            "max_turns": "99999",
            "toggle_hotkey": "Win+X",
        }
    )
    assert sanitized["url"] == "ws://127.0.0.1:8765/v1/session"
    assert sanitized["mode"] == "dry-run"
    assert sanitized["seconds"] == "300"
    assert sanitized["max_turns"] == "30"
    assert sanitized["toggle_hotkey"] == "Ctrl+Space"

    assert store.delete_api_key() is True
    assert store.load_api_key() == ""


def test_settings_store_refuses_plaintext_when_dpapi_unavailable(tmp_path):
    from freefall.windows_settings import GuiSettingsStore

    store = GuiSettingsStore(tmp_path, secure_storage_available=False)
    assert store.save_api_key("should-not-save") is False
    assert not store.key_path.exists()
    assert store.load_api_key() == ""


def test_voice_helpers_classify_and_resolve_mic():
    import pytest

    pytest.importorskip("tkinter")
    import freefall.windows_gui as gui

    devices = [(0, "Built-in Mic"), (3, "HyperX Cloud Headset")]
    assert gui.resolve_input_device("System default", devices) is None
    assert gui.resolve_input_device("HyperX Cloud Headset", devices) == 3
    assert gui.resolve_input_device("hyperx", devices) == 3
    assert gui.resolve_input_device("Missing Mic", devices) is None

    assert gui.dbfs_to_level(-120.0) == 0.0
    assert gui.dbfs_to_level(0.0) == 1.0
    assert 0.2 < gui.dbfs_to_level(-40.0) < 0.7

    assert gui.classify_voice_transcript("")[0] == "ignore"
    assert gui.classify_voice_transcript("[BLANK_AUDIO]")[0] == "ignore"
    assert gui.classify_voice_transcript("okay")[0] == "ignore"
    assert gui.classify_voice_transcript("hi")[0] == "ignore"
    assert gui.classify_voice_transcript("stop")[0] == "stop"
    assert gui.classify_voice_transcript("open notepad and write hello") == (
        "command",
        "open notepad and write hello",
    )

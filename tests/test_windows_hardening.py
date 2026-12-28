"""Tests for Windows 11 toggle-mic hotkey state machine and security hardening."""

from __future__ import annotations

import os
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
        "USERPROFILE": "C:\\Users\\alice",
        "GEMINI_API_KEY": "secret-gemini",
        "OPENAI_API_KEY": "secret-openai",
        "CUSTOM_TOKEN": "secret-token",
        "DB_PASSWORD": "secret-password",
        "FREEFALL_OWNER_TOKEN": "stale-token",
        "FREEFALL_OWNER_BRAIN": "ws://old",
    }
    env = safe_client_env(base, owner_token="t" * 64, brain_url="ws://127.0.0.1:8765/v1/session")
    assert env["PATH"] == "/usr/bin"
    assert env["USERPROFILE"] == "C:\\Users\\alice"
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

"""Pure helpers for Windows 11 toggle-mic hotkey detection and secret-safe subprocess envs."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

# Supported global toggle shortcuts: name -> (required_vks, forbidden_vks)
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12  # Alt
VK_SPACE = 0x20

TOGGLE_HOTKEYS: dict[str, tuple[tuple[int, ...], tuple[int, ...]]] = {
    "Ctrl+Space": ((VK_CONTROL, VK_SPACE), (VK_SHIFT, VK_MENU)),
    "Ctrl+Shift+Space": ((VK_CONTROL, VK_SHIFT, VK_SPACE), (VK_MENU,)),
    "Ctrl+Alt+Space": ((VK_CONTROL, VK_MENU, VK_SPACE), (VK_SHIFT,)),
    "Alt+Space": ((VK_MENU, VK_SPACE), (VK_CONTROL, VK_SHIFT)),
}

DEFAULT_TOGGLE_HOTKEY = "Ctrl+Space"

# Tkinter bind sequences for suppressing focus click / literal space insertion.
TOGGLE_TK_BINDS: dict[str, str] = {
    "Ctrl+Space": "<Control-space>",
    "Ctrl+Shift+Space": "<Control-Shift-space>",
    "Ctrl+Alt+Space": "<Control-Alt-space>",
    "Alt+Space": "<Alt-space>",
}

SECRET_ENV_SUFFIXES = ("_API_KEY", "_KEY", "_TOKEN", "_SECRET", "_PASSWORD")


def hotkey_is_down(spec: str, is_vk_down) -> bool:
    """True only when the exact required modifiers + Space are down (no extra modifiers)."""
    required, forbidden = TOGGLE_HOTKEYS.get(spec, TOGGLE_HOTKEYS[DEFAULT_TOGGLE_HOTKEY])
    return all(bool(is_vk_down(vk)) for vk in required) and not any(bool(is_vk_down(vk)) for vk in forbidden)


@dataclass
class ToggleHotkeyState:
    """Edge-triggered toggle state machine with key-repeat suppression & debounce."""

    active: bool = False
    debounce_s: float = 0.25
    _was_down: bool = False
    _last_toggle_t: float = -1e9

    def poll(self, is_down: bool, now: float) -> str | None:
        """Feed current key state at monotonic timestamp `now`.

        Returns:
            "wake"  when transitioning False -> True (turn mic ON & keep listening)
            "sleep" when transitioning True  -> False (turn mic OFF)
            None    otherwise (steady state, key held repeat, or within debounce)
        """
        rising = is_down and not self._was_down
        self._was_down = is_down
        if not rising:
            return None
        if now - self._last_toggle_t < self.debounce_s:
            return None
        self._last_toggle_t = now
        self.active = not self.active
        return "wake" if self.active else "sleep"

    def force(self, active: bool, now: float | None = None) -> None:
        """Synchronize state when toggled from GUI/HUD button instead of hotkey."""
        self.active = bool(active)
        if now is not None:
            self._last_toggle_t = now


def is_secret_env_name(name: str) -> bool:
    upper = name.upper()
    if upper in {"FREEFALL_OWNER_TOKEN", "FREEFALL_OWNER_BRAIN"}:
        return True
    return any(upper.endswith(suffix) for suffix in SECRET_ENV_SUFFIXES)


def safe_client_env(
    base_env: Mapping[str, str],
    owner_token: str | None = None,
    brain_url: str | None = None,
) -> dict[str, str]:
    """Return a copy of `base_env` stripped of API keys and unrelated secrets.

    Only FREEFALL_OWNER_TOKEN and FREEFALL_OWNER_BRAIN are passed to the client
    so it can perform the mutual HMAC handshake with its brain.
    """
    env = {k: v for k, v in base_env.items() if not is_secret_env_name(k)}
    if owner_token and brain_url:
        env["FREEFALL_OWNER_TOKEN"] = owner_token
        env["FREEFALL_OWNER_BRAIN"] = brain_url
    return env


def safe_brain_env(
    base_env: Mapping[str, str],
    *,
    vendor: str,
    api_key: str,
    vendor_key_env: Mapping[str, str],
    owner_token: str,
    max_turns: str,
    seconds: str,
    thinking: str,
) -> dict[str, str]:
    """Build the brain subprocess environment without mutating os.environ."""
    env = dict(base_env)
    env_name = vendor_key_env.get(vendor)
    if api_key and env_name:
        env[env_name] = api_key
    env["FREEFALL_OWNER_TOKEN"] = owner_token
    env["FREEFALL_EXIT_WITH_APP"] = "1"
    env["FREEFALL_MAX_TURNS"] = max_turns
    env["FREEFALL_MAX_SECONDS"] = seconds
    if thinking in {"minimal", "low", "medium", "high"}:
        env["FREEFALL_GEMINI_THINKING"] = thinking
    else:
        env.pop("FREEFALL_GEMINI_THINKING", None)
    return env

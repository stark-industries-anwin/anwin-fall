"""Local learned-task memory for Freefall on Windows.

Stores verified, non-sensitive command recipes in:
  - Windows: %LOCALAPPDATA%\\Freefall\\learned_recipes.json
  - Other OSes: ~/.config/freefall/learned_recipes.json

Safety rules:
- Never stores passwords, OTPs, API keys, secrets, or sensitive typed text.
- Never stores close/destructive chords or commands that required forced confirmation.
- Only learns recipes whose commands ALL succeeded (`ok=True`).
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from .windows_settings import default_settings_dir

MAX_RECIPES = 100
MAX_NOTES = 60
MAX_PROMPT_RECIPES = 25
MAX_PROMPT_CHARS = 3600

_SENSITIVE_INTENT = re.compile(
    r"\b(password|passcode|pin|otp|token|api[_\s-]?key|secret|cvv|card\s*number|bank|upi|login|sign\s*in)\b",
    re.IGNORECASE,
)
_SECRET_VALUE = re.compile(r"(AIza[0-9A-Za-z_\-]{12,}|\bsk-[0-9A-Za-z_\-]{12,})")


def _norm_intent(text: str) -> str:
    cleaned = re.sub(r"[^\w\s]", " ", (text or "").lower())
    return " ".join(cleaned.split())[:160]


def _is_safe_to_learn(intent: str, lines: list[str]) -> bool:
    if not intent or len(intent) < 3 or not lines or len(lines) > 8:
        return False
    if _SENSITIVE_INTENT.search(intent) or _SECRET_VALUE.search(intent):
        return False
    for line in lines:
        low = line.lower().strip()
        if not low:
            return False
        if _SECRET_VALUE.search(line):
            return False
        # Avoid memorizing destructive/close chords or arbitrary long typed text.
        if low.startswith("press ") and any(k in low for k in ("alt+f4", "ctrl+q", "control+q", "delete")):
            return False
        if low.startswith("type ") and len(low) > 80:
            return False
    return True


class LearnedMemory:
    """Thread-friendly JSON store of learned Windows voice/task recipes."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path if path is not None else default_settings_dir() / "learned_recipes.json"

    def load_data(self) -> dict[str, Any]:
        try:
            if not self.path.is_file():
                return {"version": 1, "notes": [], "recipes": []}
            raw = json.loads(self.path.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                recipes = [
                    r for r in (raw.get("recipes") or []) if isinstance(r, dict) and r.get("intent") and r.get("lines")
                ]
                notes = [str(n).strip() for n in (raw.get("notes") or []) if isinstance(n, str) and n.strip()]
                return {"version": 1, "notes": notes, "recipes": recipes}
        except Exception:
            pass  # Corrupt memory file falls back to empty store.
        return {"version": 1, "notes": [], "recipes": []}

    def save_data(self, notes: list[str], recipes: list[dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "notes": notes[:MAX_NOTES], "recipes": recipes[:MAX_RECIPES]}
        self.path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    def load(self) -> list[dict[str, Any]]:
        return self.load_data()["recipes"]

    def save(self, recipes: list[dict[str, Any]]) -> None:
        data = self.load_data()
        self.save_data(data["notes"], recipes)

    def list_notes(self) -> list[str]:
        return self.load_data()["notes"]

    def add_note(self, text: str) -> tuple[bool, str]:
        cleaned = " ".join((text or "").strip().split())[:280]
        if not cleaned or len(cleaned) < 3:
            return False, "instruction too short"
        if _SENSITIVE_INTENT.search(cleaned) or _SECRET_VALUE.search(cleaned):
            return False, "refused to store sensitive credential/secret in memory"
        data = self.load_data()
        notes = data["notes"]
        low = cleaned.lower()
        # Replace older conflicting language preferences when saving a new "always speak in ..." rule.
        if re.search(r"\b(always\s+speak|speak\s+only|only\s+speak|reply\s+in)\b", low):
            notes = [
                n
                for n in notes
                if not re.search(r"\b(always\s+speak|speak\s+only|only\s+speak|reply\s+in)\b", n.lower())
            ]
        for existing in notes:
            if existing.lower() == low:
                return True, f"already remembered: {existing}"
        notes.insert(0, cleaned)
        self.save_data(notes, data["recipes"])
        return True, f"remembered: {cleaned}"

    def remove_note(self, text: str) -> tuple[bool, str]:
        q = (text or "").strip().lower()
        if not q:
            return False, "missing text to forget"
        data = self.load_data()
        kept = [n for n in data["notes"] if q not in n.lower()]
        removed = len(data["notes"]) - len(kept)
        if not removed:
            return False, f"no saved instruction matched {text!r}"
        self.save_data(kept, data["recipes"])
        return True, f"forgot {removed} instruction(s)"

    def count(self) -> int:
        data = self.load_data()
        return len(data["notes"]) + len(data["recipes"])

    def clear(self) -> None:
        try:
            if self.path.exists():
                self.path.unlink()
        except OSError:
            pass  # Missing file is already cleared.

    def record(self, intent: str, lines: list[str]) -> bool:
        """Store or reinforce a verified successful command sequence."""
        norm = _norm_intent(intent)
        clean_lines = [str(l).strip() for l in lines if str(l).strip()]
        if not _is_safe_to_learn(norm, clean_lines):
            return False
        now = int(time.time())
        recipes = self.load()
        for r in recipes:
            if r.get("key") == norm:
                r["intent"] = intent.strip()[:160]
                r["lines"] = clean_lines
                r["hits"] = int(r.get("hits", 1)) + 1
                r["last_used"] = now
                recipes.sort(key=lambda x: (int(x.get("hits", 1)), int(x.get("last_used", 0))), reverse=True)
                self.save(recipes)
                return True
        recipes.append(
            {
                "key": norm,
                "intent": intent.strip()[:160],
                "lines": clean_lines,
                "hits": 1,
                "last_used": now,
            }
        )
        recipes.sort(key=lambda x: (int(x.get("hits", 1)), int(x.get("last_used", 0))), reverse=True)
        self.save(recipes)
        return True

    def lookup(self, intent: str) -> list[str] | None:
        norm = _norm_intent(intent)
        if not norm:
            return None
        for r in self.load():
            if r.get("key") == norm:
                lines = r.get("lines")
                if isinstance(lines, list) and lines:
                    return [str(x) for x in lines]
        return None

    def format_for_prompt(self) -> str:
        data = self.load_data()
        notes = data["notes"][:MAX_NOTES]
        recipes = data["recipes"][:MAX_PROMPT_RECIPES]
        if not notes and not recipes:
            return ""
        out: list[str] = []
        total = 0
        if notes:
            hdr = "Persistent user instructions & preferences (ALWAYS follow these across every session):"
            out.append(hdr)
            total += len(hdr)
            for n in notes:
                line = f"- {n}"
                if total + len(line) + 1 > MAX_PROMPT_CHARS:
                    break
                out.append(line)
                total += len(line) + 1
        if recipes:
            if out:
                out.append("")
                total += 1
            hdr = "Learned shortcuts from previous successful requests (reuse these for speed):"
            if total + len(hdr) + 1 <= MAX_PROMPT_CHARS:
                out.append(hdr)
                total += len(hdr) + 1
                for r in recipes:
                    cmds = " ; ".join(str(x) for x in r.get("lines", []))
                    line = f'- "{r.get("intent", "")}" -> {cmds} (used {r.get("hits", 1)}x)'
                    if total + len(line) + 1 > MAX_PROMPT_CHARS:
                        break
                    out.append(line)
                    total += len(line) + 1
        return "\n".join(out)

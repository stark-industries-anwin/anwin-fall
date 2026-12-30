"""Windows Microsoft Office COM & high-quality Gemini drafting helpers.

Provides fast, reliable Word automation on Windows using `pywin32` COM:
- `open_word_blank()`: opens Microsoft Word directly into a fresh blank document
- `insert_draft_into_word()`: inserts a full formatted draft (headings, paragraphs, spacing)
- `close_word()`: closes Word cleanly (optionally discarding unsaved changes)
- `close_app_window()`: sends WM_CLOSE to allowlisted app windows (never closes Freefall)
- `generate_high_quality_draft()`: generates accurate, complete drafts via Gemini text API
"""

from __future__ import annotations

import ctypes
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx

_WINWORD_PATHS = (
    r"C:\Program Files\Microsoft Office\root\Office16\WINWORD.EXE",
    r"C:\Program Files (x86)\Microsoft Office\root\Office16\WINWORD.EXE",
)

_CLOSE_EXE_MAP: dict[str, tuple[str, ...]] = {
    "word": ("winword.exe",),
    "microsoft word": ("winword.exe",),
    "ms word": ("winword.exe",),
    "winword": ("winword.exe",),
    "excel": ("excel.exe",),
    "microsoft excel": ("excel.exe",),
    "powerpoint": ("powerpnt.exe",),
    "ppt": ("powerpnt.exe",),
    "outlook": ("outlook.exe",),
    "onenote": ("onenote.exe",),
    "notepad": ("notepad.exe",),
    "chrome": ("chrome.exe",),
    "google chrome": ("chrome.exe",),
    "edge": ("msedge.exe",),
    "microsoft edge": ("msedge.exe",),
    "firefox": ("firefox.exe",),
    "brave": ("brave.exe",),
    "calculator": ("calculatorapp.exe", "calc.exe"),
    "calc": ("calculatorapp.exe", "calc.exe"),
    "paint": ("mspaint.exe",),
    "explorer": ("explorer.exe",),
    "file explorer": ("explorer.exe",),
    "files": ("explorer.exe",),
    "folder": ("explorer.exe",),
    "folders": ("explorer.exe",),
    "windows explorer": ("explorer.exe",),
}

_DRAFT_SYSTEM_PROMPT = (
    "You are an expert legal, business, and general document drafter. "
    "Write a complete, accurate, well-structured, ready-to-use document matching the user's request.\n"
    "Formatting rules (IMPORTANT — output will be pasted directly into Microsoft Word):\n"
    "- Return ONLY the final document text. No intro chatter, no commentary, no code fences.\n"
    "- Do NOT use markdown syntax like **, ##, or backticks.\n"
    "- Put headings in ALL CAPS or clean Title Case on their own line.\n"
    "- Use clear numbered paragraphs (1., 2., 3., ...) where appropriate.\n"
    "- Use clean bracketed placeholders like [Full Name], [Date], [Address] for missing details.\n"
    "- Be thorough, accurate, and formal/natural to the exact document type requested (e.g., legal affidavits "
    "must include proper title, deponent affirmation clause, numbered facts, verification clause, date/place, "
    "and deponent signature block)."
)


def _find_exe(paths: tuple[str, ...], fallback_name: str) -> str | None:
    for p in paths:
        if Path(p).is_file():
            return p
    import shutil

    return shutil.which(fallback_name)


def _get_word_com(*, create: bool = True):
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    try:
        return win32com.client.GetActiveObject("Word.Application")
    except Exception:
        if not create:
            return None
        return win32com.client.Dispatch("Word.Application")


def _bring_hwnd_front(hwnd: int) -> None:
    if not hwnd or sys.platform != "win32":
        return
    try:
        user32 = ctypes.windll.user32
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE if minimized
        user32.SetForegroundWindow(hwnd)
    except Exception:
        pass  # Foreground change may be blocked by Windows focus-stealing rules.


def open_word_blank() -> tuple[bool, str]:
    """Open Microsoft Word directly into a brand-new blank document."""
    try:
        import pythoncom

        try:
            word = _get_word_com(create=True)
            word.Visible = True
            doc = word.Documents.Add()
            doc.Activate()
            try:
                word.Activate()
                word.WindowState = 1  # wdWindowStateMaximize
            except Exception:
                pass  # Maximize is cosmetic; Word is already open.
            return True, "opened blank Word document"
        finally:
            pythoncom.CoUninitialize()
    except Exception as exc:
        exe = _find_exe(_WINWORD_PATHS, "WINWORD.EXE")
        if exe:
            subprocess.Popen([exe, "/q", "/n"], close_fds=True)
            return True, f"launched WINWORD.EXE /q /n ({exc})"
        return False, f"word_open_failed: {exc}"


def _clean_plain_draft(text: str) -> str:
    """Strip accidental markdown fences/markers so Word receives clean prose."""
    out = (text or "").strip()
    if out.startswith("```"):
        out = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", out)
        out = re.sub(r"\s*```$", "", out)
    out = re.sub(r"^#{1,6}\s+", "", out, flags=re.MULTILINE)
    out = out.replace("**", "")
    return out.strip()


def insert_draft_into_word(text: str, *, new_document: bool = True) -> tuple[bool, str]:
    """Insert a complete formatted draft into Microsoft Word via COM."""
    cleaned = _clean_plain_draft(text)
    if not cleaned:
        return False, "empty draft"
    import pythoncom

    try:
        word = _get_word_com(create=True)
        word.Visible = True
        if new_document or word.Documents.Count == 0:
            doc = word.Documents.Add()
        else:
            doc = word.ActiveDocument
        doc.Activate()

        # Clear blank placeholder or append cleanly at document end if existing content.
        end_range = doc.Content
        if not new_document and end_range.Text.strip():
            end_range.Collapse(0)  # wdCollapseEnd
            end_range.InsertParagraphAfter()
            end_range.Collapse(0)
        else:
            end_range.Text = ""

        lines = cleaned.splitlines()
        for idx, line in enumerate(lines):
            stripped = line.strip()
            p = doc.Paragraphs.Add(end_range) if (idx > 0 or not new_document) else doc.Paragraphs(1)
            rng = p.Range
            rng.Text = stripped
            rng.Font.Name = "Calibri"
            # Detect clean headings (ALL CAPS short line) and bold them.
            is_heading = (
                bool(stripped)
                and len(stripped) <= 90
                and stripped == stripped.upper()
                and any(ch.isalpha() for ch in stripped)
                and not stripped.startswith(("1.", "2.", "3.", "4.", "5."))
            )
            if is_heading:
                rng.Font.Bold = True
                rng.Font.Size = 13 if idx == 0 else 11.5
                p.Format.SpaceAfter = 6
                if idx == 0:
                    p.Alignment = 1  # wdAlignParagraphCenter
                else:
                    p.Alignment = 0  # wdAlignParagraphLeft
            else:
                rng.Font.Bold = False
                rng.Font.Size = 11
                p.Format.SpaceAfter = 4 if stripped else 2
                p.Alignment = 3 if len(stripped) > 70 else 0  # justify body paragraphs
            if idx < len(lines) - 1:
                rng.InsertParagraphAfter()
                end_range = rng.Duplicate
                end_range.Collapse(0)

        try:
            word.Activate()
            word.WindowState = 1  # maximize
        except Exception:
            pass  # Maximize is cosmetic; draft is already inserted.
        return True, f"inserted {len(cleaned)} characters ({len(lines)} lines) into Word"
    except Exception as exc:
        # Fallback: copy to clipboard and open blank Word if COM insertion failed.
        try:
            import win32clipboard

            win32clipboard.OpenClipboard()
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardText(cleaned, win32clipboard.CF_UNICODETEXT)
            win32clipboard.CloseClipboard()
            return False, f"word_com_error (copied to clipboard — press Ctrl+V in Word): {exc}"
        except Exception:
            return False, f"word_com_error: {exc}"
    finally:
        pythoncom.CoUninitialize()


def save_word_document(filename: str = "", folder: str = "desktop") -> tuple[bool, str]:
    """Save the active Microsoft Word document to disk via COM and verify it exists."""
    import datetime
    import pythoncom

    # Resolve destination folder cleanly.
    dest_folder: Path
    f_key = (folder or "desktop").strip().lower()
    home = Path.home()
    known = {
        "desktop": home / "Desktop",
        "documents": home / "Documents",
        "downloads": home / "Downloads",
    }
    if f_key in known:
        dest_folder = known[f_key]
    else:
        found = find_folder_or_file(folder, folders_only=True)
        if found is None or not found.is_dir():
            return False, f"save folder not found: {folder!r}"
        dest_folder = found
    dest_folder.mkdir(parents=True, exist_ok=True)

    # Clean filename safely; default to timestamped name if omitted.
    raw_name = (filename or "").strip().strip('"').strip("'")
    if not raw_name:
        raw_name = f"AnwinFall_Draft_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.docx"
    safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", Path(raw_name).name).strip(" .")
    if not safe_name:
        safe_name = f"AnwinFall_Draft_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.docx"
    if not safe_name.lower().endswith(".docx"):
        safe_name += ".docx"

    target = dest_folder / safe_name
    # Avoid silently overwriting an unrelated existing file unless same path is already open.
    try:
        word = _get_word_com(create=False)
        if word is None or word.Documents.Count == 0:
            return False, "no Microsoft Word document is currently open to save"
        doc = word.ActiveDocument
        current_full = ""
        try:
            current_full = str(doc.FullName)
        except Exception:
            pass  # Unsaved documents may raise when reading FullName.
        if target.exists() and current_full.lower() != str(target).lower():
            stem = target.stem
            ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            target = dest_folder / f"{stem}_{ts}.docx"
        # wdFormatXMLDocument = 16 (.docx)
        doc.SaveAs2(str(target), FileFormat=16)
        # Double-check the file genuinely exists on disk with non-zero bytes.
        if not target.is_file() or target.stat().st_size == 0:
            return False, f"Word reported save, but file was not verified at {target}"
        size = target.stat().st_size
        return True, f"saved verified Word document: {target} ({size} bytes)"
    except Exception as exc:
        return False, f"word_save_failed: {exc}"
    finally:
        pythoncom.CoUninitialize()


def close_word(*, discard_unsaved: bool = False) -> tuple[bool, str]:
    """Close Microsoft Word cleanly via COM without hanging on scratch-doc Save prompts."""
    import pythoncom

    closed_via_com = False
    try:
        word = _get_word_com(create=False)
        if word is not None:
            while word.Documents.Count > 0:
                doc = word.Documents(1)
                is_saved_file = bool(getattr(doc, "Path", ""))
                # If user asked to discard, or it's an unsaved blank/scratch doc, close without prompt.
                # If it's a real saved file on disk and discard wasn't asked, save changes cleanly first.
                save_flag = 0 if (discard_unsaved or not is_saved_file) else -1
                doc.Close(SaveChanges=save_flag)
            word.Quit(SaveChanges=0)
            closed_via_com = True
    except Exception:
        pass  # Fall back to WM_CLOSE if Word COM is unavailable.
    finally:
        pythoncom.CoUninitialize()

    if closed_via_com:
        return True, "closed Microsoft Word cleanly"

    # Fallback: close any visible Word windows via WM_CLOSE
    return close_app_window("word", discard_unsaved=discard_unsaved)


_BLOCKED_FILE_EXTS = {
    ".exe",
    ".bat",
    ".cmd",
    ".ps1",
    ".vbs",
    ".vbe",
    ".js",
    ".jse",
    ".wsf",
    ".msi",
    ".msp",
    ".scr",
    ".reg",
    ".com",
    ".pif",
    ".hta",
    ".cpl",
}


def _norm_name(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", (text or "").lower()).split())


def _search_roots() -> list[Path]:
    home = Path.home()
    roots = [
        home / "Desktop",
        home / "Documents",
        home / "Downloads",
        home / "Pictures",
        home / "Videos",
        home / "Music",
    ]
    if sys.platform == "win32":
        import string

        for letter in string.ascii_uppercase:
            if letter in ("A", "B"):
                continue
            drv = Path(f"{letter}:\\")
            try:
                if drv.exists():
                    roots.append(drv)
            except OSError:
                continue
    return [r for r in roots if r.is_dir()]


def find_folder_or_file(query: str, *, folders_only: bool = False) -> Path | None:
    """Search user folders and top 2 levels of local drives for a matching folder or safe file."""
    q = _norm_name(query)
    if not q or len(q) < 2:
        return None
    # Direct path check first (safe absolute folder or non-executable file).
    raw_path = Path((query or "").strip().strip('"').strip("'"))
    try:
        if raw_path.is_absolute() and raw_path.exists():
            if raw_path.is_dir():
                return raw_path
            if not folders_only and raw_path.suffix.lower() not in _BLOCKED_FILE_EXTS:
                return raw_path
    except OSError:
        pass  # Skip unreadable filesystem paths during folder search.

    q_tokens = set(q.split())
    best_score = 0
    best_path: Path | None = None
    skip_dirs = {
        "windows",
        "program files",
        "program files (x86)",
        "programdata",
        "$recycle.bin",
        "system volume information",
        "appdata",
        "node_modules",
        ".git",
        ".venv",
    }

    def consider(p: Path) -> None:
        nonlocal best_score, best_path
        is_dir = p.is_dir()
        if folders_only and not is_dir:
            return
        if not is_dir and p.suffix.lower() in _BLOCKED_FILE_EXTS:
            return
        stem = _norm_name(p.name if is_dir else p.stem)
        if not stem:
            return
        score = 0
        if stem == q:
            score = 100
        elif stem.startswith(q):
            score = 85
        elif q in stem:
            score = 70
        elif q_tokens and q_tokens.issubset(set(stem.split())):
            score = 60
        if score:
            # Prefer folders slightly when tied or when query implies folder.
            if is_dir:
                score += 5
            # Prefer shorter, closer matches on tie.
            if score > best_score or (
                score == best_score and best_path is not None and len(str(p)) < len(str(best_path))
            ):
                best_score = score
                best_path = p

    for root in _search_roots():
        try:
            for entry in os.scandir(root):
                p = Path(entry.path)
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if entry.name.lower() in skip_dirs:
                            continue
                        consider(p)
                        # Search 1 more level inside matching/ordinary top-level folders.
                        try:
                            for sub in os.scandir(p):
                                if sub.name.lower() in skip_dirs:
                                    continue
                                consider(Path(sub.path))
                        except OSError:
                            continue
                    elif not folders_only:
                        consider(p)
                except OSError:
                    continue
        except OSError:
            continue
    return best_path


def open_folder_or_file(query: str, *, folders_only: bool = False) -> tuple[bool, str]:
    """Find and open a Windows folder or safe document directly (never runs executables)."""
    target = find_folder_or_file(query, folders_only=folders_only)
    if target is None:
        return False, f"could not find folder/file matching {query!r}"
    if target.is_dir():
        subprocess.Popen(["explorer.exe", str(target)], close_fds=True)
        return True, f"opened folder {target}"
    if target.suffix.lower() in _BLOCKED_FILE_EXTS:
        return False, f"refused to run executable file {target.name}"
    os.startfile(str(target))  # type: ignore[attr-defined]
    return True, f"opened file {target}"


def _send_vk_chord(*vks: int, delay_s: float = 0.04) -> None:
    """Send a clean simultaneous keyboard chord on Windows using keybd_event."""
    import time

    user32 = ctypes.windll.user32
    KEYEVENTF_KEYUP = 0x0002
    for vk in vks:
        user32.keybd_event(vk, 0, 0, 0)
    time.sleep(delay_s)
    for vk in reversed(vks):
        user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)


def _find_app_hwnds(app_name: str) -> list[int]:
    if sys.platform != "win32":
        return []
    key = (app_name or "").strip().lower()
    exe_names = _CLOSE_EXE_MAP.get(key)
    is_explorer = key in {"explorer", "file explorer", "files", "folder", "folders", "windows explorer"}
    explorer_classes = {"CabinetWClass", "ExploreWClass"}
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    my_pid = os.getpid()
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    matched: list[int] = []
    EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def callback(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == 0 or pid.value == my_pid:
            return True
        if is_explorer:
            cls_buf = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(hwnd, cls_buf, 64)
            if cls_buf.value not in explorer_classes:
                return True
        if user32.GetWindowTextLengthW(hwnd) <= 0:
            return True
        if exe_names:
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
            if not handle:
                return True
            try:
                buf = ctypes.create_unicode_buffer(1024)
                size = ctypes.c_ulong(len(buf))
                if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                    if Path(buf.value).name.lower() in exe_names:
                        matched.append(int(hwnd))
            finally:
                kernel32.CloseHandle(handle)
        else:
            tlen = user32.GetWindowTextLengthW(hwnd)
            tbuf = ctypes.create_unicode_buffer(tlen + 1)
            user32.GetWindowTextW(hwnd, tbuf, tlen + 1)
            if key in tbuf.value.lower():
                matched.append(int(hwnd))
        return True

    user32.EnumWindows(EnumWindowsProc(callback), 0)
    return matched


def focus_app_window(app_name: str) -> tuple[bool, str]:
    """Bring an already-opened app window to the front cleanly."""
    hwnds = _find_app_hwnds(app_name)
    if not hwnds:
        return False, f"no open window found for {app_name!r}"
    user32 = ctypes.windll.user32
    hwnd = hwnds[0]
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    user32.SetForegroundWindow(hwnd)
    return True, f"focused {app_name}"


def switch_browser_tab(target: str, browser: str = "chrome") -> tuple[bool, str]:
    """Switch to an already-open Chrome/Edge tab by index (1-9), next/prev, or title keyword."""
    import time

    if sys.platform != "win32":
        return False, "windows only"
    hwnds = _find_app_hwnds(browser)
    if not hwnds:
        # Try Edge fallback if Chrome isn't open.
        alt = "edge" if browser.lower() == "chrome" else "chrome"
        hwnds = _find_app_hwnds(alt)
        if not hwnds:
            return False, f"no open {browser} window found"
        browser = alt
    user32 = ctypes.windll.user32
    hwnd = hwnds[0]
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.15)

    raw = (target or "").strip().strip('"').strip("'")
    low = raw.lower()
    VK_CONTROL = 0x11
    VK_SHIFT = 0x10
    VK_TAB = 0x09
    VK_RETURN = 0x0D
    VK_A = 0x41

    if low in {"next", "right"}:
        _send_vk_chord(VK_CONTROL, VK_TAB)
        return True, f"switched to next tab in {browser}"
    if low in {"prev", "previous", "left", "back"}:
        _send_vk_chord(VK_CONTROL, VK_SHIFT, VK_TAB)
        return True, f"switched to previous tab in {browser}"
    if low.isdigit() and 1 <= int(low) <= 9:
        vk_digit = 0x30 + int(low)
        _send_vk_chord(VK_CONTROL, vk_digit)
        return True, f"switched to tab {low} in {browser}"

    # Jump straight to any already-opened tab by keyword using Chrome/Edge built-in Search Tabs (Ctrl+Shift+A)!
    if not raw:
        return False, "missing tab keyword or index"
    _send_vk_chord(VK_CONTROL, VK_SHIFT, VK_A)
    time.sleep(0.3)
    # Type the keyword cleanly via Windows clipboard + Ctrl+V (supports Unicode & spaces!).
    import win32clipboard

    win32clipboard.OpenClipboard()
    try:
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardText(raw, win32clipboard.CF_UNICODETEXT)
    finally:
        win32clipboard.CloseClipboard()
    _send_vk_chord(VK_CONTROL, 0x56)  # Ctrl+V
    time.sleep(0.25)
    _send_vk_chord(VK_RETURN)
    time.sleep(0.2)
    return True, f"searched and switched to tab matching {raw!r} in {browser}"


def window_state_control(app_name: str, action: str) -> tuple[bool, str]:
    """Minimize, maximize, restore, or minimize-all Windows application windows via Win32 API."""
    if sys.platform != "win32":
        return False, "windows only"
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    act = (action or "").strip().lower()
    key = (app_name or "current").strip().lower()

    if act == "minimize_all" or (
        act == "minimize" and key in {"all", "everything", "windows", "all windows", "desktop"}
    ):
        # Official Windows shell Minimize All Windows command (Shell_TrayWnd WM_COMMAND 419).
        tray = user32.FindWindowW("Shell_TrayWnd", None)
        if tray:
            user32.SendMessageW(tray, 0x0111, 419, 0)  # WM_COMMAND, MIN_ALL
            return True, "minimized all windows"
        return False, "could not find Windows taskbar shell"

    sw_cmd = {"minimize": 6, "maximize": 3, "restore": 9}.get(act)  # SW_MINIMIZE / SW_MAXIMIZE / SW_RESTORE
    if sw_cmd is None:
        return False, f"unknown window action {action!r}"

    if key in {"current", "active", "this", "window", "this window", "focused", ""}:
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return False, "no active window found"
        user32.ShowWindow(hwnd, sw_cmd)
        return True, f"{act}d active window"

    # Match by app exe map, or fallback to visible window title substring.
    exe_names = _CLOSE_EXE_MAP.get(key)
    is_explorer = key in {"explorer", "file explorer", "files", "folder", "folders", "windows explorer"}
    explorer_classes = {"CabinetWClass", "ExploreWClass"}
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    my_pid = os.getpid()
    matched: list[int] = []

    EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def callback(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == 0 or pid.value == my_pid:
            return True
        if is_explorer:
            cls_buf = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(hwnd, cls_buf, 64)
            if cls_buf.value not in explorer_classes:
                return True
        title_len = user32.GetWindowTextLengthW(hwnd)
        if title_len <= 0:
            return True
        if exe_names:
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
            if not handle:
                return True
            try:
                buf = ctypes.create_unicode_buffer(1024)
                size = ctypes.c_ulong(len(buf))
                if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                    if Path(buf.value).name.lower() in exe_names:
                        matched.append(int(hwnd))
            finally:
                kernel32.CloseHandle(handle)
        else:
            tbuf = ctypes.create_unicode_buffer(title_len + 1)
            user32.GetWindowTextW(hwnd, tbuf, title_len + 1)
            if key in tbuf.value.lower():
                matched.append(int(hwnd))
        return True

    user32.EnumWindows(EnumWindowsProc(callback), 0)
    if not matched:
        return False, f"no visible window found for {app_name!r}"
    for hwnd in matched:
        user32.ShowWindow(hwnd, sw_cmd)
    return True, f"{act}d {app_name} ({len(matched)} window(s))"


def close_app_window(app_name: str, *, discard_unsaved: bool = True) -> tuple[bool, str]:
    """Close matching visible windows safely via WM_CLOSE (never closes Freefall itself)."""
    if sys.platform != "win32":
        return False, "windows only"
    key = (app_name or "").strip().lower()
    if key in {"word", "microsoft word", "ms word", "winword"}:
        # Prevent infinite recursion if called from close_word fallback
        exe_names = _CLOSE_EXE_MAP["word"]
    elif key in _CLOSE_EXE_MAP:
        exe_names = _CLOSE_EXE_MAP[key]
    else:
        return False, f"unsupported app for close: {app_name!r}"

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    my_pid = os.getpid()
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    WM_CLOSE = 0x0010
    matched_hwnds: list[int] = []

    EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    is_explorer = key in {"explorer", "file explorer", "files", "folder", "folders", "windows explorer"}
    explorer_classes = {"CabinetWClass", "ExploreWClass"}

    def callback(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == 0 or pid.value == my_pid:
            return True
        if is_explorer:
            cls_buf = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(hwnd, cls_buf, 64)
            if cls_buf.value not in explorer_classes:
                return True
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if not handle:
            return True
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = ctypes.c_ulong(len(buf))
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                exe = Path(buf.value).name.lower()
                if exe in exe_names:
                    matched_hwnds.append(int(hwnd))
        finally:
            kernel32.CloseHandle(handle)
        return True

    user32.EnumWindows(EnumWindowsProc(callback), 0)
    if not matched_hwnds:
        return True, f"{app_name} is not currently open"

    for hwnd in matched_hwnds:
        user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)

    # If closing Word/Notepad with discard requested, wait briefly and force-end only if stuck on Save dialog.
    if discard_unsaved and key in {"word", "microsoft word", "ms word", "winword"}:
        import time

        time.sleep(0.6)
        still_open = any(bool(user32.IsWindow(h)) for h in matched_hwnds)
        if still_open:
            subprocess.run(
                ["taskkill", "/IM", "WINWORD.EXE", "/F"],
                capture_output=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
                timeout=5,
            )
    return True, f"closed {app_name} ({len(matched_hwnds)} window(s))"


async def generate_high_quality_draft(
    instructions: str,
    *,
    api_key: str,
    base_url: str = "https://generativelanguage.googleapis.com/v1beta",
    models: tuple[str, ...] = ("gemini-3.8-flash", "gemini-3.5-flash-lite"),
) -> str:
    """Generate a complete, accurate draft using full Gemini text models with fallback."""
    if not api_key:
        raise RuntimeError("missing GEMINI_API_KEY")
    payload: dict[str, Any] = {
        "systemInstruction": {"parts": [{"text": _DRAFT_SYSTEM_PROMPT}]},
        "contents": [{"role": "user", "parts": [{"text": instructions.strip()}]}],
        "generationConfig": {"temperature": 0.3, "maxOutputTokens": 4096},
    }
    last_err = ""
    async with httpx.AsyncClient(timeout=httpx.Timeout(45.0)) as client:
        for model in models:
            url = f"{base_url.rstrip('/')}/models/{model}:generateContent"
            try:
                resp = await client.post(
                    url,
                    headers={"x-goog-api-key": api_key, "content-type": "application/json"},
                    json=payload,
                )
                if resp.status_code >= 400:
                    last_err = f"{model} HTTP {resp.status_code}"
                    continue
                data = resp.json()
                parts = [
                    p.get("text", "")
                    for c in data.get("candidates", [])
                    for p in c.get("content", {}).get("parts", [])
                    if p.get("text") and not p.get("thought")
                ]
                text = _clean_plain_draft("".join(parts))
                if text:
                    return text
                last_err = f"{model} returned empty text"
            except Exception as exc:
                last_err = f"{model}: {type(exc).__name__}: {exc}"
    raise RuntimeError(f"draft generation failed ({last_err})")

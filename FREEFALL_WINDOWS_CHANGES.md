# Freefall for Windows — Full Build, Features, Fixes & Dependencies Guide

This document explains everything that was missing in the upstream Windows preview of `walidboulanouar/freefall`, every feature and security fix we built for Windows, every tool/dependency installed, and how to build and run it.

---

## 1. Original Missing Features (Windows Preview vs macOS App)

When cloned from upstream `walidboulanouar/freefall`, macOS had a full native Swift menu-bar app, while Windows was only an experimental headless CLI with these gaps:

| Feature | Upstream macOS | Upstream Windows Preview | Status After Our Build |
|---|---|---|---|
| Desktop GUI App | Full Swift app (40+ files) | None (CLI only) | **Built** (`src/freefall/windows_gui.py` + `Launch Freefall GUI.cmd`) |
| Drive Mode (real mouse & keyboard) | Supported with consent UI | Hard-blocked in `clients/core/src/runner.rs` | **Fixed** (explicit consent gate before `session.create`) |
| `open "App"` / folders | Supported | Returns `bad_command` | **Built** (apps, folders, file paths, `Start-Process` fallback) |
| Voice Input / Push-to-Talk | Global `Ctrl+Space` hold-to-talk | Not available | **Built** (exact macOS `Ctrl+Space` PTT + optional `auto-listen`) |
| Floating Status HUD | Yes | None | **Built** (always-on-top draggable pill with Mic, Start/Stop, GUI) |
| On-Screen Visual Overlay | `Overlay.swift` | None | **Built** (Win32 click-through glowing border + active state pill) |
| Speech Model Manager UI | `SpeechModel.swift` | CLI only | **Built** (`SpeechModelsDialog` — status/install/use/remove + progress) |
| Thinking Effort Control | Default fixed | Default fixed | **Built** (`default / low / medium / high` wired to `gemini.py`) |
| Password-Field Screenshot Redaction | Yes | Skipped reading value, **did not** black out JPEG pixels | **Fixed** (`secure_field_rects()` masks fields before JPEG encode) |
| Non-Loopback `serve` Auth Check | Loopback enforced in MCP | `freefall serve --host 0.0.0.0` allowed without token | **Fixed** (refuses non-loopback bind without `FREEFALL_OWNER_TOKEN`) |
| Automatic Audit & Resume Loop | Single run | Single run | **Built** (auto-checks completion & resumes remaining steps) |
| Turn & Time Limits | 10 turns / 120 s defaults | 10 turns / 120 s defaults | **Configurable** (defaults `9999` turns / `3600` s in GUI) |
| Settings Persistence | Saved | Resets on restart | Still missing (future work) |
| Task History View | `HistoryView.swift` | None | Still missing (future work) |
| Per-App Notes UI | `AppNotesModel.swift` | CLI only | Still missing (future work) |

---

## 2. Features & Fixes We Built

### A. Rust Core & Windows Client (`clients/`)
1. **Enabled `--mode drive` with Explicit Consent** — `clients/core/src/runner.rs`
   - Removed the hard refusal for `Mode::Drive`.
   - Placed the `DRIVE MODE (mouse & keyboard control)` consent gate **before** `c.start()` so `session.create` sends `"drive_consent": true`.
   - Emergency stop (**Esc twice**) remains active in every mode.
2. **Implemented `open_app` on Windows** — `clients/core/src/backend.rs`, `clients/core/src/session.rs`, `clients/windows/src/win/input.rs`
   - Opens built-in apps (`notepad`, `paint`, `calculator`, `explorer`, `cmd`, `powershell`, `terminal`, `taskmgr`, `control panel`, `snipping tool`, `settings`, `store`, `photos`, `camera`, `clock`).
   - Opens browsers (`edge`, `chrome`, `firefox`, `brave`) and `vscode` (with common `Program Files` fallback paths).
   - Opens user folders (`desktop`, `downloads`, `documents`, `pictures`, `music`, `videos`, `home`) and any existing file/folder path via `explorer.exe`.
   - Falls back to `powershell.exe Start-Process -FilePath <name>` while rejecting shell metacharacters (`\0 \r \n & | ; ` $ < > "`).
3. **Password-Field Screenshot Redaction (Security Fix 2)** — `clients/core/src/privacy.rs`, `clients/core/src/session.rs`
   - Added `secure_field_rects()` (with unit test `secure_field_rects_maps_owned_password_fields_to_global_points`).
   - Inside `capture_once()`, reads the UI Automation tree **once**, blacks out every password field rectangle before JPEG encoding, and reuses (rescaling if needed) that exact tree for `send_table()`.
4. **Fullscreen Drive Typing Fix** — `clients/core/src/session.rs`
   - Previously `types_into_secure()` returned `true` unconditionally whenever no `--private` app was bound, blocking every keystroke in fullscreen Drive mode.
   - Updated to return `self.cfg.mode != Mode::Drive` when unbound, while Private mode still checks real UIA password fields.
5. **`--auto-approve` Flag** — `clients/core/src/runner.rs`
   - Sets `ConfirmPolicy::Approve` so normal typing, file creation, and folder creation confirmations do not silently abort headless runs.

### B. Python Brain & Gemini Provider (`src/freefall/`)
6. **Non-Loopback `serve` Guard (Security Fix 1)** — `src/freefall/cli.py`
   - Refuses `freefall serve --host <non-loopback>` (e.g., `0.0.0.0`) with exit code `2` unless `FREEFALL_OWNER_TOKEN` is set.
7. **Configurable Gemini Thinking Effort** — `src/freefall/providers/gemini.py`
   - Added `FREEFALL_GEMINI_THINKING` env var override (`minimal`, `low`, `medium`, `high`).
   - Automatically increases output token headroom for `medium` (`+4096`) and `high` (`+8192`).

### C. Windows Desktop GUI (`src/freefall/windows_gui.py` + `Launch Freefall GUI.cmd`)
8. **Dark-Mode Native GUI (`tkinter` + `ttk` + Windows DWM dark title bar)**
   - Starts/stops the local loopback brain with ephemeral **`FREEFALL_OWNER_TOKEN`** and **`FREEFALL_OWNER_BRAIN`** (HMAC-SHA256 handshake).
   - Provider/model presets: `gemini:gemini-3.8-flash`, `gemini:gemini-4-hydrogen`, `gemini:gemini-3.5-flash-lite`, `ollama:qwen2.5vl:3b`, `ollama:gemma3:4b`, `openai:gpt-4.1`, `anthropic:claude-sonnet-4-20250514`, `openrouter:google/gemini-3.5-flash-lite`, `fake:demo`.
   - Session-only API key field (never saved to disk).
   - Mode selector (`dry-run`, `guide`, `background`, `drive` with explicit warning dialog), Full Screen or Private App picker (live `EnumWindows` dropdown).
   - Auto-approve checkbox, password-field blackout checkbox, offline `--fake` demo toggle, and live color-coded log.
9. **Mac-Style Push-to-Talk (`Ctrl+Space`) & Optional Auto-Listen**
   - Default **`push-to-talk`**: hold `Ctrl+Space` from any Windows app to record continuously without cut-off; release to transcribe and run (uses Freefall's own `heard_speech()`, `clean_transcript()`, `is_stop()`).
   - Saying `"stop"`, `"cancel"`, or `"never mind"` stops the active task.
   - Optional **`auto-listen`**: hands-free VAD with generous `2200 ms` silence hangover, stale-audio queue draining, and `<noise>` tag filtering.
   - Focus-safe button handling (`takefocus=False` + `<Control-space>` break binding) to prevent key-repeat flickering.
10. **Floating Freefall HUD (`FloatingHUD`)**
    - Always-on-top, draggable dark pill overlay with live status dot & text (`Idle`, `Ready`, `Listening`, `Recording...`, `Transcribing...`, `Thinking...`, `Working...`).
    - Quick buttons: **`Muted` / `Mic ON`**, **`Start` / `Stop`**, **`GUI`**.
11. **Click-Through On-Screen Visual Overlay (`ScreenOverlay`)**
    - Win32 layered window (`WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW`).
    - Draws a subtle colored border and top-center pill only when Freefall is actively recording, transcribing, thinking, or working; clicks pass straight through.
12. **Speech Model Manager UI (`SpeechModelsDialog`)**
    - Manages on-device offline models: `parakeet:v3`, `canary:180m-flash`, `whisper:small`, `whisper:turbo`.
    - Live status (`READY` / `missing`), **Install** with progress bar, **Use**, and **Remove**.
13. **Auto-Clear Prompt & Automatic Audit-Resume Loop**
    - Clears the Task Request text field immediately once a command is sent (via text or voice).
    - Automatically audits screen state after a task ends and resumes only the remaining steps if incomplete (without starting from scratch).
    - Safely stops on `DONE:`, user Stop / Esc twice, `HTTP 503` / `high demand` / `HTTP 429` / `ReadTimeout`, brain disconnect, or max audit passes (`3` default).
14. **Launcher & Build Scripts**
    - `Launch Freefall GUI.cmd`: launches via `python -m freefall.windows_gui` (avoids `src/freefall/types.py` shadowing Python's stdlib `types`).
    - `install_and_build.ps1`: checks/installs MSVC Build Tools, runs Rust unit tests, builds `freefall-windows.exe` in release mode (`C:\ft\release\freefall-windows.exe`).
    - Compiled binary copied to `bin\freefall-windows.exe`.

---

## 3. Tools & Toolchains Installed

| Tool | Version | Purpose | Install Command |
|---|---|---|---|
| **Git** | `2.56.1.2` | Clone & version control | `winget install --id Git.Git -e --source winget` |
| **Python** | `3.12.10` | Freefall brain & GUI runtime | `winget install --id Python.Python.3.12 -e --source winget --scope user` |
| **Rust (`rustup`)** | `1.100.1` (`stable-x86_64-pc-windows-msvc`) | Compile Windows client | `rustup-init.exe -y --default-toolchain stable --default-host x86_64-pc-windows-msvc` |
| **VS 2022 C++ Build Tools** | `17.14.47` + Windows SDK | Link Rust Windows binaries | `winget install --id Microsoft.VisualStudio.2022.BuildTools` with `Microsoft.VisualStudio.Workload.VCTools` |
| **Ollama** | `0.40.25` | Local offline vision model server | `winget install --id Ollama.Ollama -e --source winget` |

---

## 4. Dependencies Installed

### Python Core (`pip install -e .`)
Pinned in `pyproject.toml`:
- `mcp==1.30.0`, `pywin32==312`, `uvicorn==0.57.0`, `starlette==1.10.0`, `sse-starlette==3.8.0`
- `websockets==15.0.1`, `httpx==0.29.0`, `httpcore==1.0.9`, `anyio==4.16.0`, `python-socks==3.2.2`
- `pydantic==2.14.4`, `pydantic-core==2.50.5`, `pydantic-settings==2.16.4`, `jsonschema==4.26.0`
- `cryptography==51.0.1`, `cffi==2.1.1`, `pyjwt==2.15.1`, `python-dotenv==1.2.4`
- `pillow==13.0.0`, `mss==10.2.0`, `msgpack==1.2.4`, `click==8.5.1`

### Python Voice Extra (`pip install -e ".[voice]"`)
- `sounddevice==0.5.6` — live microphone capture on Windows

### Python Local Offline STT Extra (`pip install -e ".[local-stt]"`)
- `onnx-asr==0.13.0`, `onnxruntime==1.23.2`, `numpy==2.5.5`
- `flatbuffers==26.12.11`, `protobuf==7.37.0`, `sympy==1.14.0`, `mpmath==1.3.0`, `coloredlogs==15.0.1`, `humanfriendly==10.1`, `packaging==26.4`

### Downloaded Models
- **Offline Speech Model:** `parakeet:v3` (~600 MB) — `python -m freefall.cli speech-model install parakeet:v3`
- **Local Vision Model (Ollama):** `qwen2.5vl:3b` (3.2 GB) — `ollama pull qwen2.5vl:3b`
  - *Note on RAM:* On a 6.43 GB RAM VM, `qwen2.5vl:3b` is tight and slow on CPU; `moondream` (~1.7 GB) is lighter locally, and cloud Gemini API (`gemini:gemini-4-hydrogen` / `gemini:gemini-3.5-flash-lite`) uses 0 GB local RAM and responds in 1–2 seconds.

---

## 5. Verification Results

- `freefall-client-core` unit tests: **69 passed, 0 failed**
- `freefall-windows` unit tests: **89 passed, 0 failed**
- Release binary: `C:\ft\release\freefall-windows.exe` → copied to `bin\freefall-windows.exe` (**1.44 MB**)
- Security check: `python -m freefall.cli serve --host 0.0.0.0 --port 8765` refuses without `FREEFALL_OWNER_TOKEN` (exit code `2`).
- Live verified tasks:
  - `open notepad` (`ok=true`, exit code `0`)
  - `open edge and open youtube` (12/12 `ok=true`, exit code `0`)
  - `simple house image shapes use panni paint app la draw pannu` (17/17 `ok=true`, exit code `0`)
  - `doctor doom` & flower search/folder creation tasks (49–72 consecutive `ok=true` actions)
  - Offline voice transcription (`parakeet:v3`) & Tamil/English voice transcription (`gemini:gemini-3.5-flash-lite`)

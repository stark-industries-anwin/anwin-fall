<h1 align="center">Anwin Fall</h1>

<p align="center">
  <a href="https://github.com/stark-industries-anwin/anwin-fall/actions/workflows/ci.yml"><img src="https://github.com/stark-industries-anwin/anwin-fall/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/stark-industries-anwin/anwin-fall/actions/workflows/build-windows-exe.yml"><img src="https://github.com/stark-industries-anwin/anwin-fall/actions/workflows/build-windows-exe.yml/badge.svg" alt="Build Windows 11 Binary"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/Windows-11-0078D4" alt="Windows 11">
</p>

<p align="center"><b>Hardened Windows 11 voice &amp; screen automation assistant. Talk, it acts.</b></p>

<p align="center">
  <img src="assets/anwin-fall-banner.jpg" alt="Anwin Fall — Windows 11 Voice & Screen Assistant" width="760">
</p>

---

## Key Features

- **Gemini Live Bidirectional Voice Mode:** Real-time mic streaming, server-side VAD, natural barge-in, spoken replies, and floating transparent live captions.
- **`Ctrl+Space` Toggle Wake-Up Mic:** Press once to wake and listen continuously across multiple commands; press again to turn off (with audio chimes and configurable hotkey).
- **Persistent Settings & DPAPI Encryption:** Preferences auto-save to `%LOCALAPPDATA%\Freefall\gui_settings.json`. API keys are encrypted via **Windows DPAPI** (`CryptProtectData`) — never stored in plaintext.
- **Word COM & Browser Automation:** Draft formatted documents into Microsoft Word, save verified `.docx` files, switch Chrome/Edge tabs (`switch_tab`), focus open apps, and safely locate/open user folders.
- **Persistent Memory:** Remembers your language preferences, instructions, and learned shortcuts across restarts (never stores passwords or keys).
- **Opt-In Administrator Mode:** Launch elevated with `Launch Anwin Fall GUI (Admin).cmd` or **Restart as Admin** for controlling elevated Windows 11 apps and allowlisted system consoles (every admin tool launch requires confirmation, default **No**).
- **Multi-Provider Support:** Works with **Google Gemini** (`gemini:gemini-3.8-flash` / `gemini:gemini-3.5-flash-lite` STT), **OpenAI**, **Anthropic**, **OpenRouter**, **Ollama**, and local speech models (`parakeet:v3`, `whisper:small`).

---

## How Anwin Fall Works

<p align="center">
  <img src="assets/anwin-fall-how-it-works.jpg" alt="How Anwin Fall Works: Mic & Screen feed Gemini Live / Brain, actions pass through the Safety Gate (Allowlist + Confirm Popup + Password Guard), then execute on Windows 11. Esc + Esc stops everything instantly." width="760">
</p>

```mermaid
flowchart LR
    S[Mic & Screen<br/>Ctrl+Space / Live Audio + frames] --> P[Gemini Live / Brain<br/>Plans & speaks in real time]
    P --> G[Safety Gate<br/>Allowlist + Confirm Popup + Password Guard]
    G --> E[Windows 11 Executor<br/>Mouse, Keyboard, Word & Chrome]
    E -->|fresh frames| S
    U[Esc + Esc] -.->|instant stop| E
```

---

## Modes

<p align="center">
  <img src="assets/anwin-fall-modes.jpg" alt="Anwin Fall Modes: Dry-run (plans only), Guide (explains & points on screen), Background (acts inside one target app), and Drive (full mouse & keyboard control)." width="760">
</p>

| Mode | What it does | Your pointer | When you touch mouse/keyboard |
|---|---|---|---|
| **Dry-run** | Plans steps only; clicks and types nothing. | Untouched | Current command stops |
| **Guide** | Explains and points/draws on screen without acting. | Untouched | You follow along |
| **Background** | Acts inside one target app via UI Automation / window messages. | Never moves | Keep working in other apps |
| **Drive** | Full mouse & keyboard control with consent prompt. | Moves smoothly | You take over; held keys release |

In every mode, press **`Esc` twice** within one second to stop everything immediately.

---

## Quick Start (Windows 11)

### 1. Prerequisites
- **Windows 11 (64-bit)**
- **Python 3.12+** (with **Add python.exe to PATH** enabled)
- **Git** (`winget install --id Git.Git -e --source winget`)
- *(Optional, only to compile the Rust client locally)*: **Rust (`rustup`)** + **Visual Studio 2022 Build Tools (C++ workload)**

### 2. Clone & Install
```powershell
git clone https://github.com/stark-industries-anwin/anwin-fall.git
cd anwin-fall
pip install -e ".[voice]"
```

*(Optional local offline STT models like `parakeet:v3` / `whisper`:)*
```powershell
pip install -e ".[voice,local-stt]"
```

### 3. Get `freefall-windows.exe`
Either download the prebuilt `freefall-windows-x64` artifact from the latest passing **[Build Windows 11 Binary](https://github.com/stark-industries-anwin/anwin-fall/actions/workflows/build-windows-exe.yml)** run and place `freefall-windows.exe` in `bin\`, **or** build it locally from source:
```powershell
powershell -ExecutionPolicy Bypass -File .\install_and_build.ps1
```

### 4. Launch Anwin Fall
- **Normal mode:** double-click **`Launch Anwin Fall GUI.cmd`**
- **Administrator mode (UAC):** double-click **`Launch Anwin Fall GUI (Admin).cmd`**
- **From terminal:** `python -m freefall.windows_gui`

Inside **Anwin Fall**:
1. Enter your **Google AI Studio (Gemini) API Key** once with **Remember key (DPAPI)** checked.
2. Pick your **Microphone** and check the **Mic Level** bar moves when you speak.
3. Choose **Mode** (`drive` for real control, or `dry-run` to test safely).
4. Press **`Ctrl+Space`** to wake the mic and speak (press **`Ctrl+Space`** again to turn it off), or type a task and press **`Ctrl+Enter`**. *(The local Brain auto-starts automatically when needed.)*

---

## Security Hardening

- **DPAPI-Encrypted Keys:** API keys are encrypted per Windows user via `CryptProtectData` (`0o600` temp writes, never plaintext JSON).
- **Allowlisted App Launching:** Safe allowlist resolver replaces raw `powershell.exe -Command Start-Process` — blocks arbitrary shells, UNC paths, traversal, metacharacters, and script executables by default.
- **Forced Critical Confirmations:** Sensitive actions (credentials, payments, closing apps, and opt-in admin tool launches) always trigger a topmost Win32 `MessageBoxW` confirmation defaulting to **No**, never auto-approved.
- **Secret Environment Stripping:** Child processes and spawned apps have API keys, tokens, and passwords stripped from their environment.
- **Password-Field Guard:** Password managers are hidden from captured frames, password values are never read, and UIA password fields fail closed on `IsPassword == true` and `E_ACCESSDENIED`.
- **Loopback Only:** Local Brain WebSocket binds to `127.0.0.1` with a 256-bit mutual HMAC owner token.
- **Verified CI Builds:** Prebuilt unverified `.exe` binaries are not committed; release binaries are compiled cleanly on `windows-latest` with SHA-256 checksums.

Report security issues privately; see [SECURITY.md](SECURITY.md).

---

## License & Attribution

MIT License. See [LICENSE](LICENSE).

**Anwin Fall** is built and customized for Windows 11 under the MIT license, originally derived from [`walidboulanouar/freefall`](https://github.com/walidboulanouar/freefall).

*(Note: internal package/binary/state names such as `freefall`, `freefall-windows.exe`, and `%LOCALAPPDATA%\Freefall` are intentionally kept so settings, encrypted keys, learned memories, and tests remain compatible.)*

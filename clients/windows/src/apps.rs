//! Safe, shell-free app & folder resolution for `open "Name"` on Windows.
//!
//! Security rules:
//! - Never invoke `powershell.exe -Command` or `cmd.exe /c` with LLM-supplied input.
//! - Reject UNC paths (`\\server\share`, `//server/share`), parent traversal (`..`),
//!   control characters, and shell metacharacters.
//! - Do not allow unprompted launching of shells (`cmd`, `powershell`, `pwsh`, `wt`)
//!   from the default allowlist.
//! - For arbitrary existing local paths, allow folders and safe documents only —
//!   never executables, scripts, shortcuts, or installers.
//! - Strip secret/token environment variables before spawning any third-party app.

use std::path::{Component, Path, PathBuf};

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum OpenTarget {
    /// Open an existing local folder or safe document directly via `explorer.exe`.
    ExplorerPath(PathBuf),
    /// Open an allowlisted Windows shell URI (`ms-settings:`, etc.) via `explorer.exe`.
    Uri(&'static str),
    /// Launch an allowlisted executable directly (no shell parsing).
    Program(&'static str),
    /// Try allowlisted fixed installation paths in order.
    Candidates(&'static [&'static str]),
    /// Allowlisted Windows admin/system console (`--allow-system-tools` only).
    /// Callers MUST obtain explicit user confirmation before launching.
    AdminProgram(&'static str),
}

/// File extensions that must never be launched directly from an arbitrary path.
const BLOCKED_EXTENSIONS: &[&str] = &[
    "exe", "com", "bat", "cmd", "ps1", "psm1", "psd1", "vbs", "vbe", "js", "jse", "wsf", "wsh", "hta", "msi", "msp",
    "mst", "scr", "pif", "lnk", "reg", "dll", "cpl", "jar", "py", "pyw", "sh", "scf", "url", "msc", "chm", "inf",
];

/// Characters forbidden in any `open` target name or path.
const FORBIDDEN_CHARS: &[char] = &[
    '\0', '\r', '\n', '\t', '&', '|', ';', '`', '$', '<', '>', '"', '\'', '(', ')', '@', '%',
];

/// Explicit environment variable names stripped when launching external apps.
const SECRET_ENV_EXACT: &[&str] = &[
    "FREEFALL_OWNER_TOKEN",
    "FREEFALL_OWNER_BRAIN",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "CLAUDE_API_KEY",
    "OPENROUTER_API_KEY",
    "DEEPSEEK_API_KEY",
    "GROQ_API_KEY",
    "AI_GATEWAY_API_KEY",
    "DASHSCOPE_API_KEY",
    "TYPESAFE_API_KEY",
    "DEEPGRAM_API_KEY",
    "OLLAMA_API_KEY",
    "FREEFALL_DEXTER_KEY",
    "OPENAI_COMPATIBLE_API_KEY",
];

/// Suffixes that mark an environment variable as holding a secret/credential.
const SECRET_ENV_SUFFIXES: &[&str] = &["_API_KEY", "_KEY", "_TOKEN", "_SECRET", "_PASSWORD"];

/// Returns true when an environment variable should be stripped from child apps.
pub fn is_secret_env(name: &str) -> bool {
    let upper = name.to_ascii_uppercase();
    if SECRET_ENV_EXACT.iter().any(|k| *k == upper) {
        return true;
    }
    SECRET_ENV_SUFFIXES.iter().any(|s| upper.ends_with(s))
}

fn is_unc_like(s: &str) -> bool {
    s.starts_with(r"\\") || s.starts_with("//") || s.starts_with(r"\??\")
}

fn has_parent_traversal(raw: &str, path: &Path) -> bool {
    raw.split(['/', '\\']).any(|seg| seg == "..") || path.components().any(|c| matches!(c, Component::ParentDir))
}

fn has_blocked_extension(path: &Path) -> bool {
    path.extension().and_then(|e| e.to_str()).is_some_and(|ext| {
        let low = ext.to_ascii_lowercase();
        BLOCKED_EXTENSIONS.contains(&low.as_str())
    })
}

/// Resolve an `open "Name"` request safely without invoking a shell.
/// `user_profile` is passed explicitly so the resolver is unit-testable on any OS.
pub fn resolve_open_target(
    raw: &str,
    user_profile: Option<&Path>,
    exists_fn: &dyn Fn(&Path) -> bool,
) -> Result<OpenTarget, String> {
    resolve_open_target_with_admin(raw, user_profile, exists_fn, false)
}

/// Same as [`resolve_open_target`], plus an explicit opt-in allowlist of Windows
/// system/admin consoles (`.msc`, `.cpl`, `regedit`, `powershell`, `cmd`, `wt`)
/// when `allow_system_tools` is true. Every `AdminProgram` returned MUST be
/// confirmed interactively by the user before spawning.
pub fn resolve_open_target_with_admin(
    raw: &str,
    user_profile: Option<&Path>,
    exists_fn: &dyn Fn(&Path) -> bool,
    allow_system_tools: bool,
) -> Result<OpenTarget, String> {
    let trimmed = raw.trim();
    if trimmed.is_empty()
        || trimmed.len() > 260
        || trimmed.chars().any(|c| c.is_control() || FORBIDDEN_CHARS.contains(&c))
    {
        return Err("bad_command: invalid app name".into());
    }
    if is_unc_like(trimmed) {
        return Err("bad_command: UNC/network paths are refused".into());
    }

    let key = trimmed.to_ascii_lowercase();
    let key = key.strip_suffix(".exe").unwrap_or(&key);

    // 1. Known user folders.
    if let Some(sub) = match key {
        "desktop" => Some("Desktop"),
        "downloads" | "download" => Some("Downloads"),
        "documents" | "document" | "docs" => Some("Documents"),
        "pictures" | "photos folder" => Some("Pictures"),
        "music" => Some("Music"),
        "videos" | "video" => Some("Videos"),
        "home" | "user" => Some(""),
        _ => None,
    } {
        let Some(home) = user_profile else {
            return Err("open failed: USERPROFILE is not set".into());
        };
        let target = if sub.is_empty() {
            home.to_path_buf()
        } else {
            home.join(sub)
        };
        return Ok(OpenTarget::ExplorerPath(target));
    }

    // 2. Allowlisted Windows shell URIs.
    if let Some(uri) = match key {
        "settings" => Some("ms-settings:"),
        "store" | "microsoft store" => Some("ms-windows-store:"),
        "photos" => Some("ms-photos:"),
        "camera" => Some("microsoft.windows.camera:"),
        "clock" | "alarms" => Some("ms-clock:"),
        _ => None,
    } {
        return Ok(OpenTarget::Uri(uri));
    }

    // 3. Explicit allowlist of safe GUI desktop apps.
    if let Some(candidates) = match key {
        "chrome" | "google chrome" => Some(
            &[
                "chrome.exe",
                r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            ][..],
        ),
        "edge" | "microsoft edge" => Some(
            &[
                "msedge.exe",
                r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            ][..],
        ),
        "firefox" => Some(
            &[
                "firefox.exe",
                r"C:\Program Files\Mozilla Firefox\firefox.exe",
                r"C:\Program Files (x86)\Mozilla Firefox\firefox.exe",
            ][..],
        ),
        "brave" => Some(
            &[
                "brave.exe",
                r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
            ][..],
        ),
        _ => None,
    } {
        return Ok(OpenTarget::Candidates(candidates));
    }

    if let Some(program) = match key {
        "notepad" => Some("notepad.exe"),
        "paint" | "mspaint" => Some("mspaint.exe"),
        "calculator" | "calc" => Some("calc.exe"),
        "explorer" | "file explorer" | "files" => Some("explorer.exe"),
        "wordpad" | "write" => Some("write.exe"),
        "task manager" | "taskmgr" => Some("taskmgr.exe"),
        "control panel" | "control" => Some("control.exe"),
        "snipping tool" | "snip" => Some("snippingtool.exe"),
        "vscode" | "vs code" | "visual studio code" | "code" => Some("code.cmd"),
        _ => None,
    } {
        return Ok(OpenTarget::Program(program));
    }

    // 3b. Opt-in allowlist of Windows administrative & system settings tools.
    if allow_system_tools
        && let Some(admin_program) = match key {
            "powershell" => Some("powershell.exe"),
            "cmd" | "command prompt" => Some("cmd.exe"),
            "terminal" | "windows terminal" => Some("wt.exe"),
            "regedit" | "registry editor" => Some("regedit.exe"),
            "msconfig" | "system configuration" => Some("msconfig.exe"),
            "services" | "services.msc" => Some("services.msc"),
            "device manager" | "devmgmt" | "devmgmt.msc" => Some("devmgmt.msc"),
            "event viewer" | "eventvwr" | "eventvwr.msc" => Some("eventvwr.msc"),
            "disk management" | "diskmgmt" | "diskmgmt.msc" => Some("diskmgmt.msc"),
            "computer management" | "compmgmt" | "compmgmt.msc" => Some("compmgmt.msc"),
            "group policy" | "gpedit" | "gpedit.msc" => Some("gpedit.msc"),
            "local security policy" | "secpol" | "secpol.msc" => Some("secpol.msc"),
            "firewall" | "windows firewall" | "wf.msc" => Some("wf.msc"),
            "network connections" | "ncpa" | "ncpa.cpl" => Some("ncpa.cpl"),
            "system properties" | "sysdm" | "sysdm.cpl" => Some("sysdm.cpl"),
            "programs" | "programs and features" | "appwiz" | "appwiz.cpl" => Some("appwiz.cpl"),
            "power options" | "powercfg" | "powercfg.cpl" => Some("powercfg.cpl"),
            "sound settings" | "mmsys" | "mmsys.cpl" => Some("mmsys.cpl"),
            _ => None,
        }
    {
        return Ok(OpenTarget::AdminProgram(admin_program));
    }

    // 4. Reject arbitrary URI schemes (e.g. file:, javascript:, ms-msdt:, etc.).
    // Windows drive paths like `C:\...` have a single ASCII letter before `:`.
    if let Some(colon) = trimmed.find(':') {
        let before = &trimmed[..colon];
        let is_drive_prefix = before.len() == 1 && before.as_bytes()[0].is_ascii_alphabetic();
        if !is_drive_prefix {
            return Err("bad_command: unallowlisted URI scheme".into());
        }
    }

    // 5. Existing local folder or safe document path (no traversal, no scripts/executables).
    let as_path = Path::new(trimmed);
    if has_parent_traversal(trimmed, as_path) {
        return Err("bad_command: path traversal is refused".into());
    }
    if has_blocked_extension(as_path) {
        return Err("bad_command: refusing to launch executable or script file directly".into());
    }
    if exists_fn(as_path) {
        return Ok(OpenTarget::ExplorerPath(as_path.to_path_buf()));
    }

    Err(format!(
        "bad_command: app {trimmed:?} is not in the safe allowlist (no shell fallback)"
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn never_exists(_: &Path) -> bool {
        false
    }

    fn always_exists(_: &Path) -> bool {
        true
    }

    #[test]
    fn allowlisted_gui_apps_resolve_without_shell() {
        assert_eq!(
            resolve_open_target("Notepad", None, &never_exists),
            Ok(OpenTarget::Program("notepad.exe"))
        );
        assert_eq!(
            resolve_open_target("calc.exe", None, &never_exists),
            Ok(OpenTarget::Program("calc.exe"))
        );
        assert_eq!(
            resolve_open_target("settings", None, &never_exists),
            Ok(OpenTarget::Uri("ms-settings:"))
        );
        assert!(matches!(
            resolve_open_target("edge", None, &never_exists),
            Ok(OpenTarget::Candidates(_))
        ));
    }

    #[test]
    fn shells_and_arbitrary_names_are_refused() {
        for bad in [
            "powershell",
            "powershell.exe",
            "pwsh",
            "cmd",
            "cmd.exe",
            "terminal",
            "notepad -ArgumentList calc",
            "foo.exe -Verb RunAs",
            "calc & whoami",
            "$(whoami)",
            "file:///C:/Windows/System32/calc.exe",
            "ms-msdt:/id PCWDiagnostic",
            r"\\attacker\share\file.txt",
            "//attacker/share/file.txt",
            r"C:\TestHome\..\..\Windows\System32\evil.txt",
            "unknown-binary",
        ] {
            assert!(
                resolve_open_target(bad, None, &never_exists).is_err(),
                "expected refusal for {bad:?}"
            );
        }
    }

    #[test]
    fn arbitrary_executable_and_script_paths_are_refused_even_if_present() {
        for bad in [
            r"C:\Temp\payload.exe",
            r"C:\Temp\script.ps1",
            r"C:\Temp\run.bat",
            r"C:\Temp\helper.cmd",
            r"C:\Temp\evil.vbs",
            r"C:\Temp\shortcut.lnk",
            r"C:\Temp\page.hta",
            r"C:\TestHome\..\..\Windows\System32\notes.txt",
        ] {
            assert!(
                resolve_open_target(bad, None, &always_exists).is_err(),
                "expected refusal for {bad:?}"
            );
        }
        assert_eq!(
            resolve_open_target(r"C:\Temp\notes.txt", None, &always_exists),
            Ok(OpenTarget::ExplorerPath(PathBuf::from(r"C:\Temp\notes.txt")))
        );
    }

    #[test]
    fn known_user_folders_resolve_under_user_profile() {
        let home = Path::new(r"C:\TestHome");
        assert_eq!(
            resolve_open_target("Downloads", Some(home), &never_exists),
            Ok(OpenTarget::ExplorerPath(home.join("Downloads")))
        );
        assert_eq!(
            resolve_open_target("home", Some(home), &never_exists),
            Ok(OpenTarget::ExplorerPath(home.to_path_buf()))
        );
    }

    #[test]
    fn secret_env_filter_catches_tokens_and_api_keys() {
        assert!(is_secret_env("FREEFALL_OWNER_TOKEN"));
        assert!(is_secret_env("FREEFALL_OWNER_BRAIN"));
        assert!(is_secret_env("GEMINI_API_KEY"));
        assert!(is_secret_env("CUSTOM_SERVICE_SECRET"));
        assert!(is_secret_env("my_token"));
        assert!(!is_secret_env("PATH"));
        assert!(!is_secret_env("USERPROFILE"));
        assert!(!is_secret_env("SystemRoot"));
    }

    #[test]
    fn admin_tools_require_opt_in_and_still_block_injection() {
        for tool in [
            "powershell",
            "cmd",
            "terminal",
            "regedit",
            "services",
            "devmgmt.msc",
            "ncpa.cpl",
            "wf.msc",
        ] {
            assert!(
                resolve_open_target_with_admin(tool, None, &never_exists, false).is_err(),
                "{tool} must be refused without opt-in"
            );
            assert!(
                matches!(
                    resolve_open_target_with_admin(tool, None, &never_exists, true),
                    Ok(OpenTarget::AdminProgram(_))
                ),
                "{tool} should resolve as AdminProgram when opted in"
            );
        }
        // Injection/arbitrary commands stay refused even with allow_system_tools=true.
        for bad in [
            "powershell -Command whoami",
            "cmd /c dir",
            "regedit /s evil.reg",
            r"\\attacker\share\evil.msc",
            "unknown-admin-tool",
        ] {
            assert!(
                resolve_open_target_with_admin(bad, None, &never_exists, true).is_err(),
                "expected refusal for {bad:?} even with opt-in"
            );
        }
    }
}

"""Automatic GitHub updater for Anwin Fall on Windows 11.

Checks ``stark-industries-anwin/anwin-fall`` (``main`` branch + rolling
``windows-latest`` release) in the background over HTTPS, stages verified
updates automatically without modifying the running app, and applies them only
after the user approves installing and restarting.

Security invariants:
- HTTPS-only with a strict GitHub host allowlist on initial URLs and redirects.
- No cookies, no auth tokens, no ``shell=True`` subprocess calls.
- Size limits on every API response, zipball, and executable download.
- Strict SHA-256 verification before staging or installing ``freefall-windows.exe``.
- Zip-slip, symlink, and zip-bomb protection when extracting source archives.
- Protected local paths (``.git``, ``.venv``, ``.env``, ``bin``, DPAPI keys,
  saved settings) are never overwritten by source extraction.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

REPO_SLUG = "stark-industries-anwin/anwin-fall"
BRANCH = "main"
REPO_GIT_URL = f"https://github.com/{REPO_SLUG}.git"
COMMIT_API_URL = f"https://api.github.com/repos/{REPO_SLUG}/commits/{BRANCH}"
RELEASE_API_URL = f"https://api.github.com/repos/{REPO_SLUG}/releases/tags/windows-latest"
ZIPBALL_API_URL = f"https://api.github.com/repos/{REPO_SLUG}/zipball"
USER_AGENT = "Anwin-Fall-AutoUpdater"

BINARY_ASSET_NAME = "freefall-windows.exe"
SHA_ASSET_NAME = "freefall-windows.exe.sha256"

ALLOWED_HOSTS = frozenset(
    {
        "api.github.com",
        "github.com",
        "codeload.github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)

CHECK_INTERVAL_S = 15 * 60
MAX_JSON_BYTES = 1 * 1024 * 1024
MAX_SHA_BYTES = 4096
MAX_ZIP_BYTES = 150 * 1024 * 1024
MAX_EXE_BYTES = 100 * 1024 * 1024
MAX_EXTRACT_BYTES = 300 * 1024 * 1024
MAX_EXTRACT_FILES = 5000

_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SHA_LINE_RE = re.compile(r"([0-9a-fA-F]{64})")

PROTECTED_TOP_LEVEL = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "python",
        "bin",
        ".env",
        ".installed_sha",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        "gui_settings.json",
        "api_key.dpapi",
    }
)


class UpdaterError(RuntimeError):
    """User-facing error raised when checking, downloading, or applying an update fails."""


@dataclass
class UpdateInfo:
    """Verified update staged on disk and ready for user confirmation."""

    sha: str
    short_sha: str
    message: str
    stage_dir: Path
    source_zip: Path | None = None
    binary_path: Path | None = None
    binary_sha256: str | None = None
    has_git_update: bool = False
    has_binary_update: bool = False

    @property
    def summary_line(self) -> str:
        parts = []
        if self.has_git_update or self.source_zip is not None:
            parts.append("app files")
        if self.has_binary_update and self.binary_path is not None:
            parts.append("freefall-windows.exe")
        what = " + ".join(parts) if parts else "update"
        return f"{self.short_sha} ({what}) — {self.message}"


def is_valid_sha(value: str) -> bool:
    return bool(_SHA40_RE.match((value or "").strip().lower()))


def is_valid_sha256(value: str) -> bool:
    return bool(_SHA256_RE.match((value or "").strip().lower()))


def parse_sha256_text(text: str) -> str | None:
    """Extract a lowercase 64-hex SHA-256 digest from a .sha256 checksum file."""
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        match = _SHA_LINE_RE.search(line)
        if match:
            return match.group(1).lower()
    return None


def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def validate_https_github_url(url: str) -> None:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in ALLOWED_HOSTS:
        raise UpdaterError(f"Refused non-GitHub or insecure update URL: {parsed.scheme}://{host or '?'}")


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_https_github_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_SafeRedirectHandler())


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass  # Best-effort cleanup of failed temp write.
        raise
    os.replace(tmp, path)


def _http_get_bytes(
    url: str,
    *,
    max_bytes: int,
    accept: str = "application/vnd.github+json",
    etag: str | None = None,
    timeout: float = 20.0,
) -> tuple[bytes | None, str | None, int]:
    """Perform a validated HTTPS GET to GitHub. Returns (body_or_none_on_304, new_etag, status)."""
    validate_https_github_url(url)
    headers = {
        "Accept": accept,
        "User-Agent": USER_AGENT,
    }
    if etag:
        headers["If-None-Match"] = etag
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with _opener().open(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            new_etag = resp.headers.get("ETag")
            total = 0
            chunks: list[bytes] = []
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise UpdaterError(f"Update response exceeded safety limit ({max_bytes} bytes).")
                chunks.append(chunk)
            return b"".join(chunks), new_etag, status
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            return None, etag, 304
        if exc.code == 404:
            return None, None, 404
        raise UpdaterError(f"GitHub update server returned HTTP {exc.code}.") from exc
    except urllib.error.URLError as exc:
        raise UpdaterError(f"Could not reach GitHub for updates: {exc.reason}") from exc


def _http_download_file(
    url: str,
    dest: Path,
    *,
    max_bytes: int,
    timeout: float = 120.0,
) -> Path:
    validate_https_github_url(url)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/octet-stream", "User-Agent": USER_AGENT},
        method="GET",
    )
    total = 0
    try:
        with _opener().open(req, timeout=timeout) as resp:
            with part.open("wb") as fh:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise UpdaterError(f"Downloaded update file exceeded safety limit ({max_bytes} bytes).")
                    fh.write(chunk)
        os.replace(part, dest)
        return dest
    except urllib.error.HTTPError as exc:
        part.unlink(missing_ok=True)
        raise UpdaterError(f"Failed downloading update asset (HTTP {exc.code}).") from exc
    except Exception:
        part.unlink(missing_ok=True)
        raise


def _git_creation_flags() -> int:
    return subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


def _run_git(repo_root: Path, args: list[str], *, timeout: float = 60.0) -> subprocess.CompletedProcess[str] | None:
    git_bin = shutil.which("git")
    if not git_bin:
        return None
    try:
        return subprocess.run(
            [git_bin, *args],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=_git_creation_flags(),
        )
    except Exception:
        return None  # Git may be missing or blocked on non-git installs.


def local_commit_sha(repo_root: Path, state_dir: Path) -> str | None:
    """Return the installed commit SHA from git HEAD, user marker, or installer .installed_sha."""
    if (repo_root / ".git").exists():
        res = _run_git(repo_root, ["rev-parse", "HEAD"], timeout=10.0)
        if res and res.returncode == 0:
            sha = res.stdout.strip().lower()
            if is_valid_sha(sha):
                return sha
    for marker in (state_dir / "installed_sha.txt", repo_root / ".installed_sha"):
        if marker.is_file():
            try:
                sha = marker.read_text(encoding="utf-8").strip().lower()
                if is_valid_sha(sha):
                    return sha
            except OSError:
                pass  # Missing or unreadable marker simply means unknown local SHA.
    return None


def is_clean_git_repo(repo_root: Path) -> bool:
    """True if repo_root is a git checkout with no tracked local modifications."""
    if not (repo_root / ".git").exists():
        return False
    res = _run_git(repo_root, ["status", "--porcelain", "-uno"], timeout=15.0)
    return bool(res and res.returncode == 0 and res.stdout.strip() == "")


def _is_protected_rel_path(rel_parts: tuple[str, ...]) -> bool:
    if not rel_parts:
        return True
    top = rel_parts[0]
    if top in PROTECTED_TOP_LEVEL:
        return True
    if top.startswith(".env.") and top != ".env.example":
        return True
    return False


def safe_extract_zip(zip_path: Path, target_dir: Path) -> list[str]:
    """Safely extract a GitHub source zipball into target_dir without touching protected files."""
    if not zipfile.is_zipfile(zip_path):
        raise UpdaterError("Downloaded source archive is damaged or not a valid ZIP file.")
    root_resolved = target_dir.resolve()
    extracted: list[str] = []
    total_bytes = 0

    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        if len(infos) > MAX_EXTRACT_FILES:
            raise UpdaterError("Source archive contains too many files and was refused.")
        for info in infos:
            raw_name = info.filename.replace("\\", "/")
            if not raw_name or raw_name.startswith("/"):
                raise UpdaterError("Source archive contains an unsafe absolute path.")
            parts = [p for p in raw_name.split("/") if p]
            if not parts or any(p == ".." for p in parts):
                raise UpdaterError("Source archive contains a path traversal entry.")
            # Reject symlinks inside zip archives.
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise UpdaterError("Source archive contains a symlink and was refused.")
            # Strip GitHub's single top-level wrapper folder (owner-repo-<sha>/).
            rel_parts = tuple(parts[1:])
            if not rel_parts or _is_protected_rel_path(rel_parts):
                continue
            if info.is_dir():
                continue
            total_bytes += info.file_size
            if total_bytes > MAX_EXTRACT_BYTES:
                raise UpdaterError("Source archive exceeds maximum extracted size limit.")
            dest = (target_dir.joinpath(*rel_parts)).resolve()
            if not dest.is_relative_to(root_resolved):
                raise UpdaterError("Source archive entry escapes installation directory.")
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, dest.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            extracted.append("/".join(rel_parts))
    return extracted


def _cleanup_old_staged(staged_root: Path, keep_sha: str) -> None:
    if not staged_root.is_dir():
        return
    for entry in staged_root.iterdir():
        if entry.name == keep_sha:
            continue
        try:
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
        except OSError:
            pass  # Old staging cleanup is best-effort.


def _find_release_binary(timeout: float = 20.0) -> tuple[str | None, str | None]:
    """Check rolling windows-latest release for freefall-windows.exe and its .sha256 URL."""
    body, _etag, status = _http_get_bytes(RELEASE_API_URL, max_bytes=MAX_JSON_BYTES, timeout=timeout)
    if status != 200 or not body:
        return None, None
    try:
        data = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None, None
    exe_url: str | None = None
    sha_url: str | None = None
    for asset in data.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        name = asset.get("name")
        url = asset.get("browser_download_url")
        if not isinstance(url, str):
            continue
        if name == BINARY_ASSET_NAME:
            exe_url = url
        elif name == SHA_ASSET_NAME:
            sha_url = url
    return exe_url, sha_url


def check_and_stage_update(
    repo_root: Path,
    state_dir: Path,
    current_exe: Path | None,
    *,
    etag: str | None = None,
    timeout: float = 20.0,
    progress_cb: Callable[[str], None] | None = None,
) -> tuple[UpdateInfo | None, str | None, str]:
    """Check GitHub for newer source or binary builds and stage them automatically.

    Returns ``(update_info_or_none, new_etag, status_code)`` where ``status_code``
    is ``"update_ready"``, ``"up_to_date"``, or raises :class:`UpdaterError`.
    """

    def notify(msg: str) -> None:
        if progress_cb is not None:
            progress_cb(msg)

    raw_commit, new_etag, status = _http_get_bytes(
        COMMIT_API_URL,
        max_bytes=MAX_JSON_BYTES,
        etag=etag,
        timeout=timeout,
    )
    if status == 304:
        return None, etag, "up_to_date"
    if status != 200 or not raw_commit:
        raise UpdaterError("Could not read latest commit metadata from GitHub.")
    try:
        commit_data = json.loads(raw_commit.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise UpdaterError("GitHub returned malformed commit metadata.") from exc

    remote_sha = str(commit_data.get("sha") or "").strip().lower()
    if not is_valid_sha(remote_sha):
        raise UpdaterError("GitHub returned an invalid commit SHA.")
    short_sha = remote_sha[:7]
    raw_msg = str((commit_data.get("commit") or {}).get("message") or "").splitlines()
    commit_msg = (raw_msg[0].strip() if raw_msg else "New update available")[:120]

    local_sha = local_commit_sha(repo_root, state_dir)
    needs_source = local_sha != remote_sha

    # Check optional rolling Windows binary release.
    exe_url: str | None = None
    expected_sha256: str | None = None
    needs_binary = False
    try:
        cand_exe_url, cand_sha_url = _find_release_binary(timeout=timeout)
        if cand_exe_url and cand_sha_url:
            sha_bytes, _s_etag, sha_status = _http_get_bytes(
                cand_sha_url,
                max_bytes=MAX_SHA_BYTES,
                accept="application/octet-stream",
                timeout=timeout,
            )
            if sha_status == 200 and sha_bytes:
                parsed_hash = parse_sha256_text(sha_bytes.decode("utf-8", errors="replace"))
                if parsed_hash and is_valid_sha256(parsed_hash):
                    local_hash = compute_sha256(current_exe) if (current_exe and current_exe.is_file()) else None
                    if local_hash != parsed_hash:
                        exe_url = cand_exe_url
                        expected_sha256 = parsed_hash
                        needs_binary = True
    except UpdaterError:
        pass  # Binary release check is optional; source updates still proceed.

    if not needs_source and not needs_binary:
        return None, new_etag, "up_to_date"

    staged_root = state_dir / "staged"
    stage_dir = staged_root / remote_sha
    stage_dir.mkdir(parents=True, exist_ok=True)
    _cleanup_old_staged(staged_root, remote_sha)

    info = UpdateInfo(
        sha=remote_sha,
        short_sha=short_sha,
        message=commit_msg,
        stage_dir=stage_dir,
        binary_sha256=expected_sha256,
    )

    if needs_source:
        notify(f"Downloading update {short_sha} from GitHub...")
        fetched_via_git = False
        if is_clean_git_repo(repo_root):
            res = _run_git(repo_root, ["fetch", "--no-tags", REPO_GIT_URL, BRANCH], timeout=90.0)
            if res and res.returncode == 0:
                fetch_head = _run_git(repo_root, ["rev-parse", "FETCH_HEAD"], timeout=10.0)
                if fetch_head and fetch_head.returncode == 0:
                    if fetch_head.stdout.strip().lower() == remote_sha:
                        info.has_git_update = True
                        fetched_via_git = True
        if not fetched_via_git:
            zip_dest = stage_dir / "source.zip"
            if not zip_dest.is_file() or not zipfile.is_zipfile(zip_dest):
                _http_download_file(f"{ZIPBALL_API_URL}/{remote_sha}", zip_dest, max_bytes=MAX_ZIP_BYTES)
            if not zipfile.is_zipfile(zip_dest):
                zip_dest.unlink(missing_ok=True)
                raise UpdaterError("Downloaded source archive failed integrity check.")
            info.source_zip = zip_dest

    if needs_binary and exe_url and expected_sha256:
        notify(f"Downloading verified {BINARY_ASSET_NAME} update...")
        exe_dest = stage_dir / BINARY_ASSET_NAME
        if exe_dest.is_file() and compute_sha256(exe_dest) == expected_sha256:
            info.binary_path = exe_dest
            info.has_binary_update = True
        else:
            _http_download_file(exe_url, exe_dest, max_bytes=MAX_EXE_BYTES)
            actual = compute_sha256(exe_dest)
            if actual != expected_sha256:
                exe_dest.unlink(missing_ok=True)
                raise UpdaterError("Downloaded freefall-windows.exe failed SHA-256 verification and was refused.")
            info.binary_path = exe_dest
            info.has_binary_update = True

    _atomic_write_text(
        stage_dir / "manifest.json",
        json.dumps(
            {
                "sha": info.sha,
                "short_sha": info.short_sha,
                "message": info.message,
                "binary_sha256": info.binary_sha256,
                "has_git_update": info.has_git_update,
                "has_binary_update": info.has_binary_update,
            },
            indent=2,
        ),
    )
    return info, new_etag, "update_ready"


def _write_windows_swap_script(
    script_path: Path,
    *,
    wait_pid: int,
    staged_exe: Path,
    target_exe: Path,
    relaunch_exe: str,
    relaunch_args: list[str],
    repo_root: Path,
    relaunch_admin: bool,
) -> None:
    def ps_quote(val: str) -> str:
        return "'" + val.replace("'", "''") + "'"

    arg_list = ", ".join(ps_quote(a) for a in relaunch_args)
    verb_part = " -Verb RunAs" if relaunch_admin else ""
    lines = [
        "$ErrorActionPreference = 'SilentlyContinue'",
        f"try {{ Wait-Process -Id {int(wait_pid)} -Timeout 20 }} catch {{}}",
        "Start-Sleep -Milliseconds 500",
        f"New-Item -ItemType Directory -Force -Path {ps_quote(str(target_exe.parent))} | Out-Null",
        "for ($i = 0; $i -lt 10; $i++) {",
        f"  Copy-Item -Force -Path {ps_quote(str(staged_exe))} -Destination {ps_quote(str(target_exe))}",
        "  if ($?) { break }",
        "  Start-Sleep -Milliseconds 400",
        "}",
        (
            f"Start-Process -FilePath {ps_quote(relaunch_exe)} -ArgumentList @({arg_list})"
            f" -WorkingDirectory {ps_quote(str(repo_root))}{verb_part}"
        ),
    ]
    _atomic_write_text(script_path, "\r\n".join(lines) + "\r\n")


def _relaunch_app(repo_root: Path, *, relaunch_admin: bool) -> None:
    if sys.platform == "win32":
        if relaunch_admin:
            launcher = repo_root / "Launch Anwin Fall GUI (Admin).cmd"
            if launcher.is_file():
                os.startfile(str(launcher))  # noqa: S606 - trusted local launcher script
                return
        subprocess.Popen(
            [sys.executable, "-m", "freefall.windows_gui"],
            cwd=repo_root,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS,
        )
    else:
        subprocess.Popen([sys.executable, "-m", "freefall.windows_gui"], cwd=repo_root, start_new_session=True)


def apply_update_and_relaunch(
    info: UpdateInfo,
    repo_root: Path,
    state_dir: Path,
    *,
    relaunch_admin: bool = False,
) -> tuple[bool, str]:
    """Apply a staged verified update and restart Anwin Fall.

    Returns ``(should_exit_now, status_message)``.
    """
    # 1. Verify binary integrity again before modifying anything.
    if info.has_binary_update and info.binary_path is not None:
        if not info.binary_path.is_file():
            raise UpdaterError("Staged binary file is missing.")
        if not info.binary_sha256 or compute_sha256(info.binary_path) != info.binary_sha256:
            raise UpdaterError("Staged binary failed SHA-256 verification before install.")

    # 2. Apply source update.
    if info.has_git_update:
        merge_res = _run_git(repo_root, ["merge", "--ff-only", "FETCH_HEAD"], timeout=60.0)
        if not merge_res or merge_res.returncode != 0:
            if info.source_zip is not None and info.source_zip.is_file():
                safe_extract_zip(info.source_zip, repo_root)
            else:
                detail = (merge_res.stderr.strip() if merge_res else "git failed")[:200]
                raise UpdaterError(
                    f"Could not fast-forward git repo ({detail}). Close conflicting edits or update manually."
                )
    elif info.source_zip is not None and info.source_zip.is_file():
        safe_extract_zip(info.source_zip, repo_root)

    _atomic_write_text(state_dir / "installed_sha.txt", info.sha + "\n")

    # 3. Apply binary update (direct atomic replace, or deferred swap script if locked on Windows).
    deferred_swap = False
    if info.has_binary_update and info.binary_path is not None:
        target_exe = repo_root / "bin" / BINARY_ASSET_NAME
        target_exe.parent.mkdir(parents=True, exist_ok=True)
        tmp_exe = target_exe.with_suffix(".exe.new")
        try:
            shutil.copy2(info.binary_path, tmp_exe)
            os.replace(tmp_exe, target_exe)
        except OSError as exc:
            try:
                tmp_exe.unlink(missing_ok=True)
            except OSError:
                pass  # Temp binary cleanup is best-effort.
            if sys.platform != "win32":
                raise UpdaterError(f"Could not replace {target_exe}.") from exc
            swap_script = state_dir / "finish_update.ps1"
            _write_windows_swap_script(
                swap_script,
                wait_pid=os.getpid(),
                staged_exe=info.binary_path,
                target_exe=target_exe,
                relaunch_exe=sys.executable,
                relaunch_args=["-m", "freefall.windows_gui"],
                repo_root=repo_root,
                relaunch_admin=relaunch_admin,
            )
            subprocess.Popen(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(swap_script)],
                cwd=repo_root,
                creationflags=subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS,
            )
            deferred_swap = True

    if not deferred_swap:
        _relaunch_app(repo_root, relaunch_admin=relaunch_admin)

    return True, f"Updated to {info.short_sha}. Restarting Anwin Fall..."

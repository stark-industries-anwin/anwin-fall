"""Unit tests for the automatic GitHub updater (src/freefall/windows_updater.py)."""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path
from unittest import mock

import pytest

from freefall import windows_updater as wu


def _make_zip(path: Path, entries: list[tuple[str, bytes, int | None]]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data, mode in entries:
            info = zipfile.ZipInfo(name)
            if mode is not None:
                info.external_attr = mode << 16
            zf.writestr(info, data)
    return path


def test_validate_https_github_url_allowlist() -> None:
    wu.validate_https_github_url("https://api.github.com/repos/stark-industries-anwin/anwin-fall/commits/main")
    wu.validate_https_github_url("https://github.com/stark-industries-anwin/anwin-fall/releases/download/tag/a.exe")
    wu.validate_https_github_url("https://codeload.github.com/stark-industries-anwin/anwin-fall/zip/abc")
    wu.validate_https_github_url("https://objects.githubusercontent.com/file")
    wu.validate_https_github_url("https://release-assets.githubusercontent.com/file")

    with pytest.raises(wu.UpdaterError):
        wu.validate_https_github_url("http://api.github.com/repos/stark-industries-anwin/anwin-fall/commits/main")
    with pytest.raises(wu.UpdaterError):
        wu.validate_https_github_url("https://evil.example.com/payload.exe")
    with pytest.raises(wu.UpdaterError):
        wu.validate_https_github_url("https://github.com.evil.example/payload.exe")


def test_sha_helpers_and_parser() -> None:
    good40 = "a" * 40
    assert wu.is_valid_sha(good40)
    assert not wu.is_valid_sha("abc123")
    assert not wu.is_valid_sha("z" * 40)

    good64 = "0123456789abcdef" * 4
    assert wu.is_valid_sha256(good64)
    assert not wu.is_valid_sha256("xyz")

    parsed = wu.parse_sha256_text(f"{good64.upper()}  freefall-windows.exe\n")
    assert parsed == good64
    assert wu.parse_sha256_text("no hash here") is None


def test_safe_extract_zip_preserves_protected_and_updates_app(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".env").write_text("SECRET=keepme", encoding="utf-8")
    (repo / "bin").mkdir()
    (repo / "bin" / "freefall-windows.exe").write_bytes(b"KEEP_BIN")
    (repo / ".venv").mkdir()
    (repo / ".venv" / "pyvenv.cfg").write_text("keep", encoding="utf-8")

    zpath = _make_zip(
        tmp_path / "update.zip",
        [
            ("owner-anwin-fall-abc/src/freefall/hello.py", b"print('updated')\n", None),
            ("owner-anwin-fall-abc/.env.example", b"EXAMPLE=1\n", None),
            ("owner-anwin-fall-abc/.env", b"OVERWRITE=bad\n", None),
            ("owner-anwin-fall-abc/.env.local", b"OVERWRITE=bad\n", None),
            ("owner-anwin-fall-abc/bin/freefall-windows.exe", b"BAD_BIN", None),
            ("owner-anwin-fall-abc/.venv/pyvenv.cfg", b"bad", None),
            ("owner-anwin-fall-abc/.git/config", b"bad", None),
        ],
    )

    extracted = wu.safe_extract_zip(zpath, repo)
    assert extracted == ["src/freefall/hello.py", ".env.example"]
    assert (repo / "src" / "freefall" / "hello.py").read_text(encoding="utf-8") == "print('updated')\n"
    assert (repo / ".env.example").read_text(encoding="utf-8") == "EXAMPLE=1\n"
    assert (repo / ".env").read_text(encoding="utf-8") == "SECRET=keepme"
    assert not (repo / ".env.local").exists()
    assert (repo / "bin" / "freefall-windows.exe").read_bytes() == b"KEEP_BIN"
    assert (repo / ".venv" / "pyvenv.cfg").read_text(encoding="utf-8") == "keep"
    assert not (repo / ".git").exists()


def test_safe_extract_zip_rejects_traversal_and_symlinks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    bad_trav = _make_zip(tmp_path / "trav.zip", [("wrap/../../escape.txt", b"x", None)])
    with pytest.raises(wu.UpdaterError):
        wu.safe_extract_zip(bad_trav, repo)

    bad_abs = _make_zip(tmp_path / "abs.zip", [("/etc/passwd", b"x", None)])
    with pytest.raises(wu.UpdaterError):
        wu.safe_extract_zip(bad_abs, repo)

    bad_link = _make_zip(tmp_path / "link.zip", [("wrap/sym", b"/etc/passwd", 0o120777)])
    with pytest.raises(wu.UpdaterError):
        wu.safe_extract_zip(bad_link, repo)


def test_check_and_stage_handles_304_not_modified(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    state = tmp_path / "state"
    with mock.patch.object(wu, "_http_get_bytes", return_value=(None, '"etag-1"', 304)):
        info, etag, status = wu.check_and_stage_update(repo, state, None, etag='"etag-1"')
    assert info is None
    assert etag == '"etag-1"'
    assert status == "up_to_date"


def test_check_and_stage_refuses_bad_binary_sha256(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    remote_sha = "b" * 40
    (state / "installed_sha.txt").write_text(remote_sha + "\n", encoding="utf-8")

    commit_body = json.dumps({"sha": remote_sha, "commit": {"message": "test commit"}}).encode("utf-8")
    expected_hash = hashlib.sha256(b"GOOD_EXE").hexdigest()
    release_body = json.dumps(
        {
            "assets": [
                {
                    "name": wu.BINARY_ASSET_NAME,
                    "browser_download_url": "https://github.com/stark-industries-anwin/anwin-fall/releases/download/windows-latest/freefall-windows.exe",
                },
                {
                    "name": wu.SHA_ASSET_NAME,
                    "browser_download_url": "https://github.com/stark-industries-anwin/anwin-fall/releases/download/windows-latest/freefall-windows.exe.sha256",
                },
            ]
        }
    ).encode("utf-8")
    sha_body = f"{expected_hash}  freefall-windows.exe\n".encode("utf-8")

    def fake_get(url: str, **_kwargs):
        if url == wu.COMMIT_API_URL:
            return commit_body, '"e2"', 200
        if url == wu.RELEASE_API_URL:
            return release_body, None, 200
        return sha_body, None, 200

    def fake_download(_url: str, dest: Path, **_kwargs) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"TAMPERED_EXE")
        return dest

    with (
        mock.patch.object(wu, "_http_get_bytes", side_effect=fake_get),
        mock.patch.object(wu, "_http_download_file", side_effect=fake_download),
    ):
        with pytest.raises(wu.UpdaterError, match="SHA-256"):
            wu.check_and_stage_update(repo, state, None)
    assert not (state / "staged" / remote_sha / wu.BINARY_ASSET_NAME).exists()


def test_check_and_stage_downloads_verified_binary_and_zip(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    state = tmp_path / "state"
    remote_sha = "c" * 40
    exe_bytes = b"VERIFIED_EXE"
    exe_hash = hashlib.sha256(exe_bytes).hexdigest()

    commit_body = json.dumps({"sha": remote_sha, "commit": {"message": "feat: cool update\nextra line"}}).encode(
        "utf-8"
    )
    release_body = json.dumps(
        {
            "assets": [
                {
                    "name": wu.BINARY_ASSET_NAME,
                    "browser_download_url": "https://github.com/stark-industries-anwin/anwin-fall/releases/download/windows-latest/freefall-windows.exe",
                },
                {
                    "name": wu.SHA_ASSET_NAME,
                    "browser_download_url": "https://github.com/stark-industries-anwin/anwin-fall/releases/download/windows-latest/freefall-windows.exe.sha256",
                },
            ]
        }
    ).encode("utf-8")
    sha_body = f"{exe_hash}  freefall-windows.exe\n".encode("utf-8")

    def fake_get(url: str, **_kwargs):
        if url == wu.COMMIT_API_URL:
            return commit_body, '"e3"', 200
        if url == wu.RELEASE_API_URL:
            return release_body, None, 200
        return sha_body, None, 200

    def fake_download(url: str, dest: Path, **_kwargs) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if url.endswith(".exe"):
            dest.write_bytes(exe_bytes)
        else:
            _make_zip(dest, [("wrap/src/freefall/new.py", b"x = 1\n", None)])
        return dest

    with (
        mock.patch.object(wu, "_http_get_bytes", side_effect=fake_get),
        mock.patch.object(wu, "_http_download_file", side_effect=fake_download),
    ):
        info, new_etag, status = wu.check_and_stage_update(repo, state, None)

    assert status == "update_ready"
    assert new_etag == '"e3"'
    assert info is not None
    assert info.short_sha == "ccccccc"
    assert info.message == "feat: cool update"
    assert info.source_zip is not None and info.source_zip.is_file()
    assert info.binary_path is not None and info.binary_path.is_file()
    assert info.has_binary_update is True

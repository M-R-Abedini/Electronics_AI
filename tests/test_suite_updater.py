"""Offline tests for Electronics AI update notifier, Git updater, Package ZIP updater, and rollback.

SPDX-License-Identifier: MIT
"""
from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import suite_updater as updater


def _make_release_zip(dest: Path, version: str, *, extra_files: dict[str, bytes] | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("plugin.json", json.dumps({"name": "mcp-electronics-ai", "version": version}))
        zf.writestr("suite_stdio.py", f"# version {version}\n")
        zf.writestr("scripts/plugin_runtime.py", f"# runtime {version}\n")
        for name, data in (extra_files or {}).items():
            zf.writestr(name, data)
    raw = buf.getvalue()
    dest.write_bytes(raw)
    return raw


def test_semver_comparison_and_url_allowlist():
    assert updater.is_newer_version("2.1.0", "2.0.1") is True
    assert updater.is_newer_version("v2.1.0", "2.1.0-alpha.1") is True
    assert updater.is_newer_version("2.0.1", "2.1.0") is False
    assert updater.is_newer_version("2.1.0", "2.1.0") is False
    assert updater.is_newer_version("not-a-ver", "2.1.0") is False

    assert updater._validate_url("https://api.github.com/repos/M-R-Abedini/Electronics_AI/releases/latest")
    with pytest.raises(ValueError, match="non-allowlisted"):
        updater._validate_url("http://api.github.com/repos/M-R-Abedini/Electronics_AI/releases/latest")
    with pytest.raises(ValueError, match="non-allowlisted"):
        updater._validate_url("https://evil.example.com/payload.zip")


def test_update_notifier_cache_readonly_optout_and_stderr_notice(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("ELECTRONICS_AI_NO_UPDATE_CHECK", raising=False)
    data = tmp_path / "data"

    # Strictly read-only cache check creates zero files and makes zero calls.
    ro = updater.read_cached_update_status(data, "2.0.1")
    assert ro["status"] == "unchecked"
    assert not data.exists()

    calls: list[str] = []

    def fake_fetch(url: str, _timeout: float) -> bytes:
        calls.append(url)
        return json.dumps({
            "tag_name": "v2.2.0",
            "html_url": "https://github.com/M-R-Abedini/Electronics_AI/releases/tag/v2.2.0",
            "published_at": "2026-12-08T00:00:00Z",
            "assets": [],
        }).encode("utf-8")

    # First check fetches once and writes cache using a fresh epoch timestamp.
    now0 = time.time()
    res1 = updater.check_for_updates(data, "2.0.1", fetcher=fake_fetch, now=now0)
    assert res1["update_available"] is True
    assert res1["latest_tag"] == "v2.2.0"
    assert len(calls) == 1

    # Second check within 24h serves from cache with zero network calls.
    res2 = updater.check_for_updates(data, "2.0.1", fetcher=fake_fetch, now=now0 + 1000.0)
    assert res2["cached"] is True
    assert res2["update_available"] is True
    assert len(calls) == 1

    # Cached startup notice emits 1 line to stderr immediately without spawning a thread.
    buf = io.StringIO()
    th = updater.start_background_update_notice(data, "2.0.1", stream=buf)
    assert th is None
    assert "Update available: v2.0.1 -> v2.2.0" in buf.getvalue()

    # Stale cache spawns a non-blocking daemon thread that refreshes and emits stderr notice.
    buf_async = io.StringIO()
    (data / updater.CACHE_FILENAME).unlink()
    th_async = updater.start_background_update_notice(data, "2.0.1", stream=buf_async, fetcher=fake_fetch)
    assert th_async is not None
    th_async.join(timeout=5.0)
    assert "Update available: v2.0.1 -> v2.2.0" in buf_async.getvalue()
    assert len(calls) == 2

    # Opt-out env disables checks and startup banners completely.
    monkeypatch.setenv("ELECTRONICS_AI_NO_UPDATE_CHECK", "1")
    buf2 = io.StringIO()
    assert updater.start_background_update_notice(data, "2.0.1", stream=buf2) is None
    assert buf2.getvalue() == ""
    disabled = updater.check_for_updates(data, "2.0.1", fetcher=fake_fetch, now=now0 + 999999.0)
    assert disabled["status"] == "disabled"
    assert len(calls) == 2


def test_update_notifier_offline_degrades_gracefully(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("ELECTRONICS_AI_NO_UPDATE_CHECK", raising=False)

    def offline(_url: str, _timeout: float) -> bytes:
        raise OSError("network unreachable")

    res = updater.check_for_updates(tmp_path / "data", "2.1.0", fetcher=offline)
    assert res["status"] == "offline"
    assert res["update_available"] is False


def test_git_update_dry_run_dirty_guard_apply_and_rollback(tmp_path: Path):
    def git(cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "--bare", str(remote))

    seed = tmp_path / "seed"
    git(tmp_path, "clone", str(remote), str(seed))
    git(seed, "config", "user.email", "test@example.com")
    git(seed, "config", "user.name", "Tester")
    git(seed, "checkout", "-b", "main")
    (seed / "plugin.json").write_text(json.dumps({"version": "2.0.1"}), encoding="utf-8")
    git(seed, "add", "plugin.json")
    git(seed, "commit", "-m", "v2.0.1")
    git(seed, "push", "-u", "origin", "main")
    sha_old = git(seed, "rev-parse", "HEAD")

    local = tmp_path / "local"
    git(tmp_path, "clone", "-b", "main", str(remote), str(local))
    git(local, "config", "user.email", "test@example.com")
    git(local, "config", "user.name", "Tester")

    # Push a newer commit on origin/main.
    (seed / "plugin.json").write_text(json.dumps({"version": "2.1.0"}), encoding="utf-8")
    git(seed, "add", "plugin.json")
    git(seed, "commit", "-m", "v2.1.0")
    git(seed, "push", "origin", "main")
    sha_new = git(seed, "rev-parse", "HEAD")

    data = tmp_path / "data"

    # Dry-run previews commit change without modifying HEAD.
    dry = updater.run_update(data, local, dry_run=True, skip_deps=True, skip_rust=True)
    assert dry["mode"] == "git"
    assert dry["action"] == "dry_run"
    assert dry["previous_commit"] == sha_old
    assert dry["target_commit"] == sha_new
    assert git(local, "rev-parse", "HEAD") == sha_old

    # Dirty tree is refused cleanly.
    (local / "dirty.txt").write_text("uncommitted", encoding="utf-8")
    with pytest.raises(ValueError, match="dirty working tree"):
        updater.run_update(data, local, skip_deps=True, skip_rust=True)
    (local / "dirty.txt").unlink()

    # Apply fast-forwards to origin/main and records history.
    applied = updater.run_update(data, local, skip_deps=True, skip_rust=True)
    assert applied["ok"] is True
    assert applied["current_version"] == "2.1.0"
    assert applied["current_commit"] == sha_new
    assert updater.read_local_version(local) == "2.1.0"

    # Rollback restores exact previous commit & version.
    rolled = updater.run_rollback(data, local)
    assert rolled["ok"] is True
    assert rolled["current_version"] == "2.0.1"
    assert git(local, "rev-parse", "HEAD") == sha_old


def test_package_zip_update_sha256_zipslip_and_rollback(tmp_path: Path):
    pkg = tmp_path / "installed_plugin"
    (pkg / "scripts").mkdir(parents=True)
    (pkg / "plugin.json").write_text(json.dumps({"version": "2.0.1"}), encoding="utf-8")
    (pkg / "suite_stdio.py").write_text("# old\n", encoding="utf-8")
    (pkg / "scripts" / "plugin_runtime.py").write_text("# old\n", encoding="utf-8")
    data = tmp_path / "data"

    good_zip = _make_release_zip(tmp_path / "good.zip", "2.1.0")
    good_sha = hashlib.sha256(good_zip).hexdigest()
    bad_zip_slip = _make_release_zip(tmp_path / "slip.zip", "2.1.0", extra_files={"../escape.txt": b"pwn"})
    slip_sha = hashlib.sha256(bad_zip_slip).hexdigest()

    zip_url = "https://github.com/M-R-Abedini/Electronics_AI/releases/download/v2.1.0/mcp-electronics-ai-2.1.0.zip"
    sums_url = "https://github.com/M-R-Abedini/Electronics_AI/releases/download/v2.1.0/SHA256SUMS.txt"
    rel_meta = json.dumps({
        "tag_name": "v2.1.0",
        "html_url": "https://github.com/M-R-Abedini/Electronics_AI/releases/tag/v2.1.0",
        "assets": [
            {"name": "mcp-electronics-ai-2.1.0.zip", "browser_download_url": zip_url},
            {"name": "SHA256SUMS.txt", "browser_download_url": sums_url},
        ],
    }).encode("utf-8")

    # 1. Wrong SHA-256 is refused with zero mutation.
    def fetch_bad_sha(url: str, _t: float) -> bytes:
        if url.endswith("/latest"):
            return rel_meta
        if url == sums_url:
            return f"{'0' * 64}  mcp-electronics-ai-2.1.0.zip\n".encode()
        return good_zip

    with pytest.raises(ValueError, match="SHA-256 verification failed"):
        updater.run_update(data, pkg, fetcher=fetch_bad_sha)
    assert updater.read_local_version(pkg) == "2.0.1"

    # 2. Zip-Slip traversal inside a checksum-matching archive is refused with zero mutation.
    def fetch_slip(url: str, _t: float) -> bytes:
        if url.endswith("/latest"):
            return rel_meta
        if url == sums_url:
            return f"{slip_sha}  mcp-electronics-ai-2.1.0.zip\n".encode()
        return bad_zip_slip

    with pytest.raises(ValueError, match="traversal"):
        updater.run_update(data, pkg, fetcher=fetch_slip)
    assert updater.read_local_version(pkg) == "2.0.1"
    assert not (tmp_path / "escape.txt").exists()

    # 3. Valid archive updates atomically and preserves rollback backup.
    def fetch_good(url: str, _t: float) -> bytes:
        if url.endswith("/latest"):
            return rel_meta
        if url == sums_url:
            return f"{good_sha}  mcp-electronics-ai-2.1.0.zip\n".encode()
        return good_zip

    dry = updater.run_update(data, pkg, dry_run=True, fetcher=fetch_good)
    assert dry["action"] == "dry_run" and updater.read_local_version(pkg) == "2.0.1"

    applied = updater.run_update(data, pkg, fetcher=fetch_good)
    assert applied["ok"] is True
    assert applied["sha256_verified"] is True
    assert applied["current_version"] == "2.1.0"
    assert updater.read_local_version(pkg) == "2.1.0"
    assert "# version 2.1.0" in (pkg / "suite_stdio.py").read_text(encoding="utf-8")

    # 4. Rollback restores exact 2.0.1 files.
    rolled = updater.run_rollback(data, pkg)
    assert rolled["ok"] is True
    assert rolled["current_version"] == "2.0.1"
    assert updater.read_local_version(pkg) == "2.0.1"
    assert "# old" in (pkg / "suite_stdio.py").read_text(encoding="utf-8")

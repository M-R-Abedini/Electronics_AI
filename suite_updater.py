"""Principled release update notifier and safe updater for Electronics AI.

Stdlib only (no new runtime dependencies). Ordinary serving never downloads or
modifies code; update checks are read-only against a 24-hour cache and optional
short-timeout GitHub Releases metadata queries (opt-out via
ELECTRONICS_AI_NO_UPDATE_CHECK=1). Explicit ``update`` supports both Git
checkouts (fast-forward ``origin/main`` by default, or pinned ``--tag``) and
packaged ZIP / Codex plugin installs (mandatory SHA-256 verification against
``SHA256SUMS.txt``, Zip-Slip protection, atomic swap, and ``--rollback``).

SPDX-License-Identifier: MIT
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_REPO = "M-R-Abedini/Electronics_AI"
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.]+))?$")
CACHE_TTL_SECONDS = 24 * 60 * 60
DEFAULT_TIMEOUT_SECONDS = 3.0
MAX_DOWNLOAD_BYTES = 128 * 1024 * 1024
ALLOWED_HOSTS = frozenset({
    "api.github.com",
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "codeload.github.com",
})
CACHE_FILENAME = "update-check.json"
HISTORY_FILENAME = "update-history.json"


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_bytes((json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8"))
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def update_repo() -> str:
    raw = os.environ.get("ELECTRONICS_AI_UPDATE_REPO", "").strip()
    if not raw:
        return DEFAULT_REPO
    if not REPO_RE.fullmatch(raw):
        raise ValueError(f"Invalid ELECTRONICS_AI_UPDATE_REPO: {raw!r}")
    return raw


def update_checks_disabled() -> bool:
    raw = os.environ.get("ELECTRONICS_AI_NO_UPDATE_CHECK", "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def read_local_version(plugin_root: Path) -> str:
    manifest = Path(plugin_root).resolve() / "plugin.json"
    if manifest.is_file():
        try:
            ver = str(json.loads(manifest.read_text(encoding="utf-8")).get("version") or "").strip()
            if ver:
                return ver
        except (OSError, ValueError):
            pass
    return "0.0.0"


def parse_semver(value: str) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]] | None:
    """Parse SemVer into a sortable key where stable releases sort above prereleases."""
    match = SEMVER_RE.fullmatch((value or "").strip())
    if not match:
        return None
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    pre_raw = match.group(4)
    if not pre_raw:
        return (major, minor, patch, 1, ())
    parts: list[tuple[int, int | str]] = []
    for token in pre_raw.split("."):
        if token.isdigit():
            parts.append((0, int(token)))
        else:
            parts.append((1, token))
    return (major, minor, patch, 0, tuple(parts))


def is_newer_version(latest: str, current: str) -> bool:
    latest_key = parse_semver(latest)
    current_key = parse_semver(current)
    if latest_key is None or current_key is None:
        return False
    return latest_key > current_key


def _validate_url(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() not in ALLOWED_HOSTS:
        raise ValueError(f"Refusing non-allowlisted update URL: {url}")
    if parsed.username or parsed.password or parsed.port not in {None, 443}:
        raise ValueError(f"Refusing unexpected credentials or port in URL: {url}")
    return url


class _AllowlistedRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        _validate_url(resolved)
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _http_get_bytes(url: str, *, timeout_s: float = DEFAULT_TIMEOUT_SECONDS, user_agent: str = "Electronics_AI") -> bytes:
    _validate_url(url)
    opener = urllib.request.build_opener(_AllowlistedRedirectHandler())
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json, application/octet-stream",
            "User-Agent": user_agent,
        },
    )
    with opener.open(request, timeout=timeout_s) as response:
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = response.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_DOWNLOAD_BYTES:
                raise ValueError("Update payload exceeded maximum allowed size")
            chunks.append(chunk)
        return b"".join(chunks)


def fetch_release_metadata(
    *,
    repo: str | None = None,
    tag: str | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_SECONDS,
    current_version: str = "0.0.0",
    fetcher: Callable[[str, float], bytes] | None = None,
) -> dict[str, Any]:
    target_repo = repo or update_repo()
    if not REPO_RE.fullmatch(target_repo):
        raise ValueError(f"Invalid repository slug: {target_repo!r}")
    if tag:
        clean_tag = tag.strip()
        if not clean_tag.startswith("v"):
            clean_tag = "v" + clean_tag
        if not SEMVER_RE.fullmatch(clean_tag):
            raise ValueError(f"Invalid release tag: {tag!r}")
        url = f"https://api.github.com/repos/{target_repo}/releases/tags/{urllib.parse.quote(clean_tag)}"
    else:
        url = f"https://api.github.com/repos/{target_repo}/releases/latest"

    ua = f"Electronics_AI/{current_version} updater (read-only)"
    raw = fetcher(url, timeout_s) if fetcher is not None else _http_get_bytes(url, timeout_s=timeout_s, user_agent=ua)
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict) or not data.get("tag_name"):
        raise ValueError("Unexpected GitHub release payload")

    assets: dict[str, str] = {}
    for item in data.get("assets") or ():
        if isinstance(item, dict) and item.get("name") and item.get("browser_download_url"):
            assets[str(item["name"])] = str(item["browser_download_url"])

    tag_name = str(data["tag_name"]).strip()
    return {
        "repo": target_repo,
        "tag": tag_name,
        "version": tag_name.lstrip("vV"),
        "html_url": str(data.get("html_url") or f"https://github.com/{target_repo}/releases/tag/{tag_name}"),
        "published_at": str(data.get("published_at") or ""),
        "assets": assets,
    }


def read_cached_update_status(
    data_dir: Path,
    current_version: str,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Strictly read-only cache check (zero network calls, zero disk writes)."""
    base: dict[str, Any] = {
        "current_version": current_version,
        "latest_version": None,
        "latest_tag": None,
        "update_available": False,
        "status": "disabled" if update_checks_disabled() else "unchecked",
        "cached": False,
        "release_url": None,
        "checked_at_utc": None,
    }
    cache_path = Path(data_dir) / CACHE_FILENAME
    if not cache_path.is_file():
        return base
    try:
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
        if not isinstance(cached, dict):
            return base
    except (OSError, ValueError):
        return base

    checked_ts = float(cached.get("checked_at_epoch") or 0.0)
    current_ts = time.time() if now is None else float(now)
    age_s = max(0.0, current_ts - checked_ts) if checked_ts > 0 else CACHE_TTL_SECONDS + 1.0
    latest_ver = cached.get("latest_version")
    latest_tag = cached.get("latest_tag")
    avail = bool(latest_ver and is_newer_version(str(latest_ver), current_version))
    stale = age_s >= CACHE_TTL_SECONDS
    return {
        "current_version": current_version,
        "latest_version": latest_ver,
        "latest_tag": latest_tag,
        "update_available": avail,
        "status": "disabled" if update_checks_disabled() else ("stale" if stale else ("update_available" if avail else "up_to_date")),
        "cached": True,
        "stale": stale,
        "cache_age_seconds": round(age_s, 1),
        "release_url": cached.get("release_url"),
        "checked_at_utc": cached.get("checked_at_utc"),
        "repo": cached.get("repo"),
        "hint": (
            f"Update available: v{current_version} -> {latest_tag}. "
            "Run `scripts/plugin_runtime.py update` (or `/setup-eai update`)."
            if avail else None
        ),
    }


def check_for_updates(
    data_dir: Path,
    current_version: str,
    *,
    force: bool = False,
    allow_network: bool = True,
    timeout_s: float = DEFAULT_TIMEOUT_SECONDS,
    repo: str | None = None,
    fetcher: Callable[[str, float], bytes] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Check GitHub Releases using a 24-hour cache; never raises on offline/errors."""
    if update_checks_disabled() and not force:
        return read_cached_update_status(data_dir, current_version, now=now)

    cached = read_cached_update_status(data_dir, current_version, now=now)
    if not force and cached.get("cached") and not cached.get("stale"):
        return cached
    if not allow_network:
        return cached
    if fetcher is None and not force and os.environ.get("PYTEST_CURRENT_TEST"):
        return cached

    current_ts = time.time() if now is None else float(now)
    try:
        rel = fetch_release_metadata(
            repo=repo,
            timeout_s=timeout_s,
            current_version=current_version,
            fetcher=fetcher,
        )
    except Exception as exc:  # noqa: BLE001 - best-effort update check must never crash doctor/bootstrap
        out = dict(cached)
        out["status"] = "offline"
        out["error"] = str(exc)
        return out

    payload = {
        "schema": 1,
        "repo": rel["repo"],
        "latest_tag": rel["tag"],
        "latest_version": rel["version"],
        "release_url": rel["html_url"],
        "published_at": rel["published_at"],
        "checked_at_epoch": current_ts,
        "checked_at_utc": _utc_now_iso(),
    }
    try:
        _atomic_write_json(Path(data_dir) / CACHE_FILENAME, payload)
    except OSError:
        pass

    avail = is_newer_version(rel["version"], current_version)
    return {
        "current_version": current_version,
        "latest_version": rel["version"],
        "latest_tag": rel["tag"],
        "update_available": avail,
        "status": "update_available" if avail else "up_to_date",
        "cached": False,
        "stale": False,
        "cache_age_seconds": 0.0,
        "release_url": rel["html_url"],
        "checked_at_utc": payload["checked_at_utc"],
        "repo": rel["repo"],
        "hint": (
            f"Update available: v{current_version} -> {rel['tag']}. "
            "Run `scripts/plugin_runtime.py update` (or `/setup-eai update`)."
            if avail else None
        ),
    }


def format_update_notice(info: dict[str, Any]) -> str | None:
    if not info.get("update_available") or not info.get("latest_tag"):
        return None
    cur = info.get("current_version", "unknown")
    tag = info["latest_tag"]
    url = info.get("release_url") or ""
    suffix = f" ({url})" if url else ""
    return (
        f"[Electronics AI] Update available: v{cur} -> {tag}{suffix}. "
        "Run `scripts/plugin_runtime.py update` or `/setup-eai update`."
    )


def start_background_update_notice(
    data_dir: Path,
    current_version: str,
    *,
    stream: Any = None,
    timeout_s: float = DEFAULT_TIMEOUT_SECONDS,
    fetcher: Callable[[str, float], bytes] | None = None,
) -> threading.Thread | None:
    """Emit a 1-line stderr notice immediately from cache, refreshing stale cache asynchronously."""
    if update_checks_disabled():
        return None
    target_stream = sys.stderr if stream is None else stream
    cached = read_cached_update_status(data_dir, current_version)
    if cached.get("cached") and not cached.get("stale"):
        msg = format_update_notice(cached)
        if msg:
            try:
                print(msg, file=target_stream, flush=True)
            except OSError:
                pass
        return None

    def _worker() -> None:
        info = check_for_updates(
            data_dir,
            current_version,
            force=False,
            allow_network=True,
            timeout_s=timeout_s,
            fetcher=fetcher,
        )
        msg = format_update_notice(info)
        if msg:
            try:
                print(msg, file=target_stream, flush=True)
            except OSError:
                pass

    thread = threading.Thread(target=_worker, name="electronics-ai-update-check", daemon=True)
    thread.start()
    return thread


def detect_install_mode(plugin_root: Path) -> str:
    root = Path(plugin_root).resolve()
    return "git" if (root / ".git").exists() else "package"


def _run_git(root: Path, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def _record_history(data_dir: Path, entry: dict[str, Any]) -> None:
    history_path = Path(data_dir) / HISTORY_FILENAME
    items: list[dict[str, Any]] = []
    if history_path.is_file():
        try:
            raw = json.loads(history_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("history"), list):
                items = list(raw["history"])
        except (OSError, ValueError):
            items = []
    items.append(entry)
    _atomic_write_json(history_path, {"schema": 1, "history": items[-20:]})


def _read_history(data_dir: Path) -> list[dict[str, Any]]:
    history_path = Path(data_dir) / HISTORY_FILENAME
    if not history_path.is_file():
        return []
    try:
        raw = json.loads(history_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("history"), list):
            return [x for x in raw["history"] if isinstance(x, dict)]
    except (OSError, ValueError):
        pass
    return []


def parse_sha256sums(text: str) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest, raw_name = parts[0].lower(), parts[1].strip().lstrip("*")
        if re.fullmatch(r"[0-9a-f]{64}", digest):
            mapping[Path(raw_name).name] = digest
    return mapping


def safe_extract_zip(zip_path: Path, dest_dir: Path) -> list[str]:
    """Extract a release ZIP strictly inside *dest_dir*, rejecting Zip-Slip and symlinks."""
    dest = dest_dir.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    extracted: list[str] = []
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            # Reject POSIX symlinks encoded in external_attr.
            mode = info.external_attr >> 16
            if (mode & 0o170000) == 0o120000:
                raise ValueError(f"Refusing symlink inside release archive: {info.filename}")
            rel = Path(info.filename)
            if rel.is_absolute() or ".." in rel.parts:
                raise ValueError(f"Refusing path traversal inside release archive: {info.filename}")
            target = (dest / rel).resolve()
            if not target.is_relative_to(dest):
                raise ValueError(f"Refusing archive member escaping destination: {info.filename}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, target.open("wb") as out:
                shutil.copyfileobj(src, out)
            extracted.append(info.filename)
    return extracted


def _find_extracted_plugin_root(staging_dir: Path) -> Path:
    required = ("plugin.json", "suite_stdio.py", "scripts/plugin_runtime.py")
    if all((staging_dir / rel).is_file() for rel in required):
        return staging_dir
    for child in sorted(staging_dir.iterdir()):
        if child.is_dir() and all((child / rel).is_file() for rel in required):
            return child
    raise ValueError("Downloaded release archive is missing required Electronics AI entrypoints")


def _swap_directory_with_backup(target_root: Path, new_root: Path, backup_dir: Path) -> None:
    """Replace *target_root* contents from *new_root*, preserving an exact rollback copy in *backup_dir*."""
    target = target_root.resolve()
    backup = backup_dir.resolve()
    backup.parent.mkdir(parents=True, exist_ok=True)
    if backup.exists():
        shutil.rmtree(backup)
    if target.exists():
        shutil.copytree(target, backup, symlinks=False)

    staged_sibling = target.parent / f".{target.name}.upgrade-{uuid.uuid4().hex[:8]}"
    old_sibling = target.parent / f".{target.name}.old-{uuid.uuid4().hex[:8]}"
    shutil.copytree(new_root, staged_sibling, symlinks=False)
    moved_old = False
    try:
        if target.exists():
            os.replace(target, old_sibling)
            moved_old = True
        os.replace(staged_sibling, target)
    except BaseException:
        if moved_old and old_sibling.exists() and not target.exists():
            os.replace(old_sibling, target)
        if staged_sibling.exists():
            shutil.rmtree(staged_sibling, ignore_errors=True)
        raise
    else:
        if old_sibling.exists():
            shutil.rmtree(old_sibling, ignore_errors=True)


def run_update(
    data_dir: Path,
    plugin_root: Path,
    *,
    check_only: bool = False,
    dry_run: bool = False,
    tag: str | None = None,
    branch: str = "main",
    repo: str | None = None,
    python_exe: Path | None = None,
    skip_deps: bool = False,
    skip_rust: bool = False,
    fetcher: Callable[[str, float], bytes] | None = None,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Check, preview, or apply an Electronics AI update in Git or Package mode."""
    root = Path(plugin_root).resolve()
    data = Path(data_dir).resolve()
    mode = detect_install_mode(root)
    current_version = read_local_version(root)

    if check_only:
        rel_info = check_for_updates(
            data,
            current_version,
            force=True,
            allow_network=True,
            timeout_s=min(timeout_s, 10.0),
            repo=repo,
            fetcher=fetcher,
        )
        out: dict[str, Any] = {
            "ok": rel_info.get("status") != "offline",
            "mode": mode,
            "action": "check",
            "plugin_root": str(root),
            **rel_info,
        }
        if mode == "git":
            out["git"] = _git_preview_state(root, branch=branch, tag=tag)
        return out

    if mode == "git":
        return _update_git(
            data,
            root,
            current_version=current_version,
            dry_run=dry_run,
            tag=tag,
            branch=branch,
            python_exe=python_exe,
            skip_deps=skip_deps,
            skip_rust=skip_rust,
        )
    return _update_package(
        data,
        root,
        current_version=current_version,
        dry_run=dry_run,
        tag=tag,
        repo=repo,
        fetcher=fetcher,
        timeout_s=timeout_s,
    )


def _git_preview_state(root: Path, *, branch: str = "main", tag: str | None = None) -> dict[str, Any]:
    head = _run_git(root, ["rev-parse", "HEAD"], check=False).stdout.strip()
    cur_branch = _run_git(root, ["rev-parse", "--abbrev-ref", "HEAD"], check=False).stdout.strip()
    dirty_lines = [ln for ln in _run_git(root, ["status", "--porcelain"], check=False).stdout.splitlines() if ln.strip()]
    return {
        "head": head,
        "branch": cur_branch,
        "target": (tag if tag else f"origin/{branch}"),
        "dirty": bool(dirty_lines),
        "dirty_count": len(dirty_lines),
    }


def _update_git(
    data: Path,
    root: Path,
    *,
    current_version: str,
    dry_run: bool,
    tag: str | None,
    branch: str,
    python_exe: Path | None,
    skip_deps: bool,
    skip_rust: bool,
) -> dict[str, Any]:
    if not shutil.which("git"):
        raise ValueError("git executable not found on PATH")
    state = _git_preview_state(root, branch=branch, tag=tag)
    if state["dirty"] and not dry_run:
        raise ValueError(
            f"Refusing git update on a dirty working tree ({state['dirty_count']} modified/untracked file(s)). "
            "Commit or stash local changes first."
        )

    fetch = _run_git(root, ["fetch", "origin", "--tags", "--prune"], check=False)
    if fetch.returncode != 0:
        raise ValueError(f"git fetch failed: {fetch.stderr.strip() or fetch.stdout.strip()}")

    if tag:
        clean_tag = tag.strip()
        if not clean_tag.startswith("v"):
            clean_tag = "v" + clean_tag
        if not SEMVER_RE.fullmatch(clean_tag):
            raise ValueError(f"Invalid release tag: {tag!r}")
        target_ref = clean_tag
    else:
        target_ref = f"origin/{branch}"

    target_sha_proc = _run_git(root, ["rev-parse", f"{target_ref}^{{commit}}"], check=False)
    if target_sha_proc.returncode != 0:
        raise ValueError(f"Target git ref not found: {target_ref}")
    target_sha = target_sha_proc.stdout.strip()
    old_sha = state["head"]

    changed_files: list[str] = []
    if old_sha and target_sha and old_sha != target_sha:
        diff_proc = _run_git(root, ["diff", "--name-only", f"{old_sha}..{target_sha}"], check=False)
        changed_files = [ln.strip() for ln in diff_proc.stdout.splitlines() if ln.strip()]

    needs_deps = any(
        f in {"requirements.txt", "requirements-runtime.txt", "eda-agent/pyproject.toml"}
        or f.startswith("eda-agent/src/")
        for f in changed_files
    )
    needs_rust = any(f.startswith("crates/placer-core/") for f in changed_files)

    result: dict[str, Any] = {
        "ok": True,
        "mode": "git",
        "action": "dry_run" if dry_run else "update",
        "plugin_root": str(root),
        "previous_version": current_version,
        "previous_commit": old_sha,
        "previous_branch": state["branch"],
        "target_ref": target_ref,
        "target_commit": target_sha,
        "dirty": state["dirty"],
        "already_up_to_date": old_sha == target_sha,
        "changed_files_count": len(changed_files),
        "planned_steps": {
            "git_update": old_sha != target_sha,
            "refresh_python_deps": bool(needs_deps and not skip_deps),
            "rebuild_rust_core": bool(needs_rust and not skip_rust),
        },
    }
    if dry_run:
        return result

    if old_sha != target_sha:
        if tag:
            co = _run_git(root, ["checkout", "--detach", target_ref], check=False)
            if co.returncode != 0:
                raise ValueError(f"git checkout {target_ref} failed: {co.stderr.strip()}")
        else:
            if state["branch"] != branch:
                co = _run_git(root, ["checkout", branch], check=False)
                if co.returncode != 0:
                    raise ValueError(f"git checkout {branch} failed: {co.stderr.strip()}")
            pull = _run_git(root, ["merge", "--ff-only", target_ref], check=False)
            if pull.returncode != 0:
                raise ValueError(
                    f"Fast-forward update to {target_ref} failed (branch diverged): {pull.stderr.strip()}"
                )

    new_version = read_local_version(root)
    result["current_version"] = new_version
    result["current_commit"] = _run_git(root, ["rev-parse", "HEAD"], check=False).stdout.strip()

    actions_run: list[str] = []
    if old_sha != target_sha:
        actions_run.append(f"git:{old_sha[:8]}->{result['current_commit'][:8]}")
        _record_history(
            data,
            {
                "timestamp_utc": _utc_now_iso(),
                "mode": "git",
                "plugin_root": str(root),
                "previous_version": current_version,
                "new_version": new_version,
                "previous_commit": old_sha,
                "previous_branch": state["branch"],
                "new_commit": result["current_commit"],
            },
        )

    py = Path(python_exe) if python_exe else Path(sys.executable)
    if needs_deps and not skip_deps and py.is_file():
        eda_dir = root / "eda-agent"
        if eda_dir.is_dir():
            pip_res = subprocess.run(
                [str(py), "-m", "pip", "install", "--no-deps", "-e", str(eda_dir)],
                cwd=str(root),
                capture_output=True,
                text=True,
                check=False,
            )
            result["deps_refreshed"] = pip_res.returncode == 0
            if pip_res.returncode == 0:
                actions_run.append("pip:editable_eda_agent")

    if needs_rust and not skip_rust and shutil.which("cargo") and shutil.which("maturin"):
        cargo_toml = root / "crates" / "placer-core" / "Cargo.toml"
        if cargo_toml.is_file():
            env = dict(os.environ, VIRTUAL_ENV=str(py.resolve().parents[1]))
            rust_res = subprocess.run(
                ["maturin", "develop", "--release", "-m", str(cargo_toml)],
                cwd=str(root),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            result["rust_rebuilt"] = rust_res.returncode == 0
            if rust_res.returncode == 0:
                actions_run.append("rust:placer_core")

    result["actions_run"] = actions_run
    return result


def _update_package(
    data: Path,
    root: Path,
    *,
    current_version: str,
    dry_run: bool,
    tag: str | None,
    repo: str | None,
    fetcher: Callable[[str, float], bytes] | None,
    timeout_s: float,
) -> dict[str, Any]:
    rel = fetch_release_metadata(
        repo=repo,
        tag=tag,
        timeout_s=timeout_s,
        current_version=current_version,
        fetcher=fetcher,
    )
    target_version = rel["version"]
    zip_name = f"mcp-electronics-ai-{target_version}.zip"
    assets = rel["assets"]
    zip_url = assets.get(zip_name)
    sums_url = assets.get("SHA256SUMS.txt")
    if not zip_url or not sums_url:
        raise ValueError(
            f"Release {rel['tag']} is missing required assets ({zip_name} and SHA256SUMS.txt)"
        )

    already = (not tag) and not is_newer_version(target_version, current_version)
    result: dict[str, Any] = {
        "ok": True,
        "mode": "package",
        "action": "dry_run" if dry_run else "update",
        "plugin_root": str(root),
        "previous_version": current_version,
        "target_version": target_version,
        "target_tag": rel["tag"],
        "release_url": rel["html_url"],
        "asset": zip_name,
        "already_up_to_date": already,
    }
    if dry_run or already:
        result["current_version"] = current_version
        return result

    ua = f"Electronics_AI/{current_version} updater"
    sums_bytes = (
        fetcher(sums_url, timeout_s)
        if fetcher is not None
        else _http_get_bytes(sums_url, timeout_s=timeout_s, user_agent=ua)
    )
    checksums = parse_sha256sums(sums_bytes.decode("utf-8"))
    expected_sha = checksums.get(zip_name)
    if not expected_sha:
        raise ValueError(f"SHA256SUMS.txt does not contain an entry for {zip_name}")

    zip_bytes = (
        fetcher(zip_url, timeout_s)
        if fetcher is not None
        else _http_get_bytes(zip_url, timeout_s=timeout_s, user_agent=ua)
    )
    actual_sha = hashlib.sha256(zip_bytes).hexdigest().lower()
    if actual_sha != expected_sha:
        raise ValueError(
            f"SHA-256 verification failed for {zip_name}: expected {expected_sha}, got {actual_sha}"
        )

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    backup_dir = data / "releases" / f"rollback-{current_version}-{stamp}"
    with tempfile.TemporaryDirectory(prefix="electronics-ai-pkg-update-") as scratch:
        scratch_path = Path(scratch)
        archive_path = scratch_path / zip_name
        archive_path.write_bytes(zip_bytes)
        extract_dir = scratch_path / "extracted"
        safe_extract_zip(archive_path, extract_dir)
        new_root = _find_extracted_plugin_root(extract_dir)
        _swap_directory_with_backup(root, new_root, backup_dir)

    new_version = read_local_version(root)
    _record_history(
        data,
        {
            "timestamp_utc": _utc_now_iso(),
            "mode": "package",
            "plugin_root": str(root),
            "previous_version": current_version,
            "new_version": new_version,
            "sha256": actual_sha,
            "backup_dir": str(backup_dir),
        },
    )
    result.update(
        current_version=new_version,
        sha256_verified=True,
        sha256=actual_sha,
        rollback_backup=str(backup_dir),
    )
    return result


def run_rollback(data_dir: Path, plugin_root: Path, *, dry_run: bool = False) -> dict[str, Any]:
    """Revert the most recent recorded update for *plugin_root*."""
    root = Path(plugin_root).resolve()
    data = Path(data_dir).resolve()
    history = [
        item for item in _read_history(data)
        if os.path.normcase(str(Path(item.get("plugin_root", "")).resolve())) == os.path.normcase(str(root))
    ]
    if not history:
        raise ValueError("No recorded update history found for this installation; cannot roll back")
    last = history[-1]
    mode = last.get("mode")

    if mode == "git":
        prev_commit = str(last.get("previous_commit") or "")
        prev_branch = str(last.get("previous_branch") or "")
        if not prev_commit:
            raise ValueError("Recorded git update history is missing previous_commit")
        state = _git_preview_state(root)
        if state["dirty"] and not dry_run:
            raise ValueError("Refusing git rollback on a dirty working tree")
        out = {
            "ok": True,
            "mode": "git",
            "action": "dry_run_rollback" if dry_run else "rollback",
            "plugin_root": str(root),
            "restored_commit": prev_commit,
            "restored_branch": prev_branch,
            "restored_version": last.get("previous_version"),
        }
        if dry_run:
            return out
        if prev_branch and prev_branch != "HEAD":
            co = _run_git(root, ["checkout", prev_branch], check=False)
            if co.returncode != 0:
                raise ValueError(f"git checkout {prev_branch} failed: {co.stderr.strip()}")
            reset = _run_git(root, ["reset", "--hard", prev_commit], check=False)
            if reset.returncode != 0:
                raise ValueError(f"git reset to {prev_commit} failed: {reset.stderr.strip()}")
        else:
            co = _run_git(root, ["checkout", "--detach", prev_commit], check=False)
            if co.returncode != 0:
                raise ValueError(f"git checkout {prev_commit} failed: {co.stderr.strip()}")
        out["current_version"] = read_local_version(root)
        return out

    if mode == "package":
        backup_dir = Path(str(last.get("backup_dir") or ""))
        if not backup_dir.is_dir():
            raise ValueError(f"Recorded package rollback backup is missing: {backup_dir}")
        out = {
            "ok": True,
            "mode": "package",
            "action": "dry_run_rollback" if dry_run else "rollback",
            "plugin_root": str(root),
            "restored_from": str(backup_dir),
            "restored_version": last.get("previous_version"),
        }
        if dry_run:
            return out
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
        safety_bak = data / "releases" / f"pre-rollback-{stamp}"
        _swap_directory_with_backup(root, backup_dir, safety_bak)
        out["current_version"] = read_local_version(root)
        return out

    raise ValueError(f"Unsupported rollback history mode: {mode!r}")

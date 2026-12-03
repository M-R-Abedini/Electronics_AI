# SPDX-License-Identifier: Apache-2.0
"""Isolated Git snapshots (``refs/eai/snapshots/...`` via ``GIT_INDEX_FILE``) & user-boundary deletion gate.

Design invariants:
1. Git snapshots NEVER touch the user's ``.git/index``, staged area, working tree, or active branch.
   They stage target files inside a temporary ``GIT_INDEX_FILE``, write a tree + commit object,
   and update an isolated ref under ``refs/eai/snapshots/<label>``.
2. The ``>20%`` deletion gate applies **STRICTLY at the user-file write boundary** and **ONLY to
   footprints (``.kicad_pcb``) and symbols (``.kicad_sch``)** — NEVER to tracks, vias, or zones
   (which placement/routing stages legitimately strip during normal engine operation).
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_PCB_FP_RE = re.compile(r"\(footprint\s+\"[^\"]*\"", re.MULTILINE)
_SCH_SYM_INSTANCE_RE = re.compile(r"\(symbol\s+\(lib_id\s+\"[^\"]+\"\)")
_SAFE_REF_RE = re.compile(r"[^A-Za-z0-9._/-]+")


class DeletionGateError(RuntimeError):
    """Raised when a user-boundary write deletes more than ``max_deletion_ratio`` of footprints/symbols."""

    def __init__(
        self,
        *,
        kind: str,
        original_count: int,
        candidate_count: int,
        deletion_ratio: float,
        max_ratio: float,
    ) -> None:
        self.kind = kind
        self.original_count = original_count
        self.candidate_count = candidate_count
        self.deletion_ratio = deletion_ratio
        self.max_ratio = max_ratio
        super().__init__(
            f"User-boundary deletion gate blocked write: {original_count - candidate_count}/{original_count} "
            f"{kind} ({deletion_ratio:.1%}) would be removed, exceeding the {max_ratio:.0%} limit. "
            f"Pass allow_large_deletion=True explicitly after reviewing the diff."
        )


@dataclass(frozen=True)
class SnapshotResult:
    """Metadata for one isolated ``refs/eai/snapshots/...`` commit."""

    ok: bool
    ref: str
    commit_sha: str
    tree_sha: str
    files: list[str]
    repo_root: str
    reason: str = ""


def count_pcb_footprints(pcb_text: str) -> int:
    """Count top-level placed ``(footprint ...)`` blocks in a ``.kicad_pcb`` file."""
    return len(_PCB_FP_RE.findall(pcb_text or ""))


def count_sch_symbols(sch_text: str) -> int:
    """Count placed schematic ``(symbol (lib_id ...))`` instances in a ``.kicad_sch`` file."""
    # Exclude definitions inside (lib_symbols ...): placed symbols always carry (lib_id "...")
    return len(_SCH_SYM_INSTANCE_RE.findall(sch_text or ""))


def check_user_boundary_deletion_gate(
    original_path: Path | str,
    candidate_path: Path | str,
    *,
    max_deletion_ratio: float = 0.20,
    allow_large_deletion: bool = False,
) -> dict[str, Any]:
    """Verify a user-boundary write does not delete >20% of footprints (PCB) or symbols (SCH).

    Tracks, vias, zones, and wires are intentionally ignored so normal engine rerouting never
    triggers false positives.
    """
    orig_p = Path(original_path)
    cand_p = Path(candidate_path)
    if not orig_p.is_file() or not cand_p.is_file():
        return {"checked": False, "passed": True, "reason": "file_missing"}

    suf = orig_p.suffix.lower()
    if suf == ".kicad_pcb":
        kind = "footprints"
        orig_count = count_pcb_footprints(orig_p.read_text(encoding="utf-8", errors="replace"))
        cand_count = count_pcb_footprints(cand_p.read_text(encoding="utf-8", errors="replace"))
    elif suf == ".kicad_sch":
        kind = "symbols"
        orig_count = count_sch_symbols(orig_p.read_text(encoding="utf-8", errors="replace"))
        cand_count = count_sch_symbols(cand_p.read_text(encoding="utf-8", errors="replace"))
    else:
        return {"checked": False, "passed": True, "reason": f"unsupported_extension:{suf}"}

    if orig_count == 0:
        return {
            "checked": True,
            "kind": kind,
            "original_count": 0,
            "candidate_count": cand_count,
            "deletion_ratio": 0.0,
            "passed": True,
        }

    deleted = max(0, orig_count - cand_count)
    ratio = deleted / orig_count
    exceeded = ratio > max_deletion_ratio
    if exceeded and not allow_large_deletion:
        raise DeletionGateError(
            kind=kind,
            original_count=orig_count,
            candidate_count=cand_count,
            deletion_ratio=ratio,
            max_ratio=max_deletion_ratio,
        )
    return {
        "checked": True,
        "kind": kind,
        "original_count": orig_count,
        "candidate_count": cand_count,
        "deleted_count": deleted,
        "deletion_ratio": round(ratio, 4),
        "max_ratio": max_deletion_ratio,
        "passed": not exceeded or allow_large_deletion,
        "override_used": exceeded and allow_large_deletion,
    }


def _find_git_root(path: Path) -> Path | None:
    proc = subprocess.run(
        ["git", "-C", str(path if path.is_dir() else path.parent), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    return Path(proc.stdout.strip()).resolve()


def create_isolated_git_snapshot(
    files: list[Path | str],
    *,
    label: str | None = None,
    repo_root: Path | str | None = None,
    ref_prefix: str = "refs/eai/snapshots",
    message: str | None = None,
) -> SnapshotResult:
    """Create a commit under ``refs/eai/snapshots/<label>`` using an isolated ``GIT_INDEX_FILE``.

    Never modifies the user's real ``.git/index``, working tree, or ``HEAD``.
    """
    resolved_files = [Path(f).resolve() for f in files if Path(f).is_file()]
    if not resolved_files:
        return SnapshotResult(False, "", "", "", [], "", reason="no existing files to snapshot")

    root = Path(repo_root).resolve() if repo_root is not None else _find_git_root(resolved_files[0])
    if root is None:
        return SnapshotResult(False, "", "", "", [], "", reason="target files are not inside a git repository")

    rel_entries: list[tuple[str, Path]] = []
    for fp in resolved_files:
        try:
            rel = fp.relative_to(root).as_posix()
        except ValueError:
            continue
        rel_entries.append((rel, fp))

    if not rel_entries:
        return SnapshotResult(False, "", "", "", [], str(root), reason="no files inside git repository root")

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    safe_label = _SAFE_REF_RE.sub("-", (label or stamp).strip()).strip("-/") or stamp
    ref_name = f"{ref_prefix.rstrip('/')}/{safe_label}"

    with tempfile.TemporaryDirectory(prefix="eai_git_idx_") as td:
        tmp_index = Path(td) / "index"
        env = dict(os.environ)
        env["GIT_INDEX_FILE"] = str(tmp_index)
        env.setdefault("GIT_AUTHOR_NAME", "Electronics AI Snapshot")
        env.setdefault("GIT_AUTHOR_EMAIL", "snapshot@electronics-ai.local")
        env.setdefault("GIT_COMMITTER_NAME", "Electronics AI Snapshot")
        env.setdefault("GIT_COMMITTER_EMAIL", "snapshot@electronics-ai.local")

        # Hash each file into the git object store and register it ONLY in our temporary index
        for rel, fp in rel_entries:
            h = subprocess.run(
                ["git", "-C", str(root), "hash-object", "-w", str(fp)],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
                check=False,
            )
            if h.returncode != 0:
                return SnapshotResult(False, ref_name, "", "", [], str(root), reason=h.stderr.strip())
            blob_sha = h.stdout.strip()
            upd = subprocess.run(
                ["git", "-C", str(root), "update-index", "--add", "--cacheinfo", f"100644,{blob_sha},{rel}"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
                check=False,
            )
            if upd.returncode != 0:
                return SnapshotResult(False, ref_name, "", "", [], str(root), reason=upd.stderr.strip())

        wt = subprocess.run(
            ["git", "-C", str(root), "write-tree"],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
            check=False,
        )
        if wt.returncode != 0:
            return SnapshotResult(False, ref_name, "", "", [], str(root), reason=wt.stderr.strip())
        tree_sha = wt.stdout.strip()

        msg = message or f"eai snapshot: {safe_label} ({len(rel_entries)} files)"
        ct = subprocess.run(
            ["git", "-C", str(root), "commit-tree", tree_sha, "-m", msg],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
            check=False,
        )
        if ct.returncode != 0:
            return SnapshotResult(False, ref_name, "", tree_sha, [], str(root), reason=ct.stderr.strip())
        commit_sha = ct.stdout.strip()

        ur = subprocess.run(
            ["git", "-C", str(root), "update-ref", ref_name, commit_sha],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
            check=False,
        )
        if ur.returncode != 0:
            return SnapshotResult(False, ref_name, commit_sha, tree_sha, [], str(root), reason=ur.stderr.strip())

    return SnapshotResult(
        ok=True,
        ref=ref_name,
        commit_sha=commit_sha,
        tree_sha=tree_sha,
        files=[rel for rel, _ in rel_entries],
        repo_root=str(root),
    )


def list_eai_snapshots(repo_root: Path | str, *, ref_prefix: str = "refs/eai/snapshots") -> list[dict[str, str]]:
    """List isolated ``refs/eai/snapshots/...`` refs in ``repo_root``."""
    root = Path(repo_root).resolve()
    proc = subprocess.run(
        ["git", "-C", str(root), "for-each-ref", "--format=%(refname) %(objectname)", ref_prefix],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if proc.returncode != 0:
        return []
    out: list[dict[str, str]] = []
    for line in proc.stdout.splitlines():
        parts = line.strip().split(" ", 1)
        if len(parts) == 2:
            out.append({"ref": parts[0], "commit_sha": parts[1]})
    return out

# SPDX-License-Identifier: MIT
"""F7: Safe, transactional, reversible EDA apply & revert (architecture P8 & section 9).

Default behavior never modifies the user's original board (P8): ``apply_run``
writes the chosen run's verified output to a new sibling file (or explicit
``target_path``).  Explicit ``in_place=True`` performs a strict transactional
update:

1. Gate check: refuses runs that failed legality/DRC gates unless opted in.
2. Stale-target check: compares the target board's live SHA-256 against the
   run's recorded input SHA-256 so concurrent manual edits are never clobbered.
3. Hermetic backup: copies target + sidecars into ``apply_history/<apply_id>/backup``
   and verifies every backup SHA-256 BEFORE touching the target.
4. Atomic swap: writes to a temp file in the target's own directory, verifies
   its SHA-256, and swaps via ``os.replace``.
5. Instant revert (``< 2 s`` gate): ``revert_apply`` verifies the target has
   not been edited since apply, atomically restores the verified backup, and
   proves byte-for-byte restoration via SHA-256.

Adapters:
- ``kicad_file`` (default): file-based KiCad apply/revert.
- ``altium_plan``: generates a deterministic Level-1 (no-flip by default)
  apply + inverse revert plan bundle compatible with the Altium safe-apply bridge.
- ``kicad_ipc``: optional live KiCad GUI IPC (explicitly checks availability and
  never silently falls back).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from .io.kicad import SIDECARS, read_board
from .toolchain import RUNTIME_DIR, sha256_file

SCHEMA = "electronics-ai/apply_manifest"
SCHEMA_VERSION = 1
ADAPTERS = ("kicad_file", "altium_plan", "kicad_ipc")
REVERT_BUDGET_S = 2.0


class ApplyError(RuntimeError):
    """Raised when an apply or revert safety precondition fails."""


def _default_history_dir(history_dir: str | Path | None) -> Path:
    return (Path(history_dir) if history_dir is not None else RUNTIME_DIR / "apply_history").resolve()


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{uuid4().hex[:8]}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise


def _atomic_copy(src: Path, dst: Path, *, expected_sha256: str | None = None) -> str:
    """Copy ``src`` -> ``dst`` atomically in ``dst.parent`` with SHA-256 verification."""
    src = src.resolve()
    dst = dst.resolve()
    expected = expected_sha256 or sha256_file(src)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.{os.getpid()}.{uuid4().hex[:8]}.tmp"
    try:
        with open(src, "rb") as fin, open(tmp, "wb") as fout:
            shutil.copyfileobj(fin, fout, length=1024 * 1024)
            fout.flush()
            os.fsync(fout.fileno())
        got = sha256_file(tmp)
        if got != expected:
            raise ApplyError(f"integrity check failed while writing {dst.name}: expected {expected[:12]}, got {got[:12]}")
        os.replace(tmp, dst)
        return got
    except Exception:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise


def resolve_run(run: str | Path, *, use_routed: bool = True) -> dict[str, Any]:
    """Locate ``run_report.json``, source board metadata, and best output board artifact."""
    p = Path(run).resolve()
    report_path = p / "run_report.json" if p.is_dir() else p
    if not report_path.is_file():
        raise ApplyError(f"run_report.json not found: {report_path}")
    rep = json.loads(report_path.read_text(encoding="utf-8"))
    run_dir = Path((rep.get("artifacts") or {}).get("run_dir") or report_path.parent).resolve()

    board_input = (rep.get("inputs") or {}).get("board") or {}
    input_path_raw = board_input.get("path")
    if not input_path_raw:
        raise ApplyError(f"run report missing inputs.board.path: {report_path}")
    input_path = Path(input_path_raw).resolve()
    input_sha = board_input.get("sha256")

    artifacts = rep.get("artifacts") or {}
    placed_raw = artifacts.get("placed_board")
    routed_raw = artifacts.get("routed_board")
    if routed_raw is None:
        route_rep_path = run_dir / "route" / "run_report.json"
        if route_rep_path.is_file():
            route_rep = json.loads(route_rep_path.read_text(encoding="utf-8"))
            routed_raw = (route_rep.get("artifacts") or {}).get("routed_board")

    artifact_kind: str | None = None
    artifact_path: Path | None = None
    checked_artifact = None
    quality_report = rep.get("quality")
    if quality_report is not None:
        from .quality import identity

        reviewed_source = (rep.get("inputs") or {}).get("board_artifact")
        if reviewed_source and (not input_path.is_file() or reviewed_source != identity(input_path)):
            raise ApplyError("source board or project rules changed since review")
        artifact_kind = "routed" if use_routed else "placed"
        checked = quality_report.get("routing" if use_routed else "placement") or {}
        if checked.get("status") != "approved":
            raise ApplyError(f"{artifact_kind} output has no current approval ({checked.get('status', 'unreviewed')})")
        selected = routed_raw if use_routed else placed_raw
        if not selected or not Path(selected).is_file():
            raise ApplyError(f"approved {artifact_kind} artifact is missing")
        artifact_path = Path(selected).resolve()
        checked_artifact = checked.get("artifact")
        if checked_artifact != identity(artifact_path):
            raise ApplyError(f"{artifact_kind} artifact or its project rules changed since review")
    elif board_input.get("eda") == "kicad" or "kicad_pro" in (rep.get("inputs") or {}):
        raise ApplyError("legacy design run requires a fresh review before apply")
    elif use_routed and routed_raw and Path(routed_raw).is_file():
        artifact_kind = "routed"
        artifact_path = Path(routed_raw).resolve()
    elif placed_raw and Path(placed_raw).is_file():
        artifact_kind = "placed"
        artifact_path = Path(placed_raw).resolve()
    elif routed_raw and Path(routed_raw).is_file():
        artifact_kind = "routed"
        artifact_path = Path(routed_raw).resolve()

    if artifact_path is None or artifact_kind is None:
        raise ApplyError(f"no placed or routed board artifact found for run: {report_path}")

    return {
        "run_report_path": report_path,
        "run_dir": run_dir,
        "report": rep,
        "input_board_path": input_path,
        "input_board_sha256": input_sha,
        "artifact_kind": artifact_kind,
        "artifact_path": artifact_path,
        "artifact_sha256": checked_artifact["sha256"] if checked_artifact else sha256_file(artifact_path),
        "artifact_sidecars": checked_artifact["sidecars"] if checked_artifact else None,
    }


def _in_place_sidecars_match(
    target: Path,
    artifact: Path,
    target_sidecars: dict[str, str],
    reviewed_sidecars: dict[str, str],
) -> bool:
    """True when target sidecars have identical rules to the reviewed artifact.

    KiCad 10's ``pcbnew.SaveBoard`` stamps ``meta.filename`` inside the adjacent ``.kicad_pro``
    with the staged file stem (e.g. ``board.placed.routed.kicad_pro``) without altering any
    design rule. Allow a ``.kicad_pro`` digest difference ONLY when both JSON files parse cleanly
    and are identical in every field outside ``meta.filename``.
    """
    if set(target_sidecars) != set(reviewed_sidecars):
        return False
    for suf, rev_sha in reviewed_sidecars.items():
        if target_sidecars[suf] == rev_sha:
            continue
        if suf != ".kicad_pro":
            return False
        art_pro = artifact.with_suffix(suf)
        tgt_pro = target.with_suffix(suf)
        if not art_pro.is_file() or sha256_file(art_pro) != rev_sha:
            return False
        try:
            a_doc = json.loads(art_pro.read_text(encoding="utf-8"))
            t_doc = json.loads(tgt_pro.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if not (isinstance(a_doc, dict) and isinstance(t_doc, dict)):
            return False
        for doc in (a_doc, t_doc):
            meta = doc.get("meta")
            if isinstance(meta, dict):
                meta.pop("filename", None)
        if a_doc != t_doc:
            return False
    return True


def _check_kicad_ipc(ipc_client: Any = None) -> Any:
    if ipc_client is not None:
        ipc_client.ping()
        return ipc_client
    try:
        import kipy  # type: ignore[import-not-found]
    except ImportError as exc:
        raise ApplyError(
            "kicad_ipc adapter requires the optional `kicad-python` (`kipy`) package and a running KiCad 10/11 GUI "
            "with IPC API enabled; use adapter='kicad_file' (default) for file-based apply."
        ) from exc
    try:
        client = kipy.KiCad()
        client.ping()
        return client
    except Exception as exc:
        raise ApplyError(
            f"KiCad live IPC connection failed ({type(exc).__name__}: {exc}); "
            "open KiCad with IPC enabled or use adapter='kicad_file'."
        ) from exc


def _build_kicad_ipc_delta(
    input_path: Path,
    artifact_path: Path,
    *,
    allow_flip: bool,
) -> dict[str, Any]:
    """Compute minimal Partial-Proto ``UpdateItems`` + ``FlipItems`` forward & inverse rollback ops."""
    src_board = read_board(input_path)
    dst_board = read_board(artifact_path)

    update_ops: list[dict[str, Any]] = []
    revert_update_ops: list[dict[str, Any]] = []
    flip_refs: list[str] = []

    for fp_new in sorted(dst_board.footprints, key=lambda f: f.ref):
        fp_old = src_board.fp(fp_new.ref)
        flipped = fp_new.side != fp_old.side
        if flipped:
            flip_refs.append(fp_new.ref)
        moved = (
            abs(fp_new.x - fp_old.x) > 1e-4
            or abs(fp_new.y - fp_old.y) > 1e-4
            or abs((fp_new.rotation - fp_old.rotation) % 360.0) > 1e-3
        )
        if not (moved or flipped):
            continue
        update_ops.append({
            "ref": fp_new.ref,
            "x_mm": round(fp_new.x, 4),
            "y_mm": round(fp_new.y, 4),
            "rotation_deg": round(fp_new.rotation % 360.0, 3),
            "side": fp_new.side,
        })
        revert_update_ops.append({
            "ref": fp_old.ref,
            "x_mm": round(fp_old.x, 4),
            "y_mm": round(fp_old.y, 4),
            "rotation_deg": round(fp_old.rotation % 360.0, 3),
            "side": fp_old.side,
        })

    if flip_refs and not allow_flip:
        raise ApplyError(
            f"kicad_ipc blocked {len(flip_refs)} side flip(s) ({', '.join(flip_refs[:10])}); "
            "pass allow_flip=True explicitly to invoke FlipItems."
        )
    return {
        "update_items": update_ops,
        "flip_items": flip_refs,
        "revert_update_items": revert_update_ops,
        "revert_flip_items": list(flip_refs),
    }


def _execute_kicad_ipc_transaction(
    client: Any,
    delta: dict[str, Any],
) -> dict[str, Any]:
    """Apply Partial-Proto ``UpdateItems`` + ``FlipItems`` transactionally with automatic rollback on failure."""
    applied_updates: list[dict[str, Any]] = []
    applied_flips: list[str] = []
    try:
        if delta["flip_items"]:
            client.flip_items(delta["flip_items"])
            applied_flips = list(delta["flip_items"])
        if delta["update_items"]:
            client.update_items(delta["update_items"])
            applied_updates = list(delta["update_items"])
    except Exception as exc:
        # Automatic transactional rollback of partial mutations before re-raising ApplyError!
        rollback_errors: list[str] = []
        if applied_updates:
            try:
                client.update_items(delta["revert_update_items"])
            except Exception as rb_exc:  # noqa: BLE001 - rollback must report failure without masking original error
                rollback_errors.append(f"update_items rollback failed: {rb_exc}")
        if applied_flips:
            try:
                client.flip_items(delta["revert_flip_items"])
            except Exception as rb_exc:  # noqa: BLE001 - rollback must report failure without masking original error
                rollback_errors.append(f"flip_items rollback failed: {rb_exc}")
        suffix = f" (rollback warnings: {'; '.join(rollback_errors)})" if rollback_errors else " (rolled back cleanly)"
        raise ApplyError(f"kicad_ipc live mutation failed: {exc}{suffix}") from exc
    return {
        "updated_count": len(applied_updates),
        "flipped_count": len(applied_flips),
    }


def _build_altium_plan_bundle(
    resolved: dict[str, Any],
    bundle_dir: Path,
    *,
    allow_flip: bool,
) -> dict[str, Any]:
    """Generate deterministic Level-1 (no-flip) Altium apply + revert delta plans."""
    src_board = read_board(resolved["input_board_path"])
    dst_board = read_board(resolved["artifact_path"])

    apply_ops: list[dict[str, Any]] = []
    revert_ops: list[dict[str, Any]] = []
    flipped_refs: list[str] = []

    for fp_new in sorted(dst_board.footprints, key=lambda f: f.ref):
        fp_old = src_board.fp(fp_new.ref)
        if fp_new.side != fp_old.side:
            flipped_refs.append(fp_new.ref)
        moved = (
            abs(fp_new.x - fp_old.x) > 1e-4
            or abs(fp_new.y - fp_old.y) > 1e-4
            or abs((fp_new.rotation - fp_old.rotation) % 360.0) > 1e-3
            or fp_new.side != fp_old.side
        )
        if not moved:
            continue
        # Altium uses +Y up while KiCad uses +Y down.
        apply_ops.append({
            "ref": fp_new.ref,
            "x_mm": round(fp_new.x, 4),
            "y_mm": round(-fp_new.y, 4),
            "rotation_deg": round(fp_new.rotation % 360.0, 3),
            "layer": "Top" if fp_new.side == "F" else "Bottom",
        })
        revert_ops.append({
            "ref": fp_old.ref,
            "x_mm": round(fp_old.x, 4),
            "y_mm": round(-fp_old.y, 4),
            "rotation_deg": round(fp_old.rotation % 360.0, 3),
            "layer": "Top" if fp_old.side == "F" else "Bottom",
        })

    if flipped_refs and not allow_flip:
        raise ApplyError(
            f"altium_plan enforces assembly level 1 (no side flip) by default; "
            f"{len(flipped_refs)} flipped footprints blocked: {', '.join(flipped_refs[:10])}. "
            "Pass allow_flip=True only after flip verification."
        )

    bundle_dir.mkdir(parents=True, exist_ok=True)
    apply_plan_path = bundle_dir / "altium_apply_plan.json"
    revert_plan_path = bundle_dir / "altium_revert_plan.json"
    precondition = {
        "input_board_path": str(resolved["input_board_path"]),
        "input_board_sha256": resolved["input_board_sha256"],
        "assembly_level": 2 if allow_flip else 1,
    }
    _atomic_write_text(
        apply_plan_path,
        json.dumps({"kind": "altium_apply_plan", "precondition": precondition, "operations": apply_ops},
                   indent=1, sort_keys=True),
    )
    _atomic_write_text(
        revert_plan_path,
        json.dumps({"kind": "altium_revert_plan", "precondition": precondition, "operations": revert_ops},
                   indent=1, sort_keys=True),
    )
    return {
        "operations": len(apply_ops),
        "flipped_refs": flipped_refs,
        "apply_plan": str(apply_plan_path),
        "revert_plan": str(revert_plan_path),
    }


def apply_run(
    run: str | Path,
    *,
    history_dir: str | Path | None = None,
    adapter: str = "kicad_file",
    target_path: str | Path | None = None,
    in_place: bool = False,
    use_routed: bool = True,
    allow_failed_gates: bool = False,
    force_stale: bool = False,
    allow_flip: bool = False,
    allow_large_deletion: bool = False,
    git_snapshot: bool = False,
    center_on_sheet: bool = False,
    dry_run: bool = False,
    allow_live_ipc: bool = False,
    ipc_client: Any = None,
) -> dict[str, Any]:
    """Apply a verified placement/routing run safely with full rollback metadata."""
    t0 = time.monotonic()
    if adapter not in ADAPTERS:
        raise ValueError(f"unknown adapter {adapter!r}; expected one of {ADAPTERS}")
    if in_place and target_path is not None:
        raise ValueError("pass either in_place=True or target_path, not both")

    resolved = resolve_run(run, use_routed=use_routed)
    rep = resolved["report"]
    q = rep.get("quality") or {}
    selected_stage = "routing" if (use_routed and "routing" in q) else ("placement" if "placement" in q else None)
    stage_status = (q.get(selected_stage) or {}).get("status") if selected_stage else None
    stage_approved = (stage_status == "approved") if selected_stage else bool(rep.get("passed", False))
    lint_m = (rep.get("metrics") or {}).get("lint") or {}
    lint_critical = int(lint_m.get("critical_errors") or 0) if (use_routed and lint_m.get("has_copper")) else 0
    passed_ok = bool(rep.get("passed", True)) if selected_stage else bool(rep.get("passed", False))
    if not allow_failed_gates:
        if not passed_ok or not stage_approved:
            failed_gates = [g["name"] for g in rep.get("gates", []) if not g.get("passed")]
            detail = ", ".join(failed_gates) or (f"{selected_stage}={stage_status}" if selected_stage else "passed=False")
            raise ApplyError(
                f"refusing to apply run with failed gates ({detail}); "
                "fix the run or pass allow_failed_gates=True explicitly"
            )
        if in_place and lint_critical > 0:
            raise ApplyError(
                f"refusing in-place apply with {lint_critical} critical lint error(s); "
                "resolve critical electrical/safety lint or pass allow_failed_gates=True explicitly"
            )

    input_path: Path = resolved["input_board_path"]
    input_sha: str | None = resolved["input_board_sha256"]
    artifact_path: Path = resolved["artifact_path"]
    artifact_sha: str = resolved["artifact_sha256"]
    reviewed_sidecars = resolved["artifact_sidecars"]

    if adapter == "kicad_ipc":
        client = _check_kicad_ipc(ipc_client=ipc_client)
        ipc_delta = _build_kicad_ipc_delta(input_path, artifact_path, allow_flip=allow_flip)
        if dry_run:
            return {
                "dry_run": True,
                "adapter": "kicad_ipc",
                "run_report": str(resolved["run_report_path"]),
                "artifact_path": str(artifact_path),
                "update_count": len(ipc_delta["update_items"]),
                "flip_count": len(ipc_delta["flip_items"]),
                "delta": ipc_delta,
            }
        if not allow_live_ipc:
            raise ApplyError(
                "kicad_ipc live mutation is opt-in; pass allow_live_ipc=True explicitly or use adapter='kicad_file'."
            )
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        apply_id = f"{input_path.stem}-{stamp}-{uuid4().hex[:6]}"
        hist_root = _default_history_dir(history_dir)
        entry_dir = hist_root / apply_id
        entry_dir.mkdir(parents=True, exist_ok=True)
        manifest = {
            "schema": SCHEMA,
            "schema_version": SCHEMA_VERSION,
            "apply_id": apply_id,
            "created_utc": datetime.now(UTC).isoformat(timespec="seconds"),
            "adapter": "kicad_ipc",
            "in_place": True,
            "state": "applying",
            "run_report": str(resolved["run_report_path"]),
            "artifact_kind": resolved["artifact_kind"],
            "artifact_path": str(artifact_path),
            "artifact_sha256": artifact_sha,
            "input_board_path": str(input_path),
            "input_board_sha256": input_sha,
            "target_path": str(input_path),
            "before_sha256": input_sha,
            "after_sha256": None,
            "ipc_delta": ipc_delta,
            "backup_files": [],
            "created_files": [],
            "reverted": False,
        }
        _atomic_write_text(entry_dir / "manifest.json", json.dumps(manifest, indent=1, sort_keys=True))
        try:
            tx_summary = _execute_kicad_ipc_transaction(client, ipc_delta)
        except ApplyError:
            manifest.update(state="rolled_back", reverted=True, reverted_utc=datetime.now(UTC).isoformat(timespec="seconds"))
            _atomic_write_text(entry_dir / "manifest.json", json.dumps(manifest, indent=1, sort_keys=True))
            raise
        manifest.update(
            state="applied",
            ipc_summary=tx_summary,
            elapsed_ms=round((time.monotonic() - t0) * 1000, 2),
        )
        _atomic_write_text(entry_dir / "manifest.json", json.dumps(manifest, indent=1, sort_keys=True))
        return manifest

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    apply_id = f"{input_path.stem}-{stamp}-{uuid4().hex[:6]}"
    hist_root = _default_history_dir(history_dir)
    entry_dir = hist_root / apply_id

    if adapter == "altium_plan":
        if center_on_sheet:
            raise ApplyError("center_on_sheet is only supported for adapter='kicad_file'")
        if dry_run:
            src_board = read_board(input_path)
            dst_board = read_board(artifact_path)
            flipped = [fp.ref for fp in dst_board.footprints if fp.side != src_board.fp(fp.ref).side]
            if flipped and not allow_flip:
                raise ApplyError(f"altium_plan dry-run blocked {len(flipped)} side flips (assembly level 1)")
            return {
                "dry_run": True, "adapter": adapter, "run_report": str(resolved["run_report_path"]),
                "artifact_kind": resolved["artifact_kind"], "artifact_path": str(artifact_path),
                "flipped_refs": flipped,
            }
        bundle = _build_altium_plan_bundle(resolved, entry_dir, allow_flip=allow_flip)
        manifest = {
            "schema": SCHEMA,
            "schema_version": SCHEMA_VERSION,
            "apply_id": apply_id,
            "created_utc": datetime.now(UTC).isoformat(timespec="seconds"),
            "adapter": adapter,
            "in_place": False,
            "run_report": str(resolved["run_report_path"]),
            "artifact_kind": resolved["artifact_kind"],
            "artifact_path": str(artifact_path),
            "artifact_sha256": artifact_sha,
            "input_board_path": str(input_path),
            "input_board_sha256": input_sha,
            "target_path": bundle["apply_plan"],
            "before_sha256": input_sha,
            "after_sha256": sha256_file(Path(bundle["apply_plan"])),
            "altium_bundle": bundle,
            "backup_files": [],
            "created_files": [bundle["apply_plan"], bundle["revert_plan"]],
            "reverted": False,
            "elapsed_ms": round((time.monotonic() - t0) * 1000, 2),
        }
        _atomic_write_text(entry_dir / "manifest.json", json.dumps(manifest, indent=1, sort_keys=True))
        return manifest

    # adapter == "kicad_file"
    if in_place:
        target = input_path
        if not target.is_file():
            raise ApplyError(f"in_place target board does not exist: {target}")
        live_sha = sha256_file(target)
        if input_sha and live_sha != input_sha and not force_stale:
            raise ApplyError(
                f"stale target board: {target} was modified since the run "
                f"(expected sha256 {input_sha[:12]}, live {live_sha[:12]}). "
                "Re-run placement on the latest board or pass force_stale=True."
            )
    else:
        if target_path is not None:
            target = Path(target_path).resolve()
            if target == input_path:
                raise ApplyError(
                    "target_path equals the original source board (principle P8); "
                    "pass in_place=True explicitly to overwrite with transactional backup"
                )
        else:
            suffix = ".routed.applied.kicad_pcb" if resolved["artifact_kind"] == "routed" else ".applied.kicad_pcb"
            target = input_path.with_name(f"{input_path.stem}{suffix}").resolve()
        live_sha = sha256_file(target) if target.is_file() else None

    if reviewed_sidecars is not None:
        target_sidecars = {suffix: sha256_file(target.with_suffix(suffix))
                           for suffix in SIDECARS if target.with_suffix(suffix).is_file()}
        if in_place and not _in_place_sidecars_match(target, artifact_path, target_sidecars, reviewed_sidecars):
            raise ApplyError("in-place target rules differ from the reviewed project rules")
        if not in_place and target_sidecars.keys() - reviewed_sidecars.keys():
            raise ApplyError("destination contains project rules outside the reviewed artifact")

    route_m = (rep.get("metrics") or {}).get("route") or {}
    unrouted_count = int(route_m.get("unrouted") or 0) if route_m else None
    dangling_count = int(route_m.get("drc_track_dangling") or 0) + int(route_m.get("drc_via_dangling") or 0)
    apply_warnings: list[str] = []
    if resolved["artifact_kind"] == "routed" and route_m:
        if unrouted_count and unrouted_count > 0:
            apply_warnings.append(
                f"Applied routed board is NOT fab-ready: {unrouted_count} unconnected item(s) remain "
                f"(coverage={route_m.get('coverage')}). Run diagnose -> fix -> re-route before fabrication."
            )
        if dangling_count > 0:
            apply_warnings.append(
                f"Applied routed board has {dangling_count} dangling track/via warning(s) in KiCad DRC."
            )

    if dry_run:
        return {
            "dry_run": True,
            "adapter": adapter,
            "in_place": in_place,
            "run_report": str(resolved["run_report_path"]),
            "artifact_kind": resolved["artifact_kind"],
            "artifact_path": str(artifact_path),
            "artifact_sha256": artifact_sha,
            "input_board_path": str(input_path),
            "input_board_sha256": input_sha,
            "target_path": str(target),
            "target_exists": target.is_file(),
            "target_live_sha256": live_sha,
            "warnings": apply_warnings,
        }

    # Center a staged copy and prove it before the destination is touched; the staged copy, not
    # the reviewed artifact, is what gets published, so the manifest SHA is the delivered board.
    sheet_centering: dict[str, Any] | None = None
    publish_path, publish_sha = artifact_path, artifact_sha
    if center_on_sheet:
        from .centering import center_verified

        staged = entry_dir / "centered" / artifact_path.name
        if sha256_file(artifact_path) != artifact_sha:
            raise ApplyError(f"{resolved['artifact_kind']} artifact changed before centering")
        try:
            sheet_centering = center_verified(artifact_path, staged, entry_dir / "centered" / "evidence")
        except (OSError, RuntimeError) as exc:
            raise ApplyError(f"sheet centering failed before apply; target untouched: {exc}") from exc
        if not sheet_centering["verified"]:
            raise ApplyError("sheet centering did not preserve the reviewed board; target untouched: "
                             + "; ".join(sheet_centering["reasons"]))
        publish_path, publish_sha = staged, sha256_file(staged)

    # User-boundary >20% footprint deletion gate (STRICTLY footprints, never tracks/vias!)
    deletion_gate: dict[str, Any] | None = None
    if target.is_file():
        from .release.git_snapshot import (
            DeletionGateError,
            check_user_boundary_deletion_gate,
        )

        try:
            deletion_gate = check_user_boundary_deletion_gate(
                target, publish_path, max_deletion_ratio=0.20, allow_large_deletion=allow_large_deletion
            )
        except DeletionGateError as exc:
            raise ApplyError(str(exc)) from exc

    # Optional isolated Git snapshot (refs/eai/snapshots/<apply_id>) via GIT_INDEX_FILE
    snapshot_meta: dict[str, Any] | None = None
    if git_snapshot and target.is_file():
        from .release.git_snapshot import create_isolated_git_snapshot

        snap_files = [target] + [target.with_suffix(s) for s in SIDECARS if target.with_suffix(s).is_file()]
        snap = create_isolated_git_snapshot(snap_files, label=apply_id)
        snapshot_meta = {
            "ok": snap.ok,
            "ref": snap.ref,
            "commit_sha": snap.commit_sha,
            "files": snap.files,
            "reason": snap.reason,
        }

    backup_dir = entry_dir / "backup"
    backup_files: list[dict[str, str]] = []
    created_files: list[str] = []

    # Step 1: Hermetic verified backup of any pre-existing target + sidecars before any mutation.
    if target.is_file():
        b_dst = backup_dir / target.name
        b_sha = _atomic_copy(target, b_dst)
        backup_files.append({"original": str(target), "backup": str(b_dst), "sha256": b_sha})
        for suf in SIDECARS:
            sc = target.with_suffix(suf)
            if sc.is_file():
                sc_b = backup_dir / sc.name
                sc_sha = _atomic_copy(sc, sc_b)
                backup_files.append({"original": str(sc), "backup": str(sc_b), "sha256": sc_sha})

    manifest = {
        "schema": SCHEMA,
        "schema_version": SCHEMA_VERSION,
        "apply_id": apply_id,
        "created_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "adapter": adapter,
        "in_place": in_place,
        "state": "applying",
        "run_report": str(resolved["run_report_path"]),
        "artifact_kind": resolved["artifact_kind"],
        "artifact_path": str(artifact_path),
        "artifact_sha256": artifact_sha,
        "published_path": str(publish_path),
        "input_board_path": str(input_path),
        "input_board_sha256": input_sha,
        "target_path": str(target),
        "before_sha256": live_sha,
        "after_sha256": publish_sha,
        "sheet_centering": sheet_centering,
        "deletion_gate": deletion_gate,
        "git_snapshot": snapshot_meta,
        "backup_files": backup_files,
        "created_files": [] if target.is_file() else [str(target)],
        "warnings": apply_warnings,
        "reverted": False,
    }
    # Written before the first destination write: an interrupted apply still leaves a revert record.
    _atomic_write_text(entry_dir / "manifest.json", json.dumps(manifest, indent=1, sort_keys=True))

    # Keep the baked-in rule files and the board together if a later copy fails.
    published = {}
    try:
        after_sha = _atomic_copy(publish_path, target, expected_sha256=publish_sha)
        published[target] = after_sha
        if not backup_files:
            created_files.append(str(target))
        if not in_place:
            backed_up_paths = {row["original"] for row in backup_files}
            for suf in SIDECARS:
                src_sc = artifact_path.with_suffix(suf)
                if reviewed_sidecars is not None:
                    if suf not in reviewed_sidecars:
                        continue
                    if not src_sc.is_file():
                        raise ApplyError(f"reviewed rule file disappeared: {src_sc}")
                elif not src_sc.is_file():
                    src_sc = input_path.with_suffix(suf)
                dst_sc = target.with_suffix(suf).resolve()
                if not src_sc.is_file() or src_sc.resolve() == dst_sc:
                    continue
                existed = dst_sc.is_file()
                if existed and str(dst_sc) not in backed_up_paths:
                    sc_b = backup_dir / dst_sc.name
                    sc_sha = _atomic_copy(dst_sc, sc_b)
                    backup_files.append({"original": str(dst_sc), "backup": str(sc_b), "sha256": sc_sha})
                    backed_up_paths.add(str(dst_sc))
                published[dst_sc] = _atomic_copy(src_sc, dst_sc, expected_sha256=(reviewed_sidecars or {}).get(suf))
                if not existed:
                    created_files.append(str(dst_sc))
    except (OSError, ApplyError):
        backups = {row["original"]: row for row in backup_files}
        for written, digest in reversed(list(published.items())):
            if not written.is_file() or sha256_file(written) != digest:
                raise ApplyError(f"destination changed during apply; retained backups in {backup_dir}") from None
            previous = backups.get(str(written))
            if previous is not None:
                _atomic_copy(Path(previous["backup"]), written, expected_sha256=previous["sha256"])
            else:
                written.unlink()
        manifest.update(state="rolled_back", reverted=True,
                        reverted_utc=datetime.now(UTC).isoformat(timespec="seconds"))
        _atomic_write_text(entry_dir / "manifest.json", json.dumps(manifest, indent=1, sort_keys=True))
        raise

    manifest.update(state="applied", after_sha256=after_sha, backup_files=backup_files, created_files=created_files,
                    elapsed_ms=round((time.monotonic() - t0) * 1000, 2))
    _atomic_write_text(entry_dir / "manifest.json", json.dumps(manifest, indent=1, sort_keys=True))
    return manifest


def list_applies(history_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """Return recorded apply manifests sorted newest first."""
    hist_root = _default_history_dir(history_dir)
    if not hist_root.is_dir():
        return []
    out = []
    for mf in hist_root.glob("*/manifest.json"):
        try:
            out.append(json.loads(mf.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    out.sort(key=lambda m: (m.get("created_utc", ""), m.get("apply_id", "")), reverse=True)
    return out


def revert_apply(
    apply_id: str = "latest",
    *,
    history_dir: str | Path | None = None,
    force: bool = False,
    ipc_client: Any = None,
) -> dict[str, Any]:
    """Revert a recorded apply transaction and prove restoration via SHA-256 (< 2 s gate)."""
    t0 = time.monotonic()
    hist_root = _default_history_dir(history_dir)

    if apply_id == "latest":
        active = [m for m in list_applies(hist_root) if not m.get("reverted")]
        if not active:
            raise ApplyError(f"no active (non-reverted) apply found in {hist_root}")
        manifest = active[0]
        manifest_path = hist_root / manifest["apply_id"] / "manifest.json"
    else:
        if not apply_id or "/" in apply_id or "\\" in apply_id or ".." in apply_id:
            raise ApplyError(f"invalid apply_id: {apply_id!r}")
        entry_resolved = (hist_root / apply_id).resolve()
        if entry_resolved.parent != hist_root:
            raise ApplyError(f"invalid apply_id path outside history_dir: {apply_id!r}")
        manifest_path = entry_resolved / "manifest.json"
        if not manifest_path.is_file():
            raise ApplyError(f"apply manifest not found: {manifest_path}")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    if manifest.get("reverted"):
        raise ApplyError(f"apply {manifest['apply_id']!r} was already reverted at {manifest.get('reverted_utc')}")

    target = Path(manifest["target_path"]).resolve()
    after_sha = manifest.get("after_sha256")
    if target.is_file() and after_sha and not force:
        live_sha = sha256_file(target)
        if live_sha != after_sha:
            raise ApplyError(
                f"target {target} was edited after apply (expected {after_sha[:12]}, live {live_sha[:12]}); "
                "pass force=True to overwrite post-apply changes"
            )

    restored: list[dict[str, str]] = []
    removed: list[str] = []

    if manifest["adapter"] == "kicad_ipc":
        client = _check_kicad_ipc(ipc_client=ipc_client)
        delta = manifest.get("ipc_delta") or {}
        if delta.get("revert_flip_items"):
            client.flip_items(delta["revert_flip_items"])
        if delta.get("revert_update_items"):
            client.update_items(delta["revert_update_items"])
        elapsed_ms = round((time.monotonic() - t0) * 1000, 2)
        manifest["reverted"] = True
        manifest["reverted_utc"] = datetime.now(UTC).isoformat(timespec="seconds")
        manifest["revert_elapsed_ms"] = elapsed_ms
        _atomic_write_text(manifest_path, json.dumps(manifest, indent=1, sort_keys=True))
        return {
            "reverted": True,
            "apply_id": manifest["apply_id"],
            "adapter": "kicad_ipc",
            "reverted_updates": len(delta.get("revert_update_items") or []),
            "reverted_flips": len(delta.get("revert_flip_items") or []),
            "elapsed_ms": elapsed_ms,
            "within_budget": elapsed_ms <= REVERT_BUDGET_S * 1000,
        }

    if manifest["adapter"] == "altium_plan":
        elapsed_ms = round((time.monotonic() - t0) * 1000, 2)
        manifest["reverted"] = True
        manifest["reverted_utc"] = datetime.now(UTC).isoformat(timespec="seconds")
        manifest["revert_elapsed_ms"] = elapsed_ms
        _atomic_write_text(manifest_path, json.dumps(manifest, indent=1, sort_keys=True))
        return {
            "reverted": True,
            "apply_id": manifest["apply_id"],
            "adapter": manifest["adapter"],
            "revert_plan": manifest["altium_bundle"]["revert_plan"],
            "elapsed_ms": elapsed_ms,
            "within_budget": elapsed_ms <= REVERT_BUDGET_S * 1000,
        }

    # Restore every backed-up file atomically with SHA-256 verification.
    for row in manifest.get("backup_files") or ():
        orig = Path(row["original"]).resolve()
        bak = Path(row["backup"]).resolve()
        if not bak.is_file():
            raise ApplyError(f"backup file missing for revert: {bak}")
        got = _atomic_copy(bak, orig, expected_sha256=row["sha256"])
        restored.append({"path": str(orig), "sha256": got})

    # Remove files newly created by a non-in-place apply.
    for created_raw in manifest.get("created_files") or ():
        created = Path(created_raw).resolve()
        if created.is_file():
            created.unlink()
            removed.append(str(created))

    # Verify final state matches pre-apply state (or input board untouched for copy apply).
    verified_sha = sha256_file(target) if target.is_file() else None
    if manifest.get("before_sha256") is not None and verified_sha != manifest["before_sha256"]:
        raise ApplyError(
            f"post-revert SHA-256 mismatch on {target}: expected {manifest['before_sha256']}, got {verified_sha}"
        )
    input_path = Path(manifest["input_board_path"]).resolve()
    input_untouched = (
        input_path.is_file() and manifest.get("input_board_sha256") == sha256_file(input_path)
    ) if manifest.get("input_board_sha256") else None

    elapsed_ms = round((time.monotonic() - t0) * 1000, 2)
    manifest["reverted"] = True
    manifest["reverted_utc"] = datetime.now(UTC).isoformat(timespec="seconds")
    manifest["revert_elapsed_ms"] = elapsed_ms
    _atomic_write_text(manifest_path, json.dumps(manifest, indent=1, sort_keys=True))
    return {
        "reverted": True,
        "apply_id": manifest["apply_id"],
        "adapter": manifest["adapter"],
        "in_place": manifest["in_place"],
        "target_path": str(target),
        "restored_sha256": verified_sha,
        "input_untouched": input_untouched,
        "restored_files": restored,
        "removed_files": removed,
        "elapsed_ms": elapsed_ms,
        "within_budget": elapsed_ms <= REVERT_BUDGET_S * 1000,
    }


def _cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="placer-apply", description="Safe reversible EDA apply & revert (F7)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_app = sub.add_parser("apply", help="Apply a verified placement/routing run")
    p_app.add_argument("run", help="Path to run directory or run_report.json")
    p_app.add_argument("--adapter", choices=ADAPTERS, default="kicad_file")
    p_app.add_argument("--target", default=None, help="Output file path (non-in-place)")
    p_app.add_argument("--in-place", action="store_true", help="Overwrite original board with atomic backup")
    p_app.add_argument("--placed-only", action="store_true", help="Apply placed board even if routed board exists")
    p_app.add_argument("--allow-failed-gates", action="store_true")
    p_app.add_argument("--force-stale", action="store_true")
    p_app.add_argument("--allow-flip", action="store_true")
    p_app.add_argument("--dry-run", action="store_true")
    p_app.add_argument("--history-dir", default=None)

    p_rev = sub.add_parser("revert", help="Revert a previous apply transaction (< 2s)")
    p_rev.add_argument("apply_id", nargs="?", default="latest")
    p_rev.add_argument("--force", action="store_true")
    p_rev.add_argument("--history-dir", default=None)

    p_ls = sub.add_parser("list", help="List recorded apply transactions")
    p_ls.add_argument("--history-dir", default=None)

    args = parser.parse_args(argv)
    if args.cmd == "apply":
        res = apply_run(
            args.run, history_dir=args.history_dir, adapter=args.adapter, target_path=args.target,
            in_place=args.in_place, use_routed=not args.placed_only,
            allow_failed_gates=args.allow_failed_gates, force_stale=args.force_stale,
            allow_flip=args.allow_flip, dry_run=args.dry_run,
        )
    elif args.cmd == "revert":
        res = revert_apply(args.apply_id, history_dir=args.history_dir, force=args.force)
    else:
        res = {"applies": list_applies(args.history_dir)}
    print(json.dumps(res, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(_cli())

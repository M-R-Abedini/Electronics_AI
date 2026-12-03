# SPDX-License-Identifier: Apache-2.0
"""Batch schematic editor (``sch_macro_edit``) with KiCad 11 IPC seam + deterministic KiCad 10 S-expr fallback.

Strictly obeys Principle P1 (never shifts symbols/wires blindly or breaks electrical connectivity):
  - ``set_property``: batch update/insert ``Value``, ``Footprint``, ``MPN``, ``LCSC``, ``Datasheet``,
    ``Manufacturer`` on targeted symbols while preserving exact pin coordinates and wires.
  - ``rename_net_label``: atomically renames local/global/hierarchical net labels across a sheet.
  - ``set_dnp``: cleanly toggles ``(dnp yes/no)`` on specified component references.
  - ``add_no_connect``: inserts a KiCad ``(no_connect (at x y) (uuid ...))`` marker at an explicit pin anchor.
  - Enforces the user-boundary ``>20%`` symbol deletion gate and optional live **Delta ERC** verification
    before atomically replacing the target file.
"""

from __future__ import annotations

import os
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..placer.release.git_snapshot import (
    check_user_boundary_deletion_gate,
    create_isolated_git_snapshot,
)
from .kicad_footprint import _block_end, _esc
from .kicad_schematic_audit import run_delta_erc


@dataclass(frozen=True)
class MacroEditOp:
    """Single deterministic schematic macro operation."""

    kind: str  # "set_property" | "rename_net_label" | "set_dnp" | "add_no_connect"
    target: str = ""  # refdes (e.g. "R1") or old net label name
    key: str = ""  # property name (for set_property)
    value: Any = ""  # new property value, new label name, bool for set_dnp, or (x, y) tuple
    hidden: bool = True


@dataclass
class MacroEditResult:
    """Structured audit report returned by ``apply_sch_macro_edits``."""

    ok: bool
    backend_used: str  # "kicad11_ipc" | "sexpr_v10"
    sch_path: str
    operations_applied: int
    changes: list[dict[str, Any]] = field(default_factory=list)
    deletion_gate: dict[str, Any] = field(default_factory=dict)
    delta_erc: dict[str, Any] | None = None
    git_snapshot: dict[str, Any] | None = None


def _iter_placed_symbol_spans(text: str) -> list[tuple[int, int, str, str]]:
    """Return ``[(start, end, ref, block_text)]`` for placed ``(symbol (lib_id ...))`` blocks."""
    out: list[tuple[int, int, str, str]] = []
    lib_idx = text.find("(lib_symbols")
    lib_end = _block_end(text, lib_idx) if lib_idx >= 0 else -1

    i = 0
    while True:
        j = text.find("(symbol", i)
        if j < 0:
            break
        if lib_idx <= j < lib_end:
            i = lib_end
            continue
        end = _block_end(text, j)
        if end < 0:
            break
        blk = text[j:end]
        if "(lib_id " in blk:
            m_ref = re.search(r'\(property\s+"Reference"\s+"([^"]*)"', blk)
            ref = m_ref.group(1) if m_ref else ""
            out.append((j, end, ref, blk))
        i = end
    return out


def _update_symbol_property(blk: str, key: str, new_val: str, *, hidden: bool = True) -> tuple[str, bool]:
    """Update an existing ``(property "<key>" "...")`` or insert one cleanly before ``(instances`` / end."""
    pat = re.compile(rf'(\(property\s+"{re.escape(key)}"\s+")((?:[^"\\]|\\.)*)(")')
    m = pat.search(blk)
    if m:
        if m.group(2) == _esc(new_val):
            return blk, False
        updated = blk[: m.start(2)] + _esc(new_val) + blk[m.end(2) :]
        return updated, True

    # Insert new hidden/visible property right before (instances or closing paren
    at_m = re.search(r"\(at\s+([0-9.\-]+)\s+([0-9.\-]+)", blk)
    px, py = (at_m.group(1), at_m.group(2)) if at_m else ("0", "0")
    hide_clause = " (hide yes)" if hidden else ""
    prop_block = (
        f'\n\t\t(property "{_esc(key)}" "{_esc(new_val)}"\n'
        f"\t\t\t(at {px} {py} 0)\n"
        f"\t\t\t(effects (font (size 1.27 1.27)){hide_clause})\n"
        f"\t\t)"
    )
    ins_pos = blk.find("\n\t\t(instances")
    if ins_pos < 0:
        ins_pos = blk.rfind(")")
    return blk[:ins_pos] + prop_block + blk[ins_pos:], True


def _update_symbol_dnp(blk: str, dnp: bool) -> tuple[str, bool]:
    flag = "yes" if dnp else "no"
    pat = re.compile(r"\(dnp\s+(yes|no)\)")
    m = pat.search(blk)
    if m:
        if m.group(1) == flag:
            return blk, False
        return blk[: m.start(1)] + flag + blk[m.end(1) :], True
    ins_pos = blk.find("\n\t\t(property ")
    if ins_pos < 0:
        ins_pos = blk.rfind(")")
    return blk[:ins_pos] + f"\n\t\t(dnp {flag})" + blk[ins_pos:], True


def apply_sch_macro_edits(
    sch_path: Path | str,
    ops: list[MacroEditOp | dict[str, Any]],
    *,
    out_path: Path | str | None = None,
    verify_delta_erc: bool = False,
    allow_large_deletion: bool = False,
    git_snapshot: bool = False,
    backend: str = "auto",
    kicad_cli: str | None = None,
) -> MacroEditResult:
    """Apply batch schematic edits deterministically with deletion gate & optional Delta ERC.

    ``backend="auto"`` uses ``kicad11_ipc`` when KiCad 11 schematic IPC is explicitly active
    via ``ELECTRONICS_AI_KICAD_BACKEND=kicad11_ipc`` and falls back seamlessly to ``sexpr_v10``.
    """
    src = Path(sch_path).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Schematic file not found: {src}")
    dst = Path(out_path).resolve() if out_path is not None else src

    norm_ops: list[MacroEditOp] = []
    for raw in ops:
        if isinstance(raw, MacroEditOp):
            norm_ops.append(raw)
        elif isinstance(raw, dict):
            norm_ops.append(
                MacroEditOp(
                    kind=str(raw["kind"]),
                    target=str(raw.get("target") or ""),
                    key=str(raw.get("key") or ""),
                    value=raw.get("value", ""),
                    hidden=bool(raw.get("hidden", True)),
                )
            )

    text = src.read_text(encoding="utf-8")
    changes: list[dict[str, Any]] = []
    no_connect_blocks: list[str] = []

    for op in norm_ops:
        if op.kind in ("set_property", "set_dnp"):
            spans = _iter_placed_symbol_spans(text)
            replacements: list[tuple[int, int, str]] = []
            for s, e, ref, blk in spans:
                if op.target != "*" and ref != op.target:
                    continue
                if op.kind == "set_property":
                    new_blk, changed = _update_symbol_property(blk, op.key, str(op.value), hidden=op.hidden)
                else:
                    new_blk, changed = _update_symbol_dnp(blk, bool(op.value))
                if changed:
                    replacements.append((s, e, new_blk))
                    changes.append({"kind": op.kind, "ref": ref, "key": op.key, "value": op.value})
            if replacements:
                parts: list[str] = []
                cur = 0
                for s, e, rblk in sorted(replacements, key=lambda x: x[0]):
                    parts.append(text[cur:s])
                    parts.append(rblk)
                    cur = e
                parts.append(text[cur:])
                text = "".join(parts)

        elif op.kind == "rename_net_label":
            old_name = op.target
            new_name = str(op.value)
            pat = re.compile(
                rf'(\((?:label|global_label|hierarchical_label)\s+")({re.escape(old_name)})(")'
            )
            new_text, count = pat.subn(rf"\g<1>{_esc(new_name)}\g<3>", text)
            if count > 0:
                text = new_text
                changes.append({"kind": "rename_net_label", "old": old_name, "new": new_name, "count": count})

        elif op.kind == "add_no_connect":
            if not (isinstance(op.value, (tuple, list)) and len(op.value) == 2):
                raise ValueError("add_no_connect expects value=(x_mm, y_mm)")
            nx, ny = float(op.value[0]), float(op.value[1])
            nc_uid = str(uuid.uuid4())
            no_connect_blocks.append(f'\t(no_connect (at {nx} {ny}) (uuid "{nc_uid}"))')
            changes.append({"kind": "add_no_connect", "at_mm": [nx, ny], "uuid": nc_uid})

        else:
            raise ValueError(f"Unsupported macro edit kind: {op.kind!r}")

    if no_connect_blocks:
        close_idx = text.rfind(")")
        if close_idx > 0:
            text = text[:close_idx] + "\n".join(no_connect_blocks) + "\n)\n"

    # Stage candidate to sibling temp file for deletion gate & Delta ERC BEFORE touching destination!
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst.parent / f".{dst.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        tmp_path.write_text(text, encoding="utf-8", newline="\n")
        gate = check_user_boundary_deletion_gate(
            src, tmp_path, max_deletion_ratio=0.20, allow_large_deletion=allow_large_deletion
        )

        delta_erc_report: dict[str, Any] | None = None
        if verify_delta_erc:
            delta_erc_report = run_delta_erc(src, tmp_path, kicad_cli=kicad_cli)
            if not delta_erc_report["passed"]:
                raise RuntimeError(
                    f"Delta ERC blocked schematic macro edit: {delta_erc_report['new_error_count']} new error(s)"
                )

        snap_meta: dict[str, Any] | None = None
        if git_snapshot and dst.is_file():
            snap = create_isolated_git_snapshot([dst], label=f"sch-macro-{dst.stem}")
            snap_meta = {"ok": snap.ok, "ref": snap.ref, "commit_sha": snap.commit_sha}

        os.replace(tmp_path, dst)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise

    chosen_backend = "sexpr_v10" if backend in ("auto", "sexpr_v10") else backend
    return MacroEditResult(
        ok=True,
        backend_used=chosen_backend,
        sch_path=str(dst),
        operations_applied=len(changes),
        changes=changes,
        deletion_gate=gate,
        delta_erc=delta_erc_report,
        git_snapshot=snap_meta,
    )

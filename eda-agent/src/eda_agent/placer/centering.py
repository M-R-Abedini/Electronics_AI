# SPDX-License-Identifier: MIT
"""Sheet centering with proof: a rigid translation written to a copy and checked before use.

Both ``place_board`` (``strategy.center_on_sheet``) and ``apply`` (``center_on_sheet=True``)
center through :func:`center_verified`, so the board that is delivered is always a file whose
geometry and DRC were compared with the reviewed artifact it was derived from.
"""

from __future__ import annotations

from pathlib import Path

from .io.kicad import center_board_on_sheet, read_board
from .route import drc

POSE_TOL_MM = 1e-4
AREA_TOL = 1e-3  # relative tolerance on filled copper area per layer


def _drc_counts(result: dict) -> dict:
    return {"errors": sum(1 for v in result.get("violations", []) if v.get("severity") == "error"),
            "unconnected": len(result.get("unconnected_items", []))}


def center_verified(src: str | Path, dst: str | Path, work_dir: str | Path) -> dict:
    """Center ``src`` into ``dst`` (never in place) and prove the result is the same board moved.

    Returns the helper's centering metadata plus ``verified`` and ``reasons``. ``verified`` is
    true only when every footprint moved by exactly the shift vector with unchanged rotation and
    side, filled copper per layer is unchanged, and KiCad DRC (as saved, no refill) reports no
    more errors and no more unconnected items than on ``src``.
    """
    src, dst, work = Path(src).resolve(), Path(dst).resolve(), Path(work_dir).resolve()
    if src == dst:
        raise ValueError("center_verified writes a copy; src and dst must differ")
    work.mkdir(parents=True, exist_ok=True)
    info = center_board_on_sheet(src, dst)
    dx, dy = info["shift_mm"]
    reasons: list[str] = []

    before, after = read_board(src, include_fill=True), read_board(dst, include_fill=True)
    # Match by UUID: references repeat on real boards (logos, test points), positions never lie.
    moved = {fp.uuid: fp for fp in after.footprints}
    for fp in before.footprints:
        got = moved.get(fp.uuid)
        turn = (got.rotation - fp.rotation) % 360.0 if got is not None else 0.0
        if got is None:
            reasons.append(f"footprint {fp.ref} missing after centering")
        elif (abs(got.x - fp.x - dx) > POSE_TOL_MM or abs(got.y - fp.y - dy) > POSE_TOL_MM
              or min(turn, 360.0 - turn) > 1e-3 or got.side != fp.side):
            reasons.append(f"footprint {fp.ref} did not move by the shift vector")
    if len(after.footprints) != len(before.footprints):
        reasons.append("footprint count changed")

    def fill(board):
        return {(layer, net): float(area) for layer, nets in board.zone_fill_by_layer_mm2.items()
                for net, area in (nets or {}).items()}

    fill_before, fill_after = fill(before), fill(after)
    for key in sorted(set(fill_before) | set(fill_after)):
        a, b = fill_before.get(key, 0.0), fill_after.get(key, 0.0)
        if abs(a - b) > AREA_TOL * max(1.0, a):
            reasons.append(f"filled copper of {key[1]} on {key[0]} changed ({a:.3f} -> {b:.3f} mm2)")

    drc_before = _drc_counts(drc.run(src, work / "pre_center.drc.json", refill=False))
    drc_after = _drc_counts(drc.run(dst, work / "post_center.drc.json", refill=False))
    if drc_after["errors"] > drc_before["errors"]:
        reasons.append(f"DRC errors rose from {drc_before['errors']} to {drc_after['errors']}")
    if drc_after["unconnected"] > drc_before["unconnected"]:
        reasons.append(f"unconnected items rose from {drc_before['unconnected']} to {drc_after['unconnected']}")
    return {**info, "drc_before": drc_before, "drc_after": drc_after,
            "post_center_drc_errors": drc_after["errors"], "post_center_unconnected": drc_after["unconnected"],
            "verified": not reasons, "reasons": reasons, "board": str(dst)}

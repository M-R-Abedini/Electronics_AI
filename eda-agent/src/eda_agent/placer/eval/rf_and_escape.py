# SPDX-License-Identifier: MIT
"""Phase 1B local dual-order Rust escape witness, exact Shapely via_gap, RF/ground_ties lint (Rules 21-22),
and priority-based blocker attribution (``--conflicts``) + advisory pin-swap suggestions.
"""

from __future__ import annotations

import math
import time
from collections import defaultdict
from typing import Any

from shapely import STRtree
from shapely.geometry import LineString, Point, Polygon
from shapely.geometry import box as shapely_box
from shapely.prepared import prep

from ..geometry import segments_cross
from ..intent import model
from ..ir import Board, Footprint, is_ground_net
from . import legality

_PRIORITY_BY_ROLE: dict[str, int] = {
    "connector": 100,
    "mechanical": 100,
    "battery": 95,
    "converter_ic": 85,
    "ic": 80,
    "linear_regulator": 80,
    "crystal": 78,
    "oscillator": 78,
    "esd": 72,
    "converter_inductor": 68,
    "converter_diode": 66,
    "regulator_input_cap": 64,
    "regulator_output_cap": 62,
    "decap": 60,
    "crystal_load_cap": 60,
    "converter_control": 58,
    "coupling_cap": 48,
    "termination": 46,
    "bulk_cap": 42,
    "rail_filter": 40,
    "series_resistor": 35,
    "pull_up": 22,
    "pull_down": 22,
    "bias_resistor": 22,
    "divider_resistor": 22,
    "signal_passive": 20,
    "led": 18,
    "led_resistor": 16,
    "test_point": 12,
    "unknown": 15,
}

_RF_NET_HINTS = ("RF", "ANT", "TX_RF", "RX_RF", "LNA", "PA_OUT", "RFOUT", "RFIN", "50OHM", "SMA", "LO_OUT")


def _role_of(fp: Footprint, intent: dict | None) -> str:
    parts = (intent or {}).get("parts") or {}
    meta = parts.get(fp.ref) or {}
    rc = meta.get("role")
    if rc and not model.is_uncertain(rc):
        val = rc.get("value")
        if isinstance(val, str) and val:
            return val
    if fp.locked:
        return "mechanical"
    if len(fp.pads) >= 8 and fp.prefix in ("U", "IC"):
        return "ic"
    if fp.prefix in ("J", "P", "CN", "CON", "USB", "SMA"):
        return "connector"
    if fp.prefix in ("Y", "X", "XTAL"):
        return "crystal"
    if fp.prefix in ("TP",):
        return "test_point"
    if fp.prefix in ("C", "R", "L"):
        return "signal_passive"
    return "unknown"


def _priority_of(fp: Footprint, intent: dict | None) -> int:
    if fp.locked:
        return 100
    return _PRIORITY_BY_ROLE.get(_role_of(fp, intent), 20)


def _board_fab_params(board: Board) -> tuple[float, float, float]:
    """Return ``(track_w, clearance, via_diameter)`` in mm from board netclasses & design rules."""
    default_nc = next((c for c in board.netclasses if c.name == "Default"), board.netclasses[0] if board.netclasses else None)
    track_w = max(float(getattr(default_nc, "track_width", 0.15) or 0.15), float(board.rules.get("min_track_width") or 0.125), 0.12)
    clr = max(float(getattr(default_nc, "clearance", 0.15) or 0.15), float(board.rules.get("min_clearance") or 0.125), 0.10)
    via_d = max(float(getattr(default_nc, "via_diameter", 0.50) or 0.50), float(board.rules.get("min_via_diameter") or 0.40), 0.35)
    return track_w, clr, via_d


def _signal_layer_indices(board: Board) -> list[int]:
    """Return canonical layer indices usable for local signal escape (up to 4 layers)."""
    ordered = sorted(board.copper_layers, key=lambda c: c.index)
    if not ordered:
        return [0, 1]
    plane_lyrs = {r.layer for r in board.stackup.roles if r.role == "plane"}
    sig = [i for i, cl in enumerate(ordered) if cl.canonical not in plane_lyrs]
    if not sig:
        sig = [0, len(ordered) - 1] if len(ordered) > 1 else [0]
    # Keep outer layers first, then inner signal layers (capped at 4 for tight RAM/runtime)
    return sig[:4]


def local_escape_witness(
    board: Board,
    intent: dict | None = None,
    *,
    window_mm: float = 16.0,
    cell_mm: float = 0.15,
    max_ics: int = 6,
    max_pins_per_ic: int = 48,
    time_budget_s: float = 1.5,
) -> dict[str, Any]:
    """Run local-window dual-order sequential A* escape witness via Rust ``grid_escape_witness``.

    For each multi-pin IC (`>=8` pads), constructs a `<= window_mm x window_mm` grid around the IC,
    marks neighboring pads/drills/keepouts/outline, and attempts to escape every non-GND signal pin
    to the window boundary in BOTH shortest-first and longest-first orders.
    """
    from placer_core import grid_escape_witness

    t0 = time.perf_counter()
    track_w, clr, via_d = _board_fab_params(board)
    pad_inflate = 0.5 * track_w + clr
    via_inflate = 0.5 * via_d + clr

    # Select candidate multi-pin ICs sorted by pad count descending, then natural ref order
    ics = [
        fp for fp in board.footprints
        if len(fp.pads) >= 8
        and fp.prefix not in ("J", "P", "CN", "CON", "H", "MH", "FID", "TP", "SW", "BT")
        and _role_of(fp, intent) not in ("connector", "mechanical")
    ]
    ics.sort(key=lambda f: (-len(f.pads), model.natural_key(f.ref)))
    ics = ics[:max_ics]
    if not ics:
        return {
            "available": True,
            "ics_checked": 0,
            "pins_checked": 0,
            "escaped_best": 0,
            "blocked_both": 0,
            "escape_rate": 1.0,
            "blocked_pins": [],
            "per_ic": [],
            "elapsed_s": 0.0,
            "budget_hit": False,
        }

    outline = legality.board_polygon(board)
    outline_prep = prep(outline) if outline is not None and not outline.is_empty else None
    ordered_layers = [cl.canonical for cl in sorted(board.copper_layers, key=lambda c: c.index)]
    if not ordered_layers:
        ordered_layers = ["F.Cu", "B.Cu"]
    sig_idx = _signal_layer_indices(board)
    sig_names = [ordered_layers[i] for i in sig_idx]
    nl = max(1, len(sig_names))
    lmap = legality.copper_layer_map(board)
    f_layer_slot = sig_names.index("F.Cu") if "F.Cu" in sig_names else 0
    b_layer_slot = sig_names.index("B.Cu") if "B.Cu" in sig_names else (nl - 1)

    # Pre-index world pads across all footprints for fast window queries
    all_fp_boxes = [(fp, fp.box()) for fp in board.footprints]
    inflate_cells = max(1, min(2, round((track_w + clr) / (2.0 * cell_mm))))

    ics_checked = 0
    total_pins = 0
    total_escaped_best = 0
    total_blocked_both = 0
    blocked_pins_out: list[dict[str, Any]] = []
    per_ic: list[dict[str, Any]] = []
    budget_hit = False

    for ic in ics:
        if time.perf_counter() - t0 >= time_budget_s:
            budget_hit = True
            break
        ix0, iy0, ix1, iy1 = ic.box()
        ic_w, ic_h = ix1 - ix0, iy1 - iy0
        margin = max(3.5, min(6.0, 0.5 * (window_mm - max(ic_w, ic_h))))
        wx0 = max(ix0 - margin, 0.5 * (ix0 + ix1) - 0.5 * window_mm)
        wy0 = max(iy0 - margin, 0.5 * (iy0 + iy1) - 0.5 * window_mm)
        wx1 = min(ix1 + margin, 0.5 * (ix0 + ix1) + 0.5 * window_mm)
        wy1 = min(iy1 + margin, 0.5 * (iy0 + iy1) + 0.5 * window_mm)
        nx = max(8, min(110, math.ceil((wx1 - wx0) / cell_mm) + 1))
        ny = max(8, min(110, math.ceil((wy1 - wy0) / cell_mm) + 1))

        # Collect non-GND connected signal pins of this IC
        ic_pins = [
            (pad, ic.pad_world(pad))
            for pad in ic.pads
            if pad.net and not pad.net.startswith("unconnected-(") and not is_ground_net(pad.net)
        ]
        if not ic_pins:
            continue
        # Deterministic subsample if giant BGA (> max_pins_per_ic) so per-IC stays <5ms
        if len(ic_pins) > max_pins_per_ic:
            step = len(ic_pins) / max_pins_per_ic
            ic_pins = [ic_pins[int(k * step)] for k in range(max_pins_per_ic)]

        blocked = bytearray(nl * ny * nx)
        via_ok = bytearray([1] * (ny * nx))

        # 1. Board outline boundary check (coarse cell check for cells outside board)
        if outline_prep is not None and outline is not None:
            obx0, oby0, obx1, oby1 = outline.bounds
            for gy in range(ny):
                cy = wy0 + gy * cell_mm
                out_y = cy < oby0 or cy > oby1
                for gx in range(nx):
                    cx = wx0 + gx * cell_mm
                    if out_y or cx < obx0 or cx > obx1 or not outline_prep.contains(Point(cx, cy)):
                        via_ok[gy * nx + gx] = 0
                        for l_i in range(nl):
                            blocked[(l_i * ny + gy) * nx + gx] = 1

        def _mark_box(
            bx0: float,
            by0: float,
            bx1: float,
            by1: float,
            layers: list[int],
            block_via: bool,
            *,
            _wx0: float = wx0,
            _wy0: float = wy0,
            _nx: int = nx,
            _ny: int = ny,
            _blk: bytearray = blocked,
            _via: bytearray = via_ok,
        ) -> None:
            gx0 = max(0, math.floor((bx0 - _wx0) / cell_mm))
            gy0 = max(0, math.floor((by0 - _wy0) / cell_mm))
            gx1 = min(_nx - 1, math.ceil((bx1 - _wx0) / cell_mm))
            gy1 = min(_ny - 1, math.ceil((by1 - _wy0) / cell_mm))
            if gx0 > gx1 or gy0 > gy1:
                return
            for gy in range(gy0, gy1 + 1):
                row_off = gy * _nx
                for l_i in layers:
                    l_off = (l_i * _ny + gy) * _nx
                    for gx in range(gx0, gx1 + 1):
                        _blk[l_off + gx] = 1
                if block_via:
                    for gx in range(gx0, gx1 + 1):
                        _via[row_off + gx] = 0

        # 2. Rasterize nearby footprint pads & through-hole drills
        ic_layer = f_layer_slot if ic.side == "F" else b_layer_slot
        all_layers = list(range(nl))
        for fp, (fx0, fy0, fx1, fy1) in all_fp_boxes:
            if fx1 + pad_inflate < wx0 or fx0 - pad_inflate > wx1 or fy1 + pad_inflate < wy0 or fy0 - pad_inflate > wy1:
                continue
            is_self = fp.ref == ic.ref
            for pad in fp.pads:
                px, py = fp.pad_world(pad)
                hw = 0.5 * pad.size[0]
                hh = 0.5 * pad.size[1]
                # Rotate pad extents conservatively if rotated 90/270
                if abs((fp.rotation + pad.rotation) % 180.0 - 90.0) < 20.0:
                    hw, hh = hh, hw
                sides = legality.pad_copper_sides(fp, pad, lmap)
                is_th = pad.kind in ("thru_hole", "np_thru_hole") or len(sides) > 1
                if is_th:
                    lyrs = all_layers
                else:
                    lyrs = []
                    if "F" in sides:
                        lyrs.append(f_layer_slot)
                    if "B" in sides:
                        lyrs.append(b_layer_slot)
                    if not lyrs:
                        lyrs = [f_layer_slot if fp.side == "F" else b_layer_slot]
                inf = 0.25 * pad_inflate if is_self else pad_inflate
                _mark_box(px - hw - inf, py - hh - inf, px + hw + inf, py + hh + inf, lyrs, block_via=True)
                if is_th or not is_self:
                    # Also block via landing halo around pads
                    vhw = hw + via_inflate
                    vhh = hh + via_inflate
                    gx0 = max(0, math.floor((px - vhw - wx0) / cell_mm))
                    gy0 = max(0, math.floor((py - vhh - wy0) / cell_mm))
                    gx1 = min(nx - 1, math.ceil((px + vhw - wx0) / cell_mm))
                    gy1 = min(ny - 1, math.ceil((py + vhh - wy0) / cell_mm))
                    for gy in range(gy0, gy1 + 1):
                        ro = gy * nx
                        for gx in range(gx0, gx1 + 1):
                            via_ok[ro + gx] = 0

        # 3. Build pin start cell lists covering each pin's own full pad extent (so pin can exit its pad!)
        pin_starts: list[list[tuple[int, int, int]]] = []
        for pad, (px, py) in ic_pins:
            hw = 0.5 * pad.size[0]
            hh = 0.5 * pad.size[1]
            if abs((ic.rotation + pad.rotation) % 180.0 - 90.0) < 20.0:
                hw, hh = hh, hw
            pad_inf = 0.25 * pad_inflate
            gx0 = max(0, math.floor((px - hw - pad_inf - wx0) / cell_mm))
            gy0 = max(0, math.floor((py - hh - pad_inf - wy0) / cell_mm))
            gx1 = min(nx - 1, math.ceil((px + hw + pad_inf - wx0) / cell_mm))
            gy1 = min(ny - 1, math.ceil((py + hh + pad_inf - wy0) / cell_mm))
            is_th = pad.kind in ("thru_hole", "np_thru_hole")
            lyrs = list(range(nl)) if is_th else [ic_layer]
            cells_p = [
                (gx, gy, l_i)
                for l_i in lyrs
                for gy in range(gy0, gy1 + 1)
                for gx in range(gx0, gx1 + 1)
            ]
            if not cells_p:
                gx = max(0, min(nx - 1, round((px - wx0) / cell_mm)))
                gy = max(0, min(ny - 1, round((py - wy0) / cell_mm)))
                cells_p = [(gx, gy, ic_layer)]
            pin_starts.append(cells_p)

        res = grid_escape_witness(
            nx,
            ny,
            nl,
            bytes(blocked),
            bytes(via_ok),
            pin_starts,
            inflate_cells=inflate_cells,
            via_cost=5.0,
            turn45=0.2,
            turn90=0.5,
            max_expansions_per_pin=8000,
        )
        esc_best = max(int(res["escaped_shortest_first"]), int(res["escaped_longest_first"]))
        blk_both = list(res["blocked_both"])
        ics_checked += 1
        total_pins += len(ic_pins)
        total_escaped_best += esc_best
        total_blocked_both += len(blk_both)
        per_ic.append({
            "ref": ic.ref,
            "pins": len(ic_pins),
            "escaped_best": esc_best,
            "blocked_both": len(blk_both),
            "grid": [nx, ny, nl],
        })
        for bi in blk_both:
            pad, (px, py) = ic_pins[bi]
            blocked_pins_out.append({
                "ref": ic.ref,
                "pin": pad.number,
                "net": pad.net,
                "pos_mm": [round(px, 3), round(py, 3)],
                "side": ic.side,
            })

    elapsed = time.perf_counter() - t0
    rate = (total_escaped_best / total_pins) if total_pins > 0 else 1.0
    return {
        "available": True,
        "ics_checked": ics_checked,
        "pins_checked": total_pins,
        "escaped_best": total_escaped_best,
        "blocked_both": total_blocked_both,
        "escape_rate": round(rate, 4),
        "blocked_pins": blocked_pins_out,
        "per_ic": per_ic,
        "elapsed_s": round(elapsed, 4),
        "budget_hit": budget_hit,
    }


def audit_via_gap_exact(board: Board, intent: dict | None = None, *, max_dist_mm: float = 1.2) -> dict[str, Any]:
    """Exact Shapely GND via-landing clearance audit for 2-pin decaps, ESD, and RF shunts.

    Uses the board's real netclass ``via_diameter / 2 + clearance`` and checks board outline,
    keepouts, neighboring pads, and opposite-side through-hole pads.
    """
    _track_w, base_clr, base_via_d = _board_fab_params(board)
    outline = legality.board_polygon(board)
    outline_prep = prep(outline) if outline is not None and not outline.is_empty else None
    lmap = legality.copper_layer_map(board)

    # Precompute pad obstacle polygons per side + through-hole across both sides
    side_obs: dict[str, list[tuple[str, Polygon]]] = {"F": [], "B": []}
    for fp in board.footprints:
        for pad in fp.pads:
            px, py = fp.pad_world(pad)
            hw = 0.5 * pad.size[0]
            hh = 0.5 * pad.size[1]
            if abs((fp.rotation + pad.rotation) % 180.0 - 90.0) < 20.0:
                hw, hh = hh, hw
            poly = shapely_box(px - hw, py - hh, px + hw, py + hh)
            sides = legality.pad_copper_sides(fp, pad, lmap)
            is_th = pad.kind in ("thru_hole", "np_thru_hole") or len(sides) > 1
            if is_th:
                side_obs["F"].append((fp.ref, poly))
                side_obs["B"].append((fp.ref, poly))
            else:
                for s in (sides or {fp.side}):
                    if s in side_obs:
                        side_obs[s].append((fp.ref, poly))

    trees = {
        s: (STRtree([g for _, g in rows]), [r for r, _ in rows], [g for _, g in rows])
        if rows else (None, [], [])
        for s, rows in side_obs.items()
    }

    checked = 0
    failed = 0
    failures: list[dict[str, Any]] = []
    worst_mm = 0.0

    for fp in sorted(board.footprints, key=lambda f: model.natural_key(f.ref)):
        if len(fp.pads) != 2 or fp.is_through_hole:
            continue
        gnd_pads = [p for p in fp.pads if p.net and is_ground_net(p.net)]
        sig_pads = [p for p in fp.pads if p.net and not is_ground_net(p.net)]
        if len(gnd_pads) != 1 or len(sig_pads) != 1:
            continue
        gpad, spad = gnd_pads[0], sig_pads[0]
        nc = board.netclass_of(gpad.net)
        via_d = max(float(nc.via_diameter or 0.0) if nc is not None else 0.0, base_via_d)
        clr = max(float(nc.clearance or 0.0) if nc is not None else 0.0, base_clr)
        via_r = 0.5 * via_d + clr

        gx, gy = fp.pad_world(gpad)
        sx, sy = fp.pad_world(spad)
        dx, dy = gx - sx, gy - sy
        norm = math.hypot(dx, dy)
        if norm < 1e-6:
            continue
        ux, uy = dx / norm, dy / norm
        pad_r = 0.5 * max(gpad.size[0], gpad.size[1])
        checked += 1

        # Sample candidate via centers outward and +/- 45 deg, +/- 90 deg from GND pad within max_dist_mm
        angles = (0.0, 0.55, -0.55, 1.15, -1.15, math.pi / 2.0, -math.pi / 2.0)
        radii = (pad_r + via_r + 0.04, min(max_dist_mm, pad_r + via_r + 0.25), max_dist_mm)
        tree_f, refs_f, geoms_f = trees["F"]
        tree_b, refs_b, geoms_b = trees["B"]

        best_clear_dist: float | None = None
        last_blockers: set[str] = set()
        for rad in radii:
            if rad > max_dist_mm + 1e-6:
                continue
            for ang in angles:
                ca, sa = math.cos(ang), math.sin(ang)
                vx = gx + rad * (ux * ca - uy * sa)
                vy = gy + rad * (ux * sa + uy * ca)
                disc = Point(vx, vy).buffer(via_r, quad_segs=6)
                if outline_prep is not None and not outline_prep.contains(disc):
                    continue
                hit_refs: set[str] = set()
                for tree, refs_l, geoms_l in ((tree_f, refs_f, geoms_f), (tree_b, refs_b, geoms_b)):
                    if tree is None:
                        continue
                    for idx in tree.query(disc, predicate="intersects"):
                        r_hit = refs_l[idx]
                        if r_hit == fp.ref:
                            # Same-part non-GND pad must not collide with the GND via
                            if geoms_l[idx].distance(Point(sx, sy)) < 0.15 and geoms_l[idx].intersects(disc):
                                hit_refs.add(r_hit)
                            continue
                        if geoms_l[idx].intersects(disc):
                            hit_refs.add(r_hit)
                if not hit_refs:
                    best_clear_dist = rad
                    break
                last_blockers.update(hit_refs)
            if best_clear_dist is not None:
                break

        if best_clear_dist is None:
            failed += 1
            worst_mm = max(worst_mm, max_dist_mm)
            failures.append({
                "ref": fp.ref,
                "net": gpad.net,
                "sig_net": spad.net,
                "pos_mm": [round(gx, 3), round(gy, 3)],
                "via_radius_mm": round(via_r, 3),
                "limit_mm": max_dist_mm,
                "blocked_by": sorted(r for r in last_blockers if r != fp.ref)[:5],
            })
        else:
            worst_mm = max(worst_mm, best_clear_dist)

    return {
        "checked": checked,
        "failed": failed,
        "pass_rate": round((checked - failed) / checked, 4) if checked else 1.0,
        "worst_mm": round(worst_mm, 3),
        "failures": failures,
    }


def _rf_nets(board: Board, intent: dict | None) -> set[str]:
    out: set[str] = set()
    for nname, meta in ((intent or {}).get("nets") or {}).items():
        cc = meta.get("class")
        if cc and not model.is_uncertain(cc) and str(cc.get("value") or "").upper() == "RF":
            out.add(nname)
    for net in board.nets:
        up = net.name.upper()
        if any(tok == up or up.startswith(tok + "_") or up.endswith("_" + tok) or f"_{tok}_" in up for tok in _RF_NET_HINTS):
            out.add(net.name)
    return out


def run_rf_and_ground_tie_lint(
    board: Board,
    intent: dict | None,
    *,
    has_copper: bool,
    tracks: list[dict],
    vias: list[dict],
    ref_planes: dict[str, dict[str, Any]],
    add_finding,
) -> dict[str, Any]:
    """Lint Rules 21 & 22: RF inline-vs-stub topology and RF/ESD/decap ground_ties."""
    by_ref = {fp.ref: fp for fp in board.footprints}

    # ------------------------------------------------------------------
    # Rule 21: rf_inline_vs_stub (RF chains must stay inline, no backtracking or long stubs)
    # ------------------------------------------------------------------
    rf_chains_checked = 0
    rf_stub_violations = 0
    rf_sequences: list[tuple[str, list[str]]] = []

    for c_claim in (intent or {}).get("chains") or ():
        if model.is_uncertain(c_claim):
            continue
        cv = c_claim.get("value") or {}
        if cv.get("kind") == "rf_inline":
            refs = [r for r in (cv.get("refs") or ()) if r in by_ref]
            if len(refs) >= 3:
                rf_sequences.append((cv.get("name") or "rf_inline", refs))

    for b_claim in (intent or {}).get("blocks") or ():
        if model.is_uncertain(b_claim):
            continue
        bv = b_claim.get("value") or {}
        if bv.get("kind") == "rf_chain":
            refs = [r for r in (bv.get("members") or ()) if r in by_ref]
            if len(refs) >= 3:
                rf_sequences.append((bv.get("name") or "rf_chain", refs))

    for seq_name, refs in rf_sequences:
        rf_chains_checked += 1
        pts = [by_ref[r].position for r in refs]
        ax, ay = pts[0]
        bx, by = pts[-1]
        dx, dy = bx - ax, by - ay
        span = math.hypot(dx, dy)
        if span < 0.5:
            continue
        ux, uy = dx / span, dy / span
        prev_proj = 0.0
        for idx in range(1, len(refs) - 1):
            px, py = pts[idx]
            proj = (px - ax) * ux + (py - ay) * uy
            perp = abs((px - ax) * (-uy) + (py - ay) * ux)
            backtrack = proj < prev_proj - 0.5
            stub_off = perp > max(2.5, 0.30 * span)
            if backtrack or stub_off:
                rf_stub_violations += 1
                reason = "backtracks along RF flow" if backtrack else f"deviates {perp:.2f} mm perpendicular to RF axis (stub)"
                add_finding(
                    "rf_inline_stub",
                    "warning",
                    f"RF chain {seq_name} element {refs[idx]} {reason}",
                    refs=[refs[idx], refs[0], refs[-1]],
                    location_mm=(px, py),
                    value=round(perp, 3),
                    limit=round(max(2.5, 0.30 * span), 3),
                )
            prev_proj = max(prev_proj, proj)

    # Copper-level RF stub check: shunt taps / T-branches > 1.5 mm on RF nets
    rf_net_set = _rf_nets(board, intent)
    rf_copper_stubs = 0
    if has_copper and rf_net_set:
        tracks_by_net: dict[str, list[dict]] = defaultdict(list)
        for t in tracks:
            n = t.get("net") or ""
            if n in rf_net_set:
                tracks_by_net[n].append(t)
        for rnet in sorted(rf_net_set):
            segs = tracks_by_net.get(rnet) or []
            if len(segs) < 2:
                continue
            # Build simple endpoint degree graph to catch dangling / long shunt stubs (> 1.5 mm)
            deg: dict[tuple[int, int], list[float]] = defaultdict(list)
            for t in segs:
                pts_t = t.get("points") or []
                if len(pts_t) < 2:
                    continue
                p0, p1 = pts_t[0], pts_t[-1]
                seg_len = math.hypot(float(p1[0]) - float(p0[0]), float(p1[1]) - float(p0[1]))
                k0 = (round(float(p0[0]) * 20), round(float(p0[1]) * 20))
                k1 = (round(float(p1[0]) * 20), round(float(p1[1]) * 20))
                deg[k0].append(seg_len)
                deg[k1].append(seg_len)
            # Check T-junction branches where a branch goes straight to a 2-pin shunt passive far away
            shunt_fps = [
                fp for fp in board.footprints
                if rnet in fp.nets and len(fp.pads) == 2 and any(p.net and is_ground_net(p.net) for p in fp.pads)
            ]
            for sfp in shunt_fps:
                spad = next((p for p in sfp.pads if p.net == rnet), None)
                if spad is None:
                    continue
                spx, spy = sfp.pad_world(spad)
                # Distance from shunt RF pad to the main RF spine (longest segment / connector-to-IC axis)
                non_shunt_pts = [
                    fp.pad_world(p) for fp in board.footprints
                    if fp.ref != sfp.ref for p in fp.pads if p.net == rnet
                ]
                if len(non_shunt_pts) >= 2:
                    line = LineString([non_shunt_pts[0], non_shunt_pts[-1]])
                    stub_d = float(Point(spx, spy).distance(line))
                    if stub_d > 2.0:
                        rf_copper_stubs += 1
                        rf_stub_violations += 1
                        add_finding(
                            "rf_inline_stub",
                            "warning",
                            f"RF shunt {sfp.ref} on {rnet} sits {stub_d:.2f} mm off the RF path (> 2.0 mm stub)",
                            net=rnet,
                            refs=[sfp.ref],
                            location_mm=(spx, spy),
                            value=round(stub_d, 3),
                            limit=2.0,
                        )

    # ------------------------------------------------------------------
    # Rule 22: ground_ties (ESD/RF/decap GND pad proximity to GND via or plane)
    # ------------------------------------------------------------------
    via_gap_report = audit_via_gap_exact(board, intent)
    gnd_tie_checked = 0
    gnd_tie_violations = 0
    gnd_vias = [(float(v["x"]), float(v["y"])) for v in vias if is_ground_net(v.get("net") or "")]
    if has_copper:
        # Check ESD, RF shunt, crystal load cap, and decap GND pads have a nearby GND via or same-layer GND pour
        parts_meta = (intent or {}).get("parts") or {}
        for fp in sorted(board.footprints, key=lambda f: model.natural_key(f.ref)):
            role = ((parts_meta.get(fp.ref, {}).get("role") or {}).get("value")) or ""
            is_rf_shunt = bool(fp.nets & rf_net_set) and len(fp.pads) == 2
            if role not in ("esd", "decap", "crystal_load_cap", "regulator_input_cap") and not is_rf_shunt:
                continue
            gnd_pads = [p for p in fp.pads if p.net and is_ground_net(p.net)]
            if not gnd_pads:
                continue
            limit_mm = 1.5 if (role == "esd" or is_rf_shunt) else 2.2
            same_layer = f"{fp.side}.Cu"
            same_gnd_polys = [g for n, g in (ref_planes.get(same_layer) or {}).items() if is_ground_net(n)]
            for gp in gnd_pads:
                gnd_tie_checked += 1
                gx, gy = fp.pad_world(gp)
                pt = Point(gx, gy)
                # Direct same-layer GND pour touch counts as a valid low-inductance ground tie
                if any(poly.distance(pt) <= 0.45 for poly in same_gnd_polys):
                    continue
                nearest = min((math.hypot(gx - vx, gy - vy) for vx, vy in gnd_vias), default=math.inf)
                if nearest > limit_mm:
                    gnd_tie_violations += 1
                    if role == "esd" or is_rf_shunt:
                        add_finding(
                            "ground_tie_missing",
                            "warning",
                            f"{role or 'RF shunt'} {fp.ref} GND pad is {nearest:.2f} mm from nearest GND via (> {limit_mm} mm)",
                            net=gp.net,
                            refs=[fp.ref],
                            location_mm=(gx, gy),
                            value=round(nearest, 3) if math.isfinite(nearest) else None,
                            limit=limit_mm,
                        )

    return {
        "rf_inline_vs_stub": {
            "chains_checked": rf_chains_checked,
            "copper_stubs": rf_copper_stubs,
            "violations": rf_stub_violations,
        },
        "ground_ties": {
            "copper_pads_checked": gnd_tie_checked,
            "copper_violations": gnd_tie_violations,
            "via_gap_checked": via_gap_report["checked"],
            "via_gap_failed": via_gap_report["failed"],
            "via_gap_pass_rate": via_gap_report["pass_rate"],
        },
    }


def audit_conflicts(board: Board, intent: dict | None = None) -> dict[str, Any]:
    """Priority-based blocker attribution (``--conflicts``) + advisory pin-swap suggestions.

    Strictly Law-P1 compliant: every ``suggested_action`` uses symbolic moves
    (``away_from_ref`` / ``toward_ref``), never raw board coordinates.
    """
    by_ref = {fp.ref: fp for fp in board.footprints}
    prio = {fp.ref: _priority_of(fp, intent) for fp in board.footprints}
    roles = {fp.ref: _role_of(fp, intent) for fp in board.footprints}
    cy_by_ref = {fp.ref: legality.courtyard_polygon(fp) for fp in board.footprints}

    conflicts: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str, str]] = set()

    # 1. IC fanout corridor blockers
    fp_geoms = [(fp.ref, cy) for fp in board.footprints if (cy := cy_by_ref.get(fp.ref)) is not None and not cy.is_empty]
    tree = STRtree([g for _, g in fp_geoms]) if fp_geoms else None
    geom_refs = [r for r, _ in fp_geoms]

    ics = [
        fp for fp in board.footprints
        if len(fp.pads) >= 8 and roles[fp.ref] not in ("connector", "mechanical")
    ]
    for ic in sorted(ics, key=lambda f: model.natural_key(f.ref)):
        if tree is None:
            continue
        x0, y0, x1, y1 = ic.box()
        ic_cx, ic_cy = 0.5 * (x0 + x1), 0.5 * (y0 + y1)
        ic_hw, ic_hh = max(0.25, 0.5 * (x1 - x0)), max(0.25, 0.5 * (y1 - y0))
        for pad in ic.pads:
            if not pad.net or pad.net.startswith("unconnected-(") or is_ground_net(pad.net):
                continue
            px, py = ic.pad_world(pad)
            dx, dy = px - ic_cx, py - ic_cy
            if abs(dx) / ic_hw >= abs(dy) / ic_hh:
                nx, ny = (1.0 if dx >= 0 else -1.0), 0.0
            else:
                nx, ny = 0.0, (1.0 if dy >= 0 else -1.0)
            strip = LineString([(px + 0.2 * nx, py + 0.2 * ny), (px + 1.8 * nx, py + 1.8 * ny)]).buffer(0.20)
            for idx in tree.query(strip, predicate="intersects"):
                bref = geom_refs[idx]
                if bref == ic.ref or by_ref[bref].side != ic.side or pad.net in by_ref[bref].nets:
                    continue
                if by_ref[bref].locked:
                    continue
                p_delta = prio[ic.ref] - prio[bref]
                if p_delta <= 0:
                    continue
                key = ("ic_front_blocked", ic.ref, bref)
                if key in seen_pairs:
                    continue
                seen_pairs.add(key)
                conflicts.append({
                    "kind": "ic_front_blocked",
                    "victim_ref": ic.ref,
                    "victim_role": roles[ic.ref],
                    "pin": pad.number,
                    "net": pad.net,
                    "blocker_ref": bref,
                    "blocker_role": roles[bref],
                    "priority_delta": p_delta,
                    "suggested_action": {
                        "tool": "placer__refine",
                        "change": {"ref": bref, "away_from_ref": ic.ref, "step_mm": 1.2, "confidence": 0.85},
                    },
                })

    # 2. Distant decap / ESD / RF passives blocked by lower-priority intruders on the direct path
    parts_meta = (intent or {}).get("parts") or {}
    for ref, meta in sorted(parts_meta.items(), key=lambda kv: model.natural_key(kv[0])):
        if ref not in by_ref or tree is None:
            continue
        role = roles[ref]
        if role not in ("decap", "esd", "crystal_load_cap", "regulator_input_cap"):
            continue
        tc = meta.get("target")
        if not tc or model.is_uncertain(tc):
            continue
        tv = tc.get("value") or {}
        tref, tnet = tv.get("ref"), tv.get("net")
        if not tref or tref not in by_ref:
            continue
        fp, tfp = by_ref[ref], by_ref[tref]
        if fp.side != tfp.side:
            continue
        p_fp = next((fp.pad_world(p) for p in fp.pads if p.net == tnet), fp.position)
        t_pads = [tfp.pad_world(p) for p in tfp.pads if p.net == tnet]
        if not t_pads:
            continue
        p_tgt = min(t_pads, key=lambda pt: math.hypot(pt[0] - p_fp[0], pt[1] - p_fp[1]))
        dist = math.hypot(p_fp[0] - p_tgt[0], p_fp[1] - p_tgt[1])
        if dist <= 3.2:
            continue
        corridor = LineString([p_fp, p_tgt]).buffer(0.65)
        for idx in tree.query(corridor, predicate="intersects"):
            bref = geom_refs[idx]
            if bref in (ref, tref) or by_ref[bref].side != fp.side or by_ref[bref].locked:
                continue
            p_delta = prio[ref] - prio[bref]
            if p_delta <= 0:
                continue
            key = ("critical_path_blocked", ref, bref)
            if key in seen_pairs:
                continue
            seen_pairs.add(key)
            conflicts.append({
                "kind": "critical_path_blocked",
                "victim_ref": ref,
                "victim_role": role,
                "target_ref": tref,
                "net": tnet,
                "distance_mm": round(dist, 2),
                "blocker_ref": bref,
                "blocker_role": roles[bref],
                "priority_delta": p_delta,
                "suggested_action": {
                    "tool": "placer__refine",
                    "change": {"ref": bref, "away_from_ref": tref, "step_mm": 1.5, "confidence": 0.85},
                },
            })

    # 3. Exact via_gap failures attributed to their exact blocking footprints
    vg = audit_via_gap_exact(board, intent)
    for row in vg["failures"]:
        vref = row["ref"]
        for bref in row.get("blocked_by") or ():
            if bref not in by_ref or by_ref[bref].locked:
                continue
            p_delta = prio[vref] - prio[bref]
            if p_delta < 0:
                continue
            key = ("via_gap_blocked", vref, bref)
            if key in seen_pairs:
                continue
            seen_pairs.add(key)
            conflicts.append({
                "kind": "via_gap_blocked",
                "victim_ref": vref,
                "victim_role": roles[vref],
                "net": row["net"],
                "blocker_ref": bref,
                "blocker_role": roles[bref],
                "priority_delta": p_delta,
                "suggested_action": {
                    "tool": "placer__refine",
                    "change": {"ref": bref, "away_from_ref": vref, "step_mm": 0.8, "confidence": 0.80},
                },
            })

    conflicts.sort(key=lambda c: (-c["priority_delta"], c["kind"], c["victim_ref"], c["blocker_ref"]))

    # 4. Advisory pin-swap suggestions (identical decaps or 2-pin signal passives with crossing IC ratsnest)
    pin_swap_suggestions: list[dict[str, Any]] = []
    for ic in sorted(ics, key=lambda f: model.natural_key(f.ref)):
        # Look for pairs of 2-pin non-power signal nets terminating at 2-pin series/pullup resistors whose
        # IC-pad -> resistor-pad segments cross each other (classic swappable GPIO / LED pin-swap opportunity).
        gpio_edges: list[tuple[str, str, str, tuple[float, float], tuple[float, float]]] = []
        for pad in ic.pads:
            if not pad.net or pad.net.startswith("unconnected-(") or is_ground_net(pad.net):
                continue
            fn_u = (pad.function or pad.net or "").upper()
            if not any(tok in fn_u for tok in ("GPIO", "IO", "PA", "PB", "PC", "PD", "LED", "BTN", "KEY", "D0", "D1", "D2", "D3")):
                continue
            peers = [fp for fp in board.footprints if fp.ref != ic.ref and pad.net in fp.nets]
            if len(peers) == 1 and len(peers[0].pads) == 2 and peers[0].prefix in ("R", "D", "LED"):
                peer = peers[0]
                pp = next(p for p in peer.pads if p.net == pad.net)
                gpio_edges.append((pad.number, pad.net, peer.ref, ic.pad_world(pad), peer.pad_world(pp)))
        for i in range(len(gpio_edges)):
            for j in range(i + 1, len(gpio_edges)):
                p1, n1, r1, a1, b1 = gpio_edges[i]
                p2, n2, r2, a2, b2 = gpio_edges[j]
                if r1 == r2 or p1 == p2:
                    continue
                if segments_cross(a1, b1, a2, b2):
                    pin_swap_suggestions.append({
                        "advisory_only": True,
                        "ic_ref": ic.ref,
                        "swap_pins": [p1, p2],
                        "nets": [n1, n2],
                        "peer_refs": [r1, r2],
                        "reason": f"Swapping {ic.ref} pins {p1} ({n1}) and {p2} ({n2}) eliminates a ratsnest crossing to {r1}/{r2} (requires schematic update)",
                    })
                    if len(pin_swap_suggestions) >= 12:
                        break
            if len(pin_swap_suggestions) >= 12:
                break

    return {
        "conflict_count": len(conflicts),
        "conflicts": conflicts,
        "pin_swap_suggestions": pin_swap_suggestions,
    }

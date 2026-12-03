# SPDX-License-Identifier: MIT
"""Inter-pair / bus length matching (DDR, RGMII, SPI, LVDS) and RF 50-ohm controlled traces for S6a.

Safety & C3 invariants (Phase 2, aligned with PR #82):
- Atomic per-bus-group rollback: if any net in a bus group fails clearance, traps a pad,
  violates ``intent['net_layer_rules']``, or trips the C3 coverage guard, the entire bus
  group reverts cleanly to its exact pre-match copper snapshot.
- In S6a pre-route mode (``inner_stripline_only=True``), 45-degree chamfered meanders are
  applied strictly on inner stripline layers so outer layers stay open for component fanout;
  groups needing outer-layer tuning are deferred cleanly to the post-route pass
  (``allow_post_route=True``).
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Callable
from typing import Any

from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union

from .. import impedance
from ..eval.legality import board_polygon
from ..intent import model
from ..ir import Board, is_ground_net
from .copper import copper_separated, pad_layers, pad_polygon
from .fanout import traps_pads
from .pairs import PairRule, Window, _unit, obstacles, trace_path

_DEFAULT_BUS_SKEW_MM: dict[str, float] = {
    "ddr": 0.50,
    "lvds": 0.50,
    "rgmii": 1.00,
    "spi": 2.00,
    "other": 1.00,
}

_MEANDER_HEIGHTS_MM = (1.2, 0.9, 0.65, 0.45, 0.30)


def _canon_layer_map(board: Board) -> dict[str, str]:
    out = {cl.name: cl.canonical for cl in board.copper_layers}
    out.update({cl.canonical: cl.canonical for cl in board.copper_layers})
    return out


def _hard_net_layer_rules(board: Board, intent: dict | None) -> dict[str, tuple[set[str], float]]:
    """Return ``{net: (allowed_canonical_layers, min_width_mm)}`` for all hard ``net_layer_rules``."""
    by_canon = _canon_layer_map(board)
    min_fab = float(board.rules.get("min_track_width") or 0.10)
    out: dict[str, tuple[set[str], float]] = {}
    for claim in (intent or {}).get("net_layer_rules") or ():
        if not model.is_hard(claim):
            continue
        nv = claim.get("value") or {}
        nname = nv.get("net")
        if not nname:
            continue
        allowed = {by_canon.get(lyr, lyr) for lyr in (nv.get("allowed_layers") or ())}
        mw = max(min_fab, float(nv.get("min_width_mm") or 0.0))
        if nname in out:
            prev_al, prev_mw = out[nname]
            out[nname] = (prev_al & allowed if (prev_al and allowed) else (prev_al or allowed), max(prev_mw, mw))
        else:
            out[nname] = (allowed, mw)
    return out


def violations_for_net_layer_rules(tracks: list[dict], board: Board, intent: dict | None) -> list[dict[str, Any]]:
    """Verify every track satisfies hard ``intent['net_layer_rules']`` (allowed layer & min width)."""
    rules = _hard_net_layer_rules(board, intent)
    if not rules:
        return []
    by_canon = _canon_layer_map(board)
    bad: list[dict[str, Any]] = []
    for t in tracks:
        if "points" not in t:
            continue
        net = t.get("net") or ""
        if net not in rules:
            continue
        allowed, min_w = rules[net]
        lyr = by_canon.get(t.get("layer", ""), t.get("layer", ""))
        w = float(t.get("width") or 0.0)
        if allowed and lyr not in allowed:
            bad.append({"net": net, "layer": lyr, "allowed": sorted(allowed), "reason": "disallowed_layer"})
        elif w + 1e-4 < min_w:
            bad.append({"net": net, "layer": lyr, "width_mm": w, "min_width_mm": min_w, "reason": "below_min_width"})
    return bad


def track_length_by_net(copper: list[dict]) -> dict[str, float]:
    """Sum routed track lengths per net in millimetres."""
    totals: dict[str, float] = {}
    for item in copper:
        if "points" not in item:
            continue
        net = item.get("net") or ""
        pts = item.get("points") or ()
        if not net or len(pts) < 2:
            continue
        length = sum(math.dist(p, q) for p, q in itertools.pairwise(pts))
        totals[net] = totals.get(net, 0.0) + length
    return {k: round(v, 4) for k, v in totals.items()}


def _build_45_meander(
    p: tuple[float, float],
    q: tuple[float, float],
    nrm: tuple[float, float],
    need_mm: float,
    width_mm: float,
    clearance_mm: float,
) -> list[tuple[float, float, list[tuple[float, float]]]]:
    """Generate candidate 45-degree chamfered serpentine polylines along straight segment ``p -> q``.

    Returns ordered ``[(added_mm, height_mm, new_points), ...]`` from largest clean bump down.
    """
    seg_len = math.dist(p, q)
    # 3*width minimum spacing prevents adjacent meander legs from self-coupling
    base = max(3.0 * width_mm, 2.0 * width_mm + 2.0 * clearance_mm)
    gap = base
    n_max = int((seg_len - gap) // (base + gap))
    if n_max < 1 or need_mm <= 1e-4:
        return []
    d = _unit(p, q)
    chamfer_loss = 8.0 - 4.0 * math.sqrt(2.0)
    c_max = 0.20 * base
    candidates: list[tuple[float, float, list[tuple[float, float]]]] = []
    for h in _MEANDER_HEIGHTS_MM:
        c_h = min(c_max, 0.25 * h)
        per_max = 2.0 * h - chamfer_loss * c_h
        if per_max <= 1e-5:
            continue
        n = min(n_max, max(1, math.ceil(need_mm / per_max)))
        target_per = need_mm / n
        if target_per >= per_max:
            h_use, c_use = h, c_h
        else:
            h_cand = (target_per + chamfer_loss * c_max) / 2.0
            if 0.25 * h_cand >= c_max:
                h_use, c_use = h_cand, c_max
            else:
                h_use = target_per / (2.0 - 0.25 * chamfer_loss)
                c_use = 0.25 * h_use
        added = n * (2.0 * h_use - chamfer_loss * c_use)
        if added <= 1e-4:
            continue
        pts: list[tuple[float, float]] = [p]
        start = (seg_len - n * base - (n - 1) * gap) / 2.0
        for k in range(n):
            s0 = start + k * (base + gap)
            a0 = (p[0] + d[0] * s0, p[1] + d[1] * s0)
            p1 = (a0[0] + d[0] * c_use + nrm[0] * c_use, a0[1] + d[1] * c_use + nrm[1] * c_use)
            p2 = (a0[0] + d[0] * c_use + nrm[0] * (h_use - c_use), a0[1] + d[1] * c_use + nrm[1] * (h_use - c_use))
            p3 = (a0[0] + d[0] * (2.0 * c_use) + nrm[0] * h_use, a0[1] + d[1] * (2.0 * c_use) + nrm[1] * h_use)
            p4 = (a0[0] + d[0] * (base - 2.0 * c_use) + nrm[0] * h_use,
                  a0[1] + d[1] * (base - 2.0 * c_use) + nrm[1] * h_use)
            p5 = (a0[0] + d[0] * (base - c_use) + nrm[0] * (h_use - c_use),
                  a0[1] + d[1] * (base - c_use) + nrm[1] * (h_use - c_use))
            p6 = (a0[0] + d[0] * (base - c_use) + nrm[0] * c_use, a0[1] + d[1] * (base - c_use) + nrm[1] * c_use)
            a1 = (a0[0] + d[0] * base, a0[1] + d[1] * base)
            pts.extend((a0, p1, p2, p3, p4, p5, p6, a1))
        pts.append(q)
        candidates.append((added, h_use, pts))
    return candidates


def collect_bus_groups(board: Board, intent: dict | None) -> list[dict[str, Any]]:
    """Collect explicit ``intent['bus_groups']`` plus implicit groups from ``diff_pairs[*].bus_group``."""
    board_nets = {n.name for n in board.nets}
    groups_by_name: dict[str, dict[str, Any]] = {}

    for claim in (intent or {}).get("bus_groups") or ():
        if model.is_uncertain(claim):
            continue
        val = claim.get("value") or {}
        name = val.get("name")
        nets = [n for n in (val.get("nets") or ()) if n in board_nets]
        if not name or len(nets) < 2:
            continue
        kind = val.get("kind") or "other"
        groups_by_name[name] = {
            "name": name,
            "kind": kind,
            "nets": sorted(set(nets), key=model.natural_key),
            "max_skew_mm": float(val.get("max_skew_mm") or _DEFAULT_BUS_SKEW_MM.get(kind, 1.0)),
            "target_z0_ohm": val.get("target_z0_ohm"),
        }

    # Also gather diff_pairs tagged with bus_group
    pair_groups: dict[str, list[str]] = {}
    for claim in (intent or {}).get("diff_pairs") or ():
        if model.is_uncertain(claim):
            continue
        val = claim.get("value") or {}
        bg = val.get("bus_group")
        pos, neg = val.get("positive"), val.get("negative")
        if bg and pos in board_nets and neg in board_nets:
            pair_groups.setdefault(bg, []).extend((pos, neg))
    for bg, nets in sorted(pair_groups.items()):
        uniq = sorted(set(nets), key=model.natural_key)
        if len(uniq) < 2:
            continue
        if bg in groups_by_name:
            merged = sorted(set(groups_by_name[bg]["nets"]) | set(uniq), key=model.natural_key)
            groups_by_name[bg]["nets"] = merged
        else:
            groups_by_name[bg] = {
                "name": bg,
                "kind": "lvds",
                "nets": uniq,
                "max_skew_mm": _DEFAULT_BUS_SKEW_MM["lvds"],
                "target_z0_ohm": None,
            }
    return [groups_by_name[k] for k in sorted(groups_by_name, key=model.natural_key)]


def _net_obstacles_poly(
    board: Board,
    other_copper: list[dict],
    net: str,
    layer: str,
    clearance: float,
) -> Polygon | None:
    """Build exact Shapely obstacle union on ``layer`` for clearance-checking meander bumps."""
    geoms = []
    all_layers = [cl.canonical for cl in board.copper_layers]
    for fp in board.footprints:
        for pad in fp.pads:
            if pad.net == net:
                continue
            if layer in pad_layers(fp, pad, all_layers):
                geoms.append(pad_polygon(fp, pad, clearance))
    for item in other_copper:
        if item.get("net") == net:
            continue
        if "points" in item:
            if item.get("layer") != layer:
                continue
            pts = item.get("points") or ()
            if len(pts) >= 2:
                geoms.append(LineString(pts).buffer(float(item.get("width") or 0.15) / 2.0 + clearance))
        else:
            geoms.append(Point(float(item["x"]), float(item["y"])).buffer(
                float(item.get("diameter") or 0.5) / 2.0 + clearance,
            ))
    return unary_union(geoms) if geoms else None


def match_bus_group(
    board: Board,
    group: dict[str, Any],
    copper: list[dict],
    *,
    intent: dict | None = None,
    fixed: list[dict] | None = None,
    inner_stripline_only: bool = True,
    allow_post_route: bool = False,
    verify_c3: Callable[[list[dict]], bool] | None = None,
) -> tuple[list[dict], dict[str, Any]]:
    """Length-match one bus group with strict 45-degree meanders and atomic per-group rollback.

    Returns ``(updated_copper, summary_row)``. On ANY clearance, ``net_layer_rules``,
    pad-trapping, or C3 gate regression, returns the exact unmodified ``copper`` snapshot.
    """
    name = group["name"]
    nets = list(group["nets"])
    max_skew = float(group["max_skew_mm"])
    snapshot = [dict(item, points=list(item["points"])) if "points" in item else dict(item) for item in copper]
    lengths_before = {n: track_length_by_net(snapshot).get(n, 0.0) for n in nets}
    routed_nets = [n for n, ln in lengths_before.items() if ln > 1e-4]

    if len(routed_nets) < 2:
        return snapshot, {
            "group": name,
            "kind": group.get("kind", "other"),
            "status": "skipped_unrouted",
            "nets": nets,
            "routed_nets": len(routed_nets),
            "rolled_back": False,
        }

    routed_lens = {n: lengths_before[n] for n in routed_nets}
    target_len = max(routed_lens.values())
    skew_before = round(target_len - min(routed_lens.values()), 4)
    if skew_before <= max_skew:
        return snapshot, {
            "group": name,
            "kind": group.get("kind", "other"),
            "status": "already_matched",
            "nets": nets,
            "skew_before_mm": skew_before,
            "skew_after_mm": skew_before,
            "max_skew_mm": max_skew,
            "rolled_back": False,
        }

    by_canon = _canon_layer_map(board)
    nlr_map = _hard_net_layer_rules(board, intent)
    outline = board_polygon(board)
    edge_clr = float(board.rules.get("copper_edge_clearance") or 0.25)
    inner_outline = outline.buffer(-edge_clr) if (outline is not None and not outline.is_empty) else None
    default_nc = next((c for c in board.netclasses if c.name == "Default"), board.netclasses[0] if board.netclasses else None)
    base_clr = max(float(getattr(default_nc, "clearance", 0.15) or 0.15), float(board.rules.get("min_clearance") or 0.125))

    working = [dict(item, points=list(item["points"])) if "points" in item else dict(item) for item in snapshot]
    ext_fixed = list(fixed or ())
    tuned_nets: list[str] = []
    deferred_outer_only = False

    for net in routed_nets:
        cur_len = track_length_by_net(working).get(net, 0.0)
        need = target_len - cur_len - 0.35 * max_skew
        if need <= 0.05:
            continue
        nc = board.netclass_of(net)
        clr = max(float(nc.clearance or 0.0) if nc is not None else 0.0, base_clr)
        allowed_nlr, min_w_nlr = nlr_map.get(net, (set(), 0.0))

        # Collect eligible straight segments for this net
        seg_cands: list[tuple[float, int, int, str, float]] = []
        has_outer_seg = False
        for ti, item in enumerate(working):
            if "points" not in item or item.get("net") != net:
                continue
            lyr = by_canon.get(item.get("layer", ""), item.get("layer", ""))
            is_outer = lyr in ("F.Cu", "B.Cu")
            if is_outer:
                has_outer_seg = True
            if inner_stripline_only and not allow_post_route and is_outer:
                continue
            if allowed_nlr and lyr not in allowed_nlr:
                continue
            w = max(float(item.get("width") or 0.15), min_w_nlr)
            pts = item["points"]
            for si, (p, q) in enumerate(itertools.pairwise(pts)):
                seg_len = math.dist(p, q)
                if seg_len >= max(4.0 * w, 1.0):
                    seg_cands.append((seg_len, ti, si, lyr, w))

        if not seg_cands:
            if has_outer_seg and inner_stripline_only and not allow_post_route:
                deferred_outer_only = True
            continue

        obs_cache: dict[str, Polygon | None] = {}
        insertions: dict[int, list[tuple[int, int]]] = {}
        net_modified = False

        for _slen, ti, orig_si, lyr, w in sorted(seg_cands, reverse=True):
            if need <= 0.05:
                break
            item = working[ti]
            si = orig_si + sum(cnt for idx_i, cnt in insertions.get(ti, ()) if idx_i < orig_si)
            pts = item["points"]
            p, q = pts[si], pts[si + 1]
            d = _unit(p, q)
            if lyr not in obs_cache:
                obs_cache[lyr] = _net_obstacles_poly(board, ext_fixed + working, net, lyr, clr + 0.02)
            obs_poly = obs_cache[lyr]

            # Try both perpendicular directions (+/- normal)
            placed_bump = False
            for sign in (1.0, -1.0):
                nrm = (-sign * d[1], sign * d[0])
                for added, _h_use, new_pts in _build_45_meander(p, q, nrm, need, w, clr):
                    bump_geom = LineString(new_pts).buffer(w / 2.0)
                    if inner_outline is not None and not inner_outline.covers(bump_geom):
                        continue
                    if obs_poly is not None and bump_geom.intersects(obs_poly):
                        continue
                    # Also ensure no self-intersection with other segments of the same net
                    other_same = [
                        LineString([pts[k], pts[k + 1]]).buffer(w / 2.0 + clr)
                        for k in range(len(pts) - 1)
                        if abs(k - si) > 1
                    ]
                    bump_diff = bump_geom.difference(LineString([p, q]).buffer(w / 2.0 + 1e-3))
                    if any(bump_diff.intersects(osg) for osg in other_same):
                        continue
                    item["points"] = pts[:si] + new_pts + pts[si + 2:]
                    item["width"] = w
                    insertions.setdefault(ti, []).append((orig_si, len(new_pts) - 2))
                    need -= added
                    obs_cache.pop(lyr, None)
                    net_modified = True
                    placed_bump = True
                    break
                if placed_bump:
                    break
        if net_modified:
            tuned_nets.append(net)

    # Compute post-match skew & run strict atomic rollback verification
    lens_after = {n: track_length_by_net(working).get(n, 0.0) for n in routed_nets}
    skew_after = round(max(lens_after.values()) - min(lens_after.values()), 4)

    if not tuned_nets:
        status = "deferred_to_post_route" if deferred_outer_only else "no_corridor_space"
        return snapshot, {
            "group": name,
            "kind": group.get("kind", "other"),
            "status": status,
            "nets": nets,
            "skew_before_mm": skew_before,
            "skew_after_mm": skew_before,
            "max_skew_mm": max_skew,
            "rolled_back": False,
        }

    # Gate 1: saved_net_layer_rule_violations == 0
    nlr_bad = violations_for_net_layer_rules(working, board, intent)
    # Gate 2: copper clearance between every tuned net and all other copper
    clr_ok = True
    for net in tuned_nets:
        net_tracks = [c for c in working if "points" in c and c.get("net") == net]
        net_vias = [c for c in working if "points" not in c and c.get("net") == net]
        others = [c for c in (ext_fixed + working) if c.get("net") != net]
        nc = board.netclass_of(net)
        clr = max(float(nc.clearance or 0.0) if nc is not None else 0.0, base_clr)
        if not copper_separated(net_tracks, net_vias, others, clr):
            clr_ok = False
            break
    # Gate 3: pad-trap protection (C3 routing coverage safety)
    new_tracks_only = [c for c in working if "points" in c and c.get("net") in set(tuned_nets)]
    trapped = traps_pads(board, ext_fixed + [c for c in working if c.get("net") not in set(tuned_nets)],
                         new_tracks_only, [], set(tuned_nets))
    # Gate 4: optional external C3 coverage verification callback
    c3_ok = True if verify_c3 is None else bool(verify_c3(working))

    if nlr_bad or not clr_ok or trapped or not c3_ok or skew_after >= skew_before - 1e-4:
        reason = (
            "net_layer_rule_violation" if nlr_bad
            else "copper_clearance_violation" if not clr_ok
            else f"traps_pad:{trapped[0]}" if trapped
            else "c3_coverage_regression" if not c3_ok
            else "no_skew_improvement"
        )
        return snapshot, {
            "group": name,
            "kind": group.get("kind", "other"),
            "status": "rolled_back",
            "rollback_reason": reason,
            "defer_to_post_route": reason in ("c3_coverage_regression",) or reason.startswith("traps_pad"),
            "nets": nets,
            "skew_before_mm": skew_before,
            "skew_after_mm": skew_before,
            "max_skew_mm": max_skew,
            "rolled_back": True,
        }

    return working, {
        "group": name,
        "kind": group.get("kind", "other"),
        "status": "matched" if skew_after <= max_skew else "improved",
        "nets": nets,
        "tuned_nets": tuned_nets,
        "skew_before_mm": skew_before,
        "skew_after_mm": skew_after,
        "max_skew_mm": max_skew,
        "rolled_back": False,
    }


def apply_bus_matching(
    board: Board,
    intent: dict | None,
    copper: list[dict],
    *,
    fixed: list[dict] | None = None,
    inner_stripline_only: bool = True,
    allow_post_route: bool = False,
    verify_c3: Callable[[list[dict]], bool] | None = None,
) -> dict[str, Any]:
    """Run atomic per-group bus length matching across every declared bus group."""
    groups = collect_bus_groups(board, intent)
    cur = list(copper)
    rows: list[dict[str, Any]] = []
    matched = 0
    rolled_back = 0
    for grp in groups:
        cur, row = match_bus_group(
            board,
            grp,
            cur,
            intent=intent,
            fixed=fixed,
            inner_stripline_only=inner_stripline_only,
            allow_post_route=allow_post_route,
            verify_c3=verify_c3,
        )
        rows.append(row)
        if row["status"] in ("matched", "improved", "already_matched"):
            matched += 1
        if row.get("rolled_back"):
            rolled_back += 1
    return {
        "copper": cur,
        "groups": rows,
        "matched": matched,
        "rolled_back": rolled_back,
    }


def match_routed_buses(
    board: Board,
    intent: dict | None,
    copper: list[dict],
    *,
    fixed: list[dict] | None = None,
    verify_c3: Callable[[list[dict]], bool] | None = None,
) -> dict[str, Any]:
    """Post-route bus length matching pass (allows outer layers once general routing is complete)."""
    return apply_bus_matching(
        board,
        intent,
        copper,
        fixed=fixed,
        inner_stripline_only=False,
        allow_post_route=True,
        verify_c3=verify_c3,
    )


def plan_rf_controlled_traces(
    board: Board,
    intent: dict | None,
    *,
    fixed: list[dict] | None = None,
) -> dict[str, Any]:
    """Route 2-pin 50-ohm (or explicit ``target_z0_ohm``) RF traces in S6a with stackup-solved widths."""
    import placer_core

    nets_meta = (intent or {}).get("nets") or {}
    nlr_map = _hard_net_layer_rules(board, intent)
    rf_targets: list[tuple[str, float]] = []
    for nname, meta in sorted(nets_meta.items(), key=lambda kv: model.natural_key(kv[0])):
        if is_ground_net(nname):
            continue
        cls_c = meta.get("class")
        z0_c = meta.get("target_z0_ohm")
        is_rf = bool(cls_c and not model.is_uncertain(cls_c) and str(cls_c.get("value") or "").upper() == "RF")
        z0 = float(z0_c["value"]) if (z0_c and not model.is_uncertain(z0_c) and z0_c.get("value")) else (50.0 if is_rf else None)
        if z0 is not None:
            rf_targets.append((nname, z0))

    if not rf_targets:
        return {"copper": [], "rows": []}

    all_layers = [cl.canonical for cl in sorted(board.copper_layers, key=lambda c: c.index)]
    default_nc = next((c for c in board.netclasses if c.name == "Default"), board.netclasses[0] if board.netclasses else None)
    min_fab_w = float(board.rules.get("min_track_width") or 0.10)
    base_clr = max(float(getattr(default_nc, "clearance", 0.15) or 0.15), float(board.rules.get("min_clearance") or 0.125))
    via_d = float(getattr(default_nc, "via_diameter", 0.5) or 0.5)
    via_drill = float(getattr(default_nc, "via_drill", 0.25) or 0.25)

    acc_fixed = list(fixed or ())
    new_copper: list[dict] = []
    rows: list[dict[str, Any]] = []

    for net_name, z0_ohm in rf_targets:
        pads_on = [(fp, pad) for fp in board.footprints for pad in fp.pads if pad.net == net_name]
        if len(pads_on) != 2:
            rows.append({"net": net_name, "target_z0_ohm": z0_ohm, "routed": False, "failed": f"expected 2 pads, found {len(pads_on)}"})
            continue
        (fp_a, pad_a), (fp_b, pad_b) = pads_on[0], pads_on[1]
        a_lyrs = pad_layers(fp_a, pad_a, all_layers)
        b_lyrs = pad_layers(fp_b, pad_b, all_layers)
        allowed_nlr, min_w_nlr = nlr_map.get(net_name, (set(), min_fab_w))
        common_lyrs = [lyr for lyr in a_lyrs if lyr in b_lyrs and (not allowed_nlr or lyr in allowed_nlr)]
        if not common_lyrs:
            rows.append({"net": net_name, "target_z0_ohm": z0_ohm, "routed": False, "failed": "no shared allowed layer"})
            continue
        target_lyr = common_lyrs[0]
        nc = board.netclass_of(net_name)
        clr = max(float(nc.clearance or 0.0) if nc is not None else 0.0, base_clr)
        solved_w = impedance.single_ended_width_from_stackup(
            board, target_lyr, target_z0=z0_ohm, min_width_mm=max(min_fab_w, min_w_nlr),
        )
        width_mm = max(
            solved_w if solved_w is not None else float(nc.track_width if nc is not None else 0.30),
            min_w_nlr,
        )
        p_a, p_b = fp_a.pad_world(pad_a), fp_b.pad_world(pad_b)
        margin = 4.0
        box = (min(p_a[0], p_b[0]) - margin, min(p_a[1], p_b[1]) - margin,
               max(p_a[0], p_b[0]) + margin, max(p_a[1], p_b[1]) + margin)
        win = Window(board, box, [target_lyr], res=0.05)
        rule = PairRule(width=width_mm, gap=clr, clearance=clr, via_d=via_d, via_drill=via_drill,
                        layer_rules={target_lyr: (width_mm, clr)})
        raw = obstacles(board, win, rule, acc_fixed, skip_pad_nets={net_name}, skip_copper_nets={net_name})
        got = trace_path(win, raw, [target_lyr], [], (p_a, target_lyr), (p_b, target_lyr), net_name, rule, placer_core, allow_via=False)
        if got is None:
            rows.append({"net": net_name, "target_z0_ohm": z0_ohm, "layer": target_lyr,
                         "width_mm": round(width_mm, 4), "routed": False, "failed": "path blocked"})
            continue
        trks, vs = got
        nlr_bad = violations_for_net_layer_rules(trks, board, intent)
        if nlr_bad or traps_pads(board, acc_fixed, trks, vs, {net_name}):
            rows.append({"net": net_name, "target_z0_ohm": z0_ohm, "layer": target_lyr,
                         "width_mm": round(width_mm, 4), "routed": False,
                         "failed": "net_layer_rule_or_trap"})
            continue
        acc_fixed.extend(trks + vs)
        new_copper.extend(trks + vs)
        t_len = sum(math.dist(p, q) for t in trks for p, q in itertools.pairwise(t["points"]))
        rows.append({
            "net": net_name,
            "target_z0_ohm": z0_ohm,
            "layer": target_lyr,
            "width_mm": round(width_mm, 4),
            "stackup_solved": solved_w is not None,
            "length_mm": round(t_len, 3),
            "routed": True,
        })
    return {"copper": new_copper, "rows": rows}

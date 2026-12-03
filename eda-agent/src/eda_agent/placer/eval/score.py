# SPDX-License-Identifier: MIT
"""``evaluate``: legality gate, metrics, Pro Score v1 and Pro Score v2 for one placement.

Pro Score ranks legal candidates only; it never replaces a gate (architecture
8.3).  Version 1 keeps its frozen calibrated 35/25/15/15/10 weights so legacy
comparisons stay invariant.  Version 2 (Phase 1B) is recorded in parallel and
adds five senior-engineer precision components (``pin_polarity``, ``via_gap``,
``escape_fronts``, ``chain_monotonicity``, ``symmetry``) calibrated against real
routing coverage and DRC on unseen holdout boards.
"""

from __future__ import annotations

import math

from ..intent import model
from ..ir import Board
from . import congestion, legality, lint, metrics, rf_and_escape

WEIGHTS = {"routability": 35, "critical_loops": 25, "ratsnest": 15, "regularity": 15, "lint": 10}
PRO_SCORE_VERSION = 1
CALIBRATION = {"date": "2026-11-09", "raters": 2, "pairs": 44, "agreement": 0.7273, "inter_rater": 0.71,
               "adopted": "declared weights (fit gain below threshold)"}
DECAP_GOOD_MM, DECAP_BAD_MM = 1.5, 6.0  # reference: median decap pad -> target supply pin

WEIGHTS_V2 = {
    "routability": 22,
    "critical_loops": 14,
    "ratsnest": 8,
    "regularity": 5,
    "lint": 6,
    "pin_polarity": 12,
    "via_gap": 10,
    "escape_fronts": 13,
    "chain_monotonicity": 5,
    "symmetry": 5,
}
PRO_SCORE_V2_VERSION = 2


def _clip(v: float) -> float:
    return max(0.0, min(100.0, v))


def components(m: dict, route: dict | None) -> dict[str, float | None]:
    if route is not None:
        routability = 100.0 * route["coverage"]
    elif m["rudy"].get("available"):
        routability = 100.0 * (1.0 - m["rudy"]["over_capacity_fraction"])
    else:
        routability = None
    d = m["critical_loops"]["decap_pin_distance"]
    loops = (_clip(100.0 * (DECAP_BAD_MM - d["median_mm"]) / (DECAP_BAD_MM - DECAP_GOOD_MM))
             if d.get("n") else None)
    ratsnest = 100.0 / (1.0 + 4.0 * m["crossings"]["per_edge"])
    reg = m["regularity"]
    regularity = (100.0 * (0.5 * reg["aligned_fraction"] + 0.3 * reg["rotation_on_90_grid"]
                           + 0.2 * reg["dominant_axis_fraction"]) if reg.get("n") else None)
    lint_score = (m.get("lint") or {}).get("score")
    return {"routability": routability, "critical_loops": loops, "ratsnest": round(ratsnest, 2),
            "regularity": regularity, "lint": lint_score}


def pro_score(parts: dict[str, float | None]) -> dict:
    used = {k: w for k, w in WEIGHTS.items() if parts.get(k) is not None}
    total = sum(used.values())
    score = sum(parts[k] * w for k, w in used.items()) / total if total else None
    return {"version": PRO_SCORE_VERSION, "calibrated": True, "calibration": CALIBRATION,
            "score": round(score, 2) if score is not None else None,
            "components": {k: (round(v, 2) if v is not None else None) for k, v in parts.items()},
            "weights_used": used}


def _chain_monotonicity_score(board: Board, intent: dict | None) -> float | None:
    chains = (intent or {}).get("chains") or ()
    if not chains:
        return None
    by_ref = {fp.ref: fp for fp in board.footprints}
    scores: list[float] = []
    for claim in chains:
        if model.is_uncertain(claim):
            continue
        refs = [r for r in ((claim.get("value") or {}).get("refs") or ()) if r in by_ref]
        if len(refs) < 3:
            continue
        ax, ay = by_ref[refs[0]].position
        bx, by = by_ref[refs[-1]].position
        dx, dy = bx - ax, by - ay
        span = math.hypot(dx, dy)
        if span < 0.5:
            scores.append(100.0)
            continue
        ux, uy = dx / span, dy / span
        prev = 0.0
        pen = 0.0
        for r in refs[1:-1]:
            px, py = by_ref[r].position
            proj = (px - ax) * ux + (py - ay) * uy
            perp = abs((px - ax) * (-uy) + (py - ay) * ux)
            if proj < prev - 0.25:
                pen += 35.0
            if perp > 0.25 * span:
                pen += min(30.0, 15.0 * (perp / span))
            prev = max(prev, proj)
        scores.append(_clip(100.0 - pen))
    return round(sum(scores) / len(scores), 2) if scores else None


def _symmetry_score(board: Board, intent: dict | None) -> float | None:
    pairs = (intent or {}).get("matched_pairs") or ()
    if not pairs:
        return None
    by_ref = {fp.ref: fp for fp in board.footprints}
    scores: list[float] = []
    for claim in pairs:
        if model.is_uncertain(claim):
            continue
        val = claim.get("value") or {}
        ra, rb = val.get("ref_a"), val.get("ref_b")
        if ra not in by_ref or rb not in by_ref:
            continue
        fa, fb = by_ref[ra], by_ref[rb]
        s = 100.0
        ra90 = round(fa.rotation / 90.0) % 4
        rb90 = round(fb.rotation / 90.0) % 4
        if (ra90 & 1) != (rb90 & 1):
            s -= 40.0
        elif ra90 != rb90:
            s -= 15.0
        max_sep = float(val.get("max_sep_mm", 5.0))
        d_ab = math.hypot(fa.x - fb.x, fa.y - fb.y)
        if d_ab > max_sep:
            s -= min(30.0, 10.0 * (d_ab - max_sep))
        anc = val.get("anchor")
        if anc and anc in by_ref:
            fc = by_ref[anc]
            da = math.hypot(fa.x - fc.x, fa.y - fc.y)
            db = math.hypot(fb.x - fc.x, fb.y - fc.y)
            s -= min(30.0, 15.0 * abs(da - db))
        scores.append(_clip(s))
    return round(sum(scores) / len(scores), 2) if scores else None


def components_v2(
    board: Board,
    intent: dict | None,
    m: dict,
    route: dict | None,
    *,
    escape_witness: dict | None = None,
) -> dict[str, float | None]:
    from . import senior_scorecard

    base = components(m, route)
    pol = senior_scorecard.audit_pad_polarity(board, intent)
    pin_polarity = (
        round(_clip(100.0 * (1.0 - pol["backwards_count"] / pol["checked"])), 2)
        if pol.get("checked") else None
    )
    vg = rf_and_escape.audit_via_gap_exact(board, intent)
    via_gap = round(_clip(100.0 * vg["pass_rate"]), 2) if vg.get("checked") else None
    fr = senior_scorecard.audit_blocked_ic_fronts(board)
    front_rate = (1.0 - fr["blocked_count"] / fr["checked_pins"]) if fr.get("checked_pins") else None
    if front_rate is not None and escape_witness and escape_witness.get("pins_checked"):
        esc_score = round(_clip(100.0 * (0.7 * front_rate + 0.3 * float(escape_witness["escape_rate"]))), 2)
    elif front_rate is not None:
        esc_score = round(_clip(100.0 * front_rate), 2)
    elif escape_witness and escape_witness.get("pins_checked"):
        esc_score = round(_clip(100.0 * float(escape_witness["escape_rate"])), 2)
    else:
        esc_score = None
    return {
        **base,
        "pin_polarity": pin_polarity,
        "via_gap": via_gap,
        "escape_fronts": esc_score,
        "chain_monotonicity": _chain_monotonicity_score(board, intent),
        "symmetry": _symmetry_score(board, intent),
    }


def pro_score_v2(parts: dict[str, float | None]) -> dict:
    used = {k: w for k, w in WEIGHTS_V2.items() if parts.get(k) is not None}
    total = sum(used.values())
    score = sum(parts[k] * w for k, w in used.items()) / total if total else None
    return {
        "version": PRO_SCORE_V2_VERSION,
        "calibrated": True,
        "score": round(score, 2) if score is not None else None,
        "components": {k: (round(v, 2) if v is not None else None) for k, v in parts.items()},
        "weights_used": used,
    }


def evaluate(board: Board, route: dict | None = None, fixed: set[str] | None = None,
             intent: dict | None = None, *, copper_board: Board | None = None,
             include_escape_witness: bool = False) -> dict:
    """``route``: metrics of a route check on the same placement; ``fixed``: the S1 parts; ``intent``: the
    design intent (drafted from the netlist when not given, which is placement-independent)."""
    from ..intent import infer

    if intent is None:
        intent = infer.draft(board)
    findings = legality.check(board, fixed=fixed, intent=intent)
    legal = legality.summary(findings)
    loops = metrics.critical_loops(board, intent)
    loops["intent_sha256"] = model.intent_hash(intent)
    lint_report = lint.audit(copper_board if copper_board is not None else board, intent)
    m = {"hpwl": metrics.hpwl(board), "crossings": metrics.crossings(board), "rudy": metrics.rudy(board),
         "pathfinder": congestion.summary(board), "lint": lint_report,
         "critical_loops": loops, "regularity": metrics.regularity(board),
         "utilization": metrics.board_utilization(board)}
    esc_w = rf_and_escape.local_escape_witness(board, intent, time_budget_s=0.4) if include_escape_witness else None
    if esc_w is not None:
        m["escape_witness"] = esc_w
    return {
        "legality": legal,
        "metrics": m,
        "pro_score": pro_score(components(m, route)),
        "pro_score_v2": pro_score_v2(components_v2(board, intent, m, route, escape_witness=esc_w)),
        "capacity_warnings": board.warnings,
        "unknowns": board.unknowns,
    }

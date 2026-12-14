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
DEFAULT_ROUTED_DRC_DECAY = 0.10
ADVISORY_CALIBRATION_N = 10
ADVISORY_THRESHOLDS = {
    "blocked_front_rate_max": 0.125,
    "via_gap_pass_rate_min": 0.90,
    "pad_polarity_pass_rate_min": 0.70,
    "lint_raw_4l_min": 55.0,
}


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
    decap_s = None
    if d.get("n"):
        med_s = _clip(100.0 * (DECAP_BAD_MM - d["median_mm"]) / (DECAP_BAD_MM - DECAP_GOOD_MM))
        p90_v = d.get("p90_mm", d["median_mm"])
        p90_s = _clip(100.0 * (DECAP_BAD_MM - p90_v) / (DECAP_BAD_MM - DECAP_GOOD_MM))
        decap_s = 0.65 * med_s + 0.35 * p90_s
    xtal = m["critical_loops"].get("crystal_ic_distance") or {}
    xload = m["critical_loops"].get("crystal_load_distance") or {}
    xtal_s = None
    if xtal.get("n"):
        # Reuse existing calibrated loop scale (DECAP_GOOD_MM..DECAP_BAD_MM) for crystal-to-IC / load caps
        xc_s = _clip(100.0 * (DECAP_BAD_MM - xtal["max_mm"]) / (DECAP_BAD_MM - DECAP_GOOD_MM))
        if xload.get("n"):
            xl_s = _clip(100.0 * (DECAP_BAD_MM - xload["max_mm"]) / (DECAP_BAD_MM - DECAP_GOOD_MM))
            xtal_s = 0.70 * xc_s + 0.30 * xl_s
        else:
            xtal_s = xc_s
    if decap_s is not None and xtal_s is not None:
        loops = 0.70 * decap_s + 0.30 * xtal_s
    else:
        loops = decap_s if decap_s is not None else xtal_s
    ratsnest = 100.0 / (1.0 + 4.0 * m["crossings"]["per_edge"])
    reg = m["regularity"]
    sp_u = float(reg.get("spacing_uniformity", 1.0)) if reg.get("n") else 1.0
    regularity = (100.0 * (0.40 * reg["aligned_fraction"] + 0.25 * reg["rotation_on_90_grid"]
                           + 0.15 * reg["dominant_axis_fraction"] + 0.20 * sp_u) if reg.get("n") else None)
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
            max_wander = max(math.hypot(by_ref[r].x - ax, by_ref[r].y - ay) for r in refs[1:-1])
            scores.append(_clip(100.0 - 20.0 * max(0.0, max_wander - 1.0)))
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
            if proj > span + 0.25:
                # Penalize overshooting past the chain endpoint (A -> B(50) -> C(10))
                overshoot = proj - span
                pen += min(60.0, 25.0 + 15.0 * (overshoot / span))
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
    _audits: dict | None = None,
) -> dict[str, float | None]:
    from . import senior_scorecard

    base = components(m, route)
    pol = (_audits or {}).get("pol") or senior_scorecard.audit_pad_polarity(board, intent)
    pin_polarity = (
        round(_clip(100.0 * (1.0 - pol["backwards_count"] / pol["checked"])), 2)
        if pol.get("checked") else None
    )
    vg = (_audits or {}).get("vg") or rf_and_escape.audit_via_gap_exact(board, intent)
    via_gap = round(_clip(100.0 * vg["pass_rate"]), 2) if vg.get("checked") else None
    fr = (_audits or {}).get("fr") or senior_scorecard.audit_blocked_ic_fronts(board)
    if _audits is not None:
        _audits["pol"] = pol
        _audits["vg"] = vg
        _audits["fr"] = fr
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


def _extract_route_drc_counts(route: dict | None, route_drc: dict | None = None) -> tuple[int | None, int | None]:
    rc = None
    nnr = None
    if isinstance(route_drc, dict):
        if route_drc.get("router_caused") is not None:
            rc = int(route_drc["router_caused"])
        if route_drc.get("new_non_routing") is not None:
            nnr = int(route_drc["new_non_routing"])
    if isinstance(route, dict):
        if rc is None and route.get("drc_router_caused") is not None:
            rc = int(route["drc_router_caused"])
        if nnr is None and route.get("drc_new_non_routing") is not None:
            nnr = int(route["drc_new_non_routing"])
    return rc, nnr


def routed_quality_v2(
    parts_v2: dict[str, float | None],
    route: dict | None,
    *,
    route_drc: dict | None = None,
    drc_decay: float = DEFAULT_ROUTED_DRC_DECAY,
) -> dict | None:
    """Multiplicative post-route quality metric, kept strictly separate from pre-route ``pro_score_v2``.

    ``score = place_only_v2 * coverage / (1 + drc_decay * drc_new)``.
    ``drc_decay`` is configurable and explicitly marked uncalibrated until multi-board expert calibration.
    """
    if not isinstance(route, dict) or route.get("coverage") is None:
        return None
    if not math.isfinite(drc_decay) or drc_decay < 0.0:
        raise ValueError(f"drc_decay must be finite and >= 0, got {drc_decay!r}")
    used = {k: w for k, w in WEIGHTS_V2.items() if k != "routability" and parts_v2.get(k) is not None}
    total_w = sum(used.values())
    if total_w <= 0:
        return None
    place_only = sum(float(parts_v2[k]) * w for k, w in used.items()) / total_w
    cov = max(0.0, min(1.0, float(route["coverage"])))
    rc, nnr = _extract_route_drc_counts(route, route_drc)
    if rc is not None or nnr is not None:
        drc_new = max(0, int(rc or 0) + int(nnr or 0))
    elif route.get("drc_new_total") is not None:
        drc_new = max(0, int(route["drc_new_total"]))
    elif route.get("drc_new") is not None:
        drc_new = max(0, int(route["drc_new"]))
    else:
        drc_new = 0
    val = place_only * cov / (1.0 + float(drc_decay) * drc_new)
    return {
        "version": PRO_SCORE_V2_VERSION,
        "calibrated": False,
        "drc_decay_calibrated": False,
        "drc_decay": float(drc_decay),
        "score": round(val, 2),
        "place_only_v2": round(place_only, 2),
        "coverage": round(cov, 4),
        "drc_new": drc_new,
        "weights_used": used,
    }


def acceptance_gates(
    board: Board,
    legal: dict,
    lint_report: dict,
    route: dict | None = None,
    *,
    route_drc: dict | None = None,
    pol: dict | None = None,
    vg: dict | None = None,
    fr: dict | None = None,
) -> dict:
    """Two-tier acceptance structure: fabrication_hard gates ``approved``; advisory badges never gate or rank."""
    strict_viols = int(legal.get("strict_violations", legal.get("violations", 0)) or 0)
    lint_crit = int(lint_report.get("critical_count", lint_report.get("critical_errors", 0)) or 0)
    lint_raw = lint_report.get("raw_score", lint_report.get("score"))
    n_layers = len(board.copper_layers) or 2

    hard_checks: dict[str, dict] = {
        "legality_violations": {"measured": strict_viols, "limit": 0, "op": "==", "passed": strict_viols == 0},
        "lint_critical": {"measured": lint_crit, "limit": 0, "op": "==", "passed": lint_crit == 0},
    }
    if isinstance(route, dict):
        rc, nnr = _extract_route_drc_counts(route, route_drc)
        if rc is not None:
            hard_checks["drc_router_caused"] = {"measured": rc, "limit": 0, "op": "==", "passed": rc == 0}
        if nnr is not None:
            hard_checks["drc_new_non_routing"] = {"measured": nnr, "limit": 0, "op": "==", "passed": nnr == 0}
        if route.get("unrouted") is not None:
            unr = int(route["unrouted"])
            hard_checks["unrouted"] = {"measured": unr, "limit": 0, "op": "==", "passed": unr == 0}
        if route.get("drc_track_dangling") is not None or route.get("drc_via_dangling") is not None:
            dang = int(route.get("drc_track_dangling") or 0) + int(route.get("drc_via_dangling") or 0)
            hard_checks["dangling"] = {"measured": dang, "limit": 0, "op": "==", "passed": dang == 0}
        elif route.get("dangling") is not None:
            dang = int(route["dangling"])
            hard_checks["dangling"] = {"measured": dang, "limit": 0, "op": "==", "passed": dang == 0}

    hard_passed = all(row["passed"] for row in hard_checks.values())

    adv_checks: dict[str, dict] = {}
    if fr is not None and fr.get("checked_pins"):
        blk_rate = round(fr["blocked_count"] / fr["checked_pins"], 4)
        lim = ADVISORY_THRESHOLDS["blocked_front_rate_max"]
        adv_checks["blocked_front_rate"] = {
            "measured": blk_rate, "limit": lim, "op": "<=", "passed": blk_rate <= lim,
        }
    if vg is not None and vg.get("checked"):
        vg_rate = round(float(vg["pass_rate"]), 4)
        lim = ADVISORY_THRESHOLDS["via_gap_pass_rate_min"]
        adv_checks["via_gap_pass_rate"] = {
            "measured": vg_rate, "limit": lim, "op": ">=", "passed": vg_rate >= lim,
        }
    if pol is not None and pol.get("checked"):
        pol_rate = round(1.0 - pol["backwards_count"] / pol["checked"], 4)
        lim = ADVISORY_THRESHOLDS["pad_polarity_pass_rate_min"]
        adv_checks["pad_polarity_pass_rate"] = {
            "measured": pol_rate, "limit": lim, "op": ">=", "passed": pol_rate >= lim,
        }
    if n_layers >= 4 and lint_raw is not None:
        lim = ADVISORY_THRESHOLDS["lint_raw_4l_min"]
        adv_checks["lint_raw_4l"] = {
            "measured": round(float(lint_raw), 2), "limit": lim, "op": ">=", "passed": float(lint_raw) >= lim,
        }
    else:
        adv_checks["lint_2l_no_critical"] = {
            "measured": lint_crit, "limit": 0, "op": "==", "passed": lint_crit == 0,
        }

    return {
        "approved": hard_passed,
        "fabrication_hard": {
            "used_in_acceptance": True,
            "passed": hard_passed,
            "checks": hard_checks,
        },
        "placement_quality_advisory": {
            "calibration_n": ADVISORY_CALIBRATION_N,
            "provisional": True,
            "used_in_ranking": False,
            "used_in_acceptance": False,
            "calibration_source": "U1+U2 human expert quantiles (n=10)",
            "passed": all(row["passed"] for row in adv_checks.values()) if adv_checks else True,
            "checks": adv_checks,
        },
    }


def _average_ranks(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        avg_r = 0.5 * (i + j) + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg_r
        i = j + 1
    return ranks


def _spearman(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 3:
        return None
    rx, ry = _average_ranks(xs), _average_ranks(ys)
    mx, my = sum(rx) / n, sum(ry) / n
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry, strict=True))
    dx = math.sqrt(sum((a - mx) ** 2 for a in rx))
    dy = math.sqrt(sum((b - my) ** 2 for b in ry))
    if dx <= 1e-12 or dy <= 1e-12:
        return None
    return round(num / (dx * dy), 4)


def within_board_calibration(
    board_groups: list[dict],
    *,
    score_key: str = "routed_quality_v2",
    target_key: str = "coverage",
    tie_eps: float = 1e-6,
) -> dict:
    """Measure within-board score-vs-outcome agreement across multiple candidates of the SAME board.

    Avoids cross-board density confounding (Simpson's paradox) by evaluating pairwise concordance
    and Spearman rank correlation strictly within each board before macro-averaging.
    """
    per_board: list[dict] = []
    total_pairs = 0
    total_concordant = 0
    spearmans: list[float] = []
    for grp in board_groups:
        bid = str(grp.get("board_id") or "board")
        cands = [
            c for c in (grp.get("candidates") or ())
            if c.get(score_key) is not None and c.get(target_key) is not None
        ]
        if len(cands) < 2:
            continue
        xs = [float(c[score_key]) for c in cands]
        ys = [float(c[target_key]) for c in cands]
        pairs = 0
        conc = 0
        for i in range(len(cands)):
            for j in range(i + 1, len(cands)):
                dx = xs[i] - xs[j]
                dy = ys[i] - ys[j]
                if abs(dy) <= tie_eps:
                    continue
                pairs += 1
                if dx * dy > 0.0:
                    conc += 1
        rho = _spearman(xs, ys)
        if rho is not None:
            spearmans.append(rho)
        total_pairs += pairs
        total_concordant += conc
        per_board.append({
            "board_id": bid,
            "n_candidates": len(cands),
            "n_pairs": pairs,
            "concordant_pairs": conc,
            "concordance": round(conc / pairs, 4) if pairs else None,
            "spearman_rho": rho,
        })
    board_concs = [b["concordance"] for b in per_board if b["concordance"] is not None]
    return {
        "score_key": score_key,
        "target_key": target_key,
        "n_boards": len(per_board),
        "n_pairs": total_pairs,
        "micro_concordance": round(total_concordant / total_pairs, 4) if total_pairs else None,
        "macro_concordance": round(sum(board_concs) / len(board_concs), 4) if board_concs else None,
        "mean_spearman_rho": round(sum(spearmans) / len(spearmans), 4) if spearmans else None,
        "per_board": per_board,
    }


def evaluate(board: Board, route: dict | None = None, fixed: set[str] | None = None,
             intent: dict | None = None, *, copper_board: Board | None = None,
             include_escape_witness: bool = False,
             route_drc: dict | None = None,
             drc_decay: float = DEFAULT_ROUTED_DRC_DECAY) -> dict:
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
    audits: dict = {}
    v2_parts = components_v2(board, intent, m, route, escape_witness=esc_w, _audits=audits)
    gates = acceptance_gates(
        board, legal, lint_report, route,
        route_drc=route_drc, pol=audits.get("pol"), vg=audits.get("vg"), fr=audits.get("fr"),
    )
    return {
        "legality": legal,
        "metrics": m,
        "pro_score": pro_score(components(m, route)),
        "pro_score_v2": pro_score_v2(v2_parts),
        "routed_quality_v2": routed_quality_v2(v2_parts, route, route_drc=route_drc, drc_decay=drc_decay),
        "acceptance_gates": gates,
        "capacity_warnings": board.warnings,
        "unknowns": board.unknowns,
    }

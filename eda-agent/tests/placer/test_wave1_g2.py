# SPDX-License-Identifier: MIT
"""Unit tests for Wave 1 G2 floorplan selector (_floorplan_rank & _compare_floorplans)."""

from __future__ import annotations

from eda_agent.placer.place import pipeline


def test_floorplan_rank_prefers_unobstructed_exits_and_via_gaps() -> None:
    legal_info = {"strict_violations": 0, "illegal_after_s5": [], "s4_failed": []}
    m_base = {
        "crossings": 9,
        "decap_p90_mm": 2.08,
        "all_decap_p90_mm": 2.08,
        "decap_median_mm": 1.66,
        "placement_pro_score": 89.21,
        "esd_max_mm": 2.61,
        "pad_polarity_backwards": 0,
        "ic_fronts_blocked": 4,
        "via_gap_failed": 0,
    }
    m_comb = {
        **m_base,
        "crossings": 12,
        "decap_p90_mm": 3.05,
        "decap_median_mm": 1.44,
        "placement_pro_score": 87.61,
    }
    r_base = pipeline._floorplan_rank(legal_info, m_base, {"clear": 3, "total": 28})
    r_comb = pipeline._floorplan_rank(legal_info, m_comb, {"clear": 18, "total": 28})
    assert r_comb < r_base, f"Expected 18/28 exits to outrank 3/28 exits: {r_comb} vs {r_base}"

    m_vg_bad = {**m_comb, "via_gap_failed": 3}
    r_vg_bad = pipeline._floorplan_rank(legal_info, m_vg_bad, {"clear": 18, "total": 28})
    assert r_comb < r_vg_bad, "via_gap_failed must worsen _floorplan_rank"


def test_compare_floorplans_unlocks_big_escape_win(monkeypatch) -> None:
    legal_info = {"strict_violations": 0, "illegal_after_s5": [], "s4_failed": []}
    base_m = {
        "crossings": 12,
        "decap_p90_mm": 1.98,
        "resolved_decaps": 4,
        "all_decap_p90_mm": 1.98,
        "decap_median_mm": 1.45,
        "placement_pro_score": 86.17,
        "esd_max_mm": 2.64,
        "pad_polarity_backwards": 0,
        "ic_fronts_blocked": 4,
        "via_gap_failed": 0,
    }
    trial_m = {
        **base_m,
        "crossings": 11,
        "decap_p90_mm": 2.80,
        "all_decap_p90_mm": 2.16,
        "decap_median_mm": 1.37,
        "placement_pro_score": 86.71,
        "ic_fronts_blocked": 1,
    }
    monkeypatch.setattr(pipeline, "_floorplan_metrics", lambda b, intent: trial_m)
    res = pipeline._compare_floorplans(
        None, legal_info, None, legal_info, {},
        base_metrics=base_m,
        candidate_audit={"clear": 17, "total": 28},
        baseline_audit={"clear": 3, "total": 28},
    )
    assert res["use_baseline"] is False, f"big_escape_win should not be rejected: {res}"
    assert res["regressions"] == []

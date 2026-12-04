# SPDX-License-Identifier: MIT
"""Unit tests for Wave 1 G4 scoring: routed_quality_v2, acceptance_gates, within_board_calibration."""

from __future__ import annotations

import pytest
from eda_agent.placer.eval import score
from eda_agent.placer.ir import (
    Board,
    CopperLayer,
    Courtyard,
    Footprint,
    Net,
    NetClass,
    Outline,
    Pad,
)


def _simple_board(n_layers: int = 4) -> Board:
    layers = [CopperLayer("F.Cu", "F.Cu", 0)]
    for i in range(1, n_layers - 1):
        layers.append(CopperLayer(f"In{i}.Cu", f"In{i}.Cu", i))
    layers.append(CopperLayer("B.Cu", "B.Cu", 31))
    fp1 = Footprint(
        "R1", "10k", "Resistor_SMD:R_0603", 10.0, 10.0, 0.0,
        pads=[
            Pad("1", "SIG", (-0.8, 0.0), (0.8, 0.9), layers=("F.Cu",)),
            Pad("2", "GND", (0.8, 0.0), (0.8, 0.9), layers=("F.Cu",)),
        ],
        courtyard=Courtyard("file", [[(-1.5, -0.7), (1.5, -0.7), (1.5, 0.7), (-1.5, 0.7)]]),
    )
    fp2 = Footprint(
        "R2", "10k", "Resistor_SMD:R_0603", 20.0, 10.0, 0.0,
        pads=[
            Pad("1", "SIG", (-0.8, 0.0), (0.8, 0.9), layers=("F.Cu",)),
            Pad("2", "GND", (0.8, 0.0), (0.8, 0.9), layers=("F.Cu",)),
        ],
        courtyard=Courtyard("file", [[(-1.5, -0.7), (1.5, -0.7), (1.5, 0.7), (-1.5, 0.7)]]),
    )
    return Board(
        name=f"g4_board_{n_layers}l",
        footprints=[fp1, fp2],
        outline=[Outline([(0.0, 0.0), (30.0, 0.0), (30.0, 20.0), (0.0, 20.0)])],
        board_area_mm2=600.0,
        copper_layers=layers,
        netclasses=[NetClass("Default", clearance=0.15, track_width=0.15, via_diameter=0.5, via_drill=0.3)],
        nets=[Net("SIG", "Default", 2), Net("GND", "Default", 2)],
    )


def test_routed_quality_v2_is_separate_multiplicative_and_marked_uncalibrated() -> None:
    parts_v2 = {
        "routability": 10.0,
        "critical_loops": 90.0,
        "ratsnest": 90.0,
        "regularity": 90.0,
        "lint": 90.0,
        "pin_polarity": 90.0,
        "via_gap": 90.0,
        "escape_fronts": 90.0,
        "chain_monotonicity": None,
        "symmetry": None,
    }
    # Pre-route pro_score_v2 stays additive and untouched
    ps2 = score.pro_score_v2(parts_v2)
    assert ps2["score"] > 65.0

    # Unrouted -> routed_quality_v2 returns None
    assert score.routed_quality_v2(parts_v2, None) is None

    # Low coverage with 178 DRC errors (historical adf4158 scenario) collapses sharply
    rq_bad = score.routed_quality_v2(
        parts_v2,
        {"coverage": 0.90, "drc_router_caused": 178, "drc_new_non_routing": 0},
    )
    assert rq_bad is not None
    assert rq_bad["calibrated"] is False
    assert rq_bad["drc_decay_calibrated"] is False
    assert rq_bad["drc_decay"] == pytest.approx(0.10)
    assert rq_bad["place_only_v2"] == pytest.approx(90.0)
    assert rq_bad["score"] == pytest.approx(round(90.0 * 0.90 / (1.0 + 0.10 * 178), 2))
    assert rq_bad["score"] < 5.0

    # Configurable drc_decay works and validates negative inputs
    rq_custom = score.routed_quality_v2(
        parts_v2,
        {"coverage": 0.80, "drc_router_caused": 2, "drc_new_non_routing": 0},
        drc_decay=0.25,
    )
    assert rq_custom is not None
    assert rq_custom["score"] == pytest.approx(round(90.0 * 0.80 / 1.5, 2))
    with pytest.raises(ValueError, match="drc_decay"):
        score.routed_quality_v2(parts_v2, {"coverage": 0.8}, drc_decay=-0.1)


def test_acceptance_gates_separate_fabrication_hard_from_provisional_advisory() -> None:
    b4 = _simple_board(4)
    legal_ok = {"strict_violations": 0, "violations": 0}
    lint_ok_low_raw = {"critical_count": 0, "score": 60.0, "raw_score": 40.0}
    route_clean = {
        "coverage": 1.0,
        "unrouted": 0,
        "drc_router_caused": 0,
        "drc_new_non_routing": 0,
        "drc_track_dangling": 0,
        "drc_via_dangling": 0,
    }
    # Advisory metrics ALL FAIL (blocked_front_rate=0.40, via_gap=0.50, pol=0.50, lint_raw=40 < 55)
    gates = score.acceptance_gates(
        b4,
        legal_ok,
        lint_ok_low_raw,
        route_clean,
        pol={"checked": 10, "backwards_count": 5},
        vg={"checked": 10, "pass_rate": 0.50},
        fr={"checked_pins": 10, "blocked_count": 4},
    )
    # Condition 5: advisory badges NEVER block approval or enter ranking
    assert gates["approved"] is True
    assert gates["fabrication_hard"]["passed"] is True
    adv = gates["placement_quality_advisory"]
    assert adv["passed"] is False
    assert adv["calibration_n"] == 10
    assert adv["provisional"] is True
    assert adv["used_in_ranking"] is False
    assert adv["used_in_acceptance"] is False
    assert "lint_raw_4l" in adv["checks"]

    # Fabrication hard failure flips approved -> False
    gates_fail = score.acceptance_gates(
        b4,
        legal_ok,
        lint_ok_low_raw,
        {**route_clean, "drc_router_caused": 1},
    )
    assert gates_fail["approved"] is False
    assert gates_fail["fabrication_hard"]["checks"]["drc_router_caused"]["passed"] is False

    # 2L board uses lint_2l_no_critical instead of lint_raw >= 55
    b2 = _simple_board(2)
    gates_2l = score.acceptance_gates(b2, legal_ok, lint_ok_low_raw, route_clean)
    assert "lint_2l_no_critical" in gates_2l["placement_quality_advisory"]["checks"]
    assert "lint_raw_4l" not in gates_2l["placement_quality_advisory"]["checks"]


def test_evaluate_preserves_pro_score_v2_and_adds_routed_quality_and_gates() -> None:
    b = _simple_board(4)
    ev_pre = score.evaluate(b)
    assert ev_pre["pro_score_v2"]["version"] == 2
    assert ev_pre["routed_quality_v2"] is None
    assert ev_pre["acceptance_gates"]["approved"] is True

    ev_post = score.evaluate(
        b,
        route={"coverage": 0.95, "unrouted": 1, "drc_track_dangling": 0, "drc_via_dangling": 0},
        route_drc={"router_caused": 0, "new_non_routing": 0},
    )
    assert ev_post["pro_score_v2"]["version"] == 2
    assert ev_post["routed_quality_v2"] is not None
    assert ev_post["routed_quality_v2"]["coverage"] == pytest.approx(0.95)
    assert ev_post["acceptance_gates"]["approved"] is False
    assert ev_post["acceptance_gates"]["fabrication_hard"]["checks"]["unrouted"]["passed"] is False


def test_within_board_calibration_avoids_simpsons_paradox() -> None:
    # Dense board has high score / low coverage; sparse board has low score / high coverage.
    # Pooled across boards correlation is negative, yet WITHIN every board it is +1.0!
    groups = [
        {
            "board_id": "dense_board",
            "candidates": [
                {"routed_quality_v2": 80.0, "coverage": 0.15},
                {"routed_quality_v2": 85.0, "coverage": 0.25},
                {"routed_quality_v2": 90.0, "coverage": 0.35},
            ],
        },
        {
            "board_id": "sparse_board",
            "candidates": [
                {"routed_quality_v2": 50.0, "coverage": 0.80},
                {"routed_quality_v2": 55.0, "coverage": 0.90},
                {"routed_quality_v2": 60.0, "coverage": 0.98},
            ],
        },
    ]
    cal = score.within_board_calibration(groups)
    assert cal["n_boards"] == 2
    assert cal["n_pairs"] == 6
    assert cal["micro_concordance"] == pytest.approx(1.0)
    assert cal["macro_concordance"] == pytest.approx(1.0)
    assert cal["mean_spearman_rho"] == pytest.approx(1.0)

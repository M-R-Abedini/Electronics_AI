# SPDX-License-Identifier: MIT
"""Unit tests for Wave 1 G3 isolated SA feature flags (G3a-G3d)."""

from __future__ import annotations

import pytest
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
from eda_agent.placer.place import problem


def _rect_cy(hx: float, hy: float) -> Courtyard:
    return Courtyard("file", [[(-hx, -hy), (hx, -hy), (hx, hy), (-hx, hy)]])


def _make_g3_board() -> Board:
    def _ic_pads(prefix: str) -> list[Pad]:
        pts = [
            (-1.2, -0.75), (-1.2, -0.25), (-1.2, 0.25), (-1.2, 0.75),
            (1.2, -0.75), (1.2, -0.25), (1.2, 0.25), (1.2, 0.75),
        ]
        nets = ["+3V3", "GND", f"{prefix}_L1", f"{prefix}_L2", f"{prefix}_R1", f"{prefix}_R2", "SIG_CLK", "GND"]
        return [
            Pad(str(i + 1), nets[i], pt, (0.5, 0.25), layers=("F.Cu",))
            for i, pt in enumerate(pts)
        ]

    u1 = Footprint("U1", "MCU", "Package_QFP:LQFP-8", 10.0, 10.0, 0.0, pads=_ic_pads("U1"), courtyard=_rect_cy(1.5, 1.2))
    u2 = Footprint("U2", "AFE", "Package_QFP:LQFP-8", 13.4, 10.0, 0.0, pads=_ic_pads("U2"), courtyard=_rect_cy(1.5, 1.2))
    c1 = Footprint(
        "C1", "100nF", "Capacitor_SMD:C_0402", 20.0, 10.0, 0.0,
        pads=[
            Pad("1", "+3V3", (-0.45, 0.0), (0.5, 0.5), layers=("F.Cu",)),
            Pad("2", "GND", (0.45, 0.0), (0.5, 0.5), layers=("F.Cu",)),
        ],
        courtyard=_rect_cy(0.8, 0.4),
    )
    y1 = Footprint(
        "Y1", "16MHz", "Crystal:Crystal_SMD_2016", 25.0, 10.0, 0.0,
        pads=[
            Pad("1", "SIG_CLK", (-0.8, 0.0), (0.6, 0.6), layers=("F.Cu",)),
            Pad("2", "GND", (0.8, 0.0), (0.6, 0.6), layers=("F.Cu",)),
        ],
        courtyard=_rect_cy(1.2, 0.8),
    )
    h1 = Footprint(
        "H1", "MountingHole", "MountingHole:M3", 3.0, 3.0, 0.0,
        pads=[Pad("1", None, (0.0, 0.0), (3.2, 3.2), kind="np_thru_hole", layers=("*.Cu",))],
        courtyard=_rect_cy(1.8, 1.8),
    )
    all_nets = ("+3V3", "GND", "SIG_CLK", "U1_L1", "U1_L2", "U1_R1", "U1_R2", "U2_L1", "U2_L2", "U2_R1", "U2_R2")
    return Board(
        name="g3_synthetic",
        footprints=[u1, u2, c1, y1, h1],
        outline=[Outline([(0.0, 0.0), (40.0, 0.0), (40.0, 30.0), (0.0, 30.0)])],
        board_area_mm2=1200.0,
        copper_layers=[CopperLayer("F.Cu", "F.Cu", 0), CopperLayer("B.Cu", "B.Cu", 31)],
        netclasses=[NetClass("Default", clearance=0.15, track_width=0.15, via_diameter=0.5, via_drill=0.3)],
        nets=[Net(n, "Default", 2) for n in all_nets],
    )


def test_resolve_sa_flags_defaults_and_validation() -> None:
    d = problem.resolve_sa_flags()
    assert d == {
        "front_blockers_all_movable": False,
        "front_ic_mutual_scale": 1.0,
        "via_gap_3site": False,
        "via_gap_weight": 2.0,
        "exempt_critical_reg_groups": False,
    }
    with pytest.raises(ValueError, match="unknown sa_flags"):
        problem.resolve_sa_flags({"not_a_real_flag": True})


def test_g3_flags_isolated_problem_build_and_rust_cost() -> None:
    board = _make_g3_board()

    # Default (baseline_w0): only small passive C1 is a front blocker; Y1 is NOT a blocker or decap
    pb_base = problem.build(board, precision_terms=True)
    ref_idx = {r: i for i, r in enumerate(pb_base.refs)}
    assert pb_base.front_blockers[ref_idx["C1"]] is True
    assert pb_base.front_blockers[ref_idx["U1"]] is False
    assert pb_base.front_blockers[ref_idx["U2"]] is False
    assert pb_base.front_blockers[ref_idx["Y1"]] is False
    assert pb_base.front_blockers[ref_idx["H1"]] is False
    assert [t[0] for t in pb_base.via_gap_terms] == [ref_idx["C1"]]
    assert pb_base.via_gap_terms[0][5] == pytest.approx(2.0)

    # G3a: all movable non-mechanical parts become front_blockers, while via_gap/polarity stay C1-only
    pb_g3a = problem.build(board, precision_terms=True, sa_flags={"front_blockers_all_movable": True})
    assert pb_g3a.front_blockers[ref_idx["U1"]] is True
    assert pb_g3a.front_blockers[ref_idx["U2"]] is True
    assert pb_g3a.front_blockers[ref_idx["C1"]] is True
    assert pb_g3a.front_blockers[ref_idx["Y1"]] is True
    assert pb_g3a.front_blockers[ref_idx["H1"]] is False
    assert [t[0] for t in pb_g3a.via_gap_terms] == [ref_idx["C1"]]

    # G3b: front_ic_mutual_scale=0.5 halves IC-vs-IC front overlap cost in Rust
    pb_g3b = problem.build(
        board,
        precision_terms=True,
        sa_flags={"front_blockers_all_movable": True, "front_ic_mutual_scale": 0.5},
    )
    core_a = problem.rust_problem(pb_g3a)
    core_b = problem.rust_problem(pb_g3b)
    cost_a = core_a.cost()["fronts"]
    cost_b = core_b.cost()["fronts"]
    assert cost_a > 0.0, "U1 and U2 should overlap each other's front zones at dx=3.4 mm"
    assert cost_b == pytest.approx(0.5 * cost_a, rel=1e-9)

    # G3c & G3d: via_gap_3site and via_gap_weight propagate cleanly into Rust
    pb_g3cd = problem.build(
        board,
        precision_terms=True,
        sa_flags={"via_gap_3site": True, "via_gap_weight": 6.0},
    )
    assert pb_g3cd.via_gap_3site is True
    assert pb_g3cd.via_gap_terms[0][5] == pytest.approx(6.0)
    core_cd = problem.rust_problem(pb_g3cd)
    assert "via_gap" in core_cd.cost()

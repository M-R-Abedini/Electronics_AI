# SPDX-License-Identifier: MIT
"""Regression tests for same-side pad-to-pad clearance when pads overhang file courtyards (catsniffer U4<->C23)."""

from __future__ import annotations

from eda_agent.placer.eval import legality
from eda_agent.placer.ir import (
    Board,
    CopperLayer,
    Courtyard,
    Footprint,
    Net,
    NetClass,
    Outline,
    Pad,
    Stackup,
)
from eda_agent.placer.place import problem


def _make_overhang_board(c23_y: float, *, same_net: bool = False) -> Board:
    """Reproduce U4 (file courtyard y=[-0.62, 0.62], pads reaching y=-1.11) next to C23."""
    u4 = Footprint(
        ref="U4",
        value="RF_SWITCH",
        lib_id="RF:Switch",
        x=10.0,
        y=10.0,
        rotation=0.0,
        side="F",
        courtyard=Courtyard("file", [[(0.0, -0.62), (2.0, -0.62), (2.0, 0.62), (0.0, 0.62)]]),
        pads=[
            Pad("2", "GND", (1.25, -0.66), (0.28, 0.90), layers=("F.Cu",)),
            Pad("3", "GND", (0.75, -0.66), (0.28, 0.90), layers=("F.Cu",)),
        ],
    )
    c23_net = "GND" if same_net else "SIG_RF"
    c23 = Footprint(
        ref="C23",
        value="100pF",
        lib_id="C:0603",
        x=11.0,
        y=c23_y,
        rotation=180.0,
        side="F",
        courtyard=Courtyard("file", [[(-1.475, -0.725), (1.475, -0.725), (1.475, 0.725), (-1.475, 0.725)]]),
        pads=[
            Pad("2", c23_net, (0.0, 0.0), (0.90, 0.95), layers=("F.Cu",)),
        ],
    )
    return Board(
        name="pad_overhang_clr",
        footprints=[u4, c23],
        outline=[Outline([(0.0, 0.0), (30.0, 0.0), (30.0, 20.0), (0.0, 20.0)])],
        board_area_mm2=600.0,
        copper_layers=[CopperLayer("F.Cu", "F.Cu", 0), CopperLayer("B.Cu", "B.Cu", 1)],
        nets=[Net("GND", "Default", 2), Net("SIG_RF", "Default", 1)],
        netclasses=[NetClass("Default", 0.15, 0.15, 0.4, 0.3)],
        rules={"min_clearance": 0.0},
        stackup=Stackup(source="test"),
    )


def test_legality_catches_overhanging_diff_net_pad_clearance_and_allows_same_net():
    # At y=8.30: U4 pad top is 10 - 0.66 - 0.45 = 8.89, C23 pad bottom is 8.30 + 0.475 = 8.775
    # -> gap = 0.115 mm < 0.150 mm Default netclass clearance (even though courtyards are 0.355 mm apart!).
    b_bad = _make_overhang_board(c23_y=8.30, same_net=False)
    findings = legality.check(b_bad, fixed=set())
    assert any(f.kind == "courtyard_overlap" and f.detail == "pad_clearance" and set(f.refs) == {"U4", "C23"} for f in findings)

    # Same-net pads at 0.115 mm do not violate copper clearance.
    b_same = _make_overhang_board(c23_y=8.30, same_net=True)
    assert legality.check(b_same, fixed=set()) == []

    # At y=8.10: gap = 0.315 mm >= 0.150 mm -> clean.
    b_ok = _make_overhang_board(c23_y=8.10, same_net=False)
    assert legality.check(b_ok, fixed=set()) == []


def test_problem_build_expands_overhanging_pad_box_by_default_clearance():
    b = _make_overhang_board(c23_y=8.30, same_net=False)
    pb = problem.build(b, side_policy="top_only")
    u4_box = pb.parts[pb.refs.index("U4")][:4]
    # Pad extends to y = -1.11; box must include at least half Default clearance + safety (<= -1.20).
    assert u4_box[1] <= -1.20
    # C23 courtyard already extends 0.25 mm beyond its pads -> solver box stays exact courtyard (-0.725).
    c23_box = pb.parts[pb.refs.index("C23")][:4]
    assert abs(c23_box[1] - (-0.725)) < 1e-6


def test_duplicate_ref_footprints_preserve_distinct_courtyards_in_problem_and_legality():
    """Multiple padless footprints sharing REF** (e.g. antmicro + OSHW logos) must keep distinct boxes."""
    wide_logo = Footprint(
        ref="REF**",
        uuid="u-logo-wide",
        value="logo",
        lib_id="Custom:WideLogo",
        x=15.0,
        y=10.0,
        rotation=0.0,
        side="F",
        courtyard=Courtyard("file", [[(-7.0, -3.0), (7.0, -3.0), (7.0, 3.0), (-7.0, 3.0)]]),
    )
    small_logo = Footprint(
        ref="REF**",
        uuid="u-logo-small",
        value="oshw",
        lib_id="Custom:SmallLogo",
        x=30.0,
        y=10.0,
        rotation=0.0,
        side="B",
        courtyard=Courtyard("file", [[(-2.0, -2.0), (2.0, -2.0), (2.0, 2.0), (-2.0, 2.0)]]),
    )
    r1 = Footprint(
        ref="R1",
        uuid="u-r1",
        value="10k",
        lib_id="R:0402",
        x=9.5,  # sits inside wide_logo (x=8..22), outside small_logo's [-2, 2] radius around x=15 (13..17)!
        y=10.0,
        rotation=0.0,
        side="F",
        courtyard=Courtyard("file", [[(-0.8, -0.5), (0.8, -0.5), (0.8, 0.5), (-0.8, 0.5)]]),
        pads=[Pad("1", "SIG1", (-0.4, 0.0), (0.4, 0.4), layers=("F.Cu",))],
    )
    board = Board(
        name="dup_ref_logos",
        footprints=[wide_logo, small_logo, r1],
        outline=[Outline([(0.0, 0.0), (40.0, 0.0), (40.0, 20.0), (0.0, 20.0)])],
        board_area_mm2=800.0,
        copper_layers=[CopperLayer("F.Cu", "F.Cu", 0), CopperLayer("B.Cu", "B.Cu", 1)],
        nets=[Net("SIG1", "Default", 1)],
        netclasses=[NetClass("Default", 0.15, 0.15, 0.4, 0.3)],
        stackup=Stackup(source="test"),
    )

    pb = problem.build(board)
    assert pb.parts[0][:5] == (-7.0, -3.0, 7.0, 3.0, 0)  # wide_logo keeps its 14x6 box on F
    assert pb.parts[1][:5] == (-2.0, -2.0, 2.0, 2.0, 1)  # small_logo keeps its 4x4 box on B

    findings = legality.check(board, fixed={"REF**"})
    assert any(f.kind == "courtyard_overlap" and set(f.refs) == {"R1", "REF**"} and not f.fixed for f in findings)
    assert not any(f.refs == ["REF**", "REF**"] for f in findings)

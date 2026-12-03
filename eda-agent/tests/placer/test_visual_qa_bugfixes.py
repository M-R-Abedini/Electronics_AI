# SPDX-License-Identifier: MIT
"""Regression tests for visual QA & Phase 2 bugs:
1. Grounded mounting pads with non-H prefixes (e.g. MP1 / MP_Pad6mm_Drill3mm on antmicro_lvds_adapter).
2. Unlocked net-attached board-level copper gr_poly stripping vs locked copper artwork side_obstacles (daniestevez_adf4158).
3. TiledGridRouter edge-pad free exit beyond copper_edge_clearance (electroniccats_catsniffer).
"""

from __future__ import annotations

from pathlib import Path

import placer_core
from eda_agent.placer.intent import infer
from eda_agent.placer.io import kicad
from eda_agent.placer.ir import (
    Board,
    CopperLayer,
    Courtyard,
    Footprint,
    Net,
    NetClass,
    Outline,
    Pad,
    derive,
)
from eda_agent.placer.place import problem


def _cy(w: float, h: float) -> Courtyard:
    return Courtyard("file", [[(-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2)]])


def test_grounded_mp_mounting_pad_is_fixed_and_inferred_mechanical():
    mp1 = Footprint(
        "MP1", "MP_Pad6mm_Drill3mm", "antmicro-footprints:MP_Pad6mm_Drill3mm",
        5.0, 5.0, 0.0, "F", False,
        [Pad("1", "GND", (0.0, 0.0), (6.0, 6.0), shape="circle", kind="thru_hole", drill=(3.0, 3.0))],
        _cy(6.5, 6.5),
    )
    r1 = Footprint(
        "R1", "10k", "Resistor_SMD:R_0603", 15.0, 10.0, 0.0, "F", False,
        [Pad("1", "SIG", (-0.8, 0.0), (0.8, 0.9)), Pad("2", "GND", (0.8, 0.0), (0.8, 0.9))],
        _cy(2.6, 1.4),
    )
    board = derive(Board(
        name="mp_fix_test",
        outline=[Outline([(0.0, 0.0), (30.0, 0.0), (30.0, 20.0), (0.0, 20.0)])],
        board_area_mm2=600.0,
        copper_layers=[CopperLayer("F.Cu", "F.Cu", 0), CopperLayer("B.Cu", "B.Cu", 1)],
        footprints=[mp1, r1],
        nets=[Net("GND", "Default", 2), Net("SIG", "Default", 1)],
        netclasses=[NetClass("Default", 0.15, 0.2, 0.5, 0.25)],
    ))
    fixed = problem.fixed_parts(board)
    assert "MP1" in fixed and "mounting hole" in fixed["MP1"]
    assert "R1" not in fixed

    drafted = infer.draft(board)
    assert drafted["parts"]["MP1"]["role"]["value"] == "mechanical"


def test_unlocked_net_gr_poly_stripped_while_locked_copper_artwork_becomes_side_obstacle(tmp_path: Path):
    sample = """\
(kicad_pcb
  (version 20241229)
  (gr_poly
    (pts (xy 10 10) (xy 14 10) (xy 14 12) (xy 10 12))
    (stroke (width 0.2) (type solid))
    (fill yes)
    (layer "F.Cu")
    (net 31)
    (uuid "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1")
  )
  (gr_poly
    (pts (xy 15 10) (xy 18 10) (xy 18 12) (xy 15 12))
    (stroke (width 0.2) (type solid))
    (fill yes)
    (layer "F.Cu")
    (net "+3V0")
    (uuid "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa4")
  )
  (gr_poly
    (pts (xy 20 10) (xy 24 10) (xy 24 12) (xy 20 12))
    (stroke (width 0.2) (type solid))
    (fill yes)
    (layer "F.Cu")
    (net 32)
    (locked yes)
    (uuid "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa2")
  )
  (gr_rect
    (start 0 0) (end 40 30)
    (stroke (width 0.1) (type solid))
    (layer "Edge.Cuts")
    (uuid "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa3")
  )
)
"""
    cgs = kicad.read_copper_graphics(sample)
    assert len(cgs) == 3
    assert cgs[0]["net"] == 31 and cgs[0]["locked"] is False
    assert cgs[1]["net"] == "+3V0" and cgs[1]["locked"] is False
    assert cgs[2]["net"] == 32 and cgs[2]["locked"] is True

    # Strip unlocked net-attached routing gr_poly (both KiCad 8/9 numeric and KiCad 10+ named nets),
    # preserving locked CPWG artwork and Edge.Cuts!
    pcb_file = tmp_path / "rf_test.kicad_pcb"
    pcb_file.write_text(sample, encoding="utf-8")
    removed = kicad._strip_unlocked_copper_graphics(pcb_file)
    assert removed == 2
    after = pcb_file.read_text(encoding="utf-8")
    assert "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1" not in after
    assert "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa4" not in after
    assert "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa2" in after
    assert "Edge.Cuts" in after

    # Locked copper graphic must produce a hard F.Cu side_obstacle (code 2) in problem.side_obstacle_rects!
    board = derive(Board(
        name="rf_obs",
        outline=[Outline([(0.0, 0.0), (40.0, 0.0), (40.0, 30.0), (0.0, 30.0)])],
        board_area_mm2=1200.0,
        copper_layers=[CopperLayer("F.Cu", "F.Cu", 0), CopperLayer("B.Cu", "B.Cu", 1)],
        footprints=[],
        nets=[],
        netclasses=[NetClass("Default", 0.15, 0.2, 0.5, 0.25)],
        copper_graphics=cgs,
    ))
    rects = problem.side_obstacle_rects(board, set())
    # Only the locked polygon (20..24, 10..12) should become a side_obstacle (code 2)
    assert any(x0 < 20.0 and x1 > 24.0 and sc == 2 for x0, y0, x1, y1, sc in rects)
    assert not any(x0 < 10.5 and x1 > 13.5 and x1 < 18.0 for x0, y0, x1, y1, sc in rects)


def test_tiled_router_edge_pad_escapes_beyond_copper_edge_clearance():
    router = placer_core.TiledGridRouter(0.0, 0.0, 0.05, 200, 100, 1, 1.0)
    router.set_board_inner_bounds(0.30, 0.30, 9.70, 4.70)
    router.add_circle(0.15, 2.0, 0.12, 1, 99)
    res = router.route(
        [(3, 50, 0)],
        [(160, 50, 0)],
        net_id=7,
        nominal_width_mm=0.15,
        min_track_width_mm=0.10,
        clearance_mm=0.125,
        allow_via=False,
        free_exit_mm=0.45,
        bidirectional=True,
    )
    assert res is not None
    assert len(res["path"]) > 100

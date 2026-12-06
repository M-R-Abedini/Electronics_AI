# SPDX-License-Identifier: MIT
"""Regression tests for hollow/perforated KiCad rule_areas (outline_components with holes).

Uses the exact Glasgow perimeter edge-keepout picture-frame geometry:
outer (50..130, 71..120), interior hole (51.7..128.3, 72.7..118.3).
Previously, consumers reading only ``area["polygons"]`` dropped the hole and treated
100% of the board as a keepout, blocking 154/154 S6a power taps and 133/133 IC exits.
"""

from __future__ import annotations

import pytest
from eda_agent.placer.eval import legality, lint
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
from eda_agent.placer.place import escape, mechanical, problem
from eda_agent.placer.route import bga_escape, closer, fanout
from shapely.geometry import Point, box

GLASGOW_OUTER = [(50.0, 71.0), (130.0, 71.0), (130.0, 120.0), (50.0, 120.0)]
GLASGOW_HOLE = [(51.7, 72.7), (128.3, 72.7), (128.3, 118.3), (51.7, 118.3)]


def _glasgow_frame_rule_area(*, footprints: bool = False, zones: bool = False) -> dict:
    return {
        "uuid": "89046f49-glasgow-frame",
        "name": "edge_keepout_frame",
        "layers": ["F.Cu", "B.Cu"],
        "keepout": {
            "tracks": True,
            "vias": True,
            "pads": False,
            "zones": zones,
            "footprints": footprints,
        },
        # Mirrors kicad_pcbnew_helper.py: ``polygons`` carries outer ring only;
        # ``outline_components`` preserves the interior hole.
        "polygons": [GLASGOW_OUTER],
        "outline_components": [{"outer": GLASGOW_OUTER, "holes": [GLASGOW_HOLE]}],
    }


def _glasgow_board(*, footprints_ko: bool = False, zones_ko: bool = False) -> Board:
    pad_gnd = Pad("1", "GND", (0.5, 0.0), (0.4, 0.3), layers=("F.Cu",))
    pad_sig = Pad("2", "SIG1", (-0.5, 0.0), (0.4, 0.3), layers=("F.Cu",))
    cy = Courtyard(source="test", polygons=[[(-1.0, -1.0), (1.0, -1.0), (1.0, 1.0), (-1.0, 1.0)]])
    u_inside = Footprint("U1", "", "", 90.0, 95.0, 0, side="F", pads=[pad_gnd, pad_sig], courtyard=cy)
    u_edge = Footprint("U2", "", "", 50.8, 95.0, 0, side="F", pads=[Pad("1", "GND", (0.0, 0.0), (0.4, 0.3), layers=("F.Cu",))], courtyard=cy)
    layers = [
        CopperLayer("F.Cu", "F.Cu", 0),
        CopperLayer("In1.Cu", "In1.Cu", 1),
        CopperLayer("In2.Cu", "In2.Cu", 2),
        CopperLayer("B.Cu", "B.Cu", 3),
    ]
    gnd_zone = {
        "net": "GND",
        "layers": ["In1.Cu", "F.Cu"],
        "outline": [GLASGOW_OUTER],
        "filled": True,
        "filled_area_mm2": {"In1.Cu": 3600.0, "F.Cu": 3600.0},
    }
    return Board(
        "glasgow-frame-test",
        [u_inside, u_edge],
        outline=[Outline(GLASGOW_OUTER)],
        copper_layers=layers,
        nets=[Net("GND", "Default", 2), Net("SIG1", "Default", 1)],
        netclasses=[NetClass("Default", 0.15, 0.2, 0.5, 0.3)],
        zones=[gnd_zone],
        rule_areas=[_glasgow_frame_rule_area(footprints=footprints_ko, zones=zones_ko)],
        stackup=Stackup(source="test"),
    )


def test_rule_area_polygons_and_rects_preserve_glasgow_hole():
    area = _glasgow_frame_rule_area()
    polys = legality.rule_area_polygons(area)
    assert len(polys) == 1
    poly = polys[0]
    assert not poly.covers(Point(90.0, 95.0))
    assert poly.covers(Point(50.8, 95.0))
    assert poly.covers(Point(90.0, 71.8))

    rects = legality.rule_area_rects(area)
    assert len(rects) == 4
    hole_box = box(51.7, 72.7, 128.3, 118.3)
    for rx0, ry0, rx1, ry1 in rects:
        assert box(rx0, ry0, rx1, ry1).intersection(hole_box).area == pytest.approx(0.0, abs=1e-6)

    padded = legality.rule_area_rects(area, pad_mm=0.2)
    assert len(padded) == 4
    # Center remains completely clear even after padding.
    assert not any(rx0 <= 90.0 <= rx1 and ry0 <= 95.0 <= ry1 for rx0, ry0, rx1, ry1 in padded)
    # 0.1 mm inside the original hole edge is now covered by the 0.2 mm pad.
    assert any(rx0 <= 51.8 <= rx1 and ry0 <= 95.0 <= ry1 for rx0, ry0, rx1, ry1 in padded)


def test_rule_area_rects_handles_non_rectangular_octagonal_hole():
    outer = [(0.0, 0.0), (20.0, 0.0), (20.0, 20.0), (0.0, 20.0)]
    hole = [(6.0, 4.0), (14.0, 4.0), (16.0, 6.0), (16.0, 14.0), (14.0, 16.0), (6.0, 16.0), (4.0, 14.0), (4.0, 6.0)]
    area = {"polygons": [outer], "outline_components": [{"outer": outer, "holes": [hole]}]}
    rects = legality.rule_area_rects(area)
    assert len(rects) >= 4
    assert not any(rx0 <= 10.0 <= rx1 and ry0 <= 10.0 <= ry1 for rx0, ry0, rx1, ry1 in rects)
    assert any(rx0 <= 1.0 <= rx1 and ry0 <= 10.0 <= ry1 for rx0, ry0, rx1, ry1 in rects)


def test_legality_and_side_obstacles_keep_interior_open():
    board = _glasgow_board(footprints_ko=True)
    findings = legality.check(board)
    keepout_refs = {ref for f in findings if f.kind == "keepout" for ref in f.refs}
    assert "U1" not in keepout_refs
    assert "U2" in keepout_refs

    obs = problem.side_obstacle_rects(board, fixed=set())
    f_boxes = [(x0, y0, x1, y1) for x0, y0, x1, y1, sc in obs if sc == 2]
    assert len(f_boxes) == 4
    assert not any(x0 <= 90.0 <= x1 and y0 <= 95.0 <= y1 for x0, y0, x1, y1 in f_boxes)


def test_power_tap_bga_escape_mechanical_and_lint_keep_interior_open():
    board = _glasgow_board(zones_ko=True)
    u1 = board.fp("U1")
    u2 = board.fp("U2")

    # S6a power tap inside the interior hole must succeed (previously returned None!).
    tap = fanout.plan_power_tap(board, u1, u1.pads[0], "In1.Cu", fixed=[])
    assert tap is not None
    # Power tap inside the 1.7 mm perimeter keepout ring must still be blocked.
    assert fanout.plan_power_tap(board, u2, u2.pads[0], "In1.Cu", fixed=[]) is None

    # BGA escape context must leave interior open and block perimeter strip.
    ctx = bga_escape._BgaContext(board, fixed=[])
    assert ctx.via_keepout is not None
    assert not ctx.via_keepout.intersects(Point(90.0, 95.0).buffer(0.25))
    assert ctx.via_keepout.intersects(Point(50.8, 95.0).buffer(0.25))

    # Mechanical area helper must preserve interior hole.
    m_area = mechanical._area(board.rule_areas[0])
    assert not m_area.covers(Point(90.0, 95.0))
    assert m_area.covers(Point(50.8, 95.0))

    # Escape audit must see clear exits inside the interior hole (not 0/N).
    ex = escape.Escape(pin="2", net="SIG1", start=(-0.5, 0.0), end=(-2.5, 0.0), width=0.15, via_space=0.5)
    audited = escape.audit(board, {"U1": [ex]})
    assert audited["clear"] == 1

    # Lint reference-plane reconstruction must keep F.Cu plane inside the hole.
    name_to_canon, canon_to_idx, _ = lint._layer_maps(board)
    planes = lint._build_reference_planes(board, name_to_canon, canon_to_idx, tracks=[], vias=[])
    assert planes["F.Cu"]["GND"].covers(Point(90.0, 95.0))
    assert not planes["F.Cu"]["GND"].covers(Point(50.8, 95.0))

    # TiledGridRouter obstacle field must leave interior routable and block perimeter.
    res_mm = 0.05
    router, ox, oy, _nx, _ny, _net_to_id = closer._build_tiled_router(
        board, ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"], {"F.Cu": 0, "In1.Cu": 1, "In2.Cu": 2, "B.Cu": 3},
        res_mm=res_mm, edge_clr=0.30,
    )
    def _cell(wx: float, wy: float) -> tuple[int, int, int]:
        return (round((wx - ox) / res_mm), round((wy - oy) / res_mm), 0)

    inside_res = router.route(
        [_cell(88.0, 95.0)], [_cell(92.0, 95.0)],
        net_id=99, nominal_width_mm=0.15, min_track_width_mm=0.15, clearance_mm=0.15,
        via_diameter_mm=0.5, via_drill_mm=0.3, hole_clearance_mm=0.2,
        allow_via=False, allowed_layer_mask=1, max_expansions=50_000,
    )
    assert inside_res is not None
    edge_res = router.route(
        [_cell(50.8, 92.0)], [_cell(50.8, 98.0)],
        net_id=99, nominal_width_mm=0.15, min_track_width_mm=0.15, clearance_mm=0.15,
        via_diameter_mm=0.5, via_drill_mm=0.3, hole_clearance_mm=0.2,
        allow_via=False, allowed_layer_mask=1, max_expansions=50_000,
    )
    assert edge_res is None

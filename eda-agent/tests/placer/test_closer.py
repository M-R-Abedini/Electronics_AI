# SPDX-License-Identifier: MIT
"""Unit tests for 2-layer power/GND pour stitching and return-path gating in route/closer.py."""

from __future__ import annotations

from pathlib import Path

from eda_agent.placer.ir import (
    Board,
    CopperLayer,
    Footprint,
    Net,
    NetClass,
    Outline,
    Pad,
    Stackup,
)
from eda_agent.placer.macro import MTrack, MVia
from eda_agent.placer.route import closer
from shapely.geometry import Point, Polygon


def _make_board(
    *,
    layers: tuple[str, ...] = ("F.Cu", "B.Cu"),
    zones: list[dict] | None = None,
    footprints: list[Footprint] | None = None,
    tracks: list[dict] | None = None,
    vias: list[dict] | None = None,
) -> Board:
    copper_layers = [CopperLayer(name=ly, index=i, canonical=ly) for i, ly in enumerate(layers)]
    net_names = {"GND", "GNDA", "+3V3", "SIG1"}
    for fp in footprints or ():
        for p in fp.pads:
            if p.net:
                net_names.add(p.net)
    return Board(
        name="synthetic_2l",
        footprints=list(footprints or ()),
        outline=[Outline(outer=[(0.0, 0.0), (40.0, 0.0), (40.0, 40.0), (0.0, 40.0)])],
        outline_valid=True,
        board_area_mm2=1600.0,
        copper_layers=copper_layers,
        stackup=Stackup("missing"),
        netclasses=[NetClass(name="Default", clearance=0.15, track_width=0.20, via_diameter=0.50, via_drill=0.25)],
        nets=[Net(name=n, netclass="Default", pads=2) for n in sorted(net_names)],
        zones=list(zones or ()),
        routing={"tracks": list(tracks or ()), "vias": list(vias or ())},
    )


def _smd_fp(ref: str, x: float, y: float, net: str, side: str = "F") -> Footprint:
    layer = "F.Cu" if side == "F" else "B.Cu"
    return Footprint(
        ref=ref,
        uuid=f"uuid-{ref}",
        value="100n",
        lib_id="C_0402",
        x=x,
        y=y,
        rotation=0.0,
        side=side,
        pads=[Pad(number="1", net=net, local=(0.0, 0.0), size=(0.6, 0.6), layers=(layer,), kind="smd")],
    )


def test_extract_two_layer_pour_polygons_filters_islands_signals_and_4layer() -> None:
    gnd_zone = {
        "uuid": "z-gnd",
        "net": "GND",
        "layers": ["B.Cu"],
        "fill_geometry": {
            "B.Cu": [
                # Connected main pour
                {"outer": [(2.0, 2.0), (38.0, 2.0), (38.0, 38.0), (2.0, 38.0)], "holes": [], "island": False},
                # Floating dead island -> must be ignored
                {"outer": [(10.0, 10.0), (14.0, 10.0), (14.0, 14.0), (10.0, 14.0)], "holes": [], "island": True},
            ]
        },
    }
    gnda_zone = {
        "uuid": "z-gnda",
        "net": "GNDA",
        "layers": ["B.Cu"],
        "fill_geometry": {
            "B.Cu": [
                {"outer": [(20.0, 2.0), (35.0, 2.0), (35.0, 15.0), (20.0, 15.0)], "holes": [], "island": False},
            ]
        },
    }
    sig_zone = {
        "uuid": "z-sig",
        "net": "SIG1",
        "layers": ["B.Cu"],
        "fill_geometry": {
            "B.Cu": [
                {"outer": [(2.0, 2.0), (10.0, 2.0), (10.0, 10.0), (2.0, 10.0)], "holes": [], "island": False},
            ]
        },
    }

    b2 = _make_board(layers=("F.Cu", "B.Cu"), zones=[gnd_zone, gnda_zone, sig_zone])
    ordered2 = ["F.Cu", "B.Cu"]
    l2i = {"F.Cu": 0, "B.Cu": 1}
    by_canon = {"F.Cu": "F.Cu", "B.Cu": "B.Cu"}
    extracted = closer._extract_two_layer_pour_polygons(b2, ordered2, l2i, by_canon)
    assert ("GND", 1) in extracted and len(extracted[("GND", 1)]) == 1
    assert ("GNDA", 1) in extracted and len(extracted[("GNDA", 1)]) == 1
    assert ("SIG1", 1) not in extracted

    # Must remain inactive on 4-layer boards (inner planes already handle stitching)
    b4 = _make_board(layers=("F.Cu", "In1.Cu", "In2.Cu", "B.Cu"), zones=[gnd_zone])
    ordered4 = ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
    l4i = {ly: i for i, ly in enumerate(ordered4)}
    assert closer._extract_two_layer_pour_polygons(b4, ordered4, l4i, {ly: ly for ly in ordered4}) == {}


def test_seed_two_layer_pour_goals_safe_interior_and_domain_isolation() -> None:
    # B.Cu GND pour with an interior cutout hole centered around (10.0, 10.0)
    hole = [(9.2, 9.2), (10.8, 9.2), (10.8, 10.8), (9.2, 10.8)]
    gnd_poly = Polygon([(2.0, 2.0), (30.0, 2.0), (30.0, 30.0), (2.0, 30.0)], [hole])
    gnda_poly = Polygon([(2.0, 2.0), (30.0, 2.0), (30.0, 30.0), (2.0, 30.0)])
    outer_pours = {("GND", 1): [gnd_poly]}

    def to_cell(x: float, y: float) -> tuple[int, int]:
        return (round(x / 0.05), round(y / 0.05))

    # Case 1: F.Cu pad at (10.0, 10.0) over cutout hole; B.Cu island connected to gnd_poly at (20.0, 20.0)
    start_map: dict[tuple[int, int, int], tuple[float, float]] = {(200, 200, 0): (10.0, 10.0)}
    goal_map: dict[tuple[int, int, int], tuple[float, float]] = {(400, 400, 1): (20.0, 20.0)}
    vd, clr = 0.50, 0.162
    safe_margin = 0.5 * vd + clr
    targeted = closer._seed_two_layer_pour_goals(
        "GND", (10.0, 10.0), (20.0, 20.0),
        [(10.0, 10.0, 0)], [(20.0, 20.0, 1)],
        outer_pours, 0b11, vd, clr, to_cell, start_map, goal_map,
    )
    assert 1 in targeted and len(targeted[1]) == 1
    seeded = [xy for (_ix, _iy, li), xy in goal_map.items() if li == 1 and xy != (20.0, 20.0)]
    assert seeded, "Expected safe interior via-landing goals outside the cutout hole"
    for gx, gy in seeded:
        pt = Point(gx, gy)
        assert gnd_poly.covers(pt)
        assert gnd_poly.boundary.distance(pt) >= safe_margin - 1e-9

    # Case 2: Distinct domain GNDA MUST NOT see GND pour polygons
    start_gnda: dict[tuple[int, int, int], tuple[float, float]] = {(200, 200, 0): (10.0, 10.0)}
    goal_gnda: dict[tuple[int, int, int], tuple[float, float]] = {(400, 400, 1): (20.0, 20.0)}
    targeted_gnda = closer._seed_two_layer_pour_goals(
        "GNDA", (10.0, 10.0), (20.0, 20.0),
        [(10.0, 10.0, 0)], [(20.0, 20.0, 1)],
        {("GND", 1): [gnd_poly]}, 0b11, vd, clr, to_cell, start_gnda, goal_gnda,
    )
    assert targeted_gnda == {}
    assert len(goal_gnda) == 1

    # Case 3: Two separate GND pour polygons P0 and P1 -> never self-seed own polygon
    p0 = Polygon([(2.0, 2.0), (14.0, 2.0), (14.0, 20.0), (2.0, 20.0)])
    p1 = Polygon([(16.0, 2.0), (30.0, 2.0), (30.0, 20.0), (16.0, 20.0)])
    s_split: dict[tuple[int, int, int], tuple[float, float]] = {}
    g_split: dict[tuple[int, int, int], tuple[float, float]] = {}
    closer._seed_two_layer_pour_goals(
        "GND", (13.0, 10.0), (17.0, 10.0),
        [(13.0, 10.0, 1)], [(17.0, 10.0, 1)],
        {("GND", 1): [p0, p1]}, 0b11, vd, clr, to_cell, s_split, g_split,
    )
    assert all(p1.covers(Point(xy)) for xy in g_split.values())
    assert all(p0.covers(Point(xy)) for xy in s_split.values())
    assert g_split and s_split
    del gnda_poly


def test_strip_redundant_pour_tracks_keeps_fcu_and_strips_bcu_inside_pour() -> None:
    b_pour = Polygon([(2.0, 2.0), (30.0, 2.0), (30.0, 30.0), (2.0, 30.0)])
    t_fcu = MTrack(layer="F.Cu", width=0.2, net="GND", points=[(10.0, 10.0), (11.0, 10.0)])
    t_bcu_in = MTrack(layer="B.Cu", width=0.2, net="GND", points=[(11.0, 10.0), (12.0, 10.0)])
    t_bcu_out = MTrack(layer="B.Cu", width=0.2, net="GND", points=[(11.0, 10.0), (35.0, 10.0)])
    v_in = MVia(x=11.0, y=10.0, diameter=0.5, drill=0.25, net="GND", layers=("F.Cu", "B.Cu"), via_type="through")

    kept = closer._strip_redundant_pour_tracks(
        [t_fcu, t_bcu_in, t_bcu_out],
        [v_in],
        ["F.Cu", "B.Cu"],
        {1: [b_pour]},
        0.5,
    )
    assert kept == [t_fcu, t_bcu_out]


def test_close_stragglers_2l_gates_return_gap_and_dangling_vias(monkeypatch, tmp_path: Path) -> None:
    b_pour_outer = [(2.0, 2.0), (38.0, 2.0), (38.0, 38.0), (2.0, 38.0)]
    zones = [{
        "uuid": "z-gnd",
        "net": "GND",
        "layers": ["B.Cu"],
        "outline": [b_pour_outer],
        "fill_geometry": {"B.Cu": [{"outer": b_pour_outer, "holes": [], "island": False}]},
    }]
    board = _make_board(
        layers=("F.Cu", "B.Cu"),
        zones=zones,
        footprints=[
            _smd_fp("C1", 10.0, 10.0, "GND", side="F"),
            _smd_fp("C2", 20.0, 10.0, "GND", side="B"),
        ],
    )
    board_path = tmp_path / "test_2l.kicad_pcb"
    board_path.write_text("(kicad_pcb)", encoding="utf-8")

    cur_drc = {
        "unconnected_items": [{
            "items": [
                {"description": "Pad 1 [GND] of C1 on F.Cu", "pos": {"x": 10.0, "y": 10.0}},
                {"description": "Pad 1 [GND] of C2 on B.Cu", "pos": {"x": 20.0, "y": 10.0}},
            ]
        }],
        "violations": [],
    }

    class _FakeAttr:
        def __init__(self, rc: int = 0, nr: int = 0) -> None:
            self._rc = rc
            self._nr = nr
            self.router: list[dict] = []
            self.new_other: list[dict] = []

        def counts(self) -> dict[str, int]:
            return {"router_caused": self._rc, "new_non_routing": self._nr}

    monkeypatch.setattr(closer, "read_board", lambda _p, include_fill=False: board)
    monkeypatch.setattr("eda_agent.placer.macro_proof.apply_instance", lambda _s, _i, out, **_kw: out.write_text("ok"))
    monkeypatch.setattr(closer.quality, "zone_changes", lambda *_a, **_kw: [])
    monkeypatch.setattr("eda_agent.placer.route.check.net_layer_rule_violations", lambda *_a, **_kw: [])
    monkeypatch.setattr("eda_agent.placer.route.check.same_pose", lambda *_a, **_kw: True)
    monkeypatch.setattr(closer.drc, "attribute", lambda *_a, **_kw: _FakeAttr(0, 0))

    # 1. Reject when 2-layer return gap count increases
    monkeypatch.setattr(closer.drc, "run", lambda *_a, **_kw: {"unconnected_items": [], "violations": []})
    gap_seq = iter([0, 1])
    monkeypatch.setattr(closer, "_two_layer_return_gap_count", lambda *_a, **_kw: next(gap_seq))
    res_gap = closer.close_stragglers(
        board_path,
        source_ir=board,
        cur_drc=cur_drc,
        cur_attr=_FakeAttr(0, 0),
        reference_drc={},
        ref_exclusions=set(),
        work_dir=tmp_path / "w_gap",
    )
    assert res_gap["attempted"] is True
    assert res_gap["accepted"] is False
    assert res_gap["two_layer_return_gaps_before"] == 0
    assert res_gap["two_layer_return_gaps_after"] == 1

    # 2. Reject when via_dangling increases
    monkeypatch.setattr(
        closer.drc, "run",
        lambda *_a, **_kw: {"unconnected_items": [], "violations": [{"type": "via_dangling"}]},
    )
    monkeypatch.setattr(closer, "_two_layer_return_gap_count", lambda *_a, **_kw: 0)
    res_dang = closer.close_stragglers(
        board_path,
        source_ir=board,
        cur_drc=cur_drc,
        cur_attr=_FakeAttr(0, 0),
        reference_drc={},
        ref_exclusions=set(),
        work_dir=tmp_path / "w_dang",
    )
    assert res_dang["accepted"] is False

    # 3. Accept when DRC clean, no dangling regression, no return-gap regression, and unrouted dropped
    monkeypatch.setattr(closer.drc, "run", lambda *_a, **_kw: {"unconnected_items": [], "violations": []})
    monkeypatch.setattr(closer, "_two_layer_return_gap_count", lambda *_a, **_kw: 0)
    res_ok = closer.close_stragglers(
        board_path,
        source_ir=board,
        cur_drc=cur_drc,
        cur_attr=_FakeAttr(0, 0),
        reference_drc={},
        ref_exclusions=set(),
        work_dir=tmp_path / "w_ok",
    )
    assert res_ok["accepted"] is True
    assert res_ok["unrouted_after"] == 0
    assert res_ok["vias_added"] >= 1
    assert res_ok["tracks_added"] <= 2
    assert res_ok["two_layer_return_gaps_before"] == 0
    assert res_ok["two_layer_return_gaps_after"] == 0

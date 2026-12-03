# SPDX-License-Identifier: MIT
"""Unit tests for Option B: QFN thermal-via DSN attach, fine-pitch perimeter stubs, and Rust closer."""

from __future__ import annotations

import math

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
from eda_agent.placer.route import closer, dsn
from eda_agent.placer.route.bga_escape import (
    detect_fine_pitch_perimeter,
    plan_fine_pitch_perimeter_escapes,
)


def _rect(x0: float, y0: float, x1: float, y1: float) -> list[tuple[float, float]]:
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


def _qfn56_board(*, rot: float = 0.0) -> Board:
    """Synthetic 4-layer 0.40 mm pitch QFN-56 board matching RP2040 pad geometry."""
    pads: list[Pad] = []
    # 14 pads per side on 0.40 mm pitch around 7x7 mm QFN body
    offsets = [(i - 6.5) * 0.40 for i in range(14)]
    sides = [
        ((-3.4, o), (0.875, 0.20)) for o in offsets
    ] + [
        ((o, 3.4), (0.20, 0.875)) for o in offsets
    ] + [
        ((3.4, -o), (0.875, 0.20)) for o in offsets
    ] + [
        ((-o, -3.4), (0.20, 0.875)) for o in offsets
    ]
    nets_map: dict[str, int] = {"GND": 1, "3V3": 0}
    for idx, (pos, size) in enumerate(sides, start=1):
        if idx in (10, 24, 48):
            net = "3V3"
            nets_map["3V3"] += 1
        else:
            net = f"SIG_{idx}"
            nets_map[net] = 1
        pads.append(
            Pad(
                number=str(idx),
                net=net,
                local=pos,
                size=size,
                kind="smd",
                shape="RoundRect",
                layers=("F.Cu", "F.Mask", "F.Paste"),
            )
        )
    # Exposed thermal pad 57 (3.2 x 3.2 mm GND)
    pads.append(
        Pad(
            number="57",
            net="GND",
            local=(0.0, 0.0),
            size=(3.2, 3.2),
            kind="smd",
            shape="Rect",
            layers=("F.Cu", "F.Mask", "F.Paste"),
        )
    )
    u1 = Footprint(
        ref="U1",
        value="RP2040",
        lib_id="Package_DFN_QFN:QFN-56-1EP_7x7mm_P0.4mm_EP3.2x3.2mm",
        x=25.0,
        y=25.0,
        rotation=rot,
        side="F",
        locked=True,
        pads=pads,
        courtyard=Courtyard("file", [_rect(-4.1, -4.1, 4.1, 4.1)]),
    )
    board = Board(
        name="qfn56_test",
        footprints=[u1],
        outline=[Outline(_rect(0.0, 0.0, 50.0, 50.0))],
        board_area_mm2=2500.0,
        copper_layers=[
            CopperLayer("F.Cu", "F.Cu", 0),
            CopperLayer("In1.Cu", "In1.Cu", 1),
            CopperLayer("In2.Cu", "In2.Cu", 2),
            CopperLayer("B.Cu", "B.Cu", 3),
        ],
        netclasses=[NetClass("Default", 0.20, 0.20, 0.60, 0.30)],
        nets=[Net(name, "Default", cnt) for name, cnt in nets_map.items()],
        zones=[
            {"uuid": "z-gnd", "net": "GND", "layers": ["In1.Cu"], "outline": [_rect(1.0, 1.0, 49.0, 49.0)], "filled": True},
            {"uuid": "z-3v3", "net": "3V3", "layers": ["In2.Cu"], "outline": [_rect(1.0, 1.0, 49.0, 49.0)], "filled": True},
        ],
        zone_fill_by_layer_mm2={"In1.Cu": {"GND": 2000.0}, "In2.Cu": {"3V3": 2000.0}},
        rules={
            "min_track_width": 0.0,
            "min_clearance": 0.0,
            "min_via_diameter": 0.50,
            "min_through_drill": 0.30,
            "min_via_annular_width": 0.10,
            "hole_clearance": 0.25,
            "hole_to_hole": 0.25,
            "copper_edge_clearance": 0.50,
        },
    )
    return derive(board)


def test_part1_dsn_thermal_pad_vias_clone_attach_on_while_regular_vias_stay_off() -> None:
    """Part 1: Same-net QFN thermal pad vias get ThermalVia (attach on); normal through vias keep (attach off)."""
    board = _qfn56_board()
    sample_dsn = """(pcb "qfn56_test"
  (parser (string_quote "))
  (resolution um 10)
  (unit um)
  (structure
    (layer F.Cu (type signal))
    (layer In1.Cu (type power))
    (layer In2.Cu (type power))
    (layer B.Cu (type signal))
    (via "Via[0-3]_600:300_um")
    (rule (width 200) (clearance 200))
  )
  (library
    (padstack "Via[0-3]_600:300_um"
      (shape (circle F.Cu 600))
      (shape (circle In1.Cu 600))
      (shape (circle In2.Cu 600))
      (shape (circle B.Cu 600))
      (attach off)
    )
  )
  (wiring
    (via "Via[0-3]_600:300_um" 25000 -25000 (net GND)(type fix))
    (via "Via[0-3]_600:300_um" 40000 -40000 (net SIG_1)(type fix))
  )
)
"""
    updated, count = dsn.enable_vippo_attach(sample_dsn, layer_count=4, board=board)
    assert count == 1
    assert "(control (via_at_smd on))" in updated
    assert '(padstack "ThermalVia[0-3]_600:300_um"' in updated
    # Original Via[0-3] must remain (attach off), while ThermalVia[0-3] gets (attach on)
    orig_start = updated.find('(padstack "Via[0-3]_600:300_um"')
    orig_end = updated.find(")", updated.find("(attach", orig_start))
    assert "(attach off)" in updated[orig_start:orig_end + 1]
    th_start = updated.find('(padstack "ThermalVia[0-3]_600:300_um"')
    th_end = updated.find(")", updated.find("(attach", th_start))
    assert "(attach on)" in updated[th_start:th_end + 1]
    # Wiring: GND thermal via rewritten, outside SIG_1 via untouched
    assert '(via "ThermalVia[0-3]_600:300_um" 25000 -25000 (net GND)(type fix))' in updated
    assert '(via "Via[0-3]_600:300_um" 40000 -40000 (net SIG_1)(type fix))' in updated


def test_part2_fine_pitch_perimeter_qfn_detection_and_radial_fanout_stubs() -> None:
    """Part 2: 0.40 mm QFN-56 fans out necked stubs cleanly at 0 and 90 deg; coarse SOIC is skipped."""
    for rot in (0.0, 90.0):
        board = _qfn56_board(rot=rot)
        det = detect_fine_pitch_perimeter(board.fp("U1"))
        assert det is not None
        assert abs(det["min_pitch_mm"] - 0.40) < 0.01
        assert len(det["edges"]) == 4

        res = plan_fine_pitch_perimeter_escapes(board, None, fixed=[])
        routed_rows = [r for r in res["rows"] if r.get("routed")]
        assert len(routed_rows) >= 50, f"expected >=50/56 escaped on rot={rot}, got {len(routed_rows)}"
        stub_widths = {r["width_mm"] for r in routed_rows}
        assert all(w <= 0.165 for w in stub_widths), f"expected necked stub width <= 0.165 mm, got {stub_widths}"
        plane_taps = [r for r in routed_rows if r.get("kind") == "qfn_perimeter_plane_tap"]
        assert len(plane_taps) >= 2, f"expected 3V3 perimeter pads to tap In2.Cu plane, got {plane_taps}"

    # Coarse 1.27 mm SOIC-16 must NOT be treated as fine-pitch perimeter
    soic_pads = [
        Pad(str(k + 1), f"N{k}", (-2.5 if k < 8 else 2.5, (k % 8 - 3.5) * 1.27), (1.2, 0.6), layers=("F.Cu",))
        for k in range(16)
    ]
    soic = Footprint("U2", "SOIC16", "Package_SO:SOIC-16", 10.0, 10.0, 0.0, "F", pads=soic_pads,
                     courtyard=Courtyard("file", [_rect(-4, -6, 4, 6)]))
    assert detect_fine_pitch_perimeter(soic) is None


def test_part3_rust_closer_tiled_router_bridges_blocked_straggler_via_back_layer() -> None:
    """Part 3: Rust TiledGridRouter obstacle builder routes around F.Cu wall using B.Cu via jump."""
    j1 = Footprint(
        "J1", "P1", "Conn:1x1", 8.0, 15.0, 0.0, "F", locked=True,
        pads=[Pad("1", "SIG_S", (0.0, 0.0), (1.0, 1.0), layers=("F.Cu",))],
        courtyard=Courtyard("file", [_rect(-1.0, -1.0, 1.0, 1.0)]),
    )
    j2 = Footprint(
        "J2", "P2", "Conn:1x1", 22.0, 15.0, 0.0, "F", locked=True,
        pads=[Pad("1", "SIG_S", (0.0, 0.0), (1.0, 1.0), layers=("F.Cu",))],
        courtyard=Courtyard("file", [_rect(-1.0, -1.0, 1.0, 1.0)]),
    )
    board = derive(Board(
        name="closer_test",
        footprints=[j1, j2],
        outline=[Outline(_rect(0.0, 0.0, 30.0, 30.0))],
        board_area_mm2=900.0,
        copper_layers=[CopperLayer("F.Cu", "F.Cu", 0), CopperLayer("B.Cu", "B.Cu", 1)],
        netclasses=[NetClass("Default", 0.20, 0.20, 0.60, 0.30)],
        nets=[Net("SIG_S", "Default", 2), Net("WALL", "Default", 0)],
        routing={
            # Vertical copper wall across entire F.Cu height at x=15.0 mm blocking direct F.Cu route
            "tracks": [{"layer": "F.Cu", "width": 0.40, "net": "WALL", "points": [(15.0, 1.0), (15.0, 29.0)]}],
            "vias": [],
        },
        rules={"min_clearance": 0.20, "min_track_width": 0.15, "min_via_diameter": 0.60, "min_through_drill": 0.30,
               "copper_edge_clearance": 0.50, "hole_clearance": 0.25},
    ))
    ordered = ["F.Cu", "B.Cu"]
    l2i = {"F.Cu": 0, "B.Cu": 1}
    router, ox, oy, nx, ny, net_to_id = closer._build_tiled_router(board, ordered, l2i, res_mm=0.05, edge_clr=0.50)

    def _cell(x: float, y: float) -> tuple[int, int]:
        return (max(0, min(nx - 1, round((x - ox) / 0.05))), max(0, min(ny - 1, round((y - oy) / 0.05))))

    sx, sy = _cell(8.0, 15.0)
    gx, gy = _cell(22.0, 15.0)
    res = router.route(
        [(sx, sy, 0)], [(gx, gy, 0)],
        net_id=net_to_id["SIG_S"],
        nominal_width_mm=0.20, min_track_width_mm=0.15, clearance_mm=0.21,
        via_diameter_mm=0.60, via_drill_mm=0.30, hole_clearance_mm=0.26,
        allow_via=True, allowed_layer_mask=0b11,
        free_exit_mm=0.35, neckdown_dist_mm=1.2, allow_pinch_neckdown=True,
    )
    assert res is not None, "Rust TiledGridRouter should jump over F.Cu wall via B.Cu"
    converted = closer._path_to_copper(
        res["path"], "SIG_S", ordered, ox, oy, 0.05, (8.0, 15.0), (22.0, 15.0),
        0.60, 0.30, 0.15, None, 0.50,
    )
    assert converted is not None
    tracks, vias = converted
    assert len(vias) == 2, f"expected 2 vias (F->B and B->F), got {len(vias)}"
    assert any(t.layer == "B.Cu" for t in tracks)
    assert math.hypot(tracks[0].points[0][0] - 8.0, tracks[0].points[0][1] - 15.0) < 1e-3
    assert math.hypot(tracks[-1].points[-1][0] - 22.0, tracks[-1].points[-1][1] - 15.0) < 1e-3


def test_part3_closer_handles_oval_slotted_drills() -> None:
    """Regression: oval/slotted connector pad.drill tuples (dx, dy) must not crash _build_tiled_router."""
    assert closer._pad_drill_max(None) == 0.0
    assert closer._pad_drill_max(0.8) == 0.8
    assert closer._pad_drill_max((0.65, 1.45)) == 1.45

    conn = Footprint(
        "J1", "USB_C", "Connector_USB:USB_C", 15.0, 15.0, 0.0, "F", locked=True,
        pads=[
            Pad("S1", "GND", (-4.0, 0.0), (1.2, 2.0), kind="thru_hole", drill=(0.65, 1.45), layers=("F.Cu", "B.Cu")),
            Pad("1", "SIG_A", (4.0, 0.0), (0.8, 0.8), kind="smd", layers=("F.Cu",)),
        ],
        courtyard=Courtyard("file", [_rect(-5.0, -3.0, 5.0, 3.0)]),
    )
    board = derive(Board(
        name="slot_drill_test",
        footprints=[conn],
        outline=[Outline(_rect(0.0, 0.0, 30.0, 30.0))],
        board_area_mm2=900.0,
        copper_layers=[CopperLayer("F.Cu", "F.Cu", 0), CopperLayer("B.Cu", "B.Cu", 1)],
        netclasses=[NetClass("Default", 0.20, 0.20, 0.60, 0.30)],
        nets=[Net("GND", "Default", 1), Net("SIG_A", "Default", 1)],
        rules={"min_clearance": 0.20, "min_track_width": 0.15, "copper_edge_clearance": 0.50},
    ))
    router, _ox, _oy, nx, ny, net_to_id = closer._build_tiled_router(
        board, ["F.Cu", "B.Cu"], {"F.Cu": 0, "B.Cu": 1}, res_mm=0.10, edge_clr=0.50,
    )
    assert router is not None and nx > 0 and ny > 0 and "GND" in net_to_id


def test_fine_pitch_escape_reservations_cover_all_crowded_banks() -> None:
    """Fine-pitch 4-sided QFN (0.40 mm pitch) must reserve ALL crowded banks, not only 1 edge."""
    from eda_agent.placer.place import escape

    left = [escape.Escape(f"L{k}", f"NL{k}", (-3.5, k * 0.4), (-4.7, k * 0.4), 0.6, 1.0) for k in range(4)]
    right = [escape.Escape(f"R{k}", f"NR{k}", (3.5, k * 0.4), (4.7, k * 0.4), 0.6, 1.0) for k in range(4)]
    top = [escape.Escape(f"T{k}", f"NT{k}", (k * 0.4, -3.5), (k * 0.4, -4.7), 0.6, 1.0) for k in range(4)]
    bottom = [escape.Escape(f"B{k}", f"NB{k}", (k * 0.4, 3.5), (k * 0.4, 4.7), 0.6, 1.0) for k in range(4)]
    sel = escape.select_reservations({"U1": left + right + top + bottom})
    assert len(sel["U1"]) == 16


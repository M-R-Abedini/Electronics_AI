# SPDX-License-Identifier: MIT
"""Unit tests for v2.2.0 Pillars 1-4: serviceable_fab silkscreen, honest assembly renderer,
Rules 23-27 physics/DFM lint + routing guards, utilization-aware breathing margins,
and the closed-loop P9 Visual QA gate.
"""

from __future__ import annotations

from eda_agent.placer import mcp as placer_mcp
from eda_agent.placer import render, silkscreen
from eda_agent.placer.eval import lint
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
from eda_agent.placer.place import problem, review_sheet
from eda_agent.placer.route import check as route_check
from eda_agent.placer.route import dsn as route_dsn
from eda_agent.placer.route import hv_mains


def _rect(x0: float, y0: float, x1: float, y1: float) -> list[tuple[float, float]]:
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


def _cy(w: float, h: float) -> Courtyard:
    hw, hh = 0.5 * w, 0.5 * h
    return Courtyard("file", [_rect(-hw, -hh, hw, hh)])


def _silk_text(
    ref: str,
    kind: str,
    layer: str,
    x: float,
    y: float,
    h: float = 1.0,
    s: float = 0.15,
    *,
    visible: bool = True,
) -> dict:
    w = max(0.25, h * 0.7 * max(1, len(ref)))
    return {
        "ref": ref,
        "kind": kind,
        "text": ref,
        "layer": layer,
        "pos_mm": [x, y],
        "height_mm": h,
        "width_mm": h,
        "stroke_mm": s,
        "visible": visible,
        "mirrored": layer.startswith("B."),
        "bbox_mm": [x - 0.5 * w, y - 0.5 * h, x + 0.5 * w, y + 0.5 * h],
    }


def _make_board(
    *,
    footprints: list[Footprint],
    width: float = 100.0,
    height: float = 95.0,
    nets: list[Net] | None = None,
    netclasses: list[NetClass] | None = None,
    zones: list[dict] | None = None,
    tracks: list[dict] | None = None,
    vias: list[dict] | None = None,
    silkscreen_texts: list[dict] | None = None,
) -> Board:
    return Board(
        name="synthetic_v220",
        footprints=footprints,
        outline=[Outline(outer=_rect(0.0, 0.0, width, height))],
        board_area_mm2=width * height,
        copper_layers=[
            CopperLayer("F.Cu", "F.Cu", 0, "signal"),
            CopperLayer("In1.Cu", "In1.Cu", 1, "power"),
            CopperLayer("In2.Cu", "In2.Cu", 2, "signal"),
            CopperLayer("B.Cu", "B.Cu", 3, "signal"),
        ],
        rules={"min_clearance": 0.15, "min_track_width": 0.15},
        netclasses=netclasses or [NetClass("Default", 0.15, 0.2, 0.5, 0.25)],
        nets=nets or [],
        zones=zones or [],
        routing={"tracks": tracks or [], "vias": vias or []},
        stackup=Stackup(source="file", board_thickness_mm=1.6),
        silkscreen_texts=silkscreen_texts or [],
    )


def _rules(report: dict) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for f in report.get("findings", []):
        out.setdefault(f["rule"], []).append(f)
    return out


# ---------------------------------------------------------------------------
# Pillar 1: Honest assembly_fab renderer + serviceable_fab silkscreen policy
# ---------------------------------------------------------------------------
def test_serviceable_fab_policy_config_audit_and_schema():
    fps = [
        Footprint("J1", "TB2", "TerminalBlock:TB_2P", 10.0, 40.0, 0.0, courtyard=_cy(8.0, 10.0),
                  pads=[Pad("1", "AC_L", (0, -2.5), (2.0, 2.0), kind="thru_hole", drill=(1.0, 1.0))]),
        Footprint("F1", "Fuse", "Fuse:TR5", 10.0, 20.0, 0.0, courtyard=_cy(8.0, 8.0),
                  pads=[Pad("1", "AC_L", (0, -2.5), (1.8, 1.8), kind="thru_hole", drill=(0.9, 0.9))]),
        Footprint("SW1", "SW", "Button_Switch_SMD:SW_SPST", 20.0, 80.0, 0.0, courtyard=_cy(5.0, 5.0),
                  pads=[Pad("1", "BTN", (-1.5, 0), (1.0, 1.0), kind="smd")]),
        Footprint("J5", "SWD", "Connector_PinHeader_2.54mm:PinHeader_1x05", 50.0, 88.0, 0.0, courtyard=_cy(13.0, 2.5),
                  pads=[Pad("1", "GND", (-5.0, 0), (1.7, 1.7), kind="thru_hole", drill=(1.0, 1.0))]),
        Footprint("R1", "10k", "Resistor_SMD:R_0603", 50.0, 50.0, 0.0, courtyard=_cy(2.4, 1.4),
                  pads=[Pad("1", "SIG", (-0.8, 0), (0.8, 0.9), kind="smd")]),
        Footprint("U1", "MCU", "Package_SO:SOIC-16", 60.0, 50.0, 0.0, courtyard=_cy(7.0, 10.0),
                  pads=[Pad("1", "GND", (-2.7, -3.5), (1.5, 0.6), kind="smd")]),
    ]
    # Simulate assembly_only output where ALL refs are hidden from SilkS and placed on F.Fab
    texts = [
        _silk_text(fp.ref, "field", "F.Silkscreen", fp.x, fp.y, 1.0, 0.15, visible=False)
        for fp in fps
    ] + [
        _silk_text(fp.ref, "field", "F.Fab", fp.x, fp.y, 0.5, 0.07, visible=True)
        for fp in fps
    ]
    board = _make_board(footprints=fps, silkscreen_texts=texts)

    assert silkscreen.is_user_facing_silkscreen_part(fps[0]) is True   # J1
    assert silkscreen.is_user_facing_silkscreen_part(fps[1]) is True   # F1
    assert silkscreen.is_user_facing_silkscreen_part(fps[2]) is True   # SW1
    assert silkscreen.is_user_facing_silkscreen_part(fps[3]) is True   # J5
    assert silkscreen.is_user_facing_silkscreen_part(fps[4]) is False  # R1
    assert silkscreen.is_user_facing_silkscreen_part(fps[5]) is False  # U1

    cfg = silkscreen.build_config(board, policy="serviceable_fab")
    assert cfg["policy"] == "serviceable_fab"
    assert sorted(cfg["user_facing_refs"]) == ["F1", "J1", "J5", "SW1"]

    # Backwards-compatibility lock: default remains assembly_only
    assert silkscreen.build_config(board)["policy"] == "assembly_only"
    tools = {t["name"]: t for t in placer_mcp.PlacerService.list_tools()}
    for tname in ("place_board", "place_cluster"):
        sp = tools[tname]["inputSchema"]["properties"]["silkscreen_policy"]
        assert sp["default"] == "assembly_only"
        assert "serviceable_fab" in sp["enum"]

    audit_hidden = silkscreen.audit_board(board)
    assert sorted(audit_hidden["legend_coverage"]["missing_user_facing_silk_refs"]) == ["F1", "J1", "J5", "SW1"]

    # Making user-facing refs visible on F.Silkscreen clears missing_user_facing_silk_refs
    for t in board.silkscreen_texts:
        if t["layer"] == "F.Silkscreen" and t["ref"] in {"J1", "F1", "SW1", "J5"}:
            t["visible"] = True
            px, py = t["pos_mm"]
            t["pos_mm"] = [px, py - 6.0]
            t["bbox_mm"] = [px - 1.0, py - 6.5, px + 1.0, py - 5.5]
    audit_vis = silkscreen.audit_board(board)
    assert audit_vis["legend_coverage"]["missing_user_facing_silk_refs"] == []


def test_assembly_overlay_image_handles_dense_fab_texts_cleanly():
    fps = []
    texts = []
    for i in range(25):
        x = 20.0 + (i % 5) * 2.5
        y = 20.0 + (i // 5) * 1.8
        ref = f"R{i + 1}"
        fps.append(Footprint(ref, "10k", "Resistor_SMD:R_0402", x, y, 0.0, courtyard=_cy(1.8, 1.0)))
        texts.append(_silk_text(ref, "field", "F.Fab", x, y, 0.25, 0.04, visible=True))
    board = _make_board(footprints=fps, silkscreen_texts=texts)
    sa = silkscreen.audit_board(board)
    assert sa["counts"]["fab_overlaps"] == 0
    png = render.assembly_overlay_image(board, sa)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(png) > 1000


# ---------------------------------------------------------------------------
# Pillar 2: Rules 23-27 lint checks + DSN/keepout/miter routing guards
# ---------------------------------------------------------------------------
def test_rule23_tvs_surge_trace_width_caught_and_cleared():
    j3 = Footprint("J3", "TB4", "TerminalBlock:TB4", 85.0, 25.0, 0.0, courtyard=_cy(8.0, 16.0),
                   pads=[Pad("1", "IN_CH1", (0, 0), (2.2, 2.2), kind="thru_hole", drill=(1.1, 1.1))])
    d12 = Footprint("D12", "SMBJ15CA", "Diode_SMD:D_SMB", 75.0, 25.0, 0.0, courtyard=_cy(6.0, 4.0),
                    pads=[
                        Pad("1", "IN_CH1", (-2.0, 0), (1.8, 2.2), kind="smd"),
                        Pad("2", "GND", (2.0, 0), (1.8, 2.2), kind="smd"),
                    ])
    bad = _make_board(
        footprints=[j3, d12],
        nets=[Net("IN_CH1", "Default", 1), Net("GND", "Default", 2)],
        tracks=[{"net": "IN_CH1", "layer": "F.Cu", "width": 0.20, "points": [(85.0, 25.0), (73.0, 25.0)]}],
    )
    hits_bad = _rules(lint.audit(bad)).get("tvs_surge_trace_width", [])
    assert len(hits_bad) == 1
    assert hits_bad[0]["severity"] == "critical"

    good = _make_board(
        footprints=[j3, d12],
        nets=[Net("IN_CH1", "Default", 1), Net("GND", "Default", 2)],
        tracks=[{"net": "IN_CH1", "layer": "F.Cu", "width": 0.90, "points": [(85.0, 25.0), (73.0, 25.0)]}],
    )
    assert not _rules(lint.audit(good)).get("tvs_surge_trace_width")


def test_rule24_power_rail_trace_width_caught_and_cleared():
    c6 = Footprint("C6", "470uF", "Capacitor_THT:CP_Radial_D10.0mm_P5.00mm", 65.0, 15.0, 0.0,
                   courtyard=_cy(11.0, 11.0),
                   pads=[
                       Pad("1", "+5V", (-2.5, 0), (1.8, 1.8), kind="thru_hole", drill=(0.9, 0.9)),
                       Pad("2", "GND", (2.5, 0), (1.8, 1.8), kind="thru_hole", drill=(0.9, 0.9)),
                   ])
    u7 = Footprint("U7", "AMS1117-3.3", "Package_TO_SOT_SMD:SOT-223-3", 65.0, 35.0, 0.0,
                   courtyard=_cy(7.0, 7.0),
                   pads=[
                       Pad("3", "+5V", (-2.3, -3.1), (1.2, 2.0), kind="smd"),
                       Pad("1", "GND", (0.0, -3.1), (1.2, 2.0), kind="smd"),
                   ])
    bad = _make_board(
        footprints=[c6, u7],
        nets=[Net("+5V", "Default", 1), Net("GND", "Default", 2)],
        tracks=[{"net": "+5V", "layer": "F.Cu", "width": 0.20, "points": [(62.5, 15.0), (62.7, 31.9)]}],
    )
    hits_bad = _rules(lint.audit(bad)).get("power_rail_trace_width", [])
    assert len(hits_bad) == 1
    assert hits_bad[0]["severity"] == "critical"

    good = _make_board(
        footprints=[c6, u7],
        nets=[Net("+5V", "Default", 1), Net("GND", "Default", 2)],
        tracks=[{"net": "+5V", "layer": "F.Cu", "width": 0.55, "points": [(62.5, 15.0), (62.7, 31.9)]}],
    )
    assert not _rules(lint.audit(good)).get("power_rail_trace_width")


def test_rule25_thermal_pad_backside_cut_and_keepouts():
    u8 = Footprint(
        "U8", "AFE_IC", "Package_DFN_QFN:QFN-24-1EP_4x4mm", 70.0, 40.0, 0.0,
        courtyard=_cy(5.0, 5.0),
        pads=[
            Pad("25", "GND", (0.0, 0.0), (3.2, 3.2), kind="smd", layers=("F.Cu",)),
            Pad("1", "SIG_A", (-2.0, -1.0), (0.8, 0.3), kind="smd", layers=("F.Cu",)),
        ],
    )
    vias = [
        {"net": "GND", "x": 69.3, "y": 39.3, "diameter": 0.5, "drill": 0.25},
        {"net": "GND", "x": 70.7, "y": 39.3, "diameter": 0.5, "drill": 0.25},
        {"net": "GND", "x": 69.3, "y": 40.7, "diameter": 0.5, "drill": 0.25},
        {"net": "GND", "x": 70.7, "y": 40.7, "diameter": 0.5, "drill": 0.25},
    ]
    bad = _make_board(
        footprints=[u8],
        nets=[Net("GND", "Default", 1), Net("SIG_A", "Default", 2)],
        tracks=[{"net": "SIG_A", "layer": "B.Cu", "width": 0.2, "points": [(65.0, 40.0), (75.0, 40.0)]}],
        vias=vias,
    )
    hits_bad = _rules(lint.audit(bad)).get("thermal_pad_backside_cut", [])
    assert len(hits_bad) == 1
    assert hits_bad[0]["refs"] == ["U8"]

    # Backside keepout generator emits B.Cu wire_keepout over U8 EP
    kps = route_check.thermal_pad_backside_keepouts(bad)
    assert len(kps) == 1
    assert kps[0].layer == "B.Cu"

    # Detouring SIG_A outside the thermal pad clears the lint finding
    good = _make_board(
        footprints=[u8],
        nets=[Net("GND", "Default", 1), Net("SIG_A", "Default", 2)],
        tracks=[{"net": "SIG_A", "layer": "B.Cu", "width": 0.2, "points": [(65.0, 44.0), (75.0, 44.0)]}],
        vias=vias,
    )
    assert not _rules(lint.audit(good)).get("thermal_pad_backside_cut")

    # If a foreign SMD pad exists on B.Cu under the EP, thermal_pad_backside_keepouts skips it safely
    b_res = Footprint(
        "R99", "10k", "Resistor_SMD:R_0603", 70.0, 40.0, 0.0, side="B",
        courtyard=_cy(2.0, 1.2),
        pads=[Pad("1", "SIG_A", (0.0, 0.0), (0.8, 0.8), kind="smd", layers=("B.Cu",))],
    )
    with_back_part = _make_board(footprints=[u8, b_res], nets=[Net("GND", "Default", 1), Net("SIG_A", "Default", 2)])
    assert route_check.thermal_pad_backside_keepouts(with_back_part) == []


def test_rule26_hv_sharp_bend_and_45deg_chamfer():
    j1 = Footprint("J1", "AC_IN", "TerminalBlock:TB2", 10.0, 30.0, 0.0, courtyard=_cy(8.0, 10.0),
                   pads=[Pad("1", "AC_L", (0, 0), (2.2, 2.2), kind="thru_hole", drill=(1.1, 1.1))])
    f1 = Footprint("F1", "Fuse", "Fuse:TR5", 20.0, 10.0, 0.0, courtyard=_cy(8.0, 8.0),
                   pads=[Pad("1", "AC_L", (0, 0), (2.0, 2.0), kind="thru_hole", drill=(1.0, 1.0))])
    # Sharp 90-degree corner at (10, 10)
    bad = _make_board(
        footprints=[j1, f1],
        nets=[Net("AC_L", "HV", 1)],
        netclasses=[NetClass("Default", 0.15, 0.2, 0.5, 0.25), NetClass("HV", 2.0, 1.0, 0.8, 0.4)],
        tracks=[
            {"net": "AC_L", "layer": "F.Cu", "width": 1.0, "points": [(10.0, 30.0), (10.0, 10.0)]},
            {"net": "AC_L", "layer": "F.Cu", "width": 1.0, "points": [(10.0, 10.0), (20.0, 10.0)]},
        ],
    )
    hits_bad = _rules(lint.audit(bad)).get("hv_sharp_bend", [])
    assert len(hits_bad) == 1

    # Chamfering the 90-degree polyline turns it into 45-degree mitered corners
    chamfered = hv_mains._chamfer_90deg_corners(
        [(10.0, 30.0), (10.0, 10.0), (20.0, 10.0)],
        seg_ok=lambda *_args: True,
    )
    assert len(chamfered) == 4
    miter_tracks = [
        {"net": "AC_L", "layer": "F.Cu", "width": 1.0, "points": [chamfered[i], chamfered[i + 1]]}
        for i in range(len(chamfered) - 1)
    ]
    good = _make_board(
        footprints=[j1, f1],
        nets=[Net("AC_L", "HV", 1)],
        netclasses=[NetClass("Default", 0.15, 0.2, 0.5, 0.25), NetClass("HV", 2.0, 1.0, 0.8, 0.4)],
        tracks=miter_tracks,
    )
    assert not _rules(lint.audit(good)).get("hv_sharp_bend")

    # If seg_ok rejects the chamfer diagonal, vertex stays intact safely
    blocked = hv_mains._chamfer_90deg_corners(
        [(10.0, 30.0), (10.0, 10.0), (20.0, 10.0)],
        seg_ok=lambda ax, ay, bx, by: (ax == bx) or (ay == by),
    )
    assert blocked == [(10.0, 30.0), (10.0, 10.0), (20.0, 10.0)]


def test_rule27_mechanical_usability_checks():
    # Power brick (20x15 mm) crowded next to CP_Radial, PinHeader crowded next to SMBJ, 0 mounting holes, 18 packed SMDs
    u1 = Footprint("U1", "HLK-PM05", "Converter_ACDC:HLK-PM05", 30.0, 20.0, 0.0, courtyard=_cy(20.0, 15.0),
                   pads=[Pad("1", "+5V", (8.0, 5.0), (1.8, 1.8), kind="thru_hole", drill=(1.0, 1.0))])
    c6 = Footprint("C6", "470uF", "Capacitor_THT:CP_Radial_D10.0mm", 45.5, 20.0, 0.0, courtyard=_cy(10.0, 10.0),
                   pads=[Pad("1", "+5V", (0, 0), (1.8, 1.8), kind="thru_hole", drill=(0.9, 0.9))])
    j5 = Footprint("J5", "SWD", "Connector_PinHeader_2.54mm:PinHeader_1x05", 70.0, 88.0, 0.0, courtyard=_cy(12.0, 2.5),
                   pads=[Pad("1", "GND", (0, 0), (1.7, 1.7), kind="thru_hole", drill=(1.0, 1.0))])
    d18 = Footprint("D18", "SMBJ5.0A", "Diode_SMD:D_SMB", 79.2, 88.0, 0.0, courtyard=_cy(5.6, 3.6),
                    pads=[Pad("1", "GND", (0, 0), (1.8, 2.0), kind="smd")])
    j1 = Footprint("J1", "TB_IN", "TerminalBlock:TB2", 10.0, 30.0, 0.0, courtyard=_cy(8.0, 10.0))
    j2 = Footprint("J2", "TB_OUT", "TerminalBlock:TB4", 90.0, 50.0, 0.0, courtyard=_cy(8.0, 16.0))
    smds = [
        Footprint(f"R{i + 1}", "10k", "Resistor_SMD:R_0603", 55.0 + (i % 6) * 2.1, 45.0 + (i // 6) * 1.5, 0.0,
                  courtyard=_cy(1.8, 1.2),
                  pads=[Pad("1", "GND", (-0.6, 0), (0.6, 0.8), kind="smd")])
        for i in range(18)
    ]
    board = _make_board(footprints=[u1, c6, j5, d18, j1, j2, *smds], width=100.0, height=95.0)
    hits = _rules(lint.audit(board))
    assert "missing_mounting_holes" in hits
    assert "hot_module_proximity" in hits
    assert "connector_mating_clearance" in hits
    assert "local_crowding_imbalance" in hits


def test_dsn_enforce_tvs_and_power_width_floor():
    j3 = Footprint("J3", "TB4", "TerminalBlock:TB4", 85.0, 25.0, 0.0, courtyard=_cy(8.0, 16.0),
                   pads=[Pad("1", "IN_SURGE", (0, 0), (2.2, 2.2), kind="thru_hole", drill=(1.1, 1.1))])
    d12 = Footprint("D12", "SMBJ15CA", "Diode_SMD:D_SMB", 75.0, 25.0, 0.0, courtyard=_cy(6.0, 4.0),
                    pads=[Pad("1", "IN_SURGE", (-2.0, 0), (1.8, 2.2), kind="smd")])
    c6 = Footprint("C6", "470uF", "Capacitor_THT:CP_Radial_D10.0mm", 65.0, 15.0, 0.0, courtyard=_cy(10.0, 10.0),
                   pads=[Pad("1", "+5V", (-2.5, 0), (1.8, 1.8), kind="thru_hole", drill=(0.9, 0.9))])
    u7 = Footprint("U7", "AMS1117-3.3", "Package_TO_SOT_SMD:SOT-223-3", 65.0, 35.0, 0.0, courtyard=_cy(7.0, 7.0),
                   pads=[Pad("3", "+5V", (-2.3, -3.1), (1.2, 2.0), kind="smd")])
    board = _make_board(
        footprints=[j3, d12, c6, u7],
        nets=[Net("IN_SURGE", "Default", 1), Net("+5V", "Default", 2)],
    )
    sample_dsn = (
        '(pcb "test"\n'
        '  (resolution um 10)\n'
        '  (unit um)\n'
        '  (network\n'
        '    (net "IN_SURGE" (pins J3-1 D12-1))\n'
        '    (net "+5V" (pins C6-1 U7-3))\n'
        '    (class kicad_default "IN_SURGE" "+5V"\n'
        '      (circuit (use_via Via[0-3]_600:300_um))\n'
        '      (rule (width 200) (clearance 150))\n'
        '    )\n'
        '  )\n'
        ')\n'
    )
    out_dsn, applied = route_dsn.enforce_tvs_and_power_width_floor(sample_dsn, board)
    assert set(applied) == {"IN_SURGE", "+5V"}
    assert "(width 800" in out_dsn
    assert "(width 500" in out_dsn


# ---------------------------------------------------------------------------
# Pillar 3: Utilization-aware breathing margins in place/problem.py
# ---------------------------------------------------------------------------
def test_breathing_repulsions_active_on_sparse_inactive_on_dense():
    def _make_pair_board(w: float, h: float) -> Board:
        u1 = Footprint("U1", "HLK-PM05", "Converter_ACDC:HLK-PM05", 20.0, 20.0, 0.0, courtyard=_cy(20.0, 15.0),
                       pads=[Pad("1", "+5V", (0, 0), (1.8, 1.8), kind="thru_hole", drill=(1.0, 1.0))])
        c6 = Footprint("C6", "470uF", "Capacitor_THT:CP_Radial_D10.0mm", 45.0, 20.0, 0.0, courtyard=_cy(10.0, 10.0),
                       pads=[Pad("1", "+5V", (0, 0), (1.8, 1.8), kind="thru_hole", drill=(0.9, 0.9))])
        j5 = Footprint("J5", "SWD", "Connector_PinHeader_2.54mm:PinHeader_1x05", 20.0, 50.0, 0.0, courtyard=_cy(12.0, 2.5),
                       pads=[Pad("1", "GND", (0, 0), (1.7, 1.7), kind="thru_hole", drill=(1.0, 1.0))])
        d18 = Footprint("D18", "SMBJ5.0A", "Diode_SMD:D_SMB", 40.0, 50.0, 0.0, courtyard=_cy(5.6, 3.6),
                        pads=[Pad("1", "GND", (0, 0), (1.8, 2.0), kind="smd")])
        return _make_board(footprints=[u1, c6, j5, d18], width=w, height=h)

    # Sparse 100x95 mm board (utilization ~ 4.7% < 40%) -> injects breathing repulsions
    sparse_b = _make_pair_board(100.0, 95.0)
    pb_sparse = problem.build(sparse_b, intent={}, floorplan=True)
    rep_pairs_sparse = {(min(a, b), max(a, b)): d for a, b, d, _w in pb_sparse.repulsions}
    assert rep_pairs_sparse.get((0, 1), 0.0) >= 2.2  # U1 <-> C6
    assert rep_pairs_sparse.get((2, 3), 0.0) >= 2.0  # J5 <-> D18

    # Tight 32x30 mm board (area = 960 < 2000 mm^2 and utilization > 45%) -> ZERO breathing repulsions
    dense_b = _make_pair_board(32.0, 30.0)
    pb_dense = problem.build(dense_b, intent={}, floorplan=True)
    rep_pairs_dense = {(min(a, b), max(a, b)): d for a, b, d, _w in pb_dense.repulsions}
    assert (0, 1) not in rep_pairs_dense
    assert (2, 3) not in rep_pairs_dense


# ---------------------------------------------------------------------------
# Pillar 4: Closed-loop P9 Visual QA gate in review_sheet.py
# ---------------------------------------------------------------------------
def test_visual_qa_gate_flags_blank_serviceable_silk_and_dfm_defects():
    j1 = Footprint("J1", "TB2", "TerminalBlock:TB2", 10.0, 30.0, 0.0, courtyard=_cy(8.0, 10.0),
                   pads=[Pad("1", "IN_CH1", (0, 0), (2.2, 2.2), kind="thru_hole", drill=(1.1, 1.1))])
    j2 = Footprint("J2", "TB4", "TerminalBlock:TB4", 90.0, 50.0, 0.0, courtyard=_cy(8.0, 16.0),
                   pads=[Pad("1", "GND", (0, 0), (2.2, 2.2), kind="thru_hole", drill=(1.1, 1.1))])
    f1 = Footprint("F1", "Fuse", "Fuse:TR5", 10.0, 15.0, 0.0, courtyard=_cy(8.0, 8.0),
                   pads=[Pad("1", "AC_L", (0, 0), (1.8, 1.8), kind="thru_hole", drill=(0.9, 0.9))])
    d12 = Footprint("D12", "SMBJ15CA", "Diode_SMD:D_SMB", 25.0, 30.0, 0.0, courtyard=_cy(6.0, 4.0),
                    pads=[
                        Pad("1", "IN_CH1", (-2.0, 0), (1.8, 2.2), kind="smd"),
                        Pad("2", "GND", (2.0, 0), (1.8, 2.2), kind="smd"),
                    ])
    r1 = Footprint("R1", "10k", "Resistor_SMD:R_0603", 50.0, 50.0, 0.0, courtyard=_cy(2.4, 1.4))
    r2 = Footprint("R2", "10k", "Resistor_SMD:R_0603", 55.0, 50.0, 0.0, courtyard=_cy(2.4, 1.4))
    fps = [j1, j2, f1, d12, r1, r2]
    # All refs hidden from silkscreen
    texts = [
        _silk_text(fp.ref, "field", "F.Silkscreen", fp.x, fp.y, 1.0, 0.15, visible=False)
        for fp in fps
    ] + [
        _silk_text(fp.ref, "field", "F.Fab", fp.x, fp.y, 0.5, 0.07, visible=True)
        for fp in fps
    ]
    board = _make_board(
        footprints=fps,
        nets=[Net("IN_CH1", "Default", 1), Net("GND", "Default", 2), Net("AC_L", "HV", 3)],
        tracks=[{"net": "IN_CH1", "layer": "F.Cu", "width": 0.20, "points": [(10.0, 30.0), (23.0, 30.0)]}],
        silkscreen_texts=texts,
    )
    gate = review_sheet.build_visual_qa_gate("dummy.kicad_pcb", board=board, intent={})
    assert gate["passed"] is False
    assert gate["blocking_count"] >= 1
    assert gate["warning_count"] >= 2
    assert "P9-LOOP ACTION REQUIRED" in gate["loop_instruction"]
    cats = {d["category"] for d in gate["defects"]}
    assert "blank_user_facing_silkscreen" in cats
    assert "lint:tvs_surge_trace_width" in cats
    assert "lint:missing_mounting_holes" in cats
    assert any(
        r["arguments"].get("silkscreen_policy") == "serviceable_fab"
        for r in gate["recommended_repairs"]
    )

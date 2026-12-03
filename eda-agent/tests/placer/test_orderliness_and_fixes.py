# SPDX-License-Identifier: MIT
"""Unit tests for Phase 3 showdown fixes (A1-A4) and pro-human orderliness upgrades (B1-B3)."""

from __future__ import annotations

import math

from eda_agent.placer.eval import legality
from eda_agent.placer.eval.senior_scorecard import audit_pad_polarity
from eda_agent.placer.intent import infer, model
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
from eda_agent.placer.place import analytical, decap, problem
from eda_agent.placer.route.hv_mains import plan_high_current_trunks


def _rect(x0: float, y0: float, x1: float, y1: float) -> list[tuple[float, float]]:
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


def _smd_2pin(
    ref: str,
    x: float,
    y: float,
    rot: float,
    net1: str,
    net2: str,
    *,
    lib: str = "Resistor_SMD:R_0603_1608Metric",
    val: str = "10k",
    hx: float = 1.4,
    hy: float = 0.7,
    px: float = 0.75,
) -> Footprint:
    return Footprint(
        ref=ref,
        value=val,
        lib_id=lib,
        x=x,
        y=y,
        rotation=rot,
        side="F",
        pads=[
            Pad("1", net1, (-px, 0.0), (0.7, 0.8), layers=("F.Cu", "F.Mask", "F.Paste")),
            Pad("2", net2, (px, 0.0), (0.7, 0.8), layers=("F.Cu", "F.Mask", "F.Paste")),
        ],
        courtyard=Courtyard("file", [_rect(-hx, -hy, hx, hy)]),
    )


def _base_board(fps: list[Footprint], nets: list[Net], *, layers: int = 2, w: float = 60.0, h: float = 60.0) -> Board:
    if layers == 4:
        cl = [
            CopperLayer("F.Cu", "F.Cu", 0),
            CopperLayer("In1.Cu", "In1.Cu", 1),
            CopperLayer("In2.Cu", "In2.Cu", 2),
            CopperLayer("B.Cu", "B.Cu", 3),
        ]
    else:
        cl = [CopperLayer("F.Cu", "F.Cu", 0), CopperLayer("B.Cu", "B.Cu", 1)]
    b = Board(
        name="orderliness_test",
        footprints=fps,
        outline=[Outline(_rect(0.0, 0.0, w, h))],
        board_area_mm2=w * h,
        copper_layers=cl,
        netclasses=[NetClass("Default", 0.20, 0.20, 0.60, 0.30)],
        nets=nets,
        rules={"min_clearance": 0.20, "min_track_width": 0.20, "min_via_diameter": 0.60, "min_through_drill": 0.30},
    )
    b.reindex()
    return b


def test_fix_a1_schematicless_decap_targets_ic_not_connector() -> None:
    """Fix A1: On a PCB lacking schematic pin_type/function metadata, decaps target active ICs, not J1."""
    j1 = Footprint(
        ref="J1",
        value="Screw_Terminal_01x02",
        lib_id="TerminalBlock:TerminalBlock_bornier-2_P5.08mm",
        x=8.0,
        y=30.0,
        rotation=0.0,
        side="F",
        locked=True,
        pads=[
            Pad("1", "12V", (0.0, -2.5), (2.4, 2.4), kind="thru_hole", drill=1.3, layers=("F.Cu", "B.Cu")),
            Pad("2", "GND", (0.0, 2.5), (2.4, 2.4), kind="thru_hole", drill=1.3, layers=("F.Cu", "B.Cu")),
        ],
        courtyard=Courtyard("file", [_rect(-4.0, -5.5, 4.0, 5.5)]),
    )
    ic1 = Footprint(
        ref="IC1",
        value="LM2596",
        lib_id="Package_SO:SOIC-8",
        x=35.0,
        y=30.0,
        rotation=0.0,
        side="F",
        pads=[
            Pad("1", "12V", (-2.5, -1.9), (0.6, 1.2), layers=("F.Cu",)),
            Pad("2", "GND", (-2.5, -0.6), (0.6, 1.2), layers=("F.Cu",)),
            Pad("3", "SW", (-2.5, 0.6), (0.6, 1.2), layers=("F.Cu",)),
            Pad("4", "FB", (-2.5, 1.9), (0.6, 1.2), layers=("F.Cu",)),
            Pad("5", "EN", (2.5, -1.9), (0.6, 1.2), layers=("F.Cu",)),
            Pad("6", "NC1", (2.5, -0.6), (0.6, 1.2), layers=("F.Cu",)),
            Pad("7", "NC2", (2.5, 0.6), (0.6, 1.2), layers=("F.Cu",)),
            Pad("8", "OUT", (2.5, 1.9), (0.6, 1.2), layers=("F.Cu",)),
        ],
        courtyard=Courtyard("file", [_rect(-3.5, -3.0, 3.5, 3.0)]),
    )
    c1 = _smd_2pin("C1", 25.0, 30.0, 0.0, "12V", "GND", lib="Capacitor_SMD:C_0603_1608Metric", val="100nF")
    board = _base_board(
        [j1, ic1, c1],
        [
            Net("12V", "Default", 3),
            Net("GND", "Default", 3),
            Net("SW", "Default", 1),
            Net("FB", "Default", 1),
            Net("EN", "Default", 1),
            Net("OUT", "Default", 1),
        ],
    )
    draft = infer.draft(board)
    c1_meta = draft["parts"]["C1"]
    assert c1_meta["role"]["value"] == "decap"
    target = c1_meta["target"]["value"]
    assert target.get("ref") == "IC1", f"expected C1 target ref IC1, got {target}"
    assert "J1" not in (target.get("candidates") or [])


def test_fix_a2_high_current_affinities_and_analytical_compatibility() -> None:
    """Fix A2: High-current nets inject heavy pin affinities and stay compatible with analytical.global_place."""
    j1 = Footprint(
        ref="J1",
        value="PWR_IN",
        lib_id="TerminalBlock:TB_2P",
        x=8.0,
        y=30.0,
        rotation=0.0,
        side="F",
        locked=True,
        pads=[
            Pad("1", "12V_IN", (0.0, -2.5), (2.5, 2.5), kind="thru_hole", drill=1.4, layers=("F.Cu", "B.Cu")),
            Pad("2", "GND", (0.0, 2.5), (2.5, 2.5), kind="thru_hole", drill=1.4, layers=("F.Cu", "B.Cu")),
        ],
        courtyard=Courtyard("file", [_rect(-4.0, -5.5, 4.0, 5.5)]),
    )
    f1 = Footprint(
        ref="F1",
        value="Fuse_15A",
        lib_id="Fuse:Fuseholder_Blade_Mini",
        x=25.0,
        y=30.0,
        rotation=0.0,
        side="F",
        pads=[
            Pad("1", "12V_IN", (-3.5, 0.0), (2.4, 2.4), kind="thru_hole", drill=1.5, layers=("F.Cu", "B.Cu")),
            Pad("2", "12V_FUSED", (3.5, 0.0), (2.4, 2.4), kind="thru_hole", drill=1.5, layers=("F.Cu", "B.Cu")),
        ],
        courtyard=Courtyard("file", [_rect(-5.5, -2.5, 5.5, 2.5)]),
    )
    q1 = Footprint(
        ref="Q1",
        value="IRLR7843",
        lib_id="Package_TO_SOT_SMD:TO-263-2",
        x=45.0,
        y=30.0,
        rotation=0.0,
        side="F",
        pads=[
            Pad("1", "GATE", (-2.5, 4.0), (1.4, 2.0), layers=("F.Cu",)),
            Pad("2", "12V_FUSED", (0.0, -2.0), (8.0, 6.0), layers=("F.Cu",)),
            Pad("3", "GND", (2.5, 4.0), (1.4, 2.0), layers=("F.Cu",)),
        ],
        courtyard=Courtyard("file", [_rect(-5.5, -6.0, 5.5, 6.0)]),
    )
    board = _base_board(
        [j1, f1, q1],
        [
            Net("12V_IN", "Default", 2),
            Net("12V_FUSED", "Default", 2),
            Net("GND", "Default", 2),
            Net("GATE", "Default", 1),
        ],
    )
    pb = problem.build(board, side_policy="top_only", floorplan=True)
    heavy_weights = [w for _pins, w in pb.affinities if w >= 6.0]
    assert len(heavy_weights) >= 2, f"expected >=2 high-current affinities, got {pb.affinities}"
    res = analytical.global_place(pb, max_iters=10)
    assert len(res.poses) == len(pb.parts)


def test_fix_a3_parallel_heavy_pad_strap_and_dual_side_pth_trunk() -> None:
    """Fix A3: Multi-pin fuse pads are strapped together and all-PTH >= 8A branches get dual-side straps on 4L."""
    j1 = Footprint(
        ref="J1",
        value="HEATER_IN",
        lib_id="TerminalBlock:TB_2P",
        x=12.0,
        y=30.0,
        rotation=0.0,
        side="F",
        locked=True,
        pads=[
            Pad("1", "12V_HEATER", (0.0, 0.0), (3.0, 3.0), kind="thru_hole", drill=1.6, layers=("F.Cu", "B.Cu")),
            Pad("2", "GND", (0.0, 5.08), (3.0, 3.0), kind="thru_hole", drill=1.6, layers=("F.Cu", "B.Cu")),
        ],
        courtyard=Courtyard("file", [_rect(-4.0, -4.0, 4.0, 8.0)]),
    )
    f1 = Footprint(
        ref="F1",
        value="Fuse_15A",
        lib_id="Fuse:Fuseholder_Blade_4Pin",
        x=32.0,
        y=30.0,
        rotation=0.0,
        side="F",
        locked=True,
        pads=[
            Pad("1", "12V_HEATER", (-3.5, -1.5), (2.2, 2.2), kind="thru_hole", drill=1.3, layers=("F.Cu", "B.Cu")),
            Pad("1", "12V_HEATER", (-3.5, 1.5), (2.2, 2.2), kind="thru_hole", drill=1.3, layers=("F.Cu", "B.Cu")),
            Pad("2", "12V_OUT", (3.5, -1.5), (2.2, 2.2), kind="thru_hole", drill=1.3, layers=("F.Cu", "B.Cu")),
            Pad("2", "12V_OUT", (3.5, 1.5), (2.2, 2.2), kind="thru_hole", drill=1.3, layers=("F.Cu", "B.Cu")),
        ],
        courtyard=Courtyard("file", [_rect(-6.0, -4.0, 6.0, 4.0)]),
    )
    board = _base_board(
        [j1, f1],
        [Net("12V_HEATER", "Default", 3), Net("12V_OUT", "Default", 2), Net("GND", "Default", 1)],
        layers=4,
    )
    plan = plan_high_current_trunks(board, intent=None)
    assert any(r["routed"] for r in plan["rows"]), f"expected routed high-current trunk, got {plan}"
    copper = plan["copper"]
    layers_used = {t["layer"] for t in copper}
    assert "F.Cu" in layers_used and "B.Cu" in layers_used, f"expected dual-side F.Cu+B.Cu straps, got {layers_used}"
    # Verify F1's two parallel 12V_HEATER pads at x=28.5, y=28.5..31.5 are tied together
    f1_ties = [
        t for t in copper
        if abs(t["points"][0][0] - 28.5) < 0.2 and abs(t["points"][1][0] - 28.5) < 0.2
        and abs(abs(t["points"][0][1] - t["points"][1][1]) - 3.0) < 0.2
    ]
    assert len(f1_ties) >= 1, f"expected parallel pad tie strap on F1 pads, got {copper}"


def test_upgrade_b1_unified_package_buckets_and_led_bar_grouping() -> None:
    """Upgrade B1: R/C/small D of same physical size share a bucket, LEDs share led_bar, TVS excluded."""
    fps = [
        _smd_2pin("R1", 10.0, 10.0, 0.0, "N1", "GND", lib="Resistor_SMD:R_0603_1608Metric", val="10k"),
        _smd_2pin("C1", 14.0, 10.0, 0.0, "N1", "GND", lib="Capacitor_SMD:C_0603_1608Metric", val="100nF"),
        _smd_2pin("D1", 18.0, 10.0, 0.0, "N2", "GND", lib="Diode_SMD:D_SOD-323", val="1N4148"),
        _smd_2pin("D2", 10.0, 22.0, 0.0, "N3", "GND", lib="LED_SMD:LED_0603_1608Metric", val="LED_Green"),
        _smd_2pin("D3", 14.0, 22.0, 0.0, "N4", "GND", lib="LED_SMD:LED_0603_1608Metric", val="LED_Red"),
        _smd_2pin("D4", 30.0, 22.0, 0.0, "12V", "GND", lib="Diode_SMD:D_SMB", val="SMBJ15A", hx=3.2, hy=2.2, px=2.0),
    ]
    board = _base_board(
        fps,
        [Net("GND", "Default", 6), Net("N1", "Default", 2), Net("N2", "Default", 1),
         Net("N3", "Default", 1), Net("N4", "Default", 1), Net("12V", "Default", 1)],
    )
    pb = problem.build(board, side_policy="top_only", floorplan=True)
    gid = dict(zip(pb.refs, pb.reg_groups, strict=True))
    assert gid["R1"] > 0 and gid["R1"] == gid["C1"] == gid["D1"], f"R/C/SOD-323 should share bucket: {gid}"
    assert gid["D2"] > 0 and gid["D2"] == gid["D3"] and gid["D2"] != gid["R1"], f"LEDs should share led_bar: {gid}"
    assert gid["D4"] == 0, f"power TVS D_SMB should not be in small passive bucket: {gid}"


def test_upgrade_b2_rust_sa_local_axis_coherence_and_10mm_radius() -> None:
    """Upgrade B2: Rust SA harmonizes 8mm-local rebel passive rotation and aligns peers within 10mm."""
    fps = [
        _smd_2pin("R1", 12.0, 20.0, 0.0, "A1", "GND"),
        _smd_2pin("R2", 19.5, 20.32, 90.0, "A2", "GND"),
        _smd_2pin("R3", 27.0, 20.0, 0.0, "A3", "GND"),
        _smd_2pin("R4", 12.0, 27.5, 0.0, "A4", "GND"),
    ]
    fps[0].locked = True
    fps[2].locked = True
    board = _base_board(
        fps,
        [Net("GND", "Default", 4), Net("A1", "Default", 1), Net("A2", "Default", 1),
         Net("A3", "Default", 1), Net("A4", "Default", 1)],
    )
    pb = problem.build(board, side_policy="top_only", floorplan=True)
    core = problem.rust_problem(pb)
    snapped = core.rail_snap_pass()
    out = problem.apply(pb, core.positions())
    assert snapped >= 1
    assert abs(out.fp("R2").y - 20.0) <= 0.05, f"R2 should snap to 10mm-radius peer rail y=20.0, got {out.fp('R2').y}"
    assert round(out.fp("R2").rotation) % 180 == 0, f"R2 should harmonize axis to 0 deg, got {out.fp('R2').rotation}"


def test_upgrade_b3_polish_orderliness_all_three_stages_and_determinism() -> None:
    """Upgrade B3: polish_orderliness snugs decap, aligns/equalizes bank, aligns ICs, snaps 0.25mm grid cleanly."""
    u1 = Footprint(
        ref="U1",
        value="MCU",
        lib_id="Package_SO:SOIC-8",
        x=15.0,
        y=15.0,
        rotation=0.0,
        side="F",
        locked=True,
        pads=[
            Pad("1", "3V3", (2.5, -1.5), (0.6, 1.0), layers=("F.Cu",)),
            Pad("2", "GND", (2.5, 1.5), (0.6, 1.0), layers=("F.Cu",)),
            Pad("3", "S1", (-2.5, -1.5), (0.6, 1.0), layers=("F.Cu",)),
            Pad("4", "S2", (-2.5, 1.5), (0.6, 1.0), layers=("F.Cu",)),
        ],
        courtyard=Courtyard("file", [_rect(-3.5, -3.0, 3.5, 3.0)]),
    )
    # Movable U2 slightly offset in Y from U1 (15.83 vs 15.0) -> Stage 3a should align to y=15.0!
    u2 = Footprint(
        ref="U2",
        value="DRV",
        lib_id="Package_SO:SOIC-8",
        x=45.13,
        y=15.83,
        rotation=0.0,
        side="F",
        pads=[
            Pad("1", "3V3", (-2.5, -1.5), (0.6, 1.0), layers=("F.Cu",)),
            Pad("2", "GND", (-2.5, 1.5), (0.6, 1.0), layers=("F.Cu",)),
            Pad("3", "S3", (2.5, -1.5), (0.6, 1.0), layers=("F.Cu",)),
            Pad("4", "S4", (2.5, 1.5), (0.6, 1.0), layers=("F.Cu",)),
        ],
        courtyard=Courtyard("file", [_rect(-3.5, -3.0, 3.5, 3.0)]),
    )
    # Distant decap C1 (5.5 mm away from U1 pad 1) -> Stage 1 should snug closer with correct polarity!
    c1 = _smd_2pin("C1", 23.17, 13.63, 0.0, "3V3", "GND", lib="Capacitor_SMD:C_0603_1608Metric", val="100nF")
    # Uneven mixed 0603 bank with one rebel 90-deg resistor and floating-point coordinates -> Stage 2 + 3b!
    r1 = _smd_2pin("R1", 12.13, 35.14, 0.0, "S1", "GND")
    r2 = _smd_2pin("R2", 16.92, 35.42, 90.0, "S2", "GND")
    c2 = _smd_2pin("C2", 20.11, 34.91, 0.0, "S3", "GND", lib="Capacitor_SMD:C_0603_1608Metric", val="10nF")
    r3 = _smd_2pin("R3", 24.13, 35.12, 0.0, "S4", "GND")

    board = _base_board(
        [u1, u2, c1, r1, r2, c2, r3],
        [
            Net("3V3", "Default", 3),
            Net("GND", "Default", 7),
            Net("S1", "Default", 2),
            Net("S2", "Default", 2),
            Net("S3", "Default", 2),
            Net("S4", "Default", 2),
        ],
    )
    intent = {
        "parts": {
            "C1": {
                "role": model.claim("decap", "board", 1.0),
                "target": model.claim({"ref": "U1", "net": "3V3", "pins": ["1"]}, "board", 1.0),
            }
        }
    }
    d0 = math.dist(board.fp("C1").pad_world(board.fp("C1").pads[0]), board.fp("U1").pad_world(board.fp("U1").pads[0]))

    out1, rep1 = decap.polish_orderliness(board, intent, {"U1"})
    out2, rep2 = decap.polish_orderliness(board, intent, {"U1"})
    assert rep1 == rep2
    assert [(fp.x, fp.y, fp.rotation) for fp in out1.footprints] == [
        (fp.x, fp.y, fp.rotation) for fp in out2.footprints
    ]
    assert not any(not f.fixed for f in legality.check(out1, fixed={"U1"}))
    assert audit_pad_polarity(out1, intent)["backwards_count"] == 0

    # Stage 1: C1 snugged noticeably closer to U1 pad 1
    d1 = math.dist(out1.fp("C1").pad_world(out1.fp("C1").pads[0]), out1.fp("U1").pad_world(out1.fp("U1").pads[0]))
    assert d1 < d0 - 0.8, f"expected C1 snugger to pull closer: before={d0:.2f}, after={d1:.2f}"

    # Stage 2: R1/R2/C2/R3 aligned on shared Y rail and rebel R2 rotated back to 0 deg axis
    ys_bank = [out1.fp(r).y for r in ("R1", "R2", "C2", "R3")]
    assert max(ys_bank) - min(ys_bank) <= 0.05, f"mixed 0603 bank should share Y rail: {ys_bank}"
    assert round(out1.fp("R2").rotation) % 180 == 0, f"R2 should align axis with bank: {out1.fp('R2').rotation}"

    # Stage 3a & 3b: U2 aligned onto U1 datum Y=15.0 and movable parts quantized to 0.25 mm grid
    assert abs(out1.fp("U2").y - 15.0) <= 0.05, f"U2 should align with U1 datum y=15.0, got {out1.fp('U2').y}"
    for r in ("U2", "R1", "R2", "C2", "R3"):
        fp = out1.fp(r)
        assert abs(fp.x * 4.0 - round(fp.x * 4.0)) <= 1e-3, f"{r}.x={fp.x} not on 0.25 mm grid"
        assert abs(fp.y * 4.0 - round(fp.y * 4.0)) <= 1e-3, f"{r}.y={fp.y} not on 0.25 mm grid"

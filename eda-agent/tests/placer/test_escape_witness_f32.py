# SPDX-License-Identifier: MIT
"""Phase 1B Gate: f32/u32 grid_route, local dual-order escape witness, RF/ground_ties lint (21-22),
--conflicts blocker attribution, 3D height_zones, auto_bga_backside, and Pro Score v2.
"""

from __future__ import annotations

import json

from eda_agent.placer.eval import legality, lint, rf_and_escape, score
from eda_agent.placer.intent import model
from eda_agent.placer.ir import Board, Courtyard, Footprint, Net, Outline, Pad, derive
from eda_agent.placer.place import problem
from placer_core import grid_astar, grid_escape_witness


def _cy(w: float, h: float) -> Courtyard:
    return Courtyard("file", [[(-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2)]])


def test_f32_grid_astar_and_escape_witness_rust_api():
    nx, ny, nl = 15, 15, 2
    blocked = bytearray(nx * ny * nl)
    via_ok = bytearray([1] * (ny * nx))
    # Build vertical wall on layer 0 at x=7; layer 1 remains open
    for y in range(ny):
        blocked[y * nx + 7] = 1
    path = grid_astar(nx, ny, nl, bytes(blocked), bytes(via_ok), [(1, 7, 0)], [(13, 7, 0)], 4.0, 0.2, 0.5, 50_000)
    assert path is not None
    assert any(l_i == 1 for _, _, l_i in path), "must transition via layer 1 to cross layer-0 wall"

    # Escape witness: enclose pin 0 on BOTH layers so it cannot escape; pin 1 at (3,3) escapes cleanly
    blk2 = bytearray(nx * ny * nl)
    for l_i in range(nl):
        for y in range(6, 9):
            for x in range(6, 9):
                if not (x == 7 and y == 7):
                    blk2[(l_i * ny + y) * nx + x] = 1
    res = grid_escape_witness(nx, ny, nl, bytes(blk2), bytes(via_ok), [[(7, 7, 0)], [(3, 3, 0)]], 1, 5.0, 0.2, 0.5, 20_000)
    assert res["escaped_shortest_first"] == 1
    assert res["escaped_longest_first"] == 1
    assert res["blocked_both"] == [0]


def test_rf_inline_stub_ground_ties_and_conflicts_attribution():
    # Build RF chain [J1, C1, L1, U1] where L1 sits perpendicular as a stub, plus ESD D1 without GND via,
    # and a low-priority test point TP1 blocking U1's pin corridor & crossing GPIO resistors R1/R2.
    u1_pads = [
        Pad("1", "RF_IN", (-2.0, 0.0), (0.5, 0.4)),
        Pad("2", "GPIO1", (2.0, -1.0), (0.5, 0.4), function="GPIO1"),
        Pad("3", "GPIO2", (2.0, 1.0), (0.5, 0.4), function="GPIO2"),
        Pad("4", "VCC", (0.0, -2.0), (0.5, 0.4)),
        Pad("5", "GND", (0.0, 2.0), (0.5, 0.4)),
        Pad("6", "S1", (2.0, -0.3), (0.5, 0.4)),
        Pad("7", "S2", (2.0, 0.3), (0.5, 0.4)),
        Pad("8", "S3", (-2.0, 1.0), (0.5, 0.4)),
    ]
    u1 = Footprint("U1", "RF_IC", "Package_QFN:QFN-8", 24.0, 15.0, 0.0, "F", True, u1_pads, _cy(4.6, 4.6))
    j1 = Footprint("J1", "SMA", "Connector_Coaxial:SMA", 4.0, 15.0, 0.0, "F", True,
                   [Pad("1", "RF_ANT", (0.5, 0.0), (0.6, 0.6)), Pad("2", "GND", (-0.5, 0.0), (0.6, 0.6))], _cy(3.0, 3.0))
    c1 = Footprint("C1", "10pF", "Capacitor_SMD:C_0402", 12.0, 15.0, 0.0, "F", False,
                   [Pad("1", "RF_ANT", (-0.5, 0.0), (0.5, 0.5)), Pad("2", "RF_MID", (0.5, 0.0), (0.5, 0.5))], _cy(1.4, 0.8))
    # L1 displaced 8 mm perpendicular off the J1->U1 RF axis -> triggers Rule 21 rf_inline_stub!
    l1 = Footprint("L1", "4.7nH", "Inductor_SMD:L_0402", 17.0, 24.0, 0.0, "F", False,
                   [Pad("1", "RF_MID", (-0.5, 0.0), (0.5, 0.5)), Pad("2", "RF_IN", (0.5, 0.0), (0.5, 0.5))], _cy(1.4, 0.8))
    # ESD D1 on RF_ANT with GND pad far from any GND via -> triggers Rule 22 ground_tie_missing on copper
    d1 = Footprint("D1", "TVS", "Diode_SMD:D_0402", 8.0, 15.0, 0.0, "F", False,
                   [Pad("1", "RF_ANT", (-0.5, 0.0), (0.5, 0.5)), Pad("2", "GND", (0.5, 0.0), (0.5, 0.5))], _cy(1.4, 0.8))
    # Low-priority TP1 sitting directly in front of U1 pin 6/7 escape corridor (x=27.0, y=15.0)
    tp1 = Footprint("TP1", "TP", "TestPoint:TP_1mm", 27.0, 15.0, 0.0, "F", False,
                    [Pad("1", "OTHER", (0.0, 0.0), (0.8, 0.8))], _cy(1.4, 1.4))
    # Crossing GPIO resistors R1 (on GPIO1 at y=14) sitting at y=19 and R2 (on GPIO2 at y=16) sitting at y=11
    r1 = Footprint("R1", "10k", "Resistor_SMD:R_0402", 31.0, 19.0, 0.0, "F", False,
                   [Pad("1", "GPIO1", (-0.5, 0.0), (0.5, 0.5)), Pad("2", "GND", (0.5, 0.0), (0.5, 0.5))], _cy(1.4, 0.8))
    r2 = Footprint("R2", "10k", "Resistor_SMD:R_0402", 31.0, 11.0, 0.0, "F", False,
                   [Pad("1", "GPIO2", (-0.5, 0.0), (0.5, 0.5)), Pad("2", "GND", (0.5, 0.0), (0.5, 0.5))], _cy(1.4, 0.8))
    b = derive(Board(
        name="rf_conflicts_unit",
        outline=[Outline([(0.0, 0.0), (38.0, 0.0), (38.0, 30.0), (0.0, 30.0)])],
        footprints=[u1, j1, c1, l1, d1, tp1, r1, r2],
        nets=[
            Net("RF_ANT", "Default", 3), Net("RF_MID", "Default", 2), Net("RF_IN", "Default", 2),
            Net("GPIO1", "Default", 2), Net("GPIO2", "Default", 2), Net("VCC", "Default", 1),
            Net("GND", "Default", 5), Net("S1", "Default", 1), Net("S2", "Default", 1),
            Net("S3", "Default", 1), Net("OTHER", "Default", 1),
        ],
        routing={
            "tracks": [{"net": "RF_ANT", "layer": "F.Cu", "width": 0.35, "points": [(4.5, 15.0), (11.5, 15.0)]}],
            "vias": [{"net": "GND", "x": 35.0, "y": 28.0, "size": 0.6, "drill": 0.3, "layers": ["F.Cu", "B.Cu"]}],
        },
        source={"sha256": "2" * 64},
    ))
    intent = {
        "schema": "electronics-ai/design_intent",
        "schema_version": 1,
        "board": {"name": b.name, "sha256": "2" * 64},
        "parts": {
            "U1": {"role": model.claim("ic", "user", 1.0, confirmed=True)},
            "J1": {"role": model.claim("connector", "user", 1.0, confirmed=True)},
            "C1": {"role": model.claim("coupling_cap", "user", 1.0, confirmed=True)},
            "L1": {"role": model.claim("signal_passive", "user", 1.0, confirmed=True)},
            "D1": {"role": model.claim("esd", "user", 1.0, confirmed=True),
                   "target": model.claim({"ref": "J1", "net": "RF_ANT"}, "user", 1.0, confirmed=True)},
            "TP1": {"role": model.claim("test_point", "user", 1.0, confirmed=True)},
            "R1": {"role": model.claim("series_resistor", "user", 1.0, confirmed=True)},
            "R2": {"role": model.claim("series_resistor", "user", 1.0, confirmed=True)},
        },
        "chains": [
            model.claim({"name": "rf_tx", "refs": ["J1", "C1", "L1", "U1"], "kind": "rf_inline", "weight": 3.5},
                        "user", 1.0, confirmed=True),
        ],
    }

    # Lint Rules 21 & 22
    lrep = lint.audit(b, intent)
    rules_hit = {f["rule"] for f in lrep["findings"]}
    assert "rf_inline_stub" in rules_hit, f"expected rf_inline_stub in {rules_hit}"
    assert "ground_tie_missing" in rules_hit, f"expected ground_tie_missing in {rules_hit}"
    assert lrep["checks"]["rf_inline_vs_stub"]["violations"] >= 1
    assert lrep["checks"]["ground_ties"]["copper_violations"] >= 1

    # Local escape witness
    ew = rf_and_escape.local_escape_witness(b, intent)
    assert ew["ics_checked"] == 1
    assert ew["pins_checked"] >= 5
    assert ew["elapsed_s"] < 1.0

    # Blocker attribution (--conflicts) & Law-P1 compliance
    conf = rf_and_escape.audit_conflicts(b, intent)
    assert any(c["blocker_ref"] == "TP1" and c["victim_ref"] == "U1" for c in conf["conflicts"])
    for c in conf["conflicts"]:
        act_str = json.dumps(c["suggested_action"])
        assert "x_mm" not in act_str and "y_mm" not in act_str
    assert any(set(s["swap_pins"]) == {"2", "3"} for s in conf["pin_swap_suggestions"])

    # Pro Score v2 recorded alongside unchanged Pro Score v1
    ev = score.evaluate(b, intent=intent, include_escape_witness=True)
    assert ev["pro_score"]["version"] == 1
    assert ev["pro_score_v2"]["version"] == 2
    assert ev["pro_score_v2"]["score"] is not None
    assert ev["pro_score_v2"]["components"]["chain_monotonicity"] < 100.0


def test_height_zones_and_auto_bga_backside():
    # 1. Height zones: tall 8mm cap C_TALL blocked inside 2mm zone [0..12, 0..12], short 0.5mm C_LOW allowed
    c_tall = Footprint("C1", "470uF", "Capacitor_SMD:CP_8mm", 5.0, 5.0, 0.0, "F", False,
                       [Pad("1", "VCC", (-1.0, 0.0), (0.8, 0.8)), Pad("2", "GND", (1.0, 0.0), (0.8, 0.8))], _cy(3.0, 3.0))
    c_low = Footprint("C2", "100nF", "Capacitor_SMD:C_0402", 6.0, 9.0, 0.0, "F", False,
                      [Pad("1", "VCC", (-0.5, 0.0), (0.5, 0.5)), Pad("2", "GND", (0.5, 0.0), (0.5, 0.5))], _cy(1.4, 0.8))
    b = derive(Board(
        name="height_zone_unit",
        outline=[Outline([(0.0, 0.0), (30.0, 0.0), (30.0, 20.0), (0.0, 20.0)])],
        footprints=[c_tall, c_low],
        nets=[Net("VCC", "Default", 2), Net("GND", "Default", 2)],
        source={"sha256": "3" * 64},
    ))
    intent = {
        "schema": "electronics-ai/design_intent",
        "schema_version": 1,
        "board": {"name": b.name, "sha256": "3" * 64},
        "parts": {
            "C1": {"role": model.claim("bulk_cap", "user", 1.0, confirmed=True),
                   "height_mm": model.claim(8.0, "datasheet", 1.0, ref="cap.pdf p1", confirmed=True)},
            "C2": {"role": model.claim("decap", "user", 1.0, confirmed=True),
                   "height_mm": model.claim(0.5, "datasheet", 1.0, ref="cap.pdf p1", confirmed=True)},
        },
        "height_zones": [
            model.claim({"name": "low_lid", "side": "F", "max_height_mm": 2.0,
                         "polygon": [[0.0, 0.0], [12.0, 0.0], [12.0, 12.0], [0.0, 12.0]]},
                        "user", 1.0, confirmed=True),
        ],
    }
    # Legality audit catches C1 (8mm > 2mm) inside low_lid, does NOT flag C2 (0.5mm <= 2mm)
    findings = legality.check(b, intent=intent)
    hz_refs = [f.refs[0] for f in findings if f.kind == "height_zone"]
    assert hz_refs == ["C1"]

    # Rust core legalizer moves C1 outside the 2mm zone while keeping C2 legal
    pb = problem.build(b, intent=intent, floorplan=True)
    core = problem.rust_problem(pb)
    failed = core.legalize(0.5, 25.0, [])
    assert failed == []
    placed = problem.apply(pb, core.positions())
    assert [f for f in legality.check(placed, intent=intent) if f.kind == "height_zone"] == []

    # 2. Safe opt-in auto_bga_backside: 5x5 BGA U1 (0.8 mm pitch) on F + decap C_BGA -> moved to B with via keepouts
    bga_pads = []
    pnum = 1
    for ri in range(5):
        for ci in range(5):
            net_n = "VCC" if (ri == 2 and ci == 2) else ("GND" if (ri == 2 and ci == 3) else f"SIG_{pnum}")
            bga_pads.append(Pad(str(pnum), net_n, ((ci - 2) * 0.8, (ri - 2) * 0.8), (0.35, 0.35)))
            pnum += 1
    u_bga = Footprint("U1", "BGA25", "Package_BGA:BGA-25_5x5", 15.0, 10.0, 0.0, "F", True, bga_pads, _cy(5.0, 5.0))
    c_bga = Footprint("C1", "100nF", "Capacitor_SMD:C_0402", 22.0, 10.0, 0.0, "F", False,
                      [Pad("1", "VCC", (-0.5, 0.0), (0.5, 0.5)), Pad("2", "GND", (0.5, 0.0), (0.5, 0.5))], _cy(1.4, 0.8))
    b_bga = derive(Board(
        name="bga_backside_unit",
        outline=[Outline([(0.0, 0.0), (30.0, 0.0), (30.0, 20.0), (0.0, 20.0)])],
        footprints=[u_bga, c_bga],
        nets=[Net("VCC", "Default", 2), Net("GND", "Default", 2), *[Net(f"SIG_{k}", "Default", 1) for k in range(1, 26) if k not in (13, 14)]],
        source={"sha256": "4" * 64},
    ))
    i_bga = {
        "schema": "electronics-ai/design_intent",
        "schema_version": 1,
        "board": {"name": b_bga.name, "sha256": "4" * 64},
        "parts": {
            "U1": {"role": model.claim("ic", "user", 1.0, confirmed=True)},
            "C1": {"role": model.claim("decap", "user", 1.0, confirmed=True),
                   "target": model.claim({"ref": "U1", "net": "VCC"}, "user", 1.0, confirmed=True)},
        },
    }
    pb_bga = problem.build(b_bga, side_policy="auto_bga_backside", intent=i_bga, floorplan=True)
    assert pb_bga.sides["C1"] == "B", "auto_bga_backside must place BGA decap on opposite side B"
    b_obs = [obs for obs in pb_bga.side_obstacles if obs[4] == 1]
    assert len(b_obs) >= 16, f"expected BGA dogbone via keepouts on B.Cu, got {len(b_obs)}"

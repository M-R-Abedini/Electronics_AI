# SPDX-License-Identifier: MIT
"""General-purpose engine wave tests (Gates G1-G6, anti-overfitting & cross-board verification)."""

from __future__ import annotations

from eda_agent.placer.eval import metrics, score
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
    StackupLayer,
    derive,
    infer_layer_roles,
)
from eda_agent.placer.route import dsn, s6a


def _make_4l_split_power_board() -> Board:
    """Generic 4L Sig/GND/PWR/Sig board with split power rails (12V + 5V + 3V3) on In2.Cu."""
    layers = [
        CopperLayer("F.Cu", "F.Cu", 0, "signal"),
        CopperLayer("In1.Cu", "In1.Cu", 1, "power"),
        CopperLayer("In2.Cu", "In2.Cu", 2, "power"),
        CopperLayer("B.Cu", "B.Cu", 3, "signal"),
    ]
    u1 = Footprint(
        "U1", "IC", "SOIC-8", 20.0, 20.0, 0.0, "F",
        pads=[
            Pad("1", "ANA_SIG", (-2.0, -1.0), (0.6, 1.2), layers=("F.Cu",)),
            Pad("2", "CLK_FAST", (-2.0, 1.0), (0.6, 1.2), layers=("F.Cu",)),
            Pad("3", "GND", (2.0, -1.0), (0.6, 1.2), layers=("F.Cu",)),
            Pad("4", "+5V", (2.0, 1.0), (0.6, 1.2), layers=("F.Cu",)),
        ],
        courtyard=Courtyard("file", [[(-3.0, -2.5), (3.0, -2.5), (3.0, 2.5), (-3.0, 2.5)]]),
        uuid="u-U1",
    )
    c1 = Footprint(
        "C1", "47uF", "CP_Radial", 35.0, 20.0, 0.0, "F",
        pads=[
            Pad("1", "ANA_SIG", (-1.25, 0.0), (1.7, 1.7), shape="rect", kind="thru_hole",
                drill=(0.8, 0.8), layers=("*.Cu",)),
            Pad("2", "GND", (1.25, 0.0), (1.7, 1.7), shape="circle", kind="thru_hole",
                drill=(0.8, 0.8), layers=("*.Cu",)),
        ],
        courtyard=Courtyard("file", [[(-3.5, -3.5), (3.5, -3.5), (3.5, 3.5), (-3.5, 3.5)]]),
        uuid="u-C1",
    )
    b = Board(
        name="generic_4l",
        footprints=[u1, c1],
        outline=[Outline([(0.0, 0.0), (80.0, 0.0), (80.0, 60.0), (0.0, 60.0)])],
        board_area_mm2=4800.0,
        copper_layers=layers,
        netclasses=[NetClass("Default", 0.2, 0.2, 0.6, 0.3)],
        nets=[
            Net("GND", "Default", 2),
            Net("+12V", "Default", 1),
            Net("+5V", "Default", 1),
            Net("+3V3", "Default", 1),
            Net("ANA_SIG", "Default", 2),
            Net("CLK_FAST", "Default", 1),
        ],
        zones=[
            {"uuid": "z-gnd", "net": "GND", "layers": ["In1.Cu"], "filled": True,
             "filled_area_mm2": {"In1.Cu": 4400.0},
             "outline": [[(1.0, 1.0), (79.0, 1.0), (79.0, 59.0), (1.0, 59.0)]]},
            # Split power plane: 55% +12V, 25% +5V, 12% +3V3 -> single top share = 60% < 80%,
            # but combined pwr_share = 100% >= 80%!
            {"uuid": "z-12v", "net": "+12V", "layers": ["In2.Cu"], "filled": True,
             "filled_area_mm2": {"In2.Cu": 2640.0},
             "outline": [[(1.0, 1.0), (45.0, 1.0), (45.0, 59.0), (1.0, 59.0)]]},
            {"uuid": "z-5v", "net": "+5V", "layers": ["In2.Cu"], "filled": True,
             "filled_area_mm2": {"In2.Cu": 1200.0},
             "outline": [[(46.0, 1.0), (66.0, 1.0), (66.0, 59.0), (46.0, 59.0)]]},
            {"uuid": "z-3v3", "net": "+3V3", "layers": ["In2.Cu"], "filled": True,
             "filled_area_mm2": {"In2.Cu": 576.0},
             "outline": [[(67.0, 1.0), (79.0, 1.0), (79.0, 59.0), (67.0, 59.0)]]},
        ],
        zone_fill_by_layer_mm2={
            "In1.Cu": {"GND": 4400.0},
            "In2.Cu": {"+12V": 2640.0, "+5V": 1200.0, "+3V3": 576.0},
        },
        stackup=Stackup("complete", [StackupLayer(l.name, "copper") for l in layers], []),
        rules={"min_clearance": 0.2, "min_track_width": 0.2},
    )
    derive(b)
    return b


def test_wave0_split_power_plane_inferred_as_plane():
    b = _make_4l_split_power_board()
    roles = {r.layer: r for r in infer_layer_roles(b)}
    assert roles["In1.Cu"].role == "plane"
    assert roles["In2.Cu"].role == "plane"
    assert set(roles["In2.Cu"].nets) == {"+12V", "+5V", "+3V3"}


def test_wave0_restrict_fast_net_layers_4l_class_scope_and_sensitive_analog():
    b = _make_4l_split_power_board()
    sample_dsn = (
        "(pcb generic_4l\n  (resolution um 10)\n  (unit um)\n"
        "  (structure (layer F.Cu (type signal)) (layer B.Cu (type signal)))\n"
        "  (network\n"
        "    (net ANA_SIG (pins U1-1 C1-1))\n"
        "    (net CLK_FAST (pins U1-2))\n"
        "    (net GND (pins U1-3 C1-2))\n"
        "    (class kicad_default ANA_SIG CLK_FAST GND\n"
        "      (circuit (use_via via0))\n"
        "      (rule (width 200) (clearance 200))\n"
        "    )\n"
        "  )\n  (wiring)\n)\n"
    )
    intent = {
        "diff_pairs": [],
        "nets": {
            "ANA_SIG": {"class": {"value": "SENSITIVE_ANALOG"}},
            "CLK_FAST": {"class": {"value": "CLOCK"}},
        },
    }
    out_dsn, applied = dsn.restrict_fast_net_layers(sample_dsn, b, intent)
    assert applied == ["ANA_SIG", "CLK_FAST"]
    # Enforced at (class ...) scope (Freerouting v2.6 requirement), NOT ignored (net ...) scope!
    assert "(class kicad_default__gnd_adj" in out_dsn
    assert "(use_layer F.Cu)" in out_dsn

    # exclude_nets allows congestion fallback for a single congested net while keeping others locked
    out_ex, applied_ex = dsn.restrict_fast_net_layers(sample_dsn, b, intent, exclude_nets={"CLK_FAST"})
    assert applied_ex == ["ANA_SIG"]
    assert "CLK_FAST" not in out_ex.split("kicad_default__gnd_adj", 1)[1].split("\n", 1)[0]

    # mode="off" disables cleanly
    out_off, applied_off = dsn.restrict_fast_net_layers(sample_dsn, b, intent, mode="off")
    assert applied_off == []
    assert out_off == sample_dsn


def test_wave0_board_utilization_in_evaluate():
    b = _make_4l_split_power_board()
    ev = score.evaluate(b)
    util = ev["metrics"]["utilization"]
    assert util["available"] is True
    assert util == metrics.board_utilization(b)
    assert util["can_compact"] is True


def test_wave0_orthogonalize_square_pth_exits():
    b = _make_4l_split_power_board()
    # C1.1 is a square PTH pad at (33.75, 20.0); diagonal exit to (35.0, 21.25) must split orthogonally
    diag = [{"net": "ANA_SIG", "layer": "F.Cu", "width": 0.25, "points": [(33.75, 20.0), (35.0, 21.25)]}]
    ortho = s6a._orthogonalize_square_pth_exits(b, diag)
    assert len(ortho) == 2
    for seg in ortho:
        (x0, y0), (x1, y1) = seg["points"]
        assert abs(x1 - x0) < 1e-6 or abs(y1 - y0) < 1e-6
    # Because C1.2 (GND) sits at (36.25, 20.0), vertical-first elbow (33.75, 21.25) is farther than (35.0, 20.0)
    assert ortho[0]["points"][1] == (33.75, 21.25)


def test_wave3_rust_soft_tunnel_rail_snap_and_edge_rails_arrays():
    from eda_agent.placer.intent import model
    from eda_agent.placer.place import mechanical, pipeline, problem, rigid

    sq = [(-1.5, -1.0), (1.5, -1.0), (1.5, 1.0), (-1.5, 1.0)]
    fps = [
        Footprint("J1", "Conn", "PinHeader_1x04", 15.0, 8.0, 0.0, "F",
                  pads=[Pad("1", "N1", (0.0, 0.0), (1.5, 1.5), kind="thru_hole", drill=(1.0, 1.0), layers=("*.Cu",))],
                  courtyard=Courtyard("file", [[(-5.0, -1.5), (5.0, -1.5), (5.0, 1.5), (-5.0, 1.5)]]), uuid="u-J1"),
        Footprint("J2", "Conn", "PinHeader_1x04", 45.0, 12.0, 0.0, "F",
                  pads=[Pad("1", "N2", (0.0, 0.0), (1.5, 1.5), kind="thru_hole", drill=(1.0, 1.0), layers=("*.Cu",))],
                  courtyard=Courtyard("file", [[(-5.0, -1.5), (5.0, -1.5), (5.0, 1.5), (-5.0, 1.5)]]), uuid="u-J2"),
        Footprint("D1", "LED", "LED_0805", 20.0, 25.0, 0.0, "F",
                  pads=[Pad("1", "N1", (-0.8, 0.0), (0.8, 1.0), layers=("F.Cu",)),
                        Pad("2", "L1", (0.8, 0.0), (0.8, 1.0), layers=("F.Cu",))],
                  courtyard=Courtyard("file", [sq]), uuid="u-D1"),
        Footprint("D2", "LED", "LED_0805", 40.0, 35.0, 0.0, "F",
                  pads=[Pad("1", "N2", (-0.8, 0.0), (0.8, 1.0), layers=("F.Cu",)),
                        Pad("2", "L2", (0.8, 0.0), (0.8, 1.0), layers=("F.Cu",))],
                  courtyard=Courtyard("file", [sq]), uuid="u-D2"),
        Footprint("R1", "680R", "R_0805", 50.0, 20.0, 0.0, "F",
                  pads=[Pad("1", "L1", (-0.8, 0.0), (0.8, 1.0), layers=("F.Cu",)),
                        Pad("2", "GND", (0.8, 0.0), (0.8, 1.0), layers=("F.Cu",))],
                  courtyard=Courtyard("file", [sq]), uuid="u-R1"),
        Footprint("R2", "680R", "R_0805", 55.0, 20.0, 0.0, "F",
                  pads=[Pad("1", "L2", (-0.8, 0.0), (0.8, 1.0), layers=("F.Cu",)),
                        Pad("2", "GND", (0.8, 0.0), (0.8, 1.0), layers=("F.Cu",))],
                  courtyard=Courtyard("file", [sq]), uuid="u-R2"),
    ]
    # Add 4 more passives so movable >= 8 exercises soft_overlap_phase + rail_snap_pass
    for k in range(3, 7):
        fps.append(
            Footprint(f"R{k}", "10k", "R_0805", 10.0 + k * 5.0, 40.0 + (k % 2) * 0.12, 0.0, "F",
                      pads=[Pad("1", "N1", (-0.8, 0.0), (0.8, 1.0), layers=("F.Cu",)),
                            Pad("2", "GND", (0.8, 0.0), (0.8, 1.0), layers=("F.Cu",))],
                      courtyard=Courtyard("file", [sq]), uuid=f"u-R{k}")
        )
    b = Board(
        name="wave3_test",
        footprints=fps,
        outline=[Outline([(0.0, 0.0), (70.0, 0.0), (70.0, 50.0), (0.0, 50.0)])],
        board_area_mm2=3500.0,
        copper_layers=[CopperLayer("F.Cu", "F.Cu", 0, "signal"), CopperLayer("B.Cu", "B.Cu", 1, "signal")],
        netclasses=[NetClass("Default", 0.2, 0.2, 0.6, 0.3)],
        nets=[Net("GND", "Default", 6), Net("N1", "Default", 5), Net("N2", "Default", 2),
              Net("L1", "Default", 2), Net("L2", "Default", 2)],
    )
    derive(b)
    intent = {
        "schema": model.SCHEMA,
        "schema_version": model.SCHEMA_VERSION,
        "board": {"name": "wave3_test", "sha256": "0" * 64},
        "parts": {fp.ref: {"role": model.claim("connector" if fp.ref.startswith("J") else "led" if fp.ref.startswith("D") else "signal_passive", "user", 1.0, confirmed=True)} for fp in fps},
        "edge_rails": [
            model.claim({"name": "top_headers", "edge": "top", "refs": ["J1", "J2"], "inset_mm": 2.8, "collinear": True},
                        "user", 1.0, confirmed=True),
        ],
        "arrays": [
            model.claim({"name": "led_bank", "kind": "column", "refs": ["D1", "D2"], "paired_refs": ["R1", "R2"],
                         "pitch_mm": 2.65, "pair_pitch_mm": 4.2}, "user", 1.0, confirmed=True),
        ],
    }

    # 1. mechanical.anchor places J1 and J2 collinearly along top edge (delta_y == 0.0)
    anchored, anchors = mechanical.anchor(b, intent)
    assert abs(anchored.fp("J1").y - anchored.fp("J2").y) < 1e-4
    assert anchored.fp("J1").y <= 3.5
    assert any(a["mode"] == "edge_rail" for a in anchors)

    # 2. rigid.compile_array_macros compiles led_bank into one 4-part rigid Macro
    pb = problem.build(anchored, intent=intent)
    arr_macros = rigid.compile_array_macros(pb, intent)
    assert len(arr_macros) == 1
    macro = next(iter(arr_macros.values()))
    assert len(macro.parts) == 4

    # 3. Full solve with soft_overlap_phase=True keeps J1/J2 collinear, led_bank exact pitch, and 0 legality violations!
    placed, info = pipeline.solve(b, side_policy="top_only", mode="sa_only", seed=0, intent=intent, floorplan=False)
    assert info["strict_violations"] == 0
    assert abs(placed.fp("J1").y - placed.fp("J2").y) < 1e-4
    # Distance between D1 and D2 must equal 2.65 mm (invariant under 90-deg macro rotation!)
    import math
    d_led = math.dist(placed.fp("D1").position, placed.fp("D2").position)
    d_pair = math.dist(placed.fp("D1").position, placed.fp("R1").position)
    assert abs(d_led - 2.65) < 0.02
    assert abs(d_pair - 4.2) < 0.02


def test_wave4_s6b_multi_domain_planes_net_tie_holes_and_opt_in_compact_outline():
    from eda_agent.placer.intent import model
    from eda_agent.placer.place import mechanical
    from eda_agent.placer.route import s6b

    layers = [
        CopperLayer("F.Cu", "F.Cu", 0, "signal"),
        CopperLayer("In1.Cu", "In1.Cu", 1, "power"),
        CopperLayer("In2.Cu", "In2.Cu", 2, "power"),
        CopperLayer("B.Cu", "B.Cu", 3, "signal"),
    ]
    sq = [(-2.0, -2.0), (2.0, -2.0), (2.0, 2.0), (-2.0, 2.0)]
    fps = [
        Footprint("U1", "AFE", "SOIC-8", 20.0, 30.0, 0.0, "F",
                  pads=[Pad("1", "AGND", (-1.0, 0.0), (0.6, 1.0), layers=("F.Cu",)),
                        Pad("2", "AGND", (-1.0, 1.0), (0.6, 1.0), layers=("F.Cu",)),
                        Pad("3", "+5V", (1.0, 0.0), (0.6, 1.0), layers=("F.Cu",)),
                        Pad("4", "+5V", (1.0, 1.0), (0.6, 1.0), layers=("F.Cu",))],
                  courtyard=Courtyard("file", [sq]), uuid="u-U1"),
        Footprint("Q1", "FET", "D2PAK", 75.0, 30.0, 0.0, "F",
                  pads=[Pad("1", "PGND", (-1.0, 0.0), (1.0, 1.5), layers=("F.Cu",)),
                        Pad("2", "PGND", (-1.0, 1.0), (1.0, 1.5), layers=("F.Cu",)),
                        Pad("3", "+12V", (1.0, 0.0), (1.0, 1.5), layers=("F.Cu",)),
                        Pad("4", "+12V", (1.0, 1.0), (1.0, 1.5), layers=("F.Cu",))],
                  courtyard=Courtyard("file", [sq]), uuid="u-Q1"),
        Footprint("NT1", "NetTie", "NetTie:NetTie-2_SMD_Pad0.5mm", 45.0, 30.0, 0.0, "F",
                  pads=[Pad("1", "AGND", (-0.5, 0.0), (0.5, 0.5), layers=("F.Cu",)),
                        Pad("2", "PGND", (0.5, 0.0), (0.5, 0.5), layers=("F.Cu",))],
                  courtyard=Courtyard("file", [[(-1, -1), (1, -1), (1, 1), (-1, 1)]]), uuid="u-NT1"),
        Footprint("H1", "M3", "MountingHole_3.2mm_M3", 4.0, 4.0, 0.0, "F",
                  pads=[Pad("1", "", (0.0, 0.0), (3.2, 3.2), kind="np_thru_hole", drill=(3.2, 3.2), layers=("*.Cu",))],
                  courtyard=Courtyard("file", [[(-3, -3), (3, -3), (3, 3), (-3, 3)]]), uuid="u-H1"),
    ]
    b = Board(
        name="multi_domain_4l",
        footprints=fps,
        outline=[Outline([(0.0, 0.0), (100.0, 0.0), (100.0, 60.0), (0.0, 60.0)])],
        board_area_mm2=6000.0,
        copper_layers=layers,
        netclasses=[NetClass("Default", 0.2, 0.2, 0.6, 0.3)],
        nets=[Net("AGND", "Default", 3), Net("PGND", "Default", 3),
              Net("+5V", "Default", 2), Net("+12V", "Default", 2)],
        stackup=Stackup("complete", [StackupLayer(l.name, "copper") for l in layers], []),
        rules={"min_clearance": 0.2, "copper_edge_clearance": 0.3},
    )
    derive(b)

    # 1. Default stackup_policy="locked" NEVER synthesizes zones
    locked = s6b.propose_planes(b, stackup_policy="locked")
    assert locked["applied"] is False

    # 2. stackup_policy="propose" partitions In1.Cu (AGND|PGND) & In2.Cu (+5V|+12V), detects NT1 & H1 keepout
    prop = s6b.propose_planes(b, stackup_policy="propose")
    assert prop["applied"] is True
    in1_nets = {z["net"] for z in prop["zones"] if z["layers"] == ["In1.Cu"]}
    in2_nets = {z["net"] for z in prop["zones"] if z["layers"] == ["In2.Cu"]}
    assert in1_nets == {"AGND", "PGND"}
    assert in2_nets == {"+5V", "+12V"}
    assert len(prop["net_ties"]) == 1 and prop["net_ties"][0]["ref"] == "NT1"
    assert len(prop["mounting_hole_keepouts"]) == 1
    assert prop["mounting_hole_keepouts"][0]["radius_mm"] > 2.9  # 1.6 + 1.3 mm

    # 3. Opt-in compact_outline shrinks under-utilized board while blocking if a preserved edge part falls outside
    comp, info = mechanical.compact_outline(b)
    assert info["applied"] is True
    assert comp.board_area_mm2 < b.board_area_mm2

    blocked_intent = {
        "mechanical": {
            "Q1": model.claim({"mode": "preserve"}, "user", 1.0, confirmed=True),
        }
    }
    b.fp("Q1").x = 96.0
    _comp2, info2 = mechanical.compact_outline(b, intent=blocked_intent)
    assert info2["applied"] is False
    assert "blocked_by_preserved:Q1" in info2["reason"]



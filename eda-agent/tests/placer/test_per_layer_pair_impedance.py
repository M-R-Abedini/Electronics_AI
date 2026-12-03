# SPDX-License-Identifier: MIT
"""Phase 2 Gate 1: Per-layer microstrip/stripline PairRule impedance, target_zdiff/z0 schema, and net_layer_rules."""

from __future__ import annotations

from eda_agent.placer import impedance
from eda_agent.placer.intent import model, validate
from eda_agent.placer.ir import (
    Board,
    CopperLayer,
    Courtyard,
    Footprint,
    LayerRole,
    Net,
    NetClass,
    Outline,
    Pad,
    Stackup,
    StackupLayer,
    derive,
)
from eda_agent.placer.route import pairs


def _cy(w: float, h: float) -> Courtyard:
    return Courtyard("file", [[(-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2)]])


def _make_6l_stackup_board() -> Board:
    # 6-layer stackup: F.Cu (sig) / In1.Cu (GND) / In2.Cu (sig stripline) / In3.Cu (GND) / In4.Cu (sig) / B.Cu (sig)
    u1 = Footprint(
        "U1", "TX", "Package_QFN:QFN-8", 6.0, 12.0, 0.0, "F", True,
        [
            Pad("1", "LVDS_P", (1.5, -0.5), (0.4, 0.4)),
            Pad("2", "LVDS_N", (1.5, 0.5), (0.4, 0.4)),
            Pad("3", "RF_50", (1.5, 2.0), (0.4, 0.4)),
            Pad("4", "GND", (-1.5, 0.0), (0.6, 0.6)),
        ],
        _cy(4.0, 5.0),
    )
    u2 = Footprint(
        "U2", "RX", "Package_QFN:QFN-8", 24.0, 12.0, 0.0, "F", True,
        [
            Pad("1", "LVDS_P", (-1.5, -0.5), (0.4, 0.4)),
            Pad("2", "LVDS_N", (-1.5, 0.5), (0.4, 0.4)),
            Pad("3", "RF_50", (-1.5, 2.0), (0.4, 0.4)),
            Pad("4", "GND", (1.5, 0.0), (0.6, 0.6)),
        ],
        _cy(4.0, 5.0),
    )
    stackup = Stackup(
        source="file",
        layers=[
            StackupLayer("F.Cu", "copper", 0.035),
            StackupLayer("dielectric 1", "prepreg", 0.18, epsilon_r=4.2),
            StackupLayer("In1.Cu", "copper", 0.035),
            StackupLayer("dielectric 2", "core", 0.20, epsilon_r=4.4),
            StackupLayer("In2.Cu", "copper", 0.035),
            StackupLayer("dielectric 3", "prepreg", 0.20, epsilon_r=4.4),
            StackupLayer("In3.Cu", "copper", 0.035),
            StackupLayer("dielectric 4", "core", 0.20, epsilon_r=4.4),
            StackupLayer("In4.Cu", "copper", 0.035),
            StackupLayer("dielectric 5", "prepreg", 0.18, epsilon_r=4.2),
            StackupLayer("B.Cu", "copper", 0.035),
        ],
        roles=[
            LayerRole("F.Cu", "signal"),
            LayerRole("In1.Cu", "plane", net="GND", nets=["GND"]),
            LayerRole("In2.Cu", "signal"),
            LayerRole("In3.Cu", "plane", net="GND", nets=["GND"]),
            LayerRole("In4.Cu", "signal"),
            LayerRole("B.Cu", "signal"),
        ],
    )
    b = Board(
        name="p2_6l_impedance",
        outline=[Outline([(0.0, 0.0), (32.0, 0.0), (32.0, 24.0), (0.0, 24.0)])],
        board_area_mm2=32.0 * 24.0,
        copper_layers=[
            CopperLayer("F.Cu", "F.Cu", 0),
            CopperLayer("In1.Cu", "In1.Cu", 1),
            CopperLayer("In2.Cu", "In2.Cu", 2),
            CopperLayer("In3.Cu", "In3.Cu", 3),
            CopperLayer("In4.Cu", "In4.Cu", 4),
            CopperLayer("B.Cu", "B.Cu", 5),
        ],
        footprints=[u1, u2],
        nets=[
            Net("LVDS_P", "Default", 2),
            Net("LVDS_N", "Default", 2),
            Net("RF_50", "Default", 2),
            Net("GND", "Default", 2),
        ],
        netclasses=[NetClass("Default", clearance=0.15, track_width=0.15, via_diameter=0.45, via_drill=0.25)],
        zones=[
            {
                "uuid": "gnd-in1",
                "net": "GND",
                "layers": ["In1.Cu"],
                "outline": [(0.2, 0.2), (31.8, 0.2), (31.8, 23.8), (0.2, 23.8)],
                "outline_area_mm2": 740.0,
            },
            {
                "uuid": "gnd-in3",
                "net": "GND",
                "layers": ["In3.Cu"],
                "outline": [(0.2, 0.2), (31.8, 0.2), (31.8, 23.8), (0.2, 23.8)],
                "outline_area_mm2": 740.0,
            },
        ],
        zone_fill_by_layer_mm2={"In1.Cu": {"GND": 740.0}, "In3.Cu": {"GND": 740.0}},
        stackup=stackup,
        rules={"min_track_width": 0.09, "min_clearance": 0.125, "hole_to_hole": 0.25},
        source={"sha256": "a" * 64},
    )
    return derive(b)


def test_schema_accepts_target_zdiff_z0_and_bus_groups():
    board = _make_6l_stackup_board()
    intent = {
        "schema": "electronics-ai/design_intent",
        "schema_version": 1,
        "board": {"name": board.name, "sha256": "a" * 64},
        "parts": {
            "U1": {"role": model.claim("ic", "user", 1.0, confirmed=True)},
            "U2": {"role": model.claim("ic", "user", 1.0, confirmed=True)},
        },
        "nets": {
            "RF_50": {
                "class": model.claim("RF", "user", 1.0, confirmed=True),
                "target_z0_ohm": model.claim(50.0, "datasheet", 1.0, ref="rf.pdf p4", confirmed=True),
            },
        },
        "diff_pairs": [
            model.claim(
                {"positive": "LVDS_P", "negative": "LVDS_N", "kind": "lvds",
                 "target_zdiff_ohm": 100.0, "max_skew_mm": 0.10, "bus_group": "lvds_bus"},
                "user", 1.0, confirmed=True,
            ),
        ],
        "bus_groups": [
            model.claim(
                {"name": "lvds_bus", "nets": ["LVDS_N", "LVDS_P"], "kind": "lvds", "max_skew_mm": 0.25},
                "user", 1.0, confirmed=True,
            ),
        ],
    }
    res = validate.validate(intent, board)
    assert res["valid"], res["errors"]
    canon = model.canonical(intent)
    assert canon["bus_groups"][0]["value"]["nets"] == ["LVDS_N", "LVDS_P"]


def test_per_layer_pair_rule_solves_microstrip_and_stripline_differently():
    board = _make_6l_stackup_board()
    intent = {
        "schema": "electronics-ai/design_intent",
        "schema_version": 1,
        "board": {"name": board.name, "sha256": "a" * 64},
        "parts": {
            "U1": {"role": model.claim("ic", "user", 1.0, confirmed=True)},
            "U2": {"role": model.claim("ic", "user", 1.0, confirmed=True)},
        },
        "diff_pairs": [
            model.claim(
                {"positive": "LVDS_P", "negative": "LVDS_N", "kind": "lvds", "target_zdiff_ohm": 100.0},
                "user", 1.0, confirmed=True,
            ),
        ],
    }
    rule = pairs.rule_for(board, "LVDS_P", intent=intent)
    assert rule.target_zdiff_ohm == 100.0
    assert "F.Cu" in rule.layer_rules and "In2.Cu" in rule.layer_rules
    w_outer = rule.width_for("F.Cu")
    w_inner = rule.width_for("In2.Cu")
    # Stripline (two reference planes) has higher capacitance per unit length -> narrower trace for same 100 ohm Zdiff!
    assert w_inner < w_outer, f"expected stripline width ({w_inner}) < microstrip width ({w_outer})"

    # Single-ended 50 ohm RF width check (microstrip vs stripline)
    rf_outer = impedance.single_ended_width_from_stackup(board, "F.Cu", target_z0=50.0, min_width_mm=0.09)
    rf_inner = impedance.single_ended_width_from_stackup(board, "In2.Cu", target_z0=50.0, min_width_mm=0.09)
    assert rf_outer is not None and rf_inner is not None
    assert rf_inner < rf_outer, f"expected 50-ohm stripline ({rf_inner}) < microstrip ({rf_outer})"


def test_pair_routing_respects_net_layer_rules_and_inner_stripline_width():
    board = _make_6l_stackup_board()
    intent = {
        "schema": "electronics-ai/design_intent",
        "schema_version": 1,
        "board": {"name": board.name, "sha256": "a" * 64},
        "parts": {
            "U1": {"role": model.claim("ic", "user", 1.0, confirmed=True)},
            "U2": {"role": model.claim("ic", "user", 1.0, confirmed=True)},
        },
        "diff_pairs": [
            model.claim(
                {"positive": "LVDS_P", "negative": "LVDS_N", "kind": "lvds", "target_zdiff_ohm": 100.0},
                "user", 1.0, confirmed=True,
            ),
        ],
        "net_layer_rules": [
            model.claim({"net": "LVDS_P", "allowed_layers": ["F.Cu", "In2.Cu"], "min_width_mm": 0.11}, "user", 1.0, confirmed=True),
            model.claim({"net": "LVDS_N", "allowed_layers": ["F.Cu", "In2.Cu"], "min_width_mm": 0.11}, "user", 1.0, confirmed=True),
        ],
    }
    rule = pairs.rule_for(board, "LVDS_P", intent=intent, neg_net="LVDS_N")
    assert rule.allowed_layers == ("F.Cu", "In2.Cu")
    assert rule.width_for("In2.Cu") >= 0.11
    routed = pairs.route_pair(board, "LVDS_P", "LVDS_N", rule)
    assert routed.failed is None, routed.failed
    assert routed.tracks
    for t in routed.tracks:
        assert t["layer"] in {"F.Cu", "In2.Cu"}, f"track violated net_layer_rules: {t['layer']}"
        assert abs(t["width"] - rule.width_for(t["layer"])) < 1e-4


def test_pair_forced_to_inner_stripline_uses_stripline_width_and_vias():
    board = _make_6l_stackup_board()
    intent = {
        "schema": "electronics-ai/design_intent",
        "schema_version": 1,
        "board": {"name": board.name, "sha256": "a" * 64},
        "parts": {
            "U1": {"role": model.claim("ic", "user", 1.0, confirmed=True)},
            "U2": {"role": model.claim("ic", "user", 1.0, confirmed=True)},
        },
        "diff_pairs": [
            model.claim(
                {"positive": "LVDS_P", "negative": "LVDS_N", "kind": "lvds", "target_zdiff_ohm": 100.0},
                "user", 1.0, confirmed=True,
            ),
        ],
        "net_layer_rules": [
            model.claim({"net": "LVDS_P", "allowed_layers": ["In2.Cu"]}, "user", 1.0, confirmed=True),
            model.claim({"net": "LVDS_N", "allowed_layers": ["In2.Cu"]}, "user", 1.0, confirmed=True),
        ],
    }
    full_rule = pairs.rule_for(board, "LVDS_P", intent={**intent, "net_layer_rules": []})
    inner_rule = pairs.rule_for(board, "LVDS_P", intent=intent, neg_net="LVDS_N")
    assert inner_rule.allowed_layers == ("In2.Cu",)
    assert "In2.Cu" in inner_rule.layer_rules
    assert inner_rule.width_for("In2.Cu") < full_rule.width_for("F.Cu")

    routed = pairs.route_pair(board, "LVDS_P", "LVDS_N", inner_rule)
    assert routed.failed is None, routed.failed
    assert routed.segments and routed.segments[0]["coupled_layer"] == "In2.Cu"
    in2_tracks = [t for t in routed.tracks if t["layer"] == "In2.Cu"]
    assert in2_tracks, "expected coupled tracks on In2.Cu"
    for t in in2_tracks:
        assert abs(t["width"] - inner_rule.width_for("In2.Cu")) < 1e-4
    # Symmetric breakout vias from F.Cu pads into In2.Cu stripline
    pos_vias = [v for v in routed.vias if v["net"] == "LVDS_P"]
    neg_vias = [v for v in routed.vias if v["net"] == "LVDS_N"]
    assert len(pos_vias) == len(neg_vias) and len(pos_vias) >= 2

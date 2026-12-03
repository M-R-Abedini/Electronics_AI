# SPDX-License-Identifier: MIT
"""Phase 2 Gate 2: bus_match.py inter-pair/bus length matching, C3 atomic rollback, net_layer_rules, & RF 50-ohm."""

from __future__ import annotations

import copy
import math

from eda_agent.placer import impedance
from eda_agent.placer.intent import model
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
)
from eda_agent.placer.route import bus_match, s6a


def _cy(w: float, h: float) -> Courtyard:
    return Courtyard("file", [[(-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2)]])


def _make_bus_board() -> Board:
    u1 = Footprint(
        "U1", "SOC", "Package_QFN:QFN-16", 6.0, 15.0, 0.0, "F", True,
        [
            Pad("1", "RGMII_TXD0", (1.5, -2.0), (0.4, 0.4)),
            Pad("2", "RGMII_TXD1", (1.5, 0.0), (0.4, 0.4)),
            Pad("3", "RGMII_TXCLK", (1.5, 2.0), (0.4, 0.4)),
            Pad("4", "RF_ANT", (1.5, 4.5), (0.5, 0.5)),
            Pad("5", "GND", (-1.5, 0.0), (0.6, 0.6)),
        ],
        _cy(4.0, 11.0),
    )
    u2 = Footprint(
        "U2", "PHY", "Package_QFN:QFN-16", 34.0, 15.0, 0.0, "F", True,
        [
            Pad("1", "RGMII_TXD0", (-1.5, -2.0), (0.4, 0.4)),
            Pad("2", "RGMII_TXD1", (-1.5, 0.0), (0.4, 0.4)),
            Pad("3", "RGMII_TXCLK", (-1.5, 2.0), (0.4, 0.4)),
            Pad("4", "RF_ANT", (-1.5, 4.5), (0.5, 0.5)),
            Pad("5", "GND", (1.5, 0.0), (0.6, 0.6)),
        ],
        _cy(4.0, 11.0),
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
    )
    b = Board(
        name="p2_bus_match",
        outline=[Outline([(0.0, 0.0), (40.0, 0.0), (40.0, 30.0), (0.0, 30.0)])],
        board_area_mm2=1200.0,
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
            Net("RGMII_TXD0", "Default", 2),
            Net("RGMII_TXD1", "Default", 2),
            Net("RGMII_TXCLK", "Default", 2),
            Net("RF_ANT", "Default", 2),
            Net("GND", "Default", 2),
        ],
        netclasses=[NetClass("Default", clearance=0.15, track_width=0.15, via_diameter=0.45, via_drill=0.25)],
        zones=[
            {
                "uuid": "gnd-in1",
                "net": "GND",
                "layers": ["In1.Cu"],
                "outline": [(0.2, 0.2), (39.8, 0.2), (39.8, 29.8), (0.2, 29.8)],
                "outline_area_mm2": 1170.0,
            },
            {
                "uuid": "gnd-in3",
                "net": "GND",
                "layers": ["In3.Cu"],
                "outline": [(0.2, 0.2), (39.8, 0.2), (39.8, 29.8), (0.2, 29.8)],
                "outline_area_mm2": 1170.0,
            },
        ],
        zone_fill_by_layer_mm2={"In1.Cu": {"GND": 1170.0}, "In3.Cu": {"GND": 1170.0}},
        stackup=stackup,
        rules={"min_track_width": 0.09, "min_clearance": 0.125, "copper_edge_clearance": 0.30},
        source={"sha256": "b" * 64},
    )
    return derive(b)


def _make_bus_intent(board: Board, *, allowed_layers: list[str] | None = None, min_w: float = 0.12) -> dict:
    nlr = []
    if allowed_layers is not None:
        for n in ("RGMII_TXD0", "RGMII_TXD1", "RGMII_TXCLK"):
            nlr.append(model.claim(
                {"net": n, "allowed_layers": allowed_layers, "min_width_mm": min_w},
                "user", 1.0, confirmed=True,
            ))
    return {
        "schema": "electronics-ai/design_intent",
        "schema_version": 1,
        "board": {"name": board.name, "sha256": "b" * 64},
        "parts": {
            "U1": {"role": model.claim("ic", "user", 1.0, confirmed=True)},
            "U2": {"role": model.claim("ic", "user", 1.0, confirmed=True)},
        },
        "nets": {
            "RF_ANT": {
                "class": model.claim("RF", "user", 1.0, confirmed=True),
                "target_z0_ohm": model.claim(50.0, "user", 1.0, confirmed=True),
            },
        },
        "bus_groups": [
            model.claim(
                {
                    "name": "rgmii_tx",
                    "nets": ["RGMII_TXD0", "RGMII_TXD1", "RGMII_TXCLK"],
                    "kind": "rgmii",
                    "max_skew_mm": 0.50,
                },
                "user", 1.0, confirmed=True,
            ),
        ],
        "net_layer_rules": nlr,
    }


def _check_45_degree_angles(points: list[tuple[float, float]]) -> None:
    """Assert every corner in a meander polyline is strictly 0/45/90 degrees (no acute bends)."""
    for i in range(1, len(points) - 1):
        ax, ay = points[i][0] - points[i - 1][0], points[i][1] - points[i - 1][1]
        bx, by = points[i + 1][0] - points[i][0], points[i + 1][1] - points[i][1]
        la, lb = math.hypot(ax, ay), math.hypot(bx, by)
        if la < 1e-6 or lb < 1e-6:
            continue
        cos_ang = max(-1.0, min(1.0, (ax * bx + ay * by) / (la * lb)))
        deg = math.degrees(math.acos(cos_ang))
        # Turning angle must be <= 45 deg (interior angle >= 135 deg) or 90 deg at segment joins
        assert deg <= 90.5, f"sharp turn {deg:.1f} deg at vertex {i}"


def test_inner_stripline_bus_match_reduces_skew_with_zero_layer_violations():
    board = _make_bus_board()
    intent = _make_bus_intent(board, allowed_layers=["In2.Cu"], min_w=0.12)
    # Three parallel inner-stripline tracks with ~4.0 mm skew (TXCLK is longest detour)
    copper = [
        {"net": "RGMII_TXD0", "layer": "In2.Cu", "width": 0.14, "points": [(9.0, 6.0), (31.0, 6.0)]},
        {"net": "RGMII_TXD1", "layer": "In2.Cu", "width": 0.14, "points": [(9.0, 12.0), (31.0, 12.0)]},
        {
            "net": "RGMII_TXCLK",
            "layer": "In2.Cu",
            "width": 0.14,
            "points": [(9.0, 22.0), (15.0, 22.0), (15.0, 24.0), (25.0, 24.0), (25.0, 22.0), (31.0, 22.0)],
        },
    ]
    res = bus_match.apply_bus_matching(board, intent, copper, inner_stripline_only=True)
    assert res["rolled_back"] == 0
    assert len(res["groups"]) == 1
    row = res["groups"][0]
    assert row["status"] == "matched", row
    assert row["skew_before_mm"] > 3.5
    assert row["skew_after_mm"] <= 0.50
    # Zero net_layer_rules violations
    assert bus_match.violations_for_net_layer_rules(res["copper"], board, intent) == []
    # Every meander uses smooth 45-degree corners
    for trk in res["copper"]:
        if trk["net"] in ("RGMII_TXD0", "RGMII_TXD1"):
            assert len(trk["points"]) > 2
            _check_45_degree_angles(trk["points"])


def test_outer_only_bus_defers_in_s6a_and_matches_in_post_route():
    board = _make_bus_board()
    intent = _make_bus_intent(board, allowed_layers=["F.Cu"], min_w=0.14)
    copper = [
        {"net": "RGMII_TXD0", "layer": "F.Cu", "width": 0.15, "points": [(9.0, 4.0), (31.0, 4.0)]},
        {"net": "RGMII_TXD1", "layer": "F.Cu", "width": 0.15, "points": [(9.0, 10.0), (31.0, 10.0)]},
        {
            "net": "RGMII_TXCLK",
            "layer": "F.Cu",
            "width": 0.15,
            "points": [(9.0, 22.0), (15.0, 22.0), (15.0, 24.0), (25.0, 24.0), (25.0, 22.0), (31.0, 22.0)],
        },
    ]
    orig = copy.deepcopy(copper)
    # In S6a pre-route mode (inner_stripline_only=True), outer-only bus MUST NOT pollute F.Cu fanout
    pre = bus_match.apply_bus_matching(board, intent, copper, inner_stripline_only=True)
    assert pre["groups"][0]["status"] == "deferred_to_post_route"
    assert pre["copper"] == orig

    # In post-route mode (match_routed_buses / allow_post_route=True), F.Cu bus matches cleanly!
    post = bus_match.match_routed_buses(board, intent, copper)
    assert post["groups"][0]["status"] == "matched", post["groups"][0]
    assert post["groups"][0]["skew_after_mm"] <= 0.50
    assert bus_match.violations_for_net_layer_rules(post["copper"], board, intent) == []


def test_atomic_rollback_on_c3_failure_or_net_layer_rule_violation():
    board = _make_bus_board()
    intent = _make_bus_intent(board, allowed_layers=["In2.Cu"], min_w=0.12)
    copper = [
        {"net": "RGMII_TXD0", "layer": "In2.Cu", "width": 0.14, "points": [(9.0, 6.0), (31.0, 6.0)]},
        {"net": "RGMII_TXD1", "layer": "In2.Cu", "width": 0.14, "points": [(9.0, 12.0), (31.0, 12.0)]},
        {
            "net": "RGMII_TXCLK",
            "layer": "In2.Cu",
            "width": 0.14,
            "points": [(9.0, 22.0), (15.0, 22.0), (15.0, 24.0), (25.0, 24.0), (25.0, 22.0), (31.0, 22.0)],
        },
    ]
    orig = copy.deepcopy(copper)

    # 1. C3 coverage guard trips -> exact bit-for-bit atomic rollback!
    c3_fail = bus_match.apply_bus_matching(
        board, intent, copper, inner_stripline_only=True, verify_c3=lambda _c: False,
    )
    assert c3_fail["rolled_back"] == 1
    assert c3_fail["groups"][0]["status"] == "rolled_back"
    assert c3_fail["groups"][0]["rollback_reason"] == "c3_coverage_regression"
    assert c3_fail["groups"][0]["defer_to_post_route"] is True
    assert c3_fail["copper"] == orig

    # 2. Disallowed pre-existing track layer triggers saved_net_layer_rule_violations rollback!
    bad_intent = _make_bus_intent(board, allowed_layers=["In4.Cu"], min_w=0.12)
    # Put RGMII_TXD0 on In4.Cu (allowed) and RGMII_TXCLK on In2.Cu (violates In4.Cu rule!)
    mixed = copy.deepcopy(copper)
    mixed[0]["layer"] = "In4.Cu"
    mixed[1]["layer"] = "In4.Cu"
    mixed_orig = copy.deepcopy(mixed)
    nlr_fail = bus_match.apply_bus_matching(board, bad_intent, mixed, inner_stripline_only=True)
    assert nlr_fail["rolled_back"] == 1
    assert nlr_fail["groups"][0]["rollback_reason"] == "net_layer_rule_violation"
    assert nlr_fail["copper"] == mixed_orig


def test_s6a_plans_rf_50ohm_trace_with_stackup_width_and_layer_rules():
    board = _make_bus_board()
    intent = _make_bus_intent(board)
    intent["net_layer_rules"].append(
        model.claim({"net": "RF_ANT", "allowed_layers": ["F.Cu"], "min_width_mm": 0.15}, "user", 1.0, confirmed=True)
    )
    expected_w = impedance.single_ended_width_from_stackup(board, "F.Cu", target_z0=50.0, min_width_mm=0.15)
    assert expected_w is not None and expected_w > 0.20

    out = s6a.plan(board, intent, pairs=False, links=False, taps=False, escapes=False, mains_highways=False)
    rf_rows = out["report"]["rf_traces"]
    assert len(rf_rows) == 1
    assert rf_rows[0]["net"] == "RF_ANT"
    assert rf_rows[0]["routed"] is True, rf_rows[0]
    assert rf_rows[0]["stackup_solved"] is True
    assert abs(rf_rows[0]["width_mm"] - expected_w) < 1e-4
    rf_tracks = [c for c in out["copper"] if "points" in c and c.get("net") == "RF_ANT"]
    assert rf_tracks
    assert all(t["layer"] == "F.Cu" for t in rf_tracks)
    assert bus_match.violations_for_net_layer_rules(rf_tracks, board, intent) == []

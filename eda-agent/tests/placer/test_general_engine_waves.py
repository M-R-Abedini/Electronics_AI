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
    # Enforced at (class ...) scope (Freerouting v2.5 requirement), NOT ignored (net ...) scope!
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

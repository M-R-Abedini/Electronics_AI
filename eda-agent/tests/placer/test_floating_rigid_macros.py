# SPDX-License-Identifier: MIT
"""Unit tests for PR 2B: 3 floating rigid macros (converter, linear_regulator, crystal) & sub_rects."""

from __future__ import annotations

import math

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
    Stackup,
)
from eda_agent.placer.place import blocks, problem, rigid


def _rect_cy(w: float, h: float) -> Courtyard:
    hw, hh = w / 2.0, h / 2.0
    return Courtyard("test", [[(-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh)]])


def _pad(num: str, net: str, x: float, y: float, fn: str = "", ptype: str = "passive") -> Pad:
    return Pad(num, net, (x, y), (0.4, 0.4), layers=("F.Cu",), function=fn or None, pin_type=ptype)


def test_has_rigid_macro_candidates_filters_to_three_kinds():
    only_decap_esd = {
        "parts": {
            "U1": {"role": model.claim("ic", "motif", 0.9)},
            "J1": {"role": model.claim("connector", "motif", 0.9)},
            "Y1": {"role": model.claim("crystal", "motif", 0.9)},
        },
        "blocks": [
            model.claim({"kind": "decap_group", "anchor": "U1", "members": ["U1", "C1"]}, "motif", 0.8),
            model.claim({"kind": "esd_port", "anchor": "J1", "members": ["J1", "D1"]}, "motif", 0.8),
            model.claim({"kind": "crystal", "anchor": "U1", "members": ["U1", "Y1"]}, "motif", 0.8),
        ],
    }
    assert blocks.has_rigid_macro_candidates(only_decap_esd) is False

    with_xtal = {
        **only_decap_esd,
        "blocks": [
            *only_decap_esd["blocks"],
            model.claim({"kind": "crystal", "anchor": "Y1", "members": ["Y1", "C2", "C3"]}, "motif", 0.8),
        ],
    }
    assert blocks.has_rigid_macro_candidates(with_xtal) is True

    with_conv = {
        "parts": {},
        "blocks": [model.claim({"kind": "converter", "anchor": "U2", "members": ["U2", "L1"]}, "motif", 0.8)],
    }
    assert blocks.has_rigid_macro_candidates(with_conv) is True


def test_rigid_collapse_preserves_l_shaped_sub_rects_for_concave_nesting():
    """An L-shaped buck macro keeps member sub_rects so an SMD passive fits cleanly in its concave notch."""
    u1 = Footprint(
        "U1", "BUCK", "Package_SO:SOIC-8", 10.0, 10.0, 0.0, side="F", uuid="u-u1",
        courtyard=_rect_cy(4.0, 4.0),
        pads=[
            _pad("1", "SW", 1.8, 0.0, fn="SW"),
            _pad("2", "VIN", 0.0, -1.8, fn="VIN", ptype="power_in"),
            _pad("3", "GND", 0.0, 1.8, fn="GND", ptype="power_in"),
        ],
    )
    l1 = Footprint(
        "L1", "4.7uH", "Inductor_SMD:L_4040", 14.2, 10.0, 0.0, side="F", uuid="u-l1",
        courtyard=_rect_cy(4.0, 4.0),
        pads=[_pad("1", "SW", -1.5, 0.0), _pad("2", "+3V3", 1.5, 0.0)],
    )
    c1 = Footprint(
        "C1", "10uF", "Capacitor_SMD:C_0805", 10.0, 6.4, 0.0, side="F", uuid="u-c1",
        courtyard=_rect_cy(2.4, 1.6),
        pads=[_pad("1", "VIN", -0.8, 0.0), _pad("2", "GND", 0.8, 0.0)],
    )
    # Independent SMD passive placed inside the L-notch (x=14.2, y=6.4 — inside AABB of U1+L1+C1,
    # yet completely clear of U1, L1, and C1 courtyards!).
    r_notch = Footprint(
        "R9", "10k", "Resistor_SMD:R_0402", 14.2, 6.4, 0.0, side="F", uuid="u-r9",
        courtyard=_rect_cy(1.4, 0.8),
        pads=[_pad("1", "SIG", -0.5, 0.0), _pad("2", "GND", 0.5, 0.0)],
    )
    board = Board(
        name="l_macro_notch",
        footprints=[u1, l1, c1, r_notch],
        outline=[Outline([(0, 0), (30, 0), (30, 20), (0, 20)])],
        board_area_mm2=600.0,
        copper_layers=[CopperLayer("F.Cu", "F.Cu", 0), CopperLayer("B.Cu", "B.Cu", 1)],
        netclasses=[NetClass("Default", 0.15, 0.2, 0.5, 0.3)],
        nets=[
            Net("SW", "Default", 2),
            Net("VIN", "Default", 2),
            Net("+3V3", "Default", 1),
            Net("GND", "Default", 3),
            Net("SIG", "Default", 1),
        ],
        stackup=Stackup(source="test"),
    )
    pb = problem.build(board, side_policy="top_only")
    macros = rigid.compile_macros(pb, pb.poses(), {0: [1, 2]})
    assert 0 in macros and len(macros[0].parts) == 3

    collapsed, _retained = rigid.collapse(pb, macros)
    u_idx = collapsed.refs.index("U1")
    r_idx = collapsed.refs.index("R9")
    assert len(collapsed.sub_rects[u_idx]) == 3

    core = problem.rust_problem(collapsed)
    core.set_positions([(10.0, 10.0, 0), (14.2, 6.4, 0)])
    # With sub_rects preserved, R9 inside the concave notch MUST be legal in Rust!
    assert core.illegal_parts() == []
    # Placing R9 directly over L1 at (14.2, 10.0) MUST be illegal!
    core.set_positions([(10.0, 10.0, 0), (14.2, 10.0, 0)])
    assert r_idx in core.illegal_parts() or u_idx in core.illegal_parts()


def test_blocks_seed_rigid_keeps_crystal_separate_from_mcu_and_fb_away_from_sw():
    mcu = Footprint(
        "U1", "RP2350", "Package_DFN_QFN:QFN-48", 10.0, 10.0, 0.0, side="F", uuid="u-u1",
        courtyard=_rect_cy(7.0, 7.0),
        pads=[
            _pad("1", "XIN", 3.2, -0.5, fn="XIN"),
            _pad("2", "XOUT", 3.2, 0.5, fn="XOUT"),
            _pad("3", "GND", 0.0, 3.2, fn="GND", ptype="power_in"),
            _pad("4", "+3V3", -3.2, 0.0, fn="VDD", ptype="power_in"),
        ],
    )
    xtal = Footprint(
        "Y1", "12MHz", "Crystal:Crystal_SMD_3225", 20.0, 10.0, 0.0, side="F", uuid="u-y1",
        courtyard=_rect_cy(3.6, 2.9),
        pads=[
            _pad("1", "XIN", -1.1, -0.8),
            _pad("2", "GND", 1.1, -0.8),
            _pad("3", "XOUT", 1.1, 0.8),
            _pad("4", "GND", -1.1, 0.8),
        ],
    )
    c_l1 = Footprint(
        "C1", "18pF", "Capacitor_SMD:C_0402", 24.0, 9.0, 0.0, side="F", uuid="u-c1",
        courtyard=_rect_cy(1.4, 0.9),
        pads=[_pad("1", "XIN", -0.5, 0.0), _pad("2", "GND", 0.5, 0.0)],
    )
    c_l2 = Footprint(
        "C2", "18pF", "Capacitor_SMD:C_0402", 24.0, 11.0, 0.0, side="F", uuid="u-c2",
        courtyard=_rect_cy(1.4, 0.9),
        pads=[_pad("1", "XOUT", -0.5, 0.0), _pad("2", "GND", 0.5, 0.0)],
    )
    c_dec = Footprint(
        "C3", "100nF", "Capacitor_SMD:C_0402", 4.0, 10.0, 0.0, side="F", uuid="u-c3",
        courtyard=_rect_cy(1.4, 0.9),
        pads=[_pad("1", "+3V3", -0.5, 0.0), _pad("2", "GND", 0.5, 0.0)],
    )
    board = Board(
        name="xtal_rigid",
        footprints=[mcu, xtal, c_l1, c_l2, c_dec],
        outline=[Outline([(0, 0), (40, 0), (40, 25), (0, 25)])],
        board_area_mm2=1000.0,
        copper_layers=[CopperLayer("F.Cu", "F.Cu", 0), CopperLayer("B.Cu", "B.Cu", 1)],
        netclasses=[NetClass("Default", 0.15, 0.2, 0.5, 0.3)],
        nets=[
            Net("XIN", "Default", 3),
            Net("XOUT", "Default", 3),
            Net("+3V3", "Default", 2),
            Net("GND", "Default", 5),
        ],
        stackup=Stackup(source="test"),
    )
    intent = infer.draft(board)
    pb = problem.build(board, side_policy="top_only", intent=intent, floorplan=True)
    groups: dict[int, list[int]] = {}
    iso_start = [(i * 100.0, 0.0, 0) for i in range(len(pb.parts))]
    seeded, _, _ = blocks.seed(
        pb, intent, iso_start, groups=groups,
        allowed_kinds=blocks.RIGID_MACRO_KINDS, density_adaptive_gap=True,
    )
    macros = rigid.compile_macros(pb, seeded, groups)
    # Only Y1 + C1 + C2 should compile into a rigid macro; U1 (MCU) and C3 (decap) stay free!
    macro_roots = {pb.refs[r] for r in macros}
    assert macro_roots == {"Y1"}
    members = {p.ref for p in macros[pb.refs.index("Y1")].parts}
    assert members == {"Y1", "C1", "C2"}
    assert all(math.hypot(p.x, p.y) <= 4.0 for p in macros[pb.refs.index("Y1")].parts)
    collapsed, _ret = rigid.collapse(pb, macros)
    y_idx = collapsed.refs.index("Y1")
    # Macro anchored at crystal Y1 must not inherit front_blockers=True from absorbed 0402 load caps.
    assert collapsed.front_blockers[y_idx] is False
    # Intra-macro self-affinities (C1->Y1, C2->Y1) must be pruned cleanly.
    assert all(len({collapsed.pins[p][0] for p in grp}) >= 2 for grp, _w in collapsed.affinities)

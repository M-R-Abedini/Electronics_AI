# SPDX-License-Identifier: MIT
"""Phase 1A Gate 1: Rust O(1) pad_polarity, chains, matched_pairs, fronts, via_gap & S3 forces."""

from __future__ import annotations

import math

from eda_agent.placer.intent import model, validate
from eda_agent.placer.ir import (
    Board,
    Courtyard,
    Footprint,
    Net,
    Outline,
    Pad,
    derive,
    is_ground_net,
)
from eda_agent.placer.place import analytical, problem


def _rect_cy(w: float, h: float) -> Courtyard:
    return Courtyard("file", [[(-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2)]])


def _make_board() -> Board:
    # IC U1 (12 pins around perimeter), Decap C1, Chain [J1, D1, R1, U1], Matched pair (C2, C3)
    u1_pads = [
        Pad("1", "VCC", (2.0, -1.5), (0.6, 0.4)),
        Pad("2", "SIG_IN", (2.0, -0.5), (0.6, 0.4)),
        Pad("3", "DP_P", (2.0, 0.5), (0.6, 0.4)),
        Pad("4", "DP_N", (2.0, 1.5), (0.6, 0.4)),
        Pad("5", "GND1", (-2.0, -1.5), (0.6, 0.4)),
        Pad("6", "S1", (-2.0, -0.5), (0.6, 0.4)),
        Pad("7", "S2", (-2.0, 0.5), (0.6, 0.4)),
        Pad("8", "S3", (-2.0, 1.5), (0.6, 0.4)),
    ]
    u1 = Footprint("U1", "MCU", "Package_QFP:LQFP-8", 20.0, 15.0, 0.0, "F", True, u1_pads, _rect_cy(4.8, 4.2))
    j1 = Footprint("J1", "CONN", "Connector:USB", 4.0, 15.0, 0.0, "F", True,
                   [Pad("1", "EXT_IN", (0.5, 0.0), (0.6, 0.6)), Pad("2", "GND1", (-0.5, 0.0), (0.6, 0.6))],
                   _rect_cy(2.4, 2.4))
    d1 = Footprint("D1", "ESD", "Diode_SMD:D_0402", 8.0, 18.0, 0.0, "F", False,
                   [Pad("1", "EXT_IN", (-0.5, 0.0), (0.5, 0.5)), Pad("2", "GND1", (0.5, 0.0), (0.5, 0.5))],
                   _rect_cy(1.6, 0.9))
    r1 = Footprint("R1", "22R", "Resistor_SMD:R_0402", 12.0, 11.0, 0.0, "F", False,
                   [Pad("1", "EXT_IN", (-0.5, 0.0), (0.5, 0.5)), Pad("2", "SIG_IN", (0.5, 0.0), (0.5, 0.5))],
                   _rect_cy(1.6, 0.9))
    # Backwards decap C1 right next to U1 pin 1 (VCC at x=22.0, y=13.5) with rotation=180 (GND closer to IC!)
    c1 = Footprint("C1", "100nF", "Capacitor_SMD:C_0402", 24.5, 13.5, 180.0, "F", False,
                   [Pad("1", "VCC", (-0.5, 0.0), (0.5, 0.5)), Pad("2", "GND1", (0.5, 0.0), (0.5, 0.5))],
                   _rect_cy(1.6, 0.9))
    # Matched coupling caps C2 & C3 on DP_P / DP_N with mismatched rotations & spread apart
    c2 = Footprint("C2", "100nF", "Capacitor_SMD:C_0402", 26.0, 8.0, 0.0, "F", False,
                   [Pad("1", "DP_P", (-0.5, 0.0), (0.5, 0.5)), Pad("2", "DP_P2", (0.5, 0.0), (0.5, 0.5))],
                   _rect_cy(1.6, 0.9))
    c3 = Footprint("C3", "100nF", "Capacitor_SMD:C_0402", 26.0, 22.0, 90.0, "F", False,
                   [Pad("1", "DP_N", (-0.5, 0.0), (0.5, 0.5)), Pad("2", "DP_N2", (0.5, 0.0), (0.5, 0.5))],
                   _rect_cy(1.6, 0.9))
    # Intruder passive R2 blocking U1 pin 2/3 corridor
    r2 = Footprint("R2", "10k", "Resistor_SMD:R_0402", 23.0, 14.5, 0.0, "F", False,
                   [Pad("1", "S1", (-0.5, 0.0), (0.5, 0.5)), Pad("2", "S2", (0.5, 0.0), (0.5, 0.5))],
                   _rect_cy(1.6, 0.9))

    b = Board(
        name="p1a_unit",
        outline=[Outline([(0.0, 0.0), (35.0, 0.0), (35.0, 30.0), (0.0, 30.0)])],
        footprints=[u1, j1, d1, r1, c1, c2, c3, r2],
        nets=[
            Net("VCC", "Default", 2), Net("GND1", "Default", 3), Net("EXT_IN", "Default", 3), Net("SIG_IN", "Default", 2),
            Net("DP_P", "Default", 2), Net("DP_N", "Default", 2), Net("DP_P2", "Default", 1), Net("DP_N2", "Default", 1),
            Net("S1", "Default", 2), Net("S2", "Default", 2), Net("S3", "Default", 1),
        ],
        source={"sha256": "0" * 64},
    )
    return derive(b)


def test_isolated_ground_net_names_recognized():
    for g in ("GND", "GND1", "GND2", "AGND1", "PGND2", "GNDB", "GNDISO", "/ISO/GND1", "ISO_GND", "VSS2"):
        assert is_ground_net(g), f"expected ground: {g}"
    for s in ("SIG_GND_DET", "DATA1", "VCC1", "+3V3"):
        assert not is_ground_net(s), f"expected non-ground: {s}"


def test_schema_validation_and_canonical_for_chains_matched_pairs_height_zones():
    board = _make_board()
    intent = {
        "schema": "electronics-ai/design_intent",
        "schema_version": 1,
        "board": {"name": board.name, "sha256": "0" * 64},
        "parts": {
            "U1": {"role": model.claim("ic", "user", 1.0, confirmed=True),
                   "height_mm": model.claim(1.4, "datasheet", 1.0, ref="U1.pdf p1", confirmed=True)},
            "J1": {"role": model.claim("connector", "user", 1.0, confirmed=True)},
            "D1": {"role": model.claim("esd", "user", 1.0, confirmed=True),
                   "target": model.claim({"ref": "J1", "net": "EXT_IN"}, "user", 1.0, confirmed=True)},
            "R1": {"role": model.claim("series_resistor", "user", 1.0, confirmed=True)},
            "C1": {"role": model.claim("decap", "user", 1.0, confirmed=True),
                   "target": model.claim({"ref": "U1", "net": "VCC"}, "user", 1.0, confirmed=True)},
            "C2": {"role": model.claim("coupling_cap", "user", 1.0, confirmed=True)},
            "C3": {"role": model.claim("coupling_cap", "user", 1.0, confirmed=True)},
            "R2": {"role": model.claim("signal_passive", "user", 1.0, confirmed=True)},
        },
        "chains": [
            model.claim({"name": "usb_in", "refs": ["J1", "D1", "R1", "U1"], "kind": "esd_entry", "weight": 3.0},
                        "user", 1.0, confirmed=True),
        ],
        "matched_pairs": [
            model.claim({"name": "dp_caps", "ref_a": "C3", "ref_b": "C2", "anchor": "U1", "max_sep_mm": 4.0, "weight": 3.5},
                        "user", 1.0, confirmed=True),
        ],
        "height_zones": [
            model.claim({"name": "low_lid", "side": "F", "max_height_mm": 2.0, "polygon": [[0, 0], [10, 0], [10, 10], [0, 10]]},
                        "user", 1.0, confirmed=True),
        ],
    }
    res = validate.validate(intent, board)
    assert res["valid"], res["errors"]
    # Canonical swaps ref_a/ref_b into natural order (C2 < C3)
    canon = model.canonical(intent)
    assert canon["matched_pairs"][0]["value"]["ref_a"] == "C2"
    assert canon["matched_pairs"][0]["value"]["ref_b"] == "C3"


def test_precision_terms_in_rust_and_s3_analytical():
    board = _make_board()
    intent = {
        "schema": "electronics-ai/design_intent",
        "schema_version": 1,
        "board": {"name": board.name, "sha256": "0" * 64},
        "parts": {
            "U1": {"role": model.claim("ic", "user", 1.0, confirmed=True)},
            "J1": {"role": model.claim("connector", "user", 1.0, confirmed=True)},
            "D1": {"role": model.claim("esd", "user", 1.0, confirmed=True),
                   "target": model.claim({"ref": "J1", "net": "EXT_IN"}, "user", 1.0, confirmed=True)},
            "R1": {"role": model.claim("series_resistor", "user", 1.0, confirmed=True)},
            "C1": {"role": model.claim("decap", "user", 1.0, confirmed=True),
                   "target": model.claim({"ref": "U1", "net": "VCC"}, "user", 1.0, confirmed=True)},
            "C2": {"role": model.claim("coupling_cap", "user", 1.0, confirmed=True)},
            "C3": {"role": model.claim("coupling_cap", "user", 1.0, confirmed=True)},
            "R2": {"role": model.claim("signal_passive", "user", 1.0, confirmed=True)},
        },
        "chains": [
            model.claim({"name": "usb_in", "refs": ["J1", "D1", "R1", "U1"], "kind": "rf_inline", "weight": 3.0},
                        "user", 1.0, confirmed=True),
        ],
        "matched_pairs": [
            model.claim({"name": "dp_caps", "ref_a": "C2", "ref_b": "C3", "anchor": "U1", "max_sep_mm": 4.0, "weight": 3.5},
                        "user", 1.0, confirmed=True),
        ],
    }
    pb = problem.build(board, intent=intent, floorplan=True)
    assert pb.polarity_terms, "expected PolarityTerm for C1/D1"
    assert pb.chain_terms, "expected ChainTerm for usb_in"
    assert pb.matched_pairs, "expected MatchedPairTerm for C2/C3"
    assert pb.front_zones, "expected IC FrontZones for U1"
    assert pb.via_gap_terms, "expected ViaGapTerm for C1/D1"
    c1_idx = pb.refs.index("C1")
    assert pb.reg_axis_exempt[c1_idx], "decap C1 must be exempt from global axis penalty"

    core = problem.rust_problem(pb)
    c0 = core.cost()
    assert c0["polarity"] > 5.0, "backwards C1 (rot=180) must carry polarity penalty"
    assert c0["fronts"] > 0.0, "intruder R2 in U1 corridor must carry fronts penalty"
    assert c0["matched_pairs"] > 5.0, "spread & mismatched C2/C3 must carry matched_pairs penalty"

    # Run S3 analytical placement and verify chain & matched pair forces pull D1/R1 inline and C2/C3 closer
    s3 = analytical.global_place(pb, max_iters=200)
    assert math.isfinite(s3.wirelength)
    d1_x, d1_y, _ = s3.poses[pb.refs.index("D1")]
    r1_x, r1_y, _ = s3.poses[pb.refs.index("R1")]
    # Monotonic order J1(x=4) -> D1 -> R1 -> U1(x=20)
    assert d1_x < r1_x + 2.0
    assert abs(d1_y - 15.0) < 6.0 and abs(r1_y - 15.0) < 6.0

    # Run Rust SA from legal state and verify polarity & fronts strictly improve
    core.legalize(0.25, 30.0, [])
    core.anneal(25_000, 11, 5.0, 0.1)
    c1 = core.cost()
    assert c1["polarity"] < c0["polarity"] - 4.0
    assert c1["fronts"] < c0["fronts"]
    assert c1["matched_pairs"] < c0["matched_pairs"]


def test_rigid_collapse_remaps_precision_terms():
    from eda_agent.placer.macro import Macro, MacroPart
    from eda_agent.placer.place import rigid

    board = _make_board()
    # Give footprints UUIDs and make U1 movable so a macro can wrap U1 + C1
    for i, fp in enumerate(board.footprints):
        fp.uuid = f"00000000-0000-0000-0000-{i:012d}"
        if fp.ref == "U1":
            fp.locked = False
    intent = {
        "schema": "electronics-ai/design_intent",
        "schema_version": 1,
        "board": {"name": board.name, "sha256": "0" * 64},
        "parts": {
            "U1": {"role": model.claim("ic", "user", 1.0, confirmed=True)},
            "J1": {"role": model.claim("connector", "user", 1.0, confirmed=True)},
            "D1": {"role": model.claim("esd", "user", 1.0, confirmed=True),
                   "target": model.claim({"ref": "J1", "net": "EXT_IN"}, "user", 1.0, confirmed=True)},
            "R1": {"role": model.claim("series_resistor", "user", 1.0, confirmed=True)},
            "C1": {"role": model.claim("decap", "user", 1.0, confirmed=True),
                   "target": model.claim({"ref": "U1", "net": "VCC"}, "user", 1.0, confirmed=True)},
            "C2": {"role": model.claim("coupling_cap", "user", 1.0, confirmed=True)},
            "C3": {"role": model.claim("coupling_cap", "user", 1.0, confirmed=True)},
            "R2": {"role": model.claim("signal_passive", "user", 1.0, confirmed=True)},
        },
        "chains": [
            model.claim({"name": "usb_in", "refs": ["J1", "D1", "R1", "U1"], "kind": "rf_inline", "weight": 3.0},
                        "user", 1.0, confirmed=True),
        ],
        "matched_pairs": [
            model.claim({"name": "dp_caps", "ref_a": "C2", "ref_b": "C3", "anchor": "U1", "max_sep_mm": 4.0, "weight": 3.5},
                        "user", 1.0, confirmed=True),
        ],
    }
    pb = problem.build(board, intent=intent, floorplan=True)
    u1_idx = pb.refs.index("U1")
    u1_fp, c1_fp = board.fp("U1"), board.fp("C1")
    macro = Macro(
        "test:U1", "F", 2,
        [
            MacroPart("U1", u1_fp.uuid, 0.0, 0.0, 0.0, "same"),
            MacroPart("C1", c1_fp.uuid, 4.5, -1.5, 0.0, "same"),
        ],
    )
    collapsed, retained = rigid.collapse(pb, {u1_idx: macro})
    assert len(collapsed.parts) == len(pb.parts) - 1
    assert len(collapsed.reg_groups) == len(collapsed.parts)
    assert len(collapsed.reg_axis_exempt) == len(collapsed.parts)
    assert len(collapsed.front_blockers) == len(collapsed.parts)
    # Analytical S3 and Rust core must both accept collapsed precision terms with zero out-of-bounds
    s3 = analytical.global_place(collapsed, max_iters=50)
    assert len(s3.poses) == len(retained)
    core = problem.rust_problem(collapsed)
    assert math.isfinite(core.cost()["total"])

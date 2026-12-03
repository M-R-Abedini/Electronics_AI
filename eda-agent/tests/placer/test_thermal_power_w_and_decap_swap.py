# SPDX-License-Identifier: MIT
"""Phase 1A Gate 3: Thermal power_w repulsion, Hungarian 1-to-1 decap assignment & silk obstacle safety."""

from __future__ import annotations

import math

from eda_agent.placer.intent import model
from eda_agent.placer.ir import Board, Courtyard, Footprint, Net, Outline, Pad, derive
from eda_agent.placer.place import problem


def _cy(w: float, h: float) -> Courtyard:
    return Courtyard("file", [[(-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2)]])


def test_power_w_injects_hot_hot_and_hot_sensitive_repulsions():
    u_hot1 = Footprint("U1", "LM2596", "Package_TO:TO263", 10.0, 10.0, 0.0, "F", False,
                       [Pad("1", "VIN", (-1.0, 0.0), (0.8, 0.8))], _cy(5.0, 5.0))
    u_hot2 = Footprint("U2", "LDO_2W", "Package_TO:SOT223", 12.0, 10.0, 0.0, "F", False,
                       [Pad("1", "VOUT", (-1.0, 0.0), (0.8, 0.8))], _cy(4.0, 4.0))
    y1 = Footprint("Y1", "16MHz", "Crystal:Crystal_SMD_3225", 13.0, 11.0, 0.0, "F", False,
                   [Pad("1", "XTAL1", (-0.8, 0.0), (0.5, 0.5))], _cy(3.4, 2.7))
    vref = Footprint("U3", "REF3030", "Package_TO_SOT_SMD:SOT-23", 14.0, 11.0, 0.0, "F", False,
                     [Pad("1", "VREF", (-0.5, 0.0), (0.5, 0.5))], _cy(3.0, 2.5))
    board = derive(Board(
        name="thermal_test",
        outline=[Outline([(0.0, 0.0), (60.0, 0.0), (60.0, 50.0), (0.0, 50.0)])],
        footprints=[u_hot1, u_hot2, y1, vref],
        nets=[Net("VIN", "Default", 1), Net("VOUT", "Default", 1), Net("XTAL1", "Default", 1), Net("VREF", "Default", 1)],
        source={"sha256": "2" * 64},
    ))
    intent = {
        "schema": "electronics-ai/design_intent",
        "schema_version": 1,
        "board": {"name": board.name, "sha256": "2" * 64},
        "parts": {
            "U1": {"role": model.claim("converter_ic", "user", 1.0, confirmed=True)},
            "U2": {"role": model.claim("linear_regulator", "user", 1.0, confirmed=True)},
            "Y1": {"role": model.claim("crystal", "user", 1.0, confirmed=True)},
            "U3": {"role": model.claim("ic", "user", 1.0, confirmed=True)},
        },
        "power_w": {
            "U1": model.claim(2.5, "datasheet", 1.0, ref="LM2596.pdf p1", confirmed=True),
            "U2": model.claim(1.5, "datasheet", 1.0, ref="LDO.pdf p1", confirmed=True),
        },
    }
    pb = problem.build(board, intent=intent, floorplan=True)
    rep_pairs = {(pb.refs[a], pb.refs[b]): d for a, b, d, _w in pb.repulsions}
    rep_pairs.update({(pb.refs[b], pb.refs[a]): d for a, b, d, _w in pb.repulsions})
    assert ("U1", "U2") in rep_pairs and rep_pairs[("U1", "U2")] >= 6.0
    assert ("U1", "Y1") in rep_pairs and rep_pairs[("U1", "Y1")] >= 10.0
    assert ("U1", "U3") in rep_pairs and rep_pairs[("U1", "U3")] >= 10.0

    # Verify SA actually separates hot U1 from crystal Y1 & VREF U3
    core = problem.rust_problem(pb)
    core.legalize(0.25, 40.0, [])
    core.anneal(20_000, 7, 10.0, 0.2)
    poses = core.positions()
    u1_xy = poses[pb.refs.index("U1")][:2]
    y1_xy = poses[pb.refs.index("Y1")][:2]
    u3_xy = poses[pb.refs.index("U3")][:2]
    assert math.dist(u1_xy, y1_xy) >= 9.0
    assert math.dist(u1_xy, u3_xy) >= 9.0


def test_hungarian_assign_identical_decaps_spreads_across_ic_supply_pins():
    # 4-sided IC with 4 distinct VCC pins and 4 identical 100nF/0.1uF decaps
    u1 = Footprint(
        "U1", "MCU", "Package_QFP:QFP-32", 20.0, 20.0, 0.0, "F", True,
        [
            Pad("1", "VCC", (-3.0, 0.0), (0.5, 0.5)),
            Pad("9", "VCC", (0.0, -3.0), (0.5, 0.5)),
            Pad("17", "VCC", (3.0, 0.0), (0.5, 0.5)),
            Pad("25", "VCC", (0.0, 3.0), (0.5, 0.5)),
        ],
        _cy(7.0, 7.0),
    )
    caps = [
        Footprint(f"C{k + 1}", val, "Capacitor_SMD:C_0402", 5.0 + k, 5.0, 0.0, "F", False,
                  [Pad("1", "VCC", (-0.5, 0.0), (0.4, 0.4)), Pad("2", "GND", (0.5, 0.0), (0.4, 0.4))],
                  _cy(1.4, 0.8))
        for k, val in enumerate(("100nF", "0.1uF", "100n", "0.1u"))
    ]
    board = derive(Board(
        name="decap_spread",
        outline=[Outline([(0.0, 0.0), (40.0, 0.0), (40.0, 40.0), (0.0, 40.0)])],
        footprints=[u1, *caps],
        nets=[Net("VCC", "Default", 8), Net("GND", "Default", 4)],
        source={"sha256": "3" * 64},
    ))
    intent = {
        "schema": "electronics-ai/design_intent",
        "schema_version": 1,
        "board": {"name": board.name, "sha256": "3" * 64},
        "parts": {
            "U1": {"role": model.claim("ic", "user", 1.0, confirmed=True)},
            **{
                c.ref: {
                    "role": model.claim("decap", "user", 1.0, confirmed=True),
                    "target": model.claim({"ref": "U1", "net": "VCC"}, "user", 1.0, confirmed=True),
                }
                for c in caps
            },
        },
    }
    assigned = problem.assign_identical_decaps(board, intent)
    assert len(assigned) == 4
    # All 4 identical decaps must receive 4 DISTINCT supply pins (1-to-1 bijection!)
    assert set(assigned.values()) == {"1", "9", "17", "25"}


def test_overlapping_silkscreen_artwork_does_not_block_movable_ic():
    u2 = Footprint("U2", "PD_IC", "Package_DFN:QFN-32", 15.0, 15.0, 0.0, "F", False,
                   [Pad("1", "VIN", (-2.0, 0.0), (0.5, 0.5))], _cy(6.0, 6.0))
    board = derive(Board(
        name="silk_wall_guard",
        outline=[Outline([(0.0, 0.0), (30.0, 0.0), (30.0, 30.0), (0.0, 30.0)])],
        footprints=[u2],
        nets=[Net("VIN", "Default", 1)],
        source={"sha256": "4" * 64},
    ))
    board.artwork = [
        # Decorative line crossing U2's input courtyard -> must NOT become hard obstacle
        {"uuid": "line1", "side": "F", "owner": None, "kind": "graphic", "bounds_mm": [14.0, 14.0, 16.0, 14.2], "label": None},
        # Clean margin barcode -> MUST stay hard obstacle (side_code=2)
        {"uuid": "qr1", "side": "F", "owner": None, "kind": "barcode", "bounds_mm": [2.0, 2.0, 6.0, 6.0], "label": "QR"},
    ]
    obs = problem.side_obstacle_rects(board, set())
    assert len(obs) == 1
    assert obs[0][4] == 2

# SPDX-License-Identifier: MIT
"""Regression tests proving rigid.collapse() preserves repulsions and clusters."""

from __future__ import annotations

from dataclasses import replace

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
)
from eda_agent.placer.place import problem, rigid


def _fp(ref: str, x: float, y: float, net_a: str, net_b: str = "GND") -> Footprint:
    cy = Courtyard(source="test", polygons=[[(-1.0, -0.5), (1.0, -0.5), (1.0, 0.5), (-1.0, 0.5)]])
    return Footprint(
        ref=ref,
        value=ref,
        lib_id="Device:R",
        x=x,
        y=y,
        rotation=0,
        side="F",
        uuid=f"uuid-{ref}",
        pads=[
            Pad("1", net_a, (-0.6, 0.0), (0.4, 0.4), layers=("F.Cu",)),
            Pad("2", net_b, (0.6, 0.0), (0.4, 0.4), layers=("F.Cu",)),
        ],
        courtyard=cy,
    )


def test_rigid_collapse_with_arrays_preserves_hv_repulsions_and_clusters():
    board = Board(
        name="array-plus-hv",
        footprints=[
            _fp("D1", 10.0, 10.0, "LED1"),
            _fp("D2", 14.0, 10.0, "LED2"),
            _fp("Q1", 30.0, 20.0, "HV_BUS"),
            _fp("U1", 32.0, 20.0, "ADC_IN"),
            _fp("C1", 34.0, 20.0, "ADC_IN"),
        ],
        outline=[Outline([(0.0, 0.0), (60.0, 0.0), (60.0, 40.0), (0.0, 40.0)])],
        copper_layers=[CopperLayer("F.Cu", "F.Cu", 0), CopperLayer("B.Cu", "B.Cu", 1)],
        nets=[
            Net("LED1", "Default", 1),
            Net("LED2", "Default", 1),
            Net("HV_BUS", "Default", 1),
            Net("ADC_IN", "Default", 2),
            Net("GND", "Default", 5),
        ],
        netclasses=[NetClass("Default", 0.15, 0.2, 0.5, 0.3)],
        stackup=Stackup(source="test"),
    )
    intent = {
        "schema": model.SCHEMA,
        "schema_version": model.SCHEMA_VERSION,
        "board": {"name": "array-plus-hv", "sha256": "0" * 64},
        "parts": {
            "D1": {"role": model.claim("led", "user", 1.0, confirmed=True)},
            "D2": {"role": model.claim("led", "user", 1.0, confirmed=True)},
            "Q1": {"role": model.claim("power_switch", "user", 1.0, confirmed=True)},
            "U1": {"role": model.claim("ic", "user", 1.0, confirmed=True)},
            "C1": {"role": model.claim("decap", "user", 1.0, confirmed=True)},
        },
        "arrays": [
            model.claim(
                {"name": "led_bar", "kind": "row", "refs": ["D1", "D2"], "pitch_mm": 3.0},
                "user",
                1.0,
                confirmed=True,
            )
        ],
        "custom_repulsions": [
            model.claim(
                {"refs_a": ["Q1"], "refs_b": ["U1"], "min_mm": 8.0, "weight": 20.0, "reason": "HV creepage"},
                "user",
                1.0,
                confirmed=True,
            ),
            # Repulsion touching absorbed macro member D2 -> must remap to macro root D1.
            model.claim(
                {"refs_a": ["D2"], "refs_b": ["U1"], "min_mm": 5.0, "weight": 6.0, "reason": "LED noise"},
                "user",
                1.0,
                confirmed=True,
            ),
        ],
    }

    pb = problem.build(board, side_policy="top_only", intent=intent)
    idx_by_ref = {ref: i for i, ref in enumerate(pb.refs)}
    # Also attach one intra-macro cluster (drops to singleton) and one live cluster (must survive).
    pb = replace(
        pb,
        clusters=[
            [idx_by_ref["D1"], idx_by_ref["D2"]],
            [idx_by_ref["U1"], idx_by_ref["C1"]],
        ],
    )

    macros = rigid.compile_array_macros(pb, intent)
    assert len(macros) == 1
    collapsed, _retained = rigid.collapse(pb, macros)
    c_idx = {ref: i for i, ref in enumerate(collapsed.refs)}
    assert "D2" not in c_idx

    rep_map = {(min(a, b), max(a, b)): (d, w) for a, b, d, w in collapsed.repulsions}
    hv_pair = (min(c_idx["Q1"], c_idx["U1"]), max(c_idx["Q1"], c_idx["U1"]))
    led_pair = (min(c_idx["D1"], c_idx["U1"]), max(c_idx["D1"], c_idx["U1"]))
    assert hv_pair in rep_map and rep_map[hv_pair][0] >= 8.0 and rep_map[hv_pair][1] >= 20.0
    assert led_pair in rep_map and rep_map[led_pair] == (5.0, 6.0)

    # Intra-macro [D1, D2] collapsed to 1 part and dropped; [U1, C1] survived with remapped indices.
    assert collapsed.clusters == [[c_idx["U1"], c_idx["C1"]]]

    # Must also build cleanly into the native Rust solver without index error.
    core = problem.rust_problem(collapsed)
    assert core is not None

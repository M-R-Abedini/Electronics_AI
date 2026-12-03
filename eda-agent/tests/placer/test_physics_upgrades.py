# SPDX-License-Identifier: MIT
"""Unit tests for general physics upgrades:
1. Thermal power-device & precision op-amp auto-detection, surge TVS targeting, baseline power_w.
2. Stackup-aware IPC-2152 high-current net inference & tapered outer-layer trunk pre-routing.
3. Split power-plane KiCad priority domains & auto-derived switching/Kelvin/AFE chains + matched pairs.
"""

from __future__ import annotations

from eda_agent.placer.eval.emc_safety import classify_instrumentation_thermal_parts
from eda_agent.placer.intent import infer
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
from eda_agent.placer.place import domains, problem
from eda_agent.placer.route.hv_mains import (
    infer_high_current_nets,
    outer_copper_oz,
    plan_high_current_trunks,
)


def _rect_cy(hw: float, hh: float) -> Courtyard:
    return Courtyard("file", [[(-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh)]])


def _make_power_mixed_board() -> Board:
    """Synthetic 4-layer mixed-signal power-switch board (2oz outer / 1oz inner)."""
    b = Board(
        name="synthetic_power_board",
        outline=[Outline([(0.0, 0.0), (80.0, 0.0), (80.0, 60.0), (0.0, 60.0)])],
        copper_layers=[
            CopperLayer("F.Cu", "F.Cu", 0),
            CopperLayer("In1.Cu", "In1.Cu", 1),
            CopperLayer("In2.Cu", "In2.Cu", 2),
            CopperLayer("B.Cu", "B.Cu", 3),
        ],
        stackup=Stackup(
            source="file",
            layers=[
                StackupLayer("F.Cu", "copper", 0.07),
                StackupLayer("In1.Cu", "copper", 0.035),
                StackupLayer("In2.Cu", "copper", 0.035),
                StackupLayer("B.Cu", "copper", 0.07),
            ],
        ),
        netclasses=[NetClass("Default", 0.2, 0.25, 0.6, 0.3)],
        rules={"min_clearance": 0.2, "min_track_width": 0.2, "copper_edge_clearance": 0.5},
        footprints=[
            # 15A fuse feeding load connector J4 from J2
            Footprint(
                ref="F1", value="15A slow", lib_id="Fuse:FuseHolder_Blade_ATO",
                x=68.0, y=32.0, rotation=0.0, locked=True, courtyard=_rect_cy(4.0, 8.0),
                pads=[
                    Pad("1", "VIN_48", (0.0, -4.0), (2.2, 2.2), kind="thru_hole", layers=("*.Cu",)),
                    Pad("2", "V48_FUSED", (0.0, 4.0), (2.2, 2.2), kind="thru_hole", layers=("*.Cu",)),
                ],
            ),
            Footprint(
                ref="J2", value="VIN_48", lib_id="Connector_Wire:SolderWire-2.5sqmm_1x01",
                x=74.0, y=22.0, rotation=0.0, locked=True, courtyard=_rect_cy(2.5, 2.5),
                pads=[Pad("1", "VIN_48", (0.0, 0.0), (4.0, 4.0), kind="thru_hole", layers=("*.Cu",))],
            ),
            Footprint(
                ref="J4", value="LOAD_HI", lib_id="Connector_Wire:SolderWire-2.5sqmm_1x01",
                x=74.0, y=46.0, rotation=0.0, locked=True, courtyard=_rect_cy(2.5, 2.5),
                pads=[Pad("1", "V48_FUSED", (0.0, 0.0), (4.0, 4.0), kind="thru_hole", layers=("*.Cu",))],
            ),
            Footprint(
                ref="J5", value="LOAD_LO", lib_id="Connector_Wire:SolderWire-2.5sqmm_1x01",
                x=74.0, y=10.0, rotation=0.0, locked=True, courtyard=_rect_cy(2.5, 2.5),
                pads=[Pad("1", "SW_DRAIN", (0.0, 0.0), (4.0, 4.0), kind="thru_hole", layers=("*.Cu",))],
            ),
            Footprint(
                ref="J3", value="PGND_IN", lib_id="Connector_Wire:SolderWire-2.5sqmm_1x01",
                x=74.0, y=16.0, rotation=0.0, locked=True, courtyard=_rect_cy(2.5, 2.5),
                pads=[Pad("1", "PGND", (0.0, 0.0), (4.0, 4.0), kind="thru_hole", layers=("*.Cu",))],
            ),
            # Vertical TO-220-3 power MOSFET at 2.54mm pitch
            Footprint(
                ref="Q1", value="IPP023N10N5", lib_id="Package_TO_SOT_THT:TO-220-3_Vertical",
                x=60.0, y=6.0, rotation=0.0, locked=True, courtyard=_rect_cy(5.5, 3.0),
                pads=[
                    Pad("1", "Q1_GATE", (-2.54, 0.0), (1.8, 2.0), kind="thru_hole", layers=("*.Cu",)),
                    Pad("2", "SW_DRAIN", (0.0, 0.0), (1.8, 2.0), kind="thru_hole", layers=("*.Cu",)),
                    Pad("3", "PGND", (2.54, 0.0), (1.8, 2.0), kind="thru_hole", layers=("*.Cu",)),
                ],
            ),
            # Surge clamp TVS on switched drain to PGND
            Footprint(
                ref="D9", value="SMCJ54A", lib_id="Diode_SMD:D_SMC",
                x=55.0, y=18.0, rotation=0.0, courtyard=_rect_cy(4.2, 3.2),
                pads=[
                    Pad("1", "SW_DRAIN", (-3.3, 0.0), (3.0, 2.5), kind="smd", layers=("F.Cu",)),
                    Pad("2", "PGND", (3.3, 0.0), (3.0, 2.5), kind="smd", layers=("F.Cu",)),
                ],
            ),
            # Gate driver IC1 -> R1 (22 Ohm) -> Q1 gate
            Footprint(
                ref="IC1", value="IR2111S", lib_id="Package_SO:SOIC-8",
                x=50.0, y=28.0, rotation=0.0, courtyard=_rect_cy(3.2, 2.8),
                pads=[
                    Pad("1", "12V", (-2.4, -1.9), (1.2, 0.6), kind="smd", layers=("F.Cu",)),
                    Pad("2", "DRV_IN", (-2.4, -0.6), (1.2, 0.6), kind="smd", layers=("F.Cu",)),
                    Pad("3", "PGND", (-2.4, 0.6), (1.2, 0.6), kind="smd", layers=("F.Cu",)),
                    Pad("7", "GATE_DRV", (2.4, -0.6), (1.2, 0.6), kind="smd", layers=("F.Cu",)),
                ],
            ),
            Footprint(
                ref="R1", value="22", lib_id="Resistor_SMD:R_1206",
                x=55.0, y=24.0, rotation=0.0, courtyard=_rect_cy(2.0, 1.0),
                pads=[
                    Pad("1", "GATE_DRV", (-1.5, 0.0), (1.1, 1.6), kind="smd", layers=("F.Cu",)),
                    Pad("2", "Q1_GATE", (1.5, 0.0), (1.1, 1.6), kind="smd", layers=("F.Cu",)),
                ],
            ),
            # Precision AFE chain: U3 (INA126) -> R8 -> IC2 (OP07CQ), plus Kelvin pair R15/R16 on U1 (INA241)
            Footprint(
                ref="U3", value="INA126UA", lib_id="Package_SO:SOIC-8",
                x=18.0, y=35.0, rotation=0.0, courtyard=_rect_cy(3.2, 2.8),
                pads=[
                    Pad("1", "RTD_P", (-2.4, -1.9), (1.2, 0.6), kind="smd", layers=("F.Cu",)),
                    Pad("2", "RTD_N", (-2.4, -0.6), (1.2, 0.6), kind="smd", layers=("F.Cu",)),
                    Pad("4", "AGND", (-2.4, 1.9), (1.2, 0.6), kind="smd", layers=("F.Cu",)),
                    Pad("6", "AFE_MID", (2.4, 0.6), (1.2, 0.6), kind="smd", layers=("F.Cu",)),
                    Pad("7", "12V", (2.4, -0.6), (1.2, 0.6), kind="smd", layers=("F.Cu",)),
                ],
            ),
            Footprint(
                ref="R8", value="10k", lib_id="Resistor_SMD:R_0805",
                x=24.0, y=35.0, rotation=0.0, courtyard=_rect_cy(1.5, 0.9),
                pads=[
                    Pad("1", "AFE_MID", (-1.0, 0.0), (0.9, 1.2), kind="smd", layers=("F.Cu",)),
                    Pad("2", "OP_IN", (1.0, 0.0), (0.9, 1.2), kind="smd", layers=("F.Cu",)),
                ],
            ),
            Footprint(
                ref="IC2", value="OP07CQ", lib_id="Package_DIP:DIP-8",
                x=30.0, y=35.0, rotation=0.0, courtyard=_rect_cy(4.5, 5.0),
                pads=[
                    Pad("2", "OP_IN", (-3.8, -1.27), (1.6, 1.6), kind="thru_hole", layers=("*.Cu",)),
                    Pad("4", "AGND", (-3.8, 3.81), (1.6, 1.6), kind="thru_hole", layers=("*.Cu",)),
                    Pad("7", "12V", (3.8, -1.27), (1.6, 1.6), kind="thru_hole", layers=("*.Cu",)),
                ],
            ),
            Footprint(
                ref="U1", value="INA241A3IDR", lib_id="Package_SO:SOIC-8",
                x=18.0, y=15.0, rotation=0.0, courtyard=_rect_cy(3.2, 2.8),
                pads=[
                    Pad("1", "IS_P", (-2.4, -1.9), (1.2, 0.6), kind="smd", layers=("F.Cu",)),
                    Pad("2", "IS_N", (-2.4, -0.6), (1.2, 0.6), kind="smd", layers=("F.Cu",)),
                    Pad("5", "DGND", (2.4, 1.9), (1.2, 0.6), kind="smd", layers=("F.Cu",)),
                    Pad("6", "PSU+5V", (2.4, 0.6), (1.2, 0.6), kind="smd", layers=("F.Cu",)),
                ],
            ),
            Footprint(
                ref="R15", value="10", lib_id="Resistor_SMD:R_0805",
                x=14.0, y=12.0, rotation=0.0, courtyard=_rect_cy(1.5, 0.9),
                pads=[
                    Pad("1", "IS_P", (-1.0, 0.0), (0.9, 1.2), kind="smd", layers=("F.Cu",)),
                    Pad("2", "SH_P", (1.0, 0.0), (0.9, 1.2), kind="smd", layers=("F.Cu",)),
                ],
            ),
            Footprint(
                ref="R16", value="10", lib_id="Resistor_SMD:R_0805",
                x=14.0, y=17.0, rotation=0.0, courtyard=_rect_cy(1.5, 0.9),
                pads=[
                    Pad("1", "IS_N", (-1.0, 0.0), (0.9, 1.2), kind="smd", layers=("F.Cu",)),
                    Pad("2", "SH_N", (1.0, 0.0), (0.9, 1.2), kind="smd", layers=("F.Cu",)),
                ],
            ),
            # Bulk cap exclusively on partial PSU+5V pour
            Footprint(
                ref="C2", value="47u", lib_id="Capacitor_THT:CP_Radial_D5.0mm",
                x=12.0, y=22.0, rotation=0.0, courtyard=_rect_cy(2.8, 2.8),
                pads=[
                    Pad("1", "PSU+5V", (-1.0, 0.0), (1.6, 1.6), kind="thru_hole", layers=("*.Cu",)),
                    Pad("2", "DGND", (1.0, 0.0), (1.6, 1.6), kind="thru_hole", layers=("*.Cu",)),
                ],
            ),
        ],
        zones=[
            # In1.Cu split ground planes: AGND / DGND / PGND
            {
                "uuid": "z_agnd", "net": "AGND", "layers": ["In1.Cu"], "priority": 1, "filled": False,
                "outline": [[(2.0, 26.0), (42.0, 26.0), (42.0, 58.0), (2.0, 58.0)]],
            },
            {
                "uuid": "z_dgnd", "net": "DGND", "layers": ["In1.Cu"], "priority": 1, "filled": False,
                "outline": [[(2.0, 2.0), (42.0, 2.0), (42.0, 25.0), (2.0, 25.0)]],
            },
            {
                "uuid": "z_pgnd", "net": "PGND", "layers": ["In1.Cu"], "priority": 2, "filled": False,
                "outline": [[(44.0, 2.0), (78.0, 2.0), (78.0, 58.0), (44.0, 58.0)]],
            },
            # In2.Cu priority-nested split power planes: 12V (priority 1) + PSU+5V island (priority 2)
            {
                "uuid": "z_12v", "net": "12V", "layers": ["In2.Cu"], "priority": 1, "filled": False,
                "outline": [[(2.0, 2.0), (70.0, 2.0), (70.0, 58.0), (2.0, 58.0)]],
            },
            {
                "uuid": "z_5v", "net": "PSU+5V", "layers": ["In2.Cu"], "priority": 2, "filled": False,
                "outline": [[(2.0, 2.0), (26.0, 2.0), (26.0, 24.0), (2.0, 24.0)]],
            },
        ],
    )
    net_counts: dict[str, int] = {}
    for fp in b.footprints:
        for p in fp.pads:
            if p.net:
                net_counts[p.net] = net_counts.get(p.net, 0) + 1
    b.nets = [Net(n, "Default", cnt) for n, cnt in sorted(net_counts.items())]
    return derive(b)


def test_upgrade1_thermal_power_detection_tvs_targeting_and_power_w():
    b = _make_power_mixed_board()
    analog, hot = classify_instrumentation_thermal_parts(b)
    assert {"IC2", "U1", "U3"} <= analog
    assert "Q1" in hot

    intent = infer.draft(b)
    assert "Q1" in intent["power_w"]
    assert intent["power_w"]["Q1"]["value"] >= 0.5
    assert intent["parts"]["D9"]["role"]["value"] == "esd"
    assert intent["parts"]["D9"]["target"]["value"]["ref"] == "Q1"


def test_upgrade2_stackup_oz_ipc2152_inference_and_tapered_trunks():
    b = _make_power_mixed_board()
    oz = outer_copper_oz(b)
    assert oz["F.Cu"] == 2.0 and oz["B.Cu"] == 2.0 and oz["In1.Cu"] == 1.0

    hc = infer_high_current_nets(b)
    assert {"VIN_48", "V48_FUSED", "SW_DRAIN", "PGND"} <= set(hc)
    assert "Q1_GATE" not in hc
    assert hc["VIN_48"]["current_a"] == 12.0
    assert hc["VIN_48"]["target_width_mm"] >= 3.0

    res = plan_high_current_trunks(b)
    routed_by_net = {r["net"]: r for r in res["rows"] if r["routed"]}
    assert len(routed_by_net) == 4
    for r in routed_by_net.values():
        assert r["layer"] in ("F.Cu", "B.Cu")
        assert r["width_mm"] >= 2.5


def test_upgrade3_split_power_plane_domains_and_switching_afe_chains():
    b = _make_power_mixed_board()
    pz = domains.split_power_plane_zones(b)
    assert set(pz) == {"12V", "PSU+5V"}
    # Priority-2 PSU+5V (24x22 = 528 mm2) must be carved out of priority-1 12V (68x56 = 3808 mm2)
    area_5v = sum(p.area for p in pz["PSU+5V"])
    area_12v = sum(p.area for p in pz["12V"])
    assert 520.0 <= area_5v <= 535.0
    assert 3270.0 <= area_12v <= 3290.0

    intent = infer.draft(b)
    pb = problem.build(b, side_policy="expert", intent=intent, floorplan=True)
    chains = [[pb.refs[i] for i in ch[0]] for ch in pb.chain_terms]
    assert ["IC1", "R1", "Q1"] in chains
    assert ["IC2", "R8", "U3"] in chains or ["U3", "R8", "IC2"] in chains

    mp_pairs = {tuple(sorted((pb.refs[mp[0]], pb.refs[mp[1]]))) for mp in pb.matched_pairs}
    assert ("R15", "R16") in mp_pairs

    # C2 (PSU+5V) must receive a domain term pulling it over PSU+5V in addition to DGND
    c2_idx = pb.refs.index("C2")
    c2_domains = [dt for dt in pb.domain_terms if dt[0] == c2_idx]
    assert len(c2_domains) >= 2

    # Ensure pb.affinities / domain_terms / chain_terms / matched_pairs compile cleanly into Analytical + Rust
    from eda_agent.placer.place import analytical

    sol = analytical.global_place(pb, max_iters=10)
    assert len(sol.poses) == len(pb.parts)
    rp = problem.rust_problem(pb)
    assert rp is not None

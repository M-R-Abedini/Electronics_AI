# SPDX-License-Identifier: MIT
"""Phase 1B Gate: Typed & schema-validated DesignPlan -> design_intent.json + .kicad_pro bridge."""

from __future__ import annotations

import json
from pathlib import Path

from eda_agent.design.plan import DesignPlan, DesignRuleDelta, PinRef, Sheet, Zone
from eda_agent.design.plan import Net as PlanNet
from eda_agent.design.plan import Part as PlanPart
from eda_agent.design.plan_to_intent import (
    apply_rules_to_kicad_pro,
    design_plan_to_intent,
    design_plan_to_kicad_pro_rules,
)
from eda_agent.placer.intent import infer, validate
from eda_agent.placer.ir import Board, Courtyard, Footprint, Net, Outline, Pad, derive


def _cy(w: float, h: float) -> Courtyard:
    return Courtyard("file", [[(-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2)]])


def _buck_plus_mcu_plan_and_board() -> tuple[DesignPlan, Board]:
    plan = DesignPlan(
        spec="12V to 3.3V buck feeding dual MCUs with shared 3V3 rail and crystal",
        summary="TPS54302 synchronous buck with two downstream MCUs sharing +3V3 and differential USB.",
        topology="buck",
        sheets=[Sheet(name="main", title="Power and MCU")],
        zones=[
            Zone(name="buck_psu", sheet="main", origin_mm=(10.0, 10.0), size_mm=(60.0, 40.0), role="power_in"),
            Zone(name="mcu_a", sheet="main", origin_mm=(80.0, 10.0), size_mm=(50.0, 40.0), role="mcu"),
            Zone(name="mcu_b", sheet="main", origin_mm=(140.0, 10.0), size_mm=(50.0, 40.0), role="mcu"),
        ],
        parts=[
            PlanPart(refdes="J1", lib_ref="Conn_01x02", value="VIN_12V", role="vin_conn", zone="buck_psu", x_mm=15.0, y_mm=20.0),
            PlanPart(refdes="C1", lib_ref="C", value="22uF", role="cin_bulk", zone="buck_psu", x_mm=25.0, y_mm=20.0),
            PlanPart(refdes="C2", lib_ref="C", value="100nF", role="cin_hf", zone="buck_psu", x_mm=30.0, y_mm=20.0),
            PlanPart(refdes="U1", lib_ref="TPS54302", value="TPS54302", role="ic", zone="buck_psu", x_mm=40.0, y_mm=20.0),
            PlanPart(refdes="L1", lib_ref="L", value="10uH", role="inductor", zone="buck_psu", x_mm=52.0, y_mm=20.0),
            PlanPart(refdes="C3", lib_ref="C", value="22uF", role="cout", zone="buck_psu", x_mm=60.0, y_mm=20.0),
            PlanPart(refdes="R1", lib_ref="R", value="100k", role="rfb_top", zone="buck_psu"),
            PlanPart(refdes="R2", lib_ref="R", value="22k", role="rfb_bot", zone="buck_psu"),
            PlanPart(refdes="C4", lib_ref="C", value="100nF", role="cboot", zone="buck_psu"),
            PlanPart(refdes="U2", lib_ref="MCU_A", value="STM32G0", role="ic", zone="mcu_a"),
            PlanPart(refdes="U3", lib_ref="MCU_B", value="RP2040", role="ic", zone="mcu_b"),
            # Multiple shared-rail 100nF decaps: infer.draft alone leaves all 4 as uncertain target questions!
            PlanPart(refdes="C5", lib_ref="C", value="100nF", role="decap", zone="mcu_a"),
            PlanPart(refdes="C6", lib_ref="C", value="100nF", role="decap", zone="mcu_a"),
            PlanPart(refdes="C7", lib_ref="C", value="100nF", role="decap", zone="mcu_b"),
            PlanPart(refdes="C8", lib_ref="C", value="100nF", role="decap", zone="mcu_b"),
            PlanPart(refdes="Y1", lib_ref="Crystal", value="12MHz", role="crystal", zone="mcu_a"),
            PlanPart(refdes="C9", lib_ref="C", value="18pF", role="crystal_load_cap", zone="mcu_a"),
            PlanPart(refdes="C10", lib_ref="C", value="18pF", role="crystal_load_cap", zone="mcu_a"),
        ],
        nets=[
            PlanNet(name="VIN", is_power=True, role="high_current",
                    pins=[PinRef(refdes="J1", pin="1"), PinRef(refdes="C1", pin="1"), PinRef(refdes="C2", pin="1"), PinRef(refdes="U1", pin="1")]),
            PlanNet(name="SW", role="switch",
                    pins=[PinRef(refdes="U1", pin="2"), PinRef(refdes="L1", pin="1"), PinRef(refdes="C4", pin="1")]),
            PlanNet(name="BOOT", role="control",
                    pins=[PinRef(refdes="U1", pin="3"), PinRef(refdes="C4", pin="2")]),
            PlanNet(name="FB", role="feedback",
                    pins=[PinRef(refdes="U1", pin="4"), PinRef(refdes="R1", pin="2"), PinRef(refdes="R2", pin="1")]),
            PlanNet(name="+3V3", is_power=True, role="high_current",
                    pins=[
                        PinRef(refdes="L1", pin="2"), PinRef(refdes="C3", pin="1"), PinRef(refdes="R1", pin="1"),
                        PinRef(refdes="U2", pin="1"), PinRef(refdes="U3", pin="1"),
                        PinRef(refdes="C5", pin="1"), PinRef(refdes="C6", pin="1"),
                        PinRef(refdes="C7", pin="1"), PinRef(refdes="C8", pin="1"),
                    ]),
            PlanNet(name="USB_DP", role="differential",
                    pins=[PinRef(refdes="U2", pin="2"), PinRef(refdes="U3", pin="2")]),
            PlanNet(name="USB_DN", role="differential",
                    pins=[PinRef(refdes="U2", pin="3"), PinRef(refdes="U3", pin="3")]),
            PlanNet(name="XTAL_IN", role="clock",
                    pins=[PinRef(refdes="Y1", pin="1"), PinRef(refdes="C9", pin="1"), PinRef(refdes="U2", pin="4")]),
            PlanNet(name="XTAL_OUT", role="clock",
                    pins=[PinRef(refdes="Y1", pin="2"), PinRef(refdes="C10", pin="1"), PinRef(refdes="U2", pin="5")]),
            PlanNet(name="GND", is_ground=True,
                    pins=[
                        PinRef(refdes="J1", pin="2"), PinRef(refdes="C1", pin="2"), PinRef(refdes="C2", pin="2"),
                        PinRef(refdes="U1", pin="5"), PinRef(refdes="C3", pin="2"), PinRef(refdes="R2", pin="2"),
                        PinRef(refdes="U2", pin="6"), PinRef(refdes="U3", pin="4"),
                        PinRef(refdes="C5", pin="2"), PinRef(refdes="C6", pin="2"),
                        PinRef(refdes="C7", pin="2"), PinRef(refdes="C8", pin="2"),
                        PinRef(refdes="C9", pin="2"), PinRef(refdes="C10", pin="2"),
                    ]),
        ],
        design_rules=[
            DesignRuleDelta(rule_type="width", net="SW", preferred_width_mils=30.0),
            DesignRuleDelta(rule_type="width", net="+3V3", preferred_width_mils=25.0),
            DesignRuleDelta(rule_type="clearance", from_net="SW", to_net="FB", gap_mils=20.0),
        ],
    )
    assert plan.cross_check() == []

    # Build matching Board IR from the exact same netlist (zero schematic positions so infer.draft faces full ambiguity)
    pads_by_ref: dict[str, list[Pad]] = {p.refdes: [] for p in plan.parts}
    for net in plan.nets:
        for pr in net.pins:
            idx = len(pads_by_ref[pr.refdes])
            pads_by_ref[pr.refdes].append(Pad(pr.pin, net.name, (idx * 0.8 - 0.8, 0.0), (0.5, 0.5)))

    fps: list[Footprint] = []
    for k, p in enumerate(plan.parts):
        lib_id = {
            "U1": "Package_TO_SOT_SMD:SOT-23-6",
            "U2": "Package_QFP:LQFP-32",
            "U3": "Package_QFN:QFN-32",
            "J1": "Connector_PinHeader:PinHeader_1x02",
            "L1": "Inductor_SMD:L_6.3x6.3",
            "Y1": "Crystal:Crystal_SMD_3225",
        }.get(p.refdes, "Capacitor_SMD:C_0603" if p.refdes.startswith("C") else "Resistor_SMD:R_0603")
        w, h = (5.0, 5.0) if p.refdes in ("U2", "U3", "L1") else (2.4, 1.4)
        fps.append(Footprint(p.refdes, p.value or p.lib_ref, lib_id, 5.0 + (k % 6) * 8.0, 5.0 + (k // 6) * 8.0,
                             0.0, "F", p.refdes == "J1", pads_by_ref[p.refdes], _cy(w, h)))
    board = derive(Board(
        name="buck_mcu_test",
        outline=[Outline([(0.0, 0.0), (60.0, 0.0), (60.0, 40.0), (0.0, 40.0)])],
        footprints=fps,
        nets=[Net(n.name, "Default", len(n.pins)) for n in plan.nets],
        source={"sha256": "1" * 64},
    ))
    return plan, board


def test_design_plan_to_intent_valid_schema_and_reduces_questions():
    plan, board = _buck_plus_mcu_plan_and_board()

    # 1. Standalone conversion (without Board) must validate against JSON schema
    standalone = design_plan_to_intent(plan, merge_with_draft=False)
    schema_errs = list(validate._validator().iter_errors(standalone))
    assert schema_errs == [], [e.message for e in schema_errs]
    assert standalone["parts"]["U1"]["role"]["value"] == "converter_ic"
    assert standalone["parts"]["L1"]["role"]["value"] == "converter_inductor"
    assert standalone["parts"]["C2"]["role"]["value"] == "regulator_input_cap"
    assert standalone["parts"]["R1"]["role"]["value"] == "converter_control"
    # Law P1: zero raw schematic coordinates leaked into intent JSON
    dumped = json.dumps(standalone)
    assert "x_mm" not in dumped and "y_mm" not in dumped

    # 2. Merged with Board: compare open questions vs raw infer.draft(board)
    draft_only = infer.draft(board)
    bridged = design_plan_to_intent(plan, board, merge_with_draft=True)
    v_bridged = validate.validate(bridged, board)
    assert v_bridged["valid"], v_bridged["errors"]

    q_before = len(draft_only.get("questions") or [])
    q_after = len(bridged.get("questions") or [])
    assert q_before >= 4, f"expected >=4 ambiguous decap target questions in raw draft, got {q_before}"
    reduction = (q_before - q_after) / q_before
    assert reduction >= 0.70, f"expected >=70% open-question reduction, got {q_before} -> {q_after} ({reduction:.1%})"

    # Verify zone-disambiguated decap targets, power chain, diff pair, and matched crystal caps
    assert bridged["parts"]["C5"]["target"]["value"]["ref"] == "U2"
    assert bridged["parts"]["C7"]["target"]["value"]["ref"] == "U3"
    assert any(c["value"]["kind"] == "power_flow" for c in bridged.get("chains", []))
    assert any(p["value"]["positive"] == "USB_DP" and p["value"]["negative"] == "USB_DN"
               for p in bridged.get("diff_pairs", []))
    assert any({mp["value"]["ref_a"], mp["value"]["ref_b"]} == {"C9", "C10"}
               for mp in bridged.get("matched_pairs", []))


def test_design_plan_to_kicad_pro_rules_converts_mils_to_mm(tmp_path: Path):
    plan, _ = _buck_plus_mcu_plan_and_board()
    rules = design_plan_to_kicad_pro_rules(plan)
    by_cls = {c["name"]: c for c in rules["classes"]}
    assert "SW_NODE" in by_cls
    # 30 mils * 0.0254 = 0.762 mm
    assert abs(by_cls["SW_NODE"]["track_width"] - 0.762) < 1e-4
    assert "POWER_HIGH_CURRENT" in by_cls
    # 25 mils * 0.0254 = 0.635 mm
    assert abs(by_cls["POWER_HIGH_CURRENT"]["track_width"] - 0.635) < 1e-4
    assert any("plan_clr_" in r and "0.5080mm" in r for r in rules["dru_rules"])

    pro_file = tmp_path / "demo.kicad_pro"
    pro_file.write_text(json.dumps({"meta": {"filename": "demo.kicad_pro"}}), encoding="utf-8")
    apply_rules_to_kicad_pro(pro_file, plan)
    saved = json.loads(pro_file.read_text(encoding="utf-8"))
    assert saved["meta"]["filename"] == "demo.kicad_pro"
    assert any(c["name"] == "SW_NODE" for c in saved["net_settings"]["classes"])
    assert any(p["pattern"] == "SW" and p["netclass"] == "SW_NODE"
               for p in saved["net_settings"]["netclass_patterns"])

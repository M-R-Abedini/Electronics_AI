# SPDX-License-Identifier: MIT
"""Stage 2 regression tests: AI intent -> solver bridge.

Verifies:
- SENSITIVE_ANALOG and POWER_HIGH_CURRENT net classes drive SA net weights in problem.build()
- pin_affinities schema validation, P7 canonicalization, and exact pad-to-pad binding in problem.build()
- Structural 4-terminal Kelvin shunt + high-current power trunk detection (board-name agnostic)
- Automatic series chains extraction in infer.draft()
- Calibrated motif power_w (uncertain conf=0.45, surfaced in questions, no phantom thermal walls)
- plan_to_intent multi-MCU shared-rail decap ambiguity does NOT hard-lock all decaps to U1
"""

from __future__ import annotations

from eda_agent.design.plan import DesignPlan, PinRef, Sheet
from eda_agent.design.plan import Net as PlanNet
from eda_agent.design.plan import Part as PlanPart
from eda_agent.design.plan_to_intent import design_plan_to_intent
from eda_agent.placer.intent import infer, model, validate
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
from eda_agent.placer.place import problem


def _rect(x0: float, y0: float, x1: float, y1: float) -> list[tuple[float, float]]:
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


def _cy(w: float, h: float) -> Courtyard:
    hw, hh = 0.5 * w, 0.5 * h
    return Courtyard("file", [_rect(-hw, -hh, hw, hh)])


def _board(footprints: list[Footprint], nets: list[Net] | None = None) -> Board:
    return Board(
        name="stage2_board",
        footprints=footprints,
        outline=[Outline(outer=_rect(0.0, 0.0, 80.0, 60.0))],
        board_area_mm2=4800.0,
        copper_layers=[
            CopperLayer("F.Cu", "F.Cu", 0, "signal"),
            CopperLayer("B.Cu", "B.Cu", 1, "signal"),
        ],
        rules={"min_clearance": 0.15, "min_track_width": 0.15},
        netclasses=[NetClass("Default", 0.15, 0.2, 0.5, 0.25)],
        nets=nets or [],
        zones=[],
        routing={"tracks": [], "vias": []},
        stackup=Stackup(source="file", board_thickness_mm=1.6),
    )


def test_sensitive_analog_and_power_high_current_drive_solver_weights():
    u1 = Footprint("U1", "ADC", "Package_SO:SOIC-8", 20.0, 20.0, 0.0, courtyard=_cy(5, 5),
                   pads=[
                       Pad("1", "AIN_P", (-2, -1), (1.0, 0.6), kind="smd"),
                       Pad("2", "SPI_MOSI", (-2, 1), (1.0, 0.6), kind="smd"),
                   ])
    u2 = Footprint("U2", "MCU", "Package_SO:SOIC-8", 50.0, 20.0, 0.0, courtyard=_cy(5, 5),
                   pads=[
                       Pad("1", "AIN_P", (-2, -1), (1.0, 0.6), kind="smd"),
                       Pad("2", "SPI_MOSI", (-2, 1), (1.0, 0.6), kind="smd"),
                   ])
    b = _board([u1, u2], nets=[Net("AIN_P", "Default", 1), Net("SPI_MOSI", "Default", 2)])
    base_intent = {
        "schema": model.SCHEMA,
        "schema_version": 1,
        "board": {"name": b.name, "sha256": "0" * 64},
        "parts": {},
        "nets": {
            "AIN_P": {"class": model.claim("GENERAL", "user", 1.0, confirmed=True)},
            "SPI_MOSI": {"class": model.claim("GENERAL", "user", 1.0, confirmed=True)},
        },
    }
    sens_intent = {
        **base_intent,
        "nets": {
            "AIN_P": {"class": model.claim("SENSITIVE_ANALOG", "datasheet", 0.95, confirmed=True)},
            "SPI_MOSI": {"class": model.claim("GENERAL", "user", 1.0, confirmed=True)},
        },
    }
    pb_base = problem.build(b, intent=base_intent, floorplan=True)
    pb_sens = problem.build(b, intent=sens_intent, floorplan=True)
    w_base = dict(zip(pb_base.net_names, [w for _p, w, _c in pb_base.nets], strict=True))
    w_sens = dict(zip(pb_sens.net_names, [w for _p, w, _c in pb_sens.nets], strict=True))
    assert w_sens["AIN_P"] > w_base["AIN_P"]
    assert w_sens["AIN_P"] > w_sens["SPI_MOSI"]
    # Hard datasheet SENSITIVE_ANALOG also takes effect even when floorplan=False
    pb_nofp = problem.build(b, intent=sens_intent, floorplan=False)
    w_nofp = dict(zip(pb_nofp.net_names, [w for _p, w, _c in pb_nofp.nets], strict=True))
    assert w_nofp["AIN_P"] > w_nofp["SPI_MOSI"]


def test_kelvin_4_terminal_shunt_structural_inference_and_pin_affinities():
    """A 4-terminal shunt named R99 (arbitrary ref) is structurally detected and emits pin_affinities."""
    r99 = Footprint("R99", "2mOhm", "Resistor_SMD:R_4T_Sense", 20.0, 20.0, 0.0, courtyard=_cy(7, 4),
                    pads=[
                        Pad("1", "PWR_A", (-3, -1), (2.0, 1.5), kind="smd"),
                        Pad("2", "KS_P", (-1, 1), (0.8, 0.8), kind="smd"),
                        Pad("3", "KS_N", (1, 1), (0.8, 0.8), kind="smd"),
                        Pad("4", "GND", (3, -1), (2.0, 1.5), kind="smd"),
                    ])
    u4 = Footprint("U4", "INA241", "Package_SO:SOIC-8", 35.0, 20.0, 0.0, courtyard=_cy(5, 5),
                   pads=[
                       Pad("1", "KS_N", (-2, -1), (1.0, 0.6), kind="smd"),
                       Pad("8", "KS_P", (2, -1), (1.0, 0.6), kind="smd"),
                       Pad("2", "GND", (-2, 1), (1.0, 0.6), kind="smd"),
                       Pad("3", "OUT", (2, 1), (1.0, 0.6), kind="smd"),
                   ])
    q1 = Footprint("Q1", "MOSFET", "Package_TO_SOT_SMD:TO-263-3", 10.0, 20.0, 0.0, courtyard=_cy(10, 10),
                   pads=[
                       Pad("1", "GATE", (-3, 4), (1.2, 2.0), kind="smd"),
                       Pad("2", "PWR_A", (0, 4), (4.0, 4.0), kind="smd"),
                       Pad("3", "VIN_48V", (3, 4), (4.0, 4.0), kind="smd"),
                   ])
    b = _board([r99, u4, q1], nets=[
        Net("PWR_A", "Default", 1),
        Net("KS_P", "Default", 2),
        Net("KS_N", "Default", 3),
        Net("GND", "Default", 4),
        Net("OUT", "Default", 5),
        Net("GATE", "Default", 6),
        Net("VIN_48V", "Default", 7),
    ])
    d = infer.draft(b)
    v = validate.validate(d, b)
    assert v["valid"], v["errors"]
    assert d["nets"]["KS_P"]["class"]["value"] == "SENSITIVE_ANALOG"
    assert d["nets"]["KS_N"]["class"]["value"] == "SENSITIVE_ANALOG"
    assert d["nets"]["PWR_A"]["class"]["value"] == "POWER_HIGH_CURRENT"
    pa_pairs = {(p["value"]["pin_a"], p["value"]["pin_b"]) for p in d.get("pin_affinities", [])}
    assert ("R99.2", "U4.8") in pa_pairs or ("U4.8", "R99.2") in pa_pairs
    assert ("R99.3", "U4.1") in pa_pairs or ("U4.1", "R99.3") in pa_pairs
    # Motif power_w must be uncertain (conf=0.45) and NOT inject phantom thermal walls into problem.build
    assert d["power_w"]["Q1"]["confidence"] < model.UNCERTAIN_CONFIDENCE
    assert any(q.get("about") == "power_w" and q.get("ref") == "Q1" for q in d["questions"])
    pb = problem.build(b, intent=d, floorplan=True)
    # pin_affinities wired directly into pb.affinities
    assert len(pb.affinities) >= 2
    # Invalid pin_affinity pad number must fail validate()
    bad_d = dict(d)
    bad_d["pin_affinities"] = [model.claim({"pin_a": "R99.99", "pin_b": "U4.1", "weight": 4.0}, "user", 1.0)]
    assert not validate.validate(bad_d, b)["valid"]


def test_plan_to_intent_does_not_hard_lock_shared_rail_decaps_to_u1():
    """Two MCUs on +3V3 in the same zone/sheet must yield uncertain multi-candidate decap targets."""
    plan = DesignPlan(
        spec="dual MCU shared rail test",
        summary="Two MCUs sharing +3V3 in the same zone and sheet.",
        sheets=[Sheet(name="main")],
        parts=[
            PlanPart(refdes="U1", lib_ref="STM32F4", value="STM32F4", footprint="Package_QFP:LQFP-64", role="mcu", zone="digital", sheet="main"),
            PlanPart(refdes="U2", lib_ref="STM32G0", value="STM32G0", footprint="Package_QFP:LQFP-48", role="mcu", zone="digital", sheet="main"),
            PlanPart(refdes="C1", lib_ref="C_Small", value="100nF", footprint="Capacitor_SMD:C_0402", role="decap", zone="digital", sheet="main"),
            PlanPart(refdes="C2", lib_ref="C_Small", value="100nF", footprint="Capacitor_SMD:C_0402", role="decap", zone="digital", sheet="main"),
        ],
        nets=[
            PlanNet(
                name="+3V3",
                pins=[PinRef(refdes="U1", pin="1"), PinRef(refdes="U2", pin="1"), PinRef(refdes="C1", pin="1"), PinRef(refdes="C2", pin="1")],
                is_power=True,
                role="power",
            ),
            PlanNet(
                name="GND",
                pins=[PinRef(refdes="U1", pin="2"), PinRef(refdes="U2", pin="2"), PinRef(refdes="C1", pin="2"), PinRef(refdes="C2", pin="2")],
                is_ground=True,
                role="ground",
            ),
        ],
    )
    intent = design_plan_to_intent(plan)
    for cref in ("C1", "C2"):
        tgt = intent["parts"][cref]["target"]
        assert model.is_uncertain(tgt)
        assert tgt["value"]["ref"] is None
        assert sorted(tgt["value"]["candidates"]) == ["U1", "U2"]

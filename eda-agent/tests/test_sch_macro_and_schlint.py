# SPDX-License-Identifier: Apache-2.0
"""Phase 4.3 Gate: sch_macro_edit, 12 electrical/BOM/datasheet schlint rules, and Delta ERC."""

from __future__ import annotations

from pathlib import Path

from eda_agent.core.kicad_schematic_audit import audit_schematic_rules, run_delta_erc
from eda_agent.core.sch_macro_edit import MacroEditOp, apply_sch_macro_edits

BUGGY_SCH = """\
(kicad_sch
  (version 20231120)
  (generator "eeschema")
  (uuid "00000000-0000-4000-8000-000000000001")
  (paper "A4")
  (lib_symbols
    (symbol "Device:R"
      (symbol "R_1_1"
        (pin passive line (at 0 3.81 270) (length 1.27) (name "~" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
        (pin passive line (at 0 -3.81 90) (length 1.27) (name "~" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))
      )
    )
    (symbol "Device:LED"
      (symbol "LED_1_1"
        (pin passive line (at -3.81 0 0) (length 1.27) (name "K" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
        (pin passive line (at 3.81 0 180) (length 1.27) (name "A" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))
      )
    )
    (symbol "MCU:TestMCU"
      (symbol "TestMCU_1_1"
        (pin power_in line (at 0 5.08 270) (length 2.54) (name "VDD" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
        (pin bidirectional line (at 10.16 0 180) (length 2.54) (name "SDA" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))
      )
    )
    (symbol "power:+3V3" (power)
      (symbol "+3V3_1_1"
        (pin power_in line (at 0 0 90) (length 0) (name "+3V3" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
      )
    )
    (symbol "power:GND" (power)
      (symbol "GND_1_1"
        (pin power_in line (at 0 0 270) (length 0) (name "GND" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
      )
    )
  )
  (wire (pts (xy 50 50) (xy 60 50)) (stroke (width 0) (type default)))
  (wire (pts (xy 20 80) (xy 30 80)) (stroke (width 0) (type default)))
  (label "I2C_SDA" (at 60 50 0))
  (label "NRST" (at 30 80 0))
  (label "FLOATING_SIG" (at 120 120 0))
  (wire (pts (xy 10 10) (xy 20 10)) (stroke (width 0) (type default)))
  (symbol (lib_id "power:+3V3") (at 10 10 0) (unit 1)
    (property "Reference" "#PWR01" (at 10 8 0))
    (property "Value" "+3V3" (at 10 6 0))
  )
  (symbol (lib_id "power:GND") (at 20 10 0) (unit 1)
    (property "Reference" "#PWR02" (at 20 12 0))
    (property "Value" "GND" (at 20 14 0))
  )
  (symbol (lib_id "MCU:TestMCU") (at 50 50 0) (unit 1)
    (property "Reference" "U1" (at 50 40 0))
    (property "Value" "STM32F103" (at 50 60 0))
    (property "Footprint" "" (at 50 62 0))
  )
  (symbol (lib_id "Device:R") (at 80 50 0) (unit 1)
    (property "Reference" "R?" (at 80 48 0))
    (property "Value" "~" (at 80 52 0))
    (property "Footprint" "Resistor_SMD:R_0603" (at 80 54 0))
  )
  (symbol (lib_id "Device:R") (at 90 50 0) (unit 1)
    (property "Reference" "R1" (at 90 48 0))
    (property "Value" "10k" (at 90 52 0))
    (property "Footprint" "Resistor_SMD:R_0603" (at 90 54 0))
  )
  (symbol (lib_id "Device:R") (at 100 50 0) (unit 1)
    (property "Reference" "R1" (at 100 48 0))
    (property "Value" "10k" (at 100 52 0))
    (property "Footprint" "Resistor_SMD:R_0603" (at 100 54 0))
  )
  (symbol (lib_id "Device:LED") (at 15 10 0) (unit 1)
    (property "Reference" "D1" (at 15 6 0))
    (property "Value" "LED_Green" (at 15 14 0))
    (property "Footprint" "LED_SMD:LED_0603" (at 15 16 0))
  )
  (wire (pts (xy 10 10) (xy 11.19 10)) (stroke (width 0) (type default)))
  (wire (pts (xy 18.81 10) (xy 20 10)) (stroke (width 0) (type default)))
)
"""


def test_all_12_schlint_rules_detect_real_defects():
    rep = audit_schematic_rules(
        BUGGY_SCH,
        datasheet_checks=[
            {"ref": "U1", "requirement": "BOOT0 10k pulldown required", "page": "p.34", "status": "fail"},
            {"ref": "U1", "requirement": "VDDA ferrite bead", "page": "p.52", "status": "pass"},
        ],
    )
    assert rep["ok"] is False
    rule_ids = {f["rule_id"] for f in rep["findings"]}
    expected = {
        "SCH01_UNANNOTATED_REF",
        "SCH02_DUPLICATE_REF",
        "SCH03_MISSING_FOOTPRINT",
        "SCH04_MISSING_VALUE",
        "SCH05_MISSING_MPN_OR_LCSC",
        "SCH06_IC_MISSING_DECOUPLING",
        "SCH07_I2C_MISSING_PULLUP",
        "SCH08_LED_MISSING_CURRENT_LIMIT",
        "SCH09_RESET_MISSING_PULLUP",
        "SCH10_POWER_RAIL_SHORT",
        "SCH11_FLOATING_LABEL",
        "SCH12_DATASHEET_PAGE_CHECK",
    }
    assert expected.issubset(rule_ids), f"Missing schlint rules: {expected - rule_ids}"
    ds_finding = next(f for f in rep["findings"] if f["rule_id"] == "SCH12_DATASHEET_PAGE_CHECK")
    assert ds_finding["datasheet_page"] == "p.34"


def test_delta_erc_separates_baseline_from_regressions_and_fixes():
    before = {
        "sheets": [{
            "path": "/",
            "violations": [
                {"type": "power_pin_not_driven", "severity": "error", "description": "PWR_FLAG missing on +3V3"},
                {"type": "pin_not_connected", "severity": "error", "description": "U1 pin 5 unconnected"},
            ],
        }]
    }
    after_fixed = {
        "sheets": [{
            "path": "/",
            "violations": [
                {"type": "power_pin_not_driven", "severity": "error", "description": "PWR_FLAG missing on +3V3"},
            ],
        }]
    }
    after_regressed = {
        "sheets": [{
            "path": "/",
            "violations": [
                {"type": "power_pin_not_driven", "severity": "error", "description": "PWR_FLAG missing on +3V3"},
                {"type": "pin_not_connected", "severity": "error", "description": "U1 pin 5 unconnected"},
                {"type": "pin_to_pin", "severity": "error", "description": "Output drives output"},
            ],
        }]
    }
    res_ok = run_delta_erc(before, after_fixed)
    assert res_ok["passed"] is True
    assert res_ok["new_error_count"] == 0
    assert len(res_ok["resolved_violations"]) == 1

    res_bad = run_delta_erc(before, after_regressed)
    assert res_bad["passed"] is False
    assert res_bad["new_error_count"] == 1
    assert res_bad["new_violations"][0]["type"] == "pin_to_pin"


def test_sch_macro_edit_updates_properties_labels_dnp_and_no_connect_preserving_wiring(tmp_path: Path):
    sch = tmp_path / "board.kicad_sch"
    sch.write_text(BUGGY_SCH, encoding="utf-8")
    out = tmp_path / "board_edited.kicad_sch"

    res = apply_sch_macro_edits(
        sch,
        [
            MacroEditOp("set_property", target="U1", key="Footprint", value="Package_QFP:LQFP-48_7x7mm_P0.5mm"),
            MacroEditOp("set_property", target="U1", key="MPN", value="STM32F103C8T6", hidden=True),
            MacroEditOp("set_dnp", target="D1", value=True),
            MacroEditOp("rename_net_label", target="FLOATING_SIG", value="SPARE_TP"),
            MacroEditOp("add_no_connect", value=(60.16, 50.0)),
        ],
        out_path=out,
    )
    assert res.ok is True
    assert res.operations_applied == 5
    assert res.deletion_gate["passed"] is True

    edited_txt = out.read_text(encoding="utf-8")
    assert "Package_QFP:LQFP-48_7x7mm_P0.5mm" in edited_txt
    assert '(property "MPN" "STM32F103C8T6"' in edited_txt
    assert "(dnp yes)" in edited_txt
    assert '(label "SPARE_TP"' in edited_txt and '"FLOATING_SIG"' not in edited_txt
    assert "(no_connect (at 60.16 50.0)" in edited_txt

    # Verify SCH03 & SCH05 on U1 were actually resolved by the macro edit!
    after_audit = audit_schematic_rules(out)
    u1_rules = {f["rule_id"] for f in after_audit["findings"] if f["ref"] == "U1"}
    assert "SCH03_MISSING_FOOTPRINT" not in u1_rules
    assert "SCH05_MISSING_MPN_OR_LCSC" not in u1_rules


def test_sch10_does_not_false_positive_on_kicad_pwr_flag():
    sch = """\
(kicad_sch
  (version 20231120)
  (lib_symbols
    (symbol "power:+12V" (power) (symbol "+12V_1_1" (pin power_in line (at 0 0 90) (length 0) (name "+12V") (number "1"))))
    (symbol "power:GND" (power) (symbol "GND_1_1" (pin power_in line (at 0 0 270) (length 0) (name "GND") (number "1"))))
    (symbol "power:PWR_FLAG" (power) (symbol "PWR_FLAG_1_1" (pin power_out line (at 0 0 90) (length 0) (name "pwr") (number "1"))))
  )
  (wire (pts (xy 10 10) (xy 20 10)))
  (wire (pts (xy 10 30) (xy 20 30)))
  (symbol (lib_id "power:+12V") (at 10 10 0) (unit 1) (property "Reference" "#PWR01") (property "Value" "+12V"))
  (symbol (lib_id "power:PWR_FLAG") (at 20 10 0) (unit 1) (property "Reference" "#FLG01") (property "Value" "PWR_FLAG"))
  (symbol (lib_id "power:GND") (at 10 30 0) (unit 1) (property "Reference" "#PWR02") (property "Value" "GND"))
  (symbol (lib_id "power:PWR_FLAG") (at 20 30 0) (unit 1) (property "Reference" "#FLG02") (property "Value" "PWR_FLAG"))
)
"""
    rep = audit_schematic_rules(sch)
    assert not any(f["rule_id"] == "SCH10_POWER_RAIL_SHORT" for f in rep["findings"])

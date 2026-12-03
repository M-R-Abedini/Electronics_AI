# SPDX-License-Identifier: Apache-2.0
"""Phase 4.1 Gate: IPC-7351B footprints (zero Rescue under kicad-cli fp upgrade, 55-65% paste grid) + multi-unit .kicad_sym."""

from __future__ import annotations

import pytest
from eda_agent.libgen import (
    SymbolUnitSpec,
    build_multi_unit_symbol,
    compute_thermal_paste_grid,
    find_kicad_cli,
    generate_bga,
    generate_chip_passive,
    generate_dual_smd,
    generate_qfn,
    generate_sot,
    verify_footprint_no_rescue,
    verify_symbol_lib_with_kicad_cli,
)

HAS_KICAD_CLI = find_kicad_cli() is not None


def test_qfn_and_dfn_thermal_paste_windowing_strictly_55_to_65_percent():
    for w, h in ((2.0, 2.0), (3.4, 3.4), (5.2, 5.2), (6.0, 4.0), (1.3, 1.3)):
        grid = compute_thermal_paste_grid(w, h)
        assert 0.55 <= grid.coverage_ratio <= 0.65, (
            f"Thermal pad {w}x{h} paste coverage {grid.coverage_ratio:.4f} outside [0.55, 0.65]"
        )
        assert len(grid.paste_pads) == grid.cols * grid.rows
        assert all(p.layers == ("F.Paste",) and p.number == "" for p in grid.paste_pads)


def test_all_ipc7351_families_emit_standard_silk_layers_never_silkscreen():
    fps = [
        generate_qfn("QFN-32_5x5mm", 32, pitch_mm=0.5, body_w_mm=5.0, body_h_mm=5.0, pad_l_mm=0.80, pad_w_mm=0.28, ep_w_mm=3.4, ep_h_mm=3.4, thermal_vias=9),
        generate_dual_smd("DFN-8_3x3mm", 8, pitch_mm=0.65, row_span_mm=2.8, pad_w_mm=0.75, pad_h_mm=0.35, body_w_mm=3.0, body_h_mm=3.0, family="dfn", ep_w_mm=1.6, ep_h_mm=2.2),
        generate_dual_smd("SOIC-8_3.9x4.9mm", 8, pitch_mm=1.27, row_span_mm=5.4, pad_w_mm=1.55, pad_h_mm=0.60, body_w_mm=3.9, body_h_mm=4.9, family="soic"),
        generate_dual_smd("TSSOP-16_4.4x5mm", 16, pitch_mm=0.65, row_span_mm=5.75, pad_w_mm=1.35, pad_h_mm=0.40, body_w_mm=4.4, body_h_mm=5.0, family="tssop"),
        generate_sot("SOT-23-5_IPC", "SOT-23-5"),
        generate_sot("SOT-223_IPC", "SOT-223"),
        generate_bga("BGA-16_4x4", 4, 4, pitch_mm=0.8, ball_diameter_mm=0.4, body_w_mm=4.0, body_h_mm=4.0, skip_balls={"B2", "C3"}),
        generate_chip_passive("R_0402_IPC", preset="0402"),
        generate_chip_passive("C_0603_IPC", preset="0603"),
    ]
    for fp in fps:
        assert '"F.SilkS"' in fp.sexpr
        assert '"F.Silkscreen"' not in fp.sexpr
        assert '"B.Silkscreen"' not in fp.sexpr
        assert '"F.CrtYd"' in fp.sexpr
        assert '"F.Fab"' in fp.sexpr

    # BGA skipped 2 balls -> 14 pads with JEDEC letters
    bga = fps[6]
    assert bga.pad_count == 14
    assert '(pad "A1"' in bga.sexpr and '(pad "B2"' not in bga.sexpr

    # QFN thermal pad paste grid strictly 55-65%
    qfn = fps[0]
    assert qfn.paste_grid is not None
    assert 0.55 <= qfn.paste_grid.coverage_ratio <= 0.65
    assert '(pad "33" smd rect' in qfn.sexpr
    assert '(layers "F.Cu" "F.Mask")' in qfn.sexpr  # Thermal copper pad omits solid F.Paste!


@pytest.mark.skipif(not HAS_KICAD_CLI, reason="kicad-cli not installed")
def test_live_kicad_cli_fp_upgrade_zero_rescue_across_all_families():
    """Real KiCad 10 kicad-cli fp upgrade MUST leave 0 items on Rescue layer."""
    cases = [
        generate_qfn("QFN-32_5x5mm", 32, pitch_mm=0.5, body_w_mm=5.0, body_h_mm=5.0, pad_l_mm=0.80, pad_w_mm=0.28, ep_w_mm=3.4, ep_h_mm=3.4, thermal_vias=4),
        generate_dual_smd("SOIC-8", 8, pitch_mm=1.27, row_span_mm=5.4, pad_w_mm=1.55, pad_h_mm=0.60, body_w_mm=3.9, body_h_mm=4.9, family="soic"),
        generate_dual_smd("TSSOP-16", 16, pitch_mm=0.65, row_span_mm=5.75, pad_w_mm=1.35, pad_h_mm=0.40, body_w_mm=4.4, body_h_mm=5.0, family="tssop"),
        generate_sot("SOT-23-5", "SOT-23-5"),
        generate_bga("BGA-16", 4, 4, pitch_mm=0.8, ball_diameter_mm=0.4, body_w_mm=4.0, body_h_mm=4.0),
        generate_chip_passive("R_0603", preset="0603"),
    ]
    for fp in cases:
        res = verify_footprint_no_rescue(fp.sexpr, name=fp.name)
        assert res["ok"] is True, f"{fp.name} failed kicad-cli fp upgrade: {res}"
        assert res["rescue_count"] == 0, f"{fp.name} had Rescue items: {res}"
        assert "F.SilkS" in res["silk_layers"]

    # Negative control: prove KiCad 10 DOES move invalid "F.Silkscreen" to Rescue!
    broken_fp = cases[-1].sexpr.replace('"F.SilkS"', '"F.Silkscreen"')
    bad_res = verify_footprint_no_rescue(broken_fp, name="broken_silkscreen_control")
    assert bad_res["rescue_count"] > 0, "Expected KiCad 10 fp upgrade to send F.Silkscreen to Rescue"


def test_multi_unit_kicad_sym_generation_and_live_kicad_cli_export():
    units = [
        SymbolUnitSpec(
            unit_index=1,
            pins=[
                {"number": "3", "name": "+", "x_mm": -7.62, "y_mm": 2.54, "angle": 0, "type": "input"},
                {"number": "2", "name": "-", "x_mm": -7.62, "y_mm": -2.54, "angle": 0, "type": "input"},
                {"number": "1", "name": "OUT", "x_mm": 7.62, "y_mm": 0.0, "angle": 180, "type": "output"},
            ],
        ),
        SymbolUnitSpec(
            unit_index=2,
            pins=[
                {"number": "5", "name": "+", "x_mm": -7.62, "y_mm": 2.54, "angle": 0, "type": "input"},
                {"number": "6", "name": "-", "x_mm": -7.62, "y_mm": -2.54, "angle": 0, "type": "input"},
                {"number": "7", "name": "OUT", "x_mm": 7.62, "y_mm": 0.0, "angle": 180, "type": "output"},
            ],
        ),
        SymbolUnitSpec(
            unit_index=3,
            pins=[
                {"number": "8", "name": "V+", "x_mm": 0.0, "y_mm": 5.08, "angle": 270, "type": "power_in"},
                {"number": "4", "name": "V-", "x_mm": 0.0, "y_mm": -5.08, "angle": 90, "type": "power_in"},
            ],
            body_w_mm=7.62,
            body_h_mm=5.08,
        ),
    ]
    sym = build_multi_unit_symbol(
        "LM358_Dual",
        units,
        reference="U",
        footprint="Package_SO:SOIC-8_3.9x4.9mm_P1.27mm",
        datasheet="https://www.ti.com/lit/ds/symlink/lm358.pdf",
        description="Dual Operational Amplifier, 3-unit symbol (A, B, Power)",
        mpn="LM358DR",
    )
    assert sym.unit_count == 3
    assert sym.pin_count == 8
    assert '(symbol "LM358_Dual_1_1"' in sym.sexpr
    assert '(symbol "LM358_Dual_2_1"' in sym.sexpr
    assert '(symbol "LM358_Dual_3_1"' in sym.sexpr

    # Duplicate pin numbers across units MUST be rejected loudly
    with pytest.raises(ValueError, match="Duplicate pin number"):
        build_multi_unit_symbol("BadDual", [units[0], SymbolUnitSpec(2, units[0].pins)])

    if HAS_KICAD_CLI:
        v = verify_symbol_lib_with_kicad_cli(sym.sexpr, name="LM358_Dual")
        assert v["ok"] is True, f"Multi-unit symbol failed kicad-cli validation: {v}"
        assert len(v["svg_files"]) >= 3  # KiCad exports one SVG per unit!

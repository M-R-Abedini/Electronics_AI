# SPDX-License-Identifier: Apache-2.0
"""Datasheet-verified IPC-7351B footprint and multi-unit KiCad symbol synthesis."""

from .ipc7351 import (
    CHIP_PRESETS_MM,
    COURTYARD_EXCESS_MM,
    LAYER_CRTYD_F,
    LAYER_FAB_F,
    LAYER_SILK_B,
    LAYER_SILK_F,
    FootprintResult,
    PadSpec,
    PasteGridReport,
    compute_thermal_paste_grid,
    find_kicad_cli,
    generate_bga,
    generate_chip_passive,
    generate_dual_smd,
    generate_qfn,
    generate_sot,
    verify_footprint_no_rescue,
)
from .multi_unit_sym import (
    MultiUnitSymbolResult,
    SymbolUnitSpec,
    build_multi_unit_symbol,
    verify_symbol_lib_with_kicad_cli,
)

__all__ = [
    "CHIP_PRESETS_MM",
    "COURTYARD_EXCESS_MM",
    "LAYER_CRTYD_F",
    "LAYER_FAB_F",
    "LAYER_SILK_B",
    "LAYER_SILK_F",
    "FootprintResult",
    "MultiUnitSymbolResult",
    "PadSpec",
    "PasteGridReport",
    "SymbolUnitSpec",
    "build_multi_unit_symbol",
    "compute_thermal_paste_grid",
    "find_kicad_cli",
    "generate_bga",
    "generate_chip_passive",
    "generate_dual_smd",
    "generate_qfn",
    "generate_sot",
    "verify_footprint_no_rescue",
    "verify_symbol_lib_with_kicad_cli",
]

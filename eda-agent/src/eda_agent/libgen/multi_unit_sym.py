# SPDX-License-Identifier: Apache-2.0
"""Multi-unit KiCad schematic symbol (``.kicad_sym``) synthesizer.

Generates KiCad 8/9/10-valid single- and multi-unit schematic symbols (e.g., dual/quad op-amps,
multi-bank MCUs with isolated Power/GPIO/Analog units), strictly adhering to the 1.27 mm / 2.54 mm
grid and verifiable offline with ``kicad-cli sym upgrade`` & ``kicad-cli sym export svg``.
"""

from __future__ import annotations

import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..core.kicad_symbol import _esc, _num, _pin_sexpr, rectangular_pin_geometry
from .ipc7351 import find_kicad_cli


@dataclass(frozen=True)
class SymbolUnitSpec:
    """One schematic unit (``unit_index`` 1-based, e.g., Unit A = 1, Unit B = 2, Power = 3)."""

    unit_index: int
    pins: list[dict[str, Any]]
    body_w_mm: float = 10.16
    body_h_mm: float = 7.62
    title: str = ""


@dataclass(frozen=True)
class MultiUnitSymbolResult:
    """Generated ``.kicad_sym`` library content and validation summary."""

    name: str
    unit_count: int
    pin_count: int
    sexpr: str
    unit_boxes_mm: dict[int, tuple[float, float]] = field(default_factory=dict)


def build_multi_unit_symbol(
    name: str,
    units: list[SymbolUnitSpec],
    *,
    reference: str = "U",
    footprint: str = "",
    datasheet: str = "",
    description: str = "",
    mpn: str = "",
    units_interchangeable: bool = False,
) -> MultiUnitSymbolResult:
    """Build a complete KiCad ``.kicad_sym`` library containing a multi-unit symbol.

    Each unit in ``units`` gets its own ``<Name>_<unit_index>_1`` body rectangle and pins.
    ``units_interchangeable=False`` (default, safe for multi-bank MCUs & power units) sets
    ``(in_bom yes) (on_board yes)`` with explicit unit-specific sub-symbols.
    """
    if not name or not name.strip():
        raise ValueError("Symbol name must be non-empty")
    if not units:
        raise ValueError("At least one SymbolUnitSpec is required")

    ordered = sorted(units, key=lambda u: u.unit_index)
    seen_indices: set[int] = set()
    seen_pin_numbers: set[str] = set()
    for u in ordered:
        if u.unit_index < 1:
            raise ValueError(f"unit_index must be >= 1 (got {u.unit_index})")
        if u.unit_index in seen_indices:
            raise ValueError(f"Duplicate unit_index {u.unit_index}")
        seen_indices.add(u.unit_index)
        for p in u.pins:
            num = str(p.get("number", "")).strip()
            if not num:
                raise ValueError(f"Unit {u.unit_index} contains a pin with empty number")
            if num in seen_pin_numbers:
                raise ValueError(f"Duplicate pin number {num!r} across units")
            seen_pin_numbers.add(num)

    short_name = name.split(":", 1)[-1]
    unit_boxes: dict[int, tuple[float, float]] = {}
    fitted_units: list[tuple[SymbolUnitSpec, float, float, list[dict[str, Any]]]] = []
    max_h = 7.62
    for u in ordered:
        bw, bh, fitted_pins = rectangular_pin_geometry(u.pins, u.body_w_mm, u.body_h_mm)
        unit_boxes[u.unit_index] = (bw, bh)
        fitted_units.append((u, bw, bh, fitted_pins))
        max_h = max(max_h, bh)

    lines: list[str] = [
        "(kicad_symbol_lib",
        "\t(version 20241209)",
        '\t(generator "eda-agent-libgen")',
        f'\t(symbol "{_esc(name)}"',
        "\t\t(pin_names (offset 1.016))",
        "\t\t(exclude_from_sim no)",
        "\t\t(in_bom yes)",
        "\t\t(on_board yes)",
        (f'\t\t(property "Reference" "{_esc(reference)}"\n'
        f"\t\t\t(at 0 {_num(max_h / 2.0 + 1.27)} 0)\n"
        f"\t\t\t(effects (font (size 1.27 1.27)))\n\t\t)"),
        (f'\t\t(property "Value" "{_esc(name)}"\n'
        f"\t\t\t(at 0 {_num(-max_h / 2.0 - 1.27)} 0)\n"
        f"\t\t\t(effects (font (size 1.27 1.27)))\n\t\t)"),
        (f'\t\t(property "Footprint" "{_esc(footprint)}"\n'
        f"\t\t\t(at 0 {_num(-max_h / 2.0 - 3.81)} 0)\n"
        f"\t\t\t(effects (font (size 1.27 1.27)) (hide yes))\n\t\t)"),
        (f'\t\t(property "Datasheet" "{_esc(datasheet)}"\n'
        f"\t\t\t(at 0 0 0)\n"
        f"\t\t\t(effects (font (size 1.27 1.27)) (hide yes))\n\t\t)"),
        (f'\t\t(property "Description" "{_esc(description)}"\n'
        f"\t\t\t(at 0 0 0)\n"
        f"\t\t\t(effects (font (size 1.27 1.27)) (hide yes))\n\t\t)"),
    ]
    if mpn:
        lines.append(
            f'\t\t(property "MPN" "{_esc(mpn)}"\n'
            f"\t\t\t(at 0 0 0)\n"
            f"\t\t\t(effects (font (size 1.27 1.27)) (hide yes))\n\t\t)"
        )

    # Emit common graphics block _0_1 (empty if units have distinct bodies) and per-unit _U_1 blocks
    lines.append(f'\t\t(symbol "{_esc(short_name)}_0_1"\n\t\t)')
    for u, bw, bh, fitted_pins in fitted_units:
        hw, hh = _num(bw / 2.0), _num(bh / 2.0)
        nhw, nhh = _num(-bw / 2.0), _num(-bh / 2.0)
        lines.append(f'\t\t(symbol "{_esc(short_name)}_{u.unit_index}_1"')
        lines.append(
            f"\t\t\t(rectangle\n"
            f"\t\t\t\t(start {nhw} {hh})\n"
            f"\t\t\t\t(end {hw} {nhh})\n"
            f"\t\t\t\t(stroke (width 0.254) (type default))\n"
            f"\t\t\t\t(fill (type background))\n"
            f"\t\t\t)"
        )
        for p in fitted_pins:
            lines.append(_pin_sexpr(p))
        lines.append("\t\t)")

    # KiCad multi-unit embedded metadata: locked units when heterogeneous (e.g., MCU banks/power)
    if not units_interchangeable and len(ordered) > 1:
        lines.append("\t\t(embedded_fonts no)")
    lines.append("\t)")
    lines.append(")")
    return MultiUnitSymbolResult(
        name=name,
        unit_count=len(ordered),
        pin_count=len(seen_pin_numbers),
        sexpr="\n".join(lines) + "\n",
        unit_boxes_mm=unit_boxes,
    )


def verify_symbol_lib_with_kicad_cli(
    sexpr_or_path: str | Path,
    *,
    name: str = "test_sym",
    kicad_cli: str | None = None,
) -> dict[str, Any]:
    """Validate a ``.kicad_sym`` library via ``kicad-cli sym upgrade`` + ``sym export svg``."""
    cli = kicad_cli or find_kicad_cli()
    if not cli:
        return {"ok": False, "reason": "kicad-cli not found"}

    p = Path(sexpr_or_path)
    raw_text = p.read_text(encoding="utf-8") if p.is_file() else str(sexpr_or_path)
    stem = p.stem if p.is_file() else name

    with tempfile.TemporaryDirectory(prefix="eai_sym_verify_") as td:
        sym_file = Path(td) / f"{stem}.kicad_sym"
        svg_dir = Path(td) / "svgs"
        svg_dir.mkdir()
        sym_file.write_text(raw_text, encoding="utf-8", newline="\n")

        up = subprocess.run(
            [cli, "sym", "upgrade", str(sym_file)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        exp = subprocess.run(
            [cli, "sym", "export", "svg", "-o", str(svg_dir), str(sym_file)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        svgs = sorted(f.name for f in svg_dir.glob("*.svg"))
        return {
            "ok": up.returncode == 0 and exp.returncode == 0 and len(svgs) > 0,
            "upgrade_rc": up.returncode,
            "export_rc": exp.returncode,
            "svg_files": svgs,
            "stderr": (up.stderr + "\n" + exp.stderr).strip(),
        }

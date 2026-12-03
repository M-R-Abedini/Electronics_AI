# SPDX-License-Identifier: Apache-2.0
"""IPC-7351B datasheet-verified KiCad footprint (.kicad_mod) synthesizer.

Supports:
  - QFN / QFP (with exposed thermal pad + 55-65% windowed solder paste grid + optional thermal vias)
  - DFN / SON / SOIC / TSSOP / SSOP / MSOP (2-row gull-wing or leadless + optional exposed pad)
  - SOT (SOT-23, SOT-23-5, SOT-23-6, SOT-223)
  - BGA (JEDEC row lettering skipping I/O/Q/S/X/Z, depopulated ball skip list, NSMD pad sizing)
  - Chip Passives (0402, 0603, 0805, 1206, 1210, 2512, or custom IPC-7351B dimensions)

CRITICAL KiCad 10 LAYER INVARIANT:
  KiCad footprints MUST use ``"F.SilkS"`` / ``"B.SilkS"`` (never ``"F.Silkscreen"``, which
  ``kicad-cli fp upgrade`` silently moves to the ``Rescue`` layer!). Every generator here emits
  strictly standard KiCad layer names and can be live-verified with ``verify_footprint_no_rescue``.
"""

from __future__ import annotations

import math
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Standard KiCad footprint layer names (verified against KiCad 10.0.8 kicad-cli fp upgrade)
LAYER_SILK_F = "F.SilkS"
LAYER_SILK_B = "B.SilkS"
LAYER_FAB_F = "F.Fab"
LAYER_CRTYD_F = "F.CrtYd"

# IPC-7351B courtyard excess by density level (M=Most, N=Nominal, L=Least), mm
COURTYARD_EXCESS_MM: dict[str, float] = {"M": 0.50, "N": 0.25, "L": 0.12}

# IPC-7351B fillet goals (toe, heel, side) in mm by family and density level
_CHIP_FILLETS_MM: dict[str, tuple[float, float, float]] = {
    "M": (0.55, 0.00, 0.05),
    "N": (0.35, 0.00, 0.00),
    "L": (0.15, 0.00, -0.05),
}
_GULLWING_FILLETS_MM: dict[str, tuple[float, float, float]] = {
    "M": (0.55, 0.45, 0.05),
    "N": (0.35, 0.35, 0.03),
    "L": (0.15, 0.25, 0.01),
}
_QFN_FILLETS_MM: dict[str, tuple[float, float, float]] = {
    "M": (0.40, 0.00, 0.00),
    "N": (0.30, 0.00, -0.04),
    "L": (0.20, 0.00, -0.04),
}

# JEDEC BGA row alphabet (explicitly skips I, O, Q, S, X, Z)
_BGA_LETTERS = "ABCDEFGHJKLMNPRTUVWY"

# Standard imperial chip passive package dimensions: (body_l_mm, body_w_mm, term_l_mm, crtyd_excess_mm)
CHIP_PRESETS_MM: dict[str, tuple[float, float, float, float]] = {
    "0201": (0.60, 0.30, 0.15, 0.10),
    "0402": (1.00, 0.50, 0.25, 0.15),
    "0603": (1.60, 0.80, 0.35, 0.25),
    "0805": (2.00, 1.25, 0.45, 0.25),
    "1206": (3.20, 1.60, 0.50, 0.25),
    "1210": (3.20, 2.50, 0.50, 0.25),
    "2010": (5.00, 2.50, 0.60, 0.25),
    "2512": (6.35, 3.20, 0.60, 0.25),
}


@dataclass(frozen=True)
class PadSpec:
    """Single KiCad footprint pad definition (all units in mm)."""

    number: str
    x_mm: float
    y_mm: float
    w_mm: float
    h_mm: float
    shape: str = "roundrect"  # "rect" | "roundrect" | "circle" | "oval"
    kind: str = "smd"  # "smd" | "thru_hole"
    layers: tuple[str, ...] = ("F.Cu", "F.Paste", "F.Mask")
    drill_mm: float = 0.0
    roundrect_rratio: float = 0.25


@dataclass(frozen=True)
class PasteGridReport:
    """Computed QFN/DFN thermal-pad solder paste windowing metrics."""

    thermal_w_mm: float
    thermal_h_mm: float
    cols: int
    rows: int
    window_w_mm: float
    window_h_mm: float
    web_mm: float
    coverage_ratio: float
    paste_pads: tuple[PadSpec, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class FootprintResult:
    """Generated IPC-7351B footprint S-expression plus structured geometry metadata."""

    name: str
    family: str
    sexpr: str
    pad_count: int
    courtyard_bbox_mm: tuple[float, float, float, float]
    paste_grid: PasteGridReport | None = None


def _esc(text: str) -> str:
    return str(text).replace("\\", "\\\\").replace('"', '\\"')


def _fmt(v: float) -> str:
    r = round(float(v), 4)
    if abs(r) < 1e-7:
        r = 0.0
    s = f"{r:.4f}".rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def _round_grid(v: float, step: float = 0.01) -> float:
    return round(round(v / step) * step, 4)


def _ceil_grid(v: float, step: float = 0.05) -> float:
    return round(math.ceil((v - 1e-9) / step) * step, 4)


def compute_thermal_paste_grid(
    ep_w_mm: float,
    ep_h_mm: float,
    *,
    target_coverage: float = 0.60,
    min_web_mm: float = 0.25,
    edge_inset_mm: float = 0.12,
    center_x: float = 0.0,
    center_y: float = 0.0,
) -> PasteGridReport:
    """Subdivide a QFN/DFN exposed thermal pad into a 55-65% windowed paste aperture grid.

    Returns paste-only pads (``number=""``, ``layers=("F.Paste",)``) whose total aperture area
    divided by ``ep_w_mm * ep_h_mm`` sits cleanly inside ``[0.55, 0.65]`` (default target 60%).
    """
    if ep_w_mm <= 0 or ep_h_mm <= 0:
        raise ValueError("Exposed pad dimensions must be positive")
    target = max(0.56, min(0.64, float(target_coverage)))

    # Choose grid subdivisions so each stencil aperture stays well-behaved (~0.8-2.0 mm)
    cols = max(2, round(ep_w_mm / 1.4)) if ep_w_mm >= 1.6 else 1
    rows = max(2, round(ep_h_mm / 1.4)) if ep_h_mm >= 1.6 else 1

    # Solve uniform linear scale alpha = sqrt(target) so (cols*w_cell)*(rows*h_cell) = target * ep_w * ep_h
    # while guaranteeing a clean stencil web >= min_web_mm between neighboring apertures.
    def _try_grid(c: int, r: int) -> tuple[float, float, float, float, float] | None:
        usable_w = ep_w_mm - 2.0 * edge_inset_mm - (c - 1) * min_web_mm
        usable_h = ep_h_mm - 2.0 * edge_inset_mm - (r - 1) * min_web_mm
        if usable_w <= 0.2 or usable_h <= 0.2:
            return None
        max_cov = (usable_w * usable_h) / (ep_w_mm * ep_h_mm)
        if max_cov < 0.55:
            return None
        cov = min(target, max_cov)
        scale = math.sqrt(cov / max_cov)
        win_w = _round_grid((usable_w / c) * scale, 0.01)
        win_h = _round_grid((usable_h / r) * scale, 0.01)
        actual_cov = (c * r * win_w * win_h) / (ep_w_mm * ep_h_mm)
        pitch_x = (ep_w_mm - 2.0 * edge_inset_mm - win_w) / (c - 1) if c > 1 else 0.0
        pitch_y = (ep_h_mm - 2.0 * edge_inset_mm - win_h) / (r - 1) if r > 1 else 0.0
        web = min(
            (pitch_x - win_w) if c > 1 else min_web_mm,
            (pitch_y - win_h) if r > 1 else min_web_mm,
        )
        return win_w, win_h, pitch_x, pitch_y, round(actual_cov, 4) if web >= 0.15 else -1.0

    solved = _try_grid(cols, rows)
    if solved is None or solved[4] < 0.55:
        # Relax to 2x2 or 1x1 with slightly smaller edge inset if thermal pad is tiny
        edge_inset_mm = min(edge_inset_mm, 0.08)
        min_web_mm = min(min_web_mm, 0.18)
        for c_try, r_try in ((2, 2), (2, 1), (1, 2), (1, 1)):
            cand = _try_grid(c_try, r_try)
            if cand is not None and 0.55 <= cand[4] <= 0.65:
                cols, rows, solved = c_try, r_try, cand
                break
        if solved is None or not (0.55 <= solved[4] <= 0.65):
            # Guaranteed exact 60% single centered window fallback for ultra-small exposed pads
            cols, rows = 1, 1
            s = math.sqrt(0.60)
            win_w = _round_grid(ep_w_mm * s, 0.01)
            win_h = _round_grid(ep_h_mm * s, 0.01)
            solved = (win_w, win_h, 0.0, 0.0, round((win_w * win_h) / (ep_w_mm * ep_h_mm), 4))

    win_w, win_h, pitch_x, pitch_y, actual_cov = solved
    pads: list[PadSpec] = []
    start_x = center_x - 0.5 * (cols - 1) * pitch_x
    start_y = center_y - 0.5 * (rows - 1) * pitch_y
    for r_i in range(rows):
        for c_i in range(cols):
            pads.append(
                PadSpec(
                    number="",
                    x_mm=round(start_x + c_i * pitch_x, 4),
                    y_mm=round(start_y + r_i * pitch_y, 4),
                    w_mm=win_w,
                    h_mm=win_h,
                    shape="rect",
                    kind="smd",
                    layers=("F.Paste",),
                )
            )
    actual_web = round(
        min(
            (pitch_x - win_w) if cols > 1 else min_web_mm,
            (pitch_y - win_h) if rows > 1 else min_web_mm,
        ),
        4,
    )
    return PasteGridReport(
        thermal_w_mm=ep_w_mm,
        thermal_h_mm=ep_h_mm,
        cols=cols,
        rows=rows,
        window_w_mm=win_w,
        window_h_mm=win_h,
        web_mm=actual_web,
        coverage_ratio=actual_cov,
        paste_pads=tuple(pads),
    )


def _pad_to_sexpr(p: PadSpec) -> str:
    layers_str = " ".join(f'"{ly}"' for ly in p.layers)
    parts = [
        f'\t(pad "{_esc(p.number)}" {p.kind} {p.shape}',
        f"\t\t(at {_fmt(p.x_mm)} {_fmt(p.y_mm)})",
        f"\t\t(size {_fmt(p.w_mm)} {_fmt(p.h_mm)})",
    ]
    if p.kind == "thru_hole" and p.drill_mm > 0:
        parts.append(f"\t\t(drill {_fmt(p.drill_mm)})")
    parts.append(f"\t\t(layers {layers_str})")
    if p.shape == "roundrect":
        parts.append(f"\t\t(roundrect_rratio {_fmt(p.roundrect_rratio)})")
    parts.append("\t)")
    return "\n".join(parts)


def _line(x1: float, y1: float, x2: float, y2: float, layer: str, width: float) -> str:
    return (
        f"\t(fp_line\n"
        f"\t\t(start {_fmt(x1)} {_fmt(y1)})\n"
        f"\t\t(end {_fmt(x2)} {_fmt(y2)})\n"
        f"\t\t(stroke (width {_fmt(width)}) (type solid))\n"
        f'\t\t(layer "{layer}")\n'
        f"\t)"
    )


def _rect(x1: float, y1: float, x2: float, y2: float, layer: str, width: float) -> str:
    return (
        f"\t(fp_rect\n"
        f"\t\t(start {_fmt(x1)} {_fmt(y1)})\n"
        f"\t\t(end {_fmt(x2)} {_fmt(y2)})\n"
        f"\t\t(stroke (width {_fmt(width)}) (type solid))\n"
        f"\t\t(fill none)\n"
        f'\t\t(layer "{layer}")\n'
        f"\t)"
    )


def _circle(cx: float, cy: float, r: float, layer: str, width: float, *, fill: str = "solid") -> str:
    return (
        f"\t(fp_circle\n"
        f"\t\t(center {_fmt(cx)} {_fmt(cy)})\n"
        f"\t\t(end {_fmt(cx + r)} {_fmt(cy)})\n"
        f"\t\t(stroke (width {_fmt(width)}) (type solid))\n"
        f"\t\t(fill {fill})\n"
        f'\t\t(layer "{layer}")\n'
        f"\t)"
    )


def _render_kicad_mod(
    *,
    name: str,
    family: str,
    descr: str,
    tags: str,
    pads: list[PadSpec],
    body_w_mm: float,
    body_h_mm: float,
    crtyd_excess_mm: float,
    silk_elements: list[str],
    fab_elements: list[str] | None = None,
    paste_grid: PasteGridReport | None = None,
    attr: str = "smd",
) -> FootprintResult:
    """Assemble a KiCad 8/9/10-valid ``.kicad_mod`` with strictly standard layer names."""
    all_pads = list(pads)
    xs = [-body_w_mm / 2.0, body_w_mm / 2.0]
    ys = [-body_h_mm / 2.0, body_h_mm / 2.0]
    for p in all_pads:
        xs.extend([p.x_mm - p.w_mm / 2.0, p.x_mm + p.w_mm / 2.0])
        ys.extend([p.y_mm - p.h_mm / 2.0, p.y_mm + p.h_mm / 2.0])

    cx1 = -_ceil_grid(abs(min(xs)) + crtyd_excess_mm, 0.05)
    cy1 = -_ceil_grid(abs(min(ys)) + crtyd_excess_mm, 0.05)
    cx2 = _ceil_grid(max(xs) + crtyd_excess_mm, 0.05)
    cy2 = _ceil_grid(max(ys) + crtyd_excess_mm, 0.05)

    ref_y = round(cy1 - 0.8, 3)
    val_y = round(cy2 + 0.8, 3)

    lines: list[str] = [
        f'(footprint "{_esc(name)}"',
        "\t(version 20240108)",
        '\t(generator "eda-agent-ipc7351b")',
        '\t(layer "F.Cu")',
        f'\t(descr "{_esc(descr)}")',
        f'\t(tags "{_esc(tags)}")',
        f"\t(attr {attr})",
        (f'\t(property "Reference" "REF**"\n'
        f"\t\t(at 0 {_fmt(ref_y)} 0)\n"
        f'\t\t(layer "{LAYER_SILK_F}")\n'
        f"\t\t(effects (font (size 1 1) (thickness 0.15)))\n\t)"),
        (f'\t(property "Value" "{_esc(name)}"\n'
        f"\t\t(at 0 {_fmt(val_y)} 0)\n"
        f'\t\t(layer "{LAYER_FAB_F}")\n'
        f"\t\t(effects (font (size 1 1) (thickness 0.15)))\n\t)"),
        (f'\t(property "Datasheet" ""\n'
        f"\t\t(at 0 0 0)\n"
        f'\t\t(layer "{LAYER_FAB_F}")\n'
        f"\t\t(hide yes)\n"
        f"\t\t(effects (font (size 1.27 1.27) (thickness 0.15)))\n\t)"),
    ]

    # Assembly / Fab body outline with chamfered pin-1 corner
    if fab_elements is not None:
        lines.extend(fab_elements)
    else:
        hw, hh = body_w_mm / 2.0, body_h_mm / 2.0
        cham = min(0.6, hw * 0.35, hh * 0.35)
        lines.extend([
            _line(-hw + cham, -hh, hw, -hh, LAYER_FAB_F, 0.10),
            _line(hw, -hh, hw, hh, LAYER_FAB_F, 0.10),
            _line(hw, hh, -hw, hh, LAYER_FAB_F, 0.10),
            _line(-hw, hh, -hw, -hh + cham, LAYER_FAB_F, 0.10),
            _line(-hw, -hh + cham, -hw + cham, -hh, LAYER_FAB_F, 0.10),
        ])

    # Silkscreen graphics strictly on F.SilkS (never F.Silkscreen!)
    lines.extend(silk_elements)

    # Courtyard strictly on F.CrtYd (0.05 mm stroke per KLC)
    lines.append(_rect(cx1, cy1, cx2, cy2, LAYER_CRTYD_F, 0.05))

    # Copper / mask / paste pads
    for p in all_pads:
        lines.append(_pad_to_sexpr(p))

    lines.append(")")
    return FootprintResult(
        name=name,
        family=family,
        sexpr="\n".join(lines) + "\n",
        pad_count=sum(1 for p in all_pads if p.number != ""),
        courtyard_bbox_mm=(cx1, cy1, cx2, cy2),
        paste_grid=paste_grid,
    )


def generate_chip_passive(
    name: str,
    *,
    preset: str | None = None,
    body_l_mm: float | None = None,
    body_w_mm: float | None = None,
    term_l_mm: float | None = None,
    density: str = "N",
) -> FootprintResult:
    """Generate an IPC-7351B 2-terminal SMD passive footprint (0402/0603/0805/1206/...)."""
    if preset:
        key = preset.strip().upper()
        if key not in CHIP_PRESETS_MM:
            raise ValueError(f"Unknown chip preset {preset!r}; expected one of {sorted(CHIP_PRESETS_MM)}")
        bl, bw, tl, crtyd = CHIP_PRESETS_MM[key]
        body_l_mm = body_l_mm if body_l_mm is not None else bl
        body_w_mm = body_w_mm if body_w_mm is not None else bw
        term_l_mm = term_l_mm if term_l_mm is not None else tl
    else:
        if body_l_mm is None or body_w_mm is None or term_l_mm is None:
            raise ValueError("Provide either preset (e.g. '0603') or body_l_mm, body_w_mm, term_l_mm")
        crtyd = COURTYARD_EXCESS_MM.get(density.upper(), 0.25)

    jt, jh, js = _CHIP_FILLETS_MM.get(density.upper(), _CHIP_FILLETS_MM["N"])
    z_max = body_l_mm + 2.0 * jt
    g_min = max(0.20, body_l_mm - 2.0 * term_l_mm - 2.0 * jh)
    pad_w = _round_grid((z_max - g_min) / 2.0, 0.01)
    pad_h = _round_grid(max(0.25, body_w_mm + 2.0 * js), 0.01)
    cx = _round_grid((g_min + pad_w) / 2.0, 0.01)

    pads = [
        PadSpec("1", -cx, 0.0, pad_w, pad_h, shape="roundrect"),
        PadSpec("2", cx, 0.0, pad_w, pad_h, shape="roundrect"),
    ]
    # Top/bottom silkscreen bars kept strictly outside pads (zero silk-on-pad)
    silk_y = round(max(body_w_mm / 2.0, pad_h / 2.0) + 0.20, 3)
    silk_x = round(max(0.15, (g_min / 2.0) - 0.15), 3)
    silk = [
        _line(-silk_x, -silk_y, silk_x, -silk_y, LAYER_SILK_F, 0.12),
        _line(-silk_x, silk_y, silk_x, silk_y, LAYER_SILK_F, 0.12),
    ]
    fab = [_rect(-body_l_mm / 2.0, -body_w_mm / 2.0, body_l_mm / 2.0, body_w_mm / 2.0, LAYER_FAB_F, 0.10)]
    return _render_kicad_mod(
        name=name,
        family="chip",
        descr=f"IPC-7351B Chip Passive {preset or 'custom'} ({body_l_mm}x{body_w_mm}mm, density={density})",
        tags=f"chip smd ipc7351b {preset or ''}".strip(),
        pads=pads,
        body_w_mm=body_l_mm,
        body_h_mm=body_w_mm,
        crtyd_excess_mm=crtyd,
        silk_elements=silk,
        fab_elements=fab,
    )


def generate_dual_smd(
    name: str,
    pin_count: int,
    *,
    pitch_mm: float,
    row_span_mm: float,
    pad_w_mm: float,
    pad_h_mm: float,
    body_w_mm: float,
    body_h_mm: float,
    family: str = "soic",
    ep_w_mm: float = 0.0,
    ep_h_mm: float = 0.0,
    density: str = "N",
) -> FootprintResult:
    """Generate an IPC-7351B 2-row SMD footprint (SOIC, TSSOP, SSOP, MSOP, DFN, SON)."""
    if pin_count < 2 or pin_count % 2 != 0:
        raise ValueError(f"Dual-row package requires even pin_count >= 2 (got {pin_count})")
    per_side = pin_count // 2
    y_start = -0.5 * (per_side - 1) * pitch_mm
    half_span = row_span_mm / 2.0

    pads: list[PadSpec] = []
    # Left column: pins 1..per_side top->bottom
    for i in range(per_side):
        pads.append(PadSpec(str(i + 1), round(-half_span, 4), round(y_start + i * pitch_mm, 4), pad_w_mm, pad_h_mm))
    # Right column: pins per_side+1..pin_count bottom->top (CCW)
    for i in range(per_side):
        num = per_side + 1 + i
        y = round(y_start + (per_side - 1 - i) * pitch_mm, 4)
        pads.append(PadSpec(str(num), round(half_span, 4), y, pad_w_mm, pad_h_mm))

    paste_report: PasteGridReport | None = None
    if ep_w_mm > 0 and ep_h_mm > 0:
        pads.append(
            PadSpec(
                number=str(pin_count + 1),
                x_mm=0.0,
                y_mm=0.0,
                w_mm=ep_w_mm,
                h_mm=ep_h_mm,
                shape="rect",
                layers=("F.Cu", "F.Mask"),
            )
        )
        paste_report = compute_thermal_paste_grid(ep_w_mm, ep_h_mm)
        pads.extend(paste_report.paste_pads)

    silk_x = round(max(0.2, min(body_w_mm / 2.0, half_span - pad_w_mm / 2.0 - 0.25)), 3)
    silk_y = round(max(body_h_mm / 2.0, abs(y_start) + pad_h_mm / 2.0) + 0.22, 3)
    silk = [
        _line(-silk_x, -silk_y, silk_x, -silk_y, LAYER_SILK_F, 0.12),
        _line(-silk_x, silk_y, silk_x, silk_y, LAYER_SILK_F, 0.12),
        _circle(round(-half_span - pad_w_mm / 2.0 - 0.45, 3), round(y_start, 3), 0.15, LAYER_SILK_F, 0.12),
    ]
    crtyd = COURTYARD_EXCESS_MM.get(density.upper(), 0.25)
    return _render_kicad_mod(
        name=name,
        family=family.lower(),
        descr=f"IPC-7351B {family.upper()}-{pin_count} pitch={pitch_mm}mm (density={density})",
        tags=f"{family.lower()} smd ipc7351b",
        pads=pads,
        body_w_mm=body_w_mm,
        body_h_mm=body_h_mm,
        crtyd_excess_mm=crtyd,
        silk_elements=silk,
        paste_grid=paste_report,
    )


def generate_qfn(
    name: str,
    pin_count: int,
    *,
    pitch_mm: float,
    body_w_mm: float,
    body_h_mm: float,
    pad_l_mm: float,
    pad_w_mm: float,
    row_span_x_mm: float | None = None,
    row_span_y_mm: float | None = None,
    ep_w_mm: float = 0.0,
    ep_h_mm: float = 0.0,
    thermal_vias: int = 0,
    thermal_via_drill_mm: float = 0.30,
    density: str = "N",
) -> FootprintResult:
    """Generate an IPC-7351B 4-sided QFN/QFP with 55-65% thermal paste windowing."""
    if pin_count < 8 or pin_count % 4 != 0:
        raise ValueError(f"QFN/QFP requires pin_count divisible by 4 and >= 8 (got {pin_count})")
    per_side = pin_count // 4
    jt, _, _ = _QFN_FILLETS_MM.get(density.upper(), _QFN_FILLETS_MM["N"])
    span_x = row_span_x_mm if row_span_x_mm is not None else round(body_w_mm + 2.0 * jt - pad_l_mm, 4)
    span_y = row_span_y_mm if row_span_y_mm is not None else round(body_h_mm + 2.0 * jt - pad_l_mm, 4)
    hx, hy = span_x / 2.0, span_y / 2.0
    offset = 0.5 * (per_side - 1) * pitch_mm

    pads: list[PadSpec] = []
    # Side 1 (Left, top->bottom): pins 1..per_side
    for i in range(per_side):
        pads.append(PadSpec(str(i + 1), round(-hx, 4), round(-offset + i * pitch_mm, 4), pad_l_mm, pad_w_mm))
    # Side 2 (Bottom, left->right): pins per_side+1..2*per_side
    for i in range(per_side):
        pads.append(
            PadSpec(str(per_side + 1 + i), round(-offset + i * pitch_mm, 4), round(hy, 4), pad_w_mm, pad_l_mm)
        )
    # Side 3 (Right, bottom->top): pins 2*per_side+1..3*per_side
    for i in range(per_side):
        pads.append(
            PadSpec(str(2 * per_side + 1 + i), round(hx, 4), round(offset - i * pitch_mm, 4), pad_l_mm, pad_w_mm)
        )
    # Side 4 (Top, right->left): pins 3*per_side+1..4*per_side
    for i in range(per_side):
        pads.append(
            PadSpec(str(3 * per_side + 1 + i), round(offset - i * pitch_mm, 4), round(-hy, 4), pad_w_mm, pad_l_mm)
        )

    paste_report: PasteGridReport | None = None
    if ep_w_mm > 0 and ep_h_mm > 0:
        ep_num = str(pin_count + 1)
        # Copper + Solder Mask pad WITHOUT solid paste (paste supplied exclusively by windowed grid!)
        pads.append(
            PadSpec(
                number=ep_num,
                x_mm=0.0,
                y_mm=0.0,
                w_mm=ep_w_mm,
                h_mm=ep_h_mm,
                shape="rect",
                layers=("F.Cu", "F.Mask"),
            )
        )
        paste_report = compute_thermal_paste_grid(ep_w_mm, ep_h_mm)
        pads.extend(paste_report.paste_pads)
        if thermal_vias > 0:
            side_n = max(1, round(math.sqrt(thermal_vias)))
            vx_span = max(0.0, ep_w_mm - 1.0)
            vy_span = max(0.0, ep_h_mm - 1.0)
            for ri in range(side_n):
                for ci in range(side_n):
                    vx = -vx_span / 2.0 + (vx_span * ci / (side_n - 1)) if side_n > 1 else 0.0
                    vy = -vy_span / 2.0 + (vy_span * ri / (side_n - 1)) if side_n > 1 else 0.0
                    pads.append(
                        PadSpec(
                            number=ep_num,
                            x_mm=round(vx, 4),
                            y_mm=round(vy, 4),
                            w_mm=round(thermal_via_drill_mm + 0.30, 4),
                            h_mm=round(thermal_via_drill_mm + 0.30, 4),
                            shape="circle",
                            kind="thru_hole",
                            drill_mm=thermal_via_drill_mm,
                            layers=("*.Cu",),
                        )
                    )

    # Corner L-brackets on F.SilkS kept strictly outside pads + pin-1 dot
    sx = round(max(body_w_mm / 2.0, hx + pad_l_mm / 2.0) + 0.22, 3)
    sy = round(max(body_h_mm / 2.0, hy + pad_l_mm / 2.0) + 0.22, 3)
    tick = min(0.55, max(0.25, sx - offset - pad_w_mm / 2.0 - 0.15))
    silk = [
        # Top-right, bottom-right, bottom-left corner ticks
        _line(sx - tick, -sy, sx, -sy, LAYER_SILK_F, 0.12),
        _line(sx, -sy, sx, -sy + tick, LAYER_SILK_F, 0.12),
        _line(sx - tick, sy, sx, sy, LAYER_SILK_F, 0.12),
        _line(sx, sy, sx, sy - tick, LAYER_SILK_F, 0.12),
        _line(-sx + tick, sy, -sx, sy, LAYER_SILK_F, 0.12),
        _line(-sx, sy, -sx, sy - tick, LAYER_SILK_F, 0.12),
        # Pin-1 marker dot at top-left outside courtyard/pads
        _circle(round(-sx - 0.15, 3), round(-sy - 0.15, 3), 0.18, LAYER_SILK_F, 0.12),
    ]
    crtyd = COURTYARD_EXCESS_MM.get(density.upper(), 0.25)
    return _render_kicad_mod(
        name=name,
        family="qfn",
        descr=f"IPC-7351B QFN-{pin_count} {body_w_mm}x{body_h_mm}mm pitch={pitch_mm}mm EP={ep_w_mm}x{ep_h_mm}mm",
        tags="qfn smd ipc7351b thermal",
        pads=pads,
        body_w_mm=body_w_mm,
        body_h_mm=body_h_mm,
        crtyd_excess_mm=crtyd,
        silk_elements=silk,
        paste_grid=paste_report,
    )


def generate_sot(
    name: str,
    variant: str = "SOT-23",
    *,
    density: str = "N",
) -> FootprintResult:
    """Generate standard IPC-7351B SOT footprints (SOT-23, SOT-23-5, SOT-23-6, SOT-223)."""
    v = variant.strip().upper()
    if v == "SOT-23":
        pads = [
            PadSpec("1", -1.10, -0.95, 1.00, 0.60),
            PadSpec("2", -1.10, 0.95, 1.00, 0.60),
            PadSpec("3", 1.10, 0.00, 1.00, 0.60),
        ]
        bw, bh = 1.30, 2.90
    elif v == "SOT-23-5":
        pads = [
            PadSpec("1", -1.15, -0.95, 1.10, 0.60),
            PadSpec("2", -1.15, 0.00, 1.10, 0.60),
            PadSpec("3", -1.15, 0.95, 1.10, 0.60),
            PadSpec("4", 1.15, 0.95, 1.10, 0.60),
            PadSpec("5", 1.15, -0.95, 1.10, 0.60),
        ]
        bw, bh = 1.60, 2.90
    elif v == "SOT-23-6":
        pads = [
            PadSpec("1", -1.15, -0.95, 1.10, 0.60),
            PadSpec("2", -1.15, 0.00, 1.10, 0.60),
            PadSpec("3", -1.15, 0.95, 1.10, 0.60),
            PadSpec("4", 1.15, 0.95, 1.10, 0.60),
            PadSpec("5", 1.15, 0.00, 1.10, 0.60),
            PadSpec("6", 1.15, -0.95, 1.10, 0.60),
        ]
        bw, bh = 1.60, 2.90
    elif v == "SOT-223":
        pads = [
            PadSpec("1", -3.15, -2.30, 2.00, 0.95),
            PadSpec("2", -3.15, 0.00, 2.00, 0.95),
            PadSpec("3", -3.15, 2.30, 2.00, 0.95),
            PadSpec("4", 3.15, 0.00, 2.00, 3.15, shape="rect"),
        ]
        bw, bh = 3.50, 6.50
    else:
        raise ValueError(f"Unsupported SOT variant {variant!r}; expected SOT-23, SOT-23-5, SOT-23-6, or SOT-223")

    sy = round(bh / 2.0 + 0.22, 3)
    sx = round(bw / 2.0, 3)
    silk = [
        _line(-sx, -sy, sx, -sy, LAYER_SILK_F, 0.12),
        _line(-sx, sy, sx, sy, LAYER_SILK_F, 0.12),
        _circle(round(pads[0].x_mm - pads[0].w_mm / 2.0 - 0.45, 3), round(pads[0].y_mm, 3), 0.15, LAYER_SILK_F, 0.12),
    ]
    return _render_kicad_mod(
        name=name,
        family="sot",
        descr=f"IPC-7351B {v} (density={density})",
        tags=f"sot {v.lower()} smd ipc7351b",
        pads=pads,
        body_w_mm=bw,
        body_h_mm=bh,
        crtyd_excess_mm=COURTYARD_EXCESS_MM.get(density.upper(), 0.25),
        silk_elements=silk,
    )


def _bga_row_name(index: int) -> str:
    base = len(_BGA_LETTERS)
    if index < base:
        return _BGA_LETTERS[index]
    return _BGA_LETTERS[(index // base) - 1] + _BGA_LETTERS[index % base]


def generate_bga(
    name: str,
    rows: int,
    cols: int,
    *,
    pitch_mm: float,
    ball_diameter_mm: float,
    body_w_mm: float,
    body_h_mm: float,
    pad_diameter_mm: float | None = None,
    skip_balls: set[str] | None = None,
    density: str = "N",
) -> FootprintResult:
    """Generate an IPC-7351B NSMD BGA footprint with JEDEC row lettering."""
    if rows < 2 or cols < 2:
        raise ValueError("BGA requires rows >= 2 and cols >= 2")
    # IPC-7351B NSMD reduction (~80% of nominal collapsible ball diameter)
    pad_d = _round_grid(pad_diameter_mm if pad_diameter_mm is not None else ball_diameter_mm * 0.80, 0.01)
    skips = {s.upper() for s in (skip_balls or set())}

    x0 = -0.5 * (cols - 1) * pitch_mm
    y0 = -0.5 * (rows - 1) * pitch_mm
    pads: list[PadSpec] = []
    for r_i in range(rows):
        r_lbl = _bga_row_name(r_i)
        for c_i in range(cols):
            ball_name = f"{r_lbl}{c_i + 1}"
            if ball_name in skips:
                continue
            pads.append(
                PadSpec(
                    number=ball_name,
                    x_mm=round(x0 + c_i * pitch_mm, 4),
                    y_mm=round(y0 + r_i * pitch_mm, 4),
                    w_mm=pad_d,
                    h_mm=pad_d,
                    shape="circle",
                    kind="smd",
                    layers=("F.Cu", "F.Paste", "F.Mask"),
                )
            )

    sx = round(body_w_mm / 2.0 + 0.20, 3)
    sy = round(body_h_mm / 2.0 + 0.20, 3)
    cham = min(0.8, sx * 0.25, sy * 0.25)
    silk = [
        _line(-sx + cham, -sy, sx, -sy, LAYER_SILK_F, 0.12),
        _line(sx, -sy, sx, sy, LAYER_SILK_F, 0.12),
        _line(sx, sy, -sx, sy, LAYER_SILK_F, 0.12),
        _line(-sx, sy, -sx, -sy + cham, LAYER_SILK_F, 0.12),
        _line(-sx, -sy + cham, -sx + cham, -sy, LAYER_SILK_F, 0.12),
        _circle(round(-sx - 0.25, 3), round(-sy - 0.25, 3), 0.18, LAYER_SILK_F, 0.12),
    ]
    return _render_kicad_mod(
        name=name,
        family="bga",
        descr=f"IPC-7351B BGA-{len(pads)} ({rows}x{cols}, pitch={pitch_mm}mm, ball={ball_diameter_mm}mm)",
        tags="bga smd ipc7351b",
        pads=pads,
        body_w_mm=body_w_mm,
        body_h_mm=body_h_mm,
        crtyd_excess_mm=COURTYARD_EXCESS_MM.get(density.upper(), 0.25),
        silk_elements=silk,
    )


def find_kicad_cli() -> str | None:
    """Locate ``kicad-cli`` on PATH or standard Windows/macOS/Linux install paths."""
    found = shutil.which("kicad-cli")
    if found:
        return found
    for cand in (
        r"C:\Program Files\KiCad\10.0\bin\kicad-cli.exe",
        r"C:\Program Files\KiCad\9.0\bin\kicad-cli.exe",
        "/usr/bin/kicad-cli",
        "/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli",
    ):
        if Path(cand).is_file():
            return cand
    return None


def verify_footprint_no_rescue(
    sexpr_or_path: str | Path,
    *,
    name: str = "test_fp",
    kicad_cli: str | None = None,
) -> dict[str, Any]:
    """Run real ``kicad-cli fp upgrade`` on a temp copy and verify ZERO items land on ``Rescue``.

    Returns structured report: ``{ok, rescue_count, silk_layers, cli_path, upgraded_text}``.
    """
    cli = kicad_cli or find_kicad_cli()
    if not cli:
        return {"ok": False, "reason": "kicad-cli not found", "rescue_count": -1}

    p = Path(sexpr_or_path)
    if p.is_file():
        fp_name = p.stem
        raw_text = p.read_text(encoding="utf-8")
    else:
        fp_name = name
        raw_text = str(sexpr_or_path)

    with tempfile.TemporaryDirectory(prefix="eai_fp_upgrade_") as td:
        pretty = Path(td) / "verify.pretty"
        pretty.mkdir()
        mod_file = pretty / f"{fp_name}.kicad_mod"
        mod_file.write_text(raw_text, encoding="utf-8", newline="\n")
        proc = subprocess.run(
            [cli, "fp", "upgrade", str(pretty)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        upgraded = mod_file.read_text(encoding="utf-8")
        rescue_hits = re.findall(r'\(layer\s+"?Rescue"?\)', upgraded)
        silk_layers = sorted(set(re.findall(r'\(layer\s+"([^"]*Silk[^"]*)"\)', upgraded)))
        return {
            "ok": proc.returncode == 0 and len(rescue_hits) == 0,
            "returncode": proc.returncode,
            "rescue_count": len(rescue_hits),
            "silk_layers": silk_layers,
            "cli_path": cli,
            "stderr": proc.stderr.strip(),
            "upgraded_text": upgraded,
        }

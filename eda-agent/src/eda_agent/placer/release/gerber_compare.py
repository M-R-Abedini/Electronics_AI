# SPDX-License-Identifier: Apache-2.0
"""Deterministic Gerber RS-274X rasterization & ``scipy.ndimage`` visual/geometric diff comparator."""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from scipy import ndimage

from eda_agent.units import MM_PER_INCH

_FS_RE = re.compile(r"%FS[LT][AI]X(\d)(\d)Y(\d)(\d)\*%")
_AP_DEF_RE = re.compile(r"%ADD(\d+)([CRO]),([0-9.]+)(?:X([0-9.]+))?[^*]*\*%")
_AP_SEL_RE = re.compile(r"^(?:G54)?D(\d+)\*$")
_COORD_RE = re.compile(r"(?:X([+-]?\d+))?(?:Y([+-]?\d+))?(?:D0?([123]))?\*")

GERBER_EXTS = frozenset({
    ".gbr", ".gtl", ".gbl", ".gts", ".gbs", ".gto", ".gbo", ".gtp", ".gbp", ".gm1", ".gko",
    ".g1", ".g2", ".g3", ".g4", ".g5", ".g6",
})


@dataclass(frozen=True)
class GerberGeometry:
    """Extracted strokes, flashes, and filled regions from one RS-274X Gerber layer (in mm)."""

    segments: list[tuple[float, float, float, float, float]] = field(default_factory=list)  # x1,y1,x2,y2,w
    flashes: list[tuple[float, float, float, float]] = field(default_factory=list)  # x,y,w,h
    regions: list[list[tuple[float, float]]] = field(default_factory=list)

    def bbox_mm(self) -> tuple[float, float, float, float] | None:
        xs: list[float] = []
        ys: list[float] = []
        for x1, y1, x2, y2, w in self.segments:
            r = w / 2.0
            xs.extend([x1 - r, x1 + r, x2 - r, x2 + r])
            ys.extend([y1 - r, y1 + r, y2 - r, y2 + r])
        for x, y, w, h in self.flashes:
            xs.extend([x - w / 2.0, x + w / 2.0])
            ys.extend([y - h / 2.0, y + h / 2.0])
        for poly in self.regions:
            for x, y in poly:
                xs.append(x)
                ys.append(y)
        if not xs:
            return None
        return (min(xs), min(ys), max(xs), max(ys))


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_gerber_geometry(text: str) -> GerberGeometry:
    """Parse basic RS-274X commands (apertures, draws, flashes, G36/G37 regions) into mm."""
    scale = 1.0  # mm default
    x_dec = 6
    y_dec = 6
    apertures: dict[int, tuple[str, float, float]] = {}
    cur_ap: tuple[str, float, float] = ("C", 0.15, 0.15)
    cur_x, cur_y = 0.0, 0.0
    in_region = False
    cur_poly: list[tuple[float, float]] = []

    geom = GerberGeometry()

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("G04"):
            continue
        if "%MOIN*%" in line:
            scale = MM_PER_INCH
            continue
        if "%MOMM*%" in line:
            scale = 1.0
            continue
        m_fs = _FS_RE.search(line)
        if m_fs:
            x_dec = int(m_fs.group(2))
            y_dec = int(m_fs.group(4))
            continue
        m_ap = _AP_DEF_RE.search(line)
        if m_ap:
            code = int(m_ap.group(1))
            shape = m_ap.group(2)
            w = float(m_ap.group(3)) * scale
            h = float(m_ap.group(4)) * scale if m_ap.group(4) else w
            apertures[code] = (shape, w, h)
            continue
        if line.startswith("%"):
            continue
        if line.startswith("G36"):
            in_region = True
            cur_poly = []
            continue
        if line.startswith("G37"):
            if len(cur_poly) >= 3:
                geom.regions.append(cur_poly)
            in_region = False
            cur_poly = []
            continue
        m_sel = _AP_SEL_RE.match(line)
        if m_sel:
            code = int(m_sel.group(1))
            if code >= 10 and code in apertures:
                cur_ap = apertures[code]
            continue

        # Strip optional G01/G02/G03 interpolation prefix before coordinate token
        coord_part = re.sub(r"^G0[123]", "", line)
        m_c = _COORD_RE.match(coord_part)
        if not m_c or (m_c.group(1) is None and m_c.group(2) is None and m_c.group(3) is None):
            continue
        nx = int(m_c.group(1)) / (10**x_dec) * scale if m_c.group(1) is not None else cur_x
        ny = int(m_c.group(2)) / (10**y_dec) * scale if m_c.group(2) is not None else cur_y
        dcode = m_c.group(3) or "1"

        if in_region:
            if dcode == "2":
                if len(cur_poly) >= 3:
                    geom.regions.append(cur_poly)
                cur_poly = [(nx, ny)]
            elif dcode == "1":
                if not cur_poly:
                    cur_poly.append((cur_x, cur_y))
                cur_poly.append((nx, ny))
        else:
            if dcode == "1":
                geom.segments.append((cur_x, cur_y, nx, ny, max(0.05, cur_ap[1])))
            elif dcode == "3":
                geom.flashes.append((nx, ny, max(0.05, cur_ap[1]), max(0.05, cur_ap[2])))
        cur_x, cur_y = nx, ny

    return geom


def rasterize_gerber(
    geom: GerberGeometry,
    bbox_mm: tuple[float, float, float, float],
    *,
    resolution_mm: float = 0.05,
    max_dim_px: int = 2048,
) -> tuple[np.ndarray, float]:
    """Rasterize ``GerberGeometry`` onto a boolean bitmap at ``resolution_mm``/pixel."""
    x0, y0, x1, y1 = bbox_mm
    pad = max(0.5, resolution_mm * 4.0)
    x0 -= pad
    y0 -= pad
    x1 += pad
    y1 += pad
    span_x = max(0.5, x1 - x0)
    span_y = max(0.5, y1 - y0)

    eff_res = max(resolution_mm, span_x / max_dim_px, span_y / max_dim_px)
    w_px = max(8, min(max_dim_px, math.ceil(span_x / eff_res) + 1))
    h_px = max(8, min(max_dim_px, math.ceil(span_y / eff_res) + 1))
    img = np.zeros((h_px, w_px), dtype=bool)

    def _to_px(x: float, y: float) -> tuple[int, int]:
        ix = max(0, min(w_px - 1, round((x - x0) / eff_res)))
        iy = max(0, min(h_px - 1, round((y - y0) / eff_res)))
        return ix, iy

    # Draw flashes
    for fx, fy, fw, fh in geom.flashes:
        ix0, iy0 = _to_px(fx - fw / 2.0, fy - fh / 2.0)
        ix1, iy1 = _to_px(fx + fw / 2.0, fy + fh / 2.0)
        img[min(iy0, iy1) : max(iy0, iy1) + 1, min(ix0, ix1) : max(ix0, ix1) + 1] = True

    # Draw segments
    for sx1, sy1, sx2, sy2, sw in geom.segments:
        dist = math.hypot(sx2 - sx1, sy2 - sy1)
        steps = max(1, math.ceil(dist / (eff_res * 0.5)))
        half_px = max(0, round((sw / 2.0) / eff_res))
        for s in range(steps + 1):
            t = s / steps
            px, py = _to_px(sx1 + t * (sx2 - sx1), sy1 + t * (sy2 - sy1))
            y_lo, y_hi = max(0, py - half_px), min(h_px, py + half_px + 1)
            x_lo, x_hi = max(0, px - half_px), min(w_px, px + half_px + 1)
            img[y_lo:y_hi, x_lo:x_hi] = True

    # Draw polygon region outlines + scanline fill
    for poly in geom.regions:
        if len(poly) < 3:
            continue
        p_xs = [p[0] for p in poly]
        p_ys = [p[1] for p in poly]
        ix0, iy0 = _to_px(min(p_xs), min(p_ys))
        ix1, iy1 = _to_px(max(p_xs), max(p_ys))
        # Rasterize boundary then binary_fill_holes via scipy.ndimage
        sub_h = max(3, iy1 - iy0 + 3)
        sub_w = max(3, ix1 - ix0 + 3)
        sub = np.zeros((sub_h, sub_w), dtype=bool)
        for i in range(len(poly)):
            ax, ay = poly[i]
            bx, by = poly[(i + 1) % len(poly)]
            steps = max(1, math.ceil(math.hypot(bx - ax, by - ay) / (eff_res * 0.5)))
            for s in range(steps + 1):
                t = s / steps
                px, py = _to_px(ax + t * (bx - ax), ay + t * (by - ay))
                sub[py - iy0 + 1, px - ix0 + 1] = True
        filled = ndimage.binary_fill_holes(sub)
        img[iy0 : iy1 + 1, ix0 : ix1 + 1] |= filled[1:-1, 1:-1]

    return img, eff_res


def compare_gerber_files(
    path_a: Path | str,
    path_b: Path | str,
    *,
    resolution_mm: float = 0.05,
    tolerance_px: int = 1,
) -> dict[str, Any]:
    """Compare two RS-274X Gerber files using SHA-256 + ``scipy.ndimage`` morphological diff."""
    pa, pb = Path(path_a), Path(path_b)
    sha_a, sha_b = _sha256(pa), _sha256(pb)
    if sha_a == sha_b:
        return {
            "layer": pa.name,
            "identical": True,
            "sha256_match": True,
            "diff_pixels": 0,
            "diff_regions": 0,
            "resolution_mm": resolution_mm,
        }

    ga = parse_gerber_geometry(pa.read_text(encoding="utf-8", errors="replace"))
    gb = parse_gerber_geometry(pb.read_text(encoding="utf-8", errors="replace"))
    ba, bb = ga.bbox_mm(), gb.bbox_mm()
    if ba is None and bb is None:
        return {
            "layer": pa.name,
            "identical": True,
            "sha256_match": False,
            "diff_pixels": 0,
            "diff_regions": 0,
            "resolution_mm": resolution_mm,
        }
    if ba is None or bb is None:
        return {
            "layer": pa.name,
            "identical": False,
            "sha256_match": False,
            "diff_pixels": -1,
            "diff_regions": 1,
            "resolution_mm": resolution_mm,
        }

    union_bbox = (min(ba[0], bb[0]), min(ba[1], bb[1]), max(ba[2], bb[2]), max(ba[3], bb[3]))
    img_a, eff_res = rasterize_gerber(ga, union_bbox, resolution_mm=resolution_mm)
    img_b, _ = rasterize_gerber(gb, union_bbox, resolution_mm=eff_res)

    if tolerance_px > 0:
        struct = ndimage.generate_binary_structure(2, 2)
        dil_a = ndimage.binary_dilation(img_a, structure=struct, iterations=tolerance_px)
        dil_b = ndimage.binary_dilation(img_b, structure=struct, iterations=tolerance_px)
        diff_mask = (img_a & ~dil_b) | (img_b & ~dil_a)
    else:
        diff_mask = img_a ^ img_b

    diff_px = int(np.count_nonzero(diff_mask))
    _, n_regions = ndimage.label(diff_mask)
    return {
        "layer": pa.name,
        "identical": diff_px == 0,
        "sha256_match": False,
        "diff_pixels": diff_px,
        "diff_regions": int(n_regions),
        "resolution_mm": round(eff_res, 4),
    }


def compare_gerber_dirs(
    dir_a: Path | str,
    dir_b: Path | str,
    *,
    resolution_mm: float = 0.05,
    tolerance_px: int = 1,
) -> dict[str, Any]:
    """Compare all Gerber layers between two release directories via ``scipy.ndimage``."""
    da, db = Path(dir_a), Path(dir_b)
    files_a = {p.name: p for p in sorted(da.iterdir()) if p.is_file() and p.suffix.lower() in GERBER_EXTS}
    files_b = {p.name: p for p in sorted(db.iterdir()) if p.is_file() and p.suffix.lower() in GERBER_EXTS}

    missing_in_b = sorted(set(files_a) - set(files_b))
    extra_in_b = sorted(set(files_b) - set(files_a))
    layer_reports: list[dict[str, Any]] = []
    for name in sorted(set(files_a) & set(files_b)):
        layer_reports.append(
            compare_gerber_files(
                files_a[name],
                files_b[name],
                resolution_mm=resolution_mm,
                tolerance_px=tolerance_px,
            )
        )

    all_identical = (
        not missing_in_b
        and not extra_in_b
        and len(layer_reports) > 0
        and all(r["identical"] for r in layer_reports)
    )
    return {
        "identical": all_identical,
        "layers_compared": len(layer_reports),
        "missing_in_b": missing_in_b,
        "extra_in_b": extra_in_b,
        "max_diff_pixels": max((r["diff_pixels"] for r in layer_reports), default=0),
        "layers": layer_reports,
    }

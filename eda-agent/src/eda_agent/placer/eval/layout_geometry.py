# SPDX-License-Identifier: MIT
"""Edge-proximity and compactness measurements of a placement (report only, never in the objective).

Phase 0 of the layout-quality plan: before the engine learns to keep parts off the edge or to size
the board, the benchmark has to measure both against the human expert on the same outline. Two
edge definitions are kept side by side because they answer different questions and gave different
numbers in the review (catsniffer: courtyard 0.10 mm vs centre 2.65 mm):

* ``*_courtyard_*``: gap between a part's courtyard and the outline (what a router or a fab sees);
* ``*_center_*``: distance of the part's origin from the outline (where the part "lives").

Also the rank statistics used to check whether a placement score agrees with routed coverage.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Iterable, Sequence

from shapely.geometry import MultiPoint, Point
from shapely.ops import polylabel, unary_union

from ..intent.infer import CONNECTOR_PREFIXES
from ..ir import Board
from . import legality

# Parts that belong on or near the edge by design: connectors, mounting/test/fiducial marks.
EDGE_BY_DESIGN_PREFIXES = frozenset(CONNECTOR_PREFIXES) | {"H", "MH", "TP", "FID", "MK", "LOGO", "REF", "G", "SW", "ANT", "AE"}
IC_MIN_PADS = 8  # same threshold as the bench's movable-IC edge-crowd check


def _is_edge_by_design(fp) -> bool:
    lib = (fp.lib_id or "").lower()
    return fp.prefix in EDGE_BY_DESIGN_PREFIXES or "connector" in lib or "mountinghole" in lib


def _q(value: float | None, digits: int = 3) -> float | None:
    return round(float(value), digits) if value is not None else None


def layout_geometry(board: Board, fixed: Iterable[str] = ()) -> dict:
    """Edge and compactness metrics of the movable, not-edge-by-design parts of ``board``."""
    poly = legality.board_polygon(board)
    if poly is None or poly.is_empty or poly.area <= 0.0:
        return {"available": False}
    fixed = set(fixed)
    boundary = poly.boundary
    movable = [fp for fp in board.footprints
               if fp.ref not in fixed and fp.pads and not _is_edge_by_design(fp)]
    if not movable:
        return {"available": False, "movable": 0}
    # inradius proxy: the outline's pole of inaccessibility
    inradius = max(1e-6, boundary.distance(polylabel(poly if poly.geom_type == "Polygon" else
                                                     max(poly.geoms, key=lambda g: g.area), tolerance=0.5)))

    def cy_gap(fp) -> float:
        cy = legality.courtyard_polygon(fp)
        if cy is None or cy.is_empty:
            return boundary.distance(Point(fp.x, fp.y))
        return float(cy.distance(boundary)) if poly.contains(cy.representative_point()) else 0.0

    centre_d = [float(boundary.distance(Point(fp.x, fp.y))) for fp in movable]
    cy_d = [cy_gap(fp) for fp in movable]
    ics = [i for i, fp in enumerate(movable) if len(fp.pads) >= IC_MIN_PADS]

    shapes = [legality.courtyard_polygon(fp) for fp in movable]
    shapes = [s for s in shapes if s is not None and not s.is_empty]
    union = unary_union(shapes) if shapes else MultiPoint([(fp.x, fp.y) for fp in movable])
    x0, y0, x1, y1 = union.bounds
    hull = union.convex_hull.area if shapes else MultiPoint([(fp.x, fp.y) for fp in movable]).convex_hull.area
    nn = []
    for a in movable:
        best = min((math.hypot(a.x - b.x, a.y - b.y) for b in movable if b is not a), default=None)
        if best is not None:
            nn.append(best)
    side_area = {"F": 0.0, "B": 0.0}
    for fp in board.footprints:
        side_area[fp.side if fp.side in side_area else "F"] += float(fp.courtyard_area or 0.0)

    n = len(movable)
    pct = lambda k: round(100.0 * k / n, 2)
    out = {
        "available": True,
        "movable": n,
        "ics": len(ics),
        "board_area_mm2": round(poly.area, 2),
        "inradius_mm": round(inradius, 3),
        "movable_near_edge_1mm_pct": pct(sum(d < 1.0 for d in cy_d)),
        "movable_near_edge_2mm_pct": pct(sum(d < 2.0 for d in cy_d)),
        "movable_near_edge_3mm_pct": pct(sum(d < 3.0 for d in cy_d)),
        "outer_quarter_pct": pct(sum(d < 0.25 * inradius for d in centre_d)),
        "center_edge_median_norm": _q(statistics.median(d / inradius for d in centre_d)),
        "bbox_compactness": _q((x1 - x0) * (y1 - y0) / poly.area, 4),
        "hull_over_board": _q(hull / poly.area, 4),
        "nn_median_mm": _q(statistics.median(nn)) if nn else None,
        "side_utilization": _q(max(side_area.values()) / poly.area, 4),
    }
    if ics:
        ic_cy = [cy_d[i] for i in ics]
        ic_c = [centre_d[i] for i in ics]
        out.update({
            "ic_edge_courtyard_min_mm": _q(min(ic_cy)),
            "ic_edge_courtyard_med_mm": _q(statistics.median(ic_cy)),
            "ic_edge_center_min_mm": _q(min(ic_c)),
            "ic_edge_center_med_mm": _q(statistics.median(ic_c)),
            "ic_near_edge_3mm": sum(d < 3.0 for d in ic_cy),
        })
    return out


# ----------------------------------------------------------------------------- rank statistics
def _ranks(values: Sequence[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        avg = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    return ranks


def spearman(xs: Sequence[float | None], ys: Sequence[float | None]) -> dict:
    """Spearman rank correlation over the pairs where both values exist (ties averaged)."""
    pairs = [(float(x), float(y)) for x, y in zip(xs, ys, strict=False) if x is not None and y is not None]
    n = len(pairs)
    if n < 3:
        return {"n": n, "r": None}
    rx, ry = _ranks([p[0] for p in pairs]), _ranks([p[1] for p in pairs])
    mx, my = sum(rx) / n, sum(ry) / n
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry, strict=True))
    vx = math.sqrt(sum((a - mx) ** 2 for a in rx))
    vy = math.sqrt(sum((b - my) ** 2 for b in ry))
    if vx == 0.0 or vy == 0.0:
        return {"n": n, "r": None}
    return {"n": n, "r": round(cov / (vx * vy), 4)}


def paired_agreement(rows: Sequence[tuple[float | None, float | None, float | None, float | None]]) -> dict:
    """Within-board check that removes board difficulty from the comparison.

    Each row is ``(score_a, score_b, coverage_a, coverage_b)`` for two placements of ONE board
    routed with the same router (engine vs expert). Counts how often the score prefers the
    placement that actually routed better. Cross-board correlation mixes in how hard each board is;
    this does not.
    """
    agree = disagree = 0
    for sa, sb, ca, cb in rows:
        if None in (sa, sb, ca, cb) or sa == sb or ca == cb:
            continue
        if (sa > sb) == (ca > cb):
            agree += 1
        else:
            disagree += 1
    total = agree + disagree
    return {"n": total, "agree": agree, "disagree": disagree,
            "agreement": round(agree / total, 4) if total else None}

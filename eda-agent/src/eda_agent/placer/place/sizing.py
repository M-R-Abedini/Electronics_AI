# SPDX-License-Identifier: MIT
"""Board sizing: how big should this board be for these parts (Phase 1 of the placement plan).

The answer is an area, not a guess from a placeholder grid: the courtyard area of the parts on the
busier side, plus an escape apron around every fine-pitch chip, times a routing factor. The factor
is measured, not assumed. On the 11 expert boards of ``baseline_det_v2`` (KiCad, 2 to 6 copper
layers) the board area divided by the busier side's demand (courtyards + fine-pitch aprons) is::

    min 1.43 (ch32v305, 2L)   median 1.89   max 2.89 (glasgow, 4L)

with no trend by layer count (2L 1.43-1.94, 4L 1.50-2.89, 6L 2.74). So one factor serves every
stack-up, and the measured spread gives the status bands: below ``TIGHT_BELOW`` the board is tighter
than any expert board, above ``OVERSIZED_ABOVE`` it is larger than any of them.

The outline also has to hold its largest part plus an edge band on both sides, and any corner
mounting holes the caller asks for. Nothing here reads board names or coordinates.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass

SIZING_VERSION = 1
ROUTING_FACTOR = 1.9  # measured: median board area / busier-side demand on 11 expert boards (1.89)
TIGHT_BELOW = 1.4  # just under the tightest expert board (1.43)
OVERCROWDED_BELOW = 1.2  # parts alone fill more than 83 % of a side: no room left to route
OVERSIZED_ABOVE = 3.0  # just over the loosest expert board (2.89)
EDGE_BAND_MM = 2.5  # copper-free band kept between parts and the outline
FINE_PITCH_MM = 0.85  # chips at or below this pin pitch get an escape apron
FINE_PITCH_MIN_PADS = 16
APRON_MM = 0.4  # escape apron width around a fine-pitch chip (rooms.py uses 0.36-0.45 on open boards)
DEFAULT_ASPECT = 1.3  # width / height for a new board with no outline to keep
ROUND_MM = 0.5  # outline sides are rounded up to this step


@dataclass(frozen=True)
class PartBox:
    """One part as the sizing sees it: courtyard box, courtyard area, pad count and pitch."""

    w: float
    h: float
    area: float = 0.0  # courtyard area; 0 = use w * h
    pads: int = 0
    pitch: float = 99.0
    side: str = "F"

    @property
    def courtyard(self) -> float:
        return self.area if self.area > 0.0 else self.w * self.h

    @property
    def apron(self) -> float:
        """Extra area for the escape apron (fine-pitch chips only)."""
        if self.pads < FINE_PITCH_MIN_PADS or self.pitch > FINE_PITCH_MM:
            return 0.0
        return APRON_MM * 2.0 * (self.w + self.h) + 4.0 * APRON_MM * APRON_MM


def _round_up(v: float) -> float:
    return math.ceil(v / ROUND_MM - 1e-9) * ROUND_MM


def status_of(ratio: float) -> str:
    if ratio < OVERCROWDED_BELOW:
        return "overcrowded"
    if ratio < TIGHT_BELOW:
        return "tight"
    if ratio <= OVERSIZED_ABOVE:
        return "optimal"
    return "oversized"


def side_demand(parts: Iterable[PartBox]) -> dict[str, float]:
    """Courtyard + escape-apron area per side (mm^2)."""
    out = {"F": 0.0, "B": 0.0}
    for p in parts:
        out["B" if p.side == "B" else "F"] += p.courtyard + p.apron
    return out


def _pack_shelves(boxes: list[tuple[float, float]], bin_w: float, bin_h: float, gap: float) -> bool:
    """Greedy 2D shelf packing with 0/90 deg orientation choice inside bin_w x bin_h."""
    if not boxes:
        return True
    if bin_w <= 0.0 or bin_h <= 0.0:
        return False
    ordered = sorted(boxes, key=lambda b: (-max(b[0], b[1]), -min(b[0], b[1])))
    shelves: list[list[float]] = []  # [used_w, shelf_h]
    used_h = 0.0
    for bw, bh in ordered:
        orients = ((bw, bh), (bh, bw)) if abs(bw - bh) > 1e-6 else ((bw, bh),)
        placed = False
        best_choice = None
        for idx, (sw, sh) in enumerate(shelves):
            for ow, oh in orients:
                if oh <= sh + 1e-9 and sw + gap + ow <= bin_w + 1e-9:
                    waste = sh - oh
                    if best_choice is None or waste < best_choice[0]:
                        best_choice = (waste, idx, ow)
        if best_choice is not None:
            _, idx, ow = best_choice
            shelves[idx][0] += gap + ow
            placed = True
        if not placed:
            # Open a new shelf using the orientation with smallest height that fits bin_w
            fit = [(oh, ow) for ow, oh in orients if ow <= bin_w + 1e-9]
            if not fit:
                return False
            oh, ow = min(fit)
            extra_h = oh if not shelves else gap + oh
            if used_h + extra_h > bin_h + 1e-9:
                return False
            shelves.append([ow, oh])
            used_h += extra_h
    return True


def _fits_2d_packing(parts: list[PartBox], w: float, h: float, *, edge_band_mm: float, gap: float = 0.25) -> bool:
    """Verify every side's parts geometrically pack inside the inner outline with 0/90 deg rotations."""
    inner_w = w - 2.0 * edge_band_mm
    inner_h = h - 2.0 * edge_band_mm
    by_side: dict[str, list[tuple[float, float]]] = {"F": [], "B": []}
    for p in parts:
        if p.w > 0.0 and p.h > 0.0:
            by_side["B" if p.side == "B" else "F"].append((p.w, p.h))
    for boxes in by_side.values():
        if not boxes:
            continue
        if not (_pack_shelves(boxes, inner_w, inner_h, gap) or _pack_shelves(boxes, inner_h, inner_w, gap)):
            return False
    return True


def recommend(parts: list[PartBox], *, current_size_mm: tuple[float, float] | None = None,
              current_area_mm2: float | None = None, aspect: float | None = None,
              corner_holes: int = 0, hole_keepout_mm: float = 7.0,
              edge_band_mm: float = EDGE_BAND_MM) -> dict:
    """Recommended rectangular outline for ``parts``, and how the current outline compares.

    ``aspect`` (width / height) defaults to the current outline's, else ``DEFAULT_ASPECT``.
    ``corner_holes`` adds a ``hole_keepout_mm`` square per hole that is not already a part.
    """
    parts = list(parts)
    demand = side_demand(parts)
    busier = max(demand.values())
    if busier <= 0.0:
        return {"available": False, "reason": "no parts with a courtyard"}
    area = busier * ROUTING_FACTOR + max(0, int(corner_holes)) * hole_keepout_mm ** 2
    if aspect is None and current_size_mm and min(current_size_mm) > 0:
        aspect = current_size_mm[0] / current_size_mm[1]
    aspect = min(4.0, max(0.25, float(aspect or DEFAULT_ASPECT)))
    w = math.sqrt(area * aspect)
    h = area / w
    # The outline must hold its largest part with the edge band on both sides (either orientation).
    long_side = max((max(p.w, p.h) for p in parts), default=0.0)
    short_side = max((min(p.w, p.h) for p in parts), default=0.0)
    big, small = (w, h) if w >= h else (h, w)
    big = max(big, long_side + 2 * edge_band_mm)
    small = max(small, short_side + 2 * edge_band_mm)
    w, h = (big, small) if w >= h else (small, big)
    w, h = _round_up(w), _round_up(h)
    # Guarantee 2D geometric packability (catches small-N large-box cases where area alone underestimates).
    packing_adjusted = False
    for _ in range(200):
        if _fits_2d_packing(parts, w, h, edge_band_mm=edge_band_mm):
            break
        packing_adjusted = True
        if w / max(h, 1e-6) <= aspect:
            w = _round_up(w + ROUND_MM)
        else:
            h = _round_up(h + ROUND_MM)
    out = {
        "available": True,
        "version": SIZING_VERSION,
        "routing_factor": ROUTING_FACTOR,
        "packing_verified": _fits_2d_packing(parts, w, h, edge_band_mm=edge_band_mm),
        "packing_adjusted": packing_adjusted,
        "demand_mm2": {k: round(v, 1) for k, v in demand.items()},
        "recommended_size_mm": [w, h],
        "recommended_area_mm2": round(w * h, 1),
        "recommended_ratio": round(w * h / busier, 3),
        "bands": {"overcrowded_below": OVERCROWDED_BELOW, "tight_below": TIGHT_BELOW,
                  "oversized_above": OVERSIZED_ABOVE},
    }
    if current_area_mm2 and current_area_mm2 > 0:
        ratio = current_area_mm2 / busier
        out.update(
            status=status_of(ratio),
            ratio=round(ratio, 3),
            current_area_mm2=round(current_area_mm2, 1),
            current_size_mm=[round(v, 2) for v in current_size_mm] if current_size_mm else None,
            wasted_pct=round(max(0.0, 1.0 - w * h / current_area_mm2) * 100.0, 1),
        )
    return out


def parts_of_board(board) -> list[PartBox]:
    from .rooms import _min_pad_pitch_mm

    out = []
    for fp in board.footprints:
        x0, y0, x1, y1 = fp.box(rotation=0.0)
        pitch = _min_pad_pitch_mm(fp) if len(fp.pads) >= FINE_PITCH_MIN_PADS else 99.0
        out.append(PartBox(w=x1 - x0, h=y1 - y0, area=float(fp.courtyard_area), pads=len(fp.pads),
                           pitch=pitch, side=fp.side))
    return out


def recommend_board_size(board, intent: dict | None = None) -> dict:
    """``recommend`` for a placer ``Board``: its parts, its outline, its side assignment."""
    del intent  # reserved: enclosure limits, mounting-hole requests
    xs = [p[0] for o in board.outline for p in o.outer]
    ys = [p[1] for o in board.outline for p in o.outer]
    size = (max(xs) - min(xs), max(ys) - min(ys)) if xs and ys else None
    return recommend(parts_of_board(board), current_size_mm=size,
                     current_area_mm2=float(board.board_area_mm2 or 0.0) or None)


def board_sizing_report(board) -> dict:
    """``recommend_board_size`` for reports (inspect / diagnose): never raises on an odd board."""
    try:
        return recommend_board_size(board)
    except (ValueError, KeyError, ZeroDivisionError, IndexError) as exc:
        return {"available": False, "reason": f"{type(exc).__name__}: {exc}"}


EDGE_HUG_MM = 1.0  # a part whose courtyard is this close to an edge (or past it) travels with that edge
MIN_SHRINK_PCT = 15.0  # smaller savings are not worth rewriting Edge.Cuts


def _rect_of(board):
    """The board's outline as (x0, y0, x1, y1) when it is one plain rectangle, else None."""
    if len(board.outline) != 1 or board.outline[0].holes:
        return None
    ring = board.outline[0].outer
    xs, ys = [p[0] for p in ring], [p[1] for p in ring]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    if any(min(abs(px - x0), abs(px - x1)) > 0.05 or min(abs(py - y0), abs(py - y1)) > 0.05 for px, py in ring):
        return None
    return x0, y0, x1, y1


def _place_axis(lo: float, hi: float, size: float, keep_lo: float | None, keep_hi: float | None) -> float | None:
    """Start of a span ``size`` long inside [lo, hi], centred if possible, covering [keep_lo, keep_hi]."""
    start = (lo + hi - size) / 2
    first, last = lo, hi - size
    if keep_lo is not None:
        first, last = max(first, keep_hi - size), min(last, keep_lo)
    if first > last + 1e-9:
        return None
    return min(max(start, first), last)


def _snap(start: float, size: float, first: float, last: float, span, step: float = 0.1) -> float:
    """``start`` moved onto a 0.1 mm grid, if a grid point keeps [start, start + size] within
    [first, last + size] and still covering ``span``; otherwise ``start`` unchanged."""
    lo, hi = span
    for cand in (round(start / step) * step, math.floor(start / step) * step, math.ceil(start / step) * step):
        cand = round(cand, 3)
        if not first - 1e-9 <= cand <= last + 1e-9:
            continue
        if lo is not None and not (cand <= lo + 1e-9 and cand + size >= hi - 1e-9):
            continue
        return cand
    return round(start, 3)


def auto_size_outline(board, intent: dict | None = None, *, fixed: dict | None = None) -> tuple[object, dict]:
    """Opt-in: shrink an oversized rectangular board to the recommended size (``strategy.auto_size_outline``).

    The outline keeps its aspect and stays inside the old one. Parts hugging an edge (connectors,
    mounting holes, edge rails) travel with that edge; other parts the placer may not move must fit
    inside the new outline where they are, and the new outline is slid to contain them. Movable parts
    are pulled inside (the placer re-places them). The new rectangle is recorded in
    ``board.outline_change``; ``write_board`` writes it to Edge.Cuts and clips zones and rule areas to it.

    Refused (board returned unchanged) when: the board is not oversized enough to matter; the outline
    is not one plain rectangle; a part is locked in the file or held by an intent mechanical claim;
    locked copper exists; the intent declares enclosure limits; board artwork would fall outside.
    """
    intent = intent or {}
    rec = recommend_board_size(board, intent)
    info: dict = {"version": SIZING_VERSION, "applied": False, "sizing": rec}

    def refuse(reason: str, **extra) -> tuple[object, dict]:
        info.update(reason=reason, **extra)
        return board, info

    if not rec.get("available") or not rec.get("current_area_mm2"):
        return refuse("no outline or no parts to size")
    if rec["status"] in ("overcrowded", "tight"):
        return refuse(f"board is {rec['status']}: a larger outline is a mechanical decision, not made here")
    if rec["wasted_pct"] < MIN_SHRINK_PCT:
        return refuse(f"only {rec['wasted_pct']} % smaller; below the {MIN_SHRINK_PCT} % threshold")
    old = _rect_of(board)
    if old is None:
        return refuse("outline is not a single plain rectangle")
    if intent.get("height_zones") or intent.get("enclosure"):
        return refuse("the intent declares enclosure limits")
    locked = sorted(fp.ref for fp in board.footprints if fp.locked)
    claimed = sorted(ref for ref, claim in (intent.get("mechanical") or {}).items()
                     if (claim.get("value") or {}).get("mode") in ("preserve", "region"))
    if locked or claimed:
        return refuse("parts are locked or held by a mechanical claim", locked=locked, claimed=claimed)
    routing = board.routing or {}
    if any(item.get("locked") for item in list(routing.get("tracks", ())) + list(routing.get("vias", ()))):
        return refuse("locked copper would have to move with the outline")

    X0, Y0, X1, Y1 = old
    w, h = rec["recommended_size_mm"]
    w, h = min(w, X1 - X0), min(h, Y1 - Y0)
    fixed = dict(fixed or {})
    edge_moves: dict[str, tuple[str, str]] = {}  # ref -> (x edge, y edge) it hugs ("" = none)
    keep_x: list[float] = []  # spans that must stay inside the new outline where they are
    keep_y: list[float] = []
    for fp in board.footprints:
        bx0, by0, bx1, by1 = fp.box()
        ex = ("L" if bx0 - X0 <= EDGE_HUG_MM else "") + ("R" if X1 - bx1 <= EDGE_HUG_MM else "")
        ey = ("T" if by0 - Y0 <= EDGE_HUG_MM else "") + ("B" if Y1 - by1 <= EDGE_HUG_MM else "")
        if len(ex) == 2 or len(ey) == 2:
            return refuse(f"{fp.ref} spans the whole board; the outline cannot shrink under it")
        if ex or ey:
            edge_moves[fp.ref] = (ex, ey)
        if (ex or ey) or fp.ref in fixed:
            if not ex:
                keep_x += [bx0, bx1]
            if not ey:
                keep_y += [by0, by1]
    # Parts that stay put keep their copper clear of the new edge: courtyard plus the board's
    # copper-to-edge clearance (pads can sit a fraction of a millimetre inside the courtyard).
    margin = max(float((board.rules or {}).get("copper_edge_clearance") or 0.0), 0.5) + 0.1
    span_x = (min(keep_x) - margin, max(keep_x) + margin) if keep_x else (None, None)
    span_y = (min(keep_y) - margin, max(keep_y) + margin) if keep_y else (None, None)
    nx0 = _place_axis(X0, X1, w, *span_x)
    ny0 = _place_axis(Y0, Y1, h, *span_y)
    if nx0 is None or ny0 is None:
        return refuse("parts that must stay put do not fit inside the recommended outline")
    nx0, ny0 = _snap(nx0, w, X0, X1 - w, span_x), _snap(ny0, h, Y0, Y1 - h, span_y)
    nx1, ny1 = round(nx0 + w, 3), round(ny0 + h, 3)
    for row in board.artwork:
        if row.get("owner") is None:
            ax0, ay0, ax1, ay1 = row["bounds_mm"]
            if ax0 < nx0 or ay0 < ny0 or ax1 > nx1 or ay1 > ny1:
                return refuse("board artwork would fall outside the new outline", artwork=row.get("uuid"))

    from ..ir import Outline

    out = board.copy()
    shift = {"L": nx0 - X0, "R": nx1 - X1, "T": ny0 - Y0, "B": ny1 - Y1, "": 0.0}
    moved, pulled = [], []
    for fp in out.footprints:
        if fp.ref in edge_moves:
            ex, ey = edge_moves[fp.ref]
            fp.x, fp.y = round(fp.x + shift[ex], 4), round(fp.y + shift[ey], 4)
            moved.append(fp.ref)
        elif fp.ref not in fixed:
            bx0, by0, bx1, by1 = fp.box()
            dx = max(0.0, nx0 + EDGE_BAND_MM - bx0) - max(0.0, bx1 - (nx1 - EDGE_BAND_MM))
            dy = max(0.0, ny0 + EDGE_BAND_MM - by0) - max(0.0, by1 - (ny1 - EDGE_BAND_MM))
            if dx or dy:
                fp.x, fp.y = round(fp.x + dx, 4), round(fp.y + dy, 4)
                pulled.append(fp.ref)
    out.outline = [Outline(outer=[(nx0, ny0), (nx1, ny0), (nx1, ny1), (nx0, ny1)])]
    out.board_area_mm2 = round(w * h, 2)
    out.outline_change = {"rect": [nx0, ny0, nx1, ny1], "version": SIZING_VERSION}
    info.update(applied=True, rect_mm=[nx0, ny0, nx1, ny1], old_rect_mm=[X0, Y0, X1, Y1],
                area_saved_pct=round((1 - w * h / ((X1 - X0) * (Y1 - Y0))) * 100, 1),
                moved_with_edge=sorted(moved), pulled_inside=sorted(pulled))
    return out, info

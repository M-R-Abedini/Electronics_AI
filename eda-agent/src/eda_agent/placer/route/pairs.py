# SPDX-License-Identifier: MIT
"""S6a short differential-pair router (architecture 7.1, plan F3 task 5).

A pair is routed as one centreline on a grid, then split into two legs:

1. terminals: places where a pad of each leg sits side by side (connector
   pins, the two parts of an ESD pair, IC pins); they are chained in the
   order that joins them with the shortest total distance;
2. per segment between two terminals: breakout stubs from each pad to a
   start point outside the part, A* (Rust core) for the centreline on a grid
   whose obstacles are grown by the clearance plus half the pair's width, so a
   free cell holds both legs; a layer change needs a cell where both vias fit;
3. legs: the centreline offset by half the leg pitch on each side (mitre
   joins keep 45 degree corners); vias side by side across the centreline.

Everything is measured on the result (lengths, skew, vias per leg) and
written as fixed copper; the route check and KiCad DRC judge it like any
other copper.
"""

from __future__ import annotations

import itertools
import math
from collections import Counter
from dataclasses import dataclass, field, replace

import numpy as np
import shapely
from scipy import ndimage
from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union

from ..ir import Board, Footprint, Pad
from .copper import copper_separated as _copper_separated
from .copper import existing_holes as _existing_holes
from .copper import holes_separated as _holes_separated
from .copper import outward, pad_layers, pad_polygon

GRID_MM = 0.05  # declared: centreline grid
WINDOW_MM = 6.0  # declared: grid window margin around the terminals
BREAKOUT_MM = 4.0  # declared: the coupled section starts within this distance of a terminal
SECTORS, TRY_COMBOS = 8, 16  # declared: start directions per terminal; start/end pairs tried
TUNE_CANDIDATES = 4  # bounded alternatives if the best raw candidate cannot be tuned
COARSE_GRID_MM, COARSE_SECTORS, COARSE_COMBOS = 0.075, 12, 24
MARGIN_MM = GRID_MM / 2  # search cushion; copper still requires exact clearance and KiCad DRC
BREAKOUT_MAX_MM = 6.0  # declared: a leg's uncoupled breakout longer than this is a detour, not a breakout
DIRECT_TERMINAL_MM = 2.0  # short connector-to-protection links can share a layer without a coupled section
TUNE_TARGET, TUNE_HEIGHTS = 0.5, (0.6, 0.45, 0.3, 0.2)  # declared: tune to half the skew limit; bump heights
VIA_COST, TURN45, TURN90 = 40.0, 2.0, 6.0  # in grid steps (via = 2 mm of detour)


class OffsetError(ValueError):
    pass


@dataclass
class PairRule:
    width: float
    gap: float
    clearance: float
    via_d: float
    via_drill: float
    skew_max: float = 0.15
    max_vias_per_leg: int = 2  # architecture 7.1, short differential pairs
    layer_rules: dict[str, tuple[float, float]] = field(default_factory=dict)
    allowed_layers: tuple[str, ...] | None = None
    target_zdiff_ohm: float | None = None

    def width_for(self, layer: str | None) -> float:
        if layer and layer in self.layer_rules:
            return self.layer_rules[layer][0]
        return self.width

    def gap_for(self, layer: str | None) -> float:
        if layer and layer in self.layer_rules:
            return self.layer_rules[layer][1]
        return self.gap

    def pitch_for(self, layer: str | None) -> float:
        return self.width_for(layer) + self.gap_for(layer)

    def via_pitch_for(self, layer: str | None) -> float:
        return max(self.via_d + self.clearance, self.pitch_for(layer))

    @property
    def pitch(self) -> float:  # leg centre to leg centre
        return self.width + self.gap

    @property
    def via_pitch(self) -> float:  # via centre to via centre across the pair
        return max(self.via_d + self.clearance, self.pitch)


@dataclass
class Terminal:
    pads: dict[str, tuple[Footprint, Pad]]  # leg ("pos"/"neg") -> pad
    layer: str
    portal: dict[str, tuple[float, float]] | None = None  # leg -> where its fan-out lead ends (fine pitch)
    lead: list[dict] = field(default_factory=list)  # the fan-out copper from the pads to the portal

    def xy(self, leg: str) -> tuple[float, float]:
        if self.portal is not None:
            return self.portal[leg]
        fp, pad = self.pads[leg]
        return fp.pad_world(pad)

    @property
    def mid(self) -> tuple[float, float]:
        (ax, ay), (bx, by) = self.xy("pos"), self.xy("neg")
        return (ax + bx) / 2, (ay + by) / 2

    @property
    def refs(self) -> str:
        return "/".join(sorted({fp.ref for fp, _p in self.pads.values()}))


@dataclass
class PairRoute:
    pos: str
    neg: str
    tracks: list[dict] = field(default_factory=list)
    vias: list[dict] = field(default_factory=list)
    segments: list[dict] = field(default_factory=list)
    failed: str | None = None
    stubs: list[str] = field(default_factory=list)  # single pads (test points) left to the general router
    fanout: str | None = None  # "portal" when the fine-pitch fallback routed the pair
    via: tuple[float, float] | None = None  # via diameter and drill used, when not the net class's
    delegated: list[dict] = field(default_factory=list)  # short hops left to the general router
    coupled_share: float | None = None  # share of the path (Manhattan, terminal to terminal) routed here

    def lengths(self) -> dict[str, float]:
        out = {"pos": 0.0, "neg": 0.0}
        for t in self.tracks:
            leg = "pos" if t["net"] == self.pos else "neg"
            out[leg] += LineString(t["points"]).length
        return {k: round(v, 3) for k, v in out.items()}

    def summary(self) -> dict:
        ln = self.lengths()
        vias = {"pos": sum(v["net"] == self.pos for v in self.vias), "neg": sum(v["net"] == self.neg for v in self.vias)}
        return {"pair": [self.pos, self.neg], "routed": self.failed is None, "failed": self.failed,
                "length_mm": ln, "skew_mm": round(abs(ln["pos"] - ln["neg"]), 3), "vias": vias,
                "segments": self.segments, "stubs": self.stubs, "fanout": self.fanout, "via": self.via,
                "delegated": self.delegated, "coupled_share": self.coupled_share}


# --------------------------------------------------------------------------- geometry helpers
# --------------------------------------------------------------------------- terminals
def terminals(board: Board, pos: str, neg: str, *, near_mm: float = 2.0) -> list[Terminal]:
    """Side-by-side pad pairs of the two legs, at most one per part (IC pins, connector pins, ESD pair)."""
    copper = [cl.canonical for cl in board.copper_layers]
    pads = {leg: [(fp, p) for fp in board.footprints for p in fp.pads if p.net == net]
            for leg, net in (("pos", pos), ("neg", neg))}
    by_part = {leg: Counter(fp.ref for fp, _pad in items) for leg, items in pads.items()}
    used: set[int] = set()
    out = []
    cands = []
    for fp_a, pa in pads["pos"]:
        for fp_b, pb in pads["neg"]:
            la, lb = pad_layers(fp_a, pa, copper), pad_layers(fp_b, pb, copper)
            common = [lay for lay in la if lay in lb]
            if not common:
                continue
            (xa, ya), (xb, yb) = fp_a.pad_world(pa), fp_b.pad_world(pb)
            d = math.hypot(xa - xb, ya - yb)
            unique_on_part = fp_a.ref == fp_b.ref and by_part["pos"][fp_a.ref] == by_part["neg"][fp_b.ref] == 1
            if d <= near_mm or unique_on_part:
                cands.append((d, fp_a.ref != fp_b.ref, id(pa), id(pb), fp_a, pa, fp_b, pb, common[0]))
    for d, _two_parts, ia, ib, fp_a, pa, fp_b, pb, layer in sorted(cands, key=lambda c: (c[1], c[0])):
        if ia in used or ib in used:
            continue
        used |= {ia, ib}
        out.append(Terminal({"pos": (fp_a, pa), "neg": (fp_b, pb)}, layer))
    return out


def chain(terms: list[Terminal]) -> list[Terminal]:
    """Order the terminals as a path: start at an end (the farthest pair), then nearest neighbour."""
    if len(terms) <= 2:
        return terms
    best = max(((a, b) for a in range(len(terms)) for b in range(len(terms)) if a < b),
               key=lambda ab: math.dist(terms[ab[0]].mid, terms[ab[1]].mid))
    order, rest = [terms[best[0]]], [t for i, t in enumerate(terms) if i != best[0]]
    while rest:
        nxt = min(rest, key=lambda t: math.dist(order[-1].mid, t.mid))
        order.append(nxt)
        rest.remove(nxt)
    return order


# --------------------------------------------------------------------------- obstacle grids
class Window:
    def __init__(self, board: Board, box: tuple[float, float, float, float], layers: list[str], res: float = GRID_MM):
        x0, y0, x1, y1 = box
        ob = board.outline_box or box
        x0, y0, x1, y1 = max(x0, ob[0]), max(y0, ob[1]), min(x1, ob[2]), min(y1, ob[3])
        self.x0, self.y0, self.res = x0, y0, res
        self.nx, self.ny = math.ceil((x1 - x0) / res) + 1, math.ceil((y1 - y0) / res) + 1
        self.layers = layers
        xs = x0 + np.arange(self.nx) * res
        ys = y0 + np.arange(self.ny) * res
        self.X, self.Y = np.meshgrid(xs, ys)  # [y, x]

    def cell(self, x: float, y: float) -> tuple[int, int]:
        return round((x - self.x0) / self.res), round((y - self.y0) / self.res)

    def xy(self, i: int, j: int) -> tuple[float, float]:
        return self.x0 + i * self.res, self.y0 + j * self.res

    def crop(self, x0: float, y0: float, x1: float, y1: float) -> tuple[Window, tuple[int, int, int, int]]:
        """Return a grid-aligned sub-window sharing numpy slices of ``X``/``Y`` (exact cell parity)."""
        i0 = max(0, min(self.nx - 1, math.floor((x0 - self.x0) / self.res)))
        j0 = max(0, min(self.ny - 1, math.floor((y0 - self.y0) / self.res)))
        i1 = max(i0 + 1, min(self.nx, math.ceil((x1 - self.x0) / self.res) + 1))
        j1 = max(j0 + 1, min(self.ny, math.ceil((y1 - self.y0) / self.res) + 1))
        sub = Window.__new__(Window)
        sub.x0 = self.x0 + i0 * self.res
        sub.y0 = self.y0 + j0 * self.res
        sub.res = self.res
        sub.nx = i1 - i0
        sub.ny = j1 - j0
        sub.layers = self.layers
        sub.X = self.X[j0:j1, i0:i1]
        sub.Y = self.Y[j0:j1, i0:i1]
        return sub, (i0, j0, i1, j1)

    def raster(self, geom) -> np.ndarray:
        out = np.zeros((self.ny, self.nx), bool)
        if geom is None or geom.is_empty:
            return out
        for g in getattr(geom, "geoms", [geom]):
            gx0, gy0, gx1, gy1 = g.bounds
            i0, j0 = self.cell(gx0, gy0)
            i1, j1 = self.cell(gx1, gy1)
            i0, j0 = max(i0 - 1, 0), max(j0 - 1, 0)
            i1, j1 = min(i1 + 1, self.nx - 1), min(j1 + 1, self.ny - 1)
            if i1 < i0 or j1 < j0:
                continue
            sub = shapely.contains_xy(g, self.X[j0:j1 + 1, i0:i1 + 1], self.Y[j0:j1 + 1, i0:i1 + 1])
            out[j0:j1 + 1, i0:i1 + 1] |= sub
        return out


def _disk(radius_cells: float) -> np.ndarray:
    r = math.ceil(radius_cells)
    yy, xx = np.mgrid[-r:r + 1, -r:r + 1]
    return (xx * xx + yy * yy) <= radius_cells * radius_cells + 1e-9


def obstacles(board: Board, win: Window, rule: PairRule, extra: list[dict], *, skip_pad_nets: set[str] = frozenset(),
              skip_pads: set[int] = frozenset(), skip_copper_nets: set[str] = frozenset()) -> dict[str, np.ndarray]:
    """Everything a copper edge may not enter, per layer, grown by the clearance.

    ``skip_pad_nets`` / ``skip_pads`` (ids of Pad objects) leave out pads the copper may touch;
    ``skip_copper_nets`` leaves out fixed copper of those nets (an earlier segment of the same leg).
    """
    copper = [cl.canonical for cl in board.copper_layers]
    per = {lay: [] for lay in win.layers}
    for fp in board.footprints:
        for pad in fp.pads:
            if pad.net in skip_pad_nets or id(pad) in skip_pads:
                continue
            g = pad_polygon(fp, pad, rule.clearance + MARGIN_MM)
            for lay in pad_layers(fp, pad, copper):
                if lay in per:
                    per[lay].append(g)
            if pad.drill and pad.kind == "np_thru_hole":
                for geoms in per.values():
                    geoms.append(g)
    wx0, wy0 = win.x0, win.y0
    wx1, wy1 = win.xy(win.nx - 1, win.ny - 1)
    for item in extra:  # fixed copper already on the board (macros, earlier pairs)
        if item.get("net") in skip_copper_nets:
            continue
        if "points" in item:
            if item["layer"] not in per:
                continue
            pts = item["points"]
            pad_r = item["width"] / 2 + rule.clearance + MARGIN_MM
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            if max(xs) + pad_r < wx0 or min(xs) - pad_r > wx1 or max(ys) + pad_r < wy0 or min(ys) - pad_r > wy1:
                continue
            g = LineString(pts).buffer(pad_r)
            per[item["layer"]].append(g)
        else:
            pad_r = item["diameter"] / 2 + rule.clearance + MARGIN_MM
            ix, iy = item["x"], item["y"]
            if ix + pad_r < wx0 or ix - pad_r > wx1 or iy + pad_r < wy0 or iy - pad_r > wy1:
                continue
            g = Point(ix, iy).buffer(pad_r)
            for geoms in per.values():
                geoms.append(g)
    pad_nets = {f"{fp.ref}-{p.number}": p.net for fp in board.footprints for p in fp.pads}
    for row in board.obstacles:
        layer = row["copper"]
        if layer not in per or row.get("net"):
            continue
        if row["overlapping_pads"] and (
            row.get("kind") != "copper_graphic"
            or any(pad_nets.get(name) in skip_pad_nets for name in row["overlapping_pads"])
        ):
            continue
        # Mask apertures only forbid copper overlapping the opening (solder_mask_bridge);
        # copper graphics already carry grown_mm from pcbnew.
        if row.get("kind") == "mask_aperture":
            pad_buf = MARGIN_MM
        else:
            grown = float(row.get("grown_mm") or 0.0)
            pad_buf = max(0.0, rule.clearance - grown) + MARGIN_MM
        per[layer].extend(Polygon(ring).buffer(pad_buf) for ring in row["outlines"] if len(ring) >= 3)
    edge = None
    if board.outline:
        inside = unary_union([Polygon(o.outer, o.holes) for o in board.outline]).buffer(-rule.clearance - MARGIN_MM)
        box = Polygon([(win.x0 - 1, win.y0 - 1), (win.x0 + win.nx * win.res + 1, win.y0 - 1),
                       (win.x0 + win.nx * win.res + 1, win.y0 + win.ny * win.res + 1),
                       (win.x0 - 1, win.y0 + win.ny * win.res + 1)])
        edge = box.difference(inside)
    out = {}
    for lay, geoms in per.items():
        g = unary_union(geoms) if geoms else None
        if edge is not None:
            g = edge if g is None else g.union(edge)
        out[lay] = win.raster(g)
    return out


class Exits:
    """Which pads can still be reached by a trace once a pair's copper is locked.

    A locked pair is a wall on its layer.  On StickHub the router then left 12 supply connections
    unrouted that it had routed without the pairs (gate C3): a pair ran around a corner of the hub IC
    and closed a pin and its capacitor into a pocket.  So a candidate is judged like this: the free
    room for a trace centre (both outer layers, joined where a via fits) is split into connected
    regions; a pad that could reach the largest region before the candidate must still reach it after.
    """

    def __init__(self, board: Board, win: Window, rule: PairRule, fixed: list[dict], own_nets: set[str],
                 blocked_drills: np.ndarray):
        self.win, self.rule, self.blocked_drills = win, rule, blocked_drills
        self.raw = obstacles(board, win, rule, fixed)
        self.grow = _disk(rule.width / 2 / win.res)
        self.via_grow = _disk(rule.via_d / 2 / win.res)
        reach = rule.clearance + MARGIN_MM + rule.width / 2 + 1.2 * win.res  # just outside a pad's own halo
        self.pads: list[tuple[str, dict[str, np.ndarray]]] = []
        for fp in board.footprints:
            for pad in fp.pads:
                if not pad.net or pad.net in own_nets or pad.kind == "np_thru_hole":
                    continue
                x, y = fp.pad_world(pad)
                i, j = win.cell(x, y)
                if not (0 <= i < win.nx and 0 <= j < win.ny):
                    continue
                ring = win.raster(pad_polygon(fp, pad, reach))
                self.pads.append((f"{fp.ref}-{pad.number}", {lay: np.flatnonzero(ring)
                                                           for lay in pad_layers(fp, pad, win.layers)}))
        main = self._main(self.raw)
        self.before = [self._reaches(main, cells) for _name, cells in self.pads]

    def _main(self, raw: dict[str, np.ndarray]) -> dict[str, np.ndarray]:
        """Per layer, the free trace-centre cells that belong to the largest region."""
        free = {lay: ~ndimage.binary_dilation(m, structure=self.grow) for lay, m in raw.items()}
        labels, offset = {}, 0
        for lay, m in free.items():
            lab, n = ndimage.label(m, structure=np.ones((3, 3), bool))
            labels[lay] = np.where(lab > 0, lab + offset, 0)
            offset += n
        parent = list(range(offset + 1))

        def find(k: int) -> int:
            while parent[k] != k:
                parent[k] = parent[parent[k]]
                k = parent[k]
            return k

        lays = list(labels)
        if len(lays) > 1:
            union = np.zeros((self.win.ny, self.win.nx), bool)
            for m in raw.values():
                union |= m
            via_ok = ~ndimage.binary_dilation(union, structure=self.via_grow) & ~self.blocked_drills
            for la, lb in itertools.pairwise(lays):
                both = via_ok & (labels[la] > 0) & (labels[lb] > 0)
                for x, y in set(zip(labels[la][both].tolist(), labels[lb][both].tolist(), strict=True)):
                    parent[find(x)] = find(y)
        root = np.array([find(k) for k in range(offset + 1)])
        sizes = np.zeros(offset + 1, np.int64)
        for lab in labels.values():
            sizes += np.bincount(root[lab].ravel(), minlength=offset + 1)
        sizes[0] = 0
        best = int(np.argmax(sizes))
        return {lay: (root[lab] == best) & (lab > 0) for lay, lab in labels.items()}

    @staticmethod
    def _reaches(main: dict[str, np.ndarray], cells: dict[str, np.ndarray]) -> bool:
        return any(main[lay].ravel()[idx].any() for lay, idx in cells.items() if lay in main)

    def closed_in(self, tracks: list[dict], vias: list[dict]) -> list[str]:
        """Pads that the given copper cuts off from the largest free region."""
        grow = self.rule.clearance + MARGIN_MM
        raw = {lay: m.copy() for lay, m in self.raw.items()}
        for t in tracks:
            if t["layer"] in raw:
                raw[t["layer"]] |= self.win.raster(LineString(t["points"]).buffer(t["width"] / 2 + grow))
        for v in vias:
            g = self.win.raster(Point(v["x"], v["y"]).buffer(v["diameter"] / 2 + grow))
            for m in raw.values():
                m |= g
        main = self._main(raw)
        return [name for (name, cells), was in zip(self.pads, self.before, strict=True)
                if was and not self._reaches(main, cells)]


# --------------------------------------------------------------------------- routing
PORTAL_TAIL_MM = 0.3  # declared: straight run at pair pitch before the coupled section starts


def portal_terminal(board: Board, term: Terminal, rule: PairRule, fixed: list[dict]) -> Terminal | None:
    """The terminal with a symmetric fan-out built for both legs at once, or None.

    Next to fine-pitch pins the coupled section cannot reach the pads: the first leg's clearance
    closes the way of the second. Each leg therefore leaves its pad straight along the pad's axis,
    jogs at 45 degrees to the pair's pitch and runs a short tail; the two tails end side by side at
    the portal, where the coupled section and the grid search take over. Both leads are checked
    against the exact pad shapes, the fixed copper and each other. The lead keeps the pair's width
    when that fits and necks down to the board's minimum track width when it does not.
    """
    (fp_a, pa), (fp_b, pb) = term.pads["pos"], term.pads["neg"]
    if fp_a is not fp_b:
        return None
    a, b = fp_a.pad_world(pa), fp_b.pad_world(pb)
    is_square = any(abs(p.size[0] - p.size[1]) < 1e-6 for p in (pa, pb))
    if is_square:
        # Square/circular pads (BGA/QFN/pin headers): derive exit perpendicular to pad-to-pad axis,
        # pointing outward from the footprint center.
        pdx, pdy = b[0] - a[0], b[1] - a[1]
        plen = math.hypot(pdx, pdy)
        if plen < 1e-6:
            return None
        n1 = (-pdy / plen, pdx / plen)
        n2 = (pdy / plen, -pdx / plen)
        mid_x, mid_y = 0.5 * (a[0] + b[0]), 0.5 * (a[1] + b[1])
        fcx, fcy = fp_a.position
        vx, vy = mid_x - fcx, mid_y - fcy
        ox, oy = n1 if (vx * n1[0] + vy * n1[1]) >= (vx * n2[0] + vy * n2[1]) else n2
    else:
        out_a, out_b = outward(fp_a, pa), outward(fp_b, pb)
        if math.dist(out_a, out_b) > 1e-6:
            return None
        ox, oy = out_a
    lateral = (b[0] - a[0]) * -oy + (b[1] - a[1]) * ox  # signed pad pitch across the exit axis
    along = (b[0] - a[0]) * ox + (b[1] - a[1]) * oy
    if abs(along) > 1e-4 or abs(lateral) < 1e-6:
        return None
    ux, uy = (-oy, ox) if lateral > 0 else (oy, -ox)  # from the pos pad towards the neg pad
    shift = (abs(lateral) - rule.pitch) / 2  # each leg moves this far towards its partner (negative: apart)
    copper = [cl.canonical for cl in board.copper_layers]
    other_pads = [pad_polygon(fp, pad) for fp in board.footprints for pad in fp.pads
                  if pad.net not in (pa.net, pb.net) and term.layer in pad_layers(fp, pad, copper)]
    own = {"pos": pa.net, "neg": pb.net}
    partner_pad = {"pos": pad_polygon(fp_b, pb), "neg": pad_polygon(fp_a, pa)}
    inside = unary_union([Polygon(o.outer, o.holes) for o in board.outline]) if board.outline else None
    for width in dict.fromkeys((rule.width, max(board.rules.get("min_track_width", rule.width), 1e-3))):
        if width > rule.width + 1e-9:
            continue
        straight = max(pa.size) / 2 + rule.clearance + width / 2 + 2 * GRID_MM
        points, lead, ok = {}, [], True
        for leg, start, sign in (("pos", a, 1.0), ("neg", b, -1.0)):
            knee = (start[0] + ox * straight, start[1] + oy * straight)
            jog = (knee[0] + sign * ux * shift + ox * abs(shift), knee[1] + sign * uy * shift + oy * abs(shift))
            end = (jog[0] + ox * PORTAL_TAIL_MM, jog[1] + oy * PORTAL_TAIL_MM)
            pts = [start, knee, jog, end] if abs(shift) > 1e-6 else [start, end]
            shape = LineString(pts).buffer(width / 2)
            track = {"layer": term.layer, "width": width, "net": own[leg], "points": pts}
            if (any(shape.distance(g) < rule.clearance - 1e-9 for g in [*other_pads, partner_pad[leg]])
                    or (inside is not None and not inside.buffer(-rule.clearance).covers(shape))
                    or not _copper_separated([track], [], [c for c in fixed if c.get("net") != own[leg]], rule.clearance)):
                ok = False
                break
            points[leg] = end
            lead.append(track)
        if ok and _copper_separated([lead[0]], [], [lead[1]], rule.clearance):
            return replace(term, portal=points, lead=lead)
    return None


def _one_per_part(terms: list[Terminal]) -> list[Terminal]:
    """Keep the closest-spaced terminal of each part; its other pads on the pair are stubs."""
    best: dict[str, Terminal] = {}
    for term in terms:
        spacing = math.dist(*(fp.pad_world(pad) for fp, pad in term.pads.values()))
        held = best.get(term.refs)
        if held is None or spacing < math.dist(*(fp.pad_world(pad) for fp, pad in held.pads.values())):
            best[term.refs] = term
    return [term for term in terms if best[term.refs] is term]


COUPLED_SHARE_MIN = 0.7  # plan 4.2 gate 1: a segmented pair counts only above this share


def portal_reach(rule: PairRule) -> float:
    """Room a pair needs off a pad row before it runs coupled: clearance, a turn to its pitch and the tail."""
    return rule.clearance + rule.width + rule.pitch + PORTAL_TAIL_MM


def _pad_mid(term: Terminal) -> tuple[float, float]:
    (ax, ay), (bx, by) = (fp.pad_world(pad) for fp, pad in term.pads.values())
    return (ax + bx) / 2, (ay + by) / 2


def _free_span(a: Terminal, b: Terminal) -> float:
    """Smallest copper-to-copper distance between the pads of two terminals."""
    return min(pad_polygon(fa, pa).distance(pad_polygon(fb, pb))
               for fa, pa in a.pads.values() for fb, pb in b.pads.values())


def _manhattan(terms: list[Terminal]) -> float:
    return sum(abs(p[0] - q[0]) + abs(p[1] - q[1]) for p, q in itertools.pairwise([_pad_mid(t) for t in terms]))


def _fine_pitch_fallback(board: Board, pos: str, neg: str, rule: PairRule, fixed: list[dict], core,
                         retry_coarse: bool) -> PairRoute | None:
    """Second strategy for a pair the grid search could not route whole.

    Portal fan-outs at fine-pitch pins; one terminal per part (a connector's duplicate pins are
    left to the general router); the board's smallest legal via; and a hop at either end of the
    chain that is too short to hold two fan-outs is delegated to the general router
    (``short_hop_delegated``): no coupled section fits there and length tuning next to a
    protection part is wrong.  The pair then counts only if the part routed here covers
    COUPLED_SHARE_MIN of the path.
    """
    found = terminals(board, pos, neg)
    if not all(isinstance(term, Terminal) for term in found):
        return None
    whole = chain(_one_per_part(found))
    kept, delegated = list(whole), []
    limit = 2 * portal_reach(rule)
    while len(kept) > 2:
        spans = {0: _free_span(kept[0], kept[1]), -1: _free_span(kept[-2], kept[-1])}
        end = min(spans, key=spans.get)
        if spans[end] >= limit:
            break
        a, b = (kept[0], kept[1]) if end == 0 else (kept[-2], kept[-1])
        delegated.append({"from": a.refs, "to": b.refs, "label": "short_hop_delegated",
                          "free_span_mm": round(spans[end], 3), "limit_mm": round(limit, 3),
                          "direct_mm": round(math.dist(_pad_mid(a), _pad_mid(b)), 3)})
        kept.pop(end)
    share = round(_manhattan(kept) / _manhattan(whole), 4) if _manhattan(whole) else 1.0
    terms = [portal_terminal(board, term, rule, fixed) or term for term in kept]
    if len(terms) < 2 or not (delegated or any(term.portal for term in terms)):
        return None
    via_d = max(board.rules.get("min_via_diameter", rule.via_d), 1e-3)
    via_drill = max(board.rules.get("min_through_drill", rule.via_drill), 1e-3)
    small = replace(rule, via_d=via_d, via_drill=via_drill) if via_d < rule.via_d - 1e-9 else rule
    for coarse in (False, True) if retry_coarse else (False,):
        result = _route_order(board, terms, pos, neg, small, fixed, core, coarse=coarse)
        if result.failed is None:
            result.fanout = "portal" if any(term.portal for term in terms) else None
            result.delegated, result.coupled_share = delegated, share
            if share < COUPLED_SHARE_MIN:
                result.tracks, result.vias = [], []
                result.failed = f"coupled share {share:.2f} is below {COUPLED_SHARE_MIN}"
            if small is not rule:
                result.via = (via_d, via_drill)
            used = {id(pad) for term in terms for _fp, pad in term.pads.values()}
            result.stubs = [f"{fp.ref}.{pad.number}" for fp in board.footprints for pad in fp.pads
                            if pad.net in (pos, neg) and id(pad) not in used]
            return result
    return None


def stub_pads(board: Board, pos: str, neg: str, terms: list[Terminal] | None = None) -> list[str]:
    """Pads on the pair that belong to no terminal and are their part's only pad on it (test points).

    They are stubs for the general router, not pair terminals. A lone pad that pairs up with
    another part's pad (two ESD diodes side by side) is in a terminal and is not a stub.
    """
    if terms is None:
        terms = terminals(board, pos, neg)
    used = {id(pad) for term in terms if isinstance(term, Terminal) for _fp, pad in term.pads.values()}
    on_pair = [(fp, pad) for fp in board.footprints for pad in fp.pads if pad.net in (pos, neg)]
    count = Counter(fp.ref for fp, _pad in on_pair)
    return [f"{fp.ref}.{pad.number}" for fp, pad in on_pair if count[fp.ref] == 1 and id(pad) not in used]


def route_pair(board: Board, pos: str, neg: str, rule: PairRule, *,
               fixed: list[dict] | None = None, retry_coarse: bool = False) -> PairRoute:
    res = _route_pair(board, pos, neg, rule, fixed=fixed, retry_coarse=retry_coarse)
    res.stubs = stub_pads(board, pos, neg)
    if res.failed is not None:
        import placer_core

        other = _fine_pitch_fallback(board, pos, neg, rule, list(fixed or []), placer_core, retry_coarse)
        if other is not None:
            return other
    return res


def _route_pair(board: Board, pos: str, neg: str, rule: PairRule, *,
                fixed: list[dict] | None = None, retry_coarse: bool = False) -> PairRoute:
    import placer_core

    res = PairRoute(pos, neg)
    terms = chain(terminals(board, pos, neg))
    if len(terms) < 2:
        res.failed = f"found {len(terms)} side-by-side terminal(s); need 2"
        return res
    total_pads = sum(pad.net in (pos, neg) for fp in board.footprints for pad in fp.pads)
    if 2 * len(terms) != total_pads:
        total_pads -= len(stub_pads(board, pos, neg, terms))
    if 2 * len(terms) != total_pads:
        res.failed = f"{total_pads - 2 * len(terms)} pair pad(s) have no matched terminal"
        return res
    result = _route_order(board, terms, pos, neg, rule, fixed or [], placer_core)
    if result.failed is not None and len(terms) == 3:
        # One bounded alternative for connector, IC, and protection terminal.
        alternate = _route_order(board, [terms[0], terms[2], terms[1]], pos, neg, rule, fixed or [], placer_core)
        if alternate.failed is None:
            return alternate
    if result.failed is not None and retry_coarse:
        coarse = _route_order(board, terms, pos, neg, rule, fixed or [], placer_core, coarse=True)
        if coarse.failed is None:
            return coarse
        if len(terms) > 2 and coarse.failed.startswith("pair skew"):
            balanced = _route_order(
                board, terms, pos, neg, rule, fixed or [], placer_core,
                coarse=True, segment_skew=rule.skew_max / (len(terms) - 1),
            )
            if balanced.failed is None:
                return balanced
    return result


def _pair_routing_layers(board: Board) -> list[str]:
    """Return outer layers plus inner non-plane signal layers adjacent to a GND plane."""
    from ..ir import is_ground_net, plane_zone_layers

    ordered = sorted(board.copper_layers, key=lambda c: c.index)
    canons = [cl.canonical for cl in ordered]
    outer = [c for c in canons if c in ("F.Cu", "B.Cu")]
    if len(ordered) < 4:
        return outer
    by_canon = {cl.name: cl.canonical for cl in ordered}
    planes = plane_zone_layers(board)
    gnd_lyrs: set[str] = set()
    plane_lyrs: set[str] = set()
    for z in board.zones:
        if z.get("uuid") in planes:
            lyrs = {by_canon.get(n, n) for n in planes[z["uuid"]]}
            plane_lyrs |= lyrs
            if is_ground_net(z.get("net")):
                gnd_lyrs |= lyrs
    for r in board.stackup.roles:
        if r.role == "plane" and r.net:
            c = by_canon.get(r.layer, r.layer)
            plane_lyrs.add(c)
            if is_ground_net(r.net):
                gnd_lyrs.add(c)
    inner_sig: list[str] = []
    for idx, c in enumerate(canons):
        if c in ("F.Cu", "B.Cu") or c in plane_lyrs:
            continue
        adj = {canons[j] for j in (idx - 1, idx + 1) if 0 <= j < len(canons)}
        if adj & gnd_lyrs:
            inner_sig.append(c)
    return outer + inner_sig


def _route_order(board: Board, terms: list[Terminal], pos: str, neg: str,
                 rule: PairRule, fixed: list[dict], core, *, coarse: bool = False,
                 segment_skew: float | None = None) -> PairRoute:
    res = PairRoute(pos, neg)
    layers = _pair_routing_layers(board)
    if rule.allowed_layers:
        allowed_set = set(rule.allowed_layers)
        filtered = [lay for lay in layers if lay in allowed_set]
        if not filtered:
            res.failed = f"net_layer_rules allows {list(rule.allowed_layers)}, none available for pair routing"
            return res
        layers = filtered
    fixed = list(fixed)
    holes = _existing_holes(board, fixed)
    hole_clearance = board.rules.get("hole_to_hole", 0.0)
    tracks, vias = [], []
    segment_rule = rule if segment_skew is None else replace(rule, skew_max=segment_skew)
    for a, b in itertools.pairwise(terms):
        seg = _route_segment(board, a, b, segment_rule, layers, fixed, core, coarse)
        res.segments.append(seg["info"])
        if seg["failed"]:
            res.failed = seg["failed"]
            return res
        tracks.extend(seg["tracks"])
        vias.extend(seg["vias"])
        fixed += seg["tracks"] + seg["vias"]

    for term in terms:
        tracks.extend(getattr(term, "lead", ()))
    lengths = _leg_lengths(tracks, {"pos": pos, "neg": neg})
    skew = abs(lengths["pos"] - lengths["neg"])
    pos_vias = sum(v["net"] == pos for v in vias)
    neg_vias = sum(v["net"] == neg for v in vias)
    if skew > rule.skew_max + 1e-9:
        res.failed = f"pair skew {skew:.6g} mm exceeds {rule.skew_max:.6g} mm"
    elif pos_vias != neg_vias:
        res.failed = f"unequal via counts ({pos_vias} vs {neg_vias})"
    elif pos_vias > rule.max_vias_per_leg:
        res.failed = f"{pos_vias} vias per leg exceeds {rule.max_vias_per_leg}"
    elif not _holes_separated(vias, holes, hole_clearance):
        res.failed = "via holes violate drill clearance"
    elif not _copper_separated(
        [t for t in tracks if t["net"] == pos],
        [v for v in vias if v["net"] == pos],
        [item for item in tracks + vias if item["net"] == neg],
        rule.clearance,
    ):
        res.failed = "pair legs violate copper clearance"
    else:
        res.tracks = tracks
        res.vias = vias
    return res


def _pair_starts(win: Window, blocked: np.ndarray, term: Terminal, toward: tuple[float, float],
                 sectors: int = SECTORS) -> list[tuple[int, int]]:
    """Free centreline cells within BREAKOUT_MM, taking the nearest one in each sector.

    Cells on every side matter: where the coupled section starts decides which leg runs on which side,
    so a pair whose pads are in the opposite order at the two ends is solved by starting behind the pads.
    """
    mx, my = term.mid
    dx, dy = win.X - mx, win.Y - my
    dist = np.hypot(dx, dy)
    score = dist - 0.3 * (dx * toward[0] + dy * toward[1])
    score[blocked | (dist > BREAKOUT_MM)] = np.inf
    sector = (np.floor((np.arctan2(dy, dx) + math.pi) / (2 * math.pi) * sectors).astype(int)) % sectors
    out = []
    for k in range(sectors):
        masked = np.where(sector == k, score, np.inf)
        flat = int(np.argmin(masked))
        j, i = np.unravel_index(flat, masked.shape)
        if np.isfinite(masked[j, i]):
            out.append((float(masked[j, i]), int(i), int(j)))
    return [(i, j) for _s, i, j in sorted(out)]


def _spread(combos: list[tuple]) -> list[tuple]:
    """Order the start/end combinations: cheapest first, but every other try goes to an end place not tried yet.

    Sorted by cost alone, the first dozen combinations were one end place with a dozen near-identical
    starts (StickHub ``/U7D``: the entry beside the connector pads, the one the expert used, was never tried).
    """
    fresh, rest, seen = [], [], set()
    for combo in sorted(combos):
        if combo[3] not in seen:
            seen.add(combo[3])
            fresh.append(combo)
        else:
            rest.append(combo)
    out = []
    for k in range(max(len(fresh), len(rest))):
        out += fresh[k:k + 1] + rest[k:k + 1]
    return out


def _pos_left(term: Terminal, origin: tuple[float, float], d: tuple[float, float]) -> bool:
    def left(p):
        return d[0] * (p[1] - origin[1]) - d[1] * (p[0] - origin[0])
    return left(term.xy("pos")) >= left(term.xy("neg"))


def _cells_to_copper(win: Window, path, layers, net: str, rule: PairRule) -> tuple[list[dict], list[dict]]:
    """A single-trace grid path as tracks (one per layer run) and vias at layer changes."""
    tracks, vias, run, run_layer = [], [], [], None
    for i, j, k in path:
        p = win.xy(i, j)
        if run_layer is not None and layers[k] != run_layer:
            if len(run) > 1:
                tracks.append({"layer": run_layer, "width": rule.width_for(run_layer), "net": net, "points": _simplify(run)})
            vias.append({"x": p[0], "y": p[1], "diameter": rule.via_d, "drill": rule.via_drill, "net": net,
                         "layers": ["F.Cu", "B.Cu"]})
            run = []
        run_layer = layers[k]
        run.append(p)
    if len(run) > 1:
        tracks.append({"layer": run_layer, "width": rule.width_for(run_layer), "net": net, "points": _simplify(run)})
    return tracks, vias


def _block_drills(win: Window, mask: np.ndarray, holes: list[tuple],
                  diameter: float, clearance: float) -> None:
    for h in holes:
        x, y, drill = h[0], h[1], h[2]
        radius = (diameter + drill) / 2 + clearance
        i0, j0 = win.cell(x - radius, y - radius)
        i1, j1 = win.cell(x + radius, y + radius)
        i0, j0 = max(0, i0), max(0, j0)
        i1, j1 = min(win.nx - 1, i1), min(win.ny - 1, j1)
        if i0 > i1 or j0 > j1:
            continue
        area = np.s_[j0:j1 + 1, i0:i1 + 1]
        mask[area] |= (win.X[area] - x) ** 2 + (win.Y[area] - y) ** 2 < (radius - 1e-6) ** 2


def _is_octilinear(a: tuple[float, float], b: tuple[float, float]) -> bool:
    dx, dy = abs(b[0] - a[0]), abs(b[1] - a[1])
    return dx < 1e-5 or dy < 1e-5 or abs(dx - dy) < 1e-5


def _pad_exit_dogleg(a: tuple[float, float], b: tuple[float, float]) -> list[tuple[float, float]]:
    """Connect *a* to *b* using strictly 0/45/90-degree segments (no off-angle tilts)."""
    dx = b[0] - a[0]
    dy = b[1] - a[1]
    if math.hypot(dx, dy) < 1e-4:
        return []
    if _is_octilinear(a, b):
        return [a, b]
    diag = min(abs(dx), abs(dy))
    knee = (round(a[0] + math.copysign(diag, dx), 6), round(a[1] + math.copysign(diag, dy), 6))
    return [a, knee, b]


def _drop_backtracks(points: list) -> list:
    """Remove points where a polyline doubles back on itself along one line.

    A breakout ends on a grid cell and then a short lead goes to the exact leg end; when the cell lies
    past that end the copper runs out and back over the same line. The overshoot is pure grid rounding,
    adds no connection, and on fine-pitch pads it is the part that breaks clearance: on the ADuM3165
    USB pair every breakout at the SSOP pins failed by exactly 0.02 mm because of it. Dropping the
    turning point keeps the same start, end and route, just without the spike.
    """
    pts = [tuple(p) for p in points]
    changed = True
    while changed and len(pts) >= 3:
        changed = False
        for k in range(1, len(pts) - 1):
            a, b, c = pts[k - 1], pts[k], pts[k + 1]
            ab = (b[0] - a[0], b[1] - a[1])
            bc = (c[0] - b[0], c[1] - b[1])
            cross = ab[0] * bc[1] - ab[1] * bc[0]
            dot = ab[0] * bc[0] + ab[1] * bc[1]
            scale = max(math.hypot(*ab) * math.hypot(*bc), 1e-12)
            if dot < 0 and abs(cross) / scale < 1e-6:
                del pts[k]
                changed = True
                break
    out = [pts[0]] + [q for prev, q in itertools.pairwise(pts) if math.dist(prev, q) > 1e-9]
    return [list(q) for q in out] if points and isinstance(points[0], list) else out


def _breakout(win: Window, raw: dict[str, np.ndarray], layers, own_copper: list[dict], start: tuple, end: tuple,
              net: str, rule: PairRule, core, allow_via: bool, *,
              blocked_drills: np.ndarray | None = None) -> tuple[list[dict], list[dict]] | None:
    """One leg from its pad to its place in the pair, at single-trace width (A*).

    A via is allowed only when the pad and the coupled section are on different layers: then each leg takes
    exactly one, as an expert does next to a fine-pitch IC, and the legs may cross on the pad's layer.
    """
    (start_xy, sl), (end_xy, el) = start, end
    # Any legal breakout has length <= BREAKOUT_MAX_MM (6 mm); by the triangle inequality,
    # cropping to a generous margin around (start_xy, end_xy) preserves every legal path
    # while avoiding board-wide dilation and A* expansion on blocked breakouts.
    crop_pad = BREAKOUT_MAX_MM / 2.0 + max(1.5, rule.via_d + rule.clearance)
    sub_win, (i0, j0, i1, j1) = win.crop(
        min(start_xy[0], end_xy[0]) - crop_pad,
        min(start_xy[1], end_xy[1]) - crop_pad,
        max(start_xy[0], end_xy[0]) + crop_pad,
        max(start_xy[1], end_xy[1]) + crop_pad,
    )
    swx0, swy0 = sub_win.x0, sub_win.y0
    swx1, swy1 = sub_win.xy(sub_win.nx - 1, sub_win.ny - 1)
    grown = {}
    for lay in layers:
        m = raw[lay][j0:j1, i0:i1].copy()
        for item in own_copper:  # the other leg is an obstacle like any other net
            if "points" in item:
                if item["layer"] != lay:
                    continue
                pts = item["points"]
                pad_r = item["width"] / 2 + rule.clearance + MARGIN_MM
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                if max(xs) + pad_r < swx0 or min(xs) - pad_r > swx1 or max(ys) + pad_r < swy0 or min(ys) - pad_r > swy1:
                    continue
                g = LineString(pts).buffer(pad_r)
            else:
                pad_r = item["diameter"] / 2 + rule.clearance + MARGIN_MM
                ix, iy = item["x"], item["y"]
                if ix + pad_r < swx0 or ix - pad_r > swx1 or iy + pad_r < swy0 or iy - pad_r > swy1:
                    continue
                g = Point(ix, iy).buffer(pad_r)
            m |= sub_win.raster(g)
        grown[lay] = m
    blocked = {lay: ndimage.binary_dilation(m, structure=_disk(rule.width_for(lay) / 2 / sub_win.res)) for lay, m in grown.items()}
    if allow_via:
        union = np.zeros((sub_win.ny, sub_win.nx), bool)
        for m in grown.values():
            union |= m
        via_blocked = ndimage.binary_dilation(union, structure=_disk(rule.via_d / 2 / sub_win.res))
        if blocked_drills is not None:
            via_blocked |= blocked_drills[j0:j1, i0:i1]
        via_ok = (~via_blocked).astype(np.uint8)
    else:
        via_ok = np.zeros((sub_win.ny, sub_win.nx), np.uint8)
    li = {lay: k for k, lay in enumerate(layers)}
    si, sj = sub_win.cell(*start_xy)
    ei, ej = sub_win.cell(*end_xy)
    for i, j, lay in ((si, sj, sl), (ei, ej, el)):
        blocked[lay][j, i] = False
    stack = np.stack([blocked[lay] for lay in layers]).astype(np.uint8)
    path = core.grid_astar(sub_win.nx, sub_win.ny, len(layers), stack.tobytes(), via_ok.tobytes(),
                           [(si, sj, li[sl])], [(ei, ej, li[el])], VIA_COST, TURN45, TURN90, 2_000_000)
    if path is None:
        return None
    tracks, vias = _cells_to_copper(sub_win, path, layers, net, rule)
    if not tracks and not vias:
        lead = _pad_exit_dogleg(start_xy, end_xy)
        if lead:
            tracks.append({"layer": sl, "width": rule.width_for(sl), "net": net, "points": lead})
    elif len(tracks) == 1 and not vias and len(tracks[0]["points"]) == 2 and sl == el and _is_octilinear(start_xy, end_xy):
        if start_xy != end_xy:
            tracks[0]["points"] = [start_xy, end_xy]
    else:
        first, last = (tracks[0], tracks[-1]) if tracks else (None, None)
        for track, is_start, layer, grid_xy, actual in (
            (first, True, sl, sub_win.xy(si, sj), start_xy),
            (last, False, el, sub_win.xy(ei, ej), end_xy),
        ):
            lead = _pad_exit_dogleg(actual, grid_xy) if is_start else _pad_exit_dogleg(grid_xy, actual)
            if not lead:
                continue
            idx = 0 if is_start else -1
            if track is not None and track["layer"] == layer and track["points"][idx] == grid_xy:
                if is_start:
                    track["points"] = lead[:-1] + track["points"]
                else:
                    track["points"] = track["points"] + lead[1:]
            else:
                tracks.append({"layer": layer, "width": rule.width_for(layer), "net": net, "points": lead})
    for track in tracks:
        track["points"] = _drop_backtracks(track["points"])
    tracks = [track for track in tracks if len(track["points"]) >= 2]
    if not _copper_separated(tracks, vias, own_copper, rule.clearance):
        return None
    return tracks, vias


def _leg_lengths(tracks: list[dict], nets: dict[str, str]) -> dict[str, float]:
    out = {"pos": 0.0, "neg": 0.0}
    for t in tracks:
        leg = "pos" if t["net"] == nets["pos"] else "neg"
        out[leg] += LineString(t["points"]).length
    return out


def _breakouts_at(win, leg_raw, layers, term: Terminal, ends, which: int, nets, rule, core, tracks, vias, cl,
                  blocked_drills: np.ndarray, hole_clearance: float):
    """Both legs' breakouts at one terminal; if the first one blocks the second, try the other order."""
    allow_via = term.layer != cl
    for order in (("pos", "neg"), ("neg", "pos")):
        t_add, v_add, ok = [], [], True
        for leg in order:
            lay_e, end_xy = ends[leg][which]
            others = [t for t in tracks + vias + t_add + v_add if t["net"] != nets[leg]]
            via_mask = blocked_drills.copy() if allow_via else None
            if via_mask is not None:
                holes = [(v["x"], v["y"], v["drill"]) for v in vias + v_add]
                _block_drills(win, via_mask, holes, rule.via_drill, hole_clearance)
                for lead in getattr(term, "lead", ()):  # no via against the partner's fan-out lead
                    if lead["net"] != nets[leg]:
                        via_mask |= win.raster(LineString(lead["points"]).buffer(
                            lead["width"] / 2 + rule.via_d / 2 + rule.clearance + MARGIN_MM))
            got = _breakout(win, leg_raw[leg], layers, others, (term.xy(leg), term.layer), (end_xy, lay_e), nets[leg],
                            rule, core, allow_via, blocked_drills=via_mask)
            if got is None or sum(LineString(t["points"]).length for t in got[0]) > BREAKOUT_MAX_MM:
                ok = False
                break
            t_add += got[0]
            v_add += got[1]
        if ok:
            counts = {leg: sum(v["net"] == nets[leg] for v in v_add) for leg in ("pos", "neg")}
            if counts["pos"] == counts["neg"]:
                return t_add, v_add, None
    return None, None, f"breakout at {term.refs}"


def _tune(win: Window, leg_raw: dict[str, dict[str, np.ndarray]], tracks: list[dict], nets: dict[str, str], rule: PairRule,
          skew: float) -> tuple[list[dict], float]:
    """Add length to the shorter leg with rectangular bumps (a small serpentine) until the skew is within limits.

    A bump adds twice its height. It goes on a straight piece of the shorter leg, on the side away from the
    other leg, and only where its copper keeps the clearance to every obstacle and to the other leg.
    """
    ln = _leg_lengths(tracks, nets)
    short = "pos" if ln["pos"] < ln["neg"] else "neg"
    other = "neg" if short == "pos" else "pos"
    raw = leg_raw[short]  # the partner's pads and copper are obstacles for the bumps
    need = skew - TUNE_TARGET * rule.skew_max
    if need <= 0:
        return tracks, skew
    base = max(3 * rule.width, rule.width + rule.clearance + rule.width)  # bump top length
    gap = base  # straight copper between bumps
    tracks = [dict(t) for t in tracks]
    partner = {lay: np.zeros((win.ny, win.nx), bool) for lay in raw}
    for t in tracks:
        if t["net"] == nets[other] and t["layer"] in partner:
            partner[t["layer"]] |= win.raster(LineString(t["points"]).buffer(t["width"] / 2 + rule.clearance
                                                                              + MARGIN_MM))
    cands = []
    for ti, t in enumerate(tracks):
        if t["net"] != nets[short]:
            continue
        for si, (p, q) in enumerate(itertools.pairwise(t["points"])):
            cands.append((math.dist(p, q), ti, si))
    insertions: dict[int, list[tuple[int, int]]] = {}
    for _length, ti, original_index in sorted(cands, reverse=True):
        if need <= 0:
            break
        t = tracks[ti]
        si = original_index + sum(count for index, count in insertions.get(ti, []) if index < original_index)
        p, q = t["points"][si], t["points"][si + 1]
        seg_len = math.dist(p, q)
        n_max = int((seg_len - gap) // (base + gap))
        if n_max < 1:
            continue
        d = _unit(p, q)
        mid = ((p[0] + q[0]) / 2, (p[1] + q[1]) / 2)
        # away from the partner leg: the side whose normal points from the partner to this segment
        others_xy = [pt for o in tracks if o["net"] == nets[other] for pt in o["points"]]
        nrm = (-d[1], d[0])
        if others_xy:
            near = min(others_xy, key=lambda pt: math.dist(pt, mid))
            if (mid[0] - near[0]) * nrm[0] + (mid[1] - near[1]) * nrm[1] < 0:
                nrm = (-nrm[0], -nrm[1])
        w_l = rule.width_for(t["layer"])
        blocked = ndimage.binary_dilation(raw[t["layer"]] | partner[t["layer"]],
                                          structure=_disk(w_l / 2 / win.res))
        chamfer_loss = 8.0 - 4.0 * math.sqrt(2.0)  # 4 beveled corners of leg c save (8 - 4*sqrt(2))*c vs 90 deg
        c_max = 0.20 * base  # keeps top flat >= 0.20*base and every corner strictly 45 degrees (135 deg interior)
        for h in TUNE_HEIGHTS:
            c_h = min(c_max, 0.25 * h)
            per_max = 2.0 * h - chamfer_loss * c_h
            if per_max <= 1e-6:
                continue
            n = min(n_max, max(1, math.ceil(need / per_max)))
            target_per = need / n
            if target_per >= per_max:
                h_use, c_use = h, c_h
            else:
                # Exact inverse of added_len(h_use) = 2*h_use - chamfer_loss*min(c_max, 0.25*h_use)
                h_cand = (target_per + chamfer_loss * c_max) / 2.0
                if 0.25 * h_cand >= c_max:
                    h_use, c_use = h_cand, c_max
                else:
                    h_use = target_per / (2.0 - 0.25 * chamfer_loss)
                    c_use = 0.25 * h_use
            added_per = 2.0 * h_use - chamfer_loss * c_use
            pts = [p]
            start = (seg_len - n * base - (n - 1) * gap) / 2
            for k in range(n):
                s0 = start + k * (base + gap)
                a0 = (p[0] + d[0] * s0, p[1] + d[1] * s0)
                p1 = (a0[0] + d[0] * c_use + nrm[0] * c_use, a0[1] + d[1] * c_use + nrm[1] * c_use)
                p2 = (a0[0] + d[0] * c_use + nrm[0] * (h_use - c_use), a0[1] + d[1] * c_use + nrm[1] * (h_use - c_use))
                p3 = (a0[0] + d[0] * (2.0 * c_use) + nrm[0] * h_use, a0[1] + d[1] * (2.0 * c_use) + nrm[1] * h_use)
                p4 = (a0[0] + d[0] * (base - 2.0 * c_use) + nrm[0] * h_use,
                      a0[1] + d[1] * (base - 2.0 * c_use) + nrm[1] * h_use)
                p5 = (a0[0] + d[0] * (base - c_use) + nrm[0] * (h_use - c_use),
                      a0[1] + d[1] * (base - c_use) + nrm[1] * (h_use - c_use))
                p6 = (a0[0] + d[0] * (base - c_use) + nrm[0] * c_use, a0[1] + d[1] * (base - c_use) + nrm[1] * c_use)
                a1 = (a0[0] + d[0] * base, a0[1] + d[1] * base)
                pts += [a0, p1, p2, p3, p4, p5, p6, a1]
            pts.append(q)
            new_geom = LineString(pts).buffer(w_l / 2).difference(LineString([p, q]).buffer(w_l / 2 + 1e-3))
            if (win.raster(new_geom) & blocked).any():
                continue
            t["points"] = t["points"][:si] + pts + t["points"][si + 2:]
            insertions.setdefault(ti, []).append((original_index, len(pts) - 2))
            need -= n * added_per
            break
    ln = _leg_lengths(tracks, nets)
    return tracks, abs(ln["pos"] - ln["neg"])


def _direct_terminal_link(win, leg_raw, a: Terminal, b: Terminal, nets, rule: PairRule, core):
    if a.layer != b.layer or any(math.dist(a.xy(leg), b.xy(leg)) > DIRECT_TERMINAL_MM for leg in nets):
        return None
    for order in (("pos", "neg"), ("neg", "pos")):
        tracks = []
        for leg in order:
            result = _breakout(win, leg_raw[leg], [a.layer], tracks, (a.xy(leg), a.layer),
                               (b.xy(leg), b.layer), nets[leg], rule, core, False)
            if result is None:
                break
            tracks.extend(result[0])
        else:
            lengths = _leg_lengths(tracks, nets)
            skew = abs(lengths["pos"] - lengths["neg"])
            if max(lengths.values()) <= DIRECT_TERMINAL_MM and skew <= rule.skew_max:
                return tracks, sum(lengths.values()), skew
    return None


def _route_segment(board, a: Terminal, b: Terminal, rule: PairRule, layers, fixed, core, coarse=False) -> dict:
    xs = [a.mid[0], b.mid[0]]
    ys = [a.mid[1], b.mid[1]]
    res = COARSE_GRID_MM if coarse else GRID_MM
    sectors = COARSE_SECTORS if coarse else SECTORS
    try_combos = COARSE_COMBOS if coarse else TRY_COMBOS
    coupled_layers = list(layers)
    win_layers = list(dict.fromkeys(coupled_layers + [a.layer, b.layer]))
    win = Window(board, (min(xs) - WINDOW_MM, min(ys) - WINDOW_MM, max(xs) + WINDOW_MM, max(ys) + WINDOW_MM),
                 win_layers, res=res)
    blocked_drills = np.zeros((win.ny, win.nx), bool)
    hole_clearance = board.rules.get("hole_to_hole", 0.0)
    _block_drills(win, blocked_drills, _existing_holes(board, fixed), rule.via_drill, hole_clearance)
    own = {a.pads["pos"][1].net, a.pads["neg"][1].net}
    term_pads = {id(pad) for term in (a, b) if term.portal is None for _fp, pad in term.pads.values()}
    # coupled section: every pad except the four terminal pads; earlier copper of these nets is not in the way
    raw = obstacles(board, win, rule, fixed, skip_pads=term_pads, skip_copper_nets=own)
    # a leg's breakout: everything except its own net, so the partner's pads and copper are obstacles
    leg_raw = {leg: obstacles(board, win, rule, fixed, skip_pad_nets={term_net}, skip_copper_nets={term_net})
               for leg, term_net in (("pos", a.pads["pos"][1].net), ("neg", a.pads["neg"][1].net))}
    own_pads = {lay: np.zeros_like(m) for lay, m in raw.items()}
    for term in (a, b):
        for fp, pad in term.pads.values():
            g = pad_polygon(fp, pad, rule.clearance + MARGIN_MM)
            for lay in pad_layers(fp, pad, win_layers):
                own_pads[lay] |= win.raster(g)
    center_blocked = {
        lay: ndimage.binary_dilation(
            m | own_pads[lay],
            structure=_disk((rule.pitch_for(lay) / 2 + rule.width_for(lay) / 2) / win.res),
        )
        for lay, m in raw.items()
    }
    info = {"from": a.refs, "to": b.refs}
    if coarse:
        info["grid_mm"] = res
    direction = np.subtract(b.mid, a.mid)
    norm = float(np.hypot(*direction)) or 1.0
    toward = (direction[0] / norm, direction[1] / norm)
    nets = {"pos": a.pads["pos"][1].net, "neg": a.pads["neg"][1].net}
    # the coupled section runs on one layer; allowed layers are tried, the terminals' own layer first
    order = sorted(coupled_layers, key=lambda lay: (lay != b.layer, lay != a.layer))
    # pads a couple of millimetres apart on one layer (connector pin to its protection part) are joined
    # pad to pad, as an expert does: no vias, nothing shorter exists
    direct = _direct_terminal_link(win, leg_raw, a, b, nets, rule, core) if a.layer in coupled_layers else None
    if direct is not None:
        tracks, uncoupled, skew = direct
        info.update(direct_layer=a.layer, uncoupled_mm=round(uncoupled, 3), skew_mm=round(skew, 3))
        return {"failed": None, "info": info, "tracks": tracks, "vias": []}
    candidates, reasons = [], []
    exits = Exits(board, win, rule, fixed, own, blocked_drills)
    no_via = np.zeros((win.ny, win.nx), np.uint8).tobytes()
    for cl in order:
        starts_a = _pair_starts(win, center_blocked[cl], a, toward, sectors)
        starts_b = _pair_starts(win, center_blocked[cl], b, (-toward[0], -toward[1]), sectors)
        if not starts_a or not starts_b:
            reasons.append(f"no room for the coupled pair on {cl}")
            continue
        blocked = center_blocked[cl].astype(np.uint8).tobytes()
        combos = []
        for sa, sb in itertools.product(starts_a, starts_b):
            pa, pb = win.xy(*sa), win.xy(*sb)
            d = np.subtract(pb, pa)
            n = float(np.hypot(*d)) or 1.0
            d = (d[0] / n, d[1] / n)
            # legs keep their order on one layer; a terminal on the other layer can swap them before its vias
            same = (_pos_left(a, pa, d) == _pos_left(b, pb, d)) or a.layer != cl or b.layer != cl
            combos.append((not same, math.dist(pa, a.mid) + math.dist(pb, b.mid) + n, sa, sb))
        for _swap, _cost, sa, sb in _spread(combos)[:try_combos]:
            path = core.grid_astar(win.nx, win.ny, 1, blocked, no_via, [(sa[0], sa[1], 0)], [(sb[0], sb[1], 0)],
                                   VIA_COST, TURN45, TURN90, 6_000_000)
            if path is None:
                reasons.append("centreline")
                continue
            try:
                tracks, vias, ends = _legs(win, path, [cl], a, b, rule)
            except OffsetError:
                reasons.append("centreline folds back")
                continue
            if b.layer == cl:  # same layer at b: the legs must arrive in the order of b's pads
                (_l, pos_end), (_l2, neg_end) = ends["pos"][-1], ends["neg"][-1]
                if math.dist(pos_end, b.xy("pos")) + math.dist(neg_end, b.xy("neg")) > \
                        math.dist(pos_end, b.xy("neg")) + math.dist(neg_end, b.xy("pos")):
                    reasons.append("legs arrive in swapped order")
                    continue
            uncoupled, ok = 0.0, True
            for term, which in ((a, 0), (b, -1)):
                t_add, v_add, why = _breakouts_at(win, leg_raw, win_layers, term, ends, which, nets, rule, core,
                                                  tracks, vias, cl, blocked_drills, hole_clearance)
                if why:
                    reasons.append(why)
                    ok = False
                    break
                tracks += t_add
                vias += v_add
                uncoupled += sum(LineString(t["points"]).length for t in t_add)
            if not ok:
                continue
            closed = exits.closed_in(tracks, vias)
            if closed:
                reasons.append(f"closes in {closed[0]}")
                continue
            ln = _leg_lengths(tracks, nets)
            skew = abs(ln["pos"] - ln["neg"])
            key = (skew > rule.skew_max, len(vias), round(skew, 3), round(ln["pos"] + ln["neg"], 3))
            candidates.append((key, tracks, vias, path, uncoupled, skew, cl))
            candidates.sort(key=lambda candidate: candidate[0])
            del candidates[TUNE_CANDIDATES:]
            if skew <= rule.skew_max / 2:
                break
        if candidates and not candidates[0][0][0]:
            break
    if not candidates:
        common = max(reasons, key=reasons.count) if reasons else "no attempt"
        info["attempts"] = {r: reasons.count(r) for r in sorted(set(reasons))}  # every reason, for the report
        return {"failed": f"{a.refs} -> {b.refs}: {common}", "info": info}
    _key, tracks, vias, path, uncoupled, raw_skew, cl = candidates[0]
    skew = raw_skew
    if raw_skew > rule.skew_max:
        for index, candidate in enumerate(candidates):
            _key, trial, trial_vias, trial_path, trial_uncoupled, trial_raw, trial_layer = candidate
            tuned, trial_skew = _tune(win, leg_raw, trial, nets, rule, trial_raw)
            if index == 0:
                tracks, skew = tuned, trial_skew
            if trial_skew <= rule.skew_max:
                tracks, vias, path, uncoupled = tuned, trial_vias, trial_path, trial_uncoupled
                skew, raw_skew, cl = trial_skew, trial_raw, trial_layer
                break
    info.update(coupled_layer=cl, cells=len(path), uncoupled_mm=round(uncoupled, 3),
                skew_before_tuning_mm=round(raw_skew, 3), skew_mm=round(skew, 3))
    return {"failed": None, "info": info, "tracks": tracks, "vias": vias}


def _simplify(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    out = [points[0]]
    for k in range(1, len(points) - 1):
        (x0, y0), (x1, y1), (x2, y2) = out[-1], points[k], points[k + 1]
        if abs((x1 - x0) * (y2 - y1) - (y1 - y0) * (x2 - x1)) > 1e-9:
            out.append(points[k])
    out.append(points[-1])
    return out


def _unit(p: tuple[float, float], q: tuple[float, float]) -> tuple[float, float]:
    dx, dy = q[0] - p[0], q[1] - p[1]
    n = math.hypot(dx, dy) or 1.0
    return dx / n, dy / n


def _legs(win: Window, path, layers, a: Terminal, b: Terminal, rule: PairRule) -> tuple[list, list, dict]:
    """Two offset legs per layer run, via pairs across the path at layer changes, breakout stubs at both ends.

    Sides are the mathematical left/right of the path direction (shapely's offset sign); a leg keeps its side
    from start to end, so the legs never cross.
    """
    runs: list[tuple[str, list[tuple[float, float]]]] = []
    for i, j, k in path:
        p = win.xy(i, j)
        if runs and runs[-1][0] == layers[k]:
            runs[-1][1].append(p)
        else:
            runs.append((layers[k], [p]))
    runs = [(lay, _simplify(pts) if len(pts) > 1 else pts) for lay, pts in runs]
    nets = {"pos": a.pads["pos"][1].net, "neg": a.pads["neg"][1].net}
    # which leg is on the left: the pad of that leg lies left of the first direction of travel
    d0 = _unit(runs[0][1][0], runs[0][1][1]) if len(runs[0][1]) > 1 else _unit(a.mid, b.mid)
    start = runs[0][1][0]

    def left_of(p):
        return d0[0] * (p[1] - start[1]) - d0[1] * (p[0] - start[0])

    side_of = {"pos": "left", "neg": "right"} if left_of(a.xy("pos")) >= left_of(a.xy("neg")) else \
        {"pos": "right", "neg": "left"}
    tracks: list[dict] = []
    vias: list[dict] = []
    leg_ends: dict[str, list[tuple[str, tuple[float, float]]]] = {"pos": [], "neg": []}
    for r, (layer, pts) in enumerate(runs):
        w_l = rule.width_for(layer)
        half_l = rule.pitch_for(layer) / 2
        if len(pts) >= 2:
            line = LineString(pts)
            for leg in ("pos", "neg"):
                sign = 1 if side_of[leg] == "left" else -1
                off = line.offset_curve(sign * half_l, join_style="mitre")
                if off.is_empty or off.geom_type != "LineString":
                    raise OffsetError("the centreline folds back too tightly to offset")
                coords = list(off.coords)
                tracks.append({"layer": layer, "width": w_l, "net": nets[leg], "points": coords})
                leg_ends[leg] += [(layer, coords[0]), (layer, coords[-1])]
        else:  # a one-cell run: the legs' places across the direction of travel
            c, nl = pts[0], (-d0[1], d0[0])
            for leg in ("pos", "neg"):
                sign = 1 if side_of[leg] == "left" else -1
                leg_ends[leg].append((layer, (c[0] + sign * nl[0] * half_l, c[1] + sign * nl[1] * half_l)))
        if r + 1 < len(runs):  # a via pair at the junction, across the incoming direction
            c = pts[-1]
            din = _unit(pts[-2], pts[-1]) if len(pts) > 1 else d0
            nleft = (-din[1], din[0])
            nxt_layer, nxt = runs[r + 1]
            w_nxt = rule.width_for(nxt_layer)
            half_nxt = rule.pitch_for(nxt_layer) / 2
            vhalf_l = max(rule.via_pitch_for(layer), rule.via_pitch_for(nxt_layer)) / 2
            dout = _unit(nxt[0], nxt[1]) if len(nxt) > 1 else din
            nleft2 = (-dout[1], dout[0])
            for leg in ("pos", "neg"):
                sign = 1 if side_of[leg] == "left" else -1
                v = (c[0] + sign * nleft[0] * vhalf_l, c[1] + sign * nleft[1] * vhalf_l)
                vias.append({"x": v[0], "y": v[1], "diameter": rule.via_d, "drill": rule.via_drill, "net": nets[leg],
                             "layers": ["F.Cu", "B.Cu"]})
                end_in = (c[0] + sign * nleft[0] * half_l, c[1] + sign * nleft[1] * half_l)
                start_out = (nxt[0][0] + sign * nleft2[0] * half_nxt, nxt[0][1] + sign * nleft2[1] * half_nxt)
                for lay, w_seg, p, q in ((layer, w_l, end_in, v), (nxt_layer, w_nxt, v, start_out)):
                    if math.dist(p, q) > 1e-6:
                        tracks.append({"layer": lay, "width": w_seg, "net": nets[leg], "points": [p, q]})
                leg_ends[leg] += [(layer, v), (nxt_layer, v)]  # a via is reachable on both layers
    first_layer, last_layer = runs[0][0], runs[-1][0]
    ends = {}
    for leg in ("pos", "neg"):
        firsts = [e for lay, e in leg_ends[leg] if lay == first_layer]
        lasts = [e for lay, e in leg_ends[leg] if lay == last_layer]
        ends[leg] = [(first_layer, min(firsts, key=lambda q: math.dist(q, runs[0][1][0]))),
                     (last_layer, min(lasts, key=lambda q: math.dist(q, runs[-1][1][-1])))]
    return tracks, vias, ends


_DEFAULT_ZDIFF_BY_KIND: dict[str, float] = {
    "usb": 90.0,
    "lvds": 100.0,
    "ethernet": 100.0,
    "mipi": 100.0,
    "hdmi": 100.0,
    "pcie": 85.0,
    "sata": 100.0,
    "can": 120.0,
}


def rule_for(
    board: Board,
    net: str,
    *,
    target_zdiff: float | None = None,
    intent: dict | None = None,
    pair_claim: dict | None = None,
    neg_net: str | None = None,
) -> PairRule:
    """Resolve per-layer ``PairRule`` respecting stackup impedance (microstrip/stripline) and ``net_layer_rules``."""
    from ..intent import model as intent_model

    nc = board.netclass_of(net) or next(c for c in board.netclasses if c.name == "Default")
    width = nc.diff_pair_width
    gap = nc.diff_pair_gap
    skew_max = 0.15

    # 1. Resolve target_zdiff and skew_max from explicit arg, pair_claim, or intent['diff_pairs']
    if pair_claim is None and intent:
        for claim in intent.get("diff_pairs") or ():
            val = (claim.get("value") or {}) if isinstance(claim, dict) else {}
            if val.get("positive") == net or val.get("negative") == net:
                pair_claim = claim
                if neg_net is None:
                    neg_net = val.get("negative") if val.get("positive") == net else val.get("positive")
                break
    explicit_zdiff = target_zdiff
    if pair_claim and isinstance(pair_claim, dict):
        pv = pair_claim.get("value") or {}
        if explicit_zdiff is None and pv.get("target_zdiff_ohm") is not None:
            explicit_zdiff = float(pv["target_zdiff_ohm"])
        if pv.get("max_skew_mm") is not None:
            skew_max = float(pv["max_skew_mm"])
        if explicit_zdiff is None and (width is None or gap is None) and pv.get("kind") in _DEFAULT_ZDIFF_BY_KIND:
            explicit_zdiff = _DEFAULT_ZDIFF_BY_KIND[pv["kind"]]

    # 2. Extract hard intent['net_layer_rules'] for this pair (PR #82 parity)
    by_canon = {cl.name: cl.canonical for cl in board.copper_layers}
    by_canon.update({cl.canonical: cl.canonical for cl in board.copper_layers})
    allowed_sets: list[set[str]] = []
    min_w_rule = float(board.rules.get("min_track_width") or 0.10)
    pair_nets = {n for n in (net, neg_net) if n}
    for nlr in (intent or {}).get("net_layer_rules") or ():
        if not intent_model.is_hard(nlr):
            continue
        nv = nlr.get("value") or {}
        if nv.get("net") not in pair_nets:
            continue
        al = [by_canon.get(lyr, lyr) for lyr in (nv.get("allowed_layers") or ())]
        if al:
            allowed_sets.append(set(al))
        if nv.get("min_width_mm") is not None:
            min_w_rule = max(min_w_rule, float(nv["min_width_mm"]))
    allowed_layers: tuple[str, ...] | None = None
    if allowed_sets:
        inter = set.intersection(*allowed_sets)
        ordered = [cl.canonical for cl in sorted(board.copper_layers, key=lambda c: c.index) if cl.canonical in inter]
        allowed_layers = tuple(ordered)

    # 3. Solve per-layer microstrip / stripline geometry from stackup when target_zdiff is active
    layer_rules: dict[str, tuple[float, float]] = {}
    if explicit_zdiff is not None and board.stackup.source == "file":
        from ..impedance import pair_layer_rules_from_stackup

        candidate_layers = _pair_routing_layers(board)
        if allowed_layers:
            allowed_set = set(allowed_layers)
            candidate_layers = [lay for lay in candidate_layers if lay in allowed_set] or list(allowed_layers)
        solved_map = pair_layer_rules_from_stackup(
            board,
            candidate_layers,
            target_zdiff=explicit_zdiff,
            min_width_mm=min_w_rule,
            gap_mm=gap,
            min_gap_mm=nc.clearance,
        )
        for lay, (w_s, g_s) in solved_map.items():
            layer_rules[lay] = (max(w_s, min_w_rule), max(g_s, nc.clearance))
        if layer_rules:
            ref_lay = (allowed_layers[0] if allowed_layers and allowed_layers[0] in layer_rules
                       else ("F.Cu" if "F.Cu" in layer_rules else next(iter(layer_rules))))
            if width is None or target_zdiff is not None or (pair_claim and (pair_claim.get("value") or {}).get("target_zdiff_ohm") is not None):
                width = layer_rules[ref_lay][0]
            if gap is None:
                gap = layer_rules[ref_lay][1]

    base_w = max(float(width or nc.track_width), min_w_rule)
    base_g = max(float(gap or nc.clearance), nc.clearance)
    if layer_rules:
        layer_rules = {lay: (max(w_l, min_w_rule), max(g_l, nc.clearance)) for lay, (w_l, g_l) in layer_rules.items()}
    return PairRule(
        width=base_w,
        gap=base_g,
        clearance=nc.clearance,
        via_d=nc.via_diameter,
        via_drill=nc.via_drill,
        skew_max=skew_max,
        layer_rules=layer_rules,
        allowed_layers=allowed_layers,
        target_zdiff_ohm=explicit_zdiff,
    )


trace_path = _breakout  # public name: one single-width trace between two cells (A*)

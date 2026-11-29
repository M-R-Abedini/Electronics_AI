# SPDX-License-Identifier: Apache-2.0
"""Wire-first KiCad schematic builder.

Schematics are drawn the way an engineer draws them: parts are connected by real
wires, with junction dots where three or more wires meet. Net labels and ports are
used only where a wire is not the right tool:

* power and ground nets get standard power symbols (``power:GND``, ``power:+12V``...),
  one per cluster of nearby pins, joined to those pins by wires;
* nets that leave the sheet (``global_nets``) get one global label per local
  cluster, joined by wires;
* a named net with a single pin on the sheet gets a label so its name survives;
* a net that cannot be wired cleanly (no legal path, or a detour much longer than
  the direct distance) falls back to labels on every pin. The report lists these.

Wires obey KiCad's connectivity rules: a wire never runs collinear with another
net's wire, never ends or bends on another net's wire or pin, and never crosses a
symbol body, field text, label or power symbol. Crossing another net's wire at a
right angle, with no junction, is allowed because KiCad does not connect it.

Placement uses caller hints (``placement``: position and optional rotation per
unit, for example coordinates taken from a source drawing) when given, otherwise
a connectivity-ordered grid. Two-pin parts without a rotation hint are turned to
face their neighbours. Overlaps are resolved by moving parts to the nearest free
grid position.
"""

from __future__ import annotations

import heapq
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional
from uuid import uuid4

from ..libimport.kicad.sexpr import find, find_all, loads, value
from .kicad_schematic import (
    GRID,
    LABEL_ORIENTATION,
    PAPERS,
    _assign_nets,
    _graphic_points,
    _placeholder,
    _read_symbol,
    _resolve_pins,
    global_label,
)
from .kicad_symbol import PIN_DIRECTION, _esc
from .placement_order import order_by_connectivity

Point = tuple[float, float]
Cell = tuple[int, int]
Box = tuple[float, float, float, float]

FONT = 1.27
BORDER_MM = 12.7
TITLE_BLOCK_MM = (112.0, 36.0)          # bottom-right keep-out (width, height)
PLACE_MARGIN_MM = 2.54                  # clearance kept around every symbol
BEND_COST = 4.0
CROSS_COST = 3.0
NEAR_BODY_COST = 0.6
MAX_EXPANSIONS = 120_000
DETOUR_FACTOR = 3.0                     # wire falls back to labels beyond this...
DETOUR_SLACK_CELLS = 60                 # ...times the direct distance plus this slack
CLUSTER_MM = 20.0                       # power pins closer than this share one power symbol
LABEL_CLUSTER_MM = 400.0                # cross-sheet nets: wire all pins on the sheet, one global label
PAPER_SIZES = {"A4": (297, 210), **{name: (w, h) for name, w, h in PAPERS}}

DIRS: tuple[Cell, ...] = ((1, 0), (-1, 0), (0, 1), (0, -1))


# --------------------------------------------------------------------------- geometry
def _rot(point: Point, angle: int) -> Point:
    """Rotate a schematic-oriented (Y down) point the way KiCad's (at x y angle) does."""
    x, y = point
    a = angle % 360
    if a == 0:
        return x, y
    if a == 90:
        return y, -x
    if a == 180:
        return -x, -y
    return -y, x


def _snap(v: float) -> float:
    return round(round(v / GRID) * GRID, 4)


def _on_grid(v: float) -> bool:
    return abs(v / GRID - round(v / GRID)) < 1e-3


def _cell(p: Point) -> Cell:
    return round(p[0] / GRID), round(p[1] / GRID)


def _mm(c: Cell) -> Point:
    return round(c[0] * GRID, 4), round(c[1] * GRID, 4)


def _fmt(p: Point) -> str:
    return " ".join(f"{v:.4f}".rstrip("0").rstrip(".") for v in p)


def _boxes_overlap(a: Box, b: Box) -> bool:
    return a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]


def _grow(b: Box, m: float) -> Box:
    return b[0] - m, b[1] - m, b[2] + m, b[3] + m


def _union(boxes: Iterable[Box]) -> Box:
    boxes = list(boxes)
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))


def _text_box(text: str, center: Point, size: float = FONT) -> Box:
    w = max(1.5, len(text) * size * 0.85)
    h = size * 1.35
    return center[0] - w / 2, center[1] - h / 2, center[0] + w / 2, center[1] + h / 2


def _label_box(kind: str, name: str, at: Point, angle: int, size: float = FONT) -> Box:
    extra = 2.5 if kind == "global_label" else 0.5
    w = max(2.54, len(name) * size * 0.95 + extra)
    h = max(1.6, size * 1.8)
    x, y = at
    if angle == 0:
        return x, y - h / 2, x + w, y + h / 2
    if angle == 180:
        return x - w, y - h / 2, x, y + h / 2
    if angle == 90:
        return x - h / 2, y - w, x + h / 2, y
    return x - h / 2, y, x + h / 2, y + w


# --------------------------------------------------------------------------- symbols
@dataclass(frozen=True)
class LibPin:
    number: str
    at: Point            # connection point, schematic orientation, unrotated
    outward: Point       # direction away from the body
    length: float
    hidden: bool
    etype: str


def _unit_geometry(source: str, unit: int) -> tuple[Box, list[LibPin]]:
    """Body-only bounds and pins of one unit (schematic orientation, unrotated)."""
    tree = loads(source)
    points: list[Point] = []
    pins: list[LibPin] = []
    for sub in find_all(tree, "symbol"):
        _, number, style = sub[1].rsplit("_", 2)
        if number not in {"0", str(unit)} or style not in {"0", "1"}:
            continue
        for item in sub[2:]:
            if not isinstance(item, list) or not item:
                continue
            if item[0] == "pin":
                x, y, angle = find(item, "at")[1:]
                dx, dy = PIN_DIRECTION[float(angle) % 360]
                hidden = "hide" in item or any(isinstance(c, list) and c[:2] == ["hide", "yes"]
                                               for c in item)
                pins.append(LibPin(str(value(item, "number")), (float(x), -float(y)), (-dx, dy),
                                   float(value(item, "length", default=2.54)), hidden, str(item[1])))
            elif item[0] in {"rectangle", "polyline", "circle", "arc", "bezier"}:
                points.extend(_graphic_points(item))
    if not points:
        points = [p.at for p in pins] or [(0.0, 0.0)]
    xs, ys = zip(*points)
    return (min(xs), min(ys), max(xs), max(ys)), pins


def _is_power_symbol(source: str) -> bool:
    tree = loads(source)
    return any(isinstance(c, list) and c and c[0] == "power" for c in tree)


@dataclass
class Placed:
    """One placed symbol unit (a part unit, a power symbol or a PWR_FLAG)."""
    ref: str
    unit: int
    lid: str
    value: str
    footprint: str
    datasheet: str
    pins: list[LibPin]
    body: Box                       # unrotated
    pin_numbers: list[str]          # every pin number of the unit, for (pin ...) entries
    pin_nets: dict[str, str] = field(default_factory=dict)
    at: Point = (0.0, 0.0)
    rot: int = 0
    dnp: bool = False
    power: bool = False
    show_value: bool = True
    hint: Optional[Point] = None
    fixed_rot: bool = False
    allowed_rots: tuple[int, ...] = (0, 90, 180, 270)
    mirror: bool = False            # KiCad "(mirror y)": flipped left-right (used at rotation 0)

    def _m(self, p: Point) -> Point:
        return (-p[0], p[1]) if self.mirror else p

    def tip(self, pin: LibPin) -> Point:
        r = _rot(self._m(pin.at), self.rot)
        return round(self.at[0] + r[0], 4), round(self.at[1] + r[1], 4)

    def out(self, pin: LibPin) -> Cell:
        o = _rot(self._m(pin.outward), self.rot)
        return int(round(o[0])), int(round(o[1]))

    def body_box(self) -> Box:
        corners = [_rot(self._m((x, y)), self.rot) for x in (self.body[0], self.body[2])
                   for y in (self.body[1], self.body[3])]
        xs, ys = zip(*corners)
        return (self.at[0] + min(xs), self.at[1] + min(ys), self.at[0] + max(xs), self.at[1] + max(ys))

    def full_box(self) -> Box:
        pts = [self.tip(p) for p in self.pins]
        return _union([self.body_box()] + [(x, y, x, y) for x, y in pts])

    def fields(self) -> list[tuple[str, str, Point]]:
        """Reference and Value text centers, kept clear of pins."""
        b = self.body_box()
        cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
        out = []
        ref_visible = not self.ref.startswith("#")
        texts = [("Reference", self.ref)] if ref_visible else []
        if self.show_value and self.value:
            texts.append(("Value", self.value))
        if not texts:
            return out
        tall = (b[3] - b[1]) > (b[2] - b[0]) * 1.2
        if self.power:
            # Power-symbol pins are hidden; the value goes on the side away from the pin.
            o = self.out(self.pins[0]) if self.pins else (0, -1)
            far = {(0, 1): (cx, b[3] + 1.6), (0, -1): (cx, b[1] - 1.6),
                   (1, 0): (b[2] + 1.0 + len(self.value) * 0.55, cy),
                   (-1, 0): (b[0] - 1.0 - len(self.value) * 0.55, cy)}
            # The value sits on the side away from the pin.
            away = (-o[0], -o[1])
            out.append(("Value", self.value, far.get(away, (cx, b[3] + 1.6))))
            return out
        # Candidate arrangements; the first that keeps every pin's wire corridor clear wins.
        n = len(texts)
        widths = [len(t) * FONT * 0.85 for _, t in texts]

        def side(x_edge: float, sign: int) -> list[Point]:
            return [(x_edge + sign * (1.0 + w / 2), cy + (i - (n - 1) / 2) * 2.0) for i, w in enumerate(widths)]

        def corner(x_edge: float, sign: int, y_edge: float, ysign: int) -> list[Point]:
            return [(x_edge + sign * (0.6 + w / 2), y_edge + ysign * (1.6 + 2.0 * i)) for i, w in enumerate(widths)]

        options: list[list[Point]] = []
        if n == 2:
            options.append([(cx, b[1] - 1.6), (cx, b[3] + 1.6)])
        options += [
            [(cx, b[1] - 1.6 - 2.0 * (n - 1 - i)) for i in range(n)],      # above
            [(cx, b[3] + 1.6 + 2.0 * i) for i in range(n)],                  # below
        ]
        if tall:
            options = [side(b[2], 1), side(b[0], -1)] + options
        else:
            options += [side(b[2], 1), side(b[0], -1)]
        options += [corner(b[2], 1, b[1], -1), corner(b[0], -1, b[1], -1),
                    corner(b[2], 1, b[3], 1), corner(b[0], -1, b[3], 1)]
        corridors = []
        for p in self.pins:
            if p.hidden:
                continue
            tx, ty = self.tip(p)
            o = self.out(p)
            ex, ey = tx + o[0] * 4 * GRID, ty + o[1] * 4 * GRID
            corridors.append((min(tx, ex) - 0.9, min(ty, ey) - 0.9, max(tx, ex) + 0.9, max(ty, ey) + 0.9))
        body = _grow(b, 0.2)
        chosen = options[0]
        for spots in options:
            boxes = [_text_box(t, c) for (_, t), c in zip(texts, spots)]
            if not any(_boxes_overlap(x, y) for x in boxes for y in corridors + [body]):
                chosen = spots
                break
        for (key, text), spot in zip(texts, chosen):
            out.append((key, text, spot))
        return out

    def keepout(self) -> Box:
        boxes = [self.full_box()] + [_text_box(t, c) for _, t, c in self.fields()]
        return _grow(_union(boxes), PLACE_MARGIN_MM)


# --------------------------------------------------------------------------- routing grid
class Grid:
    def __init__(self, paper: str):
        w, h = PAPER_SIZES.get(paper, PAPER_SIZES["A3"])
        self.lo = (round(BORDER_MM / GRID), round(BORDER_MM / GRID))
        self.hi = (round((w - BORDER_MM) / GRID), round((h - BORDER_MM) / GRID))
        tb_w, tb_h = TITLE_BLOCK_MM
        self.title = (round((w - BORDER_MM - tb_w) / GRID), round((h - BORDER_MM - tb_h) / GRID))
        self.blocked: set[Cell] = set()           # bodies, text, labels, power symbols
        self.near_body: set[Cell] = set()
        self.pin_shaft: set[Cell] = set()
        self.pin_tip: dict[Cell, Optional[str]] = {}
        self.axis: dict[Cell, dict[str, set[str]]] = {}   # cell -> net -> {"h","v"}
        self.nodes: dict[Cell, set[str]] = {}            # cell -> nets with an end/bend/junction there
        self.reserved: dict[Cell, str] = {}              # pin exit corridors: cell -> owning net

    def reserved_for_other(self, c: Cell, net: Optional[str]) -> bool:
        owner = self.reserved.get(c)
        return owner is not None and owner != net

    notes_from: Optional[int] = None              # first cell row of the bottom-left notes band

    def inside(self, c: Cell) -> bool:
        if not (self.lo[0] <= c[0] <= self.hi[0] and self.lo[1] <= c[1] <= self.hi[1]):
            return False
        if self.notes_from is not None and c[1] >= self.notes_from and c[0] < self.title[0]:
            return False
        return not (c[0] >= self.title[0] and c[1] >= self.title[1])

    def block_box(self, box: Box, margin_cells: int = 0) -> None:
        x0, y0 = int(box[0] // GRID) - margin_cells, int(box[1] // GRID) - margin_cells
        x1, y1 = int(-(-box[2] // GRID)) + margin_cells, int(-(-box[3] // GRID)) + margin_cells
        for i in range(x0, x1 + 1):
            for j in range(y0, y1 + 1):
                self.blocked.add((i, j))

    def box_free(self, box: Box, net: Optional[str] = None) -> bool:
        x0, y0 = int(box[0] // GRID), int(box[1] // GRID)
        x1, y1 = int(-(-box[2] // GRID)), int(-(-box[3] // GRID))
        for i in range(x0, x1 + 1):
            for j in range(y0, y1 + 1):
                c = (i, j)
                if not self.inside(c) or c in self.blocked or c in self.pin_shaft:
                    return False
                if c in self.pin_tip and self.pin_tip[c] != net:
                    return False
                if self.reserved_for_other(c, net):
                    return False
                if any(n != net for n in self.axis.get(c, {})):
                    return False
        return True

    def foreign(self, c: Cell, net: str) -> dict[str, set[str]]:
        return {n: a for n, a in self.axis.get(c, {}).items() if n != net}

    def add_path(self, net: str, cells: list[Cell]) -> None:
        for a, b in zip(cells, cells[1:]):
            ax = "h" if a[1] == b[1] else "v"
            self.axis.setdefault(a, {}).setdefault(net, set()).add(ax)
            self.axis.setdefault(b, {}).setdefault(net, set()).add(ax)
        for idx, c in enumerate(cells):
            end = idx in (0, len(cells) - 1)
            bend = (0 < idx < len(cells) - 1
                    and (cells[idx - 1][0] - c[0], cells[idx - 1][1] - c[1])
                    != (c[0] - cells[idx + 1][0], c[1] - cells[idx + 1][1]))
            if end or bend:
                self.nodes.setdefault(c, set()).add(net)

    def own_wire_in(self, box: Box, net: str, allowed: Iterable[Cell] = ()) -> bool:
        """True when the net's own wire runs inside ``box`` (outside the ``allowed`` cells):
        a label or power symbol must not sit on top of its own wiring either."""
        allowed = set(allowed)
        x0, y0 = int(-(-(box[0] + 0.2) // GRID)), int(-(-(box[1] + 0.2) // GRID))
        x1, y1 = int((box[2] - 0.2) // GRID), int((box[3] - 0.2) // GRID)
        for i in range(x0, x1 + 1):
            for j in range(y0, y1 + 1):
                if (i, j) not in allowed and net in self.axis.get((i, j), {}):
                    return True
        return False

    def remove_cells(self, net: str, cells: set[Cell]) -> None:
        """Drop one net's wiring from the given cells (rip-up of a partial route)."""
        for c in cells:
            if c in self.axis:
                self.axis[c].pop(net, None)
                if not self.axis[c]:
                    del self.axis[c]
            if c in self.nodes:
                self.nodes[c].discard(net)
                if not self.nodes[c]:
                    del self.nodes[c]

    def remove_net(self, net: str) -> None:
        for c in list(self.axis):
            self.axis[c].pop(net, None)
            if not self.axis[c]:
                del self.axis[c]
        for c in list(self.nodes):
            self.nodes[c].discard(net)
            if not self.nodes[c]:
                del self.nodes[c]


def _route(grid: Grid, net: str, start: Cell, start_dir: Cell, tree: set[Cell],
           tip_dirs: dict[Cell, Cell], limit: Optional[float] = None) -> Optional[list[Cell]]:
    """A* from a pin tip (leaving along its outward direction) to any cell of ``tree``."""
    if not tree:
        return None
    tx0 = min(c[0] for c in tree); tx1 = max(c[0] for c in tree)
    ty0 = min(c[1] for c in tree); ty1 = max(c[1] for c in tree)

    def h(c: Cell) -> float:
        dx = max(tx0 - c[0], 0, c[0] - tx1)
        dy = max(ty0 - c[1], 0, c[1] - ty1)
        return dx + dy

    def can_enter(c: Cell, d: Cell) -> bool:
        if not grid.inside(c) or c in grid.blocked or c in grid.pin_shaft:
            return False
        if c in grid.pin_tip:
            return False                        # foreign tips, and own tips that are not targets
        if grid.reserved_for_other(c, net):
            return False                        # another pin's exit corridor
        if net in grid.axis.get(c, {}):
            return False                        # own wire of another cluster: never merge by accident
        ax = "h" if d[1] == 0 else "v"
        for other, axes in grid.foreign(c, net).items():
            if ax in axes or other in grid.nodes.get(c, ()):
                return False
        return True

    def can_finish(c: Cell, d: Cell) -> bool:
        if c in tip_dirs:                       # a pin tip of this net: arrive from outside
            return d != tip_dirs[c]             # (moving along ``out`` would come from the pin shaft)
        mine = grid.axis.get(c, {}).get(net, set())
        ax = "h" if d[1] == 0 else "v"
        if ax in mine and net not in grid.nodes.get(c, ()):
            return False                        # would run along our own wire
        return not grid.foreign(c, net)

    counter = 0
    open_heap: list[tuple[float, int, float, Cell, Cell]] = []
    came: dict[tuple[Cell, Cell], tuple[Cell, Cell]] = {}
    best: dict[tuple[Cell, Cell], float] = {}
    # Leave the pin straight out; a right-angle exit is allowed but costs two bends.
    for sd in DIRS:
        if sd == (-start_dir[0], -start_dir[1]):
            continue
        first = (start[0] + sd[0], start[1] + sd[1])
        g0 = 1.0 + (0.0 if sd == start_dir else 2 * BEND_COST)
        if first in tree:
            if sd == start_dir and can_finish(first, sd):
                return [start, first]
            continue
        if not can_enter(first, sd):
            continue
        counter += 1
        heapq.heappush(open_heap, (g0 + h(first), counter, g0, first, sd))
        came[(first, sd)] = (start, sd)
        best[(first, sd)] = g0
    if not open_heap:
        return None
    expansions = 0
    while open_heap:
        f, _, g, c, d = heapq.heappop(open_heap)
        if best.get((c, d), 1e18) < g:
            continue
        expansions += 1
        if expansions > MAX_EXPANSIONS or (limit is not None and g > limit):
            return None
        crossing_here = bool(grid.foreign(c, net))
        for nd in DIRS:
            if nd == (-d[0], -d[1]):
                continue
            if nd != d and crossing_here:
                continue                        # never bend on another net's wire
            n = (c[0] + nd[0], c[1] + nd[1])
            step = 1.0 + (BEND_COST if nd != d else 0.0)
            if n in tree:
                if nd != d and (crossing_here or c in grid.pin_tip):
                    continue
                if can_finish(n, nd):
                    path = [n, c]
                    key = (c, d)
                    while key in came:
                        prev = came[key]
                        path.append(prev[0])
                        if prev[0] == start:
                            break
                        key = prev
                    path.reverse()
                    return path
                continue
            if not can_enter(n, nd):
                continue
            if c in grid.pin_tip and nd != d:
                continue
            if grid.foreign(n, net):
                step += CROSS_COST
            if n in grid.near_body:
                step += NEAR_BODY_COST
            ng = g + step
            key = (n, nd)
            if ng < best.get(key, 1e18):
                best[key] = ng
                came[key] = (c, d)
                counter += 1
                heapq.heappush(open_heap, (ng + h(n), counter, ng, n, nd))
    return None


def _segments(cells: list[Cell]) -> list[tuple[Cell, Cell]]:
    segs = []
    if len(cells) < 2:
        return segs
    start = cells[0]
    for i in range(1, len(cells) - 1):
        a, b, c = cells[i - 1], cells[i], cells[i + 1]
        if (b[0] - a[0], b[1] - a[1]) != (c[0] - b[0], c[1] - b[1]):
            segs.append((start, b))
            start = b
    segs.append((start, cells[-1]))
    return segs


# --------------------------------------------------------------------------- builder
@dataclass
class _Terminal:
    net: str
    cell: Cell
    out: Cell
    owner: str


@dataclass
class _Anchor:
    kind: str            # "power" | "global_label" | "label"
    net: str
    at: Point
    angle: int
    placed: Optional[Placed] = None


class WiredSchematic:
    def __init__(self, uid: Callable[[], str], project: str, instance_path: str):
        self.uid = uid
        self.project = project
        self.instance_path = instance_path
        self.units: list[Placed] = []
        self.wires: dict[str, list[tuple[Cell, Cell]]] = {}
        self.anchors: list[_Anchor] = []
        self.no_connects: list[Point] = []
        self.label_mode: list[str] = []
        self.texts: list[tuple[str, Point]] = []


def default_power_symbol(net: str, ground: Optional[bool] = None) -> str:
    """Standard KiCad power symbol for a supply or ground net name.

    The net name itself is written as the symbol's Value, so the net keeps its name;
    the symbol only sets the drawing (ground bar, analog ground, arrow...).
    """
    up = net.upper()
    if ground or (ground is None and ("GND" in up or up in {"VSS", "0V"})):
        if up.startswith("A") or "AGND" in up or "GNDA" in up:
            return "power:GNDA"
        if up.startswith("D") or "DGND" in up or "GNDD" in up:
            return "power:GNDD"
        if up.startswith("P") or "PGND" in up or "GNDPWR" in up:
            return "power:GNDPWR"
        return "power:GND"
    m = re.fullmatch(r"\+?(\d+)V(\d*)", up)
    if m and f"+{m.group(1)}V{m.group(2)}" in {"+3V3", "+5V", "+12V", "+15V", "+24V", "+48V", "+9V", "+1V8"}:
        return f"power:+{m.group(1)}V{m.group(2)}"
    return "power:VCC"


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "sheet"


def build_wired_hierarchy(
        parts: list[dict[str, Any]], nets: list[dict[str, Any]], *,
        symbols: dict[str, str], part_symbol: dict[str, str], project: str,
        title: str = "", power_nets: Optional[dict[str, str]] = None,
        placement: Optional[dict[Any, dict[str, Any]]] = None,
        sheet_order: Optional[list[str]] = None, notes: Optional[dict[str, list[str]]] = None,
        title_block: Optional[dict[str, str]] = None, uid: Optional[Callable[[], str]] = None,
        tag_nets: Iterable[str] = (),
) -> tuple[dict[str, str], dict[str, Any]]:
    """Wire-first schematic for parts spread over several sheets.

    Each part's ``sheet`` key names its sheet. With one sheet the result is a single
    flat schematic. With several, a root sheet holds one sheet symbol per sheet, and
    nets that span sheets get global labels (power nets travel through their power
    symbols). Returns ({filename: text}, report); the root is ``<project>.kicad_sch``.
    Run ``repair_hierarchical_sheet_instances`` and ``kicad-cli sch upgrade`` on the
    written root afterwards.
    """
    uid = uid or (lambda: str(uuid4()))
    power_nets = dict(power_nets or {})
    names = list(dict.fromkeys(sheet_order or [p.get("sheet") or "main" for p in parts]))
    sheet_of: dict[str, str] = {}
    for p in parts:
        sheet_of.setdefault(p["refdes"], p.get("sheet") or "main")
    files: dict[str, str] = {}
    report: dict[str, Any] = {"sheets": {}}
    root_name = f"{project}.kicad_sch"
    tag_nets = [n for n in tag_nets if n not in power_nets]
    if len(names) <= 1:
        text, rep = build_wired_schematic(parts, nets, symbols=symbols, part_symbol=part_symbol, uid=uid,
                                          title=title, project=project, placement=placement,
                                          power_nets=power_nets, notes=(notes or {}).get(names[0] if names else "", ()),
                                          tag_nets=tag_nets)
        files[root_name] = text
        report["sheets"][names[0] if names else "main"] = rep
        return files, report
    spans: dict[str, set[str]] = {}
    for n in nets:
        for node in n.get("nodes", []):
            spans.setdefault(n["name"], set()).add(sheet_of.get(node["refdes"], "main"))
    global_nets = {n for n, s in spans.items() if len(s) > 1 and n not in power_nets}
    root = uid()
    boxes = []
    for index, name in enumerate(names):
        local_parts = [p for p in parts if sheet_of[p["refdes"]] == name]
        refs = {p["refdes"] for p in local_parts}
        local_nets = []
        for n in nets:
            nodes = [x for x in n.get("nodes", []) if x["refdes"] in refs]
            if nodes:
                local_nets.append({"name": n["name"], "nodes": nodes})
        box_uuid, file_uuid = uid(), uid()
        filename = f"{_slug(name)}.kicad_sch"
        text, rep = build_wired_schematic(
            local_parts, local_nets, symbols=symbols, part_symbol=part_symbol, uid=uid, title=title,
            project=project, root_uuid=file_uuid, instance_path=f"/{root}/{box_uuid}", is_subsheet=True,
            placement=placement, power_nets=power_nets, global_nets=global_nets,
            pwr_start=100 * (index + 1), notes=(notes or {}).get(name, ()),
            tag_nets=[n for n in tag_nets if n not in global_nets])
        files[filename] = text
        report["sheets"][name] = rep
        boxes.append((name, filename, box_uuid, index + 2))
    tb = title_block or {}
    comments = "".join(f' (comment {i} "{_esc(c)}")' for i, c in enumerate(tb.get("comments", []), 1))
    lines = ["(kicad_sch", "  (version 20240101)", '  (generator "eda-agent")', f'  (uuid "{root}")',
             '  (paper "A4")',
             f'  (title_block (title "{_esc(title)}") (date "{_esc(tb.get("date", ""))}") '
             f'(rev "{_esc(tb.get("rev", ""))}"){comments})',
             "  (lib_symbols)"]
    for i, (name, filename, box_uuid, page) in enumerate(boxes):
        x, y = 30.48 + (i % 3) * 81.28, 45.72 + (i // 3) * 63.5
        lines.append(
            f'  (sheet (at {x:.2f} {y:.2f}) (size 60.96 38.10) (fields_autoplaced yes) '
            f'(stroke (width 0.1524) (type solid)) (fill (color 0 0 0 0.0000)) (uuid "{box_uuid}")\n'
            f'    (property "Sheetname" "{_esc(name)}" (at {x:.2f} {y - 0.71:.2f} 0) '
            f'(effects (font (size 1.27 1.27)) (justify left bottom)))\n'
            f'    (property "Sheetfile" "{filename}" (at {x:.2f} {y + 38.69:.2f} 0) '
            f'(effects (font (size 1.27 1.27)) (justify left top)))\n'
            f'    (instances (project "{_esc(project)}" (path "/{root}" (page "{page}")))))')
    lines += ['  (sheet_instances (path "/" (page "1")))', "  (embedded_fonts no)", ")"]
    files[root_name] = "\n".join(lines) + "\n"
    report["global_nets"] = sorted(global_nets)
    return files, report


def build_wired_schematic(
        parts: list[dict[str, Any]], nets: list[dict[str, Any]], *,
        symbols: dict[str, str], part_symbol: dict[str, str],
        uid: Optional[Callable[[], str]] = None, title: str = "", project: str = "",
        root_uuid: Optional[str] = None, instance_path: Optional[str] = None,
        is_subsheet: bool = False, paper: Optional[str] = None,
        placement: Optional[dict[Any, dict[str, Any]]] = None,
        power_nets: Optional[dict[str, str]] = None,
        global_nets: Optional[Iterable[str]] = None,
        mark_unassigned_nc: bool = True, pwr_start: int = 0,
        notes: Iterable[str] = (), tag_nets: Iterable[str] = (),
) -> tuple[str, dict[str, Any]]:
    """Build one wire-first schematic sheet.

    ``parts``: dicts with refdes, value, footprint, optional unit, dnp, datasheet.
    ``nets``: dicts with name and nodes [{refdes, pin}].
    ``symbols``: lib_id -> symbol block (part symbols and the power symbols used).
    ``placement``: refdes or (refdes, unit) -> {"x": mm, "y": mm, "rot": deg (optional)}.
    ``power_nets``: net -> power symbol lib_id (e.g. "power:GND"); the net name is
    written as the symbol's value. ``global_nets``: nets that continue on other sheets.
    ``tag_nets``: wired nets that should show their name. Each gets one small local
    label placed on its own wire: a name tag, not a connection.
    Returns (schematic text, report).
    """
    uid = uid or (lambda: str(uuid4()))
    root = root_uuid or uid()
    inst_path = instance_path or f"/{root}"
    power_nets = dict(power_nets or {})
    global_nets = set(global_nets or ())
    placement = placement or {}
    sch = WiredSchematic(uid, project, inst_path)

    # ---- resolve units and their pin -> net maps (the label builder's rules) -------
    assigned = _assign_nets(parts, nets)
    for p in parts:
        ref = p["refdes"]
        unit = int(p.get("unit", 1) or 1)
        lid = part_symbol.get(ref)
        source = symbols.get(lid) if lid else None
        if source:
            sym = _read_symbol(source, unit_num=unit)
        else:
            numbers = sorted(assigned[ref], key=lambda n: (not n.isdecimal(), int(n) if n.isdecimal() else 0, n))
            sym = _placeholder(tuple(numbers or ("1", "2")))
            lid = loads(sym.source)[1]
            symbols[lid] = sym.source
            source = sym.source
        nums = {q.number for q in sym.pins}
        mine = {k: v for k, v in assigned[ref].items()
                if k in nums or any(q.name.casefold() == k.casefold() for q in sym.pins)}
        pin_nets = _resolve_pins(ref, sym, mine)
        body, lib_pins = _unit_geometry(source, unit)
        hint = placement.get((ref, unit)) or placement.get(ref)
        u = Placed(ref, unit, lid, p.get("value") or "", p.get("footprint") or sym.footprint,
                   p.get("datasheet") or sym.datasheet, lib_pins, body,
                   [q.number for q in lib_pins], pin_nets, dnp=bool(p.get("dnp")),
                   power=ref.startswith("#"), show_value=not ref.startswith("#FLG"))
        if hint:
            u.hint = (float(hint["x"]), float(hint["y"]))
            if hint.get("rot") is not None:
                u.rot, u.fixed_rot = int(hint["rot"]) % 360, True
            elif hint.get("rots"):
                u.allowed_rots = tuple(int(r) % 360 for r in hint["rots"])
        sch.units.append(u)

    # ---- placement -----------------------------------------------------------------
    paper = paper or _choose_paper(sch.units)
    grid = Grid(paper)
    notes = list(notes)
    if notes:
        _, ph = PAPER_SIZES.get(paper, PAPER_SIZES["A3"])
        grid.notes_from = round((ph - BORDER_MM - 22.0 - 4.0) / GRID)
    _place(sch.units, nets, grid, paper, weak_nets=set(power_nets) | global_nets)

    # ---- register obstacles ------------------------------------------------------------
    body_owner: dict[Cell, set[int]] = {}
    for idx, u in enumerate(sch.units):
        grid.block_box(u.body_box())
        b = u.body_box()
        for x in range(int(b[0] // GRID), int(-(-b[2] // GRID)) + 1):
            for y in range(int(b[1] // GRID), int(-(-b[3] // GRID)) + 1):
                body_owner.setdefault((x, y), set()).add(idx)
        for x in range(int(u.body_box()[0] // GRID) - 1, int(-(-u.body_box()[2] // GRID)) + 2):
            for y in range(int(u.body_box()[1] // GRID) - 1, int(-(-u.body_box()[3] // GRID)) + 2):
                grid.near_body.add((x, y))
        for _, text, center in u.fields():
            grid.block_box(_text_box(text, center))
        for pin in u.pins:
            tip = _cell(u.tip(pin))
            o = u.out(pin)
            if grid.pin_tip.get(tip) is None:   # a stacked, unused hidden pin must not erase the net
                grid.pin_tip[tip] = u.pin_nets.get(pin.number)
            steps = max(1, round(pin.length / GRID))
            for k in range(1, steps + 1):
                grid.pin_shaft.add((tip[0] - o[0] * k, tip[1] - o[1] * k))
    for c in list(grid.pin_tip):
        grid.pin_shaft.discard(c)
        grid.blocked.discard(c)
    # Every connected pin owns the first two cells straight out of it (its exit stub).
    # A symbol's decoration (LED arrows, pot arrows) may overhang its own pin tip; the
    # pin's corridor is opened through its own box, never through a neighbour's body.
    for idx, u in enumerate(sch.units):
        for pin in u.pins:
            net = u.pin_nets.get(pin.number)
            if net is None or pin.hidden:
                continue
            tip, o = _cell(u.tip(pin)), u.out(pin)
            for k in (1, 2):
                c = (tip[0] + o[0] * k, tip[1] + o[1] * k)
                if c in grid.pin_shaft or c in grid.pin_tip:
                    break
                if c in grid.blocked:
                    if body_owner.get(c, set()) - {idx} or c not in body_owner:
                        break
                    grid.blocked.discard(c)
                grid.reserved.setdefault(c, net)

    # ---- terminals per net -------------------------------------------------------------
    terminals: dict[str, list[_Terminal]] = {}
    off_grid: set[str] = set()
    for u in sch.units:
        seen: set[Cell] = set()
        for pin in u.pins:
            net = u.pin_nets.get(pin.number)
            tip_mm = u.tip(pin)
            if net is None:
                if mark_unassigned_nc and pin.etype != "no_connect" and not pin.hidden:
                    stacked = any(q.number != pin.number and u.tip(q) == tip_mm and u.pin_nets.get(q.number)
                                  for q in u.pins)
                    if not stacked:
                        sch.no_connects.append(tip_mm)
                continue
            if not (_on_grid(tip_mm[0]) and _on_grid(tip_mm[1])):
                off_grid.add(net)
            c = _cell(tip_mm)
            if c in seen:
                continue                       # stacked pins share one terminal
            seen.add(c)
            terminals.setdefault(net, []).append(_Terminal(net, c, u.out(pin), u.ref))

    # ---- anchors for power / global / single-pin nets, then wires ----------------------
    pwr_counter = [pwr_start]
    tasks: list[tuple[float, str, list[_Terminal]]] = []
    for net, terms in terminals.items():
        anchored = net in power_nets or net in global_nets or len(terms) == 1
        if net in off_grid:
            _label_net(sch, grid, net, terms, net in global_nets, power_nets, symbols, pwr_counter)
            continue
        if anchored:
            radius = CLUSTER_MM if net in power_nets else LABEL_CLUSTER_MM
            for cluster in _clusters(terms, radius):
                tasks.append((_spread(cluster), net, cluster))
        else:
            tasks.append((_spread(terms), net, terms))
    tasks.sort(key=lambda t: (t[0], t[1]))

    for _, net, terms in tasks:
        anchored = net in power_nets or net in global_nets or len(terminals[net]) == 1
        if anchored:
            _route_anchored(sch, grid, net, terms, power_nets, global_nets, symbols, pwr_counter)
        else:
            if not _route_tree(sch, grid, net, terms):
                grid.remove_net(net)
                sch.wires.pop(net, None)
                sch.label_mode.append(net)
                _label_net(sch, grid, net, terms, net in global_nets, power_nets, symbols, pwr_counter)

    tagged = [n for n in dict.fromkeys(tag_nets) if n in sch.wires and _tag_net(sch, grid, n)]

    text = _emit(sch, symbols, paper, root, title, is_subsheet, notes)
    report = {
        "units": len(sch.units),
        "wires": sum(len(v) for v in sch.wires.values()),
        "wired_nets": len(sch.wires),
        "label_mode_nets": sorted(set(sch.label_mode)),
        "labels": sum(1 for a in sch.anchors if a.kind == "label"),
        "global_labels": sum(1 for a in sch.anchors if a.kind == "global_label"),
        "power_symbols": sum(1 for a in sch.anchors if a.kind == "power"),
        "name_tags": tagged,
        "paper": paper,
    }
    return text, report


def _tag_net(sch: WiredSchematic, grid: Grid, net: str) -> bool:
    """Put the net's name on one of its own wire segments (cosmetic, same net)."""
    segs = sorted(sch.wires.get(net, []), key=lambda s: -(abs(s[1][0] - s[0][0]) + abs(s[1][1] - s[0][1])))
    for a, b in segs:
        if a[1] != b[1] and a[0] != b[0]:
            continue
        horizontal = a[1] == b[1]
        lo, hi = (a, b) if (a[0] + a[1]) <= (b[0] + b[1]) else (b, a)
        angle = 0 if horizontal else 90
        anchor = lo if horizontal else hi        # text runs right (horizontal) or up (vertical)
        box = _label_box("label", net, _mm(anchor), angle)
        length = (hi[0] - lo[0]) if horizontal else (hi[1] - lo[1])
        if length * GRID < (box[2] - box[0] if horizontal else box[3] - box[1]):
            continue
        if not grid.box_free(box, net):
            continue
        grid.block_box(box)
        sch.anchors.append(_Anchor("label", net, _mm(anchor), angle))
        return True
    return False


def _spread(terms: list[_Terminal]) -> float:
    xs = [t.cell[0] for t in terms]
    ys = [t.cell[1] for t in terms]
    return (max(xs) - min(xs)) + (max(ys) - min(ys)) + len(terms)


def _clusters(terms: list[_Terminal], radius_mm: float = CLUSTER_MM) -> list[list[_Terminal]]:
    limit = radius_mm / GRID
    remaining = sorted(terms, key=lambda t: (t.cell[1], t.cell[0]))
    out = []
    while remaining:
        cluster = [remaining.pop(0)]
        grown = True
        while grown and remaining:
            grown = False
            best = min(remaining, key=lambda t: min(abs(t.cell[0] - c.cell[0]) + abs(t.cell[1] - c.cell[1])
                                                    for c in cluster))
            d = min(abs(best.cell[0] - c.cell[0]) + abs(best.cell[1] - c.cell[1]) for c in cluster)
            if d <= limit:
                cluster.append(best)
                remaining.remove(best)
                grown = True
        out.append(cluster)
    return out


def _route_tree(sch: WiredSchematic, grid: Grid, net: str, terms: list[_Terminal],
                tree: Optional[set[Cell]] = None) -> bool:
    """Connect every terminal into one wire tree. False if any connection fails."""
    tip_dirs = {t.cell: t.out for t in terms}
    order = list(terms)
    if tree is None:
        first = order.pop(0)
        tree = {first.cell}
    connected_tips = set(tree) & set(tip_dirs)
    pending = [t for t in order if t.cell not in tree]
    while pending:
        pending.sort(key=lambda t: min(abs(t.cell[0] - c[0]) + abs(t.cell[1] - c[1]) for c in tree))
        t = pending.pop(0)
        direct = min(abs(t.cell[0] - c[0]) + abs(t.cell[1] - c[1]) for c in tree)
        limit = direct * DETOUR_FACTOR + DETOUR_SLACK_CELLS
        targets = {c for c in tree if c not in tip_dirs or c in connected_tips}
        path = _route(grid, net, t.cell, t.out, targets, {c: tip_dirs[c] for c in targets if c in tip_dirs},
                      limit=limit * 2 + 10)
        if path is None or len(path) - 1 > limit:
            return False
        grid.add_path(net, path)
        sch.wires.setdefault(net, []).extend(_segments(path))
        tree.update(path)
        connected_tips.add(t.cell)
    return True


def _route_anchored(sch: WiredSchematic, grid: Grid, net: str, cluster: list[_Terminal],
                    power_nets: dict[str, str], global_nets: set[str], symbols: dict[str, str],
                    pwr_counter: list[int]) -> None:
    kind = "power" if net in power_nets else ("global_label" if net in global_nets else "label")
    # As an engineer draws it: wire the local pins together first, then hang a single
    # power symbol or label off that wire.
    if len(cluster) >= 2:
        before = len(sch.wires.get(net, []))
        if _route_tree(sch, grid, net, list(cluster)):
            added = sch.wires.get(net, [])[before:]
            cells = set().union(*_flatten(added)) if added else set()
            if _attach_anchor(sch, grid, net, kind, cells, power_nets, symbols, pwr_counter):
                return
            # No room for a symbol on the wire: keep the wires and anchor at a pin.
            for t in sorted(cluster, key=lambda t: _anchor_preference(t, kind, net, power_nets)):
                if _place_anchor(sch, grid, net, t, kind, power_nets, symbols, pwr_counter):
                    return
            if kind == "power" and _force_power(sch, grid, net, cluster[0], power_nets, symbols, pwr_counter):
                return
            _force_label(sch, grid, net, cluster[0], kind)
            return
        # Could not wire the cluster: undo its partial wiring, then anchor pin by pin.
        added = sch.wires.get(net, [])[before:]
        if added:
            grid.remove_cells(net, set().union(*_flatten(added)))
            del sch.wires[net][before:]
    anchor_tree = None
    for t in sorted(cluster, key=lambda t: _anchor_preference(t, kind, net, power_nets)):
        anchor_tree = _place_anchor(sch, grid, net, t, kind, power_nets, symbols, pwr_counter)
        if anchor_tree is not None:
            rest = [x for x in cluster if x is not t]
            if not rest:
                return
            if _route_tree(sch, grid, net, [t] + rest, tree=set(anchor_tree)):
                return
            # Could not join the rest by wire: each remaining pin gets its own anchor.
            for x in rest:
                if not any(x.cell in seg for seg in _flatten(sch.wires.get(net, []))):
                    if _place_anchor(sch, grid, net, x, kind, power_nets, symbols, pwr_counter) is None:
                        if not (kind == "power" and _force_power(sch, grid, net, x, power_nets, symbols,
                                                                 pwr_counter)):
                            _force_label(sch, grid, net, x, kind)
            return
    # No room for an anchor here: wire the cluster to an anchor this net already has.
    existing = {c for c, nets in grid.axis.items() if net in nets}
    if existing and _route_tree(sch, grid, net, cluster, tree=set(existing)):
        return
    for t in cluster:
        if kind == "power" and _force_power(sch, grid, net, t, power_nets, symbols, pwr_counter):
            continue
        _force_label(sch, grid, net, t, kind)


def _attach_anchor(sch: WiredSchematic, grid: Grid, net: str, kind: str, cells: set[Cell],
                   power_nets: dict[str, str], symbols: dict[str, str], pwr_counter: list[int]) -> bool:
    """Hang a power symbol or label off an already-routed wire tree (via a short stub)."""
    own = {c: grid.axis.get(c, {}).get(net, set()) for c in cells}

    def degree(c: Cell) -> int:
        return sum((c[0] + d[0], c[1] + d[1]) in cells and (
            ("h" if d[1] == 0 else "v") in own[c]) for d in DIRS)

    nat = _natural_dir(kind, net, power_nets)
    candidates = [c for c in cells if c not in grid.pin_tip and not grid.foreign(c, net)]
    if nat == (0, 1):
        order = sorted(candidates, key=lambda c: (degree(c) != 1, -c[1], c[0]))
    elif nat == (0, -1):
        order = sorted(candidates, key=lambda c: (degree(c) != 1, c[1], c[0]))
    else:
        order = sorted(candidates, key=lambda c: (degree(c) != 1, c[0], c[1]))
    dirs = ([nat] if nat != (0, 0) else []) + [d for d in DIRS if d != nat]
    for c in order[:60]:
        for d in dirs:
            if _place_anchor(sch, grid, net, _Terminal(net, c, d, "wire"), kind, power_nets, symbols, pwr_counter,
                             straight_only=True):
                return True
    return False


def _force_power(sch: WiredSchematic, grid: Grid, net: str, t: _Terminal, power_nets: dict[str, str],
                 symbols: dict[str, str], pwr_counter: list[int]) -> bool:
    """Power symbol directly on the pin tip, its body continuing the pin direction."""
    lid = power_nets[net]
    body, pins = _unit_geometry(symbols[lid], 1)
    pwr_counter[0] += 1
    unit = Placed(f"#PWR{pwr_counter[0]:03d}", 1, lid, net, "", "", pins, body,
                  [p.number for p in pins], {p.number: net for p in pins}, power=True)
    unit.rot = _power_rotation(t.out, _natural_dir("power", net, power_nets))
    r = _rot(pins[0].at, unit.rot)
    tip = _mm(t.cell)
    unit.at = (round(tip[0] - r[0], 4), round(tip[1] - r[1], 4))
    boxes = [unit.body_box()] + [_text_box(tx, c) for _, tx, c in unit.fields()]
    if not all(grid.box_free(_grow(b, 0.1), net) for b in boxes):
        pwr_counter[0] -= 1
        return False
    for b in boxes:
        grid.block_box(b)
    sch.units.append(unit)
    sch.anchors.append(_Anchor("power", net, tip, 0, unit))
    return True


def _flatten(segs: list[tuple[Cell, Cell]]) -> list[set[Cell]]:
    out = []
    for a, b in segs:
        cells = set()
        if a[0] == b[0]:
            for y in range(min(a[1], b[1]), max(a[1], b[1]) + 1):
                cells.add((a[0], y))
        else:
            for x in range(min(a[0], b[0]), max(a[0], b[0]) + 1):
                cells.add((x, a[1]))
        out.append(cells)
    return out


def _natural_dir(kind: str, net: str, power_nets: dict[str, str]) -> Cell:
    if kind != "power":
        return (0, 0)
    lid = power_nets[net].lower()
    return (0, 1) if "gnd" in lid or "vss" in lid or lid.endswith(":earth") else (0, -1)


def _anchor_preference(t: _Terminal, kind: str, net: str, power_nets: dict[str, str]) -> tuple:
    nat = _natural_dir(kind, net, power_nets)
    if kind == "power":
        score = 0 if t.out == nat else (2 if t.out == (-nat[0], -nat[1]) else 1)
        return (score, -t.cell[1] if nat == (0, 1) else t.cell[1])
    return (0 if t.out[1] == 0 else 1, t.cell)


def _place_anchor(sch: WiredSchematic, grid: Grid, net: str, t: _Terminal, kind: str,
                  power_nets: dict[str, str], symbols: dict[str, str],
                  pwr_counter: list[int], straight_only: bool = False) -> Optional[list[Cell]]:
    """Put a power symbol or label at the end of a short wire from terminal ``t``
    (a pin tip, or a cell of the net's own wire when ``straight_only``)."""
    o = t.out
    nat = _natural_dir(kind, net, power_nets)

    def straight(k: int) -> list[Cell]:
        return [(t.cell[0] + o[0] * i, t.cell[1] + o[1] * i) for i in range(k + 1)]

    def leg(path: list[Cell], d: Cell, m: int) -> list[Cell]:
        end = path[-1]
        return path + [(end[0] + d[0] * j, end[1] + d[1] * j) for j in range(1, m + 1)]

    upright = kind != "power" or nat == (0, 0) or o == nat
    turns = ([nat] if kind == "power" and nat not in (o, (-o[0], -o[1]), (0, 0)) else []) + \
        [d for d in ((o[1], o[0]), (-o[1], -o[0])) if d != nat]
    candidates: list[list[Cell]] = []
    if straight_only:
        candidates = [straight(k) for k in range(2, 7)]
        turns, upright = [], True
    elif upright:
        candidates += [straight(k) for k in range(2, 9)]
    for k in range(1, 6):                       # L-shaped stubs, natural direction first
        for d in turns:
            candidates += [leg(straight(k), d, m) for m in range(2, 7)]
    if not upright:
        candidates += [straight(k) for k in range(2, 9)]   # rotated symbol, last resort
    if kind == "power" and o == (-nat[0], -nat[1]) and not straight_only:
        for side in ((1, 0), (-1, 0)):
            for k in range(1, 4):
                base = [(t.cell[0] + o[0] * i, t.cell[1] + o[1] * i) for i in range(k + 1)]
                for s in range(2, 6):
                    leg = [(base[-1][0] + side[0] * j, base[-1][1] + side[1] * j) for j in range(1, s + 1)]
                    for m in range(k + 3, k + 7):
                        tail = [(leg[-1][0] + nat[0] * j, leg[-1][1] + nat[1] * j) for j in range(1, m + 1)]
                        candidates.append(base + leg + tail)
    for path in candidates:
        if not _path_free(grid, net, path):
            continue
        end = path[-1]
        last = (path[-1][0] - path[-2][0], path[-1][1] - path[-2][1])
        end_mm = _mm(end)
        if kind == "power":
            lid = power_nets[net]
            source = symbols[lid]
            body, pins = _unit_geometry(source, 1)
            pwr_counter[0] += 1
            unit = Placed(f"#PWR{pwr_counter[0]:03d}", 1, lid, net, "", "", pins, body,
                          [p.number for p in pins], {p.number: net for p in pins}, power=True)
            unit.rot = _power_rotation(last, nat)
            pin = pins[0]
            r = _rot(pin.at, unit.rot)
            unit.at = (round(end_mm[0] - r[0], 4), round(end_mm[1] - r[1], 4))
            boxes = [unit.body_box()] + [_text_box(tx, c) for _, tx, c in unit.fields()]
            if not all(grid.box_free(_grow(b, 0.3), net) and not grid.own_wire_in(b, net, path)
                       for b in boxes):
                pwr_counter[0] -= 1
                continue
            for b in boxes:
                grid.block_box(b)
            sch.units.append(unit)
            sch.anchors.append(_Anchor("power", net, end_mm, 0, unit))
        else:
            angle = LABEL_ORIENTATION[last][0]
            box = _label_box(kind, net, end_mm, angle)
            if not grid.box_free(_grow(box, 0.3), net) or grid.own_wire_in(box, net, path):
                continue
            grid.block_box(box)
            sch.anchors.append(_Anchor(kind, net, end_mm, angle))
        grid.add_path(net, path)
        sch.wires.setdefault(net, []).extend(_segments(path))
        return path
    return None


def _power_rotation(last: Cell, nat: Cell) -> int:
    """Rotate a power symbol so its body continues the wire direction."""
    if last == nat:
        return 0
    if last == (-nat[0], -nat[1]):
        return 180
    # A body pointing along ``last``: ground (natural down) rotated 90 points right.
    down = nat == (0, 1)
    if last == (1, 0):
        return 90 if down else 270
    return 270 if down else 90


def _path_free(grid: Grid, net: str, path: list[Cell]) -> bool:
    """An anchor stub may only use empty cells (it never shares a cell with any wire)."""
    for c in path[1:]:
        if not grid.inside(c) or c in grid.blocked or c in grid.pin_shaft:
            return False
        if c in grid.pin_tip or c in grid.axis or grid.reserved_for_other(c, net):
            return False
    return True


def _force_label(sch: WiredSchematic, grid: Grid, net: str, t: _Terminal, kind: str) -> None:
    """Last resort: a label directly on the pin tip (no stub). A power net only ever
    gets a global label here: a local label would cut it off from the global net."""
    k = "global_label" if kind in ("global_label", "power") else "label"
    angle = LABEL_ORIENTATION[t.out][0]
    sch.anchors.append(_Anchor(k, net, _mm(t.cell), angle))


def _label_net(sch: WiredSchematic, grid: Grid, net: str, terms: list[_Terminal], is_global: bool,
               power_nets: dict[str, str], symbols: dict[str, str], pwr_counter: list[int]) -> None:
    """Label mode: every pin of the net gets its own power symbol or label on a short stub."""
    kind = "global_label" if is_global else "label"
    for t in terms:
        if net in power_nets:
            if _place_anchor(sch, grid, net, t, "power", power_nets, symbols, pwr_counter):
                continue
            if _force_power(sch, grid, net, t, power_nets, symbols, pwr_counter):
                continue
        if _place_anchor(sch, grid, net, t, kind, power_nets, symbols, pwr_counter) is None:
            _force_label(sch, grid, net, t, kind)


# --------------------------------------------------------------------------- placement
AUTO_SPACING_MM = 7.62     # extra room between auto-placed parts, for wires
FANOUT_NET = 6             # nets touching more pins than this do not pull parts together


def _rotate_two_pin(u: Placed, anchor_points: dict[str, list[Point]]) -> None:
    """Turn a free small part (2-3 pins: passives, trimmers, transistors) so each
    pin faces the pins it connects to, within the allowed rotations."""
    if u.fixed_rot or not 2 <= len([p for p in u.pins if not p.hidden]) <= 3:
        return
    best = None
    for rot in u.allowed_rots:
        u.rot = rot
        cost = 0.0
        for pin in u.pins:
            others = anchor_points.get(u.pin_nets.get(pin.number), [])
            if others:
                tip = u.tip(pin)
                cost += min(abs(tip[0] - q[0]) + abs(tip[1] - q[1]) for q in others)
        if best is None or cost < best[0] - 1e-6:
            best = (cost, rot)
    u.rot = best[1] if best else 0


def _orient_one_sided(u: Placed, anchor_points: dict[str, list[Point]]) -> None:
    """Mirror a part whose pins all face one side (connector, wire pad) when that turns
    its pins toward what they connect to, as an engineer flips a connector."""
    if u.fixed_rot or u.rot != 0:
        return
    visible = [p for p in u.pins if not p.hidden]
    if not visible or len({p.outward for p in visible}) != 1 or visible[0].outward[1] != 0:
        return
    targets = [q for p in visible for q in anchor_points.get(u.pin_nets.get(p.number), [])]
    if not targets:
        return
    cx = sum(q[0] for q in targets) / len(targets)
    side = visible[0].outward[0]                 # -1: pins face left at rotation 0
    u.mirror = (cx - u.at[0]) * side < 0


def _place(units: list[Placed], nets: list[dict[str, Any]], grid: Grid, paper: str,
           weak_nets: set[str] = frozenset()) -> None:
    placed: list[Placed] = []
    # 1. Hinted units: keep the caller's layout (e.g. a source drawing), snapped to grid.
    hinted = [u for u in units if u.hint is not None]
    hint_points: dict[str, list[Point]] = {}
    for u in hinted:
        for net in u.pin_nets.values():
            hint_points.setdefault(net, []).append(u.hint)
    for u in hinted:
        u.at = u.hint
        own = {n: [q for q in pts if q != u.hint] for n, pts in hint_points.items()}
        _rotate_two_pin(u, own)
        _orient_one_sided(u, own)
    for u in sorted(hinted, key=lambda u: -_area(u)):
        u.at = (_snap(u.hint[0]), _snap(u.hint[1]))
        if not _fits(u, placed, grid):
            u.at = _nearest_free(u, placed, grid)
        placed.append(u)

    # 2. Units without hints: grow the layout outward from connected neighbours.
    free = [u for u in units if u.hint is None]
    if not free:
        return
    by_ref: dict[str, list[Placed]] = {}
    for u in free:
        by_ref.setdefault(u.ref, []).append(u)
    order = order_by_connectivity([{"refdes": r} for r in by_ref], nets)
    w, h = PAPER_SIZES.get(paper, PAPER_SIZES["A3"])
    start = (BORDER_MM + 60.0, BORDER_MM + 50.0)
    strong = {n["name"] for n in nets if n["name"] not in weak_nets and len(n.get("nodes", [])) <= FANOUT_NET}
    for item in order:
        for u in by_ref[item["refdes"]]:
            tips: dict[str, list[Point]] = {}
            for o in placed:
                for pin in o.pins:
                    net = o.pin_nets.get(pin.number)
                    if net in strong:
                        tips.setdefault(net, []).append(o.tip(pin))
            linked = [pt for net in u.pin_nets.values() for pt in tips.get(net, [])]
            if linked:
                target = (sum(p[0] for p in linked) / len(linked), sum(p[1] for p in linked) / len(linked))
            elif placed:
                last = placed[-1].keepout()
                target = (last[2] + 20.0, (last[1] + last[3]) / 2)
                if target[0] > w - BORDER_MM - 40:
                    target = (start[0], last[3] + 25.0)
            else:
                target = start
            u.at = target
            _rotate_two_pin(u, tips)
            _orient_one_sided(u, tips)
            u.at = (_snap(target[0]), _snap(target[1]))
            if not _fits(u, placed, grid, AUTO_SPACING_MM):
                u.at = _nearest_free(u, placed, grid, AUTO_SPACING_MM)
            u.hint = u.at
            placed.append(u)


def _choose_paper(units: list[Placed]) -> str:
    """Smallest sheet that holds the hints, or the parts with room for wiring."""
    hints = [u.hint for u in units if u.hint is not None]
    need = sum((_grow(u.keepout(), AUTO_SPACING_MM)[2] - _grow(u.keepout(), AUTO_SPACING_MM)[0])
               * (_grow(u.keepout(), AUTO_SPACING_MM)[3] - _grow(u.keepout(), AUTO_SPACING_MM)[1])
               for u in units if u.hint is None) * 1.6
    for name in ("A3", "A2", "A1", "A0"):
        w, h = PAPER_SIZES[name]
        if hints and (max(p[0] for p in hints) > w - BORDER_MM - 10 or max(p[1] for p in hints) > h - BORDER_MM - 10):
            continue
        usable = (w - 2 * BORDER_MM) * (h - 2 * BORDER_MM) - TITLE_BLOCK_MM[0] * TITLE_BLOCK_MM[1]
        if need <= usable:
            return name
    return "A0"


def _area(u: Placed) -> float:
    b = u.full_box()
    return (b[2] - b[0]) * (b[3] - b[1])


def _fits(u: Placed, placed: list[Placed], grid: Grid, extra: float = 0.0) -> bool:
    k = _grow(u.keepout(), extra)
    inner = _grow(u.keepout(), -PLACE_MARGIN_MM + 0.5)
    for c in ((inner[0], inner[1]), (inner[2], inner[3]), (inner[0], inner[3]), (inner[2], inner[1])):
        if not grid.inside(_cell(c)):
            return False
    return not any(_boxes_overlap(k, _grow(o.keepout(), -PLACE_MARGIN_MM)) for o in placed)


def _nearest_free(u: Placed, placed: list[Placed], grid: Grid, extra: float = 0.0) -> Point:
    base = u.at
    step = 2.54
    for radius in range(1, 120):
        ring = []
        for i in range(-radius, radius + 1):
            for j in (-radius, radius):
                ring.append((i, j))
                ring.append((j, i))
        ring.sort(key=lambda d: abs(d[0]) + abs(d[1]))
        for dx, dy in ring:
            u.at = (_snap(base[0] + dx * step), _snap(base[1] + dy * step))
            if _fits(u, placed, grid, extra):
                return u.at
    u.at = base
    return base


# --------------------------------------------------------------------------- emit
def _emit(sch: WiredSchematic, symbols: dict[str, str], paper: str, root: str, title: str,
          is_subsheet: bool, notes: Iterable[str]) -> str:
    uid = sch.uid
    used = sorted({u.lid for u in sch.units})
    lines = ["(kicad_sch", "  (version 20240101)", '  (generator "eda-agent")',
             f'  (uuid "{root}")', f'  (paper "{paper}")']
    if title:
        lines.append(f'  (title_block (title "{_esc(title)}"))')
    lines.append("  (lib_symbols")
    lines.extend(symbols[lid] for lid in used)
    lines.append("  )")
    for u in sch.units:
        lines.extend("  " + x for x in _emit_unit(u, uid, sch.project, sch.instance_path))
    junction_points: set[Point] = set()
    for net, segs in sch.wires.items():
        tips = {_cell(u.tip(p)) for u in sch.units for p in u.pins if u.pin_nets.get(p.number) == net}
        split, junctions = _split_and_junctions(segs, tips)
        for a, b in split:
            lines.append(f'  (wire (pts (xy {_fmt(_mm(a))}) (xy {_fmt(_mm(b))})) '
                         f'(stroke (width 0) (type default)) (uuid "{uid()}"))')
        junction_points.update(_mm(c) for c in junctions)
    for p in sorted(junction_points):
        lines.append(f'  (junction (at {_fmt(p)}) (diameter 0) (color 0 0 0 0) (uuid "{uid()}"))')
    for a in sch.anchors:
        if a.kind == "global_label":
            lines.append("  " + global_label(a.net, a.at, a.angle, uid(), size=FONT))
        elif a.kind == "label":
            just = {0: "left", 90: "left", 180: "right", 270: "right"}[a.angle]
            lines.append(f'  (label "{_esc(a.net)}" (at {_fmt(a.at)} {a.angle}) (fields_autoplaced yes) '
                         f'(effects (font (size {FONT} {FONT})) (justify {just} bottom)) (uuid "{uid()}"))')
    for p in sch.no_connects:
        lines.append(f'  (no_connect (at {_fmt(p)}) (uuid "{uid()}"))')
    for i, note in enumerate(notes):
        w, h = PAPER_SIZES.get(paper, PAPER_SIZES["A3"])
        y = h - BORDER_MM - 22.0 + 4.0 * i
        lines.append(f'  (text "{_esc(note)}" (exclude_from_sim no) (at {BORDER_MM + 5:.2f} {y:.2f} 0) '
                     f'(effects (font (size 1.524 1.524)) (justify left bottom)) (uuid "{uid()}"))')
    if not is_subsheet:
        lines.append('  (sheet_instances (path "/" (page "1")))')
    lines.extend(("  (embedded_fonts no)", ")"))
    return "\n".join(lines) + "\n"


def _split_and_junctions(segs: list[tuple[Cell, Cell]], tips: set[Cell]) -> tuple[list, set]:
    """Split segments at T-points so every connection is an endpoint; find junctions."""
    ends: dict[Cell, int] = {}
    for a, b in segs:
        ends[a] = ends.get(a, 0) + 1
        ends[b] = ends.get(b, 0) + 1
    points = set(ends) | tips
    out = []
    for a, b in segs:
        inner = []
        for p in points:
            if p in (a, b):
                continue
            if a[0] == b[0] == p[0] and min(a[1], b[1]) < p[1] < max(a[1], b[1]):
                inner.append(p)
            elif a[1] == b[1] == p[1] and min(a[0], b[0]) < p[0] < max(a[0], b[0]):
                inner.append(p)
        if not inner:
            out.append((a, b))
            continue
        chain = sorted(inner + [a, b], key=lambda p: (p[0] - a[0]) ** 2 + (p[1] - a[1]) ** 2)
        out.extend(zip(chain, chain[1:]))
    degree: dict[Cell, int] = {}
    for a, b in out:
        degree[a] = degree.get(a, 0) + 1
        degree[b] = degree.get(b, 0) + 1
    junctions = {p for p, d in degree.items() if d + (1 if p in tips else 0) >= 3}
    return out, junctions


def _emit_unit(u: Placed, uid: Callable[[], str], project: str, inst_path: str) -> list[str]:
    fang = u.rot % 180
    fields = {k: c for k, _, c in u.fields()}
    mirror = " (mirror y)" if u.mirror else ""
    lines = [f'(symbol (lib_id "{_esc(u.lid)}") (at {_fmt(u.at)} {u.rot}){mirror} (unit {u.unit})',
             f'  (exclude_from_sim no) (in_bom {"no" if u.power else "yes"}) (on_board {"no" if u.power else "yes"}) '
             f'(dnp {"yes" if u.dnp else "no"}) (uuid "{uid()}")']
    for key, text in (("Reference", u.ref), ("Value", u.value), ("Footprint", u.footprint),
                      ("Datasheet", u.datasheet or "")):
        if key in fields:
            pos, hide = fields[key], ""
        else:
            pos, hide = u.at, " (hide yes)"
        lines.append(f'  (property "{key}" "{_esc(text)}" (at {_fmt(pos)} {fang}) '
                     f'(effects (font (size {FONT} {FONT})){hide}))')
    for num in dict.fromkeys(u.pin_numbers):
        lines.append(f'  (pin "{_esc(num)}" (uuid "{uid()}"))')
    if project:
        lines.append(f'  (instances (project "{_esc(project)}" (path "{_esc(inst_path)}" '
                     f'(reference "{_esc(u.ref)}") (unit {u.unit}))))')
    lines.append(")")
    return lines

# SPDX-License-Identifier: MIT
"""Edits to the Specctra DSN that KiCad exports (architecture 7.3).

KiCad's exporter writes coordinates in micrometres with the Y axis negated
(``(unit um)``; checked against the board outline and component places).  We
only ever *add* keepouts; nothing KiCad wrote is changed.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..ir import Board

_UNIT = re.compile(r"^\s*\(unit (\w+)\)", re.MULTILINE)
_SCALE = {"um": 1000.0, "mil": 1000.0 / 25.4, "mm": 1.0}


@dataclass(frozen=True)
class Keepout:
    """A wire + via keepout on one copper layer (board millimetres, KiCad Y down)."""

    name: str
    layer: str
    outline: tuple[tuple[float, float], ...]


def _num(v: float) -> str:
    text = f"{v:.1f}"
    return text.removesuffix(".0")


def _quote(name: str) -> str:
    return '"' + name.replace('"', "'") + '"'


def _token(name: str) -> str:
    return name if re.fullmatch(r"[\w.+\-]+", name) else _quote(name)


def keepout_text(keepout: Keepout, scale: float) -> str:
    coords = " ".join(f"{_num(x * scale)} {_num(-y * scale)}" for x, y in keepout.outline)
    return f"    (keepout {_quote(keepout.name)} (polygon {_token(keepout.layer)} 0 {coords}))\n"


def add_keepouts(dsn: str, keepouts: list[Keepout]) -> str:
    """Insert keepouts into the ``(structure ...)`` section, before its via list."""
    if not keepouts:
        return dsn
    unit = _UNIT.search(dsn)
    if unit is None or unit.group(1) not in _SCALE:
        raise ValueError("DSN has no supported (unit ...) declaration")
    scale = _SCALE[unit.group(1)]
    start = dsn.find("(structure")
    via = re.compile(r"^\s*\(via ", re.MULTILINE).search(dsn, start)
    if start < 0 or via is None:
        raise ValueError("DSN structure section not recognised")
    block = "".join(keepout_text(k, scale) for k in keepouts)
    return dsn[:via.start()] + block + dsn[via.start():]


def layers(dsn: str) -> list[str]:
    start = dsn.find("(structure")
    end = dsn.find("(boundary", start)
    return re.findall(r"\(layer ([^\s()]+)", dsn[start:end])


def set_layer_types(dsn: str, types: dict[str, str]) -> str:
    """Change ``(layer NAME (type ...))`` of the given layers in the structure section."""
    for name, kind in types.items():
        token = re.escape(_token(name))
        pattern = re.compile(r"(\(layer " + token + r"\s*\(type )(\w+)(\))")
        dsn, count = pattern.subn(lambda m, kind=kind: m.group(1) + kind + m.group(3), dsn, count=1)
        if count != 1:
            raise ValueError(f"DSN layer {name!r} not found")
    return dsn


def add_wire_keepouts(dsn: str, keepouts: list[Keepout]) -> str:
    """Like ``add_keepouts`` but blocks wires only; vias may still enter (used over macro zones)."""
    if not keepouts:
        return dsn
    text = add_keepouts(dsn, keepouts)
    for k in keepouts:
        text = text.replace(f"(keepout {_quote(k.name)} ", f"(wire_keepout {_quote(k.name)} ", 1)
    return text


_WIRE_FIX = re.compile(
    r"(\(wire\s+\(path\s+(?:\"[^\"]+\"|[^\s()]+)\s+[^\s()]+\s+)([\s\S]*?)(\)\s*\(net\s+(\"[^\"]+\"|[^\s()]+)\)\s*\(type\s+fix\)\))"
)
_VIA_FIX = re.compile(
    r"(\(via\s+(?:\"[^\"]+\"|[^\s()]+)\s+)([^\s()]+)\s+([^\s()]+)(\s*\(net\s+(\"[^\"]+\"|[^\s()]+)\)\s*\(type\s+fix\)\))"
)


def _round_tenth(v: float) -> float:
    """Round to 0.1 unit using floor(x + 0.5) to match Java Math.round in Freerouting."""
    return math.floor(v * 10.0 + 0.5) / 10.0


def _unquote(token: str) -> str:
    return token[1:-1] if len(token) >= 2 and token[0] == '"' and token[-1] == '"' else token


def restore_wiring_precision(dsn: str, board: Board) -> str:
    """Restore 0.1 um precision on fixed wiring coordinates truncated by KiCad's %.6g DSN formatter.

    KiCad 10 formats ``(wiring ...)`` path/via coordinates in micrometres with ``%.6g``, dropping
    sub-micron digits whenever ``|coord_um| >= 100000`` (>= 100 mm). Freerouting computes pad
    centres from ``(place ...)`` + ``(pin ...)`` at 0.1 um resolution, so a 0.1-0.5 um truncation
    disconnects fixed tracks from rotated/fractional pads. Snaps fixed wire vertices and vias
    within 0.75 um back to exact same-net pad centres first, then exact locked copper vertices.
    """
    idx = dsn.find("(wiring")
    if idx < 0:
        return dsn
    tracks = [t for t in board.routing.get("tracks", ()) if t.get("locked")]
    vias = [v for v in board.routing.get("vias", ()) if v.get("locked")]
    if not tracks and not vias:
        return dsn
    unit = _UNIT.search(dsn)
    if unit is None or unit.group(1) not in _SCALE:
        return dsn
    scale = _SCALE[unit.group(1)]
    tol = 0.75 * (scale / 1000.0)

    pad_pts: dict[str, list[tuple[float, float]]] = {}
    for fp in board.footprints:
        for pad in fp.pads:
            if pad.net:
                px, py = fp.pad_world(pad)
                pad_pts.setdefault(pad.net, []).append((_round_tenth(px * scale), _round_tenth(-py * scale)))

    copper_pts: dict[str, list[tuple[float, float]]] = {}
    for t in tracks:
        net = t.get("net")
        if net:
            pts = copper_pts.setdefault(net, [])
            for x, y in t.get("points", ()):
                pts.append((_round_tenth(x * scale), _round_tenth(-y * scale)))
    via_pts: dict[str, list[tuple[float, float]]] = {}
    for v in vias:
        net = v.get("net")
        if net:
            pt = (_round_tenth(v["x"] * scale), _round_tenth(-v["y"] * scale))
            via_pts.setdefault(net, []).append(pt)
            copper_pts.setdefault(net, []).append(pt)

    def snap(net: str, x: float, y: float, *, via_only: bool = False) -> tuple[float, float]:
        pools = (via_pts.get(net, ()),) if via_only else (pad_pts.get(net, ()), copper_pts.get(net, ()))
        for pool in pools:
            if not pool:
                continue
            bx, by = min(pool, key=lambda q: math.hypot(q[0] - x, q[1] - y))
            if math.hypot(bx - x, by - y) <= tol:
                return bx, by
        return x, y

    def fix_wire(m: re.Match[str]) -> str:
        prefix, coords_str, suffix, net_tok = m.group(1), m.group(2), m.group(3), m.group(4)
        net = _unquote(net_tok)
        nums = [float(z) for z in coords_str.split()]
        if len(nums) < 4 or len(nums) % 2 != 0:
            return m.group(0)
        out = []
        for px, py in zip(nums[0::2], nums[1::2], strict=True):
            sx, sy = snap(net, px, py)
            out.append(f"{_num(sx)} {_num(sy)}")
        return prefix + "  ".join(out) + suffix

    def fix_via(m: re.Match[str]) -> str:
        prefix, vx, vy, suffix, net_tok = m.group(1), float(m.group(2)), float(m.group(3)), m.group(4), m.group(5)
        sx, sy = snap(_unquote(net_tok), vx, vy, via_only=True)
        return f"{prefix}{_num(sx)} {_num(sy)}{suffix}"

    wiring = dsn[idx:]
    wiring = _WIRE_FIX.sub(fix_wire, wiring)
    wiring = _VIA_FIX.sub(fix_via, wiring)
    return dsn[:idx] + wiring


_STRUCT_VIA = re.compile(r"(\(via\s+)([^)]+)(\))")
_VIA_SPAN_TOKEN = re.compile(r'("Via\[(\d+)-(\d+)\][^"]*"|Via\[(\d+)-(\d+)\][^\s()]+)')


def _sexp_end(text: str, start: int) -> int:
    """Return index right after the closing paren of the s-expression starting at ``start``."""
    depth = 0
    in_quote = False
    pos = start
    n = len(text)
    while pos < n:
        ch = text[pos]
        if ch == '"':
            in_quote = not in_quote
        elif not in_quote:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return pos + 1
        pos += 1
    return -1


def _find_unquoted_open(text: str, start: int = 1) -> int:
    """Return index of the first ``(`` outside double-quoted strings at or after ``start``, or -1."""
    in_quote = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if ch == '"':
            in_quote = not in_quote
        elif not in_quote and ch == "(":
            return idx
    return -1


def restrict_structure_vias(dsn: str, *, layer_count: int, allow_blind_micro: bool = False) -> tuple[str, list[str]]:
    """Keep micro/blind via padstacks in ``(library ...)`` for locked ``(type fix)`` S6a wiring,
    but remove non-through padstacks from ``(structure (via ...))`` unless ``allow_blind_micro=True``.

    Prevents Freerouting from placing costly blind/microvias outside deterministic S6a BGA escapes
    while preserving 100% valid Specctra DSN references for S6a locked microvias.
    """
    if allow_blind_micro or layer_count < 2:
        return dsn, []
    struct_start = dsn.find("(structure")
    if struct_start < 0:
        return dsn, []
    struct_end = _sexp_end(dsn, struct_start)
    if struct_end < 0:
        return dsn, []
    header = dsn[struct_start:struct_end]
    m = _STRUCT_VIA.search(header)
    if m is None:
        return dsn, []
    tokens = re.findall(r'"[^"]+"|[^\s()]+', m.group(2))
    through_tokens: list[str] = []
    removed: list[str] = []
    last_idx = layer_count - 1
    for tok in tokens:
        sm = _VIA_SPAN_TOKEN.fullmatch(tok)
        if sm:
            lo = int(sm.group(2) if sm.group(2) is not None else sm.group(4))
            hi = int(sm.group(3) if sm.group(3) is not None else sm.group(5))
            if min(lo, hi) == 0 and max(lo, hi) == last_idx:
                through_tokens.append(tok)
            else:
                removed.append(_unquote(tok))
        else:
            through_tokens.append(tok)
    if not removed or not through_tokens:
        return dsn, []
    new_line = m.group(1) + " ".join(through_tokens) + m.group(3)
    new_header = header[:m.start()] + new_line + header[m.end():]
    return dsn[:struct_start] + new_header + dsn[struct_end:], removed


def enforce_via_hole_clearances(
    dsn: str,
    *,
    hole_clearance_mm: float,
    hole_to_hole_mm: float,
    via_diameter_mm: float,
    via_drill_mm: float,
    copper_clearance_mm: float,
    skip_via_smd: bool = False,
) -> tuple[str, dict[str, float]]:
    """Inject Specctra typed via clearances into ``(structure (rule ...))`` when KiCad's
    ``m_HoleClearance`` or ``m_HoleToHoleMin`` is stricter than netclass copper clearance.

    When ``skip_via_smd=True`` (boards carrying locked VIPPO microvias-in-pad), ``via_smd``
    is omitted so locked microvias sitting inside same-net BGA SMD pads do not trip false
    Freerouting conflicts, while ``via_wire``, ``via_pin``, ``via_area``, and ``via_via``
    still protect all through-vias from hole_clearance / hole_to_hole DRC meltdowns.
    """
    if via_diameter_mm <= 0.0 or via_drill_mm <= 0.0:
        return dsn, {}
    annular = max(0.0, 0.5 * (via_diameter_mm - via_drill_mm))
    guard_mm = 0.005
    req_via_cu = (hole_clearance_mm - annular + guard_mm) if hole_clearance_mm > 0.0 else 0.0
    req_via_via = max(
        req_via_cu,
        (hole_to_hole_mm - 2.0 * annular + guard_mm) if hole_to_hole_mm > 0.0 else 0.0,
    )
    need_cu = req_via_cu > copper_clearance_mm + 1e-4
    need_vv = req_via_via > copper_clearance_mm + 1e-4
    if not need_cu and not need_vv:
        return dsn, {}

    unit = _UNIT.search(dsn)
    if unit is None or unit.group(1) not in _SCALE:
        return dsn, {}
    scale = _SCALE[unit.group(1)]

    struct_start = dsn.find("(structure")
    if struct_start < 0:
        return dsn, {}
    struct_end = _sexp_end(dsn, struct_start)
    if struct_end < 0:
        return dsn, {}
    header = dsn[struct_start:struct_end]
    rule_start = header.find("(rule")
    if rule_start < 0:
        return dsn, {}
    rule_end = _sexp_end(header, rule_start)
    if rule_end < 0:
        return dsn, {}

    rule_body = header[rule_start:rule_end - 1]
    clauses: list[str] = []
    applied: dict[str, float] = {}
    if need_cu:
        val_str = _num(req_via_cu * scale)
        kinds = ("via_wire", "via_pin", "via_area") if skip_via_smd else ("via_wire", "via_smd", "via_pin", "via_area")
        for kind in kinds:
            if f"(type {kind})" not in rule_body:
                clauses.append(f"\n      (clearance {val_str} (type {kind}))")
                applied[kind + "_mm"] = round(req_via_cu, 4)
    if need_vv:
        vv_val = _num(req_via_via * scale)
        if "(type via_via)" not in rule_body:
            clauses.append(f"\n      (clearance {vv_val} (type via_via))")
            applied["via_via_mm"] = round(req_via_via, 4)
    if not clauses:
        return dsn, {}

    new_rule = rule_body.rstrip() + "".join(clauses) + "\n    )"
    new_header = header[:rule_start] + new_rule + header[rule_end:]
    return dsn[:struct_start] + new_header + dsn[struct_end:], applied


_FIXED_SPAN_VIA = re.compile(
    r'^\s*\(via\s+"Via\[(\d+)-(\d+)\]_([^"]+)"\s+(\S+)\s+([^\s()]+)\s*\(net\s+([^)]+)\)\s*\(type\s+fix\)\s*\)\s*$',
    re.MULTILINE,
)


def merge_stacked_fixed_vias(dsn: str, ordered_layer_names: list[str]) -> tuple[str, int]:
    """Merge same-net, same-coordinate stacked fixed microvias (e.g. Via[0-1] + Via[1-2]) into
    one combined DSN span (Via[0-2]) so Freerouting does not report FixedVia-to-FixedVia
    self-collisions or enter PolylineTrace.normalize recursion loops.

    KiCad's original stacked microvia objects are restored bit-for-bit by ``finish`` after SES import.
    """
    w_idx = dsn.find("(wiring")
    if w_idx < 0 or len(ordered_layer_names) < 3:
        return dsn, 0
    wiring = dsn[w_idx:]
    groups: dict[tuple[str, str, str, str], list[re.Match[str]]] = {}
    for m in _FIXED_SPAN_VIA.finditer(wiring):
        key = (m.group(3), m.group(4), m.group(5), m.group(6))
        groups.setdefault(key, []).append(m)

    replacements: dict[int, tuple[int, str]] = {}
    needed_padstacks: dict[str, tuple[int, int, str]] = {}
    merged = 0
    for (spec, x_s, y_s, net_s), matches in groups.items():
        if len(matches) < 2:
            continue
        lo = min(int(m.group(1)) for m in matches)
        hi = max(int(m.group(2)) for m in matches)
        if hi <= lo or hi >= len(ordered_layer_names):
            continue
        merged += 1
        ps_name = f"Via[{lo}-{hi}]_{spec}"
        needed_padstacks[ps_name] = (lo, hi, spec)
        replacements[matches[0].start()] = (
            matches[0].end(),
            f'    (via "{ps_name}" {x_s} {y_s}(net {net_s})(type fix))',
        )
        for m in matches[1:]:
            replacements[m.start()] = (m.end(), "")

    if not merged:
        return dsn, 0

    out_w: list[str] = []
    last = 0
    for start in sorted(replacements):
        end, rep = replacements[start]
        out_w.append(wiring[last:start])
        out_w.append(rep)
        last = end
    out_w.append(wiring[last:])
    new_wiring = "".join(out_w)
    head = dsn[:w_idx]

    # Synthesize any missing merged padstacks inside (library ...) using the diameter from spec.
    lib_start = head.find("(library")
    lib_end = _sexp_end(head, lib_start) if lib_start >= 0 else -1
    if lib_start >= 0 and lib_end > lib_start:
        add_blocks: list[str] = []
        for ps_name, (lo, hi, spec) in sorted(needed_padstacks.items()):
            if f'(padstack "{ps_name}"' in head[lib_start:lib_end]:
                continue
            dm = re.match(r"([\d.]+):", spec)
            if not dm:
                continue
            diam_tok = dm.group(1)
            shapes = "\n".join(
                f"      (shape (circle {_token(ordered_layer_names[idx])} {diam_tok}))"
                for idx in range(lo, hi + 1)
            )
            add_blocks.append(f'    (padstack "{ps_name}"\n{shapes}\n      (attach off)\n    )\n')
        if add_blocks:
            head = head[:lib_end - 1] + "".join(add_blocks) + head[lib_end - 1:]

    return head + new_wiring, merged


def enable_vippo_attach(
    dsn: str,
    *,
    layer_count: int,
    board: Board | None = None,
) -> tuple[str, int]:
    """Allow locked VIPPO micro/blind vias AND locked QFN thermal-pad vias on same-net SMD pads in Freerouting.

    Freerouting 2.6.0 ``Wiring.readViaScope`` sets ``Via.attachAllowed = viaAtSmdAllowed && padstack.attachAllowed``.
    By emitting ``(control (via_at_smd on))`` inside ``(structure ...)`` and:
    1. Rewriting ``(attach off)`` to ``(attach on)`` strictly on locked non-through microvia padstacks, and
    2. Cloning any locked through-via that sits inside a same-net large exposed thermal SMD pad
       (area >= 2.0 mm^2, e.g. QFN/HTSSOP exposed ground pad) onto a dedicated ``ThermalVia[...]``
       padstack with ``(attach on)`` (not listed as a router-usable via, leaving normal through-via
       padstacks strictly ``(attach off)``),
    both VIPPO microvias and QFN thermal vias stop triggering fake same-net ``FixedVia <-> SMD Pad``
    violations without allowing Freerouting to drop through-vias into signal SMD pads.
    """
    if layer_count < 2:
        return dsn, 0
    w_idx = dsn.find("(wiring")
    if w_idx < 0:
        return dsn, 0
    last_idx = layer_count - 1
    head = dsn[:w_idx]
    wiring = dsn[w_idx:]

    vippo_padstacks: set[str] = set()
    if layer_count >= 3:
        for m in _FIXED_SPAN_VIA.finditer(wiring):
            lo = int(m.group(1))
            hi = int(m.group(2))
            if min(lo, hi) == 0 and max(lo, hi) == last_idx:
                continue
            vippo_padstacks.add(f"Via[{lo}-{hi}]_{m.group(3)}")

    # Detect locked through-vias overlapping any same-net SMD pad (exposed thermal pads and
    # pre-routed S6a locked SMD-touching vias). Cloning only these fixed via instances to
    # ThermalVia[...] with (attach on) clears fake Freerouting violations while keeping all
    # router-usable Via[...] padstacks strictly (attach off).
    thermal_clones: dict[str, str] = {}  # orig_padstack -> thermal_padstack
    thermal_replacements: list[tuple[int, int, str]] = []
    if board is not None:
        unit = _UNIT.search(dsn)
        scale = _SCALE.get(unit.group(1), 0.0) if unit is not None else 0.0
        if scale > 0.0:
            from shapely.geometry import Point

            from .copper import pad_polygon

            smd_pads_by_net: dict[str, list] = {}
            for fp in board.footprints:
                for pad in fp.pads:
                    if pad.kind == "smd" and pad.net:
                        smd_pads_by_net.setdefault(pad.net, []).append(pad_polygon(fp, pad, 0.02))
            if smd_pads_by_net:
                for m in _FIXED_SPAN_VIA.finditer(wiring):
                    lo = int(m.group(1))
                    hi = int(m.group(2))
                    if not (min(lo, hi) == 0 and max(lo, hi) == last_idx):
                        continue
                    vnet = _unquote(m.group(6).strip())
                    polys = smd_pads_by_net.get(vnet)
                    if not polys:
                        continue
                    try:
                        vx = float(m.group(4)) / scale
                        vy = -float(m.group(5)) / scale
                    except ValueError:
                        continue
                    spec = m.group(3)
                    dm = re.match(r"([\d.]+):", spec)
                    via_r = (0.5 * float(dm.group(1)) / scale) if dm else 0.30
                    disc = Point(vx, vy).buffer(max(via_r, 0.15))
                    if any(poly.intersects(disc) for poly in polys):
                        orig_ps = f"Via[{lo}-{hi}]_{spec}"
                        new_ps = f"ThermalVia[{lo}-{hi}]_{spec}"
                        thermal_clones[orig_ps] = new_ps
                        line = m.group(0).replace(f'"{orig_ps}"', f'"{new_ps}"', 1)
                        thermal_replacements.append((m.start(), m.end(), line))

    if not vippo_padstacks and not thermal_replacements:
        return dsn, 0

    if thermal_replacements:
        out_w: list[str] = []
        last = 0
        for start, end, rep in thermal_replacements:
            out_w.append(wiring[last:start])
            out_w.append(rep)
            last = end
        out_w.append(wiring[last:])
        wiring = "".join(out_w)

    # 1. Rewrite (attach off) -> (attach on) on VIPPO padstacks and synthesize ThermalVia clones in (library ...).
    lib_start = head.find("(library")
    lib_end = _sexp_end(head, lib_start) if lib_start >= 0 else -1
    attached = 0
    if lib_start >= 0 and lib_end > lib_start:
        lib = head[lib_start:lib_end]
        for ps_name in sorted(vippo_padstacks):
            marker = f'(padstack "{ps_name}"'
            ps_start = lib.find(marker)
            if ps_start < 0:
                continue
            ps_end = _sexp_end(lib, ps_start)
            if ps_end < 0:
                continue
            ps_block = lib[ps_start:ps_end]
            if "(attach off)" in ps_block:
                lib = lib[:ps_start] + ps_block.replace("(attach off)", "(attach on)", 1) + lib[ps_end:]
                attached += 1
            elif "(attach on)" in ps_block:
                attached += 1
        cloned_blocks: list[str] = []
        for orig_ps, new_ps in sorted(thermal_clones.items()):
            if f'(padstack "{new_ps}"' in lib:
                attached += 1
                continue
            marker = f'(padstack "{orig_ps}"'
            ps_start = lib.find(marker)
            if ps_start < 0:
                continue
            ps_end = _sexp_end(lib, ps_start)
            if ps_end < 0:
                continue
            orig_block = lib[ps_start:ps_end]
            new_block = orig_block.replace(f'(padstack "{orig_ps}"', f'(padstack "{new_ps}"', 1)
            if "(attach off)" in new_block:
                new_block = new_block.replace("(attach off)", "(attach on)", 1)
            elif "(attach on)" not in new_block:
                new_block = new_block[:-1].rstrip() + "\n      (attach on)\n    )"
            cloned_blocks.append(f"\n    {new_block}\n")
            attached += 1
        if cloned_blocks:
            lib = lib[:-1] + "".join(cloned_blocks) + ")"
        head = head[:lib_start] + lib + head[lib_end:]

    if attached == 0:
        return dsn, 0

    # 2. Ensure (control (via_at_smd on)) is present inside (structure ...).
    struct_start = head.find("(structure")
    struct_end = _sexp_end(head, struct_start) if struct_start >= 0 else -1
    if struct_start >= 0 and struct_end > struct_start:
        header = head[struct_start:struct_end]
        if "(via_at_smd on)" not in header:
            ctrl_start = header.find("(control")
            if ctrl_start >= 0:
                ctrl_end = _sexp_end(header, ctrl_start)
                if ctrl_end > ctrl_start:
                    ctrl_body = header[ctrl_start:ctrl_end]
                    if "(via_at_smd off)" in ctrl_body:
                        new_ctrl = ctrl_body.replace("(via_at_smd off)", "(via_at_smd on)", 1)
                    else:
                        new_ctrl = ctrl_body[:-1].rstrip() + " (via_at_smd on))"
                    header = header[:ctrl_start] + new_ctrl + header[ctrl_end:]
            else:
                header = header[:-1].rstrip() + "\n    (control (via_at_smd on))\n  )"
            head = head[:struct_start] + header + head[struct_end:]

    return head + wiring, attached


def add_class_via_rule(dsn: str, class_name: str, via_names: list[str]) -> str:
    """Attach an explicit ``(circuit (use_via ...))`` list to one DSN net class (opt-in HDI routing)."""
    if not via_names:
        return dsn
    net_start = dsn.find("(network")
    wiring_start = dsn.find("(wiring", net_start) if net_start >= 0 else -1
    if net_start < 0:
        return dsn
    end = wiring_start if wiring_start > net_start else len(dsn)
    net_block = dsn[net_start:end]
    pat = re.compile(r"\(class\s+" + re.escape(_token(class_name)) + r"(?=[\s)])")
    cm = pat.search(net_block)
    if cm is None:
        return dsn
    # Find matching closing paren for this (class ...) s-expression
    depth = 0
    pos = cm.start()
    close_idx = -1
    in_quote = False
    while pos < len(net_block):
        ch = net_block[pos]
        if ch == '"':
            in_quote = not in_quote
        elif not in_quote:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    close_idx = pos
                    break
        pos += 1
    if close_idx < 0:
        return dsn
    cls_body = net_block[cm.start():close_idx]
    if "(use_via" in cls_body:
        return dsn
    via_clause = " ".join(_quote(v) for v in via_names)
    insert = f"\n      (circuit (use_via {via_clause}))\n    "
    updated = net_block[:close_idx] + insert + net_block[close_idx:]
    return dsn[:net_start] + updated + dsn[end:]


def restrict_fast_net_layers(
    dsn: str,
    board: Board,
    intent: dict | None,
    *,
    mode: str = "auto",
    exclude_nets: set[str] | None = None,
) -> tuple[str, list[str]]:
    """Keep high-speed / RF / clock / diff-pair / sensitive-analog nets on GND-adjacent signal layers.

    Active on >= 4-layer boards when >= 1 signal layer sits adjacent to a GND plane AND
    >= 1 signal layer lacks direct GND adjacency (e.g. standard 4L Sig/GND/PWR/Sig where F.Cu
    faces GND and B.Cu faces PWR, or 6L/8L stackups with power-adjacent inner layers).
    Enforces ``(circuit (use_layer ...))`` at ``(class ...)`` scope via ``_apply_class_net_constraints``
    (required by Freerouting v2.6), falling back to ``(net ...)`` scope only on minimal class-less
    synthetic DSN fixtures. Never locks a net off any of its SMD pads or locked S6a copper.
    """
    if mode == "off":
        return dsn, []
    ordered = [cl for cl in sorted(board.copper_layers, key=lambda c: c.index)]
    n_layers = len(ordered)
    if n_layers < 4:
        return dsn, []

    from ..ir import is_ground_net, plane_zone_layers

    by_canon = {cl.name: cl.canonical for cl in ordered}
    canon_order = [cl.canonical for cl in ordered]
    planes = plane_zone_layers(board)
    gnd_plane_layers: set[str] = set()
    power_plane_layers: set[str] = set()
    for z in board.zones:
        net = z.get("net") or ""
        if z.get("uuid") not in planes and not z.get("filled") and z.get("fill_fraction", 0.0) <= 0.3:
            continue
        lyrs = {by_canon.get(n, n) for n in z.get("layers", ())}
        if is_ground_net(net):
            gnd_plane_layers |= lyrs
        elif net:
            power_plane_layers |= lyrs
    for role in board.stackup.roles:
        if role.role in ("plane", "mixed") and role.net:
            c = by_canon.get(role.layer, role.layer)
            if is_ground_net(role.net):
                gnd_plane_layers.add(c)
            else:
                power_plane_layers.add(c)
    if not gnd_plane_layers:
        return dsn, []

    gnd_adj_signals: list[str] = []
    non_gnd_signals: list[str] = []
    for idx, cl in enumerate(ordered):
        if cl.canonical in gnd_plane_layers or cl.canonical in power_plane_layers:
            continue
        adj = {canon_order[j] for j in (idx - 1, idx + 1) if 0 <= j < n_layers}
        if adj & gnd_plane_layers:
            gnd_adj_signals.append(cl.canonical)
        else:
            non_gnd_signals.append(cl.canonical)

    if not gnd_adj_signals or not non_gnd_signals:
        return dsn, []

    fast_nets: set[str] = set()
    for dp in board.diff_pairs:
        fast_nets.add(dp.positive)
        fast_nets.add(dp.negative)
    if intent:
        for dp in intent.get("diff_pairs") or ():
            val = dp.get("value") if isinstance(dp, dict) and "value" in dp else dp
            if isinstance(val, dict):
                for k in ("positive", "negative", "pos", "neg"):
                    if val.get(k):
                        fast_nets.add(str(val[k]))
        for nname, meta in (intent.get("nets") or {}).items():
            cls_val = str(((meta.get("class") or {}).get("value")) or "").upper()
            if cls_val in ("HIGH_SPEED", "DIFF_PAIR", "CLOCK", "RF", "SENSITIVE_ANALOG"):
                fast_nets.add(nname)
    if exclude_nets:
        fast_nets -= set(exclude_nets)
    if not fast_nets:
        return dsn, []

    name_by_canon = {cl.canonical: cl.name for cl in ordered}
    # Exact parity: every SMD pad and locked non-plane track/via must lie inside use_layer!
    allowed_set = set(gnd_adj_signals)
    end_layers = {canon_order[0], canon_order[-1]}
    non_signal_layers = gnd_plane_layers | power_plane_layers
    eligible: list[str] = []
    for nname in sorted(fast_nets):
        ok = True
        for fp in board.footprints:
            for pad in fp.pads:
                if pad.net != nname or pad.kind != "smd":
                    continue
                plyrs = {by_canon.get(lyr, lyr) for lyr in pad.layers}
                if not (plyrs <= allowed_set):
                    ok = False
                    break
            if not ok:
                break
        if ok and board.routing:
            for trk in board.routing.get("tracks", ()):
                if trk.get("locked") and trk.get("net") == nname:
                    tlyr = by_canon.get(trk.get("layer", ""), trk.get("layer", ""))
                    if tlyr not in allowed_set:
                        ok = False
                        break
        if ok and board.routing:
            for via in board.routing.get("vias", ()):
                if via.get("locked") and via.get("net") == nname:
                    v_canons = {by_canon.get(lyr, lyr) for lyr in via.get("layers", ())}
                    if v_canons != end_layers and any(
                        slyr not in allowed_set for slyr in (v_canons - non_signal_layers)
                    ):
                        ok = False
                        break
        if ok:
            eligible.append(nname)
    if not eligible:
        return dsn, []

    layer_names = [name_by_canon.get(c, c) for c in gnd_adj_signals]
    # Primary path: (class ... (circuit (use_layer ...))) enforced by Freerouting v2.6.
    dsn, class_applied = _apply_class_net_constraints(
        dsn,
        set(eligible),
        suffix="gnd_adj",
        use_layers=layer_names,
    )
    remaining = [n for n in eligible if n not in set(class_applied)]
    if not remaining:
        return dsn, sorted(class_applied)

    # Fallback only for minimal class-less synthetic DSN fixtures. Freerouting ignores a net-level
    # use_layer, so a DSN with classes never takes it (that would report an unenforced rule as applied).
    net_start = dsn.find("(network")
    wiring_start = dsn.find("(wiring", net_start) if net_start >= 0 else -1
    if net_start < 0 or re.search(r"\(class\s", dsn[net_start:]):
        return dsn, sorted(class_applied)
    net_end = wiring_start if wiring_start > net_start else len(dsn)
    net_block = dsn[net_start:net_end]
    use_layers = " ".join(_token(nm) for nm in layer_names)
    applied_nets: list[str] = list(class_applied)
    for nname in remaining:
        pat = re.compile(r"\(net\s+" + re.escape(_token(nname)) + r"(?=[\s)])")
        nm = pat.search(net_block)
        if nm is None:
            pat = re.compile(r"\(net\s+" + re.escape(_quote(nname)) + r"(?=[\s)])")
            nm = pat.search(net_block)
        if nm is None:
            continue
        n_end = _sexp_end(net_block, nm.start())
        if n_end < 0:
            continue
        n_body = net_block[nm.start():n_end]
        if "(circuit" in n_body:
            continue
        updated_body = n_body[:-1].rstrip() + f"\n      (circuit (use_layer {use_layers}))\n    )"
        net_block = net_block[:nm.start()] + updated_body + net_block[n_end:]
        applied_nets.append(nname)
    if not applied_nets:
        return dsn, []
    return dsn[:net_start] + net_block + dsn[net_end:], sorted(set(applied_nets))


def _apply_class_net_constraints(
    dsn: str,
    target_nets: set[str],
    *,
    suffix: str,
    use_layers: list[str] | None = None,
    min_width_val: float | None = None,
    on_layer_conflict: str = "keep",
    conflicts: list[dict] | None = None,
) -> tuple[str, list[str]]:
    """Apply ``(circuit (use_layer ...))`` and/or ``(rule (width ...))`` to ``target_nets`` inside ``(class ...)``.

    Constraints merge instead of the first writer winning: a requested layer set is intersected
    with a ``use_layer`` the class already carries (from an earlier engine pass), and a width only
    ever rises. When the intersection is empty, ``on_layer_conflict="keep"`` leaves the existing
    layers and ``"override"`` (hard user rules) replaces them; either way the conflict is appended
    to ``conflicts``. A net is returned as applied only when every requested constraint holds.

    Specctra DSN / Freerouting v2.6 enforces ``use_layer`` and ``width`` at the ``(class ...)``
    scope (ignoring ``(circuit (use_layer ...))`` attached to ``(net ...)``). When every net in a
    class matches ``target_nets``, the class is updated in place; otherwise matching nets are split
    into a derived subclass ``<parent>__<suffix>`` and every ``(class_class ...)`` clearance rule
    referencing ``<parent>`` is cloned strictly against distinct other classes (never self-paired),
    plus an intra-class rule preserving ``<parent>``'s own clearance between parent and subclass.
    """
    if not target_nets or (not use_layers and min_width_val is None):
        return dsn, []
    net_start = dsn.find("(network")
    if net_start < 0:
        return dsn, []
    net_end = _sexp_end(dsn, net_start)
    if net_end < 0:
        return dsn, []
    net_block = dsn[net_start:net_end]

    cls_pat = re.compile(r'\(class\s+("[^"]+"|[^\s()]+)')
    cls_blocks: dict[str, tuple[int, int, str]] = {}
    pos = 0
    while True:
        m = cls_pat.search(net_block, pos)
        if m is None:
            break
        cend = _sexp_end(net_block, m.start())
        if cend < 0:
            break
        cname = m.group(1).strip('"')
        cls_blocks[cname] = (m.start(), cend, net_block[m.start():cend])
        pos = cend

    def existing_layers(cbody: str) -> list[str] | None:
        um = re.search(r"\(use_layer\s+([^()]*)\)", cbody)
        return [t.strip('"') for t in um.group(1).split()] if um else None

    parent_to_nets: dict[str, list[str]] = {}
    parent_layers: dict[str, list[str] | None] = {}
    layer_unmet: set[str] = set()
    already_met: list[str] = []
    for nname in sorted(target_nets):
        ntok_raw = _token(nname)
        ntok_q = _quote(nname)
        for cname, (_s, _e, cbody) in cls_blocks.items():
            sub_idx = _find_unquoted_open(cbody, 1)
            hdr = cbody[:sub_idx] if sub_idx > 0 else cbody
            tail_view = cbody[sub_idx:] if sub_idx > 0 else ""
            matched = bool(re.search(r"(?:^|\s)" + re.escape(ntok_raw) + r"(?=$|\s|\))", hdr))
            if not matched and ntok_q != ntok_raw:
                matched = bool(re.search(r"(?:^|\s)" + re.escape(ntok_q) + r"(?=$|\s|\))", hdr))
            if not matched:
                continue
            needs_layer = False
            if use_layers:
                have = existing_layers(tail_view)
                if have is None:
                    parent_layers[cname] = list(use_layers)
                    needs_layer = True
                else:
                    inter = [ly for ly in use_layers if ly in have]
                    if inter:
                        parent_layers[cname] = inter
                        needs_layer = set(inter) != set(have)
                    else:
                        if conflicts is not None:
                            conflicts.append({"net": nname, "class": cname, "existing_layers": have,
                                              "requested_layers": list(use_layers),
                                              "resolution": "override" if on_layer_conflict == "override" else "kept_existing"})
                        if on_layer_conflict == "override":
                            parent_layers[cname] = list(use_layers)
                            needs_layer = True
                        else:
                            parent_layers[cname] = None
                            layer_unmet.add(nname)
            needs_width = False
            if min_width_val is not None:
                wm = re.search(r"\(width\s+([0-9.]+)\)", cbody)
                cur_w = float(wm.group(1)) if wm else 0.0
                needs_width = (cur_w + 1e-6 < min_width_val)
            if needs_layer or needs_width:
                parent_to_nets.setdefault(cname, []).append(nname)
            elif nname not in layer_unmet:
                already_met.append(nname)
            break

    if not parent_to_nets:
        return dsn, sorted(set(already_met))

    def _transform_tail(tail: str, layers: list[str] | None) -> str:
        out = tail
        use_layer_clause = f"(use_layer {' '.join(_token(ly) for ly in layers)})" if layers else ""
        if use_layer_clause and "(use_layer" in out:
            out = re.sub(r"\(use_layer\s+[^()]*\)", lambda _m: use_layer_clause, out, count=1)
        elif use_layer_clause:
            c_idx = out.find("(circuit")
            if c_idx >= 0:
                c_end = _sexp_end(out, c_idx)
                if c_end > c_idx:
                    c_body = out[c_idx:c_end]
                    new_c = c_body[:-1].rstrip() + f"\n        {use_layer_clause}\n      )"
                    out = out[:c_idx] + new_c + out[c_end:]
            else:
                r_idx = out.find("(rule")
                if r_idx >= 0:
                    out = out[:r_idx] + f"(circuit\n        {use_layer_clause}\n      )\n      " + out[r_idx:]
                else:
                    out = out[:-1].rstrip() + f"\n      (circuit\n        {use_layer_clause}\n      )\n    )"
        if min_width_val is not None:
            wm = re.search(r"\(width\s+([0-9.]+)\)", out)
            if wm:
                if float(wm.group(1)) + 1e-6 < min_width_val:
                    out = out[:wm.start()] + f"(width {_num(min_width_val)})" + out[wm.end():]
            elif "(rule" in out:
                out = out.replace("(rule", f"(rule (width {_num(min_width_val)})", 1)
            else:
                out = out[:-1].rstrip() + f"\n      (rule (width {_num(min_width_val)}))\n    )"
        return out

    applied: list[str] = []
    cloned_classes: list[str] = []
    parent_to_sub: dict[str, str] = {}

    for cname in sorted(parent_to_nets, key=lambda c: cls_blocks[c][0], reverse=True):
        s, e, cbody = cls_blocks[cname]
        move_nets = parent_to_nets[cname]
        sub_idx = _find_unquoted_open(cbody, 1)
        hdr = cbody[:sub_idx] if sub_idx > 0 else cbody[:-1]
        tail = cbody[sub_idx:] if sub_idx > 0 else ")"

        new_hdr = hdr
        for nname in move_nets:
            for tok in (_token(nname), _quote(nname)):
                new_hdr = re.sub(r"(\s+)" + re.escape(tok) + r"(?=$|\s|\))", "", new_hdr, count=1)

        cname_tok = re.match(r'\(class\s+(?:"[^"]+"|[^\s()]+)', new_hdr)
        rem_hdr = new_hdr[cname_tok.end():].strip() if cname_tok else ""
        updated_tail = _transform_tail(tail, parent_layers.get(cname))

        if not rem_hdr:
            net_block = net_block[:s] + hdr + updated_tail + net_block[e:]
            applied.extend(move_nets)
        else:
            sub_name = f"{cname}__{suffix}"
            while sub_name in cls_blocks or sub_name in parent_to_sub.values():
                sub_name = f"{sub_name}_x"
            parent_to_sub[cname] = sub_name
            moved_tokens = " ".join(_token(n) for n in move_nets)
            new_sub = f"    (class {_token(sub_name)} {moved_tokens}\n      {updated_tail.lstrip()}"
            net_block = net_block[:s] + new_hdr.rstrip() + "\n      " + tail.lstrip() + net_block[e:]
            cloned_classes.append(new_sub)
            applied.extend(move_nets)

    extra_cc: list[str] = []
    if parent_to_sub:
        cc_pat = re.compile(r"\(class_class\s+")
        seen_cc: set[tuple[str, str, str]] = set()
        pos = 0
        while True:
            m = cc_pat.search(net_block, pos)
            if m is None:
                break
            cend = _sexp_end(net_block, m.start())
            if cend < 0:
                break
            cc_body = net_block[m.start():cend]
            r_idx = _find_unquoted_open(cc_body, 1)
            cc_hdr = cc_body[:r_idx] if r_idx > 0 else cc_body[:-1]
            cc_tail = cc_body[r_idx:] if r_idx > 0 else ")"
            toks = re.findall(r'"[^"]+"|[^\s()]+', cc_hdr)
            if len(toks) >= 4:
                rule_id = toks[1].strip('"')
                members = [t.strip('"') for t in toks[2:]]
                # Pair each split parent's subclass strictly against DISTINCT other members
                # (never self-pair sub with sub unless the original rule was explicitly self-paired).
                orig_self_paired = len(members) >= 2 and len(set(members)) == 1
                unique_members = list(dict.fromkeys(members))
                for idx_a, ma in enumerate(unique_members):
                    if ma not in parent_to_sub:
                        continue
                    sub_a = parent_to_sub[ma]
                    if orig_self_paired:
                        for target in (ma, sub_a):
                            pair = tuple(sorted((sub_a, target)))
                            key = (pair[0], pair[1], cc_tail.strip())
                            if key not in seen_cc:
                                seen_cc.add(key)
                                extra_cc.append(
                                    f"    (class_class {_token(f'{rule_id}_{pair[0]}_{pair[1]}')} "
                                    f"{_token(pair[0])} {_token(pair[1])}\n      {cc_tail.lstrip()}"
                                )
                        continue
                    for idx_b, mb in enumerate(unique_members):
                        if idx_b == idx_a:
                            continue
                        targets = [mb]
                        if mb in parent_to_sub:
                            targets.append(parent_to_sub[mb])
                        for tb in targets:
                            if tb == sub_a:
                                continue
                            pair = tuple(sorted((sub_a, tb)))
                            key = (pair[0], pair[1], cc_tail.strip())
                            if key not in seen_cc:
                                seen_cc.add(key)
                                extra_cc.append(
                                    f"    (class_class {_token(f'{rule_id}_{pair[0]}_{pair[1]}')} "
                                    f"{_token(pair[0])} {_token(pair[1])}\n      {cc_tail.lstrip()}"
                                )
            pos = cend

        # Preserve parent's own intra-class clearance between parent and derived subclass.
        for parent, sub in parent_to_sub.items():
            pbody = cls_blocks[parent][2]
            cm = re.search(r"\(clearance\s+([0-9.]+)\)", pbody)
            if cm:
                clr_tail = f"(rule (clearance {cm.group(1)}))\n    )"
                pair = tuple(sorted((parent, sub)))
                key = (pair[0], pair[1], clr_tail.strip())
                if key not in seen_cc:
                    seen_cc.add(key)
                    extra_cc.append(
                        f"    (class_class {_token(f'intra_{suffix}_{parent}_{sub}')} "
                        f"{_token(parent)} {_token(sub)}\n      {clr_tail}"
                    )

    if cloned_classes or extra_cc:
        insert_blob = "\n".join(cloned_classes + extra_cc)
        net_block = net_block[:-1].rstrip() + "\n" + insert_blob + "\n  )"

    return dsn[:net_start] + net_block + dsn[net_end:], sorted((set(applied) | set(already_met)) - layer_unmet)


def restrict_power_hv_outer_layers(
    dsn: str,
    board: Board,
    intent: dict | None = None,
) -> tuple[str, list[str]]:
    """Keep mains AC, primary HV power loops, and high-dV/dt switch nodes on outer copper layers.

    On >=4-layer boards, standard fabrication puts 1oz/2oz copper on outer layers (F.Cu, B.Cu)
    with ~2x IPC-2152 thermal/fusing capacity vs 0.5oz inner copper (In1.Cu..In(N-2).Cu), and
    Power Integrations AN-70/AN-82 + TI TIDA/PMP guidelines keep high-dV/dt switch nodes
    (FLY_DRAIN, SW, RCD_CLAMP) compact on outer layers to prevent via inductance and inner
    capacitive EMI coupling.

    Safety parity guards:
    - Never restricts nets that have an inner-layer plane zone (e.g., board GND planes).
    - Never restricts low-current HV sensing/feedback nets (V_SENSE, FLY_V, FLY_FB).
    - Never restricts a net whose SMD pads or locked copper lie off outer layers.
    - Emits ``(circuit (use_layer F.Cu B.Cu))`` inside ``(class ...)`` where Freerouting enforces it.
    """
    ordered = [cl for cl in sorted(board.copper_layers, key=lambda c: c.index)]
    if len(ordered) < 4:
        return dsn, []

    from ..eval.emc_safety import hv_power_and_switch_nets
    from ..ir import plane_zone_layers
    from .hv_mains import infer_high_current_nets

    by_canon = {cl.name: cl.canonical for cl in ordered}
    name_by_canon = {cl.canonical: cl.name for cl in ordered}
    outer_canons = [ordered[0].canonical, ordered[-1].canonical]
    outer_set = set(outer_canons)

    planes = plane_zone_layers(board)
    inner_plane_nets: set[str] = set()
    for z in board.zones:
        znet = z.get("net") or ""
        if not znet:
            continue
        z_canons = {by_canon.get(n, n) for n in z.get("layers", ())}
        if (z.get("uuid") in planes or z.get("filled") or z.get("fill_fraction", 0.0) > 0.3) and (z_canons - outer_set):
            inner_plane_nets.add(znet)

    groups = hv_power_and_switch_nets(board, intent)
    hc_nets = set(infer_high_current_nets(board, intent))
    waived_hv_nets: set[str] = set()
    if intent:
        from ..intent import model as _intent_model

        for c in intent.get("waivers") or ():
            if _intent_model.is_valid_waiver_claim(c) and c["value"]["rule"] == "hv_power_on_inner_layer":
                tgt = c["value"]["target"]
                if tgt == "*":
                    waived_hv_nets |= groups["hv_power"]
                else:
                    waived_hv_nets.add(tgt)
    candidates = (((groups["hv_power"] | hc_nets) - waived_hv_nets) | groups["switch_nodes"]) - inner_plane_nets
    if not candidates:
        return dsn, []

    eligible: set[str] = set()
    for nname in sorted(candidates):
        ok = True
        for fp in board.footprints:
            for pad in fp.pads:
                if pad.net != nname or pad.kind != "smd":
                    continue
                plyrs = {by_canon.get(lyr, lyr) for lyr in pad.layers}
                if not (plyrs <= outer_set):
                    ok = False
                    break
            if not ok:
                break
        if ok and board.routing:
            for trk in board.routing.get("tracks", ()):
                if trk.get("locked") and trk.get("net") == nname:
                    tlyr = by_canon.get(trk.get("layer", ""), trk.get("layer", ""))
                    if tlyr not in outer_set:
                        ok = False
                        break
        if ok:
            eligible.add(nname)
    if not eligible:
        return dsn, []

    outer_names = [name_by_canon.get(c, c) for c in outer_canons]
    return _apply_class_net_constraints(dsn, eligible, suffix="outer", use_layers=outer_names)


def isolate_net_in_class(
    dsn: str,
    net_name: str,
    *,
    suffix: str = "net",
) -> tuple[str, str | None]:
    """Ensure ``net_name`` resides in its own dedicated Specctra DSN ``(class ...)``.

    If ``net_name`` is already the sole net in its class, returns that class name unchanged.
    Otherwise splits ``net_name`` into a derived class ``<parent>__<suffix>``, cloning every
    ``(class_class ...)`` rule referencing ``<parent>`` strictly against distinct other classes
    plus preserving ``<parent>``'s intra-class clearance.
    """
    net_start = dsn.find("(network")
    if net_start < 0:
        return dsn, None
    net_end = _sexp_end(dsn, net_start)
    if net_end < 0:
        return dsn, None
    net_block = dsn[net_start:net_end]

    cls_pat = re.compile(r'\(class\s+("[^"]+"|[^\s()]+)')
    ntok_raw = _token(net_name)
    ntok_q = _quote(net_name)
    pos = 0
    existing_names: set[str] = set()
    found: tuple[str, int, int, str, str, str] | None = None
    while True:
        m = cls_pat.search(net_block, pos)
        if m is None:
            break
        cend = _sexp_end(net_block, m.start())
        if cend < 0:
            break
        cname = m.group(1).strip('"')
        existing_names.add(cname)
        cbody = net_block[m.start():cend]
        sub_idx = cbody.find("(", 1)
        hdr = cbody[:sub_idx] if sub_idx > 0 else cbody[:-1]
        tail = cbody[sub_idx:] if sub_idx > 0 else ")"
        if found is None and (
            re.search(r"(?:^|\s)" + re.escape(ntok_raw) + r"(?=$|\s|\))", hdr)
            or (ntok_q != ntok_raw and re.search(r"(?:^|\s)" + re.escape(ntok_q) + r"(?=$|\s|\))", hdr))
        ):
            found = (cname, m.start(), cend, cbody, hdr, tail)
        pos = cend

    if found is None:
        return dsn, None
    cname, s, e, cbody, hdr, tail = found
    new_hdr = hdr
    for tok in (ntok_raw, ntok_q):
        new_hdr = re.sub(r"(\s+)" + re.escape(tok) + r"(?=$|\s|\))", "", new_hdr, count=1)
    cname_tok = re.match(r'\(class\s+(?:"[^"]+"|[^\s()]+)', new_hdr)
    rem_hdr = new_hdr[cname_tok.end():].strip() if cname_tok else ""
    if not rem_hdr:
        return dsn, cname

    slug = re.sub(r"[^A-Za-z0-9_]+", "_", net_name).strip("_")[-24:] or "n"
    sub_name = f"{cname}__{suffix}_{slug}"
    while sub_name in existing_names:
        sub_name = f"{sub_name}_x"
    new_sub = f"    (class {_token(sub_name)} {_token(net_name)}\n      {tail.lstrip()}"
    net_block = net_block[:s] + new_hdr.rstrip() + "\n      " + tail.lstrip() + net_block[e:]

    extra_cc: list[str] = []
    seen_cc: set[tuple[str, str, str]] = set()
    cc_pat = re.compile(r"\(class_class\s+")
    pos = 0
    while True:
        m = cc_pat.search(net_block, pos)
        if m is None:
            break
        cend = _sexp_end(net_block, m.start())
        if cend < 0:
            break
        cc_body = net_block[m.start():cend]
        r_idx = cc_body.find("(rule")
        cc_hdr = cc_body[:r_idx] if r_idx > 0 else cc_body[:-1]
        cc_tail = cc_body[r_idx:] if r_idx > 0 else ")"
        toks = re.findall(r'"[^"]+"|[^\s()]+', cc_hdr)
        if len(toks) >= 4:
            rule_id = toks[1].strip('"')
            members = [t.strip('"') for t in toks[2:]]
            if cname in members:
                orig_self = len(members) >= 2 and len(set(members)) == 1
                others = [cname, sub_name] if orig_self else [mb for mb in dict.fromkeys(members) if mb != cname]
                for ob in others:
                    pair = tuple(sorted((sub_name, ob)))
                    key = (pair[0], pair[1], cc_tail.strip())
                    if key not in seen_cc:
                        seen_cc.add(key)
                        extra_cc.append(
                            f"    (class_class {_token(f'{rule_id}_{pair[0]}_{pair[1]}')} "
                            f"{_token(pair[0])} {_token(pair[1])}\n      {cc_tail.lstrip()}"
                        )
        pos = cend

    cm = re.search(r"\(clearance\s+([0-9.]+)\)", cbody)
    if cm:
        clr_tail = f"(rule (clearance {cm.group(1)}))\n    )"
        pair = tuple(sorted((cname, sub_name)))
        key = (pair[0], pair[1], clr_tail.strip())
        if key not in seen_cc:
            seen_cc.add(key)
            extra_cc.append(
                f"    (class_class {_token(f'intra_{suffix}_{cname}_{sub_name}')} "
                f"{_token(cname)} {_token(sub_name)}\n      {clr_tail}"
            )

    net_block = net_block[:-1].rstrip() + "\n" + "\n".join([new_sub, *extra_cc]) + "\n  )"
    return dsn[:net_start] + net_block + dsn[net_end:], sub_name


def enforce_mains_trace_width_floor(
    dsn: str,
    board: Board,
    intent: dict | None = None,
    *,
    min_width_mm: float = 1.0,
) -> tuple[str, list[str]]:
    """Ensure eligible AC mains / pre-fuse nets route at >= ``min_width_mm`` (SMD-pad-safe) in DSN.

    Per IEC 61010-1 / UL 61010-1 / IEC 61000-4-5 / IPC-2152, mains AC and pre-fuse traces must
    have higher I^2*t fusing capacity than the physical fuse. To avoid pad overhang and clearance
    neck-down on compact SMD bridge rectifiers (e.g. 1.0x0.8 mm pads at 2.54 mm pitch), each net's
    target width is capped to ``min(min_width_mm, narrowest_smd_pad_dim)`` (rounded to 0.05 mm),
    skipping only nets whose narrowest SMD pad is < 0.60 mm.
    """
    if min_width_mm <= 0.0:
        return dsn, []
    unit = _UNIT.search(dsn)
    if unit is None or unit.group(1) not in _SCALE:
        return dsn, []
    scale = _SCALE[unit.group(1)]

    from ..eval.emc_safety import hv_power_and_switch_nets

    mains_nets = hv_power_and_switch_nets(board, intent)["mains_ac"]
    if not mains_nets:
        return dsn, []

    buckets: dict[float, set[str]] = {}
    for nname in sorted(mains_nets):
        smd_min = min_width_mm
        for fp in board.footprints:
            for pad in fp.pads:
                if pad.net != nname or pad.kind != "smd":
                    continue
                smd_min = min(smd_min, float(pad.size[0]), float(pad.size[1]))
        if smd_min < 0.60:
            continue
        eff_w = round(min(min_width_mm, smd_min) * 20.0) / 20.0  # 0.05 mm steps (e.g. 1.00 or 0.80 mm)
        buckets.setdefault(eff_w, set()).add(nname)

    if not buckets:
        return dsn, []

    applied_all: list[str] = []
    for eff_w in sorted(buckets, reverse=True):
        suf = f"mains_{round(eff_w * 1000)}"
        dsn, applied = _apply_class_net_constraints(
            dsn,
            buckets[eff_w],
            suffix=suf,
            min_width_val=eff_w * scale,
        )
        applied_all.extend(applied)
    return dsn, sorted(set(applied_all))


def enforce_tvs_and_power_width_floor(
    dsn: str,
    board: Board,
    intent: dict | None = None,
    *,
    tvs_min_width_mm: float = 0.80,
    power_min_width_mm: float = 0.50,
) -> tuple[str, list[str]]:
    """Ensure surge TVS connector nets (>= 0.80 mm) and non-plane bulk DC power nets (>= 0.50 mm)
    route wide enough in Specctra DSN while respecting narrowest SMD pad widths.

    Skips mains AC nets (already governed by ``enforce_mains_trace_width_floor``), nets already
    poured as copper planes, and fine-pitch nets whose narrowest SMD pad is below the safe floor
    (< 0.40 mm for TVS surge, < 0.35 mm for DC bulk power) so zero DRC pad-overhang regressions occur.
    """
    if tvs_min_width_mm <= 0.0 and power_min_width_mm <= 0.0:
        return dsn, []
    unit = _UNIT.search(dsn)
    if unit is None or unit.group(1) not in _SCALE:
        return dsn, []
    scale = _SCALE[unit.group(1)]

    from ..eval.emc_safety import (
        hv_power_and_switch_nets,
        surge_tvs_and_bulk_power_nets,
    )
    from ..ir import plane_zone_layers

    mains_nets = hv_power_and_switch_nets(board, intent)["mains_ac"]
    groups = surge_tvs_and_bulk_power_nets(board, intent)
    plane_nets = {z.get("net") for z in board.zones if z.get("net") and (z.get("filled") or z.get("fill_geometry"))}
    for nname in plane_zone_layers(board):
        plane_nets.add(nname)

    def _narrowest_smd_pad(nname: str, default_mm: float) -> float:
        smd_min = default_mm
        for fp in board.footprints:
            for pad in fp.pads:
                if pad.net != nname or pad.kind != "smd":
                    continue
                smd_min = min(smd_min, float(pad.size[0]), float(pad.size[1]))
        return smd_min

    buckets: dict[tuple[str, float], set[str]] = {}
    if tvs_min_width_mm > 0.0:
        for nname in sorted(groups["tvs_surge"] - mains_nets):
            # Only apply net-wide surge width when the net does not also branch directly
            # into fine-pitch protected IC pins (which need narrower post-TVS branches).
            net_fps = [fp for fp in board.footprints if nname in fp.nets]
            has_fine_downstream_ic = any(
                fp.prefix in ("U", "IC") and len(fp.pads) >= 8
                for fp in net_fps
            )
            if has_fine_downstream_ic:
                continue
            smd_min = _narrowest_smd_pad(nname, tvs_min_width_mm)
            if smd_min < 0.40:
                continue
            eff_w = round(min(tvs_min_width_mm, smd_min) * 20.0) / 20.0
            buckets.setdefault(("tvs", eff_w), set()).add(nname)

    if power_min_width_mm > 0.0:
        already = groups["tvs_surge"] | mains_nets | plane_nets
        for nname in sorted(groups["bulk_power"] - already):
            smd_min = _narrowest_smd_pad(nname, power_min_width_mm)
            if smd_min < 0.35:
                continue
            eff_w = round(min(power_min_width_mm, smd_min) * 20.0) / 20.0
            buckets.setdefault(("pwr", eff_w), set()).add(nname)

    if not buckets:
        return dsn, []

    applied_all: list[str] = []
    for (tag, eff_w), net_set in sorted(buckets.items(), key=lambda kv: (-kv[0][1], kv[0][0])):
        suf = f"{tag}_{round(eff_w * 1000)}"
        dsn, applied = _apply_class_net_constraints(
            dsn,
            net_set,
            suffix=suf,
            min_width_val=eff_w * scale,
        )
        applied_all.extend(applied)
    return dsn, sorted(set(applied_all))


def apply_intent_net_layer_rules(
    dsn: str,
    board: Board,
    intent: dict | None = None,
    *,
    report: dict | None = None,
) -> tuple[str, list[str]]:
    """Enforce validated ``intent['net_layer_rules']`` at DSN ``(class ...)`` scope.

    Runs after the engine's own layer passes (fast-net lock, HV outer layers). A hard user rule
    intersects with an engine restriction and overrides it when the two do not overlap. Never
    unlocks a net off its SMD pads or lowers width below existing board/mains rules.

    ``report`` (optional) receives ``requested`` (hard rules seen), ``applied``, ``skipped`` (with
    reason) and ``conflicts``, so the caller can put every outcome in the run report.
    """
    rep = report if report is not None else {}
    rep.setdefault("requested", [])
    rep.setdefault("skipped", [])
    rep.setdefault("conflicts", [])
    if not intent or not intent.get("net_layer_rules"):
        rep["applied"] = []
        return dsn, []
    from ..intent import model as _intent_model

    ordered = [cl for cl in sorted(board.copper_layers, key=lambda c: c.index)]
    by_canon = {cl.name: cl.canonical for cl in ordered}
    name_by_canon = {cl.canonical: cl.name for cl in ordered}
    unit = _UNIT.search(dsn)
    scale = _SCALE.get(unit.group(1), 1000.0) if unit else 1000.0

    applied_all: list[str] = []
    for idx, c in enumerate(intent.get("net_layer_rules") or ()):
        if not _intent_model.is_hard(c):
            continue
        val = c.get("value") or {}
        nname = str(val.get("net") or "")
        raw_layers = list(val.get("allowed_layers") or ())
        if not nname or not raw_layers:
            continue
        rep["requested"].append(nname)
        allowed_canons = {by_canon.get(lyr, lyr) for lyr in raw_layers if lyr in by_canon or lyr in name_by_canon}
        if not allowed_canons:
            rep["skipped"].append({"net": nname, "reason": "no allowed layer exists on this board"})
            continue
        # Safety check: never lock off any SMD pad of this net
        ok = True
        for fp in board.footprints:
            for pad in fp.pads:
                if pad.net == nname and pad.kind == "smd" and not ({by_canon.get(lyr, lyr) for lyr in pad.layers} <= allowed_canons):
                    ok = False
                    break
            if not ok:
                break
        if not ok:
            rep["skipped"].append({"net": nname, "reason": "allowed_layers exclude an SMD pad of the net"})
            continue
        ordered_names = [name_by_canon[cl.canonical] for cl in ordered if cl.canonical in allowed_canons]
        mw = val.get("min_width_mm")
        min_w_val = (float(mw) * scale) if mw is not None else None
        dsn, applied = _apply_class_net_constraints(
            dsn,
            {nname},
            suffix=f"nlr_{idx}",
            use_layers=ordered_names,
            min_width_val=min_w_val,
            on_layer_conflict="override",
            conflicts=rep["conflicts"],
        )
        if nname not in applied:
            rep["skipped"].append({"net": nname, "reason": "net not found in any DSN class"})
        applied_all.extend(applied)
    rep["applied"] = sorted(set(applied_all))
    return dsn, rep["applied"]

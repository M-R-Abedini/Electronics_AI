# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 George Saliba <george.saliba@salitronic.com>
"""Emit a KiCad board (.kicad_pcb) from a normalized parts+nets model.

The PCB side of design-execution (the counterpart of :mod:`kicad_schematic`):
declare the nets, then place a footprint per part -- a generated box footprint
whose pads are assigned to the right nets. The result is a valid .kicad_pcb that
opens in pcbnew with the ratsnest ready to route. Components sit on a grid;
auto-placement/routing is a later refinement.
"""

from __future__ import annotations

import math
from typing import Any, Callable, Optional

from .kicad_symbol import _esc, _num
from .kicad_footprint import embed_footprint
from .placement_order import order_by_connectivity

_LAYERS = """\t(layers
\t\t(0 "F.Cu" signal)
\t\t(2 "B.Cu" signal)
\t\t(9 "F.Adhes" user "F.Adhesive")
\t\t(11 "B.Adhes" user "B.Adhesive")
\t\t(13 "F.Paste" user)
\t\t(15 "B.Paste" user)
\t\t(5 "F.SilkS" user "F.Silkscreen")
\t\t(7 "B.SilkS" user "B.Silkscreen")
\t\t(1 "F.Mask" user)
\t\t(3 "B.Mask" user)
\t\t(17 "Dwgs.User" user "User.Drawings")
\t\t(19 "Cmts.User" user "User.Comments")
\t\t(21 "Eco1.User" user "User.Eco1")
\t\t(23 "Eco2.User" user "User.Eco2")
\t\t(25 "Edge.Cuts" user)
\t\t(27 "Margin" user)
\t\t(31 "F.CrtYd" user "F.Courtyard")
\t\t(29 "B.CrtYd" user "B.Courtyard")
\t\t(35 "F.Fab" user)
\t\t(33 "B.Fab" user)
\t)"""


def _pad(number: str, dx: float, dy: float, net_num: int, net_name: str,
         uid: Callable[[], str]) -> str:
    net = (f'\n\t\t\t(net {net_num} "{_esc(net_name)}")' if net_num else "")
    return (
        f'\t\t(pad "{_esc(number)}" smd rect\n'
        f'\t\t\t(at {_num(dx)} {_num(dy)})\n\t\t\t(size 1 1)\n'
        f'\t\t\t(layers "F.Cu" "F.Paste" "F.Mask"){net}\n'
        f'\t\t\t(uuid "{uid()}")\n\t\t)')



# Where a new board's outline starts (top-left corner, mm) and the gap between packed parts.
_ORIGIN_MM = 20.0
_PACK_GAP_MM = 0.2  # courtyards already carry their clearance


def _part_extent(ref: str, pins: list[str], mod_texts: dict[str, str]) -> dict[str, Any]:
    """Local box / pads / pitch of one part: its real footprint, else the generated pad row."""
    from .kicad_footprint import footprint_extent

    ext = footprint_extent(mod_texts[ref]) if mod_texts.get(ref) else None
    if ext is not None:
        return ext
    half = (len(pins) - 1) / 2 * 2.54 + 0.5 + 0.25
    return {"box": (-half, -0.75, half, 0.75), "pads": len(pins), "pitch": 2.54}


def _sized_layout(ordered: list[dict[str, Any]], part_pins: dict[str, list[str]],
                  mod_texts: dict[str, str]) -> tuple[tuple[float, float, float, float] | None,
                                                      list[tuple[float, float]]]:
    """Outline sized by ``recommend`` and shelf-packed start positions inside its edge band.

    The board area comes from the parts (courtyards, fine-pitch aprons, the measured routing
    factor), not from a fixed grid pitch; parts are skyline-packed, tallest first. If they overflow the recommended height the outline grows to hold them (the placer then has a
    legal start, and inspect reports the board as tight).
    """
    from ..placer.place.sizing import EDGE_BAND_MM, PartBox, recommend

    if not ordered:
        return None, []
    exts = [_part_extent(p.get("refdes", ""), part_pins.get(p.get("refdes", ""), ["1", "2"]), mod_texts)
            for p in ordered]
    boxes = [PartBox(w=e["box"][2] - e["box"][0], h=e["box"][3] - e["box"][1], pads=e["pads"],
                     pitch=e["pitch"]) for e in exts]
    rec = recommend(boxes)
    width, height = rec["recommended_size_mm"]
    x0 = y0 = _ORIGIN_MM
    inner_w = width - 2 * EDGE_BAND_MM
    sizes = [(e["box"][2] - e["box"][0] + _PACK_GAP_MM, e["box"][3] - e["box"][1] + _PACK_GAP_MM) for e in exts]
    spots = _skyline_pack(sizes, inner_w)
    starts = [(round(x0 + EDGE_BAND_MM + sx - e["box"][0], 3), round(y0 + EDGE_BAND_MM + sy - e["box"][1], 3))
              for (sx, sy), e in zip(spots, exts)]
    used_h = max(sy + h for (_sx, sy), (_w, h) in zip(spots, sizes)) + 2 * EDGE_BAND_MM
    used_w = max(sx + w for (sx, _sy), (w, _h) in zip(spots, sizes)) + 2 * EDGE_BAND_MM
    height = max(height, math.ceil(used_h * 2 - 1e-9) / 2)
    width = max(width, math.ceil(used_w * 2 - 1e-9) / 2)  # a part wider than the strip widens the board
    return (x0, y0, x0 + width, y0 + height), starts


def _skyline_pack(sizes: list[tuple[float, float]], width: float) -> list[tuple[float, float]]:
    """Bottom-left skyline packing of ``sizes`` (w, h) into a strip ``width`` wide.

    Tallest first (connectivity order among equal heights); each part goes where its top edge is
    lowest, then leftmost. Returns each part's lower-left corner, in input order.
    """
    sky = [[0.0, 0.0, width]]  # segments: x, y, w
    out: list[tuple[float, float]] = [(0.0, 0.0)] * len(sizes)
    order = sorted(range(len(sizes)), key=lambda k: (-round(sizes[k][1], 1), -sizes[k][0], k))
    for k in order:
        w, h = sizes[k]
        best = None
        for i, (sx, _sy, _sw) in enumerate(sky):
            if sx + w > width + 1e-6 and sx > 0.0:
                break
            top, span, j = 0.0, 0.0, i
            while span < w - 1e-9 and j < len(sky):
                top = max(top, sky[j][1])
                span += sky[j][2]
                j += 1
            if span < w - 1e-9 and sx + w <= width + 1e-6:
                continue
            key = (top + h, sx)
            if best is None or key < best[0]:
                best = (key, sx, top)
        if best is None:  # wider than the strip: start a new level above everything
            sx, top = 0.0, max(seg[1] for seg in sky)
        else:
            _key, sx, top = best
        out[k] = (sx, top)
        # Raise the skyline under the part to its top edge.
        new_sky, x_end = [], sx + w
        for seg_x, seg_y, seg_w in sky:
            seg_end = seg_x + seg_w
            if seg_end <= sx + 1e-9 or seg_x >= x_end - 1e-9:
                new_sky.append([seg_x, seg_y, seg_w])
                continue
            if seg_x < sx:
                new_sky.append([seg_x, seg_y, sx - seg_x])
            if seg_end > x_end:
                new_sky.append([x_end, seg_y, seg_end - x_end])
        new_sky.append([sx, top + h, min(w, width - sx) if sx < width else w])
        new_sky.sort(key=lambda s: s[0])
        merged: list[list[float]] = []
        for seg in new_sky:
            if merged and abs(merged[-1][1] - seg[1]) < 1e-9 and abs(merged[-1][0] + merged[-1][2] - seg[0]) < 1e-6:
                merged[-1][2] += seg[2]
            else:
                merged.append(seg)
        sky = merged
    return out


def build_pcb(parts: list[dict[str, Any]], nets: list[dict[str, Any]],
              uid: Optional[Callable[[], str]] = None,
              title: str = "",
              mod_texts: Optional[dict[str, str]] = None) -> str:
    """Build a valid .kicad_pcb string with declared nets and placed footprints.

    ``parts``: ``[{refdes, value?}]``. ``nets``: ``[{name, nodes:[{refdes,pin}]}]``.
    """
    if uid is None:
        _n = [0]

        def uid() -> str:
            _n[0] += 1
            return f"00000000-0000-0000-0000-{_n[0]:012d}"

    # Number the nets (0 is the unconnected net).
    net_num: dict[str, int] = {}
    for net in nets:
        name = net.get("name", "")
        if name and name not in net_num:
            net_num[name] = len(net_num) + 1

    # Per-part ordered pins and each pin's net.
    part_pins: dict[str, list[str]] = {}
    pin_net: dict[tuple[str, str], str] = {}
    for net in nets:
        for node in net.get("nodes", []):
            ref = node.get("refdes") or node.get("reference", "")
            pin = str(node.get("pin", ""))
            pin_net[(ref, pin)] = net.get("name", "")
            part_pins.setdefault(ref, [])
            if pin not in part_pins[ref]:
                part_pins[ref].append(pin)

    lines = ["(kicad_pcb", "\t(version 20240101)",
             '\t(generator "eda-agent")', "\t(general (thickness 1.6))",
             '\t(paper "A4")']
    if title:
        lines.append(f'\t(title_block\n\t\t(title "{_esc(title)}")\n\t)')
    lines += [_LAYERS, "\t(setup)", '\t(net 0 "")']
    for name, num in net_num.items():
        lines.append(f'\t(net {num} "{_esc(name)}")')

    # Cluster connected parts so the ratsnest is shorter than a raw grid, size the outline from the
    # real parts (placer/place/sizing.py) and pack the starting positions inside it.
    ordered = order_by_connectivity(parts, nets)
    outline, starts = _sized_layout(ordered, part_pins, mod_texts or {})
    for i, p in enumerate(ordered):
        ref = p.get("refdes", "")
        pins = part_pins.get(ref, ["1", "2"])
        x, y = starts[i]
        value = p.get("value", "") or ""

        # Use the real footprint when one was resolved; else a generated box.
        mod = (mod_texts or {}).get(ref)
        if mod:
            pad_nets = {pin: pin_net.get((ref, pin), "") for pin in pins}
            embedded = embed_footprint(mod, ref, value, x, y, pad_nets,
                                       net_num, uid)
            if embedded:
                lines.append("\t" + embedded.strip())
                continue

        value = _esc(value)
        pad_lines = []
        for k, pin in enumerate(pins):
            dx = (k - (len(pins) - 1) / 2) * 2.54
            name = pin_net.get((ref, pin), "")
            pad_lines.append(_pad(pin, dx, 0, net_num.get(name, 0), name, uid))
        lines.append(
            f'\t(footprint "eda:BOX{len(pins)}"\n'
            f'\t\t(layer "F.Cu")\n\t\t(uuid "{uid()}")\n'
            f'\t\t(at {_num(x)} {_num(y)})\n'
            f'\t\t(property "Reference" "{_esc(ref)}"\n'
            f'\t\t\t(at 0 -2.5 0)\n\t\t\t(layer "F.SilkS")\n'
            f'\t\t\t(uuid "{uid()}")\n'
            '\t\t\t(effects (font (size 1 1) (thickness 0.15)))\n\t\t)\n'
            f'\t\t(property "Value" "{value}"\n'
            f'\t\t\t(at 0 2.5 0)\n\t\t\t(layer "F.Fab")\n'
            f'\t\t\t(uuid "{uid()}")\n'
            '\t\t\t(effects (font (size 1 1) (thickness 0.15)))\n\t\t)\n'
            + "\n".join(pad_lines) + "\n\t)")

    # A board outline on Edge.Cuts, sized for the parts, so the generated board is fab-ready.
    if outline is not None:
        x1, y1, x2, y2 = (_num(v) for v in outline)
        lines.append(
            f'\t(gr_rect\n\t\t(start {x1} {y1})\n\t\t(end {x2} {y2})\n'
            '\t\t(stroke (width 0.1) (type default))\n\t\t(fill no)\n'
            f'\t\t(layer "Edge.Cuts")\n\t\t(uuid "{uid()}")\n\t)')

    lines.append(")")
    return "\n".join(lines) + "\n"

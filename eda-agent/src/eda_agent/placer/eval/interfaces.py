# SPDX-License-Identifier: MIT
"""Per-interface routing outcome on the SAVED board (PR 4 of the pipeline plan).

Coverage percentages hide what broke. On the ADuM3165 isolator the engine placement left 12
connections open and the expert placement 13, which reads as "engine slightly better", yet the
engine had lost the USB pair DD+/DD- and both had eight GND2 pads off the plane. Fixing those needs
different actions, so this report names them:

* ``pairs``: every differential pair of the intent, per leg: the pads it must join, the pads KiCad
  still reports unconnected, copper length / vias / layers / widths, skew, and shorts.
* ``domains``: every power or ground net (GND1 and GND2 apart), with the pads cut off from it.
* ``domain_shorts``: two supply/ground nets joined by copper (an isolation breach).

Everything is read from the saved board after zone refill and from KiCad's own DRC of that file.
When the DRC list was truncated or a fact cannot be judged from the copper, the field is
``"unknown"`` rather than a guess.
"""

from __future__ import annotations

import json
import math
import re
from itertools import pairwise
from pathlib import Path

from ..ir import Board, is_ground_net, is_power_net

INTERFACES_VERSION = 1
_NET_RE = re.compile(r"\[([^\]]*)\]")
_PAD_RE = re.compile(r"^Pad\s+(\S+)\s+\[[^\]]*\]\s+of\s+(\S+)")


def _pairs_of(intent: dict | None) -> list[dict]:
    rows = []
    for d in (intent or {}).get("diff_pairs") or ():
        v = d.get("value", d) if isinstance(d, dict) else {}
        if v.get("positive") and v.get("negative"):
            rows.append({"positive": v["positive"], "negative": v["negative"], "kind": v.get("kind")})
    return rows


def _item_net(desc: str) -> str | None:
    m = _NET_RE.search(desc or "")
    return m.group(1) if m else None


def _item_pad(desc: str) -> str | None:
    m = _PAD_RE.match(desc or "")
    return f"{m.group(2)}.{m.group(1)}" if m else None


def _copper(board: Board, net: str) -> dict:
    length, layers, widths = 0.0, set(), set()
    for tr in (board.routing or {}).get("tracks", ()):
        if tr.get("net") != net:
            continue
        pts = tr.get("points") or ()
        length += sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in pairwise(pts))
        layers.add(tr.get("layer"))
        widths.add(round(float(tr.get("width") or 0.0), 4))
    vias = [v for v in (board.routing or {}).get("vias", ()) if v.get("net") == net]
    for v in vias:
        layers.update(v.get("layers") or ())
    return {"length_mm": round(length, 3), "vias": len(vias), "layers": sorted(x for x in layers if x),
            "track_widths_mm": sorted(widths), "has_copper": length > 0.0 or bool(vias)}


def report(board: Board, intent: dict | None, drc: dict, *, unconnected_truncated: bool = False) -> dict:
    """Interfaces and supply domains of ``board`` (the saved, refilled board) judged by ``drc`` (its DRC)."""
    pads_by_net: dict[str, list[str]] = {}
    for fp in board.footprints:
        for pad in fp.pads:
            if pad.net:
                pads_by_net.setdefault(pad.net, []).append(f"{fp.ref}.{pad.number}")
    open_pads: dict[str, set[str]] = {}
    open_items: dict[str, int] = {}
    for v in drc.get("unconnected_items", ()) or ():
        for it in v.get("items", ()):
            net = _item_net(it.get("description", ""))
            if not net:
                continue
            open_items[net] = open_items.get(net, 0) + 1
            pad = _item_pad(it.get("description", ""))
            if pad:
                open_pads.setdefault(net, set()).add(pad)
    shorts: list[tuple[str, str]] = []
    for v in drc.get("violations", ()) or ():
        if v.get("type") != "shorting_items":
            continue
        nets = sorted({n for n in (_item_net(it.get("description", "")) for it in v.get("items", ())) if n})
        if len(nets) >= 2:
            shorts.append((nets[0], nets[1]))

    def leg_status(net: str) -> str:
        if net in open_items:
            return "open"
        if unconnected_truncated:
            return "unknown"
        return "connected" if len(pads_by_net.get(net, ())) >= 2 else "unknown"

    pairs = []
    for p in _pairs_of(intent):
        legs, pair_shorts = {}, []
        for key in ("positive", "negative"):
            net = p[key]
            legs[key] = {"net": net, "status": leg_status(net), "pads": sorted(pads_by_net.get(net, ())),
                         "open_pads": sorted(open_pads.get(net, ())), "copper": _copper(board, net)}
        for a, b in shorts:
            if {a, b} & {p["positive"], p["negative"]}:
                pair_shorts.append([a, b])
        statuses = {legs[k]["status"] for k in legs}
        status = ("short" if pair_shorts else "open" if "open" in statuses
                  else "unknown" if "unknown" in statuses else "connected")
        lp, ln = legs["positive"]["copper"]["length_mm"], legs["negative"]["copper"]["length_mm"]
        pairs.append({
            "name": f"{p['positive']}/{p['negative']}", "kind": p["kind"], "status": status, "legs": legs,
            "skew_mm": round(abs(lp - ln), 3) if status == "connected" else None,
            "shorts": pair_shorts,
            # copper follows the netlist, so a swapped P/N is a schematic fact, not visible here
            "pn_swap": "unknown",
        })

    domains = []
    for net in sorted(pads_by_net):
        if not is_power_net(net):
            continue
        domains.append({"net": net, "kind": "ground" if is_ground_net(net) else "power",
                        "pads": len(pads_by_net[net]), "status": leg_status(net),
                        "open_pads": sorted(open_pads.get(net, ())), "open_items": open_items.get(net, 0)})
    domain_shorts = [{"nets": [a, b]} for a, b in shorts if is_power_net(a) and is_power_net(b)]
    return {
        "version": INTERFACES_VERSION,
        "measured_on": "saved board after zone refill + KiCad DRC of that file",
        "unconnected_truncated": bool(unconnected_truncated),
        "pairs": pairs,
        "domains": domains,
        "domain_shorts": domain_shorts,
        "summary": {
            "pairs": len(pairs),
            "pairs_connected": sum(p["status"] == "connected" for p in pairs),
            "pairs_open": sorted(p["name"] for p in pairs if p["status"] == "open"),
            "pairs_short": sorted(p["name"] for p in pairs if p["status"] == "short"),
            "domains_open": {d["net"]: len(d["open_pads"]) for d in domains if d["status"] == "open"},
            "isolation_breaches": len(domain_shorts),
        },
    }


def report_from_files(routed_pcb: str | Path, drc_json: str | Path, intent: dict | None) -> dict:
    """The same report for an existing routed board and its DRC JSON (older run folders included)."""
    from ..io.kicad import read_board

    drc = json.loads(Path(drc_json).read_text(encoding="utf-8"))
    return report(read_board(Path(routed_pcb), include_fill=True), intent, drc,
                  unconnected_truncated=len(drc.get("unconnected_items") or ()) >= 499)

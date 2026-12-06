# SPDX-License-Identifier: MIT
"""Route-failure feedback into placement (PR 5 of the pipeline plan).

After a trial route, one specific failure is picked from the saved-board ``interfaces`` report and
answered with at most ``MAX_OPTIONS`` placement changes, each tried on its own copy and routed with
the same pass budget as the base:

* **an open differential pair**: the interface-fit poses (turn / move one end so its pins face the
  other end; ``place/interface_fit.py``);
* **supply pads cut off from their net** (S6a's "no via site within 2.0 mm" on the ADuM3165
  isolator's GND2 pins): a via site is reserved next to each open pad, outward from its part, as a
  temporary footprint keepout, and the engine's own solver re-places only the parts near it (all
  others held). The keepout is removed before the board is written; the via itself is still made
  by S6a / the router.

A change is kept only through ``interface_fit.accept_fix``: the target failure shrinks, nothing that
was connected opens, no other supply net loses pads, no two supply domains are joined (an option
that "fixes" GND2 by merging it into GND1 is refused), no new DRC, and open connections do not
rise. Up to ``MAX_ROUNDS`` failures are taken in turn; if nothing helps, the input placement is
returned with the reasons. No board names, references or coordinates enter the algorithm.
"""

from __future__ import annotations

from collections.abc import Callable

from shapely.geometry import Point

from ..eval import legality
from ..ir import is_ground_net
from . import interface_fit as fit

ROUTE_REPAIR_VERSION = 1
MAX_OPTIONS = 2  # declared: placement changes tried per failure
MAX_ROUNDS = 3  # declared: failures answered per run, one after another
LOCAL_RADII_MM = (4.0, 6.5)  # declared: parts within this distance of a reserved via site may move
VIA_SITE_MARGIN_MM = 0.1  # extra room around the reserved via, on top of its clearance


def _summary(trial: dict) -> dict:
    return fit._summary(trial)


def pick_failure(trial: dict, skip: set[str] | frozenset[str] = frozenset()) -> dict | None:
    """The next failure to answer: an open pair first, then the supply net with most cut-off pads
    (grounds before rails). Failures named in ``skip`` (already tried) are passed over."""
    ifc = trial.get("interfaces") or {}
    for p in ifc.get("pairs", ()):
        if p["status"] == "open" and p["name"] not in skip:
            return {"kind": "pair", "name": p["name"]}
    doms = [d for d in ifc.get("domains", ()) if d.get("open_pads") and d["net"] not in skip]
    if not doms:
        return None
    doms.sort(key=lambda d: (not is_ground_net(d["net"]), -len(d["open_pads"]), d["net"]))
    return {"kind": "domain", "net": doms[0]["net"], "open_pads": list(doms[0]["open_pads"])}


def _netclass_via(board, net: str) -> tuple[float, float]:
    """(via diameter, clearance) of ``net``'s class, falling back to the Default class / safe values."""
    classes = {nc.name: nc for nc in board.netclasses}
    cls_name = next((n.netclass for n in board.nets if n.name == net), "Default")
    nc = classes.get(cls_name) or classes.get("Default")
    via_d = float(getattr(nc, "via_diameter", 0.0) or getattr(nc, "via_d", 0.0) or 0.6) if nc else 0.6
    clearance = float(getattr(nc, "clearance", 0.0) or 0.2) if nc else 0.2
    return via_d, clearance


def via_site(board, ref: str, pad_number: str) -> dict | None:
    """Where a tap via for this pad goes: just outside the pad, on the side away from its part body."""
    fp = board.fp(ref)
    pads = [p for p in fp.pads if p.number == pad_number]
    if not pads:
        return None
    pad = pads[0]
    px, py = fp.pad_world(pad)
    d = fit._axis((px - fp.x, py - fp.y)) if (px, py) != (fp.x, fp.y) else (1.0, 0.0)
    via_d, clearance = _netclass_via(board, pad.net or "")
    reach = max(pad.size) / 2 + clearance + via_d / 2
    x, y = px + d[0] * reach, py + d[1] * reach
    half = via_d / 2 + clearance + VIA_SITE_MARGIN_MM
    return {"ref": ref, "pad": pad_number, "net": pad.net, "x": round(x, 4), "y": round(y, 4), "half_mm": round(half, 4),
            "side": fp.side}


def _reserve(board, sites: list[dict]) -> list[str]:
    """Add temporary footprint keepouts at ``sites``; returns their ids (removed again after solving)."""
    ids = []
    for k, s in enumerate(sites):
        h, x, y = s["half_mm"], s["x"], s["y"]
        uid = f"eai_via_site_reserve_{k}"
        board.rule_areas.append({
            "uuid": uid, "name": uid, "layers": ["F.Cu" if s["side"] == "F" else "B.Cu"],
            "keepout": {"footprints": True, "tracks": False, "vias": False, "pads": False, "zones": False},
            "polygons": [[[x - h, y - h], [x + h, y - h], [x + h, y + h], [x - h, y + h]]],
        })
        ids.append(uid)
    return ids


def via_site_option(placed, info: dict, *, sites: list[dict], radius_mm: float, resolve: Callable,
                    fixed: set[str]) -> tuple[object, dict] | None:
    """Free the reserved via sites by re-placing only the movable parts within ``radius_mm`` of them."""
    owners = {s["ref"] for s in sites}
    centers = [Point(s["x"], s["y"]) for s in sites]
    movable = []
    for fp in placed.footprints:
        if fp.ref in fixed or fp.ref in owners:
            continue
        cy = legality.courtyard_polygon(fp)
        shape = cy if cy is not None and not cy.is_empty else Point(fp.x, fp.y)
        if any(shape.distance(c) <= radius_mm for c in centers):
            movable.append(fp.ref)
    if not movable:
        return None
    trial = placed.copy()
    trial.rule_areas = [dict(r) for r in trial.rule_areas]
    was_locked = {fp.ref: fp.locked for fp in trial.footprints}
    for fp in trial.footprints:
        fp.locked = fp.ref not in movable
    ids = set(_reserve(trial, sites))
    new, new_info = resolve(trial)
    for fp in new.footprints:
        fp.locked = was_locked.get(fp.ref, fp.locked)
    new.rule_areas = [r for r in new.rule_areas if r.get("uuid") not in ids]
    new_info = dict(new_info)
    new_info["fixed"] = dict(info.get("fixed") or {})
    new_info["route_repair_moved"] = sorted(r for r in movable
                                            if (new.fp(r).x, new.fp(r).y, new.fp(r).rotation)
                                            != (placed.fp(r).x, placed.fp(r).y, placed.fp(r).rotation))
    findings = [f for f in legality.check(new, fixed=set(fixed)) if not f.fixed]
    new_info["strict_violations"] = len(findings)
    return new, new_info


def _domain_options(placed, info, failure, *, resolve, fixed) -> list[tuple[str, object, dict]]:
    sites = []
    for item in failure["open_pads"]:
        ref, _, number = item.partition(".")
        if not number:
            continue
        try:
            s = via_site(placed, ref, number)
        except (KeyError, ValueError, StopIteration):
            s = None
        if s is not None:
            sites.append(s)
    out = []
    for radius in LOCAL_RADII_MM[:MAX_OPTIONS]:
        got = via_site_option(placed, info, sites=sites, radius_mm=radius, resolve=resolve, fixed=fixed)
        if got is not None and int(got[1].get("strict_violations") or 0) == 0:
            out.append((f"via_sites_r{radius:g}", got[0], got[1]))
    return out


def repair(placed, info: dict, *, intent: dict | None, resolve: Callable, route_trial: Callable,
           fixed: set[str]) -> tuple[object, dict, dict]:
    """Answer up to ``MAX_ROUNDS`` route failures with local, verified placement changes."""
    report: dict = {"version": ROUTE_REPAIR_VERSION, "status": "not_needed", "rounds": []}
    base = route_trial(placed, "repair_base")
    report["base"] = _summary(base)
    if base.get("error"):
        report.update(status="base_route_failed", reason=f"the base trial route failed: {base['error'][:200]}")
        return placed, info, report
    tried: set[str] = set()
    for _round in range(MAX_ROUNDS):
        failure = pick_failure(base, skip=tried)  # one attempt per failure, then the next one
        if failure is None:
            break
        key = failure.get("name") or failure.get("net")
        tried.add(key)
        row: dict = {"failure": {k: v for k, v in failure.items() if k != "open_pads"},
                     "open_pads": failure.get("open_pads"), "options": []}
        report["rounds"].append(row)
        if failure["kind"] == "pair":
            new, new_info, fit_rep = fit.improve(placed, info, intent=intent, resolve=resolve,
                                                 route_trial=route_trial, fixed=fixed, base=base,
                                                 targets=[failure["name"]])
            accepted_trial = fit_rep.pop("_accepted_trial", None)
            if fit_rep.get("status") == "improved" and accepted_trial is not None:
                placed, info, base = new, new_info, accepted_trial
                row["accepted"] = fit_rep["accepted"]["pose"]
                report["status"] = "improved"
            row["interface_fit"] = {k: v for k, v in fit_rep.items() if k != "feasibility"}
            continue
        options = _domain_options(placed, info, failure, resolve=resolve, fixed=fixed)
        best = None
        for name, new, new_info in options[:MAX_OPTIONS]:
            trial = route_trial(new, f"repair_{key.strip('/').replace('/', '_')}_{name}")
            ok, why = fit.accept_fix(base, trial, {"kind": "domain", "net": failure["net"]})
            row["options"].append({"option": name, "moved": new_info.get("route_repair_moved"),
                                   "result": _summary(trial), "accepted": ok, "reasons": why})
            if ok:
                dom = {d["net"]: d for d in (trial.get("interfaces") or {}).get("domains", ())}
                score = (len((dom.get(failure["net"]) or {}).get("open_pads", ())),
                         int((trial.get("metrics") or {}).get("unrouted") or 0))
                if best is None or score < best[0]:
                    best = (score, new, new_info, trial, name)
        if not options:
            row["reason"] = "no movable part near the cut-off pads (or no legal re-placement)"
        if best is not None:
            _score, placed, info, base, name = best
            row["accepted"] = name
            report["status"] = "improved"
    remaining = pick_failure(base)
    report["final"] = _summary(base)
    if remaining is not None:
        report["remaining"] = {k: v for k, v in remaining.items() if k != "open_pads"}
        if report["status"] != "improved":
            report["status"] = "no_improvement"
    return placed, info, report

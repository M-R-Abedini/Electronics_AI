# SPDX-License-Identifier: MIT
"""Interface-aware placement (PR 2 of the pipeline plan): place for a pair that can actually route.

The cost function already weights sensitive nets, but on the ADuM3165 isolator that was not enough:
the engine put the USB hub U6 about 16 mm from the isolator U3, facing away, and the DD+/DD- pair
stayed open, while the designer's placement (pins facing, ~4 mm apart) routes it. A designer fixes
this by turning and moving the part and checking that the pair can leave its pins and reach the
other end. This stage does the same, generically:

1. **Feasibility** of every differential pair of the intent on the placement, using the pair
   router itself (no copper yet) as the escape-and-reach oracle.
2. For a pair that is infeasible **and** left open by a real trial route: **candidate poses** for each
   movable end, at every legal rotation whose pair pins face the other end, at a few distances and
   tangential offsets. Poses come from pad geometry only (no board names, references or coordinates).
3. The engine's own solver **re-places the rest** of the board with both pair ends held.
4. Survivors (legal, target pair feasible) are **routed for real** with the same route chain and pass
   budget as the base placement, and judged on the saved board (``eval.interfaces``).

A candidate is accepted only if the target pair is connected, no pair or supply domain that was
connected in the base result is lost, there is no new DRC and no isolation breach, and the total
open connections do not rise. Otherwise the base placement is returned with the reasons.
"""

from __future__ import annotations

import copy
import itertools
import math
from collections.abc import Callable
from pathlib import Path

from shapely.ops import unary_union

from ..eval import legality
from ..route import pairs

INTERFACE_FIT_VERSION = 1
GAP_MM = (2.5, 4.0, 6.0)  # declared: distance between the two pair-pin midpoints, facing each other
SHIFT_MM = (0.0, -1.5, 1.5)  # declared: tangential offsets along the anchor's pin row
FACING_DOT = -0.7  # mover pins count as facing the anchor when their outward normals are opposed
MAX_TARGET_PAIRS = 2  # bounded work per run
MAX_RESOLVES = 24  # candidate poses re-placed per target pair (both ends, interleaved)
MAX_ROUTED = 6  # best pre-screened candidates routed for real per target pair (the real arbiter)
TRIAL_PASSES = 5  # equal router pass budget for the base and every candidate


def _pairs_of(intent: dict | None) -> list[tuple[str, str]]:
    out = []
    for d in (intent or {}).get("diff_pairs") or ():
        v = d.get("value", d) if isinstance(d, dict) else {}
        if v.get("positive") and v.get("negative"):
            out.append((v["positive"], v["negative"]))
    return out


def pair_name(pos: str, neg: str) -> str:
    return f"{pos}/{neg}"


def pair_feasibility(board, intent: dict | None, only: set[str] | None = None) -> dict[str, dict]:
    """Can each pair leave its pins and reach its other end on this placement? (pair router, no copper)."""
    trial = board.copy()
    trial.routing = {"tracks": [], "vias": []}
    out: dict[str, dict] = {}
    for pos, neg in _pairs_of(intent):
        name = pair_name(pos, neg)
        if only is not None and name not in only:
            continue
        try:
            res = pairs.route_pair(trial, pos, neg, pairs.rule_for(trial, pos), fixed=[])
            out[name] = {"routed": res.failed is None, "failed": res.failed}
        except Exception as exc:  # noqa: BLE001  # an oracle failure is "unknown", not a crash
            out[name] = {"routed": False, "failed": f"oracle error: {type(exc).__name__}: {str(exc)[:160]}"}
    return out


def _unit(v: tuple[float, float]) -> tuple[float, float]:
    n = math.hypot(*v) or 1.0
    return v[0] / n, v[1] / n


def _axis(v: tuple[float, float]) -> tuple[float, float]:
    """Snap a direction to the nearest board axis (pins leave a package through one of its sides)."""
    return (math.copysign(1.0, v[0]), 0.0) if abs(v[0]) >= abs(v[1]) else (0.0, math.copysign(1.0, v[1]))


def _pin_frame(fp, pads) -> tuple[tuple[float, float], tuple[float, float]]:
    """(midpoint of the pair pins, outward side normal) of ``fp`` in world coordinates."""
    pts = [fp.pad_world(p) for p in pads]
    mid = (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))
    return mid, _axis((mid[0] - fp.x, mid[1] - fp.y))


def _tangent_order(points: list[tuple[float, float]], origin, tangent) -> list[float]:
    return [(p[0] - origin[0]) * tangent[0] + (p[1] - origin[1]) * tangent[1] for p in points]


def candidate_poses(board, mover_ref: str, mover_pads: dict, anchor_ref: str, anchor_pads: dict) -> list[dict]:
    """Poses of ``mover_ref`` whose pair pins face the anchor's pair pins.

    ``*_pads`` map leg ("pos"/"neg") to the Pad on that footprint. Every orthogonal rotation is tried;
    the ones whose pin side points at the anchor are kept, at ``GAP_MM`` x ``SHIFT_MM``. Poses whose
    legs would cross (P/N order mirrored along the pin row) are kept but ranked after the others.
    """
    anchor = board.fp(anchor_ref)
    a_mid, a_n = _pin_frame(anchor, [anchor_pads["pos"], anchor_pads["neg"]])
    tangent = (-a_n[1], a_n[0])
    a_order = _tangent_order([anchor.pad_world(anchor_pads["pos"]), anchor.pad_world(anchor_pads["neg"])], a_mid, tangent)
    mover = board.fp(mover_ref)
    out = []
    for rot in (0.0, 90.0, 180.0, 270.0):
        probe = copy.deepcopy(mover)
        probe.rotation, probe.x, probe.y = rot, 0.0, 0.0
        m_mid, m_n = _pin_frame(probe, [mover_pads["pos"], mover_pads["neg"]])
        if m_n[0] * a_n[0] + m_n[1] * a_n[1] > FACING_DOT:
            continue
        for gap in GAP_MM:
            for shift in SHIFT_MM:
                tx = a_mid[0] + a_n[0] * gap + tangent[0] * shift
                ty = a_mid[1] + a_n[1] * gap + tangent[1] * shift
                x, y = tx - m_mid[0], ty - m_mid[1]
                probe.x, probe.y = x, y
                m_order = _tangent_order([probe.pad_world(mover_pads["pos"]), probe.pad_world(mover_pads["neg"])],
                                         (tx, ty), tangent)
                crossed = (a_order[0] - a_order[1]) * (m_order[0] - m_order[1]) < 0
                out.append({"ref": mover_ref, "x": round(x, 4), "y": round(y, 4), "rotation": rot,
                            "gap_mm": gap, "shift_mm": shift, "crossed": crossed})
                probe.x, probe.y = 0.0, 0.0
    out.sort(key=lambda c: (c["crossed"], abs(c["shift_mm"]), c["gap_mm"]))
    return out


def _pose_fits(board, pose: dict, keep: set[str]) -> bool:
    """Cheap pre-check: the moved courtyard stays inside the outline and off the parts that stay put."""
    poly = legality.board_polygon(board)
    fp = copy.deepcopy(board.fp(pose["ref"]))
    fp.x, fp.y, fp.rotation = pose["x"], pose["y"], pose["rotation"]
    cy = legality.courtyard_polygon(fp)
    if cy is None or cy.is_empty:
        return True
    if poly is not None and not poly.buffer(1e-6).contains(cy):
        return False
    others = [legality.courtyard_polygon(o) for o in board.footprints
              if o.ref in keep and o.ref != fp.ref and o.side == fp.side]
    others = [o for o in others if o is not None and not o.is_empty]
    return not others or unary_union(others).intersection(cy).area <= 1e-3


def _routability_cost(board, intent: dict | None) -> float:
    """PathFinder routability cost of a placement (lower is easier to route), as the ranker sees it."""
    from .pipeline import _floorplan_metrics

    try:
        return float(_floorplan_metrics(board, intent or {}).get("pf_rcost") or 0.0)
    except Exception:  # noqa: BLE001  # ranking only
        return math.inf


def accept(base: dict, cand: dict, target: str) -> tuple[bool, list[str]]:
    """Is ``cand`` (a routed trial) a fix for the pair ``target`` without collateral damage vs ``base``?"""
    return accept_fix(base, cand, {"kind": "pair", "name": target})


def accept_fix(base: dict, cand: dict, target: dict) -> tuple[bool, list[str]]:
    """Generic acceptance shared by interface fit (PR 2) and route repair (PR 5).

    ``target`` is ``{"kind": "pair", "name": ...}`` (the pair must end up connected) or
    ``{"kind": "domain", "net": ...}`` (that supply net must lose open pads). In both cases nothing
    that was connected in ``base`` may open, no other supply net may gain open pads, two supply
    domains may not be joined, there may be no new DRC, and total open connections may not rise.
    """
    why: list[str] = []
    if cand.get("error"):
        return False, [f"route failed: {cand['error'][:160]}"]
    bi, ci = base.get("interfaces") or {}, cand.get("interfaces") or {}
    c_pairs = {p["name"]: p["status"] for p in ci.get("pairs", ())}
    b_pairs = {p["name"]: p["status"] for p in bi.get("pairs", ())}
    b_dom = {d["net"]: d for d in bi.get("domains", ())}
    c_dom = {d["net"]: d for d in ci.get("domains", ())}
    if target["kind"] == "pair" and c_pairs.get(target["name"]) != "connected":
        why.append(f"target {target['name']} is {c_pairs.get(target['name'], 'missing')}")
    if target["kind"] == "domain":
        net = target["net"]
        before = len((b_dom.get(net) or {}).get("open_pads", ()))
        after = len((c_dom.get(net) or {}).get("open_pads", ()))
        if after >= before:
            why.append(f"target {net} open pads {before} -> {after}")
    lost = sorted(n for n, s in b_pairs.items() if s == "connected" and c_pairs.get(n) != "connected")
    if lost:
        why.append(f"pairs lost: {lost}")
    lost_dom = sorted(n for n, d in b_dom.items() if d["status"] == "connected"
                      and (c_dom.get(n) or {}).get("status") != "connected")
    if lost_dom:
        why.append(f"supply domains opened: {lost_dom}")
    worse_dom = sorted(n for n, d in c_dom.items()
                       if len(d.get("open_pads", ())) > len((b_dom.get(n) or {}).get("open_pads", ())))
    if worse_dom:
        why.append(f"more open supply pads on: {worse_dom}")
    if (ci.get("summary") or {}).get("isolation_breaches", 0) > (bi.get("summary") or {}).get("isolation_breaches", 0):
        why.append("new isolation breach (two supply domains joined)")
    bm, cm = base.get("metrics") or {}, cand.get("metrics") or {}
    if int(cm.get("drc_router_caused") or 0) > 0:
        why.append(f"{cm.get('drc_router_caused')} router-caused DRC")
    if int(cm.get("drc_new_non_routing") or 0) > int(bm.get("drc_new_non_routing") or 0):
        why.append("new non-routing DRC")
    if cm.get("unrouted") is not None and bm.get("unrouted") is not None and int(cm["unrouted"]) > int(bm["unrouted"]):
        why.append(f"open connections rose {bm['unrouted']} -> {cm['unrouted']}")
    return not why, why


def make_route_trial(src: Path, intent: dict, strategy: dict, root: Path, *, silkscreen_policy: str = "assembly_only",
                     fab_profile: str = "ipc_standard") -> Callable:
    """A trial router for placements: the shared route chain with a fixed pass budget (equal for all)."""
    from ..route import dru as dru_mod
    from ..route.freerouting import RouterConfig
    from . import route_chain

    dru = dru_mod.extract_effective_rules(Path(src).with_suffix(".kicad_dru"))
    cfg = RouterConfig(neck_width_um=0.0, max_passes=TRIAL_PASSES)

    def trial(board, tag: str) -> dict:
        out = Path(root) / tag
        n = 1
        while out.exists():  # route_check refuses a used run directory; every trial gets a fresh one
            out = Path(root) / f"{tag}_{n}"
            n += 1
        placed = route_chain.write_placed(src, board, out / "input" / f"{Path(src).stem}.{tag}.kicad_pcb",
                                          intent=intent, silkscreen_policy=silkscreen_policy,
                                          fab_profile=fab_profile, dru_rules=dru)
        chain = route_chain.route_chain(placed, src=src, intent=intent, strategy=strategy, out_root=out,
                                        board_name=Path(src).stem, router_config=cfg, router_timeout_s=900,
                                        s6a=True, legend=None)
        rep = chain["result"] or {}
        return {"error": chain["error"], "metrics": rep.get("metrics") or {}, "interfaces": rep.get("interfaces") or {},
                "routed_board": (rep.get("artifacts") or {}).get("routed_board")}

    return trial


def _summary(trial: dict) -> dict:
    s = (trial.get("interfaces") or {}).get("summary") or {}
    m = trial.get("metrics") or {}
    return {"error": trial.get("error"), "coverage": m.get("coverage"), "unrouted": m.get("unrouted"),
            "drc_router_caused": m.get("drc_router_caused"), "drc_new_non_routing": m.get("drc_new_non_routing"),
            "pairs_connected": s.get("pairs_connected"), "pairs_open": s.get("pairs_open"),
            "domains_open": s.get("domains_open")}


def improve(placed, info: dict, *, intent: dict | None, resolve: Callable, route_trial: Callable,
            fixed: set[str], base: dict | None = None, targets: list[str] | None = None) -> tuple[object, dict, dict]:
    """Try to make every infeasible-and-open pair route by moving one of its ends (see module doc).

    ``resolve(board)`` re-runs the placement solver on a board copy and returns ``(placed, info)``;
    ``route_trial(board, tag)`` routes a placement and returns metrics + interfaces. Returns the
    (possibly new) placement, its solver info and this stage's report. ``base`` reuses an existing
    trial route of ``placed``; ``targets`` restricts the pairs worked on. When a candidate is
    accepted, its full trial is under the report key ``_accepted_trial`` (callers pop it before
    storing the report).
    """
    report: dict = {"version": INTERFACE_FIT_VERSION, "status": "not_needed", "targets": []}
    if not _pairs_of(intent):
        report["reason"] = "intent has no differential pairs"
        return placed, info, report
    # The trigger is a pair left open by a REAL trial route: the pair router alone on an empty board
    # is too optimistic (on the isolator it found DD+/DD- routable, yet other pairs' copper and the
    # routing order left it open), so it only screens candidates below.
    base = base if base is not None else route_trial(placed, "base")
    report["base"] = _summary(base)
    if base.get("error"):
        report.update(status="base_route_failed", reason=f"the base trial route failed: {base['error'][:200]}")
        return placed, info, report
    open_pairs = [p["name"] for p in (base.get("interfaces") or {}).get("pairs", ()) if p["status"] == "open"]
    report["feasibility"] = pair_feasibility(placed, intent, only=set(open_pairs)) if open_pairs else {}
    targets = [n for n in open_pairs if targets is None or n in targets][:MAX_TARGET_PAIRS]
    if not targets:
        report["reason"] = "every pair is connected on the trial-routed board"
        return placed, info, report
    report["status"] = "no_improvement"
    best = None  # (key, board, info, trial, pose, target)
    for target in targets:
        pos, neg = _split_name(target, intent)
        terms = pairs.chain(pairs.terminals(placed, pos, neg))
        row: dict = {"pair": target, "candidates": 0, "resolved": 0, "screened": 0, "routed": []}
        report["targets"].append(row)
        if len(terms) != 2:
            row["skipped"] = f"{len(terms)} terminals (only two-ended pairs are moved)"
            continue
        ends = []
        for term in terms:
            refs = {fp.ref for fp, _p in term.pads.values()}
            if len(refs) != 1:
                break
            ends.append((refs.pop(), {leg: p for leg, (_fp, p) in term.pads.items()}))
        if len(ends) != 2 or ends[0][0] == ends[1][0]:
            row["skipped"] = "pair ends are not two separate parts"
            continue
        per_end = []
        for (mover, mpads), (anchor, apads) in ((ends[0], ends[1]), (ends[1], ends[0])):
            if mover in fixed:
                continue
            keep = set(fixed) | {anchor}
            per_end.append([(p, anchor) for p in candidate_poses(placed, mover, mpads, anchor, apads)
                            if _pose_fits(placed, p, keep)])
        # interleave the two ends: moving the other end can be the better answer (a hub's other pairs
        # break when the hub moves; the isolator may move instead)
        poses = [item for group in itertools.zip_longest(*per_end) for item in group if item is not None]
        row["candidates"] = len(poses)
        screened = []
        for pose, anchor in poses[:MAX_RESOLVES]:
            trial = placed.copy()
            mover_fp = trial.fp(pose["ref"])
            mover_fp.x, mover_fp.y, mover_fp.rotation = pose["x"], pose["y"], pose["rotation"]
            was_locked = {r: trial.fp(r).locked for r in (pose["ref"], anchor)}
            for r in was_locked:
                trial.fp(r).locked = True
            try:
                new, new_info = resolve(trial)
            except Exception as exc:  # noqa: BLE001  # a failed re-placement is one rejected candidate
                row.setdefault("errors", []).append(f"{type(exc).__name__}: {str(exc)[:120]}")
                continue
            for r, locked in was_locked.items():
                new.fp(r).locked = locked
                if r not in fixed:
                    (new_info.get("fixed") or {}).pop(r, None)
            row["resolved"] += 1
            if int(new_info.get("strict_violations") or 0) > 0:
                continue
            f2 = pair_feasibility(new, intent)
            if not f2.get(target, {}).get("routed"):
                continue
            # rank by pairs that can route alone, then by the solver's own routability estimate
            screened.append(((-sum(v["routed"] for v in f2.values()), _routability_cost(new, intent), len(screened)),
                             new, new_info, pose))
        row["screened"] = len(screened)
        for _key, new, new_info, pose in sorted(screened, key=lambda s: s[0])[:MAX_ROUTED]:
            tag = f"{target.replace('/', '_').replace('+', 'P').replace('-', 'N').strip('_')}_{len(row['routed'])}"
            trial = route_trial(new, tag)
            ok, why = accept(base, trial, target)
            row["routed"].append({"pose": pose, "result": _summary(trial), "accepted": ok, "reasons": why})
            if ok:
                s = (trial.get("interfaces") or {}).get("summary") or {}
                key = (-(s.get("pairs_connected") or 0), int((trial.get("metrics") or {}).get("unrouted") or 0))
                if best is None or key < best[0]:
                    best = (key, new, new_info, trial, pose, target)
    if best is None:
        report["reason"] = "no candidate fixed a target pair without collateral damage"
        return placed, info, report
    _key, new, new_info, trial, pose, target = best
    report.update(status="improved", accepted={"pair": target, "pose": pose, "result": _summary(trial)},
                  _accepted_trial=trial)
    new_info = dict(new_info)
    new_info["interface_fit"] = {"moved": pose["ref"], "pair": target}
    return new, new_info, report


def _split_name(name: str, intent: dict | None) -> tuple[str, str]:
    for pos, neg in _pairs_of(intent):
        if pair_name(pos, neg) == name:
            return pos, neg
    raise ValueError(f"unknown pair {name}")

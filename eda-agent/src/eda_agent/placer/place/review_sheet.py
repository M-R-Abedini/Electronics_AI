# SPDX-License-Identifier: MIT
"""Read-only 1-page KiCad collaboration review sheet with Safe ECO suggestions (Milestone 3).

Inspects any placed or routed KiCad board (without modifying the board file) and synthesizes:
- Board sizing & utilization verdict (``sizing.board_sizing_report``)
- Real-copper electrical & return-path lint (``eval.lint.audit``)
- Per-interface diff-pair and power/ground domain status (``eval.interfaces.report``)
- Blocked IC perimeter fanout audit (``eval.senior_scorecard.audit_blocked_ic_fronts``)
- Top-3 prioritized, concrete Safe ECO suggestions formatted with exact copy-paste
  ``placer__place_cluster(board_path=..., refs=[...], preserve_routing="outside_cluster", route=True)``
  parameters matching ``placer/mcp.py``.
"""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from ..eval import interfaces, lint, senior_scorecard
from ..intent import infer, model
from ..io.kicad import read_board
from ..ir import Board, Footprint, is_power_net
from . import sizing

REVIEW_SHEET_VERSION = 1
CRYSTAL_MAX_DIST_MM = 10.0
BUCK_INDUCTOR_MAX_DIST_MM = 8.0
MAX_CLUSTER_REFS = 12

_EXCLUDED_ECO_ROLES = frozenset({"connector", "mechanical", "mounting_hole", "test_point", "switch"})
_EXCLUDED_ECO_PREFIXES = ("H", "MH", "HOLE", "FID", "TP")


def _is_eco_eligible(fp: Footprint, parts_meta: dict[str, Any]) -> bool:
    if fp.locked:
        return False
    if fp.prefix in _EXCLUDED_ECO_PREFIXES:
        return False
    role_v = str(((parts_meta.get(fp.ref) or {}).get("role") or {}).get("value") or "").lower()
    return role_v not in _EXCLUDED_ECO_ROLES


def _fp_distance_mm(a: Footprint, b: Footprint) -> float:
    return math.hypot(a.x - b.x, a.y - b.y)


def _index_blocks(intent: dict | None) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    """Return active intent blocks and a mapping from member ref -> full block member list."""
    blocks: list[dict[str, Any]] = []
    ref_to_block: dict[str, list[str]] = {}
    parts_meta = (intent or {}).get("parts") or {}
    for claim in (intent or {}).get("blocks") or ():
        if model.is_uncertain(claim):
            continue
        val = claim.get("value") or {}
        kind = str(val.get("kind") or "")
        members = [str(r) for r in (val.get("members") or ()) if r]
        anchor = str(val.get("anchor") or "")
        if anchor and anchor not in members:
            members = [anchor, *members]
        if len(members) < 2:
            continue
        entry = {"kind": kind, "anchor": anchor, "members": members}
        blocks.append(entry)
        # Do not bind a host MCU into a crystal cluster (moving the MCU would rip up all its routes).
        if kind == "crystal":
            anc_role = str(((parts_meta.get(anchor) or {}).get("role") or {}).get("value") or "").lower()
            if anc_role != "crystal":
                continue
        for ref in members:
            prev = ref_to_block.get(ref)
            if prev is None or len(members) < len(prev):
                ref_to_block[ref] = members
    return blocks, ref_to_block


def _expand_eco_refs(
    seed_refs: list[str],
    board: Board,
    parts_meta: dict[str, Any],
    ref_to_block: dict[str, list[str]],
    *,
    max_refs: int = MAX_CLUSTER_REFS,
) -> list[str]:
    """Expand seed refs into a clean, bounded Safe ECO cluster (non-locked, non-mechanical)."""
    by_ref = {fp.ref: fp for fp in board.footprints}
    ordered: list[str] = []
    seen: set[str] = set()

    def _add(ref: str) -> None:
        if ref in seen or ref not in by_ref:
            return
        if not _is_eco_eligible(by_ref[ref], parts_meta):
            return
        seen.add(ref)
        ordered.append(ref)

    for ref in seed_refs:
        _add(ref)
    for ref in tuple(ordered):
        for memb in ref_to_block.get(ref, ()):
            if len(ordered) >= max_refs:
                break
            _add(memb)
        if len(ordered) >= max_refs:
            break
    return ordered[:max_refs]


def _refs_for_net(board: Board, net: str, parts_meta: dict[str, Any]) -> list[str]:
    if not net:
        return []
    refs = [
        fp.ref for fp in sorted(board.footprints, key=lambda f: f.ref)
        if net in fp.nets and _is_eco_eligible(fp, parts_meta)
    ]
    return refs


def _audit_critical_distances(board: Board, intent: dict | None, blocks: list[dict[str, Any]]) -> dict[str, Any]:
    """Measure key physical placement distances: crystal->MCU and buck inductor->converter IC."""
    by_ref = {fp.ref: fp for fp in board.footprints}
    parts_meta = (intent or {}).get("parts") or {}

    crystals: list[dict[str, Any]] = []
    seen_xtal: set[tuple[str, str]] = set()
    for ref, meta in sorted(parts_meta.items()):
        role_v = str(((meta.get("role") or {}).get("value")) or "").lower()
        if role_v != "crystal" or ref not in by_ref:
            continue
        tgt = ((meta.get("target") or {}).get("value") or {}).get("ref")
        if tgt and tgt in by_ref and tgt != ref:
            dist = _fp_distance_mm(by_ref[ref], by_ref[tgt])
            seen_xtal.add((ref, tgt))
            crystals.append({
                "crystal": ref,
                "host": tgt,
                "distance_mm": round(dist, 2),
                "limit_mm": CRYSTAL_MAX_DIST_MM,
                "exceeds": dist > CRYSTAL_MAX_DIST_MM,
            })
        else:
            # Fallback: find nearest multi-pin IC sharing a non-power net with this crystal
            sig_nets = {n for n in by_ref[ref].nets if not is_power_net(n)}
            hosts = [
                fp for fp in board.footprints
                if fp.ref != ref and len(fp.pads) >= 8 and (fp.nets & sig_nets)
            ]
            if hosts:
                host = min(hosts, key=lambda fp: _fp_distance_mm(by_ref[ref], fp))
                if (ref, host.ref) not in seen_xtal:
                    dist = _fp_distance_mm(by_ref[ref], host)
                    seen_xtal.add((ref, host.ref))
                    crystals.append({
                        "crystal": ref,
                        "host": host.ref,
                        "distance_mm": round(dist, 2),
                        "limit_mm": CRYSTAL_MAX_DIST_MM,
                        "exceeds": dist > CRYSTAL_MAX_DIST_MM,
                    })

    inductors: list[dict[str, Any]] = []
    seen_ind: set[tuple[str, str]] = set()
    for blk in blocks:
        if blk["kind"] != "converter":
            continue
        conv_ref = blk["anchor"]
        if conv_ref not in by_ref:
            continue
        for memb in blk["members"]:
            if memb == conv_ref or memb not in by_ref:
                continue
            m_role = str(((parts_meta.get(memb) or {}).get("role") or {}).get("value") or "").lower()
            if m_role == "converter_inductor" or by_ref[memb].prefix == "L":
                if (memb, conv_ref) in seen_ind:
                    continue
                seen_ind.add((memb, conv_ref))
                dist = _fp_distance_mm(by_ref[memb], by_ref[conv_ref])
                inductors.append({
                    "inductor": memb,
                    "converter": conv_ref,
                    "distance_mm": round(dist, 2),
                    "limit_mm": BUCK_INDUCTOR_MAX_DIST_MM,
                    "exceeds": dist > BUCK_INDUCTOR_MAX_DIST_MM,
                    "members": list(blk["members"]),
                })
    # Also pick up standalone converter_inductor claims if not in a block
    for ref, meta in sorted(parts_meta.items()):
        role_v = str(((meta.get("role") or {}).get("value")) or "").lower()
        if role_v != "converter_inductor" or ref not in by_ref:
            continue
        tgt = ((meta.get("target") or {}).get("value") or {}).get("ref")
        if tgt and tgt in by_ref and (ref, tgt) not in seen_ind:
            seen_ind.add((ref, tgt))
            dist = _fp_distance_mm(by_ref[ref], by_ref[tgt])
            inductors.append({
                "inductor": ref,
                "converter": tgt,
                "distance_mm": round(dist, 2),
                "limit_mm": BUCK_INDUCTOR_MAX_DIST_MM,
                "exceeds": dist > BUCK_INDUCTOR_MAX_DIST_MM,
                "members": [tgt, ref],
            })

    crystals.sort(key=lambda r: (-r["distance_mm"], r["crystal"]))
    inductors.sort(key=lambda r: (-r["distance_mm"], r["inductor"]))
    return {"crystals": crystals, "buck_inductors": inductors}


def _format_mcp_call(board_path: str, refs: list[str]) -> tuple[dict[str, Any], str]:
    args = {
        "board_path": board_path,
        "refs": refs,
        "preserve_routing": "outside_cluster",
        "route": True,
    }
    preview = (
        "placer__place_cluster("
        f"board_path={json.dumps(board_path)}, "
        f"refs={json.dumps(refs)}, "
        'preserve_routing="outside_cluster", '
        "route=True)"
    )
    return {"tool": "placer__place_cluster", "arguments": args}, preview


def _extract_drc_and_route_metrics(
    route_report: dict | None,
    drc_report: dict | None,
) -> tuple[dict | None, dict[str, Any]]:
    drc_data = drc_report
    route_summary: dict[str, Any] = {}
    if not isinstance(route_report, dict):
        return drc_data, route_summary
    if drc_data is None:
        stages = route_report.get("stages") or {}
        drc_stage = stages.get("drc")
        if isinstance(drc_stage, dict):
            if "unconnected_items" in drc_stage or "violations" in drc_stage:
                drc_data = drc_stage
            elif isinstance(drc_stage.get("raw"), dict):
                drc_data = drc_stage["raw"]
    rm = route_report.get("metrics") or {}
    if isinstance(rm.get("route"), dict):
        rm = rm["route"]
    if isinstance(rm, dict):
        for key in ("coverage_pct", "unrouted", "vias", "track_length_mm", "router_stop"):
            if key in rm and rm[key] is not None:
                route_summary[key] = rm[key]
    stages = route_report.get("stages") or {}
    drc_stage = stages.get("drc") or {}
    if isinstance(drc_stage, dict):
        for key in ("router_caused", "new_non_routing", "unconnected"):
            if key in drc_stage and drc_stage[key] is not None:
                route_summary[key] = drc_stage[key]
    return drc_data, route_summary


def build_review_sheet(
    board_path: str | Path,
    *,
    board: Board | None = None,
    intent: dict | None = None,
    route_report: dict | None = None,
    drc_report: dict | None = None,
    sizing_info: dict | None = None,
    max_suggestions: int = 3,
) -> dict[str, Any]:
    """Build a read-only structured review sheet and top-N Safe ECO suggestions for *board_path*."""
    bpath = Path(board_path)
    bpath_str = str(bpath)
    if board is None:
        board = read_board(bpath, include_fill=True)
    if intent is None:
        intent = infer.draft(board)

    parts_meta = (intent or {}).get("parts") or {}
    blocks, ref_to_block = _index_blocks(intent)
    sizing_rep = sizing_info if sizing_info is not None else sizing.board_sizing_report(board)
    lint_rep = lint.audit(board, intent)
    drc_data, route_summary = _extract_drc_and_route_metrics(route_report, drc_report)
    iface_rep = (
        interfaces.report(
            board,
            intent,
            drc_data,
            unconnected_truncated=len(drc_data.get("unconnected_items") or ()) >= 499,
        )
        if isinstance(drc_data, dict)
        else None
    )
    fronts_rep = senior_scorecard.audit_blocked_ic_fronts(board)
    distances = _audit_critical_distances(board, intent, blocks)

    # Collect ranked ECO suggestion candidates: (sort_key, dedup_key, payload)
    candidates: list[tuple[tuple[int, float, str], str, dict[str, Any]]] = []
    _CRIT_LINT_PRIORITY = {
        "fb_near_sw": 0,
        "fb_under_inductor": 0,
        "prefuse_mains_trace_undersized": 1,
        "reference_split_crossing": 1,
        "tvs_surge_trace_width": 2,
        "power_rail_trace_width": 2,
        "signal_under_crystal": 2,
        "analog_thermal_proximity": 3,
        "buck_hot_loop": 4,
    }

    # 1. Critical lint findings (highest priority)
    for f in lint_rep.get("findings") or ():
        if f.get("severity") != "critical":
            continue
        rule = str(f.get("rule") or "lint_critical")
        seed_refs = list(f.get("refs") or ())
        if not seed_refs and f.get("net"):
            seed_refs = _refs_for_net(board, str(f["net"]), parts_meta)
        eco_refs = _expand_eco_refs(seed_refs, board, parts_meta, ref_to_block)
        if not eco_refs:
            continue
        sub_rank = _CRIT_LINT_PRIORITY.get(rule, 5)
        # Keep Top-3 actionable by avoiding multiple slots for the same rule on overlapping nets/ICs.
        dedup_key = f"rule:{rule}" if rule == "reference_split_crossing" else f"cluster:{','.join(sorted(eco_refs[:4]))}"
        candidates.append((
            (0, float(sub_rank), rule),
            dedup_key,
            {
                "priority": "critical",
                "category": f"lint:{rule}",
                "title": f"Resolve critical `{rule}` around {', '.join(eco_refs[:3])}",
                "evidence": str(f.get("detail") or f.get("message") or rule),
                "refs": eco_refs,
            },
        ))

    # 2. Open or shorted differential pairs
    if iface_rep:
        for pair in iface_rep.get("pairs") or ():
            if pair.get("status") not in ("open", "short"):
                continue
            seed_refs: list[str] = []
            for leg_key in ("positive", "negative"):
                leg = (pair.get("legs") or {}).get(leg_key) or {}
                for pad_id in leg.get("open_pads") or leg.get("pads") or ():
                    ref = str(pad_id).split(".", 1)[0]
                    if ref not in seed_refs:
                        seed_refs.append(ref)
            eco_refs = _expand_eco_refs(seed_refs, board, parts_meta, ref_to_block)
            if not eco_refs:
                continue
            dedup_key = f"pair:{pair['name']}"
            candidates.append((
                (1, 0.0 if pair["status"] == "short" else 1.0, str(pair["name"])),
                dedup_key,
                {
                    "priority": "critical" if pair["status"] == "short" else "high",
                    "category": "open_diff_pair",
                    "title": f"Close {pair['status']} differential pair `{pair['name']}`",
                    "evidence": (
                        f"Pair {pair['name']} status={pair['status']}; "
                        f"open pads: {pair['legs']['positive']['open_pads'] + pair['legs']['negative']['open_pads']}"
                    ),
                    "refs": eco_refs,
                },
            ))

    # 3. Buck converter inductors > 8 mm from converter IC
    for row in distances["buck_inductors"]:
        if not row["exceeds"]:
            continue
        eco_refs = _expand_eco_refs(row["members"], board, parts_meta, ref_to_block)
        if not eco_refs:
            continue
        dedup_key = f"cluster:{','.join(sorted(eco_refs[:4]))}"
        candidates.append((
            (2, -float(row["distance_mm"]), row["converter"]),
            dedup_key,
            {
                "priority": "high",
                "category": "buck_loop",
                "title": f"Tighten switching converter `{row['converter']}` / `{row['inductor']}` hot loop",
                "evidence": (
                    f"Inductor {row['inductor']} is {row['distance_mm']:.2f} mm from {row['converter']} "
                    f"(> {BUCK_INDUCTOR_MAX_DIST_MM:.1f} mm limit)"
                ),
                "refs": eco_refs,
            },
        ))

    # 4. Crystal > 10 mm from host MCU/IC
    for row in distances["crystals"]:
        if not row["exceeds"]:
            continue
        xtal_ref = row["crystal"]
        xtal_seeds = [xtal_ref] + [
            r for r, m in sorted(parts_meta.items())
            if str(((m.get("role") or {}).get("value")) or "").lower() in ("crystal_load_cap", "crystal_aux")
            and (((m.get("target") or {}).get("value") or {}).get("ref") == xtal_ref)
        ]
        eco_refs = [
            r for r in _expand_eco_refs(xtal_seeds, board, parts_meta, ref_to_block)
            if r != row["host"]
        ]
        if not eco_refs:
            continue
        dedup_key = f"xtal:{row['crystal']}"
        candidates.append((
            (3, -float(row["distance_mm"]), row["crystal"]),
            dedup_key,
            {
                "priority": "high",
                "category": "crystal_placement",
                "title": f"Move crystal cluster `{row['crystal']}` closer to host `{row['host']}`",
                "evidence": (
                    f"Crystal {row['crystal']} is {row['distance_mm']:.2f} mm from {row['host']} "
                    f"(> {CRYSTAL_MAX_DIST_MM:.1f} mm limit)"
                ),
                "refs": eco_refs,
            },
        ))

    # 5. Open power/ground domains (when interface report available)
    if iface_rep:
        for dom in sorted(
            (d for d in iface_rep.get("domains") or () if d.get("status") == "open" and d.get("open_pads")),
            key=lambda d: (-len(d["open_pads"]), d["net"]),
        ):
            seed_refs = list(dict.fromkeys(str(p).split(".", 1)[0] for p in dom["open_pads"]))
            eco_refs = _expand_eco_refs(seed_refs, board, parts_meta, ref_to_block)
            if not eco_refs:
                continue
            dedup_key = f"domain:{dom['net']}"
            candidates.append((
                (4, -float(len(dom["open_pads"])), dom["net"]),
                dedup_key,
                {
                    "priority": "medium",
                    "category": "open_power_domain",
                    "title": f"Stitch {len(dom['open_pads'])} open `{dom['net']}` pads",
                    "evidence": f"Open {dom['kind']} pads on {dom['net']}: {', '.join(dom['open_pads'][:6])}",
                    "refs": eco_refs,
                },
            ))

    # 6. Top blocked-front IC (passives blocking 0/+45/-45 deg fanout corridors)
    blocked_by_ic: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in fronts_rep.get("blocked") or ():
        blocked_by_ic[str(row["ic"])].append(row)
    for ic_ref, rows in sorted(blocked_by_ic.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        blocker_counts = Counter(b for r in rows for b in r.get("blockers") or ())
        top_blockers = [ref for ref, _cnt in blocker_counts.most_common(MAX_CLUSTER_REFS - 1)]
        eco_refs = _expand_eco_refs(top_blockers, board, parts_meta, ref_to_block)
        if not eco_refs:
            continue
        dedup_key = f"blocked:{ic_ref}"
        candidates.append((
            (5, -float(len(rows)), ic_ref),
            dedup_key,
            {
                "priority": "medium",
                "category": "blocked_ic_front",
                "title": f"Unblock {len(rows)} fanout pin(s) on `{ic_ref}`",
                "evidence": (
                    f"{len(rows)} perimeter pins on {ic_ref} have all 3 escape corridors blocked by "
                    f"{', '.join(top_blockers[:5])}"
                ),
                "refs": eco_refs,
            },
        ))

    # 7. Warning-level lint fallback if fewer than max_suggestions
    for f in lint_rep.get("findings") or ():
        if f.get("severity") != "warning":
            continue
        rule = str(f.get("rule") or "lint_warning")
        seed_refs = list(f.get("refs") or ())
        if not seed_refs and f.get("net"):
            seed_refs = _refs_for_net(board, str(f["net"]), parts_meta)
        eco_refs = _expand_eco_refs(seed_refs, board, parts_meta, ref_to_block)
        if not eco_refs:
            continue
        dedup_key = f"warn:{rule}:{','.join(sorted(eco_refs[:3]))}"
        candidates.append((
            (6, 0.0, rule),
            dedup_key,
            {
                "priority": "medium",
                "category": f"lint:{rule}",
                "title": f"Improve `{rule}` around {', '.join(eco_refs[:3])}",
                "evidence": str(f.get("detail") or f.get("message") or rule),
                "refs": eco_refs,
            },
        ))

    candidates.sort(key=lambda item: item[0])
    suggestions: list[dict[str, Any]] = []
    seen_dedup: set[str] = set()
    seen_ref_sets: set[frozenset[str]] = set()
    for _sort_key, dedup_key, payload in candidates:
        if len(suggestions) >= max_suggestions:
            break
        rset = frozenset(payload["refs"])
        if dedup_key in seen_dedup or rset in seen_ref_sets:
            continue
        seen_dedup.add(dedup_key)
        seen_ref_sets.add(rset)
        mcp_call, cmd_preview = _format_mcp_call(bpath_str, payload["refs"])
        suggestions.append({
            "rank": len(suggestions) + 1,
            **payload,
            "mcp_call": mcp_call,
            "command_preview": cmd_preview,
        })

    unrouted_count = route_summary.get("unrouted")
    if unrouted_count is None and isinstance(drc_data, dict):
        unrouted_count = len(drc_data.get("unconnected_items") or ())

    iface_summary = (iface_rep or {}).get("summary") or {}
    summary: dict[str, Any] = {
        "board_name": board.name or bpath.stem,
        "board_path": bpath_str,
        "layers": len(board.copper_layers),
        "footprints": len(board.footprints),
        "has_copper": bool(lint_rep.get("has_copper")),
        "sizing_status": sizing_rep.get("status") if sizing_rep.get("available") else None,
        "current_size_mm": sizing_rep.get("current_size_mm"),
        "recommended_size_mm": sizing_rep.get("recommended_size_mm"),
        "lint_score": lint_rep.get("score"),
        "lint_raw_score": lint_rep.get("raw_score"),
        "lint_critical": int(lint_rep.get("critical_errors") or 0),
        "lint_warnings": int(lint_rep.get("warnings") or 0),
        "route_coverage_pct": route_summary.get("coverage_pct"),
        "unrouted_count": unrouted_count,
        "router_drc_errors": route_summary.get("router_caused"),
        "pairs_connected": iface_summary.get("pairs_connected"),
        "pairs_total": iface_summary.get("pairs"),
        "domains_open": iface_summary.get("domains_open") or {},
        "isolation_breaches": iface_summary.get("isolation_breaches"),
        "blocked_ic_pins": int(fronts_rep.get("blocked_count") or 0),
    }

    return {
        "version": REVIEW_SHEET_VERSION,
        "read_only": True,
        "summary": summary,
        "sizing": sizing_rep,
        "lint": {
            "has_copper": lint_rep.get("has_copper"),
            "score": lint_rep.get("score"),
            "raw_score": lint_rep.get("raw_score"),
            "critical_errors": lint_rep.get("critical_errors"),
            "warnings": lint_rep.get("warnings"),
            "top_findings": (lint_rep.get("findings") or [])[:8],
        },
        "interfaces": iface_rep,
        "blocked_fronts": {
            "checked_pins": fronts_rep.get("checked_pins", 0),
            "blocked_count": fronts_rep.get("blocked_count", 0),
            "blocked_rate": fronts_rep.get("blocked_rate", 0.0),
        },
        "critical_distances": distances,
        "suggestions": suggestions,
    }


def build_visual_qa_gate(
    board_path: str | Path,
    *,
    board: Board | None = None,
    intent: dict | None = None,
    silk_audit: dict[str, Any] | None = None,
    lint_report: dict[str, Any] | None = None,
    route_metrics: dict[str, Any] | None = None,
    max_repairs: int = 5,
) -> dict[str, Any]:
    """Build a structured closed-loop P9 Visual QA gate with exact repair actions.

    Returned by ``placer__gallery`` so LLM clients receive explicit pass/fail status,
    categorized visual/DFM defects, and copy-paste MCP repair calls instead of stopping
    at ``DRC == 0``.
    """
    from .. import silkscreen as silk_mod

    bpath = Path(board_path)
    bpath_str = str(bpath)
    if board is None:
        board = read_board(bpath, include_fill=True)
    if intent is None:
        intent = infer.draft(board)
    sa = silk_audit if silk_audit is not None else silk_mod.audit_board(board)
    lint_rep = lint_report if lint_report is not None else lint.audit(board, intent)
    sheet = build_review_sheet(bpath, board=board, intent=intent, max_suggestions=3)

    blocking: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    repairs: list[dict[str, Any]] = []
    seen_repairs: set[str] = set()

    def _add_repair(key: str, tool: str, reason: str, arguments: dict[str, Any]) -> None:
        if key in seen_repairs:
            return
        seen_repairs.add(key)
        repairs.append({
            "tool": tool,
            "reason": reason,
            "arguments": arguments,
        })

    # 1. Routing & DRC blockers from route_metrics
    if isinstance(route_metrics, dict):
        unrouted = int(route_metrics.get("unrouted") or 0)
        drc_rc = int(route_metrics.get("drc_router_caused") or 0)
        drc_nr = int(route_metrics.get("drc_new_non_routing") or 0)
        if unrouted > 0:
            blocking.append({
                "severity": "blocking",
                "category": "routing_unrouted",
                "message": f"{unrouted} unconnected pad pair(s) remain after routing.",
            })
            _add_repair(
                "route_repair",
                "placer__place_board",
                f"Close {unrouted} unrouted connection(s) with route_repair='auto'.",
                {"board_path": bpath_str, "route": True, "s6a": True, "strategy": {"route_repair": "auto"}},
            )
        if drc_rc > 0 or drc_nr > 0:
            blocking.append({
                "severity": "blocking",
                "category": "drc_errors",
                "message": f"DRC errors present (router_caused={drc_rc}, new_non_routing={drc_nr}).",
            })
            _add_repair(
                "diagnose_drc",
                "placer__diagnose",
                "Inspect exact DRC coordinates and crops before targeted ECO repair.",
                {"run": bpath_str, "include_images": True, "include_review_sheet": True},
            )

    # 2. Silkscreen & assembly DFM blockers / serviceable legend gap
    cnt = sa.get("counts") or {}
    silk_blockers = (
        int(cnt.get("fab_outside_board") or 0)
        + int(cnt.get("fab_overlaps") or 0)
        + int(cnt.get("silk_outside_board") or 0)
        + int(cnt.get("under_body") or 0)
        + int(cnt.get("mirror_mismatches") or 0)
    )
    if silk_blockers > 0:
        blocking.append({
            "severity": "blocking",
            "category": "silkscreen_dfm",
            "message": (
                f"Silkscreen/assembly DFM errors: fab_out={cnt.get('fab_outside_board', 0)}, "
                f"fab_ovl={cnt.get('fab_overlaps', 0)}, silk_out={cnt.get('silk_outside_board', 0)}, "
                f"under_body={cnt.get('under_body', 0)}, mir_err={cnt.get('mirror_mismatches', 0)}."
            ),
        })
        _add_repair(
            "silk_clean",
            "placer__place_board",
            "Re-run silkscreen/assembly normalization cleanly.",
            {"board_path": bpath_str, "route": True, "s6a": True, "silkscreen_policy": "serviceable_fab"},
        )

    missing_uf = (sa.get("legend_coverage") or {}).get("missing_user_facing_silk_refs") or []
    if len(missing_uf) >= 2:
        warnings.append({
            "severity": "warning",
            "category": "blank_user_facing_silkscreen",
            "refs": list(missing_uf[:12]),
            "message": (
                f"{len(missing_uf)} user-facing part(s) ({', '.join(missing_uf[:6])}) have no visible "
                f"silkscreen designator (overlay_mode={sa.get('overlay_mode')}); switch to "
                f"silkscreen_policy='serviceable_fab' to keep connectors/fuses/switches/headers/TPs labeled."
            ),
        })
        _add_repair(
            "serviceable_fab",
            "placer__place_board",
            "Switch to silkscreen_policy='serviceable_fab' so connectors/fuses/headers/TPs remain labeled on silkscreen while SMDs stay on F.Fab/B.Fab.",
            {"board_path": bpath_str, "route": True, "s6a": True, "silkscreen_policy": "serviceable_fab"},
        )

    # 3. Electrical, thermal, HV, and mechanical usability lint findings (Rules 1-27)
    _ROUTING_FIX_RULES = {
        "tvs_surge_trace_width",
        "power_rail_trace_width",
        "thermal_pad_backside_cut",
        "hv_sharp_bend",
        "prefuse_mains_trace_undersized",
        "hv_power_on_inner_layer",
    }
    _PLACEMENT_FIX_RULES = {
        "hot_module_proximity",
        "connector_mating_clearance",
        "local_crowding_imbalance",
        "analog_thermal_proximity",
    }
    for f in lint_rep.get("findings") or ():
        sev = str(f.get("severity") or "info")
        if sev not in ("critical", "warning"):
            continue
        rule = str(f.get("rule") or "lint")
        entry = {
            "severity": "blocking" if sev == "critical" else "warning",
            "category": f"lint:{rule}",
            "refs": list(f.get("refs") or ()),
            "net": f.get("net"),
            "message": str(f.get("detail") or f.get("message") or rule),
        }
        if sev == "critical":
            blocking.append(entry)
        else:
            warnings.append(entry)

        if rule in _ROUTING_FIX_RULES:
            _add_repair(
                f"reroute:{rule}",
                "placer__place_board",
                f"Re-route with S6a HV miter, backside thermal keepouts, and TVS/power width floors to fix '{rule}'.",
                {"board_path": bpath_str, "route": True, "s6a": True, "silkscreen_policy": "serviceable_fab"},
            )
        elif rule in _PLACEMENT_FIX_RULES:
            frefs = list(f.get("refs") or ())
            if frefs:
                _add_repair(
                    f"cluster:{rule}:{','.join(frefs[:3])}",
                    "placer__place_cluster",
                    f"Locally re-place {frefs} with breathing margins to fix '{rule}' while preserving outside routing.",
                    {"board_path": bpath_str, "refs": frefs, "preserve_routing": "outside_cluster", "route": True},
                )
            else:
                _add_repair(
                    f"rebalance:{rule}",
                    "placer__place_board",
                    f"Re-place with utilization-aware breathing margins to relieve '{rule}'.",
                    {"board_path": bpath_str, "floorplan": True, "route": True, "s6a": True, "silkscreen_policy": "serviceable_fab"},
                )
        elif rule == "missing_mounting_holes":
            _add_repair(
                "mech_mounting_holes",
                "user_mechanical_eco",
                "Propose adding 4x M3/M4 NPTH corner mounting holes in the schematic/PCB before fabrication (requires user mechanical approval).",
                {"board_path": bpath_str, "recommended_holes": 4, "hole_size": "M3_3.2mm_NPTH"},
            )

    # Also fold top Safe ECO cluster suggestions if room remains
    for sug in sheet.get("suggestions") or ():
        mc = sug.get("mcp_call") or {}
        if mc.get("tool") and mc.get("arguments"):
            _add_repair(
                f"eco:{','.join(sug.get('refs') or ())}",
                str(mc["tool"]),
                str(sug.get("title") or "Safe ECO repair"),
                dict(mc["arguments"]),
            )

    passed = len(blocking) == 0
    clean = passed and len(warnings) == 0
    if clean:
        instruction = (
            "P9-LOOP PASSED (0 blocking, 0 warnings): complete the 8-point visual critique table "
            "on the rendered Top, Bottom, and assembly_fab PNGs before calling placer__apply."
        )
    else:
        instruction = (
            f"P9-LOOP ACTION REQUIRED ({len(blocking)} blocking, {len(warnings)} warning): "
            "complete the 8-point visual critique table, dispatch the top recommended_repairs via "
            "placer__place_cluster / placer__refine / placer__place_board (up to 3 rounds), and "
            "re-verify side-by-side with placer__gallery(include_images=True) before calling placer__apply."
        )

    return {
        "passed": passed,
        "clean": clean,
        "blocking_count": len(blocking),
        "warning_count": len(warnings),
        "defects": [*blocking, *warnings][:12],
        "recommended_repairs": repairs[:max_repairs],
        "top_eco_suggestions": (sheet.get("suggestions") or [])[:3],
        "loop_instruction": instruction,
    }


def render_markdown(sheet: dict[str, Any]) -> str:
    """Render a structured review sheet dict as a concise 1-page KiCad collaboration Markdown report."""
    s = sheet["summary"]
    lines: list[str] = [
        f"# KiCad Review Sheet: {s['board_name']}",
        "",
        (
            f"- **Board:** `{s['board_path']}` ({s['layers']}L, {s['footprints']} parts, "
            f"{'routed copper' if s['has_copper'] else 'placement only'})"
        ),
        "",
        "## Health Snapshot",
        "",
        "| Check | Status / Value |",
        "|---|---|",
    ]
    if s.get("sizing_status"):
        cur = s.get("current_size_mm")
        rec = s.get("recommended_size_mm")
        sz_txt = f"{s['sizing_status']} (current {cur[0]}×{cur[1]} mm, recommended {rec[0]}×{rec[1]} mm)" if cur and rec else str(s["sizing_status"])
    else:
        sz_txt = "n/a"
    lines.append(f"| Board Sizing | {sz_txt} |")

    if s.get("route_coverage_pct") is not None or s.get("unrouted_count") is not None:
        cov_s = f"{s['route_coverage_pct']}%" if s.get("route_coverage_pct") is not None else "n/a"
        unr_s = str(s["unrouted_count"]) if s.get("unrouted_count") is not None else "n/a"
        drc_s = str(s["router_drc_errors"]) if s.get("router_drc_errors") is not None else "n/a"
        lines.append(f"| Routing & DRC | coverage {cov_s}, unrouted {unr_s}, router DRC {drc_s} |")

    if s.get("pairs_total") is not None:
        open_dom = s.get("domains_open") or {}
        dom_s = ", ".join(f"{k}:{v}" if v else f"{k}:open" for k, v in sorted(open_dom.items())) if open_dom else "all closed"
        lines.append(
            f"| Interfaces | diff pairs {s['pairs_connected']}/{s['pairs_total']} connected; "
            f"domains open: {dom_s}; isolation breaches: {s.get('isolation_breaches', 0)} |"
        )

    lint_val = f"{s['lint_score']} (raw {s['lint_raw_score']})" if s.get("lint_score") is not None else "unrouted"
    lines.append(f"| Electrical Lint | {lint_val} ({s['lint_critical']} critical, {s['lint_warnings']} warnings) |")
    lines.append(f"| IC Fanout | {s['blocked_ic_pins']} blocked perimeter pin(s) |")

    # Key physical distances (only show if any crystals or buck inductors exist)
    dists = sheet.get("critical_distances") or {}
    dist_bullets: list[str] = []
    for c in dists.get("crystals") or ():
        flag = " **[OVER LIMIT]**" if c["exceeds"] else ""
        dist_bullets.append(f"- Crystal `{c['crystal']}` → `{c['host']}`: {c['distance_mm']:.2f} mm (limit {c['limit_mm']:.0f} mm){flag}")
    for b in dists.get("buck_inductors") or ():
        flag = " **[OVER LIMIT]**" if b["exceeds"] else ""
        dist_bullets.append(f"- Inductor `{b['inductor']}` → `{b['converter']}`: {b['distance_mm']:.2f} mm (limit {b['limit_mm']:.0f} mm){flag}")
    if dist_bullets:
        lines.extend(["", "## Critical Placement Distances", "", *dist_bullets[:6]])

    top_findings = (sheet.get("lint") or {}).get("top_findings") or []
    if top_findings:
        lines.extend(["", "## Key Lint Findings", ""])
        for f in top_findings[:6]:
            sev = str(f.get("severity") or "info").upper()
            lines.append(f"- **[{sev}]** `{f.get('rule')}`: {f.get('detail') or f.get('message') or ''}")

    suggestions = sheet.get("suggestions") or []
    lines.extend(["", f"## Top {len(suggestions)} Next Safe ECO Action(s)", ""])
    if not suggestions:
        lines.append("No blocking ECO issues detected; board is clean for final visual QA and fabrication sign-off.")
    else:
        for sug in suggestions:
            lines.extend([
                f"### {sug['rank']}. [{sug['priority'].upper()}] {sug['title']}",
                f"- **Evidence:** {sug['evidence']}",
                f"- **Cluster refs ({len(sug['refs'])}):** `{', '.join(sug['refs'])}`",
                "```python",
                sug["command_preview"],
                "```",
                "",
            ])

    lines.extend([
        "---",
        "*Read-only report: no board copper or placement was modified. Run any ECO command above to re-place only the named cluster while preserving all outside copper.*",
        "",
    ])
    return "\n".join(lines)


def write_review_sheet(
    board_path: str | Path,
    out_path: str | Path,
    **kwargs: Any,
) -> dict[str, Any]:
    """Build the 1-page review sheet for *board_path*, write Markdown to *out_path*, and return the dict."""
    sheet = build_review_sheet(board_path, **kwargs)
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_markdown(sheet), encoding="utf-8")
    sheet["markdown_path"] = str(out)
    return sheet


def _load_optional_json(path: str | None) -> dict[str, Any] | None:
    if not path:
        return None
    p = Path(path).expanduser()
    return json.loads(p.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint: ``python -m eda_agent.placer.place.review_sheet <board.kicad_pcb>``."""
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m eda_agent.placer.place.review_sheet",
        description="Build a read-only 1-page KiCad collaboration review sheet with top Safe ECO suggestions.",
    )
    parser.add_argument("board", help="Path to a .kicad_pcb file (read-only).")
    parser.add_argument("--out", help="Optional path to write the rendered Markdown review sheet.")
    parser.add_argument("--intent", help="Optional path to a design_intent.json file.")
    parser.add_argument("--route-report", help="Optional path to a route_check or place_board run_report.json.")
    parser.add_argument("--drc-report", help="Optional path to a native KiCad DRC JSON file.")
    parser.add_argument("--max-suggestions", type=int, default=3, help="Maximum Safe ECO suggestions (default: 3).")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print structured JSON to stdout.")
    args = parser.parse_args(argv)

    kwargs: dict[str, Any] = {
        "intent": _load_optional_json(args.intent),
        "route_report": _load_optional_json(args.route_report),
        "drc_report": _load_optional_json(args.drc_report),
        "max_suggestions": max(1, int(args.max_suggestions)),
    }
    if args.out:
        sheet = write_review_sheet(args.board, args.out, **kwargs)
    else:
        sheet = build_review_sheet(args.board, **kwargs)

    if args.as_json:
        print(json.dumps(sheet, indent=2, ensure_ascii=False))
    elif args.out:
        print(f"Wrote review sheet to {sheet['markdown_path']} ({len(sheet['suggestions'])} suggestion(s)).")
    else:
        print(render_markdown(sheet))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

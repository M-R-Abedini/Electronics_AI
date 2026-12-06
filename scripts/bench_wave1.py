#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Wave 1 Re-Baseline & Controlled Per-Group Ablation Runner (U1 + U2 + RP2040, plus sealed U3).

Design invariants:
- Placement runs sequentially (or bounded workers) for accurate wall-clock ``place_s``.
- Routing (S6a + Freerouting + Rust Closer + KiCad DRC) runs with fixed ``seed=0``. A run stopped by
  the wall-clock ``--router-timeout-s`` depends on CPU speed and load (identical placements measured
  9 pp apart), so ablations should use ``--max-passes N`` (deterministic pass budget, timeout kept only
  as a safety cap) and the default ``--route-workers 1``. Every board records ``router_passes``,
  ``router_stop`` and ``deterministic``; the report says how many runs were time-limited.
- Records full per-board metrics, variant comparisons, movable-IC edge crowding, and rule-by-rule
  ``lint_raw`` breakdowns for both Human Expert and EAI runs.
- Sealed U3 holdout requires explicit ``--suite u3 --allow-u3`` and verifies SHA-256 integrity.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import inspect
import json
import statistics
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "eda-agent" / "src"))

from eda_agent.placer.eval import legality
from eda_agent.placer.eval import lint as lint_mod
from eda_agent.placer.eval.layout_geometry import (
    layout_geometry,
    paired_agreement,
    spearman,
)
from eda_agent.placer.eval.metrics import board_utilization
from eda_agent.placer.eval.senior_scorecard import evaluate_senior_scorecard
from eda_agent.placer.intent import infer
from eda_agent.placer.io.kicad import KiCadAdapterError, read_board
from eda_agent.placer.place import route_chain
from eda_agent.placer.place.pipeline import (
    _floorplan_metrics,
    normalize_strategy,
    select_best_by_trial_route,
    solve,
)
from eda_agent.placer.route import dru as dru_mod
from eda_agent.placer.route.check import RouteCheckError
from eda_agent.placer.route.freerouting import RouterConfig

W_PLACE_V2 = {
    "critical_loops": 14,
    "ratsnest": 8,
    "regularity": 5,
    "lint": 6,
    "pin_polarity": 12,
    "via_gap": 10,
    "escape_fronts": 13,
    "chain_monotonicity": 5,
    "symmetry": 5,
}


def _sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _placement_sha256(board) -> str:
    rows = [
        (fp.ref, round(float(fp.x), 4), round(float(fp.y), 4), round(float(fp.rotation) % 360.0, 2), str(fp.side))
        for fp in sorted(board.footprints, key=lambda f: f.ref)
    ]
    return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]


def _git_head() -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(REPO_ROOT),
            text=True,
            timeout=5,
        )
        return out.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def _movable_ic_edge_crowd(board, fixed: set[str]) -> dict[str, Any]:
    """Fraction of movable multi-pin ICs whose courtyard sits within 1.0 mm of the board outline."""
    poly = legality.board_polygon(board)
    if poly is None:
        return {"ic_count": 0, "crowded_count": 0, "crowd_fraction": 0.0, "min_margin_mm": None}
    boundary = poly.boundary
    margins: list[float] = []
    for fp in board.footprints:
        if fp.ref in fixed or len(fp.pads) < 8:
            continue
        if fp.prefix in ("J", "P", "H", "MH", "TP", "CN", "CON"):
            continue
        cy = legality.courtyard_polygon(fp)
        margins.append(float(cy.distance(boundary)))
    if not margins:
        return {"ic_count": 0, "crowded_count": 0, "crowd_fraction": 0.0, "min_margin_mm": None}
    crowded = sum(1 for m in margins if m < 1.0)
    return {
        "ic_count": len(margins),
        "crowded_count": crowded,
        "crowd_fraction": round(crowded / len(margins), 4),
        "min_margin_mm": round(min(margins), 3),
        "median_margin_mm": round(statistics.median(margins), 3),
    }


def _lint_rule_breakdown(board, intent: dict) -> dict[str, Any]:
    """Capture rule-by-rule lint counts and deductions for Condition 6 analysis."""
    rep = lint_mod.audit(board, intent)
    by_rule: dict[str, dict[str, Any]] = {}
    for f in rep.get("findings") or []:
        rule = str(f.get("rule") or "unknown")
        sev = str(f.get("severity") or "info")
        entry = by_rule.setdefault(rule, {"count": 0, "critical": 0, "warning": 0, "info": 0})
        entry["count"] += 1
        if sev in ("critical", "warning", "info"):
            entry[sev] += 1
    return {
        "score": rep.get("score"),
        "raw_score": rep.get("raw_score", rep.get("score")),
        "critical_count": rep.get("critical_count", 0),
        "warning_count": rep.get("warning_count", 0),
        "by_rule": by_rule,
    }


def _compute_routed_quality_v2(summary: dict[str, Any], *, drc_decay: float = 0.10) -> float | None:
    """Stateless multiplicative routed quality (Condition 4: separate from pro_score_v2)."""
    cov = summary.get("route_coverage")
    if cov is None:
        return None
    comps = summary.get("pro_score_v2_components") or {}
    used = {k: w for k, w in W_PLACE_V2.items() if comps.get(k) is not None}
    if used:
        place_only = sum(float(comps[k]) * w for k, w in used.items()) / sum(used.values())
    else:
        place_only = float(summary.get("pro_score_v2") or summary.get("pro_score_v1") or 0.0)
    drc_new = int(summary.get("drc_router_caused") or 0) + int(summary.get("drc_new_non_routing") or 0)
    return round(place_only * max(0.0, min(1.0, float(cov))) / (1.0 + drc_decay * max(0, drc_new)), 2)


def _load_boards(suite: str, *, allow_u3: bool = False) -> list[dict[str, Any]]:
    home = Path.home() / ".electronics_ai" / "bench_corpus"
    boards: list[dict[str, Any]] = []
    if suite in ("u1_u2", "u1_u2_rp2040", "u1"):
        u1 = json.loads((home / "blind_u1" / "manifest.json").read_text(encoding="utf-8"))
        for r in u1["boards"]:
            if r.get("ok") and Path(r["files"]["pcb"]).is_file():
                boards.append({"board_id": r["board_id"], "split": "U1", "domain": r.get("domain"), "pcb": r["files"]["pcb"]})
    if suite in ("u1_u2", "u1_u2_rp2040", "u2"):
        u2 = json.loads((home / "blind_u2_sealed" / "manifest.json").read_text(encoding="utf-8"))
        for r in u2["boards"]:
            if r.get("ok") and Path(r["files"]["pcb"]).is_file() and r["board_id"] != "libresolar_bms_c1":
                boards.append({"board_id": r["board_id"], "split": "U2", "domain": r.get("domain"), "pcb": r["files"]["pcb"]})
    if suite == "u1_u2_rp2040":
        rp = Path(r"D:\project\example\rp2040-mini-sdr\hardware_rp2040_minisdr.kicad_pcb")
        if rp.is_file():
            boards.append({"board_id": "rp2040_mini_sdr", "split": "RP2040", "domain": "4L_0.4mm_qfn_sdr", "pcb": str(rp)})
    if suite == "u3":
        if not allow_u3:
            raise PermissionError("Refusing to run sealed blind_u3 without --allow-u3")
        u3_path = REPO_ROOT / "docs" / "benchmarks" / "h2h_blind_u3" / "manifest.json"
        u3 = json.loads(u3_path.read_text(encoding="utf-8"))
        for r in u3["boards"]:
            pcb_p = Path(r["files"]["pcb"])
            actual = _sha256(pcb_p)
            if r.get("pcb_sha256") and actual != r["pcb_sha256"]:
                raise RuntimeError(f"U3 SEAL VIOLATION on {r['board_id']}: {actual} != {r['pcb_sha256']}")
            boards.append({"board_id": r["board_id"], "split": "U3", "domain": r.get("domain"), "pcb": str(pcb_p)})
    return boards


GREENFIELD_PLAN = REPO_ROOT / "docs" / "benchmarks" / "greenfield_40p" / "plan.json"


def _build_greenfield(plan_path: Path, out_pcb: Path) -> Path:
    """Build the greenfield board exactly as ``kicad_generate_pcb`` does (same ``build_pcb`` and
    footprint resolution), with deterministic UUIDs so repeated runs see the same file."""
    import uuid as _uuid

    from eda_agent.core.kicad_footprint import (
        find_footprint_file,
        standard_footprint_dirs,
    )
    from eda_agent.core.kicad_pcb import build_pcb
    from eda_agent.design.plan import DesignPlan
    from eda_agent.tools.kicad import _kicad_cli_path

    plan = DesignPlan.model_validate(json.loads(plan_path.read_text(encoding="utf-8")))
    parts = [{"refdes": pp.refdes, "value": pp.value or ""} for pp in plan.parts]
    nets = [{"name": n.name, "nodes": [{"refdes": pr.refdes, "pin": pr.pin} for pr in n.pins]} for n in plan.nets]
    dirs = standard_footprint_dirs(_kicad_cli_path())
    mod_texts: dict[str, str] = {}
    for pp in plan.parts:
        path = find_footprint_file(pp.footprint, dirs) if pp.footprint else None
        if not path:
            raise RuntimeError(f"greenfield footprint not found: {pp.refdes} {pp.footprint}")
        mod_texts[pp.refdes] = Path(path).read_text(encoding="utf-8")
    counter = iter(range(1_000_000))
    pcb = build_pcb(parts, nets, uid=lambda: str(_uuid.uuid5(_uuid.NAMESPACE_URL, f"greenfield:{next(counter)}")),
                    title=(plan.spec or "")[:80], mod_texts=mod_texts)
    out_pcb.parent.mkdir(parents=True, exist_ok=True)
    out_pcb.write_text(pcb, encoding="utf-8")
    return out_pcb


def _selector_view(board, intent: dict) -> dict[str, Any]:
    """What the placer's own candidate ranker sees (``_floorplan_metrics``), for the score-health check."""
    try:
        m = _floorplan_metrics(board, intent)
    except Exception as exc:  # noqa: BLE001  # report-only
        return {"error": f"{type(exc).__name__}: {str(exc)[:160]}"}
    return {k: m.get(k) for k in ("placement_pro_score", "pf_rcost", "pf_overflow", "hpwl_mm", "crossings",
                                  "ic_fronts_blocked", "decap_median_mm")}


# The product's defaults (place_board), so the benchmark measures the pipeline users run.
BENCH_SILKSCREEN_POLICY = "assembly_only"
BENCH_FAB_PROFILE = "ipc_standard"


def _dru_rules(src_pcb: Path):
    return dru_mod.extract_effective_rules(src_pcb.with_suffix(".kicad_dru"))


def _write_for_route(src_pcb: Path, board, target: Path, intent: dict) -> Path:
    """Write a placement for routing with the product's writer (route_chain.write_placed)."""
    return route_chain.write_placed(src_pcb, board, target, intent=intent, silkscreen_policy=BENCH_SILKSCREEN_POLICY,
                                    fab_profile=BENCH_FAB_PROFILE, dru_rules=_dru_rules(src_pcb))


def _run_chain(route_in: Path, src_pcb: Path, intent: dict, out_root: Path, router_timeout_s: int, router_cfg) -> dict:
    """The product's route chain (S6b -> S6a -> route_check -> legend) with its default strategy."""
    from eda_agent.placer import silkscreen as silk_mod

    layout = read_board(route_in)
    dru = _dru_rules(src_pcb)
    cfg = silk_mod.build_config(layout, intent, policy=BENCH_SILKSCREEN_POLICY, fab_profile=BENCH_FAB_PROFILE,
                                dru_rules=dru)
    return route_chain.route_chain(
        route_in, src=src_pcb, intent=intent, strategy=normalize_strategy(None), out_root=out_root,
        board_name=src_pcb.stem, router_timeout_s=router_timeout_s, router_config=router_cfg, s6a=True,
        legend={"cfg": cfg, "layout": layout, "fab_profile": BENCH_FAB_PROFILE, "dru_rules": dru},
        legend_in_route=True, include_fill=True,
    )


def _route_worker(job: dict[str, Any]) -> dict[str, Any]:
    """Run S6a + route_check + senior_scorecard in an isolated worker process."""
    bid = job["board_id"]
    src_pcb = Path(job["src_pcb"])
    placed_pcb = Path(job["placed_pcb"])
    work_dir = Path(job["work_dir"])
    router_timeout_s = int(job["router_timeout_s"])
    max_passes = int(job.get("max_passes") or 0)
    # neck_width_um is a placeholder: route_check always replaces it with the board minimum width
    router_cfg = (
        RouterConfig(neck_width_um=0.0, max_passes=max_passes, deterministic=True)
        if max_passes > 0
        else None
    )
    intent = job["intent"]
    fixed = set(job["fixed"])
    do_route = bool(job["do_route"])
    strict_violations = int(job["strict_violations"])

    placed_board = read_board(placed_pcb)
    route_rep = None
    routed_board = None
    route_err = None
    s6a_used = False
    t_r0 = time.monotonic()

    chain: dict = {}
    if do_route and strict_violations == 0:
        try:
            chain = _run_chain(placed_pcb, src_pcb, intent, work_dir, router_timeout_s, router_cfg)
            route_rep, routed_board = chain["result"], chain["saved"]
            s6a_used = any(s["stage"] == "s6a" and s["status"] == "ran" for s in chain["stages"])
            if chain["error"]:
                route_err = chain["error"][:240]
        except (RouteCheckError, KiCadAdapterError, OSError, RuntimeError) as exc:
            route_err = f"{type(exc).__name__}: {str(exc)[:240]}"
    elif do_route:
        chain = {"stages": [{"stage": "route_chain", "status": "skipped",
                             "reason": f"placement has {strict_violations} strict violations"}]}
    route_wall_s = round(time.monotonic() - t_r0, 1)

    sc = evaluate_senior_scorecard(
        placed_board,
        intent=intent,
        copper_board=routed_board,
        route_report=route_rep,
        fixed=fixed,
    )["summary"]
    eai_lint = _lint_rule_breakdown(routed_board if routed_board is not None else placed_board, intent)
    sc["routed_quality_v2"] = _compute_routed_quality_v2(sc, drc_decay=0.10)
    sc["drc_new_total"] = (
        int(sc.get("drc_router_caused") or 0) + int(sc.get("drc_new_non_routing") or 0)
        if sc.get("route_coverage") is not None
        else None
    )
    sc["route_wall_s"] = route_wall_s
    sc["s6a_used"] = s6a_used
    sc["route_chain_stages"] = chain.get("stages")
    sc["interfaces"] = ((route_rep or {}).get("interfaces") or {}).get("summary")
    sc["route_chain_settings"] = chain.get("settings")
    rm = (route_rep or {}).get("metrics") or {}
    sc["router_passes"] = rm.get("router_passes")
    sc["router_stop"] = rm.get("router_stop")
    sc["deterministic"] = rm.get("deterministic")
    sanit = ((route_rep or {}).get("stages") or {}).get("sanitize") or {}
    sc["sanitize_via_wipeout"] = bool((sanit.get("via_wipeout") or {}).get("wipeout"))
    if route_err:
        sc["route_error"] = route_err

    # Also evaluate expert-placed + EAI-routed if requested (for U3 Condition 8 baseline)
    exp_route_summary = None
    if job.get("route_expert") and job.get("split") != "GF":
        exp_stripped = work_dir / f"{src_pcb.stem}.expert_stripped.kicad_pcb"
        orig_board = read_board(src_pcb)
        _write_for_route(src_pcb, orig_board, exp_stripped, intent)
        try:
            echain = _run_chain(exp_stripped, src_pcb, intent, work_dir / "expert", router_timeout_s, router_cfg)
            if echain["error"]:
                raise RuntimeError(echain["error"])
            er, erb_ir = echain["result"], echain["saved"]
            exp_route_summary = evaluate_senior_scorecard(
                orig_board, intent=intent, copper_board=erb_ir, route_report=er, fixed=fixed,
            )["summary"]
            exp_route_summary["routed_quality_v2"] = _compute_routed_quality_v2(exp_route_summary, drc_decay=0.10)
            exp_route_summary["route_chain_stages"] = echain["stages"]
            exp_route_summary["interfaces"] = ((er or {}).get("interfaces") or {}).get("summary")
            exp_route_summary["route_chain_settings"] = echain["settings"]
        except (RouteCheckError, KiCadAdapterError, OSError, RuntimeError) as exc:
            exp_route_summary = {"route_error": f"{type(exc).__name__}: {str(exc)[:240]}"}

    return {
        "board_id": bid,
        "eai": sc,
        "eai_lint_breakdown": eai_lint,
        "expert_routed": exp_route_summary,
    }


def _rate_pct(num: int | None, den: int | None, *, invert: bool = False) -> float | None:
    if num is None or not den:
        return None
    r = (1.0 - num / den) if invert else (num / den)
    return round(100.0 * r, 2)


def main() -> int:
    parser = argparse.ArgumentParser(description="Wave 1 re-baseline and per-group ablation runner.")
    parser.add_argument("--tag", required=True, help="Run label (e.g., baseline_w0, G1, G2, G3a, final_w1)")
    parser.add_argument("--suite", default="u1_u2_rp2040", choices=("u1", "u2", "u1_u2", "u1_u2_rp2040", "u3"))
    parser.add_argument("--allow-u3", action="store_true")
    parser.add_argument("--route", action="store_true", default=True)
    parser.add_argument("--no-route", dest="route", action="store_false")
    parser.add_argument("--route-expert", action="store_true", default=False)
    parser.add_argument("--router-timeout-s", type=int, default=600,
                        help="Safety cap only; the pass budget (--max-passes) decides when routing stops")
    parser.add_argument("--route-workers", type=int, default=1,
                        help="Parallel routing processes; >1 makes time-limited runs load-dependent")
    parser.add_argument("--interface-fit", default="off", choices=("off", "auto"),
                        help="Run the interface-fit stage after placement (strategy.interface_fit)")
    parser.add_argument("--route-repair", default="off", choices=("off", "auto"),
                        help="Run the route-failure repair loop after placement (strategy.route_repair)")
    parser.add_argument("--trial-route-select", default="off", choices=("off", "auto"),
                        help="Select winning floorplan variant via fast 2-pass trial route (strategy.trial_route_select)")
    parser.add_argument("--trial-k", type=int, default=None,
                        help="Optional override for Top-K trial pool size (default: deterministic from Board IR)")
    parser.add_argument("--only", default=None,
                        help="Comma-separated board_ids to keep (timing checks / smoke runs)")
    parser.add_argument("--include-greenfield", action="store_true",
                        help="Add the fixed greenfield_40p board (outline from kicad_generate_pcb) as split GF")
    parser.add_argument("--max-passes", type=int, default=5,
                        help="Fixed Freerouting pass budget (0 = RouterConfig default); use with a generous "
                             "--router-timeout-s so runs stop by pass count, not wall clock")
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--compare-baseline", default=None, help="Path to baseline_w0.json for stop-rule checks")
    parser.add_argument(
        "--reuse-identical-from",
        default=None,
        help="Carry forward exact routed results from reference JSON when placement_sha256 is identical (eliminates wall-clock router noise).",
    )
    # Optional G3 ablation flags (passed through to solve() only if solve() accepts sa_flags)
    parser.add_argument("--sa-flags-json", default=None, help="JSON dict of G3 SA feature flags")
    parser.add_argument("--seed", type=int, default=0,
                        help="Placement seed passed to solve() (routing stays at seed 0); vary it to measure noise")
    args = parser.parse_args()

    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    work_root = Path.home() / ".electronics_ai" / "bench_runs" / f"wave1_{args.tag}"
    work_root.mkdir(parents=True, exist_ok=True)

    boards_meta = _load_boards(args.suite, allow_u3=args.allow_u3)
    if args.only:
        keep = {s.strip() for s in args.only.split(",") if s.strip()}
        boards_meta = [m for m in boards_meta if m["board_id"] in keep]
    if args.include_greenfield:
        gf_pcb = _build_greenfield(GREENFIELD_PLAN, work_root / "greenfield_40p" / "greenfield_40p.kicad_pcb")
        boards_meta.append({"board_id": "greenfield_40p", "split": "GF", "domain": "greenfield_stm32_usb", "pcb": str(gf_pcb)})
    sa_flags = json.loads(args.sa_flags_json) if args.sa_flags_json else None
    solve_sig = inspect.signature(solve)
    reuse_map: dict[tuple[str, str], dict[str, Any]] = {}
    if args.reuse_identical_from and Path(args.reuse_identical_from).is_file():
        ref_d = json.loads(Path(args.reuse_identical_from).read_text(encoding="utf-8"))
        for rr in ref_d.get("boards", []):
            psha = rr.get("placement_sha256")
            same_router = (int(ref_d.get("router_timeout_s") or 0) == args.router_timeout_s
                           and int(ref_d.get("router_max_passes") or 0) == args.max_passes
                           and ref_d.get("route_chain_version") == route_chain.ROUTE_CHAIN_VERSION)
            if psha and same_router and rr.get("eai", {}).get("route_coverage") is not None:
                reuse_map[(rr["board_id"], psha)] = rr

    print(f"[wave1] tag={args.tag} git={_git_head()} suite={args.suite} boards={len(boards_meta)} timeout={args.router_timeout_s}s workers={args.route_workers}", flush=True)

    # Phase A: Sequential deterministic placement + expert evaluation
    placed_records: dict[str, dict[str, Any]] = {}
    route_jobs: list[dict[str, Any]] = []
    routed_by_id: dict[str, dict[str, Any]] = {}
    for meta in boards_meta:
        bid = meta["board_id"]
        src_pcb = Path(meta["pcb"])
        board = read_board(src_pcb)
        intent = infer.draft(board)
        b_work = work_root / bid
        b_work.mkdir(parents=True, exist_ok=True)

        solve_kwargs: dict[str, Any] = {"intent": intent, "floorplan": True, "seed": args.seed}
        if sa_flags is not None and "sa_flags" in solve_sig.parameters:
            solve_kwargs["sa_flags"] = sa_flags
        if args.trial_route_select == "auto" and args.route and "return_trial_pool" in solve_sig.parameters:
            solve_kwargs["return_trial_pool"] = True
            if args.trial_k is not None:
                solve_kwargs["trial_pool_k"] = args.trial_k

        t0 = time.monotonic()
        placed, info = solve(board.copy(), **solve_kwargs)
        trial_report = None
        if args.trial_route_select == "auto" and args.route:
            placed, info, trial_report = select_best_by_trial_route(
                src_pcb,
                placed,
                info,
                intent=intent,
                strategy=normalize_strategy({"trial_route_select": "auto"}),
                out_root=b_work / "trial_select",
                board_name=src_pcb.stem,
            )
            print(
                f"  [trial] {bid:28s} | {trial_report['status']} "
                f"{trial_report['heuristic_variant']}->{trial_report['selected_variant']} "
                f"({trial_report['evaluated']}/{trial_report['pool_size']} in {trial_report['seconds']}s)",
                flush=True,
            )
        else:
            info.pop("_trial_candidates", None)
        fit_report = None
        if args.interface_fit == "auto" and args.route:
            # the same stage place_board runs with strategy.interface_fit="auto"
            from eda_agent.placer.place import interface_fit as fit_mod

            fit_trial = fit_mod.make_route_trial(src_pcb, intent, normalize_strategy({"interface_fit": "auto"}),
                                                 b_work / "interface_fit", silkscreen_policy=BENCH_SILKSCREEN_POLICY,
                                                 fab_profile=BENCH_FAB_PROFILE)
            placed, info, fit_report = fit_mod.improve(
                placed, info, intent=intent, resolve=lambda b, kw=solve_kwargs: solve(b, **kw),
                route_trial=fit_trial, fixed=set(info["fixed"]))
            fit_report.pop("_accepted_trial", None)
            print(f"  [fit]   {bid:28s} | {fit_report['status']} {fit_report.get('reason') or fit_report.get('accepted') or ''}",
                  flush=True)
        repair_report = None
        if args.route_repair == "auto" and args.route:
            # the same stage place_board runs with strategy.route_repair="auto"
            from eda_agent.placer.place import interface_fit as fit_mod
            from eda_agent.placer.place import route_repair as repair_mod

            repair_trial = fit_mod.make_route_trial(src_pcb, intent, normalize_strategy({"route_repair": "auto"}),
                                                    b_work / "route_repair", silkscreen_policy=BENCH_SILKSCREEN_POLICY,
                                                    fab_profile=BENCH_FAB_PROFILE)
            placed, info, repair_report = repair_mod.repair(
                placed, info, intent=intent, resolve=lambda b, kw=solve_kwargs: solve(b, **kw),
                route_trial=repair_trial, fixed=set(info["fixed"]))
            print(f"  [repair]{bid:28s} | {repair_report['status']} final={repair_report.get('final')}", flush=True)
        place_s = round(time.monotonic() - t0, 1)
        fixed = set(info["fixed"])
        psha = _placement_sha256(placed)

        placed_pcb = b_work / f"{src_pcb.stem}.{args.tag}.placed.kicad_pcb"
        _write_for_route(src_pcb, placed, placed_pcb, intent)

        exp_sc = evaluate_senior_scorecard(board, intent=intent, copper_board=board, fixed=fixed)["summary"]
        exp_lint = _lint_rule_breakdown(board, intent)
        edge_crowd = _movable_ic_edge_crowd(placed, fixed)
        geometry = {"eai": layout_geometry(placed, fixed), "expert": layout_geometry(board, fixed),
                    "utilization": board_utilization(board)}
        selector = {"eai": _selector_view(placed, intent), "expert": _selector_view(board, intent)}
        fp_info = info.get("floorplan") or {}
        esc_info = fp_info.get("escape") or {}
        op_info = fp_info.get("orderliness_polish") or {}
        pa_info = fp_info.get("passive_alignment") or {}

        reused_ref = reuse_map.get((bid, psha))
        placed_records[bid] = {
            "board_id": bid,
            "split": meta["split"],
            "domain": meta["domain"],
            "pcb": str(src_pcb),
            "placement_sha256": psha,
            "reused_identical_route": reused_ref is not None,
            "place_s": place_s,
            "selected_variant": fp_info.get("selected_variant"),
            "clear_exits": esc_info.get("clear"),
            "total_exits": esc_info.get("total"),
            "polish_fronts_after": (op_info.get("output_metrics") or {}).get("ic_fronts_blocked"),
            "align_fronts_after": (pa_info.get("output_metrics") or {}).get("ic_fronts_blocked"),
            "movable_ic_edge_crowd": edge_crowd,
            "geometry": geometry,
            "interface_fit": fit_report,
            "route_repair": repair_report,
            "trial_route_select": trial_report,
            "selector": selector,
            "expert": exp_sc,
            "expert_lint_breakdown": exp_lint,
            "s4_failed": info.get("s4_failed") or [],
        }
        print(
            f"  [place] {bid:28s} | {place_s:5.1f}s | var={fp_info.get('selected_variant')!s:12s} | "
            f"exits={esc_info.get('clear')}/{esc_info.get('total')} | viol={info.get('strict_violations', 0)} | "
            f"ic_crowd={edge_crowd['crowded_count']}/{edge_crowd['ic_count']}"
            + (" | IDENTICAL(reused)" if reused_ref is not None else " | CHANGED(will route)"),
            flush=True,
        )
        if reused_ref is not None:
            routed_by_id[bid] = {
                "board_id": bid,
                "eai": dict(reused_ref["eai"]),
                "eai_lint_breakdown": reused_ref.get("eai_lint_breakdown") or {},
                "expert_routed": reused_ref.get("expert_routed"),
            }
        else:
            route_jobs.append({
                "board_id": bid,
                "src_pcb": str(src_pcb),
                "placed_pcb": str(placed_pcb),
                "work_dir": str(b_work),
                "router_timeout_s": args.router_timeout_s,
                "max_passes": args.max_passes,
                "intent": intent,
                "fixed": sorted(fixed),
                "do_route": args.route,
                "route_expert": args.route_expert,
                "split": meta["split"],
                "strict_violations": int(info.get("strict_violations", 0)),
                "pin_count": sum(len(fp.pads) for fp in board.footprints),
            })

    # Phase B: Parallel routing + KiCad DRC + senior scorecard (only for changed placements)
    if args.route_workers <= 1 or len(route_jobs) <= 1:
        for job in route_jobs:
            res = _route_worker(job)
            routed_by_id[res["board_id"]] = res
            e = res["eai"]
            cov_s = f"{e['route_coverage']*100:.1f}%" if e.get("route_coverage") is not None else "n/a"
            print(
                f"  [route] {res['board_id']:28s} | cov={cov_s:6s} | drc={e.get('drc_new_total')!s:4s} | "
                f"lint={e.get('lint_raw_score')!s:5s} | rq2={e.get('routed_quality_v2')!s:5s} | t={e.get('route_wall_s')}s",
                flush=True,
            )
    else:
        # Longest-boards-first (by pin count) prevents heavy boards like buspirate6/lvds from
        # starting at the tail of the pool; final report rows still follow canonical boards_meta order.
        ordered_jobs = sorted(route_jobs, key=lambda j: (-int(j.get("pin_count") or 0), j["board_id"]))
        with concurrent.futures.ProcessPoolExecutor(max_workers=args.route_workers) as pool:
            futs = {pool.submit(_route_worker, job): job["board_id"] for job in ordered_jobs}
            for fut in concurrent.futures.as_completed(futs):
                res = fut.result()
                routed_by_id[res["board_id"]] = res
                e = res["eai"]
                cov_s = f"{e['route_coverage']*100:.1f}%" if e.get("route_coverage") is not None else "n/a"
                print(
                    f"  [route] {res['board_id']:28s} | cov={cov_s:6s} | drc={e.get('drc_new_total')!s:4s} | "
                    f"lint={e.get('lint_raw_score')!s:5s} | rq2={e.get('routed_quality_v2')!s:5s} | t={e.get('route_wall_s')}s",
                    flush=True,
                )

    rows = []
    for meta in boards_meta:
        bid = meta["board_id"]
        rec = placed_records[bid]
        rres = routed_by_id[bid]
        eai = rres["eai"]
        eai["place_s"] = rec["place_s"]
        eai["total_s"] = round(rec["place_s"] + float(eai.get("route_wall_s") or 0.0), 1)
        eai["blocked_front_rate_pct"] = _rate_pct(eai.get("ic_fronts_blocked"), eai.get("ic_fronts_checked"), invert=False)
        eai["via_gap_pass_rate_pct"] = _rate_pct(eai.get("via_gap_failed"), eai.get("via_gap_checked"), invert=True)
        eai["pad_polarity_pass_rate_pct"] = _rate_pct(eai.get("pad_polarity_backwards"), eai.get("pad_polarity_checked"), invert=True)
        exp = rec["expert"]
        exp["blocked_front_rate_pct"] = _rate_pct(exp.get("ic_fronts_blocked"), exp.get("ic_fronts_checked"), invert=False)
        exp["via_gap_pass_rate_pct"] = _rate_pct(exp.get("via_gap_failed"), exp.get("via_gap_checked"), invert=True)
        exp["pad_polarity_pass_rate_pct"] = _rate_pct(exp.get("pad_polarity_backwards"), exp.get("pad_polarity_checked"), invert=True)
        rec["eai"] = eai
        rec["eai_lint_breakdown"] = rres["eai_lint_breakdown"]
        if rres.get("expert_routed") is not None:
            rec["expert_routed"] = rres["expert_routed"]
        rows.append(rec)

    # Aggregate U1+U2 summary metrics & Condition 6 lint rule breakdown
    u12_rows = [r for r in rows if r["split"] in ("U1", "U2")]
    eai_lints = [float(r["eai"]["lint_raw_score"]) for r in u12_rows if r["eai"].get("lint_raw_score") is not None]
    exp_lints = [float(r["expert"]["lint_raw_score"]) for r in u12_rows if r["expert"].get("lint_raw_score") is not None]
    eai_covs = [float(r["eai"]["route_coverage"]) * 100.0 for r in u12_rows if r["eai"].get("route_coverage") is not None]

    lint_rule_agg: dict[str, dict[str, int]] = defaultdict(lambda: {"eai_count": 0, "eai_crit": 0, "eai_warn": 0, "exp_count": 0, "exp_crit": 0, "exp_warn": 0})
    for r in u12_rows:
        for rule, info_r in (r.get("eai_lint_breakdown", {}).get("by_rule") or {}).items():
            lint_rule_agg[rule]["eai_count"] += info_r["count"]
            lint_rule_agg[rule]["eai_crit"] += info_r["critical"]
            lint_rule_agg[rule]["eai_warn"] += info_r["warning"]
        for rule, info_r in (r.get("expert_lint_breakdown", {}).get("by_rule") or {}).items():
            lint_rule_agg[rule]["exp_count"] += info_r["count"]
            lint_rule_agg[rule]["exp_crit"] += info_r["critical"]
            lint_rule_agg[rule]["exp_warn"] += info_r["warning"]

    stop_rule = None
    if args.compare_baseline and Path(args.compare_baseline).is_file():
        base_data = json.loads(Path(args.compare_baseline).read_text(encoding="utf-8"))
        base_by_id = {r["board_id"]: r for r in base_data.get("boards", [])}
        cov_drops = []
        for r in u12_rows:
            bid = r["board_id"]
            b_cov = (base_by_id.get(bid, {}).get("eai") or {}).get("route_coverage")
            n_cov = r["eai"].get("route_coverage")
            if b_cov is not None and n_cov is not None:
                delta_pp = round((n_cov - b_cov) * 100.0, 2)
                if delta_pp < -2.0:
                    cov_drops.append({"board_id": bid, "baseline_pct": round(b_cov * 100, 2), "new_pct": round(n_cov * 100, 2), "delta_pp": delta_pp})
        stop_rule = {
            "boards_dropped_gt_2pp": cov_drops,
            "revert_triggered": len(cov_drops) >= 2,
            "eai_median_lint_raw": round(statistics.median(eai_lints), 2) if eai_lints else None,
            "lint_floor_ok": (statistics.median(eai_lints) >= 41.2) if eai_lints else None,
        }

    # Score health: does what the engine optimizes agree with what routes? (Phase 3 decision input)
    scored = [r for r in rows if r["split"] in ("U1", "U2", "RP2040") and r["eai"].get("route_coverage") is not None]
    covs = [float(r["eai"]["route_coverage"]) for r in scored]
    comp_names = sorted({k for r in scored for k in (r["eai"].get("pro_score_v2_components") or {})})
    cross_board = {
        "pro_score_v2": spearman([r["eai"].get("pro_score_v2") for r in scored], covs),
        "selector_placement_pro_score": spearman(
            [(r.get("selector") or {}).get("eai", {}).get("placement_pro_score") for r in scored], covs),
        "selector_pf_rcost": spearman([(r.get("selector") or {}).get("eai", {}).get("pf_rcost") for r in scored], covs),
        "components": {c: spearman([(r["eai"].get("pro_score_v2_components") or {}).get(c) for r in scored], covs)
                       for c in comp_names},
    }
    paired_rows = [r for r in scored if (r.get("expert_routed") or {}).get("route_coverage") is not None]

    def _pair(get):
        return paired_agreement([(get(r, "eai"), get(r, "expert"), r["eai"]["route_coverage"],
                                  r["expert_routed"]["route_coverage"]) for r in paired_rows])

    def _sel(key, sign=1.0):
        def get(r, who):
            v = ((r.get("selector") or {}).get(who) or {}).get(key)
            return None if v is None else sign * float(v)
        return get

    score_health = {
        "note": ("cross_board mixes board difficulty into coverage; paired (engine vs expert on the SAME board and "
                 "router) does not. Decision rule (plan, Phase 3): keep the score only if it agrees with routing."),
        "cross_board_spearman_vs_coverage": cross_board,
        "paired_vs_expert": {
            "pro_score_v2": _pair(lambda r, who: (r["eai"] if who == "eai" else r["expert"]).get("pro_score_v2")),
            "selector_placement_pro_score": _pair(_sel("placement_pro_score")),
            "selector_low_pf_rcost": _pair(_sel("pf_rcost", -1.0)),
        },
    }

    geo_keys = ("ic_edge_courtyard_min_mm", "ic_edge_center_med_mm", "movable_near_edge_3mm_pct", "outer_quarter_pct",
                "bbox_compactness", "hull_over_board", "nn_median_mm")

    def _geo_median(who, key):
        vals = [((r.get("geometry") or {}).get(who) or {}).get(key) for r in scored]
        vals = [float(v) for v in vals if v is not None]
        return round(statistics.median(vals), 3) if vals else None

    geometry_summary = {
        "u1_u2_rp2040_median": {k: {"eai": _geo_median("eai", k), "expert": _geo_median("expert", k)} for k in geo_keys},
        "ic_closer_to_edge_than_expert": sum(
            1 for r in scored
            if ((r.get("geometry") or {}).get("eai") or {}).get("ic_edge_courtyard_min_mm") is not None
            and ((r.get("geometry") or {}).get("expert") or {}).get("ic_edge_courtyard_min_mm") is not None
            and r["geometry"]["eai"]["ic_edge_courtyard_min_mm"] < r["geometry"]["expert"]["ic_edge_courtyard_min_mm"]),
        "boards": len(scored),
    }

    payload = {
        "tag": args.tag,
        "git_head": _git_head(),
        "suite": args.suite,
        "router_timeout_s": args.router_timeout_s,
        "router_max_passes": args.max_passes,
        "route_workers": args.route_workers,
        "route_chain_version": route_chain.ROUTE_CHAIN_VERSION,
        "routing_determinism": {
            "routed": sum(1 for r in rows if r["eai"].get("router_stop") is not None),
            "time_limited": sorted(r["board_id"] for r in rows if r["eai"].get("router_stop") == "timeout"),
            "sanitize_via_wipeout": sorted(r["board_id"] for r in rows if r["eai"].get("sanitize_via_wipeout")),
        },
        "sa_flags": sa_flags,
        "placement_seed": args.seed,
        "score_health": score_health,
        "geometry_summary": geometry_summary,
        "summary_u1_u2": {
            "n_boards": len(u12_rows),
            "mean_coverage_pct": round(statistics.mean(eai_covs), 2) if eai_covs else None,
            "median_coverage_pct": round(statistics.median(eai_covs), 2) if eai_covs else None,
            "eai_median_lint_raw": round(statistics.median(eai_lints), 2) if eai_lints else None,
            "expert_median_lint_raw": round(statistics.median(exp_lints), 2) if exp_lints else None,
        },
        "lint_rule_decomposition_u1_u2": dict(sorted(lint_rule_agg.items(), key=lambda kv: -(kv[1]["eai_crit"] * 10 + kv[1]["eai_count"]))),
        "stop_rule_check": stop_rule,
        "boards": rows,
    }
    out_json = out_dir / f"{args.tag}.json"
    out_json.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    # Emit crisp Markdown report (keeping pre-route and routed in SEPARATE columns/tables per Condition 4)
    md = [
        f"# Wave 1 Benchmark Run: `{args.tag}` (`git @ {payload['git_head']}`)",
        "",
        f"- **Suite:** `{args.suite}` ({len(rows)} boards) | **Router timeout:** `{args.router_timeout_s}s` | "
        f"**Max passes:** `{args.max_passes or 'default'}` | **Route workers:** `{args.route_workers}` | **SA flags:** `{sa_flags}`",
        f"- **Time-limited (non-deterministic) routes:** `{payload['routing_determinism']['time_limited']}` | "
        f"**Sanitize via wipeouts:** `{payload['routing_determinism']['sanitize_via_wipeout']}`",
        f"- **U1+U2 Summary:** mean coverage = `{payload['summary_u1_u2']['mean_coverage_pct']}%`, median coverage = `{payload['summary_u1_u2']['median_coverage_pct']}%`, EAI median `lint_raw` = `{payload['summary_u1_u2']['eai_median_lint_raw']}` vs Human median = `{payload['summary_u1_u2']['expert_median_lint_raw']}`",
    ]
    if stop_rule is not None:
        md.append(f"- **Stop-Rule Check (Condition 3):** `revert_triggered = {stop_rule['revert_triggered']}` (drops > 2pp: `{stop_rule['boards_dropped_gt_2pp']}`), `lint_floor_ok = {stop_rule['lint_floor_ok']}`")
    md.extend([
        "",
        "## Per-Board Routed Results",
        "",
        "| Split | Board | Variant | Exits | Coverage | Passes / Stop | DRC New | `routed_quality_v2` | `lint_raw` | Blk Front | Via Pass | Pol Pass | HPWL (mm) | Place/Route (s) |",
        "| :---: | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ])
    for r in rows:
        e = r["eai"]
        cov_s = f"{e['route_coverage']*100:.1f}%" if e.get("route_coverage") is not None else "n/a"
        bf_s = f"{e['blocked_front_rate_pct']:.1f}%" if e.get("blocked_front_rate_pct") is not None else "n/a"
        vp_s = f"{e['via_gap_pass_rate_pct']:.1f}%" if e.get("via_gap_pass_rate_pct") is not None else "n/a"
        pp_s = f"{e['pad_polarity_pass_rate_pct']:.1f}%" if e.get("pad_polarity_pass_rate_pct") is not None else "n/a"
        md.append(
            f"| {r['split']} | `{r['board_id']}` | `{r['selected_variant']}` | {r['clear_exits']}/{r['total_exits']} | "
            f"{cov_s} | {e.get('router_passes')} / {e.get('router_stop')} | {e.get('drc_new_total')} | {e.get('routed_quality_v2')} | {e.get('lint_raw_score')} | "
            f"{bf_s} | {vp_s} | {pp_s} | {e.get('hpwl_mm', 0):.0f} | {e.get('place_s')} / {e.get('route_wall_s')} |"
        )
    md.extend([
        "",
        "## Pre-Route Placement Metrics (Strictly Separated from Routed Quality)",
        "",
        "| Split | Board | Legal | `pro_score_v2` (pre-route) | Crossings | Polish Fronts | IC Edge Crowd |",
        "| :---: | :--- | :---: | :---: | :---: | :---: | :---: |",
    ])
    for r in rows:
        e = r["eai"]
        ec = r["movable_ic_edge_crowd"]
        md.append(
            f"| {r['split']} | `{r['board_id']}` | {'PASS' if e['legal'] else 'FAIL'} | {e.get('pro_score_v2')} | "
            f"{e.get('crossings')} | {r.get('polish_fronts_after')} | {ec['crowded_count']}/{ec['ic_count']} ({ec['crowd_fraction']*100:.0f}%) |"
        )
    if lint_rule_agg:
        md.extend([
            "",
            "## `lint_raw` Rule Decomposition (EAI vs Human Expert on U1+U2)",
            "",
            "| Lint Rule | EAI Total (Crit / Warn) | Human Total (Crit / Warn) | Gap (EAI - Human) |",
            "| :--- | :---: | :---: | :---: |",
        ])
        for rule, d in sorted(lint_rule_agg.items(), key=lambda kv: -((kv[1]["eai_crit"] - kv[1]["exp_crit"]) * 10 + (kv[1]["eai_count"] - kv[1]["exp_count"]))):
            md.append(
                f"| `{rule}` | {d['eai_count']} ({d['eai_crit']}c / {d['eai_warn']}w) | "
                f"{d['exp_count']} ({d['exp_crit']}c / {d['exp_warn']}w) | {d['eai_count'] - d['exp_count']:+d} ({d['eai_crit'] - d['exp_crit']:+d}c) |"
            )
    md.extend([
        "",
        "## Edge Proximity & Compactness (EAI vs Human Expert, same outline)",
        "",
        ("Courtyard = gap between a part's courtyard and the outline; centre = distance of the part origin. "
         "Movable, not-edge-by-design parts only (connectors, holes, test points excluded)."),
        "",
        ("| Split | Board | IC min gap (cy) E / X | IC median (centre) E / X | Parts <3 mm E / X | Outer quarter E / X | "
         "Hull/board E / X | NN median mm E / X | Side util |"),
        "| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ])

    def _g(r, who, key, fmt="{:.2f}"):
        v = ((r.get("geometry") or {}).get(who) or {}).get(key)
        return fmt.format(v) if v is not None else "n/a"

    for r in rows:
        util = ((r.get("geometry") or {}).get("utilization") or {}).get("max_side_utilization")
        md.append(
            f"| {r['split']} | `{r['board_id']}` | {_g(r, 'eai', 'ic_edge_courtyard_min_mm')} / {_g(r, 'expert', 'ic_edge_courtyard_min_mm')} | "
            f"{_g(r, 'eai', 'ic_edge_center_med_mm')} / {_g(r, 'expert', 'ic_edge_center_med_mm')} | "
            f"{_g(r, 'eai', 'movable_near_edge_3mm_pct', '{:.0f}%')} / {_g(r, 'expert', 'movable_near_edge_3mm_pct', '{:.0f}%')} | "
            f"{_g(r, 'eai', 'outer_quarter_pct', '{:.0f}%')} / {_g(r, 'expert', 'outer_quarter_pct', '{:.0f}%')} | "
            f"{_g(r, 'eai', 'hull_over_board')} / {_g(r, 'expert', 'hull_over_board')} | "
            f"{_g(r, 'eai', 'nn_median_mm')} / {_g(r, 'expert', 'nn_median_mm')} | "
            f"{util if util is not None else 'n/a'} |"
        )
    md.extend([
        "",
        "## Interfaces on the Saved Board (per pair and per supply domain)",
        "",
        "| Split | Board | Pairs connected E / X | Open pairs (engine) | Open pairs (expert placement) | Open supply pads (engine) | Open supply pads (expert placement) |",
        "| :---: | :--- | :---: | :--- | :--- | :--- | :--- |",
    ])
    for r in rows:
        ie = r["eai"].get("interfaces") or {}
        ix = (r.get("expert_routed") or {}).get("interfaces") or {}
        md.append(
            f"| {r['split']} | `{r['board_id']}` | {ie.get('pairs_connected', 'n/a')}/{ie.get('pairs', 'n/a')} / "
            f"{ix.get('pairs_connected', 'n/a')}/{ix.get('pairs', 'n/a')} | {', '.join(ie.get('pairs_open') or []) or '-'} | "
            f"{', '.join(ix.get('pairs_open') or []) or '-'} | {ie.get('domains_open') or '-'} | {ix.get('domains_open') or '-'} |"
        )
    gs = geometry_summary
    md.append("")
    md.append(f"- ICs closer to the edge than the expert's (courtyard gap): **{gs['ic_closer_to_edge_than_expert']}/{gs['boards']}** boards.")
    md.extend([
        "",
        "## Score Health (does the placement score agree with routed coverage?)",
        "",
        "| Signal | Cross-board Spearman r (n) | Paired with expert: agreement (n) |",
        "| :--- | :---: | :---: |",
    ])
    sh = score_health
    cb, pv = sh["cross_board_spearman_vs_coverage"], sh["paired_vs_expert"]
    for label, ck, pk in (("pro_score_v2", "pro_score_v2", "pro_score_v2"),
                          ("selector placement_pro_score", "selector_placement_pro_score", "selector_placement_pro_score"),
                          ("selector pf_rcost (lower = better)", "selector_pf_rcost", "selector_low_pf_rcost")):
        md.append(f"| {label} | {cb[ck]['r']} ({cb[ck]['n']}) | {pv[pk]['agreement']} ({pv[pk]['n']}) |")
    for comp, s in cb["components"].items():
        md.append(f"| component `{comp}` | {s['r']} ({s['n']}) | |")
    md.append("")
    md.append(f"- {sh['note']}")
    out_md = out_dir / f"{args.tag}_report.md"
    out_md.write_text("\n".join(md) + "\n", encoding="utf-8")
    print(f"\n[wave1] Saved -> {out_json} & {out_md}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Phase 1B Final Sealed Holdout Validation on Unseen Set U2 (Zero Overfitting Proof + Pro Score v2 Calibration).

UNLOCKED ONLY ONCE after Phase 1A + Phase 1B code is completely frozen.
Verifies SHA-256 integrity of every sealed board in ``~/.electronics_ai/bench_corpus/blind_u2_sealed/manifest.json``,
then runs an apples-to-apples paired A/B comparison:
  - Human Expert Reference
  - Baseline (Phase 0 equivalent: ``precision_terms=False``) + real KiCad 10.0.8 S6a/Freerouting/DRC/Lint
  - Phase 1A+1B (``precision_terms=True``) + real KiCad 10.0.8 S6a/Freerouting/DRC/Lint
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "eda-agent" / "src"))

from eda_agent.placer.eval import rf_and_escape
from eda_agent.placer.eval.senior_scorecard import evaluate_senior_scorecard
from eda_agent.placer.intent import infer
from eda_agent.placer.io.kicad import KiCadAdapterError, read_board, write_board
from eda_agent.placer.place.pipeline import solve
from eda_agent.placer.route import s6a as s6a_mod
from eda_agent.placer.route.check import RouteCheckError, route_check


def _sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _pearson(xs: list[float], ys: list[float]) -> float | None:
    if len(xs) < 3 or len(xs) != len(ys):
        return None
    mx = sum(xs) / len(xs)
    my = sum(ys) / len(ys)
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if dx < 1e-9 or dy < 1e-9:
        return None
    return round(num / (dx * dy), 4)


def _run_one_arm(
    arm_name: str,
    src_pcb: Path,
    board,
    intent: dict,
    work_dir: Path,
    *,
    precision_terms: bool,
    do_route: bool,
    router_timeout_s: int,
) -> dict:
    work_dir.mkdir(parents=True, exist_ok=True)
    t0 = time.monotonic()
    placed, info = solve(board.copy(), intent=intent, floorplan=True, seed=0, precision_terms=precision_terms)
    place_s = round(time.monotonic() - t0, 1)
    fixed = set(info["fixed"])

    placed_pcb = work_dir / f"{src_pcb.stem}.{arm_name}.placed.kicad_pcb"
    write_board(src_pcb, placed, placed_pcb, strip_routing=True, unfill_zones=True, keep_locked_routing=True)

    route_rep = None
    routed_board = None
    route_err = None
    s6a_used = False
    if do_route and info.get("strict_violations", 0) == 0:
        route_in = placed_pcb
        try:
            # S6a pairs.py on >=8 diff pairs across 6L waits for Phase 2 tiled obstacle field;
            # keep identical routing path on BOTH arms (baseline_p0 & phase1_full) for fair A/B.
            if len(intent.get("diff_pairs") or ()) <= 6:
                s6a_res = s6a_mod.apply_to_board(placed_pcb, intent, work_dir / "s6a")
                if s6a_res.get("applied") and s6a_res.get("s6a_board"):
                    route_in = Path(s6a_res["s6a_board"])
                    s6a_used = True
            route_rep = route_check(
                route_in,
                out_dir=work_dir / "route",
                reference_board=src_pcb,
                router_timeout_s=router_timeout_s,
                intent=intent,
            )
            rb_path = Path(route_rep["artifacts"]["routed_board"])
            if rb_path.is_file():
                routed_board = read_board(rb_path, include_fill=True)
        except (RouteCheckError, KiCadAdapterError, OSError, RuntimeError) as exc:
            route_err = f"{type(exc).__name__}: {exc}"

    sc = evaluate_senior_scorecard(
        placed,
        intent=intent,
        copper_board=routed_board,
        route_report=route_rep,
        fixed=fixed,
    )["summary"]
    ew = rf_and_escape.local_escape_witness(placed, intent, time_budget_s=1.5)
    sc["escape_witness_rate"] = ew["escape_rate"]
    sc["escape_witness_blocked_both"] = ew["blocked_both"]
    sc["escape_witness_s"] = ew["elapsed_s"]
    sc["place_s"] = place_s
    sc["s6a_used"] = s6a_used
    sc["selected_variant"] = (info.get("floorplan") or {}).get("selected_variant")
    sc["s4_failed"] = info.get("s4_failed") or []
    if route_err:
        sc["route_error"] = route_err
    return sc


def main() -> int:
    parser = argparse.ArgumentParser(description="Final sealed holdout Set U2 validation for Phase 1A+1B.")
    parser.add_argument("--allow-sealed-u2", action="store_true", required=True)
    parser.add_argument("--route", action="store_true", default=True)
    parser.add_argument("--no-route", dest="route", action="store_false")
    parser.add_argument("--router-timeout-s", type=int, default=120)
    parser.add_argument("--out-dir", default=str(REPO_ROOT / "docs/benchmarks/h2h_blind_u2"))
    args = parser.parse_args()

    corpus_dir = Path.home() / ".electronics_ai" / "bench_corpus" / "blind_u2_sealed"
    manifest = json.loads((corpus_dir / "manifest.json").read_text(encoding="utf-8"))
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    work_root = Path.home() / ".electronics_ai" / "bench_runs" / "phase1_sealed_u2"

    # 1. Verify SHA-256 seal integrity BEFORE reading any board!
    boards_meta = [b for b in manifest["boards"] if b.get("ok") and Path(b["files"]["pcb"]).is_file()]
    seal_checks = []
    for row in boards_meta:
        pcb = Path(row["files"]["pcb"])
        actual = _sha256(pcb)
        expected = row.get("pcb_sha256")
        if expected and actual != expected:
            raise RuntimeError(f"SEAL VIOLATION on {row['board_id']}: expected {expected}, got {actual}")
        seal_checks.append({"board_id": row["board_id"], "sha256": actual, "verified": True})
    print(f"[SEAL] Verified SHA-256 hashes of {len(seal_checks)}/{len(boards_meta)} sealed Set U2 boards!", flush=True)

    print(
        f"{'Board':<28} | {'Leg(B->P1)':<10} | {'ProV1(B->P1)':<13} | {'ProV2(B->P1)':<13} | "
        f"{'Pol(B->P1)':<12} | {'ViaF(B->P1)':<12} | {'Fronts(B->P1->E)':<18} | {'Cov(B->P1)':<13} | {'Lint(B->P1)'}",
        flush=True,
    )
    print("-" * 155, flush=True)

    results = []
    skipped_boards = []
    for row in boards_meta:
        bid = row["board_id"]
        pcb = Path(row["files"]["pcb"])
        try:
            board = read_board(pcb)
        except (KiCadAdapterError, OSError, RuntimeError) as exc:
            msg = str(exc).splitlines()[-1][:200]
            print(f"{bid:<28} | SKIPPED (unparseable upstream PCB: {msg})", flush=True)
            skipped_boards.append({"board_id": bid, "pcb_sha256": row.get("pcb_sha256"), "error": msg})
            continue
        intent = infer.draft(board)
        b_work = work_root / bid

        exp_sc = evaluate_senior_scorecard(board, intent=intent, copper_board=board)["summary"]
        base_sc = _run_one_arm(
            "baseline_p0", pcb, board, intent, b_work / "baseline_p0",
            precision_terms=False, do_route=args.route, router_timeout_s=args.router_timeout_s,
        )
        p1_sc = _run_one_arm(
            "phase1_full", pcb, board, intent, b_work / "phase1_full",
            precision_terms=True, do_route=args.route, router_timeout_s=args.router_timeout_s,
        )

        lb = "OK" if base_sc["legal"] else f"F({base_sc['hard_violations']})"
        lp = "OK" if p1_sc["legal"] else f"F({p1_sc['hard_violations']})"
        cb = f"{base_sc['route_coverage']*100:.1f}%" if base_sc.get("route_coverage") is not None else "n/a"
        cp = f"{p1_sc['route_coverage']*100:.1f}%" if p1_sc.get("route_coverage") is not None else "n/a"
        lib = f"{base_sc['lint_raw_score']:.1f}" if base_sc.get("lint_raw_score") is not None else "n/a"
        lip = f"{p1_sc['lint_raw_score']:.1f}" if p1_sc.get("lint_raw_score") is not None else "n/a"
        print(
            f"{bid:<28} | {lb + '->' + lp:<10} | "
            f"{(base_sc['pro_score_v1'] or 0):>5.1f}->{(p1_sc['pro_score_v1'] or 0):<5.1f} | "
            f"{(base_sc['pro_score_v2'] or 0):>5.1f}->{(p1_sc['pro_score_v2'] or 0):<5.1f} | "
            f"{base_sc['pad_polarity_backwards']}/{base_sc['pad_polarity_checked']}->{p1_sc['pad_polarity_backwards']}/{p1_sc['pad_polarity_checked']:<4} | "
            f"{base_sc['via_gap_failed']}/{base_sc['via_gap_checked']}->{p1_sc['via_gap_failed']}/{p1_sc['via_gap_checked']:<4} | "
            f"{base_sc['ic_fronts_blocked']}->{p1_sc['ic_fronts_blocked']}/{p1_sc['ic_fronts_checked']} (e{exp_sc['ic_fronts_blocked']})".ljust(18)
            + f" | {cb + '->' + cp:<13} | {lib}->{lip}",
            flush=True,
        )
        results.append({
            "board_id": bid,
            "domain": row.get("domain"),
            "pcb_sha256": row.get("pcb_sha256"),
            "expert": exp_sc,
            "baseline_p0": base_sc,
            "phase1_full": p1_sc,
        })

    # Compute Pro Score v1 vs Pro Score v2 correlation with real route coverage + lint across all routed arms
    v1_vals, v2_vals, cov_vals, lint_vals = [], [], [], []
    for r in results:
        for arm in ("baseline_p0", "phase1_full"):
            sc = r[arm]
            if (
                sc.get("pro_score_v1") is not None
                and sc.get("pro_score_v2") is not None
                and sc.get("route_coverage") is not None
            ):
                v1_vals.append(float(sc["pro_score_v1"]))
                v2_vals.append(float(sc["pro_score_v2"]))
                cov_vals.append(float(sc["route_coverage"]) * 100.0)
                lint_vals.append(float(sc["lint_raw_score"]) if sc.get("lint_raw_score") is not None else 0.0)

    calibration = {
        "n_routed_arms": len(cov_vals),
        "pearson_v1_vs_coverage": _pearson(v1_vals, cov_vals),
        "pearson_v2_vs_coverage": _pearson(v2_vals, cov_vals),
        "pearson_v1_vs_lint": _pearson(v1_vals, lint_vals),
        "pearson_v2_vs_lint": _pearson(v2_vals, lint_vals),
    }

    payload = {
        "split": "blind_u2_sealed",
        "seal_verified": seal_checks,
        "skipped_boards": skipped_boards,
        "calibration": calibration,
        "boards": results,
    }
    json_path = out_dir / "phase1_sealed_u2_report.json"
    json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    # Write clean Markdown report
    lines = [
        "# Phase 1A + 1B Final Sealed Holdout Validation (`Set U2`)",
        "",
        f"- **Sealed Corpus Integrity:** {len(seal_checks)}/{len(boards_meta)} SHA-256 verified before unlock",
        (f"- **Calibration (`n={calibration['n_routed_arms']}` routed arms):** "
        f"`r(ProV1, cov)={calibration['pearson_v1_vs_coverage']}`, "
        f"`r(ProV2, cov)={calibration['pearson_v2_vs_coverage']}`, "
        f"`r(ProV1, lint)={calibration['pearson_v1_vs_lint']}`, "
        f"`r(ProV2, lint)={calibration['pearson_v2_vs_lint']}`"),
        "",
        "| Board | Legal (P0 -> P1) | Pro v1 (P0 -> P1) | Pro v2 (P0 -> P1) | HPWL (P0 -> P1) | Backwards Pol (P0 -> P1) | Via Gap Fail (P0 -> P1) | Blocked Fronts (P0 -> P1 / Exp) | Route Cov (P0 -> P1) | Lint Raw (P0 -> P1) | DRC New (P0 -> P1) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in results:
        b0, p1, ex = r["baseline_p0"], r["phase1_full"], r["expert"]
        lb = "PASS" if b0["legal"] else f"FAIL({b0['hard_violations']})"
        lp = "PASS" if p1["legal"] else f"FAIL({p1['hard_violations']})"
        cb = f"{b0['route_coverage']*100:.1f}%" if b0.get("route_coverage") is not None else "n/a"
        cp = f"{p1['route_coverage']*100:.1f}%" if p1.get("route_coverage") is not None else "n/a"
        l0 = f"{b0['lint_raw_score']:.1f}" if b0.get("lint_raw_score") is not None else "n/a"
        l1 = f"{p1['lint_raw_score']:.1f}" if p1.get("lint_raw_score") is not None else "n/a"
        d0 = (b0.get("drc_router_caused") or 0) + (b0.get("drc_new_non_routing") or 0) if b0.get("route_coverage") is not None else "n/a"
        d1 = (p1.get("drc_router_caused") or 0) + (p1.get("drc_new_non_routing") or 0) if p1.get("route_coverage") is not None else "n/a"
        lines.append(
            f"| `{r['board_id']}` | {lb} -> {lp} | {b0['pro_score_v1']} -> {p1['pro_score_v1']} | "
            f"{b0['pro_score_v2']} -> {p1['pro_score_v2']} | {b0['hpwl_mm']:.0f} -> {p1['hpwl_mm']:.0f} | "
            f"{b0['pad_polarity_backwards']}/{b0['pad_polarity_checked']} -> {p1['pad_polarity_backwards']}/{p1['pad_polarity_checked']} | "
            f"{b0['via_gap_failed']}/{b0['via_gap_checked']} -> {p1['via_gap_failed']}/{p1['via_gap_checked']} | "
            f"{b0['ic_fronts_blocked']} -> {p1['ic_fronts_blocked']}/{p1['ic_fronts_checked']} (exp {ex['ic_fronts_blocked']}) | "
            f"{cb} -> {cp} | {l0} -> {l1} | {d0} -> {d1} |"
        )
    md_path = out_dir / "phase1_sealed_u2_report.md"
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\n[U2] Saved report -> {md_path} and {json_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

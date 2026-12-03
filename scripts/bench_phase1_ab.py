#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Phase 1A/1B A/B Blind Placement Benchmark on Unseen Set U1 (and Sealed Set U2 when unlocked)."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "eda-agent" / "src"))

from eda_agent.placer.eval.senior_scorecard import evaluate_senior_scorecard
from eda_agent.placer.intent import infer
from eda_agent.placer.io.kicad import read_board
from eda_agent.placer.place.pipeline import solve


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Phase 1 placement precision A/B benchmark.")
    parser.add_argument("--split", default="blind_u1", choices=("blind_u1", "blind_u2_sealed"))
    parser.add_argument("--allow-sealed-u2", action="store_true")
    parser.add_argument("--tag", default="phase1a")
    parser.add_argument("--baseline-json", default=str(REPO_ROOT / "docs/benchmarks/h2h_blind_u1/phase0_unified_scoreboard.json"))
    parser.add_argument("--out-json", default=str(REPO_ROOT / "docs/benchmarks/h2h_blind_u1/phase1a_ab_u1.json"))
    args = parser.parse_args()

    if args.split == "blind_u2_sealed" and not args.allow_sealed_u2:
        raise PermissionError("Refusing to open blind_u2_sealed without --allow-sealed-u2")

    manifest = json.loads((Path.home() / ".electronics_ai" / "bench_corpus" / args.split / "manifest.json").read_text(encoding="utf-8"))
    boards = [b for b in manifest["boards"] if b.get("ok") and Path(b["files"]["pcb"]).is_file()]
    p0_by_id: dict[str, dict] = {}
    bp = Path(args.baseline_json)
    if args.split == "blind_u1" and bp.is_file():
        p0_by_id = {r["board_id"]: r for r in json.loads(bp.read_text(encoding="utf-8")).get("boards", [])}

    print(
        f"{'Board':<27} | {'Leg(P0->New)':<13} | {'Pro(P0->New)':<13} | {'HPWL(P0->New)':<15} | "
        f"{'Xing(P0->New)':<13} | {'Pol(P0->New)':<14} | {'ViaF(P0->New)':<14} | {'Fronts(P0->New->Exp)':<22} | {'t(s)'}",
        flush=True,
    )
    print("-" * 165, flush=True)
    out_rows = []
    for row in boards:
        bid = row["board_id"]
        pcb = Path(row["files"]["pcb"])
        b = read_board(pcb)
        intent = infer.draft(b)
        t0 = time.monotonic()
        placed, info = solve(b, intent=intent, floorplan=True, seed=0)
        dt = round(time.monotonic() - t0, 1)
        fixed = set(info["fixed"])
        exp_sc = evaluate_senior_scorecard(b, intent=intent, copper_board=b, fixed=fixed)["summary"]
        sc = evaluate_senior_scorecard(placed, intent=intent, fixed=fixed)["summary"]
        a0 = (p0_by_id.get(bid) or {}).get("A1_eai")
        if a0:
            l0 = "OK" if a0["legal"] else f"F({a0['hard_violations']})"
            l1 = "OK" if sc["legal"] else f"F({sc['hard_violations']})"
            print(
                f"{bid:<27} | {l0 + '->' + l1:<13} | "
                f"{a0['pro_score_v1']:>5.1f}->{sc['pro_score_v1']:<5.1f} | "
                f"{a0['hpwl_mm']:>6.0f}->{sc['hpwl_mm']:<6.0f} | "
                f"{a0['crossings']:>4}->{sc['crossings']:<6} | "
                f"{a0['pad_polarity_backwards']}/{a0['pad_polarity_checked']}->{sc['pad_polarity_backwards']}/{sc['pad_polarity_checked']:<6} | "
                f"{a0['via_gap_failed']}/{a0['via_gap_checked']}->{sc['via_gap_failed']}/{sc['via_gap_checked']:<6} | "
                f"{a0['ic_fronts_blocked']}->{sc['ic_fronts_blocked']}/{sc['ic_fronts_checked']} (exp {exp_sc['ic_fronts_blocked']})".ljust(22)
                + f" | {dt}s",
                flush=True,
            )
        else:
            l1 = "OK" if sc["legal"] else f"F({sc['hard_violations']})"
            print(
                f"{bid:<27} | {'EXP->' + l1:<13} | "
                f"{exp_sc['pro_score_v1']:>5.1f}->{sc['pro_score_v1']:<5.1f} | "
                f"{exp_sc['hpwl_mm']:>6.0f}->{sc['hpwl_mm']:<6.0f} | "
                f"{exp_sc['crossings']:>4}->{sc['crossings']:<6} | "
                f"{exp_sc['pad_polarity_backwards']}/{exp_sc['pad_polarity_checked']}->{sc['pad_polarity_backwards']}/{sc['pad_polarity_checked']:<6} | "
                f"{exp_sc['via_gap_failed']}/{exp_sc['via_gap_checked']}->{sc['via_gap_failed']}/{sc['via_gap_checked']:<6} | "
                f"{exp_sc['ic_fronts_blocked']}->{sc['ic_fronts_blocked']}/{sc['ic_fronts_checked']}".ljust(22)
                + f" | {dt}s",
                flush=True,
            )
        out_rows.append({
            "board_id": bid,
            "domain": row.get("domain"),
            "tag": args.tag,
            "phase0_a1": a0,
            "new": sc,
            "expert": exp_sc,
            "selected_variant": (info.get("floorplan") or {}).get("selected_variant"),
            "s4_failed": info.get("s4_failed"),
            "wall_s": dt,
        })

    out_p = Path(args.out_json)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(json.dumps(out_rows, indent=2), encoding="utf-8")
    print(f"\n[bench] Saved -> {out_p}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

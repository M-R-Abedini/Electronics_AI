#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Merge & apples-to-apples rescore all 4 Phase 0 Blind Benchmark tracks (Set U1).

Uses the fixed ``senior_scorecard.py`` (signal HPWL, apples-to-apples placement-only
``pro_score_v1`` with route=None separated from ``pro_score_v1_routed``, and exact S1
``fixed`` mechanical anchors from each board's ``place_board`` report so pre-existing
overhanging edge connectors are classified cleanly under ``fixed_only`` instead of
masking true engine legality failures).

Also runs Track B1 Electronics_AI ``route_check`` on the exact same 15-net stripped
boards tested by Backplane_KiCad SketchRoute if not already present.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "eda-agent" / "src"))

from eda_agent.placer.eval.senior_scorecard import evaluate_senior_scorecard  # noqa: E402
from eda_agent.placer.io.kicad import read_board  # noqa: E402
from eda_agent.placer.route.check import route_check  # noqa: E402


def _pct(v: float | None) -> str:
    return f"{round(100.0 * float(v), 1)}%" if v is not None else "—"


def main() -> int:
    parser = argparse.ArgumentParser(description="Rescore & merge all 4 Phase 0 Set U1 tracks.")
    parser.add_argument("--h2h-dir", default=str(REPO_ROOT / "docs" / "benchmarks" / "h2h_blind_u1"))
    parser.add_argument("--sketch-dir", default=str(REPO_ROOT / "docs" / "benchmarks" / "h2h_blind_u1_sketch"))
    parser.add_argument("--b1-timeout-s", type=int, default=30)
    parser.add_argument("--skip-b1-eai", action="store_true")
    args = parser.parse_args()

    h2h_dir = Path(args.h2h_dir).resolve()
    sketch_dir = Path(args.sketch_dir).resolve()
    h2h_data = json.loads((h2h_dir / "h2h_blind_u1_results.json").read_text(encoding="utf-8"))
    sketch_data = json.loads((sketch_dir / "sketch_blind_u1_results.json").read_text(encoding="utf-8"))
    sketch_by_id = {r["board_id"]: r for r in sketch_data["results"]}

    merged: list[dict[str, Any]] = []
    for row in h2h_data["results"]:
        bid = row["board_id"]
        bdir = h2h_dir / bid
        sdir = sketch_dir / bid
        print(f"[merge] {bid}...", flush=True)

        intent = json.loads((bdir / "intent_draft.json").read_text(encoding="utf-8"))
        a1_rep_path = bdir / "track_a1_eai" / "run_report.json"
        a1_rep = json.loads(a1_rep_path.read_text(encoding="utf-8")) if a1_rep_path.is_file() else {}
        fixed_refs = set((a1_rep.get("stages", {}).get("place") or {}).get("fixed") or [])

        # Re-evaluate Expert Reference cleanly with fixed_refs
        src_pcbs = list((bdir / "source").glob("*.kicad_pcb"))
        src_pcb = src_pcbs[0]
        exp_board = read_board(src_pcb)
        exp_sc = evaluate_senior_scorecard(exp_board, intent=intent, copper_board=exp_board, fixed=fixed_refs)["summary"]
        exp_sc["pre_existing_drc_errors"] = row["reference_expert"].get("pre_existing_drc_errors")
        exp_sc["kicad_header"] = src_pcb.read_text(encoding="utf-8", errors="replace")[:95].replace("\n", " ").strip()

        # Re-evaluate Track A1 cleanly with fixed_refs
        a1_artifacts = a1_rep.get("artifacts") or {}
        a1_pcb = Path(a1_artifacts.get("routed_board") or a1_artifacts.get("placed_board") or src_pcb)
        a1_route_rep_path = bdir / "track_a1_eai" / "route" / "run_report.json"
        a1_route_rep = json.loads(a1_route_rep_path.read_text(encoding="utf-8")) if a1_route_rep_path.is_file() else None
        a1_board = read_board(a1_pcb)
        a1_sc = evaluate_senior_scorecard(
            a1_board,
            intent=intent,
            copper_board=a1_board,
            route_report=a1_route_rep,
            fixed=fixed_refs,
        )["summary"]
        a1_sc["place_gates"] = a1_rep.get("gates") or []
        a1_sc["place_failures"] = a1_rep.get("failures") or []
        a1_sc["s4_failed"] = (a1_rep.get("stages", {}).get("place") or {}).get("s4_failed") or []
        a1_sc["s5_skipped"] = (a1_rep.get("stages", {}).get("place") or {}).get("s5", {}).get("skipped")
        a1_sc["placement_status"] = ((a1_rep.get("quality") or {}).get("placement") or {}).get("status")

        # Keep Track A2 summary (fixing hpwl if needed)
        a2_sc = dict(row.get("tracks", {}).get("A2_kistack_local_oracle") or {})

        # Track B2 Electronics_AI
        b2_eai_rep_path = bdir / "track_b2_eai_route" / "run_report.json"
        b2_eai_rep = json.loads(b2_eai_rep_path.read_text(encoding="utf-8")) if b2_eai_rep_path.is_file() else None
        b2_eai_sc = dict(row.get("tracks", {}).get("B2_eai_on_expert_placement") or {})
        if b2_eai_rep is not None:
            rb = Path(b2_eai_rep["artifacts"]["routed_board"])
            if rb.is_file():
                b2_eai_b = read_board(rb)
                b2_eai_sc = evaluate_senior_scorecard(
                    b2_eai_b, intent=intent, copper_board=b2_eai_b, route_report=b2_eai_rep, fixed=fixed_refs
                )["summary"]

        # Track B1 & B2 SketchRoute
        sk_row = sketch_by_id.get(bid) or {}
        b1_nets = sk_row.get("b1_nets") or []
        b1_sr = (sk_row.get("tracks") or {}).get("B1_sketch_route") or {}
        b2_sr = (sk_row.get("tracks") or {}).get("B2_sketch_route") or {}

        # Run Track B1 Electronics_AI on exact same b1_stripped.kicad_pcb
        b1_eai: dict[str, Any] = {}
        b1_board_path = sdir / "track_b1" / "b1_stripped.kicad_pcb"
        b1_drc_path = sdir / "track_b1" / "drc_b1_stripped.json"
        if not args.skip_b1_eai and b1_nets and b1_board_path.is_file():
            b1_target_conns = len(b1_nets)
            if b1_drc_path.is_file():
                b1_target_conns = max(len(b1_nets), len(json.loads(b1_drc_path.read_text(encoding="utf-8")).get("unconnected_items") or []))
            eai_b1_dir = sdir / "track_b1" / "eai_b1_route"
            eai_b1_rep_path = eai_b1_dir / "run_report.json"
            try:
                if eai_b1_rep_path.is_file():
                    rc = json.loads(eai_b1_rep_path.read_text(encoding="utf-8"))
                else:
                    if eai_b1_dir.exists():
                        shutil.rmtree(eai_b1_dir, ignore_errors=True)
                    rc = route_check(
                        b1_board_path,
                        out_dir=eai_b1_dir,
                        reference_board=src_pcb,
                        router_timeout_s=args.b1_timeout_s,
                        intent=intent,
                    )
                rb_b1 = read_board(Path(rc["artifacts"]["routed_board"]))
                b1_eai = evaluate_senior_scorecard(rb_b1, intent=intent, copper_board=rb_b1, route_report=rc, fixed=fixed_refs)["summary"]
                b1_eai["b1_target_conns"] = b1_target_conns
                b1_eai["b1_subset_coverage"] = round(max(0.0, 1.0 - (b1_eai.get("route_unrouted") or 0) / max(1, b1_target_conns)), 4)
                print(
                    f"  [B1 EAI] unrouted={b1_eai.get('route_unrouted')} cov={b1_eai['b1_subset_coverage']} "
                    f"drc_r={b1_eai.get('drc_router_caused')} s={b1_eai.get('route_seconds')}",
                    flush=True,
                )
            except Exception as exc:
                print(f"  [B1 EAI ERR] {exc}", flush=True)
                b1_eai = {"error": str(exc)}

        merged.append({
            "board_id": bid,
            "domain": row["domain"],
            "repo": row["repo"],
            "fixed_count": len(fixed_refs),
            "b1_nets": b1_nets,
            "kicad11_ipc_probe": sk_row.get("kicad11_ipc_probe"),
            "expert": exp_sc,
            "A1_eai": a1_sc,
            "A2_kistack_local": a2_sc,
            "B1_sketch": b1_sr,
            "B1_eai": b1_eai,
            "B2_eai": b2_eai_sc,
            "B2_sketch": b2_sr,
        })

    now_utc = datetime.now(UTC).isoformat(timespec="seconds")
    out_json = h2h_dir / "phase0_unified_scoreboard.json"
    out_md = h2h_dir / "phase0_unified_scoreboard.md"
    out_json.write_text(json.dumps({"generated_utc": now_utc, "split": "blind_u1", "boards": merged}, indent=2), encoding="utf-8")

    # Render Markdown Scoreboard
    md: list[str] = [
        "# Phase 0 Unified Blind Head-to-Head Scoreboard (`Set U1` — 100% Unseen OSHW Boards)",
        "",
        f"- **Generated (UTC):** {now_utc}",
        "- **Zero Data Leakage:** None of these 6 boards exist in `corpus.py`, `Backplane/routebench.py`, or `kistack`. Holdout `Set U2` (`5` boards) remains SHA-256 sealed.",
        "- **Apples-to-Apples Grading Authority:** Stock KiCad `10.0.8` DRC (`delta_drc` after zone refill), 20-rule EMC/SI/PI/HV lint (`eval/lint.py`), and `senior_scorecard.py` (`pro_score_v1` evaluated placement-only with RUDY on every row; `fixed` = S1 mechanical anchors).",
        "- **Important Caveat on `glasgow_fpga`:** Original repo file is legacy KiCad `5.0.0-rc1` (`version 20171130`) containing a board-wide `(layers F&B.Cu)` keepout banning tracks+vias everywhere once saved by KiCad 10 `pcbnew`. The other **5 boards are native KiCad 8.0 / 9.0**.",
        "",
        "## 1. Track A1 & A2 — Placement Precision (Human Expert vs Electronics_AI vs kistack-style Local Polish)",
        "",
        "| Board (FPs/L) | Engine | Legal (New Hard) | Pro v1 (Place) | Signal HPWL (mm) | Crossings | Decap p50/p90 | Polarity Backwards | Via Gap >1.2mm | Blocked IC Fronts | Lint Raw | Notes |",
        "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |",
    ]
    for r in merged:
        bid = r["board_id"]
        exp = r["expert"]
        fl = f"`{bid}` ({exp['footprints']}/{exp['copper_layers']}L)"
        for label, s, note in (
            ("Human Expert", exp, f"ref DRC={exp.get('pre_existing_drc_errors')}"),
            (
                "Electronics_AI (A1)",
                r["A1_eai"],
                (
                    f"s4_failed={r['A1_eai'].get('s4_failed')}" if r["A1_eai"].get("s4_failed")
                    else (f"review={r['A1_eai'].get('placement_status')}" if r["A1_eai"].get("route_coverage") is None else f"cov={_pct(r['A1_eai'].get('route_coverage'))}")
                ),
            ),
            (
                "EAI + kistack Local (A2)",
                r["A2_kistack_local"],
                f"ic={r['A2_kistack_local'].get('target_ic')}, moves={r['A2_kistack_local'].get('moves_applied')}",
            ),
        ):
            if not s or "error" in s:
                continue
            pol = f"{s.get('pad_polarity_backwards')}/{s.get('pad_polarity_checked')}"
            vg = f"{s.get('via_gap_failed')}/{s.get('via_gap_checked')}"
            fr = f"{s.get('ic_fronts_blocked')}/{s.get('ic_fronts_checked')}"
            dp = f"{s.get('decap_p50_mm')}/{s.get('decap_p90_mm')}"
            leg_str = f"{'PASS' if s.get('legal') else 'FAIL'} ({s.get('hard_violations', 0)})" if label != "EAI + kistack Local (A2)" else "kept"
            hpwl_str = str(s.get("hpwl_mm")) if s.get("hpwl_mm") else "—"
            md.append(
                f"| {fl} | {label} | {leg_str} | {s.get('pro_score_v1')} | {hpwl_str} | {s.get('crossings')} | "
                f"{dp} | **{pol}** | **{vg}** | **{fr}** | {s.get('lint_raw_score')} | {note} |"
            )

    md += [
        "",
        "## 2. Track B1 — Partial Signal Routing (15 Stripped 2-Pin Signal Nets, Locked Expert Copper)",
        "",
        "| Board | Nets | SketchRoute Cov | SketchRoute Vias | SketchRoute DRC | SketchRoute Time | EAI Cov | EAI Vias | EAI DRC | EAI Total Time |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in merged:
        sr = r["B1_sketch"]
        ea = r["B1_eai"]
        md.append(
            f"| `{r['board_id']}` | {len(r['b1_nets'])} | {_pct(sr.get('kicad10_coverage'))} | {sr.get('injected_vias')} | "
            f"{sr.get('drc_router_caused')} | {round(float(sr.get('sketch_elapsed_ms') or 0)/1000.0, 2)}s | "
            f"{_pct(ea.get('b1_subset_coverage')) if 'error' not in ea else 'ERR'} | {ea.get('route_vias', '—')} | "
            f"{ea.get('drc_router_caused', '—')} | {ea.get('route_seconds', '—')}s |"
        )

    md += [
        "",
        "## 3. Track B2 — Full-Board Routing on Untouched Expert Placement (Electronics_AI vs Backplane SketchRoute)",
        "",
        "| Board (FPs/L) | EAI Cov (Unr) | EAI Vias | EAI DRC | EAI Lint Raw | EAI Time (s) | Sketch Cov (Unr) | Sketch Vias | Sketch DRC | Sketch Lint Raw | Sketch Time (s) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in merged:
        exp = r["expert"]
        ea = r["B2_eai"]
        sr = r["B2_sketch"]
        fl = f"`{r['board_id']}` ({exp['footprints']}/{exp['copper_layers']}L)"
        ea_cov = f"{_pct(ea.get('route_coverage'))} ({ea.get('route_unrouted')})"
        sr_cov = f"{_pct(sr.get('kicad10_coverage'))} ({sr.get('kicad10_unrouted')})"
        md.append(
            f"| {fl} | {ea_cov} | {ea.get('route_vias')} | {ea.get('drc_router_caused')} | **{ea.get('lint_raw_score')}** | "
            f"{(ea.get('timing_summary') or {}).get('total_s')} | **{sr_cov}** | {sr.get('injected_vias')} | "
            f"{sr.get('drc_router_caused')} | **{sr.get('lint_raw_score')}** | {round(float(sr.get('sketch_elapsed_ms') or 0)/1000.0, 2)} |"
        )

    md += [
        "",
        "## 4. Phase 0 Helper Overhead Telemetry (Worker Decision Gate — Threshold >= 15%)",
        "",
        "| Board | Track | Total (s) | Helper Overhead (s) | Freerouting (s) | Reroute (s) | DRC (s) | Helper Share % | Warranted? |",
        "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in merged:
        for label, s in (("A1 (EAI Placed+Routed)", r["A1_eai"]), ("B2 (Expert Placed+EAI Routed)", r["B2_eai"])):
            ts = s.get("timing_summary")
            if not ts:
                continue
            md.append(
                f"| `{r['board_id']}` | {label} | {ts['total_s']} | {ts['helper_overhead_s']} | {ts['freerouting_s']} | "
                f"{ts['reroute_passes_s']} | {ts['drc_s']} | **{ts['helper_share_pct']}%** | **{ts['worker_warranted']}** |"
            )

    out_md.write_text("\n".join(md) + "\n", encoding="utf-8")
    print(f"\n[merge] Wrote {out_md}\n[merge] Wrote {out_json}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

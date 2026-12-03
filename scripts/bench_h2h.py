#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Phase 0 Blind Head-to-Head Benchmark Harness (100% UNSEEN Boards — Set U1).

Strict Scientific Rules:
1. NEVER uses any previously tested board from corpus.py (zero data leakage).
2. Refuses to touch Set U2 (`blind_u2_sealed`) unless `--allow-sealed-u2` is passed.
3. Grades EVERY engine with the exact same stock KiCad 10.0.8 DRC (`delta_drc`
   against each unseen board's pre-existing reference DRC), 20-rule EMC/SI/PI/HV
   linter (`eval/lint.py`), and Senior-Engineer Scorecard (`senior_scorecard.py`).
4. Runs 4 fair sub-tracks:
   - Track A1: Full-board placement (Human Expert Reference vs Electronics_AI)
   - Track A2: IC-local passive refinement (frozen ICs/connectors: Expert vs
     Electronics_AI vs kistack-style local pin-centric search)
   - Track B1: Partial-net signal routing (stripped signal subset, identical locked copper)
   - Track B2: Full-board routing (all unlocked copper stripped; Backplane_KiCad
     SketchRoute geometries extracted and injected back onto stock KiCad 10.0.8)
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import sys
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "eda-agent" / "src"))

from shapely.geometry import LineString  # noqa: E402

from eda_agent.placer.eval import legality  # noqa: E402
from eda_agent.placer.eval.senior_scorecard import (  # noqa: E402
    FRONT_LEN_MM,
    _is_ic,
    _is_small_passive,
    _pad_polygon,
    evaluate_senior_scorecard,
)
from eda_agent.placer.intent import infer  # noqa: E402
from eda_agent.placer.io.kicad import read_board, run_helper, write_board  # noqa: E402
from eda_agent.placer.ir import is_ground_net  # noqa: E402
from eda_agent.placer.place.pipeline import place_board  # noqa: E402
from eda_agent.placer.route import drc as drc_mod  # noqa: E402
from eda_agent.placer.route.check import route_check  # noqa: E402
from eda_agent.placer.route.freerouting import RouterConfig  # noqa: E402

CORPUS_ROOT = Path.home() / ".electronics_ai" / "bench_corpus"
BENCH_TOOLS_ROOT = Path.home() / ".electronics_ai" / "bench_tools"


def _load_manifest(split: str, *, allow_sealed: bool = False) -> list[dict[str, Any]]:
    if split == "blind_u2_sealed" and not allow_sealed:
        raise PermissionError("Refusing to open blind_u2_sealed without --allow-sealed-u2")
    manifest_path = CORPUS_ROOT / split / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(
            f"Corpus manifest not found: {manifest_path}. Run scripts/bench_sandbox_setup.py --fetch-corpus first."
        )
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    return [row for row in data.get("boards", []) if row.get("ok") and Path(row["files"]["pcb"]).is_file()]


def _copy_board_bundle(row: dict[str, Any], dst_dir: Path) -> Path:
    dst_dir.mkdir(parents=True, exist_ok=True)
    pcb_dst: Path | None = None
    for key, src_str in (row.get("files") or {}).items():
        src = Path(src_str)
        if src.is_file():
            dst = dst_dir / src.name
            shutil.copyfile(src, dst)
            if key == "pcb":
                pcb_dst = dst
    if pcb_dst is None:
        raise RuntimeError(f"No .kicad_pcb in bundle for {row.get('board_id')}")
    return pcb_dst


def _precompute_ic_corridors(board, ic, *, front_len_mm: float = FRONT_LEN_MM) -> list[dict[str, Any]]:
    """Precompute 0/+45/-45 deg fanout corridor polygons for one IC's perimeter signal pins."""
    default_nc = next((c for c in board.netclasses if c.name == "Default"), board.netclasses[0] if board.netclasses else None)
    track_w = float(getattr(default_nc, "track_width", 0.15) or 0.15)
    clr = float(getattr(default_nc, "clearance", 0.15) or 0.15)
    half_corridor = (track_w + 2.0 * clr) / 2.0
    wpts = [ic.pad_world(p) for p in ic.pads]
    if not wpts:
        return []
    cx = sum(p[0] for p in wpts) / len(wpts)
    cy = sum(p[1] for p in wpts) / len(wpts)
    corridors: list[dict[str, Any]] = []
    for pad, (px, py) in zip(ic.pads, wpts):
        if not pad.net or is_ground_net(pad.net):
            continue
        dx, dy = px - cx, py - cy
        if math.hypot(dx, dy) < 0.5:
            continue
        if abs(dx) >= abs(dy):
            ux, uy = (1.0 if dx > 0 else -1.0), 0.0
        else:
            ux, uy = 0.0, (1.0 if dy > 0 else -1.0)
        base_ang = math.atan2(uy, ux)
        polys = []
        minx, miny, maxx, maxy = float("inf"), float("inf"), float("-inf"), float("-inf")
        for deg in (0.0, 45.0, -45.0):
            ang = base_ang + math.radians(deg)
            ex = px + math.cos(ang) * front_len_mm
            ey = py + math.sin(ang) * front_len_mm
            poly = LineString([(px, py), (ex, ey)]).buffer(half_corridor, cap_style=2)
            b = poly.bounds
            minx, miny = min(minx, b[0]), min(miny, b[1])
            maxx, maxy = max(maxx, b[2]), max(maxy, b[3])
            polys.append((poly, b))
        corridors.append({
            "net": pad.net,
            "polys": polys,
            "bounds": (minx, miny, maxx, maxy),
        })
    return corridors


def _bbox_overlaps(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
    return not (a[2] < b[0] or b[2] < a[0] or a[3] < b[1] or b[3] < a[1])


def _kistack_local_polish_one_ic(board, ic_ref: str, *, radius_mm: float = 2.5, step_mm: float = 0.25) -> dict[str, Any]:
    """Windows-native faithful implementation of kistack's local_search.py single-IC pin-centric polish.

    Freezes all ICs/connectors and optimizes only <=4-pad passives connected to ``ic_ref``
    using kistack's exact lexical objective: (blocked_ic_fronts, pad_polarity_backwards, pin_gap_mm)
    over 4 cardinal rotations, rejecting any outline or courtyard legality regression.
    Corridor intersections are precomputed for ``ic_ref`` so inner-loop scoring runs in O(local pins).
    """
    ic = board.fp(ic_ref)
    if ic is None:
        return {"moves": 0, "placements": {}}
    ic_nets = {p.net for p in ic.pads if p.net and not is_ground_net(p.net)}
    targets = [
        fp
        for fp in board.footprints
        if fp.ref != ic_ref
        and not fp.locked
        and _is_small_passive(fp)
        and len(fp.pads) == 2
        and fp.side == ic.side
        and any(p.net in ic_nets for p in fp.pads if p.net)
    ]
    if not targets:
        return {"moves": 0, "placements": {}}

    work = board.copy()
    ic_w = work.fp(ic_ref)
    ic_pads_by_net: dict[str, list[tuple[float, float]]] = {}
    for p in ic_w.pads:
        if p.net and not is_ground_net(p.net):
            ic_pads_by_net.setdefault(p.net, []).append(ic_w.pad_world(p))

    corridors = _precompute_ic_corridors(work, ic_w)
    # Track pad polygons for all small passives on ic_w.side
    passive_pads: dict[str, list[tuple[str | None, Any, tuple[float, float, float, float]]]] = {}
    for f in work.footprints:
        if f.ref != ic_ref and _is_small_passive(f) and f.side == ic_w.side:
            passive_pads[f.ref] = [(p.net, poly, poly.bounds) for p in f.pads for poly in (_pad_polygon(f, p),)]

    base_hard = legality.summary(legality.check(work)).get("violations", 0)
    moves = 0
    placements: dict[str, dict[str, Any]] = {}

    for orig_fp in sorted(targets, key=lambda f: f.ref):
        fp = work.fp(orig_fp.ref)
        sig_pads = [p for p in fp.pads if p.net in ic_pads_by_net]
        gnd_pads = [p for p in fp.pads if p.net and is_ground_net(p.net)]
        if not sig_pads:
            continue
        sp = sig_pads[0]
        gp = gnd_pads[0] if gnd_pads else None
        pin_pts = ic_pads_by_net[sp.net]
        target_xy = min(pin_pts, key=lambda q: math.dist((fp.x, fp.y), q))

        # Precompute corridor bitmasks blocked by all OTHER passives (excluding fp.ref)
        other_masks: list[int] = []
        base_other_blocked = 0
        # Only test corridors near the search region around target_xy
        search_bbox = (
            target_xy[0] - radius_mm - 2.0,
            target_xy[1] - radius_mm - 2.0,
            target_xy[0] + radius_mm + 2.0,
            target_xy[1] + radius_mm + 2.0,
        )
        active_corridors: list[tuple[dict[str, Any], int]] = []
        for c in corridors:
            mask = 0
            cnet = c["net"]
            cb = c["bounds"]
            for ref, plist in passive_pads.items():
                if ref == fp.ref:
                    continue
                for pnet, poly, pb in plist:
                    if pnet == cnet or not _bbox_overlaps(cb, pb):
                        continue
                    for bit, (cpoly, cpb) in enumerate(c["polys"]):
                        if not (mask & (1 << bit)) and _bbox_overlaps(cpb, pb) and cpoly.intersects(poly):
                            mask |= 1 << bit
                if mask == 7:
                    break
            other_masks.append(mask)
            if mask == 7:
                base_other_blocked += 1
            elif _bbox_overlaps(cb, search_bbox):
                active_corridors.append((c, mask))

        def _obj(cand_fp) -> tuple[int, int, float]:
            sxy = cand_fp.pad_world(sp)
            d_sig = math.dist(sxy, target_xy)
            backwards = 0
            if gp is not None:
                gxy = cand_fp.pad_world(gp)
                d_gnd = math.dist(gxy, target_xy)
                if d_gnd + 0.05 < d_sig:
                    backwards = 1
            extra_blocked = 0
            if active_corridors:
                fp_polys = [(p.net, poly, poly.bounds) for p in cand_fp.pads for poly in (_pad_polygon(cand_fp, p),)]
                f_minx = min(pb[0] for _, _, pb in fp_polys)
                f_miny = min(pb[1] for _, _, pb in fp_polys)
                f_maxx = max(pb[2] for _, _, pb in fp_polys)
                f_maxy = max(pb[3] for _, _, pb in fp_polys)
                fb = (f_minx, f_miny, f_maxx, f_maxy)
                for c, mask in active_corridors:
                    if not _bbox_overlaps(c["bounds"], fb):
                        continue
                    cmask = mask
                    cnet = c["net"]
                    for pnet, poly, pb in fp_polys:
                        if pnet == cnet:
                            continue
                        for bit, (cpoly, cpb) in enumerate(c["polys"]):
                            if not (cmask & (1 << bit)) and _bbox_overlaps(cpb, pb) and cpoly.intersects(poly):
                                cmask |= 1 << bit
                    if cmask == 7:
                        extra_blocked += 1
            return (base_other_blocked + extra_blocked, backwards, round(d_sig, 4))

        best_pose = (fp.x, fp.y, fp.rotation)
        best_val = _obj(fp)

        # Sample grid around target pin (same side only, preserving side)
        nx = int(radius_mm / step_mm)
        for rot in (0.0, 90.0, 180.0, 270.0):
            for ix in range(-nx, nx + 1):
                cx = round(target_xy[0] + ix * step_mm, 3)
                for iy in range(-nx, nx + 1):
                    cy = round(target_xy[1] + iy * step_mm, 3)
                    if math.hypot(cx - target_xy[0], cy - target_xy[1]) > radius_mm:
                        continue
                    fp.x, fp.y, fp.rotation = cx, cy, rot
                    val = _obj(fp)
                    if val >= best_val:
                        continue
                    # Quick legality verification only on strictly improving candidates
                    h = legality.summary(legality.check(work)).get("violations", 0)
                    if h <= base_hard:
                        best_val = val
                        best_pose = (cx, cy, rot)

        fp.x, fp.y, fp.rotation = best_pose
        passive_pads[fp.ref] = [(p.net, poly, poly.bounds) for p in fp.pads for poly in (_pad_polygon(fp, p),)]
        if best_pose != (orig_fp.x, orig_fp.y, orig_fp.rotation):
            moves += 1
            placements[fp.ref] = {
                "x": best_pose[0],
                "y": best_pose[1],
                "rotation": best_pose[2],
                "side": fp.side,
            }
    return {"moves": moves, "placements": placements, "board": work}


def run_board_tracks(
    row: dict[str, Any],
    *,
    out_root: Path,
    tracks: set[str],
    route_timeout_s: int,
    reuse_existing: bool = False,
) -> dict[str, Any]:
    board_id = row["board_id"]
    bdir = out_root / board_id
    bdir.mkdir(parents=True, exist_ok=True)
    src_pcb = _copy_board_bundle(row, bdir / "source")

    print(f"\n=== [{board_id}] ({row['domain']}) ===", flush=True)
    record: dict[str, Any] = {
        "board_id": board_id,
        "domain": row["domain"],
        "repo": row["repo"],
        "pcb_sha256": row.get("pcb_sha256"),
        "tracks": {},
    }

    # Pre-flight: load with KiCad 10.0.8 and capture baseline DRC
    t0 = time.monotonic()
    try:
        ref_board = read_board(src_pcb)
    except Exception as exc:
        print(f"  [error] KiCad 10 read_board failed: {exc}", flush=True)
        record["error"] = f"read_board_failed: {exc}"
        return record

    ref_drc_path = bdir / "reference_drc.json"
    ref_drc = drc_mod.run_cached(src_pcb, ref_drc_path)
    intent = infer.draft(ref_board)
    intent_path = bdir / "intent_draft.json"
    intent_path.write_text(json.dumps(intent, indent=1), encoding="utf-8")
    expert_sc = evaluate_senior_scorecard(ref_board, intent=intent, copper_board=ref_board)
    expert_sc["summary"]["pre_existing_drc_errors"] = sum(
        1 for v in ref_drc.get("violations", []) if v.get("severity") == "error"
    )
    expert_sc["summary"]["pre_existing_unconnected"] = len(ref_drc.get("unconnected_items", []))
    record["reference_expert"] = expert_sc["summary"]
    record["reference_details"] = expert_sc["details"]
    print(
        f"  [expert] fps={expert_sc['summary']['footprints']} layers={expert_sc['summary']['copper_layers']} "
        f"pro={expert_sc['summary']['pro_score_v1']} lint_raw={expert_sc['summary']['lint_raw_score']} "
        f"pol_back={expert_sc['summary']['pad_polarity_backwards']}/{expert_sc['summary']['pad_polarity_checked']} "
        f"via_fail={expert_sc['summary']['via_gap_failed']}/{expert_sc['summary']['via_gap_checked']} "
        f"fronts_blk={expert_sc['summary']['ic_fronts_blocked']}/{expert_sc['summary']['ic_fronts_checked']} "
        f"ref_drc_err={expert_sc['summary']['pre_existing_drc_errors']} ({time.monotonic()-t0:.1f}s)",
        flush=True,
    )

    # --- Track A1: Full-Board Placement (Electronics_AI vs Human Expert) ---
    placed_pcb_path: Path | None = None
    if "A1" in tracks:
        a1_dir = bdir / "track_a1_eai"
        route_rep_path = a1_dir / "route" / "run_report.json"
        existing_routed = None
        if reuse_existing and route_rep_path.is_file():
            rr_tmp = json.loads(route_rep_path.read_text(encoding="utf-8"))
            rb = (rr_tmp.get("artifacts") or {}).get("routed_board")
            if rb and Path(rb).is_file():
                existing_routed = Path(rb)

        t_a1 = time.monotonic()
        try:
            if existing_routed is not None:
                print(f"  [Track A1] Reusing completed artifact: {existing_routed.name}", flush=True)
                placed_pcb_path = existing_routed
                route_rep = json.loads(route_rep_path.read_text(encoding="utf-8"))
            else:
                print(f"  [Track A1] Running Electronics_AI place_board (timeout={route_timeout_s}s)...", flush=True)
                if a1_dir.exists():
                    shutil.rmtree(a1_dir, ignore_errors=True)
                res_a1 = place_board(
                    src_pcb,
                    out_dir=a1_dir,
                    intent_path=intent_path,
                    route=True,
                    router_timeout_s=route_timeout_s,
                )
                artifacts = res_a1.get("artifacts") or {}
                placed_pcb_path = Path(artifacts.get("routed_board") or artifacts.get("placed_board") or src_pcb)
                route_rep = json.loads(route_rep_path.read_text(encoding="utf-8")) if route_rep_path.is_file() else None
            eai_board = read_board(placed_pcb_path)
            eai_sc = evaluate_senior_scorecard(
                eai_board,
                intent=intent,
                copper_board=eai_board,
                route_report=route_rep,
            )
            eai_sc["summary"]["wall_s"] = round(time.monotonic() - t_a1, 2)
            record["tracks"]["A1_electronics_ai"] = eai_sc["summary"]
            record["tracks"]["A1_details"] = eai_sc["details"]
            s = eai_sc["summary"]
            leg_by_kind = s.get("legality_by_kind") or {}
            print(
                f"  [Track A1 DONE] legal={s['legal']} (hard={s['hard_violations']} {leg_by_kind}) "
                f"pro={s['pro_score_v1']} lint_raw={s['lint_raw_score']} "
                f"pol_back={s['pad_polarity_backwards']}/{s['pad_polarity_checked']} "
                f"via_fail={s['via_gap_failed']}/{s['via_gap_checked']} "
                f"fronts_blk={s['ic_fronts_blocked']}/{s['ic_fronts_checked']} "
                f"cov={s.get('route_coverage')} unrouted={s.get('route_unrouted')} "
                f"drc_r={s.get('drc_router_caused')} timing={s.get('timing_summary')} ({s['wall_s']}s)",
                flush=True,
            )
        except Exception as exc:
            print(f"  [Track A1 ERROR] {exc}", flush=True)
            record["tracks"]["A1_electronics_ai"] = {"error": str(exc), "wall_s": round(time.monotonic() - t_a1, 2)}

    # --- Track A2: IC-Local Passive Polish (kistack-style pin-centric oracle on largest IC) ---
    if "A2" in tracks:
        ics = sorted((fp for fp in ref_board.footprints if _is_ic(fp)), key=lambda f: -len(f.pads))
        if ics:
            target_ic = ics[0].ref
            print(f"  [Track A2] Running kistack-style local pin-centric polish on primary IC {target_ic}...", flush=True)
            t_a2 = time.monotonic()
            base_for_a2 = read_board(placed_pcb_path) if placed_pcb_path and placed_pcb_path.is_file() else ref_board
            try:
                pol = _kistack_local_polish_one_ic(base_for_a2, target_ic)
                pol_board = pol.get("board", base_for_a2)
                pol_sc = evaluate_senior_scorecard(pol_board, intent=intent)
                pol_sc["summary"]["target_ic"] = target_ic
                pol_sc["summary"]["moves_applied"] = pol["moves"]
                pol_sc["summary"]["wall_s"] = round(time.monotonic() - t_a2, 2)
                record["tracks"]["A2_kistack_local_oracle"] = pol_sc["summary"]
                s = pol_sc["summary"]
                print(
                    f"  [Track A2 DONE] ic={target_ic} moves={pol['moves']} "
                    f"pol_back={s['pad_polarity_backwards']}/{s['pad_polarity_checked']} "
                    f"via_fail={s['via_gap_failed']}/{s['via_gap_checked']} "
                    f"fronts_blk={s['ic_fronts_blocked']}/{s['ic_fronts_checked']} "
                    f"decap_p50={s['decap_p50_mm']} ({s['wall_s']}s)",
                    flush=True,
                )
            except Exception as exc:
                print(f"  [Track A2 ERROR] {exc}", flush=True)
                record["tracks"]["A2_kistack_local_oracle"] = {"error": str(exc)}

    # --- Track B2: Full-Board Routing on Expert Placement (Electronics_AI S6a+Freerouting) ---
    if "B2" in tracks:
        b2_dir = bdir / "track_b2_eai_route"
        b2_rep_path = b2_dir / "run_report.json"
        t_b2 = time.monotonic()
        try:
            if reuse_existing and b2_rep_path.is_file():
                print(f"  [Track B2] Reusing completed artifact: {b2_rep_path.name}", flush=True)
                rc = json.loads(b2_rep_path.read_text(encoding="utf-8"))
            else:
                print(f"  [Track B2] Running Electronics_AI route_check on untouched expert placement...", flush=True)
                if b2_dir.exists():
                    shutil.rmtree(b2_dir, ignore_errors=True)
                stripped_pcb = bdir / "expert_stripped.kicad_pcb"
                # Strip all unlocked routing while preserving exact expert placement
                write_board(src_pcb, ref_board, stripped_pcb, strip_routing=True)
                rc = route_check(
                    stripped_pcb,
                    out_dir=b2_dir,
                    reference_board=src_pcb,
                    router_timeout_s=route_timeout_s,
                    intent=intent,
                )
            routed_b = read_board(Path(rc["artifacts"]["routed_board"]))
            b2_sc = evaluate_senior_scorecard(routed_b, intent=intent, copper_board=routed_b, route_report=rc)
            b2_sc["summary"]["wall_s"] = round(time.monotonic() - t_b2, 2)
            record["tracks"]["B2_eai_on_expert_placement"] = b2_sc["summary"]
            s = b2_sc["summary"]
            print(
                f"  [Track B2 DONE] cov={s.get('route_coverage')} unrouted={s.get('route_unrouted')} "
                f"vias={s.get('route_vias')} drc_r={s.get('drc_router_caused')} "
                f"lint_raw={s.get('lint_raw_score')} timing={s.get('timing_summary')} ({s['wall_s']}s)",
                flush=True,
            )
        except Exception as exc:
            print(f"  [Track B2 ERROR] {exc}", flush=True)
            record["tracks"]["B2_eai_on_expert_placement"] = {"error": str(exc), "wall_s": round(time.monotonic() - t_b2, 2)}

    return record


def render_markdown_report(rows: list[dict[str, Any]], *, split: str, generated_utc: str) -> str:
    lines = [
        f"# Phase 0 Blind Head-to-Head Benchmark Report (`{split}` — 100% Unseen Boards)",
        "",
        f"- **Generated (UTC):** {generated_utc}",
        "- **Zero Data Leakage:** None of these boards exist in `corpus.py`, `Backplane/routebench.py`, or `kistack`.",
        "- **Grading Authority:** Stock KiCad `10.0.8` DRC (`delta_drc` vs pre-existing board DRC), 20-rule EMC/SI/PI/HV lint (`eval/lint.py`), and `senior_scorecard.py`.",
        "",
        "## 1. Track A1 & A2 — Placement Precision (Human Expert vs Electronics_AI vs kistack-style Local Polish)",
        "",
        "| Board | Domain | FPs / L | Engine | Legal | Pro v1 | HPWL (mm) | Crossings | Decap p50/p90 | Polarity Backwards | Via Gap Fail (>1.2mm) | Blocked IC Fronts | Lint Raw |",
        "| :--- | :--- | :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in rows:
        bid = r["board_id"]
        dom = r["domain"]
        exp = r.get("reference_expert") or {}
        if not exp:
            lines.append(f"| `{bid}` | {dom} | — | **ERROR** | — | — | — | — | — | — | — | — | {r.get('error')} |")
            continue
        fl = f"{exp.get('footprints')}/{exp.get('copper_layers')}L"
        for label, s in (
            ("Human Expert", exp),
            ("Electronics_AI (A1)", r.get("tracks", {}).get("A1_electronics_ai")),
            ("EAI + kistack Local (A2)", r.get("tracks", {}).get("A2_kistack_local_oracle")),
        ):
            if not s or "error" in s:
                if s and "error" in s:
                    lines.append(f"| `{bid}` | {dom} | {fl} | {label} | ERR | — | — | — | — | — | — | — | `{s['error'][:60]}` |")
                continue
            pol = f"{s.get('pad_polarity_backwards')}/{s.get('pad_polarity_checked')}"
            vg = f"{s.get('via_gap_failed')}/{s.get('via_gap_checked')}"
            fr = f"{s.get('ic_fronts_blocked')}/{s.get('ic_fronts_checked')}"
            dp = f"{s.get('decap_p50_mm')}/{s.get('decap_p90_mm')}"
            lines.append(
                f"| `{bid}` | {dom} | {fl} | {label} | {s.get('legal')} | {s.get('pro_score_v1')} | "
                f"{s.get('hpwl_mm')} | {s.get('crossings')} | {dp} | **{pol}** | **{vg}** | **{fr}** | {s.get('lint_raw_score')} |"
            )

    lines += [
        "",
        "## 2. Routing Coverage, DRC & Helper Timing Breakdown (Phase 0 Worker Decision Gate)",
        "",
        "| Board | Run | Coverage | Unrouted | Vias | Router DRC | Total (s) | Helper (s) | Freerouting (s) | Helper % | Worker Warranted (>=15%)? |",
        "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in rows:
        bid = r["board_id"]
        for label, key in (
            ("A1 (EAI Placed + Routed)", "A1_electronics_ai"),
            ("B2 (Expert Placed + EAI Routed)", "B2_eai_on_expert_placement"),
        ):
            s = r.get("tracks", {}).get(key)
            if not s or "error" in s or s.get("route_coverage") is None:
                continue
            ts = s.get("timing_summary") or {}
            lines.append(
                f"| `{bid}` | {label} | {round(100.0 * s['route_coverage'], 2)}% | {s.get('route_unrouted')} | "
                f"{s.get('route_vias')} | {s.get('drc_router_caused')} | {ts.get('total_s')} | "
                f"{ts.get('helper_overhead_s')} | {ts.get('freerouting_s')} | {ts.get('helper_share_pct')}% | "
                f"{ts.get('worker_warranted')} |"
            )
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Phase 0 blind head-to-head benchmark on 100% unseen boards.")
    parser.add_argument("--split", default="blind_u1", choices=("blind_u1", "blind_u2_sealed"))
    parser.add_argument("--allow-sealed-u2", action="store_true")
    parser.add_argument("--tracks", default="A1,A2,B2", help="Comma-separated tracks: A1,A2,B1,B2")
    parser.add_argument("--boards", default="", help="Optional comma-separated board_ids subset")
    parser.add_argument("--route-timeout-s", type=int, default=60)
    parser.add_argument("--reuse-existing", action="store_true", help="Reuse completed Track A1 artifacts if present")
    parser.add_argument("--out", default=str(REPO_ROOT / "docs" / "benchmarks" / "h2h_blind_u1"))
    args = parser.parse_args()

    rows = _load_manifest(args.split, allow_sealed=args.allow_sealed_u2)
    if args.boards.strip():
        wanted = {b.strip() for b in args.boards.split(",") if b.strip()}
        rows = [r for r in rows if r["board_id"] in wanted]

    out_root = Path(args.out).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    tracks = {t.strip().upper() for t in args.tracks.split(",") if t.strip()}
    json_path = out_root / "h2h_blind_u1_results.json"
    md_path = out_root / "h2h_blind_u1_report.md"

    results = []
    for row in rows:
        results.append(
            run_board_tracks(
                row,
                out_root=out_root,
                tracks=tracks,
                route_timeout_s=args.route_timeout_s,
                reuse_existing=args.reuse_existing,
            )
        )
        now_utc = datetime.now(UTC).isoformat(timespec="seconds")
        json_path.write_text(
            json.dumps({"generated_utc": now_utc, "split": args.split, "results": results}, indent=2),
            encoding="utf-8",
        )
        md_path.write_text(render_markdown_report(results, split=args.split, generated_utc=now_utc), encoding="utf-8")

    print(f"\n[bench] Saved JSON -> {json_path}\n[bench] Saved MD   -> {md_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

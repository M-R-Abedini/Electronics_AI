#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Phase 0 Blind Head-to-Head Routing Benchmark: Backplane_KiCad 10.99 SketchRoute vs Electronics_AI.

Strict Scientific Isolation & Fairness Rules:
1. Runs ONLY on 100% unseen Set U1 boards (never touches sealed Set U2 without --allow-sealed-u2).
2. Drives Backplane_KiCad 10.99 ``api-server`` strictly inside the isolated sandbox env via
   ``scripts/bench_sketch_worker.py`` (ipc_venv), NEVER touching stock KiCad 10.0.8 config.
3. Extracts ONLY raw copper geometry ``(tracks, arcs, vias)`` over IPC, injects it back onto a
   fresh untouched copy of the stock KiCad 10.0.8 board via ``kicad_pcbnew_helper.py``
   ``macro_apply(..., fill=True)``, and grades EVERY arm with the exact same stock KiCad 10.0.8
   DRC (`delta_drc`), 20-rule EMC/SI/PI/HV lint, and Senior-Engineer Scorecard.
4. Evaluates two fair tracks on untouched human expert placement:
   - Track B1 (Partial Signal Routing — SketchRoute's home turf): strips up to 15 non-power/non-GND
     2-pin signal nets (locking all other expert copper) and races SketchRoute vs Electronics_AI.
   - Track B2 (Full-Board Routing): strips all unlocked copper and runs SketchRoute (60s limit,
     with board fab `min_track_width` neckdown) for direct comparison against Electronics_AI B2.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "eda-agent" / "src"))

from eda_agent.placer.eval.senior_scorecard import evaluate_senior_scorecard  # noqa: E402
from eda_agent.placer.intent import infer  # noqa: E402
from eda_agent.placer.io.kicad import read_board, run_helper, write_board  # noqa: E402
from eda_agent.placer.ir import is_ground_net  # noqa: E402
from eda_agent.placer.route import drc as drc_mod  # noqa: E402
from eda_agent.placer.route.check import route_check  # noqa: E402

CORPUS_ROOT = Path.home() / ".electronics_ai" / "bench_corpus"
BENCH_TOOLS_ROOT = Path.home() / ".electronics_ai" / "bench_tools"
IPC_PYTHON = BENCH_TOOLS_ROOT / "ipc_venv" / "Scripts" / "python.exe"


def _find_backplane_kicad() -> tuple[Path, Path]:
    bp_dir = BENCH_TOOLS_ROOT / "backplane_kicad"
    clis = sorted(bp_dir.rglob("kicad-cli.exe"))
    if not clis:
        raise FileNotFoundError(f"Backplane_KiCad kicad-cli.exe not found under {bp_dir}")
    cli = clis[0]
    root = cli.parent.parent
    desc = root / "share" / "backplane" / "api.desc"
    if not desc.is_file():
        raise FileNotFoundError(f"api.desc not found at {desc}")
    return cli, desc


def _load_manifest(split: str, *, allow_sealed: bool = False) -> list[dict[str, Any]]:
    if split == "blind_u2_sealed" and not allow_sealed:
        raise PermissionError("Refusing to open blind_u2_sealed without --allow-sealed-u2")
    manifest_path = CORPUS_ROOT / split / "manifest.json"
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


def _copy_sidecars(src_pcb: Path, dst_pcb: Path) -> None:
    for suffix in (".kicad_pro", ".kicad_dru"):
        s = src_pcb.with_suffix(suffix)
        if s.is_file():
            shutil.copyfile(s, dst_pcb.with_suffix(suffix))


def _select_b1_signal_nets(board, max_nets: int = 15) -> list[str]:
    """Deterministically select up to ``max_nets`` 2-pin non-power/non-GND routed signal nets."""
    routed_nets = {t["net"] for t in (board.routing or {}).get("tracks", ()) if t.get("net")}
    candidates: list[str] = []
    for net in sorted(board.nets, key=lambda n: n.name):
        name = net.name
        if not name or name not in routed_nets or is_ground_net(name):
            continue
        upper = name.upper()
        if any(k in upper for k in ("VCC", "VDD", "VBUS", "VIN", "VOUT", "+3V", "+5V", "3V3", "5V0", "PWR", "VBAT")):
            continue
        if (net.pads if isinstance(net.pads, int) else len(net.pads)) == 2:
            candidates.append(name)
    return candidates[:max_nets]


def _prepare_b1_board(src_pcb: Path, ref_board, strip_nets: set[str], out_pcb: Path, work_dir: Path) -> Path:
    """Create a Track B1 board where ONLY ``strip_nets`` copper is removed and all other copper is locked."""
    tracks = []
    for t in (ref_board.routing or {}).get("tracks", ()):
        if t.get("net") in strip_nets:
            continue
        pts = t.get("points")
        if not pts:
            pts = [t["start"], t["end"]] if "start" in t and "end" in t else None
        if pts:
            tracks.append({
                "points": pts,
                "width": float(t["width"]),
                "layer": t["layer"],
                "net": t["net"],
            })
    vias = []
    for v in (ref_board.routing or {}).get("vias", ()):
        if v.get("net") in strip_nets:
            continue
        vias.append({
            "x": float(v["x"]),
            "y": float(v["y"]),
            "layers": list(v["layers"]),
            "diameter": float(v["diameter"]),
            "drill": float(v["drill"]),
            "via_type": v.get("via_type", "through"),
            "net": v["net"],
        })
    spec = {
        "strip": "tracks",
        "tracks": tracks,
        "vias": vias,
        "lock": True,
        "fill": True,
    }
    spec_path = work_dir / "b1_prep_spec.json"
    out_json = work_dir / "b1_prep_out.json"
    spec_path.write_text(json.dumps(spec, indent=1), encoding="utf-8")
    run_helper("macro_apply", src_pcb, spec_path, out_pcb, out_json)
    _copy_sidecars(src_pcb, out_pcb)
    return out_pcb


def _inject_and_grade_sketch(
    *,
    base_pcb: Path,
    src_reference_pcb: Path,
    ref_drc: dict[str, Any],
    intent: dict[str, Any],
    sketch_json: dict[str, Any],
    out_dir: Path,
    strip_mode: str,
    total_target_connections: int,
) -> dict[str, Any]:
    """Inject extracted SketchRoute geometry back onto stock KiCad 10.0.8 and grade identically."""
    out_dir.mkdir(parents=True, exist_ok=True)
    copper = sketch_json.get("copper") or {}
    spec = {
        "strip": strip_mode,
        "tracks": copper.get("tracks") or [],
        "vias": copper.get("vias") or [],
        "lock": False,
        "fill": True,
    }
    spec_path = out_dir / "inject_spec.json"
    apply_out = out_dir / "inject_out.json"
    injected_pcb = out_dir / f"{base_pcb.stem}.sketch_injected.kicad_pcb"
    spec_path.write_text(json.dumps(spec, indent=1), encoding="utf-8")
    run_helper("macro_apply", base_pcb, spec_path, injected_pcb, apply_out)
    _copy_sidecars(src_reference_pcb, injected_pcb)

    drc_path = out_dir / "drc_sketch.json"
    routed_drc = drc_mod.run(injected_pcb, drc_path, refill=True)
    exclusions = drc_mod.load_exclusions(src_reference_pcb)
    attr = drc_mod.attribute(routed_drc, ref_drc, exclusions=exclusions).counts()
    unconnected_items = routed_drc.get("unconnected_items") or []
    unrouted_n = len(unconnected_items)
    # Coverage measured strictly by stock KiCad 10.0.8 DRC unconnected_items against stripped ratsnest
    denom = max(1, total_target_connections)
    kicad10_coverage = round(max(0.0, 1.0 - unrouted_n / denom), 4)

    board_ir = read_board(injected_pcb)
    sc = evaluate_senior_scorecard(board_ir, intent=intent, copper_board=board_ir)
    sr = sketch_json.get("sketch_response") or {}
    # Compute total routed copper length in mm
    track_len_mm = 0.0
    for tr in copper.get("tracks") or []:
        pts = tr.get("points") or []
        for a, b in zip(pts, pts[1:]):
            track_len_mm += math.hypot(b[0] - a[0], b[1] - a[1])

    summary = dict(sc["summary"])
    summary.update({
        "sketch_connections": sr.get("connections"),
        "sketch_routed": sr.get("routed"),
        "sketch_failed": sr.get("failed"),
        "sketch_elapsed_ms": sr.get("elapsed_ms"),
        "sketch_wall_s": sr.get("wall_s"),
        "sketch_timed_out": sr.get("timed_out"),
        "sketch_narrowed": sr.get("narrowed"),
        "injected_tracks": len(copper.get("tracks") or []),
        "injected_vias": len(copper.get("vias") or []),
        "track_length_mm": round(track_len_mm, 2),
        "kicad10_unrouted": unrouted_n,
        "kicad10_coverage": kicad10_coverage,
        "drc_router_caused": attr["router_caused"],
        "drc_new_non_routing": attr["new_non_routing"],
        "drc_pre_existing": attr["pre_existing"],
        "drc_failing_by_type": attr["failing_by_type"],
    })
    return summary


def _run_sketch_worker(
    *,
    bp_cli: Path,
    api_desc: Path,
    board_pcb: Path,
    out_json: Path,
    time_limit_ms: int,
    min_track_width_mm: float,
    nets: list[str] | None = None,
    probe_ipc: bool = False,
) -> dict[str, Any]:
    cmd = [
        str(IPC_PYTHON),
        str(REPO_ROOT / "scripts" / "bench_sketch_worker.py"),
        "--kicad-cli", str(bp_cli),
        "--api-desc", str(api_desc),
        "--board", str(board_pcb),
        "--out-json", str(out_json),
        "--time-limit-ms", str(time_limit_ms),
        "--min-track-width-mm", f"{min_track_width_mm:.4f}",
    ]
    if nets:
        cmd += ["--nets", ",".join(nets)]
    if probe_ipc:
        cmd.append("--probe-ipc")
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=max(120, time_limit_ms // 1000 + 60), check=False)
    if res.returncode != 0 or not out_json.is_file():
        raise RuntimeError(f"bench_sketch_worker failed (rc={res.returncode}): {res.stderr.strip()[:400]}")
    return json.loads(out_json.read_text(encoding="utf-8"))


def run_board(
    row: dict[str, Any],
    *,
    out_root: Path,
    bp_cli: Path,
    api_desc: Path,
    route_timeout_s: int,
    run_b1_eai: bool,
    probe_ipc: bool,
) -> dict[str, Any]:
    bid = row["board_id"]
    bdir = out_root / bid
    bdir.mkdir(parents=True, exist_ok=True)
    src_pcb = _copy_board_bundle(row, bdir / "source")
    print(f"\n=== [SketchRoute vs EAI] {bid} ({row['domain']}) ===", flush=True)

    ref_board = read_board(src_pcb)
    ref_drc = drc_mod.run_cached(src_pcb, bdir / "reference_drc.json")
    intent = infer.draft(ref_board)
    min_tw = float(ref_board.rules.get("min_track_width") or 0.125)

    rec: dict[str, Any] = {
        "board_id": bid,
        "domain": row["domain"],
        "footprints": len(ref_board.footprints),
        "copper_layers": len(ref_board.copper_layers),
        "min_track_width_mm": min_tw,
        "tracks": {},
    }

    # --- Track B1: Partial Signal Subset (15 2-pin signal nets stripped, rest locked) ---
    b1_nets = _select_b1_signal_nets(ref_board, max_nets=15)
    rec["b1_nets"] = b1_nets
    if b1_nets:
        b1_dir = bdir / "track_b1"
        b1_dir.mkdir(parents=True, exist_ok=True)
        b1_board = _prepare_b1_board(src_pcb, ref_board, set(b1_nets), b1_dir / "b1_stripped.kicad_pcb", b1_dir)
        b1_stripped_drc = drc_mod.run(b1_board, b1_dir / "drc_b1_stripped.json", refill=True)
        b1_target_conns = max(len(b1_nets), len(b1_stripped_drc.get("unconnected_items") or []))

        # B1-SketchRoute
        try:
            b1_sr_json = _run_sketch_worker(
                bp_cli=bp_cli,
                api_desc=api_desc,
                board_pcb=b1_board,
                out_json=b1_dir / "sketch_b1.json",
                time_limit_ms=route_timeout_s * 1000,
                min_track_width_mm=min_tw,
                nets=b1_nets,
                probe_ipc=probe_ipc,
            )
            if probe_ipc and "ipc_probe" in b1_sr_json:
                rec["kicad11_ipc_probe"] = b1_sr_json["ipc_probe"]
            b1_sr_grade = _inject_and_grade_sketch(
                base_pcb=b1_board,
                src_reference_pcb=src_pcb,
                ref_drc=ref_drc,
                intent=intent,
                sketch_json=b1_sr_json,
                out_dir=b1_dir / "sketch_graded",
                strip_mode="none",
                total_target_connections=b1_target_conns,
            )
            rec["tracks"]["B1_sketch_route"] = b1_sr_grade
            print(
                f"  [B1 SketchRoute] nets={len(b1_nets)} routed={b1_sr_grade['sketch_routed']}/{b1_sr_grade['sketch_connections']} "
                f"k10_unrouted={b1_sr_grade['kicad10_unrouted']} cov={b1_sr_grade['kicad10_coverage']} "
                f"vias={b1_sr_grade['injected_vias']} drc_r={b1_sr_grade['drc_router_caused']} "
                f"ms={b1_sr_grade['sketch_elapsed_ms']}",
                flush=True,
            )
        except Exception as exc:
            print(f"  [B1 SketchRoute ERROR] {exc}", flush=True)
            rec["tracks"]["B1_sketch_route"] = {"error": str(exc)}

        # B1-Electronics_AI (exact same B1 board!)
        if run_b1_eai:
            try:
                eai_b1_dir = b1_dir / "eai_b1_route"
                if eai_b1_dir.exists():
                    shutil.rmtree(eai_b1_dir, ignore_errors=True)
                rc = route_check(
                    b1_board,
                    out_dir=eai_b1_dir,
                    reference_board=src_pcb,
                    router_timeout_s=route_timeout_s,
                    intent=intent,
                )
                rb = read_board(Path(rc["artifacts"]["routed_board"]))
                b1_eai_sc = evaluate_senior_scorecard(rb, intent=intent, copper_board=rb, route_report=rc)
                s = b1_eai_sc["summary"]
                s["b1_target_conns"] = b1_target_conns
                s["b1_subset_coverage"] = round(max(0.0, 1.0 - (s.get("route_unrouted") or 0) / max(1, b1_target_conns)), 4)
                rec["tracks"]["B1_electronics_ai"] = s
                print(
                    f"  [B1 EAI] unrouted={s.get('route_unrouted')} b1_cov={s['b1_subset_coverage']} "
                    f"drc_r={s.get('drc_router_caused')} total_s={s.get('route_seconds')}",
                    flush=True,
                )
            except Exception as exc:
                print(f"  [B1 EAI ERROR] {exc}", flush=True)
                rec["tracks"]["B1_electronics_ai"] = {"error": str(exc)}

    # --- Track B2: Full-Board Routing (all unlocked copper stripped on expert placement) ---
    b2_dir = bdir / "track_b2_sketch"
    b2_dir.mkdir(parents=True, exist_ok=True)
    stripped_pcb = b2_dir / f"{src_pcb.stem}_stripped.kicad_pcb"
    write_board(src_pcb, ref_board, stripped_pcb, strip_routing=True)
    _copy_sidecars(src_pcb, stripped_pcb)
    stripped_drc = drc_mod.run(stripped_pcb, b2_dir / "drc_b2_stripped.json", refill=True)
    b2_target_conns = max(1, len(stripped_drc.get("unconnected_items") or []))

    try:
        b2_sr_json = _run_sketch_worker(
            bp_cli=bp_cli,
            api_desc=api_desc,
            board_pcb=stripped_pcb,
            out_json=b2_dir / "sketch_b2.json",
            time_limit_ms=route_timeout_s * 1000,
            min_track_width_mm=min_tw,
            nets=None,
            probe_ipc=(probe_ipc and "kicad11_ipc_probe" not in rec),
        )
        if probe_ipc and "ipc_probe" in b2_sr_json and "kicad11_ipc_probe" not in rec:
            rec["kicad11_ipc_probe"] = b2_sr_json["ipc_probe"]
        b2_sr_grade = _inject_and_grade_sketch(
            base_pcb=stripped_pcb,
            src_reference_pcb=src_pcb,
            ref_drc=ref_drc,
            intent=intent,
            sketch_json=b2_sr_json,
            out_dir=b2_dir / "sketch_graded",
            strip_mode="none",
            total_target_connections=b2_target_conns,
        )
        b2_sr_grade["stripped_ratsnest_conns"] = b2_target_conns
        rec["tracks"]["B2_sketch_route"] = b2_sr_grade
        print(
            f"  [B2 SketchRoute] routed={b2_sr_grade['sketch_routed']}/{b2_sr_grade['sketch_connections']} "
            f"k10_unrouted={b2_sr_grade['kicad10_unrouted']}/{b2_target_conns} cov={b2_sr_grade['kicad10_coverage']} "
            f"vias={b2_sr_grade['injected_vias']} drc_r={b2_sr_grade['drc_router_caused']} "
            f"lint_raw={b2_sr_grade['lint_raw_score']} ms={b2_sr_grade['sketch_elapsed_ms']}",
            flush=True,
        )
    except Exception as exc:
        print(f"  [B2 SketchRoute ERROR] {exc}", flush=True)
        rec["tracks"]["B2_sketch_route"] = {"error": str(exc)}

    return rec


def render_md(rows: list[dict[str, Any]], *, split: str, generated_utc: str) -> str:
    lines = [
        f"# Phase 0 Blind Routing Head-to-Head: Backplane_KiCad 10.99 SketchRoute vs Electronics_AI (`{split}`)",
        "",
        f"- **Generated (UTC):** {generated_utc}",
        "- **Grading Authority:** Stock KiCad `10.0.8` DRC (`delta_drc` after zone refill) & `eval/lint.py`.",
        "",
        "## Track B1 — Partial Signal Routing (Up to 15 Stripped 2-Pin Signal Nets, Locked Expert Copper)",
        "",
        "| Board | Nets | Engine | KiCad 10 Unrouted | B1 Coverage | Vias | Router DRC | Time |",
        "| :--- | :---: | :--- | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in rows:
        bid = r["board_id"]
        n_nets = len(r.get("b1_nets") or [])
        sr = (r.get("tracks") or {}).get("B1_sketch_route") or {}
        if sr and "error" not in sr:
            lines.append(
                f"| `{bid}` | {n_nets} | Backplane SketchRoute | {sr.get('kicad10_unrouted')} | "
                f"{round(100.0 * float(sr.get('kicad10_coverage') or 0), 1)}% | {sr.get('injected_vias')} | "
                f"{sr.get('drc_router_caused')} | {round(float(sr.get('sketch_elapsed_ms') or 0)/1000.0, 2)}s |"
            )
        ea = (r.get("tracks") or {}).get("B1_electronics_ai") or {}
        if ea and "error" not in ea:
            lines.append(
                f"| `{bid}` | {n_nets} | Electronics_AI (route_check) | {ea.get('route_unrouted')} | "
                f"{round(100.0 * float(ea.get('b1_subset_coverage') or 0), 1)}% | {ea.get('route_vias')} | "
                f"{ea.get('drc_router_caused')} | {ea.get('route_seconds')}s |"
            )

    lines += [
        "",
        "## Track B2 — Full-Board Routing on Untouched Expert Placement (Backplane SketchRoute Graded on KiCad 10.0.8)",
        "",
        "| Board | FPs/L | Sketch Routed | KiCad 10 Unrouted | KiCad 10 Cov | Vias | Length (mm) | Router DRC | DRC Types | Lint Raw | Time (s) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- | :---: | :---: |",
    ]
    for r in rows:
        bid = r["board_id"]
        fl = f"{r['footprints']}/{r['copper_layers']}L"
        sr = (r.get("tracks") or {}).get("B2_sketch_route") or {}
        if not sr or "error" in sr:
            lines.append(f"| `{bid}` | {fl} | ERR | — | — | — | — | — | `{sr.get('error', '')[:45]}` | — | — |")
            continue
        dt = ", ".join(f"{k}:{v}" for k, v in (sr.get("drc_failing_by_type") or {}).items()) or "none"
        lines.append(
            f"| `{bid}` | {fl} | {sr.get('sketch_routed')}/{sr.get('sketch_connections')} | "
            f"{sr.get('kicad10_unrouted')}/{sr.get('stripped_ratsnest_conns')} | "
            f"{round(100.0 * float(sr.get('kicad10_coverage') or 0), 1)}% | {sr.get('injected_vias')} | "
            f"{sr.get('track_length_mm')} | **{sr.get('drc_router_caused')}** | `{dt}` | "
            f"{sr.get('lint_raw_score')} | {round(float(sr.get('sketch_elapsed_ms') or 0)/1000.0, 2)}s |"
        )
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Track B1/B2 SketchRoute blind benchmark graded on KiCad 10.0.8.")
    parser.add_argument("--split", default="blind_u1", choices=("blind_u1", "blind_u2_sealed"))
    parser.add_argument("--allow-sealed-u2", action="store_true")
    parser.add_argument("--boards", default="")
    parser.add_argument("--route-timeout-s", type=int, default=60)
    parser.add_argument("--skip-b1-eai", action="store_true")
    parser.add_argument("--out", default=str(REPO_ROOT / "docs" / "benchmarks" / "h2h_blind_u1_sketch"))
    args = parser.parse_args()

    bp_cli, api_desc = _find_backplane_kicad()
    rows = _load_manifest(args.split, allow_sealed=args.allow_sealed_u2)
    if args.boards.strip():
        wanted = {b.strip() for b in args.boards.split(",") if b.strip()}
        rows = [r for r in rows if r["board_id"] in wanted]

    out_root = Path(args.out).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    json_path = out_root / "sketch_blind_u1_results.json"
    md_path = out_root / "sketch_blind_u1_report.md"

    results = []
    for idx, row in enumerate(rows):
        results.append(
            run_board(
                row,
                out_root=out_root,
                bp_cli=bp_cli,
                api_desc=api_desc,
                route_timeout_s=args.route_timeout_s,
                run_b1_eai=not args.skip_b1_eai,
                probe_ipc=(idx == 0),
            )
        )
        now_utc = datetime.now(UTC).isoformat(timespec="seconds")
        json_path.write_text(
            json.dumps({"generated_utc": now_utc, "split": args.split, "results": results}, indent=2),
            encoding="utf-8",
        )
        md_path.write_text(render_md(results, split=args.split, generated_utc=now_utc), encoding="utf-8")

    print(f"\n[sketch-bench] Saved JSON -> {json_path}\n[sketch-bench] Saved MD   -> {md_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

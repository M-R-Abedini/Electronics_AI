#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Phase 2 Verification & Benchmark Suite:
1. End-to-end Python+Rust `TiledGridRouter` (4 ported pns_sketch_router techniques) vs legacy
   `Window.raster + ndimage.binary_dilation + grid_astar` on real unseen `Set U1` boards.
2. S6a + per-layer `PairRule` + `bus_match` `net_layer_rules` / C3 non-regression check on `Set U1`.
3. Live SWIG-free `Kicad11IpcBackend` + real Freerouting `.dsn -> .ses -> ses_ipc_import -> RefillZones -> DRC`
   end-to-end roundtrip on a real unseen `Set U1` board (`adum3165_usb_isolator`).
"""

from __future__ import annotations

import json
import math
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import numpy as np
import placer_core
from eda_agent.placer.intent.infer import draft
from eda_agent.placer.io import backend, kicad, kicad11_ipc
from eda_agent.placer.route import bus_match, drc, dsn, freerouting, pairs, s6a
from eda_agent.placer.route.copper import pad_layers, pad_polygon
from scipy import ndimage

CORPUS_U1 = Path.home() / ".electronics_ai" / "bench_corpus" / "blind_u1"
OUT_PATH = Path("docs/benchmarks/phase2/phase2_routing_benchmark.json")


def _pick_two_pin_signal_nets(board, limit: int = 8) -> list[tuple[str, tuple[float, float], str, tuple[float, float], str]]:
    """Select deterministic 2-pin non-power nets for apples-to-apples grid router benchmarking."""
    from eda_agent.placer.ir import is_power_net

    all_layers = [cl.canonical for cl in sorted(board.copper_layers, key=lambda c: c.index)]
    by_net: dict[str, list[tuple[Any, Any]]] = {}
    for fp in board.footprints:
        for p in fp.pads:
            if p.net and not is_power_net(p.net):
                by_net.setdefault(p.net, []).append((fp, p))
    picked = []
    for net in sorted(by_net):
        items = by_net[net]
        if len(items) != 2:
            continue
        (fa, pa), (fb, pb) = items
        la = pad_layers(fa, pa, all_layers)
        lb = pad_layers(fb, pb, all_layers)
        if not la or not lb:
            continue
        xy_a, xy_b = fa.pad_world(pa), fb.pad_world(pb)
        if math.dist(xy_a, xy_b) < 2.0:
            continue
        picked.append((net, xy_a, la[0], xy_b, lb[0]))
        if len(picked) >= limit:
            break
    return picked


def bench_tiled_vs_legacy_on_board(board_path: Path, name: str) -> dict[str, Any]:
    """Benchmark legacy bitmap A* (raster + binary_dilation + grid_astar) vs TiledGridRouter."""
    board = kicad.read_board(board_path)
    nets = _pick_two_pin_signal_nets(board, limit=8)
    layers = [cl.canonical for cl in sorted(board.copper_layers, key=lambda c: c.index) if cl.canonical in ("F.Cu", "B.Cu")]
    if len(layers) < 2:
        layers = [cl.canonical for cl in sorted(board.copper_layers, key=lambda c: c.index)][:2]
    layer_idx = {ly: i for i, ly in enumerate(layers)}
    ob = board.outline_box
    if ob is None or not nets:
        return {"board": name, "skipped": True}

    x0, y0, x1, y1 = ob
    res = 0.05
    win = pairs.Window(board, (x0, y0, x1, y1), layers, res=res)
    nc = next((c for c in board.netclasses if c.name == "Default"), board.netclasses[0])
    rule = pairs.PairRule(
        width=max(0.15, float(nc.track_width or 0.15)),
        gap=max(0.15, float(nc.clearance or 0.15)),
        clearance=max(0.125, float(nc.clearance or 0.125)),
        via_d=max(0.45, float(nc.via_diameter or 0.50)),
        via_drill=max(0.20, float(nc.via_drill or 0.25)),
    )

    # 1. Legacy pipeline: build Shapely obstacle masks + ndimage.binary_dilation + grid_astar per net
    t_leg0 = time.perf_counter()
    leg_ok = 0
    for net, xy_a, la, xy_b, lb in nets:
        if la not in layer_idx or lb not in layer_idx:
            continue
        raw = pairs.obstacles(board, win, rule, [], skip_pad_nets={net}, skip_copper_nets={net})
        blocked = {
            lay: ndimage.binary_dilation(m, structure=pairs._disk(rule.width / 2.0 / win.res))
            for lay, m in raw.items()
        }
        union = np.zeros((win.ny, win.nx), bool)
        for m in raw.values():
            union |= m
        via_ok = (~ndimage.binary_dilation(union, structure=pairs._disk(rule.via_d / 2.0 / win.res))).astype(np.uint8)
        si, sj = win.cell(*xy_a)
        ei, ej = win.cell(*xy_b)
        si, sj = max(0, min(win.nx - 1, si)), max(0, min(win.ny - 1, sj))
        ei, ej = max(0, min(win.nx - 1, ei)), max(0, min(win.ny - 1, ej))
        blocked[la][sj, si] = False
        blocked[lb][ej, ei] = False
        stack = np.stack([blocked[lay] for lay in layers]).astype(np.uint8)
        p = placer_core.grid_astar(
            win.nx, win.ny, len(layers), stack.tobytes(), via_ok.tobytes(),
            [(si, sj, layer_idx[la])], [(ei, ej, layer_idx[lb])],
            40.0, 2.0, 6.0, 2_000_000,
        )
        if p is not None:
            leg_ok += 1
    legacy_ms = (time.perf_counter() - t_leg0) * 1000.0

    # 2. Phase 2 TiledGridRouter: build 1 mm tiled field ONCE, route all nets with free pad exit + neckdown
    t_tile0 = time.perf_counter()
    router = placer_core.TiledGridRouter(win.x0, win.y0, win.res, win.nx, win.ny, len(layers), 1.0)
    edge_clr = float(board.rules.get("copper_edge_clearance") or 0.25)
    router.set_board_inner_bounds(x0 + edge_clr, y0 + edge_clr, x1 - edge_clr, y1 - edge_clr)
    net_ids: dict[str, int] = {}
    for fp in board.footprints:
        for pad in fp.pads:
            nid = net_ids.setdefault(pad.net or "", len(net_ids) + 1) if pad.net else -1
            px, py = fp.pad_world(pad)
            p_lyrs = pad_layers(fp, pad, layers)
            lmask = 0
            for pl in p_lyrs:
                if pl in layer_idx:
                    lmask |= 1 << layer_idx[pl]
            if lmask == 0:
                continue
            if pad.shape == "circle":
                router.add_circle(px, py, 0.5 * max(pad.size[0], pad.size[1]), lmask, nid)
            else:
                ang_deg = (fp.rotation + pad.rotation) % 360.0
                rem = ang_deg % 90.0
                if min(rem, 90.0 - rem) > 1e-3 and hasattr(router, "add_oriented_rect"):
                    router.add_oriented_rect(
                        float(px), float(py), float(0.5 * pad.size[0]), float(0.5 * pad.size[1]),
                        float(ang_deg), lmask, nid,
                    )
                else:
                    bx0, by0, bx1, by1 = pad_polygon(fp, pad, 0.0).bounds
                    router.add_rect(bx0, by0, bx1, by1, lmask, nid)
            if pad.drill and pad.drill[0] > 0:
                router.add_drill_hole(px, py, 0.5 * max(pad.drill), nid)

    tile_ok = 0
    narrowed_total = 0
    for net, xy_a, la, xy_b, lb in nets:
        if la not in layer_idx or lb not in layer_idx:
            continue
        si, sj = win.cell(*xy_a)
        ei, ej = win.cell(*xy_b)
        si, sj = max(0, min(win.nx - 1, si)), max(0, min(win.ny - 1, sj))
        ei, ej = max(0, min(win.nx - 1, ei)), max(0, min(win.ny - 1, ej))
        nid = net_ids.get(net, -1)
        res_r = router.route(
            [(si, sj, layer_idx[la])],
            [(ei, ej, layer_idx[lb])],
            net_id=nid,
            nominal_width_mm=rule.width,
            min_track_width_mm=max(0.09, float(board.rules.get("min_track_width") or 0.10)),
            clearance_mm=rule.clearance,
            via_diameter_mm=rule.via_d,
            via_drill_mm=rule.via_drill,
            hole_clearance_mm=float(board.rules.get("hole_to_hole") or 0.25),
            allow_via=True,
            free_exit_mm=0.30,
            bidirectional=True,
            heuristic_weight=1.15,
        )
        if res_r is not None:
            tile_ok += 1
            narrowed_total += int(res_r["narrowed_cells"])
    tiled_ms = (time.perf_counter() - t_tile0) * 1000.0
    speedup = legacy_ms / max(tiled_ms, 1e-6)

    # 3. Also run S6a plan + verify saved_net_layer_rule_violations == 0
    intent = draft(board)
    s6a_out = s6a.plan(board, intent)
    nlr_viol = bus_match.violations_for_net_layer_rules(s6a_out["copper"], board, intent)

    return {
        "board": name,
        "grid_cells": [win.nx, win.ny, len(layers)],
        "nets_tested": len(nets),
        "legacy_routed": leg_ok,
        "tiled_routed": tile_ok,
        "tiled_narrowed_cells": narrowed_total,
        "legacy_ms": round(legacy_ms, 2),
        "tiled_ms": round(tiled_ms, 2),
        "speedup_x": round(speedup, 2),
        "s6a_copper_items": len(s6a_out["copper"]),
        "s6a_saved_net_layer_rule_violations": len(nlr_viol),
    }


def bench_live_kicad11_freerouting_roundtrip(board_path: Path) -> dict[str, Any]:
    """End-to-end SWIG-free KiCad 10.99 IPC -> DSN -> real Freerouting -> ses_ipc_import -> RefillZones -> DRC."""
    cli11 = kicad11_ipc.find_kicad11_cli()
    if cli11 is None or kicad11_ipc.find_ipc_python() is None or not board_path.is_file():
        return {"skipped": True}

    bk = backend.Kicad11IpcBackend(cli_path=cli11)
    with tempfile.TemporaryDirectory(prefix="eai_p2_k11_rt_") as tmp_s:
        tmp = Path(tmp_s)
        work_board = tmp / board_path.name
        shutil.copy2(board_path, work_board)
        for ext in (".kicad_pro", ".kicad_dru"):
            side = board_path.with_suffix(ext)
            if side.is_file():
                shutil.copy2(side, work_board.with_suffix(ext))

        # 0. Baseline isolated KiCad 10.99 DRC on original board for honest attribution
        drc_env = backend.build_isolated_kicad_env(cli11.parent.parent, tmp / "drc_sandbox")
        base_drc_json = tmp / "drc_baseline.json"
        subprocess.run(
            [str(cli11), "pcb", "drc", "--format", "json", "--output", str(base_drc_json), str(work_board)],
            capture_output=True, text=True, timeout=60, env=drc_env, check=False,
        )
        base_drc = json.loads(base_drc_json.read_text(encoding="utf-8")) if base_drc_json.is_file() else {}
        base_errors = [v for v in base_drc.get("violations", []) if v.get("severity") == "error"]

        # 1. Strip routing via IPC write_board (now includes unlocked copper gr_poly parity!)
        t0 = time.perf_counter()
        ir_b = bk.read_board(work_board)
        stripped = tmp / "stripped.kicad_pcb"
        bk.write_board(work_board, ir_b, stripped, strip_routing=True)
        for ext in (".kicad_pro", ".kicad_dru"):
            side = work_board.with_suffix(ext)
            if side.is_file():
                shutil.copy2(side, stripped.with_suffix(ext))
        t_strip = time.perf_counter() - t0

        # 2. Export DSN natively + apply production DSN conditioning (planes, hole clearances, VIPPO, via restrictions)
        t1 = time.perf_counter()
        dsn_path = tmp / "board.dsn"
        planes_json = tmp / "planes.json"
        planes_json.write_text("{}", encoding="utf-8")
        bk.export_dsn(stripped, planes_json, tmp / "prep.kicad_pcb", dsn_path, tmp / "prep.json")
        ir_s = ir_b
        dsn_text = dsn_path.read_text(encoding="utf-8")
        nc = next((c for c in ir_s.netclasses if c.name == "Default"), ir_s.netclasses[0] if ir_s.netclasses else None)
        eff_clr = max(float(getattr(nc, "clearance", 0.15) or 0.15), float(ir_s.rules.get("min_clearance") or 0.15))
        eff_via_d = max(float(getattr(nc, "via_diameter", 0.50) or 0.50), float(ir_s.rules.get("min_via_diameter") or 0.45))
        eff_via_dr = max(float(getattr(nc, "via_drill", 0.25) or 0.25), float(ir_s.rules.get("min_via_drill") or 0.20))
        hole_clr_mm = float(ir_s.rules.get("hole_clearance") or 0.25)
        hole_to_hole_mm = float(ir_s.rules.get("hole_to_hole") or 0.25)
        edge_clr_mm = float(ir_s.rules.get("copper_edge_clearance") or 0.30)
        dsn_text, _ = dsn.enforce_via_hole_clearances(
            dsn_text,
            hole_clearance_mm=hole_clr_mm,
            hole_to_hole_mm=hole_to_hole_mm,
            via_diameter_mm=eff_via_d,
            via_drill_mm=eff_via_dr,
            copper_clearance_mm=eff_clr,
        )
        dsn_text, _ = dsn.enable_vippo_attach(dsn_text, layer_count=len(ir_s.copper_layers), board=ir_s)
        dsn_text, _ = dsn.restrict_structure_vias(dsn_text, layer_count=len(ir_s.copper_layers))
        dsn_path.write_text(dsn_text, encoding="utf-8", newline="\n")
        t_dsn = time.perf_counter() - t1

        # 3. Route with real Freerouting CLI (production clearances, 60s budget)
        ses_path = tmp / "board.ses"
        log_path = tmp / "freerouting.log"
        min_tw_um = round(max(0.10, float(ir_s.rules.get("min_track_width") or 0.15)) * 1000.0, 3)
        cfg = freerouting.RouterConfig(
            neck_width_um=min_tw_um,
            copper_to_edge_clearance_um=round(edge_clr_mm * 1000.0, 3),
            hole_clearance_um=round(hole_clr_mm * 1000.0, 3),
            max_passes=25,
            timeout_s=60,
        )
        fr_res = freerouting.route(dsn_path, ses_path, log_path, cfg)

        # 4. Import REAL Freerouting .ses via SWIG-free ses_ipc_import + RefillZones
        t2 = time.perf_counter()
        routed_pcb = tmp / "routed_1099.kicad_pcb"
        imp_raw = bk.import_ses(stripped, ses_path, routed_pcb, tmp / "import.json")
        imp = json.loads(imp_raw)
        t_import = time.perf_counter() - t2

        # 5. Run isolated KiCad 10.99 CLI DRC on routed board + baseline attribution
        drc_json = tmp / "drc.json"
        subprocess.run(
            [str(cli11), "pcb", "drc", "--format", "json", "--output", str(drc_json), str(routed_pcb)],
            capture_output=True, text=True, timeout=60, env=drc_env, check=False,
        )
        drc_data = json.loads(drc_json.read_text(encoding="utf-8")) if drc_json.is_file() else {}
        drc_errors = [v for v in drc_data.get("violations", []) if v.get("severity") == "error"]
        unconnected = drc_data.get("unconnected_items", [])
        exclusions = drc.load_exclusions(work_board)
        attr = drc.attribute(drc_data, base_drc, exclusions=exclusions)

        return {
            "board": board_path.name,
            "swig_used": False,
            "production_dsn_conditioned": True,
            "strip_s": round(t_strip, 2),
            "dsn_export_s": round(t_dsn, 2),
            "dsn_bytes": dsn_path.stat().st_size if dsn_path.is_file() else 0,
            "freerouting_s": round(fr_res.seconds, 2),
            "freerouting_passes": fr_res.passes,
            "freerouting_stop": fr_res.stop_reason,
            "ses_ipc_import_s": round(t_import, 2),
            "created_tracks": imp.get("created_tracks", 0),
            "created_vias": imp.get("created_vias", 0),
            "via_specs_written": imp.get("via_specs_written", {}),
            "drc_baseline_errors": len(base_errors),
            "drc_raw_errors": len(drc_errors),
            "drc_router_caused": len(attr.router),
            "drc_new_non_routing": len(attr.new_other),
            "drc_router_types": sorted({v.get("type", "") for v in attr.router}),
            "drc_error_types": sorted({v.get("type", "") for v in drc_errors}),
            "unconnected_items": len(unconnected),
        }


def main() -> int:
    targets = [
        ("adum3165_usb_isolator", CORPUS_U1 / "adum3165_usb_isolator" / "ADUMx165_USB_Isolator.kicad_pcb"),
        ("antmicro_usbc_pd", CORPUS_U1 / "antmicro_usbc_pd" / "usb-c-power-adapter.kicad_pcb"),
        ("ch32v305_uac2_dac", CORPUS_U1 / "ch32v305_uac2_dac" / "HSDAC.kicad_pcb"),
        ("electroniccats_catsniffer", CORPUS_U1 / "electroniccats_catsniffer" / "CatSniffer.kicad_pcb"),
    ]
    rows = []
    for name, path in targets:
        if not path.is_file():
            continue
        print(f"[bench] {name} ...", flush=True)
        row = bench_tiled_vs_legacy_on_board(path, name)
        rows.append(row)
        print(
            f"  legacy={row.get('legacy_ms')} ms ({row.get('legacy_routed')}/{row.get('nets_tested')}) | "
            f"tiled={row.get('tiled_ms')} ms ({row.get('tiled_routed')}/{row.get('nets_tested')}) | "
            f"speedup={row.get('speedup_x')}x | s6a_nlr_viol={row.get('s6a_saved_net_layer_rule_violations')}",
            flush=True,
        )

    print("[bench] Live SWIG-free KiCad 10.99 IPC + Freerouting roundtrip on adum3165_usb_isolator ...", flush=True)
    rt = bench_live_kicad11_freerouting_roundtrip(
        CORPUS_U1 / "adum3165_usb_isolator" / "ADUMx165_USB_Isolator.kicad_pcb"
    )
    print(f"  roundtrip: {json.dumps(rt)}", flush=True)

    summary = {
        "phase": "Phase 2",
        "tiled_vs_legacy_u1": rows,
        "mean_speedup_x": round(sum(r["speedup_x"] for r in rows if "speedup_x" in r) / max(1, len(rows)), 2),
        "all_s6a_nlr_zero": all(r.get("s6a_saved_net_layer_rule_violations", 0) == 0 for r in rows),
        "kicad11_live_freerouting_roundtrip": rt,
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"[bench] Saved {OUT_PATH}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

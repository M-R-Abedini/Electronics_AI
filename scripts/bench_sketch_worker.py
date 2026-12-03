#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Isolated KiCad 10.99 / Backplane_KiCad IPC worker (runs inside sandbox ipc_venv).

Starts an isolated ``kicad-cli.exe api-server`` subprocess with sandboxed APPDATA/TEMP/KICAD
environment variables (never touching stock KiCad 10.0.8 user config), opens a disposable
board copy via KiCad IPC protobuf, probes KiCad 11 IPC capabilities (GetBoardStackup,
GetCustomDesignRules, RunBoardJobExportSpecctraDsn), runs Backplane ``SketchRoute``, and
exports ONLY raw routed copper geometries ``(tracks, arcs, vias)`` to JSON so the caller
can inject them onto stock KiCad 10.0.8 for apples-to-apples DRC/lint grading.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

import pynng
from google.protobuf import any_pb2, descriptor_pb2, descriptor_pool, message_factory

NM_PER_MM = 1_000_000.0

# KiCad BoardLayer enum name -> KiCad S-expr layer name
_LAYER_PREFIX_MAP = {
    "BL_F_Cu": "F.Cu",
    "BL_B_Cu": "B.Cu",
}


def _layer_enum_to_name(pool: descriptor_pool.DescriptorPool, num: int) -> str:
    enum_desc = pool.FindEnumTypeByName("kiapi.board.types.BoardLayer")
    val = enum_desc.values_by_number.get(num)
    if val is None:
        return "F.Cu"
    name = val.name
    if name in _LAYER_PREFIX_MAP:
        return _LAYER_PREFIX_MAP[name]
    if name.startswith("BL_In") and name.endswith("_Cu"):
        # BL_In1_Cu -> In1.Cu
        mid = name[3:-3]
        return f"{mid}.Cu"
    if name.startswith("BL_"):
        return name[3:].replace("_", ".")
    return "F.Cu"


def _via_type_enum_to_name(num: int) -> str:
    return {1: "through", 2: "blind_buried", 3: "micro", 4: "blind_buried", 5: "blind_buried"}.get(num, "through")


class KiCad11IpcClient:
    """Dynamic protobuf + pynng REQ0 client driven directly by api.desc."""

    def __init__(self, desc_path: Path, socket_uri: str, *, timeout_ms: int = 120_000) -> None:
        self.fds = descriptor_pb2.FileDescriptorSet()
        self.fds.ParseFromString(desc_path.read_bytes())
        self.pool = descriptor_pool.DescriptorPool()
        for file_proto in self.fds.file:
            self.pool.Add(file_proto)

        self.socket_uri = socket_uri
        self.token = ""
        self.client_name = "electronics-ai-bench"
        self.sock = pynng.Req0(recv_timeout=timeout_ms, send_timeout=30_000)
        self.sock.dial(socket_uri, block=True)

    def close(self) -> None:
        try:
            self.sock.close()
        except Exception:
            pass

    def msg_cls(self, full_name: str):
        desc = self.pool.FindMessageTypeByName(full_name)
        return message_factory.GetMessageClass(desc)

    def call(self, req_msg, resp_full_name: str | None = None):
        ApiRequest = self.msg_cls("kiapi.common.ApiRequest")
        ApiResponse = self.msg_cls("kiapi.common.ApiResponse")
        env = ApiRequest()
        env.header.kicad_token = self.token
        env.header.client_name = self.client_name
        env.message.Pack(req_msg)
        self.sock.send(env.SerializeToString())
        raw = self.sock.recv()
        resp = ApiResponse()
        resp.ParseFromString(raw)
        if resp.header.kicad_token:
            self.token = resp.header.kicad_token
        if resp.status.status != 1:  # AS_OK == 1
            raise RuntimeError(f"IPC error status={resp.status.status}: {resp.status.error_message}")
        if resp_full_name is None:
            return resp
        out = self.msg_cls(resp_full_name)()
        if resp.message.value:
            resp.message.Unpack(out)
        return out


def _isolated_env(sandbox_dir: Path) -> dict[str, str]:
    env = dict(os.environ)
    for k in list(env):
        if k.upper().startswith("KICAD"):
            env.pop(k, None)
    cfg = sandbox_dir / "config"
    cache = sandbox_dir / "cache"
    tmp = sandbox_dir / "tmp"
    for d in (cfg, cache, tmp):
        d.mkdir(parents=True, exist_ok=True)
    env["APPDATA"] = str(cfg)
    env["LOCALAPPDATA"] = str(cache)
    env["KICAD_CONFIG_HOME"] = str(cfg)
    env["TEMP"] = str(tmp)
    env["TMP"] = str(tmp)
    return env


def _wait_for_ipc(desc_path: Path, socket_uri: str, proc: subprocess.Popen, timeout_s: float = 20.0) -> KiCad11IpcClient:
    deadline = time.monotonic() + timeout_s
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out, err = proc.communicate(timeout=2)
            raise RuntimeError(f"api-server exited prematurely (rc={proc.returncode}): {err.decode(errors='replace')}")
        try:
            cli = KiCad11IpcClient(desc_path, socket_uri, timeout_ms=15_000)
            # Ping with GetOpenDocuments(DOCTYPE_PCB=3)
            GetOpen = cli.msg_cls("kiapi.common.commands.GetOpenDocuments")
            req = GetOpen()
            req.type = 3
            cli.call(req, "kiapi.common.commands.GetOpenDocumentsResponse")
            # Raise recv timeout for long SketchRoute calls
            cli.sock.recv_timeout = 180_000
            return cli
        except Exception as exc:
            last_err = exc
            time.sleep(0.25)
    raise TimeoutError(f"Timed out waiting for api-server on {socket_uri}: {last_err}")


def _extract_copper(cli: KiCad11IpcClient, doc, item_ids: list[str] | None = None) -> dict[str, Any]:
    """Read Track, Arc, and Via items from the open board (all or filtered by KIID)."""
    TrackCls = cli.msg_cls("kiapi.board.types.Track")
    ArcCls = cli.msg_cls("kiapi.board.types.Arc")
    ViaCls = cli.msg_cls("kiapi.board.types.Via")

    if item_ids is not None:
        if not item_ids:
            return {"tracks": [], "vias": [], "arcs": 0}
        ReqCls = cli.msg_cls("kiapi.common.commands.GetItemsById")
        req = ReqCls()
        req.header.document.CopyFrom(doc)
        for uid in item_ids:
            k = req.items.add()
            k.value = uid
    else:
        ReqCls = cli.msg_cls("kiapi.common.commands.GetItems")
        req = ReqCls()
        req.header.document.CopyFrom(doc)
        req.types.extend([11, 12, 13])  # KOT_PCB_TRACE, KOT_PCB_VIA, KOT_PCB_ARC

    resp = cli.call(req, "kiapi.common.commands.GetItemsResponse")
    tracks: list[dict[str, Any]] = []
    vias: list[dict[str, Any]] = []
    arc_count = 0

    for any_item in resp.items:
        turl = any_item.type_url
        if turl.endswith(".Track"):
            t = TrackCls()
            any_item.Unpack(t)
            tracks.append({
                "points": [
                    [round(t.start.x_nm / NM_PER_MM, 5), round(t.start.y_nm / NM_PER_MM, 5)],
                    [round(t.end.x_nm / NM_PER_MM, 5), round(t.end.y_nm / NM_PER_MM, 5)],
                ],
                "width": round(t.width.value_nm / NM_PER_MM, 5),
                "layer": _layer_enum_to_name(cli.pool, t.layer),
                "net": t.net.name,
            })
        elif turl.endswith(".Arc"):
            a = ArcCls()
            any_item.Unpack(a)
            arc_count += 1
            tracks.append({
                "points": [
                    [round(a.start.x_nm / NM_PER_MM, 5), round(a.start.y_nm / NM_PER_MM, 5)],
                    [round(a.mid.x_nm / NM_PER_MM, 5), round(a.mid.y_nm / NM_PER_MM, 5)],
                    [round(a.end.x_nm / NM_PER_MM, 5), round(a.end.y_nm / NM_PER_MM, 5)],
                ],
                "width": round(a.width.value_nm / NM_PER_MM, 5),
                "layer": _layer_enum_to_name(cli.pool, a.layer),
                "net": a.net.name,
            })
        elif turl.endswith(".Via"):
            v = ViaCls()
            any_item.Unpack(v)
            ps = v.pad_stack
            drill_nm = ps.drill.diameter.x_nm or 300_000
            diam_nm = 0
            if ps.copper_layers:
                diam_nm = ps.copper_layers[0].size.x_nm
            if diam_nm <= 0:
                diam_nm = max(drill_nm + 200_000, 500_000)
            start_lyr = _layer_enum_to_name(cli.pool, ps.drill.start_layer) if ps.drill.start_layer else "F.Cu"
            end_lyr = _layer_enum_to_name(cli.pool, ps.drill.end_layer) if ps.drill.end_layer else "B.Cu"
            vias.append({
                "x": round(v.position.x_nm / NM_PER_MM, 5),
                "y": round(v.position.y_nm / NM_PER_MM, 5),
                "layers": [start_lyr, end_lyr],
                "diameter": round(diam_nm / NM_PER_MM, 5),
                "drill": round(drill_nm / NM_PER_MM, 5),
                "via_type": _via_type_enum_to_name(v.type),
                "net": v.net.name,
            })
    return {"tracks": tracks, "vias": vias, "arcs": arc_count}


def _probe_kicad11_ipc(cli: KiCad11IpcClient, doc, dsn_out: Path) -> dict[str, Any]:
    """Validate upstream KiCad 11 IPC RPCs required by Kicad11IpcBackend."""
    probe: dict[str, Any] = {}
    # 1. GetBoardStackup
    try:
        Req = cli.msg_cls("kiapi.board.commands.GetBoardStackup")
        req = Req()
        req.board.CopyFrom(doc)
        resp = cli.call(req, "kiapi.board.commands.BoardStackupResponse")
        probe["get_board_stackup"] = {"ok": True, "layer_count": len(resp.stackup.layers)}
    except Exception as exc:
        probe["get_board_stackup"] = {"ok": False, "error": str(exc)}

    # 2. GetCustomDesignRules
    try:
        Req = cli.msg_cls("kiapi.board.commands.GetCustomDesignRules")
        req = Req()
        req.board.CopyFrom(doc)
        resp = cli.call(req, "kiapi.board.commands.CustomRulesResponse")
        probe["get_custom_design_rules"] = {"ok": True, "rule_count": len(resp.rules)}
    except Exception as exc:
        probe["get_custom_design_rules"] = {"ok": False, "error": str(exc)}

    # 3. RunBoardJobExportSpecctraDsn
    try:
        Req = cli.msg_cls("kiapi.board.jobs.RunBoardJobExportSpecctraDsn")
        req = Req()
        req.job_settings.document.CopyFrom(doc)
        req.job_settings.output_path = str(dsn_out)
        cli.call(req, None)
        probe["export_specctra_dsn"] = {
            "ok": dsn_out.is_file() and dsn_out.stat().st_size > 100,
            "bytes": dsn_out.stat().st_size if dsn_out.is_file() else 0,
        }
    except Exception as exc:
        probe["export_specctra_dsn"] = {"ok": False, "error": str(exc)}

    return probe


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Backplane_KiCad 10.99 SketchRoute over IPC.")
    parser.add_argument("--kicad-cli", required=True)
    parser.add_argument("--api-desc", required=True)
    parser.add_argument("--board", required=True, help="Disposable stripped .kicad_pcb copy")
    parser.add_argument("--out-json", required=True)
    parser.add_argument("--time-limit-ms", type=int, default=60_000)
    parser.add_argument("--min-track-width-mm", type=float, default=0.0, help="Optional neckdown min_track_width in mm")
    parser.add_argument("--nets", default="", help="Optional comma-separated net names to route (empty = all pads)")
    parser.add_argument("--probe-ipc", action="store_true", help="Also probe KiCad 11 IPC RPCs")
    args = parser.parse_args()

    cli_exe = Path(args.kicad_cli).resolve()
    desc_path = Path(args.api_desc).resolve()
    board_path = Path(args.board).resolve()
    out_json = Path(args.out_json).resolve()
    out_json.parent.mkdir(parents=True, exist_ok=True)

    sandbox_dir = Path(tempfile.mkdtemp(prefix="eai_bp1099_"))
    env = _isolated_env(sandbox_dir)
    sock_path = sandbox_dir / "tmp" / f"api_{uuid.uuid4().hex[:8]}.sock"
    socket_uri = f"ipc://{sock_path}"

    # Pre-load the board path directly and bind to isolated filesystem socket path
    cmd = [str(cli_exe), "api-server", "--socket", str(sock_path), "--idle-exit", "120", str(board_path)]
    proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    cli: KiCad11IpcClient | None = None
    try:
        t0 = time.monotonic()
        # Wait for stdout ready line (e.g. "KiCad API server listening at ipc://...")
        assert proc.stdout is not None
        ready_line = proc.stdout.readline().decode(errors="replace").strip()
        if "listening at " in ready_line:
            socket_uri = ready_line.split("listening at ", 1)[1].strip()
        cli = _wait_for_ipc(desc_path, socket_uri, proc)
        startup_s = round(time.monotonic() - t0, 3)

        # Fetch already-loaded board document (or open it if not preloaded)
        GetOpen = cli.msg_cls("kiapi.common.commands.GetOpenDocuments")
        go_req = GetOpen()
        go_req.type = 3  # DOCTYPE_PCB
        go_resp = cli.call(go_req, "kiapi.common.commands.GetOpenDocumentsResponse")
        if go_resp.documents:
            doc = go_resp.documents[0]
        else:
            OpenDoc = cli.msg_cls("kiapi.common.commands.OpenDocument")
            open_req = OpenDoc()
            open_req.type = 3  # DOCTYPE_PCB
            open_req.path = str(board_path)
            open_resp = cli.call(open_req, "kiapi.common.commands.OpenDocumentResponse")
            doc = open_resp.document

        result: dict[str, Any] = {
            "board": str(board_path),
            "startup_s": startup_s,
            "socket_uri": socket_uri,
        }
        if args.probe_ipc:
            result["ipc_probe"] = _probe_kicad11_ipc(cli, doc, sandbox_dir / "probe_export.dsn")

        # Fetch pads (needed to select target items for SketchRoute)
        GetItems = cli.msg_cls("kiapi.common.commands.GetItems")
        pad_req = GetItems()
        pad_req.header.document.CopyFrom(doc)
        pad_req.types.append(2)  # KOT_PCB_PAD
        pad_resp = cli.call(pad_req, "kiapi.common.commands.GetItemsResponse")
        PadCls = cli.msg_cls("kiapi.board.types.Pad")

        wanted_nets = {n.strip() for n in args.nets.split(",") if n.strip()}
        target_pad_ids: list[str] = []
        all_pad_ids: list[str] = []
        for any_item in pad_resp.items:
            p = PadCls()
            any_item.Unpack(p)
            if not p.net.name:
                continue
            all_pad_ids.append(p.id.value)
            if wanted_nets:
                if p.net.name in wanted_nets:
                    target_pad_ids.append(p.id.value)
            else:
                target_pad_ids.append(p.id.value)

        # Call SketchRoute
        SketchRoute = cli.msg_cls("kiapi.backplane.SketchRoute")
        sr = SketchRoute()
        sr.board.CopyFrom(doc)
        for pid in target_pad_ids:
            k = sr.items.add()
            k.value = pid
        sr.corner_mode = 1  # SRCM_MITERED_45
        sr.disallow_vias = False
        sr.time_limit_ms = int(args.time_limit_ms)
        if args.min_track_width_mm and args.min_track_width_mm > 0:
            sr.min_track_width.value_nm = int(round(args.min_track_width_mm * NM_PER_MM))

        t_sr = time.monotonic()
        sr_resp = cli.call(sr, "kiapi.backplane.SketchRouteResponse")
        wall_s = round(time.monotonic() - t_sr, 3)

        created_ids = [k.value for k in sr_resp.created_items]
        copper = _extract_copper(cli, doc, created_ids if created_ids else None)

        result.update({
            "target_nets": sorted(wanted_nets) if wanted_nets else "ALL",
            "target_pad_count": len(target_pad_ids),
            "sketch_response": {
                "connections": sr_resp.connections,
                "routed": sr_resp.routed,
                "failed": sr_resp.failed,
                "vias": sr_resp.vias,
                "length_mm": round(sr_resp.length_nm / NM_PER_MM, 3),
                "timed_out": bool(sr_resp.timed_out),
                "elapsed_ms": round(float(sr_resp.elapsed_ms), 2),
                "wall_s": wall_s,
                "narrowed": sr_resp.narrowed,
                "created_items_count": len(created_ids),
                "failures": [
                    {"net": f.net, "reason": f.reason}
                    for f in list(sr_resp.failures)[:30]
                ],
            },
            "copper": copper,
        })
        out_json.write_text(json.dumps(result, indent=2), encoding="utf-8")
        print(
            f"[sketch-worker] connections={sr_resp.connections} routed={sr_resp.routed} failed={sr_resp.failed} "
            f"vias={sr_resp.vias} tracks={len(copper['tracks'])} arcs={copper['arcs']} "
            f"elapsed_ms={sr_resp.elapsed_ms:.1f} timed_out={sr_resp.timed_out}",
            flush=True,
        )
        return 0
    finally:
        if cli is not None:
            cli.close()
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())

# SPDX-License-Identifier: MIT
"""Upstream-standard KiCad 10.99 / 11 headless IPC transport (zero SWIG, zero fork lock-in).

Speaks ONLY standard upstream ``kiapi.*`` protobuf RPCs over ``pynng`` REQ0 to an
isolated ``kicad-cli api-server`` subprocess:

- ``OpenDocument`` / ``GetOpenDocuments`` / ``SaveDocument`` / ``SaveCopyOfDocument``
- ``GetItems`` / ``CreateItems`` / ``UpdateItems`` / ``DeleteItems`` / ``BeginCommit`` / ``EndCommit``
- ``GetNets`` / ``GetNetClasses`` / ``SetNetClasses``
- ``GetBoardStackup`` / ``GetCustomDesignRules`` / ``SetCustomDesignRules``
- ``RefillZones`` / ``RunBoardJobExportSpecctraDsn``
- SWIG-free Specctra ``.ses`` import via ``ses_ipc_import.import_ses_via_ipc``

When called from a Python interpreter that has ``pynng`` + ``google.protobuf`` installed,
operations execute directly in-process. Otherwise, ``run_ipc_op`` transparently dispatches
to an isolated IPC Python worker (``ELECTRONICS_AI_IPC_PYTHON`` or
``~/.electronics_ai/bench_tools/ipc_venv``) while keeping the host environment clean.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Self

NM_PER_MM = 1_000_000.0
_TOP_COPPER_GR_KINDS = frozenset({"gr_poly", "gr_rect", "gr_circle", "gr_line", "gr_arc"})
_LAYER_RE = re.compile(r'\(layer\s+"([^"]+)"\)')
_NET_REF_RE = re.compile(r'\(net\s+(?:([1-9]\d*)|"([^"]+)")\)')
_LOCKED_RE = re.compile(r"\(locked(?:\s+yes)?\)")


def _strip_unlocked_copper_graphics(pcb_path: Path) -> int:
    """Pure-stdlib strip of unlocked net-attached board-level copper graphics (standalone worker safe)."""
    text = pcb_path.read_text(encoding="utf-8", errors="replace")
    n = len(text)
    i = 0
    depth = 0
    in_str = False
    remove_spans: list[tuple[int, int]] = []
    while i < n:
        ch = text[i]
        if in_str:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            i += 1
            continue
        if ch == "(":
            depth += 1
            if depth == 2:
                j = i + 1
                while j < n and text[j].isspace():
                    j += 1
                k = j
                while k < n and not text[k].isspace() and text[k] not in "()":
                    k += 1
                if text[j:k] in _TOP_COPPER_GR_KINDS:
                    start = i
                    sub_depth = 1
                    p = k
                    sub_str = False
                    while p < n and sub_depth > 0:
                        c2 = text[p]
                        if sub_str:
                            if c2 == "\\" and p + 1 < n:
                                p += 2
                                continue
                            if c2 == '"':
                                sub_str = False
                        elif c2 == '"':
                            sub_str = True
                        elif c2 == "(":
                            sub_depth += 1
                        elif c2 == ")":
                            sub_depth -= 1
                        p += 1
                    blk = text[start:p]
                    lm = _LAYER_RE.search(blk)
                    if lm and lm.group(1).endswith(".Cu") and not _LOCKED_RE.search(blk) and _NET_REF_RE.search(blk):
                        remove_spans.append((start, p))
                    depth -= 1
                    i = p
                    continue
        elif ch == ")":
            depth = max(0, depth - 1)
        i += 1
    if not remove_spans:
        return 0
    parts: list[str] = []
    cursor = 0
    for s, e in remove_spans:
        parts.append(text[cursor:s])
        cursor = e
    parts.append(text[cursor:])
    pcb_path.write_text("".join(parts), encoding="utf-8")
    return len(remove_spans)


def _has_ipc_deps() -> bool:
    return (
        importlib.util.find_spec("pynng") is not None
        and importlib.util.find_spec("google.protobuf") is not None
    )


def find_ipc_python() -> Path | None:
    """Locate a Python executable that has ``pynng`` and ``google.protobuf`` installed."""
    if _has_ipc_deps():
        return Path(sys.executable)
    env_py = os.environ.get("ELECTRONICS_AI_IPC_PYTHON")
    if env_py and Path(env_py).is_file():
        return Path(env_py)
    home = Path.home()
    candidates = [
        home / ".electronics_ai" / "bench_tools" / "ipc_venv" / "Scripts" / "python.exe",
        home / ".electronics_ai" / "bench_tools" / "ipc_venv" / "bin" / "python",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def find_kicad11_cli(cli_override: str | Path | None = None) -> Path | None:
    """Discover a KiCad 10.99+ / 11.x ``kicad-cli`` executable (never touching stock KiCad 10)."""
    if cli_override:
        p = Path(cli_override).resolve()
        return p if p.is_file() else None
    env_cli = os.environ.get("ELECTRONICS_AI_KICAD11_CLI")
    if env_cli and Path(env_cli).is_file():
        return Path(env_cli).resolve()
    bench_dir = Path.home() / ".electronics_ai" / "bench_tools" / "backplane_kicad"
    if bench_dir.is_dir():
        exe_name = "kicad-cli.exe" if os.name == "nt" else "kicad-cli"
        matches = sorted(bench_dir.rglob(exe_name))
        if matches:
            return matches[-1].resolve()
    return None


def find_api_desc(kicad_root: Path) -> Path | None:
    """Locate the KiCad IPC ``api.desc`` protobuf FileDescriptorSet inside a KiCad 10.99/11 tree."""
    for rel in (
        Path("share") / "kicad" / "api.desc",
        Path("share") / "backplane" / "api.desc",
        Path("share") / "kicad" / "api" / "api.desc",
    ):
        cand = kicad_root / rel
        if cand.is_file():
            return cand
    share = kicad_root / "share"
    if share.is_dir():
        matches = sorted(share.rglob("api.desc"))
        if matches:
            return matches[0]
    return None


def _build_isolated_env(kicad_root: Path, sandbox_dir: Path) -> dict[str, str]:
    env = dict(os.environ)
    kicad_bin = str((kicad_root / "bin").resolve())
    sep = os.pathsep
    old_path = env.get("PATH", "")
    filtered = [e for e in old_path.split(sep) if e and "kicad" not in e.lower()]
    env["PATH"] = sep.join([kicad_bin, *filtered])
    for k in list(env):
        if k.upper().startswith("KICAD"):
            env.pop(k, None)
    cfg = sandbox_dir / "config"
    cache = sandbox_dir / "cache"
    tmp = sandbox_dir / "tmp"
    for d in (cfg, cache, tmp):
        d.mkdir(parents=True, exist_ok=True)
    env["KICAD_CONFIG_HOME"] = str(cfg)
    env["XDG_CONFIG_HOME"] = str(cfg)
    env["XDG_CACHE_HOME"] = str(cache)
    env["APPDATA"] = str(cfg)
    env["LOCALAPPDATA"] = str(cache)
    env["TEMP"] = str(tmp)
    env["TMP"] = str(tmp)
    return env


def _layer_enum_to_name(pool: Any, num: int) -> str:
    enum_desc = pool.FindEnumTypeByName("kiapi.board.types.BoardLayer")
    val = enum_desc.values_by_number.get(int(num))
    if val is None:
        return "F.Cu"
    name = val.name
    if name == "BL_F_Cu":
        return "F.Cu"
    if name == "BL_B_Cu":
        return "B.Cu"
    if name.startswith("BL_In") and name.endswith("_Cu"):
        return f"{name[3:-3]}.Cu"
    if name.startswith("BL_"):
        return name[3:].replace("_", ".")
    return "F.Cu"


def _layer_name_to_enum(pool: Any, layer_name: str) -> int:
    enum_desc = pool.FindEnumTypeByName("kiapi.board.types.BoardLayer")
    key = f"BL_{layer_name.strip().replace('.', '_')}"
    if key in enum_desc.values_by_name:
        return int(enum_desc.values_by_name[key].number)
    return int(enum_desc.values_by_name["BL_F_Cu"].number)


class KiCad11IpcClient:
    """Dynamic upstream ``kiapi.*`` protobuf + ``pynng`` REQ0 client driven by ``api.desc``."""

    def __init__(self, desc_path: Path, socket_uri: str, *, timeout_ms: int = 120_000) -> None:
        import pynng
        from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

        self._message_factory = message_factory
        fds = descriptor_pb2.FileDescriptorSet()
        fds.ParseFromString(desc_path.read_bytes())
        self.pool = descriptor_pool.DescriptorPool()
        for file_proto in fds.file:
            self.pool.Add(file_proto)

        self.socket_uri = socket_uri
        self.token = ""
        self.client_name = "electronics-ai-kicad11-ipc"
        self.sock = pynng.Req0(recv_timeout=timeout_ms, send_timeout=30_000)
        self.sock.dial(socket_uri, block=True)

    def close(self) -> None:
        with contextlib.suppress(OSError, RuntimeError):
            self.sock.close()

    def msg_cls(self, full_name: str):
        desc = self.pool.FindMessageTypeByName(full_name)
        return self._message_factory.GetMessageClass(desc)

    def call(self, req_msg: Any, resp_full_name: str | None = None) -> Any:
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
        if int(resp.status.status) != 1:  # AS_OK == 1
            raise RuntimeError(f"KiCad 11 IPC error status={resp.status.status}: {resp.status.error_message}")
        if resp_full_name is None:
            return resp
        out = self.msg_cls(resp_full_name)()
        if resp.message.value:
            resp.message.Unpack(out)
        return out


class KiCad11Session:
    """Context manager managing an isolated ``kicad-cli api-server`` + open board document."""

    def __init__(self, cli_path: Path, board_path: Path, *, idle_exit_s: int = 120) -> None:
        self.cli_path = Path(cli_path).resolve()
        self.kicad_root = self.cli_path.parent.parent
        self.board_path = Path(board_path).resolve()
        self.idle_exit_s = idle_exit_s
        desc = find_api_desc(self.kicad_root)
        if desc is None:
            raise FileNotFoundError(f"Could not locate api.desc under {self.kicad_root}")
        self.desc_path = desc
        self._sandbox_dir: Path | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self.client: KiCad11IpcClient | None = None
        self.doc: Any = None
        self.socket_uri: str = ""

    def __enter__(self) -> Self:
        self._sandbox_dir = Path(tempfile.mkdtemp(prefix="eai_k11_ipc_"))
        env = _build_isolated_env(self.kicad_root, self._sandbox_dir)
        sock_path = self._sandbox_dir / "tmp" / f"api_{uuid.uuid4().hex[:10]}.sock"
        self.socket_uri = f"ipc://{sock_path}"
        cmd = [
            str(self.cli_path),
            "api-server",
            "--socket",
            str(sock_path),
            "--idle-exit",
            str(self.idle_exit_s),
            str(self.board_path),
        ]
        self._proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        assert self._proc.stdout is not None
        ready_line = self._proc.stdout.readline().decode(errors="replace").strip()
        if "listening at " in ready_line:
            self.socket_uri = ready_line.split("listening at ", 1)[1].strip()

        deadline = time.monotonic() + 20.0
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                _, err = self._proc.communicate(timeout=2)
                raise RuntimeError(
                    f"kicad-cli api-server exited prematurely (rc={self._proc.returncode}): "
                    f"{err.decode(errors='replace')}"
                )
            try:
                cli = KiCad11IpcClient(self.desc_path, self.socket_uri, timeout_ms=20_000)
                GetOpen = cli.msg_cls("kiapi.common.commands.GetOpenDocuments")
                go_req = GetOpen()
                go_req.type = 3  # DOCTYPE_PCB
                go_resp = cli.call(go_req, "kiapi.common.commands.GetOpenDocumentsResponse")
                cli.sock.recv_timeout = 180_000
                self.client = cli
                if go_resp.documents:
                    self.doc = go_resp.documents[0]
                else:
                    OpenDoc = cli.msg_cls("kiapi.common.commands.OpenDocument")
                    od = OpenDoc()
                    od.type = 3
                    od.path = str(self.board_path)
                    od_resp = cli.call(od, "kiapi.common.commands.OpenDocumentResponse")
                    self.doc = od_resp.document
                return self
            except (OSError, RuntimeError, TimeoutError) as exc:
                last_err = exc
                time.sleep(0.2)
        self.__exit__(None, None, None)
        raise TimeoutError(f"Timed out connecting to kicad-cli api-server ({self.socket_uri}): {last_err}")

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self.client is not None:
            self.client.close()
            self.client = None
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=5)
            except (OSError, subprocess.SubprocessError):
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    self._proc.kill()
            self._proc = None
        if self._sandbox_dir is not None:
            shutil.rmtree(self._sandbox_dir, ignore_errors=True)
            self._sandbox_dir = None

    # ----- Standard upstream KiCad 11 IPC primitives -----
    def get_stackup(self) -> list[dict[str, Any]]:
        assert self.client is not None
        Req = self.client.msg_cls("kiapi.board.commands.GetBoardStackup")
        req = Req()
        req.board.CopyFrom(self.doc)
        resp = self.client.call(req, "kiapi.board.commands.BoardStackupResponse")
        rows: list[dict[str, Any]] = []
        for sl in resp.stackup.layers:
            ltype = int(sl.type)
            if ltype == 1:  # BSLT_COPPER
                lname = _layer_enum_to_name(self.client.pool, sl.layer)
                rows.append({
                    "name": lname,
                    "type": "copper",
                    "thickness_mm": round(sl.thickness.value_nm / NM_PER_MM, 5) if sl.thickness.value_nm else 0.035,
                    "material": sl.material_name or None,
                    "epsilon_r": None,
                })
            elif ltype == 2:  # BSLT_DIELECTRIC
                sub_t = 0.0
                ers: list[tuple[float, float]] = []
                mat = sl.material_name or ""
                for dsub in sl.dielectric.layer:
                    t_mm = dsub.thickness.value_nm / NM_PER_MM if dsub.thickness.value_nm else 0.0
                    sub_t += t_mm
                    if dsub.epsilon_r > 0:
                        ers.append((max(t_mm, 1e-4), float(dsub.epsilon_r)))
                    if not mat and dsub.material_name:
                        mat = dsub.material_name
                t_final = sub_t if sub_t > 0 else (sl.thickness.value_nm / NM_PER_MM if sl.thickness.value_nm else 0.0)
                er_val = (
                    round(sum(w * e for w, e in ers) / sum(w for w, _ in ers), 4)
                    if ers
                    else 4.5
                )
                kind = "core" if "core" in (sl.user_name or mat).lower() else "prepreg"
                rows.append({
                    "name": sl.user_name or mat or "dielectric",
                    "type": kind,
                    "thickness_mm": round(t_final, 5) if t_final > 0 else None,
                    "material": mat or None,
                    "epsilon_r": er_val,
                })
        return rows

    def get_netclasses(self) -> list[dict[str, Any]]:
        assert self.client is not None
        Req = self.client.msg_cls("kiapi.common.commands.GetNetClasses")
        req = Req()
        req.project.CopyFrom(self.doc.project)
        resp = self.client.call(req, "kiapi.common.commands.NetClassesResponse")
        out: list[dict[str, Any]] = []
        for nc in resp.net_classes:
            b = nc.board
            vd_nm = 0
            vdr_nm = 0
            if b.HasField("via_stack"):
                vs = b.via_stack
                if vs.copper_layers:
                    vd_nm = vs.copper_layers[0].size.x_nm
                if vs.HasField("drill") and vs.drill.diameter.x_nm:
                    vdr_nm = vs.drill.diameter.x_nm
            out.append({
                "name": nc.name,
                "clearance": round(b.clearance.value_nm / NM_PER_MM, 5) if b.clearance.value_nm else 0.2,
                "track_width": round(b.track_width.value_nm / NM_PER_MM, 5) if b.track_width.value_nm else 0.25,
                "via_diameter": round(vd_nm / NM_PER_MM, 5) if vd_nm else 0.6,
                "via_drill": round(vdr_nm / NM_PER_MM, 5) if vdr_nm else 0.3,
                "diff_pair_width": round(b.diff_pair_track_width.value_nm / NM_PER_MM, 5)
                if b.diff_pair_track_width.value_nm
                else None,
                "diff_pair_gap": round(b.diff_pair_gap.value_nm / NM_PER_MM, 5)
                if b.diff_pair_gap.value_nm
                else None,
            })
        return out

    def get_custom_design_rules(self) -> list[dict[str, Any]]:
        assert self.client is not None
        Req = self.client.msg_cls("kiapi.board.commands.GetCustomDesignRules")
        req = Req()
        req.board.CopyFrom(self.doc)
        resp = self.client.call(req, "kiapi.board.commands.CustomRulesResponse")
        return [
            {"name": r.name, "condition": r.condition, "constraint_count": len(r.constraints)}
            for r in resp.rules
        ]

    def get_nets(self) -> list[dict[str, Any]]:
        assert self.client is not None
        Req = self.client.msg_cls("kiapi.board.commands.GetNets")
        req = Req()
        req.board.CopyFrom(self.doc)
        resp = self.client.call(req, "kiapi.board.commands.NetsResponse")
        return [{"code": int(n.code.value), "name": n.name} for n in resp.nets if n.name]

    def export_specctra_dsn(self, out_dsn: Path) -> dict[str, Any]:
        assert self.client is not None
        out_dsn = Path(out_dsn).resolve()
        out_dsn.parent.mkdir(parents=True, exist_ok=True)
        Req = self.client.msg_cls("kiapi.board.jobs.RunBoardJobExportSpecctraDsn")
        req = Req()
        req.job_settings.document.CopyFrom(self.doc)
        req.job_settings.output_path = str(out_dsn)
        self.client.call(req, None)
        ok = out_dsn.is_file() and out_dsn.stat().st_size > 0
        return {
            "exported": ok,
            "dsn_path": str(out_dsn),
            "bytes": out_dsn.stat().st_size if out_dsn.is_file() else 0,
        }

    def import_ses(
        self,
        ses_path: Path,
        *,
        replace_unlocked: bool = True,
        lock_imported: bool = False,
    ) -> dict[str, Any]:
        assert self.client is not None
        from eda_agent.placer.io.ses_ipc_import import import_ses_via_ipc

        return import_ses_via_ipc(
            self.client,
            self.doc,
            ses_path,
            replace_unlocked=replace_unlocked,
            lock_imported=lock_imported,
        )

    def refill_zones(self) -> dict[str, Any]:
        assert self.client is not None
        Req = self.client.msg_cls("kiapi.board.commands.RefillZones")
        req = Req()
        req.board.CopyFrom(self.doc)
        self.client.call(req, None)
        return {"refilled": True}

    def save_board(self, out_board: Path | None = None) -> dict[str, Any]:
        assert self.client is not None
        if out_board is None or Path(out_board).resolve() == self.board_path:
            Req = self.client.msg_cls("kiapi.common.commands.SaveDocument")
            req = Req()
            req.document.CopyFrom(self.doc)
            self.client.call(req, None)
            dst = self.board_path
        else:
            dst = Path(out_board).resolve()
            dst.parent.mkdir(parents=True, exist_ok=True)
            Req = self.client.msg_cls("kiapi.common.commands.SaveCopyOfDocument")
            req = Req()
            req.document.CopyFrom(self.doc)
            req.path = str(dst)
            req.options.overwrite = True
            self.client.call(req, None)
        return {
            "saved": dst.is_file(),
            "path": str(dst),
            "bytes": dst.stat().st_size if dst.is_file() else 0,
        }

    def read_board_data(self) -> dict[str, Any]:
        """Read full PCB geometry & metadata via standard upstream KiCad 11 IPC (zero SWIG)."""
        assert self.client is not None
        GetItems = self.client.msg_cls("kiapi.common.commands.GetItems")
        gi = GetItems()
        gi.header.document.CopyFrom(self.doc)
        # Footprints (1), Pads (2), Tracks (11), Vias (12), Arcs (13), Zones (16)
        gi.types.extend([1, 2, 11, 12, 13, 16])
        resp = self.client.call(gi, "kiapi.common.commands.GetItemsResponse")

        FpCls = self.client.msg_cls("kiapi.board.types.FootprintInstance")
        PadCls = self.client.msg_cls("kiapi.board.types.Pad")
        TrackCls = self.client.msg_cls("kiapi.board.types.Track")
        ViaCls = self.client.msg_cls("kiapi.board.types.Via")
        ZoneCls = self.client.msg_cls("kiapi.board.types.Zone")

        footprints_by_id: dict[str, dict[str, Any]] = {}
        pads_raw: list[tuple[str, dict[str, Any]]] = []
        tracks: list[dict[str, Any]] = []
        vias: list[dict[str, Any]] = []
        zones: list[dict[str, Any]] = []
        pad_net_counts: dict[str, int] = {}

        pad_kind_map = {1: "thru_hole", 2: "smd", 3: "connect", 4: "np_thru_hole"}

        for any_item in resp.items:
            turl = any_item.type_url
            if turl.endswith(".FootprintInstance"):
                fp = FpCls()
                any_item.Unpack(fp)
                lyr = _layer_enum_to_name(self.client.pool, fp.layer)
                side = "B" if lyr == "B.Cu" else "F"
                fp_id = fp.id.value
                ref = (
                    fp.reference_field.text.text.text
                    if fp.HasField("reference_field")
                    else ""
                )
                val = (
                    fp.value_field.text.text.text
                    if fp.HasField("value_field")
                    else ""
                )
                lib_id = ""
                if fp.HasField("definition") and fp.definition.HasField("id"):
                    lib_id = f"{fp.definition.id.library_nickname}:{fp.definition.id.entry_name}".strip(":")
                footprints_by_id[fp_id] = {
                    "uuid": fp_id,
                    "ref": ref,
                    "value": val,
                    "lib_id": lib_id,
                    "x": round(fp.position.x_nm / NM_PER_MM, 5),
                    "y": round(fp.position.y_nm / NM_PER_MM, 5),
                    "rotation": round(float(fp.orientation.value_degrees), 4),
                    "side": side,
                    "locked": int(fp.locked) == 2,
                    "pads": [],
                }
            elif turl.endswith(".Pad"):
                p = PadCls()
                any_item.Unpack(p)
                net_name = p.net.name or None
                if net_name:
                    pad_net_counts[net_name] = pad_net_counts.get(net_name, 0) + 1
                ps = p.pad_stack
                sx = ps.copper_layers[0].size.x_nm / NM_PER_MM if ps.copper_layers else 0.5
                sy = ps.copper_layers[0].size.y_nm / NM_PER_MM if ps.copper_layers else 0.5
                drill = None
                if ps.HasField("drill") and ps.drill.diameter.x_nm > 0:
                    drill = (
                        round(ps.drill.diameter.x_nm / NM_PER_MM, 5),
                        round((ps.drill.diameter.y_nm or ps.drill.diameter.x_nm) / NM_PER_MM, 5),
                    )
                lyrs = [_layer_enum_to_name(self.client.pool, cl.layer) for cl in ps.copper_layers]
                pads_raw.append((
                    p.parent.value,
                    {
                        "number": p.number,
                        "net": net_name,
                        "world_x": round(p.position.x_nm / NM_PER_MM, 5),
                        "world_y": round(p.position.y_nm / NM_PER_MM, 5),
                        "size": [round(sx, 5), round(sy, 5)],
                        "kind": pad_kind_map.get(int(p.type), "smd"),
                        "layers": lyrs,
                        "drill": list(drill) if drill else None,
                        "uuid": p.id.value,
                    },
                ))
            elif turl.endswith(".Track"):
                t = TrackCls()
                any_item.Unpack(t)
                tracks.append({
                    "points": [
                        [round(t.start.x_nm / NM_PER_MM, 5), round(t.start.y_nm / NM_PER_MM, 5)],
                        [round(t.end.x_nm / NM_PER_MM, 5), round(t.end.y_nm / NM_PER_MM, 5)],
                    ],
                    "width": round(t.width.value_nm / NM_PER_MM, 5),
                    "layer": _layer_enum_to_name(self.client.pool, t.layer),
                    "net": t.net.name,
                    "locked": int(t.locked) == 2,
                    "uuid": t.id.value,
                })
            elif turl.endswith(".Via"):
                v = ViaCls()
                any_item.Unpack(v)
                ps = v.pad_stack
                diam_nm = ps.copper_layers[0].size.x_nm if ps.copper_layers else 600_000
                drill_nm = ps.drill.diameter.x_nm or 300_000
                s_lyr = _layer_enum_to_name(self.client.pool, ps.drill.start_layer) if ps.drill.start_layer else "F.Cu"
                e_lyr = _layer_enum_to_name(self.client.pool, ps.drill.end_layer) if ps.drill.end_layer else "B.Cu"
                vias.append({
                    "x": round(v.position.x_nm / NM_PER_MM, 5),
                    "y": round(v.position.y_nm / NM_PER_MM, 5),
                    "diameter": round(diam_nm / NM_PER_MM, 5),
                    "drill": round(drill_nm / NM_PER_MM, 5),
                    "layers": [s_lyr, e_lyr],
                    "net": v.net.name,
                    "locked": int(v.locked) == 2,
                    "uuid": v.id.value,
                })
            elif turl.endswith(".Zone"):
                z = ZoneCls()
                any_item.Unpack(z)
                z_lyrs = [_layer_enum_to_name(self.client.pool, lyr) for lyr in z.layers]
                z_net = z.copper_settings.net.name if z.HasField("copper_settings") else ""
                zones.append({
                    "uuid": z.id.value,
                    "net": z_net,
                    "layers": z_lyrs,
                    "filled": bool(z.filled),
                    "priority": int(z.priority),
                })

        # Attach pads to parent footprints with footprint-local coordinates
        for parent_id, pad_d in pads_raw:
            fp_d = footprints_by_id.get(parent_id)
            if fp_d is None:
                continue
            dx = pad_d["world_x"] - fp_d["x"]
            dy = pad_d["world_y"] - fp_d["y"]
            rad = math.radians(-fp_d["rotation"])
            lx = dx * math.cos(rad) - dy * math.sin(rad)
            ly = dx * math.sin(rad) + dy * math.cos(rad)
            pad_d["local"] = [round(lx, 5), round(ly, 5)]
            fp_d["pads"].append(pad_d)

        stackup_layers = self.get_stackup()
        cu_layers = [sl["name"] for sl in stackup_layers if sl["type"] == "copper"] or ["F.Cu", "B.Cu"]
        nets_list = self.get_nets()
        netclasses = self.get_netclasses()
        rules = self.get_custom_design_rules()

        return {
            "name": self.board_path.stem,
            "sha256": hashlib.sha256(self.board_path.read_bytes()).hexdigest(),
            "copper_layers": cu_layers,
            "stackup_layers": stackup_layers,
            "footprints": sorted(footprints_by_id.values(), key=lambda f: (f["ref"], f["uuid"])),
            "nets": [
                {"name": n["name"], "code": n["code"], "pad_count": pad_net_counts.get(n["name"], 0)}
                for n in nets_list
            ],
            "netclasses": netclasses,
            "custom_rules": rules,
            "tracks": tracks,
            "vias": vias,
            "zones": zones,
        }

    def update_footprints_and_save(
        self,
        poses: dict[str, dict[str, Any]],
        out_board: Path,
        *,
        strip_routing: bool = False,
    ) -> dict[str, Any]:
        """Update footprint poses via IPC ``UpdateItems`` and optionally strip unlocked routing."""
        assert self.client is not None
        GetItems = self.client.msg_cls("kiapi.common.commands.GetItems")
        gi = GetItems()
        gi.header.document.CopyFrom(self.doc)
        types = [1] + ([11, 12, 13] if strip_routing else [])
        gi.types.extend(types)
        resp = self.client.call(gi, "kiapi.common.commands.GetItemsResponse")

        FpCls = self.client.msg_cls("kiapi.board.types.FootprintInstance")
        TrackCls = self.client.msg_cls("kiapi.board.types.Track")
        ViaCls = self.client.msg_cls("kiapi.board.types.Via")
        ArcCls = self.client.msg_cls("kiapi.board.types.Arc")

        updated_fps: list[Any] = []
        strip_ids: list[str] = []
        for any_item in resp.items:
            turl = any_item.type_url
            if turl.endswith(".FootprintInstance"):
                fp = FpCls()
                any_item.Unpack(fp)
                ref = (
                    fp.reference_field.text.text.text
                    if fp.HasField("reference_field")
                    else ""
                )
                if ref in poses:
                    p = poses[ref]
                    fp.position.x_nm = round(float(p["x"]) * NM_PER_MM)
                    fp.position.y_nm = round(float(p["y"]) * NM_PER_MM)
                    if "rotation" in p:
                        fp.orientation.value_degrees = float(p["rotation"])
                    if "side" in p:
                        fp.layer = _layer_name_to_enum(
                            self.client.pool, "B.Cu" if str(p["side"]).upper() == "B" else "F.Cu"
                        )
                    updated_fps.append(fp)
            elif strip_routing:
                obj: Any = None
                if turl.endswith(".Track"):
                    obj = TrackCls()
                elif turl.endswith(".Via"):
                    obj = ViaCls()
                elif turl.endswith(".Arc"):
                    obj = ArcCls()
                if obj is not None:
                    any_item.Unpack(obj)
                    if int(obj.locked) != 2 and obj.id.value:
                        strip_ids.append(obj.id.value)

        BeginCommit = self.client.msg_cls("kiapi.common.commands.BeginCommit")
        bc = BeginCommit()
        bc.header.document.CopyFrom(self.doc)
        commit_id = self.client.call(bc, "kiapi.common.commands.BeginCommitResponse").id
        EndCommit = self.client.msg_cls("kiapi.common.commands.EndCommit")
        try:
            if strip_ids:
                DeleteItems = self.client.msg_cls("kiapi.common.commands.DeleteItems")
                dr = DeleteItems()
                dr.header.document.CopyFrom(self.doc)
                for uid in strip_ids:
                    dr.item_ids.add().value = uid
                self.client.call(dr, None)
            if updated_fps:
                UpdateItems = self.client.msg_cls("kiapi.common.commands.UpdateItems")
                ur = UpdateItems()
                ur.header.document.CopyFrom(self.doc)
                for fp in updated_fps:
                    ur.items.add().Pack(fp)
                self.client.call(ur, None)
            ec = EndCommit()
            ec.id.CopyFrom(commit_id)
            ec.action = 1
            ec.message = "Electronics AI IPC footprint update"
            ec.header.document.CopyFrom(self.doc)
            self.client.call(ec, "kiapi.common.commands.EndCommitResponse")
        except Exception:
            with contextlib.suppress(OSError, RuntimeError):
                ec = EndCommit()
                ec.id.CopyFrom(commit_id)
                ec.action = 2
                ec.header.document.CopyFrom(self.doc)
                self.client.call(ec, None)
            raise

        save_res = self.save_board(out_board)
        stripped_gr = 0
        if strip_routing and out_board.is_file():
            stripped_gr = _strip_unlocked_copper_graphics(out_board)
        return {
            "updated_footprints": len(updated_fps),
            "stripped_routing_items": len(strip_ids),
            "stripped_copper_graphics": stripped_gr,
            **save_res,
        }


def _execute_op_in_process(op: str, params: dict[str, Any]) -> dict[str, Any]:
    cli_path = Path(params["cli_path"])
    board_path = Path(params["board_path"])
    with KiCad11Session(cli_path, board_path) as sess:
        if op == "probe_rpcs":
            return {
                "socket_uri": sess.socket_uri,
                "stackup_layers": len(sess.get_stackup()),
                "netclasses": sess.get_netclasses(),
                "custom_rules": sess.get_custom_design_rules(),
                "net_count": len(sess.get_nets()),
            }
        if op == "read_board":
            return sess.read_board_data()
        if op == "write_board":
            return sess.update_footprints_and_save(
                params.get("poses") or {},
                Path(params["out_board"]),
                strip_routing=bool(params.get("strip_routing", False)),
            )
        if op == "export_dsn":
            res = sess.export_specctra_dsn(Path(params["out_dsn"]))
            if params.get("out_board"):
                sess.save_board(Path(params["out_board"]))
            return res
        if op == "import_ses":
            imp = sess.import_ses(
                Path(params["ses_path"]),
                replace_unlocked=bool(params.get("replace_unlocked", True)),
                lock_imported=bool(params.get("lock_imported", False)),
            )
            if params.get("refill_zones", True):
                sess.refill_zones()
            saved = sess.save_board(Path(params["out_board"]) if params.get("out_board") else None)
            return {**imp, "saved": saved}
        if op == "refill_zones":
            ref = sess.refill_zones()
            saved = sess.save_board(Path(params["out_board"]) if params.get("out_board") else None)
            return {**ref, "saved": saved}
        raise ValueError(f"Unknown KiCad 11 IPC operation: {op!r}")


def run_ipc_op(op: str, params: dict[str, Any], *, timeout_s: int = 240) -> dict[str, Any]:
    """Run a KiCad 11 IPC op in-process if ``pynng``+``protobuf`` are available, else via ``ipc_venv`` worker."""
    if _has_ipc_deps():
        return _execute_op_in_process(op, params)
    ipc_py = find_ipc_python()
    if ipc_py is None:
        raise RuntimeError(
            "KiCad 11 IPC requires 'pynng' and 'protobuf' (install them or set ELECTRONICS_AI_IPC_PYTHON)"
        )
    with tempfile.TemporaryDirectory(prefix="eai_k11_call_") as tmp:
        req_file = Path(tmp) / "req.json"
        res_file = Path(tmp) / "res.json"
        req_file.write_text(json.dumps({"op": op, "params": params}), encoding="utf-8")
        # Ensure eda-agent/src is importable inside the isolated ipc_venv interpreter
        src_root = str(Path(__file__).resolve().parents[3])
        env = dict(os.environ)
        prev_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{src_root}{os.pathsep}{prev_pp}" if prev_pp else src_root
        proc = subprocess.run(
            [str(ipc_py), str(Path(__file__).resolve()), "--req", str(req_file), "--res", str(res_file)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=env,
            check=False,
        )
        if proc.returncode != 0 or not res_file.is_file():
            raise RuntimeError(
                f"KiCad 11 IPC worker failed (rc={proc.returncode}) for op={op}:\n"
                f"stdout: {proc.stdout}\nstderr: {proc.stderr}"
            )
        return json.loads(res_file.read_text(encoding="utf-8"))


def dict_to_board_ir(data: dict[str, Any]) -> Any:
    """Convert raw ``read_board_data()`` JSON into a derived ``placer.ir.Board``."""
    from ..ir import (
        Board,
        CopperLayer,
        Courtyard,
        Footprint,
        Net,
        NetClass,
        Pad,
        Stackup,
        StackupLayer,
        derive,
    )

    cu_layers = [
        CopperLayer(name=name, canonical=name, index=idx)
        for idx, name in enumerate(data.get("copper_layers") or ["F.Cu", "B.Cu"])
    ]
    st_layers = [
        StackupLayer(
            name=sl["name"],
            type=sl["type"],
            thickness_mm=sl.get("thickness_mm"),
            material=sl.get("material"),
            epsilon_r=sl.get("epsilon_r"),
        )
        for sl in (data.get("stackup_layers") or ())
    ]
    footprints = []
    for fpd in data.get("footprints") or ():
        pads = [
            Pad(
                number=str(pd["number"]),
                net=pd.get("net"),
                local=(float(pd["local"][0]), float(pd["local"][1])),
                size=(float(pd["size"][0]), float(pd["size"][1])),
                kind=str(pd.get("kind") or "smd"),
                layers=tuple(pd.get("layers") or ()),
                drill=(float(pd["drill"][0]), float(pd["drill"][1])) if pd.get("drill") else None,
                uuid=pd.get("uuid"),
            )
            for pd in (fpd.get("pads") or ())
        ]
        footprints.append(
            Footprint(
                ref=str(fpd["ref"]),
                value=str(fpd.get("value") or ""),
                lib_id=str(fpd.get("lib_id") or ""),
                x=float(fpd["x"]),
                y=float(fpd["y"]),
                rotation=float(fpd.get("rotation") or 0.0),
                side=str(fpd.get("side") or "F"),
                locked=bool(fpd.get("locked", False)),
                pads=pads,
                courtyard=Courtyard("none"),
                uuid=fpd.get("uuid"),
            )
        )
    nets = [
        Net(name=str(nd["name"]), netclass="Default", pads=int(nd.get("pad_count") or 0))
        for nd in (data.get("nets") or ())
    ]
    netclasses = [
        NetClass(
            name=str(nc["name"]),
            clearance=float(nc.get("clearance") or 0.2),
            track_width=float(nc.get("track_width") or 0.25),
            via_diameter=float(nc.get("via_diameter") or 0.6),
            via_drill=float(nc.get("via_drill") or 0.3),
            diff_pair_width=nc.get("diff_pair_width"),
            diff_pair_gap=nc.get("diff_pair_gap"),
        )
        for nc in (data.get("netclasses") or ())
    ] or [NetClass("Default", 0.2, 0.25, 0.6, 0.3)]

    board = Board(
        name=str(data.get("name") or "board"),
        copper_layers=cu_layers,
        footprints=footprints,
        nets=nets,
        netclasses=netclasses,
        zones=list(data.get("zones") or ()),
        routing={"tracks": list(data.get("tracks") or ()), "vias": list(data.get("vias") or ())},
        stackup=Stackup(source="file" if st_layers else "missing", layers=st_layers),
        source={"sha256": str(data.get("sha256") or ""), "backend": "kicad11_ipc"},
    )
    return derive(board)


def _worker_main() -> int:
    parser = argparse.ArgumentParser(description="KiCad 11 / 10.99 IPC JSON worker")
    parser.add_argument("--req", required=True)
    parser.add_argument("--res", required=True)
    args = parser.parse_args()
    payload = json.loads(Path(args.req).read_text(encoding="utf-8"))
    out = _execute_op_in_process(payload["op"], payload["params"])
    Path(args.res).write_text(json.dumps(out, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(_worker_main())

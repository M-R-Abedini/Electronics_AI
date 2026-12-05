# SPDX-License-Identifier: MIT
"""Probe what an upstream KiCad 10.99 / 11 headless IPC server can do for the placer.

Measurement tool for ``docs/KICAD11_IPC_COVERAGE.md``. It is NOT part of the production
engine path and never touches the KiCad 10.0.x install or its configuration.

What it does, each step recorded (ok / error) in a JSON report:

  1. copies ``--board`` (and its ``.kicad_pro``) into a fresh work folder; the server only ever
     sees the copy, because 10.99 saves files KiCad 10 cannot open;
  2. starts ``<kicad-root>/bin/kicad-cli api-server --socket <sock> <copy>`` with config, cache
     and temp redirected into the work folder;
  3. GetVersion, GetOpenDocuments, GetItems (footprints, tracks, vias, zones);
  4. RunBoardJobExportSpecctraDsn on the untouched board (baseline DSN);
  5. moves one unlocked footprint +2 mm with UpdateItems inside BeginCommit/EndCommit, exports a
     DSN again WITHOUT saving, then SaveDocument and exports a third DSN; comparing the
     footprint's ``(place ...)`` line answers whether the DSN job sees in-memory edits, the saved
     file, or a board cached at the first job (source reading says: the file on disk);
  6. FlipItems (BFD_LEFT_RIGHT) on a second footprint and reads its layer back;
  7. ImportSpecctraSession with ``--ses`` or with a session routed by Freerouting from the
     exported DSN (``--freerouting-jar`` + ``--java``), counting tracks/vias before and after;
  8. RefillZones, StartDrcTask / GetDrcTaskResult (unconnected-item count), SaveCopyOfDocument.

Needs ``pynng`` and ``protobuf`` (for example the ``ipc_venv`` used by ``kicad11_ipc.py``) and a
FileDescriptorSet built from the nightly's own ``api/proto`` tree, because upstream KiCad does not
install one::

    protoc -I api/proto --include_imports --descriptor_set_out=api.desc $(find api/proto -name '*.proto')

Example::

    python scripts/kicad11_ipc_probe.py --kicad-root D:/k1099 --desc api.desc \
        --board D:/project/example/PICO-EVB-main/.../PICO-EVB_Rev_A.kicad_pcb --out probe_out
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path
from typing import Any

DOCTYPE_PCB = 3
AS_OK = 1
CMA_COMMIT = 1
BFD_LEFT_RIGHT = 1
TS_RUNNING = 1
TS_COMPLETED = 2
KOT = {"footprint": 1, "track": 11, "via": 12, "arc": 13, "zone": 16}
NM_PER_MM = 1_000_000


class Ipc:
    """Minimal ``kiapi`` client: protobuf messages resolved from a descriptor set, NNG REQ socket."""

    def __init__(self, desc: Path, uri: str, timeout_ms: int = 180_000) -> None:
        import pynng
        from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

        fds = descriptor_pb2.FileDescriptorSet()
        fds.ParseFromString(desc.read_bytes())
        self.pool = descriptor_pool.DescriptorPool()
        for fp in fds.file:
            self.pool.Add(fp)
        self._factory = message_factory
        self.token = ""
        self.sock = pynng.Req0(recv_timeout=timeout_ms, send_timeout=30_000)
        self.sock.dial(uri, block=True)

    def new(self, name: str, **fields: Any) -> Any:
        msg = self._factory.GetMessageClass(self.pool.FindMessageTypeByName(name))()
        for key, value in fields.items():
            if hasattr(value, "CopyFrom"):  # composite fields cannot be assigned, only copied into
                getattr(msg, key).CopyFrom(value)
            else:
                setattr(msg, key, value)
        return msg

    def call(self, req: Any, resp_name: str | None = None) -> Any:
        env = self.new("kiapi.common.ApiRequest")
        env.header.kicad_token = self.token
        env.header.client_name = "eai-kicad11-probe"
        env.message.Pack(req)
        self.sock.send(env.SerializeToString())
        resp = self.new("kiapi.common.ApiResponse")
        resp.ParseFromString(self.sock.recv())
        if resp.header.kicad_token:
            self.token = resp.header.kicad_token
        if int(resp.status.status) != AS_OK:
            raise RuntimeError(f"status={resp.status.status} {resp.status.error_message}")
        if resp_name is None:
            return resp
        out = self.new(resp_name)
        if resp.message.value:
            resp.message.Unpack(out)
        return out

    def unpack(self, any_msg: Any) -> Any:
        name = any_msg.type_url.split("/")[-1]
        out = self.new(name)
        any_msg.Unpack(out)
        return out


def isolated_env(kicad_root: Path, work: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("KICAD")}
    path = [p for p in env.get("PATH", "").split(os.pathsep) if p and "kicad" not in p.lower()]
    env["PATH"] = os.pathsep.join([str(kicad_root / "bin"), *path])
    for sub in ("config", "cache", "tmp"):
        (work / "state" / sub).mkdir(parents=True, exist_ok=True)
    cfg, cache, tmp = (str(work / "state" / s) for s in ("config", "cache", "tmp"))
    env.update(KICAD_CONFIG_HOME=cfg, XDG_CONFIG_HOME=cfg, APPDATA=cfg, XDG_CACHE_HOME=cache,
               LOCALAPPDATA=cache, TEMP=tmp, TMP=tmp)
    return env


def place_line(dsn: Path, ref: str) -> str | None:
    if not dsn.is_file():
        return None
    m = re.search(r"\(place\s+\"?" + re.escape(ref) + r"\"?\s+[^()]*", dsn.read_text(errors="replace"))
    return " ".join(m.group(0).split()) if m else None


class Probe:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.report: dict[str, Any] = {"steps": {}, "kicad_root": str(args.kicad_root)}
        self.out = Path(args.out).resolve()
        self.out.mkdir(parents=True, exist_ok=True)
        self.work = Path(tempfile.mkdtemp(prefix="eai_k11_probe_"))

    def step(self, name: str, fn) -> Any:
        t0 = time.monotonic()
        print(f"[probe] {name} ...", flush=True)
        try:
            value = fn()
            self.report["steps"][name] = {"ok": True, "s": round(time.monotonic() - t0, 3), "result": value}
            return value
        except Exception as exc:  # noqa: BLE001  # a probe records failures instead of stopping
            self.report["steps"][name] = {"ok": False, "s": round(time.monotonic() - t0, 3),
                                          "error": f"{type(exc).__name__}: {exc}",
                                          "trace": traceback.format_exc(limit=3)}
            return None

    # ---------------------------------------------------------------- helpers
    def header(self) -> Any:
        return self.ipc.new("kiapi.common.types.ItemHeader", document=self.doc)

    def items(self, *kinds: str) -> list[Any]:
        req = self.ipc.new("kiapi.common.commands.GetItems")
        req.header.CopyFrom(self.header())
        req.types.extend(KOT[k] for k in kinds)
        resp = self.ipc.call(req, "kiapi.common.commands.GetItemsResponse")
        return [self.ipc.unpack(a) for a in resp.items]

    def export_dsn(self, name: str) -> dict[str, Any]:
        req = self.ipc.new("kiapi.board.jobs.RunBoardJobExportSpecctraDsn")
        req.job_settings.document.CopyFrom(self.doc)
        req.job_settings.output_path = str(self.out / name)
        resp = self.ipc.call(req, "kiapi.common.types.RunJobResponse")
        path = self.out / name
        return {"status": int(resp.status), "message": resp.message, "outputs": list(resp.output_path),
                "bytes": path.stat().st_size if path.is_file() else 0}

    def commit(self, fn) -> Any:
        begin = self.ipc.call(self.ipc.new("kiapi.common.commands.BeginCommit", header=self.header()),
                              "kiapi.common.commands.BeginCommitResponse")
        result = fn()
        end = self.ipc.new("kiapi.common.commands.EndCommit", action=CMA_COMMIT, message="eai probe")
        end.id.CopyFrom(begin.id)
        end.header.CopyFrom(self.header())
        self.ipc.call(end)
        return result

    # ---------------------------------------------------------------- steps
    def run(self) -> dict[str, Any]:
        src = Path(self.args.board).resolve()
        copy = self.work / src.name
        shutil.copy2(src, copy)
        pro = src.with_suffix(".kicad_pro")
        if pro.is_file():
            shutil.copy2(pro, copy.with_suffix(".kicad_pro"))
        self.report["board_copy"] = str(copy)
        cli = Path(self.args.kicad_root) / "bin" / ("kicad-cli.exe" if os.name == "nt" else "kicad-cli")
        sock = self.work / "state" / "api.sock"
        env = isolated_env(Path(self.args.kicad_root), self.work)
        self.cli, self.env = cli, env
        # Server output goes to files: through a pipe its stdout is block-buffered, so waiting for the
        # "listening at" banner can hang forever. Readiness is detected by a successful GetVersion.
        log_out = open(self.work / "server.stdout.log", "wb")  # noqa: SIM115  # closed in finally
        log_err = open(self.work / "server.stderr.log", "wb")  # noqa: SIM115
        t0 = time.monotonic()
        proc = subprocess.Popen([str(cli), "api-server", "--socket", str(sock), str(copy)], env=env,
                                stdin=subprocess.DEVNULL, stdout=log_out, stderr=log_err)
        try:
            uri = f"ipc://{sock}"
            last: Exception | None = None
            deadline = time.monotonic() + self.args.start_timeout
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError(f"api-server exited with {proc.returncode}")
                try:
                    ipc = Ipc(Path(self.args.desc), uri, timeout_ms=5_000)
                    ipc.call(ipc.new("kiapi.common.commands.GetVersion"))
                    ipc.sock.recv_timeout = 600_000
                    self.ipc = ipc
                    break
                except Exception as exc:  # noqa: BLE001  # not listening yet
                    last = exc
                    time.sleep(0.5)
            else:
                raise TimeoutError(f"api-server not reachable at {uri}: {last}")
            self.report["server_ready_s"] = round(time.monotonic() - t0, 2)
            self._steps(copy)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
            log_out.close()
            log_err.close()
            for name in ("stdout", "stderr"):
                text = (self.work / f"server.{name}.log").read_bytes().decode(errors="replace")
                self.report[f"server_{name}_tail"] = text[-2000:]
        return self.report

    def _steps(self, copy: Path) -> None:
        ipc = self.ipc
        self.step("get_version", lambda: ipc.call(ipc.new("kiapi.common.commands.GetVersion"),
                                                  "kiapi.common.commands.GetVersionResponse")
                  .version.full_version)

        def open_doc():
            resp = ipc.call(ipc.new("kiapi.common.commands.GetOpenDocuments", type=DOCTYPE_PCB),
                            "kiapi.common.commands.GetOpenDocumentsResponse")
            self.doc = resp.documents[0]
            return self.doc.board_filename

        if self.step("open_document", open_doc) is None:
            return
        counts = self.step("get_items", lambda: {k: len(self.items(k)) for k in KOT})
        fps = self.items("footprint")
        movable = [f for f in fps if int(f.locked) != 2]  # LS_LOCKED == 2
        if len(movable) < 2:
            self.report["note"] = "board needs two unlocked footprints"
            return
        target, flip_target = movable[0], movable[1]
        ref = target.reference_field.text.text.text  # Field -> BoardText -> Text -> string
        self.report["moved_ref"] = ref
        self.report["flipped_ref"] = flip_target.reference_field.text.text.text

        self.step("dsn_baseline", lambda: self.export_dsn("0_baseline.dsn"))

        def move():
            target.position.x_nm += 2 * NM_PER_MM
            req = ipc.new("kiapi.common.commands.UpdateItems")
            req.header.CopyFrom(self.header())
            req.items.add().Pack(target)
            resp = ipc.call(req, "kiapi.common.commands.UpdateItemsResponse")
            return [int(r.status.code) for r in resp.updated_items]

        self.step("move_footprint_update_items", lambda: self.commit(move))
        self.step("dsn_after_move_unsaved", lambda: self.export_dsn("1_moved_unsaved.dsn"))
        self.step("save_document", lambda: ipc.call(ipc.new("kiapi.common.commands.SaveDocument",
                                                            document=self.doc)) and True)
        self.step("dsn_after_save", lambda: self.export_dsn("2_moved_saved.dsn"))

        def cli_export():  # the B1 workaround: a separate kicad-cli process reads the saved file
            res = subprocess.run([str(self.cli), "pcb", "export", "specctra", "-o", str(self.out / "3_cli_saved.dsn"),
                                  str(copy)], env=self.env, stdin=subprocess.DEVNULL, capture_output=True,
                                 text=True, timeout=300, check=False)
            return {"returncode": res.returncode, "stderr": res.stderr[-500:]}

        self.step("dsn_cli_after_save", cli_export)
        names = ("0_baseline.dsn", "1_moved_unsaved.dsn", "2_moved_saved.dsn", "3_cli_saved.dsn")
        lines = {n: place_line(self.out / n, ref) for n in names}
        self.report["dsn_place_lines"] = lines
        self.report["dsn_sees_unsaved_edit"] = lines["1_moved_unsaved.dsn"] != lines["0_baseline.dsn"]
        self.report["dsn_sees_saved_edit"] = lines["2_moved_saved.dsn"] != lines["0_baseline.dsn"]
        self.report["cli_dsn_sees_saved_edit"] = lines["3_cli_saved.dsn"] != lines["0_baseline.dsn"]

        def flip():
            req = ipc.new("kiapi.board.commands.FlipItems", direction=BFD_LEFT_RIGHT)
            req.header.CopyFrom(self.header())
            req.items.add().value = flip_target.id.value
            resp = ipc.call(req, "kiapi.board.commands.FlipItemsResponse")
            after = [ipc.unpack(r.item) for r in resp.flipped_items if r.item.value]
            return {"before_layer": int(flip_target.layer), "after_layer": [int(a.layer) for a in after]}

        self.step("flip_footprint", lambda: self.commit(flip))

        ses = Path(self.args.ses).resolve() if self.args.ses else None
        if ses is None and self.args.freerouting_jar and self.args.java:
            ses = self.out / "routed.ses"
            # route the DSN that matches the saved board (the in-server job may export a cached one)
            dsn = self.out / ("3_cli_saved.dsn" if (self.out / "3_cli_saved.dsn").is_file() else "2_moved_saved.dsn")

            def route():
                res = subprocess.run(
                    [self.args.java, "-Djava.awt.headless=true", "-jar", self.args.freerouting_jar, "-de", str(dsn),
                     "-do", str(ses), "-mp", str(self.args.passes), f"--user_data_path={self.work / 'fr'}",
                     "--gui.enabled=false", "--api_server.enabled=false", "--mcp_server.enabled=false", "-da",
                     "--usage_and_diagnostic_data.disable_analytics=true", "--profile.allow_telemetry=false"],
                    capture_output=True, text=True, timeout=self.args.route_timeout, check=False)
                return {"dsn": dsn.name, "returncode": res.returncode, "ses_bytes": ses.stat().st_size
                        if ses.is_file() else 0, "log_tail": (res.stdout + res.stderr)[-800:]}

            self.step("freerouting", route)
        if ses is not None and ses.is_file():
            before = {k: len(self.items(k)) for k in ("track", "arc", "via")}

            def import_ses():
                req = ipc.new("kiapi.board.commands.ImportSpecctraSession", session_path=str(ses))
                req.board.CopyFrom(self.doc)
                resp = ipc.call(req, "kiapi.board.commands.ImportSpecctraSessionResponse")
                after = {k: len(self.items(k)) for k in ("track", "arc", "via")}
                return {"skipped": int(resp.skipped_count), "report": resp.report[-1500:],
                        "before": before, "after": after}

            self.step("import_specctra_session", import_ses)
        else:
            self.report["steps"]["import_specctra_session"] = {"ok": None, "skipped": "no session file"}

        def refill():
            req = ipc.new("kiapi.board.commands.RefillZones")
            req.board.CopyFrom(self.doc)
            ipc.call(req)
            zones = self.items("zone")
            return {"zones": len(zones), "filled": sum(bool(z.filled) for z in zones)}

        self.step("refill_zones", refill)

        def drc():
            req = ipc.new("kiapi.board.tasks.StartDrcTask")
            req.board.CopyFrom(self.doc)
            tok = ipc.call(req, "kiapi.common.tasks.StartTaskResponse").token
            deadline = time.monotonic() + 600
            while time.monotonic() < deadline:
                st = ipc.call(ipc.new("kiapi.common.tasks.GetTaskStatus", token=tok),
                              "kiapi.common.tasks.TaskStatusResponse")
                if int(st.state) != TS_RUNNING:
                    break
                time.sleep(0.5)
            res = ipc.call(ipc.new("kiapi.board.tasks.GetDrcTaskResult", token=tok),
                           "kiapi.board.tasks.DrcTaskResult")
            kinds: dict[str, int] = {}
            for v in res.violations:
                kinds[str(v.violating_rule or v.error_type)] = kinds.get(str(v.violating_rule or v.error_type), 0) + 1
            return {"violations": len(res.violations), "by_kind": kinds}

        self.step("drc_task", drc)
        self.step("save_copy", lambda: ipc.call(ipc.new("kiapi.common.commands.SaveCopyOfDocument",
                                                        document=self.doc,
                                                        path=str(self.out / ("probe_" + copy.name)))) and True)
        self.report["counts"] = counts


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--kicad-root", required=True, help="KiCad 10.99/11 tree (has bin/kicad-cli)")
    ap.add_argument("--desc", required=True, help="FileDescriptorSet built from that build's api/proto")
    ap.add_argument("--board", required=True, help="corpus .kicad_pcb; only a copy is opened")
    ap.add_argument("--out", required=True)
    ap.add_argument("--ses", help="existing Specctra session to import instead of routing")
    ap.add_argument("--freerouting-jar")
    ap.add_argument("--java")
    ap.add_argument("--passes", type=int, default=3)
    ap.add_argument("--route-timeout", type=int, default=900)
    ap.add_argument("--start-timeout", type=int, default=180, help="seconds to wait for the server")
    args = ap.parse_args(argv)
    if "10.0" in Path(args.kicad_root).as_posix().split("/"):
        ap.error("refusing to run against a KiCad 10.0 install; point --kicad-root at a 10.99/11 tree")
    report = Probe(args).run()
    out = Path(args.out) / "probe_report.json"
    out.write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
    print(json.dumps({k: v.get("ok") for k, v in report["steps"].items()}, indent=1))
    print(f"report: {out}")
    return 0 if all(v.get("ok") is not False for v in report["steps"].values()) else 1


if __name__ == "__main__":
    sys.exit(main())

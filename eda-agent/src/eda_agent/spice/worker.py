# SPDX-License-Identifier: Apache-2.0
"""Short-lived isolated child process wrapper for KiCad's ``ngspice.dll`` shared library.

NEVER import and execute ``run_in_current_process`` inside the long-lived MCP host server;
always invoke via ``eda_agent.spice.runner.run_spice_isolated`` so any segfault, ``abort()``,
OOM, or ``ControlledExit`` stays strictly isolated inside this short-lived child process.
"""

from __future__ import annotations

import ctypes
import json
import os
import sys
from pathlib import Path
from typing import Any

from .analysis import thin_waveform_min_max


class NGComplex(ctypes.Structure):
    _fields_ = [("cx_real", ctypes.c_double), ("cx_imag", ctypes.c_double)]


class VectorInfo(ctypes.Structure):
    _fields_ = [
        ("v_name", ctypes.c_char_p),
        ("v_type", ctypes.c_int),
        ("v_flags", ctypes.c_short),
        ("v_realdata", ctypes.POINTER(ctypes.c_double)),
        ("v_compdata", ctypes.POINTER(NGComplex)),
        ("v_length", ctypes.c_int),
    ]


_SEND_CHAR_CB = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p)
_SEND_STAT_CB = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p)
_CTRL_EXIT_CB = ctypes.CFUNCTYPE(
    ctypes.c_int, ctypes.c_int, ctypes.c_bool, ctypes.c_bool, ctypes.c_int, ctypes.c_void_p
)


class _IsolatedNgSpiceSession:
    """Pins all C callbacks on the instance so Python GC never collects them while ngspice runs."""

    def __init__(self, dll_path: Path) -> None:
        self.dll_path = Path(dll_path).resolve()
        self.logs: list[str] = []
        self.errors: list[str] = []
        self.controlled_exit_triggered = False
        self.controlled_exit_status: int | None = None
        self._dll_dir_handle: Any = None

        if sys.platform == "win32" and hasattr(os, "add_dll_directory"):
            self._dll_dir_handle = os.add_dll_directory(str(self.dll_path.parent))

        self.lib = ctypes.CDLL(str(self.dll_path))

        # Pin CFUNCTYPE callbacks explicitly as instance attributes!
        self._cb_send_char = _SEND_CHAR_CB(self._on_char)
        self._cb_send_stat = _SEND_STAT_CB(self._on_stat)
        self._cb_ctrl_exit = _CTRL_EXIT_CB(self._on_exit)

        self.lib.ngSpice_Init.argtypes = [
            _SEND_CHAR_CB,
            _SEND_STAT_CB,
            _CTRL_EXIT_CB,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        self.lib.ngSpice_Init.restype = ctypes.c_int
        self.lib.ngSpice_Circ.argtypes = [ctypes.POINTER(ctypes.c_char_p)]
        self.lib.ngSpice_Circ.restype = ctypes.c_int
        self.lib.ngSpice_Command.argtypes = [ctypes.c_char_p]
        self.lib.ngSpice_Command.restype = ctypes.c_int
        self.lib.ngSpice_CurPlot.restype = ctypes.c_char_p
        self.lib.ngSpice_AllVecs.argtypes = [ctypes.c_char_p]
        self.lib.ngSpice_AllVecs.restype = ctypes.POINTER(ctypes.c_char_p)
        self.lib.ngGet_Vec_Info.argtypes = [ctypes.c_char_p]
        self.lib.ngGet_Vec_Info.restype = ctypes.POINTER(VectorInfo)

        rc = self.lib.ngSpice_Init(
            self._cb_send_char,
            self._cb_send_stat,
            self._cb_ctrl_exit,
            None,
            None,
            None,
            None,
        )
        if rc != 0:
            raise RuntimeError(f"ngSpice_Init failed with rc={rc}")

    def _on_char(self, msg: bytes | None, _ident: int, _ud: Any) -> int:
        if msg:
            text = msg.decode("utf-8", errors="replace")
            if len(self.logs) < 500:
                self.logs.append(text)
            low = text.lower()
            if (
                len(self.errors) < 100
                and ("error" in low or "fatal" in low or "aborted" in low or "singular matrix" in low)
            ):
                self.errors.append(text)
        return 0

    def _on_stat(self, _msg: bytes | None, _ident: int, _ud: Any) -> int:
        return 0

    def _on_exit(self, status: int, _immediate: bool, _quit_exit: bool, _ident: int, _ud: Any) -> int:
        self.controlled_exit_triggered = True
        self.controlled_exit_status = int(status)
        self.errors.append(f"ngspice ControlledExit(status={status})")
        return 0

    def run_netlist(
        self,
        netlist: str,
        *,
        commands: list[str] | None = None,
        max_points: int = 400,
    ) -> dict[str, Any]:
        raw_lines = [ln.rstrip("\r\n") for ln in netlist.splitlines()]
        if not raw_lines or not any(ln.strip() for ln in raw_lines):
            return {"ok": False, "reason": "empty netlist", "logs": self.logs, "errors": ["empty netlist"]}

        encoded = [ln.encode("utf-8", errors="replace") for ln in raw_lines]
        c_arr = (ctypes.c_char_p * (len(encoded) + 1))(*encoded, None)
        circ_rc = self.lib.ngSpice_Circ(c_arr)
        if circ_rc != 0 or self.controlled_exit_triggered:
            return {
                "ok": False,
                "reason": f"ngSpice_Circ rejected netlist (rc={circ_rc})",
                "controlled_exit": self.controlled_exit_triggered,
                "controlled_exit_status": self.controlled_exit_status,
                "logs": self.logs,
                "errors": self.errors,
            }

        cmd_list = list(commands) if commands else ["run"]
        for cmd in cmd_list:
            rc = self.lib.ngSpice_Command(cmd.encode("utf-8"))
            if rc != 0 or self.controlled_exit_triggered:
                return {
                    "ok": False,
                    "reason": f"ngSpice_Command({cmd!r}) failed (rc={rc})",
                    "controlled_exit": self.controlled_exit_triggered,
                    "controlled_exit_status": self.controlled_exit_status,
                    "logs": self.logs,
                    "errors": self.errors,
                }

        plot_bytes = self.lib.ngSpice_CurPlot()
        plot = plot_bytes.decode("utf-8", errors="replace") if plot_bytes else ""
        if not plot or plot == "const":
            return {
                "ok": False,
                "reason": "ngspice simulation produced no analysis plot (check netlist directives / convergence)",
                "plot": plot,
                "controlled_exit": self.controlled_exit_triggered,
                "logs": self.logs,
                "errors": self.errors,
            }

        # Read every vector immediately (ngGet_Vec_Info returns a static struct overwritten on next call!)
        vecs_ptr = self.lib.ngSpice_AllVecs(plot.encode("utf-8"))
        vec_names: list[str] = []
        k = 0
        while vecs_ptr and vecs_ptr[k]:
            vec_names.append(vecs_ptr[k].decode("utf-8", errors="replace"))
            k += 1

        raw_vectors: dict[str, dict[str, Any]] = {}
        for vname in vec_names:
            info_ptr = self.lib.ngGet_Vec_Info(vname.encode("utf-8"))
            if not info_ptr:
                continue
            info = info_ptr.contents
            length = max(0, int(info.v_length))
            is_comp = bool(info.v_compdata) and not bool(info.v_realdata)
            if is_comp:
                re_vals = [float(info.v_compdata[i].cx_real) for i in range(length)]
                im_vals = [float(info.v_compdata[i].cx_imag) for i in range(length)]
                raw_vectors[vname] = {"is_complex": True, "length": length, "real": re_vals, "imag": im_vals}
            elif info.v_realdata:
                re_vals = [float(info.v_realdata[i]) for i in range(length)]
                raw_vectors[vname] = {"is_complex": False, "length": length, "real": re_vals}

        # Apply TH_MIN_MAX thinning to real transient/sweep vectors when length > max_points
        axis_name = next((a for a in ("time", "frequency", "v-sweep", "i-sweep") if a in raw_vectors), None)
        axis_vals = raw_vectors[axis_name]["real"] if axis_name else None
        vectors_out: dict[str, Any] = {}
        for vname, vdata in raw_vectors.items():
            if (
                max_points > 0
                and not vdata["is_complex"]
                and axis_vals is not None
                and vname != axis_name
                and vdata["length"] > max_points
            ):
                tx, ty = thin_waveform_min_max(axis_vals, vdata["real"], max_points=max_points)
                vectors_out[vname] = {
                    "is_complex": False,
                    "length": len(ty),
                    "original_length": vdata["length"],
                    "thinned": True,
                    "axis": tx,
                    "real": ty,
                }
            else:
                vectors_out[vname] = vdata

        has_fatal = any("fatal" in e.lower() or "simulation(s) aborted" in e.lower() for e in self.errors)
        return {
            "ok": not has_fatal and not self.controlled_exit_triggered and len(vectors_out) > 0,
            "plot": plot,
            "vectors": vectors_out,
            "controlled_exit": self.controlled_exit_triggered,
            "controlled_exit_status": self.controlled_exit_status,
            "logs": self.logs,
            "errors": self.errors,
        }


def _main() -> int:
    try:
        payload = json.loads(sys.stdin.read())
        dll_path = Path(payload["dll_path"])
        netlist = str(payload["netlist"])
        commands = payload.get("commands")
        max_points = int(payload.get("max_points", 400))
        session = _IsolatedNgSpiceSession(dll_path)
        result = session.run_netlist(netlist, commands=commands, max_points=max_points)
        sys.stdout.write(json.dumps(result))
        sys.stdout.flush()
        return 0 if result.get("ok") else 2
    except Exception as exc:  # noqa: BLE001 - worker boundary always returns structured JSON
        sys.stdout.write(
            json.dumps({
                "ok": False,
                "reason": f"ngspice worker exception: {type(exc).__name__}: {exc}",
                "errors": [f"{type(exc).__name__}: {exc}"],
            })
        )
        sys.stdout.flush()
        return 1


if __name__ == "__main__":
    raise SystemExit(_main())

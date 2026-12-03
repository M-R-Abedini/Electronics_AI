# SPDX-License-Identifier: Apache-2.0
"""Host-side supervisor for isolated ``ngspice.dll`` subprocess execution with Windows Job Object OOM cap.

Guarantees:
  - The MCP host process NEVER loads ``ngspice.dll`` in-process.
  - Every simulation executes in a short-lived child process bound to a Windows Job Object
    enforcing ``JOB_OBJECT_LIMIT_PROCESS_MEMORY`` + ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``.
  - Hard wall-clock timeout kills hung or diverging transient simulations cleanly.
  - Supports non-destructive parameter sweeps and Middlebrook / Tian loop-gain stability runs.
"""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..libgen.ipc7351 import find_kicad_cli
from .analysis import (
    apply_param_overrides,
    build_middlebrook_tian_netlists,
    compute_tian_loop_gain,
)

# Win32 Job Object constants for process memory cap & automatic child cleanup
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


@dataclass
class SpiceRunResult:
    """Structured result of one isolated ``ngspice.dll`` simulation run."""

    ok: bool
    plot: str = ""
    vectors: dict[str, Any] = field(default_factory=dict)
    logs: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    reason: str = ""
    crashed: bool = False
    timed_out: bool = False
    controlled_exit: bool = False
    returncode: int = 0
    elapsed_ms: float = 0.0
    job_object_active: bool = False
    max_memory_mb: int = 512


def find_ngspice_dll() -> Path | None:
    """Discover KiCad's bundled ``ngspice.dll`` (Windows) or ``libngspice.so/.dylib``."""
    env_dll = os.getenv("ELECTRONICS_AI_NGSPICE_DLL", "").strip()
    if env_dll and Path(env_dll).is_file():
        return Path(env_dll).resolve()

    cli = find_kicad_cli()
    if cli:
        bin_dir = Path(cli).resolve().parent
        for name in ("ngspice.dll", "libngspice.so", "libngspice.so.0", "libngspice.dylib"):
            cand = bin_dir / name
            if cand.is_file():
                return cand
            cand_lib = bin_dir.parent / "lib" / name
            if cand_lib.is_file():
                return cand_lib

    for cand_str in (
        r"C:\Program Files\KiCad\10.0\bin\ngspice.dll",
        r"C:\Program Files\KiCad\9.0\bin\ngspice.dll",
        "/usr/lib/x86_64-linux-gnu/libngspice.so.0",
        "/usr/lib/libngspice.so",
    ):
        p = Path(cand_str)
        if p.is_file():
            return p
    return None


def _attach_windows_job_object(proc_handle: int, max_memory_mb: int) -> int | None:
    """Bind ``proc_handle`` to a Windows Job Object enforcing process memory cap + kill-on-close."""
    if sys.platform != "win32":
        return None
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateJobObjectW.restype = ctypes.c_void_p
    kernel32.SetInformationJobObject.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
    ]
    kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]

    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        return None
    info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = (
        _JOB_OBJECT_LIMIT_PROCESS_MEMORY | _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    )
    info.ProcessMemoryLimit = max(64, int(max_memory_mb)) * 1024 * 1024
    ok_set = kernel32.SetInformationJobObject(
        job,
        _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
        ctypes.byref(info),
        ctypes.sizeof(info),
    )
    if not ok_set:
        kernel32.CloseHandle(job)
        return None
    ok_assign = kernel32.AssignProcessToJobObject(job, ctypes.c_void_p(proc_handle))
    if not ok_assign:
        kernel32.CloseHandle(job)
        return None
    return int(job)


def _close_windows_handle(handle: int | None) -> None:
    if handle and sys.platform == "win32":
        ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(handle))


def run_spice_isolated(
    netlist: str,
    *,
    dll_path: Path | str | None = None,
    timeout_s: float = 30.0,
    max_memory_mb: int = 512,
    max_points: int = 400,
    commands: list[str] | None = None,
) -> SpiceRunResult:
    """Execute a SPICE netlist inside a short-lived isolated ``ngspice.dll`` subprocess."""
    t0 = time.monotonic()
    dll = Path(dll_path).resolve() if dll_path else find_ngspice_dll()
    if dll is None or not dll.is_file():
        return SpiceRunResult(
            ok=False,
            reason="ngspice.dll / libngspice not found (install KiCad 10 or set ELECTRONICS_AI_NGSPICE_DLL).",
            elapsed_ms=round((time.monotonic() - t0) * 1000, 2),
        )

    req_payload = json.dumps({
        "dll_path": str(dll),
        "netlist": netlist,
        "commands": commands,
        "max_points": int(max_points),
    })

    env = dict(os.environ)
    src_root = str(Path(__file__).resolve().parents[2])
    existing_pp = env.get("PYTHONPATH", "")
    if src_root not in existing_pp:
        env["PYTHONPATH"] = src_root + (os.pathsep + existing_pp if existing_pp else "")

    proc = subprocess.Popen(
        [sys.executable, "-m", "eda_agent.spice.worker"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    job_handle: int | None = None
    try:
        if sys.platform == "win32" and hasattr(proc, "_handle"):
            job_handle = _attach_windows_job_object(int(proc._handle), max_memory_mb)

        try:
            stdout_text, stderr_text = proc.communicate(input=req_payload, timeout=float(timeout_s))
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            return SpiceRunResult(
                ok=False,
                timed_out=True,
                returncode=-9,
                reason=f"ngspice isolated worker timed out after {timeout_s:.1f}s and was terminated.",
                elapsed_ms=round((time.monotonic() - t0) * 1000, 2),
                job_object_active=job_handle is not None,
                max_memory_mb=max_memory_mb,
            )
    finally:
        _close_windows_handle(job_handle)

    elapsed_ms = round((time.monotonic() - t0) * 1000, 2)
    rc = int(proc.returncode or 0)

    # Parse structured JSON output; non-JSON + non-zero exit indicates native DLL crash/OOM/segfault
    raw_out = (stdout_text or "").strip()
    if not raw_out:
        return SpiceRunResult(
            ok=False,
            crashed=True,
            returncode=rc,
            reason=f"ngspice isolated worker crashed/terminated cleanly (rc={rc}); host unaffected.",
            errors=[stderr_text.strip()] if stderr_text.strip() else [f"child exited rc={rc}"],
            elapsed_ms=elapsed_ms,
            job_object_active=job_handle is not None,
            max_memory_mb=max_memory_mb,
        )

    try:
        data = json.loads(raw_out)
    except json.JSONDecodeError:
        return SpiceRunResult(
            ok=False,
            crashed=True,
            returncode=rc,
            reason=f"ngspice isolated worker emitted malformed output (rc={rc}); host unaffected.",
            errors=[raw_out[:400], stderr_text.strip()[:400]],
            elapsed_ms=elapsed_ms,
            job_object_active=job_handle is not None,
            max_memory_mb=max_memory_mb,
        )

    return SpiceRunResult(
        ok=bool(data.get("ok")),
        plot=str(data.get("plot") or ""),
        vectors=dict(data.get("vectors") or {}),
        logs=list(data.get("logs") or []),
        errors=list(data.get("errors") or []),
        reason=str(data.get("reason") or ""),
        crashed=rc not in (0, 1, 2),
        controlled_exit=bool(data.get("controlled_exit", False)),
        returncode=rc,
        elapsed_ms=elapsed_ms,
        job_object_active=job_handle is not None,
        max_memory_mb=max_memory_mb,
    )


def run_param_sweep_isolated(
    netlist: str,
    param_name: str,
    values: list[Any],
    *,
    dll_path: Path | str | None = None,
    timeout_s: float = 30.0,
    max_memory_mb: int = 512,
    max_points: int = 400,
) -> dict[str, Any]:
    """Run a non-destructive parameter sweep across ``values`` in isolated child workers."""
    steps: list[dict[str, Any]] = []
    all_ok = True
    for val in values:
        step_net = apply_param_overrides(netlist, {param_name: val})
        res = run_spice_isolated(
            step_net,
            dll_path=dll_path,
            timeout_s=timeout_s,
            max_memory_mb=max_memory_mb,
            max_points=max_points,
        )
        if not res.ok:
            all_ok = False
        steps.append({
            "param": param_name,
            "value": val,
            "ok": res.ok,
            "plot": res.plot,
            "vectors": res.vectors,
            "reason": res.reason,
            "elapsed_ms": res.elapsed_ms,
        })
    return {
        "ok": all_ok,
        "param": param_name,
        "step_count": len(steps),
        "steps": steps,
    }


def run_loop_gain_isolated(
    netlist: str,
    driver_node: str,
    return_node: str,
    *,
    ac_sweep: str = ".ac dec 20 1 10Meg",
    dll_path: Path | str | None = None,
    timeout_s: float = 30.0,
    max_memory_mb: int = 512,
) -> dict[str, Any]:
    """Execute full Middlebrook / Tian stability loop-gain analysis in two isolated workers."""
    v_net, i_net = build_middlebrook_tian_netlists(
        netlist, driver_node, return_node, ac_sweep=ac_sweep
    )
    r_v = run_spice_isolated(v_net, dll_path=dll_path, timeout_s=timeout_s, max_memory_mb=max_memory_mb, max_points=0)
    r_i = run_spice_isolated(i_net, dll_path=dll_path, timeout_s=timeout_s, max_memory_mb=max_memory_mb, max_points=0)
    if not (r_v.ok and r_i.ok):
        return {
            "ok": False,
            "reason": f"Loop-gain sub-run failed: v_inj={r_v.reason or 'ok'}, i_inj={r_i.reason or 'ok'}",
            "v_inj_errors": r_v.errors,
            "i_inj_errors": r_i.errors,
        }
    return compute_tian_loop_gain(r_v.vectors, r_i.vectors, driver_node, return_node)

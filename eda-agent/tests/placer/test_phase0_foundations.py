# SPDX-License-Identifier: MIT
"""Phase 0 foundation tests: KiCad 10.x semver, headless CLI tools, eda:BOX fix, timings, and Dual KiCadBackend."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from eda_agent.placer import toolchain
from eda_agent.placer.io import backend as kicad_backend
from eda_agent.placer.route.check import summarize_timings


def _call_mcp(mcp, name: str, **kwargs):
    res = asyncio.run(mcp.call_tool(name, kwargs))
    if isinstance(res, tuple):
        res = res[0]
    return json.loads(res[0].text)


def test_parse_semver_and_kicad11_detection():
    assert toolchain.parse_semver("10.0.8") == (10, 0, 8)
    assert toolchain.parse_semver("10.99.0-bp.13.5") == (10, 99, 0)
    assert toolchain.parse_semver("11.0.0-rc1") == (11, 0, 0)
    assert toolchain.parse_semver("unknown") is None

    assert toolchain.is_kicad11_ipc_series("10.0.8") is False
    assert toolchain.is_kicad11_ipc_series("10.0.9") is False
    assert toolchain.is_kicad11_ipc_series("10.99.0-bp.13.5") is True
    assert toolchain.is_kicad11_ipc_series("11.0.0") is True


def test_kicad_semver_accepts_10x_patches_and_blocks_11_without_opt_in(tmp_path, monkeypatch):
    toolchain.kicad.cache_clear()
    fake_root = tmp_path / "kicad"
    (fake_root / "bin").mkdir(parents=True)
    cli_name = "kicad-cli.exe" if toolchain.os.name == "nt" else "kicad-cli"
    py_name = "python.exe" if toolchain.os.name == "nt" else "python3"
    (fake_root / "bin" / cli_name).write_text("", encoding="utf-8")
    (fake_root / "bin" / py_name).write_text("", encoding="utf-8")
    monkeypatch.setenv("ELECTRONICS_AI_KICAD", str(fake_root))

    try:
        # Any stable 10.x >= 10.0.8 (including 10.0.9 and future 10.1.2) is accepted as verified_patch=True
        for ver in ("10.0.8", "10.0.9", "10.1.2"):
            toolchain.kicad.cache_clear()
            monkeypatch.setattr(
                toolchain.subprocess,
                "run",
                lambda *a, _v=ver, **kw: type("R", (), {"stdout": f"{_v}\n", "stderr": ""})(),
            )
            kc = toolchain.kicad()
            assert kc.version == ver
            assert kc.major == 10
            assert kc.verified_patch is True
            assert kc.ipc_api_server_capable is False

        # Older 10.0.6 (< 10.0.8) is still accepted on 10.x but flagged verified_patch=False
        toolchain.kicad.cache_clear()
        monkeypatch.setattr(
            toolchain.subprocess,
            "run",
            lambda *a, **kw: type("R", (), {"stdout": "10.0.6\n", "stderr": ""})(),
        )
        kc_old = toolchain.kicad()
        assert kc_old.version == "10.0.6"
        assert kc_old.verified_patch is False

        # 10.99.0 and 11.0.0-rc1 are rejected on SWIG path without allow_11_ipc=True
        for ver11 in ("10.99.0-bp.13.5", "11.0.0-rc1"):
            toolchain.kicad.cache_clear()
            monkeypatch.setattr(
                toolchain.subprocess,
                "run",
                lambda *a, _v=ver11, **kw: type("R", (), {"stdout": f"{_v}\n", "stderr": ""})(),
            )
            with pytest.raises(toolchain.ToolchainError, match="removed SWIG pcbnew"):
                toolchain.kicad()
            toolchain.kicad.cache_clear()
            kc11 = toolchain.kicad(allow_11_ipc=True)
            assert kc11.ipc_api_server_capable is True
            assert kc11.version == ver11

        # KiCad 11.0.0-rc1 prints plain "11.0.0" for `version` and puts "-rc1" in `--format about`
        toolchain.kicad.cache_clear()
        monkeypatch.setattr(
            toolchain.subprocess,
            "run",
            lambda cmd, *a, **kw: type(
                "R",
                (),
                {
                    "stdout": "Application: kicad-cli\n\nVersion: 11.0.0-rc1, release build\n"
                    if "--format" in cmd
                    else "11.0.0\n",
                    "stderr": "",
                },
            )(),
        )
        kc11_rc = toolchain.kicad(allow_11_ipc=True)
        assert kc11_rc.version == "11.0.0-rc1"
        assert kicad_backend.is_kicad11_ga_version(kc11_rc.version) is False

        # KiCad 9.x stays rejected
        toolchain.kicad.cache_clear()
        monkeypatch.setattr(
            toolchain.subprocess,
            "run",
            lambda *a, **kw: type("R", (), {"stdout": "9.0.4\n", "stderr": ""})(),
        )
        with pytest.raises(toolchain.ToolchainError, match="KiCad 10.x required"):
            toolchain.kicad()
    finally:
        toolchain.kicad.cache_clear()


def test_ngspice_runtime_detects_kicad_dll(tmp_path, monkeypatch):
    fake_root = tmp_path / "kicad10"
    (fake_root / "bin").mkdir(parents=True)
    cli_name = "kicad-cli.exe" if toolchain.os.name == "nt" else "kicad-cli"
    (fake_root / "bin" / cli_name).write_text("", encoding="utf-8")
    dll = fake_root / "bin" / "ngspice.dll"
    dll.write_bytes(b"MZ")
    monkeypatch.setenv("ELECTRONICS_AI_KICAD", str(fake_root))
    monkeypatch.setattr(toolchain, "_safe_which", lambda cmd: None)
    info = toolchain.ngspice_runtime()
    assert info["ok"] is True
    assert info["mode"] == "kicad_dll_subprocess"
    assert info["dll"] == str(dll)


def test_summarize_timings_rolls_up_helper_vs_freerouting():
    summary = summarize_timings(
        {
            "drc_input": 1.5,
            "prepare": 4.0,
            "freerouting": 120.0,
            "import_refill": 5.0,
            "drc_routed": 2.0,
            "sanitize_drc": 3.0,
            "verify_final_saved_board": 1.0,
        },
        total_s=140.0,
    )
    assert summary["helper_overhead_s"] == 13.0
    assert summary["freerouting_s"] == 120.0
    assert summary["drc_s"] == 3.5
    assert summary["helper_share_pct"] == 9.3
    assert summary["worker_warranted"] is False

    fast_run = summarize_timings({"prepare": 4.0, "freerouting": 8.0, "import_refill": 3.0}, total_s=18.0)
    assert fast_run["helper_overhead_s"] == 7.0
    assert fast_run["helper_share_pct"] == 38.9
    assert fast_run["worker_warranted"] is True


def test_kicad_generate_pcb_resolves_footprints_without_gui_bridge(tmp_path, monkeypatch):
    import eda_agent.tools.kicad as ktools
    from eda_agent.bridge.kicad_bridge import KiCadNotReachableError
    from mcp.server.fastmcp import FastMCP

    # Create a fake standard footprint library next to a fake kicad-cli
    fp_root = tmp_path / "kicad"
    cli = fp_root / "bin" / "kicad-cli"
    cli.parent.mkdir(parents=True)
    cli.write_text("", encoding="utf-8")
    pretty = fp_root / "share" / "kicad" / "footprints" / "Resistor_SMD.pretty"
    pretty.mkdir(parents=True)
    real_mod = (
        '(footprint "Resistor_SMD:R_0603_1608Metric"\n'
        '  (layer "F.Cu")\n'
        '  (pad "1" smd roundrect (at -0.8 0) (size 0.9 0.95) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
        '  (pad "2" smd roundrect (at 0.8 0) (size 0.9 0.95) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
        ')\n'
    )
    (pretty / "R_0603_1608Metric.kicad_mod").write_text(real_mod, encoding="utf-8")

    # Simulate GUI KiCad NOT running at all
    monkeypatch.setattr(
        ktools,
        "get_kicad_bridge",
        lambda: (_ for _ in ()).throw(KiCadNotReachableError("KiCad GUI closed")),
    )
    monkeypatch.setattr(ktools, "_kicad_cli_path", lambda: str(cli))

    m = FastMCP("test")
    ktools.register_kicad_tools(m)
    out_pcb = tmp_path / "board.kicad_pcb"
    plan = {
        "spec": "Headless footprint test",
        "summary": "Headless footprint test",
        "sheets": [{"name": "main"}],
        "zones": [],
        "parts": [
            {
                "refdes": "R1",
                "lib_ref": "R",
                "value": "10k",
                "footprint": "Resistor_SMD:R_0603_1608Metric",
                "status": "existing",
            },
            {
                "refdes": "R2",
                "lib_ref": "R",
                "value": "10k",
                "footprint": "Resistor_SMD:R_0603_1608Metric",
                "status": "existing",
            },
        ],
        "nets": [{"name": "GND", "pins": [{"refdes": "R1", "pin": "1"}, {"refdes": "R2", "pin": "1"}]}],
        "bom": [],
        "design_rules": [],
        "open_questions": [],
    }
    res = _call_mcp(m, "kicad_generate_pcb", plan_json=plan, output_path=str(out_pcb), render=False)
    assert res["ok"] is True, res
    assert res["resolved_footprints"] == 2
    assert "warnings" not in res
    pcb_text = out_pcb.read_text(encoding="utf-8")
    assert "eda:BOX" not in pcb_text
    assert "R_0603_1608Metric" in pcb_text


def test_kicad_export_gerbers_headless_with_board_path(tmp_path, monkeypatch):
    import eda_agent.tools.kicad as ktools
    from eda_agent.bridge.kicad_bridge import KiCadNotReachableError
    from mcp.server.fastmcp import FastMCP

    board = tmp_path / "demo.kicad_pcb"
    board.write_text("(kicad_pcb)", encoding="utf-8")
    out_dir = tmp_path / "gerbers"

    monkeypatch.setattr(
        ktools,
        "get_kicad_bridge",
        lambda: (_ for _ in ()).throw(KiCadNotReachableError("KiCad GUI closed")),
    )
    monkeypatch.setattr(ktools, "_kicad_cli_path", lambda: "/fake/kicad-cli")
    captured = {}

    async def fake_run_cli(cli, args):
        captured["cli"] = cli
        captured["args"] = args
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        (Path(out_dir) / "demo-F_Cu.gbr").write_text("G04*", encoding="utf-8")
        return {"returncode": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(ktools, "run_cli", fake_run_cli)
    m = FastMCP("test")
    ktools.register_kicad_tools(m)
    res = _call_mcp(m, "kicad_export_gerbers", output_dir=str(out_dir), board_path=str(board))
    assert res["ok"] is True
    assert captured["cli"] == "/fake/kicad-cli"
    assert str(board) in captured["args"]


def test_dual_kicad_backend_seam_and_env_isolation(tmp_path, monkeypatch):
    fake_k11 = tmp_path / "backplane_kicad"
    (fake_k11 / "bin").mkdir(parents=True)
    sandbox_state = tmp_path / "sandbox_state"

    env = kicad_backend.build_isolated_kicad_env(
        fake_k11,
        sandbox_state,
        base_env={
            "PATH": r"C:\Program Files\KiCad\10.0\bin;C:\Windows\System32",
            "KICAD10_FOOTPRINT_DIR": r"C:\Program Files\KiCad\10.0\share\kicad\footprints",
        },
    )
    assert "KiCad\\10.0" not in env["PATH"]
    assert str((fake_k11 / "bin").resolve()) in env["PATH"]
    assert "KICAD10_FOOTPRINT_DIR" not in env
    assert env["KICAD_CONFIG_HOME"] == str(sandbox_state / "config")
    assert kicad_backend.SWIG_FROZEN is True

    fake_install_10 = toolchain.KiCad(
        root=tmp_path, python=tmp_path / "py", cli=tmp_path / "cli",
        version="10.0.8", verified_patch=True, major=10, ipc_api_server_capable=False,
    )
    monkeypatch.setattr(kicad_backend, "kicad", lambda allow_11_ipc=True: fake_install_10)
    b10 = kicad_backend.select_backend("auto")
    assert isinstance(b10, kicad_backend.Kicad10SwigBackend)
    assert b10.capabilities()["swig_frozen"] is True

    fake_install_11 = toolchain.KiCad(
        root=tmp_path, python=tmp_path / "py", cli=tmp_path / "cli",
        version="10.99.0-bp.13.5", verified_patch=False, major=10, ipc_api_server_capable=True,
    )
    monkeypatch.setattr(kicad_backend, "kicad", lambda allow_11_ipc=True: fake_install_11)
    b11 = kicad_backend.select_backend("auto")
    assert isinstance(b11, kicad_backend.Kicad11IpcBackend)
    with pytest.raises(toolchain.ToolchainError):
        b11.read_board(tmp_path / "x.kicad_pcb")


def test_fake_pcb_solver_removed():
    repo_root = Path(__file__).resolve().parents[3]
    assert not (repo_root / "skills" / "electronics-ai" / "tools" / "pcb_solver" / "pcb_solver.py").exists()

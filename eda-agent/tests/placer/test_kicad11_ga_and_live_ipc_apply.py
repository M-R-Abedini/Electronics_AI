# SPDX-License-Identifier: Apache-2.0
"""Phase 4.5 Gate: KiCad 11.0 GA backend switch readiness & live kicad_ipc Partial-Proto UpdateItems/FlipItems/Rollback."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from eda_agent.placer.apply import ApplyError, apply_run, revert_apply
from eda_agent.placer.io.backend import (
    Kicad10SwigBackend,
    Kicad11IpcBackend,
    backend_switch_readiness,
    is_kicad11_ga_version,
    select_backend,
)
from eda_agent.placer.toolchain import sha256_file

PCB_BEFORE = """\
(kicad_pcb
  (version 20241229)
  (generator "pcbnew")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user) (47 "F.CrtYd" user))
  (net 0 "")
  (gr_rect (start 0 0) (end 20 20) (stroke (width 0.1) (type solid)) (fill none) (layer "Edge.Cuts"))
  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 5 5 0)
    (property "Reference" "R1" (at 0 0 0) (layer "F.SilkS"))
    (property "Value" "10k" (at 0 0 0) (layer "F.Fab"))
    (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))
  )
  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 10 5 0)
    (property "Reference" "R2" (at 0 0 0) (layer "F.SilkS"))
    (property "Value" "10k" (at 0 0 0) (layer "F.Fab"))
    (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))
  )
)
"""

PCB_AFTER_MOVED_AND_FLIPPED = (
    PCB_BEFORE.replace('(footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 5 5 0)',
                       '(footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 12 14 90)')
    .replace('(footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 10 5 0)',
             '(footprint "Resistor_SMD:R_0603" (layer "B.Cu") (at 10 8 180)')
)


def test_kicad11_ga_backend_switch_and_legacy_swig_preservation(monkeypatch):
    assert is_kicad11_ga_version("11.0.0") is True
    assert is_kicad11_ga_version("11.0.2") is True
    assert is_kicad11_ga_version("11.0.0-rc1") is False
    assert is_kicad11_ga_version("10.99.0") is False
    assert is_kicad11_ga_version("10.0.8") is False
    assert is_kicad11_ga_version("10.0.9") is False

    fake_ga = SimpleNamespace(version="11.0.0", cli=Path("C:/KiCad/11.0/bin/kicad-cli.exe"), ipc_api_server_capable=True)
    ready = backend_switch_readiness(install=fake_ga)
    assert ready["is_kicad11_ga"] is True
    assert ready["default_backend"] == "kicad11_ipc"
    assert ready["legacy_swig_preserved"] is True
    assert ready["swig_frozen"] is True

    monkeypatch.setattr("eda_agent.placer.io.backend.kicad", lambda allow_11_ipc=True: fake_ga)
    assert isinstance(select_backend("auto"), Kicad11IpcBackend)
    assert isinstance(select_backend("kicad10_swig"), Kicad10SwigBackend)


class _MockIpcClient:
    def __init__(self, *, fail_update: bool = False) -> None:
        self.fail_update = fail_update
        self.pings = 0
        self.calls: list[tuple[str, object]] = []

    def ping(self) -> None:
        self.pings += 1

    def flip_items(self, refs: list[str]) -> None:
        self.calls.append(("flip_items", list(refs)))

    def update_items(self, ops: list[dict]) -> None:
        self.calls.append(("update_items", list(ops)))
        if self.fail_update:
            raise RuntimeError("simulated IPC update failure")


def _stage_run(tmp_path: Path) -> Path:
    src = tmp_path / "src.kicad_pcb"
    art = tmp_path / "placed.kicad_pcb"
    src.write_text(PCB_BEFORE, encoding="utf-8")
    art.write_text(PCB_AFTER_MOVED_AND_FLIPPED, encoding="utf-8")
    rep = tmp_path / "run_report.json"
    rep.write_text(
        json.dumps({
            "passed": True,
            "inputs": {"board": {"path": str(src), "sha256": sha256_file(src)}},
            "artifacts": {"run_dir": str(tmp_path), "placed_board": str(art)},
        }),
        encoding="utf-8",
    )
    return rep


def test_live_kicad_ipc_partial_proto_update_flip_and_transactional_rollback(tmp_path: Path):
    rep = _stage_run(tmp_path)
    hist = tmp_path / "history"
    client = _MockIpcClient()

    # 1. Flips blocked unless allow_flip=True
    with pytest.raises(ApplyError, match="blocked 1 side flip"):
        apply_run(rep, history_dir=hist, adapter="kicad_ipc", allow_flip=False, allow_live_ipc=True, ipc_client=client)

    # 2. Opt-in gate required when not dry_run
    with pytest.raises(ApplyError, match="opt-in"):
        apply_run(rep, history_dir=hist, adapter="kicad_ipc", allow_flip=True, allow_live_ipc=False, ipc_client=client)

    # 3. Successful Partial-Proto UpdateItems + FlipItems apply + instant revert!
    manifest = apply_run(
        rep, history_dir=hist, adapter="kicad_ipc", allow_flip=True, allow_live_ipc=True, ipc_client=client
    )
    assert manifest["state"] == "applied"
    assert manifest["ipc_summary"] == {"updated_count": 2, "flipped_count": 1}
    assert ("flip_items", ["R2"]) in client.calls

    rev = revert_apply(manifest["apply_id"], history_dir=hist, ipc_client=client)
    assert rev["reverted"] is True
    assert rev["reverted_updates"] == 2 and rev["reverted_flips"] == 1

    # 4. Mid-transaction UpdateItems failure automatically rolls back FlipItems!
    failing_client = _MockIpcClient(fail_update=True)
    with pytest.raises(ApplyError, match="rolled back cleanly"):
        apply_run(
            rep, history_dir=hist, adapter="kicad_ipc", allow_flip=True, allow_live_ipc=True, ipc_client=failing_client
        )
    flip_calls = [c for c in failing_client.calls if c[0] == "flip_items"]
    assert len(flip_calls) == 2  # Applied flip then rolled back flip!

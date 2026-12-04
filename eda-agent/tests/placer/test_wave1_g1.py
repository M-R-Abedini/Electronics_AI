# SPDX-License-Identifier: MIT
"""Unit tests for Wave 1 G1 zero-tuning bugfixes (retained subset after Condition 3 revert of decap guard):
1. kicad11_ipc.KiCad11Session.update_footprints_and_save strips unlocked copper gr_poly parity.
"""

from __future__ import annotations

from pathlib import Path

from eda_agent.placer.io import kicad as kicad_io
from eda_agent.placer.io import kicad11_ipc


def test_kicad11_ipc_strip_routing_strips_unlocked_copper_gr_poly(tmp_path: Path) -> None:
    sample_pcb = tmp_path / "sample.kicad_pcb"
    sample_pcb.write_text(
        '(kicad_pcb (version 20241229)\n'
        '  (gr_poly (pts (xy 10 10) (xy 12 10) (xy 12 12) (xy 10 12)) (layer "F.Cu") (net "+5V") (uuid "u1"))\n'
        '  (gr_poly (pts (xy 20 20) (xy 22 20) (xy 22 22) (xy 20 22)) (locked yes) (layer "F.Cu") (net "+5V") (uuid "u2"))\n'
        '  (gr_poly (pts (xy 30 30) (xy 32 30) (xy 32 32) (xy 30 32)) (layer "F.SilkS") (uuid "u3"))\n'
        ')\n',
        encoding="utf-8",
    )
    stripped = kicad11_ipc._strip_unlocked_copper_graphics(sample_pcb)
    assert stripped == 1
    out_txt = sample_pcb.read_text(encoding="utf-8")
    assert '"u1"' not in out_txt
    assert '"u2"' in out_txt
    assert '"u3"' in out_txt
    # Also verify kicad.py parity on a fresh copy
    sample_pcb2 = tmp_path / "sample2.kicad_pcb"
    sample_pcb2.write_text(
        '(kicad_pcb (version 20241229)\n'
        '  (gr_poly (pts (xy 10 10) (xy 12 10) (xy 12 12) (xy 10 12)) (layer "F.Cu") (net "+5V") (uuid "u1"))\n'
        ')\n',
        encoding="utf-8",
    )
    assert kicad_io._strip_unlocked_copper_graphics(sample_pcb2) == 1

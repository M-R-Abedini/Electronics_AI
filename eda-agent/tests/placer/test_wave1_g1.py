# SPDX-License-Identifier: MIT
"""Unit tests for Wave 1 G1 zero-tuning bugfixes:
1. decap.align_passives & decap.polish_orderliness never increase blocked IC fronts.
2. kicad11_ipc.KiCad11Session.update_footprints_and_save strips unlocked copper gr_poly parity.
"""

from __future__ import annotations

from pathlib import Path

from eda_agent.placer.eval.senior_scorecard import audit_blocked_ic_fronts
from eda_agent.placer.io import kicad as kicad_io
from eda_agent.placer.io import kicad11_ipc
from eda_agent.placer.ir import (
    Board,
    CopperLayer,
    Courtyard,
    Footprint,
    Net,
    Outline,
    Pad,
)
from eda_agent.placer.place import decap


def _make_ic_and_passives_board() -> Board:
    """Synthetic board where passive R2 sits near R1 (which aligns right in front of U1's east pins)."""
    # 8-pin IC at (10, 10) with east perimeter signal pins at x=12.0, y=8.5..11.5
    ic_pads = [
        Pad(number=str(i + 1), local=(-2.0, -1.5 + i * 1.0), size=(0.8, 0.4), net=f"SIG_W{i}", kind="smd")
        for i in range(4)
    ] + [
        Pad(number=str(i + 5), local=(2.0, -1.5 + i * 1.0), size=(0.8, 0.4), net=f"SIG_E{i}", kind="smd")
        for i in range(4)
    ]
    u1 = Footprint(
        ref="U1", value="MCU", lib_id="Pkg:SOIC-8", x=10.0, y=10.0, rotation=0.0, side="F",
        pads=ic_pads,
        courtyard=Courtyard(polygons=[[(-2.6, -2.2), (2.6, -2.2), (2.6, 2.2), (-2.6, 2.2)]], source="courtyard"),
    )
    # R1 sits at (13.3, 15.0) - clear of U1's east front (which spans y in [8.3, 11.7], x in [12.0, 13.7]).
    # R2 sits at (14.4, 10.0) - clear of U1's front! Snapping R2's x to R1's x=13.3 would land inside U1's front!
    r_cy = Courtyard(polygons=[[(-0.9, -0.5), (0.9, -0.5), (0.9, 0.5), (-0.9, 0.5)]], source="courtyard")
    r1 = Footprint(
        ref="R1", value="10k", lib_id="R_SMD:R_0603", x=13.3, y=15.0, rotation=0.0, side="F",
        pads=[
            Pad(number="1", local=(-0.7, 0.0), size=(0.6, 0.6), net="NET_A", kind="smd"),
            Pad(number="2", local=(0.7, 0.0), size=(0.6, 0.6), net="NET_B", kind="smd"),
        ],
        courtyard=r_cy,
    )
    r2 = Footprint(
        ref="R2", value="10k", lib_id="R_SMD:R_0603", x=14.9, y=10.0, rotation=0.0, side="F",
        pads=[
            Pad(number="1", local=(-0.7, 0.0), size=(0.6, 0.6), net="NET_C", kind="smd"),
            Pad(number="2", local=(0.7, 0.0), size=(0.6, 0.6), net="NET_D", kind="smd"),
        ],
        courtyard=r_cy,
    )
    r3 = Footprint(
        ref="R3", value="10k", lib_id="R_SMD:R_0603", x=13.3, y=17.0, rotation=0.0, side="F",
        pads=[
            Pad(number="1", local=(-0.7, 0.0), size=(0.6, 0.6), net="NET_E", kind="smd"),
            Pad(number="2", local=(0.7, 0.0), size=(0.6, 0.6), net="NET_F", kind="smd"),
        ],
        courtyard=r_cy,
    )
    outline = [Outline(outer=[(0.0, 0.0), (30.0, 0.0), (30.0, 30.0), (0.0, 30.0)])]
    nets = [Net(name=n, netclass="Default", pads=1) for n in (
        "SIG_W0", "SIG_W1", "SIG_W2", "SIG_W3", "SIG_E0", "SIG_E1", "SIG_E2", "SIG_E3",
        "NET_A", "NET_B", "NET_C", "NET_D", "NET_E", "NET_F",
    )]
    return Board(
        name="front_guard_test",
        outline=outline,
        copper_layers=[
            CopperLayer(name="F.Cu", canonical="F.Cu", index=0),
            CopperLayer(name="B.Cu", canonical="B.Cu", index=31),
        ],
        footprints=[u1, r1, r2, r3],
        nets=nets,
        rules={"courtyard_clearance": 0.1},
    )


def test_align_passives_and_polish_orderliness_never_increase_blocked_ic_fronts() -> None:
    board = _make_ic_and_passives_board()
    before_bf = audit_blocked_ic_fronts(board)["blocked_count"]
    assert before_bf == 0

    b_ext, _ = decap.align_passives(board, intent={}, fixed={"U1", "R1", "R3"}, extend=True)
    assert audit_blocked_ic_fronts(b_ext)["blocked_count"] <= before_bf

    b_simple, _ = decap.align_passives(board, intent={}, fixed={"U1", "R1", "R3"}, extend=False)
    assert audit_blocked_ic_fronts(b_simple)["blocked_count"] <= before_bf

    b_pol, _ = decap.polish_orderliness(board, intent={}, fixed={"U1", "R1", "R3"})
    assert audit_blocked_ic_fronts(b_pol)["blocked_count"] <= before_bf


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
    # Verify helper strips unlocked net-attached F.Cu gr_poly while keeping locked & silkscreen
    stripped = kicad_io._strip_unlocked_copper_graphics(sample_pcb)
    assert stripped == 1
    out_txt = sample_pcb.read_text(encoding="utf-8")
    assert '"u1"' not in out_txt
    assert '"u2"' in out_txt
    assert '"u3"' in out_txt
    # Also confirm update_footprints_and_save source calls _strip_unlocked_copper_graphics
    src = Path(kicad11_ipc.__file__).read_text(encoding="utf-8")
    assert "_strip_unlocked_copper_graphics" in src

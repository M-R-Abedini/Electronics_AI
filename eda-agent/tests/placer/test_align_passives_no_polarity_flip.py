# SPDX-License-Identifier: MIT
"""Phase 1A Gate 2: decap.align_passives must NEVER flip a correctly oriented decap backwards."""

from __future__ import annotations

from eda_agent.placer.eval.senior_scorecard import audit_pad_polarity
from eda_agent.placer.intent import model
from eda_agent.placer.ir import Board, Courtyard, Footprint, Net, Outline, Pad, derive
from eda_agent.placer.place import decap


def _cy(w: float, h: float) -> Courtyard:
    return Courtyard("file", [[(-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2)]])


def test_align_passives_preserves_decap_polarity_across_dominant_axis():
    # 6 vertical passives (rot=90) establish a strong dominant axis of 90 deg,
    # while decap C1 sits on the right edge of U1 at rot=0 (VCC pad facing U1, GND pad facing outward).
    # Before Phase 1A, align_passives Pass 0 / Pass A.1 could rotate C1 to 90/180/270 to chase dominant_axis!
    u1 = Footprint(
        "U1", "MCU", "Package_QFP:QFP-8", 10.0, 15.0, 0.0, "F", True,
        [Pad(str(k + 1), "VCC" if k == 0 else f"S{k}", (2.0, -1.5 + 0.5 * k), (0.4, 0.3)) for k in range(8)],
        _cy(4.6, 4.6),
    )
    c1 = Footprint(
        "C1", "100nF", "Capacitor_SMD:C_0402", 14.0, 13.5, 0.0, "F", False,
        [Pad("1", "VCC", (-0.5, 0.0), (0.45, 0.45)), Pad("2", "GND", (0.5, 0.0), (0.45, 0.45))],
        _cy(1.5, 0.8),
    )
    # Bank of 6 vertical C_0402 peers nearby (same lib_id!) at rot=90
    bank = [
        Footprint(
            f"C{k + 2}", "10nF", "Capacitor_SMD:C_0402", 16.5 + 1.5 * (k % 3), 12.0 + 2.5 * (k // 3),
            90.0, "F", False,
            [Pad("1", f"N{k}A", (-0.5, 0.0), (0.45, 0.45)), Pad("2", f"N{k}B", (0.5, 0.0), (0.45, 0.45))],
            _cy(1.5, 0.8),
        )
        for k in range(6)
    ]
    board = derive(Board(
        name="align_pol_guard",
        outline=[Outline([(0.0, 0.0), (30.0, 0.0), (30.0, 30.0), (0.0, 30.0)])],
        footprints=[u1, c1, *bank],
        nets=[Net("VCC", "Default", 2), Net("GND", "Default", 1)] + [Net(f"N{k}A", "Default", 1) for k in range(6)],
        source={"sha256": "1" * 64},
    ))
    intent = {
        "schema": "electronics-ai/design_intent",
        "schema_version": 1,
        "board": {"name": board.name, "sha256": "1" * 64},
        "parts": {
            "U1": {"role": model.claim("ic", "user", 1.0, confirmed=True)},
            "C1": {
                "role": model.claim("decap", "user", 1.0, confirmed=True),
                "target": model.claim({"ref": "U1", "net": "VCC"}, "user", 1.0, confirmed=True),
            },
        },
    }
    before_pol = audit_pad_polarity(board, intent)
    assert before_pol["backwards_count"] == 0

    aligned, _rep = decap.align_passives(board, intent, {"U1"}, max_trials=200, extend=True)
    after_pol = audit_pad_polarity(aligned, intent)
    assert after_pol["backwards_count"] == 0, f"align_passives flipped decap backwards: {after_pol}"

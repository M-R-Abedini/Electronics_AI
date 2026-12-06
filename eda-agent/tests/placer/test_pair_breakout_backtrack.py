# SPDX-License-Identifier: MIT
"""PR 3: a pair breakout must not fail clearance because of grid rounding at its leg end.

On the ADuM3165 isolator every breakout of the USB pair DD+/DD- at the SSOP-20 (0.65 mm pitch)
found an A* path, then failed the exact clearance check by 0.02 mm: the path ended on a grid cell
just past the leg end and the lead went back to it along the same line (131.188 -> 131.137 ->
131.157). The fix removes such out-and-back points; nothing in it is specific to that board.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from eda_agent.placer.route import pairs
from eda_agent.placer.route.copper import copper_separated

ISOLATOR = Path.home() / ".electronics_ai" / "bench_corpus" / "blind_u1" / "adum3165_usb_isolator" / "ADUMx165_USB_Isolator.kicad_pcb"


def test_drop_backtracks_removes_the_overshoot_and_keeps_the_route():
    pts = [[128.6, 131.425], [128.6, 131.438], [129.6, 131.438], [129.85, 131.188], [129.85, 131.137], [129.85, 131.157]]
    assert pairs._drop_backtracks(pts) == [[128.6, 131.425], [128.6, 131.438], [129.6, 131.438], [129.85, 131.188],
                                           [129.85, 131.157]]
    # a real corner and a straight run are untouched; tuples stay tuples
    corner = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0)]
    assert pairs._drop_backtracks(corner) == corner
    assert pairs._drop_backtracks([(0, 0), (1, 0), (2, 0)]) == [(0, 0), (1, 0), (2, 0)]
    # repeated points collapse
    assert pairs._drop_backtracks([(0, 0), (0, 0), (1, 0)]) == [(0, 0), (1, 0)]


def test_the_overshoot_was_what_broke_clearance():
    """The measured failing breakout vs the partner leg: 0.02 mm short with the spike, clean without."""
    leg = {"layer": "F.Cu", "width": 0.12, "net": "/DD+",
           "points": [[128.6, 131.425], [128.6, 131.438], [129.6, 131.438], [129.85, 131.188], [129.85, 131.137],
                      [129.85, 131.157]]}
    partner = {"layer": "F.Cu", "width": 0.12, "net": "/DD-", "points": [[132.015, 130.103], [131.2, 130.917],
                                                                         [129.85, 130.917]]}
    assert not copper_separated([leg], [], [partner], 0.12)
    fixed = dict(leg, points=pairs._drop_backtracks(leg["points"]))
    assert copper_separated([fixed], [], [partner], 0.12)


@pytest.mark.skipif(not ISOLATOR.is_file(), reason="ADuM3165 isolator corpus board not present")
def test_isolator_usb_pair_routes_on_the_designer_placement():
    """Reference geometry: designer placement, project rules (USB90 net class), no prior copper."""
    from eda_agent.placer.io.kicad import read_board

    board = read_board(ISOLATOR)
    board.routing = {"tracks": [], "vias": []}
    rule = pairs.rule_for(board, "/DD+")
    res = pairs.route_pair(board, "/DD+", "/DD-", rule, fixed=[])
    s = res.summary()
    assert s["routed"], s["failed"]
    assert s["vias"] == {"pos": 0, "neg": 0}
    assert {t["layer"] for t in res.tracks} == {"F.Cu"}
    assert {t["width"] for t in res.tracks} == {rule.width}
    assert s["skew_mm"] <= rule.skew_max
    # the pair's own copper keeps the project clearance between the legs
    pos = [t for t in res.tracks if t["net"] == "/DD+"]
    neg = [t for t in res.tracks if t["net"] == "/DD-"]
    assert copper_separated(pos, [], neg, rule.clearance)

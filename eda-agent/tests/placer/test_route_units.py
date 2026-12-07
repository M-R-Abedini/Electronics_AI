# SPDX-License-Identifier: MIT
"""Unit tests of the F0a route-check pieces that need no KiCad or Java."""

from __future__ import annotations

import math
import sys
from types import ModuleType, SimpleNamespace

import numpy as np
import pytest
from eda_agent.placer.ir import (
    Board,
    CopperLayer,
    Footprint,
    Net,
    NetClass,
    Outline,
    Pad,
)
from eda_agent.placer.route import drc, dsn, pairs
from eda_agent.placer.route.check import classify_unrouted
from eda_agent.placer.route.copper import pad_polygon
from eda_agent.placer.route.fanout import plan_power_link, plan_power_tap
from eda_agent.placer.route.freerouting import RouterConfig, parse_log
from shapely.geometry import Point

DSN = """(pcb x.dsn
  (resolution um 10)
  (unit um)
  (structure
    (layer F.Cu (type signal))
    (layer B.Cu (type signal))
    (boundary (path pcb 0 0 0 1000 0))
    (via "Via[0-1]_500:300_um")
    (rule (width 150))
  )
)
"""


def test_keepout_inserted_before_via_with_y_negated():
    k = dsn.Keepout("mask_a", "F.Cu", ((1.0, 2.0), (1.5, 2.0), (1.5, 2.25)))
    out = dsn.add_keepouts(DSN, [k])
    assert '(keepout "mask_a" (polygon F.Cu 0 1000 -2000 1500 -2000 1500 -2250))' in out
    assert out.index("(keepout") < out.index('(via "Via')
    assert out.replace(dsn.keepout_text(k, 1000.0), "") == DSN


@pytest.mark.parametrize(("last_failure", "skew", "neg_vias", "max_vias", "error"), [
    ("breakout blocked", 0.0, 1, 2, "breakout blocked"),
    (None, 0.1504, 1, 2, "pair skew"),
    (None, 0.0, 0, 2, "unequal via counts"),
    (None, 0.0, 1, 0, "vias per leg"),
    (None, 0.1, 1, 2, None),
])
def test_pair_only_exposes_copper_for_a_complete_pair(monkeypatch, last_failure, skew, neg_vias, max_vias, error):
    monkeypatch.setitem(sys.modules, "placer_core", ModuleType("placer_core"))
    monkeypatch.setattr(pairs, "terminals", lambda *_: [1, 2, 3])
    monkeypatch.setattr(pairs, "chain", lambda terms: terms)

    def segment(_board, start, end, *_):
        info = {"from": start, "to": end}
        if end == 3 and last_failure:
            return {"failed": last_failure, "info": info}
        length = 1.0 + (skew if end == 3 else 0.0)
        return {
            "failed": None,
            "info": info,
            "tracks": [
                {"net": "D+", "layer": "F.Cu", "width": 0.15, "points": [(0, 0), (length, 0)]},
                {"net": "D-", "layer": "F.Cu", "width": 0.15, "points": [(0, 1), (1, 1)]},
            ],
            "vias": [
                {"net": net, "x": 1, "y": y, "diameter": 0.5, "drill": 0.3, "layers": ["F.Cu", "B.Cu"]}
                for net, y in ([("D+", 0)] + [("D-", 1)] * neg_vias)
            ] if end == 3 else [],
        }

    monkeypatch.setattr(pairs, "_route_segment", segment)
    parts = [
        Footprint(f"J{i}", "", "", 0, i, 0, pads=[
            Pad("1", "D+", (0, 0), (0.3, 0.3)),
            Pad("2", "D-", (2.54, 0), (0.3, 0.3)),
        ])
        for i in (1, 2, 3)
    ]
    rule = pairs.PairRule(0.15, 0.15, 0.15, 0.5, 0.3, max_vias_per_leg=max_vias)
    result = pairs.route_pair(Board("pair", parts), "D+", "D-", rule)
    assert len(result.segments) == 2
    if error:
        assert result.failed is not None and error in result.failed
        assert not result.tracks and not result.vias
    else:
        assert result.failed is None
        assert len(result.tracks) == 4 and len(result.vias) == 2


def test_pair_keeps_wide_connector_terminals():
    connector = Footprint("J1", "", "", 0, 0, 0, pads=[
        Pad("2", "D-", (0, 0), (0.8, 0.8)),
        Pad("3", "D+", (2.54, 0), (0.8, 0.8)),
    ])
    board = Board("pair", [connector], copper_layers=[CopperLayer("F.Cu", "F.Cu", 0)])
    assert [t.refs for t in pairs.terminals(board, "D+", "D-")] == ["J1"]


def test_breakout_joins_exact_endpoints_and_checks_partner_clearance():
    layer = "F.Cu"
    win = pairs.Window(Board("pair", []), (0, 0, 1, 1), [layer])
    raw = {layer: np.zeros_like(win.X, dtype=bool)}
    core = SimpleNamespace(grid_astar=lambda _nx, _ny, _nl, _blocked, _via, starts, ends, *_: starts + ends)
    start, end = ((0.012, 0.21), layer), ((0.823, 0.21), layer)
    rule = pairs.PairRule(0.15, 0.15, 0.15, 0.5, 0.3)

    result = pairs._breakout(win, raw, [layer], [], start, end, "D+", rule, core, False)
    assert result is not None
    tracks, vias = result
    assert not vias
    assert tracks[0]["points"] == [start[0], end[0]]

    partner = {"net": "D-", "layer": layer, "width": 0.15, "points": [(0, 0.49), (1, 0.49)]}
    assert pairs._breakout(win, raw, [layer], [partner], start, end, "D+", rule, core, False) is None


def test_same_net_via_holes_obey_drill_clearance():
    win = pairs.Window(Board("pair", []), (0, 0, 2, 2), ["F.Cu"])
    mask = np.zeros_like(win.X, dtype=bool)
    holes = [(0.5, 0.5, 0.3)]
    pairs._block_drills(win, mask, holes, 0.3, 0.25)

    for x, blocked in [(1.0, True), (1.05, False), (1.1, False)]:
        i, j = win.cell(x, 0.5)
        assert bool(mask[j, i]) == blocked
        via = {"net": "D+", "x": x, "y": 0.5, "drill": 0.3}
        assert pairs._holes_separated([via], holes, 0.25) == (not blocked)


def test_tuning_can_extend_two_segments_of_one_track():
    layer = "F.Cu"
    win = pairs.Window(Board("tune", []), (0, 0, 15, 10), [layer])
    mask = np.zeros_like(win.X, dtype=bool)
    tracks = [
        {"net": "P", "layer": layer, "width": 0.15, "points": [(1, 2), (5, 2), (5, 5)]},
        {"net": "N", "layer": layer, "width": 0.15, "points": [(1, 8), (12.5, 8)]},
    ]
    rule = pairs.PairRule(0.15, 0.15, 0.15, 0.5, 0.3)
    tuned, skew = pairs._tune(win, {"pos": {layer: mask}, "neg": {layer: mask}},
                              tracks, {"pos": "P", "neg": "N"}, rule, 4.5)

    assert skew <= rule.skew_max
    assert tuned[0]["points"][0] == (1, 2) and tuned[0]["points"][-1] == (5, 5)
    assert any(x != 5 and y > 2 for x, y in tuned[0]["points"])


def test_power_tap_reaches_matching_pour_and_respects_existing_drill():
    outline = [(0, 0), (10, 0), (10, 10), (0, 10)]
    pad = Pad("1", "GND", (0.5, 0), (0.4, 0.3), layers=("B.Cu",))
    chip = Footprint("U1", "", "", 4, 4, 0, side="B", pads=[pad])
    board = Board("power", [chip], outline=[Outline(outline)],
                  copper_layers=[CopperLayer("F.Cu", "F.Cu", 0), CopperLayer("B.Cu", "B.Cu", 1)],
                  nets=[Net("GND", "Default", 1)], netclasses=[NetClass("Default", 0.15, 0.2, 0.5, 0.3)],
                  zones=[{"net": "GND", "layers": ["F.Cu"], "outline": [outline]}],
                  rules={"hole_to_hole": 0.25})

    result = plan_power_tap(board, chip, pad, "F.Cu", fixed=[])
    assert result is not None
    track, via = result
    assert track["width"] == 0.2 and track["layer"] == "B.Cu"
    assert track["points"] == [chip.pad_world(pad), (via["x"], via["y"])]
    rerouted = plan_power_tap(board, chip, pad, "F.Cu", fixed=[via])
    assert rerouted is not None
    assert pairs._holes_separated([rerouted[1]], [(via["x"], via["y"], via["drill"])], 0.25)

    board.zones[0]["net"] = "VCC"
    assert plan_power_tap(board, chip, pad, "F.Cu", fixed=[]) is None


def test_power_tap_can_bend_around_track_keepout():
    outline = [(0, 0), (6, 0), (6, 6), (0, 6)]
    pour = [(2.74, 2.74), (3.26, 2.74), (3.26, 3.26), (2.74, 3.26)]
    blocked = [(2.18, 2.18), (2.48, 2.18), (2.48, 2.48), (2.18, 2.48)]
    pad = Pad("1", "GND", (0.5, 0), (0.4, 0.3), layers=("B.Cu",))
    chip = Footprint("U1", "", "", 1.5, 2, 0, side="B", pads=[pad])
    board = Board("bent-tap", [chip], outline=[Outline(outline)],
                  copper_layers=[CopperLayer("F.Cu", "F.Cu", 0), CopperLayer("B.Cu", "B.Cu", 1)],
                  nets=[Net("GND", "Default", 1)], netclasses=[NetClass("Default", 0.15, 0.2, 0.5, 0.3)],
                  zones=[{"net": "GND", "layers": ["F.Cu"], "outline": [pour]}],
                  rule_areas=[{"layers": ["B.Cu"], "polygons": [blocked],
                               "keepout": {"tracks": True, "vias": False}}])

    result = plan_power_tap(board, chip, pad, "F.Cu", fixed=[])
    assert result is not None
    track, via = result
    assert np.allclose(track["points"], [(2, 2), (3, 2), (3, 3)])
    assert np.allclose((via["x"], via["y"]), (3, 3))


def test_power_link_checks_width_against_keepout_after_search(monkeypatch):
    core = SimpleNamespace(grid_astar=lambda _nx, _ny, _nl, _blocked, _via, starts, ends, *_: starts + ends)
    monkeypatch.setitem(sys.modules, "placer_core", core)
    p = Pad("8", "VCC", (0, 0), (0.4, 0.3), layers=("B.Cu",))
    q = Pad("1", "VCC", (0, 0), (0.4, 0.3), layers=("B.Cu",))
    chip = Footprint("U1", "", "", 2, 2, 0, side="B", pads=[p])
    cap = Footprint("C1", "", "", 4, 2, 0, side="B", pads=[q])
    board = Board("local-power", [chip, cap], outline=[Outline([(0, 0), (6, 0), (6, 6), (0, 6)])],
                  copper_layers=[CopperLayer("F.Cu", "F.Cu", 0), CopperLayer("B.Cu", "B.Cu", 1)],
                  nets=[Net("VCC", "Power", 2)], netclasses=[NetClass("Power", 0.15, 0.2, 0.5, 0.3)])

    track, = plan_power_link(board, (chip, p), (cap, q), fixed=[])
    assert track == {"net": "VCC", "layer": "B.Cu", "width": 0.2, "points": [(2, 2), (4, 2)]}
    core.grid_astar = lambda _nx, _ny, _nl, _blocked, _via, starts, ends, *_: (
        starts + ends if starts[0][0] > ends[0][0] else None
    )
    assert plan_power_link(board, (chip, p), (cap, q), fixed=[]) == [track]
    board.rule_areas.append({"layers": ["B.Cu"], "polygons": [[(3, 2.06), (3.5, 2.06), (3.5, 3), (3, 3)]],
                             "keepout": {"tracks": True}})
    assert plan_power_link(board, (chip, p), (cap, q), fixed=[]) is None


def test_keepout_quotes_unusual_layer_names_and_noop_when_empty():
    k = dsn.Keepout("m", "Top Layer", ((0.0, 0.0), (1.0, 0.0), (1.0, 1.0)))
    assert '(polygon "Top Layer" 0' in dsn.keepout_text(k, 1000.0)
    assert dsn.add_keepouts(DSN, []) == DSN
    assert dsn.layers(DSN) == ["F.Cu", "B.Cu"]


def test_router_flags_are_the_architecture_configuration():
    flags = RouterConfig(neck_width_um=150).flags()
    assert "--router.automatic_neckdown=false" in flags
    assert "--router.fanout.enabled=false" in flags
    assert "--router.neck_width_um=150" in flags
    assert "--router.strict_drc=true" in flags
    assert "--router.optimizer.max_threads=1" in flags
    assert "--router.job_timeout=00:10:00" in flags
    assert "--router.job_timeout=01:02:05" in RouterConfig(neck_width_um=150, timeout_s=3725).flags()


def test_parse_log_reads_passes_stop_and_pin_violations():
    log = (
        "  - 1 unfixable violation(s):\n      * 1 pin-to-pin clearance violations:\n"
        "          - JP1.2 [net VIN] <-> JP1.1 [net Net-(J1-Pin_1)]\n"
        "Auto-routing pass #1 on board 'a' was completed\nAuto-routing pass #19 on board 'b'\n"
        "The router's best score (940.94) has not improved by more than 0.5 points since pass #9.\n"
        "Auto-routing stage completed: started with 226 unrouted nets, final score: 940.94 (10 unrouted and 1 violation)\n"
    )
    got = parse_log(log)
    assert got["passes"] == 19 and got["stop_reason"] == "converged" and got["log_unrouted"] == 10
    assert got["pre_existing_violations"] == ["JP1.2 [net VIN] <-> JP1.1 [net Net-(J1-Pin_1)]"]


def test_parse_log_reads_graceful_timeout():
    got = parse_log("Auto-routing pass #1 on board 'a'\nJob 'x' finished with state: TIMED_OUT (elapsed: 1 minute)\n")
    assert got["stop_reason"] == "timeout"


def _v(kind, *descs, severity="error"):
    return {"type": kind, "severity": severity, "items": [{"description": d} for d in descs]}


def test_drc_attribution_separates_router_preexisting_and_new():
    reference = {"violations": [_v("clearance", "Pad 1 [VIN] of JP1", "Pad 2 [X] of JP1")]}
    routed = {"violations": [
        _v("clearance", "Pad 1 [VIN] of JP1", "Pad 2 [X] of JP1"),        # pre-existing
        _v("track_width", "Track [GND] on F.Cu, length 1 mm"),             # router
        _v("solder_mask_bridge", "Polygon on F.Mask", "Via [GND] on F.Cu - B.Cu"),  # router
        _v("clearance", "Pad 1 [A] of R1", "Zone [GND] on F.Cu"),          # new, not routing
        _v("lib_footprint_issues", "Footprint R1", severity="warning"),
    ]}
    a = drc.attribute(routed, reference)
    c = a.counts()
    assert (c["router_caused"], c["pre_existing"], c["new_non_routing"], c["warnings"]) == (2, 1, 1, 1)
    assert c["failing_by_type"] == {"clearance": 1, "solder_mask_bridge": 1, "track_width": 1}


def test_unrouted_causes_use_net_facts_not_reported_items():
    def pad(uuid, net, ref, layers, attached):
        return {"uuid": uuid, "net": net, "ref": ref, "pad": "1", "layers": layers, "attached": attached}

    finished = {
        "routing": {"vias_by_net": {"N2": 1}},
        "pads": [
            pad("a1", "N1", "U1", ["B.Cu"], False), pad("a2", "N1", "J1", ["F.Cu"], True),
            pad("b1", "N2", "U1", ["B.Cu"], False), pad("b2", "N2", "J2", ["F.Cu"], True),
            pad("c1", "N3", "R1", ["F.Cu"], True), pad("c2", "N3", "J3", ["F.Cu", "B.Cu"], True),
        ],
    }

    def entry(net, first):
        return {"items": [{"description": first, "uuid": "x"},
                          {"description": f"Pad 2 [{net}] of Y", "uuid": "y"}]}

    # The same net reported through a track or through a pad gets the same cause.
    for first in ("Track [{}] on F.Cu, length 1.4 mm", "Pad 1 [{}] of U1 on B.Cu"):
        rows = classify_unrouted([entry(n, first.format(n)) for n in ("N3", "N1", "N2")], finished, "converged")
        assert [(r["net"], r["cause"]) for r in rows] == [
            ("N1", "via_blocked"), ("N2", "escape_blocked"), ("N3", "path_blocked")]
        assert rows[1]["unescaped_pads"] == ["U1-1"]
        assert all(r["run_stop"] == "converged" and r["stage"] == "S6c" for r in rows)


def test_keepouts_skip_pad_overlap_and_net_copper_with_reason():
    from eda_agent.placer.route.check import keepouts_from

    square = [[0, 0], [1, 0], [1, 1]]
    rows = [
        {"uuid": "a" * 36, "kind": "mask_aperture", "source": "board", "copper": "F.Cu",
         "outlines": [square], "overlapping_pads": [], "net": None},
        {"uuid": "b" * 36, "kind": "mask_aperture", "source": "footprint:JP1", "copper": "B.Cu",
         "outlines": [square], "overlapping_pads": ["JP1-1"], "net": None},
        {"uuid": "c" * 36, "kind": "copper_graphic", "source": "board", "copper": "F.Cu",
         "outlines": [square], "overlapping_pads": [], "net": "GND"},
    ]
    keep, skipped = keepouts_from(rows)
    assert [k.name for k in keep] == ["mask_aperture_aaaaaaaa_0"]
    assert [s["reason"] for s in skipped] == ["overlaps pads JP1-1", "carries net GND"]


def test_dsn_layer_type_and_wire_keepout():
    text = DSN.replace("(layer B.Cu (type signal))", "(layer In1.Cu (type signal))\n    (layer B.Cu (type signal))")
    out = dsn.set_layer_types(text, {"In1.Cu": "power"})
    assert "(layer In1.Cu (type power))" in out and "(layer F.Cu (type signal))" in out
    k = dsn.add_wire_keepouts(DSN, [dsn.Keepout("mz", "F.Cu", ((0.0, 0.0), (1.0, 0.0), (1.0, 1.0)))])
    assert '(wire_keepout "mz" (polygon F.Cu 0' in k and "(keepout " not in k


def test_power_tap_reaches_an_inner_plane_on_a_four_layer_board():
    outline = [(0, 0), (10, 0), (10, 10), (0, 10)]
    pad = Pad("1", "GND", (0.5, 0), (0.4, 0.3), layers=("F.Cu",))
    chip = Footprint("U1", "", "", 4, 4, 0, side="F", pads=[pad])
    layers = [CopperLayer(n, n, i) for i, n in enumerate(("F.Cu", "In1.Cu", "In2.Cu", "B.Cu"))]
    board = Board("power4", [chip], outline=[Outline(outline)], copper_layers=layers,
                  nets=[Net("GND", "Default", 1)], netclasses=[NetClass("Default", 0.15, 0.2, 0.5, 0.3)],
                  zones=[{"net": "GND", "layers": ["In1.Cu"], "outline": [outline]}], rules={"hole_to_hole": 0.25})

    track, via = plan_power_tap(board, chip, pad, "In1.Cu", fixed=[])
    assert track["layer"] == "F.Cu" and via["layers"] == ["F.Cu", "B.Cu"]
    blocker = {"net": "OTHER", "layer": "In2.Cu", "width": 0.2,
               "points": [(via["x"], 2), (via["x"], 6)]}
    alternative = plan_power_tap(board, chip, pad, "In1.Cu", fixed=[blocker])
    assert alternative is not None
    assert abs(alternative[1]["x"] - via["x"]) >= 0.5 - 1e-6
    assert plan_power_tap(board, chip, pad, "F.Cu", fixed=[]) is None  # the pad's own layer is not a tap target


def test_s6a_selects_links_and_taps_from_the_intent_only(monkeypatch):
    from eda_agent.placer.route import s6a

    outline = [(0, 0), (20, 0), (20, 20), (0, 20)]
    vdd = Pad("1", "+3V3", (-1.0, 0), (0.4, 0.3), layers=("F.Cu",))
    gnd = Pad("2", "GND", (1.0, 0), (0.4, 0.3), layers=("F.Cu",))
    chip = Footprint("U1", "", "", 8, 10, 0, side="F", pads=[vdd, gnd])
    cap = Footprint("C1", "", "", 5, 10, 0, side="F",
                    pads=[Pad("1", "+3V3", (0.5, 0), (0.4, 0.4), layers=("F.Cu",)),
                          Pad("2", "GND", (-0.5, 0), (0.4, 0.4), layers=("F.Cu",))])
    other = Footprint("C2", "", "", 5, 14, 0, side="F",
                      pads=[Pad("1", "+3V3", (0.5, 0), (0.4, 0.4), layers=("F.Cu",)),
                            Pad("2", "GND", (-0.5, 0), (0.4, 0.4), layers=("F.Cu",))])
    board = Board("s6a", [chip, cap, other], outline=[Outline(outline)],
                  copper_layers=[CopperLayer("F.Cu", "F.Cu", 0), CopperLayer("B.Cu", "B.Cu", 1)],
                  nets=[Net("GND", "Default", 3), Net("+3V3", "Default", 3)],
                  netclasses=[NetClass("Default", 0.15, 0.2, 0.5, 0.3)],
                  zones=[{"net": "GND", "layers": ["B.Cu"], "outline": [outline]}], rules={"hole_to_hole": 0.25})

    def claim(value, confidence=0.9):
        return {"value": value, "source": {"kind": "motif"}, "confidence": confidence, "confirmed_by_user": False}

    intent = {"parts": {
        "U1": {"role": claim("ic")},
        "C1": {"role": claim("decap"), "target": claim({"ref": "U1", "net": "+3V3", "pins": ["1"]})},
        "C2": {"role": claim("decap"), "target": claim({"ref": None, "net": "+3V3", "candidates": ["U1"]}, 0.3)},
    }, "diff_pairs": [claim({"positive": "USB+", "negative": "USB-"}),
                      claim({"positive": "MIC+", "negative": "MIC-", "routing_eligible": False})]}
    reserved = []

    def route_pairs(_board, pairs, *, fixed, retry_coarse):
        assert pairs == [("USB+", "USB-")]
        assert retry_coarse is False
        reserved.extend(fixed)
        return {"copper": [], "rows": [], "rounds": []}

    monkeypatch.setattr(s6a, "_route_pairs", route_pairs)
    planned = s6a.plan(board, intent, power_first=True)
    report = planned["report"]
    assert report["pairs"][0]["failed"] == "interface identified; routing constraints require separate verification"
    assert [(r["cap"], r["routed"]) for r in report["links"]] == [("C1", True)]  # C2's target is not settled
    # the pour is on an outer layer, which also carries signals: no locked tap via on this board
    assert report["taps"] == []
    inner = Board("s6a", [chip, cap, other], outline=[Outline(outline)],
                  copper_layers=[CopperLayer("F.Cu", "F.Cu", 0), CopperLayer("In1.Cu", "In1.Cu", 1),
                                 CopperLayer("B.Cu", "B.Cu", 2)],
                  nets=[Net("GND", "Default", 3), Net("+3V3", "Default", 3)],
                  netclasses=[NetClass("Default", 0.15, 0.2, 0.5, 0.3)],
                  zones=[{"net": "GND", "layers": ["In1.Cu"], "outline": [outline], "uuid": "z1"}],
                  rules={"hole_to_hole": 0.25})
    from eda_agent.placer.ir import LayerRole

    inner.stackup.roles = [LayerRole("F.Cu", "signal", None, [], 0.0, 1.0), LayerRole("In1.Cu", "plane", "GND", ["GND"], 1.0, 1.0),
                           LayerRole("B.Cu", "signal", None, [], 0.0, 1.0)]
    planned = s6a.plan(inner, intent, pairs=False)
    taps = planned["report"]["taps"]
    assert [(r["ref"], r["pad"], r["routed"]) for r in taps] == [("U1", "2", True), ("C1", "2", True), ("C2", "2", True)]
    tracks = s6a._segments([c for c in planned["copper"] if "points" in c])
    assert s6a.TAP_MAX_MM == 2.0 and tracks and all(len(t["points"]) == 2 for t in tracks)
    assert {item["net"] for item in reserved} == {"+3V3"}  # the link; no tap on a board without an inner plane
    reserved.clear()
    s6a.plan(board, intent)
    assert not reserved


def test_s6a_rejects_baseline_with_different_board_or_timeout(tmp_path, monkeypatch):
    import json
    from dataclasses import asdict

    from eda_agent.placer.route import s6a
    from eda_agent.placer.toolchain import sha256_file

    bare = tmp_path / "bare.kicad_pcb"
    bare.write_text("(pcb test)", encoding="utf-8")
    config = RouterConfig(neck_width_um=150, timeout_s=300)
    tools = {"kicad": {"version": "10"}, "java": {"version": "25"}, "freerouting": {"sha256": "router"}}
    monkeypatch.setattr(s6a.run_report, "tools", lambda: tools)
    baseline = tmp_path / "run_report.json"
    baseline.write_text(json.dumps({
        "kind": "route_check", "passed": True, "tools": tools,
        "inputs": {"board": {"sha256": sha256_file(bare)}},
        "config": {"router": asdict(config), "obstacle_keepouts": True},
    }), encoding="utf-8")
    assert s6a._reuse_baseline(baseline, bare, config)["passed"]
    with pytest.raises(ValueError, match="router settings differ"):
        s6a._reuse_baseline(baseline, bare, RouterConfig(neck_width_um=150, timeout_s=600))
    bare.write_text("(pcb different)", encoding="utf-8")
    with pytest.raises(ValueError, match="board or project rules differ"):
        s6a._reuse_baseline(baseline, bare, config)


def test_pair_combinations_reach_every_end_place_early():
    from eda_agent.placer.route.pairs import _spread

    # cost order alone would spend the first six tries on end place "x" (StickHub /U7D never saw "y")
    combos = [(False, float(k), ("a", k), "x") for k in range(6)] + [(False, 10.0, ("a", 0), "y")]
    order = _spread(combos)
    assert sorted(order) == sorted(combos)
    assert order[0][3] == "x" and order[0][1] == 0.0  # the cheapest combination stays first
    assert "y" in {c[3] for c in order[:3]}  # every other try goes to a new end place


def test_exits_reports_a_pad_closed_in_by_copper():
    part = Footprint("R1", "", "", 5, 5, 0, pads=[Pad("1", "VCC", (0, 0), (0.5, 0.5))])
    board = Board("exits", [part])
    rule = pairs.PairRule(0.15, 0.15, 0.15, 0.5, 0.3)
    win = pairs.Window(board, (0, 0, 10, 10), ["F.Cu"])
    exits = pairs.Exits(board, win, rule, [], {"D+", "D-"}, np.zeros((win.ny, win.nx), bool))
    ring = [(3, 3), (7, 3), (7, 7), (3, 7), (3, 3)]

    def track(points):
        return {"net": "D+", "layer": "F.Cu", "width": 0.15, "points": points}

    assert exits.closed_in([track(ring)], []) == ["R1-1"]
    assert exits.closed_in([track(ring[:4])], []) == []  # one side open: the pad still has its way out


def _pass_line(number, seconds, unrouted):
    return (f"Auto-routing pass #{number} on board 'x' was completed in {seconds} seconds "
            f"with score 700.00 ({unrouted} unrouted and 0 violations), using 1 CPU seconds\n")


def test_pass_history_skips_the_restore_pass_and_settled_needs_three_flat_passes():
    from eda_agent.placer.route.freerouting import pass_history, settled

    log = "".join(_pass_line(n, "200.00", u) for n, u in enumerate((502, 323, 315, 327), 1)) + _pass_line(5, "0.00", 315)
    assert pass_history(log + log) == [502, 323, 315, 327]  # stdout and file log repeat the same lines
    assert not settled("timeout", [502, 323, 315, 327])  # one pass since the best count
    assert settled("timeout", [502, 323, 315, 327, 328, 315])  # three passes that did not beat 315
    assert not settled("timeout", [253, 257, 247, 234])
    assert settled("converged", [10]) and settled("timeout", [5, 0], 0)
    assert parse_log("Board has 119 pre-existing clearance violation(s) in the loaded design")["internal_violations"] == 119


def test_c3_verdict_is_inconclusive_unless_the_runs_compare():
    from eda_agent.placer.route.s6a import c3_verdict

    def side(coverage, settled_, drc=0):
        return {"coverage": coverage, "denominator": 1458, "settled": settled_,
                "drc_router_caused": drc, "drc_new_non_routing": 0}

    cut = c3_verdict(side(0.784, False), side(0.8436, False))
    assert cut["comparable"] is False and cut["gate"]["passed"] is None and cut["gate"]["status"] == "inconclusive"
    ahead = c3_verdict(side(0.784, True), side(0.8436, False))
    assert ahead["basis"] == "baseline_settled_and_s6a_ahead" and ahead["gate"]["passed"] is True
    assert c3_verdict(side(0.784, True), side(0.786, False))["gate"]["passed"] is None  # ahead by less than the margin
    assert c3_verdict(side(0.784, True), side(0.8436, False, drc=1))["gate"]["passed"] is None
    assert c3_verdict(side(0.9646, True), side(0.9602, True))["gate"]["status"] == "passed"  # within 0.5 pp
    assert c3_verdict(side(0.9646, True), side(0.8982, True))["gate"]["status"] == "failed"


def _plane_board(parts):
    outline = [(0, 0), (20, 0), (20, 20), (0, 20)]
    return Board("plane", parts, outline=[Outline(outline)],
                 copper_layers=[CopperLayer("F.Cu", "F.Cu", 0), CopperLayer("In1.Cu", "In1.Cu", 1),
                                CopperLayer("B.Cu", "B.Cu", 2)],
                 nets=[Net("GND", "Default", 3), Net("VAF", "Default", 2)],
                 netclasses=[NetClass("Default", 0.15, 0.2, 0.5, 0.3)],
                 zones=[{"net": "GND", "layers": ["In1.Cu"], "outline": [outline]}], rules={"hole_to_hole": 0.25})


def test_tap_via_keeps_clearance_to_its_own_pad_and_a_neighbour_shares_it():
    chip = Footprint("U1", "", "", 10, 10, 0, side="F",
                     pads=[Pad("1", "GND", (-1.0, 0.0), (0.6, 0.3), layers=("F.Cu",)),
                           Pad("2", "GND", (-1.0, 0.5), (0.6, 0.3), layers=("F.Cu",))])
    board = _plane_board([chip])
    track, via = plan_power_tap(board, chip, chip.pads[0], "In1.Cu", fixed=[])
    gap = min(Point(via["x"], via["y"]).distance(pad_polygon(chip, pad)) for pad in chip.pads) - via["diameter"] / 2
    assert gap >= 0.15 - 1e-9  # the router rejects a via closer than the clearance to a same-net SMD pad
    fixed = [track, via]
    track2, via2 = plan_power_tap(board, chip, chip.pads[1], "In1.Cu", fixed=fixed, share=[via])
    assert via2 is via and track2["points"][-1] == (via["x"], via["y"])
    # without sharing the second via may not crowd the first
    _t, lone = plan_power_tap(board, chip, chip.pads[1], "In1.Cu", fixed=fixed)
    assert math.dist((lone["x"], lone["y"]), (via["x"], via["y"])) >= via["diameter"] + 0.15 - 1e-9


def test_cross_link_joins_a_back_side_cap_to_its_pin_through_one_via():
    from eda_agent.placer.route.fanout import plan_cross_link

    chip = Footprint("U1", "", "", 10, 10, 0, side="F", pads=[Pad("1", "VAF", (-1.0, 0.0), (0.6, 0.3), layers=("F.Cu",))])
    cap = Footprint("C1", "", "", 8, 11, 0, side="B", pads=[Pad("1", "VAF", (0.5, 0), (0.4, 0.4), layers=("B.Cu",))])
    board = _plane_board([chip, cap])
    first, via, second = plan_cross_link(board, (chip, chip.pads[0]), (cap, cap.pads[0]), fixed=[])
    assert {first["layer"], second["layer"]} == {"F.Cu", "B.Cu"} and via["net"] == "VAF"
    assert first["points"][-1] == second["points"][-1] == (via["x"], via["y"])
    far = Footprint("C2", "", "", 2, 18, 0, side="B", pads=[Pad("1", "VAF", (0, 0), (0.4, 0.4), layers=("B.Cu",))])
    assert plan_cross_link(_plane_board([chip, far]), (chip, chip.pads[0]), (far, far.pads[0]), fixed=[]) is None


def test_plane_coupled_link_needs_both_taps():
    from eda_agent.placer.route.s6a import settle_plane_links

    row = {"cap": "C1", "target": "U1", "net": "GND", "routed": False}
    report = {"taps": [{"ref": "U1", "pad": "3", "routed": True, "shared_via": False},
                       {"ref": "C1", "pad": "2", "routed": False}]}
    links = [(row, ("C1", "2"), ("U1", "3"))]
    settle_plane_links(report, links)
    assert row["routed"] is False and row["failed"] == "cap pad has no tap to the plane"
    report["taps"][1].update(routed=True, shared_via=True)
    settle_plane_links(report, links)
    assert row["routed"] is True and row["kind"] == "plane_coupled" and row["shared_via"] and "failed" not in row


def _pair_board(extra=()):
    outline = [(0, 0), (20, 0), (20, 20), (0, 20)]
    chip = Footprint("U1", "", "", 10, 10, 0, side="F",
                     pads=[Pad("1", "D+", (-0.2, -1.0), (0.25, 0.8), layers=("F.Cu",)),
                           Pad("2", "D-", (0.2, -1.0), (0.25, 0.8), layers=("F.Cu",)),
                           Pad("3", "X", (0.6, -1.0), (0.25, 0.8), layers=("F.Cu",)),
                           Pad("4", "Y", (-0.6, -1.0), (0.25, 0.8), layers=("F.Cu",))])
    return Board("pair", [chip, *extra], outline=[Outline(outline)],
                 copper_layers=[CopperLayer("F.Cu", "F.Cu", 0), CopperLayer("B.Cu", "B.Cu", 1)],
                 nets=[Net("D+", "USB", 2), Net("D-", "USB", 2)],
                 netclasses=[NetClass("USB", 0.2, 0.125, 0.8, 0.4, diff_pair_width=0.125, diff_pair_gap=0.2)],
                 rules={"min_track_width": 0.08, "min_via_diameter": 0.35, "min_through_drill": 0.2})


def test_stub_pads_are_lone_pads_outside_every_terminal():
    def lone(ref, net, x, y):
        return Footprint(ref, "", "", x, y, 0, side="F", pads=[Pad("1", net, (0, 0), (0.5, 0.5), layers=("F.Cu",))])

    # two ESD diodes side by side form a terminal; two test points far apart are stubs
    board = _pair_board([lone("D1", "D+", 5, 5), lone("D2", "D-", 5.8, 5), lone("TP1", "D+", 15, 3), lone("TP2", "D-", 15, 16)])
    assert sorted(pairs.stub_pads(board, "D+", "D-")) == ["TP1.1", "TP2.1"]
    assert {t.refs for t in pairs.terminals(board, "D+", "D-")} == {"U1", "D1/D2"}


def test_portal_fans_fine_pitch_pads_out_to_the_pair_pitch():
    board = _pair_board()
    rule = pairs.rule_for(board, "D+")
    term = pairs.terminals(board, "D+", "D-")[0]
    got = pairs.portal_terminal(board, term, rule, [])
    assert got is not None and len(got.lead) == 2
    assert math.dist(got.xy("pos"), got.xy("neg")) == pytest.approx(rule.pitch)  # 0.325 from pads 0.4 apart
    lengths = [sum(math.dist(p, q) for p, q in zip(t["points"], t["points"][1:])) for t in got.lead]
    assert lengths[0] == pytest.approx(lengths[1])  # symmetric: no skew added
    neighbours = [pad_polygon(board.fp("U1"), pad) for pad in board.fp("U1").pads[2:]]
    from shapely.geometry import LineString
    for track in got.lead:
        shape = LineString(track["points"]).buffer(track["width"] / 2)
        assert min(shape.distance(g) for g in neighbours) >= rule.clearance - 1e-9
    assert got.xy("pos")[1] < 9.0 - 0.4 - rule.clearance  # the portal is clear of the pad row


def test_tap_finds_a_plane_whose_layer_has_an_eda_name():
    # an Altium import names its inner layers "Mid-Layer 1"; the zone lists that name, the target is canonical
    outline = [(0, 0), (20, 0), (20, 20), (0, 20)]
    chip = Footprint("U1", "", "", 10, 10, 0, side="F", pads=[Pad("1", "GND", (-1.0, 0.0), (0.6, 0.3), layers=("F.Cu",))])
    board = Board("named", [chip], outline=[Outline(outline)],
                  copper_layers=[CopperLayer("Top Layer", "F.Cu", 0), CopperLayer("Mid-Layer 1", "In1.Cu", 1),
                                 CopperLayer("Bottom Layer", "B.Cu", 2)],
                  nets=[Net("GND", "Default", 1)], netclasses=[NetClass("Default", 0.15, 0.2, 0.5, 0.3)],
                  zones=[{"net": "GND", "layers": ["Mid-Layer 1"], "outline": [outline]}], rules={"hole_to_hole": 0.25})
    assert plan_power_tap(board, chip, chip.pads[0], "In1.Cu", fixed=[]) is not None


def test_dsn_restore_wiring_precision_fixes_6g_truncation_above_100mm():
    # Rotated IC pad at (147.629891, 101.516555) mm -> (147629.9, -101516.6) um
    # and half-tenth cap pad at (146.61845005, 94.78266405) mm -> (146618.5, -94782.7) um
    u1 = Footprint("U1", "", "", 147.629891, 101.516555, 0, side="B",
                   pads=[Pad("31", "+3.3V", (0.0, 0.0), (0.3, 1.4), layers=("B.Cu",))])
    c9 = Footprint("C9", "", "", 146.61845005, 94.78266405, 0, side="B",
                   pads=[Pad("1", "+3.3V", (0.0, 0.0), (0.5, 0.5), layers=("B.Cu",))])
    board = Board(
        "rot", [u1, c9],
        routing={
            "tracks": [
                {"net": "+3.3V", "layer": "B.Cu", "width": 0.15, "locked": True,
                 "points": [[147.629891, 101.516555], [146.95, 102.216555], [146.61845, 94.782664]]},
            ],
            "vias": [
                {"net": "/U1D+", "x": 152.75, "y": 101.0933, "diameter": 0.5, "drill": 0.3, "locked": True},
            ],
        },
    )
    sample = (
        "(pcb b.dsn\n"
        "  (resolution um 10)\n"
        "  (unit um)\n"
        "  (wiring\n"
        "    (wire (path B.Cu 150  147630 -101517\n"
        "          146950 -102217  146618 -94782.7)(net +3.3V)(type fix))\n"
        "    (via \"Via[0-1]_500:300_um\"  152750 -101093 (net /U1D+)(type fix))\n"
        "  )\n"
        ")\n"
    )
    fixed = dsn.restore_wiring_precision(sample, board)
    assert "147629.9 -101516.6" in fixed
    assert "146950 -102216.6" in fixed
    assert "146618.5 -94782.7" in fixed
    assert "152750 -101093.3" in fixed


def test_reserve_power_escapes_creates_non_copper_reservations():
    from eda_agent.placer.route.fanout import reserve_power_escapes

    outline = [(0, 0), (20, 0), (20, 20), (0, 20)]
    chip = Footprint("U1", "", "", 10, 10, 0, side="F",
                     pads=[Pad("1", "+3V3", (-1.0, 0.0), (0.6, 0.3), layers=("F.Cu",)),
                           Pad("2", "SIG", (1.0, 0.0), (0.6, 0.3), layers=("F.Cu",))])
    board = Board("res", [chip], outline=[Outline(outline)],
                  copper_layers=[CopperLayer("F.Cu", "F.Cu", 0), CopperLayer("B.Cu", "B.Cu", 1)],
                  nets=[Net("+3V3", "Default", 2), Net("SIG", "Default", 2)],
                  netclasses=[NetClass("Default", 0.15, 0.2, 0.5, 0.3)],
                  rules={"hole_to_hole": 0.25})
    intent = {
        "parts": {"U1": {"role": {"value": "ic", "confidence": 1.0}}},
        "nets": {"+3V3": {"rail": {"value": "power"}}, "SIG": {"rail": {"value": "signal"}}},
    }
    res = reserve_power_escapes(board, intent, active_roles=("ic",), pours={})
    assert len(res) == 1
    assert res[0]["kind"] == "reserve" and res[0]["owner"] == "U1-1" and res[0]["net"] == "+3V3"


def test_traps_pads_detects_closed_in_pad_for_power_link():
    from eda_agent.placer.route.fanout import traps_pads

    outline = [(0, 0), (12, 0), (12, 12), (0, 12)]
    trapped = Footprint("R1", "", "", 6, 6, 0, side="F",
                        pads=[Pad("1", "SIG", (0, 0), (0.4, 0.4), layers=("F.Cu",))])
    board = Board("trap", [trapped], outline=[Outline(outline)],
                  copper_layers=[CopperLayer("F.Cu", "F.Cu", 0), CopperLayer("B.Cu", "B.Cu", 1)],
                  nets=[Net("SIG", "Default", 2), Net("+3V3", "Default", 2)],
                  netclasses=[NetClass("Default", 0.15, 0.2, 0.5, 0.3)],
                  rules={"min_track_width": 0.15, "min_clearance": 0.15, "min_via_diameter": 0.5, "min_through_drill": 0.3})
    ring_f = {"net": "+3V3", "layer": "F.Cu", "width": 0.3,
              "points": [(5.0, 5.0), (7.0, 5.0), (7.0, 7.0), (5.0, 7.0), (5.0, 5.0)]}
    ring_b = {"net": "+3V3", "layer": "B.Cu", "width": 0.3,
              "points": [(5.0, 5.0), (7.0, 5.0), (7.0, 7.0), (5.0, 7.0), (5.0, 5.0)]}
    assert traps_pads(board, [ring_b], [ring_f], [], {"+3V3"}) == ["R1-1"]


def test_power_link_joins_tht_decap_to_smd_pin_on_the_smd_layer(monkeypatch):
    """A through-hole decap reaches an SMD supply pin by a surface track on that pin's layer."""
    core = SimpleNamespace(grid_astar=lambda _nx, _ny, _nl, _blocked, _via, starts, ends, *_: starts + ends)
    monkeypatch.setitem(sys.modules, "placer_core", core)
    pin = Pad("1", "12V", (0, 0), (0.6, 1.9), layers=("F.Cu",))
    tht = Pad("1", "12V", (0, 0), (1.6, 1.6), kind="thru_hole", layers=("*.Cu",))
    chip = Footprint("IC1", "", "", 2, 2, 0, side="F", pads=[pin])
    cap = Footprint("C3", "", "", 5, 2, 0, side="F", pads=[tht])
    board = Board("tht-decap", [chip, cap], outline=[Outline([(0, 0), (8, 0), (8, 6), (0, 6)])],
                  copper_layers=[CopperLayer("F.Cu", "F.Cu", 0), CopperLayer("B.Cu", "B.Cu", 1)],
                  nets=[Net("12V", "Power", 2)], netclasses=[NetClass("Power", 0.15, 0.2, 0.5, 0.3)])

    track, = plan_power_link(board, (chip, pin), (cap, tht), fixed=[])
    assert track["layer"] == "F.Cu"
    bottom_pin = Pad("1", "12V", (0, 0), (0.6, 1.9), layers=("B.Cu",))
    chip_b = Footprint("IC2", "", "", 2, 2, 0, side="B", pads=[bottom_pin])
    board.footprints.append(chip_b)
    track_b, = plan_power_link(board, (chip_b, bottom_pin), (cap, tht), fixed=[])
    assert track_b["layer"] == "B.Cu"


def test_load_exclusions_ignores_kicad_nil_uuid_sentinel_for_single_item_violations(tmp_path):
    """KiCad stores single-item .kicad_pro DRC exclusions with a nil second UUID slot; attribute must still match."""
    import json

    board_file = tmp_path / "mp1.kicad_pcb"
    board_file.write_text("(kicad_pcb)\n", encoding="utf-8")
    pad_uid = "675754b4-73fc-4275-ac5e-21a3a587cdc1"
    pro = {
        "board": {
            "design_settings": {
                "drc_exclusions": [
                    [f"items_not_allowed|94539360|75406259|{pad_uid}|00000000-0000-0000-0000-000000000000", ""],
                    [f"padstack|94448823|75686319|{pad_uid}|00000000-0000-0000-0000-000000000000", ""],
                ],
            },
        },
    }
    board_file.with_suffix(".kicad_pro").write_text(json.dumps(pro), encoding="utf-8")

    exclusions = drc.load_exclusions(board_file)
    assert ("items_not_allowed", frozenset({pad_uid})) in exclusions
    assert ("padstack", frozenset({pad_uid})) in exclusions

    routed = {
        "violations": [
            {
                "type": "items_not_allowed",
                "severity": "error",
                "items": [{"description": "PTH pad 1 [GND] of MP1", "uuid": pad_uid}],
            },
            {
                "type": "padstack",
                "severity": "error",
                "items": [{"description": "PTH pad 1 [GND] of MP1", "uuid": pad_uid}],
            },
        ],
    }
    attr = drc.attribute(routed, {"violations": []}, exclusions=exclusions)
    assert attr.counts()["new_non_routing"] == 0
    assert attr.counts()["pre_existing"] == 2


def test_attribute_matches_preexisting_unresolved_variable_across_date_rollover():
    """Cached reference DRC text items containing ${CURRENT_DATE} keep the same UUID across days."""
    uid = "cbf555b4-1766-4e70-9df9-e00de2f25e80"
    reference = {
        "violations": [{
            "type": "unresolved_variable",
            "severity": "error",
            "items": [{"description": "PCB text '${BRANCH}-2026-12-04' on F.Silkscreen", "uuid": uid}],
        }],
    }
    routed_same_uid = {
        "violations": [{
            "type": "unresolved_variable",
            "severity": "error",
            "items": [{"description": "PCB text '${BRANCH}-2026-12-06' on F.Silkscreen", "uuid": uid}],
        }],
    }
    attr = drc.attribute(routed_same_uid, reference)
    assert attr.counts()["new_non_routing"] == 0
    assert attr.counts()["pre_existing"] == 1

    # A brand-new unresolved_variable with a different UUID must still be flagged as new_non_routing.
    routed_new_uid = {
        "violations": [{
            "type": "unresolved_variable",
            "severity": "error",
            "items": [{"description": "PCB text '${NEW}' on F.Silkscreen", "uuid": "11111111-2222-3333-4444-555555555555"}],
        }],
    }
    attr2 = drc.attribute(routed_new_uid, reference)
    assert attr2.counts()["new_non_routing"] == 1

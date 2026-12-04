# SPDX-License-Identifier: MIT
"""PR 4: per-interface outcome on the saved board (pairs, supply domains, isolation breaches)."""

from __future__ import annotations

from pathlib import Path

import pytest
from eda_agent.placer.eval import interfaces
from eda_agent.placer.ir import Board, Footprint, Pad

ISO = Path.home() / ".electronics_ai" / "bench_runs" / "wave1_p0_timing" / "adum3165_usb_isolator"
ISO_SRC = Path.home() / ".electronics_ai" / "bench_corpus" / "blind_u1" / "adum3165_usb_isolator" / "ADUMx165_USB_Isolator.kicad_pcb"


def _fp(ref, nets):
    return Footprint(ref, "", "lib:fp", 0.0, 0.0, 0.0,
                     pads=[Pad(str(i + 1), n, (0.0, 0.0), (0.5, 0.5)) for i, n in enumerate(nets)])


def _board(tracks=(), vias=()):
    b = Board(name="t", footprints=[_fp("U1", ["/D+", "/D-", "GND1", "+3V3"]), _fp("U2", ["/D+", "/D-", "GND2", "GND2"])])
    b.routing = {"tracks": list(tracks), "vias": list(vias)}
    return b


INTENT = {"diff_pairs": [{"value": {"positive": "/D+", "negative": "/D-", "kind": "usb"}}]}


def _unconnected(net, *pads):
    return {"type": "unconnected_items", "items": [{"description": f"Pad {p.split('.')[1]} [{net}] of {p.split('.')[0]} on F.Cu"}
                                                   for p in pads]}


def test_connected_pair_reports_lengths_vias_layers_and_skew():
    tracks = [{"net": "/D+", "layer": "F.Cu", "width": 0.2, "points": [[0, 0], [3, 4]]},
              {"net": "/D-", "layer": "F.Cu", "width": 0.2, "points": [[0, 1], [4, 1]]}]
    r = interfaces.report(_board(tracks), INTENT, {"violations": [], "unconnected_items": []})
    pair = r["pairs"][0]
    assert pair["status"] == "connected"
    assert pair["legs"]["positive"]["copper"] == {"length_mm": 5.0, "vias": 0, "layers": ["F.Cu"],
                                                 "track_widths_mm": [0.2], "has_copper": True}
    assert pair["skew_mm"] == pytest.approx(1.0)
    assert pair["legs"]["positive"]["pads"] == ["U1.1", "U2.1"]
    assert r["summary"]["pairs_connected"] == 1 and r["summary"]["pairs_open"] == []


def test_one_open_leg_names_the_pads_and_marks_the_pair_open():
    drc = {"violations": [], "unconnected_items": [_unconnected("/D-", "U1.2", "U2.2")]}
    pair = interfaces.report(_board(), INTENT, drc)["pairs"][0]
    assert pair["status"] == "open" and pair["skew_mm"] is None
    assert pair["legs"]["positive"]["status"] == "connected"
    assert pair["legs"]["negative"] == {**pair["legs"]["negative"], "status": "open", "open_pads": ["U1.2", "U2.2"]}


def test_short_between_the_two_legs_is_reported_as_short():
    drc = {"violations": [{"type": "shorting_items", "items": [{"description": "Track [/D+] on F.Cu"},
                                                               {"description": "Pad 2 [/D-] of U2 on F.Cu"}]}],
           "unconnected_items": []}
    r = interfaces.report(_board(), INTENT, drc)
    assert r["pairs"][0]["status"] == "short" and r["pairs"][0]["shorts"] == [["/D+", "/D-"]]
    assert r["summary"]["pairs_short"] == ["/D+//D-"] and r["summary"]["isolation_breaches"] == 0


def test_isolated_grounds_are_kept_apart_and_a_merge_is_a_breach():
    drc = {"violations": [{"type": "shorting_items", "items": [{"description": "Zone [GND1] on In1.Cu"},
                                                               {"description": "Via [GND2] on F.Cu - B.Cu"}]}],
           "unconnected_items": [_unconnected("GND2", "U2.3", "U2.4")]}
    r = interfaces.report(_board(), INTENT, drc)
    dom = {d["net"]: d for d in r["domains"]}
    assert dom["GND1"]["status"] == "connected" or dom["GND1"]["status"] == "unknown"
    assert dom["GND2"]["status"] == "open" and dom["GND2"]["open_pads"] == ["U2.3", "U2.4"]
    assert dom["GND2"]["kind"] == "ground" and dom["+3V3"]["kind"] == "power"
    assert r["domain_shorts"] == [{"nets": ["GND1", "GND2"]}]
    assert r["summary"]["domains_open"] == {"GND2": 2} and r["summary"]["isolation_breaches"] == 1


def test_truncated_drc_list_gives_unknown_not_connected():
    r = interfaces.report(_board(), INTENT, {"violations": [], "unconnected_items": []}, unconnected_truncated=True)
    assert r["pairs"][0]["status"] == "unknown"
    assert r["unconnected_truncated"] is True


def test_old_reports_and_empty_inputs_stay_readable():
    r = interfaces.report(_board(), None, {})
    assert r["pairs"] == [] and r["summary"]["pairs"] == 0
    assert {"version", "pairs", "domains", "domain_shorts", "summary"} <= set(r)


@pytest.mark.skipif(not (ISO / "route").is_dir() or not ISO_SRC.is_file(), reason="isolator p0_timing run not present")
def test_isolator_engine_loses_dd_pair_expert_placement_keeps_it():
    """Acceptance on the existing run folders (read back from files)."""
    from eda_agent.placer.intent import infer
    from eda_agent.placer.io.kicad import read_board

    intent = infer.draft(read_board(ISO_SRC))
    out = {}
    for arm in ("route", "expert_route"):
        rb = next((ISO / arm / "output").glob("*.routed.kicad_pcb"))
        out[arm] = interfaces.report_from_files(rb, ISO / arm / "work" / "drc_final_saved.json", intent)
    dd = {arm: next(p for p in r["pairs"] if p["name"] == "/DD+//DD-") for arm, r in out.items()}
    assert dd["route"]["status"] == "open"
    assert dd["route"]["legs"]["positive"]["open_pads"] == ["U3.12", "U6.12"]
    assert dd["route"]["legs"]["positive"]["copper"]["has_copper"] is False
    assert dd["expert_route"]["status"] == "connected"
    assert dd["expert_route"]["legs"]["positive"]["copper"]["vias"] == 0
    assert out["route"]["summary"]["domains_open"]["GND2"] == 5

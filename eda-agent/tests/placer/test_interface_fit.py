# SPDX-License-Identifier: MIT
"""PR 2: interface-aware placement (pose geometry, acceptance rules, the no-op paths)."""

from __future__ import annotations

import math

import pytest
from eda_agent.placer.ir import Board, Footprint, Pad
from eda_agent.placer.place import interface_fit as fit


def _fp(ref, x, y, rot, pads):
    return Footprint(ref, "", "lib:fp", x, y, rot, pads=[Pad(n, net, local, (0.5, 0.25)) for n, net, local in pads])


def _board():
    # anchor A: pair pins on its +x side; mover M: pair pins on its own +x side (must turn 180 to face A)
    a = _fp("A", 0.0, 0.0, 0.0, [("1", "/D+", (2.0, -0.25)), ("2", "/D-", (2.0, 0.25))])
    # facing parts mirror the pin order along the row: this mover is un-crossed once turned 180
    m = _fp("M", 30.0, 0.0, 0.0, [("1", "/D+", (1.5, 0.25)), ("2", "/D-", (1.5, -0.25))])
    return Board(name="t", footprints=[a, m])


def test_candidate_poses_face_the_anchor_and_land_the_pins_at_the_gap():
    b = _board()
    a, m = b.fp("A"), b.fp("M")
    poses = fit.candidate_poses(b, "M", {"pos": m.pads[0], "neg": m.pads[1]}, "A", {"pos": a.pads[0], "neg": a.pads[1]})
    assert poses and {p["rotation"] for p in poses} == {180.0}
    a_mid = (2.0, 0.0)
    for p in poses:
        probe = _fp("M", p["x"], p["y"], p["rotation"], [("1", "/D+", (1.5, 0.25)), ("2", "/D-", (1.5, -0.25))])
        pts = [probe.pad_world(pad) for pad in probe.pads]
        mid = ((pts[0][0] + pts[1][0]) / 2, (pts[0][1] + pts[1][1]) / 2)
        assert math.isclose(mid[0], a_mid[0] + p["gap_mm"], abs_tol=1e-6)
        assert math.isclose(mid[1], a_mid[1] + p["shift_mm"], abs_tol=1e-6)
    # un-crossed, centred, closest first
    assert not any(p["crossed"] for p in poses)
    assert poses[0]["shift_mm"] == 0.0 and poses[0]["gap_mm"] == min(fit.GAP_MM)


def test_crossed_legs_are_flagged_and_ranked_last():
    b = _board()
    a, m = b.fp("A"), b.fp("M")
    m.pads[0].net, m.pads[1].net = "/D-", "/D+"  # mover's pins in the opposite order
    poses = fit.candidate_poses(b, "M", {"pos": m.pads[1], "neg": m.pads[0]}, "A", {"pos": a.pads[0], "neg": a.pads[1]})
    assert poses and all(p["crossed"] for p in poses)


def _trial(pairs, domains=(), unrouted=4, drc_router=0, drc_new=0, breaches=0, error=None):
    return {"error": error,
            "metrics": {"unrouted": unrouted, "drc_router_caused": drc_router, "drc_new_non_routing": drc_new},
            "interfaces": {"pairs": [{"name": n, "status": s} for n, s in pairs.items()],
                           "domains": [{"net": n, "status": s, "open_pads": list(op)} for n, s, op in domains],
                           "summary": {"isolation_breaches": breaches}}}


BASE = _trial({"/DD+//DD-": "open", "/D1+//D1-": "connected"}, [("GND2", "open", ["U3.11"]), ("GND1", "connected", [])],
              unrouted=12)


def test_accept_takes_a_clean_fix():
    cand = _trial({"/DD+//DD-": "connected", "/D1+//D1-": "connected"}, [("GND2", "open", ["U3.11"]),
                                                                         ("GND1", "connected", [])], unrouted=8)
    assert fit.accept(BASE, cand, "/DD+//DD-") == (True, [])


@pytest.mark.parametrize("cand,needle", [
    (_trial({"/DD+//DD-": "open", "/D1+//D1-": "connected"}, unrouted=10), "target"),
    (_trial({"/DD+//DD-": "connected", "/D1+//D1-": "open"}, unrouted=10), "pairs lost"),
    (_trial({"/DD+//DD-": "connected", "/D1+//D1-": "connected"}, [("GND1", "open", ["U1.4"])], unrouted=10),
     "supply domains opened"),
    (_trial({"/DD+//DD-": "connected", "/D1+//D1-": "connected"}, [("GND2", "open", ["U3.11", "U3.15"])], unrouted=10),
     "more open supply pads"),
    (_trial({"/DD+//DD-": "connected", "/D1+//D1-": "connected"}, breaches=1, unrouted=10), "isolation breach"),
    (_trial({"/DD+//DD-": "connected", "/D1+//D1-": "connected"}, drc_router=2, unrouted=10), "router-caused DRC"),
    (_trial({"/DD+//DD-": "connected", "/D1+//D1-": "connected"}, unrouted=14), "open connections rose"),
    (_trial({}, error="router exploded"), "route failed"),
])
def test_accept_refuses_collateral_damage(cand, needle):
    ok, why = fit.accept(BASE, cand, "/DD+//DD-")
    assert not ok and any(needle in w for w in why), why


def test_improve_is_a_no_op_without_pairs():
    b = _board()
    calls = []
    out = fit.improve(b, {"fixed": {}}, intent={}, resolve=lambda x: calls.append("solve"),
                      route_trial=lambda *_a: calls.append("route"), fixed=set())
    assert out[0] is b and out[2]["status"] == "not_needed" and not calls


def test_improve_targets_pairs_open_after_a_real_route_not_the_isolated_oracle(monkeypatch):
    """The isolated pair router can call a pair routable that the full board leaves open (isolator
    DD+/DD-), and the reverse; only the trial-routed board decides what to fix."""
    b = _board()
    intent = {"diff_pairs": [{"value": {"positive": "/D+", "negative": "/D-"}}]}
    monkeypatch.setattr(fit, "pair_feasibility", lambda *_a, **_kw: {"/D+//D-": {"routed": False, "failed": "x"}})
    routed = []

    def route_trial(_board, tag):
        routed.append(tag)
        return _trial({"/D+//D-": "connected"})

    out = fit.improve(b, {"fixed": {}}, intent=intent, resolve=lambda x: (_ for _ in ()).throw(AssertionError),
                      route_trial=route_trial, fixed=set())
    assert routed == ["base"] and out[2]["status"] == "not_needed"
    assert "connected on the trial-routed board" in out[2]["reason"]


def test_a_failed_base_route_changes_nothing_and_says_so():
    b = _board()
    intent = {"diff_pairs": [{"value": {"positive": "/D+", "negative": "/D-"}}]}
    out = fit.improve(b, {"fixed": {}}, intent=intent, resolve=lambda x: (_ for _ in ()).throw(AssertionError),
                      route_trial=lambda *_a: _trial({}, error="run directory not empty"), fixed=set())
    assert out[0] is b and out[2]["status"] == "base_route_failed"
    assert "run directory not empty" in out[2]["reason"]


def test_route_trials_never_reuse_a_run_directory(tmp_path, monkeypatch):
    from eda_agent.placer.place import route_chain

    seen = []
    monkeypatch.setattr(route_chain, "write_placed", lambda _s, _b, target, **_kw: target)
    monkeypatch.setattr(route_chain, "route_chain", lambda placed, out_root, **_kw: (
        seen.append(out_root), out_root.mkdir(parents=True), {"result": None, "error": "x"})[-1])
    from eda_agent.placer.route import dru

    monkeypatch.setattr(dru, "extract_effective_rules", lambda _p: {})
    trial = fit.make_route_trial(tmp_path / "b.kicad_pcb", {}, {}, tmp_path / "fit")
    trial(object(), "base")
    trial(object(), "base")
    assert seen[0] != seen[1] and len(set(seen)) == 2

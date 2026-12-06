# SPDX-License-Identifier: MIT
"""PR 5: route-failure feedback into placement (failure choice, via-site reservation, acceptance)."""

from __future__ import annotations

import pytest
from eda_agent.placer.ir import Board, Courtyard, Footprint, Net, NetClass, Pad
from eda_agent.placer.place import interface_fit as fit
from eda_agent.placer.place import route_repair as rr


def _trial(pairs=None, domains=(), unrouted=10, breaches=0, drc_router=0, error=None):
    return {"error": error,
            "metrics": {"unrouted": unrouted, "drc_router_caused": drc_router, "drc_new_non_routing": 0},
            "interfaces": {"pairs": [{"name": n, "status": s} for n, s in (pairs or {}).items()],
                           "domains": [{"net": n, "status": s, "open_pads": list(op)} for n, s, op in domains],
                           "summary": {"isolation_breaches": breaches}}}


def test_pick_failure_prefers_open_pairs_then_grounds_with_most_cut_pads():
    t = _trial({"/A+//A-": "connected", "/DD+//DD-": "open"},
               [("VBUS2", "open", ["U3.20"]), ("GND2", "open", ["U3.11", "U3.15"])])
    assert rr.pick_failure(t) == {"kind": "pair", "name": "/DD+//DD-"}
    t = _trial({"/DD+//DD-": "connected"}, [("VBUS2", "open", ["U3.20", "U3.21", "U3.22"]),
                                             ("GND2", "open", ["U3.11", "U3.15"])])
    assert rr.pick_failure(t) == {"kind": "domain", "net": "GND2", "open_pads": ["U3.11", "U3.15"]}
    assert rr.pick_failure(_trial({"/DD+//DD-": "connected"}, [("GND2", "connected", [])])) is None


BASE = _trial({"/DD+//DD-": "connected"}, [("GND2", "open", ["U3.11", "U3.15", "U3.16"]), ("GND1", "connected", [])],
              unrouted=8)


def test_merging_isolated_grounds_is_refused_even_with_a_better_number():
    """The plan's guard: an option that closes GND2 by joining it to GND1 must lose."""
    merged = _trial({"/DD+//DD-": "connected"}, [("GND2", "connected", []), ("GND1", "connected", [])],
                    unrouted=2, breaches=1)
    ok, why = fit.accept_fix(BASE, merged, {"kind": "domain", "net": "GND2"})
    assert not ok and any("isolation breach" in w for w in why)
    honest = _trial({"/DD+//DD-": "connected"}, [("GND2", "open", ["U3.16"]), ("GND1", "connected", [])], unrouted=6)
    assert fit.accept_fix(BASE, honest, {"kind": "domain", "net": "GND2"}) == (True, [])


@pytest.mark.parametrize("cand,needle", [
    (_trial({"/DD+//DD-": "connected"}, [("GND2", "open", ["U3.11", "U3.15", "U3.16"])], unrouted=8), "open pads 3 -> 3"),
    (_trial({"/DD+//DD-": "open"}, [("GND2", "open", ["U3.11"])], unrouted=6), "pairs lost"),
    (_trial({"/DD+//DD-": "connected"}, [("GND2", "open", ["U3.11"]), ("GND1", "open", ["U1.2"])], unrouted=6),
     "supply domains opened"),
])
def test_domain_fix_refuses_collateral_damage(cand, needle):
    ok, why = fit.accept_fix(BASE, cand, {"kind": "domain", "net": "GND2"})
    assert not ok and any(needle in w for w in why), why


def _fp(ref, x, y, pads, size=(1.0, 1.0)):
    poly = [[[x - size[0] / 2, y - size[1] / 2], [x + size[0] / 2, y - size[1] / 2],
             [x + size[0] / 2, y + size[1] / 2], [x - size[0] / 2, y + size[1] / 2]]]
    fp = Footprint(ref, "", "lib:fp", x, y, 0.0, pads=[Pad(n, net, loc, (1.6, 0.4)) for n, net, loc in pads])
    fp.courtyard = Courtyard("polygon", polygons=[[(p[0] - x, p[1] - y) for p in poly[0]]])
    return fp


def _board():
    u = _fp("U3", 10.0, 10.0, [("11", "GND2", (3.0, 0.0)), ("2", "GND1", (-3.0, 0.0))], size=(7.0, 4.0))
    c = _fp("C1", 15.0, 10.0, [("1", "GND2", (-0.4, 0.0)), ("2", "VBUS2", (0.4, 0.0))])
    far = _fp("C9", 40.0, 40.0, [("1", "GND1", (-0.4, 0.0)), ("2", "+3V3", (0.4, 0.0))])
    return Board(name="t", footprints=[u, c, far], netclasses=[NetClass("Default", 0.2, 0.2, 0.6, 0.3)],
                 nets=[Net("GND2", "Default", 2), Net("GND1", "Default", 2)])


def test_via_site_sits_just_outside_the_pad_away_from_the_body():
    s = rr.via_site(_board(), "U3", "11")
    assert s["net"] == "GND2" and s["y"] == pytest.approx(10.0)
    # pad centre x = 13.0, half pad length 0.8 + clearance 0.2 + via radius 0.3 -> 14.3
    assert s["x"] == pytest.approx(14.3)
    assert s["half_mm"] == pytest.approx(0.3 + 0.2 + rr.VIA_SITE_MARGIN_MM)


def test_via_site_option_moves_only_nearby_parts_and_leaves_no_keepout_behind():
    b = _board()
    site = rr.via_site(b, "U3", "11")
    seen = {}

    def resolve(trial):
        seen["unlocked"] = sorted(fp.ref for fp in trial.footprints if not fp.locked)
        seen["reserves"] = [r["uuid"] for r in trial.rule_areas]
        out = trial.copy()
        out.fp("C1").x += 2.0  # the solver moves the blocker out of the reserved site
        return out, {"fixed": {fp.ref: "locked" for fp in trial.footprints if fp.locked}, "strict_violations": 0}

    new, info = rr.via_site_option(b, {"fixed": {}}, sites=[site], radius_mm=4.0, resolve=resolve, fixed=set())
    assert seen["unlocked"] == ["C1"]  # owner U3 and the far C9 are held
    assert seen["reserves"] == ["eai_via_site_reserve_0"]
    assert new.rule_areas == []  # the temporary keepout is not written
    assert [fp.locked for fp in new.footprints] == [False, False, False]
    assert info["fixed"] == {} and info["route_repair_moved"] == ["C1"]


def test_repair_keeps_the_input_when_every_option_is_refused(monkeypatch):
    b = _board()
    monkeypatch.setattr(rr, "_domain_options", lambda *_a, **_kw: [("via_sites_r4", b.copy(), {"route_repair_moved": ["C1"]})])
    trials = iter([BASE, _trial({"/DD+//DD-": "connected"}, [("GND2", "connected", []), ("GND1", "connected", [])],
                                unrouted=2, breaches=1)])
    out_board, _info, rep = rr.repair(b, {"fixed": {}}, intent={}, resolve=None,
                                      route_trial=lambda *_a: next(trials), fixed=set())
    assert out_board is b and rep["status"] == "no_improvement"
    assert rep["rounds"][0]["options"][0]["accepted"] is False
    assert any("isolation breach" in w for w in rep["rounds"][0]["options"][0]["reasons"])
    assert rep["remaining"]["net"] == "GND2"


def test_repair_accepts_a_verified_local_fix(monkeypatch):
    b = _board()
    fixed_board = b.copy()
    monkeypatch.setattr(rr, "_domain_options", lambda *_a, **_kw: [("via_sites_r4", fixed_board, {"route_repair_moved": ["C1"]})])
    good = _trial({"/DD+//DD-": "connected"}, [("GND2", "connected", []), ("GND1", "connected", [])], unrouted=5)
    trials = iter([BASE, good])
    out_board, _info, rep = rr.repair(b, {"fixed": {}}, intent={}, resolve=None,
                                      route_trial=lambda *_a: next(trials), fixed=set())
    assert out_board is fixed_board and rep["status"] == "improved"
    assert rep["rounds"][0]["accepted"] == "via_sites_r4" and "remaining" not in rep


def test_repair_reports_a_failed_base_route():
    out = rr.repair(_board(), {"fixed": {}}, intent={}, resolve=None,
                    route_trial=lambda *_a: _trial(error="boom"), fixed=set())
    assert out[2]["status"] == "base_route_failed"


def test_pick_failure_skips_failures_already_tried():
    t = _trial({"/DD+//DD-": "open"}, [("GND2", "open", ["U3.11"]), ("VBUS2", "open", ["U3.20"])])
    assert rr.pick_failure(t, skip={"/DD+//DD-"}) == {"kind": "domain", "net": "GND2", "open_pads": ["U3.11"]}
    assert rr.pick_failure(t, skip={"/DD+//DD-", "GND2"})["net"] == "VBUS2"
    assert rr.pick_failure(t, skip={"/DD+//DD-", "GND2", "VBUS2"}) is None


def test_repair_moves_on_to_the_next_failure_after_an_unfixed_pair(monkeypatch):
    """An open pair that interface-fit cannot fix must not end the run: the cut-off GND2 pads are next."""
    b = _board()
    fixed_board = b.copy()
    monkeypatch.setattr(fit, "improve", lambda placed, info, **_kw: (placed, info, {"status": "no_improvement"}))
    monkeypatch.setattr(rr, "_domain_options", lambda *_a, **_kw: [("via_sites_r4", fixed_board, {"route_repair_moved": ["C1"]})])
    base = _trial({"/DD+//DD-": "open"}, [("GND2", "open", ["U3.11", "U3.15"]), ("GND1", "connected", [])], unrouted=8)
    good = _trial({"/DD+//DD-": "open"}, [("GND2", "connected", []), ("GND1", "connected", [])], unrouted=6)
    trials = iter([base, good])
    out_board, _info, rep = rr.repair(b, {"fixed": {}}, intent={}, resolve=None,
                                      route_trial=lambda *_a: next(trials), fixed=set())
    assert [r["failure"].get("name") or r["failure"].get("net") for r in rep["rounds"]] == ["/DD+//DD-", "GND2"]
    assert rep["rounds"][1]["accepted"] == "via_sites_r4" and out_board is fixed_board
    assert rep["status"] == "improved" and rep["remaining"]["name"] == "/DD+//DD-"

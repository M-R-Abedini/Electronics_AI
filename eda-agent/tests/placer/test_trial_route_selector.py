# SPDX-License-Identifier: MIT
"""Unit tests for PR 2A: trial_mode in route_check, s6a toggles, and Top-K trial-route selector."""

from __future__ import annotations

import inspect
from pathlib import Path

from eda_agent.placer.ir import (
    Board,
    CopperLayer,
    Footprint,
    LayerRole,
    Outline,
    Pad,
    Stackup,
)
from eda_agent.placer.place import route_chain
from eda_agent.placer.place.pipeline import normalize_strategy
from eda_agent.placer.route import check, s6a


def test_s6a_apply_to_board_forwards_rf_traces_and_bus_match(monkeypatch, tmp_path):
    """apply_to_board exposes rf_traces and bus_match toggles and forwards them to s6a.plan."""
    sig = inspect.signature(s6a.apply_to_board)
    assert sig.parameters["rf_traces"].default is True
    assert sig.parameters["bus_match"].default is True

    captured: dict = {}

    def fake_plan(board, intent, **kwargs):
        captured.update(kwargs)
        return {
            "copper": [],
            "report": {"pairs": [], "links": [], "taps": [], "escapes": []},
            "taps": [],
            "plane_links": [],
        }

    src = tmp_path / "dummy.kicad_pcb"
    src.write_text("(kicad_pcb)\n", encoding="utf-8")
    dummy_board = Board("dummy", [], copper_layers=[CopperLayer("F.Cu", "F.Cu", 0)])
    monkeypatch.setattr(s6a, "read_board", lambda _p: dummy_board)
    monkeypatch.setattr(s6a.dru, "extract_effective_rules", lambda _p: {})
    monkeypatch.setattr(s6a, "plan", fake_plan)

    res = s6a.apply_to_board(
        src,
        {"parts": {}, "nets": {}},
        tmp_path / "out",
        pairs=False,
        links=False,
        taps=True,
        escapes=False,
        mains_highways=False,
        rf_traces=False,
        bus_match=False,
    )
    assert res["applied"] is False
    assert captured["rf_traces"] is False
    assert captured["bus_match"] is False
    assert captured["taps"] is True
    assert captured["pairs"] is False


def test_route_check_trial_mode_signature_and_defaults():
    sig = inspect.signature(check.route_check)
    assert "trial_mode" in sig.parameters
    assert sig.parameters["trial_mode"].default is False


def test_trial_route_candidate_taps_only_on_4l_planes_and_skips_s6a_on_2l(monkeypatch, tmp_path):
    """4L board with inner plane runs taps-only S6a; 2L board skips S6a entirely."""
    src = tmp_path / "src.kicad_pcb"
    src.write_text("(kicad_pcb)\n", encoding="utf-8")
    out_routed = tmp_path / "routed.kicad_pcb"
    out_routed.write_text("(kicad_pcb)\n", encoding="utf-8")

    s6a_calls: list[dict] = []
    rc_calls: list[dict] = []

    def fake_write_placed(_src, _cand, target, **_kw):
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        Path(target).write_text("(kicad_pcb)\n", encoding="utf-8")
        return Path(target)

    def fake_apply(_p, _intent, _out, **kw):
        s6a_calls.append(kw)
        return {"applied": True, "s6a_board": str(_p)}

    def fake_route_check(route_in, **kw):
        rc_calls.append(kw)
        return {
            "metrics": {
                "coverage": 0.91,
                "unrouted": 5,
                "denominator": 55,
                "drc_router_caused": 0,
                "drc_new_non_routing": 0,
                "router_passes": 2,
                "router_stop": "pass_limit",
                "deterministic": True,
            },
            "stages": {"sanitize": {"via_wipeout": {"wipeout": False}}},
            "interfaces": {"summary": {"pairs_open": [], "pairs_connected": 1, "domains_open": {"GND": 2}, "isolation_breaches": 0}},
            "artifacts": {"routed_board": str(out_routed)},
        }

    from eda_agent.placer.eval import lint as lint_mod

    monkeypatch.setattr(route_chain, "write_placed", fake_write_placed)
    monkeypatch.setattr(route_chain.s6a_mod, "apply_to_board", fake_apply)
    monkeypatch.setattr(route_chain, "route_check", fake_route_check)
    monkeypatch.setattr(route_chain, "read_board", lambda _p, **_kw: Board("r", [], copper_layers=[CopperLayer("F.Cu", "F.Cu", 0)]))
    monkeypatch.setattr(lint_mod, "audit", lambda _b, _i: {"raw_score": 84.5, "score": 84.5, "findings": []})

    b2 = Board(
        "b2",
        [Footprint("U1", "", "", 5, 5, 0, pads=[Pad("1", "GND", (0, 0), (0.5, 0.5))])],
        outline=[Outline([(0, 0), (20, 0), (20, 20), (0, 20)])],
        copper_layers=[CopperLayer("F.Cu", "F.Cu", 0), CopperLayer("B.Cu", "B.Cu", 1)],
    )
    res2 = route_chain.trial_route_candidate(
        src, b2, intent={"parts": {}, "nets": {}}, strategy=normalize_strategy(None),
        out_root=tmp_path / "t2", board_name="b2",
    )
    assert res2["error"] is None
    assert res2["s6a_mode"] == "skipped"
    assert len(s6a_calls) == 0
    assert rc_calls[-1]["trial_mode"] is True
    assert rc_calls[-1]["config"].max_passes == 2
    assert rc_calls[-1]["config"].deterministic is True
    assert res2["lint_raw_score"] == 84.5
    assert res2["domains_open_total"] == 2

    b4 = Board(
        "b4",
        [Footprint("U1", "", "", 5, 5, 0, pads=[Pad("1", "GND", (0, 0), (0.5, 0.5))])],
        outline=[Outline([(0, 0), (20, 0), (20, 20), (0, 20)])],
        copper_layers=[
            CopperLayer("F.Cu", "F.Cu", 0),
            CopperLayer("In1.Cu", "In1.Cu", 1),
            CopperLayer("In2.Cu", "In2.Cu", 2),
            CopperLayer("B.Cu", "B.Cu", 3),
        ],
        stackup=Stackup(source="test", roles=[
            LayerRole("F.Cu", "signal"),
            LayerRole("In1.Cu", "plane", net="GND", nets=["GND"]),
            LayerRole("In2.Cu", "signal"),
            LayerRole("B.Cu", "signal"),
        ]),
        zones=[{"uuid": "z1", "net": "GND", "layers": ["In1.Cu"], "outline": [[(0, 0), (20, 0), (20, 20), (0, 20)]]}],
    )
    res4 = route_chain.trial_route_candidate(
        src, b4, intent={"parts": {}, "nets": {}}, strategy=normalize_strategy(None),
        out_root=tmp_path / "t4", board_name="b4",
    )
    assert res4["error"] is None
    assert res4["s6a_mode"] == "taps_only"
    assert len(s6a_calls) == 1
    assert s6a_calls[0]["taps"] is True
    assert s6a_calls[0]["pairs"] is False
    assert s6a_calls[0]["links"] is False
    assert s6a_calls[0]["escapes"] is False
    assert s6a_calls[0]["mains_highways"] is False
    assert s6a_calls[0]["rf_traces"] is False
    assert s6a_calls[0]["bus_match"] is False
    assert s6a_calls[0]["return_path_guard"] is False


def test_trial_route_k_thresholds_deterministic_from_ir():
    from eda_agent.placer.place.pipeline import trial_route_k

    def mk_board(n_pads: int) -> Board:
        fp = Footprint("U1", "", "", 5, 5, 0, pads=[Pad(str(i), "", (0, 0), (0.3, 0.3)) for i in range(n_pads)])
        return Board("b", [fp])

    assert trial_route_k(mk_board(300), movable=90) == 3
    assert trial_route_k(mk_board(450), movable=100) == 3
    assert trial_route_k(mk_board(520), movable=97) == 2
    assert trial_route_k(mk_board(351), movable=117) == 2
    assert trial_route_k(mk_board(900), movable=180) == 2
    assert trial_route_k(mk_board(927), movable=200) == 1
    assert trial_route_k(mk_board(950), movable=120) == 1


def test_select_trial_pool_dedupes_and_diversifies_families():
    from eda_agent.placer.place.pipeline import select_trial_pool

    def mk_cand(name: str, x: float, rank_val: float, viol: int = 0) -> dict:
        b = Board("b", [Footprint("U1", "", "", x, 5.0, 0)])
        return {
            "name": name,
            "board": b,
            "info": {"strict_violations": viol, "illegal_after_s5": [], "s4_failed": []},
            "rank": (viol, 0, 0, 0, 0.0, rank_val, 0, 0, 0.0),
        }

    cands = [
        mk_cand("blocks_s2", 10.0, -88.0),
        mk_cand("blocks", 10.001, -87.0),  # duplicate pose of blocks_s2
        mk_cand("baseline", 12.0, -86.0),  # same family ("blocks")
        mk_cand("rooms", 15.0, -82.0),     # distinct family ("rooms")
        mk_cand("rigid", 18.0, -80.0),     # distinct family ("rigid")
        mk_cand("illegal_rooms", 20.0, -99.0, viol=1),  # excluded by legality tier
    ]
    pool = select_trial_pool(cands, k=3, winner_name="blocks_s2")
    assert [c["name"] for c in pool] == ["blocks_s2", "rooms", "rigid"]


def test_select_best_by_trial_route_picks_higher_coverage_and_early_exits(tmp_path):
    import pytest
    from eda_agent.placer.place.pipeline import select_best_by_trial_route

    assert normalize_strategy({"trial_route_select": "auto"})["trial_route_select"] == "auto"
    with pytest.raises(ValueError, match="trial_route_select"):
        normalize_strategy({"trial_route_select": "invalid"})

    b_a = Board("a", [Footprint("U1", "", "", 5.0, 5.0, 0)])
    b_b = Board("b", [Footprint("U1", "", "", 8.0, 5.0, 0)])
    b_c = Board("c", [Footprint("U1", "", "", 11.0, 5.0, 0)])

    info_a = {"floorplan": {"selected_variant": "blocks_s2"}, "strict_violations": 0}
    info_b = {"floorplan": {"selected_variant": "rooms"}, "strict_violations": 0}
    info_c = {"floorplan": {"selected_variant": "rigid"}, "strict_violations": 0}
    info_a["_trial_candidates"] = [
        {"name": "blocks_s2", "family": "blocks", "board": b_a, "info": info_a, "rank": (0,)},
        {"name": "rooms", "family": "rooms", "board": b_b, "info": info_b, "rank": (1,)},
        {"name": "rigid", "family": "rigid", "board": b_c, "info": info_c, "rank": (2,)},
    ]

    outcomes = {
        "blocks_s2": {"error": None, "sanitize_via_wipeout": False, "isolation_breaches": 0, "drc_router_caused": 0, "drc_new_non_routing": 0, "coverage": 0.66, "unrouted": 30, "lint_raw_score": 90.0, "domains_open_total": 10, "seconds": 5.0},
        "rooms": {"error": None, "sanitize_via_wipeout": True, "isolation_breaches": 0, "drc_router_caused": 0, "drc_new_non_routing": 0, "coverage": 0.99, "unrouted": 1, "lint_raw_score": 95.0, "domains_open_total": 0, "seconds": 5.0},  # wipeout disqualified!
        "rigid": {"error": None, "sanitize_via_wipeout": False, "isolation_breaches": 0, "drc_router_caused": 0, "drc_new_non_routing": 0, "coverage": 0.85, "unrouted": 12, "lint_raw_score": 82.0, "domains_open_total": 3, "seconds": 5.0},
    }

    def fake_trial(_src, _cand, *, out_root, **_kw):
        tag = Path(out_root).name.split("_", 1)[1]
        return outcomes[tag]

    win_b, win_info, rep = select_best_by_trial_route(
        tmp_path / "src.kicad_pcb", b_a, info_a, intent={}, strategy=normalize_strategy({"trial_route_select": "auto"}),
        out_root=tmp_path / "tr", board_name="x", trial_fn=fake_trial,
    )
    assert win_b is b_c
    assert rep["selected_variant"] == "rigid"
    assert rep["changed"] is True
    assert rep["evaluated"] == 3
    assert "_trial_candidates" not in win_info

    # Early exit when Slot 0 is 100% routed, 0 DRC, lint >= 75
    calls = []
    info_fast = {"floorplan": {"selected_variant": "blocks_s2"}, "strict_violations": 0}
    info_fast["_trial_candidates"] = [
        {"name": "blocks_s2", "family": "blocks", "board": b_a, "info": info_fast, "rank": (0,)},
        {"name": "rigid", "family": "rigid", "board": b_c, "info": info_c, "rank": (1,)},
    ]

    def clean_trial(_src, _cand, *, out_root, **_kw):
        calls.append(Path(out_root).name)
        return {"error": None, "sanitize_via_wipeout": False, "isolation_breaches": 0, "drc_router_caused": 0, "drc_new_non_routing": 0, "coverage": 1.0, "unrouted": 0, "lint_raw_score": 88.0, "domains_open_total": 0, "seconds": 2.0}

    win_b2, _win_i2, rep2 = select_best_by_trial_route(
        tmp_path / "src.kicad_pcb", b_a, info_fast, intent={}, strategy=normalize_strategy({"trial_route_select": "auto"}),
        out_root=tmp_path / "tr2", board_name="x", trial_fn=clean_trial,
    )
    assert win_b2 is b_a
    assert rep2["status"] == "early_exit_clean"
    assert len(calls) == 1

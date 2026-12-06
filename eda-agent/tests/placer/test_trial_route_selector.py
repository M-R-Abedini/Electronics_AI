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

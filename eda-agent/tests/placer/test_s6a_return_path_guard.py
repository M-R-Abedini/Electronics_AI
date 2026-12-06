# SPDX-License-Identifier: MIT
"""S6a return-path guard, pair round early-stop, and Window.crop parity tests."""

from __future__ import annotations

from pathlib import Path

from eda_agent.placer.eval import lint
from eda_agent.placer.ir import Board, Outline
from eda_agent.placer.route import pairs, s6a


def _report() -> dict:
    return {
        "pairs": [
            {"pair": ["/D1+", "/D1-"], "routed": True},
            {"pair": ["/D2+", "/D2-"], "routed": True},
            {"pair": ["/D3+", "/D3-"], "routed": False, "failed": "no path"},
        ],
        "links": [{"net": "/D1-", "routed": True}],
        "rf_traces": [
            {"net": "RF_OUT", "routed": True},
            {"net": "RF_IN", "routed": True},
        ],
    }


def test_offenders_are_whole_routed_pairs_and_rf_traces_with_include_fill(monkeypatch):
    findings = [
        {"rule": "reference_split_crossing", "net": "/D1-"},  # one leg flagged -> both legs go
        {"rule": "reference_split_crossing", "net": "/D3+"},  # pair was not pre-routed -> ignored
        {"rule": "reference_split_crossing", "net": "RF_OUT"},  # routed RF trace -> goes
        {"rule": "decap_loop", "net": "/D2+"},  # another rule -> kept
    ]
    seen_kwargs: dict = {}

    def fake_read(_p, **kwargs):
        seen_kwargs.update(kwargs)
        return object()

    monkeypatch.setattr(s6a, "read_board", fake_read)
    monkeypatch.setattr(lint, "audit", lambda _b, _i: {"findings": findings})
    offenders = s6a._return_path_offenders(Path("x.kicad_pcb"), {}, _report())
    assert offenders == {"/D1+", "/D1-", "RF_OUT"}
    assert seen_kwargs.get("include_fill") is True


def test_no_routed_pairs_or_rf_skips_the_audit(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("lint must not run without pre-routed pairs or RF traces")

    monkeypatch.setattr(lint, "audit", boom)
    rep = {"pairs": [{"pair": ["/A+", "/A-"], "routed": False}], "rf_traces": [{"net": "RF1", "routed": False}]}
    assert s6a._return_path_offenders(Path("x.kicad_pcb"), {}, rep) == set()


def test_dropped_pair_and_rf_copper_and_rows_carry_the_reason():
    report = _report()
    copper = [
        {"net": "/D1+", "points": [(0, 0), (1, 0)]},
        {"net": "/D1-", "x": 1.0, "y": 0.0},
        {"net": "/D2+", "points": [(0, 1), (1, 1)]},
        {"net": "RF_OUT", "points": [(2, 0), (4, 0)]},
    ]
    kept, taps = s6a._drop_nets_from_s6a(copper, report, [], {"/D1+", "/D1-", "RF_OUT"}, reason="pruned: why")
    assert [c["net"] for c in kept] == ["/D2+"]
    assert taps == []
    assert report["pairs"][0] == {"pair": ["/D1+", "/D1-"], "routed": False, "failed": "pruned: why"}
    assert report["pairs"][1]["routed"] is True
    assert report["links"][0]["failed"] == "pruned: why"
    assert report["rf_traces"][0] == {"net": "RF_OUT", "routed": False, "failed": "pruned: why"}
    assert report["rf_traces"][1]["routed"] is True


class _FakeRoute:
    def __init__(self, ok: bool):
        self.failed = None if ok else "no path"
        self.tracks, self.vias = ([{"net": "n", "points": [(0, 0), (1, 0)]}] if ok else []), []

    def summary(self) -> dict:
        return {"routed": self.failed is None, "length_mm": {"pos": 1.0, "neg": 1.0}}


def _count_rounds(monkeypatch, routable) -> tuple[dict, int]:
    calls = []

    def fake_route(_board, pos, _neg, _rule, *, fixed, retry_coarse):
        calls.append(pos)
        return _FakeRoute(routable(pos, fixed))

    monkeypatch.setattr(s6a, "route_pair", fake_route)
    monkeypatch.setattr(s6a, "rule_for", lambda *_a, **_k: None)
    pair_list = [("A+", "A-"), ("B+", "B-"), ("C+", "C-")]
    return s6a._route_pairs(object(), pair_list, fixed=[]), len(calls)


def test_pair_rounds_stop_when_a_reordering_gains_nothing(monkeypatch):
    out, n = _count_rounds(monkeypatch, lambda pos, _f: pos != "C+")
    assert [r["routed"] for r in out["rounds"]] == [2, 2]
    assert n == 6


def test_pair_rounds_continue_while_a_reordering_gains(monkeypatch):
    out, n = _count_rounds(monkeypatch, lambda pos, fixed: pos != "C+" or not fixed)
    assert [r["routed"] for r in out["rounds"]] == [2, 3]
    assert n == 6


def test_window_crop_preserves_exact_grid_alignment():
    board = Board("win", [], outline=[Outline([(0.0, 0.0), (50.0, 0.0), (50.0, 40.0), (0.0, 40.0)])])
    win = pairs.Window(board, (0.0, 0.0, 50.0, 40.0), ["F.Cu", "B.Cu"], res=0.05)
    sub, (i0, j0, i1, j1) = win.crop(10.03, 12.07, 18.04, 20.02)
    assert sub.nx == i1 - i0 and sub.ny == j1 - j0
    pt = (14.23, 16.78)
    wi, wj = win.cell(*pt)
    si, sj = sub.cell(*pt)
    assert (si + i0, sj + j0) == (wi, wj)
    assert sub.xy(si, sj) == win.xy(wi, wj)

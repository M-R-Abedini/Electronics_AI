# SPDX-License-Identifier: MIT
"""PR 1: the benchmark and place_board run ONE route chain (route_chain.route_chain).

Regression for the drift found in the PR #85/#86 follow-up: the benchmark skipped S6a whenever a
board had more than six differential pairs (the ADuM3165 isolator has ten, including the DD+/DD-
pair that ended up unrouted), routed with default options instead of the run strategy, and wrote
the placed board differently from the product.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from eda_agent.placer.place import route_chain
from eda_agent.placer.place.pipeline import normalize_strategy
from eda_agent.placer.route.freerouting import RouterConfig

REPO = Path(__file__).resolve().parents[3]
ISOLATOR = Path.home() / ".electronics_ai" / "bench_corpus" / "blind_u1" / "adum3165_usb_isolator" / "ADUMx165_USB_Isolator.kicad_pcb"


def _pairs(n: int) -> dict:
    return {"diff_pairs": [{"value": {"positive": f"/D{i}+", "negative": f"/D{i}-", "kind": "usb"}} for i in range(n)]}


class _Fakes:
    """Stand-ins for S6a, route_check and the read-back, recording what the chain asked for."""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.s6a_calls: list[dict] = []
        self.route_calls: list[dict] = []

    def s6a(self, board, intent, out_dir, **kw):
        self.s6a_calls.append({"board": Path(board), "pairs": len(intent.get("diff_pairs") or ()), **kw})
        out = Path(out_dir) / "s6a.kicad_pcb"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("s6a", encoding="utf-8")
        return {"applied": True, "s6a_board": str(out), "live_taps": [], "report": {}}

    def route_check(self, board, *, out_dir, **kw):
        self.route_calls.append({"board": Path(board), **kw})
        rb = Path(out_dir) / "routed.kicad_pcb"
        rb.parent.mkdir(parents=True, exist_ok=True)
        rb.write_text("routed", encoding="utf-8")
        return {"artifacts": {"routed_board": str(rb)},
                "metrics": {"router_stop": "pass_limit", "router_passes": 5, "deterministic": True}}

    def install(self, monkeypatch):
        monkeypatch.setattr(route_chain.s6a_mod, "apply_to_board", self.s6a)
        monkeypatch.setattr(route_chain, "route_check", self.route_check)
        monkeypatch.setattr(route_chain, "read_board", lambda _p, **_kw: object())


@pytest.mark.parametrize("n_pairs", [7, 10])
def test_chain_runs_s6a_regardless_of_pair_count(tmp_path, monkeypatch, n_pairs):
    fakes = _Fakes(tmp_path)
    fakes.install(monkeypatch)
    src = tmp_path / "b.kicad_pcb"
    src.write_text("pcb", encoding="utf-8")
    out = route_chain.route_chain(src, src=src, intent=_pairs(n_pairs), strategy=normalize_strategy(None),
                                  out_root=tmp_path / "run", board_name="b", router_timeout_s=600,
                                  router_config=RouterConfig(neck_width_um=0.0, max_passes=5), legend=None)
    assert out["error"] is None
    assert [c["pairs"] for c in fakes.s6a_calls] == [n_pairs]
    # route_check routes the S6a board, with the strategy's options and the pass budget
    assert fakes.route_calls[0]["board"].name == "s6a.kicad_pcb"
    assert fakes.route_calls[0]["config"].max_passes == 5
    stages = {s["stage"]: s for s in out["stages"]}
    assert stages["s6a"]["status"] == "ran" and stages["s6a"]["diff_pairs"] == n_pairs
    assert stages["s6b"]["status"] == "skipped" and "stackup_policy" in stages["s6b"]["reason"]
    assert stages["route_check"]["status"] == "ran" and stages["route_check"]["router_stop"] == "pass_limit"
    assert stages["silk_legend"]["status"] == "skipped"


def test_chain_records_why_a_stage_was_skipped_or_failed(tmp_path, monkeypatch):
    fakes = _Fakes(tmp_path)
    fakes.install(monkeypatch)
    src = tmp_path / "b.kicad_pcb"
    src.write_text("pcb", encoding="utf-8")
    out = route_chain.route_chain(src, src=src, intent=_pairs(2), strategy=normalize_strategy(None),
                                  out_root=tmp_path / "off", board_name="b", s6a=False)
    assert {s["stage"]: s["status"] for s in out["stages"]}["s6a"] == "skipped"
    assert fakes.route_calls[0]["board"] == src

    def boom(*_a, **_kw):
        raise route_chain.RouteCheckError("router exploded")

    monkeypatch.setattr(route_chain, "route_check", boom)
    out = route_chain.route_chain(src, src=src, intent=_pairs(2), strategy=normalize_strategy(None),
                                  out_root=tmp_path / "fail", board_name="b")
    assert out["result"] is None and "router exploded" in out["error"]
    assert out["stages"][-1] == {"stage": "route_check", "status": "failed", "reason": "router exploded"}


def _bench():
    spec = importlib.util.spec_from_file_location("bench_wave1", REPO / "scripts" / "bench_wave1.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_bench_has_no_private_route_chain_left():
    text = (REPO / "scripts" / "bench_wave1.py").read_text(encoding="utf-8")
    assert "<= 6" not in text  # the S6a pair cap
    assert "s6a_mod.apply_to_board" not in text and "route_check(" not in text
    assert "route_chain.route_chain(" in text and "route_chain.write_placed(" in text


def test_bench_settings_equal_the_product_defaults(tmp_path, monkeypatch):
    """The bench calls the chain with exactly the settings place_board uses by default on a KiCad
    board (default strategy, S6a on, legend cleaned inside route_check before the final DRC)."""
    bench = _bench()
    seen: dict = {}

    def capture(route_in, **kw):
        seen.update(kw)
        return {"result": None, "saved": None, "s6a_summary": None, "silk": {}, "error": "captured",
                "stages": [], "settings": {}, "s6b_state": {}}

    monkeypatch.setattr(bench.route_chain, "route_chain", capture)
    monkeypatch.setattr(bench, "read_board", lambda _p, **_kw: type("B", (), {"rules": {}, "footprints": []})())
    monkeypatch.setattr(bench, "_dru_rules", lambda _p: {})
    import eda_agent.placer.silkscreen as silk_mod

    monkeypatch.setattr(silk_mod, "build_config", lambda *_a, **_kw: {"density": "x"})
    src = tmp_path / "b.kicad_pcb"
    cfg = RouterConfig(neck_width_um=0.0, max_passes=5)
    bench._run_chain(src, src, _pairs(10), tmp_path / "run", 600, cfg)
    product = route_chain.chain_settings(normalize_strategy(None), s6a=True, eco_preserve=False, router_timeout_s=600,
                                         router_config=cfg, legend={"cfg": {}}, legend_in_route=True)
    got = route_chain.chain_settings(seen["strategy"], s6a=seen["s6a"], eco_preserve=seen.get("eco_preserve", False),
                                     router_timeout_s=seen["router_timeout_s"], router_config=seen["router_config"],
                                     legend=seen["legend"], legend_in_route=seen["legend_in_route"])
    assert got == product
    assert seen["include_fill"] is True


@pytest.mark.skipif(not ISOLATOR.is_file(), reason="ADuM3165 isolator corpus board not present")
def test_real_isolator_intent_has_ten_pairs_and_still_gets_s6a(tmp_path, monkeypatch):
    from eda_agent.placer.intent import infer
    from eda_agent.placer.io.kicad import read_board

    intent = infer.draft(read_board(ISOLATOR))
    pairs = {(d["value"]["positive"], d["value"]["negative"]) for d in intent["diff_pairs"]}
    assert len(pairs) >= 10 and ("/DD+", "/DD-") in pairs
    fakes = _Fakes(tmp_path)
    fakes.install(monkeypatch)
    out = route_chain.route_chain(ISOLATOR, src=ISOLATOR, intent=intent, strategy=normalize_strategy(None),
                                  out_root=tmp_path / "run", board_name="iso", legend=None)
    assert fakes.s6a_calls and fakes.s6a_calls[0]["pairs"] == len(intent["diff_pairs"])
    assert {s["stage"]: s["status"] for s in out["stages"]}["s6a"] == "ran"

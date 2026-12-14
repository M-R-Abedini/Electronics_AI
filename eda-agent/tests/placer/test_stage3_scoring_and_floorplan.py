# SPDX-License-Identifier: MIT
"""Stage 3 tests: electrical-first scoring, 1-to-1 Hungarian decaps, crystal protection,
rooms_reserve, real restarts=1..N, order-invariant side assignment, 2D packing sizing,
honest regularity/chain monotonicity, and real-copper buck_hot_loop.
"""

from __future__ import annotations

from eda_agent.placer.eval import lint, metrics, score
from eda_agent.placer.intent import model
from eda_agent.placer.ir import (
    Board,
    CopperLayer,
    Courtyard,
    Footprint,
    NetClass,
    Outline,
    Pad,
    Stackup,
)
from eda_agent.placer.place import decap, pipeline, problem, sizing


def _rect(x0: float, y0: float, x1: float, y1: float) -> list[tuple[float, float]]:
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


def _make_rect_fp(
    ref: str,
    x: float,
    y: float,
    w: float,
    h: float,
    pads: list[tuple[str, float, float, str]],
    *,
    side: str = "F",
    rotation: float = 0.0,
    value: str = "",
    lib_id: str | None = None,
) -> Footprint:
    layer = "F.Cu" if side == "F" else "B.Cu"
    hw, hh = 0.5 * w, 0.5 * h
    return Footprint(
        ref,
        value or ref,
        lib_id or f"Pkg_{ref}",
        x,
        y,
        rotation,
        side=side,
        courtyard=Courtyard("file", [_rect(-hw, -hh, hw, hh)]),
        pads=[
            Pad(num, net, (px, py), (0.5, 0.5), kind="smd", layers=(layer,))
            for num, px, py, net in pads
        ],
    )


def _base_board(fps: list[Footprint], size: tuple[float, float] = (50.0, 50.0)) -> Board:
    w, h = size
    return Board(
        name="stage3_board",
        outline=[Outline(outer=_rect(0.0, 0.0, w, h))],
        board_area_mm2=w * h,
        copper_layers=[
            CopperLayer("F.Cu", "F.Cu", 0, "signal"),
            CopperLayer("B.Cu", "B.Cu", 1, "signal"),
        ],
        footprints=fps,
        netclasses=[NetClass("Default", 0.15, 0.2, 0.5, 0.25)],
        rules={"courtyard_clearance": 0.25, "edge_clearance": 0.5, "min_track": 0.15, "min_clearance": 0.15},
        stackup=Stackup(source="file", board_thickness_mm=1.6),
    )


def test_hungarian_decap_preserved_across_problem_metrics_and_refine() -> None:
    """Two identical decaps on an IC with two distant VDD pins must stay 1-to-1 assigned in
    problem.assign_identical_decaps, metrics.critical_loops_intent, and decap.refine
    even when target['pins'] lists both pins (as infer.draft() emits).
    """
    u1 = _make_rect_fp(
        "U1", 25.0, 25.0, 12.0, 12.0,
        [("1", -5.0, 0.0, "+3V3"), ("2", 5.0, 0.0, "+3V3"), ("3", 0.0, -5.0, "GND"), ("4", 0.0, 5.0, "GND")],
    )
    # Place BOTH C1 and C2 right next to pin 1 (x=19) and 11 mm away from pin 2 (x=30)
    c1 = _make_rect_fp("C1", 18.0, 24.0, 1.6, 0.8, [("1", 0.0, 0.0, "+3V3"), ("2", 0.0, 0.5, "GND")], value="100nF", lib_id="C_0402")
    c2 = _make_rect_fp("C2", 18.0, 26.0, 1.6, 0.8, [("1", 0.0, 0.0, "+3V3"), ("2", 0.0, 0.5, "GND")], value="100nF", lib_id="C_0402")
    board = _base_board([u1, c1, c2])
    intent = {
        "parts": {
            "U1": {"role": model.claim("ic", "test", 0.95)},
            "C1": {
                "role": model.claim("decap", "test", 0.95),
                "target": model.claim({"ref": "U1", "net": "+3V3", "pins": ["1", "2"]}, "test", 0.95),
            },
            "C2": {
                "role": model.claim("decap", "test", 0.95),
                "target": model.claim({"ref": "U1", "net": "+3V3", "pins": ["1", "2"]}, "test", 0.95),
            },
        },
        "nets": {"+3V3": {"class": model.claim("POWER_RAIL", "test", 0.95)}},
    }

    assign = problem.assign_identical_decaps(board, intent)
    assert set(assign.keys()) == {"C1", "C2"}
    assert set(assign.values()) == {"1", "2"}, f"expected 1-to-1 pin assignment, got {assign}"

    resolved: dict[str, float] = {}
    loops = metrics.critical_loops_intent(board, intent, resolved_by_ref=resolved)
    # One cap is near pin 1 (~2.2 mm), the other MUST be scored against pin 2 (~12 mm), NOT both against pin 1!
    assert max(resolved.values()) > 9.0, f"expected 1-to-1 evaluation against pin 2, got {resolved}"
    assert loops["decap_pin_distance"]["max_mm"] > 9.0

    # decap.refine should relocate the cap assigned to pin 2 closer to pin 2
    refined, rep = decap.refine(board, intent, fixed={"U1"}, max_trials=160)
    resolved_after: dict[str, float] = {}
    metrics.critical_loops_intent(refined, intent, resolved_by_ref=resolved_after)
    assert max(resolved_after.values()) < max(resolved.values()) - 3.0, (
        f"decap.refine should pull the second cap to pin 2: before={resolved}, after={resolved_after}, rep={rep}"
    )


def test_floorplan_rank_prefers_electrical_integrity_over_cosmetic_score() -> None:
    """A candidate with blown-out decap_p90 (8.4 mm) or crystal (9.5 mm) must lose to an
    electrically sound candidate even if the worse candidate has higher raw placement_pro_score.
    """
    legal_info = {"strict_violations": 0, "illegal_after_s5": [], "s4_failed": []}
    audit = {"total": 10, "clear": 10}
    base_m = {
        "decap_p90_mm": 8.4,
        "all_decap_p90_mm": 8.4,
        "decap_median_mm": 2.1,
        "crystal_ic_max_mm": 4.0,
        "crystal_load_max_mm": 2.0,
        "sensitive_hpwl_mm": 80.0,
        "placement_pro_score": 86.3,
        "esd_max_mm": None,
        "pad_polarity_backwards": 0,
        "ic_fronts_blocked": 0,
        "via_gap_failed": 0,
        "hpwl_mm": 500.0,
        "pf_overflow": 0.0,
        "pf_rcost": 100.0,
        "crossings": 24,
    }
    good_decap_m = {
        **base_m,
        "decap_p90_mm": 5.5,
        "all_decap_p90_mm": 5.5,
        "placement_pro_score": 83.3,
        "crossings": 30,
    }
    r_bad = pipeline._floorplan_rank(legal_info, base_m, audit, baseline_metrics=base_m)
    r_good = pipeline._floorplan_rank(legal_info, good_decap_m, audit, baseline_metrics=base_m)
    assert r_good < r_bad, f"5.5 mm decap_p90 must beat 8.4 mm decap_p90: good={r_good} vs bad={r_bad}"

    bad_xtal_m = {**good_decap_m, "crystal_ic_max_mm": 10.5, "placement_pro_score": 90.0}
    r_bad_xtal = pipeline._floorplan_rank(legal_info, bad_xtal_m, audit, baseline_metrics=base_m)
    assert r_good < r_bad_xtal, f"4.0 mm crystal must beat 10.5 mm crystal: good={r_good} vs bad_xtal={r_bad_xtal}"


def test_assign_sides_order_invariant() -> None:
    """level2_passives_back must produce identical side assignments regardless of footprint ordering."""
    u1 = _make_rect_fp("U1", 10.0, 10.0, 8.0, 8.0, [("1", 0.0, 0.0, "+3V3"), ("2", 1.0, 0.0, "GND")])
    c1 = _make_rect_fp("C1", 20.0, 10.0, 1.6, 0.8, [("1", 0.0, 0.0, "+3V3"), ("2", 0.5, 0.0, "GND")], value="100nF")
    c2 = _make_rect_fp("C2", 22.0, 10.0, 1.6, 0.8, [("1", 0.0, 0.0, "+3V3"), ("2", 0.5, 0.0, "GND")], value="100nF")
    r1 = _make_rect_fp("R1", 24.0, 10.0, 1.6, 0.8, [("1", 0.0, 0.0, "+3V3"), ("2", 0.5, 0.0, "SIG1")], value="10k")
    r2 = _make_rect_fp("R2", 26.0, 10.0, 1.6, 0.8, [("1", 0.0, 0.0, "SIG1"), ("2", 0.5, 0.0, "GND")], value="10k")

    b_fwd = _base_board([u1, c1, c2, r1, r2], size=(12.0, 12.0))
    b_rev = _base_board(list(reversed([u1, c1, c2, r1, r2])), size=(12.0, 12.0))
    fixed = {"U1"}
    sides_fwd = problem.assign_sides(b_fwd, "level2_passives_back", fixed)
    sides_rev = problem.assign_sides(b_rev, "level2_passives_back", fixed)
    assert sides_fwd == sides_rev, f"side assignment must be order-invariant: fwd={sides_fwd} vs rev={sides_rev}"


def test_sizing_recommend_guarantees_2d_packability() -> None:
    """Two 10x10 mm parts on one side at aspect=1.0 must expand past 19.5x19.5 mm until 2D packable."""
    parts = [
        sizing.PartBox(w=10.0, h=10.0, area=100.0, side="F"),
        sizing.PartBox(w=10.0, h=10.0, area=100.0, side="F"),
    ]
    rec = sizing.recommend(parts, aspect=1.0)
    assert rec["available"] is True
    assert rec["packing_verified"] is True
    assert rec["packing_adjusted"] is True
    w, h = rec["recommended_size_mm"]
    # Inner usable dimension after 2*EDGE_BAND_MM (5.0 mm) must fit 10 + 0.25 + 10 = 20.25 mm
    assert max(w, h) >= 25.0, f"two 10x10 mm parts cannot fit inside {w}x{h} mm"


def test_regularity_spacing_uniformity_and_chain_overshoot() -> None:
    """Irregular spacing in an aligned passive row must score lower than uniform spacing,
    and a chain intermediate that overshoots the endpoint must lose monotonicity credit.
    """
    # Uniform row: x = 10, 15, 20, 25 (gaps = 5, 5, 5)
    b_unif = _base_board([
        _make_rect_fp(f"R{i}", 10.0 + 5.0 * i, 20.0, 1.6, 0.8, [("1", 0.0, 0.0, f"N{i}")], lib_id="R_0603")
        for i in range(1, 5)
    ])
    # Irregular row: x = 10, 12, 14, 30 (gaps = 2, 2, 16)
    xs_irreg = [10.0, 12.0, 14.0, 30.0]
    b_irreg = _base_board([
        _make_rect_fp(f"R{i}", x, 20.0, 1.6, 0.8, [("1", 0.0, 0.0, f"N{i}")], lib_id="R_0603")
        for i, x in enumerate(xs_irreg, 1)
    ])
    reg_u = metrics.regularity(b_unif)
    reg_i = metrics.regularity(b_irreg)
    assert reg_u["spacing_uniformity"] == 1.0
    assert reg_i["spacing_uniformity"] < 0.7, f"irregular gaps must penalize spacing_uniformity: {reg_i}"

    # Chain monotonicity: A(10,20) -> B(40,20) -> C(20,20) where B overshoots C by 20 mm!
    b_over = _base_board([
        _make_rect_fp("J1", 10.0, 20.0, 2.0, 2.0, [("1", 0.0, 0.0, "N1")]),
        _make_rect_fp("R1", 40.0, 20.0, 1.6, 0.8, [("1", 0.0, 0.0, "N1"), ("2", 0.5, 0.0, "N2")]),
        _make_rect_fp("U1", 20.0, 20.0, 4.0, 4.0, [("1", 0.0, 0.0, "N2")]),
    ])
    intent_chain = {"chains": [model.claim({"refs": ["J1", "R1", "U1"], "kind": "signal"}, "test", 0.95)]}
    mono_over = score._chain_monotonicity_score(b_over, intent_chain)
    assert mono_over is not None and mono_over < 75.0, f"overshoot chain must not score 100: {mono_over}"


def test_restarts_parameter_runs_requested_seed_count(monkeypatch) -> None:
    """restarts=4 must invoke distinct seeds s1..s4 rather than capping at restarts=2."""
    u1 = _make_rect_fp("U1", 20.0, 20.0, 4.0, 4.0, [("1", -1.0, 0.0, "+3V3"), ("2", 1.0, 0.0, "GND")])
    c1 = _make_rect_fp("C1", 26.0, 20.0, 1.6, 0.8, [("1", 0.0, 0.0, "+3V3"), ("2", 0.5, 0.0, "GND")], value="100nF")
    board = _base_board([u1, c1], size=(40.0, 40.0))
    seen_seeds: set[int] = set()

    def fake_solve(b, *, side_policy="keep", mode="analytical", seed=0, intent=None,
                   floorplan=False, reserve=False, rigid_blocks=False, **kwargs):
        seen_seeds.add(int(seed))
        info = {
            "fixed": ["U1"],
            "strict_violations": 0,
            "illegal_after_s5": [],
            "s4_failed": [],
            "seconds_s0_s5": 0.01,
            "mode": mode,
            "side_policy": side_policy,
            "seed": seed,
            "floorplan": floorplan,
            "reserve": reserve,
            "rigid_macros": {},
        }
        return b.copy(), info

    monkeypatch.setattr(pipeline, "_solve", fake_solve)
    intent = {"parts": {"U1": {"role": model.claim("ic", "test", 0.95)}}}
    _placed, info = pipeline.solve(board, intent=intent, floorplan=True, restarts=4, parallel=False, seed=0)
    assert seen_seeds == {0, 17, 34, 51}, f"restarts=4 must run 4 distinct seeds, got {seen_seeds}"
    assert "baseline_s4" in info["floorplan"]["comparisons"]


def test_buck_hot_loop_includes_catch_diode_and_routed_copper() -> None:
    """Rule 6 buck_hot_loop must incorporate discrete catch-diode pads and detouring copper tracks."""
    u1 = _make_rect_fp("U1", 10.0, 10.0, 3.0, 3.0, [("1", -1.0, 0.0, "VIN"), ("2", 1.0, 0.0, "SW"), ("3", 0.0, 1.0, "GND")])
    c1 = _make_rect_fp("C1", 10.0, 14.0, 1.6, 0.8, [("1", -0.5, 0.0, "VIN"), ("2", 0.5, 0.0, "GND")])
    d1 = _make_rect_fp("D1", 20.0, 10.0, 2.0, 1.0, [("1", -0.5, 0.0, "SW"), ("2", 0.5, 0.0, "GND")])
    board = _base_board([u1, c1, d1], size=(50.0, 50.0))
    # Route SW with a wide detour out to y=30 so real copper loop area balloons well past pad-only hull
    board.routing = {
        "tracks": [
            {"net": "VIN", "layer": "F.Cu", "width": 0.5, "points": [(9.5, 14.0), (9.0, 10.0)]},
            {"net": "SW", "layer": "F.Cu", "width": 0.5, "points": [(11.0, 10.0), (15.0, 30.0), (19.5, 10.0)]},
        ],
        "vias": [],
        "zones": [],
    }
    intent = {
        "parts": {
            "U1": {"role": model.claim("converter_ic", "test", 0.95)},
            "C1": {
                "role": model.claim("regulator_input_cap", "test", 0.95),
                "target": model.claim({"ref": "U1", "net": "VIN"}, "test", 0.95),
            },
        },
        "nets": {"SW": {"class": model.claim("SW_NODE", "test", 0.95)}},
    }
    res = lint.audit(board, intent)
    hl = res["checks"]["buck_hot_loop"]
    assert len(hl) == 1
    assert hl[0]["low_side_parts"] == ["D1"]
    assert hl[0]["copper_traced"] is True
    # Detour to (15, 30) gives triangle area ~ 0.5 * 10 * 20 = 100+ mm^2 (vs ~25 mm^2 pads-only)
    assert hl[0]["area_mm2"] > 90.0

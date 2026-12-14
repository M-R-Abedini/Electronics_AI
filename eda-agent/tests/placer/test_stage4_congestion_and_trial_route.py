# SPDX-License-Identifier: MIT
"""Stage 4 tests: hard-keepout Rust PathFinder, keepout & locked-copper congestion rasterization,
interface-first trial_rank_key, electrical_cure in _compare_floorplans, and MCP strategy exposure.
"""

from __future__ import annotations

import placer_core
from eda_agent.placer import mcp as placer_mcp
from eda_agent.placer.eval import congestion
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
from eda_agent.placer.place import pipeline


def _rect(x0: float, y0: float, x1: float, y1: float) -> list[tuple[float, float]]:
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


def _make_board(
    *,
    rule_areas: list[dict] | None = None,
    tracks: list[dict] | None = None,
) -> Board:
    u1 = Footprint(
        "U1", "IC1", "Pkg:SOIC", 5.0, 15.0, 0.0, side="F",
        courtyard=Courtyard("file", [_rect(-2.0, -2.0, 2.0, 2.0)]),
        pads=[Pad("1", "SIG1", (0.0, 0.0), (0.6, 0.6), kind="smd", layers=("F.Cu",))],
    )
    u2 = Footprint(
        "U2", "IC2", "Pkg:SOIC", 35.0, 15.0, 0.0, side="F",
        courtyard=Courtyard("file", [_rect(-2.0, -2.0, 2.0, 2.0)]),
        pads=[Pad("1", "SIG1", (0.0, 0.0), (0.6, 0.6), kind="smd", layers=("F.Cu",))],
    )
    return Board(
        name="stage4_keepout_board",
        outline=[Outline(outer=_rect(0.0, 0.0, 40.0, 30.0))],
        board_area_mm2=1200.0,
        copper_layers=[
            CopperLayer("F.Cu", "F.Cu", 0, "signal"),
            CopperLayer("B.Cu", "B.Cu", 1, "signal"),
        ],
        footprints=[u1, u2],
        netclasses=[NetClass("Default", 0.15, 0.2, 0.5, 0.25)],
        rules={"min_clearance": 0.15, "min_track_width": 0.15},
        routing={"tracks": tracks or [], "vias": []},
        rule_areas=rule_areas or [],
        stackup=Stackup(source="file", board_thickness_mm=1.6),
    )


def test_rust_pathfinder_zero_capacity_is_physically_impassable() -> None:
    """Zero edge capacity in Rust PathFinder must report 0 routed and 1 unrouted connection."""
    nx, ny = 5, 5
    cap_h = [0.0] * ((nx - 1) * ny)
    cap_v = [0.0] * (nx * (ny - 1))
    raw = placer_core.pathfinder_estimate(nx, ny, cap_h, cap_v, [[(0, 2), (4, 2)]], iterations=4)
    assert raw["routed_connections"] == 0
    assert raw["unrouted_connections"] == 1
    assert raw["congestion_score"] < 100.0


def test_congestion_estimate_enforces_full_width_track_keepout_and_partial_layer_keepout() -> None:
    """A full-width track keepout across all signal layers must block routing (unrouted >= 1
    and higher routability_cost); a single-layer keepout reduces capacity while staying routable.
    """
    b_open = _make_board()
    est_open = congestion.estimate(b_open)
    assert est_open["available"] is True
    assert est_open["unrouted_connections"] == 0
    assert est_open["routed_connections"] == 1

    # Full-width keepout wall from y=0..30 across x=18..22 on both F.Cu and B.Cu
    wall_all = [{
        "uuid": "ko-all",
        "layers": ["F.Cu", "B.Cu"],
        "keepout": {"tracks": True, "vias": True},
        "polygons": [_rect(18.0, 0.0, 22.0, 30.0)],
    }]
    b_blocked = _make_board(rule_areas=wall_all)
    est_blocked = congestion.estimate(b_blocked)
    assert est_blocked["unrouted_connections"] == 1
    assert est_blocked["routed_connections"] == 0
    assert est_blocked["routability_cost"] > est_open["routability_cost"] + 10.0

    # Same wall on F.Cu ONLY: B.Cu remains routable, but energy increases due to halved capacity
    wall_one = [{
        "uuid": "ko-fcu",
        "layers": ["F.Cu"],
        "keepout": {"tracks": True, "vias": False},
        "polygons": [_rect(18.0, 0.0, 22.0, 30.0)],
    }]
    b_half = _make_board(rule_areas=wall_one)
    est_half = congestion.estimate(b_half)
    assert est_half["unrouted_connections"] == 0
    assert est_half["routed_connections"] == 1
    assert est_half["congestion_energy"] > est_open["congestion_energy"]


def test_congestion_estimate_accounts_for_locked_copper_tracks() -> None:
    """Locked wide tracks crossing the routing corridor must increase congestion energy."""
    b_open = _make_board()
    est_open = congestion.estimate(b_open)
    locked_tracks = [
        {"net": "BUS_LOCKED", "layer": "F.Cu", "width": 1.5, "locked": True, "points": [(10.0, 15.0), (30.0, 15.0)]},
        {"net": "BUS_LOCKED2", "layer": "B.Cu", "width": 1.5, "locked": True, "points": [(10.0, 15.0), (30.0, 15.0)]},
    ]
    b_locked = _make_board(tracks=locked_tracks)
    est_locked = congestion.estimate(b_locked)
    assert est_locked["congestion_energy"] > est_open["congestion_energy"]


def test_trial_rank_key_prioritizes_closed_diff_pairs_domains_and_lint_over_coverage() -> None:
    """Candidate B (98% coverage, all diff-pairs closed) must strictly beat Candidate A
    (99% coverage, 1 open diff-pair).
    """
    heur = (0, 0, 0)
    cand_a = {
        "error": None,
        "sanitize_via_wipeout": False,
        "isolation_breaches": 0,
        "drc_router_caused": 0,
        "drc_new_non_routing": 0,
        "pairs_open": 1,
        "domains_open_total": 0,
        "lint_critical": 0,
        "coverage": 0.99,
        "lint_raw_score": 90.0,
    }
    cand_b = {
        **cand_a,
        "pairs_open": 0,
        "coverage": 0.98,
    }
    assert pipeline.trial_rank_key(cand_b, heur) < pipeline.trial_rank_key(cand_a, heur)

    cand_open_dom = {**cand_b, "domains_open_total": 1, "coverage": 0.995}
    assert pipeline.trial_rank_key(cand_b, heur) < pipeline.trial_rank_key(cand_open_dom, heur)

    cand_crit_lint = {**cand_b, "lint_critical": 1, "coverage": 0.995}
    assert pipeline.trial_rank_key(cand_b, heur) < pipeline.trial_rank_key(cand_crit_lint, heur)

    # Early exit must refuse if a diff-pair is open or critical lint exists
    assert pipeline.trial_is_clean_early_exit({**cand_b, "unrouted": 0}) is True
    assert pipeline.trial_is_clean_early_exit({**cand_a, "unrouted": 0}) is False
    assert pipeline.trial_is_clean_early_exit({**cand_crit_lint, "unrouted": 0}) is False


def test_compare_floorplans_electrical_cure_does_not_veto_huge_crystal_fix(monkeypatch) -> None:
    """When baseline has a broken 17.5 mm crystal and trial cures it to 6.6 mm with 2.92 mm decap p90,
    _compare_floorplans must accept the trial rather than vetoing over +0.07 mm decap delta or +8.9% rc.
    """
    legal = {"strict_violations": 0, "illegal_after_s5": [], "s4_failed": []}
    base_m = {
        "crossings": 87,
        "decap_p90_mm": 2.85,
        "resolved_decaps": 10,
        "all_decap_p90_mm": 2.85,
        "decap_max_mm": 4.71,
        "decap_median_mm": 1.67,
        "crystal_ic_max_mm": 17.51,
        "crystal_ic_median_mm": 8.29,
        "crystal_load_max_mm": 4.17,
        "sensitive_hpwl_mm": None,
        "pin_affinity_max_mm": None,
        "regularity_score": 80.0,
        "placement_pro_score": 78.0,
        "esd_max_mm": None,
        "pad_polarity_backwards": 0,
        "ic_fronts_blocked": 5,
        "via_gap_failed": 0,
        "hpwl_mm": 988.0,
        "pf_overflow": 0.28,
        "pf_rcost": 230.16,
    }
    trial_m = {
        **base_m,
        "crossings": 105,
        "decap_p90_mm": 2.925,
        "all_decap_p90_mm": 2.925,
        "crystal_ic_max_mm": 6.607,
        "crystal_load_max_mm": 3.068,
        "pf_rcost": 250.71,
    }
    monkeypatch.setattr(pipeline, "_floorplan_metrics", lambda _b, _i: trial_m)
    cmp = pipeline._compare_floorplans(None, legal, None, legal, {}, base_metrics=base_m)
    assert cmp["use_baseline"] is False, f"electrical cure should be accepted, got {cmp}"


def test_mcp_place_board_exposes_trial_route_select_and_floorplan_rooms() -> None:
    """MCP place_board strategy schema must expose trial_route_select and floorplan_rooms."""
    tools = placer_mcp.PlacerService.list_tools()
    assert len(tools) == 11
    pb_tool = next(t for t in tools if t["name"] == "place_board")
    strat_props = pb_tool["inputSchema"]["properties"]["strategy"]["properties"]
    assert strat_props["trial_route_select"]["enum"] == ["auto", "off"]
    assert strat_props["floorplan_rooms"]["enum"] == ["auto", "on", "off"]
    # Verify normalize_strategy accepts both cleanly
    norm = pipeline.normalize_strategy({"trial_route_select": "auto", "floorplan_rooms": "on"})
    assert norm["trial_route_select"] == "auto"
    assert norm["floorplan_rooms"] == "on"


def test_floorplan_rank_penalizes_physically_unrouted_keepout_stranding() -> None:
    """A candidate with pf_unrouted=0 must strictly beat one with stranded nets across a keepout."""
    legal = {"strict_violations": 0, "illegal_after_s5": [], "s4_failed": []}
    audit = {"total": 10, "clear": 10}
    base_m = {
        "decap_p90_mm": 3.0,
        "all_decap_p90_mm": 3.0,
        "decap_median_mm": 2.0,
        "crystal_ic_max_mm": None,
        "crystal_load_max_mm": None,
        "sensitive_hpwl_mm": None,
        "placement_pro_score": 82.0,
        "esd_max_mm": None,
        "pad_polarity_backwards": 0,
        "ic_fronts_blocked": 0,
        "via_gap_failed": 0,
        "hpwl_mm": 400.0,
        "pf_overflow": 0.0,
        "pf_unrouted": 0,
        "pf_rcost": 80.0,
        "crossings": 20,
    }
    stranded_m = {**base_m, "pf_unrouted": 3, "placement_pro_score": 95.0, "crossings": 5}
    r_ok = pipeline._floorplan_rank(legal, base_m, audit, baseline_metrics=base_m)
    r_bad = pipeline._floorplan_rank(legal, stranded_m, audit, baseline_metrics=base_m)
    assert r_ok < r_bad, f"pf_unrouted=0 must beat pf_unrouted=3: ok={r_ok} vs bad={r_bad}"

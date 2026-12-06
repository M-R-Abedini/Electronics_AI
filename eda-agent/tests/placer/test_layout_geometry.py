# SPDX-License-Identifier: MIT
"""Phase 0 measurement layer: edge/compactness metrics, rank statistics, greenfield fixture."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
from eda_agent.placer.eval.layout_geometry import (
    layout_geometry,
    paired_agreement,
    spearman,
)

REPO = Path(__file__).resolve().parents[3]
PLAN = REPO / "docs" / "benchmarks" / "greenfield_40p" / "plan.json"


def _kicad_ready() -> bool:
    try:
        from eda_agent.placer.toolchain import kicad

        kicad()
        return True
    except Exception:  # noqa: BLE001
        return False


needs_kicad = pytest.mark.skipif(not _kicad_ready(), reason="KiCad 10 toolchain not available")


def test_spearman_matches_known_values_and_handles_ties_and_gaps():
    assert spearman([1, 2, 3, 4], [10, 20, 30, 40])["r"] == pytest.approx(1.0)
    assert spearman([1, 2, 3, 4], [40, 30, 20, 10])["r"] == pytest.approx(-1.0)
    assert spearman([1, 2, 3, 4], [10, 20, 15, 40])["r"] == pytest.approx(0.8)
    assert spearman([1, 1, 1], [1, 2, 3])["r"] is None  # no variance
    assert spearman([1, None, 3, 4], [1, 2, None, 4]) == {"n": 2, "r": None}  # pairs dropped, too few


def test_paired_agreement_counts_only_decided_pairs():
    rows = [(2, 1, 0.5, 0.4), (2, 1, 0.4, 0.5), (1, 1, 0.3, 0.2), (3, 1, None, 0.2)]
    assert paired_agreement(rows) == {"n": 2, "agree": 1, "disagree": 1, "agreement": 0.5}
    assert paired_agreement([])["agreement"] is None


def test_greenfield_plan_is_a_closed_netlist():
    plan = json.loads(PLAN.read_text(encoding="utf-8"))
    refs = {p["refdes"] for p in plan["parts"]}
    assert len(refs) == len(plan["parts"]) >= 40
    for net in plan["nets"]:
        assert len(net["pins"]) >= 2, net["name"]
        assert {p["refdes"] for p in net["pins"]} <= refs, net["name"]


@needs_kicad
def test_greenfield_board_outline_is_sized_from_its_parts(tmp_path):
    """Phase 0 recorded a 162 x 122 mm outline from a 20.32 mm placeholder grid; Phase 1 sizes it from the parts."""
    spec = importlib.util.spec_from_file_location("bench_wave1", REPO / "scripts" / "bench_wave1.py")
    bench = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bench)
    from eda_agent.placer.eval.metrics import board_utilization
    from eda_agent.placer.io.kicad import read_board

    a = bench._build_greenfield(PLAN, tmp_path / "a" / "gf.kicad_pcb")
    b = bench._build_greenfield(PLAN, tmp_path / "b" / "gf.kicad_pcb")
    assert a.read_bytes() == b.read_bytes()  # deterministic fixture
    board = read_board(a)
    assert len(board.footprints) == 42
    assert "eda:BOX" not in a.read_text(encoding="utf-8")
    util = board_utilization(board)
    # Was ~162 x 122 mm with ~3 % used; now the recommended size (sizing.py) with every part inside.
    from eda_agent.placer.eval import legality
    from eda_agent.placer.place.sizing import recommend_board_size

    assert util["board_size_mm"][0] < 50 and util["max_side_utilization"] > 0.3, util
    assert recommend_board_size(board)["status"] == "optimal"
    assert not [f for f in legality.check(board, fixed=set()) if not f.fixed]
    geo = layout_geometry(board)
    assert geo["available"] and geo["movable"] > 0 and geo["ics"] >= 2
    for key in ("ic_edge_courtyard_min_mm", "ic_edge_center_med_mm", "movable_near_edge_3mm_pct",
                "outer_quarter_pct", "hull_over_board", "nn_median_mm", "side_utilization"):
        assert geo[key] is not None, key

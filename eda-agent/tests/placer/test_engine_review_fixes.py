# SPDX-License-Identifier: MIT
"""Regression tests for the PR #81 engine review: S6b write chain, verified sheet centering,
merged per-net layer rules, router provenance and strategy propagation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from eda_agent.placer import corpus, quality
from eda_agent.placer.apply import ApplyError, apply_run, list_applies, revert_apply
from eda_agent.placer.intent import model
from eda_agent.placer.ir import Board, CopperLayer
from eda_agent.placer.route import dsn
from eda_agent.placer.toolchain import sha256_file

_PICO = next((e.path for e in corpus.CORPUS if e.name == "pico_evb"), None)
needs_kicad_board = pytest.mark.skipif(
    _PICO is None or not _PICO.is_file(),
    reason="pico_evb corpus board unavailable (set ELECTRONICS_AI_KICAD to the KiCad install root)",
)


# --------------------------------------------------------------------------------------------
# Layer rules: constraints merge instead of the first writer winning
# --------------------------------------------------------------------------------------------
_DSN_HV_OUTER = (
    "(pcb t\n  (resolution um 10)\n  (unit um)\n"
    "  (structure (layer F.Cu (type signal)) (layer In1.Cu (type power)) (layer In2.Cu (type power))"
    " (layer B.Cu (type signal)))\n"
    "  (network\n"
    "    (net SIG1 (pins U1-1 J1-1))\n"
    "    (net GND (pins U1-2 J2-1))\n"
    "    (class kicad_default GND\n"
    "      (circuit (use_via via0))\n"
    "      (rule (width 200) (clearance 200))\n"
    "    )\n"
    "    (class kicad_default__outer SIG1\n"
    "      (circuit (use_via via0)\n        (use_layer F.Cu B.Cu)\n      )\n"
    "      (rule (width 200) (clearance 200))\n"
    "    )\n"
    "  )\n  (wiring)\n)\n"
)


def _class_body(text: str, member: str) -> str:
    for chunk in text.split("(class ")[1:]:
        if member in chunk.split("(", 1)[0].split()[1:]:
            return chunk
    raise AssertionError(f"no class holds {member}")


def test_layer_rule_intersects_an_earlier_engine_restriction_and_raises_width():
    out, applied = dsn._apply_class_net_constraints(
        _DSN_HV_OUTER, {"SIG1"}, suffix="nlr_0", use_layers=["F.Cu"], min_width_val=350.0,
        on_layer_conflict="override", conflicts=(conflicts := []))
    assert applied == ["SIG1"]
    assert conflicts == []
    body = _class_body(out, "SIG1")
    assert "(use_layer F.Cu)" in body and "B.Cu)" not in body.split("(rule")[0]
    assert "(width 350)" in body


def test_layer_rule_disjoint_from_engine_restriction_overrides_and_is_reported():
    out, applied = dsn._apply_class_net_constraints(
        _DSN_HV_OUTER, {"SIG1"}, suffix="nlr_0", use_layers=["In1.Cu"],
        on_layer_conflict="override", conflicts=(conflicts := []))
    assert applied == ["SIG1"]
    assert conflicts and conflicts[0]["resolution"] == "override"
    assert "(use_layer In1.Cu)" in _class_body(out, "SIG1")


def test_engine_pass_conflict_keeps_existing_layers_and_never_reports_applied():
    out, applied = dsn._apply_class_net_constraints(
        _DSN_HV_OUTER, {"SIG1"}, suffix="gnd_adj", use_layers=["In1.Cu"], min_width_val=350.0,
        conflicts=(conflicts := []))
    assert applied == []
    assert conflicts[0]["resolution"] == "kept_existing"
    assert "(use_layer F.Cu B.Cu)" in _class_body(out, "SIG1")


def test_already_satisfied_layer_rule_counts_as_applied():
    _out, applied = dsn._apply_class_net_constraints(
        _DSN_HV_OUTER, {"SIG1"}, suffix="nlr_0", use_layers=["F.Cu", "B.Cu"])
    assert applied == ["SIG1"]


def test_saved_copper_check_flags_tracks_off_allowed_layers_and_too_narrow():
    from eda_agent.placer.route.check import net_layer_rule_violations

    board = Board(name="t", footprints=[], copper_layers=[CopperLayer("F.Cu", "F.Cu", 0, "signal"),
                                           CopperLayer("B.Cu", "B.Cu", 1, "signal")])
    board.routing = {"tracks": [
        {"net": "SIG1", "layer": "F.Cu", "width": 0.4, "points": [[0, 0], [1, 0]]},
        {"net": "SIG1", "layer": "B.Cu", "width": 0.2, "points": [[1, 0], [2, 0]]},
        {"net": "GND", "layer": "B.Cu", "width": 0.2, "points": [[0, 1], [2, 1]]},
    ], "vias": []}
    intent = {"net_layer_rules": [model.claim({"net": "SIG1", "allowed_layers": ["F.Cu"], "min_width_mm": 0.35},
                                              "user", 1.0, confirmed=True)]}
    rows = net_layer_rule_violations(board, intent)
    assert rows == [{"net": "SIG1", "tracks_off_allowed_layers": 1, "tracks_below_min_width": 1,
                     "allowed_layers": ["F.Cu"], "min_width_mm": 0.35}]
    assert net_layer_rule_violations(board, {}) == []


# --------------------------------------------------------------------------------------------
# Strategy: what is recorded is what runs
# --------------------------------------------------------------------------------------------
def test_parallel_floorplan_worker_receives_strategy_weights(monkeypatch):
    from eda_agent.placer.place import pipeline

    seen = {}

    class _B:
        def copy(self):
            return self

    def fake_solve(board, **kwargs):
        seen.update(kwargs)
        return board, {}

    monkeypatch.setattr(pipeline, "_solve", fake_solve)
    budget = {"budget_divisor": 2, "w_reg": 4.5, "w_cross_override": 9.0, "soft_overlap_phase": False}
    pipeline._run_floorplan_candidate(("blocks", _B(), "expert", "best", 0, {}, True, False, False, budget))
    assert {k: seen[k] for k in budget} == budget


def test_compact_outline_is_refused_instead_of_recorded_as_a_no_op():
    from eda_agent.placer.place import pipeline

    with pytest.raises(ValueError, match="compact_outline"):
        pipeline.normalize_strategy({"compact_outline": True})
    assert pipeline.normalize_strategy({"compact_outline": False})["compact_outline"] is False


# --------------------------------------------------------------------------------------------
# zone_changes: authorized additions only
# --------------------------------------------------------------------------------------------
def _zone(uuid, name, net="GND", layers=("B.Cu",)):
    return {"uuid": uuid, "name": name, "net": net, "layers": list(layers), "priority": 0,
            "outline": [[(0, 0), (10, 0), (10, 10), (0, 10)]]}


def test_authorized_new_zone_is_excused_only_while_unchanged():
    basis = Board(name="a", footprints=[])
    saved = Board(name="b", footprints=[], zones=[_zone("z1", "eai_s6b_gnd_bot")])
    auth = quality.zone_definitions(saved, ["z1"])
    assert quality.zone_changes(basis, saved) == ["z1"]
    assert quality.zone_changes(basis, saved, authorized_new_zones=auth) == []
    edited = Board(name="c", footprints=[], zones=[_zone("z1", "eai_s6b_gnd_bot", net="VCC")])
    assert quality.zone_changes(basis, edited, authorized_new_zones=auth) == ["z1"]


# --------------------------------------------------------------------------------------------
# apply: centering happens on a staged copy, before the destination is touched
# --------------------------------------------------------------------------------------------
def _fake_run(tmp_path: Path) -> tuple[Path, Path]:
    src = tmp_path / "project" / "demo.kicad_pcb"
    src.parent.mkdir(parents=True)
    src.write_text("(kicad_pcb (original))\n", encoding="utf-8")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    placed = run_dir / "demo.placed.kicad_pcb"
    placed.write_text("(kicad_pcb (placed))\n", encoding="utf-8")
    (run_dir / "run_report.json").write_text(json.dumps({
        "kind": "place_board", "passed": True, "gates": [],
        "inputs": {"board": {"path": str(src), "sha256": sha256_file(src)}},
        "artifacts": {"run_dir": str(run_dir), "placed_board": str(placed)}}), encoding="utf-8")
    return src, run_dir


@pytest.mark.parametrize("failure", ["raises", "unverified"])
def test_in_place_apply_leaves_target_untouched_when_centering_fails(tmp_path, monkeypatch, failure):
    from eda_agent.placer import centering

    src, run_dir = _fake_run(tmp_path)
    before = sha256_file(src)

    def fake_center(a, b, work):
        if failure == "raises":
            raise RuntimeError("kicad-cli drc failed")
        Path(b).parent.mkdir(parents=True, exist_ok=True)
        Path(b).write_text("(kicad_pcb (moved badly))\n", encoding="utf-8")
        return {"verified": False, "reasons": ["DRC errors rose from 0 to 3"], "shift_mm": [1.0, 0.0]}

    monkeypatch.setattr(centering, "center_verified", fake_center)
    with pytest.raises(ApplyError, match="target untouched"):
        apply_run(run_dir, history_dir=tmp_path / "hist", in_place=True, center_on_sheet=True)
    assert sha256_file(src) == before
    assert list_applies(tmp_path / "hist") == []


def test_in_place_centered_apply_publishes_the_verified_copy_and_reverts_exactly(tmp_path, monkeypatch):
    from eda_agent.placer import centering

    src, run_dir = _fake_run(tmp_path)
    before = sha256_file(src)

    def fake_center(a, b, work):
        Path(b).parent.mkdir(parents=True, exist_ok=True)
        Path(b).write_text("(kicad_pcb (placed centered))\n", encoding="utf-8")
        return {"verified": True, "reasons": [], "shift_mm": [10.0, 5.0]}

    monkeypatch.setattr(centering, "center_verified", fake_center)
    m = apply_run(run_dir, history_dir=tmp_path / "hist", in_place=True, center_on_sheet=True)
    assert m["state"] == "applied"
    assert "(placed centered)" in src.read_text(encoding="utf-8")
    assert sha256_file(src) == m["after_sha256"]
    assert m["sheet_centering"]["verified"] is True
    rev = revert_apply(m["apply_id"], history_dir=tmp_path / "hist")
    assert rev["restored_sha256"] == before == sha256_file(src)


def test_failed_publication_marks_the_pending_manifest_rolled_back(tmp_path, monkeypatch):
    from eda_agent.placer import apply as apply_module

    src, run_dir = _fake_run(tmp_path)
    before = sha256_file(src)
    real = apply_module._atomic_copy

    def failing(a, b, **kw):
        if Path(b).resolve() == src.resolve() and "backup" not in str(a):
            raise OSError("disk full")
        return real(a, b, **kw)

    monkeypatch.setattr(apply_module, "_atomic_copy", failing)
    with pytest.raises(OSError):
        apply_run(run_dir, history_dir=tmp_path / "hist", in_place=True)
    assert sha256_file(src) == before
    rows = list_applies(tmp_path / "hist")
    assert len(rows) == 1 and rows[0]["state"] == "rolled_back" and rows[0]["reverted"] is True


# --------------------------------------------------------------------------------------------
# Real KiCad: S6b planes and keepouts are written and read back; centering is a proven translation
# --------------------------------------------------------------------------------------------
@needs_kicad_board
def test_s6b_writes_planes_and_hole_keepouts_that_read_back(tmp_path):
    from eda_agent.placer.io.kicad import read_board
    from eda_agent.placer.route import s6b

    src = tmp_path / "pico_evb.kicad_pcb"
    src.write_bytes(_PICO.read_bytes())
    for suffix in (".kicad_pro", ".kicad_dru"):
        if _PICO.with_suffix(suffix).is_file():
            src.with_suffix(suffix).write_bytes(_PICO.with_suffix(suffix).read_bytes())
    original_sha = sha256_file(src)

    out, state = s6b.stage_planes(src, tmp_path / "s6b", None)
    assert sha256_file(src) == original_sha  # P8
    assert out != src and state["applied"] and state["zones_added"] == 1 and state["keepouts_added"] == 6

    saved = read_board(out)
    planes = [z for z in saved.zones if z["name"] == "eai_s6b_gnd_bot"]
    assert len(planes) == 1 and planes[0]["net"] == "GND" and not planes[0].get("locked")
    holes = [r for r in saved.rule_areas if r["name"].startswith("eai_s6b_hole_")]
    assert len(holes) == 6 and all(r["keepout"]["zones"] for r in holes)

    basis = read_board(src)
    assert quality.zone_changes(basis, saved)  # unauthorized additions are flagged
    assert quality.zone_changes(basis, saved, authorized_new_zones=state["authorized_zones"]) == []


@needs_kicad_board
def test_center_verified_moves_a_copy_rigidly_and_proves_drc_parity(tmp_path):
    from eda_agent.placer.centering import center_verified
    from eda_agent.placer.io.kicad import read_board

    src = tmp_path / "pico_evb.kicad_pcb"
    src.write_bytes(_PICO.read_bytes())
    for suffix in (".kicad_pro", ".kicad_dru"):
        if _PICO.with_suffix(suffix).is_file():
            src.with_suffix(suffix).write_bytes(_PICO.with_suffix(suffix).read_bytes())
    before_sha = sha256_file(src)

    info = center_verified(src, tmp_path / "centered" / src.name, tmp_path / "evidence")
    assert sha256_file(src) == before_sha
    assert info["verified"], info["reasons"]
    dx, dy = info["shift_mm"]
    a, b = read_board(src), read_board(tmp_path / "centered" / src.name)
    fa = a.footprints[0]
    fb = next(fp for fp in b.footprints if fp.uuid == fa.uuid)
    assert abs(fb.x - fa.x - dx) < 1e-4 and abs(fb.y - fa.y - dy) < 1e-4
    assert info["drc_after"]["errors"] <= info["drc_before"]["errors"]

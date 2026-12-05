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


def test_class_split_preserves_quoted_parenthesized_kicad_net_names():
    """Real KiCad DSN classes contain quoted auto-nets like ``"Net-(D2-A)"`` whose ``(`` must not split the header."""
    raw = (
        "(pcb t\n  (resolution um 10)\n  (unit um)\n"
        "  (structure (layer F.Cu (type signal)) (layer In1.Cu (type power)) (layer In2.Cu (type power))"
        " (layer B.Cu (type signal)))\n"
        '  (network\n'
        '    (class kicad_default "/CONTROL/CC-LO" CC_ANA3 D10 "Net-(D2-A)" "Net-(D2-K)" TEMP_ANA1\n'
        '      (circuit (use_via via0))\n'
        '      (rule (width 200) (clearance 200))\n'
        '    )\n'
        '  )\n  (wiring)\n)\n'
    )
    out1, applied1 = dsn._apply_class_net_constraints(
        raw, {"CC_ANA3"}, suffix="gnd_adj", use_layers=["F.Cu"])
    assert applied1 == ["CC_ANA3"]
    assert '"Net-(D2-A)"' in out1 and '"Net-\n' not in out1
    assert out1.count('"') % 2 == 0
    # Subsequent pass must still find nets both before and after quoted parenthesized nets.
    out2, applied2 = dsn._apply_class_net_constraints(
        out1, {"D10", "TEMP_ANA1"}, suffix="nlr_0", use_layers=["F.Cu", "B.Cu"], min_width_val=250.0,
        on_layer_conflict="override")
    assert applied2 == ["D10", "TEMP_ANA1"]
    assert '"Net-(D2-A)"' in out2 and '"Net-(D2-K)"' in out2
    assert out2.count('"') % 2 == 0
    assert "(use_layer F.Cu B.Cu)" in _class_body(out2, "D10")
    assert "(width 250)" in _class_body(out2, "TEMP_ANA1")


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


def test_altium_plan_rejects_center_on_sheet(tmp_path):
    _src, run_dir = _fake_run(tmp_path)
    with pytest.raises(ApplyError, match="center_on_sheet"):
        apply_run(run_dir, history_dir=tmp_path / "hist", adapter="altium_plan", center_on_sheet=True)


def test_in_place_apply_tolerates_kicad10_project_meta_filename_stamp_only(tmp_path):
    from eda_agent.placer import quality as q_mod

    src = tmp_path / "project" / "demo.kicad_pcb"
    src.parent.mkdir(parents=True)
    src.write_text("(kicad_pcb (original))\n", encoding="utf-8")
    pro_base = {"board": {"design_settings": {"rules": {"min_clearance": 0.2}}}, "meta": {"version": 3}}
    src.with_suffix(".kicad_pro").write_text(
        json.dumps({**pro_base, "meta": {**pro_base["meta"], "filename": "demo.kicad_pro"}}),
        encoding="utf-8",
    )
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    routed = run_dir / "demo.placed.routed.kicad_pcb"
    routed.write_text("(kicad_pcb (routed))\n", encoding="utf-8")
    routed.with_suffix(".kicad_pro").write_text(
        json.dumps({**pro_base, "meta": {**pro_base["meta"], "filename": "demo.placed.routed.kicad_pro"}}),
        encoding="utf-8",
    )
    (run_dir / "run_report.json").write_text(json.dumps({
        "kind": "place_board", "passed": True, "gates": [],
        "inputs": {"board": {"path": str(src), "sha256": sha256_file(src)}},
        "artifacts": {"run_dir": str(run_dir), "routed_board": str(routed)},
        "quality": {"routing": {"status": "approved", "artifact": q_mod.identity(routed)}},
    }), encoding="utf-8")

    before = sha256_file(src)
    applied = apply_run(run_dir, history_dir=tmp_path / "hist", in_place=True, use_routed=True)
    assert applied["state"] == "applied"
    assert "(routed)" in src.read_text(encoding="utf-8")
    rev = revert_apply(applied["apply_id"], history_dir=tmp_path / "hist")
    assert rev["restored_sha256"] == before == sha256_file(src)

    # Any real rule edit in target .kicad_pro must STILL be rejected!
    src.with_suffix(".kicad_pro").write_text(
        json.dumps({"board": {"design_settings": {"rules": {"min_clearance": 0.5}}},
                    "meta": {"version": 3, "filename": "demo.kicad_pro"}}),
        encoding="utf-8",
    )
    with pytest.raises(ApplyError, match="reviewed project rules"):
        apply_run(run_dir, history_dir=tmp_path / "hist", in_place=True, use_routed=True)


# --------------------------------------------------------------------------------------------
# Closed-loop Pass 2: finishes onto source, proves provenance on accept, rejects regressions
# --------------------------------------------------------------------------------------------
def _run_closed_loop_pass2(tmp_path: Path, monkeypatch, *, regression: str | None = None):
    from eda_agent.placer.ir import Footprint, LayerRole, Net, Pad, Stackup
    from eda_agent.placer.route import check as check_mod
    from eda_agent.placer.route.freerouting import RouterResult

    board_path = tmp_path / "four_layer.kicad_pcb"
    board_path.write_text("(kicad_pcb (source))\n", encoding="utf-8")
    board_path.with_suffix(".kicad_pro").write_text("{}\n", encoding="utf-8")

    layers = [
        CopperLayer("F.Cu", "F.Cu", 0, "signal"),
        CopperLayer("In1.Cu", "In1.Cu", 1, "power"),
        CopperLayer("In2.Cu", "In2.Cu", 2, "signal"),
        CopperLayer("B.Cu", "B.Cu", 3, "signal"),
    ]
    gnd_zone = {
        "uuid": "z-gnd-in1",
        "name": "GND_IN1",
        "net": "GND",
        "layers": ["In1.Cu"],
        "priority": 0,
        "outline": [[(0.0, 0.0), (40.0, 0.0), (40.0, 40.0), (0.0, 40.0)]],
        "filled": True,
    }

    def make_board(*, tag: str, unrouted: int, mutate_zone: bool = False,
                   shift_pose: bool = False, bad_layer: bool = False) -> Board:
        z = dict(gnd_zone)
        if mutate_zone:
            z["net"] = "VCC"
        fps = [
            Footprint(
                ref="U1", value="IC", lib_id="Pkg:U1",
                x=10.0 + (1.0 if shift_pose else 0.0), y=10.0, rotation=0.0, side="F", uuid="fp-u1",
                pads=[Pad(number="1", net="SPI_MOSI", local=(0.0, 0.0), size=(0.5, 0.5), layers=("F.Cu",)),
                      Pad(number="2", net="GND", local=(1.0, 0.0), size=(0.5, 0.5), layers=("F.Cu",))],
            ),
            Footprint(
                ref="J1", value="CONN", lib_id="Pkg:J1",
                x=30.0, y=10.0, rotation=0.0, side="F", uuid="fp-j1",
                pads=[Pad(number="1", net="SPI_MOSI", local=(0.0, 0.0), size=(0.5, 0.5), layers=("F.Cu",)),
                      Pad(number="2", net="GND", local=(1.0, 0.0), size=(0.5, 0.5), layers=("F.Cu",))],
            ),
        ]
        b = Board(
            name="four_layer",
            footprints=fps,
            nets=[Net(name="SPI_MOSI", netclass="Default", pads=2),
                  Net(name="GND", netclass="Default", pads=2)],
            copper_layers=layers,
            stackup=Stackup(source="file", roles=[
                LayerRole("F.Cu", "signal"),
                LayerRole("In1.Cu", "plane", net="GND", nets=["GND"], fill_fraction=0.75),
                LayerRole("In2.Cu", "signal"),
                LayerRole("B.Cu", "signal"),
            ]),
            zones=[z],
        )
        b.zone_fill_by_layer_mm2 = {"In1.Cu": {"GND": 1200.0}}
        b.source = {"native_unconnected": unrouted, "tag": tag}
        b.routing = {
            "tracks": [{
                "net": "SPI_MOSI",
                "layer": "In2.Cu" if bad_layer else "F.Cu",
                "width": 0.25,
                "points": [[10.0, 10.0], [30.0, 10.0]],
            }],
            "vias": [],
        }
        return b

    dsn_4l = (
        "(pcb t\n  (resolution um 10)\n  (unit um)\n"
        "  (structure (layer F.Cu (type signal)) (layer In1.Cu (type power))"
        " (layer In2.Cu (type signal)) (layer B.Cu (type signal)))\n"
        "  (network\n"
        "    (net SPI_MOSI (pins U1-1 J1-1))\n"
        "    (net GND (pins U1-2 J1-2))\n"
        "    (class kicad_default SPI_MOSI GND\n"
        "      (circuit (use_via via0))\n"
        "      (rule (width 200) (clearance 200))\n"
        "    )\n"
        "  )\n  (wiring)\n)\n"
    )

    intent = {
        "nets": {"SPI_MOSI": {"class": model.claim("HIGH_SPEED", "user", 1.0, confirmed=True)}},
    }
    if regression == "layer_rule_violation":
        intent["net_layer_rules"] = [
            model.claim({"net": "SPI_MOSI", "allowed_layers": ["F.Cu", "B.Cu"]}, "user", 1.0, confirmed=True)
        ]

    finish_sources: list[Path] = []
    route_calls = 0

    def fake_run_helper(cmd, *args):
        if cmd == "prepare":
            _src, _zones, prep_pcb, dsn_out, prep_json = args
            Path(prep_pcb).write_text("(kicad_pcb (prepared))\n", encoding="utf-8")
            Path(dsn_out).write_text(dsn_4l, encoding="utf-8")
            Path(prep_json).write_text(json.dumps({
                "dsn_exported": True,
                "denominator": 2,
                "min_track_width_mm": 0.2,
                "obstacles": [],
            }), encoding="utf-8")
            return
        if cmd == "finish":
            src_arg, ses_arg, dst_arg, fin_json = args
            finish_sources.append(Path(src_arg).resolve())
            is_pass2 = "closed_loop_repair" in str(ses_arg)
            marker = "PASS2" if is_pass2 else "PASS1"
            Path(dst_arg).write_text(f"(kicad_pcb ({marker}))\n", encoding="utf-8")
            unrouted = 0 if is_pass2 else 1
            Path(fin_json).write_text(json.dumps({
                "imported": True,
                "denominator": 2,
                "unrouted_tracks_only": unrouted,
                "unrouted_final": unrouted,
                "routing": {"tracks": 2, "vias": 0, "length_mm": 20.0, "width_histogram_mm": {"0.25": 2}},
                "pads": [
                    {"ref": "U1", "pad": "1", "net": "SPI_MOSI", "layers": ["F.Cu"], "attached": True},
                    {"ref": "J1", "pad": "1", "net": "SPI_MOSI", "layers": ["F.Cu"], "attached": is_pass2},
                ],
            }), encoding="utf-8")
            return
        raise AssertionError(f"unexpected helper command in Pass-2 unit test: {cmd}")

    def fake_route(dsn_path, ses_path, _log_dir, _cfg):
        nonlocal route_calls
        route_calls += 1
        Path(ses_path).parent.mkdir(parents=True, exist_ok=True)
        Path(ses_path).write_text(f"(session pass{route_calls})\n", encoding="utf-8")
        if route_calls == 1:
            return RouterResult(
                returncode=0, seconds=0.5, timed_out=False, session=str(ses_path),
                log="", command=["freerouting"], passes=3, stop_reason="converged",
                pass_unrouted=[1, 1, 1],
            )
        return RouterResult(
            returncode=0, seconds=0.6, timed_out=False, session=str(ses_path),
            log="", command=["freerouting"], passes=5, stop_reason="completed",
            pass_unrouted=[1, 0],
        )

    def fake_drc_run(pcb_path, out_json, **_kw):
        text = Path(pcb_path).read_text(encoding="utf-8")
        if "(PASS2)" in text:
            viols = (
                [{"type": "track_dangling", "severity": "warning", "items": []}]
                if regression == "dangling_increase" else []
            )
            res = {"violations": viols, "unconnected_items": []}
        else:
            res = {
                "violations": [],
                "unconnected_items": [{
                    "description": "Unconnected items",
                    "items": [
                        {"description": "Pad 1 [SPI_MOSI] of U1"},
                        {"description": "Pad 1 [SPI_MOSI] of J1"},
                    ],
                }],
            }
        Path(out_json).write_text(json.dumps(res), encoding="utf-8")
        return res

    def fake_read_board(pcb_path, **_kw):
        text = Path(pcb_path).read_text(encoding="utf-8")
        if "(PASS2)" in text:
            return make_board(
                tag="PASS2",
                unrouted=0,
                mutate_zone=(regression == "zone_change"),
                shift_pose=(regression == "pose_change"),
                bad_layer=(regression == "layer_rule_violation"),
            )
        if "(PASS1)" in text:
            return make_board(tag="PASS1", unrouted=1)
        return make_board(tag="SOURCE", unrouted=2)

    monkeypatch.setattr(check_mod.drc, "run_cached", lambda _b, out: (
        Path(out).write_text('{"violations": [], "unconnected_items": []}', encoding="utf-8"),
        {"violations": [], "unconnected_items": []},
    )[1])
    monkeypatch.setattr(check_mod.drc, "run", fake_drc_run)
    monkeypatch.setattr(check_mod, "run_helper", fake_run_helper)
    monkeypatch.setattr(check_mod, "route", fake_route)
    monkeypatch.setattr(check_mod, "read_board", fake_read_board)

    run_dir = tmp_path / "route_run"
    report = check_mod.route_check(
        board_path,
        out_dir=run_dir,
        intent=intent,
        fast_net_layer_lock="auto",
        closed_loop_repair="auto",
        heal_thermals=False,
        heal_mask_bridges=False,
        prune_dangling=False,
        inject_gnd_return_vias=False,
    )
    return report, finish_sources, run_dir


def test_closed_loop_pass2_accepts_clean_improvement_and_updates_provenance(tmp_path, monkeypatch):
    report, finish_sources, run_dir = _run_closed_loop_pass2(tmp_path, monkeypatch, regression=None)
    source_copy = (run_dir / "input" / "four_layer.kicad_pcb").resolve()
    assert len(finish_sources) == 2
    assert finish_sources[0] == source_copy
    assert finish_sources[1] == source_copy  # Pass 2 finishes onto source, NOT prepared.kicad_pcb

    cl = report["stages"]["closed_loop_repair"]
    assert cl["attempted"] is True and cl["accepted"] is True
    assert cl["trigger"] == "fast_net_congestion_fallback"
    assert cl["relaxed_nets"] == ["SPI_MOSI"]
    assert cl["unrouted_after"] == 0
    # Return-via injection now runs after pass 2 (and the Rust closer), so pass 2 no longer
    # supersedes it: the accepted board gets its return vias.
    assert cl["superseded_stages"] == [
        "sanitize", "thermal_heal", "mask_bridge_heal", "dangling_prune"
    ]
    assert report["metrics"]["router_run"] == "closed_loop_repair"
    assert report["metrics"]["router_passes"] == 5
    assert report["metrics"]["router_stop"] == "completed"
    assert report["metrics"]["unrouted"] == 0
    assert report["stages"]["freerouting_final"]["run"] == "closed_loop_repair"
    assert report["artifacts"]["dsn"] != report["artifacts"]["dsn_initial"]
    assert Path(report["artifacts"]["dsn"]).parent.name == "closed_loop_repair"
    assert "(PASS2)" in Path(report["artifacts"]["routed_board"]).read_text(encoding="utf-8")
    assert report["passed"] is True


@pytest.mark.parametrize(
    ("regression", "counter_key"),
    [
        ("zone_change", "zone_changes_candidate"),
        ("pose_change", "pose_changes_candidate"),
        ("layer_rule_violation", "layer_rule_violations_candidate"),
        ("dangling_increase", "dangling_candidate"),
    ],
)
def test_closed_loop_pass2_rejects_regressions(tmp_path, monkeypatch, regression, counter_key):
    report, finish_sources, _run_dir = _run_closed_loop_pass2(tmp_path, monkeypatch, regression=regression)
    assert len(finish_sources) == 2
    cl = report["stages"]["closed_loop_repair"]
    assert cl["attempted"] is True and cl["accepted"] is False
    assert cl[counter_key] > 0
    assert report["metrics"]["router_run"] == "initial"
    assert report["metrics"]["router_passes"] == 3
    assert report["stages"]["freerouting_final"]["run"] == "initial"
    assert report["artifacts"]["dsn"] == report["artifacts"]["dsn_initial"]
    assert "(PASS1)" in Path(report["artifacts"]["routed_board"]).read_text(encoding="utf-8")

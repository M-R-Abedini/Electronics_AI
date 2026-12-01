# SPDX-License-Identifier: MIT
"""Bounded Freedom & general-purpose intent contract tests (Gates G1-G4)."""

from __future__ import annotations

import copy
import time

from eda_agent.placer.eval import lint
from eda_agent.placer.intent import model, validate
from eda_agent.placer.ir import (
    Board,
    CopperLayer,
    Courtyard,
    Footprint,
    Net,
    NetClass,
    Outline,
    Pad,
    Stackup,
    StackupLayer,
    derive,
)
from eda_agent.placer.place import problem
from eda_agent.placer.route import dsn


def _make_board_and_base_intent() -> tuple[Board, dict]:
    layers = [
        CopperLayer("F.Cu", "F.Cu", 0, "signal"),
        CopperLayer("In1.Cu", "In1.Cu", 1, "power"),
        CopperLayer("In2.Cu", "In2.Cu", 2, "power"),
        CopperLayer("B.Cu", "B.Cu", 3, "signal"),
    ]
    sq = [(-1.5, -1.5), (1.5, -1.5), (1.5, 1.5), (-1.5, 1.5)]
    fps = [
        Footprint("U1", "IC", "SOIC-8", 20.0, 20.0, 0.0, "F",
                  pads=[Pad("1", "SIG1", (-1.0, 0.0), (0.6, 1.2), layers=("F.Cu",)),
                        Pad("2", "GND", (1.0, 0.0), (0.6, 1.2), layers=("F.Cu",))],
                  courtyard=Courtyard("file", [sq]), uuid="u-U1"),
        Footprint("Q1", "MOSFET", "D2PAK", 50.0, 20.0, 0.0, "F",
                  pads=[Pad("1", "HV_BUS", (-1.0, 0.0), (1.0, 1.5), layers=("F.Cu",)),
                        Pad("2", "GND", (1.0, 0.0), (1.0, 1.5), layers=("F.Cu",))],
                  courtyard=Courtyard("file", [sq]), uuid="u-Q1"),
        Footprint("J1", "Conn", "PinHeader_1x04", 20.0, 4.0, 0.0, "F",
                  pads=[Pad("1", "SIG1", (0.0, 0.0), (1.7, 1.7), kind="thru_hole", drill=(1.0, 1.0), layers=("*.Cu",))],
                  courtyard=Courtyard("file", [sq]), uuid="u-J1"),
        Footprint("J2", "Conn", "PinHeader_1x04", 35.0, 4.0, 0.0, "F",
                  pads=[Pad("1", "GND", (0.0, 0.0), (1.7, 1.7), kind="thru_hole", drill=(1.0, 1.0), layers=("*.Cu",))],
                  courtyard=Courtyard("file", [sq]), uuid="u-J2"),
        Footprint("D1", "LED", "LED_0805", 10.0, 30.0, 0.0, "F",
                  pads=[Pad("1", "SIG1", (-0.8, 0.0), (0.8, 1.0), layers=("F.Cu",)),
                        Pad("2", "GND", (0.8, 0.0), (0.8, 1.0), layers=("F.Cu",))],
                  courtyard=Courtyard("file", [sq]), uuid="u-D1"),
        Footprint("D2", "LED", "LED_0805", 10.0, 34.0, 0.0, "F",
                  pads=[Pad("1", "SIG1", (-0.8, 0.0), (0.8, 1.0), layers=("F.Cu",)),
                        Pad("2", "GND", (0.8, 0.0), (0.8, 1.0), layers=("F.Cu",))],
                  courtyard=Courtyard("file", [sq]), uuid="u-D2"),
        Footprint("R1", "680R", "R_0805", 15.0, 30.0, 0.0, "F",
                  pads=[Pad("1", "SIG1", (-0.8, 0.0), (0.8, 1.0), layers=("F.Cu",)),
                        Pad("2", "GND", (0.8, 0.0), (0.8, 1.0), layers=("F.Cu",))],
                  courtyard=Courtyard("file", [sq]), uuid="u-R1"),
        Footprint("R2", "680R", "R_0805", 15.0, 34.0, 0.0, "F",
                  pads=[Pad("1", "SIG1", (-0.8, 0.0), (0.8, 1.0), layers=("F.Cu",)),
                        Pad("2", "GND", (0.8, 0.0), (0.8, 1.0), layers=("F.Cu",))],
                  courtyard=Courtyard("file", [sq]), uuid="u-R2"),
    ]
    b = Board(
        name="bf_board",
        source={"sha256": "a" * 64},
        footprints=fps,
        outline=[Outline([(0.0, 0.0), (80.0, 0.0), (80.0, 50.0), (0.0, 50.0)])],
        board_area_mm2=4000.0,
        copper_layers=layers,
        netclasses=[NetClass("Default", 0.2, 0.2, 0.6, 0.3)],
        nets=[Net("GND", "Default", 6), Net("+5V", "Default", 1), Net("SIG1", "Default", 4), Net("HV_BUS", "Default", 1)],
        zones=[
            {"uuid": "z-gnd", "net": "GND", "layers": ["In1.Cu"], "filled": True,
             "filled_area_mm2": {"In1.Cu": 3600.0},
             "outline": [[(1.0, 1.0), (79.0, 1.0), (79.0, 49.0), (1.0, 49.0)]]},
            {"uuid": "z-5v", "net": "+5V", "layers": ["In2.Cu"], "filled": True,
             "filled_area_mm2": {"In2.Cu": 3600.0},
             "outline": [[(1.0, 1.0), (79.0, 1.0), (79.0, 49.0), (1.0, 49.0)]]},
        ],
        zone_fill_by_layer_mm2={"In1.Cu": {"GND": 3600.0}, "In2.Cu": {"+5V": 3600.0}},
        stackup=Stackup("complete", [StackupLayer(l.name, "copper") for l in layers], []),
        rules={"min_clearance": 0.2, "min_track_width": 0.2},
    )
    derive(b)
    intent = {
        "schema": model.SCHEMA,
        "schema_version": model.SCHEMA_VERSION,
        "board": {"name": "bf_board", "sha256": "a" * 64},
        "policies": {
            "side_policy": model.claim("level2_passives_back", "user", 1.0, confirmed=True),
            "outline_policy": model.claim("locked", "user", 1.0, confirmed=True),
        },
        "parts": {
            "U1": {"role": model.claim("ic", "board", 1.0)},
            "Q1": {"role": model.claim("power_switch", "board", 1.0)},
            "J1": {"role": model.claim("connector", "board", 1.0)},
            "J2": {"role": model.claim("connector", "board", 1.0)},
            "D1": {"role": model.claim("led", "board", 1.0)},
            "D2": {"role": model.claim("led", "board", 1.0)},
            "R1": {"role": model.claim("led_resistor", "board", 1.0)},
            "R2": {"role": model.claim("led_resistor", "board", 1.0)},
        },
        "nets": {
            "SIG1": {"class": model.claim("SENSITIVE_ANALOG", "user", 1.0, confirmed=True)},
            "HV_BUS": {"class": model.claim("POWER_HIGH_CURRENT", "user", 1.0, confirmed=True)},
        },
    }
    return b, intent


def test_g1_unwaivable_safety_rules_and_bare_llm_self_waiver_rejected():
    b, base = _make_board_and_base_intent()
    # Adversarial 1: attempt to waive life-safety / critical rules even with confirmed_by_user=True
    for forbidden_rule in (
        "hv_vertical_prepreg_overlap",
        "hv_pad_creepage",
        "mounting_hole_copper_clearance",
        "prefuse_mains_trace_undersized",
        "reference_split_crossing",
        "signal_under_crystal",
    ):
        bad = copy.deepcopy(base)
        bad["waivers"] = [
            model.claim(
                {"rule": forbidden_rule, "target": "*", "reason": "trying to bypass safety"},
                "user", 1.0, confirmed=True,
            )
        ]
        res = validate.validate(bad, b)
        assert not res["valid"], f"Expected {forbidden_rule} waiver to be rejected"
        assert any("non-waivable" in e for e in res["errors"])

    # Adversarial 2: bare LLM self-waiver on a whitelisted rule without user confirmation must fail
    bare_llm = copy.deepcopy(base)
    bare_llm["waivers"] = [
        model.claim(
            {"rule": "hv_power_on_inner_layer", "target": "HV_BUS", "reason": "self-waived"},
            "llm", 0.99, ref="agent-guess", confirmed=False,
        )
    ]
    res_llm = validate.validate(bare_llm, b)
    assert not res_llm["valid"]
    assert any("self-waiver forbidden" in e for e in res_llm["errors"])

    # Valid user-confirmed waiver passes cleanly
    good = copy.deepcopy(base)
    good["waivers"] = [
        model.claim(
            {"rule": "hv_power_on_inner_layer", "target": "HV_BUS", "reason": "6L 2oz inner power bus"},
            "user", 1.0, confirmed=True,
        )
    ]
    assert validate.validate(good, b)["valid"] is True


def test_g2_lint_reports_raw_score_and_waived_findings_transparently():
    b, intent = _make_board_and_base_intent()
    # Add ESD part far from connector J1 (triggers esd_to_connector warning) and real routed copper
    b.footprints.append(
        Footprint("TVS1", "ESD", "SOD-323", 45.0, 20.0, 0.0, "F",
                  pads=[Pad("1", "SIG1", (0.0, 0.0), (0.6, 0.8), layers=("F.Cu",))],
                  courtyard=Courtyard("file", [[(-1, -1), (1, -1), (1, 1), (-1, 1)]]), uuid="u-TVS1")
    )
    intent["parts"]["TVS1"] = {
        "role": model.claim("esd", "user", 1.0, confirmed=True),
        "target": model.claim({"ref": "J1"}, "user", 1.0, confirmed=True),
    }
    b.routing = {
        "tracks": [
            {"net": "SIG1", "layer": "F.Cu", "width": 0.25, "points": [(20.0, 4.0), (45.0, 20.0)]},
            {"net": "SIG1", "layer": "F.Cu", "width": 0.25, "points": [(20.0, 4.0), (19.0, 20.0)]},
        ],
        "vias": [],
    }
    res_unwaived = lint.audit(b, intent)
    assert res_unwaived["has_copper"] is True
    assert any(f["rule"] == "esd_to_connector" and f["severity"] == "warning" for f in res_unwaived["findings"])
    assert res_unwaived["raw_score"] == res_unwaived["score"]

    waived_intent = copy.deepcopy(intent)
    waived_intent["waivers"] = [
        model.claim(
            {"rule": "esd_to_connector", "target": "TVS1", "reason": "cable-entry chassis TVS upstream"},
            "user", 1.0, confirmed=True,
        )
    ]
    res_waived = lint.audit(b, waived_intent)
    assert res_waived["waived_count"] >= 1
    assert any(f["rule"] == "esd_to_connector" for f in res_waived["waived_findings"])
    assert all(f["rule"] != "esd_to_connector" for f in res_waived["findings"])
    assert res_waived["raw_score"] == res_unwaived["raw_score"]
    assert res_waived["score"] > res_waived["raw_score"]


def test_g3_p7_cross_client_canonical_hash_parity_for_all_new_fields():
    b, a = _make_board_and_base_intent()
    a["custom_repulsions"] = [
        model.claim({"refs_a": ["U1", "D1"], "refs_b": ["Q1"], "min_mm": 12.0, "weight": 8.0}, "user", 1.0, confirmed=True),
        model.claim({"refs_a": ["J1"], "refs_b": ["Q1"], "min_mm": 8.0, "weight": 5.0}, "user", 1.0, confirmed=True),
    ]
    a["custom_affinities"] = [
        model.claim({"refs_a": ["D1", "D2"], "refs_b": ["R1", "R2"], "weight": 6.0}, "user", 1.0, confirmed=True),
    ]
    a["net_layer_rules"] = [
        model.claim({"net": "SIG1", "allowed_layers": ["B.Cu", "F.Cu"], "min_width_mm": 0.25}, "user", 1.0, confirmed=True),
        model.claim({"net": "HV_BUS", "allowed_layers": ["F.Cu"], "min_width_mm": 1.0}, "user", 1.0, confirmed=True),
    ]
    a["waivers"] = [
        model.claim({"rule": "esd_to_connector", "target": "J1", "reason": "chassis TVS upstream"}, "user", 1.0, confirmed=True),
        model.claim({"rule": "hv_power_on_inner_layer", "target": "HV_BUS", "reason": "2oz inner power plane"}, "user", 1.0, confirmed=True),
    ]
    a["edge_rails"] = [
        model.claim({"name": "top_headers", "edge": "top", "refs": ["J2", "J1"], "inset_mm": 2.8, "collinear": True},
                    "user", 1.0, confirmed=True),
    ]
    a["arrays"] = [
        model.claim({"name": "status_leds", "kind": "column", "refs": ["D1", "D2"], "paired_refs": ["R1", "R2"],
                     "pitch_mm": 2.65, "pair_pitch_mm": 4.6}, "user", 1.0, confirmed=True),
    ]
    assert validate.validate(a, b)["valid"] is True

    # Client B writes identical semantics in completely reversed order & swapped symmetric sides
    c = copy.deepcopy(a)
    c["custom_repulsions"] = [
        model.claim({"refs_a": ["Q1"], "refs_b": ["J1"], "min_mm": 8.0, "weight": 5.0}, "user", 1.0, confirmed=True),
        model.claim({"refs_a": ["Q1"], "refs_b": ["D1", "U1"], "min_mm": 12.0, "weight": 8.0}, "user", 1.0, confirmed=True),
    ]
    c["custom_affinities"] = [
        model.claim({"refs_a": ["R2", "R1"], "refs_b": ["D2", "D1"], "weight": 6.0}, "user", 1.0, confirmed=True),
    ]
    c["net_layer_rules"].reverse()
    c["net_layer_rules"][1]["value"]["allowed_layers"] = ["F.Cu", "B.Cu"]
    c["waivers"].reverse()
    c["edge_rails"][0]["value"]["refs"] = ["J1", "J2"]

    assert model.intent_hash(a) == model.intent_hash(c)


def test_g4_fail_fast_validation_and_problem_dsn_integration():
    b, base = _make_board_and_base_intent()
    t0 = time.perf_counter()

    # 1. net_layer_rules excluding an SMD pad's layer must fail fast
    bad_pad = copy.deepcopy(base)
    bad_pad["net_layer_rules"] = [
        model.claim({"net": "SIG1", "allowed_layers": ["B.Cu"]}, "user", 1.0, confirmed=True),
    ]
    r1 = validate.validate(bad_pad, b)
    assert not r1["valid"] and any("excludes SMD pad" in e for e in r1["errors"])

    # 2. net_layer_rules targeting a foreign dedicated plane layer must fail
    bad_plane = copy.deepcopy(base)
    bad_plane["net_layer_rules"] = [
        model.claim({"net": "SIG1", "allowed_layers": ["F.Cu", "In1.Cu"]}, "user", 1.0, confirmed=True),
    ]
    r2 = validate.validate(bad_plane, b)
    assert not r2["valid"] and any("dedicated plane" in e for e in r2["errors"])

    # 3. net_layer_rules below board min_track_width must fail
    bad_w = copy.deepcopy(base)
    bad_w["net_layer_rules"] = [
        model.claim({"net": "SIG1", "allowed_layers": ["F.Cu"], "min_width_mm": 0.10}, "user", 1.0, confirmed=True),
    ]
    r3 = validate.validate(bad_w, b)
    assert not r3["valid"] and any("below board min_track_width" in e for e in r3["errors"])

    # 4. arrays mismatched paired_refs must fail
    bad_arr = copy.deepcopy(base)
    bad_arr["arrays"] = [
        model.claim({"name": "bad", "kind": "column", "refs": ["D1", "D2"], "paired_refs": ["R1", "R2", "U1"]},
                    "user", 1.0, confirmed=True),
    ]
    r4 = validate.validate(bad_arr, b)
    assert not r4["valid"] and any("paired_refs length" in e for e in r4["errors"])
    assert (time.perf_counter() - t0) < 0.15  # Fail-Fast < 150 ms for all 4 checks combined

    # 5. problem.build() injects custom_repulsions and custom_affinities
    good = copy.deepcopy(base)
    good["custom_repulsions"] = [
        model.claim({"refs_a": ["U1"], "refs_b": ["Q1"], "min_mm": 18.0, "weight": 9.0}, "user", 1.0, confirmed=True),
    ]
    good["custom_affinities"] = [
        model.claim({"refs_a": ["D1"], "refs_b": ["R1"], "weight": 7.5}, "user", 1.0, confirmed=True),
    ]
    pb = problem.build(b, intent=good)
    assert any(min_mm == 18.0 and w == 9.0 for _, _, min_mm, w in pb.repulsions)
    assert any(w == 7.5 for _, w in pb.affinities)

    # 6. dsn.apply_intent_net_layer_rules() enforces (class ... (use_layer ...)) and min_width_mm
    good["net_layer_rules"] = [
        model.claim({"net": "SIG1", "allowed_layers": ["F.Cu"], "min_width_mm": 0.35}, "user", 1.0, confirmed=True),
    ]
    sample_dsn = (
        "(pcb bf\n  (resolution um 10)\n  (unit um)\n"
        "  (structure (layer F.Cu (type signal)) (layer B.Cu (type signal)))\n"
        "  (network\n"
        "    (net SIG1 (pins U1-1 J1-1))\n"
        "    (net GND (pins U1-2 J2-1))\n"
        "    (class kicad_default SIG1 GND\n"
        "      (circuit (use_via via0))\n"
        "      (rule (width 200) (clearance 200))\n"
        "    )\n"
        "  )\n  (wiring)\n)\n"
    )
    out_dsn, applied = dsn.apply_intent_net_layer_rules(sample_dsn, b, good)
    assert applied == ["SIG1"]
    assert "(use_layer F.Cu)" in out_dsn
    assert "(width 350)" in out_dsn


def test_g5_batch_refine_strategy_and_safe_eco_guards(tmp_path, monkeypatch):
    import json
    import pytest
    from eda_agent.placer import mcp, refine
    from eda_agent.placer.place import pipeline

    # 1. Strategy normalization & strict range checks
    st = pipeline.normalize_strategy({"placement_mode": "sa", "regularity_weight": 4.5, "restarts": 3})
    assert st["placement_mode"] == "sa_only"
    assert st["regularity_weight"] == 4.5
    assert st["center_on_sheet"] is False
    assert st["fast_net_layer_lock"] == "auto"
    assert st["closed_loop_repair"] == "auto"
    with pytest.raises(ValueError, match="unsupported strategy"):
        pipeline.normalize_strategy({"bogus": 1})
    with pytest.raises(ValueError, match="regularity_weight"):
        pipeline.normalize_strategy({"regularity_weight": 99.0})

    # 2. _baseline_cache_key distinguishes different strategies
    f1 = tmp_path / "b.kicad_pcb"
    f1.write_text("(kicad_pcb)\n", encoding="utf-8")
    k1 = refine._baseline_cache_key(f1, f1, 60, strategy={"hv_outer_only": "auto"})
    k2 = refine._baseline_cache_key(f1, f1, 60, strategy={"hv_outer_only": "off"})
    assert k1 != k2

    # 3. place_cluster(route=True) requires preserve_routing='outside_cluster'
    svc = mcp.PlacerService(data_dir=tmp_path)
    with pytest.raises(ValueError, match="outside_cluster"):
        svc.place_cluster(str(f1), ["R1"], route=True, preserve_routing="none")

    # 4. Batch refine: atomic rejection on duplicate ref, protected ref, depth=12, and preview on step=10mm
    b, intent = _make_board_and_base_intent()
    b.source = {"path": str(f1), "sha256": refine.sha256_file(f1), "eda": "synthetic"}
    intent["board"]["sha256"] = b.source["sha256"]
    intent_file = tmp_path / "intent.json"
    model.dump(intent, intent_file)
    rep_file = tmp_path / "run_report.json"

    def _write_rep(round_num: int):
        rep_file.write_text(json.dumps({
            "inputs": {
                "board": {"path": str(f1), "sha256": b.source["sha256"]},
                "intent": {"path": str(intent_file), "sha256": model.intent_hash(intent)},
            },
            "config": {"side_policy": "expert"},
            "stages": {"place": {"fixed": {"J1": "edge"}, "mechanical_anchors": []}},
            "artifacts": {"placed_board": str(f1)},
            "refinement_round": round_num,
        }), encoding="utf-8")

    monkeypatch.setattr(refine, "read_board", lambda _p, **_kw: b.copy())

    # Depth 11 is allowed in preview with 2-part atomic batch & step_mm=8.0
    _write_rep(11)
    prev = refine.refine(
        str(rep_file),
        out_root=tmp_path / "out",
        changes=[
            {"ref": "D1", "toward_ref": "U1", "step_mm": 8.0, "confidence": 0.9},
            {"ref": "R1", "rotation_deg": 90, "confidence": 0.9},
        ],
        preview=True,
    )
    assert prev["status"] == "preview"
    assert len(prev["changes"]) == 2

    # Depth 12 must be rejected
    _write_rep(12)
    with pytest.raises(ValueError, match="12 refinement rounds"):
        refine.refine(str(rep_file), {"ref": "R1", "rotation_deg": 90, "confidence": 0.9}, tmp_path / "out", preview=True)

    # Duplicate ref in batch must fail fast
    _write_rep(0)
    with pytest.raises(ValueError, match="duplicate footprint"):
        refine.refine(
            str(rep_file),
            out_root=tmp_path / "out",
            changes=[
                {"ref": "R1", "rotation_deg": 90, "confidence": 0.9},
                {"ref": "R1", "rotation_deg": 180, "confidence": 0.9},
            ],
            preview=True,
        )

    # Protected ref in batch rejects the ENTIRE batch atomically
    rej = refine.refine(
        str(rep_file),
        out_root=tmp_path / "out",
        changes=[
            {"ref": "R1", "rotation_deg": 90, "confidence": 0.9},
            {"ref": "J1", "rotation_deg": 90, "confidence": 0.9},
        ],
        preview=True,
    )
    assert rej["status"] == "rejected"
    assert "J1" in rej["reason"]


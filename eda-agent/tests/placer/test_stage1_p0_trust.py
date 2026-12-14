# SPDX-License-Identifier: MIT
"""Stage 1 P0 regression tests: return_via domain isolation, mechanical lock invariance,
escape cache invalidation, unified fab_ready/apply signoff, fail-closed fab_release,
and connector-to-TVS widest-path / shunt classification accuracy.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from eda_agent.placer import apply as placer_apply
from eda_agent.placer import mcp as placer_mcp
from eda_agent.placer.eval import emc_safety, lint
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
)
from eda_agent.placer.place import escape, mechanical, problem
from eda_agent.placer.release import fab_release
from eda_agent.placer.route import dsn as route_dsn


def _rect(x0: float, y0: float, x1: float, y1: float) -> list[tuple[float, float]]:
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


def _cy(w: float, h: float) -> Courtyard:
    hw, hh = 0.5 * w, 0.5 * h
    return Courtyard("file", [_rect(-hw, -hh, hw, hh)])


def _board(
    footprints: list[Footprint],
    *,
    width: float = 80.0,
    height: float = 60.0,
    layers: int = 4,
    nets: list[Net] | None = None,
    zones: list[dict] | None = None,
    tracks: list[dict] | None = None,
    vias: list[dict] | None = None,
    rule_areas: list[dict] | None = None,
    name: str = "stage1_board",
) -> Board:
    if layers == 6:
        cls = [
            CopperLayer("F.Cu", "F.Cu", 0, "signal"),
            CopperLayer("In1.Cu", "In1.Cu", 1, "power"),
            CopperLayer("In2.Cu", "In2.Cu", 2, "signal"),
            CopperLayer("In3.Cu", "In3.Cu", 3, "signal"),
            CopperLayer("In4.Cu", "In4.Cu", 4, "power"),
            CopperLayer("B.Cu", "B.Cu", 5, "signal"),
        ]
    else:
        cls = [
            CopperLayer("F.Cu", "F.Cu", 0, "signal"),
            CopperLayer("In1.Cu", "In1.Cu", 1, "power"),
            CopperLayer("In2.Cu", "In2.Cu", 2, "signal"),
            CopperLayer("B.Cu", "B.Cu", 3, "signal"),
        ]
    return Board(
        name=name,
        footprints=footprints,
        outline=[Outline(outer=_rect(0.0, 0.0, width, height))],
        board_area_mm2=width * height,
        copper_layers=cls,
        rules={"min_clearance": 0.15, "min_track_width": 0.15},
        netclasses=[NetClass("Default", 0.15, 0.2, 0.5, 0.25)],
        nets=nets or [],
        zones=zones or [],
        routing={"tracks": tracks or [], "vias": vias or []},
        rule_areas=rule_areas or [],
        stackup=Stackup(source="file", board_thickness_mm=1.6),
    )


def test_return_via_rejects_foreign_ground_domain_gnd2_for_gnd1():
    """A GND2 via near a fast signal transition between two GND1 planes MUST NOT satisfy GND1."""
    u1 = Footprint("U1", "MCU", "Package_SO:SOIC-8", 10.0, 20.0, 0.0, courtyard=_cy(5, 5),
                   pads=[Pad("1", "CLK", (0, 0), (1.0, 0.6), kind="smd", layers=("F.Cu",))])
    u2 = Footprint("U2", "IC", "Package_SO:SOIC-8", 40.0, 20.0, 0.0, courtyard=_cy(5, 5),
                   pads=[Pad("1", "CLK", (0, 0), (1.0, 0.6), kind="smd", layers=("B.Cu",))])
    zones = [
        {"uuid": "z1", "net": "GND1", "layers": ["In1.Cu"], "filled": True,
         "filled_area_mm2": {"In1.Cu": 3000.0}, "outline": [_rect(1.0, 1.0, 79.0, 59.0)]},
        {"uuid": "z2", "net": "GND1", "layers": ["In4.Cu"], "filled": True,
         "filled_area_mm2": {"In4.Cu": 3000.0}, "outline": [_rect(1.0, 1.0, 79.0, 59.0)]},
    ]
    tracks = [
        {"net": "CLK", "layer": "F.Cu", "width": 0.2, "points": [(10.0, 20.0), (25.0, 20.0)]},
        {"net": "CLK", "layer": "B.Cu", "width": 0.2, "points": [(25.0, 20.0), (40.0, 20.0)]},
    ]
    # Fast signal transitions F.Cu -> B.Cu at (25, 20); ONLY a GND2 via sits nearby at (25.5, 20)
    vias_wrong_domain = [
        {"net": "CLK", "x": 25.0, "y": 20.0, "diameter": 0.5, "drill": 0.25, "layers": ["F.Cu", "B.Cu"]},
        {"net": "GND2", "x": 25.5, "y": 20.0, "diameter": 0.5, "drill": 0.25, "layers": ["F.Cu", "B.Cu"]},
    ]
    intent = {"parts": {}, "nets": {"CLK": {"class": model.claim("CLOCK", "user", 1.0)}}}
    b_bad = _board([u1, u2], layers=6, zones=zones, tracks=tracks, vias=vias_wrong_domain)
    rep_bad = lint.audit(b_bad, intent)
    assert any(f["rule"] == "return_via" and f.get("net") == "CLK" for f in rep_bad["findings"])

    # Replacing with a true GND1 return via clears the finding
    vias_good = [
        {"net": "CLK", "x": 25.0, "y": 20.0, "diameter": 0.5, "drill": 0.25, "layers": ["F.Cu", "B.Cu"]},
        {"net": "GND1", "x": 25.5, "y": 20.0, "diameter": 0.5, "drill": 0.25, "layers": ["F.Cu", "B.Cu"]},
    ]
    b_good = _board([u1, u2], layers=6, zones=zones, tracks=tracks, vias=vias_good)
    rep_good = lint.audit(b_good, intent)
    assert not any(f["rule"] == "return_via" and f.get("net") == "CLK" for f in rep_good["findings"])


def test_mechanical_preserve_keeps_other_auto_anchors_and_edge_rails_respects_locked():
    """Bug 10A/10B: edge_rails never moves file-locked parts, and preserving 1 connector keeps other anchors."""
    j1 = Footprint("J1", "USB", "Connector_USB:USB_C", 5.0, 30.0, 0.0, locked=True, courtyard=_cy(8.0, 9.0),
                   pads=[Pad("1", "GND", (0, 0), (1.0, 1.0), kind="smd")])
    j2 = Footprint("J2", "HDR", "Connector_PinHeader_2.54mm:PinHeader_1x04", 78.0, 30.0, 0.0, locked=False,
                   courtyard=_cy(4.0, 11.0),
                   pads=[Pad("1", "SIG", (0, 0), (1.7, 1.7), kind="thru_hole", drill=(1.0, 1.0))])
    h1 = Footprint("H1", "M3", "MountingHole:MountingHole_3.2mm_M3", 6.0, 6.0, 0.0, locked=False,
                   courtyard=_cy(6.0, 6.0),
                   pads=[Pad("1", None, (0, 0), (3.2, 3.2), kind="np_thru_hole", drill=(3.2, 3.2))])
    r1 = Footprint("R1", "10k", "Resistor_SMD:R_0603", 40.0, 30.0, 0.0, locked=False, courtyard=_cy(2.4, 1.4),
                   pads=[Pad("1", "SIG", (0, 0), (0.8, 0.8), kind="smd")])
    b = _board([j1, j2, h1, r1])

    # 10B: preserving J1 alone MUST keep H1 and edge connector J2 fixed in fixed_parts()
    intent_preserve = {
        "schema": model.SCHEMA,
        "schema_version": 1,
        "board": {"name": b.name, "sha256": "0" * 64},
        "parts": {},
        "mechanical": {
            "J1": model.claim({"mode": "preserve"}, "user", 1.0, confirmed=True),
        },
    }
    placed, _ = mechanical.anchor(b, intent_preserve)
    fixed_after = problem.fixed_parts(placed, intent_preserve)
    assert "J1" in fixed_after
    assert "H1" in fixed_after
    assert "J2" in fixed_after
    assert "R1" not in fixed_after

    # 10A: edge_rails targeting file-locked J1 must fail intent validation AND never move J1 in anchor()
    intent_rail = {
        "schema": model.SCHEMA,
        "schema_version": 1,
        "board": {"name": b.name, "sha256": "0" * 64},
        "parts": {},
        "edge_rails": [
            model.claim({"name": "top_io", "edge": "top", "refs": ["J1"], "inset_mm": 3.0}, "user", 1.0, confirmed=True),
        ],
    }
    vres = validate.validate(intent_rail, b)
    assert any("locked in the board file" in e for e in vres["errors"])
    placed_rail, _ = mechanical.anchor(b, intent_rail)
    assert placed_rail.fp("J1").position == (5.0, 30.0)


def test_escape_cache_invalidates_on_keepout_and_outline_changes():
    """Escape audit cache must reflect modified outline or keepout geometry on the same board name."""
    u1 = Footprint("U1", "IC", "Package_QFP:LQFP-32", 20.0, 20.0, 0.0, courtyard=_cy(8.0, 8.0),
                   pads=[Pad("1", "SIG", (3.5, 0.0), (0.8, 0.3), kind="smd")])
    exits = {"U1": [escape.Escape("1", "SIG", (3.5, 0.0), (6.0, 0.0), width=0.2, via_space=0.7)]}

    b1 = _board([u1], width=80.0, height=60.0, name="same_name_board")
    res1 = escape.audit(b1, exits)
    assert res1["clear"] == 1

    # Add a track keepout directly over (23.5..26.5, 18..22) on the same board name
    ko = {
        "uuid": "ko-1",
        "layers": ["F.Cu"],
        "keepout": {"tracks": True, "vias": True},
        "polygons": [_rect(23.0, 18.0, 27.0, 22.0)],
    }
    b2 = _board([u1], width=80.0, height=60.0, rule_areas=[ko], name="same_name_board")
    res2 = escape.audit(b2, exits)
    assert res2["clear"] == 0
    assert res2["blocked"][0]["keepout"] is True

    # Shrink board outline so exit at x=26.0 falls outside the board (same board name, 0 keepouts)
    b3 = _board([u1], width=25.0, height=60.0, name="same_name_board")
    res3 = escape.audit(b3, exits)
    assert res3["clear"] == 0
    assert res3["blocked"][0]["outside_outline"] is True


def test_drc_signoff_and_apply_block_on_critical_lint(tmp_path: Path):
    """_drc_signoff must report fab_ready=False when lint.critical_errors > 0, and apply_run enforces quality."""
    rep = {
        "passed": True,
        "gates": [
            {"name": "legality_violations", "value": 0, "passed": True},
            {"name": "drc_router_caused", "value": 0, "passed": True},
            {"name": "drc_new_non_routing", "value": 0, "passed": True},
        ],
        "metrics": {
            "route": {
                "unrouted": 0,
                "drc_track_dangling": 0,
                "drc_via_dangling": 0,
                "drc_absolute_errors": 0,
            },
            "lint": {"has_copper": True, "critical_errors": 2, "warnings": 0, "score": 60.0},
            "acceptance_gates": {"approved": False},
        },
        "quality": {"routing": {"status": "approved"}},
    }
    signoff = placer_mcp._drc_signoff(rep)
    assert signoff is not None
    assert signoff["fab_ready"] is False
    assert signoff["lint_critical_errors"] == 2

    # apply_run must also refuse a run where quality stage is 'failed' (even if quality dict is not None)
    board_p = tmp_path / "b.kicad_pcb"
    board_p.write_text("(kicad_pcb)", encoding="utf-8")
    rr = tmp_path / "run_report.json"
    rr.write_text(json.dumps({
        "passed": False,
        "inputs": {"board": {"path": str(board_p), "sha256": None}},
        "artifacts": {"placed_board": str(board_p)},
        "quality": {"placement": {"status": "failed"}},
        "gates": [{"name": "legality_violations", "passed": False}],
    }), encoding="utf-8")
    with pytest.raises(placer_apply.ApplyError):
        placer_apply.apply_run(rr, use_routed=False, dry_run=True)


def test_fab_release_fails_closed_when_drc_cli_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """build_fab_release must never return ok=True when kicad-cli DRC fails without writing drc_report.json."""
    bp = tmp_path / "dummy.kicad_pcb"
    bp.write_text("(kicad_pcb (version 20240108))", encoding="utf-8")

    def _fake_run_cli(cli: str, args: list[str], *, timeout: int = 60):
        return subprocess.CompletedProcess([cli, *args], returncode=1, stdout="", stderr="simulated crash")

    monkeypatch.setattr(fab_release, "_run_cli", _fake_run_cli)
    monkeypatch.setattr(fab_release, "_generate_corrected_cpl_and_bom", lambda *a, **kw: (0, 0))
    res = fab_release.build_fab_release(bp, tmp_path / "out", kicad_cli="fake-kicad-cli", verify_reproducibility=False)
    assert res.ok is False
    assert res.drc_errors == -1
    assert any("DRC check failed" in r for r in res.blocking_reasons)


def test_rule23_widest_path_ignores_thin_downstream_adc_branch_and_shunt_regex():
    """Astra-discovered bugs: connector->TVS wide trunk (0.85 mm) passes even with 0.20 mm TVS->ADC stub;
    10K 2512 resistor is not a hot shunt, while 1mR WSK2512 RS1 IS detected as a hot shunt."""
    j2 = Footprint("J2", "TB4", "TerminalBlock:TB4", 90.0, 60.0, 0.0, courtyard=_cy(8.0, 16.0),
                   pads=[Pad("1", "RTD_F+", (0, 0), (2.2, 2.2), kind="thru_hole", drill=(1.1, 1.1))])
    d16 = Footprint("D16", "SMBJ15CA", "Diode_SMD:D_SMB", 80.0, 60.0, 0.0, courtyard=_cy(6.0, 4.0),
                    pads=[
                        Pad("1", "RTD_F+", (2.0, 0), (1.8, 2.2), kind="smd"),
                        Pad("2", "GND", (-2.0, 0), (1.8, 2.2), kind="smd"),
                    ])
    u4 = Footprint("U4", "ADS1248", "Package_SO:TSSOP-28", 60.0, 60.0, 0.0, courtyard=_cy(6.0, 10.0),
                   pads=[Pad(str(i), "RTD_F+" if i == 1 else f"P{i}", (2.5, (i - 5) * 0.65), (1.2, 0.35), kind="smd")
                         for i in range(1, 10)])
    tracks = [
        {"net": "RTD_F+", "layer": "F.Cu", "width": 0.85, "points": [(90.0, 60.0), (82.0, 60.0)]},
        {"net": "RTD_F+", "layer": "F.Cu", "width": 0.20, "points": [(82.0, 60.0), (62.5, 57.4)]},
    ]
    b = _board([j2, d16, u4], width=100.0, height=95.0,
               nets=[Net("RTD_F+", "Default", 1), Net("GND", "Default", 2)], tracks=tracks)
    rep = lint.audit(b)
    assert not any(f["rule"] == "tvs_surge_trace_width" for f in rep["findings"])

    # DSN must NOT force net-wide 0.80 mm onto a TVS net that directly feeds fine-pitch IC U4
    sample_dsn = (
        '(pcb "t"\n  (resolution um 10)\n  (unit um)\n  (network\n'
        '    (net "RTD_F+" (pins J2-1 D16-1 U4-1))\n'
        '    (class kicad_default "RTD_F+" (rule (width 200) (clearance 150)))\n  )\n)\n'
    )
    _out_dsn, applied = route_dsn.enforce_tvs_and_power_width_floor(sample_dsn, b)
    assert "RTD_F+" not in applied

    # Shunt classification: 10K 2512 R23 is NOT hot; 1mR WSK2512 RS1 IS hot
    r23 = Footprint("R23", "10K", "Resistor_SMD:R_2512_6332Metric", 15.0, 15.0, 0.0, courtyard=_cy(7.5, 4.0))
    rs1 = Footprint("RS1", "1mR 1% 1W 4-terminal (Vishay WSK2512)", "Resistor_SMD:R_Shunt_Vishay_WSK2512",
                    30.0, 30.0, 0.0, courtyard=_cy(7.5, 4.5),
                    pads=[Pad(str(i), f"N{i}", (0, 0), (1.0, 1.0), kind="smd") for i in range(1, 5)])
    _, hot_refs = emc_safety.classify_instrumentation_thermal_parts(_board([r23, rs1]))
    assert "R23" not in hot_refs
    assert "RS1" in hot_refs

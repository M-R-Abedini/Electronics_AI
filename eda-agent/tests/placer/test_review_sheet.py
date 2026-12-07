# SPDX-License-Identifier: MIT
"""Unit tests for the read-only 1-page KiCad collaboration review sheet (Milestone 3)."""

from __future__ import annotations

from pathlib import Path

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
from eda_agent.placer.place import review_sheet


def _fp(
    ref: str,
    x: float,
    y: float,
    pads: list[tuple[str, str, tuple[float, float]]],
    *,
    locked: bool = False,
    value: str = "",
) -> Footprint:
    cy = [(-1.0, -1.0), (1.0, -1.0), (1.0, 1.0), (-1.0, 1.0)]
    return Footprint(
        ref=ref,
        uuid=f"u-{ref}",
        value=value or ref,
        lib_id="Test:FP",
        x=x,
        y=y,
        rotation=0.0,
        side="F",
        locked=locked,
        pads=[
            Pad(number=num, net=net, local=loc, size=(0.5, 0.5), layers=("F.Cu",), kind="smd")
            for num, net, loc in pads
        ],
        courtyard=Courtyard(source="file", polygons=[cy]),
    )


def _synthetic_board() -> tuple[Board, dict]:
    fps = [
        _fp("U1", 10.0, 10.0, [
            ("1", "USB_DP", (-0.8, 0.0)), ("2", "USB_DM", (-0.8, 0.8)),
            ("3", "XTAL_IN", (0.8, 0.0)), ("4", "XTAL_OUT", (0.8, 0.8)),
            ("5", "GND", (0.0, -0.8)), ("6", "+3V3", (0.0, 0.8)),
            ("7", "SIGA", (-0.8, -0.8)), ("8", "SIGB", (0.8, -0.8)),
        ]),
        _fp("Y1", 26.0, 10.0, [("1", "XTAL_IN", (-0.5, 0.0)), ("2", "XTAL_OUT", (0.5, 0.0))]),
        _fp("C1", 26.5, 11.5, [("1", "XTAL_IN", (-0.3, 0.0)), ("2", "GND", (0.3, 0.0))]),
        _fp("U2", 30.0, 30.0, [
            ("1", "SW1", (-0.5, 0.0)), ("2", "FB1", (0.5, 0.0)),
            ("3", "+5V", (0.0, 0.5)), ("4", "GND", (0.0, -0.5)),
        ]),
        _fp("L1", 42.0, 30.0, [("1", "SW1", (-0.5, 0.0)), ("2", "+3V3", (0.5, 0.0))]),
        _fp("R1", 31.5, 30.0, [("1", "FB1", (-0.3, 0.0)), ("2", "GND", (0.3, 0.0))]),
        _fp("J1", 2.0, 10.0, [("1", "USB_DP", (0.0, -0.4)), ("2", "USB_DM", (0.0, 0.4))], locked=True),
    ]
    nets = sorted({p.net for fp in fps for p in fp.pads if p.net})
    board = Board(
        name="demo_board",
        footprints=fps,
        outline=[Outline(outer=[(0.0, 0.0), (50.0, 0.0), (50.0, 40.0), (0.0, 40.0)])],
        outline_valid=True,
        board_area_mm2=2000.0,
        copper_layers=[
            CopperLayer("F.Cu", "F.Cu", 0),
            CopperLayer("In1.Cu", "In1.Cu", 1),
            CopperLayer("In2.Cu", "In2.Cu", 2),
            CopperLayer("B.Cu", "B.Cu", 3),
        ],
        stackup=Stackup("missing"),
        netclasses=[NetClass("Default", 0.15, 0.20, 0.50, 0.25)],
        nets=[Net(name=n, netclass="Default", pads=2) for n in nets],
        routing={
            # FB1 runs 0.3 mm parallel to SW1 -> triggers critical fb_near_sw lint finding!
            "tracks": [
                {"net": "SW1", "layer": "F.Cu", "width": 0.25, "points": [(29.5, 30.0), (41.5, 30.0)]},
                {"net": "FB1", "layer": "F.Cu", "width": 0.15, "points": [(30.5, 30.3), (35.0, 30.3)]},
            ],
            "vias": [],
        },
    )
    intent = {
        "parts": {
            "Y1": {"role": {"value": "crystal", "confidence": 0.9}, "target": {"value": {"ref": "U1"}, "confidence": 0.9}},
            "C1": {"role": {"value": "crystal_load_cap", "confidence": 0.9}, "target": {"value": {"ref": "Y1"}, "confidence": 0.9}},
            "U2": {"role": {"value": "converter_ic", "confidence": 0.9}},
            "L1": {"role": {"value": "converter_inductor", "confidence": 0.9}, "target": {"value": {"ref": "U2"}, "confidence": 0.9}},
            "R1": {"role": {"value": "converter_control", "confidence": 0.9}, "target": {"value": {"ref": "U2"}, "confidence": 0.9}},
            "J1": {"role": {"value": "connector", "confidence": 0.9}},
        },
        "blocks": [
            {"value": {"kind": "converter", "anchor": "U2", "members": ["U2", "L1", "R1"]}, "confidence": 0.9},
            {"value": {"kind": "crystal", "anchor": "Y1", "members": ["Y1", "C1"]}, "confidence": 0.9},
        ],
        "diff_pairs": [
            {"value": {"positive": "USB_DP", "negative": "USB_DM", "kind": "usb"}, "confidence": 0.9},
        ],
        "nets": {
            "SW1": {"class": {"value": "sw_node", "confidence": 0.9}},
            "FB1": {"class": {"value": "feedback", "confidence": 0.9}},
        },
    }
    return board, intent


def test_build_review_sheet_ranks_critical_lint_pair_and_crystal(tmp_path: Path) -> None:
    board, intent = _synthetic_board()
    pcb = tmp_path / "demo_board.kicad_pcb"
    pcb.write_text("(kicad_pcb)", encoding="utf-8")
    before_bytes = pcb.read_bytes()

    drc_report = {
        "unconnected_items": [{
            "items": [
                {"description": "Pad 1 [USB_DP] of J1 on F.Cu", "pos": {"x": 2.0, "y": 9.6}},
                {"description": "Pad 1 [USB_DP] of U1 on F.Cu", "pos": {"x": 9.2, "y": 10.0}},
            ]
        }],
        "violations": [],
    }
    route_report = {
        "metrics": {"coverage_pct": 88.5, "unrouted": 1, "vias": 4},
        "stages": {"drc": {"router_caused": 0, "new_non_routing": 0}},
    }

    out_md = tmp_path / "out" / "review.md"
    sheet = review_sheet.write_review_sheet(
        pcb,
        out_md,
        board=board,
        intent=intent,
        route_report=route_report,
        drc_report=drc_report,
        max_suggestions=3,
    )

    # Strictly read-only: source PCB file untouched
    assert pcb.read_bytes() == before_bytes
    assert sheet["read_only"] is True
    assert out_md.is_file()

    # Critical distances captured accurately
    assert sheet["critical_distances"]["crystals"][0]["crystal"] == "Y1"
    assert sheet["critical_distances"]["crystals"][0]["distance_mm"] == 16.0
    assert sheet["critical_distances"]["crystals"][0]["exceeds"] is True
    assert sheet["critical_distances"]["buck_inductors"][0]["inductor"] == "L1"
    assert sheet["critical_distances"]["buck_inductors"][0]["distance_mm"] == 12.0
    assert sheet["critical_distances"]["buck_inductors"][0]["exceeds"] is True

    # Suggestions ranked cleanly: critical lint -> open diff pair -> far crystal (buck merged via dedup!)
    sugs = sheet["suggestions"]
    assert len(sugs) == 3
    assert sugs[0]["priority"] == "critical"
    assert sugs[0]["category"] == "lint:fb_near_sw"
    assert set(sugs[0]["refs"]) == {"U2", "L1", "R1"}
    assert sugs[1]["category"] == "open_diff_pair"
    assert "J1" not in sugs[1]["refs"]  # locked connector excluded from ECO cluster
    assert "U1" in sugs[1]["refs"]
    assert sugs[2]["category"] == "crystal_placement"
    assert set(sugs[2]["refs"]) == {"Y1", "C1"}

    # Every suggestion encodes exact placer__place_cluster Safe ECO contract
    for s in sugs:
        assert s["mcp_call"]["tool"] == "placer__place_cluster"
        args = s["mcp_call"]["arguments"]
        assert args["board_path"] == str(pcb)
        assert args["preserve_routing"] == "outside_cluster"
        assert args["route"] is True
        assert 'preserve_routing="outside_cluster"' in s["command_preview"]
        assert "route=True" in s["command_preview"]

    md = out_md.read_text(encoding="utf-8")
    assert "# KiCad Review Sheet: demo_board" in md
    assert "placer__place_cluster(" in md
    assert "fb_near_sw" in md
    assert "USB_DP/USB_DM" in md
    assert "Y1" in md


def test_diagnose_service_include_review_sheet_opt_in(tmp_path: Path, monkeypatch) -> None:
    import json

    from eda_agent.placer.mcp import PlacerService

    board, intent = _synthetic_board()
    pcb = tmp_path / "demo_board.kicad_pcb"
    pcb.write_text("(kicad_pcb)", encoding="utf-8")
    before_bytes = pcb.read_bytes()

    intent_path = tmp_path / "demo_board.design_intent.json"
    intent_path.write_text(json.dumps(intent), encoding="utf-8")

    drc_path = tmp_path / "demo_board.drc.json"
    drc_path.write_text(
        json.dumps({
            "coordinate_units": "mm",
            "unconnected_items": [{
                "items": [
                    {"description": "Pad 1 [USB_DP] of J1 on F.Cu", "pos": {"x": 2.0, "y": 9.6}},
                    {"description": "Pad 1 [USB_DP] of U1 on F.Cu", "pos": {"x": 9.2, "y": 10.0}},
                ]
            }],
            "violations": [],
        }),
        encoding="utf-8",
    )
    report_path = tmp_path / "run_report.json"
    report_path.write_text(
        json.dumps({
            "kind": "route_check",
            "inputs": {"board": {"path": str(pcb)}, "intent": {"path": str(intent_path)}},
            "artifacts": {"routed_board": str(pcb)},
            "metrics": {"coverage_pct": 88.5, "unrouted": 1, "vias": 4, "router_stop": "completed"},
            "stages": {"drc": {"router_caused": 0, "new_non_routing": 0}},
            "failures": [],
        }),
        encoding="utf-8",
    )

    monkeypatch.setattr("eda_agent.placer.diagnose.read_board", lambda *_a, **_kw: board)
    monkeypatch.setattr("eda_agent.placer.diagnose.resolve", lambda *_a, **_kw: (intent, {"sha256": ""}))

    svc = PlacerService(data_dir=tmp_path / "runs")
    tools = {t["name"]: t for t in svc.list_tools()}
    assert len(tools) == 11
    assert "include_review_sheet" in tools["diagnose"]["inputSchema"]["properties"]

    res_default = svc.diagnose(str(report_path), include_images=False)
    assert isinstance(res_default, dict)
    assert "review_sheet" not in res_default

    res_with_rs = svc.diagnose(str(report_path), include_images=False, include_review_sheet=True)
    assert isinstance(res_with_rs, dict)
    rs = res_with_rs["review_sheet"]
    assert rs["read_only"] is True
    assert rs["summary"]["board_name"] == "demo_board"
    assert len(rs["suggestions"]) == 3
    assert "# KiCad Review Sheet: demo_board" in rs["markdown"]
    assert pcb.read_bytes() == before_bytes


def test_review_sheet_cli_writes_markdown_and_json(tmp_path: Path, monkeypatch, capsys) -> None:
    import json

    board, intent = _synthetic_board()
    pcb = tmp_path / "cli_board.kicad_pcb"
    pcb.write_text("(kicad_pcb)", encoding="utf-8")
    intent_path = tmp_path / "intent.json"
    intent_path.write_text(json.dumps(intent), encoding="utf-8")
    out_md = tmp_path / "review.md"

    monkeypatch.setattr(review_sheet, "read_board", lambda *_a, **_kw: board)

    rc = review_sheet.main([str(pcb), "--intent", str(intent_path), "--out", str(out_md), "--json"])
    assert rc == 0
    assert out_md.is_file()
    payload = json.loads(capsys.readouterr().out)
    assert payload["read_only"] is True
    assert payload["markdown_path"] == str(out_md)
    assert payload["suggestions"]

# SPDX-License-Identifier: Apache-2.0
"""End-to-end registration and contract tests for Phase 3 & Phase 4 MCP tools."""

from __future__ import annotations

import asyncio
from pathlib import Path

from eda_agent.parts_hub.iran_index import IranSlugIndex
from eda_agent.tools import metadata as M
from eda_agent.tools import register_backend
from mcp.server.fastmcp import FastMCP

PARTS_HUB_TOOLS = {
    "part_hub_refresh_iran_index",
    "part_hub_search_iran",
    "part_hub_audit_bom_dual_currency",
    "part_hub_find_substitutes",
}

KICAD_PHASE4_TOOLS = {
    "kicad_generate_ipc7351_footprint",
    "kicad_generate_multi_unit_symbol",
    "kicad_fab_release",
    "kicad_sch_macro_edit",
    "kicad_audit_schematic_rules",
    "kicad_spice_simulate_isolated",
}


def _registered_map(backend: str) -> dict:
    captured: dict = {}

    class _Capture:
        def tool(self, *a, **k):
            def deco(fn):
                captured[fn.__name__] = fn
                return fn

            return deco

    register_backend(_Capture(), backend, "full")
    return captured


def test_phase3_and_phase4_tools_register_on_expected_backends() -> None:
    mcp_kicad = FastMCP("test-kicad")
    register_backend(mcp_kicad, "kicad", "full")
    kicad_names = {t.name for t in asyncio.run(mcp_kicad.list_tools())}
    assert PARTS_HUB_TOOLS <= kicad_names
    assert KICAD_PHASE4_TOOLS <= kicad_names

    mcp_altium = FastMCP("test-altium")
    register_backend(mcp_altium, "altium", "full")
    altium_names = {t.name for t in asyncio.run(mcp_altium.list_tools())}
    assert PARTS_HUB_TOOLS <= altium_names

    # Metadata classification checks
    assert M.tool_metadata("part_hub_refresh_iran_index")["interaction"] == M.SILENT
    for ro in ("part_hub_search_iran", "part_hub_audit_bom_dual_currency", "part_hub_find_substitutes"):
        rec = M.tool_metadata(ro)
        assert rec["category"] == "parts"
        assert rec["maturity"] == M.OFFLINE
        assert rec["interaction"] == M.READONLY


def test_parts_hub_mcp_tools_execute_offline_end_to_end(tmp_path: Path) -> None:
    tools = _registered_map("kicad")

    db_path = tmp_path / "iran.db"
    idx = IranSlugIndex(db_path)
    idx.index_from_xml_blobs(
        javan_product_xmls=[
            (
                "<urlset>"
                "<url><loc>https://www.javanelec.com/shop/product/1/yageo/resistor-4-7kohms-1206-5-smd/%D9%85%D9%82%D8%A7%D9%88%D9%85%D8%AA-4-7-%DA%A9%DB%8C%D9%84%D9%88-1206</loc></url>"
                "<url><loc>https://www.javanelec.com/shop/product/2/murata/capacitor-100nf-0603-x7r-50v-smd</loc></url>"
                "</urlset>"
            )
        ]
    )

    search_res = asyncio.run(
        tools["part_hub_search_iran"](
            query="resistor 4.7kOhm 1206",
            hydrate_top=0,
            expected_category="resistor",
            db_path=str(db_path),
        )
    )
    assert search_res["ok"] is True
    assert search_res["slug_hit_count"] >= 1
    assert "4 7kohms" in search_res["slug_hits"][0]["title_en"]

    bom_csv = (
        "Designator,Qty,Value,Footprint\n"
        "R1,2,4k7,Resistor_SMD:R_1206_3216Metric\n"
        "C1,4,0.1uF/25V,Capacitor_SMD:C_0603_1608Metric\n"
    )
    bom_res = asyncio.run(
        tools["part_hub_audit_bom_dual_currency"](
            bom_csv=bom_csv,
            board_qty=2,
            hydrate_limit_per_line=0,
            db_path=str(db_path),
        )
    )
    assert bom_res["ok"] is True
    assert bom_res["line_count"] == 2
    assert bom_res["coverage"]["iran_tier1_slug_matched_lines"] == 2

    sub_res = asyncio.run(
        tools["part_hub_find_substitutes"](
            original={"mpn": "CL10B104KB8NNNC", "package": "0603", "specs": {"capacitance": "100nF", "voltage": "50V"}},
            candidates=[{"mpn": "GRM188R71H104KA93D", "package": "0603", "specs": {"capacitance": "100nF", "voltage": "50V"}}],
            subcategory="MLCC",
        )
    )
    assert sub_res["ok"] is True
    assert sub_res["total_evaluated"] == 1


def test_kicad_phase4_mcp_tools_execute_end_to_end(tmp_path: Path) -> None:
    tools = _registered_map("kicad")

    # 1. IPC-7351B footprint synthesis (zero F.Silkscreen, uses F.SilkS)
    fp_path = tmp_path / "R_0603_IPC.kicad_mod"
    fp_res = asyncio.run(
        tools["kicad_generate_ipc7351_footprint"](
            family="chip_passive",
            name="R_0603_IPC",
            params={"preset": "0603", "density": "N"},
            output_path=str(fp_path),
            verify_no_rescue=True,
        )
    )
    assert fp_res["ok"] is True
    assert fp_path.is_file()
    assert "F.SilkS" in fp_res["sexpr"]
    assert "F.Silkscreen" not in fp_res["sexpr"]
    if fp_res["rescue_verification"] and fp_res["rescue_verification"].get("checked"):
        assert fp_res["rescue_verification"]["rescue_count"] == 0

    # 2. Multi-unit symbol synthesis
    sym_path = tmp_path / "DUAL_OPAMP.kicad_sym"
    sym_res = asyncio.run(
        tools["kicad_generate_multi_unit_symbol"](
            name="DUAL_OPAMP",
            units=[
                {
                    "unit_index": 1,
                    "title": "ChA",
                    "pins": [
                        {"number": "1", "name": "OUTA", "electrical_type": "output", "side": "right"},
                        {"number": "2", "name": "INA-", "electrical_type": "input", "side": "left"},
                        {"number": "3", "name": "INA+", "electrical_type": "input", "side": "left"},
                    ],
                },
                {
                    "unit_index": 2,
                    "title": "Power",
                    "pins": [
                        {"number": "8", "name": "V+", "electrical_type": "power_in", "side": "top"},
                        {"number": "4", "name": "V-", "electrical_type": "power_in", "side": "bottom"},
                    ],
                },
            ],
            output_path=str(sym_path),
            verify_svg=True,
        )
    )
    assert sym_res["ok"] is True
    assert sym_res["unit_count"] == 2
    assert sym_path.is_file()

    # 3. Schematic macro edit + 12-rule schlint audit
    sch_path = tmp_path / "mini.kicad_sch"
    sch_path.write_text(
        '(kicad_sch (version 20250114) (generator "test") (uuid "00000000-0000-0000-0000-000000000001")\n'
        '  (paper "A4")\n'
        '  (symbol (lib_id "Device:R") (at 100 100 0) (unit 1)\n'
        '    (uuid "00000000-0000-0000-0000-000000000002")\n'
        '    (property "Reference" "R1" (at 100 98 0))\n'
        '    (property "Value" "10k" (at 100 102 0))\n'
        '    (property "Footprint" "Resistor_SMD:R_0603_1608Metric" (at 100 104 0))\n'
        '  )\n'
        ')\n',
        encoding="utf-8",
    )
    macro_res = asyncio.run(
        tools["kicad_sch_macro_edit"](
            sch_path=str(sch_path),
            ops=[{"op": "set_property", "ref": "R1", "name": "Value", "value": "4.7k"}],
            verify_delta_erc=False,
        )
    )
    assert macro_res["ok"] is True
    assert "4.7k" in sch_path.read_text(encoding="utf-8")

    audit_res = asyncio.run(tools["kicad_audit_schematic_rules"](sch_path=str(sch_path)))
    assert audit_res["ok"] is True
    assert "findings" in audit_res

    # 4. Isolated ngspice.dll simulation (if ngspice.dll is available on host)
    spice_res = asyncio.run(
        tools["kicad_spice_simulate_isolated"](
            netlist="* RC divider\nV1 in 0 DC 5\nR1 in out 1k\nR2 out 0 1k\n.op\n.end\n",
            mode="raw",
        )
    )
    assert isinstance(spice_res, dict) and "ok" in spice_res
    if spice_res["ok"]:
        vecs = spice_res.get("vectors") or {}
        assert any("out" in k.lower() for k in vecs)

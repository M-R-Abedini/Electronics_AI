"""Wire-first schematic generation (core/kicad_schematic_wired.py).

The rule under test: parts are connected by real wires. Labels appear only for nets
that leave the sheet (global labels), for a named single-pin net, or as a fallback
for a net that cannot be wired cleanly; power and ground use power symbols.
KiCad's own netlist export is the judge of connectivity.
"""

from __future__ import annotations

import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

pytestmark = pytest.mark.kicad_libs


@pytest.fixture(scope="module")
def kicad_cli():
    from eda_agent.libimport.providers.kicad_local import _symbol_dir

    root = _symbol_dir()
    if root is None:
        pytest.skip("no KiCad installation found")
    for candidate in (root.parents[2] / "bin" / "kicad-cli.exe", root.parents[2] / "bin" / "kicad-cli"):
        if candidate.is_file():
            return candidate
    pytest.skip(f"kicad-cli not found near {root}")


@pytest.fixture(scope="module")
def libs(kicad_cli):
    from eda_agent.core.kicad_symbol import extract_symbol, standard_symbol_dirs

    dirs = standard_symbol_dirs(str(kicad_cli))
    wanted = ["Device:R", "Device:C", "Amplifier_Operational:OP07", "Connector_Generic:Conn_01x03",
              "Device:R_Potentiometer_Trim", "power:GND", "power:+12V", "Isolator:LTV-847"]
    out = {lid: extract_symbol(lid, dirs) for lid in wanted}
    missing = [k for k, v in out.items() if not v]
    if missing:
        pytest.skip(f"standard symbols missing: {missing}")
    return out


PART_LIBS = {"R1": "Device:R", "R2": "Device:R", "R3": "Device:R", "C1": "Device:C",
             "U1": "Amplifier_Operational:OP07", "J1": "Connector_Generic:Conn_01x03",
             "RV1": "Device:R_Potentiometer_Trim"}
NETS = {
    "+12V": [("J1", 1), ("R1", 1), ("U1", 7), ("RV1", 2)],
    "GND": [("J1", 3), ("R2", 2), ("C1", 2), ("U1", 4)],
    "DIV": [("R1", 2), ("R2", 1), ("U1", 3)],
    "SENSE": [("J1", 2), ("R3", 1)],
    "FB": [("U1", 2), ("U1", 6), ("R3", 2), ("C1", 1)],
    "NULL1": [("U1", 1), ("RV1", 1)],
    "NULL8": [("U1", 8), ("RV1", 3)],
}


def _nets(spec):
    return [{"name": n, "nodes": [{"refdes": r, "pin": str(p)} for r, p in pins]} for n, pins in spec.items()]


def _kicad_nets(cli: Path, sch: Path, tmp: Path) -> dict[str, frozenset]:
    xml = tmp / "net.xml"
    subprocess.run([str(cli), "sch", "export", "netlist", "--format", "kicadxml", "-o", str(xml), str(sch)],
                   capture_output=True, text=True, timeout=180)
    assert xml.is_file(), "kicad-cli wrote no netlist"
    out = {}
    for net in ET.parse(xml).iter("net"):
        nodes = frozenset((n.get("ref"), n.get("pin")) for n in net.iter("node"))
        if len(nodes) > 1:
            out[net.get("name").lstrip("/")] = nodes
    return out


def _wires(text: str):
    from eda_agent.libimport.kicad.sexpr import find, find_all, loads

    segs = []
    for w in find_all(loads(text), "wire"):
        xy = find_all(find(w, "pts"), "xy")
        segs.append(((float(xy[0][1]), float(xy[0][2])), (float(xy[1][1]), float(xy[1][2]))))
    return segs


def _collinear_overlaps(segs) -> int:
    count = 0
    for i, (a, b) in enumerate(segs):
        for c, d in segs[i + 1:]:
            if a[0] == b[0] == c[0] == d[0]:
                lo, hi = max(min(a[1], b[1]), min(c[1], d[1])), min(max(a[1], b[1]), max(c[1], d[1]))
                count += hi - lo > 1e-6
            elif a[1] == b[1] == c[1] == d[1]:
                lo, hi = max(min(a[0], b[0]), min(c[0], d[0])), min(max(a[0], b[0]), max(c[0], d[0]))
                count += hi - lo > 1e-6
    return count


@pytest.mark.parametrize("hints", [True, False])
def test_wired_sheet_matches_netlist_and_uses_wires(kicad_cli, libs, tmp_path, hints):
    from eda_agent.core.kicad_schematic_audit import audit_schematic_geometry
    from eda_agent.core.kicad_schematic_wired import build_wired_schematic
    from eda_agent.libimport.kicad.sexpr import find_all, loads

    parts = [{"refdes": r, "value": r} for r in PART_LIBS]
    placement = {"J1": {"x": 60, "y": 80}, "R1": {"x": 90, "y": 60}, "R2": {"x": 90, "y": 100},
                 "U1": {"x": 140, "y": 80}, "R3": {"x": 110, "y": 130}, "C1": {"x": 150, "y": 130},
                 "RV1": {"x": 140, "y": 50}} if hints else None
    text, report = build_wired_schematic(
        parts, _nets(NETS), symbols=dict(libs), part_symbol=PART_LIBS, project="w", placement=placement,
        power_nets={"+12V": "power:+12V", "GND": "power:GND"}, global_nets={"SENSE"})
    tree = loads(text)
    # Wires, not labels: only the cross-sheet net carries a label.
    assert report["label_mode_nets"] == []
    assert find_all(tree, "label") == []
    assert {g[1] for g in find_all(tree, "global_label")} == {"SENSE"}
    assert len(find_all(tree, "wire")) >= 15
    assert find_all(tree, "junction"), "a 3-way net needs a junction dot"
    power_values = {s for s in text.split('(property "Value" "')[1:]}
    assert any(v.startswith("GND\"") for v in power_values) and any(v.startswith("+12V\"") for v in power_values)
    assert _collinear_overlaps(_wires(text)) == 0
    assert audit_schematic_geometry(text)["ok"]
    sch = tmp_path / "w.kicad_sch"
    sch.write_text(text, encoding="utf-8")
    got = _kicad_nets(kicad_cli, sch, tmp_path)
    want = {n: frozenset((r, str(p)) for r, p in pins) for n, pins in NETS.items()}
    assert set(got.values()) == set(want.values())


def test_wired_hierarchy_labels_only_between_sheets(kicad_cli, libs, tmp_path):
    from eda_agent.core.kicad_schematic_audit import repair_hierarchical_sheet_instances
    from eda_agent.core.kicad_schematic_wired import build_wired_hierarchy
    from eda_agent.libimport.kicad.sexpr import find_all, loads

    sheet = {"J1": "input", "R3": "input", "R1": "amp", "R2": "amp", "U1": "amp", "C1": "amp", "RV1": "amp"}
    parts = [{"refdes": r, "value": r, "sheet": sheet[r]} for r in PART_LIBS]
    files, report = build_wired_hierarchy(
        parts, _nets(NETS), symbols=dict(libs), part_symbol=PART_LIBS, project="h", title="h",
        power_nets={"+12V": "power:+12V", "GND": "power:GND"})
    assert set(files) == {"h.kicad_sch", "input.kicad_sch", "amp.kicad_sch"}
    # FB runs R3 (input) -> U1/C1 (amp): the only signal net that crosses sheets.
    assert report["global_nets"] == ["FB"]
    for name in ("input.kicad_sch", "amp.kicad_sch"):
        tree = loads(files[name])
        assert {g[1] for g in find_all(tree, "global_label")} <= {"FB"}
        assert find_all(tree, "label") == []
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    repair_hierarchical_sheet_instances(tmp_path / "h.kicad_sch", project_name="h")
    got = _kicad_nets(kicad_cli, tmp_path / "h.kicad_sch", tmp_path)
    want = {frozenset((r, str(p)) for r, p in pins) for pins in NETS.values()}
    assert set(got.values()) == want


def test_name_tags_keep_net_names_without_changing_connectivity(kicad_cli, libs, tmp_path):
    from eda_agent.core.kicad_schematic_wired import build_wired_schematic
    from eda_agent.libimport.kicad.sexpr import find_all, loads

    parts = [{"refdes": r, "value": r} for r in PART_LIBS]
    text, report = build_wired_schematic(
        parts, _nets(NETS), symbols=dict(libs), part_symbol=PART_LIBS, project="t",
        power_nets={"+12V": "power:+12V", "GND": "power:GND"}, tag_nets=["DIV", "FB"])
    assert sorted(report["name_tags"]) == ["DIV", "FB"]
    assert sorted(lbl[1] for lbl in find_all(loads(text), "label")) == ["DIV", "FB"]
    sch = tmp_path / "t.kicad_sch"
    sch.write_text(text, encoding="utf-8")
    got = _kicad_nets(kicad_cli, sch, tmp_path)
    assert got["DIV"] == frozenset((r, str(p)) for r, p in NETS["DIV"])
    assert got["FB"] == frozenset((r, str(p)) for r, p in NETS["FB"])
    want = {frozenset((r, str(p)) for r, p in pins) for pins in NETS.values()}
    assert set(got.values()) == want


def test_wired_multi_unit_part(kicad_cli, libs, tmp_path):
    from eda_agent.core.kicad_schematic_wired import build_wired_schematic

    parts = [{"refdes": "IC1", "value": "LTV-847", "unit": u} for u in (1, 4)] + \
            [{"refdes": "R1", "value": "470"}, {"refdes": "R2", "value": "10k"}]
    nets = {"A": [("R1", 2), ("IC1", 1)], "K": [("IC1", 2), ("IC1", 8)], "B": [("R2", 1), ("IC1", 7)],
            "OUT": [("IC1", 9), ("IC1", 15)]}
    text, report = build_wired_schematic(
        parts, _nets(nets), symbols=dict(libs), part_symbol={"IC1": "Isolator:LTV-847", "R1": "Device:R",
                                                             "R2": "Device:R"}, project="m")
    assert report["label_mode_nets"] == []
    sch = tmp_path / "m.kicad_sch"
    sch.write_text(text, encoding="utf-8")
    got = _kicad_nets(kicad_cli, sch, tmp_path)
    want = {frozenset((r, str(p)) for r, p in pins) for pins in nets.values()}
    assert set(got.values()) == want


def test_plan_accepts_units_and_placement_hints():
    from pydantic import ValidationError

    from eda_agent.design.plan import DesignPlan

    base = {"spec": "t", "summary": "t", "sheets": [{"name": "main"}], "zones": [],
            "nets": [{"name": "N", "pins": [{"refdes": "IC1", "pin": "1"}, {"refdes": "IC1", "pin": "7"}]}],
            "bom": [], "design_rules": [], "open_questions": []}
    ok = dict(base, parts=[{"refdes": "IC1", "lib_ref": "Isolator:LTV-847", "unit": 1, "x_mm": 50, "y_mm": 40},
                           {"refdes": "IC1", "lib_ref": "Isolator:LTV-847", "unit": 4, "rotation": 90}])
    plan = DesignPlan.model_validate(ok)
    assert [p.unit for p in plan.parts] == [1, 4]
    with pytest.raises(ValidationError):
        DesignPlan.model_validate(dict(base, parts=[{"refdes": "IC1", "lib_ref": "X:Y"},
                                                    {"refdes": "IC1", "lib_ref": "X:Y"}]))


def _kicad_erc(cli: Path, sch: Path, tmp: Path) -> list[dict]:
    import json

    out = tmp / f"{sch.stem}.erc.json"
    subprocess.run([str(cli), "sch", "erc", "--format", "json", "--severity-all", "-o", str(out), str(sch)],
                   capture_output=True, text=True, timeout=180)
    assert out.is_file(), "kicad-cli wrote no ERC report"
    data = json.loads(out.read_text(encoding="utf-8"))
    return [v for sheet in data.get("sheets", []) for v in sheet.get("violations", [])]


def test_default_power_symbol_keeps_net_semantics():
    from eda_agent.core.kicad_schematic_wired import default_power_symbol

    assert default_power_symbol("GND") == "power:GND"
    assert default_power_symbol("AGND") == "power:GNDA"
    assert default_power_symbol("DGND") == "power:GNDD"
    assert default_power_symbol("PGND") == "power:GNDPWR"
    assert default_power_symbol("+5V") == "power:+5V"
    assert default_power_symbol("12V") == "power:+12V"
    assert default_power_symbol("VBAT") == "power:VCC"
    assert default_power_symbol("RETURN", ground=True) == "power:GND"


def test_wired_schematic_and_hierarchy_pass_structural_kicad_erc(kicad_cli, libs, tmp_path):
    """Real KiCad ERC must find zero wiring, off-grid, dangling, or duplicate-ref errors."""
    from eda_agent.core.kicad_schematic_audit import repair_hierarchical_sheet_instances
    from eda_agent.core.kicad_schematic_wired import build_wired_hierarchy, build_wired_schematic

    structural_bad = {
        "pin_not_connected",
        "wire_dangling",
        "label_dangling",
        "endpoint_off_grid",
        "duplicate_reference",
        "unannotated",
        "multiple_net_names",
        "global_label_dangling",
        "hier_label_mismatch",
    }
    # 1. Single-sheet wired schematic
    parts = [{"refdes": r, "value": r} for r in PART_LIBS]
    text, _ = build_wired_schematic(
        parts, _nets(NETS), symbols=dict(libs), part_symbol=PART_LIBS, project="erc1",
        power_nets={"+12V": "power:+12V", "GND": "power:GND"},
    )
    single_sch = tmp_path / "erc1.kicad_sch"
    single_sch.write_text(text, encoding="utf-8")
    viols_single = _kicad_erc(kicad_cli, single_sch, tmp_path)
    bad_single = [v for v in viols_single if v.get("type") in structural_bad]
    assert not bad_single, f"Single-sheet ERC structural violations: {bad_single}"

    # 2. Multi-sheet wired hierarchy
    h_dir = tmp_path / "hier"
    h_dir.mkdir()
    h_parts = [
        {"refdes": r, "value": r, "sheet": "input" if r in ("J1", "R1", "R2", "R3") else "amp"}
        for r in PART_LIBS
    ]
    files, _ = build_wired_hierarchy(
        h_parts, _nets(NETS), symbols=dict(libs), part_symbol=PART_LIBS, project="erc_h",
        power_nets={"+12V": "power:+12V", "GND": "power:GND"}, sheet_order=["input", "amp"],
    )
    for name, content in files.items():
        (h_dir / name).write_text(content, encoding="utf-8")
    repair_hierarchical_sheet_instances(h_dir / "erc_h.kicad_sch", project_name="erc_h")
    viols_hier = _kicad_erc(kicad_cli, h_dir / "erc_h.kicad_sch", h_dir)
    bad_hier = [v for v in viols_hier if v.get("type") in structural_bad]
    assert not bad_hier, f"Hierarchy ERC structural violations: {bad_hier}"

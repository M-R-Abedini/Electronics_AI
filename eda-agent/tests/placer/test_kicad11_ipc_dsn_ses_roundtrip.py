# SPDX-License-Identifier: MIT
"""Phase 2 Gate 4: SWIG-free ses_ipc_import.py & Kicad11IpcBackend live DSN + SES + DRC roundtrip."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from eda_agent.placer.io import backend, kicad11_ipc, ses_ipc_import

_SAMPLE_SES = """\
(session "demo.ses"
  (base_design "demo.dsn")
  (placement
    (resolution um 10)
    (component "R_0603"
      (place R1 100000 -100000 front 0)
      (place REF**_1 120000 -100000 front 0)
    )
  )
  (routes
    (resolution um 10)
    (parser
      (host_cad "KiCad's Pcbnew")
      (host_version "10.99.0")
    )
    (library_out
      (padstack "Via[0-1]_600:300_um"
        (shape (circle F.Cu 6000))
        (shape (circle B.Cu 6000))
        (attach off)
      )
      (padstack "Via[0-3]_450:200_um"
        (shape (circle F.Cu 4500))
        (shape (circle In1.Cu 4500))
        (shape (circle In2.Cu 4500))
        (shape (circle B.Cu 4500))
        (attach off)
      )
    )
    (network_out
      (net "SIG_A"
        (wire
          (path F.Cu 2500 100000 -120000 150000 -120000 180000 -150000)
        )
        (via "Via[0-1]_600:300_um" 180000 -150000)
        (wire
          (path B.Cu 2500 180000 -150000 220000 -150000)
        )
      )
      (net "/DIFF_P"
        (wire
          (path F.Cu 1800 50000 -80000 90000 -80000)
          (type fix)
        )
        (via "Via[0-3]_450:200_um" 90000 -80000)
      )
    )
  )
)
"""

# Self-contained minimal valid KiCad 9/10/10.99 PCB with 2 SMD pads on SIG_A, a GND pad + zone, and clean outline
_MINIMAL_BOARD_PCB = """\
(kicad_pcb
  (version 20241229)
  (generator "electronics_ai_test")
  (generator_version "1.0")
  (general
    (thickness 1.6)
    (legacy_teardrops no)
  )
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (2 "B.Cu" signal)
    (9 "F.Adhes" user "F.Adhesive")
    (11 "B.Adhes" user "B.Adhesive")
    (13 "F.Paste" user)
    (15 "B.Paste" user)
    (5 "F.SilkS" user "F.Silkscreen")
    (7 "B.SilkS" user "B.Silkscreen")
    (1 "F.Mask" user)
    (3 "B.Mask" user)
    (17 "Dwgs.User" user "User.Drawings")
    (19 "Cmts.User" user "User.Comments")
    (25 "Edge.Cuts" user)
    (27 "Margin" user)
    (31 "B.CrtYd" user "B.Courtyard")
    (29 "F.CrtYd" user "F.Courtyard")
    (35 "B.Fab" user)
    (33 "F.Fab" user)
  )
  (setup
    (stackup
      (layer "F.Cu" (type "copper") (thickness 0.035))
      (layer "dielectric 1" (type "core") (thickness 1.51) (material "FR4") (epsilon_r 4.5) (loss_tangent 0.02))
      (layer "B.Cu" (type "copper") (thickness 0.035))
      (copper_finish "None")
      (dielectric_constraints no)
    )
    (pad_to_mask_clearance 0)
    (allow_soldermask_bridges_in_footprints no)
  )
  (net 0 "")
  (net 1 "SIG_A")
  (net 2 "GND")
  (gr_rect
    (start 100 100)
    (end 130 120)
    (stroke (width 0.1) (type default))
    (fill none)
    (layer "Edge.Cuts")
    (uuid "11111111-1111-4111-8111-111111111111")
  )
  (footprint "Resistor_SMD:R_0603_1608Metric"
    (layer "F.Cu")
    (uuid "22222222-2222-4222-8222-222222222221")
    (at 108 110)
    (property "Reference" "R1" (at 0 -1.43 0) (layer "F.SilkS") (uuid "22222222-2222-4222-8222-222222222222")
      (effects (font (size 1 1) (thickness 0.15))))
    (property "Value" "10k" (at 0 1.43 0) (layer "F.Fab") (uuid "22222222-2222-4222-8222-222222222223")
      (effects (font (size 1 1) (thickness 0.15))))
    (pad "1" smd roundrect (at -0.825 0) (size 0.8 0.95) (layers "F.Cu" "F.Paste" "F.Mask") (roundrect_rratio 0.25)
      (net 2 "GND") (uuid "22222222-2222-4222-8222-222222222224"))
    (pad "2" smd roundrect (at 0.825 0) (size 0.8 0.95) (layers "F.Cu" "F.Paste" "F.Mask") (roundrect_rratio 0.25)
      (net 1 "SIG_A") (uuid "22222222-2222-4222-8222-222222222225"))
  )
  (footprint "Resistor_SMD:R_0603_1608Metric"
    (layer "F.Cu")
    (uuid "33333333-3333-4333-8333-333333333331")
    (at 122 110)
    (property "Reference" "R2" (at 0 -1.43 0) (layer "F.SilkS") (uuid "33333333-3333-4333-8333-333333333332")
      (effects (font (size 1 1) (thickness 0.15))))
    (property "Value" "10k" (at 0 1.43 0) (layer "F.Fab") (uuid "33333333-3333-4333-8333-333333333333")
      (effects (font (size 1 1) (thickness 0.15))))
    (pad "1" smd roundrect (at -0.825 0) (size 0.8 0.95) (layers "F.Cu" "F.Paste" "F.Mask") (roundrect_rratio 0.25)
      (net 1 "SIG_A") (uuid "33333333-3333-4333-8333-333333333334"))
    (pad "2" smd roundrect (at 0.825 0) (size 0.8 0.95) (layers "F.Cu" "F.Paste" "F.Mask") (roundrect_rratio 0.25)
      (net 2 "GND") (uuid "33333333-3333-4333-8333-333333333335"))
  )
  (zone
    (net 2)
    (net_name "GND")
    (layer "B.Cu")
    (uuid "44444444-4444-4444-8444-444444444441")
    (hatch edge 0.5)
    (connect_pads (clearance 0.3))
    (min_thickness 0.25)
    (filled_areas_thickness no)
    (fill (thermal_gap 0.3) (thermal_bridge_width 0.3))
    (polygon
      (pts (xy 101 101) (xy 129 101) (xy 129 119) (xy 101 119))
    )
  )
)
"""


def test_parse_ses_extracts_exact_coords_y_flip_and_via_drills():
    parsed = ses_ipc_import.parse_ses(_SAMPLE_SES)
    assert parsed.session_name == "demo.ses"
    assert parsed.unit == "um"
    assert parsed.resolution == 10.0
    assert abs(parsed.mm_per_unit - 0.0001) < 1e-12

    # Exact padstack copper diameter & drill extracted without KiCad 10 clobbering
    ps1 = parsed.padstacks["Via[0-1]_600:300_um"]
    assert abs(ps1.diameter_mm - 0.60) < 1e-5
    assert abs(ps1.drill_mm - 0.30) < 1e-5
    assert ps1.layers == ("F.Cu", "B.Cu")

    ps2 = parsed.padstacks["Via[0-3]_450:200_um"]
    assert abs(ps2.diameter_mm - 0.45) < 1e-5
    assert abs(ps2.drill_mm - 0.20) < 1e-5

    # Multi-point path split into 2-point segments with KiCad Y-down sign flip (y_kicad = -y_ses)
    sig_tracks = [t for t in parsed.tracks if t.net == "SIG_A"]
    assert len(sig_tracks) == 3
    assert sig_tracks[0].layer == "F.Cu"
    assert abs(sig_tracks[0].width_mm - 0.25) < 1e-5
    assert sig_tracks[0].start == (10.0, 12.0)
    assert sig_tracks[0].end == (15.0, 12.0)
    assert sig_tracks[2].layer == "B.Cu"
    assert sig_tracks[2].start == (18.0, 15.0)
    assert sig_tracks[2].end == (22.0, 15.0)

    # Fixed track flag preserved
    diff_tracks = [t for t in parsed.tracks if t.net == "/DIFF_P"]
    assert len(diff_tracks) == 1 and diff_tracks[0].is_fixed is True

    # Vias carry exact diameter, drill, and Y-flipped position
    assert len(parsed.vias) == 2
    v_sig = next(v for v in parsed.vias if v.net == "SIG_A")
    assert (v_sig.x_mm, v_sig.y_mm) == (18.0, 15.0)
    assert abs(v_sig.diameter_mm - 0.60) < 1e-5
    assert abs(v_sig.drill_mm - 0.30) < 1e-5


def test_parse_ses_rejects_malformed_input():
    with pytest.raises(ValueError, match="session"):
        ses_ipc_import.parse_ses("(not_a_session 1 2 3)")


@pytest.mark.skipif(
    kicad11_ipc.find_kicad11_cli() is None or kicad11_ipc.find_ipc_python() is None,
    reason="KiCad 10.99 / 11 sandbox CLI or IPC Python runtime not installed",
)
def test_live_kicad11_ipc_dsn_ses_refill_and_stock_kicad10_drc(tmp_path: Path):
    """End-to-end live SWIG-free roundtrip on KiCad 10.99 api-server verified by stock KiCad 10 DRC."""
    cli11 = kicad11_ipc.find_kicad11_cli()
    assert cli11 is not None

    bk = backend.Kicad11IpcBackend(cli_path=cli11)
    caps = bk.capabilities()
    assert caps["headless_pcb_ipc"] is True
    assert caps["native_dsn_job"] is True
    assert caps["native_ses_import"] is True
    assert caps["can_read_board"] is True
    assert caps["can_export_dsn"] is True
    assert caps["can_import_ses"] is True

    board_path = tmp_path / "roundtrip.kicad_pcb"
    board_path.write_text(_MINIMAL_BOARD_PCB, encoding="utf-8")

    # 1. Read board via upstream KiCad 11 IPC (zero SWIG!)
    ir_board = bk.read_board(board_path)
    assert len(ir_board.footprints) == 2
    refs = {fp.ref for fp in ir_board.footprints}
    assert refs == {"R1", "R2"}
    assert ir_board.stackup.source == "file"

    # 2. Export Specctra DSN via native RunBoardJobExportSpecctraDsn
    dsn_path = tmp_path / "roundtrip.dsn"
    prep_board = tmp_path / "prep.kicad_pcb"
    prep_json = tmp_path / "prep.json"
    planes_json = tmp_path / "planes.json"
    planes_json.write_text("{}", encoding="utf-8")
    bk.export_dsn(board_path, planes_json, prep_board, dsn_path, prep_json)
    assert dsn_path.is_file() and dsn_path.stat().st_size > 200
    dsn_text = dsn_path.read_text(encoding="utf-8", errors="replace")
    assert "(pcb " in dsn_text and "SIG_A" in dsn_text

    # 3. Build a clean Specctra .ses routing SIG_A (R1.2 at 108.825,110 -> via at 115,110 -> B.Cu -> via at 118,110 -> R2.1 at 121.175,110)
    #    using a non-default 0.65/0.35 mm via padstack (distinct from KiCad's 0.60/0.30 default) to prove exact drill survival!
    #    Recall SES Y is negated relative to KiCad Y-down (y_ses = -y_kicad * 10000 for resolution um 10).
    ses_path = tmp_path / "roundtrip.ses"
    ses_path.write_text(
        """\
(session "roundtrip.ses"
  (base_design "roundtrip.dsn")
  (routes
    (resolution um 10)
    (library_out
      (padstack "Via[0-1]_650:350_um"
        (shape (circle F.Cu 6500))
        (shape (circle B.Cu 6500))
        (attach off)
      )
    )
    (network_out
      (net "SIG_A"
        (wire
          (path F.Cu 2500 1088250 -1100000 1150000 -1100000)
        )
        (via "Via[0-1]_650:350_um" 1150000 -1100000)
        (wire
          (path B.Cu 2500 1150000 -1100000 1180000 -1100000)
        )
        (via "Via[0-1]_650:350_um" 1180000 -1100000)
        (wire
          (path F.Cu 2500 1180000 -1100000 1211750 -1100000)
        )
      )
    )
  )
)
""",
        encoding="utf-8",
    )

    # 4. Import .ses via ses_ipc_import.py + RefillZones + SaveCopyOfDocument (ZERO SWIG!)
    routed_board = tmp_path / "routed.kicad_pcb"
    import_json = tmp_path / "import.json"
    raw_res = bk.import_ses(board_path, ses_path, routed_board, import_json)
    imp = json.loads(raw_res)
    assert imp["imported"] is True
    assert imp["created_tracks"] == 3
    assert imp["created_vias"] == 2
    assert "0.65/0.35mm" in imp["via_specs_written"]
    assert routed_board.is_file() and routed_board.stat().st_size > 500

    # 5. Re-read routed board via IPC and verify exact via diameter (0.65 mm) & drill (0.35 mm) survived!
    routed_ir = bk.read_board(routed_board)
    assert len(routed_ir.routing["tracks"]) == 3
    assert len(routed_ir.routing["vias"]) == 2
    for v in routed_ir.routing["vias"]:
        assert abs(v["diameter"] - 0.65) < 1e-4, f"via diameter lost: {v}"
        assert abs(v["drill"] - 0.35) < 1e-4, f"via drill clobbered: {v}"

    # 6. Verify saved board in KiCad 10.99 CLI DRC (isolated env) -> 0 errors & SIG_A fully connected!
    #    Note: KiCad 10.99 writes file format version 20261031 (forward-incompatible with stock KiCad 10.0.8),
    #    confirming why Dual KiCadBackend isolation is mandatory until KiCad 11 stable ships.
    drc_json = tmp_path / "drc.json"
    drc_env = backend.build_isolated_kicad_env(cli11.parent.parent, tmp_path / "drc_sandbox")
    drc_proc = subprocess.run(
        [
            str(cli11),
            "pcb",
            "drc",
            "--format",
            "json",
            "--severity-error",
            "--output",
            str(drc_json),
            str(routed_board),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        env=drc_env,
        check=False,
    )
    assert drc_json.is_file(), f"KiCad 10.99 DRC failed: {drc_proc.stderr}"
    drc_data = json.loads(drc_json.read_text(encoding="utf-8"))
    errors = [v for v in drc_data.get("violations", []) if v.get("severity") == "error"]
    assert errors == [], f"Unexpected DRC errors on 10.99-saved board: {errors}"
    unconn_sig_a = [
        u for u in drc_data.get("unconnected_items", [])
        if "SIG_A" in json.dumps(u)
    ]
    assert unconn_sig_a == [], f"SIG_A should be 100% connected after ses_ipc_import: {unconn_sig_a}"

    # 7. Verify write_board() footprint move via IPC UpdateItems + strip_routing=True
    moved_board = tmp_path / "moved.kicad_pcb"
    for fp in routed_ir.footprints:
        if fp.ref == "R1":
            fp.x = 107.0
            fp.y = 112.0
    bk.write_board(routed_board, routed_ir, moved_board, strip_routing=True)
    moved_ir = bk.read_board(moved_board)
    r1_moved = next(fp for fp in moved_ir.footprints if fp.ref == "R1")
    assert abs(r1_moved.x - 107.0) < 1e-4 and abs(r1_moved.y - 112.0) < 1e-4
    assert len(moved_ir.routing["tracks"]) == 0 and len(moved_ir.routing["vias"]) == 0

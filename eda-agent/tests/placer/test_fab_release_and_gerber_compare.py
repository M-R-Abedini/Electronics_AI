# SPDX-License-Identifier: Apache-2.0
"""Phase 4.2 Gate: Deterministic /fab-release, scipy.ndimage gerber_compare, isolated GIT_INDEX_FILE snapshot & >20% deletion gate."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from eda_agent.libgen import find_kicad_cli
from eda_agent.placer.release import (
    DeletionGateError,
    ReleaseWaiver,
    build_fab_release,
    check_user_boundary_deletion_gate,
    compare_gerber_files,
    create_isolated_git_snapshot,
    list_eai_snapshots,
)

HAS_KICAD_CLI = find_kicad_cli() is not None


MINIMAL_VALID_PCB = """\
(kicad_pcb
  (version 20241229)
  (generator "pcbnew")
  (generator_version "9.0")
  (general (thickness 1.6) (legacy_teardrops no))
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (36 "B.SilkS" user "B.Silkscreen")
    (37 "F.SilkS" user "F.Silkscreen")
    (38 "B.Mask" user)
    (39 "F.Mask" user)
    (44 "Edge.Cuts" user)
    (46 "B.CrtYd" user)
    (47 "F.CrtYd" user)
    (48 "B.Fab" user)
    (49 "F.Fab" user)
  )
  (setup (pad_to_mask_clearance 0))
  (net 0 "")
  (net 1 "NET_A")
  (gr_rect (start 0 0) (end 20 15) (stroke (width 0.1) (type solid)) (fill none) (layer "Edge.Cuts"))
  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 6 7.5)
    (property "Reference" "R1" (at 0 -1.4 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))
    (property "Value" "10k" (at 0 1.4 0) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))
    (pad "1" smd roundrect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "NET_A"))
    (pad "2" smd roundrect (at 0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))
  )
  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 14 7.5)
    (property "Reference" "R2" (at 0 -1.4 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))
    (property "Value" "10k" (at 0 1.4 0) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))
    (pad "1" smd roundrect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "NET_A"))
    (pad "2" smd roundrect (at 0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))
  )
  (segment (start 5.2 7.5) (end 13.2 7.5) (width 0.25) (layer "F.Cu") (net 1))
)
"""


def test_gerber_compare_zero_diff_on_identical_and_detects_copper_shift(tmp_path: Path):
    gbr_a = """\
%FSLAX46Y46*%
%MOMM*%
%ADD10C,0.250000*%
D10*
X0001000000Y0001000000D02*
X0005000000Y0001000000D01*
X0005000000Y0005000000D03*
M02*
"""
    # Same copper with different comment timestamp (SHA differs, scipy.ndimage diff MUST be 0!)
    gbr_b = "G04 Regenerated at 2026-12-03T02:30:00Z*\n" + gbr_a
    # Shifted trace (1 mm move -> scipy.ndimage MUST detect non-zero diff pixels & region!)
    gbr_c = gbr_a.replace("X0005000000Y0001000000D01*", "X0005000000Y0002500000D01*")

    fa, fb, fc = tmp_path / "a.gbr", tmp_path / "b.gbr", tmp_path / "c.gbr"
    fa.write_text(gbr_a, encoding="utf-8")
    fb.write_text(gbr_b, encoding="utf-8")
    fc.write_text(gbr_c, encoding="utf-8")

    rep_same = compare_gerber_files(fa, fb, resolution_mm=0.05, tolerance_px=1)
    assert rep_same["identical"] is True
    assert rep_same["sha256_match"] is False
    assert rep_same["diff_pixels"] == 0

    rep_diff = compare_gerber_files(fa, fc, resolution_mm=0.05, tolerance_px=1)
    assert rep_diff["identical"] is False
    assert rep_diff["diff_pixels"] > 0
    assert rep_diff["diff_regions"] >= 1


def test_isolated_git_snapshot_preserves_user_index_and_working_tree(tmp_path: Path):
    repo = tmp_path / "proj"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)

    board = repo / "demo.kicad_pcb"
    board.write_text(MINIMAL_VALID_PCB, encoding="utf-8")
    staged_user_file = repo / "user_staged.txt"
    staged_user_file.write_text("user staged work\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "user_staged.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "initial"], check=True)

    # Modify user_staged.txt and stage it — snapshot MUST NOT disturb the user's real .git/index!
    staged_user_file.write_text("user modified staged work\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "user_staged.txt"], check=True)
    status_before = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True, check=True
    ).stdout

    snap = create_isolated_git_snapshot([board], label="pre-apply-001", repo_root=repo)
    assert snap.ok is True
    assert snap.ref == "refs/eai/snapshots/pre-apply-001"
    assert len(snap.commit_sha) == 40
    assert snap.files == ["demo.kicad_pcb"]

    status_after = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True, check=True
    ).stdout
    assert status_after == status_before  # User index & working tree 100% UNTOUCHED!

    snaps = list_eai_snapshots(repo)
    assert any(s["ref"] == "refs/eai/snapshots/pre-apply-001" and s["commit_sha"] == snap.commit_sha for s in snaps)


def test_user_boundary_deletion_gate_only_counts_footprints_and_symbols_never_tracks(tmp_path: Path):
    orig = tmp_path / "orig.kicad_pcb"
    # 5 footprints + 10 copper segments
    orig_txt = (
        "(kicad_pcb\n"
        + "\n".join(f'  (footprint "R:R_0603" (at {i} 0))' for i in range(5))
        + "\n"
        + "\n".join(f"  (segment (start {i} 0) (end {i} 5) (width 0.2) (layer \"F.Cu\") (net 1))" for i in range(10))
        + "\n)\n"
    )
    orig.write_text(orig_txt, encoding="utf-8")

    # Stripping 100% of tracks while keeping all 5 footprints MUST PASS (normal engine reroute!)
    stripped_tracks = tmp_path / "stripped_tracks.kicad_pcb"
    stripped_tracks.write_text(
        "(kicad_pcb\n" + "\n".join(f'  (footprint "R:R_0603" (at {i} 0))' for i in range(5)) + "\n)\n",
        encoding="utf-8",
    )
    gate_ok = check_user_boundary_deletion_gate(orig, stripped_tracks)
    assert gate_ok["passed"] is True and gate_ok["deleted_count"] == 0

    # Deleting 2 of 5 footprints (40% > 20%) MUST raise DeletionGateError!
    dropped_fps = tmp_path / "dropped_fps.kicad_pcb"
    dropped_fps.write_text(
        "(kicad_pcb\n" + "\n".join(f'  (footprint "R:R_0603" (at {i} 0))' for i in range(3)) + "\n)\n",
        encoding="utf-8",
    )
    with pytest.raises(DeletionGateError) as excinfo:
        check_user_boundary_deletion_gate(orig, dropped_fps)
    assert excinfo.value.kind == "footprints" and excinfo.value.deletion_ratio == pytest.approx(0.4)

    # Same >20% gate on .kicad_sch symbols
    sch_orig = tmp_path / "orig.kicad_sch"
    sch_drop = tmp_path / "drop.kicad_sch"
    sch_orig.write_text(
        "(kicad_sch\n" + "\n".join(f'  (symbol (lib_id "Device:R") (at {i} 0 0))' for i in range(4)) + "\n)\n",
        encoding="utf-8",
    )
    sch_drop.write_text(
        '(kicad_sch\n  (symbol (lib_id "Device:R") (at 0 0 0))\n)\n',
        encoding="utf-8",
    )
    with pytest.raises(DeletionGateError) as excinfo2:
        check_user_boundary_deletion_gate(sch_orig, sch_drop)
    assert excinfo2.value.kind == "symbols"


@pytest.mark.skipif(not HAS_KICAD_CLI, reason="kicad-cli not installed")
def test_live_fab_release_exports_reproducible_gerbers_cpl_bom_pdf_and_waivers(tmp_path: Path):
    board = tmp_path / "mini_fab.kicad_pcb"
    board.write_text(MINIMAL_VALID_PCB, encoding="utf-8")
    out_dir = tmp_path / "release_out"

    rel = build_fab_release(
        board,
        out_dir,
        waivers=[ReleaseWaiver("drc", "silk_over_copper", "Minimal unit fixture", "qa")],
        allow_unwaived_drc=True,
        verify_reproducibility=True,
    )
    assert rel.gerber_reproducible is True, f"Gerber reproducibility failed: {rel.gerber_compare}"
    assert rel.gerber_compare["layers_compared"] >= 2
    assert rel.gerber_compare["max_diff_pixels"] == 0
    assert Path(rel.deliverables["gerbers_zip"]).is_file()
    assert Path(rel.deliverables["cpl_corrected"]).is_file()
    assert Path(rel.deliverables["bom"]).is_file()
    assert Path(rel.deliverables["fab_pdf"]).is_file()
    assert Path(rel.deliverables["waivers_md"]).is_file()
    assert "silk_over_copper" in Path(rel.deliverables["waivers_md"]).read_text(encoding="utf-8")
    cpl_text = Path(rel.deliverables["cpl_corrected"]).read_text(encoding="utf-8")
    assert "Designator,Mid X,Mid Y,Layer,Rotation" in cpl_text
    assert "R1," in cpl_text and "R2," in cpl_text

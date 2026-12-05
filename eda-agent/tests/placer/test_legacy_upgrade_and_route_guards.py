# SPDX-License-Identifier: MIT
"""Legacy KiCad 5 upgrade fidelity and the route_check guards added after the PR #85/#86 review.

Real-board evidence (glasgow_fpga, KiCad 5 ``version 20171130``):

* ``kicad-cli pcb upgrade`` wrote every ``(tstamp 0)`` zone with the nil UUID. KiCad's DRC then
  checked the 1.7 mm edge keepout ring as if it were the full-board +3V3 plane: re-saving the
  expert's own board made 160 of its 169 vias ``items_not_allowed`` and route_check's sanitize
  deleted 100 % of the routed vias on every run.
* the same upgrade wrote no ``.kicad_pro``, so the in-board net classes (clearance 0.15 mm, width
  0.16 mm) fell back to the 0.2 mm defaults: 499 clearance and 199 track-width DRC errors on the
  expert board and a false ``courtyard_overlap`` (U1-C22 at 0.174 mm) in the placer's legality.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
from eda_agent.placer.io import kicad as kio
from eda_agent.placer.route import check as rc

LEGACY_BOARD = """(kicad_pcb (version 20171130) (host pcbnew 5.1.0)
  (general (thickness 1.6) (drawings 4) (tracks 1) (zones 2) (modules 0) (nets 3))
  (page A4)
  (layers
    (0 F.Cu signal)
    (31 B.Cu signal)
    (36 B.SilkS user)
    (37 F.SilkS user)
    (38 B.Mask user)
    (39 F.Mask user)
    (44 Edge.Cuts user)
  )
  (setup
    (last_trace_width 0.16)
    (trace_clearance 0.15)
    (zone_clearance 0.2)
    (zone_45_only no)
    (trace_min 0.15)
    (via_size 0.7)
    (via_drill 0.3)
    (via_min_size 0.4)
    (via_min_drill 0.3)
    (uvia_size 0.3)
    (uvia_drill 0.1)
    (uvias_allowed no)
    (uvia_min_size 0.2)
    (uvia_min_drill 0.1)
    (edge_width 0.05)
    (segment_width 0.2)
    (pcb_text_width 0.3)
    (pcb_text_size 1.5 1.5)
    (mod_edge_width 0.12)
    (mod_text_size 1 1)
    (mod_text_width 0.15)
    (pad_size 1.524 1.524)
    (pad_drill 0.762)
    (pad_to_mask_clearance 0.051)
    (aux_axis_origin 0 0)
    (visible_elements FFFFFF7F)
  )
  (net 0 "")
  (net 1 GND)
  (net 2 SIG)
  (net_class Default "This is the default net class."
    (clearance 0.15)
    (trace_width 0.16)
    (via_dia 0.7)
    (via_drill 0.3)
    (uvia_dia 0.3)
    (uvia_drill 0.1)
    (add_net GND)
    (add_net SIG)
  )
  (gr_line (start 50 70) (end 90 70) (layer Edge.Cuts) (width 0.05))
  (gr_line (start 90 70) (end 90 100) (layer Edge.Cuts) (width 0.05))
  (gr_line (start 90 100) (end 50 100) (layer Edge.Cuts) (width 0.05))
  (gr_line (start 50 100) (end 50 70) (layer Edge.Cuts) (width 0.05))
  (segment (start 66 85) (end 70 85) (width 0.16) (layer F.Cu) (net 2))
  (via (at 70 85) (size 0.7) (drill 0.3) (layers F.Cu B.Cu) (net 2))
  (zone (net 1) (net_name GND) (layer B.Cu) (tstamp 0) (hatch edge 0.508)
    (connect_pads (clearance 0.2))
    (min_thickness 0.254)
    (fill yes (arc_segments 32) (thermal_gap 0.508) (thermal_bridge_width 0.508))
    (polygon (pts (xy 50 70) (xy 90 70) (xy 90 100) (xy 50 100)))
  )
  (zone (net 0) (net_name "") (layers F&B.Cu) (tstamp 0) (hatch edge 0.508)
    (connect_pads (clearance 0.1))
    (min_thickness 0.254)
    (keepout (tracks not_allowed) (vias not_allowed) (copperpour allowed))
    (fill (arc_segments 16) (thermal_gap 0.508) (thermal_bridge_width 0.508))
    (polygon (pts (xy 50 100) (xy 90 100) (xy 90 70) (xy 50 70)))
    (polygon (pts (xy 51.7 98.3) (xy 88.3 98.3) (xy 88.3 71.7) (xy 51.7 71.7)))
  )
)
"""


def _kicad_ready() -> bool:
    try:
        from eda_agent.placer.toolchain import kicad

        kicad()
        return True
    except Exception:  # noqa: BLE001
        return False


needs_kicad = pytest.mark.skipif(not _kicad_ready(), reason="KiCad 10 toolchain not available")


# ----------------------------------------------------------------------------- nil UUID repair
def test_repair_nil_uuids_is_unique_deterministic_and_idempotent(tmp_path):
    nil = kio.NIL_UUID
    body = f'(kicad_pcb (zone (uuid "{nil}")) (zone (uuid "{nil}")) (via (uuid "{nil}")) (zone (uuid "abc")))'
    a, b = tmp_path / "a.kicad_pcb", tmp_path / "b.kicad_pcb"
    a.write_text(body, encoding="utf-8")
    b.write_text(body, encoding="utf-8")
    assert kio.repair_nil_uuids(a, "salt") == 3
    assert kio.repair_nil_uuids(b, "salt") == 3
    text = a.read_text(encoding="utf-8")
    assert text == b.read_text(encoding="utf-8")  # same source, same IDs
    ids = [part.split('"')[0] for part in text.split('(uuid "')[1:]]
    assert nil not in ids and len(set(ids)) == 4 and "abc" in ids
    assert all(str(uuid.UUID(i)) == i for i in ids if i != "abc")
    assert kio.repair_nil_uuids(a, "salt") == 0  # idempotent
    c = tmp_path / "c.kicad_pcb"
    c.write_text(body, encoding="utf-8")
    kio.repair_nil_uuids(c, "other-source")
    assert c.read_text(encoding="utf-8") != text  # IDs depend on the source


# ----------------------------------------------------------------------------- sanitize guard
def _via_violation(kind="items_not_allowed"):
    return {"type": kind, "items": [{"description": "Via [GND] on F.Cu - B.Cu"},
                                    {"description": "Zone [+3V3] on In2.Cu, priority 0"}]}


def test_sanitize_via_wipeout_flags_systemic_removal():
    out = rc.sanitize_via_wipeout(40, 40, [_via_violation()] * 40)
    assert out["wipeout"] is True
    assert out["via_violation_types"] == {"items_not_allowed": 40}
    assert "40/40" in out["reason"] and "items_not_allowed" in out["reason"]


@pytest.mark.parametrize("before,removed", [(40, 31), (4, 4), (0, 0)])
def test_sanitize_via_wipeout_ignores_ordinary_cleanup(before, removed):
    out = rc.sanitize_via_wipeout(before, removed, [_via_violation("clearance")] * removed)
    assert out["wipeout"] is False and "reason" not in out


def test_return_vias_run_after_pass2_and_closer():
    """Return vias were injected before closed-loop pass 2 and the Rust closer, which both add signal
    vias (and an accepted pass 2 replaced the board, dropping them); they now run last."""
    src = Path(rc.__file__).read_text(encoding="utf-8")
    body = src[src.index("def route_check("):]
    rv = body.index('return_via_info: dict = {"attempted": False, "added": 0}')
    assert body.index('closed_loop_info: dict = {"attempted": False') < rv
    assert body.index('rust_closer_info: dict = {"attempted": False') < rv
    assert rv < body.index('final_drc_path = work / "drc_final_saved.json"')
    assert '"dangling_prune", "return_via_injection"]' not in body


# ----------------------------------------------------------------------------- real KiCad 10
@needs_kicad
def test_legacy_upgrade_keeps_netclasses_and_keepout_ring(tmp_path):
    from eda_agent.placer.route import drc

    src = tmp_path / "src" / "legacy.kicad_pcb"
    src.parent.mkdir()
    src.write_text(LEGACY_BOARD, encoding="utf-8")
    before = src.read_bytes()

    board = kio.read_board(src)
    info = board.source.get("legacy_upgrade") or {}
    assert board.source.get("upgraded_from_legacy") is True
    assert info.get("nil_uuids_repaired", 0) >= 2
    assert {nc.name: nc.clearance for nc in board.netclasses}.get("Default") == pytest.approx(0.15)
    zone_ids = [z["uuid"] for z in board.rule_areas + board.zones]
    assert len(zone_ids) == 2 and len(set(zone_ids)) == 2 and kio.NIL_UUID not in zone_ids

    res: dict = {}
    dst = kio.write_board(src, board, tmp_path / "out" / "legacy.placed.kicad_pcb", result_out=res)
    assert src.read_bytes() == before  # P8: the user's file is never written
    assert not src.with_suffix(".kicad_pro").exists()
    pro = json.loads(dst.with_suffix(".kicad_pro").read_text(encoding="utf-8"))
    default = next(c for c in pro["net_settings"]["classes"] if c["name"] == "Default")
    assert default["clearance"] == pytest.approx(0.15) and default["track_width"] == pytest.approx(0.16)
    assert kio.NIL_UUID not in dst.read_text(encoding="utf-8")

    saved = kio.read_board(dst)
    assert sorted(z["uuid"] for z in saved.rule_areas + saved.zones) == sorted(zone_ids)

    # The via sits inside the ring's hole: KiCad must not report it inside the keepout.
    report = drc.run(dst, tmp_path / "drc.json")
    kinds = [v.get("type") for v in report.get("violations", [])]
    assert "items_not_allowed" not in kinds, kinds
    assert "clearance" not in kinds and "track_width" not in kinds, kinds



@needs_kicad
def test_legacy_upgrade_falls_back_to_kicad_cli_and_still_repairs_ids(tmp_path, monkeypatch):
    """A legacy file pcbnew cannot open still upgrades through kicad-cli (the old path), with the
    nil-ID repair applied and the lost net classes reported instead of hidden."""
    src = tmp_path / "legacy.kicad_pcb"
    src.write_text(LEGACY_BOARD, encoding="utf-8")
    real = kio.run_helper

    def fake(cmd, *args, **kw):
        if cmd == "upgrade_legacy":
            raise kio.KiCadAdapterError("pcbnew helper 'upgrade_legacy' failed: simulated")
        return real(cmd, *args, **kw)

    monkeypatch.setattr(kio, "run_helper", fake)
    info: dict = {}
    work = tmp_path / "work"
    work.mkdir()
    dst = kio._upgrade_legacy_copy(src, work, info)
    assert info["method"] == "kicad_cli_upgrade" and info["netclasses_migrated"] is False
    assert info["nil_uuids_repaired"] >= 2
    assert kio.NIL_UUID not in dst.read_text(encoding="utf-8")

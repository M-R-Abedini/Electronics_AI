# SPDX-License-Identifier: MIT
"""Phase 1: board sizing from the parts (recommendation, status bands, new-board outline)."""

from __future__ import annotations

import re

import pytest
from eda_agent.core.kicad_pcb import _skyline_pack, build_pcb
from eda_agent.placer.place import sizing


def _parts(n_small=30, chip=True):
    out = [sizing.PartBox(w=1.6, h=0.95, pads=2, pitch=1.0) for _ in range(n_small)]
    if chip:
        out.append(sizing.PartBox(w=10.3, h=10.3, pads=48, pitch=0.5))
    return out


def test_recommendation_scales_with_the_busier_side_and_the_measured_factor():
    parts = _parts()
    rec = sizing.recommend(parts)
    demand = sizing.side_demand(parts)["F"]
    assert demand == pytest.approx(30 * 1.6 * 0.95 + 10.3 * 10.3 + 0.4 * 2 * 20.6 + 4 * 0.16)
    w, h = rec["recommended_size_mm"]
    assert w * h >= demand * sizing.ROUTING_FACTOR
    assert w * h <= demand * sizing.ROUTING_FACTOR * 1.25  # only rounding / largest-part growth on top
    assert min(w, h) >= 10.3 + 2 * sizing.EDGE_BAND_MM


@pytest.mark.parametrize("area_factor,status", [(1.1, "overcrowded"), (1.3, "tight"), (1.9, "optimal"),
                                                (8.0, "oversized")])
def test_status_bands_follow_the_expert_calibration(area_factor, status):
    parts = _parts()
    demand = sizing.side_demand(parts)["F"]
    rec = sizing.recommend(parts, current_area_mm2=demand * area_factor, current_size_mm=(40.0, 30.0))
    assert rec["status"] == status
    if status == "oversized":
        assert rec["wasted_pct"] > 70.0


def test_back_side_parts_count_on_their_own_side():
    front = _parts(chip=False)
    both = front + [sizing.PartBox(w=1.5, h=1.5, side="B")]
    assert sizing.side_demand(both)["B"] == pytest.approx(2.25)
    assert sizing.recommend(both)["recommended_size_mm"] == sizing.recommend(front)["recommended_size_mm"]


def test_corner_holes_add_room():
    assert (sizing.recommend(_parts(), corner_holes=4)["recommended_area_mm2"]
            > sizing.recommend(_parts())["recommended_area_mm2"])


def test_skyline_pack_keeps_parts_apart_and_inside_the_strip():
    sizes = [(3.5, 21.3), (3.5, 11.2), (10.3, 10.3), (8.8, 7.2)] + [(1.8, 1.15)] * 40
    spots = _skyline_pack(sizes, 30.0)
    rects = [(x, y, x + w, y + h) for (x, y), (w, h) in zip(spots, sizes)]
    assert all(r[0] >= 0 and r[2] <= 30.0 + 1e-6 for r in rects)
    for i, a in enumerate(rects):
        for b in rects[i + 1:]:
            assert a[2] <= b[0] + 1e-6 or b[2] <= a[0] + 1e-6 or a[3] <= b[1] + 1e-6 or b[3] <= a[1] + 1e-6
    # Tall parts share the bottom level instead of each wasting a row.
    assert max(y + h for (_x, y), (_w, h) in zip(spots, sizes)) < 30.0


def _outline(pcb: str):
    m = re.search(r"\(gr_rect\s+\(start ([\d.]+) ([\d.]+)\)\s+\(end ([\d.]+) ([\d.]+)\)", pcb)
    return tuple(float(v) for v in m.groups())


def _ats(pcb: str):
    return [(float(a), float(b)) for a, b in re.findall(r"\(footprint \"[^\"]*\"\n\t\t\(layer \"F.Cu\"\)\n\t\t\(uuid \"[^\"]*\"\)\n\t\t\(at ([-\d.]+) ([-\d.]+)\)", pcb)]


def test_new_board_outline_fits_the_parts_not_a_placeholder_grid():
    parts = [{"refdes": f"R{i}", "value": "10k"} for i in range(40)]
    nets = [{"name": f"N{i}", "nodes": [{"refdes": f"R{i}", "pin": "1"}, {"refdes": f"R{(i + 1) % 40}", "pin": "2"}]}
            for i in range(40)]
    pcb = build_pcb(parts, nets)
    x0, y0, x1, y1 = _outline(pcb)
    # The old 8-wide 20.32 mm grid gave a 162 x 121 mm board for 40 parts.
    assert (x1 - x0) * (y1 - y0) < 0.1 * 162 * 121
    ats = _ats(pcb)
    assert len(ats) == 40
    assert all(x0 + sizing.EDGE_BAND_MM <= x <= x1 - sizing.EDGE_BAND_MM and y0 < y < y1 for x, y in ats)
    assert len(set(ats)) == 40


# ---- auto_size_outline -------------------------------------------------------------------------

from eda_agent.placer import quality
from eda_agent.placer.ir import Board, Courtyard, Footprint, NetClass, Outline, Pad


def _fp(ref, x, y, w=1.6, h=0.95, n_pads=2, net="N1"):
    pads = [Pad(str(k + 1), net, ((k - (n_pads - 1) / 2) * 0.8, 0.0), (0.5, 0.5)) for k in range(n_pads)]
    fp = Footprint(ref, "", "lib:fp", x, y, 0.0, pads=pads)
    fp.courtyard = Courtyard("polygon", polygons=[[(-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2)]])
    return fp


def _big_board(extra=()):
    parts = [_fp(f"R{i}", 60 + (i % 5) * 3, 50 + (i // 5) * 2) for i in range(20)]
    parts.append(_fp("J1", 4.0, 50.0, w=6.0, h=8.0, n_pads=4))  # hugs the left edge
    parts += list(extra)
    b = Board(name="t", footprints=parts, netclasses=[NetClass("Default", 0.2, 0.2, 0.6, 0.3)],
              outline=[Outline(outer=[(0, 0), (120, 0), (120, 100), (0, 100)])], board_area_mm2=12000.0)
    return b


def test_auto_size_outline_shrinks_an_oversized_board_and_keeps_edge_parts_on_their_edge():
    b = _big_board()
    out, info = sizing.auto_size_outline(b, {}, fixed={"J1": "edge interface"})
    assert info["applied"] and info["area_saved_pct"] > 80
    x0, y0, x1, y1 = info["rect_mm"]
    assert out.outline_change == {"rect": [x0, y0, x1, y1], "version": sizing.SIZING_VERSION}
    assert out.board_area_mm2 == pytest.approx((x1 - x0) * (y1 - y0))
    j1 = out.fp("J1")
    assert j1.box()[0] - x0 == pytest.approx(b.fp("J1").box()[0] - 0.0)  # same gap to the (moved) left edge
    assert info["moved_with_edge"] == ["J1"]
    for fp in out.footprints:  # every part ends up inside the new outline
        bx0, by0, bx1, by1 = fp.box()
        assert x0 - 1e-6 <= bx0 and bx1 <= x1 + 1e-6 and y0 - 1e-6 <= by0 and by1 <= y1 + 1e-6
    assert b.outline_change is None and b.board_area_mm2 == 12000.0  # input untouched


@pytest.mark.parametrize("mutate,reason", [
    (lambda b: setattr(b.fp("R3"), "locked", True), "locked"),
    (lambda b: b.routing.update(tracks=[{"locked": True, "net": "N1"}]), "locked copper"),
    (lambda b: setattr(b, "outline", [Outline(outer=[(0, 0), (120, 0), (60, 100)])]), "rectangle"),
    (lambda b: b.artwork.append({"uuid": "logo", "owner": None, "bounds_mm": [100, 90, 110, 95]}), "artwork"),
])
def test_auto_size_outline_refuses_when_the_outline_cannot_move_safely(mutate, reason):
    b = _big_board()
    mutate(b)
    out, info = sizing.auto_size_outline(b, {})
    assert out is b and not info["applied"] and reason in info["reason"]


def test_auto_size_outline_refuses_enclosure_intent_and_fitting_boards():
    assert "enclosure" in sizing.auto_size_outline(_big_board(), {"height_zones": [{}]})[1]["reason"]
    b = _big_board()
    b.outline = [Outline(outer=[(55, 45), (65, 45), (65, 52), (55, 52)])]  # 10 x 7: within 15 % of 9.5 x 6.5
    b.board_area_mm2 = 10 * 7
    b.footprints = [fp for fp in b.footprints if fp.ref != "J1"]
    assert not sizing.auto_size_outline(b, {})[1]["applied"]


def test_auto_size_outline_slides_to_keep_a_fixed_interior_part_where_it_is():
    fid = _fp("FID1", 85.0, 52.0, w=2.0, h=2.0, n_pads=1, net="")  # right of the centred outline
    out, info = sizing.auto_size_outline(_big_board([fid]), {}, fixed={"FID1": "mechanical (fiducial)"})
    assert info["applied"]
    x0, y0, x1, y1 = info["rect_mm"]
    assert (out.fp("FID1").x, out.fp("FID1").y) == (85.0, 52.0)
    assert x0 <= 84.0 and x1 >= 86.0 and y0 <= 51.0 and y1 >= 53.0
    assert x1 < 120.0  # slid, not left at full size


def test_zone_gate_accepts_only_a_clip_to_the_shrunk_outline():
    basis = _big_board()
    zone = {"uuid": "z1", "net": "GND", "layers": ["B.Cu"], "priority": 0, "name": "", "locked": False,
            "outline": [[(0, 0), (120, 0), (120, 100), (0, 100)]]}
    basis.zones = [dict(zone)]
    saved = basis.copy()
    saved.outline = [Outline(outer=[(10, 10), (50, 10), (50, 40), (10, 40)])]
    saved.zones = [dict(zone, outline=[[(10, 10), (50, 10), (50, 40), (10, 40)]])]
    assert quality.zone_changes(basis, saved) == []
    saved.zones = [dict(zone, outline=[[(10, 10), (45, 10), (45, 40), (10, 40)]])]  # cut more than the outline
    assert quality.zone_changes(basis, saved) == ["z1"]
    saved.zones = [dict(zone, net="+3V3", outline=[[(10, 10), (50, 10), (50, 40), (10, 40)]])]  # net changed
    assert quality.zone_changes(basis, saved) == ["z1"]
    same_outline = basis.copy()
    same_outline.zones = [dict(zone, outline=[[(10, 10), (50, 10), (50, 40), (10, 40)]])]
    assert quality.zone_changes(basis, same_outline) == ["z1"]  # no outline change: no excuse


def test_auto_size_outline_keeps_copper_clear_of_the_new_edge_around_a_fixed_part():
    """A fixed connector that stays put must not end up with its pads on the new edge (DRC edge clearance)."""
    usb = _fp("J9", 75.0, 55.0, w=8.0, h=6.0, n_pads=5)
    b = _big_board([usb])
    b.rules["copper_edge_clearance"] = 0.5
    out, info = sizing.auto_size_outline(b, {}, fixed={"J9": "edge interface"})
    assert info["applied"]
    x0, y0, x1, y1 = info["rect_mm"]
    bx0, by0, bx1, by1 = out.fp("J9").box()
    assert min(bx0 - x0, by0 - y0, x1 - bx1, y1 - by1) >= 0.5
    assert all(abs(v * 10 - round(v * 10)) < 1e-6 for v in (x0, y0))  # snapped to 0.1 mm

# SPDX-License-Identifier: MIT
"""Review gallery: side-by-side SVG of placements with ratsnest, routing and findings (plan F0b, task 4).

One self-contained HTML file per gallery, no external assets, so it opens
from ``.runtime`` in any browser.  Front-side parts are drawn blue, back-side
parts red; legality findings are outlined in orange; pin-pair ratsnest of
signal nets is grey; routed copper (when the board carries it) is drawn per
layer underneath.
"""

from __future__ import annotations

import html
import io
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from .eval import metrics
from .eval.legality import _pad_polygon
from .ir import Board
from .toolchain import kicad

_LAYER_COLOURS = {"F.Cu": "#c83434", "B.Cu": "#3434c8"}
_INNER = ("#c2c200", "#c200c2", "#00c2c2", "#c27000", "#00c270", "#7000c2")


_ROOM_COLOURS: dict[str, tuple[str, str]] = {
    "hv_mains": ("rgba(255,70,70,0.16)", "#ff6b6b"),
    "rf": ("rgba(190,100,255,0.16)", "#c77dff"),
    "power_switching": ("rgba(255,170,50,0.16)", "#ffb347"),
    "analog": ("rgba(70,220,180,0.14)", "#4ee2b8"),
    "digital": ("rgba(90,165,255,0.14)", "#66b2ff"),
    "io": ("rgba(230,220,90,0.14)", "#e6dc5a"),
    "mixed": ("rgba(180,190,200,0.12)", "#b4bec8"),
}


@dataclass
class Panel:
    title: str
    board: Board
    evaluation: dict | None = None
    route: dict | None = None  # route-check metrics for this placement
    rooms: list[dict] | None = None  # optional Wave 2 floorplan room overlay summaries


def review_images(board_path: Path, *, sides=("top", "bottom")) -> list[tuple[str, bytes]]:
    """Render front and back views without writing files beside the PCB."""
    cli = str(kicad().cli)
    images = []
    with TemporaryDirectory(prefix="electronics-ai-review-") as tmp:
        for side in sides:
            target = Path(tmp) / f"{side}.png"
            subprocess.run([cli, "pcb", "render", "--side", side, "--width", "1000", "--height", "1000",
                            "--quality", "basic", "--background", "opaque", "-o", str(target), str(board_path)],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=90, check=True)
            images.append((side, target.read_bytes()))
    return images


def add_native_review_views(board_path, folder, views):
    for side in ("top", "bottom"):
        try:
            [(_, png)] = review_images(board_path, sides=(side,))
            path = folder / f"native_{side}.png"
            path.write_bytes(png)
            views["files"][f"native_{side}"] = str(path)
        except (OSError, subprocess.SubprocessError) as exc:
            views["unavailable"].append({"view": f"native_{side}", "reason": str(exc)})


def save_review_views(board_path, board, copper, interfaces, findings, folder, *, frame=None, native=True):
    """Save registered engineering views, native renders and localized evidence."""
    from PIL import Image, ImageDraw

    from .eval.legality import courtyard_polygon
    from .place.mechanical import access_geometry

    folder.mkdir(parents=True, exist_ok=True)
    outputs, unavailable = {}, []
    x0, y0, x1, y1 = frame or board.outline_box or (0.0, 0.0, 10.0, 10.0)
    margin = max(2.5, max(x1 - x0, y1 - y0) * 0.075)
    x0, y0, x1, y1 = x0 - margin, y0 - margin, x1 + margin, y1 + margin
    scale = 920 / max(x1 - x0, y1 - y0)
    size = (round((x1 - x0) * scale), round((y1 - y0) * scale) + 27)

    def xy(point, mirror=False):
        x, y = point
        return (round(((x1 - x) if mirror else (x - x0)) * scale), 26 + round((y - y0) * scale))

    def canvas(title, mirror=False):
        image = Image.new("RGB", size, "#101923")
        draw = ImageDraw.Draw(image)
        draw.text((7, 6), title, fill="#d9e6e8")
        for contour in board.outline:
            draw.polygon([xy(p, mirror) for p in contour.outer], fill="#213737", outline="#b9d4d5")
            for hole in contour.holes:
                draw.polygon([xy(p, mirror) for p in hole], fill="#101923", outline="#b9d4d5")
        return image, draw

    def save(image, key):
        output = folder / f"{key}.png"
        image.save(output)
        outputs[key] = str(output)

    def paint_shape(draw, geom, mirror, color):
        if geom is None or geom.is_empty:
            return
        for poly in getattr(geom, "geoms", [geom]):
            if poly.geom_type == "Polygon":
                draw.line([xy(p, mirror) for p in poly.exterior.coords], fill=color, width=2)
                for hole in poly.interiors:
                    draw.line([xy(p, mirror) for p in hole.coords], fill=color)

    interfaces_by_ref = {row["ref"]: row for row in interfaces}
    error_refs = {ref for row in findings if row["severity"] == "error" for ref in row["refs"]}
    for side, label in (("F", "front"), ("B", "back")):
        mirror = side == "B"
        image, draw = canvas(f"{label.title()} | access, body and fixed artwork | red: finding", mirror)
        for row in board.artwork:
            if row["side"] == side:
                lx, ly, rx, ry = row["bounds_mm"]
                a, b = xy((lx, ly), mirror), xy((rx, ry), mirror)
                draw.rectangle((min(a[0], b[0]), a[1], max(a[0], b[0]), b[1]), outline="#df94ed")
        for fp in board.footprints:
            if fp.side != side:
                continue
            interface = interfaces_by_ref.get(fp.ref, {})
            color = "#ff886e" if fp.ref in error_refs else "#eee6a3" if interface.get("protected") else "#65938f"
            paint_shape(draw, courtyard_polygon(fp), mirror, color)
            if interface.get("access"):
                paint_shape(draw, access_geometry(fp, interface["access"]), mirror, "#45cee6")
            if interface.get("protected"):
                draw.text(xy(fp.position, mirror), fp.ref, fill=color)
                if interface.get("edge_datum_mm"):
                    datum = xy(interface["edge_datum_mm"], mirror)
                    draw.ellipse((datum[0] - 3, datum[1] - 3, datum[0] + 3, datum[1] + 3), fill="#45cee6")
        save(image, f"{label}_geometry")
        for fp in board.footprints:
            row = interfaces_by_ref.get(fp.ref, {})
            if fp.side != side or not row.get("protected"):
                continue
            cx, cy = xy(fp.position, mirror)
            radius = min(220, max(80, round(6 * scale)))
            left, top = max(0, cx - radius), max(0, cy - radius)
            right, bottom = min(image.width, cx + radius), min(image.height, cy + radius)
            if right <= left or bottom <= top:
                continue
            section = image.crop((left, top, right, bottom))
            ref = "".join(c if c.isalnum() or c in "-_" else "_" for c in fp.ref)
            save(section, f"interface_{label}_{ref}")

    assembly = folder / "assembly.png"
    assembly.write_bytes(assembly_overlay_image(board))
    outputs["assembly"] = str(assembly)
    native_zones = copper.zones if copper is not None else []
    for index, layer in enumerate(board.copper_layers):
        image, draw = canvas(f"{layer.name} | saved copper geometry | orange: isolated island")
        for zone in native_zones:
            for part in zone.get("fill_geometry", {}).get(layer.name, []):
                if len(part["outer"]) >= 3:
                    exterior = [xy(p) for p in part["outer"]]
                    color = "#b96f39" if part["island"] else "#527f6d"
                    if not part["holes"]:
                        draw.polygon(exterior, fill=color)
                        continue
                    mask = Image.new("L", size)
                    mask_draw = ImageDraw.Draw(mask)
                    mask_draw.polygon(exterior, fill=255)
                    for hole in part["holes"]:
                        mask_draw.polygon([xy(p) for p in hole], fill=0)
                    image.paste(color, (0, 0, *size), mask)
        for item in (copper or board).routing.get("tracks", ()):
            if item["layer"] in (layer.canonical, layer.name):
                draw.line([xy(p) for p in item["points"]], fill="#ffd68a", width=max(1, round(item["width"] * scale)))
        for fp in board.footprints:
            for pad in fp.pads:
                if layer.canonical in pad.layers and pad.kind != "np_thru_hole":
                    paint_shape(draw, _pad_polygon(fp, pad), False, "#f3d497")
        for row in findings:
            if row["severity"] != "error":
                continue
            for point in row["points"]:
                if point.get("layer") in (None, layer.name, layer.canonical):
                    cx, cy = xy((point["x_mm"], point["y_mm"]))
                    draw.ellipse((cx - 5, cy - 5, cx + 5, cy + 5), outline="#fa706b", width=2)
        save(image, f"copper_{index}_{layer.canonical}")
    views = {"files": outputs, "unavailable": unavailable}
    if native:
        add_native_review_views(board_path, folder, views)
    return views


def finding_image(board: Board, finding: dict) -> bytes:
    """Draw a layer-local crop in the same coordinate frame as the evidence."""
    from PIL import Image, ImageDraw

    points = finding["points"]
    layers = sorted({
        layer.replace(".Mask", ".Cu").replace(".Silkscreen", ".Cu").replace(".SilkS", ".Cu").replace(".Fab", ".Cu")
        for p in points for layer in ([p["layer"]] if p.get("layer") else p.get("layers", ()))
    }) or [None]
    locations = [(p["x_mm"], p["y_mm"]) for p in points]
    if finding.get("end_mm"):
        locations.append(finding["end_mm"])
    x0, x1 = min(x for x, _ in locations), max(x for x, _ in locations)
    y0, y1 = min(y for _, y in locations), max(y for _, y in locations)
    span = max(x1 - x0, y1 - y0, 6.0) + 4.0
    scale = 450 / span
    left, top = (x0 + x1 - span) / 2, (y0 + y1 - span) / 2
    image = Image.new("RGB", (450 * len(layers), 490), "#102126")
    for index, layer in enumerate(layers):
        panel = Image.new("RGB", (450, 490), "#102126")
        draw = ImageDraw.Draw(panel)

        def px(point):
            x, y = point
            return (x - left) * scale, 40 + (y - top) * scale

        def polygon(ring, fill, outline=None, *, draw=draw):
            draw.polygon([px(p) for p in ring], fill=fill, outline=outline)

        for shape in board.outline:
            polygon(shape.outer, "#183c34", "#95bcae")
            for hole in shape.holes:
                polygon(hole, "#102126", "#95bcae")
        for track in board.routing.get("tracks", []):
            if layer is None or track["layer"] == layer:
                draw.line([px(p) for p in track["points"]], fill="#678db2", width=max(1, round(track["width"] * scale)))
        for zone in board.zones:
            if layer is None or layer in zone.get("layers", []):
                for ring in zone.get("outline", []):
                    polygon(ring, None, "#688743")
        witnesses = {point["uuid"] for point in points if point.get("uuid")}
        for obstacle in board.obstacles:
            if obstacle["kind"] != "mask_aperture" or layer not in (None, obstacle["copper"]):
                continue
            for ring in obstacle["outlines"]:
                polygon(ring, None, "#ef7cde" if obstacle["uuid"] in witnesses else "#7e557d")
        for via in board.routing.get("vias", []):
            via_layers = via.get("layers", [])
            if layer is None or layer in via_layers or via_layers == ["F.Cu", "B.Cu"]:
                x, y = px((via["x"], via["y"]))
                radius = max(2, via["diameter"] * scale / 2)
                draw.ellipse((x - radius, y - radius, x + radius, y + radius), outline="#bcc6c8")
        for fp in board.footprints:
            x, y, right, bottom = fp.box()
            outside = right < left - 2 or bottom < top - 2 or x > left + span + 2 or y > top + span + 2
            if outside and not any(point.get("ref") == fp.ref for point in points):
                continue
            if layer in (None, f"{fp.side}.Cu"):
                tint = "#ff6647" if fp.ref in finding.get("blocked_by", []) else "#5c898a"
                for ring in fp.courtyard_world():
                    polygon(ring, None, tint)
                draw.text(px(fp.position), fp.ref, fill=tint)
            for pad in fp.pads:
                if layer is not None and layer not in pad.layers:
                    continue
                geometry = _pad_polygon(fp, pad)
                if geometry is not None:
                    polygon(geometry.exterior.coords, "#b89f54")
        if finding.get("start_mm") and finding.get("end_mm"):
            draw.line([px(finding[key]) for key in ("start_mm", "end_mm")], fill="#73eff8", width=3)
        for i, point in enumerate(points):
            point_layers = [point["layer"]] if point.get("layer") else point.get("layers", [])
            if point_layers and layer and all(p.split(".")[0] != layer.split(".")[0] for p in point_layers):
                continue
            x, y = px((point["x_mm"], point["y_mm"]))
            draw.ellipse((x - 6, y - 6, x + 6, y + 6), outline="#ff7454", width=2)
            label = ".".join(p for p in (point.get("ref"), point.get("pad")) if p) or str(i + 1)
            draw.text((x + 8, y + 5), label, fill="white", stroke_width=1, stroke_fill="#102126")
        draw.rectangle((0, 0, 449, 39), fill="#102126")
        draw.text((8, 8), f"{finding['kind']}  |  {layer or 'layer unknown'}", fill="white")
        draw.text((8, 23), f"{span:.2f} mm  |  purple: mask artwork  |  green: zone boundaries", fill="#bdced0")
        image.paste(panel, (index * 450, 0))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def assembly_overlay_image(board: Board, silk_audit: dict | None = None) -> bytes:
    """Render side-by-side Top and Bottom overlay (Silkscreen + Fab Assembly) diagnostic PNG."""
    from PIL import Image, ImageDraw

    from . import silkscreen as silk_mod

    audit = silk_audit or silk_mod.audit_board(board)
    box = board.outline_box or (0.0, 0.0, 10.0, 10.0)
    x0, y0, x1, y1 = box
    # Include overflowing visible text bboxes so out-of-board Fab/Silk texts remain clearly visible.
    for t in board.silkscreen_texts:
        if not t.get("visible"):
            continue
        pos = t.get("pos_mm")
        bb = t.get("bbox_mm")
        if isinstance(pos, (list, tuple)) and len(pos) == 2:
            hw = (float(bb[0]) / 2.0) if (isinstance(bb, (list, tuple)) and len(bb) == 2) else 0.5
            hh = (float(bb[1]) / 2.0) if (isinstance(bb, (list, tuple)) and len(bb) == 2) else 0.5
            x0 = min(x0, float(pos[0]) - hw)
            x1 = max(x1, float(pos[0]) + hw)
            y0 = min(y0, float(pos[1]) - hh)
            y1 = max(y1, float(pos[1]) + hh)
    pad = max(1.2, 0.08 * max(x1 - x0, y1 - y0, 4.0))
    left, top = x0 - pad, y0 - pad
    span_x = max(x1 - x0 + 2 * pad, 2.0)
    span_y = max(y1 - y0 + 2 * pad, 2.0)

    pw, ph, header_h = 460, 500, 56
    avail_w, avail_h = pw - 20, ph - header_h - 16
    scale = min(avail_w / span_x, avail_h / span_y)
    ox = (pw - span_x * scale) / 2.0
    oy = header_h + (ph - header_h - span_y * scale) / 2.0

    canvas = Image.new("RGB", (pw * 2, ph), "#0e1a1f")
    sides = (
        ("F", "Top Overlay (F.SilkS) + Assembly (F.Fab)", "F.Silkscreen", "F.Fab", False),
        ("B", "Bottom Overlay (B.SilkS) + Assembly (B.Fab, mirrored)", "B.Silkscreen", "B.Fab", True),
    )

    for idx, (side, title, silk_layer, fab_layer, mirror_x) in enumerate(sides):
        panel = Image.new("RGB", (pw, ph), "#0e1a1f")
        draw = ImageDraw.Draw(panel)

        def px(pt, *, _mirror=mirror_x):
            x, y = pt
            sx = (left + span_x - x) if _mirror else (x - left)
            return ox + sx * scale, oy + (y - top) * scale

        def poly(ring, fill, outline=None, *, _draw=draw, _px=px):
            if len(ring) >= 3:
                _draw.polygon([_px(p) for p in ring], fill=fill, outline=outline)

        for shape in board.outline:
            poly(shape.outer, "#183c34", "#95bcae")
            for hole in shape.holes:
                poly(hole, "#0e1a1f", "#95bcae")

        for fp in board.footprints:
            if fp.side == side:
                for ring in fp.courtyard_world():
                    poly(ring, "#1f4d43", "#5c898a")
            for p in fp.pads:
                if f"{side}.Cu" not in p.layers:
                    continue
                geom = _pad_polygon(fp, p)
                if geom is not None:
                    poly(list(geom.exterior.coords), "#b89f54")

        # Draw Fab assembly texts first (cyan; orange/red if defective).
        # Draw every scaled F.Fab/B.Fab bounding box faithfully, and draw bitmap callout labels ONLY
        # without colliding with already-drawn labels (prioritizing defects first, then larger bodies)
        # so the visual QA panel never invents fake overlaps when KiCad fab_overlaps == 0.
        fab_items = []
        for t in board.silkscreen_texts:
            if not t.get("visible") or t.get("layer") != fab_layer:
                continue
            pos = t.get("pos_mm")
            if not (isinstance(pos, (list, tuple)) and len(pos) == 2):
                continue
            bb = t.get("bbox_mm") or [0.8, 0.5]
            hw, hh = max(float(bb[0]) / 2.0, 0.15), max(float(bb[1]) / 2.0, 0.15)
            p0 = px((float(pos[0]) - hw, float(pos[1]) - hh))
            p1 = px((float(pos[0]) + hw, float(pos[1]) + hh))
            rx0, rx1 = min(p0[0], p1[0]), max(p0[0], p1[0])
            ry0, ry1 = min(p0[1], p1[1]), max(p0[1], p1[1])
            bad = bool(
                t.get("outside_board")
                or t.get("overlaps_fab")
                or t.get("exceeds_body")
                or t.get("mirror_mismatch")
            )
            area_px = max(1.0, (rx1 - rx0) * (ry1 - ry0))
            fab_items.append((not bad, -area_px, rx0, ry0, rx1, ry1, bad, t))

        for _ok_flag, _neg_area, rx0, ry0, rx1, ry1, bad, _t in fab_items:
            color = "#ff6d42" if bad else "#5ce1e6"
            draw.rectangle((rx0, ry0, rx1, ry1), outline=color, width=2 if bad else 1)

        drawn_label_boxes: list[tuple[float, float, float, float]] = []

        def _label_free(
            lx0: float,
            ly0: float,
            lx1: float,
            ly1: float,
            boxes: list[tuple[float, float, float, float]] = drawn_label_boxes,
        ) -> bool:
            if lx0 < 2 or lx1 > pw - 2 or ly0 < header_h + 2 or ly1 > ph - 2:
                return False
            for ox0, oy0, ox1, oy1 in boxes:
                if lx0 < ox1 + 2 and lx1 + 2 > ox0 and ly0 < oy1 + 1 and ly1 + 1 > oy0:
                    return False
            return True

        for _ok_flag, _neg_area, rx0, ry0, rx1, ry1, bad, t in sorted(fab_items, key=lambda r: (r[0], r[1])):
            label = (f"FAB:{t.get('text', '')}" if t.get("outside_board") else str(t.get("text", "")))[:16]
            if not label:
                continue
            lw = len(label) * 6.0
            lh = 10.0
            # Prefer centered inside large bodies; otherwise above/below only if non-overlapping (always show defects).
            candidates = [
                ((rx0 + rx1 - lw) / 2.0, (ry0 + ry1 - lh) / 2.0),
                (rx0, ry0 - lh - 1.0),
                (rx0, ry1 + 1.0),
            ]
            color = "#ff6d42" if bad else "#5ce1e6"
            for lx, ly in candidates:
                if bad or _label_free(lx, ly, lx + lw, ly + lh):
                    if not bad and not _label_free(lx, ly, lx + lw, ly + lh):
                        continue
                    draw.text((max(2.0, min(pw - lw - 2.0, lx)), max(header_h + 2.0, ly)), label, fill=color)
                    drawn_label_boxes.append((lx, ly, lx + lw, ly + lh))
                    break

        # Draw Silkscreen overlay texts on top (bright cream/gold; red if defective).
        for t in board.silkscreen_texts:
            if not t.get("visible") or t.get("layer") != silk_layer:
                continue
            pos = t.get("pos_mm")
            if not (isinstance(pos, (list, tuple)) and len(pos) == 2):
                continue
            bb = t.get("bbox_mm") or [0.8, 0.8]
            hw, hh = max(float(bb[0]) / 2.0, 0.2), max(float(bb[1]) / 2.0, 0.2)
            p0 = px((float(pos[0]) - hw, float(pos[1]) - hh))
            p1 = px((float(pos[0]) + hw, float(pos[1]) + hh))
            rx0, rx1 = min(p0[0], p1[0]), max(p0[0], p1[0])
            ry0, ry1 = min(p0[1], p1[1]), max(p0[1], p1[1])
            bad = bool(
                t.get("outside_board")
                or t.get("under_body")
                or t.get("overlaps_silk")
                or (t.get("pad_clearance_mm") is not None and float(t["pad_clearance_mm"]) < 0.20)
            )
            color = "#ff4b4b" if bad else "#fff4b8"
            draw.rectangle((rx0, ry0, rx1, ry1), outline=color, width=2)
            draw.text((rx0 + 2, max(header_h + 2, ry0 + 1)), str(t.get("text", ""))[:20], fill=color)

        draw.rectangle((0, 0, pw - 1, header_h - 1), fill="#102126")
        draw.text((10, 8), title, fill="white")
        cnt = audit.get("counts", {})
        mode = audit.get("overlay_mode", "unknown")
        bsize = audit.get("board_size_mm")
        sz_txt = f"{bsize[0]:.1f}x{bsize[1]:.1f}mm" if bsize else "size=?"
        summary = (
            f"mode={mode} | {sz_txt} | refs={audit.get('visible_ref_designators', 0)} "
            f"fab={audit.get('visible_fab_texts', 0)} | out={cnt.get('fab_outside_board', 0)} "
            f"ovl={cnt.get('fab_overlaps', 0)} big={cnt.get('fab_oversized', 0)} "
            f"mir={cnt.get('mirror_mismatches', 0)} score={audit.get('dfm_score')}"
        )
        draw.text((10, 24), summary[:78], fill="#bdced0")
        draw.text((10, 39), "gold: SilkS | cyan: Fab | red/orange: outside-board or DFM violation", fill="#9bb4b8")
        canvas.paste(panel, (idx * pw, 0))

    buf = io.BytesIO()
    canvas.save(buf, format="PNG")
    return buf.getvalue()


def _layer_colour(name: str) -> str:
    if name in _LAYER_COLOURS:
        return _LAYER_COLOURS[name]
    try:
        return _INNER[(int(name[2:].split(".")[0]) - 1) % len(_INNER)]
    except ValueError:
        return "#888"


def _pts(poly) -> str:
    return " ".join(f"{x:.3f},{y:.3f}" for x, y in poly)


def svg(board: Board, evaluation: dict | None = None, *, width_px: int = 640,
        rooms: list[dict] | None = None) -> str:
    box = board.outline_box or (0.0, 0.0, 10.0, 10.0)
    for fp in board.footprints:
        b = fp.box()
        box = (min(box[0], b[0]), min(box[1], b[1]), max(box[2], b[2]), max(box[3], b[3]))
    pad = 2.0
    x0, y0, w, h = box[0] - pad, box[1] - pad, box[2] - box[0] + 2 * pad, box[3] - box[1] + 2 * pad
    flagged, waived = set(), set()
    if evaluation:
        for f in evaluation["legality"]["findings"]:
            if not f["fixed"]:
                (waived if f["waived_by"] else flagged).update(f["refs"])
    out = [(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{x0:.3f} {y0:.3f} {w:.3f} {h:.3f}" '
           f'width="{width_px}" height="{width_px * h / w:.0f}" class="board">')]
    for o in board.outline:
        out.append(f'<polygon points="{_pts(o.outer)}" class="outline"/>')
        out += [f'<polygon points="{_pts(hole)}" class="hole"/>' for hole in o.holes]
    for rm in rooms or ():
        dom = str(rm.get("domain") or "mixed")
        fill_c, stroke_c = _ROOM_COLOURS.get(dom, _ROOM_COLOURS["mixed"])
        r_name = str(rm.get("name") or dom)
        r_mode = str(rm.get("effective_mode") or "elastic")
        dash = "" if r_mode == "rigid" else ' stroke-dasharray="0.8 0.5"'
        label_xy = None
        for ring in rm.get("rings") or ():
            if len(ring) < 3:
                continue
            out.append(
                f'<polygon points="{_pts(ring)}" fill="{fill_c}" stroke="{stroke_c}" '
                f'stroke-width="0.22"{dash} class="room-poly"><title>{html.escape(r_name)} '
                f'({html.escape(dom)}, {html.escape(r_mode)})</title></polygon>'
            )
            if label_xy is None:
                rx = sum(p[0] for p in ring) / len(ring)
                ry = min(p[1] for p in ring) + 1.4
                label_xy = (rx, ry)
        if label_xy is not None:
            fs_rm = max(0.85, min(2.2, 0.025 * min(w, h)))
            out.append(
                f'<text x="{label_xy[0]:.3f}" y="{label_xy[1]:.3f}" font-size="{fs_rm:.2f}" '
                f'fill="{stroke_c}" text-anchor="middle" class="room-lbl">'
                f'{html.escape(r_name[:22])}</text>'
            )
    for t in sorted(board.routing.get("tracks", []), key=lambda t: t["layer"] != "B.Cu"):
        out.append(f'<polyline points="{_pts(t["points"])}" stroke="{_layer_colour(t["layer"])}" '
                   f'stroke-width="{t["width"]}" class="track"/>')
    out += [f'<circle cx="{v["x"]}" cy="{v["y"]}" r="{v["diameter"] / 2}" class="via"/>'
            for v in board.routing.get("vias", [])]
    for side in ("B", "F"):
        for fp in board.footprints:
            if fp.side != side:
                continue
            cls = "fp-f" if side == "F" else "fp-b"
            for poly in fp.courtyard_world():
                extra = " flagged" if fp.ref in flagged else " waived" if fp.ref in waived else ""
                out.append(f'<polygon points="{_pts(poly)}" class="{cls}{extra}"><title>{html.escape(fp.ref)} '
                           f'{html.escape(fp.value)} ({side})</title></polygon>')
            for p, (px, py) in fp.pads_world():
                r = max(min(p.size) / 2, 0.08)
                out.append(f'<circle cx="{px:.3f}" cy="{py:.3f}" r="{r:.3f}" class="pad-{side.lower()}"/>')
    planes = metrics.zone_nets(board)
    for net, pts in metrics.net_points(board).items():
        if net in planes:
            continue
        for a, b in metrics.mst_edges(pts):
            out.append(f'<line x1="{a[0]:.3f}" y1="{a[1]:.3f}" x2="{b[0]:.3f}" y2="{b[1]:.3f}" class="rat"/>')
    for t in board.silkscreen_texts:
        if not t.get("visible"):
            continue
        pos = t.get("pos_mm")
        if not (isinstance(pos, (list, tuple)) and len(pos) == 2):
            continue
        layer = t.get("layer", "")
        cls = "silk-txt" if "Silkscreen" in layer else "fab-txt"
        if t.get("outside_board"):
            cls += " txt-bad"
        fs = max(0.35, min(1.3, float(t.get("height_mm") or 0.8)))
        out.append(
            f'<text x="{float(pos[0]):.3f}" y="{float(pos[1]):.3f}" font-size="{fs:.2f}" '
            f'text-anchor="middle" dominant-baseline="central" class="{cls}">'
            f'{html.escape(str(t.get("text", ""))[:20])}</text>'
        )
    out.append("</svg>")
    return "".join(out)


_CSS = """
:root { color-scheme: light dark; --bg:#fafafa; --fg:#1a1a1a; --card:#fff; --line:#ddd; --muted:#666; }
@media (prefers-color-scheme: dark) { :root { --bg:#16181b; --fg:#e6e6e6; --card:#202327; --line:#353a40; --muted:#9aa; } }
body { background:var(--bg); color:var(--fg); font:14px/1.45 system-ui, sans-serif; margin:16px; }
h1 { font-size:18px; margin:0 0 12px; }
.grid { display:flex; flex-wrap:wrap; gap:16px; }
.card { background:var(--card); border:1px solid var(--line); border-radius:8px; padding:12px; max-width:100%; }
.card h2 { font-size:15px; margin:0 0 8px; }
svg.board { max-width:100%; height:auto; background:#0d2b16; border-radius:4px; }
.outline { fill:#173d22; stroke:#d0d070; stroke-width:0.15; }
.hole { fill:#0d2b16; stroke:#d0d070; stroke-width:0.1; }
.track { fill:none; stroke-linecap:round; opacity:0.55; }
.via { fill:#bbb; opacity:0.7; }
.fp-f { fill:rgba(80,140,255,0.28); stroke:#6fa0ff; stroke-width:0.08; }
.fp-b { fill:rgba(255,90,90,0.22); stroke:#ff7a7a; stroke-width:0.08; stroke-dasharray:0.3 0.2; }
.flagged { stroke:#ff9d00; stroke-width:0.18; }
.waived { stroke:#ff9d00; stroke-width:0.06; stroke-dasharray:0.25 0.2; }
.pad-f { fill:#e8c35a; } .pad-b { fill:#c99a5a; opacity:0.75; }
.rat { stroke:#cfcfcf; stroke-width:0.06; opacity:0.6; }
.silk-txt { fill:#fff4b8; font-family:monospace; opacity:0.9; }
.fab-txt { fill:#5ce1e6; font-family:monospace; opacity:0.65; }
.room-lbl { font-family:system-ui, sans-serif; font-weight:600; opacity:0.78; pointer-events:none; }
.txt-bad { fill:#ff6d42; opacity:1.0; font-weight:bold; }
table { border-collapse:collapse; margin-top:8px; font-size:13px; }
td { padding:2px 8px 2px 0; border-bottom:1px solid var(--line); vertical-align:top; }
td:first-child { color:var(--muted); }
.legend { color:var(--muted); font-size:12px; margin-bottom:12px; }
"""


def _rows(panel: Panel) -> list[tuple[str, str]]:
    from . import silkscreen as silk_mod

    b, e = panel.board, panel.evaluation
    rows = [("parts F / B", f"{b.side_counts()['F']} / {b.side_counts()['B']}"),
            ("copper layers", str(b.layer_count)),
            ("layer roles", ", ".join(f"{r.layer}:{r.role}{'(' + r.net + ')' if r.net else ''}"
                                      for r in b.stackup.roles))]
    if b.silkscreen_texts:
        sa = silk_mod.audit_board(b)
        cnt = sa["counts"]
        rows.append((
            "silkscreen / fab",
            (
                f"mode={sa['overlay_mode']}, score={sa['dfm_score']}, refs={sa['visible_ref_designators']}, "
                f"fab={sa['visible_fab_texts']}, fab_out={cnt['fab_outside_board']}, "
                f"silk_out={cnt['silk_outside_board']}, under_body={cnt['under_body']}"
            ),
        ))
    if e:
        legal = e["legality"]
        m = e["metrics"]
        ps = e["pro_score"]
        rows += [
            ("legality", (f"{legal['violations']} violations ({legal['by_kind']}), {legal['waived']} waived, "
                         f"{legal['fixed_only']} fixed-only")),
            ("HPWL signal", f"{m['hpwl']['signal_mm']:.1f} mm"),
            ("ratsnest crossings", f"{m['crossings']['count']} / {m['crossings']['edges']} edges"),
            ("RUDY peak / over", f"{m['rudy'].get('peak')} / {m['rudy'].get('over_capacity_fraction')}"),
            ("decap pin distance", json.dumps(m["critical_loops"]["decap_pin_distance"])),
            (f"Pro Score v{ps['version']}", f"{ps['score']}  {json.dumps(ps['components'])}"),
        ]
    if panel.route:
        r = panel.route
        rows.append(("route check", (f"coverage {r['coverage']:.1%}, unrouted {r['unrouted']}, vias {r['vias']}, "
                                    f"{r['track_length_mm']:.0f} mm")))
    return rows


def gallery(panels: list[Panel], out: str | Path, title: str = "Placement gallery") -> Path:
    out = Path(out)
    cards = []
    for panel in panels:
        table = "".join(f"<tr><td>{html.escape(k)}</td><td>{html.escape(v)}</td></tr>" for k, v in _rows(panel))
        cards.append(f'<div class="card"><h2>{html.escape(panel.title)}</h2>'
                     f'{svg(panel.board, panel.evaluation, rooms=panel.rooms)}'
                     f"<table>{table}</table></div>")
    page = (f"<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' "
            f"content='width=device-width, initial-scale=1'><title>{html.escape(title)}</title>"
            f"<style>{_CSS}</style></head><body><h1>{html.escape(title)}</h1>"
            "<div class='legend'>blue = front parts, red dashed = back parts, orange = legality finding "
            "(thin dashed = accepted by a project rule on the input board), "
            "grey lines = pin-pair ratsnest of signal nets, coloured lines = existing copper by layer</div>"
            f"<div class='grid'>{''.join(cards)}</div></body></html>")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(page, encoding="utf-8")
    return out

# SPDX-License-Identifier: MIT
"""KiCad adapter for the Board IR (any format KiCad 10 can load, KiCad 5 included).

Reading and writing go through KiCad's own ``pcbnew`` (``kicad_pcbnew_helper``)
so net classes, rules, courtyards and flips mean exactly what KiCad means.
The only thing read from the file text is the stackup, because pcbnew's SWIG
layer does not expose ``BOARD_STACKUP``.  The user's file is only ever read;
writes always go to a new path (principle P8).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

from ..ir import (
    Board,
    Capabilities,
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
from ..sexpr import parse
from ..toolchain import kicad, sha256_file

HELPER = Path(__file__).resolve().with_name("kicad_pcbnew_helper.py")
SIDECARS = (".kicad_pro", ".kicad_dru")
CAPABILITIES = Capabilities(can_flip=True, can_rotate_any_angle=True, can_write_copper=True, can_live_apply=False)


class KiCadAdapterError(RuntimeError):
    pass


def run_helper(*args: str | Path, timeout_s: int = 900) -> str:
    cmd = [str(kicad().python), "-I", str(HELPER), *map(str, args)]
    done = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout_s,
                          check=False)
    if done.returncode != 0:
        noise = "swig/python detected a memory leak"
        err = "\n".join(line for line in done.stderr.splitlines() if noise not in line)
        raise KiCadAdapterError(f"pcbnew helper '{args[0]}' failed: {err.strip()[-1500:]}")
    return done.stdout


# --------------------------------------------------------------------------
# stackup (file text)
# --------------------------------------------------------------------------
_STACK_TYPES = {"copper": "copper", "core": "core", "prepreg": "prepreg"}


def read_stackup(text: str) -> Stackup:
    root = parse(text)
    setup = root.first("setup")
    node = setup.first("stackup") if setup is not None else None
    if node is None:
        return Stackup(source="missing")
    layers = []
    for layer in node.children("layer"):
        kind = str(layer.value("type", default="") or "").lower()
        thick = [float(t[1]) for t in layer.children("thickness") if len(t) > 1]
        eps = layer.floats("epsilon_r")
        loss = layer.floats("loss_tangent")
        mapped = _STACK_TYPES.get(kind) or ("mask" if "mask" in kind else "silk" if "silk" in kind
                                            else "paste" if "paste" in kind else "other")
        layers.append(StackupLayer(name=str(layer[1]), type=mapped,
                                   thickness_mm=round(sum(thick), 6) if thick else None,
                                   epsilon_r=eps[0] if eps else None, loss_tangent=loss[0] if loss else None,
                                   material=layer.value("material")))
    return Stackup(source="file", layers=layers)


# --------------------------------------------------------------------------
# reading
# --------------------------------------------------------------------------
def _pad(row: dict, name_to_canon: dict[str, str] | None = None) -> Pad:
    layers = tuple(name_to_canon.get(lyr, lyr) for lyr in row["layers"]) if name_to_canon else tuple(row["layers"])
    return Pad(number=row["number"], net=row["net"], local=tuple(row["local"]), size=tuple(row["size"]),
               rotation=row["rotation"], shape=row["shape"], kind=row["kind"], layers=layers,
               drill=tuple(row["drill"]) if row["drill"] else None, function=row["function"],
               pin_type=row["pin_type"], uuid=row["uuid"])


def _footprint(row: dict, name_to_canon: dict[str, str] | None = None) -> Footprint:
    cy = row["courtyard"]
    return Footprint(
        ref=row["ref"], value=row["value"], lib_id=row["lib_id"], x=row["x"], y=row["y"],
        rotation=row["rotation"], side=row["side"], locked=row["locked"],
        pads=[_pad(p, name_to_canon) for p in row["pads"]],
        courtyard=Courtyard(
            source=cy["source"],
            polygons=[[tuple(p) for p in poly] for poly in cy["polygons"]],
            margin_mm=cy.get("margin_mm"),
            holes=[[[tuple(p) for p in hole] for hole in poly_holes] for poly_holes in cy.get("holes", [])],
        ),
        uuid=row["uuid"], sheet=row["sheet"], description=row["description"], attributes=tuple(row["attributes"]),
        sheet_path=row.get("sheet_path") or None,
        body_bounds_mm=tuple(row["body_bounds_mm"]) if row.get("body_bounds_mm") else None,
        silk_local_mm=tuple(row["silk_local_mm"]) if row.get("silk_local_mm") else None,
    )


def _canonical_order(data: dict) -> None:
    """Fixed list order (P7): KiCad's own item order changes when a file is re-saved."""
    data["footprints"].sort(key=lambda r: (r["ref"], r["uuid"]))
    for key in ("zones", "rule_areas", "obstacles"):
        data[key].sort(key=lambda r: r["uuid"])
    data["routing"]["tracks"].sort(key=lambda t: (t["layer"], t["points"], t["width"], t["net"]))
    data["routing"]["vias"].sort(key=lambda v: (v["x"], v["y"], v["net"], v["diameter"]))


def board_from_dump(data: dict, stackup: Stackup, name: str) -> Board:
    _canonical_order(data)
    name_to_canon = {c["name"]: c["canonical"] for c in data["copper_layers"]}
    board = Board(
        name=name,
        footprints=[_footprint(r, name_to_canon) for r in data["footprints"]],
        outline=[Outline(outer=[tuple(p) for p in o["outer"]], holes=[[tuple(p) for p in h] for h in o["holes"]])
                 for o in data["outline"]["polygons"]],
        outline_valid=data["outline"]["valid"],
        board_area_mm2=data["outline"]["area_mm2"],
        copper_layers=[CopperLayer(name=c["name"], canonical=c["canonical"], index=c["index"],
                                   declared_type=c["type"]) for c in data["copper_layers"]],
        rules=data["rules"],
        netclasses=[NetClass(**c) for c in data["netclasses"]],
        nets=[Net(name=n["name"], netclass=n["class"], pads=n["pads"]) for n in data["nets"]],
        zones=data["zones"],
        rule_areas=data["rule_areas"],
        obstacles=data["obstacles"],
        zone_fill_by_layer_mm2=data["zone_fill_by_layer_mm2"],
        stackup=stackup,
        capabilities=CAPABILITIES,
        source=data["source"],
        routing_items=data["routing_items"],
        routing=data["routing"],
        teardrops=data["teardrops"],
        silkscreen_texts=data.get("silkscreen_texts", []),
        artwork=data.get("artwork", []),
    )
    board.stackup.board_thickness_mm = data["rules"].get("board_thickness")
    return derive(board)


# DRC checks the placer interprets, with KiCad's default severity.  Only a project
# override below the default is kept: KiCad writes every default explicitly when
# it re-saves a project, so the raw table is not a stable fact about the design.
PLACER_DRC_CHECKS = {"courtyards_overlap": "error"}


def read_severities(project: Path) -> dict[str, str]:
    """Project overrides of the DRC checks the placer uses (``.kicad_pro`` rule_severities)."""
    if not project.is_file():
        return {}
    try:
        data = json.loads(project.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    sev = ((data.get("board") or {}).get("design_settings") or {}).get("rule_severities") or {}
    return {k: v for k, v in sorted(sev.items())
            if k in PLACER_DRC_CHECKS and v != PLACER_DRC_CHECKS[k] and v in ("ignore", "warning")}


NIL_UUID = "00000000-0000-0000-0000-000000000000"
_NIL_UUID_TOKEN = f'(uuid "{NIL_UUID}")'


def repair_nil_uuids(pcb_path: Path, salt: str) -> int:
    """Give every item saved with the nil UUID its own deterministic UUID; returns how many.

    KiCad 5 zones carry ``(tstamp 0)``, so a KiCad 10 save writes them all with the nil UUID.
    KiCad's DRC then confuses items that share an ID: on glasgow_fpga the 1.7 mm edge keepout ring
    was checked as if it were the full-board +3V3 plane, every routed via became
    ``items_not_allowed`` and sanitize deleted all of them. Placer zone bookkeeping keyed by UUID
    collapses such zones too. The replacement IDs depend only on the source file (``salt``) and the
    save order, so every read and write of one legacy board agrees on them.
    """
    text = pcb_path.read_text(encoding="utf-8")
    count = text.count(_NIL_UUID_TOKEN)
    if not count:
        return 0
    parts = text.split(_NIL_UUID_TOKEN)
    out = [parts[0]]
    for i, part in enumerate(parts[1:]):
        out.append(f'(uuid "{uuid.uuid5(uuid.NAMESPACE_URL, f"eai-legacy-uuid:{salt}:{i}")}")')
        out.append(part)
    pcb_path.write_text("".join(out), encoding="utf-8")
    return count


def _upgrade_legacy_copy(src: Path, tmp_dir: Path, report: dict | None = None) -> Path:
    """Upgrade a legacy KiCad board (e.g. KiCad 5 version 20171130) inside a temp copy (P8-safe).

    KiCad's own load and save (not ``kicad-cli pcb upgrade``) so the in-board net classes reach the
    ``.kicad_pro``; then nil UUIDs are made unique (:func:`repair_nil_uuids`).
    """
    staged = tmp_dir / "legacy_src"
    staged.mkdir(parents=True, exist_ok=True)
    src_copy = staged / src.name
    shutil.copyfile(src, src_copy)
    dst = tmp_dir / src.name
    for suffix in SIDECARS:
        sidecar = src.with_suffix(suffix)
        if sidecar.is_file():
            shutil.copyfile(sidecar, src_copy.with_suffix(suffix))
            shutil.copyfile(sidecar, dst.with_suffix(suffix))
    out_json = tmp_dir / "upgrade_legacy.json"
    try:
        run_helper("upgrade_legacy", src_copy, dst, out_json)
        info = json.loads(out_json.read_text(encoding="utf-8"))
        info["method"] = "pcbnew_save"
    except KiCadAdapterError as exc:
        # Some legacy files only open through kicad-cli's importer; that path writes no project,
        # so the board's own net classes are lost (reported, not hidden).
        shutil.copyfile(src_copy, dst)
        done = subprocess.run(
            [str(kicad().cli), "pcb", "upgrade", "--force", str(dst)],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120, check=False,
        )
        if done.returncode != 0:
            raise KiCadAdapterError(
                f"kicad-cli pcb upgrade failed: {(done.stderr or done.stdout).strip()[-1000:]}") from exc
        info = {"method": "kicad_cli_upgrade", "netclasses_migrated": False,
                "pcbnew_error": str(exc)[-300:]}
    info["nil_uuids_repaired"] = repair_nil_uuids(dst, sha256_file(src))
    if report is not None:
        report.update(info)
    return dst


def _legacy_file(src: Path) -> bool:
    with src.open("rb") as board_file:
        header = board_file.read(4096)
    version = re.search(rb"\(version\s+(\d+)\)", header)
    return version is not None and int(version[1]) < 20200101


_TOP_COPPER_GR_KINDS = frozenset({"gr_poly", "gr_rect", "gr_circle", "gr_line", "gr_arc"})
_LAYER_RE = re.compile(r'\(layer\s+"([^"]+)"\)')
# Matches both KiCad 8/9 numeric `(net 31)` and KiCad 10+ named `(net "+3V0")`; excludes `(net 0)` and `(net "")`.
_NET_REF_RE = re.compile(r'\(net\s+(?:([1-9]\d*)|"([^"]+)")\)')
_LOCKED_RE = re.compile(r"\(locked(?:\s+yes)?\)")
_XY_RE = re.compile(r"\(xy\s+([-0-9.eE]+)\s+([-0-9.eE]+)\)")
_START_END_RE = re.compile(r"\((?:start|end|center|mid)\s+([-0-9.eE]+)\s+([-0-9.eE]+)\)")


def _iter_top_level_gr_spans(pcb_text: str) -> list[tuple[int, int, str]]:
    """Return ``(start_idx, end_idx, kind)`` for top-level ``(gr_*)`` blocks inside ``(kicad_pcb ...)``."""
    spans: list[tuple[int, int, str]] = []
    n = len(pcb_text)
    i = 0
    depth = 0
    in_str = False
    while i < n:
        ch = pcb_text[i]
        if in_str:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            i += 1
            continue
        if ch == "(":
            depth += 1
            if depth == 2:
                # Read head token of top-level board child
                j = i + 1
                while j < n and pcb_text[j].isspace():
                    j += 1
                k = j
                while k < n and not pcb_text[k].isspace() and pcb_text[k] not in "()":
                    k += 1
                kind = pcb_text[j:k]
                if kind in _TOP_COPPER_GR_KINDS:
                    start = i
                    sub_depth = 1
                    p = k
                    sub_str = False
                    while p < n and sub_depth > 0:
                        c2 = pcb_text[p]
                        if sub_str:
                            if c2 == "\\" and p + 1 < n:
                                p += 2
                                continue
                            if c2 == '"':
                                sub_str = False
                        elif c2 == '"':
                            sub_str = True
                        elif c2 == "(":
                            sub_depth += 1
                        elif c2 == ")":
                            sub_depth -= 1
                        p += 1
                    spans.append((start, p, kind))
                    depth -= 1
                    i = p
                    continue
        elif ch == ")":
            depth = max(0, depth - 1)
        i += 1
    return spans


def read_copper_graphics(pcb_text: str) -> list[dict]:
    """Extract board-level copper graphics (``gr_poly``/``gr_rect``/``gr_circle`` on F.Cu/B.Cu)."""
    out: list[dict] = []
    for start, end, kind in _iter_top_level_gr_spans(pcb_text):
        blk = pcb_text[start:end]
        lm = _LAYER_RE.search(blk)
        if not lm:
            continue
        lyr = lm.group(1)
        if lyr not in ("F.Cu", "B.Cu"):
            continue
        pts = [(float(a), float(b)) for a, b in _XY_RE.findall(blk)]
        if not pts:
            pts = [(float(a), float(b)) for a, b in _START_END_RE.findall(blk)]
        if not pts:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
        nm = _NET_REF_RE.search(blk)
        net_val: int | str = int(nm.group(1)) if (nm and nm.group(1)) else (nm.group(2) if (nm and nm.group(2)) else 0)
        out.append({
            "kind": kind,
            "layer": lyr,
            "side": "F" if lyr == "F.Cu" else "B",
            "net": net_val,
            "locked": bool(_LOCKED_RE.search(blk)),
            "bounds_mm": [round(x0, 4), round(y0, 4), round(x1, 4), round(y1, 4)],
            "area_mm2": round(max(0.0, (x1 - x0) * (y1 - y0)), 4),
        })
    return out


def _strip_unlocked_copper_graphics(pcb_path: Path) -> int:
    """Strip unlocked net-attached board-level copper graphic routing polygons (e.g. manual RF gr_poly).

    Leaves locked copper artwork, netless graphics, Edge.Cuts, silkscreen, and fab untouched.
    """
    text = pcb_path.read_text(encoding="utf-8", errors="replace")
    remove_spans: list[tuple[int, int]] = []
    for start, end, _kind in _iter_top_level_gr_spans(text):
        blk = text[start:end]
        lm = _LAYER_RE.search(blk)
        if not lm or not lm.group(1).endswith(".Cu"):
            continue
        if _LOCKED_RE.search(blk):
            continue
        if not _NET_REF_RE.search(blk):
            continue
        remove_spans.append((start, end))
    if not remove_spans:
        return 0
    parts: list[str] = []
    cursor = 0
    for s, e in remove_spans:
        parts.append(text[cursor:s])
        cursor = e
    parts.append(text[cursor:])
    pcb_path.write_text("".join(parts), encoding="utf-8")
    return len(remove_spans)


def read_board(path: str | Path, *, include_fill: bool = False) -> Board:
    path = Path(path).resolve()
    if not path.is_file():
        raise KiCadAdapterError(f"board not found: {path}")
    upgraded = False
    with tempfile.TemporaryDirectory(prefix="eai_dump_") as tmp:
        tmp_dir = Path(tmp)
        out = tmp_dir / "dump.json"
        load_path = path
        legacy_info: dict = {}
        if _legacy_file(path):
            # Read what write_board will write: the same upgraded copy, so net classes and the
            # repaired zone UUIDs agree between the basis board and every board saved from it.
            load_path = _upgrade_legacy_copy(path, tmp_dir, legacy_info)
            upgraded = True
        try:
            run_helper("dump", load_path, out, "1" if include_fill else "0")
        except KiCadAdapterError:
            if upgraded:
                raise
            # Legacy KiCad 4/5 boards fail direct KiCad 10 LoadBoard; upgrade a temp copy (never src, P8).
            load_path = _upgrade_legacy_copy(path, tmp_dir, legacy_info)
            run_helper("dump", load_path, out, "1" if include_fill else "0")
            upgraded = True
        data = json.loads(out.read_text(encoding="utf-8"))
        pcb_text = load_path.read_text(encoding="utf-8", errors="replace")
        stackup = read_stackup(pcb_text)
        copper_graphics = read_copper_graphics(pcb_text)
    data["source"].update({"path": str(path), "sha256": sha256_file(path)})
    if upgraded:
        data["source"]["upgraded_from_legacy"] = True
        if legacy_info:
            data["source"]["legacy_upgrade"] = legacy_info
    board = board_from_dump(data, stackup, path.stem)
    board.copper_graphics = copper_graphics
    board.drc_severities = read_severities(path.with_suffix(".kicad_pro"))
    # pin names the board file lacks (a board converted from another EDA) come from its schematics
    from . import kicad_sch

    found = kicad_sch.enrich(board, path)
    if found["pads_named"] or found["pads_typed"] or found["sheets_assigned"] or found["units_mapped"]:
        board.source["schematic_pins"] = found
    return board


# --------------------------------------------------------------------------
# writing
# --------------------------------------------------------------------------
def write_board(src: str | Path, board: Board, dst: str | Path, *, strip_routing: bool = False,
                strip_zones: bool = False, unfill_zones: bool = False,
                preserve_outside_routing: bool = False, keep_locked_routing: bool = False,
                clean_silkscreen: bool = False, silkscreen_config: dict | None = None,
                result_out: dict | None = None) -> Path:
    """Write ``board``'s placement into a new file ``dst`` (never ``src``) with its project sidecars.

    ``keep_locked_routing`` drops only unlocked tracks and vias: locked copper is designer
    pre-route copper (for example a high-current path laid before routing) and stays as fixed
    wiring for the router. Zone fills are invalidated as with ``unfill_zones``.
    """
    src, dst = Path(src).resolve(), Path(dst).resolve()
    if src == dst:
        raise KiCadAdapterError("refusing to overwrite the source board (principle P8)")
    dst.parent.mkdir(parents=True, exist_ok=True)
    for suffix in SIDECARS:
        if src.with_suffix(suffix).is_file():
            shutil.copyfile(src.with_suffix(suffix), dst.with_suffix(suffix))
    with tempfile.TemporaryDirectory(prefix="eai_place_") as tmp:
        placement = Path(tmp) / "placement.json"
        placement.write_text(json.dumps(board.placement()), encoding="utf-8")
        result_path = Path(tmp) / "result.json"
        mode = (
            "4" if preserve_outside_routing
            else "5" if keep_locked_routing and not strip_zones
            else "2" if strip_zones
            else "3" if unfill_zones
            else "1" if strip_routing
            else "0"
        )
        silk_arg = "0"
        if silkscreen_config is not None:
            if silkscreen_config.get("policy") != "off":
                silk_cfg_path = Path(tmp) / "silkscreen_config.json"
                silk_cfg_path.write_text(json.dumps(silkscreen_config), encoding="utf-8")
                silk_arg = str(silk_cfg_path)
        elif clean_silkscreen:
            silk_arg = "1"
        legacy_info: dict = {}
        load_path = _upgrade_legacy_copy(src, Path(tmp), legacy_info) if _legacy_file(src) else src
        run_helper("place", load_path, placement, dst, mode, result_path, silk_arg)
        result = json.loads(result_path.read_text(encoding="utf-8"))
        if board.outline_change:
            spec = Path(tmp) / "outline.json"
            spec.write_text(json.dumps(board.outline_change), encoding="utf-8")
            outline_result = Path(tmp) / "outline_result.json"
            run_helper("set_outline", dst, spec, outline_result)
            result["outline_change"] = json.loads(outline_result.read_text(encoding="utf-8"))
        if legacy_info:
            result["legacy_upgrade"] = legacy_info
    if (strip_routing or strip_zones or unfill_zones or keep_locked_routing) and not preserve_outside_routing:
        stripped_gr = _strip_unlocked_copper_graphics(dst)
        if stripped_gr:
            result["stripped_copper_graphics"] = stripped_gr
    if result_out is not None:
        result_out.update(result)
    if result["missing"]:
        raise KiCadAdapterError(f"{len(result['missing'])} footprints of the placement are not on the board")
    return dst


def refill_copy(src: Path, dst: Path) -> Path:
    """Refill a working copy against its project rules and persist the exact checked geometry."""
    src, dst = src.resolve(), dst.resolve()
    if src == dst:
        raise KiCadAdapterError("refill requires a separate output path")
    dst.parent.mkdir(parents=True, exist_ok=True)
    for suffix in SIDECARS:
        sidecar = src.with_suffix(suffix)
        if sidecar.is_file():
            shutil.copyfile(sidecar, dst.with_suffix(suffix))
    run_helper("refill", src, dst)
    return dst


def lock_routing_copy(src: Path, dst: Path) -> Path:
    """Make retained ECO copper fixed for the router, with the matching rule files."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    run_helper("lock_routing", src, dst, dst.with_suffix(".lock.json"))
    for suffix in SIDECARS:
        sidecar = src.with_suffix(suffix)
        if sidecar.is_file():
            shutil.copyfile(sidecar, dst.with_suffix(suffix))
    return dst


def center_board_on_sheet(
    src: Path,
    dst: Path,
    *,
    page_width_mm: float = 0.0,
    page_height_mm: float = 0.0,
) -> dict:
    """Translate the entire board cleanly to the center of its KiCad drawing sheet.

    Updates GridOrigin (top-left of board) and AuxOrigin (bottom-left of board),
    performs a pure rigid translation without refilling copper zones, copies KiCad sidecars when ``src != dst``,
    and returns the centering metadata (sheet size, shift vector, before/after centers).
    """
    src, dst = Path(src).resolve(), Path(dst).resolve()
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src != dst:
        for suffix in SIDECARS:
            sidecar = src.with_suffix(suffix)
            if sidecar.is_file():
                shutil.copyfile(sidecar, dst.with_suffix(suffix))
    with tempfile.TemporaryDirectory(prefix="eai_center_") as tmp:
        result_path = Path(tmp) / "center.json"
        run_helper(
            "center_on_sheet",
            src,
            dst,
            result_path,
            f"{float(page_width_mm):.3f}",
            f"{float(page_height_mm):.3f}",
        )
        return json.loads(result_path.read_text(encoding="utf-8"))

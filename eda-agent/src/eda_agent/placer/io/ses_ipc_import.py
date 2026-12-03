# SPDX-License-Identifier: MIT
"""SWIG-free Specctra ``.ses`` parser & KiCad 11 / 10.99 IPC copper importer.

Replaces legacy SWIG ``pcbnew.ImportSpecctraSES`` with a pure-Python Specctra
S-expression parser and standard upstream ``kiapi.*`` IPC ``CreateItems``
injection:

- Eliminates KiCad 10's C++ ``specctra_import.cpp`` via-drill clobbering bug by
  extracting exact padstack copper diameter & drill from both ``(shape (circle ...))``
  and KiCad's ``Via[s-e]_<diam>:<drill>_<unit>`` naming convention, then setting
  ``Via.pad_stack`` explicitly in nanometres.
- Ignores ``(placement ...)`` blocks cleanly so duplicate ``REF**`` entries never
  abort routing import.
- Preserves locked S6a/macro tracks and vias natively by only replacing unlocked
  copper (never deleting locked items).
"""

from __future__ import annotations

import contextlib
import itertools
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from eda_agent.units import MM_PER_INCH, MM_PER_MIL

NM_PER_MM = 1_000_000.0

_UNIT_TO_MM: dict[str, float] = {
    "mm": 1.0,
    "um": 0.001,
    "mil": MM_PER_MIL,
    "inch": MM_PER_INCH,
    "cm": 10.0,
}

_VIA_PADSTACK_RE = re.compile(
    r"Via\[(\d+)-(\d+)\]_([0-9.]+):([0-9.]+)_(um|mm|mil)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SesPadstack:
    name: str
    diameter_mm: float
    drill_mm: float
    layers: tuple[str, ...] = ("F.Cu", "B.Cu")


@dataclass(frozen=True)
class SesTrack:
    net: str
    layer: str
    width_mm: float
    start: tuple[float, float]
    end: tuple[float, float]
    is_fixed: bool = False


@dataclass(frozen=True)
class SesVia:
    net: str
    padstack: str
    x_mm: float
    y_mm: float
    diameter_mm: float
    drill_mm: float
    layers: tuple[str, ...] = ("F.Cu", "B.Cu")
    is_fixed: bool = False


@dataclass
class ParsedSes:
    session_name: str
    unit: str
    resolution: float
    mm_per_unit: float
    padstacks: dict[str, SesPadstack] = field(default_factory=dict)
    tracks: list[SesTrack] = field(default_factory=list)
    vias: list[SesVia] = field(default_factory=list)
    skipped_items: int = 0


def _tokenize_sexpr(text: str) -> list[str]:
    """Tokenize Specctra S-expression text handling double-quoted strings and parens."""
    tokens: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "(" or ch == ")":
            tokens.append(ch)
            i += 1
            continue
        if ch == '"':
            j = i + 1
            buf: list[str] = []
            while j < n:
                c = text[j]
                if c == "\\" and j + 1 < n:
                    buf.append(text[j + 1])
                    j += 2
                    continue
                if c == '"':
                    j += 1
                    break
                buf.append(c)
                j += 1
            tokens.append('"' + "".join(buf) + '"')
            i = j
            continue
        j = i
        while j < n and not text[j].isspace() and text[j] not in "()":
            j += 1
        tokens.append(text[i:j])
        i = j
    return tokens


def _parse_sexpr(text: str) -> list[Any]:
    """Iterative S-expression parser (immune to Python recursion limits on large SES files)."""
    tokens = _tokenize_sexpr(text)
    root: list[Any] = []
    stack: list[list[Any]] = [root]
    for tok in tokens:
        if tok == "(":
            node: list[Any] = []
            stack[-1].append(node)
            stack.append(node)
        elif tok == ")":
            if len(stack) > 1:
                stack.pop()
        else:
            if len(tok) >= 2 and tok[0] == '"' and tok[-1] == '"':
                stack[-1].append(tok[1:-1])
            else:
                stack[-1].append(tok)
    return root


def _find_child(node: list[Any], keyword: str) -> list[Any] | None:
    kw = keyword.lower()
    for item in node:
        if isinstance(item, list) and item and isinstance(item[0], str) and item[0].lower() == kw:
            return item
    return None


def _iter_children(node: list[Any], keyword: str):
    kw = keyword.lower()
    for item in node:
        if isinstance(item, list) and item and isinstance(item[0], str) and item[0].lower() == kw:
            yield item


def _parse_padstack(node: list[Any], mm_per_unit: float) -> SesPadstack | None:
    if len(node) < 2 or not isinstance(node[1], str):
        return None
    name = node[1]
    layers: list[str] = []
    diam_mm = 0.0
    drill_mm = 0.0

    for sh in _iter_children(node, "shape"):
        if len(sh) < 2 or not isinstance(sh[1], list):
            continue
        prim = sh[1]
        if prim and isinstance(prim[0], str) and prim[0].lower() == "circle" and len(prim) >= 3:
            lyr = str(prim[1])
            if lyr not in layers:
                layers.append(lyr)
            try:
                d = float(prim[2]) * mm_per_unit
                diam_mm = max(diam_mm, d)
            except ValueError:
                pass
    hole = _find_child(node, "hole")
    if hole and len(hole) >= 2:
        try:
            drill_mm = float(hole[-1]) * mm_per_unit
        except ValueError:
            pass

    # KiCad DSN/SES padstack naming: Via[0-1]_600:300_um -> exact diameter & drill!
    m = _VIA_PADSTACK_RE.search(name)
    if m:
        unit_scale = _UNIT_TO_MM.get(m.group(5).lower(), 0.001)
        d_named = float(m.group(3)) * unit_scale
        h_named = float(m.group(4)) * unit_scale
        if diam_mm <= 0.0:
            diam_mm = d_named
        if drill_mm <= 0.0:
            drill_mm = h_named

    if diam_mm <= 0.0:
        diam_mm = 0.60
    if drill_mm <= 0.0 or drill_mm >= diam_mm:
        drill_mm = round(max(0.15, diam_mm * 0.5), 4)
    lyr_pair = (layers[0], layers[-1]) if len(layers) >= 2 else ("F.Cu", "B.Cu")
    return SesPadstack(
        name=name,
        diameter_mm=round(diam_mm, 5),
        drill_mm=round(drill_mm, 5),
        layers=lyr_pair,
    )


def parse_ses(source: str | Path, *, flip_y: bool = True) -> ParsedSes:
    """Parse a Specctra ``.ses`` file or string into millimetres (KiCad Y-down by default)."""
    if isinstance(source, Path) or (isinstance(source, str) and "\n" not in source and Path(source).is_file()):
        text = Path(source).read_text(encoding="utf-8", errors="replace")
    else:
        text = str(source)

    forest = _parse_sexpr(text)
    session = _find_child(forest, "session")
    if session is None:
        raise ValueError("Invalid Specctra SES: missing top-level (session ...) block")
    session_name = str(session[1]) if len(session) > 1 and isinstance(session[1], str) else ""
    routes = _find_child(session, "routes")
    if routes is None:
        raise ValueError("Invalid Specctra SES: missing (routes ...) block")

    # Resolution inside (routes (resolution um 10) ...)
    unit = "um"
    resolution = 10.0
    res_node = _find_child(routes, "resolution")
    if res_node and len(res_node) >= 3:
        unit = str(res_node[1]).lower()
        resolution = float(res_node[2])
    else:
        # Fallback: check session-level resolution
        res_top = _find_child(session, "resolution")
        if res_top and len(res_top) >= 3:
            unit = str(res_top[1]).lower()
            resolution = float(res_top[2])

    unit_mm = _UNIT_TO_MM.get(unit)
    if unit_mm is None or resolution <= 0:
        raise ValueError(f"Unsupported Specctra SES resolution: ({unit} {resolution})")
    mm_per_unit = unit_mm / resolution
    y_sign = -1.0 if flip_y else 1.0

    parsed = ParsedSes(
        session_name=session_name,
        unit=unit,
        resolution=resolution,
        mm_per_unit=mm_per_unit,
    )

    # 1. Padstacks from (library_out (padstack ...))
    lib_out = _find_child(routes, "library_out")
    if lib_out is not None:
        for ps_node in _iter_children(lib_out, "padstack"):
            ps = _parse_padstack(ps_node, mm_per_unit)
            if ps is not None:
                parsed.padstacks[ps.name] = ps

    # 2. Wires and vias from (network_out (net <name> ...))
    net_out = _find_child(routes, "network_out")
    if net_out is None:
        return parsed

    for net_node in _iter_children(net_out, "net"):
        if len(net_node) < 2 or not isinstance(net_node[1], str):
            continue
        net_name = net_node[1]

        for wire_node in _iter_children(net_node, "wire"):
            type_node = _find_child(wire_node, "type")
            is_fixed = bool(type_node and len(type_node) >= 2 and str(type_node[1]).lower() == "fix")
            for path_node in _iter_children(wire_node, "path"):
                if len(path_node) < 7:
                    parsed.skipped_items += 1
                    continue
                layer = str(path_node[1])
                try:
                    width_mm = round(float(path_node[2]) * mm_per_unit, 5)
                    nums = [float(tok) for tok in path_node[3:] if isinstance(tok, str)]
                except ValueError:
                    parsed.skipped_items += 1
                    continue
                if len(nums) < 4 or len(nums) % 2 != 0:
                    parsed.skipped_items += 1
                    continue
                pts = [
                    (round(nums[i] * mm_per_unit, 5), round(y_sign * nums[i + 1] * mm_per_unit, 5))
                    for i in range(0, len(nums), 2)
                ]
                for a, b in itertools.pairwise(pts):
                    if math.dist(a, b) <= 1e-5:
                        continue
                    parsed.tracks.append(
                        SesTrack(
                            net=net_name,
                            layer=layer,
                            width_mm=width_mm,
                            start=a,
                            end=b,
                            is_fixed=is_fixed,
                        )
                    )

        for via_node in _iter_children(net_node, "via"):
            if len(via_node) < 4 or not isinstance(via_node[1], str):
                parsed.skipped_items += 1
                continue
            ps_name = via_node[1]
            type_node = _find_child(via_node, "type")
            is_fixed = bool(type_node and len(type_node) >= 2 and str(type_node[1]).lower() == "fix")
            try:
                vx = round(float(via_node[2]) * mm_per_unit, 5)
                vy = round(y_sign * float(via_node[3]) * mm_per_unit, 5)
            except ValueError:
                parsed.skipped_items += 1
                continue
            ps = parsed.padstacks.get(ps_name)
            if ps is None:
                ps = _parse_padstack(["padstack", ps_name], mm_per_unit)
            assert ps is not None
            parsed.vias.append(
                SesVia(
                    net=net_name,
                    padstack=ps_name,
                    x_mm=vx,
                    y_mm=vy,
                    diameter_mm=ps.diameter_mm,
                    drill_mm=ps.drill_mm,
                    layers=ps.layers,
                    is_fixed=is_fixed,
                )
            )

    return parsed


def _layer_name_to_enum(pool: Any, layer_name: str) -> int:
    """Resolve KiCad canonical or EDA copper layer name (e.g. ``F.Cu``, ``In2.Cu``) to ``BoardLayer`` enum."""
    enum_desc = pool.FindEnumTypeByName("kiapi.board.types.BoardLayer")
    norm = layer_name.strip()
    candidates = [
        f"BL_{norm.replace('.', '_')}",
        "BL_F_Cu" if norm in ("F.Cu", "Front", "Top") else "",
        "BL_B_Cu" if norm in ("B.Cu", "Back", "Bottom") else "",
    ]
    for cname in candidates:
        if cname and cname in enum_desc.values_by_name:
            return int(enum_desc.values_by_name[cname].number)
    return int(enum_desc.values_by_name["BL_F_Cu"].number)


def _mm_to_nm(val_mm: float) -> int:
    return round(float(val_mm) * NM_PER_MM)


def import_ses_via_ipc(
    client: Any,
    doc: Any,
    ses_path: str | Path,
    *,
    replace_unlocked: bool = True,
    skip_fixed_copies: bool = True,
    lock_imported: bool = False,
    batch_size: int = 500,
) -> dict[str, Any]:
    """Import a Specctra ``.ses`` file into an open board via standard upstream KiCad 11 IPC.

    Uses ONLY standard ``kiapi.*`` commands (``GetNets``, ``GetItems``, ``BeginCommit``,
    ``DeleteItems``, ``CreateItems``, ``EndCommit``) with exact via drill & copper diameter
    on every ``Via.pad_stack``.
    """
    parsed = parse_ses(Path(ses_path))

    # 1. Fetch board nets -> name -> NetCode map
    GetNets = client.msg_cls("kiapi.board.commands.GetNets")
    gn_req = GetNets()
    gn_req.board.CopyFrom(doc)
    gn_resp = client.call(gn_req, "kiapi.board.commands.NetsResponse")
    net_by_name: dict[str, Any] = {n.name: n for n in gn_resp.nets}

    # 2. Identify existing unlocked tracks/vias/arcs to delete (preserving locked S6a/macro items!)
    GetItems = client.msg_cls("kiapi.common.commands.GetItems")
    gi_req = GetItems()
    gi_req.header.document.CopyFrom(doc)
    gi_req.types.extend([11, 12, 13])  # KOT_PCB_TRACE, KOT_PCB_VIA, KOT_PCB_ARC
    gi_resp = client.call(gi_req, "kiapi.common.commands.GetItemsResponse")

    TrackCls = client.msg_cls("kiapi.board.types.Track")
    ViaCls = client.msg_cls("kiapi.board.types.Via")
    ArcCls = client.msg_cls("kiapi.board.types.Arc")

    delete_ids: list[str] = []
    locked_kept = 0
    for any_item in gi_resp.items:
        turl = any_item.type_url
        obj: Any = None
        if turl.endswith(".Track"):
            obj = TrackCls()
        elif turl.endswith(".Via"):
            obj = ViaCls()
        elif turl.endswith(".Arc"):
            obj = ArcCls()
        if obj is None:
            continue
        any_item.Unpack(obj)
        if int(obj.locked) == 2:  # LS_LOCKED == 2
            locked_kept += 1
        elif replace_unlocked and obj.id.value:
            delete_ids.append(obj.id.value)

    # 3. Open atomic KiCad commit (rolls back cleanly via CMA_DROP on any IPC failure)
    BeginCommit = client.msg_cls("kiapi.common.commands.BeginCommit")
    bc_req = BeginCommit()
    bc_req.header.document.CopyFrom(doc)
    bc_resp = client.call(bc_req, "kiapi.common.commands.BeginCommitResponse")
    commit_id = bc_resp.id

    EndCommit = client.msg_cls("kiapi.common.commands.EndCommit")
    deleted_count = 0
    created_tracks = 0
    created_vias = 0
    skipped_unknown_net = 0
    skipped_fixed = 0
    via_specs_written: dict[str, int] = {}

    try:
        if delete_ids:
            DeleteItems = client.msg_cls("kiapi.common.commands.DeleteItems")
            for idx in range(0, len(delete_ids), batch_size):
                del_req = DeleteItems()
                del_req.header.document.CopyFrom(doc)
                for uid in delete_ids[idx : idx + batch_size]:
                    k = del_req.item_ids.add()
                    k.value = uid
                client.call(del_req, None)
                deleted_count += len(delete_ids[idx : idx + batch_size])

        # Build Track & Via protobuf items
        to_create: list[Any] = []
        locked_state = 2 if lock_imported else 1  # LS_LOCKED=2, LS_UNLOCKED=1
        f_cu_enum = _layer_name_to_enum(client.pool, "F.Cu")
        b_cu_enum = _layer_name_to_enum(client.pool, "B.Cu")

        for tr in parsed.tracks:
            if skip_fixed_copies and tr.is_fixed and locked_kept > 0:
                skipped_fixed += 1
                continue
            net_msg = net_by_name.get(tr.net)
            if net_msg is None:
                skipped_unknown_net += 1
                continue
            t = TrackCls()
            t.start.x_nm = _mm_to_nm(tr.start[0])
            t.start.y_nm = _mm_to_nm(tr.start[1])
            t.end.x_nm = _mm_to_nm(tr.end[0])
            t.end.y_nm = _mm_to_nm(tr.end[1])
            t.width.value_nm = max(_mm_to_nm(tr.width_mm), 10_000)
            t.layer = _layer_name_to_enum(client.pool, tr.layer)
            t.net.CopyFrom(net_msg)
            t.locked = locked_state
            to_create.append(("track", t))

        for sv in parsed.vias:
            if skip_fixed_copies and sv.is_fixed and locked_kept > 0:
                skipped_fixed += 1
                continue
            net_msg = net_by_name.get(sv.net)
            if net_msg is None:
                skipped_unknown_net += 1
                continue
            v = ViaCls()
            v.position.x_nm = _mm_to_nm(sv.x_mm)
            v.position.y_nm = _mm_to_nm(sv.y_mm)
            v.net.CopyFrom(net_msg)
            v.type = 1  # VT_THROUGH
            v.locked = locked_state

            start_e = _layer_name_to_enum(client.pool, sv.layers[0]) if sv.layers else f_cu_enum
            end_e = _layer_name_to_enum(client.pool, sv.layers[-1]) if len(sv.layers) >= 2 else b_cu_enum
            diam_nm = _mm_to_nm(sv.diameter_mm)
            drill_nm = _mm_to_nm(sv.drill_mm)

            v.pad_stack.type = 1  # PST_NORMAL
            v.pad_stack.drill.start_layer = start_e
            v.pad_stack.drill.end_layer = end_e
            v.pad_stack.drill.diameter.x_nm = drill_nm
            v.pad_stack.drill.diameter.y_nm = drill_nm
            v.pad_stack.drill.shape = 1  # DS_CIRCLE

            cu_layer = v.pad_stack.copper_layers.add()
            cu_layer.layer = start_e
            cu_layer.shape = 1  # PSS_CIRCLE
            cu_layer.size.x_nm = diam_nm
            cu_layer.size.y_nm = diam_nm

            spec_key = f"{sv.diameter_mm:g}/{sv.drill_mm:g}mm"
            via_specs_written[spec_key] = via_specs_written.get(spec_key, 0) + 1
            to_create.append(("via", v))

        CreateItems = client.msg_cls("kiapi.common.commands.CreateItems")
        for idx in range(0, len(to_create), batch_size):
            batch = to_create[idx : idx + batch_size]
            ci_req = CreateItems()
            ci_req.header.document.CopyFrom(doc)
            for _kind, msg in batch:
                ci_req.items.add().Pack(msg)
            client.call(ci_req, "kiapi.common.commands.CreateItemsResponse")
            for kind, _msg in batch:
                if kind == "track":
                    created_tracks += 1
                else:
                    created_vias += 1

        ec_req = EndCommit()
        ec_req.id.CopyFrom(commit_id)
        ec_req.action = 1  # CMA_COMMIT
        ec_req.message = "Electronics AI SWIG-free SES import"
        ec_req.header.document.CopyFrom(doc)
        client.call(ec_req, "kiapi.common.commands.EndCommitResponse")
    except Exception:
        with contextlib.suppress(OSError, RuntimeError):
            ec_drop = EndCommit()
            ec_drop.id.CopyFrom(commit_id)
            ec_drop.action = 2  # CMA_DROP
            ec_drop.message = "Rollback failed SES import"
            ec_drop.header.document.CopyFrom(doc)
            client.call(ec_drop, None)
        raise

    return {
        "imported": True,
        "session_name": parsed.session_name,
        "resolution": f"{parsed.unit}/{parsed.resolution:g}",
        "deleted_unlocked": deleted_count,
        "locked_kept": locked_kept,
        "created_tracks": created_tracks,
        "created_vias": created_vias,
        "skipped_fixed_copies": skipped_fixed,
        "skipped_unknown_net": skipped_unknown_net,
        "skipped_malformed": parsed.skipped_items,
        "via_specs_written": via_specs_written,
    }

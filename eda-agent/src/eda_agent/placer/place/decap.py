# SPDX-License-Identifier: MIT
"""Local placement refinement for decoupling capacitors and passive regularity."""

from __future__ import annotations

import math
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import replace

from shapely import STRtree
from shapely.geometry import LineString, Point

from ..eval import legality, metrics
from ..geometry import box_union, rotated_box, transform
from ..intent import model
from ..ir import Board, Box, Footprint
from . import domains, problem


def _tail(distances: dict[str, float]) -> float:
    if not distances:
        return 0.0
    count = math.ceil(len(distances) / 10)
    return math.fsum(sorted(distances.values(), reverse=True)[:count])


def _candidate_distances(board: Board, intent: dict, resolved: dict[str, float]) -> dict[str, tuple[float, str, list[str]]]:
    by_ref = {fp.ref: fp for fp in board.footprints}
    pads_cache: dict[str, list[tuple]] = {}

    def fp_pads(r: str) -> list[tuple]:
        res = pads_cache.get(r)
        if res is None:
            res = pads_cache[r] = list(by_ref[r].pads_world())
        return res

    out: dict[str, tuple[float, str, list[str]]] = {}
    for ref, part in sorted((intent or {}).get("parts", {}).items()):
        if ref in resolved or ref not in by_ref:
            continue
        role, claim = part.get("role"), part.get("target")
        if model.is_uncertain(role) or role.get("value") != "decap" or not claim:
            continue
        target = claim.get("value") or {}
        net, target_ref = target.get("net"), target.get("ref")
        candidates = [c for c in (target.get("candidates") or ()) if c != ref and c in by_ref]
        if target_ref or not net or not candidates or float(claim.get("confidence", 0.0)) <= 0:
            continue
        sp = [pt for p, pt in fp_pads(ref) if p.net == net]
        tp = [pt for c in candidates for p, pt in fp_pads(c) if p.net == net]
        if sp and tp:
            out[ref] = (min(math.dist(a, b) for a in sp for b in tp), net, candidates)
    return out


def _measure(board: Board, intent: dict) -> tuple[dict[str, float], dict[str, tuple[float, str, list[str]]], dict, dict]:
    distances: dict[str, float] = {}
    cl = metrics.critical_loops_intent(board, intent, resolved_by_ref=distances)
    cands = _candidate_distances(board, intent, distances)
    return distances, cands, cl["resolved_decap_pin_distance"], cl["decap_pin_distance"]


class CrossingTracker:
    """Incremental signal-net MST crossing oracle matching ``metrics.crossings`` exactly."""

    def __init__(self, board: Board) -> None:
        self.board = board
        self.planes = metrics.zone_nets(board)
        self.net_fps: dict[str, list[tuple]] = {}
        for fp in board.footprints:
            for p in fp.pads:
                if p.net and p.net not in self.planes:
                    self.net_fps.setdefault(p.net, []).append((fp, p))
        self.edges_by_net = {net: self._compute_net_edges(net) for net in self.net_fps}
        self._index = None
        self.total = metrics.crossings(board)["count"]

    def _compute_net_edges(self, net: str) -> list[LineString]:
        pts = [fp.pad_world(p) for fp, p in self.net_fps.get(net, ())]
        return [LineString([a, b]) for a, b in metrics.mst_edges(pts) if a != b]

    def _count_nets_vs_all(self, edges_map: dict[str, list[LineString]]) -> int:
        lines, owners = [], []
        for net, edges in edges_map.items():
            lines.extend(edges)
            owners.extend([net] * len(edges))
        if not lines:
            return 0
        if self._index is None:
            all_lines, all_owners = [], []
            for net, edges in self.edges_by_net.items():
                all_lines.extend(edges)
                all_owners.extend([net] * len(edges))
            self._index = STRtree(all_lines), all_owners
        tree, all_owners = self._index
        external = sum(1 for j in tree.query(lines, predicate="crosses")[1] if all_owners[j] not in edges_map)
        internal = 0
        if len(edges_map) > 1:
            internal = sum(1 for i, j in zip(*STRtree(lines).query(lines, predicate="crosses"))
                           if i < j and owners[i] != owners[j])
        return external + internal

    def prepare(self, moved_fps: tuple) -> tuple[Callable[[], tuple[int, dict]], Callable[[int, dict], None]]:
        """Prepare query/commit closures for the nets touched by ``moved_fps``."""
        touched = {p.net for fp in moved_fps for p in fp.pads
                   if p.net and p.net not in self.planes and p.net in self.edges_by_net}
        base_other = None

        def query() -> tuple[int, dict]:
            nonlocal base_other
            if not touched:
                return self.total, {}
            if base_other is None:
                base_other = self.total - self._count_nets_vs_all({n: self.edges_by_net[n] for n in touched})
            new_map = {n: self._compute_net_edges(n) for n in touched}
            return base_other + self._count_nets_vs_all(new_map), new_map

        def commit(new_count: int, new_map: dict) -> None:
            self.total = new_count
            if any(new_map.values()) or any(self.edges_by_net[n] for n in new_map):
                self._index = None
            self.edges_by_net.update(new_map)

        return query, commit


def _side_obstacles_by_side(board: Board, fixed: set[str]) -> dict[str, list[tuple[float, float, float, float]]]:
    from .problem import side_obstacle_rects

    by_side: dict[str, list[tuple[float, float, float, float]]] = {"F": [], "B": []}
    for x0, y0, x1, y1, side_idx in side_obstacle_rects(board, fixed):
        by_side["F" if (side_idx & 1) == 0 else "B"].append((x0, y0, x1, y1))
    return by_side


def _local_obs_boxes(board: Board) -> dict[str, Box]:
    from .problem import _local_body_box, local_box

    out: dict[str, Box] = {}
    for fp in board.footprints:
        if fp.courtyard.source == "derived" and fp.body_bounds_mm:
            base = local_box(fp)
            obs = _local_body_box(fp, base)
            if obs != base:
                out[fp.ref] = obs
    return out


class _SpatialBoxes:
    """Lightweight 2D spatial grid for fast same-side blocker lookup in align_passives."""

    def __init__(self, footprints: list[Footprint], box_fn: Callable[[Footprint], Box], cell: float = 3.0) -> None:
        self._cell = cell
        self._box_fn = box_fn
        self._grid: dict[tuple[str, int, int], list[Footprint]] = {}
        self._cells_of: dict[str, list[tuple[str, int, int]]] = {}
        for fp in footprints:
            self.insert(fp)

    def _keys(self, side: str, b: Box) -> list[tuple[str, int, int]]:
        c = self._cell
        i0, i1 = math.floor(b[0] / c), math.floor(b[2] / c)
        j0, j1 = math.floor(b[1] / c), math.floor(b[3] / c)
        return [(side, i, j) for j in range(j0, j1 + 1) for i in range(i0, i1 + 1)]

    def insert(self, fp: Footprint) -> None:
        keys = self._keys(fp.side, self._box_fn(fp))
        self._cells_of[fp.ref] = keys
        for k in keys:
            self._grid.setdefault(k, []).append(fp)

    def update(self, fp: Footprint) -> None:
        old_keys = self._cells_of.get(fp.ref)
        new_keys = self._keys(fp.side, self._box_fn(fp))
        if old_keys == new_keys:
            return
        if old_keys:
            for k in old_keys:
                bucket = self._grid.get(k)
                if bucket:
                    try:
                        bucket.remove(fp)
                    except ValueError:
                        pass
        self._cells_of[fp.ref] = new_keys
        for k in new_keys:
            self._grid.setdefault(k, []).append(fp)

    def candidates(self, side: str, b: Box) -> list[Footprint]:
        seen: set[int] = set()
        out: list[Footprint] = []
        for k in self._keys(side, b):
            for fp in self._grid.get(k, ()):
                fid = id(fp)
                if fid not in seen:
                    seen.add(fid)
                    out.append(fp)
        return out


class _RegTracker:
    """Exact group-local regularity oracle matching ``metrics.regularity`` in O(|group|)."""

    def __init__(self, board: Board) -> None:
        self.total_fps = len(board.footprints)
        self.passives = [fp for fp in board.footprints if fp.prefix in metrics.PASSIVE_PREFIXES and len(fp.pads) <= 3]
        self.passive_set = {fp.ref for fp in self.passives}
        self.n_passives = len(self.passives)
        self.groups: dict[tuple[str, str], list[Footprint]] = defaultdict(list)
        for fp in self.passives:
            self.groups[(fp.lib_id, fp.side)].append(fp)
        self.group_aligned: dict[tuple[str, str], int] = {
            gk: self._count_aligned(members) for gk, members in self.groups.items()
        }
        self.total_aligned = sum(self.group_aligned.values())
        self.on_grid = sum(1 for fp in board.footprints if abs(fp.rotation / 90 - round(fp.rotation / 90)) < 1e-6)
        self.axis = Counter(round(fp.rotation) % 180 for fp in self.passives)
        self.fp_rot = {fp.ref: fp.rotation for fp in board.footprints}

    @staticmethod
    def _count_aligned(members: list[Footprint]) -> int:
        if len(members) < 2:
            return 0
        aligned = 0
        tol = metrics.ALIGN_TOL_MM
        rad2 = metrics.ALIGN_RADIUS_MM * metrics.ALIGN_RADIUS_MM
        for i, a in enumerate(members):
            ax, ay = a.x, a.y
            for j, b in enumerate(members):
                if i == j:
                    continue
                dx = abs(b.x - ax)
                dy = abs(b.y - ay)
                if (dx <= tol or dy <= tol) and (dx * dx + dy * dy <= rad2):
                    aligned += 1
                    break
        return aligned

    def evaluate(self, moved_fps: tuple[Footprint, ...]) -> dict:
        if not self.n_passives:
            return {"n": 0}
        touched_groups: set[tuple[str, str]] = set()
        on_grid = self.on_grid
        axis_deltas: dict[int, int] = {}
        for fp in moved_fps:
            old_rot = self.fp_rot[fp.ref]
            if fp.rotation != old_rot:
                was_on = abs(old_rot / 90 - round(old_rot / 90)) < 1e-6
                now_on = abs(fp.rotation / 90 - round(fp.rotation / 90)) < 1e-6
                on_grid += int(now_on) - int(was_on)
                if fp.ref in self.passive_set:
                    old_ax = round(old_rot) % 180
                    new_ax = round(fp.rotation) % 180
                    if old_ax != new_ax:
                        axis_deltas[old_ax] = axis_deltas.get(old_ax, 0) - 1
                        axis_deltas[new_ax] = axis_deltas.get(new_ax, 0) + 1
            if fp.ref in self.passive_set:
                touched_groups.add((fp.lib_id, fp.side))
        aligned = self.total_aligned
        for gk in touched_groups:
            aligned += self._count_aligned(self.groups[gk]) - self.group_aligned[gk]
        if axis_deltas:
            dom = max(
                (self.axis.get(k, 0) + axis_deltas.get(k, 0))
                for k in (self.axis.keys() | axis_deltas.keys())
            )
        else:
            dom = max(self.axis.values())
        return {
            "n": self.n_passives,
            "aligned_fraction": round(aligned / self.n_passives, 4),
            "rotation_on_90_grid": round(on_grid / self.total_fps, 4),
            "dominant_axis_fraction": round(dom / self.n_passives, 4),
        }

    def commit(self, moved_fps: tuple[Footprint, ...]) -> None:
        touched_groups: set[tuple[str, str]] = set()
        for fp in moved_fps:
            old_rot = self.fp_rot[fp.ref]
            if fp.rotation != old_rot:
                was_on = abs(old_rot / 90 - round(old_rot / 90)) < 1e-6
                now_on = abs(fp.rotation / 90 - round(fp.rotation / 90)) < 1e-6
                self.on_grid += int(now_on) - int(was_on)
                if fp.ref in self.passive_set:
                    old_ax = round(old_rot) % 180
                    new_ax = round(fp.rotation) % 180
                    if old_ax != new_ax:
                        self.axis[old_ax] -= 1
                        if self.axis[old_ax] <= 0:
                            del self.axis[old_ax]
                        self.axis[new_ax] += 1
                self.fp_rot[fp.ref] = fp.rotation
            if fp.ref in self.passive_set:
                touched_groups.add((fp.lib_id, fp.side))
        for gk in touched_groups:
            new_c = self._count_aligned(self.groups[gk])
            self.total_aligned += new_c - self.group_aligned[gk]
            self.group_aligned[gk] = new_c


def _find_blockers(board: Board, fp: Footprint, outline_bounds: Box | None,
                   box: Callable[[Footprint], Box] = Footprint.box,
                   side_obstacles: dict[str, list[tuple[float, float, float, float]]] | None = None,
                   grid: _SpatialBoxes | None = None,
                   obs_locals: dict[str, Box] | None = None) -> list | None:
    """Return same-side blockers for ``fp``, or None if outside ``outline_bounds`` or on a side obstacle."""
    ax0, ay0, ax1, ay1 = box(fp)
    if outline_bounds is not None:
        bx0, by0, bx1, by1 = outline_bounds
        if ax0 < bx0 or ay0 < by0 or ax1 > bx1 or ay1 > by1:
            return None
    if side_obstacles:
        sx0, sy0, sx1, sy1 = (
            box_union((ax0, ay0, ax1, ay1), rotated_box(obs_locals[fp.ref], fp.position, fp.rotation))
            if obs_locals and fp.ref in obs_locals
            else (ax0, ay0, ax1, ay1)
        )
        for ox0, oy0, ox1, oy1 in side_obstacles.get(fp.side, ()):
            if sx0 < ox1 and sx1 > ox0 and sy0 < oy1 and sy1 > oy0:
                return None
    fp_shape = None
    fp_elig = legality.is_shield_cavity_eligible(fp)
    out = []
    candidates = grid.candidates(fp.side, (ax0, ay0, ax1, ay1)) if grid is not None else board.footprints
    for other in candidates:
        if other is fp or other.side != fp.side:
            continue
        ox0, oy0, ox1, oy1 = box(other)
        if max(ax0, ox0) < min(ax1, ox1) - 0.01 and max(ay0, oy0) < min(ay1, oy1) - 0.01:
            is_hollow_pair = (
                (bool(other.courtyard.holes) and fp_elig)
                or (bool(fp.courtyard.holes) and legality.is_shield_cavity_eligible(other))
                or (len(fp.courtyard.polygons) > 1 and not fp.courtyard.holes)
                or (len(other.courtyard.polygons) > 1 and not other.courtyard.holes)
            )
            if is_hollow_pair:
                if fp_shape is None:
                    fp_shape = legality.courtyard_polygon(fp)
                other_shape = legality.courtyard_polygon(other)
                if (fp_shape is not None and other_shape is not None
                        and (not fp_shape.intersects(other_shape)
                             or fp_shape.intersection(other_shape).area <= legality.OVERLAP_TOL_MM2)):
                    continue
            out.append(other)
    return out


def _local_legal(board: Board, moved_fps: tuple, fixed: set[str],
                 outline_bounds: tuple[float, float, float, float] | None) -> bool:
    """Fast local courtyard/TH/edge check within 3.5 mm of ``moved_fps`` before full legality."""
    for fp in moved_fps:
        if _find_blockers(board, fp, outline_bounds) != []:
            return False
    moved_refs = {f.ref for f in moved_fps}
    boxes = [f.box() for f in moved_fps]
    x0 = min(bx[0] for bx in boxes) - 3.5
    y0 = min(bx[1] for bx in boxes) - 3.5
    x1 = max(bx[2] for bx in boxes) + 3.5
    y1 = max(bx[3] for bx in boxes) + 3.5
    sub_fps = [
        f for f in board.footprints
        if f.ref in moved_refs or not (
            f.box()[2] < x0 or f.box()[0] > x1 or f.box()[3] < y0 or f.box()[1] > y1
        )
    ]
    sub = replace(board, footprints=sub_fps)
    return not any(not f.fixed for f in legality.check(sub, fixed=fixed))


def _body_center_world(fp) -> tuple[float, float]:
    lx, ly, rx, ry = fp.box(0.0, 0.0, fp.rotation)
    return fp.x + 0.5 * (lx + rx), fp.y + 0.5 * (ly + ry)


def _set_body_center_pose(fp, cx: float, cy: float, rot: float) -> None:
    lx, ly, rx, ry = fp.box(0.0, 0.0, rot)
    fp.x = round(cx - 0.5 * (lx + rx), 4)
    fp.y = round(cy - 0.5 * (ly + ry), 4)
    fp.rotation = rot % 360


def _make_room_guard(board: Board, room_plan) -> Callable[[Board, tuple[Footprint, ...]], bool] | None:
    """Build a fast post-SA guard preserving room containment and fine-pitch IC escape aprons."""
    if room_plan is None:
        return None
    ic_aprons = dict(getattr(room_plan, "ic_aprons", None) or {})
    room_list = list(getattr(room_plan, "rooms", None) or ())
    if not ic_aprons and not room_list:
        return None

    poly_by_name = {rg.spec.name: rg.polygon for rg in room_list if rg.effective_mode == "rigid"}
    bridge_polys = getattr(room_plan, "bridge_polys", None) or {}
    member_to_room = getattr(room_plan, "member_to_room", None) or {}

    # Guard room containment for rigid isolation rooms only (elastic rooms allow passives to snug freely).
    enforced_polys: dict[str, object] = {}
    for fp in board.footprints:
        rname = member_to_room.get(fp.ref)
        poly = poly_by_name.get(rname) if rname else None
        if poly is not None and fp.ref not in bridge_polys and not poly.is_empty and poly.contains(Point(fp.x, fp.y)):
            enforced_polys[fp.ref] = poly

    # Track active fine-pitch IC aprons; skip any pair that was already inside the apron initially
    # so polish is never deadlocked by pre-existing close fixed neighbors.
    apron_entries: list[tuple[str, float]] = [
        (ref, float(ap)) for ref, ap in sorted(ic_aprons.items())
        if float(ap) > 0.05 and any(f.ref == ref for f in board.footprints)
    ]
    pre_inside: set[tuple[str, str]] = set()
    if apron_entries:
        by_ref_init = {fp.ref: fp for fp in board.footprints}
        for ic_ref, ap in apron_entries:
            ic_fp = by_ref_init[ic_ref]
            ix0, iy0, ix1, iy1 = ic_fp.box()
            m = max(0.0, ap - 0.03)
            for other in board.footprints:
                if other.ref == ic_ref or other.side != ic_fp.side:
                    continue
                fx0, fy0, fx1, fy1 = other.box()
                if fx0 < ix1 + m and fx1 > ix0 - m and fy0 < iy1 + m and fy1 > iy0 - m:
                    pre_inside.add((ic_ref, other.ref))

    if not enforced_polys and not apron_entries:
        return None

    def _guard(cur_board: Board, moved_fps: tuple[Footprint, ...]) -> bool:
        for fp in moved_fps:
            poly = enforced_polys.get(fp.ref)
            if poly is not None and not poly.contains(Point(fp.x, fp.y)):
                return False
        if apron_entries:
            by_ref = {f.ref: f for f in cur_board.footprints}
            for fp in moved_fps:
                fx0, fy0, fx1, fy1 = fp.box()
                for ic_ref, ap in apron_entries:
                    ic_fp = by_ref.get(ic_ref)
                    if ic_fp is None or ic_fp.side != fp.side:
                        continue
                    m = max(0.0, ap - 0.03)
                    if fp.ref == ic_ref:
                        for other in cur_board.footprints:
                            if other.ref == ic_ref or other.side != fp.side or (ic_ref, other.ref) in pre_inside:
                                continue
                            ox0, oy0, ox1, oy1 = other.box()
                            if ox0 < fx1 + m and ox1 > fx0 - m and oy0 < fy1 + m and oy1 > fy0 - m:
                                return False
                    else:
                        if (ic_ref, fp.ref) in pre_inside:
                            continue
                        ix0, iy0, ix1, iy1 = ic_fp.box()
                        if fx0 < ix1 + m and fx1 > ix0 - m and fy0 < iy1 + m and fy1 > iy0 - m:
                            return False
        return True

    return _guard


def _poses_for_targets(result: Board, fp, target_refs: list[str], req_net: str | None, numbers: set[str],
                       clearance: float, fixed: set[str] = frozenset(),
                       outline_bounds: Box | None = None,
                       ic_aprons: dict[str, float] | None = None) -> list[tuple[float, float, int]]:
    ox, oy, orot = fp.x, fp.y, fp.rotation
    lx0, ly0, rx0, ry0 = fp.box(0.0, 0.0, orot)
    fp_area = (rx0 - lx0) * (ry0 - ly0)
    target_set = set(target_refs)
    from ..geometry import rotated_box
    from .problem import local_sub_boxes

    fp_elig = legality.is_shield_cavity_eligible(fp)
    other_boxes = []
    for other in result.footprints:
        if other is fp or other.side != fp.side:
            continue
        if other.courtyard.holes and fp_elig and (subs := local_sub_boxes(other)):
            for sr in subs:
                sbx0, sby0, sbx1, sby1 = rotated_box(sr, (other.x, other.y), other.rotation)
                other_boxes.append((sbx0, sby0, sbx1, sby1, False))
            continue
        obx0, oby0, obx1, oby1 = other.box()
        other_Area = (obx1 - obx0) * (oby1 - oby0)
        can_swap = (other.ref not in fixed and not other.locked
                    and other.ref not in target_set and other_Area <= fp_area * 2.5)
        other_boxes.append((obx0, oby0, obx1, oby1, can_swap))
    rot_boxes = {rot: fp.box(0.0, 0.0, rot) for rot in (0, 90, 180, 270)}
    per_ic: list[list[tuple[tuple[int, float], tuple[float, float, int]]]] = []
    for ic_ref in target_refs:
        ic = result.fp(ic_ref)
        shape = legality.courtyard_polygon(ic)
        if shape is None:
            continue
        eligible = [(p, point) for p, point in ic.pads_world() if p.net and (not req_net or p.net == req_net)
                    and (not numbers or p.number in numbers)]
        if not eligible:
            continue
        left, top, right, bottom = shape.bounds
        eff_clr = max(clearance, float((ic_aprons or {}).get(ic_ref, 0.0)))
        ic_cands: dict[tuple[float, float, int], float] = {}
        for pad in fp.pads:
            if not pad.net:
                continue
            for rotation in (0, 90, 180, 270):
                lx, ly, rx, ry = rot_boxes[rotation]
                px, py = transform(pad.local, (0, 0), rotation)
                for pin, (tx, ty) in eligible:
                    if pad.net != pin.net:
                        continue
                    for gap in (eff_clr, eff_clr + 0.4, eff_clr + 0.8, eff_clr + 1.2):
                        for shift in (0.0, -0.8, 0.8, -1.6, 1.6, -2.4, 2.4):
                            for x, y in ((left - rx - gap, ty - py + shift),
                                         (right - lx + gap, ty - py + shift),
                                         (tx - px + shift, top - ry - gap),
                                         (tx - px + shift, bottom - ly + gap)):
                                pose = round(x, 4), round(y, 4), rotation
                                distance = math.dist(transform(pad.local, pose[:2], rotation), (tx, ty))
                                ic_cands[pose] = min(distance, ic_cands.get(pose, math.inf))
                    if fp.side != ic.side:
                        for shift in (0.0, -0.4, 0.4):
                            for x, y in ((tx - px + shift, ty - py), (tx - px, ty - py + shift)):
                                pose = round(x, 4), round(y, 4), rotation
                                distance = math.dist(transform(pad.local, pose[:2], rotation), (tx, ty))
                                ic_cands[pose] = min(distance, ic_cands.get(pose, math.inf))
                    px0, py0 = transform(pad.local, (ox, oy), orot)
                    vx, vy = tx - px0, ty - py0
                    if math.hypot(vx, vy) > 1.2:
                        for frac in (0.35, 0.7):
                            pose = round(tx - vx * (1.0 - frac) - px, 4), round(ty - vy * (1.0 - frac) - py, 4), rotation
                            distance = math.dist(transform(pad.local, pose[:2], rotation), (tx, ty))
                            ic_cands[pose] = min(distance, ic_cands.get(pose, math.inf))
        limit = 16 if len(target_refs) == 1 else 8
        zero_blk: list[tuple[tuple[int, float], tuple[float, float, int]]] = []
        one_blk: list[tuple[tuple[int, float], tuple[float, float, int]]] = []
        for pose, distance in sorted(ic_cands.items(), key=lambda t: (round(t[1], 4), t[0])):
            px, py, prot = pose
            lx, ly, rx, ry = rot_boxes[prot]
            ax0, ay0, ax1, ay1 = px + lx, py + ly, px + rx, py + ry
            if outline_bounds is not None:
                bx0, by0, bx1, by1 = outline_bounds
                if ax0 < bx0 or ay0 < by0 or ax1 > bx1 or ay1 > by1:
                    continue
            hits = 0
            swappable = True
            for obx0, oby0, obx1, oby1, can_swap in other_boxes:
                if max(ax0, obx0) < min(ax1, obx1) - 0.01 and max(ay0, oby0) < min(ay1, oby1) - 0.01:
                    hits += 1
                    if hits > 1 or not can_swap:
                        swappable = False
                        break
            if not swappable:
                continue
            if hits == 0:
                zero_blk.append(((0, round(distance, 4)), pose))
                if len(zero_blk) >= limit:
                    break
            elif len(one_blk) < limit:
                one_blk.append(((1, round(distance, 4)), pose))
        valid_cands = (zero_blk + one_blk)[:limit]
        if valid_cands:
            per_ic.append(valid_cands)
    # Interleave across candidate ICs so one crowded IC cannot starve alternatives.
    poses: list[tuple[float, float, int]] = []
    seen: set[tuple[float, float, int]] = set()
    for slot in range(16):
        for ranked in per_ic:
            if slot < len(ranked):
                pose = ranked[slot][1]
                if pose not in seen:
                    seen.add(pose)
                    poses.append(pose)
    return poses[:24] if len(target_refs) > 1 else poses[:20]


def silk_graphic_overlap(
    board: Board,
    fp: Footprint,
    silk_clr: float | None = None,
    fixed: set[str] | None = None,
) -> bool:
    """Return True if ``fp``'s own-side silk graphics or pads violate clearance vs neighbor silk graphics."""
    sbox = fp.silk_box()
    clr = float(board.rules.get("silk_clearance") or 0.0) if silk_clr is None else float(silk_clr)
    req = (clr + 0.02) if clr > 0.0 else 0.0
    pad_req = max(0.15, clr + 0.05)
    fp_pad_boxes: list[tuple[float, float, float, float]] = []
    side_cu = f"{fp.side}.Cu"
    for p, (px, py) in fp.pads_world():
        if side_cu in p.layers or p.kind == "thru_hole":
            hw = 0.5 * max(p.size[0], p.size[1])
            fp_pad_boxes.append((px - hw, py - hw, px + hw, py + hw))
    for other in board.footprints:
        if other is fp or other.side != fp.side:
            continue
        obox = other.silk_box()
        if obox is None:
            continue
        ox0, oy0, ox1, oy1 = obox
        if sbox is not None and req > 0.0:
            ax0, ay0, ax1, ay1 = sbox
            dx = max(0.0, max(ax0 - ox1, ox0 - ax1))
            dy = max(0.0, max(ay0 - oy1, oy0 - ay1))
            if math.hypot(dx, dy) < req - 1e-9:
                return True
        # Prevent a movable pad (PTH or SMD) from clipping an overhanging silk graphic outline
        # on fixed/locked parts (or any neighbor when board enforces silk_clearance > 0).
        other_fixed = other.locked or (fixed is not None and other.ref in fixed)
        if clr > 0.0 or other_fixed:
            for px0, py0, px1, py1 in fp_pad_boxes:
                dx = max(0.0, max(px0 - ox1, ox0 - px1))
                dy = max(0.0, max(py0 - oy1, oy0 - py1))
                if math.hypot(dx, dy) < pad_req - 1e-9:
                    return True
    return False


def _touches_same_side_neighbor(board: Board, fp) -> bool:
    if silk_graphic_overlap(board, fp):
        return True
    shape = legality.courtyard_polygon(fp)
    if shape is None:
        return False
    mx0, my0, mx1, my1 = shape.bounds
    for other in board.footprints:
        if other is fp or other.side != fp.side:
            continue
        ox0, oy0, ox1, oy1 = other.box()
        if mx0 - 0.02 > ox1 or mx1 + 0.02 < ox0 or my0 - 0.02 > oy1 or my1 + 0.02 < oy0:
            continue
        other_shape = legality.courtyard_polygon(other)
        if other_shape is not None and shape.distance(other_shape) < 0.01 - 1e-9:
            return True
    return False


def refine(board: Board, intent: dict, fixed: set[str], *, max_trials: int = 240,
           preserve_escapes: Callable[[Board], bool] | None = None,
           room_plan=None) -> tuple[Board, dict]:
    """Try relocating tail capacitors (resolved and candidate-target) near supply pins cleanly."""
    distances, cand_dists, before, before_all = _measure(board, intent)
    report = {"before": before, "after": before, "before_all": before_all, "after_all": before_all,
              "trials": 0, "moved": []}
    if not distances and not cand_dists:
        return board, report
    result = board.copy()
    decap_pin_assign = problem.assign_identical_decaps(result, intent)
    dom_regions = domains.ref_regions(result, fixed)
    clr_guard = domains.make_clearance_guard(result)
    room_guard = _make_room_guard(result, room_plan)
    ic_aprons = getattr(room_plan, "ic_aprons", None) if room_plan is not None else None
    side_obs = _side_obstacles_by_side(result, fixed)
    obs_locals = _local_obs_boxes(board)
    tracker = CrossingTracker(result)
    outline = legality.board_polygon(result)
    outline_bounds = outline.bounds if outline is not None else None
    trials, moved = 0, []
    clearance = max(board.rules.get("courtyard_clearance", 0), 0.05)
    all_dists = {**distances, **{r: info[0] for r, info in cand_dists.items()}}
    worst: list[tuple[str, bool]] = [
        (ref, False) for ref in sorted(distances, key=lambda r: (-distances[r], r))
        if ref not in fixed and distances[ref] > 1.2
    ]
    for ref in sorted(cand_dists, key=lambda r: (-cand_dists[r][0], r)):
        if ref not in fixed and cand_dists[ref][0] > 1.2:
            worst.append((ref, True))

    def _stats_improved(trial: dict, trial_cand: dict, stats: dict, stats_all: dict,
                        ref: str, is_cand: bool, old_stats: dict, old_all: dict) -> bool:
        trial_all = {**trial, **{r: info[0] for r, info in trial_cand.items()}}
        if is_cand:
            return (ref in trial_cand and trial_cand[ref][0] < cand_dists[ref][0]
                    and (not distances or (trial.keys() == distances.keys()
                                           and all(stats[k] <= old_stats[k] for k in ("median_mm", "p90_mm", "max_mm"))
                                           and _tail(trial) <= _tail(distances)))
                    and all(stats_all[k] <= old_all[k] for k in ("median_mm", "p90_mm", "max_mm"))
                    and (_tail(trial_all) < _tail(all_dists)
                         or math.fsum(trial_all.values()) < math.fsum(all_dists.values()) - 1e-6))
        return (
            trial.keys() == distances.keys()
            and trial[ref] < distances[ref]
            and all(stats[k] <= old_stats[k] for k in ("median_mm", "p90_mm", "max_mm"))
            and all(stats_all[k] <= old_all[k] for k in ("median_mm", "p90_mm", "max_mm"))
            and (_tail(trial) < _tail(distances)
                 or (_tail(trial) <= _tail(distances)
                     and math.fsum(trial.values()) < math.fsum(distances.values()) - 1e-6))
        )

    for ref, is_cand in worst:
        fp = result.fp(ref)
        if legality.courtyard_polygon(fp) is None:
            continue
        if is_cand:
            _, req_net, target_refs = cand_dists[ref]
            numbers: set[str] = set()
        else:
            target = intent["parts"][ref]["target"]["value"]
            target_refs = [target["ref"]]
            req_net = target.get("net")
            numbers = set(target.get("pins", []))
            if ref in decap_pin_assign:
                numbers = {decap_pin_assign[ref]}
        original = fp.x, fp.y, fp.rotation
        ocx, ocy = _body_center_world(fp)
        query_one, commit_one = tracker.prepare((fp,))
        accepted = False
        for pose in _poses_for_targets(result, fp, target_refs, req_net, numbers, clearance, fixed, outline_bounds,
                                       ic_aprons=ic_aprons):
            if trials >= max_trials:
                break
            trials += 1
            fp.x, fp.y, fp.rotation = pose
            blockers = _find_blockers(result, fp, outline_bounds, side_obstacles=side_obs, obs_locals=obs_locals)
            if blockers is None or len(blockers) > 1:
                continue
            old_stats, old_all = report["after"], report["after_all"]
            if len(blockers) == 0:
                trial, trial_cand, stats, stats_all = _measure(result, intent)
                if not _stats_improved(trial, trial_cand, stats, stats_all, ref, is_cand, old_stats, old_all):
                    continue
                next_cross, nmap = query_one()
                if next_cross > tracker.total:
                    continue
                if (_touches_same_side_neighbor(result, fp)
                        or not domains.footprints_in_domains((fp,), dom_regions)
                        or (clr_guard is not None and not clr_guard(result, (fp,)))
                        or (room_guard is not None and not room_guard(result, (fp,)))
                        or not _local_legal(result, (fp,), fixed, outline_bounds)
                        or (preserve_escapes is not None and not preserve_escapes(result))):
                    continue
                distances, cand_dists = trial, trial_cand
                all_dists = {**trial, **{r: info[0] for r, info in trial_cand.items()}}
                decap_pin_assign = problem.assign_identical_decaps(result, intent)
                commit_one(next_cross, nmap)
                report["after"], report["after_all"] = stats, stats_all
                moved.append(ref)
                accepted = True
                break
            elif len(blockers) == 1 and blockers[0].ref not in fixed and not blockers[0].locked:
                other = blockers[0]
                other_orig = other.x, other.y, other.rotation
                query_two, commit_two = tracker.prepare((fp, other))
                for rot_o in (other_orig[2], (other_orig[2] + 90) % 360,
                              (other_orig[2] + 180) % 360, (other_orig[2] + 270) % 360):
                    _set_body_center_pose(other, ocx, ocy, rot_o)
                    if (_find_blockers(result, fp, outline_bounds, side_obstacles=side_obs, obs_locals=obs_locals) != []
                            or _find_blockers(result, other, outline_bounds, side_obstacles=side_obs, obs_locals=obs_locals) != []):
                        continue
                    t2, tc2, s2, sa2 = _measure(result, intent)
                    if not _stats_improved(t2, tc2, s2, sa2, ref, is_cand, old_stats, old_all):
                        continue
                    nc2, nmap2 = query_two()
                    if nc2 > tracker.total:
                        continue
                    if (_touches_same_side_neighbor(result, fp) or _touches_same_side_neighbor(result, other)
                            or not domains.footprints_in_domains((fp, other), dom_regions)
                            or (clr_guard is not None and not clr_guard(result, (fp, other)))
                            or (room_guard is not None and not room_guard(result, (fp, other)))
                            or not _local_legal(result, (fp, other), fixed, outline_bounds)
                            or (preserve_escapes is not None and not preserve_escapes(result))):
                        continue
                    distances, cand_dists = t2, tc2
                    all_dists = {**t2, **{r: info[0] for r, info in tc2.items()}}
                    commit_two(nc2, nmap2)
                    report["after"], report["after_all"] = s2, sa2
                    moved.extend([ref, other.ref] if other.ref not in moved else [ref])
                    accepted = True
                    break
                if accepted:
                    break
                other.x, other.y, other.rotation = other_orig
        if not accepted:
            fp.x, fp.y, fp.rotation = original
        if trials >= max_trials:
            break
    if moved and any(not f.fixed for f in legality.check(result, fixed=fixed)):
        return board, {**report, "trials": trials, "moved": []}
    report.update(trials=trials, moved=moved)
    return (result if moved else board), report


def _esd_signal_dist(esd_fp: Footprint, conn_fp: Footprint) -> tuple[float | None, str | None]:
    """Return (worst shared-net pad-to-pad distance mm, worst net) for an ESD device vs its connector."""
    from ..ir import is_ground_net, is_power_net

    shared = sorted(esd_fp.nets & conn_fp.nets)
    if not shared:
        return None, None
    sig_nets = [n for n in shared if not is_ground_net(n) and not is_power_net(n)]
    check_nets = sig_nets or [n for n in shared if not is_ground_net(n)] or shared
    worst_d: float | None = None
    worst_net: str | None = None
    for net in check_nets:
        sp = [pt for p, pt in esd_fp.pads_world() if p.net == net]
        cp = [pt for p, pt in conn_fp.pads_world() if p.net == net]
        if not sp or not cp:
            continue
        d = min(math.dist(a, b) for a in sp for b in cp)
        if worst_d is None or d > worst_d:
            worst_d, worst_net = d, net
    return worst_d, worst_net


def refine_esd(
    board: Board,
    intent: dict,
    fixed: set[str],
    *,
    max_trials: int = 160,
    target_mm: float = 4.5,
    preserve_escapes: Callable[[Board], bool] | None = None,
) -> tuple[Board, dict]:
    """Orient and tuck ESD protection devices tightly beside their protected connector pins (IEC 61000-4-2)."""
    parts = (intent or {}).get("parts") or {}
    by_ref0 = {fp.ref: fp for fp in board.footprints}
    esd_items: list[tuple[float, str, str, str]] = []
    for ref, meta in sorted(parts.items()):
        if ref in fixed or ref not in by_ref0 or by_ref0[ref].locked:
            continue
        rc, tc = meta.get("role"), meta.get("target")
        if not rc or model.is_uncertain(rc) or rc.get("value") != "esd" or not tc or model.is_uncertain(tc):
            continue
        conn_ref = (tc.get("value") or {}).get("ref")
        if not conn_ref or conn_ref not in by_ref0:
            continue
        dist_mm, worst_net = _esd_signal_dist(by_ref0[ref], by_ref0[conn_ref])
        if dist_mm is not None and worst_net and dist_mm > target_mm:
            esd_items.append((dist_mm, ref, conn_ref, worst_net))

    report: dict = {"before_max_mm": round(max((x[0] for x in esd_items), default=0.0), 3) if esd_items else None,
                    "after_max_mm": None, "trials": 0, "moved": []}
    if not esd_items:
        return board, report

    esd_items.sort(key=lambda x: (-x[0], x[1]))
    result = board.copy()
    dom_regions = domains.ref_regions(result, fixed)
    clr_guard = domains.make_clearance_guard(result)
    side_obs = _side_obstacles_by_side(result, fixed)
    obs_locals = _local_obs_boxes(board)
    tracker = CrossingTracker(result)
    outline = legality.board_polygon(result)
    outline_bounds = outline.bounds if outline is not None else None
    res_d0, cand_d0, before_res, before_all = _measure(result, intent)
    has_res, has_all = bool(res_d0), bool(res_d0 or cand_d0)
    clearance = max(board.rules.get("courtyard_clearance", 0), 0.05)

    trials = 0
    moved: list[str] = []
    for cur_d, ref, conn_ref, req_net in esd_items:
        if trials >= max_trials:
            break
        fp = result.fp(ref)
        conn_fp = result.fp(conn_ref)
        if legality.courtyard_polygon(fp) is None:
            continue
        orig = (fp.x, fp.y, fp.rotation)
        ocx, ocy = _body_center_world(fp)
        best_d = cur_d
        best_pose = orig
        best_cross = tracker.total
        best_map: dict | None = None
        query, commit = tracker.prepare((fp,))

        # 1. Try in-place body-center rotations first (orients signal pad directly toward connector pin).
        cands: list[tuple[float, float, int]] = []
        for rot in (0, 90, 180, 270):
            if rot == orig[2]:
                continue
            lx, ly, rx, ry = fp.box(0.0, 0.0, rot)
            cands.append((round(ocx - 0.5 * (lx + rx), 4), round(ocy - 0.5 * (ly + ry), 4), rot))
        # 2. Then try tight connector-adjacent poses facing the shared signal pin.
        cands.extend(_poses_for_targets(result, fp, [conn_ref], req_net, set(), clearance, fixed, outline_bounds))

        seen_poses: set[tuple[float, float, int]] = set()
        for pose in cands:
            if trials >= max_trials:
                break
            if pose in seen_poses:
                continue
            seen_poses.add(pose)
            trials += 1
            fp.x, fp.y, fp.rotation = pose
            new_d, _ = _esd_signal_dist(fp, conn_fp)
            if new_d is None or new_d >= best_d - 0.15:
                continue
            blockers = _find_blockers(result, fp, outline_bounds, side_obstacles=side_obs, obs_locals=obs_locals)
            if blockers is None or len(blockers) > 1:
                continue
            if len(blockers) == 0:
                nc, nmap = query()
                if nc > tracker.total + 1:
                    continue
                ok_d, _, _ = _decap_ok(result, intent, has_res, has_all, before_res, before_all)
                if not ok_d:
                    continue
                if (_touches_same_side_neighbor(result, fp)
                        or not domains.footprints_in_domains((fp,), dom_regions)
                        or (clr_guard is not None and not clr_guard(result, (fp,)))
                        or not _local_legal(result, (fp,), fixed, outline_bounds)
                        or (preserve_escapes is not None and not preserve_escapes(result))):
                    continue
                best_d = new_d
                best_pose = pose
                best_cross = nc
                best_map = nmap
                if best_d <= target_mm and nc <= tracker.total:
                    break
            elif len(blockers) == 1 and blockers[0].ref not in fixed and not blockers[0].locked:
                other = blockers[0]
                other_orig = (other.x, other.y, other.rotation)
                query2, commit2 = tracker.prepare((fp, other))
                swapped = False
                for rot_o in (other_orig[2], (other_orig[2] + 90) % 360,
                              (other_orig[2] + 180) % 360, (other_orig[2] + 270) % 360):
                    _set_body_center_pose(other, ocx, ocy, rot_o)
                    if (_find_blockers(result, fp, outline_bounds, side_obstacles=side_obs, obs_locals=obs_locals) != []
                            or _find_blockers(result, other, outline_bounds, side_obstacles=side_obs, obs_locals=obs_locals) != []):
                        continue
                    nc2, nmap2 = query2()
                    if nc2 > tracker.total + 1:
                        continue
                    ok_d, _, _ = _decap_ok(result, intent, has_res, has_all, before_res, before_all)
                    if not ok_d:
                        continue
                    if (_touches_same_side_neighbor(result, fp) or _touches_same_side_neighbor(result, other)
                            or not domains.footprints_in_domains((fp, other), dom_regions)
                            or (clr_guard is not None and not clr_guard(result, (fp, other)))
                            or not _local_legal(result, (fp, other), fixed, outline_bounds)
                            or (preserve_escapes is not None and not preserve_escapes(result))):
                        continue
                    commit2(nc2, nmap2)
                    best_d = new_d
                    best_pose = pose
                    best_cross = nc2
                    best_map = None
                    moved.extend([ref, other.ref] if other.ref not in moved else [ref])
                    swapped = True
                    break
                if swapped:
                    break
                other.x, other.y, other.rotation = other_orig

        fp.x, fp.y, fp.rotation = best_pose
        if best_map is not None:
            commit(best_cross, best_map)
            if ref not in moved:
                moved.append(ref)

    if moved and any(not f.fixed for f in legality.check(result, fixed=fixed)):
        return board, {**report, "after_max_mm": report["before_max_mm"], "trials": trials, "moved": []}
    after_ds = [
        d for _, r, cr, _ in esd_items
        if (d := _esd_signal_dist(result.fp(r), result.fp(cr))[0]) is not None
    ]
    report.update(
        after_max_mm=round(max(after_ds), 3) if after_ds else None,
        trials=trials,
        moved=moved,
    )
    return (result if moved else board), report


MAX_ALIGN_SHIFT_MM = 1.5


def _passive_prefix(ref: str) -> str:
    chars: list[str] = []
    for ch in ref:
        if ch.isalpha():
            chars.append(ch.upper())
        else:
            break
    return "".join(chars)


def _decap_ok(board: Board, intent: dict | None, has_res: bool, has_all: bool,
              res_ref: dict, all_ref: dict) -> tuple[bool, dict, dict]:
    if not has_res and not has_all:
        return True, res_ref, all_ref
    t_res, t_cand, rstats, astats = _measure(board, intent or {})

    def _within_budget(stats: dict, ref: dict) -> bool:
        med0 = float(ref.get("median_mm", 0.0))
        p90_0 = float(ref.get("p90_mm", 0.0))
        max0 = float(ref.get("max_mm", 0.0))
        # Allow small bounded alignment slack when decaps are already well inside DECAP_GOOD_MM,
        # preventing a 1 nm freeze from blocking neat row/column passive bank alignment.
        med_lim = max(med0 + 0.12, 2.1) if med0 <= 2.8 else med0 + 1e-9
        p90_lim = max(p90_0 + 0.20, 2.6) if p90_0 <= 3.2 else p90_0 + 1e-9
        max_lim = max(max0 + 0.30, 3.2) if max0 <= 3.6 else max0 + 1e-9
        return (
            float(stats.get("median_mm", 0.0)) <= med_lim + 1e-9
            and float(stats.get("p90_mm", 0.0)) <= p90_lim + 1e-9
            and float(stats.get("max_mm", 0.0)) <= max_lim + 1e-9
        )

    if has_res and not _within_budget(rstats, res_ref):
        return False, res_ref, all_ref
    if has_all and not _within_budget(astats, all_ref):
        return False, res_ref, all_ref
    return True, (rstats if t_res else res_ref), (astats if (t_res or t_cand) else all_ref)


def align_passives(board: Board, intent: dict | None, fixed: set[str], *,
                   preserve_escapes: Callable[..., bool] | None = None,
                   max_trials: int = 48, extend: bool = False,
                   seed_moved: set[str] | None = None,
                   time_budget_s: float = 25.0,
                   room_plan=None) -> tuple[Board, dict]:
    """Align passives locally (``extend=False``) or run full rotation/swap/stacking refinement."""
    before = metrics.regularity(board)
    report = {"before": before, "after": before, "trials": 0, "moved": []}
    if before["n"] < 2 or (not extend and before["aligned_fraction"] >= 1.0):
        return board, report

    deadline = time.monotonic() + time_budget_s
    result = board.copy()
    dom_regions = domains.ref_regions(result, fixed)
    clr_guard = domains.make_clearance_guard(result)
    room_guard = _make_room_guard(result, room_plan)
    side_obs = _side_obstacles_by_side(result, fixed)
    obs_locals = _local_obs_boxes(board)
    groups: dict[tuple[str, str], list] = defaultdict(list)
    for fp in result.footprints:
        if _passive_prefix(fp.ref) in metrics.PASSIVE_PREFIXES:
            groups[(fp.side, fp.lib_id)].append(fp)

    res_d, cand_d, before_res, before_all = _measure(result, intent or {})
    has_res, has_all = bool(res_d), bool(res_d or cand_d)
    best_reg, cur_res, cur_all = before, before_res, before_all
    trials = 0
    moved: list[str] = []
    moved_set: set[str] = set()

    if extend:
        tracker = CrossingTracker(result)
        reg_tracker = _RegTracker(result)
        outline = legality.board_polygon(result)
        outline_bounds = outline.bounds if outline is not None else None
        boxes = {}

        def box(fp):
            pose = fp.x, fp.y, fp.rotation
            cached = boxes.get(fp.ref)
            if cached is None or cached[0] != pose:
                cached = boxes[fp.ref] = (pose, fp.box())
            return cached[1]

        spatial_grid = _SpatialBoxes(result.footprints, box)

        def blockers(fp):
            return _find_blockers(result, fp, outline_bounds, box, side_obstacles=side_obs,
                                  grid=spatial_grid, obs_locals=obs_locals)

        clearance = max(board.rules.get("courtyard_clearance", 0), 0.06)
        base_rudy = metrics.rudy(result).get("over_capacity_fraction", 0.0)
        movable_fps = [fp for fp in sorted(result.footprints, key=lambda f: f.ref)
                       if fp.ref not in fixed and not fp.locked]

        decap_refs = set(res_d) | set(cand_d)
        sig_refs = {fp.ref for fp in result.footprints
                    if any(p.net and p.net in tracker.edges_by_net for p in fp.pads)}

        # Phase 1A Hard Non-Regression Guards for align_passives:
        # Never flip pad polarity backwards, break matched_pairs axis parity, backtrack chains,
        # or newly block an IC signal pin's fanout corridor during cosmetic passive alignment.
        from ..eval.senior_scorecard import audit_pad_polarity
        from ..ir import is_ground_net as _is_gnd

        _by_ref_res = {f.ref: f for f in result.footprints}
        _ic_pads_by_net: dict[str, list[tuple[float, float]]] = {}
        for _fp in result.footprints:
            if len(_fp.pads) >= 8 and _fp.prefix not in ("J", "P", "H", "MH", "TP", "CN", "CON"):
                for _p in _fp.pads:
                    if _p.net and not _is_gnd(_p.net):
                        _ic_pads_by_net.setdefault(_p.net, []).append(_fp.pad_world(_p))

        _parts_meta_ap = (intent or {}).get("parts") or {}
        _polarity_specs: dict[str, tuple[object, object, list[tuple[float, float]]]] = {}
        for _fp in result.footprints:
            if len(_fp.pads) != 2 or _passive_prefix(_fp.ref) not in ("C", "R", "L", "FB", "D"):
                continue
            _gp = [p for p in _fp.pads if p.net and _is_gnd(p.net)]
            _sp = [p for p in _fp.pads if p.net and not _is_gnd(p.net)]
            if len(_gp) != 1 or len(_sp) != 1:
                continue
            _tref = ((_parts_meta_ap.get(_fp.ref) or {}).get("target") or {}).get("value", {}).get("ref")
            _cands = (
                [_by_ref_res[_tref].pad_world(p) for p in _by_ref_res[_tref].pads if p.net == _sp[0].net]
                if (_tref and _tref in _by_ref_res) else []
            ) or _ic_pads_by_net.get(_sp[0].net, [])
            if _cands:
                _polarity_specs[_fp.ref] = (_sp[0], _gp[0], _cands)

        def _is_backwards(fp_item) -> bool:
            spec = _polarity_specs.get(fp_item.ref)
            if spec is None:
                return False
            sp, gp, cands = spec
            txy = min(cands, key=lambda q: math.dist((fp_item.x, fp_item.y), q))
            d_sig = math.dist(fp_item.pad_world(sp), txy)
            d_gnd = math.dist(fp_item.pad_world(gp), txy)
            return min(d_sig, d_gnd) <= 10.0 and (d_gnd + 0.05 < d_sig)

        _base_backwards = {r for r in _polarity_specs if _is_backwards(_by_ref_res[r])}

        _matched_pair_list: list[tuple[str, str]] = []
        for _mp in (intent or {}).get("matched_pairs", []):
            _mv = _mp.get("value") or {}
            if _mv.get("ref_a") in _by_ref_res and _mv.get("ref_b") in _by_ref_res:
                _matched_pair_list.append((_mv["ref_a"], _mv["ref_b"]))
        _pair_partners: dict[str, list[str]] = defaultdict(list)
        for _ra, _rb in _matched_pair_list:
            _pair_partners[_ra].append(_rb)
            _pair_partners[_rb].append(_ra)
        _base_pair_axis_ok = {
            (ra, rb): (round(_by_ref_res[ra].rotation) % 180 == round(_by_ref_res[rb].rotation) % 180)
            for ra, rb in _matched_pair_list
        }

        _chain_lists: list[list[str]] = [
            [r for r in (c.get("value") or {}).get("refs", ()) if r in _by_ref_res]
            for c in (intent or {}).get("chains", [])
        ]
        _chain_lists = [ch for ch in _chain_lists if len(ch) >= 3]
        _part_chains_ap: dict[str, list[int]] = defaultdict(list)
        for _ci, _ch in enumerate(_chain_lists):
            for _r in _ch:
                _part_chains_ap[_r].append(_ci)

        def _chain_backtrack(ch_refs: list[str]) -> float:
            ax, ay = _by_ref_res[ch_refs[0]].x, _by_ref_res[ch_refs[0]].y
            bx, by = _by_ref_res[ch_refs[-1]].x, _by_ref_res[ch_refs[-1]].y
            span = math.hypot(bx - ax, by - ay)
            if span <= 1e-3:
                return 0.0
            ux, uy = (bx - ax) / span, (by - ay) / span
            prev, bt = 0.0, 0.0
            for r in ch_refs[1:]:
                p_fp = _by_ref_res[r]
                proj = (p_fp.x - ax) * ux + (p_fp.y - ay) * uy
                if proj < prev:
                    bt += prev - proj
                prev = proj
            return bt

        _base_chain_bt = [_chain_backtrack(ch) for ch in _chain_lists]
        _axis_exempt_refs = set(_polarity_specs) | set(_pair_partners) | set(_part_chains_ap) | decap_refs
        _init_pol_total = audit_pad_polarity(result, intent)["backwards_count"]

        def _precision_guard_ok(moved_fps: tuple) -> bool:
            for f in moved_fps:
                if f.ref in _polarity_specs and f.ref not in _base_backwards and _is_backwards(f):
                    return False
                for partner in _pair_partners.get(f.ref, ()):
                    pk = (f.ref, partner) if (f.ref, partner) in _base_pair_axis_ok else (partner, f.ref)
                    if _base_pair_axis_ok.get(pk) and (
                        round(f.rotation) % 180 != round(_by_ref_res[partner].rotation) % 180
                    ):
                        return False
                for ci in _part_chains_ap.get(f.ref, ()):
                    if _chain_backtrack(_chain_lists[ci]) > _base_chain_bt[ci] + 0.05:
                        return False
            return True

        def _mark_moved(ref: str) -> None:
            if ref not in moved_set:
                moved.append(ref)
                moved_set.add(ref)

        def _check_preserve(moved_fps: tuple, orig_boxes: list[tuple[float, float, float, float, str]]) -> bool:
            if preserve_escapes is None:
                return True
            all_boxes = list(orig_boxes) + [(*box(f), f.side) for f in moved_fps]
            try:
                return bool(preserve_escapes(result, moved_boxes=all_boxes))
            except TypeError:
                return bool(preserve_escapes(result))

        def _full_accept_ok(moved_fps: tuple, orig_boxes: list[tuple[float, float, float, float, str]]) -> tuple[bool, dict, dict]:
            nonlocal trials
            if trials >= max_trials or time.monotonic() >= deadline:
                return False, cur_res, cur_all
            if not _precision_guard_ok(moved_fps):
                return False, cur_res, cur_all
            if any(f.ref in decap_refs for f in moved_fps):
                ok_d, n_res, n_all = _decap_ok(result, intent, has_res, has_all, before_res, before_all)
                if not ok_d:
                    return False, cur_res, cur_all
            else:
                n_res, n_all = cur_res, cur_all
            if any(_touches_same_side_neighbor(result, f) for f in moved_fps):
                return False, cur_res, cur_all
            if not domains.footprints_in_domains(moved_fps, dom_regions):
                return False, cur_res, cur_all
            if clr_guard is not None and not clr_guard(result, moved_fps):
                return False, cur_res, cur_all
            if room_guard is not None and not room_guard(result, moved_fps):
                return False, cur_res, cur_all
            if not _local_legal(result, moved_fps, fixed, outline_bounds):
                return False, cur_res, cur_all
            trials += 1
            if not _check_preserve(moved_fps, orig_boxes):
                return False, cur_res, cur_all
            if any(f.ref in sig_refs for f in moved_fps) and (
                    metrics.rudy(result).get("over_capacity_fraction", 0.0) > base_rudy + 1e-6):
                return False, cur_res, cur_all
            return True, n_res, n_all

        # Pass 0: Coordinated bank axis alignment & nearest-peer row/column projection.
        dom_axis = 0.0 if reg_tracker.axis[0] >= reg_tracker.axis[90] else 90.0
        for _, grp in sorted(groups.items()):
            if len(grp) < 2 or trials >= max_trials or time.monotonic() >= deadline:
                continue
            ordered0 = sorted(grp, key=lambda f: f.ref)
            for a in ordered0:
                if a.ref in fixed or a.locked or a.ref in _axis_exempt_refs or trials >= max_trials or time.monotonic() >= deadline:
                    continue
                ox, oy, orot = a.x, a.y, a.rotation
                orig_boxes = [(*box(a), a.side)]
                peers0 = sorted(
                    ((math.hypot(a.x - t.x, a.y - t.y), t) for t in ordered0 if t is not a),
                    key=lambda item: (item[0], item[1].ref),
                )
                cands0: list[tuple[float, float, float]] = []
                for d_ab, target in peers0[:6]:
                    if d_ab > metrics.ALIGN_RADIUS_MM:
                        break
                    dx_t, dy_t = abs(a.x - target.x), abs(a.y - target.y)
                    for rot in (dom_axis, (dom_axis + 180.0) % 360.0, target.rotation):
                        if dx_t <= 2.5 and abs(target.y - oy) <= metrics.ALIGN_RADIUS_MM:
                            cands0.append((round(target.x, 4), oy, rot))
                        if dy_t <= 2.5 and abs(target.x - ox) <= metrics.ALIGN_RADIUS_MM:
                            cands0.append((ox, round(target.y, 4), rot))
                if not cands0:
                    continue
                query0, commit0 = tracker.prepare((a,))
                best_k0 = (
                    round(0.5 * best_reg["aligned_fraction"] + 0.2 * best_reg["dominant_axis_fraction"], 5),
                    -tracker.total,
                )
                best_s0 = (ox, oy, orot)
                best_m0: tuple[int, dict, dict, dict, dict] | None = None
                seen0: set[tuple[float, float, float]] = set()
                for tx, ty, trot in cands0:
                    if (tx, ty, trot) in seen0 or trials >= max_trials or time.monotonic() >= deadline:
                        continue
                    seen0.add((tx, ty, trot))
                    a.x, a.y, a.rotation = tx, ty, trot
                    if blockers(a) != []:
                        continue
                    nr = reg_tracker.evaluate((a,))
                    k0_reg = round(0.5 * nr["aligned_fraction"] + 0.2 * nr["dominant_axis_fraction"], 5)
                    if k0_reg <= best_k0[0] + 1e-6:
                        continue
                    nc, nmap = query0()
                    if nc > tracker.total:
                        continue
                    k0 = (k0_reg, -nc)
                    if k0 <= best_k0:
                        continue
                    ok, n_res, n_all = _full_accept_ok((a,), orig_boxes)
                    if not ok:
                        continue
                    best_k0 = k0
                    best_s0 = (tx, ty, trot)
                    best_m0 = (nc, nmap, nr, n_res, n_all)
                    break
                a.x, a.y, a.rotation = best_s0
                if best_m0 is not None:
                    commit0(best_m0[0], best_m0[1])
                    reg_tracker.commit((a,))
                    spatial_grid.update(a)
                    best_reg, cur_res, cur_all = best_m0[2], best_m0[3], best_m0[4]
                    _mark_moved(a.ref)

        # Multi-round refinement: rotation/swap (Pass A) + analytic stacking/co-alignment (Pass B).
        prev_round_moved: set[str] | None = set(seed_moved) if seed_moved else None
        for _round in range(4):
            if trials >= max_trials or time.monotonic() >= deadline:
                break
            round_changed = False
            round_moved: set[str] = set()

            # Pass A.1: Center-preserving rotation to reduce crossings or improve axis uniformity.
            for fp in movable_fps:
                if trials >= max_trials or time.monotonic() >= deadline:
                    break
                if prev_round_moved is not None and fp.ref not in prev_round_moved:
                    continue
                ox, oy, orot = fp.x, fp.y, fp.rotation
                orig_boxes = [(*box(fp), fp.side)]
                cx, cy = _body_center_world(fp)
                best_key = (-tracker.total, best_reg["aligned_fraction"], best_reg["dominant_axis_fraction"])
                best_state = (ox, oy, orot)
                best_meta: tuple[int, dict, dict, dict, dict] | None = None
                query, commit = tracker.prepare((fp,))
                for r in (0, 90, 180, 270):
                    if r == orot:
                        continue
                    same_axis_r = round(r) % 180 == round(orot) % 180
                    if same_axis_r and fp.ref not in sig_refs:
                        continue
                    _set_body_center_pose(fp, cx, cy, r)
                    if blockers(fp) != []:
                        continue
                    nr = reg_tracker.evaluate((fp,))
                    if nr["aligned_fraction"] < best_reg["aligned_fraction"] - 1e-9:
                        continue
                    nc, nmap = query()
                    if nc > tracker.total:
                        continue
                    key = (-nc, nr["aligned_fraction"], nr["dominant_axis_fraction"])
                    if key <= best_key:
                        continue
                    ok, n_res, n_all = _full_accept_ok((fp,), orig_boxes)
                    if not ok:
                        continue
                    best_key = key
                    best_state = (fp.x, fp.y, fp.rotation)
                    best_meta = (nc, nmap, nr, n_res, n_all)
                fp.x, fp.y, fp.rotation = best_state
                if best_meta is not None:
                    commit(best_meta[0], best_meta[1])
                    reg_tracker.commit((fp,))
                    spatial_grid.update(fp)
                    best_reg, cur_res, cur_all = best_meta[2], best_meta[3], best_meta[4]
                    _mark_moved(fp.ref)
                    round_moved.add(fp.ref)
                    round_changed = True

            # Pass A.2: 2-part center swap + optional 180-deg flip within same-group passives.
            for _, grp in sorted(groups.items()):
                if len(grp) < 2 or trials >= max_trials or time.monotonic() >= deadline:
                    continue
                ordered = sorted(grp, key=lambda f: f.ref)
                for idx, a in enumerate(ordered):
                    if a.ref in fixed or a.locked or time.monotonic() >= deadline:
                        continue
                    for target in ordered[idx + 1:]:
                        if target.ref in fixed or target.locked or trials >= max_trials or time.monotonic() >= deadline:
                            continue
                        if (prev_round_moved is not None
                                and a.ref not in prev_round_moved and target.ref not in prev_round_moved):
                            continue
                        if math.hypot(a.x - target.x, a.y - target.y) > 20.0:
                            continue
                        s0 = (a.x, a.y, a.rotation, target.x, target.y, target.rotation)
                        orig_boxes = [(*box(a), a.side), (*box(target), target.side)]
                        same_axis = round(s0[2]) % 180 == round(s0[5]) % 180
                        if same_axis and a.ref not in sig_refs and target.ref not in sig_refs:
                            continue
                        best_key = (-tracker.total, best_reg["aligned_fraction"], best_reg["dominant_axis_fraction"])
                        best_s = s0
                        best_meta2: tuple[int, dict, dict, dict, dict] | None = None
                        acx, acy = _body_center_world(a)
                        tcx, tcy = _body_center_world(target)
                        query, commit = tracker.prepare((a, target))
                        for ra in (s0[2], (s0[2] + 180) % 360):
                            for rt in (s0[5], (s0[5] + 180) % 360):
                                _set_body_center_pose(a, tcx, tcy, ra)
                                _set_body_center_pose(target, acx, acy, rt)
                                if blockers(a) != [] or blockers(target) != []:
                                    continue
                                nc, nmap = query()
                                if nc > tracker.total or (same_axis and nc == tracker.total):
                                    continue
                                nr = best_reg if same_axis else reg_tracker.evaluate((a, target))
                                key = (-nc, nr["aligned_fraction"], nr["dominant_axis_fraction"])
                                if key <= best_key:
                                    continue
                                ok, n_res, n_all = _full_accept_ok((a, target), orig_boxes)
                                if not ok:
                                    continue
                                best_key = key
                                best_s = (a.x, a.y, a.rotation, target.x, target.y, target.rotation)
                                best_meta2 = (nc, nmap, nr, n_res, n_all)
                        a.x, a.y, a.rotation, target.x, target.y, target.rotation = best_s
                        if best_meta2 is not None:
                            commit(best_meta2[0], best_meta2[1])
                            reg_tracker.commit((a, target))
                            spatial_grid.update(a)
                            spatial_grid.update(target)
                            best_reg, cur_res, cur_all = best_meta2[2], best_meta2[3], best_meta2[4]
                            _mark_moved(a.ref)
                            _mark_moved(target.ref)
                            round_moved.update((a.ref, target.ref))
                            round_changed = True

            # Pass B: 1D coordinate snaps + analytic neighbor stacking + pair co-alignment.
            for _, grp in sorted(groups.items()):
                if len(grp) < 2 or trials >= max_trials or time.monotonic() >= deadline:
                    continue
                ordered = sorted(grp, key=lambda f: f.ref)

                def _unaligned_set(items: list) -> set[str]:
                    out_u: set[str] = set()
                    for p_a in items:
                        if not any(
                            p_b is not p_a
                            and math.hypot(p_a.x - p_b.x, p_a.y - p_b.y) <= metrics.ALIGN_RADIUS_MM
                            and (abs(p_a.x - p_b.x) <= metrics.ALIGN_TOL_MM or abs(p_a.y - p_b.y) <= metrics.ALIGN_TOL_MM)
                            for p_b in items
                        ):
                            out_u.add(p_a.ref)
                    return out_u

                unaligned = _unaligned_set(ordered)
                for a in ordered:
                    if a.ref in fixed or a.locked or trials >= max_trials or time.monotonic() >= deadline:
                        continue
                    if prev_round_moved is not None and a.ref not in prev_round_moved and a.ref not in unaligned:
                        continue
                    ox, oy, orot = a.x, a.y, a.rotation
                    orig_boxes = [(*box(a), a.side)]
                    best_state = (ox, oy, orot)
                    best_key = (best_reg["aligned_fraction"], best_reg["dominant_axis_fraction"], -tracker.total)
                    best_meta3: tuple[int, dict, dict, dict, dict] | None = None
                    cands: list[tuple[float, float, float]] = []
                    peers = sorted(
                        ((math.hypot(a.x - t.x, a.y - t.y), t) for t in ordered if t is not a),
                        key=lambda item: (item[0], item[1].ref),
                    )
                    for d_ab, target in peers:
                        if d_ab > 12.0:
                            break
                        for rot in (orot, (orot + 180.0) % 360.0, target.rotation, (target.rotation + 180.0) % 360.0):
                            if abs(target.y - oy) <= metrics.ALIGN_RADIUS_MM:
                                cands.append((round(target.x, 4), oy, rot))
                            if abs(target.x - ox) <= metrics.ALIGN_RADIUS_MM:
                                cands.append((ox, round(target.y, 4), rot))
                    if a.ref in unaligned:
                        for d_ab, target in peers[:12]:
                            if d_ab > 30.0:
                                break
                            lx_t, ly_t, rx_t, ry_t = target.box(0.0, 0.0, target.rotation)
                            for rot in (target.rotation, (target.rotation + 180.0) % 360.0, orot,
                                        (orot + 180.0) % 360.0, 0.0, 90.0, 180.0, 270.0):
                                lx_a, ly_a, rx_a, ry_a = a.box(0.0, 0.0, rot)
                                for gap in (clearance, clearance + 0.3, clearance + 0.6,
                                            clearance + 1.0, clearance + 1.4, clearance + 1.8,
                                            clearance + 2.2, clearance + 2.6):
                                    for sy in ((ly_t - ry_a) - gap, (ry_t - ly_a) + gap):
                                        if abs(sy) <= metrics.ALIGN_RADIUS_MM:
                                            cands.append((round(target.x, 4), round(target.y + sy, 4), rot))
                                    for sx in ((lx_t - rx_a) - gap, (rx_t - lx_a) + gap):
                                        if abs(sx) <= metrics.ALIGN_RADIUS_MM:
                                            cands.append((round(target.x + sx, 4), round(target.y, 4), rot))
                    if not cands:
                        continue
                    query, commit = tracker.prepare((a,))
                    seen_p: set[tuple[float, float, float]] = set()
                    for tx, ty, trot in cands:
                        if (tx, ty, trot) in seen_p or trials >= max_trials or time.monotonic() >= deadline:
                            continue
                        seen_p.add((tx, ty, trot))
                        if math.hypot(tx - ox, ty - oy) > 22.0:
                            continue
                        a.x, a.y, a.rotation = tx, ty, trot
                        if blockers(a) != []:
                            continue
                        nr = reg_tracker.evaluate((a,))
                        if (nr["aligned_fraction"], nr["dominant_axis_fraction"]) <= best_key[:2]:
                            continue
                        nc, nmap = query()
                        # Allow at most +1 crossing only when aligned_fraction jumps enough to improve Pro Score v1.
                        al_gain = nr["aligned_fraction"] - best_reg["aligned_fraction"]
                        ax_gain = nr["dominant_axis_fraction"] - best_reg["dominant_axis_fraction"]
                        allow_xing = 1 if (al_gain >= 0.025 and (0.5 * al_gain + 0.2 * ax_gain) >= 0.015) else 0
                        if nc > tracker.total + allow_xing:
                            continue
                        key = (
                            round(0.5 * nr["aligned_fraction"] + 0.2 * nr["dominant_axis_fraction"], 5),
                            -nc,
                            nr["aligned_fraction"],
                        )
                        cur_key = (
                            round(0.5 * best_key[0] + 0.2 * best_key[1], 5),
                            best_key[2],
                            best_key[0],
                        )
                        if key <= cur_key:
                            continue
                        ok, n_res, n_all = _full_accept_ok((a,), orig_boxes)
                        if not ok:
                            continue
                        best_key = (nr["aligned_fraction"], nr["dominant_axis_fraction"], -nc)
                        best_state = (tx, ty, trot)
                        best_meta3 = (nc, nmap, nr, n_res, n_all)
                        if nr["aligned_fraction"] > best_reg["aligned_fraction"] + 1e-9:
                            break
                    a.x, a.y, a.rotation = best_state
                    if best_meta3 is not None:
                        commit(best_meta3[0], best_meta3[1])
                        reg_tracker.commit((a,))
                        spatial_grid.update(a)
                        best_reg, cur_res, cur_all = best_meta3[2], best_meta3[3], best_meta3[4]
                        _mark_moved(a.ref)
                        round_moved.add(a.ref)
                        round_changed = True
                        unaligned = _unaligned_set(ordered)

                # Co-alignment for unaligned peer pairs within 25 mm.
                unaligned = _unaligned_set(ordered)
                for idx, a in enumerate(ordered):
                    if a.ref not in unaligned or a.ref in fixed or a.locked or trials >= max_trials or time.monotonic() >= deadline:
                        continue
                    for target in ordered[idx + 1:]:
                        if (target.ref not in unaligned or a.ref not in unaligned
                                or target.ref in fixed or target.locked or trials >= max_trials or time.monotonic() >= deadline):
                            continue
                        if (prev_round_moved is not None
                                and a.ref not in prev_round_moved and target.ref not in prev_round_moved):
                            continue
                        if math.hypot(a.x - target.x, a.y - target.y) > 25.0:
                            continue
                        s0 = (a.x, a.y, a.rotation, target.x, target.y, target.rotation)
                        orig_boxes = [(*box(a), a.side), (*box(target), target.side)]
                        best_key = (best_reg["aligned_fraction"], best_reg["dominant_axis_fraction"], -tracker.total)
                        best_s2 = s0
                        best_meta4: tuple[int, dict, dict, dict, dict] | None = None
                        query, commit = tracker.prepare((a, target))
                        for dtx, dty in ((0, 0), (-2, 0), (2, 0), (0, -2), (0, 2), (-4, 0), (4, 0), (0, -4), (0, 4)):
                            if best_meta4 is not None or trials >= max_trials or time.monotonic() >= deadline:
                                break
                            ntx, nty = round(s0[3] + dtx, 4), round(s0[4] + dty, 4)
                            for trot in (s0[5], (s0[5] + 180) % 360, (s0[5] + 90) % 360, (s0[5] + 270) % 360):
                                if best_meta4 is not None or trials >= max_trials or time.monotonic() >= deadline:
                                    break
                                target.x, target.y, target.rotation = ntx, nty, trot
                                if blockers(target) != []:
                                    continue
                                lx_t, ly_t, rx_t, ry_t = target.box(0.0, 0.0, trot)
                                for arot in (trot, (trot + 180) % 360):
                                    if best_meta4 is not None or trials >= max_trials or time.monotonic() >= deadline:
                                        break
                                    lx_a, ly_a, rx_a, ry_a = a.box(0.0, 0.0, arot)
                                    for gap in (clearance, clearance + 0.4, clearance + 0.9,
                                                clearance + 1.4, clearance + 2.0):
                                        if best_meta4 is not None or trials >= max_trials or time.monotonic() >= deadline:
                                            break
                                        stack_pts = [
                                            (ntx, round(nty + ((ly_t - ry_a) - gap), 4)),
                                            (ntx, round(nty + ((ry_t - ly_a) + gap), 4)),
                                            (round(ntx + ((lx_t - rx_a) - gap), 4), nty),
                                            (round(ntx + ((rx_t - lx_a) + gap), 4), nty),
                                        ]
                                        for ax, ay in stack_pts:
                                            if trials >= max_trials or time.monotonic() >= deadline:
                                                break
                                            if math.hypot(ax - ntx, ay - nty) > metrics.ALIGN_RADIUS_MM:
                                                continue
                                            a.x, a.y, a.rotation = ax, ay, arot
                                            if blockers(a) != []:
                                                continue
                                            nr = reg_tracker.evaluate((a, target))
                                            if (nr["aligned_fraction"], nr["dominant_axis_fraction"]) <= best_key[:2]:
                                                continue
                                            nc, nmap = query()
                                            if nc > tracker.total:
                                                continue
                                            key = (nr["aligned_fraction"], nr["dominant_axis_fraction"], -nc)
                                            if key <= best_key:
                                                continue
                                            ok, n_res, n_all = _full_accept_ok((a, target), orig_boxes)
                                            if not ok:
                                                continue
                                            best_key = key
                                            best_s2 = (ax, ay, arot, ntx, nty, trot)
                                            best_meta4 = (nc, nmap, nr, n_res, n_all)
                                            break
                        a.x, a.y, a.rotation, target.x, target.y, target.rotation = best_s2
                        if best_meta4 is not None:
                            commit(best_meta4[0], best_meta4[1])
                            reg_tracker.commit((a, target))
                            spatial_grid.update(a)
                            spatial_grid.update(target)
                            best_reg, cur_res, cur_all = best_meta4[2], best_meta4[3], best_meta4[4]
                            _mark_moved(a.ref)
                            _mark_moved(target.ref)
                            round_moved.update((a.ref, target.ref))
                            round_changed = True
                            unaligned = _unaligned_set(ordered)
            prev_round_moved = round_moved
            if not round_changed:
                break

        if moved and (
            any(not f.fixed for f in legality.check(result, fixed=fixed))
            or audit_pad_polarity(result, intent)["backwards_count"] > _init_pol_total
        ):
            return board, {**report, "trials": trials, "moved": []}
        report.update(after=metrics.regularity(result), trials=trials, moved=moved)
        return (result if moved else board), report

    aligned_init: set[str] = set()
    raw_cands: list[tuple[int, float, str, str, str]] = []
    for grp in groups.values():
        if len(grp) < 2:
            continue
        for a in grp:
            for b in grp:
                if a is b:
                    continue
                dx, dy = abs(a.x - b.x), abs(a.y - b.y)
                if math.hypot(dx, dy) <= metrics.ALIGN_RADIUS_MM and (
                        dx <= metrics.ALIGN_TOL_MM or dy <= metrics.ALIGN_TOL_MM):
                    aligned_init.add(a.ref)
                    break
        for a in grp:
            if a.ref in fixed or a.locked:
                continue
            for b in grp:
                if a is b:
                    continue
                dx, dy = abs(a.x - b.x), abs(a.y - b.y)
                if math.hypot(dx, dy) > metrics.ALIGN_RADIUS_MM:
                    continue
                if dx <= metrics.ALIGN_TOL_MM or dy <= metrics.ALIGN_TOL_MM:
                    continue
                if dx <= MAX_ALIGN_SHIFT_MM:
                    raw_cands.append((0 if a.ref not in aligned_init else 1, round(dx, 6), a.ref, b.ref, "x"))
                if dy <= MAX_ALIGN_SHIFT_MM:
                    raw_cands.append((0 if a.ref not in aligned_init else 1, round(dy, 6), a.ref, b.ref, "y"))

    if not raw_cands:
        return board, report

    raw_cands.sort()
    cross = metrics.crossings(result)["count"]
    failed_per_ref: dict[str, int] = defaultdict(int)

    def _try_legal_and_decap(ref: str, axis: str, other_ref: str) -> tuple[bool, bool, float, float, dict, dict, dict]:
        nonlocal trials
        fp, other = result.fp(ref), result.fp(other_ref)
        ox, oy = fp.x, fp.y
        nx, ny = (round(other.x, 4), oy) if axis == "x" else (ox, round(other.y, 4))
        dx_now, dy_now = abs(ox - other.x), abs(oy - other.y)
        if dx_now <= metrics.ALIGN_TOL_MM or dy_now <= metrics.ALIGN_TOL_MM:
            return False, False, ox, oy, best_reg, cur_res, cur_all
        if (abs(nx - ox) + abs(ny - oy) > MAX_ALIGN_SHIFT_MM
                or math.hypot(nx - other.x, ny - other.y) > metrics.ALIGN_RADIUS_MM):
            return False, False, ox, oy, best_reg, cur_res, cur_all
        fp.x, fp.y = nx, ny
        t_reg = metrics.regularity(result)
        if (t_reg["aligned_fraction"] <= best_reg["aligned_fraction"] + 1e-9
                or t_reg["rotation_on_90_grid"] < best_reg["rotation_on_90_grid"] - 1e-9):
            fp.x, fp.y = ox, oy
            return False, False, ox, oy, best_reg, cur_res, cur_all
        ok_decap, n_res, n_all = _decap_ok(result, intent, has_res, has_all, cur_res, cur_all)
        if not ok_decap:
            fp.x, fp.y = ox, oy
            return False, True, ox, oy, best_reg, cur_res, cur_all
        if trials >= max_trials:
            fp.x, fp.y = ox, oy
            return False, False, ox, oy, best_reg, cur_res, cur_all
        trials += 1
        if (_touches_same_side_neighbor(result, fp)
                or not domains.footprints_in_domains((fp,), dom_regions)
                or (clr_guard is not None and not clr_guard(result, (fp,)))
                or (room_guard is not None and not room_guard(result, (fp,)))
                or any(not f.fixed for f in legality.check(result, fixed=fixed))
                or (preserve_escapes is not None and not preserve_escapes(result))):
            fp.x, fp.y = ox, oy
            return False, True, ox, oy, best_reg, cur_res, cur_all
        return True, True, ox, oy, t_reg, n_res, n_all

    for _, _, ref, other_ref, axis in raw_cands:
        if trials >= max_trials:
            break
        if ref in moved_set or failed_per_ref[ref] >= 2:
            continue
        ok, tried, ox, oy, t_reg, n_res, n_all = _try_legal_and_decap(ref, axis, other_ref)
        if not ok:
            if tried:
                failed_per_ref[ref] += 1
            continue
        next_cross = metrics.crossings(result)["count"]
        if next_cross <= cross:
            cross, best_reg, cur_res, cur_all = next_cross, t_reg, n_res, n_all
            moved.append(ref)
            moved_set.add(ref)
        else:
            result.fp(ref).x, result.fp(ref).y = ox, oy
            failed_per_ref[ref] += 1

    report.update(after=metrics.regularity(result), trials=trials, moved=moved)
    return (result if moved else board), report


def _orderliness_bucket(fp: Footprint) -> str | None:
    """Physical package-size bucket for unified passive, signal-diode, and LED-bar alignment."""
    from .problem import local_box

    lib_val = f"{fp.lib_id} {fp.value}".lower()
    if fp.prefix in ("D", "LED", "LD") and len(fp.pads) <= 4 and ("led" in lib_val or fp.prefix in ("LED", "LD")):
        return "led_bar"
    has_th = any(p.kind == "thru_hole" for p in fp.pads)
    lx0, ly0, lx1, ly1 = local_box(fp)
    long_mm = max(lx1 - lx0, ly1 - ly0)
    if fp.prefix in metrics.PASSIVE_PREFIXES and len(fp.pads) <= 3:
        if has_th:
            return "tht_s" if long_mm <= 7.0 else ("tht_m" if long_mm <= 13.0 else "tht_l")
        if long_mm <= 1.85:
            return "smd_micro"
        if long_mm <= 3.15:
            return "smd_0603"
        if long_mm <= 4.30:
            return "smd_0805"
        if long_mm <= 6.20:
            return "smd_1206"
        return "smd_large"
    if fp.prefix == "D" and len(fp.pads) <= 3:
        if any(tok in lib_val for tok in ("tvs", "smb", "smc", "sma", "smf", "to-", "d2pak", "dpak", "bridge")):
            return None
        if has_th and long_mm <= 13.0:
            return "tht_s" if long_mm <= 7.0 else "tht_m"
        if not has_th and long_mm <= 4.30:
            return "smd_0603" if long_mm <= 3.15 else "smd_0805"
    return None


def _snap_grid(val: float, step: float) -> float:
    return round(round(val / step) * step, 4)


def polish_orderliness(
    board: Board,
    intent: dict | None,
    fixed: set[str],
    *,
    preserve_escapes: Callable[..., bool] | None = None,
    time_budget_s: float = 12.0,
    room_plan=None,
) -> tuple[Board, dict]:
    """Guarded deterministic 3-stage post-SA orderliness polish pass.

    1. Local Decap/ESD/Crystal-Load snugger on a 0.25 mm grid beside target IC pins.
    2. Unified multi-package bank centerline snapping, local axis coherence, and uniform pitch equalization.
    3. IC datum rail alignment and atomic-rail + individual 0.25 mm / 0.10 mm manufacturing grid snap.
    """
    from ..eval.senior_scorecard import audit_blocked_ic_fronts, audit_pad_polarity
    from ..ir import is_ground_net as _is_gnd

    report: dict = {
        "snugged": [],
        "bank_aligned": [],
        "axis_aligned": [],
        "pitch_equalized": [],
        "ic_aligned": [],
        "grid_snapped": [],
        "moved": [],
    }
    if not board.footprints:
        return board, report

    deadline = time.monotonic() + time_budget_s
    result = board.copy()
    by_ref = {fp.ref: fp for fp in result.footprints}
    dom_regions = domains.ref_regions(result, fixed)
    clr_guard = domains.make_clearance_guard(result)
    room_guard = _make_room_guard(result, room_plan)
    side_obs = _side_obstacles_by_side(result, fixed)
    obs_locals = _local_obs_boxes(board)
    outline = legality.board_polygon(result)
    outline_bounds = outline.bounds if outline is not None else None

    boxes_cache: dict[str, tuple[tuple[float, float, float], Box]] = {}

    def box(fp: Footprint) -> Box:
        pose = (fp.x, fp.y, fp.rotation)
        cached = boxes_cache.get(fp.ref)
        if cached is None or cached[0] != pose:
            cached = boxes_cache[fp.ref] = (pose, fp.box())
        return cached[1]

    spatial_grid = _SpatialBoxes(result.footprints, box)

    def blockers(fp: Footprint) -> list | None:
        return _find_blockers(
            result, fp, outline_bounds, box,
            side_obstacles=side_obs, grid=spatial_grid, obs_locals=obs_locals,
        )

    tracker = CrossingTracker(result)
    init_crossings = tracker.total
    reg_tracker = _RegTracker(result)
    best_reg = metrics.regularity(result)
    res_d, cand_d, before_res, before_all = _measure(result, intent or {})
    has_res, has_all = bool(res_d), bool(res_d or cand_d)
    decap_refs = set(res_d) | set(cand_d)

    # Non-plane, non-GND net membership for fast local HPWL guards.
    plane_nets = metrics.zone_nets(result)
    hpwl_net_pads: dict[str, list[tuple[Footprint, object]]] = defaultdict(list)
    part_hpwl_nets: dict[str, list[str]] = defaultdict(list)
    for fp in result.footprints:
        seen_n: set[str] = set()
        for p in fp.pads:
            if p.net and p.net not in plane_nets and not _is_gnd(p.net):
                hpwl_net_pads[p.net].append((fp, p))
                if p.net not in seen_n:
                    seen_n.add(p.net)
                    part_hpwl_nets[fp.ref].append(p.net)

    def _local_hpwl(moved_fps: tuple[Footprint, ...]) -> float:
        touched: set[str] = set()
        for fp in moved_fps:
            touched.update(part_hpwl_nets.get(fp.ref, ()))
        total = 0.0
        for n in touched:
            pts = [f.pad_world(p) for f, p in hpwl_net_pads[n]]
            if len(pts) >= 2:
                xs = [pt[0] for pt in pts]
                ys = [pt[1] for pt in pts]
                total += (max(xs) - min(xs)) + (max(ys) - min(ys))
        return total

    # Precision non-regression guards (polarity, matched pairs, chains, blocked IC fronts).
    parts_meta = (intent or {}).get("parts") or {}
    ic_pads_by_net: dict[str, list[tuple[float, float]]] = {}
    for fp in result.footprints:
        if len(fp.pads) >= 8 and fp.prefix not in ("J", "P", "H", "MH", "TP", "CN", "CON"):
            for p in fp.pads:
                if p.net and not _is_gnd(p.net):
                    ic_pads_by_net.setdefault(p.net, []).append(fp.pad_world(p))

    polarity_specs: dict[str, tuple[object, object, list[tuple[float, float]]]] = {}
    for fp in result.footprints:
        if len(fp.pads) != 2 or _passive_prefix(fp.ref) not in ("C", "R", "L", "FB", "D"):
            continue
        gp = [p for p in fp.pads if p.net and _is_gnd(p.net)]
        sp = [p for p in fp.pads if p.net and not _is_gnd(p.net)]
        if len(gp) != 1 or len(sp) != 1:
            continue
        tref = ((parts_meta.get(fp.ref) or {}).get("target") or {}).get("value", {}).get("ref")
        cands = (
            [by_ref[tref].pad_world(p) for p in by_ref[tref].pads if p.net == sp[0].net]
            if (tref and tref in by_ref)
            else []
        ) or ic_pads_by_net.get(sp[0].net, [])
        if cands:
            polarity_specs[fp.ref] = (sp[0], gp[0], cands)

    def _is_backwards(fp_item: Footprint) -> bool:
        spec = polarity_specs.get(fp_item.ref)
        if spec is None:
            return False
        sp, gp, cands = spec
        txy = min(cands, key=lambda q: math.dist((fp_item.x, fp_item.y), q))
        d_sig = math.dist(fp_item.pad_world(sp), txy)
        d_gnd = math.dist(fp_item.pad_world(gp), txy)
        return min(d_sig, d_gnd) <= 10.0 and (d_gnd + 0.05 < d_sig)

    base_backwards = {r for r in polarity_specs if _is_backwards(by_ref[r])}
    init_pol_total = audit_pad_polarity(result, intent)["backwards_count"]
    base_blocked_fronts = audit_blocked_ic_fronts(result)["blocked_count"]

    matched_pairs: list[tuple[str, str]] = []
    for mp in (intent or {}).get("matched_pairs", []):
        mv = mp.get("value") or {}
        if mv.get("ref_a") in by_ref and mv.get("ref_b") in by_ref:
            matched_pairs.append((mv["ref_a"], mv["ref_b"]))
    pair_partners: dict[str, list[str]] = defaultdict(list)
    for ra, rb in matched_pairs:
        pair_partners[ra].append(rb)
        pair_partners[rb].append(ra)
    base_pair_axis_ok = {
        (ra, rb): (round(by_ref[ra].rotation) % 180 == round(by_ref[rb].rotation) % 180)
        for ra, rb in matched_pairs
    }

    chain_lists: list[list[str]] = [
        [r for r in (c.get("value") or {}).get("refs", ()) if r in by_ref]
        for c in (intent or {}).get("chains", [])
    ]
    chain_lists = [ch for ch in chain_lists if len(ch) >= 3]
    part_chains: dict[str, list[int]] = defaultdict(list)
    for ci, ch in enumerate(chain_lists):
        for r in ch:
            part_chains[r].append(ci)

    def _chain_backtrack(ch_refs: list[str]) -> float:
        ax, ay = by_ref[ch_refs[0]].x, by_ref[ch_refs[0]].y
        bx, by = by_ref[ch_refs[-1]].x, by_ref[ch_refs[-1]].y
        span = math.hypot(bx - ax, by - ay)
        if span <= 1e-3:
            return 0.0
        ux, uy = (bx - ax) / span, (by - ay) / span
        prev, bt = 0.0, 0.0
        for r in ch_refs[1:]:
            pfp = by_ref[r]
            proj = (pfp.x - ax) * ux + (pfp.y - ay) * uy
            if proj < prev:
                bt += prev - proj
            prev = proj
        return bt

    base_chain_bt = [_chain_backtrack(ch) for ch in chain_lists]
    # _try_commit already strictly forbids backwards polarity flips and decap-budget regressions,
    # so Stage 2b only needs to exempt matched pairs and explicit signal chains from axis flips.
    axis_exempt_refs = set(pair_partners) | set(part_chains)

    def _precision_ok(moved_fps: tuple[Footprint, ...]) -> bool:
        for f in moved_fps:
            if f.ref in polarity_specs and f.ref not in base_backwards and _is_backwards(f):
                return False
            for partner in pair_partners.get(f.ref, ()):
                pk = (f.ref, partner) if (f.ref, partner) in base_pair_axis_ok else (partner, f.ref)
                if base_pair_axis_ok.get(pk) and (
                    round(f.rotation) % 180 != round(by_ref[partner].rotation) % 180
                ):
                    return False
            for ci in part_chains.get(f.ref, ()):
                if _chain_backtrack(chain_lists[ci]) > base_chain_bt[ci] + 0.05:
                    return False
        return True

    def _check_preserve(moved_fps: tuple[Footprint, ...], orig_boxes: list[tuple[float, float, float, float, str]]) -> bool:
        if preserve_escapes is None:
            return True
        all_boxes = list(orig_boxes) + [(*box(f), f.side) for f in moved_fps]
        try:
            return bool(preserve_escapes(result, moved_boxes=all_boxes))
        except TypeError:
            return bool(preserve_escapes(result))

    moved_set: set[str] = set()

    def _record_moved(refs: list[str], stage_key: str) -> None:
        for r in refs:
            if r not in report[stage_key]:
                report[stage_key].append(r)
            if r not in moved_set:
                moved_set.add(r)
                report["moved"].append(r)

    def _try_commit(
        moved_fps: tuple[Footprint, ...],
        new_poses: list[tuple[float, float, float]],
        *,
        check_decap: bool = True,
        max_hpwl_delta: float | None = 1.5,
        check_fronts: bool = False,
        require_reg_non_regress: bool = True,
    ) -> bool:
        nonlocal best_reg, before_res, before_all, base_blocked_fronts
        if time.monotonic() >= deadline:
            return False
        saved = [(f.x, f.y, f.rotation) for f in moved_fps]
        orig_boxes = [(*box(f), f.side) for f in moved_fps]
        base_hpwl = _local_hpwl(moved_fps) if max_hpwl_delta is not None else 0.0
        query, commit = tracker.prepare(moved_fps)
        for f, (nx, ny, nr) in zip(moved_fps, new_poses, strict=True):
            f.x, f.y, f.rotation = nx, ny, nr

        def _revert() -> bool:
            for f, (ox, oy, orot) in zip(moved_fps, saved, strict=True):
                f.x, f.y, f.rotation = ox, oy, orot
            return False

        for f in moved_fps:
            if blockers(f) != []:
                return _revert()
        if not _precision_ok(moved_fps):
            return _revert()
        if max_hpwl_delta is not None and _local_hpwl(moved_fps) > base_hpwl + max_hpwl_delta:
            return _revert()
        nr_reg = reg_tracker.evaluate(moved_fps)
        if (require_reg_non_regress and best_reg.get("n", 0) > 0
                and nr_reg.get("aligned_fraction", 0.0) < best_reg.get("aligned_fraction", 0.0) - 1e-9):
            return _revert()
        nc, nmap = query()
        if nc > tracker.total:
            return _revert()
        if check_decap and any(f.ref in decap_refs for f in moved_fps):
            ok_d, _n_res, _n_all = _decap_ok(result, intent, has_res, has_all, before_res, before_all)
            if not ok_d:
                return _revert()
        if any(_touches_same_side_neighbor(result, f) for f in moved_fps):
            return _revert()
        if not domains.footprints_in_domains(moved_fps, dom_regions):
            return _revert()
        if clr_guard is not None and not clr_guard(result, moved_fps):
            return _revert()
        if room_guard is not None and not room_guard(result, moved_fps):
            return _revert()
        if not _local_legal(result, moved_fps, fixed, outline_bounds):
            return _revert()
        if not _check_preserve(moved_fps, orig_boxes):
            return _revert()
        if check_fronts:
            new_bf = audit_blocked_ic_fronts(result)["blocked_count"]
            if new_bf > base_blocked_fronts:
                return _revert()
            base_blocked_fronts = new_bf
        commit(nc, nmap)
        reg_tracker.commit(moved_fps)
        for f in moved_fps:
            spatial_grid.update(f)
        best_reg = nr_reg if best_reg.get("n", 0) > 0 else best_reg
        return True

    # ------------------------------------------------------------------ Stage 1: Decap / ESD / Crystal-Load Snugger
    snug_targets: list[tuple[float, Footprint, object, object | None, list[tuple[float, float]]]] = []
    for ref, meta in sorted(parts_meta.items()):
        if ref in fixed or ref not in by_ref or by_ref[ref].locked:
            continue
        rc = meta.get("role")
        tc = meta.get("target")
        if not rc or model.is_uncertain(rc):
            continue
        role_v = rc.get("value")
        if role_v not in ("decap", "esd", "crystal_load_cap") or not tc:
            continue
        tv = tc.get("value") or {}
        t_refs = [tv["ref"]] if tv.get("ref") else list(tv.get("candidates") or ())
        t_refs = [r for r in t_refs if r in by_ref and r != ref]
        if not t_refs:
            continue
        fp = by_ref[ref]
        req_net = tv.get("net")
        pin_nums = set(tv.get("pins") or ()) if tv.get("ref") else set()
        sig_pads = [p for p in fp.pads if p.net and not _is_gnd(p.net) and (not req_net or p.net == req_net)]
        gnd_pads = [p for p in fp.pads if p.net and _is_gnd(p.net)]
        if not sig_pads:
            continue
        sig_pad = sig_pads[0]
        gnd_pad = gnd_pads[0] if len(gnd_pads) == 1 else None
        t_pts: list[tuple[float, float]] = []
        for tr in t_refs:
            tfp = by_ref[tr]
            for tp, txy in tfp.pads_world():
                if tp.net == sig_pad.net and (not pin_nums or tp.number in pin_nums):
                    t_pts.append(txy)
        if not t_pts:
            continue
        sp_xy = fp.pad_world(sig_pad)
        d0 = min(math.dist(sp_xy, pt) for pt in t_pts)
        if 1.35 < d0 <= 18.0:
            snug_targets.append((d0, fp, sig_pad, gnd_pad, t_pts))

    snug_targets.sort(key=lambda row: (-row[0], row[1].ref))
    for d0, fp, sig_pad, gnd_pad, t_pts in snug_targets:
        if time.monotonic() >= deadline:
            break
        t_pts_sorted = sorted(t_pts, key=lambda pt: math.dist((fp.x, fp.y), pt))[:2]
        r_lim = min(4.25, d0 - 0.20)
        if r_lim < 0.50:
            continue
        n_steps = int(r_lim / 0.25)
        cands_s1: list[tuple[float, float, float, float]] = []
        seen_s1: set[tuple[float, float, float]] = set()
        for tx, ty in t_pts_sorted:
            bx0 = _snap_grid(tx, 0.25)
            by0 = _snap_grid(ty, 0.25)
            for ix in range(-n_steps, n_steps + 1):
                gx = round(bx0 + ix * 0.25, 4)
                dx_g = gx - tx
                if abs(dx_g) > r_lim + 1.0:
                    continue
                for iy in range(-n_steps, n_steps + 1):
                    gy = round(by0 + iy * 0.25, 4)
                    if math.hypot(dx_g, gy - ty) > r_lim + 1.0:
                        continue
                    for rot in (0.0, 90.0, 180.0, 270.0):
                        key_s = (gx, gy, rot)
                        if key_s in seen_s1:
                            continue
                        seen_s1.add(key_s)
                        s_xy = transform(sig_pad.local, (gx, gy), rot)
                        d_sig = min(math.dist(s_xy, pt) for pt in t_pts)
                        if d_sig >= d0 - 0.22:
                            continue
                        if gnd_pad is not None:
                            g_xy = transform(gnd_pad.local, (gx, gy), rot)
                            d_gnd = min(math.dist(g_xy, pt) for pt in t_pts)
                            if d_gnd + 0.05 < d_sig:
                                continue
                        cands_s1.append((d_sig, gx, gy, rot))
        cands_s1.sort(key=lambda row: (round(row[0], 4), row[1], row[2], row[3]))
        legal_checked = 0
        saved_s1 = (fp.x, fp.y, fp.rotation)
        for d_sig, gx, gy, rot in cands_s1:
            if legal_checked >= 32 or time.monotonic() >= deadline:
                break
            fp.x, fp.y, fp.rotation = gx, gy, rot
            is_clear = blockers(fp) == []
            fp.x, fp.y, fp.rotation = saved_s1
            if not is_clear:
                continue
            legal_checked += 1
            allow_reg_relax = (d0 - d_sig) >= 0.65
            if _try_commit(
                (fp,), [(gx, gy, rot)],
                check_decap=True, max_hpwl_delta=None,
                check_fronts=True, require_reg_non_regress=not allow_reg_relax,
            ):
                _record_moved([fp.ref], "snugged")
                _rd, _cd, before_res, before_all = _measure(result, intent or {})
                break

    # ------------------------------------------------------------------ Stage 2: Unified Passive/LED Bank Polish
    buckets: dict[tuple[str, str], list[Footprint]] = defaultdict(list)
    for fp in sorted(result.footprints, key=lambda f: f.ref):
        bk = _orderliness_bucket(fp)
        if bk is not None:
            buckets[(bk, fp.side)].append(fp)

    # 2a: Bank centerline rail detection and 0.25 mm median rail snapping.
    for _bkey, grp in sorted(buckets.items()):
        if len(grp) < 2 or time.monotonic() >= deadline:
            continue

        def _cluster_axis(items: list[Footprint], axis: str, tol: float, span: float) -> list[list[Footprint]]:
            n = len(items)
            adj: list[list[int]] = [[] for _ in range(n)]
            for i in range(n):
                for j in range(i + 1, n):
                    dx = abs(items[i].x - items[j].x)
                    dy = abs(items[i].y - items[j].y)
                    if (axis == "y" and dy <= tol and dx <= span) or (axis == "x" and dx <= tol and dy <= span):
                        adj[i].append(j)
                        adj[j].append(i)
            seen = [False] * n
            comps: list[list[Footprint]] = []
            for i in range(n):
                if seen[i] or not adj[i]:
                    continue
                stack = [i]
                seen[i] = True
                comp: list[Footprint] = []
                while stack:
                    u = stack.pop()
                    comp.append(items[u])
                    for v in adj[u]:
                        if not seen[v]:
                            seen[v] = True
                            stack.append(v)
                if len(comp) >= 2:
                    comp.sort(key=lambda item, ax=axis: (item.x if ax == "y" else item.y, item.ref))
                    comps.append(comp)
            return comps

        h_banks = [("y", c) for c in _cluster_axis(grp, "y", 0.65, 10.0)]
        v_banks = [("x", c) for c in _cluster_axis(grp, "x", 0.65, 10.0)]
        all_banks = sorted(
            h_banks + v_banks,
            key=lambda item: (
                -len(item[1]),
                max((f.y if item[0] == "y" else f.x) for f in item[1])
                - min((f.y if item[0] == "y" else f.x) for f in item[1]),
                tuple(f.ref for f in item[1]),
            ),
        )
        snapped_bank_axis: dict[str, str] = {}
        for axis, comp in all_banks:
            if time.monotonic() >= deadline:
                break
            vals = [f.y if axis == "y" else f.x for f in comp]
            if max(vals) - min(vals) <= 0.045:
                # Already aligned; try clean 0.25 mm rail shift only if all members are movable.
                if not any(f.ref in fixed or f.locked for f in comp):
                    med_v = sorted(vals)[len(vals) // 2]
                    rail_v = _snap_grid(med_v, 0.25)
                    if 1e-4 < abs(rail_v - med_v) <= 0.13:
                        poses_b = [
                            (f.x, rail_v, f.rotation) if axis == "y" else (rail_v, f.y, f.rotation)
                            for f in comp
                        ]
                        if _try_commit(tuple(comp), poses_b, max_hpwl_delta=0.5 * len(comp)):
                            _record_moved([f.ref for f in comp], "bank_aligned")
                continue
            fixed_members = [f for f in comp if f.ref in fixed or f.locked]
            if fixed_members:
                rail_v = round(fixed_members[0].y if axis == "y" else fixed_members[0].x, 4)
            else:
                med_v = sorted(vals)[len(vals) // 2]
                g25 = _snap_grid(med_v, 0.25)
                rail_v = g25 if all(abs(v - g25) <= 0.85 for v in vals) else round(med_v, 4)
            for f in comp:
                if f.ref in fixed or f.locked or snapped_bank_axis.get(f.ref) == axis:
                    continue
                cur_v = f.y if axis == "y" else f.x
                if abs(cur_v - rail_v) <= 1e-4 or abs(cur_v - rail_v) > 0.85:
                    continue
                nx, ny = (f.x, rail_v) if axis == "y" else (rail_v, f.y)
                if _try_commit((f,), [(nx, ny, f.rotation)], max_hpwl_delta=1.5):
                    snapped_bank_axis[f.ref] = axis
                    _record_moved([f.ref], "bank_aligned")

        # Pull stray near-aligned members (within 1.1 mm of a peer within 10 mm) onto peer rail.
        for a in grp:
            if a.ref in fixed or a.locked or time.monotonic() >= deadline:
                continue
            already = any(
                b is not a
                and math.hypot(a.x - b.x, a.y - b.y) <= 10.0
                and (abs(a.x - b.x) <= 0.05 or abs(a.y - b.y) <= 0.05)
                for b in grp
            )
            if already:
                continue
            cands_stray: list[tuple[float, float, float]] = []
            for b in grp:
                if b is a:
                    continue
                dx, dy = abs(a.x - b.x), abs(a.y - b.y)
                if math.hypot(dx, dy) > 10.0:
                    continue
                if 0.05 < dx <= 1.1:
                    cands_stray.append((dx, round(b.x, 4), a.y))
                if 0.05 < dy <= 1.1:
                    cands_stray.append((dy, a.x, round(b.y, 4)))
            cands_stray.sort(key=lambda row: (round(row[0], 4), row[1], row[2]))
            for _d, nx, ny in cands_stray[:6]:
                if _try_commit((a,), [(nx, ny, a.rotation)], max_hpwl_delta=1.5):
                    _record_moved([a.ref], "bank_aligned")
                    break

        # 2b: Local neighbor orientation coherence (within 8.0 mm, co-linear neighbors double-weighted).
        bucket_votes = [0.0, 0.0]
        for b in grp:
            ax_b = 0 if (round(b.rotation) % 180) == 0 else 1
            bucket_votes[ax_b] += 1.5 if (b.ref in fixed or b.locked) else 1.0
        for a in grp:
            if a.ref in fixed or a.locked or a.ref in axis_exempt_refs or time.monotonic() >= deadline:
                continue
            cur_ax = 0 if (round(a.rotation) % 180) == 0 else 1
            votes = [0.0, 0.0]
            for b in grp:
                if b is a:
                    continue
                dx, dy = abs(a.x - b.x), abs(a.y - b.y)
                if dx * dx + dy * dy > 64.0:
                    continue
                ax_b = 0 if (round(b.rotation) % 180) == 0 else 1
                w = 2.0 if min(dx, dy) <= 0.45 else 1.0
                if b.ref in fixed or b.locked:
                    w *= 1.5
                votes[ax_b] += w
            if votes[0] == 0.0 and votes[1] == 0.0:
                votes = list(bucket_votes)
            target_ax = 0 if votes[0] >= votes[1] else 1
            if target_ax == cur_ax or votes[target_ax] <= votes[cur_ax] + 1e-6:
                continue
            cx, cy = _body_center_world(a)
            rot_opts: list[tuple[float, float, float, float]] = []
            saved_a = (a.x, a.y, a.rotation)
            for rot_deg in (target_ax * 90.0, (target_ax * 90.0 + 180.0) % 360.0):
                _set_body_center_pose(a, cx, cy, rot_deg)
                rot_opts.append((_local_hpwl((a,)), a.x, a.y, a.rotation))
            a.x, a.y, a.rotation = saved_a
            rot_opts.sort(key=lambda row: (round(row[0], 4), row[3]))
            for _h, rx, ry, rdeg in rot_opts:
                if _try_commit((a,), [(rx, ry, rdeg)], max_hpwl_delta=1.5):
                    _record_moved([a.ref], "axis_aligned")
                    break

        # 2c: Uniform pitch equalization for >= 3-member crisp horizontal/vertical banks.
        for axis in ("y", "x"):
            by_rail: list[list[Footprint]] = []
            for fp in sorted(grp, key=lambda f: (f.y if axis == "y" else f.x, f.x if axis == "y" else f.y, f.ref)):
                val = fp.y if axis == "y" else fp.x
                placed_in = False
                for rgrp in by_rail:
                    rval = rgrp[0].y if axis == "y" else rgrp[0].x
                    if abs(val - rval) <= 0.05:
                        rgrp.append(fp)
                        placed_in = True
                        break
                if not placed_in:
                    by_rail.append([fp])
            for rgrp in by_rail:
                if len(rgrp) < 3 or time.monotonic() >= deadline:
                    continue
                rgrp.sort(key=lambda f: (f.x if axis == "y" else f.y, f.ref))
                # Split into contiguous runs with consecutive gap <= 8.0 mm.
                runs: list[list[Footprint]] = [[rgrp[0]]]
                for fp in rgrp[1:]:
                    prev_c = runs[-1][-1].x if axis == "y" else runs[-1][-1].y
                    cur_c = fp.x if axis == "y" else fp.y
                    if cur_c - prev_c <= 8.0:
                        runs[-1].append(fp)
                    else:
                        runs.append([fp])
                for run in runs:
                    if len(run) < 3:
                        continue
                    coords = [f.x if axis == "y" else f.y for f in run]
                    gaps = [coords[k + 1] - coords[k] for k in range(len(coords) - 1)]
                    if max(gaps) - min(gaps) <= 0.12:
                        continue
                    avg_p = (coords[-1] - coords[0]) / (len(run) - 1)
                    pitch = _snap_grid(avg_p, 0.25)
                    if pitch < 0.5:
                        pitch = _snap_grid(avg_p, 0.10)
                    if pitch < 0.4:
                        continue
                    for idx_m in range(1, len(run) - 1):
                        f = run[idx_m]
                        if f.ref in fixed or f.locked:
                            continue
                        target_c = round(coords[0] + idx_m * pitch, 4)
                        cur_c = f.x if axis == "y" else f.y
                        if abs(target_c - cur_c) <= 0.04 or abs(target_c - cur_c) > 1.25:
                            continue
                        nx, ny = (target_c, f.y) if axis == "y" else (f.x, target_c)
                        if _try_commit((f,), [(nx, ny, f.rotation)], max_hpwl_delta=1.5):
                            _record_moved([f.ref], "pitch_equalized")

    # ------------------------------------------------------------------ Stage 3: IC Datum Alignment & Grid Snap
    # 3a: Align movable ICs onto shared horizontal/vertical datum rails (within 1.75 mm).
    ic_skip_prefixes = {"J", "P", "H", "MH", "TP", "CN", "CON", "FID", "F", "C", "R", "L", "FB", "D", "LED", "LD"}
    for side in ("F", "B"):
        side_ics = [
            fp for fp in result.footprints
            if fp.side == side and len(fp.pads) >= 4 and fp.prefix not in ic_skip_prefixes
        ]
        if len(side_ics) < 2:
            continue
        side_ics.sort(key=lambda f: (0 if (f.ref in fixed or f.locked) else 1, -len(f.pads), f.ref))
        for a in side_ics:
            if a.ref in fixed or a.locked or time.monotonic() >= deadline:
                continue
            already_ic = any(
                b is not a and (abs(a.x - b.x) <= 0.05 or abs(a.y - b.y) <= 0.05)
                for b in side_ics
            )
            if already_ic:
                continue
            ic_cands: list[tuple[int, float, float, float]] = []
            for b in side_ics:
                if b is a:
                    continue
                prio_b = 0 if (b.ref in fixed or b.locked) else 1
                dx, dy = abs(a.x - b.x), abs(a.y - b.y)
                if 0.04 < dx <= 1.75:
                    ic_cands.append((prio_b, dx, round(b.x, 4), a.y))
                if 0.04 < dy <= 1.75:
                    ic_cands.append((prio_b, dy, a.x, round(b.y, 4)))
            ic_cands.sort(key=lambda row: (row[0], round(row[1], 4), row[2], row[3]))
            for _pr, _d, nx, ny in ic_cands[:6]:
                if _try_commit((a,), [(nx, ny, a.rotation)], max_hpwl_delta=2.0, check_fronts=True):
                    _record_moved([a.ref], "ic_aligned")
                    break

    # 3b-i: Atomic shared-rail quantization (preserves exact multi-part rails onto 0.25 mm / 0.10 mm grid).
    locked_axes: set[tuple[str, str]] = set()
    for side in ("F", "B"):
        side_fps = sorted((fp for fp in result.footprints if fp.side == side), key=lambda f: f.ref)
        for axis in ("x", "y"):
            rails: list[list[Footprint]] = []
            for fp in sorted(side_fps, key=lambda f: (f.x if axis == "x" else f.y, f.ref)):
                v = fp.x if axis == "x" else fp.y
                if rails and abs(v - (rails[-1][0].x if axis == "x" else rails[-1][0].y)) <= 0.045:
                    rails[-1].append(fp)
                else:
                    rails.append([fp])
            for rail in rails:
                if len(rail) < 2 or time.monotonic() >= deadline:
                    continue
                if any(f.ref in fixed or f.locked for f in rail):
                    for f in rail:
                        locked_axes.add((f.ref, axis))
                    continue
                vals = [f.x if axis == "x" else f.y for f in rail]
                med_v = sorted(vals)[len(vals) // 2]
                snapped_rail = False
                for step in (0.25, 0.10):
                    tgt = _snap_grid(med_v, step)
                    if all(abs((f.x if axis == "x" else f.y) - tgt) <= 1e-4 for f in rail):
                        snapped_rail = True
                        break
                    poses_r = [
                        (tgt, f.y, f.rotation) if axis == "x" else (f.x, tgt, f.rotation)
                        for f in rail
                    ]
                    if _try_commit(tuple(rail), poses_r, max_hpwl_delta=0.6 * len(rail)):
                        _record_moved([f.ref for f in rail], "grid_snapped")
                        snapped_rail = True
                        break
                if snapped_rail:
                    for f in rail:
                        locked_axes.add((f.ref, axis))

    # 3b-ii: Individual clean manufacturing grid snap (0.25 mm, fallback 0.10 mm) for remaining movable axes.
    movable_order = sorted(
        (fp for fp in result.footprints if fp.ref not in fixed and not fp.locked),
        key=lambda f: (-len(f.pads), f.ref),
    )
    for fp in movable_order:
        if time.monotonic() >= deadline:
            break
        lock_x = (fp.ref, "x") in locked_axes
        lock_y = (fp.ref, "y") in locked_axes
        if lock_x and lock_y:
            continue
        for step in (0.25, 0.10):
            nx = fp.x if lock_x else _snap_grid(fp.x, step)
            ny = fp.y if lock_y else _snap_grid(fp.y, step)
            if abs(nx - fp.x) <= 1e-4 and abs(ny - fp.y) <= 1e-4:
                break
            if _try_commit((fp,), [(nx, ny, fp.rotation)], max_hpwl_delta=0.6):
                _record_moved([fp.ref], "grid_snapped")
                break

    # Final board-wide safety check: never accept any legality, polarity, or crossing regression.
    if report["moved"]:
        if (any(not f.fixed for f in legality.check(result, fixed=fixed))
                or audit_pad_polarity(result, intent)["backwards_count"] > init_pol_total
                or metrics.crossings(result)["count"] > init_crossings):
            return board, {
                "snugged": [], "bank_aligned": [], "axis_aligned": [],
                "pitch_equalized": [], "ic_aligned": [], "grid_snapped": [],
                "moved": [], "reverted": True,
            }
        return result, report
    return board, report

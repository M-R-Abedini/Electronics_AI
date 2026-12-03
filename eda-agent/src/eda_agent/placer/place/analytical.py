# SPDX-License-Identifier: MIT
"""S3 global placement: analytical, in the style of ePlace / Cypress (architecture 6).

Minimises weighted-average (WA) wirelength plus an electrostatic density
penalty per side: part areas are charges on a bin grid, the potential comes from
a DCT Poisson solve, and the field pushes parts apart.  Bins outside the board
outline and fixed parts are fixed charge, so parts are pushed into the board.
Rotations are re-chosen every ``ROTATE_EVERY`` iterations by trying the four
quarter turns of each part against its nets.

Pin-pair crossings are not in the analytical objective yet; S5 handles them
(decision log, F1).  Deterministic: no randomness; the start spreads parts on a
golden-angle spiral by index.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
from scipy.fft import dctn, idctn

from .problem import PlaceProblem

BINS = 64  # declared: density grid resolution per side (bins on the longer board axis)
TARGET_DENSITY = 0.85  # declared: bin fill the density term aims below
STOP_OVERFLOW = 0.10
MAX_ITERS = 900
ROTATE_EVERY = 120


@dataclass
class S3Result:
    poses: list[tuple[float, float, int]]
    iterations: int
    overflow: float
    wirelength: float


def _rot(x: np.ndarray, y: np.ndarray, r: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Quarter turns, KiCad convention: r=1 maps (x, y) -> (y, -x)."""
    xs = np.select([r == 0, r == 1, r == 2, r == 3], [x, y, -x, -y])
    ys = np.select([r == 0, r == 1, r == 2, r == 3], [y, -x, -y, x])
    return xs, ys


class Analytical:
    def __init__(self, pb: PlaceProblem) -> None:
        self.pb = pb
        parts = pb.parts
        self.n = len(parts)
        self.box = np.array([[p[0], p[1], p[2], p[3]] for p in parts], dtype=float)
        self.side = np.array([p[4] for p in parts], dtype=int)
        self.fixed = np.array([p[5] for p in parts], dtype=bool)
        self.can_rotate = np.array([p[6] for p in parts], dtype=bool)
        self.x = np.array([p[7] for p in parts], dtype=float)
        self.y = np.array([p[8] for p in parts], dtype=float)
        self.r = np.array([p[9] for p in parts], dtype=int)
        self.movable = np.flatnonzero(~self.fixed)
        self.movable_by_side = [self.movable[self.side[self.movable] == side] for side in (0, 1)]
        self.movable_area = (float(np.sum((self.box[:, 2] - self.box[:, 0]) * (self.box[:, 3] - self.box[:, 1])
                                         * (~self.fixed))) if self.n else 0.0)
        # pins, sorted by net for segmented reductions
        order, net_of, weights = [], [], []
        for k, (pins, weight, _crossing) in enumerate(pb.nets):
            order += pins
            net_of += [k] * len(pins)
            weights.append(weight)
        self.pin_part = np.array([pb.pins[i][0] for i in order], dtype=int)
        self.pin_lx = np.array([pb.pins[i][1] for i in order], dtype=float)
        self.pin_ly = np.array([pb.pins[i][2] for i in order], dtype=float)
        self.pin_net = np.array(net_of, dtype=int)
        self.net_start = np.flatnonzero(np.r_[True, self.pin_net[1:] != self.pin_net[:-1]]) if net_of else np.array([0])
        self.net_w = np.array(weights, dtype=float)
        self.affinities = [
            (pb.pins[group[0]], [pb.pins[index] for index in group[1:]], weight)
            for group, weight in pb.affinities
        ]
        self.chain_terms = list(getattr(pb, "chain_terms", ()) or ())
        self.matched_pairs = list(getattr(pb, "matched_pairs", ()) or ())
        self.repulsions = list(getattr(pb, "repulsions", ()) or ())
        self.domain_polys: list[tuple[int, object, float]] = []
        raw_domains = getattr(pb, "domain_terms", ()) or ()
        if raw_domains:
            from shapely.geometry import Polygon
            from shapely.ops import unary_union

            for p_idx, rings, _tpins, inc_center, weight in raw_domains:
                if not inc_center or weight <= 0.0 or p_idx < 0 or p_idx >= self.n:
                    continue
                polys = [Polygon(r).buffer(0) for r in rings if len(r) >= 3]
                if polys:
                    u = unary_union(polys)
                    if not u.is_empty:
                        self.domain_polys.append((p_idx, u, float(weight)))
        # Precompute part local box centers for differentiable chain/pair/repulsion forces
        self.box_cx = 0.5 * (self.box[:, 0] + self.box[:, 2])
        self.box_cy = 0.5 * (self.box[:, 1] + self.box[:, 3])
        # grid over the board's bounding box
        xs = [p[0] for ring in pb.outers for p in ring]
        ys = [p[1] for ring in pb.outers for p in ring]
        self.gx0, self.gy0 = min(xs), min(ys)
        span = max(max(xs) - self.gx0, max(ys) - self.gy0)
        self.bw = span / BINS
        self.mx = max(4, math.ceil((max(xs) - self.gx0) / self.bw))
        self.my = max(4, math.ceil((max(ys) - self.gy0) / self.bw))
        self.bin_area = self.bw * self.bw
        self.x_edges = self.gx0 + self.bw * np.arange(self.mx + 1)
        self.y_edges = self.gy0 + self.bw * np.arange(self.my + 1)
        self.fixed_map = [self._fixed_density(s) for s in (0, 1)]
        u = np.pi * np.arange(self.mx) / self.mx
        v = np.pi * np.arange(self.my) / self.my
        self.denom = u[None, :] ** 2 + v[:, None] ** 2
        self.denom[0, 0] = 1.0

    # ------------------------------------------------------------- geometry
    def _rects(self, idx: np.ndarray, r: np.ndarray | None = None) -> np.ndarray:
        """World rects (x0, y0, x1, y1) of parts ``idx`` at their poses."""
        r = self.r[idx] if r is None else r
        b = self.box[idx]
        cx, cy = _rot(np.stack([b[:, 0], b[:, 2], b[:, 2], b[:, 0]], 1), np.stack([b[:, 1], b[:, 1], b[:, 3], b[:, 3]], 1),
                      r[:, None])
        return np.stack([self.x[idx] + cx.min(1), self.y[idx] + cy.min(1), self.x[idx] + cx.max(1), self.y[idx] + cy.max(1)], 1)

    def _window(self, rect) -> tuple[slice, slice, np.ndarray] | None:
        """Bins under ``rect`` and the overlap area with each."""
        x0, y0, x1, y1 = rect
        i0 = max(0, int((x0 - self.gx0) // self.bw))
        i1 = min(self.mx - 1, int((x1 - self.gx0) // self.bw))
        j0 = max(0, int((y0 - self.gy0) // self.bw))
        j1 = min(self.my - 1, int((y1 - self.gy0) // self.bw))
        if i1 < i0 or j1 < j0:
            return None
        ex = self.x_edges[i0:i1 + 2]
        ey = self.y_edges[j0:j1 + 2]
        ox = np.clip(np.minimum(ex[1:], x1) - np.maximum(ex[:-1], x0), 0, None)
        oy = np.clip(np.minimum(ey[1:], y1) - np.maximum(ey[:-1], y0), 0, None)
        return slice(j0, j1 + 1), slice(i0, i1 + 1), np.outer(oy, ox)

    def _raster(self, rect, grid: np.ndarray, scale: float = 1.0) -> None:
        win = self._window(rect)
        if win is not None:
            grid[win[0], win[1]] += scale * win[2]

    def _fixed_density(self, side: int) -> np.ndarray:
        from shapely import contains_xy

        grid = np.zeros((self.my, self.mx))
        shape = self._board_shape()
        cx = self.gx0 + self.bw * (np.arange(self.mx) + 0.5)
        cy = self.gy0 + self.bw * (np.arange(self.my) + 0.5)
        xx, yy = np.meshgrid(cx, cy)
        inside = contains_xy(shape, xx, yy)
        grid[~inside] = self.bin_area  # outside the board: full
        idx = np.flatnonzero(self.fixed & (self.side == side))
        sub_rects = getattr(self.pb, "sub_rects", None) or []
        for k in idx:
            subs = sub_rects[k] if k < len(sub_rects) else []
            if subs:
                rk = np.full(4, int(self.r[k]), dtype=int)
                for sx0, sy0, sx1, sy1 in subs:
                    cx, cy = _rot(
                        np.array([sx0, sx1, sx1, sx0], dtype=float),
                        np.array([sy0, sy0, sy1, sy1], dtype=float),
                        rk,
                    )
                    self._raster((
                        float(self.x[k] + cx.min()),
                        float(self.y[k] + cy.min()),
                        float(self.x[k] + cx.max()),
                        float(self.y[k] + cy.max()),
                    ), grid)
            else:
                self._raster(tuple(self._rects(np.array([k]))[0]), grid)
        return np.minimum(grid, self.bin_area)

    def _board_shape(self):
        from shapely.geometry import Polygon

        from ..eval.legality import board_polygon

        shape = board_polygon(self.pb.board)
        return shape if shape is not None else Polygon(self.pb.outers[0])

    # ----------------------------------------------------------- wirelength
    def _pins_xy(self) -> tuple[np.ndarray, np.ndarray]:
        dx, dy = _rot(self.pin_lx, self.pin_ly, self.r[self.pin_part])
        return self.x[self.pin_part] + dx, self.y[self.pin_part] + dy

    def _wa(self, v: np.ndarray, gamma: float) -> tuple[float, np.ndarray]:
        """Weighted-average wirelength along one axis and its gradient per pin."""
        s = self.net_start
        vmax = np.maximum.reduceat(v, s)[self.pin_net]
        vmin = np.minimum.reduceat(v, s)[self.pin_net]
        ap = np.exp((v - vmax) / gamma)
        am = np.exp(-(v - vmin) / gamma)
        sp, sm = np.add.reduceat(ap, s), np.add.reduceat(am, s)
        xp, xm = np.add.reduceat(v * ap, s), np.add.reduceat(v * am, s)
        wap, wam = xp / sp, xm / sm
        w = self.net_w
        wl = float(np.sum(w * (wap - wam)))
        gp = ap * (1 + (v - wap[self.pin_net]) / gamma) / sp[self.pin_net]
        gm = am * (1 - (v - wam[self.pin_net]) / gamma) / sm[self.pin_net]
        return wl, w[self.pin_net] * (gp - gm)

    def wirelength(self, gamma: float) -> tuple[float, np.ndarray, np.ndarray]:
        if not self.net_w.size:
            grad_x, grad_y = np.zeros(self.n), np.zeros(self.n)
            local = self.local_affinity(grad_x, grad_y)
            topo = self._topology_forces(grad_x, grad_y)
            return local + topo, grad_x, grad_y
        px, py = self._pins_xy()
        wx, gx = self._wa(px, gamma)
        wy, gy = self._wa(py, gamma)
        grad_x = np.bincount(self.pin_part, weights=gx, minlength=self.n)
        grad_y = np.bincount(self.pin_part, weights=gy, minlength=self.n)
        local = self.local_affinity(grad_x, grad_y)
        topo = self._topology_forces(grad_x, grad_y)
        return wx + wy + local + topo, grad_x, grad_y

    def _topology_forces(self, grad_x: np.ndarray, grad_y: np.ndarray) -> float:
        """Differentiable S3 forces for chains, matched_pairs, thermal/HV repulsions, and split-plane domains."""
        if not self.chain_terms and not self.matched_pairs and not self.repulsions and not self.domain_polys:
            return 0.0
        cost = 0.0
        dcx, dcy = _rot(self.box_cx, self.box_cy, self.r)
        cx = self.x + dcx
        cy = self.y + dcy

        # 1. Chains: linear interpolation springs pulling interior member k toward (1-t)*A + t*B
        for parts_seq, _hops, weight, rf_inline in self.chain_terms:
            m = len(parts_seq)
            if m < 3 or weight <= 0.0 or any(idx < 0 or idx >= self.n for idx in parts_seq):
                continue
            a, b = parts_seq[0], parts_seq[-1]
            ax, ay = float(cx[a]), float(cy[a])
            bx, by = float(cx[b]), float(cy[b])
            k_scale = (0.35 if rf_inline else 0.20) * float(weight)
            for idx_k in range(1, m - 1):
                p = parts_seq[idx_k]
                t = idx_k / (m - 1)
                tx = (1.0 - t) * ax + t * bx
                ty = (1.0 - t) * ay + t * by
                ex = float(cx[p]) - tx
                ey = float(cy[p]) - ty
                d = math.hypot(ex, ey)
                cost += k_scale * d
                if d > 1e-6:
                    gx_p = k_scale * ex / d
                    gy_p = k_scale * ey / d
                    grad_x[p] += gx_p
                    grad_y[p] += gy_p
                    grad_x[a] -= (1.0 - t) * gx_p
                    grad_y[a] -= (1.0 - t) * gy_p
                    grad_x[b] -= t * gx_p
                    grad_y[b] -= t * gy_p

        # 2. Matched pairs: cohesion beyond max_sep_mm + equal-distance-to-anchor symmetry pull
        for pa, pb_idx, anc, weight, max_sep in self.matched_pairs:
            if weight <= 0.0 or pa < 0 or pa >= self.n or pb_idx < 0 or pb_idx >= self.n:
                continue
            if anc is not None and (anc < 0 or anc >= self.n):
                anc = None
            dx = float(cx[pa] - cx[pb_idx])
            dy = float(cy[pa] - cy[pb_idx])
            d = math.hypot(dx, dy)
            if d > max_sep and d > 1e-6:
                k_sep = 0.4 * float(weight)
                cost += k_sep * (d - max_sep)
                gx_s = k_sep * dx / d
                gy_s = k_sep * dy / d
                grad_x[pa] += gx_s
                grad_y[pa] += gy_s
                grad_x[pb_idx] -= gx_s
                grad_y[pb_idx] -= gy_s
            if anc is not None:
                dax, day = float(cx[pa] - cx[anc]), float(cy[pa] - cy[anc])
                dbx, dby = float(cx[pb_idx] - cx[anc]), float(cy[pb_idx] - cy[anc])
                da = math.hypot(dax, day)
                db = math.hypot(dbx, dby)
                diff = da - db
                if abs(diff) > 1e-6 and da > 1e-6 and db > 1e-6:
                    k_sym = 0.25 * float(weight)
                    cost += 0.5 * k_sym * diff * diff
                    # d/d(pa) [0.5*k*(da-db)^2] = k*(da-db)*(pa-anc)/da
                    ga_x = k_sym * diff * dax / da
                    ga_y = k_sym * diff * day / da
                    gb_x = -k_sym * diff * dbx / db
                    gb_y = -k_sym * diff * dby / db
                    grad_x[pa] += ga_x
                    grad_y[pa] += ga_y
                    grad_x[pb_idx] += gb_x
                    grad_y[pb_idx] += gb_y
                    grad_x[anc] -= (ga_x + gb_x)
                    grad_y[anc] -= (ga_y + gb_y)

        # 3. Repulsions: smooth quadratic push for pairs inside min_dist_mm (capped to avoid spikes)
        for ia, ib, min_dist, weight in self.repulsions:
            if weight <= 0.0 or min_dist <= 0.0 or ia < 0 or ia >= self.n or ib < 0 or ib >= self.n:
                continue
            dx = float(cx[ia] - cx[ib])
            dy = float(cy[ia] - cy[ib])
            d = math.hypot(dx, dy)
            if d < min_dist:
                pen = min_dist - d
                k_rep = min(float(weight), 10.0) * 0.25
                cost += 0.5 * k_rep * pen * pen
                if d > 1e-6:
                    ux, uy = dx / d, dy / d
                else:
                    # Deterministic tie-break push when overlapping at spiral start
                    ang = 0.61803398875 * (ia * 31 + ib * 17)
                    ux, uy = math.cos(ang), math.sin(ang)
                fx = -k_rep * pen * ux
                fy = -k_rep * pen * uy
                grad_x[ia] += fx
                grad_y[ia] += fy
                grad_x[ib] -= fx
                grad_y[ib] -= fy

        # 4. Split ground-plane domain pull: smoothly guide single-domain parts into their plane polygon
        if self.domain_polys:
            from shapely.geometry import Point
            from shapely.ops import nearest_points

            for p_idx, poly, weight in self.domain_polys:
                if self.fixed[p_idx]:
                    continue
                px, py = float(cx[p_idx]), float(cy[p_idx])
                pt = Point(px, py)
                if poly.covers(pt):
                    continue
                _, near = nearest_points(pt, poly)
                ex = px - float(near.x)
                ey = py - float(near.y)
                d = math.hypot(ex, ey)
                if d > 1e-6:
                    k_dom = min(weight, 12.0) * 0.65
                    cost += k_dom * d
                    grad_x[p_idx] += k_dom * ex / d
                    grad_y[p_idx] += k_dom * ey / d

        return cost

    def local_affinity(self, grad_x: np.ndarray | None = None, grad_y: np.ndarray | None = None,
                       *, affinities=None) -> float:
        cost = 0.0

        def position(pin):
            part, lx, ly = pin
            dx, dy = ((lx, ly), (ly, -lx), (-lx, -ly), (-ly, lx))[self.r[part]]
            return self.x[part] + dx, self.y[part] + dy

        for source, targets, weight in self.affinities if affinities is None else affinities:
            x, y = position(source)
            positions = [(target[0], *position(target)) for target in targets]
            part, tx, ty = min(positions, key=lambda p: math.hypot(x - p[1], y - p[2]))
            distance = math.hypot(x - tx, y - ty)
            cost += weight * distance
            if grad_x is not None and grad_y is not None and distance > 1e-12:
                dx, dy = weight * (x - tx) / distance, weight * (y - ty) / distance
                grad_x[source[0]] += dx
                grad_y[source[0]] += dy
                grad_x[part] -= dx
                grad_y[part] -= dy
        return cost

    # -------------------------------------------------------------- density
    def _density_contributions(self, rects):
        """Flatten the covered cells of all movable rectangles for sparse updates."""
        x0, y0, x1, y1 = rects.T
        w, h = x1 - x0, y1 - y0
        ew, eh = np.maximum(w, 1.414 * self.bw), np.maximum(h, 1.414 * self.bw)
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        left, right = cx - ew / 2, cx + ew / 2
        top, bottom = cy - eh / 2, cy + eh / 2
        i0 = np.maximum(0, ((left - self.gx0) // self.bw).astype(np.int64))
        j0 = np.maximum(0, ((top - self.gy0) // self.bw).astype(np.int64))
        i1 = np.minimum(self.mx - 1, ((right - self.gx0) // self.bw).astype(np.int64))
        j1 = np.minimum(self.my - 1, ((bottom - self.gy0) // self.bw).astype(np.int64))
        nx = np.maximum(0, i1 - i0 + 1)
        counts = nx * np.maximum(0, j1 - j0 + 1)
        part = np.repeat(np.arange(len(rects)), counts)
        offset = np.arange(part.size) - np.repeat(np.cumsum(counts) - counts, counts)
        ix = i0[part] + offset % nx[part]
        iy = j0[part] + offset // nx[part]
        ox = np.maximum(0, np.minimum(self.x_edges[ix + 1], right[part]) - np.maximum(self.x_edges[ix], left[part]))
        oy = np.maximum(0, np.minimum(self.y_edges[iy + 1], bottom[part]) - np.maximum(self.y_edges[iy], top[part]))
        area = ox * oy * (w * h)[part] / (ew * eh)[part]
        return part, iy * self.mx + ix, area

    def density(self) -> tuple[float, np.ndarray, np.ndarray, float]:
        """Electrostatic energy gradient per part and the overflow of movable area."""
        grad_x = np.zeros(self.n)
        grad_y = np.zeros(self.n)
        overflow_area = 0.0
        energy = 0.0
        for s, idx in enumerate(self.movable_by_side):
            if idx.size == 0:
                continue
            parts, cells, area = self._density_contributions(self._rects(idx))
            mov = np.bincount(cells, weights=area, minlength=self.my * self.mx).reshape(self.my, self.mx)
            rho = (mov + self.fixed_map[s]) / self.bin_area
            coef = dctn(rho, type=2, norm="ortho") / self.denom
            coef[0, 0] = 0.0
            psi = idctn(coef, type=2, norm="ortho")
            ey, ex = np.gradient(-psi, self.bw)
            energy += float(np.sum(rho * psi))
            cap = np.clip(TARGET_DENSITY * self.bin_area - self.fixed_map[s], 0, None)
            overflow_area += float(np.sum(np.clip(mov - cap, 0, None)))
            grad_x[idx] = -np.bincount(parts, weights=area * ex.ravel()[cells], minlength=idx.size)
            grad_y[idx] = -np.bincount(parts, weights=area * ey.ravel()[cells], minlength=idx.size)
        return energy, grad_x, grad_y, overflow_area / max(self.movable_area, 1e-9)

    # ------------------------------------------------------------- rotation
    def choose_rotations(self, gamma: float) -> int:
        changed = 0
        px, py = self._pins_xy()
        for k in self.movable:
            if not self.can_rotate[k]:
                continue
            p_idx = np.flatnonzero(self.pin_part == k)
            nets = np.unique(self.pin_net[p_idx]) if p_idx.size else np.empty(0, dtype=int)
            local = [affinity for affinity in self.affinities
                     if affinity[0][0] == k or any(pin[0] == k for pin in affinity[1])]
            if not nets.size and not local:
                continue
            if nets.size:
                mask = np.isin(self.pin_net, nets)
                nn = self.pin_net[mask]
                starts = np.flatnonzero(np.r_[True, nn[1:] != nn[:-1]])
                nw = self.net_w[nn[starts]]
            else:
                mask = nn = starts = nw = None
            orig_r = int(self.r[k])
            best_r, best = orig_r, None
            lx_k = self.pin_lx[p_idx]
            ly_k = self.pin_ly[p_idx]
            xk, yk = self.x[k], self.y[k]
            for r in (orig_r, (orig_r + 1) % 4, (orig_r + 2) % 4, (orig_r + 3) % 4):
                self.r[k] = r
                if p_idx.size:
                    dx, dy = _rot(lx_k, ly_k, np.full(p_idx.size, r, dtype=np.int8))
                    px[p_idx] = xk + dx
                    py[p_idx] = yk + dy
                cost = 0.0
                if nets.size:
                    sel_x = px[mask]
                    sel_y = py[mask]
                    cost += float(np.sum((np.maximum.reduceat(sel_x, starts) - np.minimum.reduceat(sel_x, starts)) * nw))
                    cost += float(np.sum((np.maximum.reduceat(sel_y, starts) - np.minimum.reduceat(sel_y, starts)) * nw))
                cost += self.local_affinity(affinities=local)
                if best is None or cost < best - 1e-9:
                    best, best_r = cost, int(r)
            if best_r != orig_r:
                changed += 1
            self.r[k] = best_r
            if p_idx.size:
                dx, dy = _rot(lx_k, ly_k, np.full(p_idx.size, best_r, dtype=np.int8))
                px[p_idx] = xk + dx
                py[p_idx] = yk + dy
        return changed

    # ------------------------------------------------------------ optimiser
    def run(self, max_iters: int = MAX_ITERS) -> S3Result:
        mov = self.movable
        if mov.size == 0:
            return S3Result(self._poses(), 0, 0.0, 0.0)
        cx = self.gx0 + self.mx * self.bw / 2
        cy = self.gy0 + self.my * self.bw / 2
        golden = math.pi * (3 - math.sqrt(5))
        for n, k in enumerate(mov):  # deterministic spiral start around the board centre
            rad = 0.5 * self.bw * math.sqrt(n + 1)
            self.x[k] = cx + rad * math.cos(n * golden)
            self.y[k] = cy + rad * math.sin(n * golden)
        vx = np.zeros(self.n)
        vy = np.zeros(self.n)
        lam = None
        gamma = 8 * self.bw
        overflow = 1.0
        wl = 0.0
        it = 0
        for it in range(1, max_iters + 1):
            wl, wgx, wgy = self.wirelength(gamma)
            _e, dgx, dgy, overflow = self.density()
            if lam is None:
                lam = (np.abs(wgx[mov]).sum() + np.abs(wgy[mov]).sum()) / max(
                    np.abs(dgx[mov]).sum() + np.abs(dgy[mov]).sum(), 1e-12)
            gx = wgx + lam * dgx
            gy = wgy + lam * dgy
            norm = np.sqrt(np.mean(gx[mov] ** 2 + gy[mov] ** 2)) or 1.0
            step = self.bw * (0.6 if it < 300 else 0.3)
            vx[mov] = 0.9 * vx[mov] - step * gx[mov] / norm
            vy[mov] = 0.9 * vy[mov] - step * gy[mov] / norm
            self.x[mov] += vx[mov]
            self.y[mov] += vy[mov]
            self._clamp()
            lam *= 1.03
            gamma = self.bw * max(0.5, 8.0 * min(overflow, 1.0))
            if it % ROTATE_EVERY == 0:
                self.choose_rotations(gamma)
            if overflow < STOP_OVERFLOW and it > 50:
                break
        self.choose_rotations(gamma)
        return S3Result(self._poses(), it, round(overflow, 4), round(wl, 3))

    def _clamp(self) -> None:
        mov = self.movable
        rects = self._rects(mov)
        x_max, y_max = self.gx0 + self.mx * self.bw, self.gy0 + self.my * self.bw
        self.x[mov] += np.clip(self.gx0 - rects[:, 0], 0, None) - np.clip(rects[:, 2] - x_max, 0, None)
        self.y[mov] += np.clip(self.gy0 - rects[:, 1], 0, None) - np.clip(rects[:, 3] - y_max, 0, None)

    def _poses(self) -> list[tuple[float, float, int]]:
        return [(float(self.x[k]), float(self.y[k]), int(self.r[k])) for k in range(self.n)]


def global_place(pb: PlaceProblem, max_iters: int = MAX_ITERS) -> S3Result:
    return Analytical(pb).run(max_iters)

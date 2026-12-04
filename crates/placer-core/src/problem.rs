// SPDX-License-Identifier: MIT
//! Placement state with O(1) incremental cost across HPWL, MST crossings,
//! repulsion, regularity, pad polarity, signal/power chains, matched pairs,
//! IC escape front zones, GND via-gap pockets, and floorplan/split-plane domains.
//!
//! Legality (rectangle inside the outline, no same-side overlap with the
//! configured gap) is a hard predicate, not a cost term: the annealer and the
//! legalizer only ever keep legal states.  Courtyards are represented by their
//! local bounding boxes, which contain the real polygons, so a state legal here
//! is legal for the exact Python check too.

use crate::geom::{Outline, Rect, dist_outside_rings, placed_rect, rot90, segments_cross};

#[derive(Clone, Debug)]
pub struct Part {
    pub local: Rect,
    pub outline_local: Rect,
    pub obstacle_local: Rect,
    pub opp_local: Option<Rect>,
    pub sub_rects: Vec<Rect>,
    pub cavity_eligible: bool,
    pub side: u8,
    pub fixed: bool,
    pub can_rotate: bool,
    pub x: f64,
    pub y: f64,
    pub r: u8,
}

#[derive(Clone, Copy, Debug)]
pub struct Pin {
    pub part: usize,
    pub lx: f64,
    pub ly: f64,
}

#[derive(Clone, Debug)]
pub struct Net {
    pub pins: Vec<usize>,
    pub weight: f64,
    pub crossing: bool,
    pub nearest: bool,
}

type Seg = ((f64, f64), (f64, f64));

/// Uniform grid of MST edges for crossing queries.
#[derive(Clone, Debug)]
struct EdgeIndex {
    x0: f64,
    y0: f64,
    cell: f64,
    nx: usize,
    ny: usize,
    cells: Vec<Vec<u32>>,
    edges: Vec<(Seg, u32)>, // (segment, net); net == u32::MAX marks a free slot
    free: Vec<u32>,
    net_edges: Vec<Vec<u32>>,
    stamp: Vec<u32>,
    epoch: u32,
    skip_stamp: Vec<u32>,
    skip_epoch: u32,
    trace_cells: bool,
}

#[derive(Clone, Copy)]
struct EdgeGrid {
    x0: f64,
    y0: f64,
    cell: f64,
    nx: usize,
    ny: usize,
    trace_cells: bool,
}

impl EdgeGrid {
    fn index(self, value: f64, origin: f64, count: usize) -> usize {
        (((value - origin) / self.cell).floor().max(0.0) as usize).min(count - 1)
    }

    /// Visit the columns touched by the segment in each row. Boundary cells
    /// extend beyond the grid because the index clamps out-of-board poses.
    fn rows(self, (a, b): Seg) -> impl Iterator<Item = (usize, usize, usize)> {
        let ((ax, ay), (bx, by)) = if a.1 <= b.1 { (a, b) } else { (b, a) };
        let dy = by - ay;
        let dx = bx - ax;
        let eps = if self.trace_cells {
            let scale = ax.abs().max(ay.abs()).max(bx.abs()).max(by.abs());
            self.cell * 1e-9 + 8.0 * f64::EPSILON * scale
        } else {
            0.0
        };
        let j0 = self.index(ay - eps, self.y0, self.ny);
        let j1 = self.index(by + eps, self.y0, self.ny);
        let min_col = self.index(ax.min(bx), self.x0, self.nx);
        let max_col = self.index(ax.max(bx), self.x0, self.nx);
        (j0..=j1).map(move |j| {
            if !self.trace_cells {
                return (j, min_col, max_col);
            }
            let lower = self.y0 + j as f64 * self.cell;
            let start = if j == 0 || dy == 0.0 {
                0.0
            } else {
                ((lower - eps - ay) / dy).clamp(0.0, 1.0)
            };
            let end = if j == self.ny - 1 || dy == 0.0 {
                1.0
            } else {
                ((lower + self.cell + eps - ay) / dy).clamp(0.0, 1.0)
            };
            let x1 = ax + start * dx;
            let x2 = ax + end * dx;
            (
                j,
                self.index(x1.min(x2) - eps, self.x0, self.nx),
                self.index(x1.max(x2) + eps, self.x0, self.nx),
            )
        })
    }
}

impl EdgeIndex {
    fn new(bounds: Rect, cell: f64, nets: usize, trace_cells: bool) -> Self {
        let nx = (((bounds.x1 - bounds.x0) / cell).ceil() as usize).max(1);
        let ny = (((bounds.y1 - bounds.y0) / cell).ceil() as usize).max(1);
        EdgeIndex {
            x0: bounds.x0,
            y0: bounds.y0,
            cell,
            nx,
            ny,
            cells: vec![Vec::new(); nx * ny],
            edges: Vec::new(),
            free: Vec::new(),
            net_edges: vec![Vec::new(); nets],
            stamp: Vec::new(),
            epoch: 0,
            skip_stamp: vec![0; nets],
            skip_epoch: 0,
            trace_cells,
        }
    }

    fn grid(&self) -> EdgeGrid {
        EdgeGrid {
            x0: self.x0,
            y0: self.y0,
            cell: self.cell,
            nx: self.nx,
            ny: self.ny,
            trace_cells: self.trace_cells,
        }
    }

    fn insert(&mut self, s: Seg, net: u32) {
        let id = match self.free.pop() {
            Some(id) => {
                self.edges[id as usize] = (s, net);
                id
            }
            None => {
                self.edges.push((s, net));
                self.stamp.push(0);
                (self.edges.len() - 1) as u32
            }
        };
        for (j, i0, i1) in self.grid().rows(s) {
            for i in i0..=i1 {
                self.cells[j * self.nx + i].push(id);
            }
        }
        self.net_edges[net as usize].push(id);
    }

    fn remove_net(&mut self, net: usize) {
        let ids = std::mem::take(&mut self.net_edges[net]);
        for id in ids {
            let s = self.edges[id as usize].0;
            for (j, i0, i1) in self.grid().rows(s) {
                for i in i0..=i1 {
                    let cell = &mut self.cells[j * self.nx + i];
                    if let Some(k) = cell.iter().position(|&e| e == id) {
                        cell.swap_remove(k);
                    }
                }
            }
            self.edges[id as usize].1 = u32::MAX;
            self.free.push(id);
        }
    }

    /// Crossings between `segs` (of nets in `skip`) and indexed edges of nets not in `skip`.
    fn crossings_against(&mut self, segs: &[(Seg, u32)], skip: &[usize]) -> usize {
        self.skip_epoch = self.skip_epoch.wrapping_add(1);
        if self.skip_epoch == 0 {
            self.skip_stamp.fill(0);
            self.skip_epoch = 1;
        }
        for &sn in skip {
            if sn < self.skip_stamp.len() {
                self.skip_stamp[sn] = self.skip_epoch;
            }
        }
        let skip_ep = self.skip_epoch;
        let mut count = 0;
        for (s, net) in segs {
            self.epoch = self.epoch.wrapping_add(1);
            if self.epoch == 0 {
                self.stamp.fill(0);
                self.epoch = 1;
            }
            for (j, i0, i1) in self.grid().rows(*s) {
                for i in i0..=i1 {
                    for &id in &self.cells[j * self.nx + i] {
                        if self.stamp[id as usize] == self.epoch {
                            continue;
                        }
                        self.stamp[id as usize] = self.epoch;
                        let (f, fnet) = self.edges[id as usize];
                        if fnet == *net || self.skip_stamp[fnet as usize] == skip_ep {
                            continue;
                        }
                        if segments_cross(s.0, s.1, f.0, f.1) {
                            count += 1;
                        }
                    }
                }
            }
        }
        count
    }
}

fn crossings_within(segs: &[(Seg, u32)]) -> usize {
    let mut c = 0;
    for i in 0..segs.len() {
        for j in i + 1..segs.len() {
            if segs[i].1 != segs[j].1
                && segments_cross(segs[i].0.0, segs[i].0.1, segs[j].0.0, segs[j].0.1)
            {
                c += 1;
            }
        }
    }
    c
}

/// Uniform grid of parts per side for overlap queries.
#[derive(Clone, Debug)]
struct PartIndex {
    x0: f64,
    y0: f64,
    cell: f64,
    nx: usize,
    ny: usize,
    cells: [Vec<Vec<u32>>; 2],
}

impl PartIndex {
    fn new(bounds: Rect, cell: f64) -> Self {
        let nx = (((bounds.x1 - bounds.x0) / cell).ceil() as usize).max(1);
        let ny = (((bounds.y1 - bounds.y0) / cell).ceil() as usize).max(1);
        PartIndex {
            x0: bounds.x0,
            y0: bounds.y0,
            cell,
            nx,
            ny,
            cells: [vec![Vec::new(); nx * ny], vec![Vec::new(); nx * ny]],
        }
    }

    fn span(&self, r: &Rect) -> (usize, usize, usize, usize) {
        let c =
            |v: f64, o: f64, n: usize| (((v - o) / self.cell).floor().max(0.0) as usize).min(n - 1);
        (
            c(r.x0, self.x0, self.nx),
            c(r.x1, self.x0, self.nx),
            c(r.y0, self.y0, self.ny),
            c(r.y1, self.y0, self.ny),
        )
    }

    fn insert(&mut self, side: u8, r: &Rect, id: u32) {
        let (i0, i1, j0, j1) = self.span(r);
        for j in j0..=j1 {
            for i in i0..=i1 {
                self.cells[side as usize][j * self.nx + i].push(id);
            }
        }
    }

    fn remove(&mut self, side: u8, r: &Rect, id: u32) {
        let (i0, i1, j0, j1) = self.span(r);
        for j in j0..=j1 {
            for i in i0..=i1 {
                let cell = &mut self.cells[side as usize][j * self.nx + i];
                if let Some(k) = cell.iter().position(|&e| e == id) {
                    cell.swap_remove(k);
                }
            }
        }
    }

    fn candidates(&self, side: u8, r: &Rect, out: &mut Vec<u32>) {
        out.clear();
        self.candidates_append(side, r, out);
    }

    fn candidates_append(&self, side: u8, r: &Rect, out: &mut Vec<u32>) {
        let (i0, i1, j0, j1) = self.span(r);
        for j in j0..=j1 {
            for i in i0..=i1 {
                out.extend_from_slice(&self.cells[side as usize][j * self.nx + i]);
            }
        }
        // Legality stops at the first overlap; duplicate IDs do not affect the result.
    }
}

pub const MAX_CROSSING_PINS: usize = 16;

/// Pin-facing polarity term for a 2-pin decap/ESD/shunt passive serving IC/connector pin(s).
#[derive(Clone, Debug)]
pub struct PolarityTerm {
    pub part: usize,
    pub sig_pin: usize,
    pub gnd_pin: usize,
    /// Candidate target pins with outward IC-edge unit normal `(target_pin_idx, nx, ny)`.
    pub targets: Vec<(usize, f64, f64)>,
    pub weight: f64,
}

/// Ordered monotonic signal/power/RF chain `[p0, p1, ..., pk-1]` (len >= 3).
#[derive(Clone, Debug)]
pub struct ChainTerm {
    pub parts: Vec<usize>,
    /// Optional per-hop `(exit_pin_of_parts[k], entry_pin_of_parts[k+1])` for 2-pad series twist detection.
    pub hop_pins: Vec<(usize, usize)>,
    pub weight: f64,
    pub rf_inline: bool,
}

/// Symmetric matched pair (e.g. diff-pair AC coupling caps, crystal load caps, P/N terminations).
#[derive(Clone, Debug)]
pub struct MatchedPairTerm {
    pub part_a: usize,
    pub part_b: usize,
    pub anchor: Option<usize>,
    pub weight: f64,
    pub max_sep_mm: f64,
}

/// One IC perimeter pin's fanout corridor in IC-local coordinates.
#[derive(Clone, Debug)]
pub struct FrontZone {
    pub ic_part: usize,
    pub side: u8,
    pub local_rect: Rect,
    pub world_rect: Rect,
    /// Sorted part indices connected to this pin (allowed in the corridor).
    pub exempt_parts: Vec<usize>,
    pub weight: f64,
}

/// Grouped IC fanout corridors for 2-ns AABB rejection when non-adjacent passives move.
#[derive(Clone, Debug)]
struct IcFrontGroup {
    ic_part: usize,
    side: u8,
    world_bbox: Rect,
    zone_indices: Vec<usize>,
}

/// Fast PartIndex probe verifying a legal GND via landing site outward (1-site) or
/// across a 3-site pocket (`0 deg`, `+90 deg`, `-90 deg`) from a decap/ESD GND pad.
#[derive(Clone, Debug)]
pub struct ViaGapTerm {
    pub part: usize,
    pub gnd_pin: usize,
    pub sig_pin: usize,
    pub via_radius: f64,
    pub probe_offset: f64,
    pub weight: f64,
    pub probe_count: u8,
    pub probe_rects: [Rect; 3],
    pub probe_rect: Rect,
    pub cached_cost: f64,
}

/// Polygonal split-plane reference-domain keep-in term (e.g. AGND / DGND / PGND on In1.Cu).
///
/// Penalizes Euclidean distance outside the union of `rings` for the part center (when
/// `include_center` is true) and/or specific domain pins (`target_pins`), smoothly keeping
/// single-domain parts inside their ground polygon and straddling multi-ground bridges
/// (net ties, optocouplers) cleanly across the exact seam with the right orientation.
#[derive(Clone, Debug)]
pub struct DomainTerm {
    pub part: usize,
    pub rings: Vec<Vec<(f64, f64)>>,
    pub target_pins: Vec<usize>,
    pub include_center: bool,
    pub weight: f64,
    pub hard: bool,
}

#[derive(Clone, Debug)]
pub struct Problem {
    pub parts: Vec<Part>,
    pub pins: Vec<Pin>,
    pub nets: Vec<Net>,
    pub outline: Outline,
    pub gap: f64,
    pub w_hpwl: f64,
    pub w_cross: f64,
    pub part_nets: Vec<Vec<usize>>,
    part_cross_nets: Vec<Vec<usize>>,
    pub clusters: Vec<Vec<usize>>,
    pub repulsions: Vec<(usize, usize, f64, f64)>, // (part_a, part_b, min_dist_mm, weight)
    part_repulsions: Vec<Vec<usize>>,
    repulsion_cost: f64,
    pub reg_groups: Vec<u16>,
    pub reg_members: Vec<Vec<usize>>,
    pub reg_axis_exempt: Vec<bool>,
    pub w_reg: f64,
    reg_axis_counts: [usize; 2],
    reg_cost: f64,
    pub polarity_terms: Vec<PolarityTerm>,
    part_polarities: Vec<Vec<usize>>,
    polarity_cost: f64,
    pub chain_terms: Vec<ChainTerm>,
    part_chains: Vec<Vec<usize>>,
    chain_cost: f64,
    pub matched_pairs: Vec<MatchedPairTerm>,
    part_matched_pairs: Vec<Vec<usize>>,
    pair_cost: f64,
    pub front_zones: Vec<FrontZone>,
    front_groups: Vec<IcFrontGroup>,
    ic_front_group: Vec<Option<usize>>,
    pub is_front_blocker: Vec<bool>,
    pub front_ic_mutual_scale: f64,
    front_cost: f64,
    pub via_gap_terms: Vec<ViaGapTerm>,
    pub via_gap_3site: bool,
    part_via_gap: Vec<Option<usize>>,
    via_gap_cost: f64,
    pub domain_terms: Vec<DomainTerm>,
    part_domains: Vec<Vec<usize>>,
    domain_cost: f64,
    pub side_obstacles: [Vec<Rect>; 2],
    pub opp_side_obstacles: [Vec<Rect>; 2],
    pub part_heights: Vec<f64>,
    pub height_zones: [Vec<(Rect, f64)>; 2],
    pub placed: Vec<bool>, // parts present in the overlap index (all, except during legalization)
    bounds: Rect,
    index: PartIndex,
    edges: EdgeIndex,
    net_hpwl: Vec<f64>,
    hpwl_total: f64,
    crossings: usize,
    scratch: Vec<u32>,
    new_edges_scratch: Vec<(Seg, u32)>,
}

impl Problem {
    pub fn new(
        parts: Vec<Part>,
        pins: Vec<Pin>,
        nets: Vec<Net>,
        outline: Outline,
        gap: f64,
        w_hpwl: f64,
        w_cross: f64,
    ) -> Self {
        let mut bounds = Rect {
            x0: f64::INFINITY,
            y0: f64::INFINITY,
            x1: f64::NEG_INFINITY,
            y1: f64::NEG_INFINITY,
        };
        for ring in &outline.outers {
            for &(x, y) in ring {
                bounds.x0 = bounds.x0.min(x);
                bounds.y0 = bounds.y0.min(y);
                bounds.x1 = bounds.x1.max(x);
                bounds.y1 = bounds.y1.max(y);
            }
        }
        for p in &parts {
            let r = placed_rect(&p.local, p.x, p.y, p.r);
            bounds.x0 = bounds.x0.min(r.x0);
            bounds.y0 = bounds.y0.min(r.y0);
            bounds.x1 = bounds.x1.max(r.x1);
            bounds.y1 = bounds.y1.max(r.y1);
        }
        let bounds = bounds.expand(5.0);
        let mut part_nets = vec![Vec::new(); parts.len()];
        for (n, net) in nets.iter().enumerate() {
            for &pin in &net.pins {
                let p = pins[pin].part;
                if !part_nets[p].contains(&n) {
                    part_nets[p].push(n);
                }
            }
        }
        let part_cross_nets: Vec<Vec<usize>> = part_nets
            .iter()
            .map(|pns| {
                pns.iter()
                    .copied()
                    .filter(|&n| {
                        nets[n].crossing
                            && nets[n].pins.len() >= 2
                            && nets[n].pins.len() <= MAX_CROSSING_PINS
                    })
                    .collect()
            })
            .collect();
        let mut dims: Vec<f64> = parts
            .iter()
            .map(|p| (p.local.x1 - p.local.x0).max(p.local.y1 - p.local.y0))
            .collect();
        dims.sort_by(|a, b| a.partial_cmp(b).unwrap());
        let cell = dims
            .get(dims.len() / 2)
            .copied()
            .unwrap_or(2.0)
            .clamp(1.0, 10.0)
            * 2.0;
        let n_nets = nets.len();
        let n_parts = parts.len();
        // On sparse boards, cheap rectangular ranges outperform row clipping.
        let edge_budget: usize = nets
            .iter()
            .filter(|n| n.crossing && (2..=MAX_CROSSING_PINS).contains(&n.pins.len()))
            .map(|n| n.pins.len() - 1)
            .sum();
        let trace_cells = edge_budget >= 128;
        let mut pb = Problem {
            parts,
            pins,
            nets,
            outline,
            gap,
            w_hpwl,
            w_cross,
            part_nets,
            part_cross_nets,
            clusters: Vec::new(),
            repulsions: Vec::new(),
            part_repulsions: vec![Vec::new(); n_parts],
            repulsion_cost: 0.0,
            reg_groups: vec![0; n_parts],
            reg_members: Vec::new(),
            reg_axis_exempt: vec![false; n_parts],
            w_reg: 0.0,
            reg_axis_counts: [0, 0],
            reg_cost: 0.0,
            polarity_terms: Vec::new(),
            part_polarities: vec![Vec::new(); n_parts],
            polarity_cost: 0.0,
            chain_terms: Vec::new(),
            part_chains: vec![Vec::new(); n_parts],
            chain_cost: 0.0,
            matched_pairs: Vec::new(),
            part_matched_pairs: vec![Vec::new(); n_parts],
            pair_cost: 0.0,
            front_zones: Vec::new(),
            front_groups: Vec::new(),
            ic_front_group: vec![None; n_parts],
            is_front_blocker: vec![false; n_parts],
            front_ic_mutual_scale: 1.0,
            front_cost: 0.0,
            via_gap_terms: Vec::new(),
            via_gap_3site: false,
            part_via_gap: vec![None; n_parts],
            via_gap_cost: 0.0,
            domain_terms: Vec::new(),
            part_domains: vec![Vec::new(); n_parts],
            domain_cost: 0.0,
            side_obstacles: [Vec::new(), Vec::new()],
            opp_side_obstacles: [Vec::new(), Vec::new()],
            part_heights: vec![0.0; n_parts],
            height_zones: [Vec::new(), Vec::new()],
            placed: vec![true; n_parts],
            bounds,
            index: PartIndex::new(bounds, cell),
            edges: EdgeIndex::new(bounds, edge_cell(&bounds), n_nets, trace_cells),
            net_hpwl: vec![0.0; n_nets],
            hpwl_total: 0.0,
            crossings: 0,
            scratch: Vec::new(),
            new_edges_scratch: Vec::new(),
        };
        pb.rebuild();
        pb
    }

    pub fn outline_bounds(&self) -> Rect {
        self.bounds
    }

    #[inline]
    fn index_insert_part(&mut self, i: usize, r: &Rect) {
        let side = self.parts[i].side;
        self.index.insert(side, r, i as u32);
        if let Some(opp) = self.parts[i].opp_local {
            let opp_r = placed_rect(&opp, self.parts[i].x, self.parts[i].y, self.parts[i].r)
                .expand(self.gap / 2.0);
            self.index.insert(1 - side, &opp_r, i as u32);
        }
    }

    #[inline]
    fn index_remove_part(&mut self, i: usize, r: &Rect) {
        let side = self.parts[i].side;
        self.index.remove(side, r, i as u32);
        if let Some(opp) = self.parts[i].opp_local {
            let opp_r = placed_rect(&opp, self.parts[i].x, self.parts[i].y, self.parts[i].r)
                .expand(self.gap / 2.0);
            self.index.remove(1 - side, &opp_r, i as u32);
        }
    }

    #[inline]
    fn hits_side_obstacle(&self, side: u8, r: &Rect) -> bool {
        self.side_obstacles[side as usize]
            .iter()
            .any(|obs| r.overlap(obs) > 1e-9)
    }

    #[inline]
    fn hits_opp_side_obstacle(&self, side: u8, r: &Rect) -> bool {
        self.opp_side_obstacles[side as usize]
            .iter()
            .any(|obs| r.overlap(obs) > 1e-9)
    }

    #[inline]
    fn hits_height_zone(&self, i: usize, side: u8, r: &Rect) -> bool {
        let zones = &self.height_zones[side as usize];
        if zones.is_empty() {
            return false;
        }
        let h = self.part_heights[i];
        if h <= 0.0 {
            return false;
        }
        zones
            .iter()
            .any(|(zr, max_h)| h > *max_h + 1e-9 && r.overlap(zr) > 1e-9)
    }

    pub fn set_height_zones(&mut self, part_heights: Vec<f64>, zones: Vec<(Rect, u8, f64)>) {
        self.part_heights = vec![0.0; self.parts.len()];
        for (i, h) in part_heights.into_iter().enumerate() {
            if i < self.part_heights.len() && h.is_finite() && h > 0.0 {
                self.part_heights[i] = h;
            }
        }
        self.height_zones = [Vec::new(), Vec::new()];
        for (rect, side, max_h) in zones {
            if !max_h.is_finite() || max_h < 0.0 {
                continue;
            }
            if side == 0 || side == 2 {
                self.height_zones[0].push((rect, max_h));
            }
            if side == 1 || side == 2 {
                self.height_zones[1].push((rect, max_h));
            }
        }
    }

    pub fn set_side_obstacles(&mut self, obstacles: Vec<(Rect, u8)>) {
        self.side_obstacles = [Vec::new(), Vec::new()];
        self.opp_side_obstacles = [Vec::new(), Vec::new()];
        for (rect, side) in obstacles {
            if side < 2 {
                self.side_obstacles[side as usize].push(rect);
            } else if side < 4 {
                let s = (side - 2) as usize;
                self.side_obstacles[s].push(rect);
                self.opp_side_obstacles[s].push(rect);
            }
        }
    }

    /// Recompute every cached quantity from the part poses.
    pub fn rebuild(&mut self) {
        self.index = PartIndex::new(self.bounds, self.index.cell);
        for i in 0..self.parts.len() {
            if self.placed[i] {
                let r = self.rect(i);
                self.index_insert_part(i, &r);
            }
        }
        self.hpwl_total = 0.0;
        for n in 0..self.nets.len() {
            self.net_hpwl[n] = self.compute_net_hpwl(n);
            self.hpwl_total += self.nets[n].weight * self.net_hpwl[n];
        }
        let nets = self.nets.len();
        self.edges = EdgeIndex::new(self.bounds, self.edges.cell, nets, self.edges.trace_cells);
        let mut all = Vec::new();
        for n in 0..nets {
            if self.crossing_net(n) {
                for s in self.mst(n) {
                    self.edges.insert(s, n as u32);
                    all.push((s, n as u32));
                }
            }
        }
        // each crossing seen from both edges: count against the index, then halve
        let skip: Vec<usize> = Vec::new();
        self.crossings = self.edges.crossings_against(&all, &skip) / 2;
        self.repulsion_cost = self.recompute_repulsion();
        self.recompute_regularity();
        self.polarity_cost = self.recompute_polarity();
        self.chain_cost = self.recompute_chains();
        self.pair_cost = self.recompute_matched_pairs();
        self.recompute_fronts();
        self.recompute_via_gaps();
        self.domain_cost = self.recompute_domains();
    }

    pub fn set_clusters(&mut self, clusters: Vec<Vec<usize>>) {
        self.clusters = clusters;
    }

    pub fn set_regularity(&mut self, groups: Vec<u16>, w_reg: f64) {
        let n = self.parts.len();
        self.reg_groups = vec![0; n];
        let mut max_g = 0usize;
        for (i, &g) in groups.iter().take(n).enumerate() {
            self.reg_groups[i] = g;
            max_g = max_g.max(g as usize);
        }
        self.reg_members = vec![Vec::new(); max_g + 1];
        for (i, &g) in self.reg_groups.iter().enumerate() {
            if g > 0 {
                self.reg_members[g as usize].push(i);
            }
        }
        self.w_reg = if w_reg.is_finite() && w_reg > 0.0 { w_reg } else { 0.0 };
        self.recompute_regularity();
    }

    #[inline]
    fn group_align_penalty(&self, g: usize) -> f64 {
        let members = match self.reg_members.get(g) {
            Some(m) if m.len() >= 2 => m,
            _ => return 0.0,
        };
        const ALIGN_TOL: f64 = 0.045;
        const FUNNEL_MAX: f64 = 1.60;
        const INV_SPAN: f64 = 1.0 / (FUNNEL_MAX - ALIGN_TOL);
        const RAD2: f64 = 100.0; // 10.0 mm bank alignment radius (covers 0805/1206/THT banks)
        const COH_RAD2: f64 = 64.0; // 8.0 mm local neighbor orientation coherence radius
        const COLINEAR_TOL: f64 = 0.45;
        const W_LOCAL_AXIS: f64 = 0.35;
        let mut pen = 0.0;
        for &a in members {
            let ax = self.parts[a].x;
            let ay = self.parts[a].y;
            let a_axis = self.parts[a].r & 1;
            let mut best = 1.0_f64;
            let mut coh_diff = 0.0_f64;
            let mut coh_total = 0.0_f64;
            for &b in members {
                if a == b {
                    continue;
                }
                let dx = (self.parts[b].x - ax).abs();
                let dy = (self.parts[b].y - ay).abs();
                let d2 = dx * dx + dy * dy;
                if d2 <= RAD2 {
                    let da = dx.min(dy);
                    if da <= ALIGN_TOL {
                        best = 0.0;
                    } else if da < FUNNEL_MAX {
                        let s = (da - ALIGN_TOL) * INV_SPAN;
                        if s < best {
                            best = s;
                        }
                    }
                    if d2 <= COH_RAD2 {
                        let w = if da <= COLINEAR_TOL { 2.0 } else { 1.0 };
                        coh_total += w;
                        if (self.parts[b].r & 1) != a_axis {
                            coh_diff += w;
                        }
                    }
                }
            }
            pen += best;
            if coh_total > 0.0 {
                pen += W_LOCAL_AXIS * (coh_diff / coh_total);
            }
        }
        pen
    }

    #[inline]
    fn axis_penalty(&self) -> f64 {
        0.85 * self.reg_axis_counts[0].min(self.reg_axis_counts[1]) as f64
    }

    fn recompute_regularity(&mut self) {
        self.reg_axis_counts = [0, 0];
        if self.w_reg <= 0.0 {
            self.reg_cost = 0.0;
            return;
        }
        for (i, &g) in self.reg_groups.iter().enumerate() {
            if g > 0 && !self.reg_axis_exempt[i] {
                self.reg_axis_counts[(self.parts[i].r & 1) as usize] += 1;
            }
        }
        let mut total_align = 0.0;
        for g in 1..self.reg_members.len() {
            total_align += self.group_align_penalty(g);
        }
        self.reg_cost = self.w_reg * (total_align + self.axis_penalty());
    }

    pub fn regularity_cost(&self) -> f64 {
        self.reg_cost
    }

    pub fn set_reg_axis_exempt(&mut self, exempt: Vec<bool>) {
        let n = self.parts.len();
        self.reg_axis_exempt = vec![false; n];
        for (i, &v) in exempt.iter().take(n).enumerate() {
            self.reg_axis_exempt[i] = v;
        }
        self.recompute_regularity();
    }

    // --------------------------------------------------- precision terms (Phase 1A)
    pub fn set_polarity_terms(&mut self, terms: Vec<PolarityTerm>) {
        let n = self.parts.len();
        self.part_polarities = vec![Vec::new(); n];
        let mut valid = Vec::with_capacity(terms.len());
        for t in terms {
            if t.part >= n
                || t.sig_pin >= self.pins.len()
                || t.gnd_pin >= self.pins.len()
                || t.targets.is_empty()
                || !t.weight.is_finite()
                || t.weight <= 0.0
            {
                continue;
            }
            let tid = valid.len();
            self.part_polarities[t.part].push(tid);
            self.reg_axis_exempt[t.part] = true;
            for &(tpin, _, _) in &t.targets {
                if tpin < self.pins.len() {
                    let tp = self.pins[tpin].part;
                    if !self.part_polarities[tp].contains(&tid) {
                        self.part_polarities[tp].push(tid);
                    }
                }
            }
            valid.push(t);
        }
        self.polarity_terms = valid;
        self.polarity_cost = self.recompute_polarity();
        self.recompute_regularity();
    }

    #[inline]
    fn polarity_term_cost(&self, tid: usize) -> f64 {
        let t = &self.polarity_terms[tid];
        let (sx, sy) = self.pin_xy(t.sig_pin);
        let (gx, gy) = self.pin_xy(t.gnd_pin);
        let mx = 0.5 * (sx + gx);
        let my = 0.5 * (sy + gy);
        let mut best_d2 = f64::INFINITY;
        let mut best_target = (0.0_f64, 0.0_f64, 0.0_f64, 0.0_f64);
        for &(tpin, lnx, lny) in &t.targets {
            if tpin >= self.pins.len() {
                continue;
            }
            let (tx, ty) = self.pin_xy(tpin);
            let d2 = (mx - tx) * (mx - tx) + (my - ty) * (my - ty);
            if d2 < best_d2 {
                best_d2 = d2;
                let tr = self.parts[self.pins[tpin].part].r;
                let (wnx, wny) = rot90(lnx, lny, tr);
                best_target = (tx, ty, wnx, wny);
            }
        }
        if !best_d2.is_finite() {
            return 0.0;
        }
        let (tx, ty, wnx, wny) = best_target;
        let d_sig = (sx - tx).hypot(sy - ty);
        let d_gnd = (gx - tx).hypot(gy - ty);
        let mut pen = 0.0;
        if d_gnd + 0.05 < d_sig {
            // Hard step + linear ramp strongly disincentivizes backwards decap/ESD flips.
            pen += t.weight * (1.5 + (d_sig - d_gnd));
        }
        let vx = gx - sx;
        let vy = gy - sy;
        let vlen = vx.hypot(vy);
        let nlen = wnx.hypot(wny);
        if vlen > 1e-6 && nlen > 1e-6 {
            let cos_a = ((vx * wnx + vy * wny) / (vlen * nlen)).clamp(-1.0, 1.0);
            pen += 0.12 * t.weight * (1.0 - cos_a);
        }
        pen
    }

    fn recompute_polarity(&self) -> f64 {
        (0..self.polarity_terms.len())
            .map(|tid| self.polarity_term_cost(tid))
            .sum()
    }

    pub fn polarity_cost(&self) -> f64 {
        self.polarity_cost
    }

    pub fn set_chain_terms(&mut self, terms: Vec<ChainTerm>) {
        let n = self.parts.len();
        self.part_chains = vec![Vec::new(); n];
        let mut valid = Vec::with_capacity(terms.len());
        for c in terms {
            if c.parts.len() < 3
                || !c.weight.is_finite()
                || c.weight <= 0.0
                || c.parts.iter().any(|&p| p >= n)
            {
                continue;
            }
            let cid = valid.len();
            for (idx, &p) in c.parts.iter().enumerate() {
                if !self.part_chains[p].contains(&cid) {
                    self.part_chains[p].push(cid);
                }
                // Interior chain passives follow signal flow axis, not global board passive axis.
                if idx > 0 && idx + 1 < c.parts.len() {
                    self.reg_axis_exempt[p] = true;
                }
            }
            valid.push(c);
        }
        self.chain_terms = valid;
        self.chain_cost = self.recompute_chains();
        self.recompute_regularity();
    }

    fn chain_term_cost(&self, cid: usize) -> f64 {
        let c = &self.chain_terms[cid];
        let m = c.parts.len();
        if m < 3 {
            return 0.0;
        }
        let (ax, ay) = self.part_center(c.parts[0]);
        let (bx, by) = self.part_center(c.parts[m - 1]);
        let dx = bx - ax;
        let dy = by - ay;
        let span = dx.hypot(dy);
        let mut pen = 0.0;
        if span > 1e-3 {
            let ux = dx / span;
            let uy = dy / span;
            let perp_w = if c.rf_inline { 0.8 } else { 0.35 };
            let mut prev_proj = 0.0_f64;
            for k in 1..m {
                let (px, py) = self.part_center(c.parts[k]);
                let rx = px - ax;
                let ry = py - ay;
                let proj = rx * ux + ry * uy;
                if proj < prev_proj {
                    // Backtracking penalty in mm along the chain axis.
                    pen += 2.0 * c.weight * (prev_proj - proj);
                }
                if k + 1 < m {
                    let perp = (rx * (-uy) + ry * ux).abs();
                    pen += perp_w * c.weight * perp;
                }
                prev_proj = proj;
            }
        }
        // Optional 2-pad series twist penalty along consecutive hop pin pairs.
        if c.hop_pins.len() + 1 == m {
            for k in 1..(m - 1) {
                let (prev_exit, cur_entry) = c.hop_pins[k - 1];
                let (cur_exit, next_entry) = c.hop_pins[k];
                if prev_exit < self.pins.len()
                    && cur_entry < self.pins.len()
                    && cur_exit < self.pins.len()
                    && next_entry < self.pins.len()
                {
                    let pe = self.pin_xy(prev_exit);
                    let ce = self.pin_xy(cur_entry);
                    let cx = self.pin_xy(cur_exit);
                    let ne = self.pin_xy(next_entry);
                    let straight = (ce.0 - pe.0).hypot(ce.1 - pe.1) + (ne.0 - cx.0).hypot(ne.1 - cx.1);
                    let twisted = (cx.0 - pe.0).hypot(cx.1 - pe.1) + (ne.0 - ce.0).hypot(ne.1 - ce.1);
                    if twisted + 0.05 < straight {
                        pen += 1.5 * c.weight * (straight - twisted);
                    }
                }
            }
        }
        pen
    }

    fn recompute_chains(&self) -> f64 {
        (0..self.chain_terms.len())
            .map(|cid| self.chain_term_cost(cid))
            .sum()
    }

    pub fn chain_cost(&self) -> f64 {
        self.chain_cost
    }

    pub fn set_matched_pairs(&mut self, pairs: Vec<MatchedPairTerm>) {
        let n = self.parts.len();
        self.part_matched_pairs = vec![Vec::new(); n];
        let mut valid = Vec::with_capacity(pairs.len());
        for mp in pairs {
            if mp.part_a >= n
                || mp.part_b >= n
                || mp.part_a == mp.part_b
                || !mp.weight.is_finite()
                || mp.weight <= 0.0
            {
                continue;
            }
            if let Some(anc) = mp.anchor
                && anc >= n
            {
                continue;
            }
            let pid = valid.len();
            self.part_matched_pairs[mp.part_a].push(pid);
            self.part_matched_pairs[mp.part_b].push(pid);
            self.reg_axis_exempt[mp.part_a] = true;
            self.reg_axis_exempt[mp.part_b] = true;
            if let Some(anc) = mp.anchor
                && anc != mp.part_a
                && anc != mp.part_b
            {
                self.part_matched_pairs[anc].push(pid);
            }
            valid.push(mp);
        }
        self.matched_pairs = valid;
        self.pair_cost = self.recompute_matched_pairs();
        self.recompute_regularity();
    }

    #[inline]
    fn matched_pair_term_cost(&self, pid: usize) -> f64 {
        let mp = &self.matched_pairs[pid];
        let pa = &self.parts[mp.part_a];
        let pb = &self.parts[mp.part_b];
        let mut pen = 0.0;
        if (pa.r & 1) != (pb.r & 1) {
            pen += 1.2 * mp.weight;
        } else if pa.r != pb.r {
            pen += 0.4 * mp.weight;
        }
        let (ax, ay) = self.part_center(mp.part_a);
        let (bx, by) = self.part_center(mp.part_b);
        let d_ab = (ax - bx).hypot(ay - by);
        if d_ab > mp.max_sep_mm {
            pen += 0.6 * mp.weight * (d_ab - mp.max_sep_mm);
        }
        if let Some(anc) = mp.anchor {
            let (cx, cy) = self.part_center(anc);
            let da = (ax - cx).hypot(ay - cy);
            let db = (bx - cx).hypot(by - cy);
            pen += 0.8 * mp.weight * (da - db).abs();
        }
        pen
    }

    fn recompute_matched_pairs(&self) -> f64 {
        (0..self.matched_pairs.len())
            .map(|pid| self.matched_pair_term_cost(pid))
            .sum()
    }

    pub fn pair_cost(&self) -> f64 {
        self.pair_cost
    }

    pub fn set_front_zones(&mut self, zones: Vec<(usize, Rect, Vec<usize>, f64)>, blockers: Vec<bool>) {
        let n = self.parts.len();
        self.is_front_blocker = vec![false; n];
        for (i, &b) in blockers.iter().take(n).enumerate() {
            self.is_front_blocker[i] = b;
        }
        self.front_zones.clear();
        self.front_groups.clear();
        self.ic_front_group = vec![None; n];
        let mut by_ic: std::collections::BTreeMap<usize, Vec<usize>> = std::collections::BTreeMap::new();
        for (ic_part, local_rect, mut exempt_parts, weight) in zones {
            if ic_part >= n || !weight.is_finite() || weight <= 0.0 {
                continue;
            }
            exempt_parts.sort_unstable();
            exempt_parts.dedup();
            let ic = &self.parts[ic_part];
            let world_rect = placed_rect(&local_rect, ic.x, ic.y, ic.r);
            let zid = self.front_zones.len();
            self.front_zones.push(FrontZone {
                ic_part,
                side: ic.side,
                local_rect,
                world_rect,
                exempt_parts,
                weight,
            });
            by_ic.entry(ic_part).or_default().push(zid);
        }
        for (ic_part, zone_indices) in by_ic {
            let gid = self.front_groups.len();
            let side = self.parts[ic_part].side;
            let world_bbox = self.compute_front_group_bbox(&zone_indices);
            self.front_groups.push(IcFrontGroup {
                ic_part,
                side,
                world_bbox,
                zone_indices,
            });
            self.ic_front_group[ic_part] = Some(gid);
        }
        self.recompute_fronts();
    }

    fn compute_front_group_bbox(&self, zone_indices: &[usize]) -> Rect {
        let mut bbox = Rect {
            x0: f64::INFINITY,
            y0: f64::INFINITY,
            x1: f64::NEG_INFINITY,
            y1: f64::NEG_INFINITY,
        };
        for &zid in zone_indices {
            let r = &self.front_zones[zid].world_rect;
            bbox.x0 = bbox.x0.min(r.x0);
            bbox.y0 = bbox.y0.min(r.y0);
            bbox.x1 = bbox.x1.max(r.x1);
            bbox.y1 = bbox.y1.max(r.y1);
        }
        bbox
    }

    pub fn set_front_ic_mutual_scale(&mut self, scale: f64) {
        self.front_ic_mutual_scale = if scale.is_finite() && scale >= 0.0 {
            scale
        } else {
            1.0
        };
        self.recompute_fronts();
    }

    pub fn set_via_gap_3site(&mut self, enabled: bool) {
        self.via_gap_3site = enabled;
        let cnt = if enabled { 3u8 } else { 1u8 };
        for t in &mut self.via_gap_terms {
            t.probe_count = cnt;
        }
        self.recompute_via_gaps();
    }

    #[inline]
    fn front_blocker_cost_for_part(&self, part_idx: usize, part_rect: &Rect) -> f64 {
        if !self.is_front_blocker[part_idx] || !self.placed[part_idx] || self.front_groups.is_empty() {
            return 0.0;
        }
        let side = self.parts[part_idx].side;
        let scale = if self.ic_front_group[part_idx].is_some() {
            self.front_ic_mutual_scale
        } else {
            1.0
        };
        if scale <= 0.0 {
            return 0.0;
        }
        let mut pen = 0.0;
        for grp in &self.front_groups {
            if grp.side != side
                || grp.ic_part == part_idx
                || !self.placed[grp.ic_part]
                || part_rect.overlap(&grp.world_bbox) <= 1e-9
            {
                continue;
            }
            for &zid in &grp.zone_indices {
                let fz = &self.front_zones[zid];
                let ov = part_rect.overlap(&fz.world_rect);
                if ov > 1e-9 && fz.exempt_parts.binary_search(&part_idx).is_err() {
                    pen += fz.weight * ov * scale;
                }
            }
        }
        pen
    }

    fn front_group_cost(&mut self, gid: usize) -> f64 {
        let ic_part = self.front_groups[gid].ic_part;
        let side = self.front_groups[gid].side;
        let world_bbox = self.front_groups[gid].world_bbox;
        let mut cand = std::mem::take(&mut self.scratch);
        self.index.candidates(side, &world_bbox, &mut cand);
        cand.sort_unstable();
        cand.dedup();
        let mut pen = 0.0;
        for &j_u32 in &cand {
            let j = j_u32 as usize;
            if j == ic_part || !self.placed[j] || !self.is_front_blocker[j] || self.parts[j].side != side {
                continue;
            }
            let scale = if self.ic_front_group[j].is_some() {
                self.front_ic_mutual_scale
            } else {
                1.0
            };
            if scale <= 0.0 {
                continue;
            }
            let pj = &self.parts[j];
            let rj = placed_rect(&pj.local, pj.x, pj.y, pj.r);
            for &zid in &self.front_groups[gid].zone_indices {
                let fz = &self.front_zones[zid];
                let ov = rj.overlap(&fz.world_rect);
                if ov > 1e-9 && fz.exempt_parts.binary_search(&j).is_err() {
                    pen += fz.weight * ov * scale;
                }
            }
        }
        self.scratch = cand;
        pen
    }

    fn refresh_ic_front_group_rects(&mut self, gid: usize) {
        let ic_part = self.front_groups[gid].ic_part;
        let (ix, iy, ir) = (self.parts[ic_part].x, self.parts[ic_part].y, self.parts[ic_part].r);
        let zids = self.front_groups[gid].zone_indices.clone();
        for &zid in &zids {
            self.front_zones[zid].world_rect = placed_rect(&self.front_zones[zid].local_rect, ix, iy, ir);
        }
        self.front_groups[gid].world_bbox = self.compute_front_group_bbox(&zids);
    }

    fn recompute_fronts(&mut self) {
        if self.front_groups.is_empty() {
            self.front_cost = 0.0;
            return;
        }
        for gid in 0..self.front_groups.len() {
            self.refresh_ic_front_group_rects(gid);
        }
        let mut total = 0.0;
        for gid in 0..self.front_groups.len() {
            total += self.front_group_cost(gid);
        }
        self.front_cost = total;
    }

    pub fn front_cost(&self) -> f64 {
        self.front_cost
    }

    pub fn set_via_gap_terms(&mut self, terms: Vec<(usize, usize, usize, f64, f64, f64)>) {
        let n = self.parts.len();
        self.via_gap_terms.clear();
        self.part_via_gap = vec![None; n];
        for (part, gnd_pin, sig_pin, via_radius, probe_offset, weight) in terms {
            if part >= n
                || gnd_pin >= self.pins.len()
                || sig_pin >= self.pins.len()
                || self.part_via_gap[part].is_some()
                || !weight.is_finite()
                || weight <= 0.0
            {
                continue;
            }
            let tid = self.via_gap_terms.len();
            let zero = Rect { x0: 0.0, y0: 0.0, x1: 0.0, y1: 0.0 };
            self.via_gap_terms.push(ViaGapTerm {
                part,
                gnd_pin,
                sig_pin,
                via_radius: via_radius.max(0.15),
                probe_offset: probe_offset.max(0.25),
                weight,
                probe_count: if self.via_gap_3site { 3 } else { 1 },
                probe_rects: [zero; 3],
                probe_rect: zero,
                cached_cost: 0.0,
            });
            self.part_via_gap[part] = Some(tid);
        }
        self.recompute_via_gaps();
    }

    #[inline]
    fn compute_via_probe_rects(&self, tid: usize) -> (Rect, [Rect; 3]) {
        let t = &self.via_gap_terms[tid];
        let (gx, gy) = self.pin_xy(t.gnd_pin);
        let (sx, sy) = self.pin_xy(t.sig_pin);
        let vx = gx - sx;
        let vy = gy - sy;
        let vlen = vx.hypot(vy);
        let (ux, uy) = if vlen > 1e-6 {
            (vx / vlen, vy / vlen)
        } else {
            (1.0, 0.0)
        };
        let off = t.probe_offset;
        let r = t.via_radius;
        let mk = |cx: f64, cy: f64| Rect {
            x0: cx - r,
            y0: cy - r,
            x1: cx + r,
            y1: cy + r,
        };
        let r0 = mk(gx + ux * off, gy + uy * off);
        if t.probe_count <= 1 {
            return (r0, [r0, r0, r0]);
        }
        let r1 = mk(gx - uy * off, gy + ux * off);
        let r2 = mk(gx + uy * off, gy - ux * off);
        let bbox = Rect {
            x0: r0.x0.min(r1.x0).min(r2.x0),
            y0: r0.y0.min(r1.y0).min(r2.y0),
            x1: r0.x1.max(r1.x1).max(r2.x1),
            y1: r0.y1.max(r1.y1).max(r2.y1),
        };
        (bbox, [r0, r1, r2])
    }

    #[inline]
    fn via_site_blocked(&self, part: usize, side: u8, probe: &Rect, cand: &[u32]) -> bool {
        if !self.outline.contains_rect(probe) {
            return true;
        }
        if self.hits_side_obstacle(side, probe) || self.hits_opp_side_obstacle(1 - side, probe) {
            return true;
        }
        for &j_u32 in cand {
            let j = j_u32 as usize;
            if j == part || !self.placed[j] {
                continue;
            }
            let pj = &self.parts[j];
            let rj = placed_rect(&pj.local, pj.x, pj.y, pj.r);
            if pj.side == side {
                if probe.overlap(&rj) > 1e-9 {
                    return true;
                }
            } else if let Some(opp) = pj.opp_local {
                let ro = placed_rect(&opp, pj.x, pj.y, pj.r);
                if probe.overlap(&ro) > 1e-9 {
                    return true;
                }
            }
        }
        false
    }

    fn eval_via_gap_term(&mut self, tid: usize) -> f64 {
        let part = self.via_gap_terms[tid].part;
        if !self.placed[part] {
            return 0.0;
        }
        let probe_bbox = self.via_gap_terms[tid].probe_rect;
        let probes = self.via_gap_terms[tid].probe_rects;
        let count = self.via_gap_terms[tid].probe_count;
        let weight = self.via_gap_terms[tid].weight;
        let side = self.parts[part].side;

        let mut cand = std::mem::take(&mut self.scratch);
        self.index.candidates(side, &probe_bbox, &mut cand);
        self.index.candidates_append(1 - side, &probe_bbox, &mut cand);
        let cost = if count <= 1 {
            if self.via_site_blocked(part, side, &probes[0], &cand) {
                weight
            } else {
                0.0
            }
        } else {
            let b0 = self.via_site_blocked(part, side, &probes[0], &cand);
            if !b0 {
                0.0
            } else {
                let b1 = self.via_site_blocked(part, side, &probes[1], &cand);
                let b2 = self.via_site_blocked(part, side, &probes[2], &cand);
                match (b1, b2) {
                    (false, false) => 0.15 * weight,
                    (false, true) | (true, false) => 0.35 * weight,
                    (true, true) => weight,
                }
            }
        };
        self.scratch = cand;
        cost
    }

    fn recompute_via_gaps(&mut self) {
        if self.via_gap_terms.is_empty() {
            self.via_gap_cost = 0.0;
            return;
        }
        let mut total = 0.0;
        for tid in 0..self.via_gap_terms.len() {
            let (bbox, rects) = self.compute_via_probe_rects(tid);
            self.via_gap_terms[tid].probe_rect = bbox;
            self.via_gap_terms[tid].probe_rects = rects;
            let c = self.eval_via_gap_term(tid);
            self.via_gap_terms[tid].cached_cost = c;
            total += c;
        }
        self.via_gap_cost = total;
    }

    pub fn via_gap_cost(&self) -> f64 {
        self.via_gap_cost
    }

    pub fn set_domain_terms(&mut self, terms: Vec<DomainTerm>) {
        let n = self.parts.len();
        self.part_domains = vec![Vec::new(); n];
        let mut valid = Vec::with_capacity(terms.len());
        for t in terms {
            if t.part >= n
                || t.rings.is_empty()
                || t.rings.iter().all(|r| r.len() < 3)
                || !t.weight.is_finite()
                || t.weight <= 0.0
                || (!t.include_center && t.target_pins.is_empty())
            {
                continue;
            }
            let clean_pins: Vec<usize> = t
                .target_pins
                .into_iter()
                .filter(|&pi| pi < self.pins.len() && self.pins[pi].part == t.part)
                .collect();
            if !t.include_center && clean_pins.is_empty() {
                continue;
            }
            let did = valid.len();
            self.part_domains[t.part].push(did);
            valid.push(DomainTerm {
                part: t.part,
                rings: t.rings,
                target_pins: clean_pins,
                include_center: t.include_center,
                weight: t.weight,
                hard: t.hard,
            });
        }
        self.domain_terms = valid;
        self.domain_cost = self.recompute_domains();
    }

    #[inline]
    fn violates_hard_domain_at(&self, i: usize, x: f64, y: f64, r: u8) -> bool {
        if self.part_domains[i].is_empty() {
            return false;
        }
        let body = placed_rect(&self.parts[i].local, x, y, r);
        let cx = 0.5 * (body.x0 + body.x1);
        let cy = 0.5 * (body.y0 + body.y1);
        for &did in &self.part_domains[i] {
            let t = &self.domain_terms[did];
            if !t.hard {
                continue;
            }
            if t.include_center && dist_outside_rings(cx, cy, &t.rings) > 1e-6 {
                return true;
            }
            for &pi in &t.target_pins {
                let pin = &self.pins[pi];
                let (dx, dy) = rot90(pin.lx, pin.ly, r);
                if dist_outside_rings(x + dx, y + dy, &t.rings) > 1e-6 {
                    return true;
                }
            }
        }
        false
    }

    #[inline]
    fn domain_term_cost(&self, did: usize) -> f64 {
        let t = &self.domain_terms[did];
        let mut dist = 0.0;
        if t.include_center {
            let (cx, cy) = self.part_center(t.part);
            dist += dist_outside_rings(cx, cy, &t.rings);
        }
        if !t.target_pins.is_empty() {
            let mut max_pin_d = 0.0_f64;
            let mut sum_pin_d = 0.0_f64;
            for &pi in &t.target_pins {
                let (px, py) = self.pin_xy(pi);
                let d = dist_outside_rings(px, py, &t.rings);
                if d > max_pin_d {
                    max_pin_d = d;
                }
                sum_pin_d += d;
            }
            let avg_pin_d = sum_pin_d / (t.target_pins.len() as f64);
            dist += max_pin_d + 0.5 * avg_pin_d;
        }
        if dist > 0.0 { t.weight * dist } else { 0.0 }
    }

    fn recompute_domains(&self) -> f64 {
        (0..self.domain_terms.len())
            .map(|did| self.domain_term_cost(did))
            .sum()
    }

    pub fn domain_cost(&self) -> f64 {
        self.domain_cost
    }

    pub fn set_repulsions(&mut self, repulsions: Vec<(usize, usize, f64, f64)>) {
        self.part_repulsions = vec![Vec::new(); self.parts.len()];
        for (ri, &(a, b, _, _)) in repulsions.iter().enumerate() {
            if a < self.parts.len() && b < self.parts.len() && a != b {
                self.part_repulsions[a].push(ri);
                self.part_repulsions[b].push(ri);
            }
        }
        self.repulsions = repulsions;
        self.repulsion_cost = self.recompute_repulsion();
    }

    #[inline]
    fn part_center(&self, i: usize) -> (f64, f64) {
        let r = placed_rect(&self.parts[i].local, self.parts[i].x, self.parts[i].y, self.parts[i].r);
        (0.5 * (r.x0 + r.x1), 0.5 * (r.y0 + r.y1))
    }

    #[inline]
    fn repulsion_term(&self, ri: usize) -> f64 {
        let (a, b, min_dist, weight) = self.repulsions[ri];
        let (ax, ay) = self.part_center(a);
        let (bx, by) = self.part_center(b);
        let d = (ax - bx).hypot(ay - by);
        if d < min_dist {
            weight * (min_dist - d)
        } else {
            0.0
        }
    }

    fn recompute_repulsion(&self) -> f64 {
        (0..self.repulsions.len()).map(|ri| self.repulsion_term(ri)).sum()
    }

    fn crossing_net(&self, n: usize) -> bool {
        self.nets[n].crossing
            && self.nets[n].pins.len() >= 2
            && self.nets[n].pins.len() <= MAX_CROSSING_PINS
    }

    #[inline]
    pub fn pin_xy(&self, pin: usize) -> (f64, f64) {
        let p = &self.pins[pin];
        let part = &self.parts[p.part];
        let (dx, dy) = rot90(p.lx, p.ly, part.r);
        (part.x + dx, part.y + dy)
    }

    /// Courtyard box of part `i`, grown by half the gap on every side.
    #[inline]
    pub fn rect(&self, i: usize) -> Rect {
        let p = &self.parts[i];
        placed_rect(&p.local, p.x, p.y, p.r).expand(self.gap / 2.0)
    }

    fn compute_net_hpwl(&self, n: usize) -> f64 {
        let net = &self.nets[n];
        let pins = &net.pins;
        if pins.len() < 2 {
            return 0.0;
        }
        if net.nearest {
            let (x, y) = self.pin_xy(pins[0]);
            return pins[1..]
                .iter()
                .map(|&pin| {
                    let (tx, ty) = self.pin_xy(pin);
                    (x - tx).hypot(y - ty)
                })
                .fold(f64::INFINITY, f64::min);
        }
        let (mut x0, mut x1, mut y0, mut y1) = (
            f64::INFINITY,
            f64::NEG_INFINITY,
            f64::INFINITY,
            f64::NEG_INFINITY,
        );
        for &pin in pins {
            let (x, y) = self.pin_xy(pin);
            x0 = x0.min(x);
            x1 = x1.max(x);
            y0 = y0.min(y);
            y1 = y1.max(y);
        }
        (x1 - x0) + (y1 - y0)
    }

    /// Prim's MST over the net's pins, deterministic for a fixed pin order.
    /// Uses squared Euclidean distance (strictly monotone with sqrt) and fixed
    /// stack buffers for crossing nets (<= MAX_CROSSING_PINS) to avoid heap traffic.
    pub fn mst(&self, n: usize) -> Vec<Seg> {
        let k = self.nets[n].pins.len();
        if k < 2 {
            return Vec::new();
        }
        let mut tmp = Vec::with_capacity(k - 1);
        self.mst_into(n, &mut tmp);
        tmp.into_iter().map(|(s, _)| s).collect()
    }

    fn mst_into(&self, n: usize, out: &mut Vec<(Seg, u32)>) {
        let pins = &self.nets[n].pins;
        let k = pins.len();
        if k < 2 {
            return;
        }
        let net_id = n as u32;
        if k == 2 {
            let a = self.pin_xy(pins[0]);
            let b = self.pin_xy(pins[1]);
            if a != b {
                out.push(((a, b), net_id));
            }
            return;
        }
        if k <= MAX_CROSSING_PINS {
            let mut pts = [(0.0f64, 0.0f64); MAX_CROSSING_PINS];
            for (idx, &p) in pins.iter().enumerate() {
                pts[idx] = self.pin_xy(p);
            }
            let mut inside = [false; MAX_CROSSING_PINS];
            let mut best = [f64::INFINITY; MAX_CROSSING_PINS];
            let mut parent = [usize::MAX; MAX_CROSSING_PINS];
            best[0] = 0.0;
            for _ in 0..k {
                let mut u = usize::MAX;
                for i in 0..k {
                    if !inside[i] && (u == usize::MAX || best[i] < best[u]) {
                        u = i;
                    }
                }
                inside[u] = true;
                if parent[u] != usize::MAX && pts[parent[u]] != pts[u] {
                    out.push(((pts[parent[u]], pts[u]), net_id));
                }
                let (ux, uy) = pts[u];
                for v in 0..k {
                    if !inside[v] {
                        let dx = pts[v].0 - ux;
                        let dy = pts[v].1 - uy;
                        let d2 = dx * dx + dy * dy;
                        if d2 < best[v] {
                            best[v] = d2;
                            parent[v] = u;
                        }
                    }
                }
            }
            return;
        }
        let pts: Vec<(f64, f64)> = pins.iter().map(|&p| self.pin_xy(p)).collect();
        let mut inside = vec![false; k];
        let mut best = vec![f64::INFINITY; k];
        let mut parent = vec![usize::MAX; k];
        best[0] = 0.0;
        for _ in 0..k {
            let mut u = usize::MAX;
            for i in 0..k {
                if !inside[i] && (u == usize::MAX || best[i] < best[u]) {
                    u = i;
                }
            }
            inside[u] = true;
            if parent[u] != usize::MAX && pts[parent[u]] != pts[u] {
                out.push(((pts[parent[u]], pts[u]), net_id));
            }
            let (ux, uy) = pts[u];
            for v in 0..k {
                if !inside[v] {
                    let dx = pts[v].0 - ux;
                    let dy = pts[v].1 - uy;
                    let d2 = dx * dx + dy * dy;
                    if d2 < best[v] {
                        best[v] = d2;
                        parent[v] = u;
                    }
                }
            }
        }
    }

    pub fn hpwl(&self) -> f64 {
        self.hpwl_total
    }

    pub fn crossings(&self) -> usize {
        self.crossings
    }

    pub fn cost(&self) -> f64 {
        self.w_hpwl * self.hpwl_total
            + self.w_cross * self.crossings as f64
            + self.repulsion_cost
            + self.reg_cost
            + self.polarity_cost
            + self.chain_cost
            + self.pair_cost
            + self.front_cost
            + self.via_gap_cost
            + self.domain_cost
    }

    // ------------------------------------------------------------- legality
    /// Check whether part `i` would be legal at candidate pose `(x, y, r)`
    /// without mutating `parts`, `index`, or `edges` (exact match to `legal_at`).
    pub fn can_place_at(&mut self, i: usize, x: f64, y: f64, r: u8, skip: Option<usize>) -> bool {
        let inner = placed_rect(&self.parts[i].local, x, y, r);
        let half_gap = self.gap / 2.0;
        let rect = inner.expand(half_gap);
        if !self.parts[i].fixed {
            let outline_box = placed_rect(&self.parts[i].outline_local, x, y, r);
            if self.parts[i].sub_rects.is_empty() {
                if !self.outline.contains_rect(&outline_box) {
                    return false;
                }
            } else if !self.outline.contains_rect(&outline_box) {
                for sr in &self.parts[i].sub_rects {
                    if !self.outline.contains_rect(&placed_rect(sr, x, y, r)) {
                        return false;
                    }
                }
            }
            if self.parts[i].sub_rects.is_empty() {
                let obs_box = placed_rect(&self.parts[i].obstacle_local, x, y, r);
                if self.hits_side_obstacle(self.parts[i].side, &obs_box)
                    || self.hits_height_zone(i, self.parts[i].side, &obs_box)
                {
                    return false;
                }
            } else {
                for sr in &self.parts[i].sub_rects {
                    let srb = placed_rect(sr, x, y, r);
                    if self.hits_side_obstacle(self.parts[i].side, &srb)
                        || self.hits_height_zone(i, self.parts[i].side, &srb)
                    {
                        return false;
                    }
                }
            }
            if let Some(opp) = self.parts[i].opp_local {
                let opp_box = placed_rect(&opp, x, y, r);
                if self.hits_opp_side_obstacle(1 - self.parts[i].side, &opp_box) {
                    return false;
                }
            }
            if self.violates_hard_domain_at(i, x, y, r) {
                return false;
            }
        }
        let side = self.parts[i].side;
        let opp_local = self.parts[i].opp_local;
        let mut cand = std::mem::take(&mut self.scratch);
        self.index.candidates(side, &rect, &mut cand);
        if let Some(opp) = opp_local {
            let opp_rect = placed_rect(&opp, x, y, r).expand(half_gap);
            self.index.candidates_append(1 - side, &opp_rect, &mut cand);
        }
        let mut ok = true;
        for &j in &cand {
            let j = j as usize;
            if j == i || Some(j) == skip || !self.placed[j] {
                continue;
            }
            if self.parts[j].fixed && self.parts[i].fixed {
                continue;
            }
            let pj = &self.parts[j];
            if parts_collide(&self.parts[i], (x, y, r), pj, (pj.x, pj.y, pj.r), half_gap) {
                ok = false;
                break;
            }
        }
        self.scratch = cand;
        ok
    }

    /// Soft-overlap query for Phase-1 tunneling SA: strictly enforces outline, holes, side obstacles,
    /// and fixed-part non-overlap (returning `None` on any hard wall), and returns the total overlap
    /// area (mm^2) against other movable parts on the same side.
    pub fn soft_overlap_at(&mut self, i: usize, x: f64, y: f64, r: u8) -> Option<f64> {
        let inner = placed_rect(&self.parts[i].local, x, y, r);
        let half_gap = self.gap / 2.0;
        let rect = inner.expand(half_gap);
        if !self.parts[i].fixed {
            let outline_box = placed_rect(&self.parts[i].outline_local, x, y, r);
            if self.parts[i].sub_rects.is_empty() {
                if !self.outline.contains_rect(&outline_box) {
                    return None;
                }
                let obs_box = placed_rect(&self.parts[i].obstacle_local, x, y, r);
                if self.hits_side_obstacle(self.parts[i].side, &obs_box)
                    || self.hits_height_zone(i, self.parts[i].side, &obs_box)
                {
                    return None;
                }
            } else {
                if !self.outline.contains_rect(&outline_box) {
                    for sr in &self.parts[i].sub_rects {
                        if !self.outline.contains_rect(&placed_rect(sr, x, y, r)) {
                            return None;
                        }
                    }
                }
                for sr in &self.parts[i].sub_rects {
                    let srb = placed_rect(sr, x, y, r);
                    if self.hits_side_obstacle(self.parts[i].side, &srb)
                        || self.hits_height_zone(i, self.parts[i].side, &srb)
                    {
                        return None;
                    }
                }
            }
            if let Some(opp) = self.parts[i].opp_local {
                let opp_box = placed_rect(&opp, x, y, r);
                if self.hits_opp_side_obstacle(1 - self.parts[i].side, &opp_box) {
                    return None;
                }
            }
            if self.violates_hard_domain_at(i, x, y, r) {
                return None;
            }
        }
        let side = self.parts[i].side;
        let opp_local = self.parts[i].opp_local;
        let mut cand = std::mem::take(&mut self.scratch);
        self.index.candidates(side, &rect, &mut cand);
        if let Some(opp) = opp_local {
            let opp_rect = placed_rect(&opp, x, y, r).expand(half_gap);
            self.index.candidates_append(1 - side, &opp_rect, &mut cand);
        }
        let mut ovl = 0.0_f64;
        for &j in &cand {
            let j = j as usize;
            if j == i || !self.placed[j] {
                continue;
            }
            let pj = &self.parts[j];
            if pj.fixed {
                if parts_collide(&self.parts[i], (x, y, r), pj, (pj.x, pj.y, pj.r), half_gap) {
                    self.scratch = cand;
                    return None;
                }
                continue;
            }
            if pj.side == side {
                let rj = placed_rect(&pj.local, pj.x, pj.y, pj.r).expand(half_gap);
                let ox = rect.x1.min(rj.x1) - rect.x0.max(rj.x0);
                let oy = rect.y1.min(rj.y1) - rect.y0.max(rj.y0);
                if ox > 0.0 && oy > 0.0 {
                    ovl += ox * oy;
                }
            }
        }
        self.scratch = cand;
        Some(ovl)
    }

    /// Total movable-movable overlap area (mm^2) across all currently placed parts.
    pub fn total_movable_overlap(&mut self) -> f64 {
        let mut sum = 0.0;
        let n = self.parts.len();
        for i in 0..n {
            if self.parts[i].fixed || !self.placed[i] {
                continue;
            }
            let (x, y, r) = (self.parts[i].x, self.parts[i].y, self.parts[i].r);
            if let Some(ovl) = self.soft_overlap_at(i, x, y, r) {
                sum += ovl;
            }
        }
        0.5 * sum
    }

    /// Check whether swapping `(i -> xi, yi, ri)` and `(j -> xj, yj, rj)` is legal
    /// without mutating any state (exact match to applying both and checking `legal_at`).
    #[allow(clippy::too_many_arguments)]
    pub fn can_swap(
        &mut self,
        i: usize,
        xi: f64,
        yi: f64,
        ri: u8,
        j: usize,
        xj: f64,
        yj: f64,
        rj: u8,
    ) -> bool {
        if !self.can_place_at(i, xi, yi, ri, Some(j)) {
            return false;
        }
        if !self.can_place_at(j, xj, yj, rj, Some(i)) {
            return false;
        }
        let share_side = self.parts[i].side == self.parts[j].side
            || self.parts[i].opp_local.is_some()
            || self.parts[j].opp_local.is_some();
        if share_side
            && self.placed[i]
            && self.placed[j]
            && !(self.parts[i].fixed && self.parts[j].fixed)
        {
            let half_gap = self.gap / 2.0;
            if parts_collide(
                &self.parts[i],
                (xi, yi, ri),
                &self.parts[j],
                (xj, yj, rj),
                half_gap,
            ) {
                return false;
            }
        }
        true
    }

    /// Check whether moving all parts in `moves` simultaneously is legal (outline, external parts, and pairwise).
    pub fn can_place_group(&mut self, moves: &[(usize, f64, f64, u8)]) -> bool {
        let half_gap = self.gap / 2.0;
        for &(i, x, y, r) in moves {
            let inner = placed_rect(&self.parts[i].local, x, y, r);
            if !self.parts[i].fixed {
                let outline_box = placed_rect(&self.parts[i].outline_local, x, y, r);
                if self.parts[i].sub_rects.is_empty() {
                    if !self.outline.contains_rect(&outline_box) {
                        return false;
                    }
                } else if !self.outline.contains_rect(&outline_box) {
                    for sr in &self.parts[i].sub_rects {
                        if !self.outline.contains_rect(&placed_rect(sr, x, y, r)) {
                            return false;
                        }
                    }
                }
                if self.parts[i].sub_rects.is_empty() {
                    let obs_box = placed_rect(&self.parts[i].obstacle_local, x, y, r);
                    if self.hits_side_obstacle(self.parts[i].side, &obs_box)
                        || self.hits_height_zone(i, self.parts[i].side, &obs_box)
                    {
                        return false;
                    }
                } else {
                    for sr in &self.parts[i].sub_rects {
                        let srb = placed_rect(sr, x, y, r);
                        if self.hits_side_obstacle(self.parts[i].side, &srb)
                            || self.hits_height_zone(i, self.parts[i].side, &srb)
                        {
                            return false;
                        }
                    }
                }
                if let Some(opp) = self.parts[i].opp_local {
                    let opp_box = placed_rect(&opp, x, y, r);
                    if self.hits_opp_side_obstacle(1 - self.parts[i].side, &opp_box) {
                        return false;
                    }
                }
                if self.violates_hard_domain_at(i, x, y, r) {
                    return false;
                }
            }
            let rect = inner.expand(half_gap);
            let side = self.parts[i].side;
            let opp_local = self.parts[i].opp_local;
            let mut cand = std::mem::take(&mut self.scratch);
            self.index.candidates(side, &rect, &mut cand);
            if let Some(opp) = opp_local {
                let opp_rect = placed_rect(&opp, x, y, r).expand(half_gap);
                self.index.candidates_append(1 - side, &opp_rect, &mut cand);
            }
            let mut ok = true;
            for &j in &cand {
                let j = j as usize;
                if j == i || !self.placed[j] || moves.iter().any(|&(m, _, _, _)| m == j) {
                    continue;
                }
                if self.parts[j].fixed && self.parts[i].fixed {
                    continue;
                }
                let pj = &self.parts[j];
                if parts_collide(&self.parts[i], (x, y, r), pj, (pj.x, pj.y, pj.r), half_gap) {
                    ok = false;
                    break;
                }
            }
            self.scratch = cand;
            if !ok {
                return false;
            }
        }
        for a in 0..moves.len() {
            let (ia, xa, ya, ra) = moves[a];
            if !self.placed[ia] {
                continue;
            }
            for &(ib, xb, yb, rb) in &moves[a + 1..] {
                let share_side = self.parts[ia].side == self.parts[ib].side
                    || self.parts[ia].opp_local.is_some()
                    || self.parts[ib].opp_local.is_some();
                if !self.placed[ib]
                    || !share_side
                    || (self.parts[ia].fixed && self.parts[ib].fixed)
                {
                    continue;
                }
                if parts_collide(&self.parts[ia], (xa, ya, ra), &self.parts[ib], (xb, yb, rb), half_gap) {
                    return false;
                }
            }
        }
        true
    }

    /// Is part `i` legal at its current pose (inside the board, no same-side overlap), ignoring `skip`?
    pub fn legal_at(&mut self, i: usize, skip: Option<usize>) -> bool {
        let (x, y, r) = (self.parts[i].x, self.parts[i].y, self.parts[i].r);
        self.can_place_at(i, x, y, r, skip)
    }

    pub fn illegal_parts(&mut self) -> Vec<usize> {
        (0..self.parts.len())
            .filter(|&i| !self.parts[i].fixed && !self.legal_at(i, None))
            .collect()
    }

    // --------------------------------------------------------------- moves
    /// Move part `i` (pose already changed by the caller from `old`) and return the cost delta,
    /// updating all caches.  `undo` restores the previous caches exactly.
    pub fn apply_pose(&mut self, i: usize, x: f64, y: f64, r: u8) -> Undo {
        let old = (self.parts[i].x, self.parts[i].y, self.parts[i].r);
        let rep_before: f64 = if self.part_repulsions[i].is_empty() {
            0.0
        } else {
            self.part_repulsions[i].iter().map(|&ri| self.repulsion_term(ri)).sum()
        };
        let pol_before: f64 = if self.part_polarities[i].is_empty() {
            0.0
        } else {
            self.part_polarities[i].iter().map(|&tid| self.polarity_term_cost(tid)).sum()
        };
        let chain_before: f64 = if self.part_chains[i].is_empty() {
            0.0
        } else {
            self.part_chains[i].iter().map(|&cid| self.chain_term_cost(cid)).sum()
        };
        let pair_before: f64 = if self.part_matched_pairs[i].is_empty() {
            0.0
        } else {
            self.part_matched_pairs[i].iter().map(|&pid| self.matched_pair_term_cost(pid)).sum()
        };
        let domain_before: f64 = if self.part_domains[i].is_empty() {
            0.0
        } else {
            self.part_domains[i].iter().map(|&did| self.domain_term_cost(did)).sum()
        };
        let old_body = placed_rect(&self.parts[i].local, old.0, old.1, old.2);
        let new_body = placed_rect(&self.parts[i].local, x, y, r);
        let old_opp = self.parts[i].opp_local.map(|o| placed_rect(&o, old.0, old.1, old.2));
        let new_opp = self.parts[i].opp_local.map(|o| placed_rect(&o, x, y, r));
        let mut front_before = self.front_blocker_cost_for_part(i, &old_body);
        if let Some(gid) = self.ic_front_group[i] {
            front_before += self.front_group_cost(gid);
        }
        let own_vg = self.part_via_gap[i];
        let mut vg_old: Vec<(usize, f64)> = Vec::new();
        if !self.via_gap_terms.is_empty() {
            for (tid, term) in self.via_gap_terms.iter().enumerate() {
                if Some(tid) == own_vg {
                    vg_old.push((tid, term.cached_cost));
                    continue;
                }
                let pr = &term.probe_rect;
                let hits = pr.overlap(&old_body) > 1e-9
                    || pr.overlap(&new_body) > 1e-9
                    || old_opp.is_some_and(|o| pr.overlap(&o) > 1e-9)
                    || new_opp.is_some_and(|o| pr.overlap(&o) > 1e-9);
                if hits {
                    vg_old.push((tid, term.cached_cost));
                }
            }
        }
        let reg_g = if self.w_reg > 0.0 { self.reg_groups[i] as usize } else { 0 };
        let reg_ax_counted = reg_g > 0 && !self.reg_axis_exempt[i];
        let reg_before = if reg_g > 0 {
            self.group_align_penalty(reg_g) + self.axis_penalty()
        } else {
            0.0
        };
        let old_rect = self.rect(i);
        if self.placed[i] {
            self.index_remove_part(i, &old_rect);
        }
        self.parts[i].x = x;
        self.parts[i].y = y;
        self.parts[i].r = r;
        if self.placed[i] {
            let new_rect = self.rect(i);
            self.index_insert_part(i, &new_rect);
        }
        let reg_delta = if reg_g > 0 {
            if reg_ax_counted {
                let old_ax = (old.2 & 1) as usize;
                let new_ax = (r & 1) as usize;
                if old_ax != new_ax {
                    self.reg_axis_counts[old_ax] = self.reg_axis_counts[old_ax].saturating_sub(1);
                    self.reg_axis_counts[new_ax] += 1;
                }
            }
            let reg_after = self.group_align_penalty(reg_g) + self.axis_penalty();
            let d = self.w_reg * (reg_after - reg_before);
            self.reg_cost += d;
            d
        } else {
            0.0
        };
        let rep_delta = if self.part_repulsions[i].is_empty() {
            0.0
        } else {
            let rep_after: f64 = self.part_repulsions[i].iter().map(|&ri| self.repulsion_term(ri)).sum();
            let d = rep_after - rep_before;
            self.repulsion_cost += d;
            d
        };
        let polarity_delta = if self.part_polarities[i].is_empty() {
            0.0
        } else {
            let pol_after: f64 = self.part_polarities[i].iter().map(|&tid| self.polarity_term_cost(tid)).sum();
            let d = pol_after - pol_before;
            self.polarity_cost += d;
            d
        };
        let chain_delta = if self.part_chains[i].is_empty() {
            0.0
        } else {
            let chain_after: f64 = self.part_chains[i].iter().map(|&cid| self.chain_term_cost(cid)).sum();
            let d = chain_after - chain_before;
            self.chain_cost += d;
            d
        };
        let pair_delta = if self.part_matched_pairs[i].is_empty() {
            0.0
        } else {
            let pair_after: f64 = self.part_matched_pairs[i].iter().map(|&pid| self.matched_pair_term_cost(pid)).sum();
            let d = pair_after - pair_before;
            self.pair_cost += d;
            d
        };
        let domain_delta = if self.part_domains[i].is_empty() {
            0.0
        } else {
            let domain_after: f64 = self.part_domains[i].iter().map(|&did| self.domain_term_cost(did)).sum();
            let d = domain_after - domain_before;
            self.domain_cost += d;
            d
        };
        if let Some(gid) = self.ic_front_group[i] {
            self.refresh_ic_front_group_rects(gid);
        }
        let mut front_after = self.front_blocker_cost_for_part(i, &new_body);
        if let Some(gid) = self.ic_front_group[i] {
            front_after += self.front_group_cost(gid);
        }
        let front_delta = front_after - front_before;
        self.front_cost += front_delta;
        let old_vg_probe = if let Some(tid) = own_vg {
            let prev = self.via_gap_terms[tid].probe_rect;
            let prev_rects = self.via_gap_terms[tid].probe_rects;
            let (bbox, rects) = self.compute_via_probe_rects(tid);
            self.via_gap_terms[tid].probe_rect = bbox;
            self.via_gap_terms[tid].probe_rects = rects;
            Some((tid, prev, prev_rects))
        } else {
            None
        };
        let mut vg_delta = 0.0;
        for &(tid, prev_c) in &vg_old {
            let new_c = self.eval_via_gap_term(tid);
            self.via_gap_terms[tid].cached_cost = new_c;
            vg_delta += new_c - prev_c;
        }
        self.via_gap_cost += vg_delta;
        let n_nets = self.part_nets[i].len();
        let mut net_old = Vec::with_capacity(n_nets);
        for idx in 0..n_nets {
            let n = self.part_nets[i][idx];
            let h = self.compute_net_hpwl(n);
            net_old.push((n, self.net_hpwl[n]));
            self.hpwl_total += self.nets[n].weight * (h - self.net_hpwl[n]);
            self.net_hpwl[n] = h;
        }
        let cross_nets = self.part_cross_nets[i].clone();
        let mut old_edges = Vec::new();
        let mut cross_delta: isize = 0;
        if !cross_nets.is_empty() {
            for &n in &cross_nets {
                for &id in &self.edges.net_edges[n] {
                    old_edges.push(self.edges.edges[id as usize]);
                }
            }
            let before = self.edges.crossings_against(&old_edges, &cross_nets)
                + crossings_within(&old_edges);
            for &n in &cross_nets {
                self.edges.remove_net(n);
            }
            let mut new_edges = std::mem::take(&mut self.new_edges_scratch);
            new_edges.clear();
            for &n in &cross_nets {
                self.mst_into(n, &mut new_edges);
            }
            let after = self.edges.crossings_against(&new_edges, &cross_nets)
                + crossings_within(&new_edges);
            for &(s, n) in &new_edges {
                self.edges.insert(s, n);
            }
            self.new_edges_scratch = new_edges;
            cross_delta = after as isize - before as isize;
            self.crossings = (self.crossings as isize + cross_delta) as usize;
        }
        Undo {
            part: i,
            old,
            net_old,
            cross_nets,
            old_edges,
            cross_delta,
            rep_delta,
            reg_delta,
            polarity_delta,
            chain_delta,
            pair_delta,
            front_delta,
            vg_delta,
            vg_old,
            old_vg_probe,
            domain_delta,
        }
    }

    pub fn undo(&mut self, u: Undo) {
        let i = u.part;
        let cur_r = self.parts[i].r;
        let cur_rect = self.rect(i);
        if self.placed[i] {
            self.index_remove_part(i, &cur_rect);
        }
        self.parts[i].x = u.old.0;
        self.parts[i].y = u.old.1;
        self.parts[i].r = u.old.2;
        if self.placed[i] {
            let r = self.rect(i);
            self.index_insert_part(i, &r);
        }
        self.repulsion_cost -= u.rep_delta;
        self.polarity_cost -= u.polarity_delta;
        self.chain_cost -= u.chain_delta;
        self.pair_cost -= u.pair_delta;
        self.domain_cost -= u.domain_delta;
        if let Some(gid) = self.ic_front_group[i] {
            self.refresh_ic_front_group_rects(gid);
        }
        self.front_cost -= u.front_delta;
        if let Some((tid, old_pr, old_rects)) = u.old_vg_probe {
            self.via_gap_terms[tid].probe_rect = old_pr;
            self.via_gap_terms[tid].probe_rects = old_rects;
        }
        for (tid, prev_c) in u.vg_old {
            self.via_gap_terms[tid].cached_cost = prev_c;
        }
        self.via_gap_cost -= u.vg_delta;
        if self.w_reg > 0.0 && self.reg_groups[i] > 0 {
            if !self.reg_axis_exempt[i] {
                let cur_ax = (cur_r & 1) as usize;
                let old_ax = (u.old.2 & 1) as usize;
                if cur_ax != old_ax {
                    self.reg_axis_counts[cur_ax] = self.reg_axis_counts[cur_ax].saturating_sub(1);
                    self.reg_axis_counts[old_ax] += 1;
                }
            }
            self.reg_cost -= u.reg_delta;
        }
        for (n, h) in u.net_old {
            self.hpwl_total += self.nets[n].weight * (h - self.net_hpwl[n]);
            self.net_hpwl[n] = h;
        }
        if !u.cross_nets.is_empty() {
            for &n in &u.cross_nets {
                self.edges.remove_net(n);
            }
            for (s, n) in u.old_edges {
                self.edges.insert(s, n);
            }
            self.crossings = (self.crossings as isize - u.cross_delta) as usize;
        }
    }

    /// Take part `i` out of / back into the overlap index (legalization order).
    pub fn set_placed(&mut self, i: usize, placed: bool) {
        if self.placed[i] == placed {
            return;
        }
        let r = self.rect(i);
        if placed {
            self.index_insert_part(i, &r);
        } else {
            self.index_remove_part(i, &r);
        }
        self.placed[i] = placed;
    }

    pub fn bounds(&self) -> Rect {
        self.bounds
    }
}

pub struct Undo {
    part: usize,
    old: (f64, f64, u8),
    net_old: Vec<(usize, f64)>,
    cross_nets: Vec<usize>,
    old_edges: Vec<(Seg, u32)>,
    cross_delta: isize,
    rep_delta: f64,
    reg_delta: f64,
    polarity_delta: f64,
    chain_delta: f64,
    pair_delta: f64,
    front_delta: f64,
    vg_delta: f64,
    vg_old: Vec<(usize, f64)>,
    old_vg_probe: Option<(usize, Rect, [Rect; 3])>,
    domain_delta: f64,
}

#[inline]
fn parts_collide_on_side(
    pa: &Part,
    pose_a: (f64, f64, u8),
    pb: &Part,
    pose_b: (f64, f64, u8),
    half_gap: f64,
    check_side: u8,
) -> bool {
    let (a_box, a_subs, a_cav) = if pa.side == check_side {
        (pa.local, pa.sub_rects.as_slice(), pa.cavity_eligible)
    } else if let Some(opp) = pa.opp_local {
        (opp, &[][..], false)
    } else {
        return false;
    };
    let (b_box, b_subs, b_cav) = if pb.side == check_side {
        (pb.local, pb.sub_rects.as_slice(), pb.cavity_eligible)
    } else if let Some(opp) = pb.opp_local {
        (opp, &[][..], false)
    } else {
        return false;
    };
    let ra = placed_rect(&a_box, pose_a.0, pose_a.1, pose_a.2).expand(half_gap);
    let rb = placed_rect(&b_box, pose_b.0, pose_b.1, pose_b.2).expand(half_gap);
    if ra.overlap(&rb) <= 1e-9 {
        return false;
    }
    if a_subs.is_empty() && b_subs.is_empty() {
        return true;
    }
    // Tall/TH/external parts cannot enter a hollow shield cavity: treat the shield as its full AABB.
    if (!a_subs.is_empty() && !b_cav) || (!b_subs.is_empty() && !a_cav) {
        return true;
    }
    let a_slice: &[Rect] = if a_subs.is_empty() {
        std::slice::from_ref(&a_box)
    } else {
        a_subs
    };
    let b_slice: &[Rect] = if b_subs.is_empty() {
        std::slice::from_ref(&b_box)
    } else {
        b_subs
    };
    for sa in a_slice {
        let ra_w = placed_rect(sa, pose_a.0, pose_a.1, pose_a.2).expand(half_gap);
        for sb in b_slice {
            let rb_w = placed_rect(sb, pose_b.0, pose_b.1, pose_b.2).expand(half_gap);
            if ra_w.overlap(&rb_w) > 1e-9 {
                return true;
            }
        }
    }
    false
}

#[inline]
fn parts_collide(
    pa: &Part,
    pose_a: (f64, f64, u8),
    pb: &Part,
    pose_b: (f64, f64, u8),
    half_gap: f64,
) -> bool {
    parts_collide_on_side(pa, pose_a, pb, pose_b, half_gap, pa.side)
        || (pa.opp_local.is_some()
            && parts_collide_on_side(pa, pose_a, pb, pose_b, half_gap, 1 - pa.side))
}

/// Edge-grid cell: about 1/40 of the board's longer side, at least 2 mm.
/// A fixed 2 mm cell made long edges on a 300 mm board walk hundreds of cells per query.
fn edge_cell(bounds: &Rect) -> f64 {
    ((bounds.x1 - bounds.x0).max(bounds.y1 - bounds.y0) / 40.0).max(2.0)
}

#[cfg(test)]
mod tests {
    use super::*;
    use proptest::prelude::*;

    proptest! {
        #[test]
        fn grid_matches_brute_force_after_removing_and_reinserting(
            coords in prop::collection::vec(prop::array::uniform4(-30i32..=50), 2..30),
            trace_cells in any::<bool>(),
        ) {
            let bounds = Rect { x0: 0.0, y0: 0.0, x1: 20.0, y1: 20.0 };
            let edges: Vec<_> = coords.iter().enumerate().map(|(i, &[a,b,c,d])| {
                (((a as f64, b as f64), (c as f64, d as f64)), i as u32 % 4)
            }).collect();
            let mut index = EdgeIndex::new(bounds, 2.0, 4, trace_cells);
            for &(seg, net) in &edges { index.insert(seg, net); }
            prop_assert_eq!(index.crossings_against(&edges, &[]), 2 * crossings_within(&edges));
            let changed: Vec<_> = edges.iter().copied().filter(|e| e.1 < 2).collect();
            let expected = changed.iter().map(|(a, _)| edges.iter().filter(|(b, net)| {
                *net >= 2 && segments_cross(a.0, a.1, b.0, b.1)
            }).count()).sum::<usize>();
            prop_assert_eq!(index.crossings_against(&changed, &[0, 1]), expected);
            index.remove_net(1);
            let kept: Vec<_> = edges.iter().copied().filter(|e| e.1 != 1).collect();
            prop_assert_eq!(index.crossings_against(&kept, &[]), 2 * crossings_within(&kept));
            for &(seg, net) in edges.iter().filter(|e| e.1 == 1) { index.insert(seg, net); }
            prop_assert_eq!(index.crossings_against(&edges, &[]), 2 * crossings_within(&edges));
        }
    }

    fn square() -> Outline {
        Outline {
            outers: vec![vec![(0.0, 0.0), (20.0, 0.0), (20.0, 20.0), (0.0, 20.0)]],
            holes: vec![],
        }
    }

    fn part(x: f64, y: f64) -> Part {
        let local = Rect {
            x0: -1.0,
            y0: -0.5,
            x1: 1.0,
            y1: 0.5,
        };
        Part {
            local,
            outline_local: local,
            obstacle_local: local,
            sub_rects: Vec::new(),
            cavity_eligible: true,
            opp_local: None,
            side: 0,
            fixed: false,
            can_rotate: true,
            x,
            y,
            r: 0,
        }
    }

    fn problem() -> Problem {
        // nets A: p0 -> p1, B: p2 -> p3, placed to cross once
        let parts = vec![
            part(2.0, 2.0),
            part(12.0, 12.0),
            part(2.0, 12.0),
            part(12.0, 2.0),
        ];
        let pins = vec![
            Pin {
                part: 0,
                lx: 0.5,
                ly: 0.0,
            },
            Pin {
                part: 1,
                lx: -0.5,
                ly: 0.0,
            },
            Pin {
                part: 2,
                lx: 0.5,
                ly: 0.0,
            },
            Pin {
                part: 3,
                lx: -0.5,
                ly: 0.0,
            },
        ];
        let nets = vec![
            Net {
                pins: vec![0, 1],
                weight: 1.0,
                crossing: true,
                nearest: false,
            },
            Net {
                pins: vec![2, 3],
                weight: 1.0,
                crossing: true,
                nearest: false,
            },
        ];
        Problem::new(parts, pins, nets, square(), 0.0, 1.0, 10.0)
    }

    #[test]
    fn incremental_matches_full_and_undo_restores() {
        let mut p = problem();
        assert_eq!(p.crossings(), 1);
        let base = (p.hpwl(), p.crossings());
        let u = p.apply_pose(3, 2.0, 16.0, 1);
        let inc = (p.hpwl(), p.crossings());
        let mut full = p.clone();
        full.rebuild();
        assert!((inc.0 - full.hpwl()).abs() < 1e-9);
        assert_eq!(inc.1, full.crossings());
        assert_eq!(inc.1, 0);
        p.undo(u);
        assert!((p.hpwl() - base.0).abs() < 1e-9);
        assert_eq!(p.crossings(), base.1);
    }

    #[test]
    fn legality_detects_overlap_and_outline() {
        let mut p = problem();
        assert!(p.illegal_parts().is_empty());
        let _ = p.apply_pose(1, 2.5, 2.0, 0); // onto part 0
        assert_eq!(p.illegal_parts(), vec![0, 1]);
        let _ = p.apply_pose(1, 19.5, 10.0, 0); // sticks out of the board
        assert_eq!(p.illegal_parts(), vec![1]);
    }

    #[test]
    fn can_place_and_swap_match_legal_at() {
        let mut p = problem();
        let probes = [
            (1, 2.5, 2.0, 0u8),
            (1, 19.5, 10.0, 0u8),
            (1, 10.0, 10.0, 1u8),
            (3, 2.0, 16.0, 2u8),
        ];
        for (i, x, y, r) in probes {
            let predicted = p.can_place_at(i, x, y, r, None);
            let u = p.apply_pose(i, x, y, r);
            let actual = p.legal_at(i, None);
            p.undo(u);
            assert_eq!(predicted, actual, "can_place_at mismatch for part {i}");
        }
        // Swap check: swapping 0 and 1 (both valid), then swapping onto an overlapping pose
        let (x0, y0, r0) = (p.parts[0].x, p.parts[0].y, p.parts[0].r);
        let (x1, y1, r1) = (p.parts[1].x, p.parts[1].y, p.parts[1].r);
        let pred_ok = p.can_swap(0, x1, y1, r0, 1, x0, y0, r1);
        let u0 = p.apply_pose(0, x1, y1, r0);
        let u1 = p.apply_pose(1, x0, y0, r1);
        let act_ok = p.legal_at(0, None) && p.legal_at(1, None);
        p.undo(u1);
        p.undo(u0);
        assert_eq!(pred_ok, act_ok);
        assert!(pred_ok);

        let pred_bad = p.can_swap(0, 10.0, 10.0, 0, 1, 10.5, 10.0, 0);
        let u0 = p.apply_pose(0, 10.0, 10.0, 0);
        let u1 = p.apply_pose(1, 10.5, 10.0, 0);
        let act_bad = p.legal_at(0, None) && p.legal_at(1, None);
        p.undo(u1);
        p.undo(u0);
        assert_eq!(pred_bad, act_bad);
        assert!(!pred_bad);
    }

    #[test]
    fn hollow_sub_rects_allow_eligible_interior_and_block_walls_and_tall() {
        let mut tall = part(10.0, 10.0);
        tall.cavity_eligible = false;
        let wall_parts = vec![
            Part {
                local: Rect { x0: -5.5, y0: -5.5, x1: 5.5, y1: 5.5 },
                outline_local: Rect { x0: -5.5, y0: -5.5, x1: 5.5, y1: 5.5 },
                obstacle_local: Rect { x0: -5.5, y0: -5.5, x1: 5.5, y1: 5.5 },
                sub_rects: vec![
                    Rect { x0: -5.5, y0: -5.5, x1: 5.5, y1: -4.5 },
                    Rect { x0: -5.5, y0: 4.5, x1: 5.5, y1: 5.5 },
                    Rect { x0: -5.5, y0: -4.5, x1: -4.5, y1: 4.5 },
                    Rect { x0: 4.5, y0: -4.5, x1: 5.5, y1: 4.5 },
                ],
                cavity_eligible: false,
                opp_local: None,
                side: 0,
                fixed: true,
                can_rotate: false,
                x: 10.0,
                y: 10.0,
                r: 0,
            },
            part(10.0, 10.0), // cavity_eligible SMD inside hollow window
            tall,             // tall/TH part blocked from hollow window
        ];
        let mut p = Problem::new(wall_parts, vec![], vec![], square(), 0.1, 1.0, 10.0);
        assert!(p.can_place_at(1, 10.0, 10.0, 0, Some(2)));
        assert!(!p.can_place_at(1, 15.0, 10.0, 0, Some(2))); // hits right wall
        assert!(!p.can_place_at(2, 10.0, 10.0, 0, Some(1))); // tall part barred from cavity
    }

    #[test]
    fn outline_local_both_sides_and_side_obstacles() {
        let mut th = part(10.0, 10.0);
        th.side = 0;
        th.opp_local = Some(th.local);
        let mut smd_b = part(15.0, 10.0);
        smd_b.side = 1;
        let mut edge_p = part(5.0, 5.0);
        edge_p.outline_local = edge_p.local.expand(0.5);
        let mut p = Problem::new(vec![th, smd_b, edge_p], vec![], vec![], square(), 0.1, 1.0, 10.0);
        p.set_side_obstacles(vec![(Rect { x0: 2.0, y0: 14.0, x1: 6.0, y1: 18.0 }, 0)]);
        // TH on side 0 blocks opposite-side SMD on side 1
        assert!(!p.can_place_at(1, 10.0, 10.0, 0, None));
        assert!(p.can_place_at(1, 15.0, 10.0, 0, None));
        // Moving TH updates both-side index cleanly and undo restores
        let u = p.apply_pose(0, 15.0, 15.0, 0);
        assert!(p.can_place_at(1, 10.0, 10.0, 0, None));
        assert!(!p.can_place_at(1, 15.0, 15.0, 0, None));
        p.undo(u);
        assert!(!p.can_place_at(1, 10.0, 10.0, 0, None));
        // outline_local enforces edge margin without bloating part-to-part spacing
        assert!(!p.can_place_at(2, 1.2, 5.0, 0, None));
        assert!(p.can_place_at(2, 1.6, 5.0, 0, None));
        // side_obstacles blocks side 0 only, not side 1; side=3 blocks opposite-side TH opp_local too,
        // while side=1 (silkscreen text/logo) does not falsely block opposite-side TH pads.
        assert!(!p.can_place_at(2, 4.0, 16.0, 0, None));
        assert!(p.can_place_at(1, 4.0, 16.0, 0, None));
        p.set_side_obstacles(vec![(Rect { x0: 14.0, y0: 2.0, x1: 18.0, y1: 6.0 }, 1)]);
        assert!(p.can_place_at(0, 16.0, 4.0, 0, None));
        p.set_side_obstacles(vec![(Rect { x0: 14.0, y0: 2.0, x1: 18.0, y1: 6.0 }, 3)]);
        assert!(!p.can_place_at(0, 16.0, 4.0, 0, None));
        assert!(p.can_place_at(2, 16.0, 4.0, 0, None));
    }

    #[test]
    fn phase1a_precision_terms_incremental_matches_full_and_undo() {
        // Part 0: IC at (10, 10) with pin 0 at right edge (+1.0, 0.0)
        // Part 1: Decap at (13, 10) with sig_pin=1 (-0.5,0) and gnd_pin=2 (+0.5,0)
        // Part 2: Intruder passive at (12, 10) blocking IC right front corridor
        // Part 3 & 4: Matched pair + chain endpoints
        let parts = vec![
            part(10.0, 10.0),
            part(14.0, 10.0),
            part(11.8, 10.0),
            part(5.0, 5.0),
            part(15.0, 15.0),
        ];
        let pins = vec![
            Pin { part: 0, lx: 1.0, ly: 0.0 },   // 0: IC right edge pin
            Pin { part: 1, lx: -0.5, ly: 0.0 },  // 1: decap sig
            Pin { part: 1, lx: 0.5, ly: 0.0 },   // 2: decap gnd
            Pin { part: 2, lx: -0.5, ly: 0.0 },  // 3: intruder
            Pin { part: 3, lx: 0.5, ly: 0.0 },   // 4: pair A
            Pin { part: 4, lx: -0.5, ly: 0.0 },  // 5: pair B
        ];
        let mut p = Problem::new(parts, pins, vec![], square(), 0.05, 1.0, 2.0);
        p.set_regularity(vec![0, 1, 1, 1, 1], 2.0);
        p.set_polarity_terms(vec![PolarityTerm {
            part: 1,
            sig_pin: 1,
            gnd_pin: 2,
            targets: vec![(0, 1.0, 0.0)],
            weight: 6.0,
        }]);
        p.set_chain_terms(vec![ChainTerm {
            parts: vec![3, 0, 4],
            hop_pins: vec![],
            weight: 2.5,
            rf_inline: true,
        }]);
        p.set_matched_pairs(vec![MatchedPairTerm {
            part_a: 3,
            part_b: 4,
            anchor: Some(0),
            weight: 3.0,
            max_sep_mm: 5.0,
        }]);
        p.set_front_zones(
            vec![(0, Rect { x0: 1.0, y0: -0.4, x1: 3.0, y1: 0.4 }, vec![1], 5.0)],
            vec![false, true, true, true, true],
        );
        p.set_via_gap_terms(vec![(1, 2, 1, 0.35, 0.75, 4.0)]);

        // Polarity-exempt part 1 should NOT contribute to global reg_axis_counts.
        assert!(p.reg_axis_exempt[1]);
        assert!(p.reg_axis_exempt[3]);
        assert!(p.reg_axis_exempt[4]);
        // Intruder part 2 overlaps IC front zone while exempt part 1 does not.
        assert!(p.front_cost() > 0.0);
        // Backwards decap rotation (r=2) strictly increases polarity_cost.
        let pol_good = p.polarity_cost();
        let u_flip = p.apply_pose(1, 14.0, 10.0, 2);
        assert!(p.polarity_cost() > pol_good + 5.0);
        p.undo(u_flip);
        assert!((p.polarity_cost() - pol_good).abs() < 1e-12);

        // Move every part (both passives AND IC 0!) and assert exact parity with rebuild() + exact undo().
        let moves = [
            (1, 15.5, 10.0, 2u8),  // decap flipped + moved near via obstacle / edge
            (2, 15.2, 10.0, 1u8),  // intruder leaves front zone and blocks part 1's GND via probe
            (0, 9.0, 11.0, 1u8),   // IC moves & rotates (rotates front zones & polarity target normal!)
            (3, 6.0, 7.0, 1u8),    // pair A + chain endpoint
            (4, 14.0, 12.0, 3u8),  // pair B + chain endpoint
        ];
        for (idx, nx, ny, nr) in moves {
            let snap = (
                p.cost(),
                p.polarity_cost(),
                p.chain_cost(),
                p.pair_cost(),
                p.front_cost(),
                p.via_gap_cost(),
                p.regularity_cost(),
            );
            let u = p.apply_pose(idx, nx, ny, nr);
            let inc = (
                p.cost(),
                p.polarity_cost(),
                p.chain_cost(),
                p.pair_cost(),
                p.front_cost(),
                p.via_gap_cost(),
                p.regularity_cost(),
            );
            let mut full = p.clone();
            full.rebuild();
            assert!((inc.0 - full.cost()).abs() < 1e-9, "total mismatch on part {idx}: {inc:?} vs {}", full.cost());
            assert!((inc.1 - full.polarity_cost()).abs() < 1e-9, "polarity mismatch on part {idx}");
            assert!((inc.2 - full.chain_cost()).abs() < 1e-9, "chain mismatch on part {idx}");
            assert!((inc.3 - full.pair_cost()).abs() < 1e-9, "pair mismatch on part {idx}");
            assert!((inc.4 - full.front_cost()).abs() < 1e-9, "front mismatch on part {idx}");
            assert!((inc.5 - full.via_gap_cost()).abs() < 1e-9, "via_gap mismatch on part {idx}");
            assert!((inc.6 - full.regularity_cost()).abs() < 1e-9, "reg mismatch on part {idx}");
            p.undo(u);
            assert!((p.cost() - snap.0).abs() < 1e-9, "undo total mismatch on part {idx}");
            assert!((p.polarity_cost() - snap.1).abs() < 1e-9);
            assert!((p.chain_cost() - snap.2).abs() < 1e-9);
            assert!((p.pair_cost() - snap.3).abs() < 1e-9);
            assert!((p.front_cost() - snap.4).abs() < 1e-9);
            assert!((p.via_gap_cost() - snap.5).abs() < 1e-9);
            assert!((p.regularity_cost() - snap.6).abs() < 1e-9);
        }
    }

    #[test]
    fn height_zones_block_tall_parts_only() {
        let mut p = Problem::new(
            vec![part(5.0, 5.0), part(15.0, 5.0)],
            vec![],
            vec![],
            square(),
            0.02,
            1.0,
            2.0,
        );
        p.set_height_zones(
            vec![8.0, 0.5],
            vec![(Rect { x0: 0.0, y0: 0.0, x1: 9.0, y1: 9.0 }, 0, 2.0)],
        );
        assert!(!p.can_place_at(0, 5.0, 5.0, 0, None), "8mm tall part must be blocked in 2mm ceiling zone");
        assert!(p.can_place_at(0, 15.0, 15.0, 0, None), "8mm tall part allowed outside ceiling zone");
        assert!(p.can_place_at(1, 5.0, 5.0, 0, Some(0)), "0.5mm short part allowed inside 2mm ceiling zone");
    }

    #[test]
    fn domain_terms_nonconvex_incremental_matches_full_and_undo() {
        // L-shaped DGND polygon covering left column (0..5, 0..20) + top bar (0..15, 0..8)
        let l_ring = vec![
            (0.0, 0.0),
            (15.0, 0.0),
            (15.0, 8.0),
            (5.0, 8.0),
            (5.0, 20.0),
            (0.0, 20.0),
        ];
        // AGND pocket inside the L-notch (6..15, 9..20)
        let a_ring = vec![(6.0, 9.0), (15.0, 9.0), (15.0, 20.0), (6.0, 20.0)];
        let parts = vec![
            part(10.0, 14.0), // part 0: DGND part misplaced into AGND notch
            part(5.5, 14.0),  // part 1: NetTie bridging DGND (pin 0 at lx=-0.5) & AGND (pin 1 at lx=+0.5)
        ];
        let pins = vec![
            Pin { part: 0, lx: 0.0, ly: 0.0 },
            Pin { part: 1, lx: -0.6, ly: 0.0 },
            Pin { part: 1, lx: 0.6, ly: 0.0 },
        ];
        let mut p = Problem::new(parts, pins, vec![], square(), 0.02, 1.0, 2.0);
        p.set_domain_terms(vec![
            DomainTerm {
                part: 0,
                rings: vec![l_ring.clone()],
                target_pins: vec![0],
                include_center: true,
                weight: 20.0,
                hard: false,
            },
            DomainTerm {
                part: 1,
                rings: vec![l_ring],
                target_pins: vec![1],
                include_center: false,
                weight: 15.0,
                hard: false,
            },
            DomainTerm {
                part: 1,
                rings: vec![a_ring],
                target_pins: vec![2],
                include_center: false,
                weight: 15.0,
                hard: false,
            },
        ]);
        // Part 0 is inside AGND notch -> non-zero penalty; part 1 straddles x=5.5 -> pin1 at 4.9 in L, pin2 at 6.1 in A -> 0!
        assert!(p.domain_cost() > 100.0);
        let snap0 = p.domain_cost();
        // Flipping NetTie 180 deg swaps its pins to the wrong planes -> penalty rises!
        let u_flip = p.apply_pose(1, 5.5, 14.0, 2);
        assert!(p.domain_cost() > snap0 + 10.0);
        let mut full = p.clone();
        full.rebuild();
        assert!((p.domain_cost() - full.domain_cost()).abs() < 1e-9);
        p.undo(u_flip);
        assert!((p.domain_cost() - snap0).abs() < 1e-9);

        // Moving part 0 into L-shaped DGND top bar (10, 4) drops domain_cost to 0!
        let u_fix = p.apply_pose(0, 10.0, 4.0, 0);
        assert!(p.domain_cost() < 1e-9);
        let mut full2 = p.clone();
        full2.rebuild();
        assert!((p.cost() - full2.cost()).abs() < 1e-9);
        p.undo(u_fix);
        assert!((p.domain_cost() - snap0).abs() < 1e-9);
    }

    #[test]
    fn front_ic_mutual_scale_and_via_gap_3site_incremental_parity() {
        // Parts:
        // 0: IC-A (2x2 box at (10, 10)) with front zone extending +x: [1.0, -1.0]..[3.0, 1.0]
        // 1: IC-B (2x2 box at (12.5, 10)) with front zone extending -x: [-3.0, -1.0]..[-1.0, 1.0]
        // 2: 2-pin decap (1x1 box at (20, 10)) with sig_pin=(-0.4, 0) and gnd_pin=(+0.4, 0)
        // 3: movable blocker (2x2 box) used to selectively block decap 2's 3-site via pocket & IC-A's front
        let mk_part = |local: Rect, x: f64, y: f64| Part {
            local,
            outline_local: local,
            obstacle_local: local,
            sub_rects: Vec::new(),
            cavity_eligible: true,
            opp_local: None,
            side: 0,
            fixed: false,
            can_rotate: true,
            x,
            y,
            r: 0,
        };
        let parts = vec![
            mk_part(Rect { x0: -1.0, y0: -1.0, x1: 1.0, y1: 1.0 }, 10.0, 10.0),
            mk_part(Rect { x0: -1.0, y0: -1.0, x1: 1.0, y1: 1.0 }, 12.5, 10.0),
            mk_part(Rect { x0: -0.5, y0: -0.5, x1: 0.5, y1: 0.5 }, 20.0, 10.0),
            mk_part(Rect { x0: -1.0, y0: -1.0, x1: 1.0, y1: 1.0 }, 30.0, 30.0),
        ];
        let pins = vec![
            Pin { part: 2, lx: -0.4, ly: 0.0 }, // sig_pin = 0
            Pin { part: 2, lx: 0.4, ly: 0.0 },  // gnd_pin = 1
        ];
        let outline = Outline {
            outers: vec![vec![(0.0, 0.0), (40.0, 0.0), (40.0, 40.0), (0.0, 40.0)]],
            holes: vec![],
        };
        let mut p = Problem::new(parts, pins, vec![], outline, 0.05, 1.0, 1.0);
        // Mark all 4 movable parts as front blockers (G3a)
        p.set_front_zones(
            vec![
                (0, Rect { x0: 1.0, y0: -1.0, x1: 3.0, y1: 1.0 }, vec![], 10.0),
                (1, Rect { x0: -3.0, y0: -1.0, x1: -1.0, y1: 1.0 }, vec![], 10.0),
            ],
            vec![true, true, true, true],
        );
        // Full scale = 1.0: IC-A front [11..13, 9..11] overlaps IC-B [11.5..13.5, 9..11] by 1.5*2 = 3.0
        // and IC-B front [9.5..11.5, 9..11] overlaps IC-A [9..11, 9..11] by 1.5*2 = 3.0 => total = 60.0.
        let full_ic_front = p.front_cost();
        assert!((full_ic_front - 60.0).abs() < 1e-9, "got {full_ic_front}");

        // Enable G3b mutual IC dampening (0.5)
        p.set_front_ic_mutual_scale(0.5);
        assert!((p.front_cost() - 30.0).abs() < 1e-9, "got {}", p.front_cost());

        // Move non-IC blocker 3 to (12.0, 10.0): [11..13, 9..11] overlaps IC-A front [11..13] by 4.0 (+40)
        // and IC-B front [9.5..11.5] by 1.0 (+10) -> must keep 1.0x weight (not scaled by 0.5) => 30 + 50 = 80.0.
        let u_blk = p.apply_pose(3, 12.0, 10.0, 0);
        let mut ref_blk = p.clone();
        ref_blk.rebuild();
        assert!((p.front_cost() - ref_blk.front_cost()).abs() < 1e-9);
        assert!((p.front_cost() - 80.0).abs() < 1e-9, "got {}", p.front_cost());
        p.undo(u_blk);
        assert!((p.front_cost() - 30.0).abs() < 1e-9);

        // Move IC-A and IC-B sequentially and verify incremental == rebuild (< 1e-9) and undo (< 1e-9)
        let u_a = p.apply_pose(0, 11.0, 10.5, 1);
        let mut ref_a = p.clone();
        ref_a.rebuild();
        assert!((p.cost() - ref_a.cost()).abs() < 1e-9);
        let u_b = p.apply_pose(1, 13.0, 10.5, 2);
        let mut ref_b = p.clone();
        ref_b.rebuild();
        assert!((p.cost() - ref_b.cost()).abs() < 1e-9);
        p.undo(u_b);
        assert!((p.cost() - ref_a.cost()).abs() < 1e-9);
        p.undo(u_a);
        assert!((p.front_cost() - 30.0).abs() < 1e-9);

        // Now test G3c 3-site via-gap pocket (weight = 6.0)
        // Decap 2 at (20, 10), r=0: gnd_pin=(20.4, 10.0), sig_pin=(19.6, 10.0), u=(+1, 0), off=1.0, r=0.25:
        //   site 0 (+x): center (21.4, 10.0), rect [21.15..21.65, 9.75..10.25]
        //   site 1 (+y): center (20.4, 11.0), rect [20.15..20.65, 10.75..11.25]
        //   site 2 (-y): center (20.4,  9.0), rect [20.15..20.65,  8.75.. 9.25]
        p.set_via_gap_terms(vec![(2, 1, 0, 0.25, 1.0, 6.0)]);
        p.set_via_gap_3site(true);
        assert!(p.via_gap_cost().abs() < 1e-9); // all 3 sites open -> 0.0

        // Block ONLY site 0 (place blocker 3 at (22.3, 10.0): rect [21.3..23.3, 9.0..11.0] overlaps site 0 only!)
        let u_s0 = p.apply_pose(3, 22.3, 10.0, 0);
        assert!((p.via_gap_cost() - 0.15 * 6.0).abs() < 1e-9, "got {}", p.via_gap_cost());
        let mut ref_s0 = p.clone();
        ref_s0.rebuild();
        assert!((p.via_gap_cost() - ref_s0.via_gap_cost()).abs() < 1e-9);

        // Block site 0 AND site 1 (place blocker 3 at (21.5, 10.8): rect [20.5..22.5, 9.8..11.8])
        let u_s01 = p.apply_pose(3, 21.5, 10.8, 0);
        assert!((p.via_gap_cost() - 0.35 * 6.0).abs() < 1e-9, "got {}", p.via_gap_cost());
        let mut ref_s01 = p.clone();
        ref_s01.rebuild();
        assert!((p.via_gap_cost() - ref_s01.via_gap_cost()).abs() < 1e-9);

        // Block ALL 3 sites by moving decap 2 right against right board edge x=39.4 -> site 0 out of outline,
        // and move blocker 3 onto both side sites at (39.0, 10.0) wait: keep inside outline and cover all 3 with blocker 3 at (21.2, 10.0) [20.2..22.2, 9.0..11.0]
        let u_all = p.apply_pose(3, 21.2, 10.0, 0);
        assert!((p.via_gap_cost() - 6.0).abs() < 1e-9, "got {}", p.via_gap_cost());
        let mut ref_all = p.clone();
        ref_all.rebuild();
        assert!((p.cost() - ref_all.cost()).abs() < 1e-9);

        // Rotate decap 2 so its own probe_rects move & verify incremental + undo parity
        let u_rot = p.apply_pose(2, 20.0, 10.0, 2);
        let mut ref_rot = p.clone();
        ref_rot.rebuild();
        assert!((p.cost() - ref_rot.cost()).abs() < 1e-9);
        p.undo(u_rot);
        assert!((p.cost() - ref_all.cost()).abs() < 1e-9);
        p.undo(u_all);
        assert!((p.via_gap_cost() - 0.35 * 6.0).abs() < 1e-9);
        p.undo(u_s01);
        assert!((p.via_gap_cost() - 0.15 * 6.0).abs() < 1e-9);
        p.undo(u_s0);
        assert!(p.via_gap_cost().abs() < 1e-9);
    }

    #[test]
    fn domain_term_hard_boundary_enforced_and_incremental_parity() {
        let room_a = vec![(1.0, 1.0), (9.0, 1.0), (9.0, 19.0), (1.0, 19.0)];
        let parts = vec![part(5.0, 10.0), part(15.0, 10.0)];
        let pins = vec![Pin { part: 0, lx: 0.5, ly: 0.0 }, Pin { part: 1, lx: 0.0, ly: 0.0 }];
        let mut p = Problem::new(parts, pins, vec![], square(), 0.02, 1.0, 2.0);
        p.set_domain_terms(vec![DomainTerm {
            part: 0,
            rings: vec![room_a],
            target_pins: vec![0],
            include_center: true,
            weight: 80.0,
            hard: true,
        }]);
        assert!(p.can_place_at(0, 5.0, 10.0, 0, None));
        assert!(p.soft_overlap_at(0, 5.0, 10.0, 0).is_some());
        // Center outside room_a (x=12) MUST be rejected by hard boundary
        assert!(!p.can_place_at(0, 12.0, 10.0, 0, None));
        assert!(p.soft_overlap_at(0, 12.0, 10.0, 0).is_none());
        assert!(!p.can_place_group(&[(0, 12.0, 10.0, 0)]));
        // Center inside (x=8.7) but pin 0 at x=9.2 outside room_a MUST be rejected at r=0, allowed at r=2!
        assert!(!p.can_place_at(0, 8.7, 10.0, 0, None));
        assert!(p.can_place_at(0, 8.7, 10.0, 2, None));
        // Incremental cost + undo parity < 1e-9 even when moved across boundary directly via apply_pose
        let u = p.apply_pose(0, 12.0, 10.0, 0);
        let mut full = p.clone();
        full.rebuild();
        assert!((p.domain_cost() - full.domain_cost()).abs() < 1e-9);
        assert!((p.cost() - full.cost()).abs() < 1e-9);
        p.undo(u);
        assert!(p.domain_cost().abs() < 1e-9);
    }
}

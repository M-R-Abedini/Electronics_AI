// SPDX-License-Identifier: MIT
//! Electronics AI placement core (architecture 6, plan F1).
//!
//! - `geom`: exact 90-degree transforms, rectangles, outline containment, segment crossing
//! - `problem`: placement state with incremental weighted HPWL and pin-pair crossings
//! - `sa`: S4 legalization and S5 legality-preserving simulated annealing
//!
//! Python sees one class, `PlacementProblem`, plus the `hpwl` kernel kept from the F0b spike.

pub mod geom;
pub mod grid_route;
pub mod pathfinder;
pub mod problem;
pub mod sa;

use std::collections::HashMap;
use std::time::Instant;

use pyo3::prelude::*;

use geom::{Outline, Rect};
use problem::{ChainTerm, DomainTerm, MatchedPairTerm, Net, Part, Pin, PolarityTerm, Problem};

/// Half-perimeter wire length of each net, summed.
///
/// `nets[i]` lists indices into `xs`/`ys`. Nets with fewer than two pins add 0.
pub fn hpwl_sum(xs: &[f64], ys: &[f64], nets: &[Vec<usize>]) -> Result<f64, String> {
    let mut total = 0.0;
    for net in nets {
        if net.len() < 2 {
            continue;
        }
        let (mut x0, mut x1, mut y0, mut y1) = (
            f64::INFINITY,
            f64::NEG_INFINITY,
            f64::INFINITY,
            f64::NEG_INFINITY,
        );
        for &i in net {
            let (x, y) = match (xs.get(i), ys.get(i)) {
                (Some(x), Some(y)) => (*x, *y),
                _ => return Err(format!("pin index {i} out of range")),
            };
            x0 = x0.min(x);
            x1 = x1.max(x);
            y0 = y0.min(y);
            y1 = y1.max(y);
        }
        total += (x1 - x0) + (y1 - y0);
    }
    Ok(total)
}

#[pyfunction]
fn hpwl(xs: Vec<f64>, ys: Vec<f64>, nets: Vec<Vec<usize>>) -> PyResult<f64> {
    if xs.len() != ys.len() {
        return Err(pyo3::exceptions::PyValueError::new_err(
            "xs and ys differ in length",
        ));
    }
    hpwl_sum(&xs, &ys, &nets).map_err(pyo3::exceptions::PyIndexError::new_err)
}

type PartRow = (f64, f64, f64, f64, u8, bool, bool, f64, f64, u8);
type SubRectRow = (f64, f64, f64, f64);
type SideObstacleRow = (f64, f64, f64, f64, u8);
type PolarityRow = (usize, usize, usize, Vec<(usize, f64, f64)>, f64);
type ChainRow = (Vec<usize>, Vec<(usize, usize)>, f64, bool);
type MatchedPairRow = (usize, usize, Option<usize>, f64, f64);
type FrontZoneRow = (usize, f64, f64, f64, f64, Vec<usize>, f64);
type ViaGapRow = (usize, usize, usize, f64, f64, f64);
type HeightZoneRow = (f64, f64, f64, f64, u8, f64);
type DomainRow = (usize, Vec<Vec<(f64, f64)>>, Vec<usize>, bool, f64);

/// A placement problem: parts (local courtyard box, side, fixed, rotatable, pose), pins, nets, outline.
#[pyclass]
struct PlacementProblem {
    inner: Problem,
}

#[pymethods]
impl PlacementProblem {
    #[new]
    #[pyo3(signature = (parts, pins, nets, outers, holes, gap, w_hpwl, w_cross, affinities=None, sub_rects=None, cavity_eligible=None, clusters=None, repulsions=None, outline_locals=None, both_sides=None, side_obstacles=None, obstacle_locals=None, opp_locals=None, reg_groups=None, w_reg=0.0, reg_axis_exempt=None, polarity_terms=None, chain_terms=None, matched_pairs=None, front_zones=None, front_blockers=None, via_gap_terms=None, part_heights=None, height_zones=None, domain_terms=None, front_ic_mutual_scale=1.0, via_gap_3site=false, domain_hard=None))]
    #[allow(clippy::too_many_arguments)]
    fn new(
        parts: Vec<PartRow>,
        pins: Vec<(usize, f64, f64)>,
        nets: Vec<(Vec<usize>, f64, bool)>,
        outers: Vec<Vec<(f64, f64)>>,
        holes: Vec<Vec<(f64, f64)>>,
        gap: f64,
        w_hpwl: f64,
        w_cross: f64,
        affinities: Option<Vec<(Vec<usize>, f64)>>,
        sub_rects: Option<Vec<Vec<SubRectRow>>>,
        cavity_eligible: Option<Vec<bool>>,
        clusters: Option<Vec<Vec<usize>>>,
        repulsions: Option<Vec<(usize, usize, f64, f64)>>,
        outline_locals: Option<Vec<SubRectRow>>,
        both_sides: Option<Vec<bool>>,
        side_obstacles: Option<Vec<SideObstacleRow>>,
        obstacle_locals: Option<Vec<SubRectRow>>,
        opp_locals: Option<Vec<Option<SubRectRow>>>,
        reg_groups: Option<Vec<u16>>,
        w_reg: f64,
        reg_axis_exempt: Option<Vec<bool>>,
        polarity_terms: Option<Vec<PolarityRow>>,
        chain_terms: Option<Vec<ChainRow>>,
        matched_pairs: Option<Vec<MatchedPairRow>>,
        front_zones: Option<Vec<FrontZoneRow>>,
        front_blockers: Option<Vec<bool>>,
        via_gap_terms: Option<Vec<ViaGapRow>>,
        part_heights: Option<Vec<f64>>,
        height_zones: Option<Vec<HeightZoneRow>>,
        domain_terms: Option<Vec<DomainRow>>,
        front_ic_mutual_scale: f64,
        via_gap_3site: bool,
        domain_hard: Option<Vec<bool>>,
    ) -> PyResult<Self> {
        let n = parts.len();
        if let Some(bad) = pins.iter().find(|p| p.0 >= n) {
            return Err(pyo3::exceptions::PyIndexError::new_err(format!(
                "pin of unknown part {}",
                bad.0
            )));
        }
        if let Some(bad) = nets
            .iter()
            .flat_map(|n| n.0.iter())
            .find(|&&p| p >= pins.len())
        {
            return Err(pyo3::exceptions::PyIndexError::new_err(format!(
                "net of unknown pin {bad}"
            )));
        }
        let affinities = affinities.unwrap_or_default();
        if affinities.iter().any(|(group, weight)| {
            group.len() < 2
                || group.iter().any(|&p| p >= pins.len())
                || !weight.is_finite()
                || *weight < 0.0
        }) {
            return Err(pyo3::exceptions::PyValueError::new_err(
                "invalid pin affinity",
            ));
        }
        let sub_vec = sub_rects.unwrap_or_default();
        let elig_vec = cavity_eligible.unwrap_or_default();
        let out_vec = outline_locals.unwrap_or_default();
        let obs_vec = obstacle_locals.unwrap_or_default();
        let both_vec = both_sides.unwrap_or_default();
        let opp_vec = opp_locals.unwrap_or_default();
        let parts = parts
            .into_iter()
            .enumerate()
            .map(|(idx, (x0, y0, x1, y1, side, fixed, can_rotate, x, y, r))| {
                let srects = sub_vec
                    .get(idx)
                    .map(|rs| {
                        rs.iter()
                            .map(|&(sx0, sy0, sx1, sy1)| Rect {
                                x0: sx0,
                                y0: sy0,
                                x1: sx1,
                                y1: sy1,
                            })
                            .collect()
                    })
                    .unwrap_or_default();
                let eligible = elig_vec.get(idx).copied().unwrap_or(true);
                let local = Rect { x0, y0, x1, y1 };
                let outline_local = out_vec
                    .get(idx)
                    .map(|&(ox0, oy0, ox1, oy1)| Rect {
                        x0: ox0,
                        y0: oy0,
                        x1: ox1,
                        y1: oy1,
                    })
                    .unwrap_or(local);
                let obstacle_local = obs_vec
                    .get(idx)
                    .map(|&(ox0, oy0, ox1, oy1)| Rect {
                        x0: ox0,
                        y0: oy0,
                        x1: ox1,
                        y1: oy1,
                    })
                    .unwrap_or(local);
                let opp_local = opp_vec
                    .get(idx)
                    .and_then(|opt| {
                        opt.map(|(ox0, oy0, ox1, oy1)| Rect {
                            x0: ox0,
                            y0: oy0,
                            x1: ox1,
                            y1: oy1,
                        })
                    })
                    .or_else(|| both_vec.get(idx).copied().unwrap_or(false).then_some(local));
                Part {
                    local,
                    outline_local,
                    obstacle_local,
                    opp_local,
                    sub_rects: srects,
                    cavity_eligible: eligible,
                    side,
                    fixed,
                    can_rotate,
                    x,
                    y,
                    r: r & 3,
                }
            })
            .collect();
        let pins = pins
            .into_iter()
            .map(|(part, lx, ly)| Pin { part, lx, ly })
            .collect();
        let nets = nets
            .into_iter()
            .map(|(pins, weight, crossing)| Net {
                pins,
                weight,
                crossing,
                nearest: false,
            })
            .chain(affinities.into_iter().map(|(pins, weight)| Net {
                pins,
                weight,
                crossing: false,
                nearest: true,
            }))
            .collect();
        let mut inner = Problem::new(
            parts,
            pins,
            nets,
            Outline { outers, holes },
            gap,
            w_hpwl,
            w_cross,
        );
        if let Some(cl) = clusters {
            inner.set_clusters(cl);
        }
        if let Some(rep) = repulsions {
            inner.set_repulsions(rep);
        }
        if let Some(obs) = side_obstacles {
            inner.set_side_obstacles(
                obs.into_iter()
                    .map(|(x0, y0, x1, y1, side)| (Rect { x0, y0, x1, y1 }, side))
                    .collect(),
            );
        }
        if let Some(rg) = reg_groups {
            inner.set_regularity(rg, w_reg);
        }
        if let Some(exempt) = reg_axis_exempt {
            inner.set_reg_axis_exempt(exempt);
        }
        if let Some(pts) = polarity_terms {
            inner.set_polarity_terms(
                pts.into_iter()
                    .map(|(part, sig_pin, gnd_pin, targets, weight)| PolarityTerm {
                        part,
                        sig_pin,
                        gnd_pin,
                        targets,
                        weight,
                    })
                    .collect(),
            );
        }
        if let Some(chs) = chain_terms {
            inner.set_chain_terms(
                chs.into_iter()
                    .map(|(parts, hop_pins, weight, rf_inline)| ChainTerm {
                        parts,
                        hop_pins,
                        weight,
                        rf_inline,
                    })
                    .collect(),
            );
        }
        if let Some(mps) = matched_pairs {
            inner.set_matched_pairs(
                mps.into_iter()
                    .map(|(part_a, part_b, anchor, weight, max_sep_mm)| MatchedPairTerm {
                        part_a,
                        part_b,
                        anchor,
                        weight,
                        max_sep_mm,
                    })
                    .collect(),
            );
        }
        if let Some(fzs) = front_zones {
            let blockers = front_blockers.unwrap_or_default();
            inner.set_front_zones(
                fzs.into_iter()
                    .map(|(ic_part, x0, y0, x1, y1, exempt, weight)| {
                        (ic_part, Rect { x0, y0, x1, y1 }, exempt, weight)
                    })
                    .collect(),
                blockers,
            );
            if (front_ic_mutual_scale - 1.0).abs() > 1e-12 {
                inner.set_front_ic_mutual_scale(front_ic_mutual_scale);
            }
        }
        if let Some(vgs) = via_gap_terms {
            if via_gap_3site {
                inner.set_via_gap_3site(true);
            }
            inner.set_via_gap_terms(vgs);
        }
        if let Some(hzs) = height_zones {
            let phs = part_heights.unwrap_or_default();
            inner.set_height_zones(
                phs,
                hzs.into_iter()
                    .map(|(x0, y0, x1, y1, side, max_h)| (Rect { x0, y0, x1, y1 }, side, max_h))
                    .collect(),
            );
        }
        if let Some(dts) = domain_terms {
            let hard_flags = domain_hard.unwrap_or_default();
            inner.set_domain_terms(
                dts.into_iter()
                    .enumerate()
                    .map(|(idx, (part, rings, target_pins, include_center, weight))| DomainTerm {
                        part,
                        rings,
                        target_pins,
                        include_center,
                        weight,
                        hard: hard_flags.get(idx).copied().unwrap_or(false),
                    })
                    .collect(),
            );
        }
        Ok(PlacementProblem { inner })
    }

    fn positions(&self) -> Vec<(f64, f64, u8)> {
        self.inner.parts.iter().map(|p| (p.x, p.y, p.r)).collect()
    }

    fn set_positions(&mut self, poses: Vec<(f64, f64, u8)>) -> PyResult<()> {
        if poses.len() != self.inner.parts.len() {
            return Err(pyo3::exceptions::PyValueError::new_err("one pose per part"));
        }
        for (p, (x, y, r)) in self.inner.parts.iter_mut().zip(poses) {
            p.x = x;
            p.y = y;
            p.r = r & 3;
        }
        self.inner.rebuild();
        Ok(())
    }

    fn cost(&self) -> HashMap<String, f64> {
        HashMap::from([
            ("hpwl".to_string(), self.inner.hpwl()),
            ("crossings".to_string(), self.inner.crossings() as f64),
            ("regularity".to_string(), self.inner.regularity_cost()),
            ("polarity".to_string(), self.inner.polarity_cost()),
            ("chains".to_string(), self.inner.chain_cost()),
            ("matched_pairs".to_string(), self.inner.pair_cost()),
            ("fronts".to_string(), self.inner.front_cost()),
            ("via_gap".to_string(), self.inner.via_gap_cost()),
            ("domain".to_string(), self.inner.domain_cost()),
            ("total".to_string(), self.inner.cost()),
        ])
    }

    fn illegal_parts(&mut self) -> Vec<usize> {
        self.inner.illegal_parts()
    }

    /// S4. `first` lists parts to place before the rest (a retry for parts that found no room).
    #[pyo3(signature = (step=0.25, max_radius=50.0, first=Vec::new()))]
    fn legalize(&mut self, py: Python<'_>, step: f64, max_radius: f64, first: Vec<usize>) -> Vec<usize> {
        py.detach(|| sa::legalize(&mut self.inner, step, max_radius, &first))
    }

    #[pyo3(signature = (iterations, seed, r0, r1, t0=0.0, swap=true))]
    #[allow(clippy::too_many_arguments)]
    fn anneal(
        &mut self,
        py: Python<'_>,
        iterations: usize,
        seed: u64,
        r0: f64,
        r1: f64,
        t0: f64,
        swap: bool,
    ) -> HashMap<String, f64> {
        let s = py.detach(|| sa::anneal(&mut self.inner, iterations, seed, r0, r1, t0, swap));
        HashMap::from([
            ("iterations".to_string(), s.iterations as f64),
            ("accepted".to_string(), s.accepted as f64),
            ("illegal".to_string(), s.illegal as f64),
            ("start_cost".to_string(), s.start_cost),
            ("best_cost".to_string(), s.best_cost),
            ("t0".to_string(), s.t0),
        ])
    }

    #[pyo3(signature = (iterations, seed, r0, r1, t0=0.0))]
    fn anneal_soft_tunnel(
        &mut self,
        py: Python<'_>,
        iterations: usize,
        seed: u64,
        r0: f64,
        r1: f64,
        t0: f64,
    ) -> HashMap<String, f64> {
        let s = py.detach(|| sa::anneal_soft_tunnel(&mut self.inner, iterations, seed, r0, r1, t0));
        HashMap::from([
            ("iterations".to_string(), s.iterations as f64),
            ("accepted".to_string(), s.accepted as f64),
            ("illegal".to_string(), s.illegal as f64),
            ("start_cost".to_string(), s.start_cost),
            ("best_cost".to_string(), s.best_cost),
            ("t0".to_string(), s.t0),
        ])
    }

    fn rail_snap_pass(&mut self, py: Python<'_>) -> usize {
        py.detach(|| sa::rail_snap_pass(&mut self.inner))
    }

    /// Seconds per full cost evaluation (rebuild of every cache), averaged over `repeats` (plan F1 speed gate).
    fn bench_full_cost(&mut self, repeats: usize) -> f64 {
        let t = Instant::now();
        for _ in 0..repeats.max(1) {
            self.inner.rebuild();
        }
        t.elapsed().as_secs_f64() / repeats.max(1) as f64
    }

    /// MST edges of net `n` at the current poses (parity tests with the Python reference).
    fn mst(&self, n: usize) -> Vec<((f64, f64), (f64, f64))> {
        self.inner.mst(n)
    }
}

/// Grid A* for S6a: `blocked` is nl*ny*nx bytes (layer-major), `via_ok` ny*nx bytes; cells are (x, y, layer).
#[pyfunction]
#[pyo3(signature = (nx, ny, nl, blocked, via_ok, starts, goals, via_cost, turn45, turn90, max_expansions=20_000_000))]
#[allow(clippy::too_many_arguments)]
fn grid_astar(py: Python<'_>, nx: usize, ny: usize, nl: usize, blocked: &[u8], via_ok: &[u8],
              starts: Vec<(usize, usize, usize)>, goals: Vec<(usize, usize, usize)>,
              via_cost: f64, turn45: f64, turn90: f64, max_expansions: usize)
              -> PyResult<Option<Vec<(usize, usize, usize)>>> {
    if blocked.len() != nx * ny * nl || via_ok.len() != nx * ny {
        return Err(pyo3::exceptions::PyValueError::new_err("grid sizes do not match nx, ny, nl"));
    }
    let grid = grid_route::Grid { nx, ny, nl, blocked, via_ok };
    let costs = grid_route::Costs { via: via_cost, turn45, turn90 };
    Ok(py.detach(|| grid_route::astar(&grid, &starts, &goals, &costs, max_expansions)))
}

/// Local-window dual-order sequential A* escape witness (Phase 1B).
#[pyfunction]
#[pyo3(signature = (nx, ny, nl, blocked, via_ok, pin_starts, inflate_cells=1, via_cost=5.0, turn45=0.2, turn90=0.5, max_expansions_per_pin=12000))]
#[allow(clippy::too_many_arguments)]
fn grid_escape_witness<'py>(
    py: Python<'py>,
    nx: usize,
    ny: usize,
    nl: usize,
    blocked: &[u8],
    via_ok: &[u8],
    pin_starts: Vec<Vec<(usize, usize, usize)>>,
    inflate_cells: usize,
    via_cost: f64,
    turn45: f64,
    turn90: f64,
    max_expansions_per_pin: usize,
) -> PyResult<Bound<'py, pyo3::types::PyDict>> {
    if blocked.len() != nx * ny * nl || via_ok.len() != nx * ny {
        return Err(pyo3::exceptions::PyValueError::new_err(
            "grid sizes do not match nx, ny, nl",
        ));
    }
    let costs = grid_route::Costs {
        via: via_cost,
        turn45,
        turn90,
    };
    let res = py.detach(|| {
        grid_route::escape_witness_local(
            nx,
            ny,
            nl,
            blocked,
            via_ok,
            &pin_starts,
            inflate_cells,
            &costs,
            max_expansions_per_pin,
        )
    });
    let dict = pyo3::types::PyDict::new(py);
    dict.set_item("escaped_shortest_first", res.escaped_shortest_first)?;
    dict.set_item("escaped_longest_first", res.escaped_longest_first)?;
    dict.set_item("blocked_shortest_first", res.blocked_shortest_first)?;
    dict.set_item("blocked_longest_first", res.blocked_longest_first)?;
    dict.set_item("blocked_both", res.blocked_both)?;
    Ok(dict)
}

/// Phase 2: Persistent 1 mm tiled obstacle field & bidirectional A* router (zero Python bitmap rasterization).
#[pyclass]
struct TiledGridRouter {
    field: grid_route::TiledObstacleField,
}

#[pymethods]
impl TiledGridRouter {
    #[new]
    #[pyo3(signature = (origin_x, origin_y, res_mm, nx, ny, nl, tile_mm=1.0))]
    fn new(
        origin_x: f32,
        origin_y: f32,
        res_mm: f32,
        nx: usize,
        ny: usize,
        nl: usize,
        tile_mm: f32,
    ) -> Self {
        Self {
            field: grid_route::TiledObstacleField::new(
                origin_x, origin_y, res_mm, nx, ny, nl, tile_mm,
            ),
        }
    }

    fn set_board_inner_bounds(&mut self, x0: f32, y0: f32, x1: f32, y1: f32) {
        self.field.set_board_inner_bounds(x0, y0, x1, y1);
    }

    fn add_circle(&mut self, x: f32, y: f32, r: f32, layer_mask: u32, net_id: i32) {
        self.field.add_circle(x, y, r, layer_mask, net_id);
    }

    fn add_rect(&mut self, x0: f32, y0: f32, x1: f32, y1: f32, layer_mask: u32, net_id: i32) {
        self.field.add_rect(x0, y0, x1, y1, layer_mask, net_id);
    }

    #[allow(clippy::too_many_arguments)]
    fn add_oriented_rect(
        &mut self,
        cx: f32,
        cy: f32,
        hx: f32,
        hy: f32,
        angle_deg: f32,
        layer_mask: u32,
        net_id: i32,
    ) {
        self.field
            .add_oriented_rect(cx, cy, hx, hy, angle_deg, layer_mask, net_id);
    }

    #[allow(clippy::too_many_arguments)]
    fn add_segment(
        &mut self,
        x0: f32,
        y0: f32,
        x1: f32,
        y1: f32,
        half_w: f32,
        layer_mask: u32,
        net_id: i32,
    ) {
        self.field
            .add_segment(x0, y0, x1, y1, half_w, layer_mask, net_id);
    }

    fn add_drill_hole(&mut self, x: f32, y: f32, drill_r: f32, net_id: i32) {
        self.field.add_drill_hole(x, y, drill_r, net_id);
    }

    fn obstacle_count(&self) -> usize {
        self.field.obstacle_count()
    }

    #[allow(clippy::too_many_arguments)]
    #[pyo3(signature = (x, y, via_radius_mm, drill_radius_mm, clearance_mm, hole_clearance_mm, net_id=-1, spanned_layer_mask=u32::MAX))]
    fn via_clear_at(
        &self,
        x: f32,
        y: f32,
        via_radius_mm: f32,
        drill_radius_mm: f32,
        clearance_mm: f32,
        hole_clearance_mm: f32,
        net_id: i32,
        spanned_layer_mask: u32,
    ) -> bool {
        self.field.via_clear_at(
            x,
            y,
            via_radius_mm,
            drill_radius_mm,
            clearance_mm,
            hole_clearance_mm,
            net_id,
            spanned_layer_mask,
        )
    }

    #[allow(clippy::too_many_arguments)]
    #[pyo3(signature = (
        starts,
        goals,
        net_id=-1,
        nominal_width_mm=0.20,
        min_track_width_mm=0.10,
        clearance_mm=0.15,
        via_diameter_mm=0.50,
        via_drill_mm=0.25,
        hole_clearance_mm=0.25,
        allow_via=true,
        allowed_layer_mask=u32::MAX,
        free_exit_mm=0.20,
        neckdown_dist_mm=1.0,
        allow_pinch_neckdown=true,
        neckdown_penalty=0.6,
        bidirectional=true,
        reverse_from_goal=true,
        heuristic_weight=1.15,
        via_cost=40.0,
        turn45_cost=2.0,
        turn90_cost=6.0,
        max_expansions=500_000,
    ))]
    fn route<'py>(
        &self,
        py: Python<'py>,
        starts: Vec<(usize, usize, usize)>,
        goals: Vec<(usize, usize, usize)>,
        net_id: i32,
        nominal_width_mm: f32,
        min_track_width_mm: f32,
        clearance_mm: f32,
        via_diameter_mm: f32,
        via_drill_mm: f32,
        hole_clearance_mm: f32,
        allow_via: bool,
        allowed_layer_mask: u32,
        free_exit_mm: f32,
        neckdown_dist_mm: f32,
        allow_pinch_neckdown: bool,
        neckdown_penalty: f32,
        bidirectional: bool,
        reverse_from_goal: bool,
        heuristic_weight: f32,
        via_cost: f32,
        turn45_cost: f32,
        turn90_cost: f32,
        max_expansions: usize,
    ) -> PyResult<Option<Bound<'py, pyo3::types::PyDict>>> {
        let query = grid_route::TiledRouteQuery {
            net_id,
            nominal_width_mm,
            min_track_width_mm,
            clearance_mm,
            via_diameter_mm,
            via_drill_mm,
            hole_clearance_mm,
            allow_via,
            allowed_layer_mask,
            free_exit_mm,
            neckdown_dist_mm,
            allow_pinch_neckdown,
            neckdown_penalty,
            bidirectional,
            reverse_from_goal,
            heuristic_weight,
            via_cost,
            turn45_cost,
            turn90_cost,
            max_expansions,
        };
        let res = py.detach(|| grid_route::tiled_astar(&self.field, &starts, &goals, &query));
        let Some(r) = res else {
            return Ok(None);
        };
        let dict = pyo3::types::PyDict::new(py);
        dict.set_item("path", r.path)?;
        dict.set_item("narrowed_cells", r.narrowed_cells)?;
        dict.set_item("vias", r.vias)?;
        dict.set_item("expansions", r.expansions)?;
        dict.set_item("cost", r.cost)?;
        Ok(Some(dict))
    }
}

/// Coarse-grid PathFinder congestion estimator (plan F5).
#[pyfunction]
#[pyo3(signature = (nx, ny, cap_h, cap_v, nets, iterations=8, history_inc=0.5, present_fac=1.0, present_mult=1.5))]
#[allow(clippy::too_many_arguments)]
fn pathfinder_estimate<'py>(
    py: Python<'py>,
    nx: usize,
    ny: usize,
    cap_h: Vec<f64>,
    cap_v: Vec<f64>,
    nets: Vec<Vec<(usize, usize)>>,
    iterations: usize,
    history_inc: f64,
    present_fac: f64,
    present_mult: f64,
) -> PyResult<Bound<'py, pyo3::types::PyDict>> {
    let res = py.detach(|| {
        pathfinder::estimate(
            nx,
            ny,
            &cap_h,
            &cap_v,
            &nets,
            iterations,
            history_inc,
            present_fac,
            present_mult,
        )
    })
    .map_err(pyo3::exceptions::PyValueError::new_err)?;
    let dict = pyo3::types::PyDict::new(py);
    dict.set_item("total_overflow", res.total_overflow)?;
    dict.set_item("max_overflow", res.max_overflow)?;
    dict.set_item("overflowed_edges", res.overflowed_edges)?;
    dict.set_item("peak_utilization", res.peak_utilization)?;
    dict.set_item("congestion_energy", res.congestion_energy)?;
    dict.set_item("total_wirelength_cells", res.total_wirelength_cells)?;
    dict.set_item("routed_connections", res.routed_connections)?;
    dict.set_item("unrouted_connections", res.unrouted_connections)?;
    dict.set_item("iterations_run", res.iterations_run)?;
    dict.set_item("cell_overflow", res.cell_overflow)?;
    dict.set_item("congestion_score", res.congestion_score)?;
    Ok(dict)
}

#[pymodule]
fn _core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    m.add_function(wrap_pyfunction!(hpwl, m)?)?;
    m.add_function(wrap_pyfunction!(grid_astar, m)?)?;
    m.add_function(wrap_pyfunction!(grid_escape_witness, m)?)?;
    m.add_function(wrap_pyfunction!(pathfinder_estimate, m)?)?;
    m.add_class::<PlacementProblem>()?;
    m.add_class::<TiledGridRouter>()?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hpwl_of_two_nets() {
        let xs = [0.0, 3.0, 1.0, 1.0];
        let ys = [0.0, 4.0, 0.0, 2.0];
        let nets = vec![vec![0, 1], vec![2, 3], vec![0]];
        assert_eq!(hpwl_sum(&xs, &ys, &nets).unwrap(), 7.0 + 2.0);
    }

    #[test]
    fn out_of_range_pin_is_an_error() {
        assert!(hpwl_sum(&[0.0], &[0.0], &[vec![0, 5]]).is_err());
    }
}

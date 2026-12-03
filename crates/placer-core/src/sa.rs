// SPDX-License-Identifier: MIT
//! S4 legalization and S5 legality-preserving simulated annealing.

use rand::{Rng, SeedableRng};
use rand_chacha::ChaCha8Rng;

use crate::geom::placed_rect;
use crate::problem::Problem;

/// Place movable parts, largest first, at the nearest legal position to their current pose.
///
/// Fixed parts are obstacles from the start.  Positions are searched on rings of
/// `step` around the target, up to `max_radius`; the current rotation is tried
/// first, then the others.  Rings are clamped to the board outline bounding box
/// and use a progressive stride beyond 30 rings to keep large-board retries fast
/// while staying exact near the target.  Returns the parts that found no legal
/// position (left at their target).  Caches are rebuilt at the end.
pub fn legalize(p: &mut Problem, step: f64, max_radius: f64, first: &[usize]) -> Vec<usize> {
    let mut order: Vec<usize> = (0..p.parts.len()).filter(|&i| !p.parts[i].fixed).collect();
    order.sort_by(|&a, &b| {
        let area = |i: usize| p.parts[i].local.area();
        let pa = !first.contains(&a);
        let pb = !first.contains(&b);
        pa.cmp(&pb).then(area(b).partial_cmp(&area(a)).unwrap()).then(a.cmp(&b))
    });
    for &i in &order {
        p.set_placed(i, false);
    }
    let k_max = (max_radius / step).ceil() as i64;
    let bounds = p.outline_bounds();
    let has_bounds = bounds.x0.is_finite() && bounds.x1 > bounds.x0 && bounds.y1 > bounds.y0;
    let mut ring_buf: Vec<(i64, i64)> = Vec::new();
    let mut failed = Vec::new();
    for &i in &order {
        let (tx, ty, tr) = (p.parts[i].x, p.parts[i].y, p.parts[i].r);
        let mut rotations = vec![tr];
        if p.parts[i].can_rotate {
            rotations.extend((1..4).map(|d| (tr + d) & 3));
        }
        let mut found = false;
        'rot: for &r in &rotations {
            p.parts[i].r = r;
            let (min_x, max_x, min_y, max_y, k_start, k_limit) = if has_bounds {
                let lr = placed_rect(&p.parts[i].local, 0.0, 0.0, r);
                let min_x = bounds.x0 - lr.x0;
                let max_x = bounds.x1 - lr.x1;
                let min_y = bounds.y0 - lr.y0;
                let max_y = bounds.y1 - lr.y1;
                if min_x > max_x + 1e-6 || min_y > max_y + 1e-6 {
                    continue;
                }
                let out_d = 0.0_f64
                    .max(min_x - tx)
                    .max(tx - max_x)
                    .max(min_y - ty)
                    .max(ty - max_y);
                let far_d = (tx - min_x)
                    .abs()
                    .max((max_x - tx).abs())
                    .max((ty - min_y).abs())
                    .max((max_y - ty).abs());
                let ks = ((out_d / step).floor() as i64).max(0);
                let kl = k_max.min((far_d / step).ceil() as i64 + 1);
                (min_x - 1e-3, max_x + 1e-3, min_y - 1e-3, max_y + 1e-3, ks, kl)
            } else {
                (f64::NEG_INFINITY, f64::INFINITY, f64::NEG_INFINITY, f64::INFINITY, 0, k_max)
            };
            let mut k = k_start;
            while k <= k_limit {
                let dk = ring_stride(k);
                fill_clamped_ring(
                    &mut ring_buf,
                    k,
                    dk,
                    tx,
                    ty,
                    step,
                    min_x,
                    max_x,
                    min_y,
                    max_y,
                );
                for &(a, b) in &ring_buf {
                    p.parts[i].x = round3(tx + a as f64 * step);
                    p.parts[i].y = round3(ty + b as f64 * step);
                    if p.legal_at(i, None) {
                        p.set_placed(i, true);
                        found = true;
                        break 'rot;
                    }
                }
                k += dk;
            }
        }
        if !found {
            p.parts[i].x = tx;
            p.parts[i].y = ty;
            p.parts[i].r = tr;
            p.set_placed(i, true);
            failed.push(i);
        }
    }
    p.rebuild();
    failed
}

#[inline]
fn ring_stride(k: i64) -> i64 {
    if k <= 200 {
        1
    } else if k <= 400 {
        2
    } else if k <= 800 {
        4
    } else {
        8
    }
}

#[allow(clippy::too_many_arguments)]
fn fill_clamped_ring(
    out: &mut Vec<(i64, i64)>,
    k: i64,
    dk: i64,
    tx: f64,
    ty: f64,
    step: f64,
    min_x: f64,
    max_x: f64,
    min_y: f64,
    max_y: f64,
) {
    out.clear();
    if k == 0 {
        if tx >= min_x && tx <= max_x && ty >= min_y && ty <= max_y {
            out.push((0, 0));
        }
        return;
    }
    let a_lo = if min_x.is_finite() {
        ((min_x - tx) / step).ceil() as i64
    } else {
        -k
    }
    .max(-k);
    let a_hi = if max_x.is_finite() {
        ((max_x - tx) / step).floor() as i64
    } else {
        k
    }
    .min(k);
    let b_lo = if min_y.is_finite() {
        ((min_y - ty) / step).ceil() as i64
    } else {
        -k
    }
    .max(-k);
    let b_hi = if max_y.is_finite() {
        ((max_y - ty) / step).floor() as i64
    } else {
        k
    }
    .min(k);

    if a_lo <= a_hi {
        for &b in &[-k, k] {
            let y = ty + b as f64 * step;
            if y >= min_y && y <= max_y {
                let mut a = a_lo;
                while a <= a_hi {
                    out.push((a, b));
                    a += dk;
                }
            }
        }
    }
    let inner_b_lo = b_lo.max(-k + 1);
    let inner_b_hi = b_hi.min(k - 1);
    if inner_b_lo <= inner_b_hi {
        for &a in &[-k, k] {
            let x = tx + a as f64 * step;
            if x >= min_x && x <= max_x {
                let mut b = inner_b_lo;
                while b <= inner_b_hi {
                    out.push((a, b));
                    b += dk;
                }
            }
        }
    }
    out.sort_unstable_by_key(|&(a, b)| (a * a + b * b, a, b));
}

#[inline]
fn round3(v: f64) -> f64 {
    (v * 1000.0).round() / 1000.0
}

#[derive(Clone, Debug, Default)]
pub struct AnnealStats {
    pub iterations: usize,
    pub accepted: usize,
    pub illegal: usize,
    pub start_cost: f64,
    pub best_cost: f64,
    pub t0: f64,
}

#[inline]
fn body_center(part: &crate::problem::Part) -> (f64, f64) {
    let r = crate::geom::placed_rect(&part.local, part.x, part.y, part.r);
    (0.5 * (r.x0 + r.x1), 0.5 * (r.y0 + r.y1))
}

#[inline]
fn pose_for_center(part: &crate::problem::Part, cx: f64, cy: f64, rot: u8) -> (f64, f64) {
    let l = crate::geom::placed_rect(&part.local, 0.0, 0.0, rot);
    (
        round3(cx - 0.5 * (l.x0 + l.x1)),
        round3(cy - 0.5 * (l.y0 + l.y1)),
    )
}

/// Legality-preserving annealing: every accepted state is legal (requires a legal start).
pub fn anneal(
    p: &mut Problem,
    iters: usize,
    seed: u64,
    r0: f64,
    r1: f64,
    t0: f64,
    swap: bool,
) -> AnnealStats {
    let movable: Vec<usize> = (0..p.parts.len()).filter(|&i| !p.parts[i].fixed).collect();
    let mut stats = AnnealStats {
        start_cost: p.cost(),
        best_cost: p.cost(),
        ..Default::default()
    };
    if movable.is_empty() || iters == 0 {
        return stats;
    }
    let mut rng = ChaCha8Rng::seed_from_u64(seed);
    let t0 = if t0 > 0.0 {
        t0
    } else {
        estimate_t0(p, &movable, &mut rng, r0)
    };
    stats.t0 = t0;
    let t_end = t0 * 1e-4;
    let mut best: Vec<(f64, f64, u8)> = p.parts.iter().map(|q| (q.x, q.y, q.r)).collect();
    let mut movable_by_side: [Vec<usize>; 2] = [Vec::new(), Vec::new()];
    for &m in &movable {
        let s = (p.parts[m].side as usize).min(1);
        movable_by_side[s].push(m);
    }
    let n_parts = p.parts.len();
    let mut affinity_nets: Vec<Vec<usize>> = vec![Vec::new(); n_parts];
    for (ni, net) in p.nets.iter().enumerate() {
        if net.nearest && net.pins.len() >= 2 {
            let owner = p.pins[net.pins[0]].part;
            if !p.parts[owner].fixed {
                affinity_nets[owner].push(ni);
            }
        }
    }
    let mut part_cluster: Vec<Option<usize>> = vec![None; n_parts];
    for (ci, cl) in p.clusters.iter().enumerate() {
        if let Some(&anchor) = cl.first()
            && anchor < n_parts
            && !p.parts[anchor].fixed
            && cl.len() >= 2
        {
            part_cluster[anchor] = Some(ci);
        }
    }
    // Coupled movable same-side matched pairs for atomic pair-translate / pair-rotate / P-N swap.
    let mut part_pair_partner: Vec<Option<usize>> = vec![None; n_parts];
    for mp in &p.matched_pairs {
        let (a, b) = (mp.part_a, mp.part_b);
        if a < n_parts
            && b < n_parts
            && a != b
            && !p.parts[a].fixed
            && !p.parts[b].fixed
            && p.parts[a].side == p.parts[b].side
        {
            part_pair_partner[a].get_or_insert(b);
            part_pair_partner[b].get_or_insert(a);
        }
    }
    let mut group_moves: Vec<(usize, f64, f64, u8)> = Vec::with_capacity(16);
    let mut undos = Vec::with_capacity(16);
    for k in 0..iters {
        let f = k as f64 / iters as f64;
        let t = t0 * (t_end / t0).powf(f);
        let radius = r0 * (r1 / r0).powf(f);
        let i = movable[rng.random_range(0..movable.len())];
        let before = p.cost();
        // Temperature-phased move sampling:
        // Early (f < 0.35): favor swaps, cluster moves, and affinity jumps to resolve global topology.
        // Late  (f >= 0.65): favor fine local translation, polarity/orientation rotations, peer-align, and pair alignment.
        let roll = rng.random_range(0..20u8);
        let kind: u8 = if f < 0.35 {
            match roll {
                0..=2 => 4,  // cluster move (15%)
                3..=4 => 5,  // affinity jump (10%)
                5..=6 => 6,  // matched-pair coupled move (or translate) (10%)
                7..=12 => 0, // translate (30%)
                13..=14 => 7,// rotate (10%)
                _ => 8,      // swap (25%)
            }
        } else if f >= 0.65 {
            match roll {
                0 => 4,      // cluster move (5%)
                1 => 5,      // affinity jump (5%)
                2..=4 => 3,  // peer-align (15%)
                5..=7 => 6,  // matched-pair coupled move (or translate) (15%)
                8..=13 => 0, // fine local translate (30%)
                14..=17 => 7,// rotation / polarity refinement (20%)
                _ => 8,      // swap (10%)
            }
        } else {
            roll / 2 // balanced 0..=9 mid-schedule
        };
        let (x, y, r) = (p.parts[i].x, p.parts[i].y, p.parts[i].r);
        undos.clear();
        if kind == 6 && part_pair_partner[i].is_some() {
            // Coupled matched-pair operator: translate together, align rotation together, or swap P/N.
            let j = part_pair_partner[i].unwrap();
            let op = rng.random_range(0..4u8);
            if op < 2 {
                // Coupled translation preserving relative pair geometry.
                let dx = round3(rng.random_range(-radius..=radius));
                let dy = round3(rng.random_range(-radius..=radius));
                group_moves.clear();
                group_moves.push((i, round3(x + dx), round3(y + dy), r));
                group_moves.push((j, round3(p.parts[j].x + dx), round3(p.parts[j].y + dy), p.parts[j].r));
                stats.iterations += 1;
                if !p.can_place_group(&group_moves) {
                    stats.illegal += 1;
                    continue;
                }
                for &(m, nx, ny, nr) in &group_moves {
                    undos.push(p.apply_pose(m, nx, ny, nr));
                }
            } else if op == 2 && p.parts[i].can_rotate && p.parts[j].can_rotate {
                // Coupled identical rotation around each member's body center.
                let nr = (r + rng.random_range(1..4u8)) & 3;
                let (cix, ciy) = body_center(&p.parts[i]);
                let (cjx, cjy) = body_center(&p.parts[j]);
                let (nxi, nyi) = pose_for_center(&p.parts[i], cix, ciy, nr);
                let (nxj, nyj) = pose_for_center(&p.parts[j], cjx, cjy, nr);
                group_moves.clear();
                group_moves.push((i, nxi, nyi, nr));
                group_moves.push((j, nxj, nyj, nr));
                stats.iterations += 1;
                if !p.can_place_group(&group_moves) {
                    stats.illegal += 1;
                    continue;
                }
                for &(m, nx, ny, mnr) in &group_moves {
                    undos.push(p.apply_pose(m, nx, ny, mnr));
                }
            } else {
                // P/N position swap preserving identical rotation.
                let (cix, ciy) = body_center(&p.parts[i]);
                let (cjx, cjy) = body_center(&p.parts[j]);
                let rj = p.parts[j].r;
                let (nxi, nyi) = pose_for_center(&p.parts[i], cjx, cjy, r);
                let (nxj, nyj) = pose_for_center(&p.parts[j], cix, ciy, rj);
                stats.iterations += 1;
                if !p.can_swap(i, nxi, nyi, r, j, nxj, nyj, rj) {
                    stats.illegal += 1;
                    continue;
                }
                undos.push(p.apply_pose(i, nxi, nyi, r));
                undos.push(p.apply_pose(j, nxj, nyj, rj));
            }
        } else if kind == 4 && part_cluster[i].is_some() {
            // Soft cluster move: translate or rigid-rotate anchor + tightly coupled movable children atomically.
            let cid = part_cluster[i].unwrap();
            group_moves.clear();
            let do_rotate = p.parts[i].can_rotate && rng.random_bool(0.5);
            if do_rotate {
                let dr = rng.random_range(1..4u8);
                let (acx, acy) = body_center(&p.parts[i]);
                let mut valid_rot = true;
                for &m in &p.clusters[cid] {
                    if p.parts[m].fixed {
                        continue;
                    }
                    if !p.parts[m].can_rotate {
                        valid_rot = false;
                        break;
                    }
                    let (mcx, mcy) = body_center(&p.parts[m]);
                    let (rdx, rdy) = crate::geom::rot90(mcx - acx, mcy - acy, dr);
                    let nr = (p.parts[m].r + dr) & 3;
                    let (nx, ny) = pose_for_center(&p.parts[m], acx + rdx, acy + rdy, nr);
                    group_moves.push((m, nx, ny, nr));
                }
                if !valid_rot || group_moves.is_empty() {
                    continue;
                }
            } else {
                let dx = round3(rng.random_range(-radius..=radius));
                let dy = round3(rng.random_range(-radius..=radius));
                for &m in &p.clusters[cid] {
                    if !p.parts[m].fixed {
                        group_moves.push((m, round3(p.parts[m].x + dx), round3(p.parts[m].y + dy), p.parts[m].r));
                    }
                }
                if group_moves.is_empty() {
                    continue;
                }
            }
            stats.iterations += 1;
            if !p.can_place_group(&group_moves) {
                stats.illegal += 1;
                continue;
            }
            for &(m, nx, ny, nr) in &group_moves {
                undos.push(p.apply_pose(m, nx, ny, nr));
            }
        } else if kind == 5 && !affinity_nets[i].is_empty() {
            // Connected-target affinity jump: lets trapped decaps/crystals hop over IC bodies.
            let affs = &affinity_nets[i];
            let ni = affs[rng.random_range(0..affs.len())];
            let pins = &p.nets[ni].pins;
            let tpin = pins[1 + rng.random_range(0..(pins.len() - 1))];
            let (tx, ty) = p.pin_xy(tpin);
            let jr = radius.clamp(0.5, 3.0);
            let nr = if p.parts[i].can_rotate {
                rng.random_range(0..4u8)
            } else {
                r
            };
            let cx = tx + rng.random_range(-jr..=jr);
            let cy = ty + rng.random_range(-jr..=jr);
            let (nx, ny) = pose_for_center(&p.parts[i], cx, cy, nr);
            stats.iterations += 1;
            if !p.can_place_at(i, nx, ny, nr, None) {
                stats.illegal += 1;
                continue;
            }
            undos.push(p.apply_pose(i, nx, ny, nr));
        } else if (kind == 3 || (kind == 2 && f >= 0.55))
            && f >= 0.25
            && p.w_reg > 0.0
            && p.reg_groups.get(i).copied().unwrap_or(0) > 0
            && p.reg_members[p.reg_groups[i] as usize].len() >= 2
        {
            // Peer-align move: snap passive X or Y onto a nearby same-group peer (and align axis).
            let g = p.reg_groups[i] as usize;
            let members = &p.reg_members[g];
            let mut best_peer = None;
            let mut best_d2 = 100.0_f64; // within 10.0 mm bank alignment radius
            for &m in members {
                if m == i {
                    continue;
                }
                let dx = p.parts[m].x - x;
                let dy = p.parts[m].y - y;
                let d2 = dx * dx + dy * dy;
                if d2 <= best_d2 && (best_peer.is_none() || rng.random_bool(0.35)) {
                    best_d2 = d2;
                    best_peer = Some(m);
                }
            }
            let j = best_peer.unwrap_or_else(|| {
                let idx = rng.random_range(0..(members.len() - 1));
                if members[idx] == i {
                    members[members.len() - 1]
                } else {
                    members[idx]
                }
            });
            let (jx, jy, jr) = (p.parts[j].x, p.parts[j].y, p.parts[j].r);
            let snap_x = if (jx - x).abs() <= (jy - y).abs() {
                rng.random_bool(0.75)
            } else {
                rng.random_bool(0.25)
            };
            let jit = if rng.random_bool(0.55) { 0.0 } else { radius.min(1.2) };
            let (nx, ny) = if snap_x {
                let ty = if jit == 0.0 { y } else { round3(y + rng.random_range(-jit..=jit)) };
                let ty = if f >= 0.70 && rng.random_bool(0.50) { (ty * 4.0).round() / 4.0 } else { ty };
                (jx, ty)
            } else {
                let tx = if jit == 0.0 { x } else { round3(x + rng.random_range(-jit..=jit)) };
                let tx = if f >= 0.70 && rng.random_bool(0.50) { (tx * 4.0).round() / 4.0 } else { tx };
                (tx, jy)
            };
            let nr = if p.parts[i].can_rotate
                && !p.reg_axis_exempt.get(i).copied().unwrap_or(false)
                && rng.random_bool(0.85)
            {
                (jr & 1) | (r & 2)
            } else {
                r
            };
            stats.iterations += 1;
            if !p.can_place_at(i, nx, ny, nr, None) {
                stats.illegal += 1;
                continue;
            }
            undos.push(p.apply_pose(i, nx, ny, nr));
        } else if kind < 7 || (kind < 8 && !p.parts[i].can_rotate) || (kind >= 8 && !swap) {
            let nx = round3(x + rng.random_range(-radius..=radius));
            let ny = round3(y + rng.random_range(-radius..=radius));
            stats.iterations += 1;
            if !p.can_place_at(i, nx, ny, r, None) {
                stats.illegal += 1;
                continue;
            }
            undos.push(p.apply_pose(i, nx, ny, r));
        } else if kind < 8 {
            // Body-center-preserving rotation avoids spurious collisions on off-center footprints.
            let nr = (r + rng.random_range(1..4u8)) & 3;
            let (cx, cy) = body_center(&p.parts[i]);
            let (nx, ny) = pose_for_center(&p.parts[i], cx, cy, nr);
            stats.iterations += 1;
            if !p.can_place_at(i, nx, ny, nr, None) {
                stats.illegal += 1;
                continue;
            }
            undos.push(p.apply_pose(i, nx, ny, nr));
        } else {
            let side = (p.parts[i].side as usize).min(1);
            let peers = &movable_by_side[side];
            if peers.len() <= 1 {
                continue;
            }
            let pick = rng.random_range(0..(peers.len() - 1));
            let j = if peers[pick] == i {
                peers[peers.len() - 1]
            } else {
                peers[pick]
            };
            let (cix, ciy) = body_center(&p.parts[i]);
            let (cjx, cjy) = body_center(&p.parts[j]);
            let rj = p.parts[j].r;
            let (nxi, nyi) = pose_for_center(&p.parts[i], cjx, cjy, r);
            let (nxj, nyj) = pose_for_center(&p.parts[j], cix, ciy, rj);
            stats.iterations += 1;
            if p.can_swap(i, nxi, nyi, r, j, nxj, nyj, rj) {
                undos.push(p.apply_pose(i, nxi, nyi, r));
                undos.push(p.apply_pose(j, nxj, nyj, rj));
            } else {
                // Retry center-swap with a 90-deg orientation swap for orthogonal aspect-ratio peers.
                let nri = if p.parts[i].can_rotate { (r + 1) & 3 } else { r };
                let nrj = if p.parts[j].can_rotate { (rj + 1) & 3 } else { rj };
                let (nxi2, nyi2) = pose_for_center(&p.parts[i], cjx, cjy, nri);
                let (nxj2, nyj2) = pose_for_center(&p.parts[j], cix, ciy, nrj);
                if (nri != r || nrj != rj) && p.can_swap(i, nxi2, nyi2, nri, j, nxj2, nyj2, nrj) {
                    undos.push(p.apply_pose(i, nxi2, nyi2, nri));
                    undos.push(p.apply_pose(j, nxj2, nyj2, nrj));
                } else {
                    stats.illegal += 1;
                    continue;
                }
            }
        }
        let delta = p.cost() - before;
        let accept = delta <= 0.0 || rng.random::<f64>() < (-delta / t).exp();
        if accept {
            stats.accepted += 1;
            if p.cost() < stats.best_cost - 1e-12 {
                stats.best_cost = p.cost();
                for (q, b) in p.parts.iter().zip(best.iter_mut()) {
                    *b = (q.x, q.y, q.r);
                }
            }
        } else {
            while let Some(u) = undos.pop() {
                p.undo(u);
            }
        }
    }
    for (q, b) in p.parts.iter_mut().zip(best.iter()) {
        q.x = b.0;
        q.y = b.1;
        q.r = b.2;
    }
    p.rebuild();
    stats.best_cost = p.cost();
    stats
}

/// Phase-1 Soft-Overlap Tunneling SA: lets movable components tunnel past each other inside the
/// board outline under an escalating overlap penalty so dense boards untangle crossings BEFORE
/// strict legalization and Phase-2 hard-legality SA.
pub fn anneal_soft_tunnel(
    p: &mut Problem,
    iters: usize,
    seed: u64,
    r0: f64,
    r1: f64,
    t0: f64,
) -> AnnealStats {
    let movable: Vec<usize> = (0..p.parts.len()).filter(|&i| !p.parts[i].fixed).collect();
    let mut stats = AnnealStats {
        start_cost: p.cost(),
        best_cost: p.cost(),
        ..Default::default()
    };
    if movable.is_empty() || iters == 0 {
        return stats;
    }
    let mut rng = ChaCha8Rng::seed_from_u64(seed ^ 0x50F7_704E_1A55);
    let t0 = if t0 > 0.0 {
        t0
    } else {
        estimate_t0(p, &movable, &mut rng, r0)
    };
    stats.t0 = t0;
    let t_end = t0 * 1e-3;
    let mut total_ovl = p.total_movable_overlap();
    let mut best_pen = p.cost() + 140.0 * total_ovl;
    let mut best: Vec<(f64, f64, u8)> = p.parts.iter().map(|q| (q.x, q.y, q.r)).collect();

    for k in 0..iters {
        let f = k as f64 / iters as f64;
        let t = t0 * (t_end / t0).powf(f);
        let radius = r0 * (r1 / r0).powf(f);
        // Escalating overlap penalty: gentle tunneling early (f=0 -> 6), strong de-overlap late (f=1 -> 140)
        let w_ovl = 6.0 * (140.0_f64 / 6.0).powf(f);
        let i = movable[rng.random_range(0..movable.len())];
        let (x, y, r) = (p.parts[i].x, p.parts[i].y, p.parts[i].r);
        let ovl_before = p.soft_overlap_at(i, x, y, r).unwrap_or(0.0);
        let before_cost = p.cost();
        let kind = rng.random_range(0..10u8);
        let (nx, ny, nr) = if kind < 7 || !p.parts[i].can_rotate {
            (
                round3(x + rng.random_range(-radius..=radius)),
                round3(y + rng.random_range(-radius..=radius)),
                r,
            )
        } else {
            let nr = (r + rng.random_range(1..4u8)) & 3;
            let (cx, cy) = body_center(&p.parts[i]);
            let (tx, ty) = pose_for_center(&p.parts[i], cx, cy, nr);
            (tx, ty, nr)
        };
        stats.iterations += 1;
        let Some(ovl_after) = p.soft_overlap_at(i, nx, ny, nr) else {
            stats.illegal += 1;
            continue;
        };
        let undo = p.apply_pose(i, nx, ny, nr);
        let delta_ovl = ovl_after - ovl_before;
        let delta = (p.cost() - before_cost) + w_ovl * delta_ovl;
        let accept = delta <= 0.0 || rng.random::<f64>() < (-delta / t).exp();
        if accept {
            stats.accepted += 1;
            total_ovl = (total_ovl + delta_ovl).max(0.0);
            let final_pen = p.cost() + 140.0 * total_ovl;
            if final_pen < best_pen - 1e-12 {
                best_pen = final_pen;
                for (q, b) in p.parts.iter().zip(best.iter_mut()) {
                    *b = (q.x, q.y, q.r);
                }
            }
        } else {
            p.undo(undo);
        }
    }
    for (q, b) in p.parts.iter_mut().zip(best.iter()) {
        q.x = b.0;
        q.y = b.1;
        q.r = b.2;
    }
    p.rebuild();
    stats.best_cost = p.cost();
    stats
}

/// Deterministic post-SA Rail-Snap & Local-Axis pass: snaps near-aligned same-group passives
/// (within 0.45 mm of a peer within 10.0 mm) onto exact peer X or Y coordinates and harmonizes
/// local neighbor orientations when strictly legal, precision-preserving, and non-worsening.
pub fn rail_snap_pass(p: &mut Problem) -> usize {
    if p.w_reg <= 0.0 || p.reg_members.len() <= 1 {
        return 0;
    }
    let mut snapped = 0usize;
    let max_snap = 0.45_f64;
    let rad2 = 100.0_f64;
    let coh_rad2 = 64.0_f64;
    let n_groups = p.reg_members.len();
    for _round in 0..2 {
        let mut round_snapped = 0usize;
        for g in 1..n_groups {
            let members = p.reg_members[g].clone();
            if members.len() < 2 {
                continue;
            }
            for &i in &members {
                if p.parts[i].fixed {
                    continue;
                }
                let (ix, iy, ir) = (p.parts[i].x, p.parts[i].y, p.parts[i].r);
                let mut best_cand: Option<(f64, f64, f64)> = None;
                let mut axis_votes = [0usize; 2];
                for &j in &members {
                    if j == i {
                        continue;
                    }
                    let (jx, jy, jr) = (p.parts[j].x, p.parts[j].y, p.parts[j].r);
                    let dx = (jx - ix).abs();
                    let dy = (jy - iy).abs();
                    let d2 = dx * dx + dy * dy;
                    if d2 > rad2 {
                        continue;
                    }
                    if dx > 1e-4 && dx <= max_snap && best_cand.is_none_or(|c| dx < c.2) {
                        best_cand = Some((jx, iy, dx));
                    }
                    if dy > 1e-4 && dy <= max_snap && best_cand.is_none_or(|c| dy < c.2) {
                        best_cand = Some((ix, jy, dy));
                    }
                    if d2 <= coh_rad2 {
                        axis_votes[(jr & 1) as usize] += 1;
                    }
                }
                let cur_r = ir;
                if let Some((nx, ny, _)) = best_cand
                    && p.can_place_at(i, nx, ny, cur_r, None)
                {
                    let before = p.cost();
                    let pol_before = p.polarity_cost();
                    let chain_before = p.chain_cost();
                    let pair_before = p.pair_cost();
                    let front_before = p.front_cost();
                    let vg_before = p.via_gap_cost();
                    let dom_before = p.domain_cost();
                    let undo = p.apply_pose(i, nx, ny, cur_r);
                    let precision_ok = p.polarity_cost() <= pol_before + 1e-9
                        && p.chain_cost() <= chain_before + 1e-9
                        && p.pair_cost() <= pair_before + 1e-9
                        && p.front_cost() <= front_before + 1e-9
                        && p.via_gap_cost() <= vg_before + 1e-9
                        && p.domain_cost() <= dom_before + 1e-9;
                    if precision_ok && p.cost() <= before + 1e-6 {
                        snapped += 1;
                        round_snapped += 1;
                    } else {
                        p.undo(undo);
                    }
                }
                // Local orientation harmonization (strictly guarded against polarity/pair/chain/domain regressions).
                if p.parts[i].can_rotate {
                    let own_ax = (cur_r & 1) as usize;
                    let other_ax = 1 - own_ax;
                    if axis_votes[other_ax] > axis_votes[own_ax] {
                        let (cx, cy) = body_center(&p.parts[i]);
                        let mut best_rot: Option<(f64, f64, u8, f64)> = None;
                        for cand_r in [other_ax as u8, (other_ax as u8) | 2] {
                            let (rx, ry) = pose_for_center(&p.parts[i], cx, cy, cand_r);
                            if !p.can_place_at(i, rx, ry, cand_r, None) {
                                continue;
                            }
                            let before = p.cost();
                            let pol_before = p.polarity_cost();
                            let chain_before = p.chain_cost();
                            let pair_before = p.pair_cost();
                            let front_before = p.front_cost();
                            let vg_before = p.via_gap_cost();
                            let dom_before = p.domain_cost();
                            let undo = p.apply_pose(i, rx, ry, cand_r);
                            let after = p.cost();
                            let ok = p.polarity_cost() <= pol_before + 1e-9
                                && p.chain_cost() <= chain_before + 1e-9
                                && p.pair_cost() <= pair_before + 1e-9
                                && p.front_cost() <= front_before + 1e-9
                                && p.via_gap_cost() <= vg_before + 1e-9
                                && p.domain_cost() <= dom_before + 1e-9
                                && after < before - 1e-6;
                            p.undo(undo);
                            if ok && best_rot.is_none_or(|b| after < b.3) {
                                best_rot = Some((rx, ry, cand_r, after));
                            }
                        }
                        if let Some((rx, ry, nr, _)) = best_rot {
                            let _ = p.apply_pose(i, rx, ry, nr);
                            snapped += 1;
                            round_snapped += 1;
                        }
                    }
                }
            }
        }
        if round_snapped == 0 {
            break;
        }
    }
    snapped
}

fn estimate_t0(p: &mut Problem, movable: &[usize], rng: &mut ChaCha8Rng, r0: f64) -> f64 {
    let mut up = Vec::new();
    for _ in 0..400 {
        let i = movable[rng.random_range(0..movable.len())];
        let (x, y, r) = (p.parts[i].x, p.parts[i].y, p.parts[i].r);
        let before = p.cost();
        let u = p.apply_pose(
            i,
            x + rng.random_range(-r0..=r0),
            y + rng.random_range(-r0..=r0),
            r,
        );
        let d = p.cost() - before;
        p.undo(u);
        if d > 0.0 {
            up.push(d);
        }
    }
    if up.is_empty() {
        1.0
    } else {
        up.iter().sum::<f64>() / up.len() as f64
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::geom::{Outline, Rect};
    use crate::problem::{Net, Part, Pin};

    fn chain(n: usize) -> Problem {
        let local = Rect {
            x0: -1.0,
            y0: -0.5,
            x1: 1.0,
            y1: 0.5,
        };
        let parts: Vec<Part> = (0..n)
            .map(|i| Part {
                local,
                outline_local: local,
                obstacle_local: local,
                sub_rects: Vec::new(),
                cavity_eligible: true,
                opp_local: None,
                side: 0,
                fixed: i == 0,
                can_rotate: true,
                x: 10.0,
                y: 10.0,
                r: 0,
            })
            .collect();
        let pins: Vec<Pin> = (0..n)
            .flat_map(|i| {
                [
                    Pin {
                        part: i,
                        lx: -0.8,
                        ly: 0.0,
                    },
                    Pin {
                        part: i,
                        lx: 0.8,
                        ly: 0.0,
                    },
                ]
            })
            .collect();
        let nets: Vec<Net> = (0..n - 1)
            .map(|i| Net {
                pins: vec![2 * i + 1, 2 * i + 2],
                weight: 1.0,
                crossing: true,
                nearest: false,
            })
            .collect();
        let outline = Outline {
            outers: vec![vec![(0.0, 0.0), (30.0, 0.0), (30.0, 30.0), (0.0, 30.0)]],
            holes: vec![],
        };
        Problem::new(parts, pins, nets, outline, 0.1, 1.0, 5.0)
    }

    #[test]
    fn legalize_then_anneal_stays_legal_and_improves() {
        let mut p = chain(12);
        let failed = legalize(&mut p, 0.25, 20.0, &[]);
        assert!(failed.is_empty());
        assert!(p.illegal_parts().is_empty());
        let start = p.cost();
        let stats = anneal(&mut p, 20_000, 7, 5.0, 0.1, 0.0, true);
        assert!(p.illegal_parts().is_empty());
        assert!(stats.best_cost <= start + 1e-9);
    }

    #[test]
    fn anneal_is_deterministic() {
        let run = || {
            let mut p = chain(10);
            legalize(&mut p, 0.25, 20.0, &[]);
            anneal(&mut p, 5_000, 42, 5.0, 0.1, 0.0, true);
            p.parts.iter().map(|q| (q.x, q.y, q.r)).collect::<Vec<_>>()
        };
        assert_eq!(run(), run());
    }

    #[test]
    fn anneal_fixes_backwards_polarity_and_aligns_matched_pair() {
        use crate::problem::{MatchedPairTerm, PolarityTerm};
        let mut p = chain(4);
        // Part 0 fixed IC at (10,10); Part 1 decap placed backwards (r=2) at (14,10);
        // Parts 2 & 3 matched pair with mismatched rotations (r=0 and r=1).
        p.parts[0].x = 10.0;
        p.parts[0].y = 10.0;
        p.parts[1].x = 14.0;
        p.parts[1].y = 10.0;
        p.parts[1].r = 2;
        p.parts[2].x = 5.0;
        p.parts[2].y = 15.0;
        p.parts[2].r = 0;
        p.parts[3].x = 22.0;
        p.parts[3].y = 22.0;
        p.parts[3].r = 1;
        p.rebuild();
        p.set_polarity_terms(vec![PolarityTerm {
            part: 1,
            sig_pin: 2, // lx=-0.8 on part 1
            gnd_pin: 3, // lx=+0.8 on part 1
            targets: vec![(1, 1.0, 0.0)], // right edge of part 0
            weight: 8.0,
        }]);
        p.set_matched_pairs(vec![MatchedPairTerm {
            part_a: 2,
            part_b: 3,
            anchor: Some(0),
            weight: 4.0,
            max_sep_mm: 4.0,
        }]);
        let start_pol = p.polarity_cost();
        let start_pair = p.pair_cost();
        assert!(start_pol > 8.0);
        let _ = anneal(&mut p, 15_000, 99, 5.0, 0.1, 0.0, true);
        assert!(p.illegal_parts().is_empty());
        assert!(p.polarity_cost() < start_pol - 5.0, "polarity should be fixed by SA");
        assert!(p.pair_cost() < start_pair, "matched pair symmetry should improve");
    }
}

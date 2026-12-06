# Wave 1 Benchmark Run: `phase1_sizing` (`git @ 4eeecb0`)

- **Suite:** `u1_u2_rp2040` (1 boards) | **Router timeout:** `600s` | **Max passes:** `5` | **Route workers:** `1` | **SA flags:** `None`
- **Time-limited (non-deterministic) routes:** `[]` | **Sanitize via wipeouts:** `[]`
- **U1+U2 Summary:** mean coverage = `None%`, median coverage = `None%`, EAI median `lint_raw` = `None` vs Human median = `None`

## Per-Board Routed Results

| Split | Board | Variant | Exits | Coverage | Passes / Stop | DRC New | `routed_quality_v2` | `lint_raw` | Blk Front | Via Pass | Pol Pass | HPWL (mm) | Place/Route (s) |
| :---: | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| GF | `greenfield_40p` | `baseline_s2` | 4/26 | 97.3% | 5 / pass_limit | 0 | 85.39 | 92.22 | 3.5% | 100.0% | 100.0% | 396 | 47.6 / 72.4 |

## Pre-Route Placement Metrics (Strictly Separated from Routed Quality)

| Split | Board | Legal | `pro_score_v2` (pre-route) | Crossings | Polish Fronts | IC Edge Crowd |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: |
| GF | `greenfield_40p` | PASS | 90.77 | 40 | 1 | 0/2 (0%) |

## Edge Proximity & Compactness (EAI vs Human Expert, same outline)

Courtyard = gap between a part's courtyard and the outline; centre = distance of the part origin. Movable, not-edge-by-design parts only (connectors, holes, test points excluded).

| Split | Board | IC min gap (cy) E / X | IC median (centre) E / X | Parts <3 mm E / X | Outer quarter E / X | Hull/board E / X | NN median mm E / X | Side util |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| GF | `greenfield_40p` | 3.89 / 2.50 | 9.87 / 10.97 | 39% / 8% | 28% / 0% | 0.73 / 0.49 | 2.47 / 1.66 | 0.4923 |

## Interfaces on the Saved Board (per pair and per supply domain)

| Split | Board | Pairs connected E / X | Open pairs (engine) | Open pairs (expert placement) | Open supply pads (engine) | Open supply pads (expert placement) |
| :---: | :--- | :---: | :--- | :--- | :--- | :--- |
| GF | `greenfield_40p` | 1/1 / n/a/n/a | - | - | {'GND': 2} | - |

- ICs closer to the edge than the expert's (courtyard gap): **0/0** boards.

## Score Health (does the placement score agree with routed coverage?)

| Signal | Cross-board Spearman r (n) | Paired with expert: agreement (n) |
| :--- | :---: | :---: |
| pro_score_v2 | None (0) | None (0) |
| selector placement_pro_score | None (0) | None (0) |
| selector pf_rcost (lower = better) | None (0) | None (0) |

- cross_board mixes board difficulty into coverage; paired (engine vs expert on the SAME board and router) does not. Decision rule (plan, Phase 3): keep the score only if it agrees with routing.

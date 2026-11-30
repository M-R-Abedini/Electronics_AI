---
description: Deep read-only PCB audit (20-rule EMC/SI/PI/HV/instrumentation lint, silkscreen/assembly DFM, and P9 visual gallery) without modifying any board files.
argument-hint: <path-to-board.kicad_pcb or .PcbDoc>
---

Follow the unified Electronics AI skill (`skills/electronics-ai/SKILL.md`) in **strictly read-only** mode (`P8` — do NOT modify or overwrite the board).

Target: `$ARGUMENTS`

Execute:
1. `placer__inspect(board_path=...)` — report layer stackup, plane continuity, HDI rule conflicts, fixed parts, mechanical clearances, silkscreen/assembly DFM audit, and all `unknowns`.
2. `placer__score(board_path=..., route=false)` — measure exact legality, critical loops, PathFinder congestion, all **20 Lint Rules** (Rules 1–14 Hartley/SI/PI, Rules 15–18 IEC 61010-1 HV outer-layer & prepreg, Rules 19–20 precision instrumentation Seebeck thermal-EMF & AFE crosstalk), and `Pro Score`.
3. `placer__gallery(runs=[...], include_images=true)` (and `placer__diagnose(run=..., include_images=true)` on any hotspots) — visually inspect **Top, Bottom, and `assembly_fab`** renders (`P9`).
4. Report exact measured findings, hard-gate status, visual observations, and prioritized remediation recommendations. (For `.PcbDoc`, use `si_pi__` and `layout__` read-only tools.)

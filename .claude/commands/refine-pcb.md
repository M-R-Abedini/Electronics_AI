---
description: Targeted Safe ECO cluster re-placement or single-part A/B refinement without disturbing healthy copper outside the target scope.
argument-hint: <path-to-board.kicad_pcb or run-id> [refs or goal]
---

Follow the unified Electronics AI skill (`skills/electronics-ai/SKILL.md`), enforcing `P2` (equal conditions), `P4` (evidence-gated changes), `P8` (safe apply), and `P9` (mandatory visual re-verification).

Target & scope: `$ARGUMENTS`

Execute:
1. Run `placer__diagnose(run=..., include_images=true)` (or `placer__inspect` + `placer__score` first if starting from a board file) to isolate exact root causes.
2. For localized multi-part ECOs, run `placer__place_cluster(board_path=..., refs=[...], intent_path=..., preserve_routing="outside_cluster", silkscreen_policy="assembly_only", fab_profile="ipc_standard", seed=0)` so healthy copper outside the cluster is preserved.
3. For surgical single-component moves/rotations, run `placer__refine(run=..., change=..., preview=true)` first, then equal-budget routing (`preview=false`), accepting only strict non-regressing improvements (respecting the `-5.0` Pro Score guardrail on `completion_win`).
4. Re-inspect updated Top + Bottom + `assembly_fab` renders via `placer__gallery(runs=[...], include_images=true)` (`P9`) before proposing `placer__apply`.

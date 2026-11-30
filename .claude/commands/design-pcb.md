---
description: End-to-end deterministic PCB layout, floorplanning, S6a pre-routing, Freerouting, assembly-layer (F.Fab/B.Fab) legend offload, sheet centering, and P9 visual QA via Electronics AI.
argument-hint: <path-to-board.kicad_pcb or project>
---

Follow the unified Electronics AI skill (`skills/electronics-ai/SKILL.md`), enforcing all Non-Negotiable Laws (`P1–P9`), Precedence Law (`placer__*` primary), and `silkscreen_policy="assembly_only"` default.

Target: `$ARGUMENTS`

Execute the full 6-stage KiCad 10 pipeline (or Altium `layout__` pipeline if target is `.PcbDoc`):
1. **Stage 1 (`placer__inspect`):** Check schematic ERC/parity if schematic is present, inspect layers, stackup policy (`needs_decision` -> establish solid GND plane before routing), HDI rule conflicts, mechanical anchors, and active domains (`power-hv`, `precision-analog`, `highspeed-digital`, `rf-lowpower`, `isolation-overlay`).
2. **Stage 2 (`placer__intent_draft` -> `placer__intent_validate`):** Settle verifiable component roles/decap targets/net classes/blocks and validate with zero errors (`P6`).
3. **Stage 3 (`placer__score`):** If revising an existing board, capture baseline metrics and renders under equal conditions (`P2`).
4. **Stage 4 (`placer__place_board`):** Run `floorplan=true, route=true, s6a=true, silkscreen_policy="assembly_only", fab_profile="ipc_standard", seed=0` (preserving any locked designer pre-route copper).
5. **Stage 5 (`placer__gallery` + `placer__diagnose` + `placer__refine`):** Enforce hard gates (`legality_violations == 0`, `drc_router_caused == 0`, `drc_signoff.fab_ready == true`, `lint.critical_errors == 0`), inspect **Top + Bottom + `assembly_fab`** renders (`P9`), and iteratively diagnose/refine any defects.
6. **Stage 6 (`placer__apply` + `center_board_on_sheet()`):** Preview with `dry_run=true`, ask user approval before apply (`in_place=false` default), report `apply_id` for `< 2 s` `placer__revert`, center board on sheet with zone refill + final DRC.

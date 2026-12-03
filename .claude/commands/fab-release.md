---
description: Manufacturer-ready fabrication release package, 4-track independent review, sheet centering, strict DRC/ERC parity, and WAIVERS.md.
argument-hint: <path-to-board.kicad_pcb>
---

Follow `skills/electronics-ai/SKILL.md` and `skills/electronics-ai/references/kicad-pcb/schematic-review-eco-and-fab-release.md`.

Target board: `$ARGUMENTS`

Execute the release checklist without skipping gates:
1. **Schematic Rules & ERC:** Run `kicad_audit_schematic_rules` (12 electrical/BOM/datasheet rules) + `kicad-cli sch erc --severity-all --format json` -> `0` unwaived errors.
2. **Board Centering, Zone Refill & Automated Release Pack:** Run `center_board_on_sheet()` (updating `GridOrigin`/`AuxOrigin`), refill zones, and call `kicad_fab_release` (with `verify_reproducibility=true`, optional `compare_against_gerber_dir` for `scipy.ndimage` Gerber pixel diff, and `git_snapshot=true` for isolated `GIT_INDEX_FILE` archival). Verify `0` unwaived DRC errors, `0` unconnected, `0` dangling tracks/vias, and `0` parity discrepancies.
3. **4-Track Independent Read-Only Review:** Audit (1) Power/HV & Thermal, (2) MCU/SoC/High-Speed, (3) Peripherals/Connectors/Ergonomics, and (4) Physical/DFM/Assembly (`F.Fab`/`B.Fab` + IPC-7351 `15–25 um` cured ink).
4. **Mandatory `P9` Visual Inspection:** Inspect final Top, Bottom, `assembly_fab`, and 3D renders.
5. **Deliverables:** Gerber X2, Excellon PTH/NPTH drills, IPC-2581/ODB++, grouped BOM, CPL pick-and-place CSV, `F.Fab`/`B.Fab` assembly PDF, `WAIVERS.md`, `MANIFEST.json` (SHA-256), and fabrication notes (stackup, impedance, finish, VIPPO/microvia filling if HDI).

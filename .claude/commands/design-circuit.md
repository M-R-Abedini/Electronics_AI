---
description: Evidence-led circuit design from requirements to calculations, SPICE simulation, sourced BOM, and wire-first KiCad/Altium schematic.
argument-hint: <circuit requirements or spec path>
---

Follow `skills/electronics-ai/SKILL.md` and `skills/electronics-ai/references/circuit-design/workflow.md` (or `references/altium-pcb/altium-workflow.md` if targeting Altium Designer).

Brief / target: `$ARGUMENTS`

Execute:
1. **Focused Intake & Safety Gate:** Clarify critical specs (supply, load, accuracy/bandwidth, environment, SMD/THT, safety/isolation). Stop and require explicit standards for mains/HV (`> 60 V DC` or `> 30 V AC`), isolation barriers, BMS, medical, or RF power.
2. **Evidence-Backed Global + Iran Part Selection & Dual-Currency BOM:** Verify MPN, package, pinout, and ratings from primary datasheets; check Tehran local stock (Lion Electronic + Javan Electronic + ISEE) and Global stock via `part_hub_refresh_iran_index`, `part_hub_search_iran`, `part_hub_audit_bom_dual_currency` (IRR/TOMAN + CNY PreOrder + USD separated cleanly), `part_hub_find_substitutes` (121 rules + `footprint_land_only` land check), and `supply__search_jlcpcb_lcsc`.
3. **Calculations, Spec & Crash-Isolated SPICE:** Build normalized JSON spec (`schemas/design-spec.schema.json`), calculate with `scripts/circuit_calc.py` / `mna.py` / `optimize.py`, and verify with `kicad_spice_simulate_isolated` (crash-isolated `ngspice.dll` subprocess in a Windows Job Object supporting raw `.op`/`.dc`/`.ac`/`.tran` + `TH_MIN_MAX`, `.param` sweeps, and Middlebrook/Tian stability loop gain).
4. **Wires-First Schematic Generation, Macro Edits & 12-Rule Audit:** Generate schematics with real wires, junctions, and power symbols (never one label per pin) via `kicad_generate_schematic` / `kicad_generate_project` (`style="wires"`), apply safe batch updates via `kicad_sch_macro_edit` (`>20%` deletion guard + Delta ERC), and run `kicad_audit_schematic_rules` + `kicad-cli sch erc` + netlist parity.
5. **PCB Handoff:** Hand off cleanly into `/design-pcb` (`placer__*`) when PCB layout is requested.

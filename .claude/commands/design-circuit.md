---
description: Evidence-led circuit design from requirements to calculations, SPICE simulation, sourced BOM, and wire-first KiCad/Altium schematic.
argument-hint: <circuit requirements or spec path>
---

Follow `skills/electronics-ai/SKILL.md` and `skills/electronics-ai/references/circuit-design/workflow.md` (or `references/altium-pcb/altium-workflow.md` if targeting Altium Designer).

Brief / target: `$ARGUMENTS`

Execute:
1. **Focused Intake & Safety Gate:** Clarify critical specs (supply, load, accuracy/bandwidth, environment, SMD/THT, safety/isolation). Stop and require explicit standards for mains/HV (`> 60 V DC` or `> 30 V AC`), isolation barriers, BMS, medical, or RF power.
2. **Evidence-Backed Part Selection & Sourcing:** Verify MPN, package, pinout, and ratings from primary datasheets; check availability via `supply__search_jlcpcb_lcsc` and `supply__search_isee_sisoog` when available.
3. **Calculations, Spec & SPICE:** Build normalized JSON spec (`schemas/design-spec.schema.json`), calculate with `scripts/circuit_calc.py` / `mna.py` / `optimize.py`, fetch/hash vendor models (`scripts/model_fetch.py`), and verify with `scripts/verify.py`.
4. **Wires-First Schematic Generation:** Generate schematics with real wires, junctions, and power symbols (never one label per pin) via `kicad_generate_schematic` / `kicad_generate_project` (`style="wires"`) or `scripts/generate_with_footprints.py`, and verify with `kicad-cli sch erc` + netlist parity.
5. **PCB Handoff:** Hand off cleanly into `/design-pcb` (`placer__*`) when PCB layout is requested.

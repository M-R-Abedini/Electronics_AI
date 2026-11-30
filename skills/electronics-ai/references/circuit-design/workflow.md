# Evidence-Led Circuit Design, SPICE Simulation & KiCad Handoff (`/design-circuit`)

Convert natural-language circuit requirements into an evidence-backed, buildable electronics design: normalized JSON specification, calculations, SPICE simulation with vendor models, sourced BOM, wire-first KiCad schematic (`.kicad_sch`), and direct handoff to Electronics AI's built-in KiCad PCB workflow (`/design-pcb` -> `placer__*`).

The normalized circuit specification (`schemas/design-spec.schema.json`) is the single design contract. The generated SPICE netlist is the simulation source of truth; KiCad schematics and PCBs must be checked against it. Never draw an independent image and present it as an electrical schematic.

---

## 1. Core Principles

1. **Short, focused intake:** Ask only relevant requirements (function, I/O, supply, load, accuracy/bandwidth/ripple, environment, assembly SMD/THT, board layers/size, connectors, compliance/safety). See [intake](intake.md).
2. **Explicit low-risk defaults only:** Propose conventional defaults and record them in `assumptions`. Never silently assume safety ratings, pinouts, isolation barriers, battery chemistry, thermal conditions, or enclosure dimensions.
3. **Stop for high-risk designs:** For mains/HV (`> 60 V DC` or `> 30 V AC`), isolation barriers, lithium BMS/charging, medical, automotive safety, or RF power, require explicit standards, safety architecture, and qualified review before actionable fabrication claims (and load [Power & Offline HV](../domains/power-hv.md) + [Isolation Overlay](../domains/isolation-overlay.md)).
4. **Evidence over memory:** Cite exact MPN, manufacturer, package, datasheet revision/URL, and access date ([electronics-research](electronics-research.md), [part-selection](part-selection.md), [footprint-research](footprint-research.md), [models](models.md)).
5. **Calculate & simulate:** Use `scripts/circuit_calc.py`, `scripts/mna.py`, and `scripts/optimize.py` ([optimization](optimization.md), [metrics](metrics.md), [physics-reliability](physics-reliability.md)). Prefer vendor SPICE models fetched/hashed via `scripts/model_fetch.py`; generic models are placeholders only.
6. **Exact verification vocabulary:** Use `PASS`, `FAIL`, `SKIP`, `INCOMPLETE`, and `BENCH REQUIRED` literally — a skipped check is never a pass.

---

## 2. Step-by-Step Workflow

### Step 1 — Requirements, Architecture & Component Selection
- Follow [design-process](design-process.md) and domain guides: [analog](analog.md), [digital](digital.md), [power](power.md), [topologies](topologies.md), [audio-handoff](audio-handoff.md).
- For semiconductors/ICs, research exact manufacturer package variants first ([footprint-research](footprint-research.md)) and verify logical-pin-to-physical-pad mapping against the datasheet.
- Check availability via `supply__search_jlcpcb_lcsc` / `supply__search_isee_sisoog` when MCP sourcing is available.

### Step 2 — Validate Spec & Generate Wire-First KiCad, SPICE, and BOM
All scripts live under `skills/electronics-ai/scripts/`:

```bash
python3 skills/electronics-ai/scripts/design_spec.py validate specs/design.json
python3 skills/electronics-ai/scripts/generate_with_footprints.py specs/design.json --assembly through-hole --out out/
```

**Wires-First KiCad Schematic Rule (Mandatory):**
- `generate.py` draws KiCad schematics **wires first** via `eda_agent.core.kicad_schematic_wired` (real wires with junction dots, standard `power:GND` / power symbols, and labels only between sheets or where a wire cannot be drawn cleanly — never one label per pin).
- If a generated sheet falls back to one global label per pin, the Electronics AI engine was not on `PYTHONPATH` / discovered plugin roots: fix that before delivering the schematic.
- `placement` (`x_mm`, `y_mm`) hints on components guide the wire router to preserve schematic topology. See [kicad-format](kicad-format.md) and [ltspice-format](ltspice-format.md).

### Step 3 — Probe Environment, Simulate & Verify
```bash
python3 skills/electronics-ai/scripts/env_probe.py --spec specs/design.json
python3 skills/electronics-ai/scripts/verify.py specs/design.json --out out/ --require design,models,limits,measurements,simulate,erc
python3 skills/electronics-ai/scripts/render_schematic.py out/<name>.kicad_sch
```
See [verification](verification.md) for required analyses (DC/OP, transient/startup, AC, tolerance corners, thermal/power stress) and netlist parity reconciliation.

### Step 4 — Seamless PCB Handoff to Electronics AI (`placer__*`)
- Once the schematic passes ERC (`0` errors/warnings) and netlist parity matches SPICE, hand off directly into Electronics AI's native KiCad PCB pipeline (`/design-pcb`):
  1. Generate/update `.kicad_pcb` from the verified schematic & footprints ([pcb-handoff](pcb-handoff.md)).
  2. Run `placer__inspect` -> `placer__intent_draft` -> `placer__intent_validate` -> `placer__place_board(floorplan=true, route=true, s6a=true, silkscreen_policy="assembly_only")` -> `placer__gallery(include_images=true)` -> `placer__apply` -> `center_board_on_sheet()` -> `kicad-cli pcb drc --refill-zones --schematic-parity`.
- Never present handoff JSON as a finished `.kicad_pcb`, and never claim fabrication-ready until real PCB DRC + 20-Rule Lint + `P9` visual QA pass.

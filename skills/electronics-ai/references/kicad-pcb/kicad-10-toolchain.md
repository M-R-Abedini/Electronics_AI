# KiCad 10 Toolchain, Formats & Mechanical Usability Reference

This reference provides KiCad 10 CLI commands, S-expression headers, mechanical usability checks, and the 3-tier custom footprint pipeline.

> **PRECEDENCE LAW:** For KiCad placement and routing, **Electronics AI `placer__*` (`placer__place_board`, `placer__place_cluster`, `placer__refine`, `S6a`, `Freerouting`, 20-Rule Lint)** is always the primary deterministic engine. Scripts in `scripts/` and `tools/pcb_solver/` (`trace_calc.py`, `generate_footprint.py`, `render_3d.py`, `verify_layout_physics.py`, `export_production.py`) are auxiliary calculators and utilities — never bypass `placer__*` with `run_fastroute.py` or `pcb_solver.py` as the primary layout workflow.

---

## 1. System Toolchain & Binaries

| Platform | `kicad-cli` Path | KiCad Python Path |
| :--- | :--- | :--- |
| **Windows** | `C:\Program Files\KiCad\10.0\bin\kicad-cli.exe` | `C:\Program Files\KiCad\10.0\bin\python.exe` |
| **macOS** | `/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli` | `/Applications/KiCad/KiCad.app/Contents/Frameworks/Python.framework/Versions/Current/bin/python3` |
| **Linux** | `/usr/bin/kicad-cli` | `/usr/bin/python3` (with `python3-kicad` installed) |

Auto-discovery across Claude Code, Codex, and Antigravity is handled by `eda_agent.placer.toolchain` (`ELECTRONICS_AI_KICAD`, `ELECTRONICS_AI_FREEROUTING_JAR`, `ELECTRONICS_AI_JAVA`, `.runtime/tools/freerouting/`, `~/.electronics_ai/tools/freerouting/`, `JAVA_HOME`, `CONDA_PREFIX`).

### KiCad 10 Headless `pcbnew` SWIG Guardrails (Windows & Linux)
- **Via diameter (`PCB_VIA.GetWidth`):** Always pass a layer argument (`via.GetWidth(via.TopLayer())` or `via.GetWidth(layer)`). Calling `via.GetWidth()` with zero arguments on a `PCB_VIA` triggers a headless `wxASSERT` hang on Windows KiCad 10.
- **Permanent `ZONE` deletion:** Use `board.Delete(zone)` (or `_safe_delete_zone`) when permanently deleting stale zones/teardrops; calling `board.Remove(zone)` without re-adding can corrupt SWIG object typing. Keep `board.Remove(zone)` strictly for temporary detach/re-add (`board.Add(zone)`) sequences.

---

## 2. KiCad 10 File Format Standards & Wires-First Schematic Rule

### Schematics (`.kicad_sch`)
```lisp
(kicad_sch
  (version 20260306)
  (generator "eeschema")
  (generator_version "10.0")
  (uuid "00000000-0000-4000-8000-000000000001")
  (paper "A4")
)
```

#### Wires-First Schematic Drawing Rule (Applies to Every Schematic)
- **Wires, not labels:** Connect parts with real wires as an engineer draws them; when converting an existing drawing (PDF, image, EAGLE/Altium export), preserve its layout using `placement` hints.
- **Clean geometry:** Junction dots where 3+ wires meet; no wire overlaps another net's wire, terminates/bends on another net, or crosses a symbol body, field text, or label.
- **Power & ground:** Standard power symbols (`power:GND`, `power:GNDA`, `power:+12V`, `power:VCC`), one per local cluster joined by wires.
- **Labels/ports only where needed:** Nets continuing on another sheet (global/hierarchical labels, one per sheet where possible), genuinely complex crossings, or named single-pin nets. **Never one label per pin.**
- **Multi-sheet:** One sub-sheet per functional block under a root sheet.
- **Generator:** Electronics AI `kicad_generate_schematic` / `kicad_generate_project` default to `style="wires"` (`eda_agent.core.kicad_schematic_wired`); `style="labels"` is legacy and not for deliverables.
- **Verification:** Export KiCad netlist and compare against intended netlist, run `kicad-cli sch erc --format json`, and run `kicad_schematic_audit`.

### Printed Circuit Boards (`.kicad_pcb`)
```lisp
(kicad_pcb
  (version 20260206)
  (generator "pcbnew")
  (generator_version "10.0")
  (general (thickness 1.6) (legacy_teardrops no))
  (paper "A4")
)
```

---

## 3. Deterministic CLI Gates & Visual Render Commands

```bash
# 1. Electrical Rules Check (Schematic)
kicad-cli sch erc --format json --output erc_report.json <schematic.kicad_sch>

# 2. Design Rules Check (PCB Layout + Schematic Parity + Zone Refill)
kicad-cli pcb drc --format json --schematic-parity --refill-zones --output drc_report.json <board.kicad_pcb>

# 3. High-Resolution 3D Orthographic / Isometric Renders (supplementing placer__gallery)
kicad-cli pcb render --side top --quality high --width 2048 --height 1536 -o top.png <board.kicad_pcb>
kicad-cli pcb render --side bottom --quality high --width 2048 --height 1536 -o bottom.png <board.kicad_pcb>
kicad-cli pcb render --perspective --rotate -45,0,45 --quality high --floor -o iso.png <board.kicad_pcb>

# 4. Vector Layer Plots (Copper, Silkscreen, Assembly F.Fab)
kicad-cli pcb export svg --layers F.Cu,B.Cu,F.SilkS,F.Fab,Edge.Cuts --fit-page-to-board -o ./plots/ <board.kicad_pcb>

# 5. Auxiliary Multi-Layer Clash Audit (cross-layer THT-vs-SMT, mounting holes, RF keepout)
python skills/electronics-ai/tools/pcb_solver/verify_layout_physics.py <board.kicad_pcb>
```

---

## 4. Mechanical, Ergonomic & Peripherals Usability Checks

1. **Connector Outward Orientation & `B.Cu` Mirror Math:**
   - All user-mating interfaces (USB-C, RJ45, MicroSD, Barrel Jacks, Audio, FPC latches, HDMI) must face outward toward the board edge.
   - On `B.Cu`, `fp.Flip()` mirrors across the X-axis (inverting local Y): a `+90°` orientation pointing right on `F.Cu` points left/inward on `B.Cu` — use `270°` (`-90°`) on `B.Cu`.
2. **Simultaneous Molded Cable Plug Overmolds:**
   - Mini/Full HDMI: `18 mm x 9 mm`; Micro-USB: `11 mm x 7 mm`; USB-C: `13 mm x 7.5 mm`.
   - Adjacent side-by-side ports (e.g. dual USB) need `>= 12.5 mm` center pitch.
3. **MicroSD 3-Stage Mechanical Dynamics:**
   - Locked overhang `1.5–2.0 mm`; push-to-eject inward stroke an additional `1.5–2.0 mm` (must be unobstructed inside board); ejected protrusion `3.5–4.5 mm`; `>= 12.0 mm` open fingernail pinch corridor.
4. **Mounting Holes & Headers:**
   - M3: `>= 6.0 mm` diameter (`r >= 3.0 mm`) clear annular hardware keepout (and `>= 6.0 mm` HV copper clearance per Lint Rule 10). M2.5: `>= 5.0 mm` diameter (`r >= 2.5–2.75 mm`).
   - `2x20` `2.54 mm` GPIO header plastic shroud (`5.08 mm`) & HAT strike-zone must be clear of colliding SMT parts.
   - Tactile buttons (`RESET`, `BOOT`): `>= 6.0 mm x 6.0 mm` clear finger envelope centered on cap.
5. **Cross-Layer THT-to-SMT Clearance:** `>= 1.50 mm` standard (`>= 1.00 mm` advanced) between through-hole pins/shields and opposite-side SMD pads.

---

## 5. Custom Component & Footprint Synthesis (3-Tier Pipeline)

1. **Tier 1 (Preferred):** Sourced verified manufacturer/LCSC/KiCad library `.kicad_mod` via `supply__search_jlcpcb_lcsc`, `cloud__`, or `eda__` EasyEDA import — always cross-checked pin-by-pin against the datasheet.
2. **Tier 2 (Standard SMD Packages):** Parametric IPC-7351B generator with 50%–65% segmented thermal paste grid for QFN/DFN exposed pads (`> 3.0 mm x 3.0 mm`):
   ```bash
   python skills/electronics-ai/tools/pcb_solver/generate_footprint.py --dsl "qfn32_5x5_p0.5_ep3.2" -o ./Custom.pretty/QFN-32.kicad_mod
   ```
   See [New Part Synthesis (IPC-7351B)](../domains/new-part-ipc7351.md) for the complete verification checklist.
3. **Tier 3 (Irregular Mechanical Connectors):** Draft exact pad coordinates from manufacturer drawing, use `(drill oval W H)` for slotted shield tabs, and verify outward orientation + opposite-layer clearance.

---

## 6. Auxiliary Production Export Helper

For quick JLCPCB/PCBWay packaging (after `placer__apply`, `center_board_on_sheet()`, and passing `kicad-cli pcb drc --refill-zones --schematic-parity`), you may supplement the release checklist in [Schematic Review, ECO & Fab Release](schematic-review-eco-and-fab-release.md) with:

```bash
python skills/electronics-ai/scripts/export_production.py <board.kicad_pcb>
```

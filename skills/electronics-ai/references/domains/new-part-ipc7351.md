# New Part Synthesis: Datasheet to Verified Symbol & IPC-7351B Footprint (`/new-part`)

> **CRITICAL RULE:** A hallucinated pin assignment or inverted footprint destroys physical prototypes. Never emit a symbol (`.kicad_sym`) or footprint (`.kicad_mod`) without deterministic verification against the manufacturer datasheet.

---

## 1. Dual-Source Pinout Extraction Protocol

1. Extract pin numbers, pin names, and electrical types (`Power Input`, `Output`, `Bidirectional`, `Passive`, `No Connect`) directly from the datasheet pin table.
2. Cross-reference against the mechanical top-view / bottom-view pin drawing:
   - **QFN / QFP / SOIC:** Counter-clockwise from Pin 1 (top-left index dot in top view).
   - **BGA:** Alphanumeric grid (omitting `I`, `O`, `Q`, `S`, `X`, `Z`).
   - **KiCad 10 library rename guard:** Always inspect exact symbol pin numbers vs. footprint pad numbers (e.g., connector shield `5 -> SH`, exposed thermal pad `EP` / `0`).
3. Verify exposed thermal pad (`EP`) net obligation (`GND`, `-VIN`, or floating per datasheet).

---

## 2. Parametric IPC-7351B Footprint Generation

Use the bundled parametric generator for standard SMD packages (`QFN`, `DFN`, `SOIC`, `TSSOP`, `SOT-23`, passives):

```bash
# DSL syntax (e.g., QFN-32 with gridded thermal pad)
python skills/electronics-ai/tools/pcb_solver/generate_footprint.py --dsl "qfn32_5x5_p0.5_ep3.2" -o ./Custom.pretty/QFN-32.kicad_mod

# Parameterized syntax
python skills/electronics-ai/tools/pcb_solver/generate_footprint.py --type qfn --pins 32 --pitch 0.5 --body 5.0 5.0 --ep 3.5 3.5 -o ./Custom.pretty
```

### Mandatory DFM Rules for Custom Footprints
1. **IPC-7351 Solder Fillets:** Toe fillet `>= 0.35 mm`, heel fillet `>= 0.05–0.35 mm` (per package class), side fillet `>= 0.05 mm`.
2. **Thermal Pad Solder Paste Gridding (`50%–65%` Rule):** Never apply a solid `100%` paste flood on exposed thermal pads `> 3.0 mm x 3.0 mm` (causes flux outgassing voids, IC floating, and open perimeter pins). Segment `F.Paste` into a `2x2`, `3x3`, or `4x4` windowpane grid covering `50%–65%` area.
3. **Thermal Via Array:** `0.30 mm` drill / `0.60 mm` pad on `1.0–1.2 mm` staggered grid inside exposed ground slugs.
4. **Silkscreen, Assembly (`F.Fab`) & Courtyard:**
   - Place Pin-1 marker outside the package body (visible after assembly) on `F.Silkscreen`; keep `Reference` designator standardized for `F.Fab` assembly offload (`assembly_only` default).
   - Courtyard (`F.CrtYd`) extends `>= 0.25 mm` beyond maximum lead/body extent.
   - Minimum `0.10 mm` solder mask dam between adjacent SMD pads.

---

## 3. Pre-Flight Quality Gate Checklist

- [ ] **Pin Count Equality:** Symbol pin count == footprint pad count (including `EP` / shield pads).
- [ ] **Pin Number & Polarity Match:** Pin 1 / Anode / Cathode / `EP` verified against datasheet mechanical view.
- [ ] **Thermal Pad Paste Grid:** Segmented `50%–65%` paste apertures on `EP > 3x3 mm`.
- [ ] **Solder Mask Dam:** `>= 0.10 mm` bridge between adjacent pads.
- [ ] **3D Model Alignment:** STEP model aligned with zero pin/origin offset (when available).

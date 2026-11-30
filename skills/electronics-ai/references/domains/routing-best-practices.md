# PCB Floorplanning, Mixed-Signal & Routing Best Practices

Consolidated physical layout, RF mixed-signal, PDN via sizing, and mechanical DFM reference.

> **PRECEDENCE LAW:** Electronics AI's deterministic `placer__*` pipeline (`placer__place_board`, `placer__place_cluster`, `placer__refine` -> Rust SA + `S6a` + `Freerouting` + 20-Rule Lint + `assembly_only` `F.Fab`/`B.Fab` offload) is always the primary KiCad placement and routing engine. Auxiliary scripts (`trace_calc.py`, `verify_layout_physics.py`, experimental `astar_router.py` / `run_fastroute.py`) never replace `placer__*` for primary board delivery.

---

## 1. Spatial Floorplanning & Mechanical Keepouts

1. **Subsystem Zonation:** Group components by functional domain (Power/Buck, RF/Transceiver, MCU/Digital, Precision Analog, User UI/Connectors). Isolate noisy digital switchers from sensitive analog/RF front-ends using spatial separation, unbroken return planes, and dedicated ferrite/LC filtering (`10 uF -> 1 uF -> 100 nF -> 10 nF`).
2. **Manhattan Alignment:** Keep ICs, connectors, and passives orthogonal (`0°`/`90°`); align pull-ups/series resistors in clean linear arrays and place bypass capacitors directly against IC power/ground pins.
3. **Sacred Mechanical Keepouts:**
   - **M3 Mounting Holes:** `>= 6.0 mm` diameter (`r >= 3.0 mm`) clear annular hardware keepout (zero pads, components, or copper; `>= 6.0 mm` clearance for HV nets per Lint Rule 10). **M2.5:** `r >= 2.75 mm`.
   - **RF Antenna Keepout:** All copper layers voided beneath antenna + `>= 5.0 mm` clearance from metal hardware.
   - **Through-Hole Connector Housings:** Never place top-side SMD parts beneath RJ45 Magjack bodies or metal shields; keep `>= 1.50 mm` cross-layer THT-to-SMT clearance.
4. **4-Layer Stackup Partitioning (when no HDI L1-L2 microvia escape requires `In1.Cu`):**
   - `F.Cu` (L1): High-speed signals, RF CPWG, critical ICs, outer-layer HV/power stages.
   - `In1.Cu` (L2): Solid unbroken `GND` reference plane (`0.10–0.20 mm` prepreg to L1).
   - `In2.Cu` (L3): Power distribution planes / secondary `GND` shield (Hartley Dual-GND `L2+L3=GND` when routing allows).
   - `B.Cu` (L4): Low-speed routing, underside connectors/MicroSD, outer-layer HV return when needed.
5. **Connector Usability & Ergonomics:**
   - All user ports face outward (`B.Cu` mirror guard: `+90°` on `F.Cu` becomes `270°` on `B.Cu` to face right).
   - Molded cable plug envelopes: HDMI `18x9 mm`, Micro-USB `11x7 mm`, USB-C `13x7.5 mm`, adjacent dual-USB center pitch `>= 12.5 mm`.
   - MicroSD: `1.5–2.0 mm` locked overhang + `1.5–2.0 mm` inward push-to-eject clearance + `>= 12.0 mm` pinch corridor.
   - Tactile buttons: `>= 6.0 mm x 6.0 mm` finger envelope; `2x20` GPIO HAT strike-zone clear of SMT parts.

---

## 2. ESD, RF & PDN Via Sizing

- **ESD Entry Gate:** Place TVS diode arrays (`USBLC6-2SC6`, etc.) directly at edge connector pins before traces enter the board body.
- **Via Array Sizing (`0.30 mm` drill / `25 um` barrel plating, ~`1.8 A` / `1.08 mOhm` per via at $\Delta T = 10^\circ\text{C}$):**
  - $N_{\text{vias}} = \lceil I / 1.8 \rceil \times 1.25$ on a `0.8–1.2 mm` staggered hexagonal grid: `5 A -> >= 4 vias`, `10 A -> >= 7–8 vias`, `15 A -> >= 10–12 vias`, `25 A -> >= 18–20 vias`.
- **Planar Inter-Layer Capacitance:** Thin `0.10 mm` prepreg between adjacent power and `GND` planes adds ~`38 pF/cm^2` of near-zero-ESL high-frequency decoupling.
- **Portable CLI Sizing Helper:**
  ```bash
  python skills/electronics-ai/scripts/trace_calc.py via <amps> -d 0.3 -t 10
  python skills/electronics-ai/scripts/trace_calc.py current <amps> -w 2.0 -t 10
  python skills/electronics-ai/scripts/trace_calc.py plane <area_cm2> -H 0.1
  ```

---

## 3. DFM Capability Reference (4-Layer FR-4)

| Parameter | Standard (JLCPCB 4L) | Advanced / High-Density |
| :--- | :--- | :--- |
| **Min Trace Width / Clearance** | `0.127 mm` (5 mil) | `0.090 mm` (3.5 mil) |
| **Via Drill / Pad Diameter** | `0.30 mm / 0.60 mm` | `0.20 mm / 0.45 mm` |
| **RF Coplanar Ground Clearance** | `0.25–0.35 mm` | `0.20 mm` |
| **Cross-Layer THT-to-SMT** | `>= 1.50 mm` | `>= 1.00 mm` |
| **Assembly Legends (`F.Fab`/`B.Fab`)** | `assembly_only` default (`0.16–1.00 mm`, `1:7` stroke) | Same; never blocks placement/routing |
| **User Silkscreen (IPC-7351)** | `1.00–1.27 mm` height (`0.80 mm` dense floor), `>= 0.20 mm` pad clearance | `15–25 um` cured ink fab note |

---

## 4. Engine Routing Architecture (Precedence-Aligned)

| Circuit / Bus Type | Electronics AI Primary Method | Rationale |
| :--- | :--- | :--- |
| **Full-Board Placement & Floorplanning** | **`placer__place_board(floorplan=true, ...)`** | Deterministic Rust SA + PathFinder + HV/thermal repulsions + legality gates. |
| **Mains HV, BGA Fanout, SMD GND Taps & Diff Pairs** | **`S6a` (`s6a=true`) + Locked Pre-Route Copper (`strip="unlocked"`)** | Preserves heavy designer copper, routes outer-layer HV first, matches diff skew `<= 0.15 mm`. |
| **General Multi-Layer Routing & Healing** | **`Freerouting 2.5.0` inside `placer__place_board(route=true)`** | DSN plane exclusion, `.kicad_dru` class rules, `sanitize`, thermal & mask healing, KiCad DRC sign-off. |
| **Targeted ECO / Local Refinement** | **`placer__place_cluster(preserve_routing="outside_cluster")` / `placer__refine`** | Safe local optimization with equal-budget A/B verification (`-5.0` Pro Score guardrail). |
| **Auxiliary Calculators / Visuals** | **`trace_calc.py`, `render_3d.py`, `verify_layout_physics.py`** | Optional offline calculators and extra raytraced/physics checks supplementing `placer__gallery`. |

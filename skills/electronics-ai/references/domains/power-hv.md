# Power Electronics, High-Current PDN & Offline High-Voltage (IEC 61010-1 / IPC-2152)

Single source of truth for switching converters, high-current power distribution networks (PDNs), ASIC power chains, and offline mains / high-voltage power stages across KiCad 10 and Altium.

---

## 1. Switching Converter Topology & Hot-Loop Physics

Apply whenever verified topology and operating states identify switching current paths. Do not infer converter topology from `SW`/`LX` net names alone.

- **Commutation loop derivation:** Identify the high-$di/dt$ commutation loop from the difference between switching-state current paths (e.g., `CIN -> high-side switch -> low-side switch/diode -> GND` in a buck converter; see ADI [Layout for Power Designs #1: Hot Loops](https://www.analog.com/en/resources/technical-articles/layout-for-power-designs-1-hot-loops.html)).
- **Switch-node copper (`SW`, `LX`, `FLY_DRAIN`, `PHASE`):** Keep physically minimal in length and area (`<= 15–20 mm` LV buck; `<= 25–30 mm` offline flyback) while satisfying thermal/current requirements.
- **Kelvin feedback & sense:** Route `VFB` / `VSENSE+` / `VSENSE-` directly from the point-of-load output capacitor (or furthest critical ASIC core bypass cap), shielded from switching-node flux and high-$di/dt$ returns.
- **Ground architecture:** Do not blindly split grounds or create star connections without a verified circuit/reference architecture; keep the reference plane unbroken beneath switching loops and control returns.

---

## 2. Offline Mains / High-Voltage Layer & Fusing Discipline (Rules 15–18)

For 4+ layer isolated AC/DC supplies, offline flyback converters (InnoSwitch3 / AN-70 / AN-82, TI TIDA/PMP), and industrial power stages (`IEC/EN 61010-1`, `IEC 62368-1`, `IPC-2221B`, `IPC-2152`):

1. **Outer-layer copper priority (`F.Cu` / `B.Cu`, Lint Rule 15 `hv_power_on_inner_layer`):**
   - Standard 4-layer stackups use `1 oz` (`35 um`) outer copper with ~2x better convective cooling vs `0.5 oz` (`17.5 um`) inner layers.
   - Route mains AC (`AC_L`, `AC_N`, `AC_L_FUSED`, `AC_L_RECT`) and primary HV power loops (`HV_BUS`, `HV_RECT`, `PRI_RET`) on outer layers (`F.Cu` / `B.Cu`). Electronics AI enforces this automatically via `S6a` mains-first pre-routing (`route/hv_mains.py`), locked pre-route copper preservation (`strip="unlocked"`), and Specctra DSN outer-layer locks (`route/dsn.py`).
2. **Switch-node outer-layer & length discipline (Lint Rule 16 `switch_node_inner_or_oversized`):**
   - Keep `FLY_DRAIN`, `SW`, `RCD_CLAMP`, and `PHASE` strictly on outer layers (preferring component-side `F.Cu`); never bury long switch-node runs on inner layers or cross them vertically over sensitive feedback/analog nets (`FLY_FB`, `FB`, `ADC_*`) across `< 0.30 mm` prepreg.
3. **Pre-fuse fusing margin (Lint Rule 17 `prefuse_mains_trace_undersized`):**
   - Pre-fuse and mains AC tracks must have higher $I^2 t$ fusing margin than the physical fuse (`F1`) so the fuse opens before PCB copper vaporizes.
   - Use `>= 1.0 mm` outer copper for `<= 1 A` fused mains inputs (safely tapered to SMD pad width such as `0.80 mm` at SMD bridge rectifiers), scaling up per IPC-2152/Onderdonk for higher fuse ratings.
4. **Solid insulation vs. thin prepreg (Lint Rule 18 `hv_vertical_prepreg_overlap`):**
   - Standard 4-layer outer prepreg (`~0.21 mm`) is below the `0.40 mm` IEC 61010-1 Clause 6.7 reinforced solid-insulation threshold. Never vertically overlap primary HV copper (`F.Cu`/`In2.Cu`) with secondary/LV copper (`In1.Cu`/`B.Cu`) across thin prepreg; enforce an all-layer isolation moat + milled slots where required (combine with [Isolation Overlay](isolation-overlay.md)).

---

## 3. Input Protection & High-Current Copper Sizing (IPC-2152)

### Input Protection Architecture (`> 5 A` DC / High-Power Boards)
`[XT60PW-M 60A] -> [SMCJ15A / SMDJ15A TVS] -> [TI TPS25982 eFuse] -> [+12V_PROTECTED] -> Synchronous Bucks`
- **Connector:** For `> 5.0 A` continuous, prefer right-angle XT60 (`Amass XT60PW-M`, `< 0.5 mOhm`).
- **TVS clamping:** Place unidirectional `SMCJ15A` (1500 W) or `SMDJ15A` (3000 W) adjacent to input terminals to absorb inductive cable kicks ($V = L \cdot di/dt$) and provide reverse-polarity crowbar tripping.
- **eFuse vs. Polyfuse:** Prefer low-$R_{\text{DS(on)}}$ eFuse (`TPS25982`, `2.7 mOhm`, soft-start + IMON telemetry) or automotive mini blade fuse fallback. **Ban PPTC resettable polyfuses on `> 5 A` continuous rails** (`15–30 mOhm` -> 2–3 W waste heat).

### Outer-Layer Copper Sizing at $\Delta T = 10^\circ\text{C}$ (IPC-2152)

| Continuous Current | 1 oz (`35 um`) Min | 2 oz (`70 um`) Min | 3 oz (`105 um`) Min | Recommended Practical Geometry |
| :---: | :---: | :---: | :---: | :--- |
| **1.0 A** | 0.35 mm | 0.20 mm | 0.15 mm | `0.40 mm` track |
| **3.0 A** | 1.20 mm | 0.65 mm | 0.45 mm | `1.30 mm` track |
| **5.0 A** | 2.10 mm | 1.15 mm | 0.80 mm | `2.20 mm` track (or dual-layer) |
| **10.0 A** | 5.20 mm | 2.80 mm | 1.90 mm | Solid polygon plane (Top + Bottom parallel) |
| **20.0 A** | 12.5 mm | 6.80 mm | 4.60 mm | Dedicated polygon pour + stitched via array |
| **40.0 A+** | Polygon | Polygon | Polygon | Dual 2 oz / 3 oz pours + stitched plane sandwich |

*Use `python skills/electronics-ai/scripts/trace_calc.py` for exact board-specific IPC-2152 current, via, and plane calculations.*

---

## 4. Chained ASIC PDN & Thermal Via Matrices

- **Domino ASIC rails (`0.8–1.2 V` high current):** Keep cumulative IR drop `< 15 mV`, replicate identical decoupling + thermal slug patterns across each chip site, and use differential Kelvin feedback from the furthest critical chip bypass cap.
- **Thermal slugs (QFNs / power stages):** Dense staggered grid (`0.30 mm` drill / `0.60 mm` pad on `1.0–1.2 mm` pitch; ~`35–45 C/W` per plated via).
- **Current-carrying via arrays:** `0.30 mm` drill / `0.70 mm` pad handles ~`1.5–2.0 A` continuous; size $N_{\text{vias}} = \lceil I / 1.8 \rceil \times 1.25$ on a `1.0–1.5 mm` staggered grid (e.g. `12–15` vias for `20 A`, `< 1.0 mOhm`).
- **Thermal relief spokes:** Balance hand-soldering ease with high DC current capacity (8-spoke or solid pour for wave/selective solder).

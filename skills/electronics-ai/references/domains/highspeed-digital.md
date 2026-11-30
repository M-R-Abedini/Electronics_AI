# High-Speed Digital, Ethernet & USB Signal Integrity Pack

Applies to fast digital buses (`> 25 MHz` or $t_r < 2\,\text{ns}$), USB 2.0/3.0, Ethernet (RMII/RGMII), high-speed SPI/QSPI, HDMI/MIPI, and clock distribution across KiCad 10 and Altium.

---

## 1. Evidence-Bound Interface & Escape Discipline

- Nominal clock frequency alone is insufficient: obtain actual edge rates, stackup dielectric height ($H$), copper weight, package/connector geometry, impedance, and skew budgets from the datasheet.
- Check pad-facing and escape channels first, reserve per-layer routing channels, and preserve uninterrupted reference-plane continuity.
- Match termination placement to the real driver topology (source vs. end termination); distinguish passive crystals from active oscillators; never apply arbitrary universal spacing or copper-removal rules without checking the datasheet.

---

## 2. Controlled Impedance Reference Table (Typical 4-Layer Reference)

Always calculate exact geometry for the target fab stackup (`pcb_calc_impedance` or `scripts/trace_calc.py`):

| Interface | Signal Type | Target $Z_{\text{diff}}$ | Single-Ended $Z_0$ | Intra-Pair / Bus Tolerance | Typical JLC04161H Example |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **USB 2.0 HS** | Diff Pair (`D+`/`D-`) | `90 ohm +/- 10%` | `45 ohm` | Intra-pair `<= 1.25 mm` (50 mil) | `W=0.20 mm, S=0.15 mm, H=0.10 mm` |
| **Ethernet 100Base-TX** | Diff Pair (`TX+/-`, `RX+/-`) | `100 ohm +/- 10%` | `50 ohm` | Intra-pair `<= 0.50 mm` (20 mil) | `W=0.18 mm, S=0.20 mm, H=0.10 mm` |
| **Single-Ended Clocks** | Clock / Microstrip | N/A | `50 ohm +/- 10%` | N/A | `W=0.36 mm, H=0.20 mm` |
| **RMII (50 MHz)** | Synchronous Bus | N/A | `50 ohm +/- 10%` | Match to `REF_CLK <= 5 mm` | `W=0.36 mm`, direct point-to-point |

---

## 3. Return-Path Continuity & Via Antipad Keepout

1. **Unbroken reference planes:** Never route high-speed traces across a ground or power plane split. When transitioning signal layers between different reference planes, place a ground stitching via within `< 1.0 mm` of the signal via (`Hartley Lint Rules`).
2. **Via antipad clearance (`3H` rule):** Through-hole pins and power vias punch circular antipad cutouts in internal planes. Keep high-speed traces `>= 3 x H` laterally away from adjacent-layer antipads.
3. **Crosstalk spacing:** Maintain edge-to-edge spacing $S \ge \max(2W, 3H)$ (`5W` or stitched ground guards for critical clocks).
4. **Differential pair symmetry:** Minimize vias on diff pairs, pair any layer transition with symmetric ground stitching vias, and keep intra-pair skew `<= 0.15 mm` (Electronics AI `S6a` enforces equal vias and `<= 0.15 mm` skew on confirmed diff pairs).

---

## 4. Ethernet Magnetics & Chassis Ground Split

- **PHY to magnetics:** Keep `TX+/-` and `RX+/-` `< 25 mm`, `100 ohm` differential, never split around a via or component.
- **Chassis ground (`SHIELD`) isolation:** Keep the zone between magnetics and RJ45 isolated as `SHIELD` with zero digital traces crossing the boundary; couple `SHIELD` to `GND` via `1–2 nF / 2–3 kV` safety capacitor + `1 MOhm` bleed resistor (per product safety standard).
- **RMII 50 MHz `REF_CLK`:** Place `22–33 ohm` series damping resistor `< 5 mm` from the driver pin with `>= 3W` isolation.

---

## 5. Engine-Enforced Plane Protection in Electronics AI (`placer__*`)

Do **not** invoke external `route_pcb.py` as the primary router. In Electronics AI KiCad 10 workflows:
- Define a solid `GND` plane zone (e.g. `In1.Cu` on standard 4L, or `In2.Cu` on HDI L1-L2 microvia escape boards) **before** calling `placer__place_board(..., route=true, s6a=true)`.
- The engine automatically activates DSN plane-layer exclusion, `S6a` SMD `GND` taps + confirmed differential-pair pre-routing, and Hartley reference-split / return-via Lint checks (`eval/lint.py`).

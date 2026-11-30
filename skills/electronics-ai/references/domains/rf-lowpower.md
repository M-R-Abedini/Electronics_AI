# RF, Antenna Keepouts & Solar / Ultra-Low-Power IoT Pack

Governs sub-GHz RF transceivers (LoRa SX1262/SX1276), 2.4 GHz modules (ESP32, nRF52), 50-ohm coplanar waveguides, solar MPPT energy harvesting, lithium battery safety, and `< 20 uA` deep-sleep leakage budgets.

---

## 1. RF Antenna Geometry & Sacred 4-Layer Keepout

1. **4-Layer Sacred Antenna Keepout:** Remove ALL copper on ALL layers beneath PCB/chip antennas and extend the void `>= 5.0 mm` laterally in all directions — zero vias, traces, testpoints, or metal screws.
2. **50-ohm Coplanar Waveguide with Ground (CPWG):**
   - Calculate exact trace width and coplanar gap for the target stackup dielectric height ($H$).
   - Keep **zero vias** on the primary RF feed between the matching network and antenna/SMA/U.FL connector.
   - Flank both sides with top-layer ground pours stitched to `L2` solid `GND` with Faraday vias spaced `<= 2.0–3.0 mm` (`<= lambda/20`).
3. **RF Matching Network (Pi / T):** Place 0402/0201 high-Q inductors and capacitors `< 2.0 mm` from the transceiver RF pin; give every shunt element a direct dedicated via to `L2` `GND`.

---

## 2. Solar MPPT & Lithium Battery Protection

1. **Solar MPPT Input:** Place `10–47 uF` input buffer capacitors directly at the MPPT IC pins (e.g., CN3791, BQ25895, SPV1040) and keep the switching loop (`CIN -> FET -> L -> COUT`) `< 15 mm^2`.
2. **1S Li-Ion / LiFePO4 Protection:** Route Kelvin sense traces from dual-MOSFET protection ICs directly to battery terminals; size `1–2 A` charging paths `>= 1.0 mm`; include reverse-polarity protection (e.g. P-MOSFET).

---

## 3. Ultra-Low Deep-Sleep Leakage Budget (`< 20 uA`)

1. **Pull-up / pull-down discipline:** Never leave `4.7 kOhm` pull-ups on nets idling LOW in deep sleep (`3.3 V / 4.7 kOhm = 702 uA` bleed!). Use `>= 100 kOhm` or firmware-controlled internal pulls.
2. **Peripheral power gating:** Switch off idle sensors, displays, GPS, and external flash via low-$R_{\text{DS(on)}}$ high-side load switches (e.g. TPS22918) or P-MOSFETs.
3. **Battery voltage dividers:** Gate ADC dividers with an N-MOSFET, or use `1 MOhm / 1 MOhm` buffered with `100 nF`.

---

## 4. Outdoor Environmental DFM

- Mark explicit conformal-coating keepouts on fabrication drawings for U.FL connectors, battery holders, tactile buttons, and DIP switches.
- Enforce `>= 0.30 mm` trace-to-trace spacing on battery/exposed rails to preserve surface insulation resistance (SIR) under humidity/condensation.

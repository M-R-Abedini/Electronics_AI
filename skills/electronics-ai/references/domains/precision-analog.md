# Precision Analog & Instrumentation Engineering Pack (Rules 19–20)

Apply to verified sensitive input, reference, feedback, sense, or excitation functions (`ADC`, `DAC`, `VREF`, `INA`, `OPAMP`, `AFE`, RTD/PT100/thermocouple/bridge/load-cell front-ends). A part name or designator alone does not establish an analog role.

---

## 1. Core Precision Layout Discipline

- Bind sensor/protection/filter/amplifier/converter paths to actual physical pads. Establish source impedance, bandwidth/settling, error budgets, reference/current returns, leakage sensitivity, and thermal conditions from the selected circuit.
- Preserve paired differential input topology and thermal/junction symmetry. Do not trade reference, PGA, or compensation capacitor access for cosmetically uniform decap rows.
- **Guarding:** A guard ring requires its intended potential, low-impedance drive, and validated geometry — it is not automatically a ground ring (see ADI [Layout for Precision Op Amps](https://www.analog.com/en/resources/technical-articles/layout-for-precision-op-amps.html)).
- **No blind decap templates:** As TI [ADS1262/ADS1263 SBAS661C §12.2 p.125](https://www.ti.com/lit/ds/symlink/ads1262.pdf#page=125) illustrates, opposite-side bypass placement may be needed to preserve front-side reference/PGA capacitor access — verify against the exact part datasheet.
- Compose switching, digital, and isolation packs whenever domains coexist; retain unknown return, leakage, or thermal evidence explicitly rather than certifying precision from placement alone.

---

## 2. Engine-Enforced Precision Instrumentation Rules (`problem.py` + `emc_safety.py`)

When precision analog/metrology ICs coexist with heat-dissipating power stages or fast digital buses:

1. **Thermal-EMF Gradient Separation (Lint Rule 19 `analog_thermal_proximity`):**
   - Copper-to-solder thermocouple junctions generate `3–40 uV/C` Seebeck offset drift across thermal gradients.
   - The Electronics AI placement engine (`place/problem.py`) automatically enforces a soft **`10.0 mm` thermal repulsion** between precision analog ICs and hot power components (transformers, offline switchers, bridge rectifiers, THT HV power resistors).
   - `eval/emc_safety.py` flags courtyard separation `< 4.0 mm` (`critical`) or `< 8.0 mm` (`warning`).
2. **High-Z AFE vs. Noisy Digital Crosstalk (Lint Rule 20 `afe_digital_crosstalk`):**
   - Never run sensitive sensor/reference nets (`AIN_*`, `RTD_*`, `PT100_*`, `VREF*`, `REF_P/N`, `BRIDGE_*`, `LOADCELL_*`, `SHUNT_*`, `THERM_*`) parallel within `< 0.50 mm` for `> 3.0 mm` on the same copper layer next to clocks, SPI, UART, PWM, or SWD buses.
   - Separate spatially, cross orthogonally on shielded layers, or guard with continuous reference copper.

# Isolation Overlay & Compound `.kicad_dru` Enforcement

Compose this overlay with analog, digital, or power packs whenever a safety or functional isolation barrier separates domains.

---

## 1. Standards & Safety Boundary Discipline

- Establish the applicable product standard (`IEC/EN 61010-1`, `IEC 62368-1`, `IEC 60601-1`, etc.), working voltage, overvoltage category / impulse level, isolation class (basic/supplementary/reinforced), pollution degree, material group (CTI), altitude, and assembly construction. A hi-pot test voltage alone does not determine required distances.
- Reference context: TI [SSZTBV8 motor-drive isolation article](https://www.ti.com/document-viewer/lit/html/SSZTBV8/GUID-07C2F756-E174-4D11-BF2D-3E5BE1BDA530) (steps 1–7) explains how transient and system conditions drive clearances — always verify against the applicable current standard.
- Model the actual layer-aware barrier region, milled slots/cutouts, and explicitly permitted bridging components (optocouplers, digital isolators, safety Y-caps, isolation transformers). A whitelisted bridging component is never permission for arbitrary copper to cross the barrier.
- Check conductors, pads, returns, shields, stitching vias, test points, thermal pours, and mounting hardware for unintended bridges.
- Distinguish **air clearance**, **surface creepage**, and **internal solid insulation**. Missing safety inputs block the dependent HV scope; never relax a barrier to improve wirelength, congestion, or aesthetics.

---

## 2. Engine-Enforced Barrier & `.kicad_dru` Checks (`dru.py` + `emc_safety.py`)

- **Compound `.kicad_dru` compilation (`route/dru.py`):** Custom KiCad rules using `hasNetclass`, `A.NetName`, and compound `A.NetName && B.NetName` expressions (e.g., `2.5 mm` mains L-N clearance or `8.0 mm` primary-to-secondary reinforced creepage) compile directly into deduplicated Specctra DSN `(class_class ...)` rules and placement repulsions (`place/problem.py`).
- **All-layer vertical moat & mounting-hole keepouts (`eval/emc_safety.py`):**
  - **Rule 10 (`mounting_hole_copper_clearance`):** `>= 6.0 mm` HV copper clearance around NPTH mounting holes.
  - **Rule 11:** Zero copper pour under unfused mains EMI input stages.
  - **Rule 12:** Geometric HV pad creepage verification.
  - **Rule 18 (`hv_vertical_prepreg_overlap`):** Zero vertical overlap between primary HV copper and secondary/LV copper across thin (`< 0.40 mm`) prepreg.

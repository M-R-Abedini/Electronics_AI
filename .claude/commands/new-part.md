---
description: Datasheet-verified schematic symbol (.kicad_sym) and IPC-7351B PCB footprint (.kicad_mod) synthesis with QFN thermal paste gridding.
argument-hint: <part number / package / datasheet path>
---

Follow `skills/electronics-ai/SKILL.md` and `skills/electronics-ai/references/domains/new-part-ipc7351.md`.

Part / target: `$ARGUMENTS`

Execute:
1. **Dual-Source Pin Verification:** Extract every pin number, name, electrical type, and exposed pad (`EP`) obligation from the manufacturer datasheet pin table AND mechanical top/bottom view drawing. Never guess pinouts.
2. **3-Tier Footprint Pipeline:** Prefer verified manufacturer/LCSC models when available; otherwise generate IPC-7351B footprints via `python skills/electronics-ai/tools/pcb_solver/generate_footprint.py` with proper fillets, `>= 0.25 mm` courtyard margin, `>= 0.10 mm` solder mask dam, and **50%–65% segmented windowpane `F.Paste` gridding** on exposed thermal pads `> 3.0 x 3.0 mm`.
3. **Silkscreen & Assembly:** Place Pin-1 marker outside body on `F.Silkscreen`; keep `Reference` ready for `F.Fab` offload (`assembly_only` default).
4. **Pre-Flight Parity Audit:** Confirm 0 pin-count mismatches, 0 pin-number/polarity inversions, and verified thermal via matrix (`0.30 mm` drill / `0.60 mm` pad on `1.0–1.2 mm` grid).

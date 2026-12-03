---
description: Datasheet-verified schematic symbol (.kicad_sym) and IPC-7351B PCB footprint (.kicad_mod) synthesis with QFN thermal paste gridding.
argument-hint: <part number / package / datasheet path>
---

Follow `skills/electronics-ai/SKILL.md` and `skills/electronics-ai/references/domains/new-part-ipc7351.md`.

Part / target: `$ARGUMENTS`

Execute:
1. **Dual-Source Pin Verification:** Extract every pin number, name, electrical type, and exposed pad (`EP`) obligation from the manufacturer datasheet pin table AND mechanical top/bottom view drawing. Never guess pinouts.
2. **IPC-7351B Footprint & Multi-Unit Symbol MCP Tools:** Prefer verified manufacturer/LCSC models when available; otherwise call `kicad_generate_ipc7351_footprint` (`chip_passive`, `dual_smd`, `qfn`, `sot`, `bga` with `>= 0.25 mm` courtyard margin, `>= 0.10 mm` solder mask dam, **50%–65% segmented windowpane `F.Paste` gridding** on exposed thermal pads, and live `kicad-cli fp upgrade` 0-`Rescue` verification) and `kicad_generate_multi_unit_symbol` (banked/multi-unit `.kicad_sym` with live SVG verification).
3. **Silkscreen & Assembly:** Use stock KiCad 10 canonical layer `F.SilkS` (NEVER `F.Silkscreen`, which KiCad upgrades onto `Rescue`); place Pin-1 marker outside body on `F.SilkS` and keep `Reference` ready for `F.Fab` offload (`assembly_only` default).
4. **Pre-Flight Parity Audit:** Confirm 0 `Rescue` items, 0 pin-count mismatches, 0 pin-number/polarity inversions, and verified thermal via matrix (`0.30 mm` drill / `0.60 mm` pad on `1.0–1.2 mm` grid).

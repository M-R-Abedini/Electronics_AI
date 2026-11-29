# Schematic drawing rule: wires first

This is the house rule for every schematic Electronics AI produces or converts,
in every EDA tool, skill and script.

1. **Wires connect parts.** Parts on a sheet are joined by real wires, laid out
   the way an engineer draws them. When an existing drawing is converted (PDF,
   image, EAGLE or Altium export), its placement and wiring are followed.
2. **Clean geometry.** Junction dots mark every point where three or more wires
   meet. No wire overlaps another net's wire, ends or bends on it, or crosses a
   symbol body, field text or label.
3. **Power and ground** use standard power symbols (`power:GND`, `power:GNDA`,
   `power:+12V`, `power:VCC`, …), with the net name as the symbol's value, one
   per local cluster of pins joined by wires.
4. **Labels and ports only where needed:**
   - nets that continue on another sheet (global or hierarchical labels, one per
     sheet where possible);
   - genuinely complex connections where a wire would be confusing;
   - a named net with a single pin on the sheet.

   Never one label per pin. An optional name tag (one local label placed on a
   net's own wire) may show an important net name; it carries no connection.
5. **Multi-sheet designs** use a root sheet and one sub-sheet per functional
   block; nets cross sheets through global labels.
6. **Proof before presenting:** a KiCad netlist export compared with the
   intended netlist, ERC, and the geometry audit
   (`eda_agent.core.kicad_schematic_audit`).

## Implementation

| Where | What |
|---|---|
| `eda_agent.core.kicad_schematic_wired` | `build_wired_schematic` (one sheet) and `build_wired_hierarchy` (root + sub-sheets): placement from hints or connectivity, grid A* wire router, power symbols, global labels only for cross-sheet nets, label fallback reported per net, optional `tag_nets` |
| MCP `kicad_generate_schematic`, `kicad_generate_project` | `style="wires"` is the default; `style="labels"` is the legacy layout and is not used for deliverables. Plan parts accept `unit` (multi-unit parts) and `x_mm` / `y_mm` / `rotation` placement hints |
| `skills/circuit-design-skill/scripts/generate.py` | draws its KiCad schematic with the wire router (the engine loads from the plugin's `eda-agent/src` with the standard library only) |
| `skills/circuit-design-skill/scripts/verify.py` | resolves connectivity from wires, junctions, labels and power symbols |
| Skills `kicad-core`, `kicad-10-workflow`, `circuit-design-skill`, `electronics-ai-circuit-design`, `electronics-ai-pro-pcb-designer` | state the rule |

The legacy label builder (`eda_agent.core.kicad_schematic.build_schematic`)
remains for compatibility and for the label fallback.

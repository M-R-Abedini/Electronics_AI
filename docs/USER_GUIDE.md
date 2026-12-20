# Electronics AI User Guide (Unified Skill & Complete Command Reference)

[راهنمای فارسی](USER_GUIDE.fa.md) · [Main README](../README.md)

**Electronics AI** is a deterministic hardware engineering engine for circuit design, PCB placement/routing, 20-rule SI/PI/EMC/HV/instrumentation auditing, and fabrication release across **KiCad 10** and **Altium Designer**, packaged into **one unified skill (`skills/electronics-ai/SKILL.md`)** and **7 slash commands** that work seamlessly across **Claude Code**, **Codex**, and **Antigravity**.

---

## 1. One-Minute Quickstart (KiCad 10 — No Altium Required)

```powershell
# 1. Configure KiCad backend + register MCP + sync unified skill & 7 commands for Claude Code, Codex, or Antigravity
pixi run python scripts/plugin_runtime.py --client claude-code setup-kicad
pixi run python scripts/plugin_runtime.py --client codex setup-kicad
pixi run python scripts/plugin_runtime.py --client antigravity setup-kicad
# Or configure all supported clients at once:
pixi run python scripts/plugin_runtime.py --client all setup-kicad

# 2. Verify KiCad 10.x (>= 10.0.8), Freerouting 2.6.0 (SHA-256), Java, Rust placer_core, and skill sync across all 3 clients
pixi run python scripts/plugin_runtime.py doctor

# 3. (Optional) Re-sync MCP + unified skill + 7 commands for any client
pixi run python configure_suite.py --client antigravity --apply
pixi run python configure_suite.py --client codex --apply
pixi run python configure_suite.py --client claude-code --apply
```

### Multi-Client Paths (Claude Code, Antigravity & Codex)

| Client | MCP Config | Unified Skill (`electronics-ai`) | 7 Commands Path & Invocation |
| :--- | :--- | :--- | :--- |
| **Claude Code** | `~/.claude.json` | `~/.claude/skills/electronics-ai/` | `~/.claude/commands/*.md` — `/design-pcb`, etc. |
| **Antigravity** | `~/.gemini/config/mcp_config.json` | `~/.gemini/config/skills/electronics-ai/` | `~/.gemini/config/skills/<cmd>/SKILL.md` — native `/design-pcb`, etc. |
| **Codex** | `~/.codex/config.toml` (+ plugin cache) | `~/.codex/skills/electronics-ai/` | `~/.codex/prompts/*.md` — `/prompts:design-pcb` or `$electronics-ai` |

Restart your AI client (Claude Code, Codex, or Antigravity) after applying configuration changes. Switch backends at any time via:
- `pixi run python scripts/plugin_runtime.py set-backend --backend kicad`
- `pixi run python scripts/plugin_runtime.py set-backend --backend altium --altium-exe "C:\Program Files\Altium\AD26\X2.EXE"`

---

## 2. Table 1: Chat Slash Commands (`.claude/commands/` & Unified `electronics-ai` Skill)

Invoke any of these 7 commands directly in chat (or ask in plain natural language):

| Command | Purpose | Automated Engine Stages & Tools |
| :--- | :--- | :--- |
| **`/design-pcb <path>`** | End-to-end PCB layout, floorplanning, `S6a` pre-routing, Freerouting, `F.Fab` legend offload, sheet centering & visual QA | `placer__inspect` -> `placer__intent_draft` -> `placer__intent_validate` -> `placer__place_board(floorplan=true, route=true, s6a=true, silkscreen_policy="assembly_only")` -> `placer__gallery(include_images=true)` -> `placer__diagnose` -> `center_board_on_sheet()` -> `placer__apply` |
| **`/audit-pcb <path>`** | Deep strictly read-only audit without modifying board files | `placer__inspect` + `placer__score(route=false)` + **20-Rule EMC/SI/PI/HV/Instrumentation Lint** + Silkscreen/Assembly DFM + `placer__gallery(include_images=true)` |
| **`/refine-pcb <path>`** | Targeted Safe ECO cluster or single-part optimization | `placer__diagnose` -> `placer__place_cluster(preserve_routing="outside_cluster")` or `placer__refine(preview=true/false)` -> visual re-check (`P9`) |
| **`/design-circuit`** | Evidence-led circuit design, SPICE simulation, sourcing, BOM & wires-first schematic | `references/circuit-design/workflow.md` + `scripts/generate_with_footprints.py` + `verify.py` + `supply__search_jlcpcb_lcsc` / `supply__search_isee_sisoog` + `kicad_generate_schematic(style="wires")` |
| **`/new-part`** | Datasheet-verified symbol (`.kicad_sym`) & IPC-7351B footprint (`.kicad_mod`, 50%–65% QFN paste grid) | `references/domains/new-part-ipc7351.md` + `tools/pcb_solver/generate_footprint.py` |
| **`/fab-release <path>`** | Manufacturer-ready fabrication release & 4-track independent review | `kicad-cli sch erc` + `kicad-cli pcb drc --refill-zones --schematic-parity` + `center_board_on_sheet()` + Gerber X2, Excellon, BOM, CPL, `F.Fab` assembly PDF, `WAIVERS.md` |
| **`/setup-eai`** | Install, diagnose, switch KiCad/Altium backend, and configure MCP clients | `scripts/plugin_runtime.py setup-kicad` / `set-backend` / `doctor` + `configure_suite.py` |

---

## 3. Table 2: KiCad Engine MCP Tools (`placer__*`)

| MCP Tool | Mode | Key Parameters | Purpose |
| :--- | :---: | :--- | :--- |
| `placer__inspect` | Read-only | `board_path`, `intent_path`, `mechanical_refs` | Inspect Board IR, stackup policy, HDI rule conflicts, fixed anchors, silkscreen audit & unknowns |
| `placer__score` | Read-only | `board_path`, `intent_path`, `route`, `s6a`, `router_timeout_s` | Measure baseline Pro Score, legality, critical loops, PathFinder congestion, 20-Rule Lint & DRC |
| `placer__intent_draft` | Intent file | `board_path`, `out_path`, `patches` | Draft `design_intent.json` and open engineering questions |
| `placer__intent_validate` | Read-only | `board_path`, `intent_path` | Validate `design_intent.json` with zero errors (`P6`) and compute canonical `intent_sha256` |
| `placer__place_board` | Sandbox | `board_path`, `intent_path`, `floorplan`, `route`, `s6a`, `side_policy`, `silkscreen_policy`, `fab_profile`, `strategy`, `seed` | Full pipeline: Rust 2-phase SA + optional inner planes (`stackup_policy="propose"`) + critical pre-routing (`s6a`, preserving locked copper) + Freerouting + closed-loop repair + verified `center_on_sheet` + `F.Fab`/`B.Fab` offload |
| `placer__place_cluster` | Sandbox | `board_path`, `refs`, `intent_path`, `preserve_routing`, `route`, `silkscreen_policy`, `seed` | Local cluster ECO locking outside footprints, preserving healthy outside copper (`outside_cluster`), and optionally re-routing the moved cluster |
| `placer__gallery` | Read-only | `runs`, `include_images`, `title` | Render & return Top, Bottom, and `assembly_fab` PNGs for visual QA |
| `placer__diagnose` | Read-only | `run`, `include_images`, `kinds`, `limit`, `offset` | Localized visual crops and exact numeric root causes for DRC, lint, utilization, congestion, and unrouted issues |
| `placer__refine` | Sandbox | `run`, `change` / `changes`, `preview`, `route_timeout_s` | Equal-budget A/B testing of single-part or atomic multi-part batches (1-6 footprints, up to 12 rounds) |
| `placer__apply` | Transactional write | `run`, `adapter`, `in_place`, `center_on_sheet`, `dry_run`, `target_path`, `use_routed` | Safe apply (`in_place=false` sibling file default; live SHA-256 + backup + optional verified sheet centering + `apply_id`) |
| `placer__revert` | Rollback | `apply_id`, `force` | Instant `< 2 s` rollback to verified pre-apply backup |

---

## 4. Table 3: Direct Terminal CLI Tasks (`pixi run ...`)

| CLI Task | Description |
| :--- | :--- |
| `pixi run doctor` | Full Electronics AI 2.0 environment & client readiness diagnostic |
| `pixi run build-core` | Build and install Rust `placer_core` acceleration (`maturin develop --release`) |
| `pixi run test-core` | Run Rust unit tests (`cargo test --lib`) |
| `pixi run test-placer` | Run full Python `placer` test suite |
| `pixi run lint-placer` | Run `ruff check` on `placer` source and tests |
| `pixi run intent` | CLI for drafting and validating `design_intent.json` |
| `pixi run place` | Run full placement & routing pipeline from CLI |
| `pixi run s6a` | Run `S6a` critical escape / HV mains / diff-pair pre-router standalone |
| `pixi run route-check` | Verify Freerouting DSN -> SES toolchain roundtrip |
| `pixi run apply` | Apply or revert a sandboxed run from CLI |
| `pixi run placer-mcp` | Launch standalone `electronics-ai-placer` stdio MCP server |
| `pixi run bench` | Run multi-board placement/routing benchmarks |
| `pixi run calibrate` | Calibrate Pro Score weights and metrics |
| `pixi run impedance` | Run golden impedance calculator verification |
| `pixi run roundtrip` | Verify lossless `.kicad_pcb` read/write roundtrip |
| `pixi run macro-proof` / `cypress` | Macro proof & regression verification tasks |
| `pixi run py` / `java-version` | Run Python with `PYTHONPATH` configured / display OpenJDK 25 version |

---

## 5. Protected Engineering Guarantees

- **Precedence Law:** `placer__*` is always the primary KiCad engine; auxiliary scripts (`trace_calc.py`, `generate_footprint.py`, `render_3d.py`, `verify_layout_physics.py`, SPICE tools) never override it.
- **`assembly_only` Default:** Component `Reference` designators live on `F.Fab`/`B.Fab` (Ref-only, `0.16–1.00 mm`, `1:7` stroke) and never constrain placement or routing; user silkscreen obeys IPC-7351 (`15–25 um` cured ink).
- **Wires-First Schematics:** Real wires, junctions, and power symbols; labels only between sheets or where a wire cannot be drawn cleanly.
- **Locked Copper Preservation:** `S6a` and `Freerouting` preserve designer `locked` pre-route power tracks and vias (`strip="unlocked"`).
- **20-Rule Physics Lint + Visual QA:** Hartley SI/PI (Rules 1-14), IEC/EN 61010-1 HV outer-layer & prepreg (Rules 15-18), Precision Instrumentation Seebeck thermal-EMF & AFE crosstalk (Rules 19-20) with unwaived `raw_score`, plus Top + Bottom + `assembly_fab` visual inspection.

---

## 6. Feedback & Suggestions

Share ideas, workflow requests, or sample boards via [GitHub Issues](https://github.com/M-R-Abedini/Electronics_AI/issues/new/choose) or [GitHub Discussions](https://github.com/M-R-Abedini/Electronics_AI/discussions).

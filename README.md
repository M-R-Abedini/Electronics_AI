# Electronics AI

[![Release](https://img.shields.io/github/v/release/M-R-Abedini/Electronics_AI?color=22c55e&label=Release)](https://github.com/M-R-Abedini/Electronics_AI/releases/latest)
[![Tests](https://github.com/M-R-Abedini/Electronics_AI/actions/workflows/tests.yml/badge.svg)](https://github.com/M-R-Abedini/Electronics_AI/actions/workflows/tests.yml)
[![CodeQL](https://github.com/M-R-Abedini/Electronics_AI/actions/workflows/codeql.yml/badge.svg)](https://github.com/M-R-Abedini/Electronics_AI/actions/workflows/codeql.yml)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Rust Core](https://img.shields.io/badge/Rust-placer__core-000000?logo=rust&logoColor=white)](crates/placer-core/)
[![License](https://img.shields.io/badge/License-MIT%20%2F%20Apache--2.0-blue.svg)](THIRD_PARTY_NOTICES.md)

[English](README.md) · [User Guide](docs/USER_GUIDE.md) · [راهنمای کاربری فارسی](docs/USER_GUIDE.fa.md) · [فارسی](docs/README.fa.md) · [简体中文](docs/README.zh-CN.md) · [العربية](docs/README.ar.md)

**Electronics AI** is a local hardware engineering suite for **KiCad 10**, **Altium Designer**, and **SPICE circuit design**. It connects your AI coding client to deterministic PCB placement, multi-layer routing, physics and DFM auditing, wires-first schematic generation, component sourcing (global and regional distributors), and native EDA automation through one local MCP gateway (`mcp-electronics-ai`), one unified engineering skill ([`skills/electronics-ai/SKILL.md`](skills/electronics-ai/SKILL.md)), and 7 chat slash commands across **Claude Code**, **Codex**, and **Antigravity**.

<p align="center">
  <img src="docs/media/showcase_hero_3d.png" alt="Electronics AI v2.0.0 real unseen PCB placement, routing, and 3D render showcase" width="100%">
</p>

## Engine Pipeline in Action

Real unseen open-source KiCad boards placed with Rust-accelerated simulated annealing and rigid circuit macros, pre-routed on critical nets (S6a), routed to **0 DRC**, and verified with Law P9 copper QA and KiCad 10 raytraced 3D renders:

<p align="center">
  <img src="docs/media/showcase_pipeline_demo.gif" alt="Electronics AI 5-stage autonomous PCB engineering pipeline animation" width="96%">
</p>

## Measured Benchmark Performance (12 Unseen Real-World Boards)

Evaluated on 12 unseen open-source KiCad boards (blind U1, SHA-256 sealed U2, RP2040, and greenfield): **12/12 DRC-clean (`0` new DRC)**, **12/12 legal placement**, **`0` via wipeouts**, **`87.95%` median** and **`84.18%` mean** routed coverage on the 5-pass gate (and up to `93.5%` on `antmicro_usbc_pd` with `lint 28.58 > human 28.54`, and `78.2%` with `2/2` USB differential pairs closed on 227-footprint `Bus Pirate 6` in the 40-pass pilot).

<p align="center">
  <img src="docs/media/showcase_benchmark_12boards.png" alt="Electronics AI v2.0.0 12-board unseen PCB benchmark chart" width="96%">
</p>

> **Have a suggestion or idea?** We actively welcome feedback, workflow ideas, feature requests, and sample test boards. Open a thread in [GitHub Discussions](https://github.com/M-R-Abedini/Electronics_AI/discussions) or submit a suggestion via [GitHub Issues](https://github.com/M-R-Abedini/Electronics_AI/issues/new/choose).

---

## Capabilities

### 1. KiCad 10 PCB Placement & Multi-Layer Routing (`placer__`)

- **Rust-accelerated placement engine (`crates/placer-core`):** 2-phase simulated annealing with soft-overlap tunneling, analytical and SA-only starts, legality enforcement (courtyard, outline, keepouts), collinear rail snapping, regularity optimization, and hierarchical floorplanning.
- **Declarative design intent (`design_intent.json`):** Automatic netlist-driven intent drafting and schema validation for component roles (decoupling caps, crystals, power stages, ESD diodes), differential pairs, functional blocks, domain isolation, `edge_rails`, `arrays`, custom affinities/repulsions, and per-net layer/width rules (`net_layer_rules`).
- **Multi-layer plane & critical-copper routing:** Opt-in inner plane and mounting-hole keepout generation (`stackup_policy="propose"`), critical-copper pre-routing (BGA fanout escapes, plane taps, differential pairs, HV mains highways) preserving designer-locked copper, Specctra DSN/SES Freerouting execution with DRC attribution, post-route healing, and bounded closed-loop congestion fallback.
- **Safe ECO & surgical refinement:** Cluster-only optimization (`placer__place_cluster`) with `preserve_routing="outside_cluster"` and optional re-routing that keeps healthy outside copper intact, plus equal-budget A/B testing of single-part or atomic multi-part batches (`placer__refine`, 1-6 parts).
- **Verified sheet centering & transactional apply/revert:** Rigid sheet centering proven by UUID pose checks, copper fill area parity, and KiCad DRC; safe copy-by-default apply (`in_place=false`) or transactional in-place apply with live SHA-256 checks, backups, and `< 2 s` `placer__revert`.

### 2. Physics Auditing, DFM & Visual QA

- **20-rule EMC / SI / PI / HV / instrumentation lint:** Automated checks covering Hartley SI/PI rules, IEC/EN 61010-1 high-voltage outer-layer and prepreg clearance rules, and precision instrumentation thermal-EMF and AFE crosstalk rules, reporting both waived `score` and unwaived `raw_score` alongside a strict non-waivable safety whitelist.
- **Assembly & silkscreen DFM:** IPC-7351 silkscreen auditing and `assembly_only` reference designator offload to `F.Fab` / `B.Fab`, keeping silkscreen clean without constraining placement or routing.
- **Native visual QA & diagnostics:** Side-by-side HTML galleries and native Top, Bottom, and `assembly_fab` PNG renders (`placer__gallery`), plus localized diagnostic PNG crops and numeric root causes for DRC, unrouted nets, board utilization, and congestion hotspots (`placer__diagnose`).

### 3. Circuit Design, SPICE & Wires-First Schematics

- **Evidence-led circuit workflow:** Requirements analysis, component sizing, SPICE simulation and verification, structured schematic plans, and BOM generation.
- **Wires-first KiCad schematics:** Single-sheet and multi-sheet hierarchical schematics drawn with real wires, junctions, and power symbols, using labels only between sheets or where direct wiring is not clean ([schematic drawing rules](docs/SCHEMATIC_STYLE.md)).
- **Component sourcing, Parts Hub & library synthesis:** Provider-neutral `part_search`/`part_fetch` (KiCad local, PartReel 21k+ registry, public GitHub libraries, EasyEDA/LCSC C-code, Digi-Key, Mouser, Nexar, element14, TME), Unified Global + Iran Parts Hub (`part_hub_*` for Lion Electronic, Javan Electronic, ISee direct/local catalog, dual-currency IRR/TOMAN/USD BOM audit, and 121-rule substitute ranking), `supply__` adapters, and datasheet-verified KiCad symbol (`.kicad_sym`) and IPC-7351B footprint (`.kicad_mod`, including QFN thermal paste gridding) synthesis.

### 4. Altium Designer Automation, Copper SI/PI & Native Libraries

- **Live schematic & PCB automation (`eda__`):** Component placement, wire and track/via drawing, net labels, power ports, BOM/netlist extraction, panelization, 33-check schematic/PCB lint audit, and native assembly variant management by GUID.
- **Read-only connectivity & snapshots:** Pin-to-net snapshots with SHA-256 digests, per-pin connectivity contracts, before/after diffs, bidirectional schematic-to-PCB pad parity, and concurrent read-only snapshot analysis via a serialized FIFO local command queue.
- **2D copper SI/PI & layout review (`si_pi__`, `layout__`):** Net intent classification, 2D copper geometry and reference-plane coverage inspection ([copper SI/PI workflow](docs/COPPER_SI_PI.md)), physical design rule preview, and stored placement move plans with checkpoints and readback.
- **Native `.SchLib` / `.PcbLib` codecs & cloud libraries (`libraries__`, `cloud__`):** 34 library operations executed through native Python OLE2 codecs without external executables, plus revision-pinned public catalog search and hash-verified library staging.

### 5. Fabrication Release

- End-to-end manufacturer release checks and exports: KiCad ERC, KiCad DRC (`--refill-zones --schematic-parity`), Gerber X2, Excellon drill files, BOM, pick-and-place CPL, `F.Fab` assembly PDF, and structured `WAIVERS.md`.

---

## Chat Slash Commands

All 7 slash commands work identically across **Claude Code**, **Codex**, and **Antigravity** (and can also be triggered in natural language):

| Command | Purpose |
| :--- | :--- |
| `/design-pcb <path>` | Full PCB layout, floorplanning, critical pre-routing, Freerouting, assembly legend offload, verified sheet centering, and visual QA |
| `/audit-pcb <path>` | Strictly read-only board audit (Pro Score, 20-rule EMC/SI/PI/HV/instrumentation lint, silkscreen/assembly DFM, visual gallery) |
| `/refine-pcb <path>` | Targeted Safe ECO cluster optimization or atomic multi-part A/B refinement preserving healthy outside copper |
| `/design-circuit` | Circuit design from requirements to calculations, SPICE simulation, part sourcing, BOM, and wires-first schematic |
| `/new-part` | Datasheet-verified `.kicad_sym` symbol and IPC-7351B `.kicad_mod` footprint synthesis |
| `/fab-release <path>` | ERC/DRC signoff, sheet centering, Gerber X2 / drill / BOM / CPL / assembly PDF export, and `WAIVERS.md` |
| `/setup-eai` | Environment setup, KiCad/Altium backend switching, client registration, and `doctor` diagnostics |

See [docs/USER_GUIDE.md](docs/USER_GUIDE.md) ([راهنمای فارسی](docs/USER_GUIDE.fa.md)) for the full parameter reference for all 11 `placer__*` MCP tools and `pixi run` CLI commands.

---

## Architecture & MCP Surface

```mermaid
flowchart LR
    C["Claude Code / Codex / Antigravity"] --> S["Unified Skill + 7 Slash Commands"]
    C --> M["mcp-electronics-ai (MCP Gateway)"]
    M --> P["placer__ (KiCad 10 + Rust Core + Freerouting)"]
    M --> E["eda__ / si_pi__ / layout__ (Altium Designer)"]
    M --> L["libraries__ / supply__ / cloud__ / route__ / suite__"]
```

- **Core MCP surface (recommended default `--toolset core`, 14 tools):** Exposes the 3 meta-tools (`suite_catalog`, `suite_invoke`, `suite_status`) plus all 11 `placer__*` tools directly, giving one-step KiCad placement/routing with native PNG image returns while keeping context compact and accessing all 528 remaining tools through `suite_invoke`.
- **Minimal MCP surface (`--toolset minimal`, 3 tools):** Exposes only `suite_catalog`, `suite_invoke`, and `suite_status` for ultra-compact context.
- **Full MCP surface (`--toolset full`, 539 tools):** Advertises all namespaced tools directly across `placer__`, `eda__`, `si_pi__`, `layout__`, `libraries__`, `supply__`, `cloud__`, `route__`, `suite__`, and `telemetry__`.
- **Standalone KiCad placer server (optional development mode):** `pixi run placer-mcp` runs the `electronics-ai-placer` stdio server directly.

---

## Quickstart

### Requirements

- **OS:** Windows (full KiCad 10 + Altium Designer support) or Linux (KiCad / Python / Rust core)
- **Runtime:** Python 3.12 (or [Pixi](https://pixi.sh/))
- **EDA (use either or both):** KiCad 10 + Java 21+ / Freerouting 2.5.0 for the KiCad engine; licensed Altium Designer (tested live on Altium Designer 26) for the Altium bridge
- **Optional Rust acceleration:** Rust toolchain + `maturin` to compile `crates/placer-core`

### Option A: KiCad-First Setup (Claude Code, Codex, Antigravity)

```powershell
git clone https://github.com/M-R-Abedini/Electronics_AI.git
Set-Location Electronics_AI

# Configure KiCad backend, register MCP, and sync the unified skill + 7 commands
# Replace `all` with `claude-code`, `codex`, or `antigravity` for a single client
pixi run python scripts/plugin_runtime.py --client all setup-kicad

# Verify KiCad 10, Freerouting 2.5.0 (SHA-256), Java, Rust placer_core, and client configs
pixi run python scripts/plugin_runtime.py doctor
```

Switch between KiCad and Altium backends at any time:

```powershell
pixi run python scripts/plugin_runtime.py set-backend --backend kicad
pixi run python scripts/plugin_runtime.py set-backend --backend altium --altium-exe "C:\Program Files\Altium\AD26\X2.EXE"
```

Optional Rust core build:

```powershell
pixi run build-core
# or: maturin develop --release -m crates/placer-core/Cargo.toml
```

### Option B: Altium Designer & Multi-Client Setup

```powershell
git clone https://github.com/M-R-Abedini/Electronics_AI.git
Set-Location Electronics_AI
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe scripts/plugin_runtime.py bootstrap --altium-exe "C:\Program Files\Altium\AD26\X2.EXE" --library-dir "D:\MyProject\Libraries"
.\.venv\Scripts\python.exe scripts/plugin_runtime.py --client claude-code configure-clients --apply
.\.venv\Scripts\python.exe scripts/plugin_runtime.py doctor --probe-backends
```

Supported `--client` targets: `claude-code`, `codex`, `antigravity`, `claude-desktop`, `cursor`, `windsurf`, `vscode`, and `all`.

### Option C: Codex Plugin Package

```powershell
.\.venv\Scripts\python.exe scripts/build_plugin.py --output dist --smoke
codex plugin marketplace add ./dist/marketplace --json
$installedPlugin = codex plugin add mcp-electronics-ai@electronics-ai --json | ConvertFrom-Json
$pluginRoot = $installedPlugin.installedPath
py -3.12 "$pluginRoot\scripts\plugin_runtime.py" bootstrap --altium-exe "C:\Program Files\Altium\AD26\X2.EXE" --library-dir "D:\MyProject\Libraries"
py -3.12 "$pluginRoot\scripts\plugin_runtime.py" doctor --probe-backends
```

### Updating Safely & Consolidating MCP Clients

Electronics AI never auto-updates silently in the background. A cached 24-hour release check surfaces available updates in `doctor`, `suite_status`, and a non-blocking startup stderr banner (opt out with `ELECTRONICS_AI_NO_UPDATE_CHECK=1`):

```powershell
# Check latest release or preview update steps without modifying disk
pixi run python scripts/plugin_runtime.py update --check
pixi run python scripts/plugin_runtime.py update --dry-run

# Apply update (Git: fast-forward origin/main + conditional deps/Rust rebuild; Packaged ZIP: SHA-256 verified atomic swap)
# Also migrates clients cleanly to one unified mcp-electronics-ai (--toolset core) server with automatic backup
pixi run python scripts/plugin_runtime.py --client all update --prune-duplicates

# Roll back the last update if needed
pixi run python scripts/plugin_runtime.py update --rollback
```

---

## Documentation

| Document | Description |
| :--- | :--- |
| [docs/USER_GUIDE.md](docs/USER_GUIDE.md) / [راهنمای فارسی](docs/USER_GUIDE.fa.md) | Complete command, MCP tool, and `pixi run` CLI reference |
| [skills/electronics-ai/SKILL.md](skills/electronics-ai/SKILL.md) | Unified engineering skill and workflow rules |
| [docs/COPPER_SI_PI.md](docs/COPPER_SI_PI.md) | 2D copper SI/PI inspection and constraint workflow |
| [docs/SCHEMATIC_STYLE.md](docs/SCHEMATIC_STYLE.md) | Wires-first schematic generation standard |
| [docs/PRODUCT_SAFETY.md](docs/PRODUCT_SAFETY.md) | Native edit safety, checkpoints, and rollback rules |
| [docs/SUPPLY_CHAIN.md](docs/SUPPLY_CHAIN.md) | Component search and supply-chain adapters |
| [docs/AUTOROUTE.md](docs/AUTOROUTE.md) | Freerouting integration and verification scope |
| [docs/PLUGIN_PACKAGE.md](docs/PLUGIN_PACKAGE.md) & [docs/INSTALLER.md](docs/INSTALLER.md) | Packaging, installation, and client configuration |
| [CONTRIBUTING.md](CONTRIBUTING.md) & [SECURITY.md](SECURITY.md) | Development setup, testing, and security policy |

---

## Operational Notes

- **Explicit unknowns:** Calculators, connectivity snapshots, and SI/PI inspectors report missing stackup, current, or topology data explicitly rather than guessing a pass.
- **Native Altium sessions:** Back up open designs before bulk native edits; an open modal dialog pauses script dispatch (`proj_sync_pcb` requires `allow_modal=True`), and EDA JSON parameters above `U+00FF` are rejected before dispatch to prevent character substitution.
- **Privacy by default:** Optional telemetry/dataset collection is disabled by default ([docs/TELEMETRY.md](docs/TELEMETRY.md)).

---

## Feedback & Suggestions

We would love to hear your suggestions, ideas, and real-world hardware workflows:

- **Share suggestions & feature ideas:** Open an issue using the [Feature / Suggestion template](https://github.com/M-R-Abedini/Electronics_AI/issues/new/choose).
- **Ask questions or discuss workflows:** Join [GitHub Discussions (Q&A)](https://github.com/M-R-Abedini/Electronics_AI/discussions/categories/q-a).
- **Report a bug:** Submit a reproducible report via [Bug Reports](https://github.com/M-R-Abedini/Electronics_AI/issues/new/choose).
- **Contribute:** See [CONTRIBUTING.md](CONTRIBUTING.md) for local setup and test commands.

---

## License

Suite coordination, KiCad placer, and native library codecs: **MIT**. EDA backend: **Apache-2.0**. See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) and [UPSTREAM.json](UPSTREAM.json) for full license scope and attributions.

# Setup, Multi-Client Configuration & Diagnostics (`/setup-eai`)

Resolve the plugin/repository root from this file's location (four parents above `references/setup/setup-and-doctor.md`, or two parents above `skills/electronics-ai/SKILL.md`). Use `scripts/plugin_runtime.py` and `configure_suite.py`; read [setup & packaging](../../../../docs/PLUGIN_PACKAGE.md) and [desktop & client setup](../../../../docs/INSTALLER.md) for full details.

---

## 1. KiCad-First Setup (Claude Code, Codex, Antigravity: No Altium Required)

For KiCad 10 placement, routing (`placer__*`), wire-first schematics, and circuit design without Altium Designer:

```powershell
# 1. Initialize KiCad backend and register MCP + unified skill & commands for Claude Code (or codex / all)
pixi run python scripts/plugin_runtime.py --client claude-code setup-kicad

# 2. Switch between kicad and altium backends at any time
pixi run python scripts/plugin_runtime.py set-backend --backend kicad

# 3. Verify KiCad 10, Freerouting 2.5.0 (SHA-256), Java, Rust placer_core, and Claude skills
pixi run python scripts/plugin_runtime.py doctor
```

### Universal Toolchain Auto-Discovery (`eda_agent.placer.toolchain`)
Claude Code, Codex, and Antigravity share one discovery chain with zero per-client environment hacks:
- **KiCad 10.0.8:** `ELECTRONICS_AI_KICAD`, `C:\Program Files\KiCad\10.0`, or `kicad-cli` on `PATH`.
- **Freerouting 2.5.0 JAR (SHA-256 verified):** `ELECTRONICS_AI_FREEROUTING_JAR`, `.runtime/tools/freerouting/`, `$ELECTRONICS_AI_PLUGIN_DATA/tools/freerouting/`, `~/.electronics_ai/tools/freerouting/`, `%LOCALAPPDATA%/Electronics_AI/tools/freerouting/`.
- **Java (JDK 21+ / OpenJDK 25):** `ELECTRONICS_AI_JAVA`, `CONDA_PREFIX`, `JAVA_HOME`, `PATH`, `.pixi/envs/default`, `~/.electronics_ai/tools/`, `%LOCALAPPDATA%/Electronics_AI/tools/`, and standard Windows JDK roots.
- **Rust `placer_core` acceleration:** Built automatically during `bootstrap` if a wheel or `cargo` + `maturin` is present (non-fatal; Python fallback always works). Manual build:
  ```powershell
  maturin develop --release -m crates/placer-core/Cargo.toml
  ```
- **Optional Live KiCad IPC (`kipy`):** Only required for live editing inside an open KiCad GUI window (`pip install kicad-python` + enable `Preferences -> Plugins -> Enable KiCad API`). File-based `placer__*` tools work without it.

---

## 2. Altium Designer Setup (Windows + Separately Installed Altium)

Before configuration, the Windows PowerShell launcher exposes only `suite_status`; this proves neither native bridge readiness nor Altium connectivity.

```powershell
# Inspect current configuration (read-only)
py -3.12 scripts/plugin_runtime.py doctor --probe-backends

# Full Altium bootstrap (builds independent private Python 3.12 env + EDA wheel)
py -3.12 scripts/plugin_runtime.py bootstrap `
  --altium-exe "C:\Program Files\Altium\AD26\X2.EXE" `
  --library-dir "D:\MyProject\Libraries"
```

- Connection / plugin ID: `mcp-electronics-ai`, marketplace `electronics-ai`.
- Default writable data directory: `~/.codex/plugins/data/mcp-electronics-ai`; native runtime/workspace under `%LOCALAPPDATA%/ElectronicsAI`. Override only with `ELECTRONICS_AI_PLUGIN_DATA`.
- Re-running `bootstrap` preserves library roots, tool restrictions, timeouts, and native workspace identity while preparing a clean environment.
- Normal `serve` resolves current package code and never installs dependencies or launches Altium.

---

## 3. Syncing Unified Skill & 7 Slash Commands Across Claude Code, Codex & Antigravity

`configure_suite.py --client <client> --apply` (and `plugin_runtime.py --client <client> configure-clients --apply`) atomically registers MCP AND syncs the unified `electronics-ai` skill + all 7 commands for every supported client:
- **Claude Code (`--client claude-code`):** `~/.claude.json`, `~/.claude/skills/electronics-ai/`, and `~/.claude/commands/*.md` (`/design-pcb` .. `/setup-eai`).
- **Antigravity (`--client antigravity`):** `~/.gemini/config/mcp_config.json`, `~/.gemini/config/skills/electronics-ai/`, and 7 native slash-command skills `~/.gemini/config/skills/<cmd>/SKILL.md` (`/design-pcb` .. `/setup-eai`).
- **Codex (`--client codex`):** `~/.codex/config.toml`, `~/.codex/skills/electronics-ai/`, and `~/.codex/prompts/*.md` (`/prompts:design-pcb` .. `/prompts:setup-eai`).

```powershell
# Preview plan first (read-only)
pixi run python configure_suite.py --client antigravity

# Apply atomically with backup (works for claude-code, codex, antigravity, or all)
pixi run python configure_suite.py --client antigravity --apply
pixi run python configure_suite.py --client codex --apply
pixi run python configure_suite.py --client claude-code --apply
```

- Unrelated user-authored skills or commands (without our managed marker) are **never** overwritten or deleted.
- Pass `--prune-duplicates` with `--apply` to safely remove redundant standalone `eda-agent`, `electronics-ai-placer`, or `electronics-ai-kicad` entries (exact backups are written first; unrelated MCP servers are never touched).
- Restart Claude Code / Codex / Antigravity after applying configuration changes so the reconnected MCP server and synced skills load cleanly.

---

## 4. Safe Updating, Version Checks & Rollback (`/setup-eai update`)

Electronics AI never auto-modifies code silently in the background. A lightweight 24-hour cached notifier checks GitHub Releases in `doctor`, `suite_status`, and a non-blocking startup stderr notice (disable with `ELECTRONICS_AI_NO_UPDATE_CHECK=1`).

```powershell
# Check for newer releases or preview exact steps without touching disk
pixi run python scripts/plugin_runtime.py update --check
pixi run python scripts/plugin_runtime.py update --dry-run

# Apply update (Git: fast-forward origin/main; Packaged ZIP: SHA-256 verified atomic swap)
pixi run python scripts/plugin_runtime.py --client all update --prune-duplicates

# Pin to a specific GitHub Release tag, or roll back the previous update
pixi run python scripts/plugin_runtime.py update --tag v2.1.0
pixi run python scripts/plugin_runtime.py update --rollback
```

---

## 5. Verification & Safety Guardrails

- For Altium live checks after setup: reconnect the plugin, discover `eda__app_context` via `suite_catalog`, and run a read-only `suite_invoke` only when Altium is open and native testing is in scope. Check installed package version and native script version separately. Never use a production circuit as a setup fixture.
- Do not clear native ownership markers to force a launch or switch a live editor to another workspace. Report failed initialization with its diagnostic and stop rather than replaying native writes.
- Read [native edit safeguards](../../../../docs/PRODUCT_SAFETY.md) for checkpoints/units and [autorouting limits](../../../../docs/AUTOROUTE.md) before router setup; generated SES data does not prove native import or clean DRC.

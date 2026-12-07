---
description: Install, diagnose, update, switch KiCad/Altium backend, and configure Electronics AI MCP + unified skill across Claude Code, Codex, and Antigravity.
argument-hint: [kicad | altium | doctor | update | claude-code | codex | all]
---

Follow `skills/electronics-ai/SKILL.md` and `skills/electronics-ai/references/setup/setup-and-doctor.md`.

Requested setup action: `$ARGUMENTS`

Execute safely (never overwrite unmanaged user configs or use production boards as setup fixtures):
1. **Read-Only Diagnostics First:** Run `pixi run python scripts/plugin_runtime.py doctor` (or `py -3.12 scripts/plugin_runtime.py doctor`) to inspect KiCad 10, Freerouting 2.5.0 SHA-256, Java, Rust `placer_core`, active backend (`kicad` vs `altium`), update status, and client skill sync status.
2. **Safe Update & Rollback (`update`):** Preview first with `scripts/plugin_runtime.py update --check` or `--dry-run`, then update with `scripts/plugin_runtime.py --client all update` (supports `--tag vX.Y.Z`, `--prune-duplicates`, and `--rollback`).
3. **KiCad-First Setup (No Altium Required):** Run `pixi run python scripts/plugin_runtime.py --client all setup-kicad` (uses `--toolset core`: 3 `suite_*` + 11 direct `placer__*` tools).
4. **Backend Switching:** Use `pixi run python scripts/plugin_runtime.py set-backend --backend kicad` (or `--backend altium --altium-exe <X2.EXE>`).
5. **Client Registration & Skill/Command Sync:** Preview `configure_suite.py --client <client>` first, then apply with `--apply` (and optional `--prune-duplicates`) to atomically register one unified `mcp-electronics-ai` endpoint and sync the unified `electronics-ai` skill + 7 slash commands.
6. Remind the user to restart their AI client after applying configuration changes.

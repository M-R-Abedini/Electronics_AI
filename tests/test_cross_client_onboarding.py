"""Tests for Claude Code skills sync, KiCad-only setup, backend switching, and placer doctor."""
from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import configure_suite
from scripts import plugin_runtime


def _make_fake_root(tmp_path: Path) -> Path:
    root = tmp_path / "pkg"
    (root / "scripts").mkdir(parents=True)
    (root / "scripts" / "plugin_runtime.py").write_text("# stub\n", encoding="utf-8")
    (root / "eda_stdio.py").write_text("# stub\n", encoding="utf-8")
    (root / "suite_libraries_native.py").write_text("# stub\n", encoding="utf-8")
    for name in ("kicad-core", "electronics-ai-pro-pcb-designer"):
        sdir = root / "skills" / name
        sdir.mkdir(parents=True)
        (sdir / "SKILL.md").write_text(f"# {name}\n", encoding="utf-8")
        (sdir / "helper.py").write_text("x = 1\n", encoding="utf-8")
    return root


def test_sync_claude_skills_copies_managed_and_preserves_user_skills(tmp_path):
    root = _make_fake_root(tmp_path)
    home = tmp_path / "home"
    # Pre-create an unrelated user skill without our marker
    user_skill = home / ".claude" / "skills" / "kicad-core"
    user_skill.mkdir(parents=True)
    (user_skill / "SKILL.md").write_text("# custom user override\n", encoding="utf-8")

    dry = configure_suite.sync_claude_skills(root, home=home, apply=False)
    assert dry["applied"] is False
    assert dry["discovered"] == 2
    by_name = {r["skill"]: r for r in dry["skills"]}
    assert by_name["kicad-core"]["status"] == "skipped_unmanaged"
    assert by_name["electronics-ai-pro-pcb-designer"]["status"] == "pending"

    applied = configure_suite.sync_claude_skills(root, home=home, apply=True)
    assert applied["applied"] is True
    assert (user_skill / "SKILL.md").read_text(encoding="utf-8") == "# custom user override\n"
    synced_dir = home / ".claude" / "skills" / "electronics-ai-pro-pcb-designer"
    assert (synced_dir / "SKILL.md").is_file()
    assert (synced_dir / configure_suite.MANAGED_SKILL_MARKER).is_file()

    # Second run is a clean idempotent no-op
    again = configure_suite.sync_claude_skills(root, home=home, apply=True)
    by_name_2 = {r["skill"]: r for r in again["skills"]}
    assert by_name_2["electronics-ai-pro-pcb-designer"]["status"] == "up_to_date"
    assert by_name_2["electronics-ai-pro-pcb-designer"]["changed"] is False


def test_configure_clients_claude_code_syncs_skills_automatically(tmp_path):
    root = _make_fake_root(tmp_path)
    python = tmp_path / "python.exe"
    python.write_text("", encoding="utf-8")
    data = tmp_path / "data"
    home = tmp_path / "home"

    res = configure_suite.configure_clients(
        "claude-code", root, python, data, apply=True, home=home, appdata=tmp_path / "roaming",
    )
    assert res["applied"] is True
    assert res["claude_skills"]["synced"] == 2
    cfg = json.loads((home / ".claude.json").read_text(encoding="utf-8"))
    assert configure_suite.SERVER_NAME in cfg["mcpServers"]
    assert (home / ".claude" / "skills" / "kicad-core" / "SKILL.md").is_file()


def test_setup_kicad_and_backend_switch_without_altium(tmp_path):
    root = _make_fake_root(tmp_path)
    data = tmp_path / "data"
    py = Path(sys.executable)

    out = plugin_runtime.setup_kicad(
        data, root, python=py, runtime_dir=tmp_path / "rt", workspace=tmp_path / "ws", probe=False,
    )
    assert out["configured"] is True
    assert out["backend"] == "kicad"
    assert out["ready"] is True
    assert out["altium_is_separate_prerequisite"] is False
    assert "placer" in out and "claude_skills" in out["placer"]

    # Launch configuration validates cleanly with kicad backend
    state, manifest = plugin_runtime.launch_configuration(data, root)
    assert state["backend"] == "kicad"
    resolved = json.loads(manifest.read_text(encoding="utf-8"))
    assert resolved["backends"]["eda"]["env"]["EDA_AGENT_BACKEND"] == "kicad"

    # Switching to altium without --altium-exe fails clearly
    with pytest.raises(ValueError, match="altium-exe"):
        plugin_runtime.set_backend(data, "altium", root)

    # Switching to altium with an existing executable succeeds
    fake_altium = tmp_path / "X2.EXE"
    fake_altium.write_text("", encoding="utf-8")
    switched = plugin_runtime.set_backend(data, "altium", root, altium_exe=fake_altium)
    assert switched["backend"] == "altium"
    assert switched["altium_executable_exists"] is True


def test_try_install_placer_core_survives_broken_shutil_which(tmp_path, monkeypatch):
    cargo = tmp_path / "crates" / "placer-core" / "Cargo.toml"
    cargo.parent.mkdir(parents=True)
    cargo.write_text("[package]\nname = 'placer-core'\n", encoding="utf-8")

    def boom(_cmd):
        raise AttributeError("'NoneType' object has no attribute 'NeedCurrentDirectoryForExePath'")

    monkeypatch.setattr(plugin_runtime.shutil, "which", boom)
    assert plugin_runtime._try_install_placer_core(Path(sys.executable), tmp_path) is False


def test_sync_prunes_stale_managed_skills_and_syncs_claude_commands(tmp_path):
    root = tmp_path / "pkg"
    (root / "skills" / "electronics-ai").mkdir(parents=True)
    (root / "skills" / "electronics-ai" / "SKILL.md").write_text("# unified\n", encoding="utf-8")
    (root / ".claude" / "commands").mkdir(parents=True)
    (root / ".claude" / "commands" / "design-pcb.md").write_text("# design\n", encoding="utf-8")
    (root / ".claude" / "commands" / "audit-pcb.md").write_text("# audit\n", encoding="utf-8")

    home = tmp_path / "home"
    # Stale managed legacy skill -> should be pruned
    stale = home / ".claude" / "skills" / "kicad-core"
    stale.mkdir(parents=True)
    (stale / "SKILL.md").write_text("# old\n", encoding="utf-8")
    (stale / configure_suite.MANAGED_SKILL_MARKER).write_text(
        json.dumps({"managed_by": configure_suite.SERVER_NAME, "skill": "kicad-core", "sha256": "0"}),
        encoding="utf-8",
    )
    # Unmanaged user skill -> must NEVER be pruned
    user_skill = home / ".claude" / "skills" / "my-private-skill"
    user_skill.mkdir(parents=True)
    (user_skill / "SKILL.md").write_text("# keep me\n", encoding="utf-8")
    # Unmanaged user command -> must NEVER be overwritten
    (home / ".claude" / "commands").mkdir(parents=True)
    (home / ".claude" / "commands" / "audit-pcb.md").write_text("# custom audit\n", encoding="utf-8")

    sres = configure_suite.sync_claude_skills(root, home=home, apply=True)
    assert sres["synced"] == 1
    assert [p["skill"] for p in sres["pruned"]] == ["kicad-core"]
    assert not stale.exists()
    assert (user_skill / "SKILL.md").is_file()
    assert (home / ".claude" / "skills" / "electronics-ai" / "SKILL.md").is_file()

    cres = configure_suite.sync_claude_commands(root, home=home, apply=True)
    by_cmd = {r["command"]: r for r in cres["commands"]}
    assert by_cmd["design-pcb"]["status"] == "synced"
    assert by_cmd["audit-pcb"]["status"] == "skipped_unmanaged"
    assert (home / ".claude" / "commands" / "design-pcb.md").read_text(encoding="utf-8") == "# design\n"
    assert (home / ".claude" / "commands" / "audit-pcb.md").read_text(encoding="utf-8") == "# custom audit\n"


def test_codex_and_antigravity_sync_skills_and_commands_safely(tmp_path):
    root = tmp_path / "pkg"
    (root / "scripts").mkdir(parents=True)
    (root / "scripts" / "plugin_runtime.py").write_text("# stub\n", encoding="utf-8")
    (root / "skills" / "electronics-ai").mkdir(parents=True)
    (root / "skills" / "electronics-ai" / "SKILL.md").write_text("# unified\n", encoding="utf-8")
    (root / ".claude" / "commands").mkdir(parents=True)
    (root / ".claude" / "commands" / "design-pcb.md").write_text(
        "---\ndescription: Run full PCB design.\n---\nFollow skills/electronics-ai/SKILL.md.\n",
        encoding="utf-8",
    )
    (root / ".claude" / "commands" / "audit-pcb.md").write_text(
        "---\ndescription: Run PCB audit.\n---\nAudit via skills/electronics-ai/references/kicad-pcb/review.md.\n",
        encoding="utf-8",
    )

    py = tmp_path / "python.exe"
    py.write_text("", encoding="utf-8")
    home = tmp_path / "home"
    data = tmp_path / "data"

    # Unmanaged user skill in Antigravity & unmanaged prompt in Codex must never be overwritten
    (home / ".gemini" / "config" / "skills" / "audit-pcb").mkdir(parents=True)
    (home / ".gemini" / "config" / "skills" / "audit-pcb" / "SKILL.md").write_text("# custom ag\n", encoding="utf-8")
    (home / ".codex" / "prompts").mkdir(parents=True)
    (home / ".codex" / "prompts" / "audit-pcb.md").write_text("# custom codex\n", encoding="utf-8")

    ag_res = configure_suite.configure_clients(
        "antigravity", root, py, data, apply=True, home=home, appdata=tmp_path / "roaming",
    )
    assert ag_res["applied"] is True
    assert ag_res["antigravity_skills"]["synced"] == 1
    ag_cmds = {r["command"]: r for r in ag_res["antigravity_commands"]["commands"]}
    assert ag_cmds["design-pcb"]["status"] == "synced"
    assert ag_cmds["audit-pcb"]["status"] == "skipped_unmanaged"
    ag_cmd_md = (home / ".gemini" / "config" / "skills" / "design-pcb" / "SKILL.md").read_text(encoding="utf-8")
    assert "name: design-pcb" in ag_cmd_md
    assert "../electronics-ai/SKILL.md" in ag_cmd_md
    assert (home / ".gemini" / "config" / "skills" / "audit-pcb" / "SKILL.md").read_text(encoding="utf-8") == "# custom ag\n"
    ag_cfg = json.loads((home / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8"))
    assert configure_suite.SERVER_NAME in ag_cfg["mcpServers"]

    # Re-running Antigravity sync is idempotent and does NOT prune managed command skills
    ag_again = configure_suite.sync_antigravity_skills_and_commands(root, home=home, apply=True)
    assert ag_again["skills"]["pruned"] == []
    assert (home / ".gemini" / "config" / "skills" / "design-pcb" / "SKILL.md").is_file()

    # Codex syncs both skills and prompts
    cx_res = configure_suite.configure_clients(
        "codex", root, py, data, apply=True, home=home, appdata=tmp_path / "roaming",
    )
    assert cx_res["applied"] is True
    assert cx_res["codex_skills"]["synced"] == 1
    cx_prompts = {r["command"]: r for r in cx_res["codex_prompts"]["commands"]}
    assert cx_prompts["design-pcb"]["status"] == "synced"
    assert cx_prompts["audit-pcb"]["status"] == "skipped_unmanaged"
    assert (home / ".codex" / "skills" / "electronics-ai" / "SKILL.md").is_file()
    assert (home / ".codex" / "prompts" / "design-pcb.md").is_file()
    assert (home / ".codex" / "prompts" / "audit-pcb.md").read_text(encoding="utf-8") == "# custom codex\n"

    # doctor_placer reports synced skill counts across all 3 clients
    doc = plugin_runtime.doctor_placer(root, home=home, probe=False)
    assert doc["codex_skills"]["synced"] == 1
    assert doc["antigravity_skills"]["synced"] == 1
    assert doc["antigravity_skills"]["command_skills"] == 1

"""Tests for cross-client Freerouting, Java, and KiCad toolchain auto-discovery."""
from __future__ import annotations

import hashlib
from pathlib import Path
from subprocess import CompletedProcess

import pytest
from eda_agent.placer import toolchain


def test_freerouting_discovers_user_shared_tools_and_skips_old_java(tmp_path, monkeypatch):
    """Freerouting JAR placed in ~/.electronics_ai/tools/freerouting/ is found without env vars."""
    toolchain.freerouting.cache_clear()
    fake_jar_bytes = b"fake-freerouting-jar-for-unit-test"
    fake_sha = hashlib.sha256(fake_jar_bytes).hexdigest()
    jar = tmp_path / ".electronics_ai" / "tools" / "freerouting" / f"freerouting-{toolchain.FREEROUTING_VERSION}.jar"
    jar.parent.mkdir(parents=True)
    jar.write_bytes(fake_jar_bytes)

    java_home = tmp_path / "jdk-25"
    java_bin = java_home / "bin" / ("java.exe" if toolchain.os.name == "nt" else "java")
    java_bin.parent.mkdir(parents=True)
    java_bin.write_text("", encoding="utf-8")

    monkeypatch.delenv("ELECTRONICS_AI_FREEROUTING_JAR", raising=False)
    monkeypatch.delenv("ELECTRONICS_AI_PLUGIN_DATA", raising=False)
    old_java = tmp_path / java_bin.name
    old_java.touch()
    monkeypatch.setenv("ELECTRONICS_AI_JAVA", str(old_java))
    monkeypatch.delenv("CONDA_PREFIX", raising=False)
    monkeypatch.setenv("JAVA_HOME", str(java_home))
    monkeypatch.setattr(toolchain, "RUNTIME_DIR", tmp_path / "nonexistent_runtime")
    monkeypatch.setattr(toolchain, "REPO_ROOT", tmp_path / "nonexistent_repo")
    monkeypatch.setattr(toolchain, "FREEROUTING_SHA256", fake_sha)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(
        toolchain.subprocess,
        "run",
        lambda args, **kw: CompletedProcess(
            args, 0, "", f'openjdk version "{21 if args[0] == str(old_java) else 25}.0.0"\n'
        ),
    )

    try:
        fr = toolchain.freerouting()
        assert fr.jar == jar
        assert fr.java == java_bin
        assert fr.sha256 == fake_sha
        assert "25.0.0" in fr.java_version
    finally:
        toolchain.freerouting.cache_clear()


def test_freerouting_rejects_sha256_mismatch(tmp_path, monkeypatch):
    toolchain.freerouting.cache_clear()
    bad_jar = tmp_path / toolchain.FREEROUTING_JAR
    bad_jar.write_bytes(b"corrupted")
    monkeypatch.setenv("ELECTRONICS_AI_FREEROUTING_JAR", str(bad_jar))
    try:
        with pytest.raises(toolchain.ToolchainError, match="SHA-256 mismatch"):
            toolchain.freerouting()
    finally:
        toolchain.freerouting.cache_clear()


def test_readiness_report_returns_structured_checks(monkeypatch):
    toolchain.kicad.cache_clear()
    toolchain.freerouting.cache_clear()
    monkeypatch.setattr(toolchain, "kicad", lambda: (_ for _ in ()).throw(toolchain.ToolchainError("missing kicad")))
    monkeypatch.setattr(toolchain, "freerouting", lambda: (_ for _ in ()).throw(toolchain.ToolchainError("missing jar")))
    rep = toolchain.readiness_report()
    assert rep["overall"] == "red"
    assert rep["ready_for_routing"] is False
    assert rep["checks"]["kicad"]["ok"] is False
    assert rep["checks"]["freerouting"]["ok"] is False
    assert "placer_core" in rep["checks"]
    assert "kicad_ipc_client" in rep["checks"]
    assert len(rep["remediation"]) >= 2


def test_freerouting_command_uses_non_deprecated_2_6_privacy_flags(tmp_path):
    from eda_agent.placer.route import freerouting as fr_mod

    tool = toolchain.Freerouting(
        jar=tmp_path / toolchain.FREEROUTING_JAR,
        java=tmp_path / "java",
        java_version='openjdk version "25.0.2"',
        sha256=toolchain.FREEROUTING_SHA256,
    )
    cmd = fr_mod.command(tool, tmp_path / "a.dsn", tmp_path / "a.ses", tmp_path / "w", fr_mod.RouterConfig(neck_width_um=150.0))
    assert "-da" not in cmd
    assert "--usage_and_diagnostic_data.disable_analytics=true" in cmd
    assert "--gui.enabled=false" in cmd
    assert "--profile.allow_telemetry=false" in cmd

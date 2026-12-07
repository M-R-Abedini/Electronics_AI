"""Client configuration, independent runtime installation and offline installer contracts."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tomllib
from types import SimpleNamespace
import zipfile

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import configure_suite as clients
import altium_installation
import suite_hub
from scripts import plugin_runtime as runtime

spec = importlib.util.spec_from_file_location('product_installer_build', ROOT / 'installer/build_installer.py')
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


@pytest.mark.parametrize('client,key', [('claude-desktop', 'mcpServers'), ('claude-code', 'mcpServers'),
                                     ('antigravity', 'mcpServers'), ('cursor', 'mcpServers'),
                                     ('windsurf', 'mcpServers'), ('vscode', 'servers')])
def test_json_clients_preserve_unrelated_and_are_idempotent(client, key):
    before = {key: {'other': {'command': 'unchanged', 'env': {'KEY': 'private'}}},
              'projects': {'unrelated': {'data': 1}}, 'feature': [1, 2]}
    definition = {'command': 'python', 'args': ['space path/launcher.py'], 'env': {'DATA': 'private'}}
    rendered, changed = clients.render_client(json.dumps(before), client, definition)
    assert changed
    after = json.loads(rendered)
    assert after[key]['other'] == before[key]['other'] and after['projects'] == before['projects']
    assert after['feature'] == [1, 2]
    assert after[key][clients.SERVER_NAME]['args'] == ['space path/launcher.py']
    assert clients.render_client(rendered, client, definition) == (rendered, False)


def test_codex_tables_preserve_comments_settings_and_plugin_duplicate():
    original = '# preserved\nmodel = "existing"\n[mcp_servers.other]\ncommand = "other"\n'
    definition = {'command': 'python', 'args': ['suite'], 'env': {'DATA': 'value'}}
    rendered, changed = clients.render_client(original, 'codex', definition)
    assert changed and rendered.startswith(original.rstrip())
    assert tomllib.loads(rendered)['mcp_servers']['other'] == {'command': 'other'}
    repeated, _ = clients.render_client(rendered, 'codex', definition)
    assert tomllib.loads(repeated) == tomllib.loads(rendered)
    enabled = '[plugins."mcp-electronics-ai@electronics-ai"]\nenabled = true\n'
    assert clients.render_client(enabled, 'codex', definition) == (enabled, False)


def test_jsonc_failure_preflights_all_clients_before_writes(tmp_path):
    root = tmp_path / 'package'; (root / 'scripts').mkdir(parents=True)
    (root / 'scripts/plugin_runtime.py').touch()
    appdata = tmp_path / 'roaming'
    cursor = tmp_path / '.cursor/mcp.json'; cursor.parent.mkdir()
    cursor.write_text('{ // keep this comment\n "mcpServers": {} }')
    with pytest.raises(ValueError, match='JSONC'):
        clients.configure_clients('all', root, Path(sys.executable), tmp_path / 'data',
                                  home=tmp_path, appdata=appdata, apply=True)
    assert not (tmp_path / '.codex/config.toml').exists()
    assert not (appdata / 'Claude/claude_desktop_config.json').exists()
    assert '// keep' in cursor.read_text()


def test_client_apply_keeps_exact_backup_and_plan_is_read_only(tmp_path):
    root = tmp_path / 'package'; (root / 'scripts').mkdir(parents=True)
    (root / 'scripts/plugin_runtime.py').touch()
    config = tmp_path / 'cursor.json'
    old = b'{"other":true,"mcpServers":{"old":{"command":"x"}}}\r\n'
    config.write_bytes(old)
    data = tmp_path / 'private'
    plan = clients.configure_clients('cursor', root, sys.executable, data, config=config)
    assert not plan['applied'] and config.read_bytes() == old and not data.exists()
    done = clients.configure_clients('cursor', root, sys.executable, data, config=config, apply=True)
    assert done['applied'] and (Path(done['backup']) / 'cursor.json').read_bytes() == old
    assert json.loads(config.read_text())['mcpServers']['old'] == {'command': 'x'}


def test_runtime_install_is_regular_wheel_not_editable(tmp_path, monkeypatch):
    (tmp_path / 'requirements-runtime.txt').write_text('-c constraints.txt\n-e ./eda-agent\npillow>=11\n')
    observed = []
    def capture(command, **kwargs):
        observed.append(Path(command[-1]).read_text())
    monkeypatch.setattr(runtime.subprocess, 'run', capture)
    runtime.install_runtime(Path(sys.executable), tmp_path)
    assert '-e ' not in observed[0]
    assert (tmp_path / 'eda-agent').as_uri() in observed[0]
    assert '-c "' + (tmp_path / 'constraints.txt').as_posix() + '"' in observed[0]


def test_real_pip_parses_runtime_paths_with_spaces(tmp_path, monkeypatch):
    root = tmp_path / 'package with spaces'; root.mkdir()
    (root / 'requirements-runtime.txt').write_text('-c constraints.txt\n-e ./eda-agent\njsonschema>=4\n')
    (root / 'constraints.txt').write_text('jsonschema==4.26.0\n')
    (root / 'eda-agent').mkdir()
    parsed = []
    def parse_real(command, **kwargs):
        # Exercise pip's real recursive requirements/options parser without installing.
        from pip._internal.network.session import PipSession
        from pip._internal.req.req_file import parse_requirements
        parsed.extend(parse_requirements(command[-1], session=PipSession()))
    # Replace this module's dependency, not subprocess.run globally: pip's
    # Linux distro probe itself legitimately invokes subprocess.check_output.
    monkeypatch.setattr(runtime, 'subprocess', SimpleNamespace(run=parse_real))
    runtime.install_runtime(Path(sys.executable), root)
    assert any(item.constraint and item.requirement == 'jsonschema==4.26.0' for item in parsed)
    assert any(item.requirement == (root / 'eda-agent').as_uri() and not item.is_editable for item in parsed)


def test_altium_discovery_is_bounded_and_startup_plan_is_honest(tmp_path):
    root = tmp_path / 'Altium/AD26'; root.mkdir(parents=True)
    (root / 'X2.EXE').touch()
    found = altium_installation.detect_installations([root, root, tmp_path / 'missing'])
    assert len(found) == 1 and found[0]['version_hint'] == '26' and not found[0]['version_verified']
    project = tmp_path / 'bridge.PrjScr'; project.touch()
    plan = altium_installation.startup_plan(project)
    assert not plan['automatic_registration_applied'] and plan['auto_loads_project']
    assert not plan['auto_executes_bridge']


def test_embedded_archive_hash_and_traversal_are_checked_before_extraction(tmp_path):
    archive = tmp_path / 'python.zip'
    with zipfile.ZipFile(archive, 'w') as output:
        output.writestr('../escape.txt', 'bad')
    with pytest.raises(ValueError, match='SHA-256'):
        installer.extract_verified(archive, tmp_path / 'extracted', '0' * 64)
    with pytest.raises(ValueError, match='Unsafe archive'):
        installer.extract_verified(archive, tmp_path / 'extracted', installer.digest(archive))
    assert not (tmp_path / 'escape.txt').exists() and not (tmp_path / 'extracted').exists()


def test_optional_registration_never_stores_plaintext(tmp_path, monkeypatch):
    monkeypatch.setattr(suite_hub, 'protect_token', lambda token: 'encrypted-value')
    result = suite_hub.save_registration(tmp_path, 'secret-token')
    assert result['stored'] and not result['service_verified']
    assert not result['free_core_requires_registration']
    assert 'secret-token' not in (tmp_path / 'auth.json').read_text()


@pytest.mark.skipif(sys.version_info[:2] != (3, 12),
                    reason='Installer build guard requires Python 3.12 (platform is mocked)')
def test_installer_contains_python_services_without_a_library_executable(tmp_path, monkeypatch):
    package = tmp_path / 'package'
    (package / 'scripts').mkdir(parents=True)
    (package / 'eda-agent').mkdir()
    (package / 'installer').mkdir()
    for name in ('suite_hub.py', 'altium_installation.py', 'installer/onboarding.ps1'):
        (package / name).write_text('test fixture')
    (package / 'constraints-windows-py312.txt').touch()
    (package / 'scripts/build_plugin.py').write_text("def package_payload(root):\n return {'plugin.json': b'{\"version\":\"1.0.0\"}', 'suite_libraries_native.py': b'original service'}\n")
    (package / 'scripts/plugin_runtime.py').write_text("def probe_python(path):\n assert path.is_file()\n return {'python':[3,12,0]}\n")
    archive = tmp_path / 'python.zip'
    with zipfile.ZipFile(archive, 'w') as output:
        output.writestr('python.exe', 'fixture')
        output.writestr('python312.zip', 'fixture')
    calls = []
    def python_only(command, **kwargs):
        calls.append(command)
        assert command[0] == sys.executable
        assert command[1:3] == ['-m', 'pip']
        if command[3] == 'wheel':
            (Path(command[-1]) / 'eda_agent-1.0.0-py3-none-any.whl').write_bytes(b'wheel')
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(installer, 'ROOT', package)
    monkeypatch.setattr(installer.sys, 'platform', 'win32')
    monkeypatch.setattr(installer.subprocess, 'run', python_only)
    result = installer.prepare(SimpleNamespace(output=tmp_path / 'out', python_embed=archive,
        python_embed_sha256=installer.digest(archive), prepare_only=True))
    stage = Path(result['stage'])
    assert (stage / 'suite_libraries_native.py').read_bytes() == b'original service'
    assert len(calls) == 3
    assert not (stage / 'libraries').exists()
    assert not list((tmp_path / 'out').glob('*source*.zip'))
    provenance = json.loads((stage / 'INSTALLER_PROVENANCE.json').read_text())
    assert provenance['wheels']['eda_agent-1.0.0-py3-none-any.whl']
    assert not any('rust' in key for key in provenance)


def test_prune_duplicates_json_and_codex_toml_preserves_unrelated_servers(tmp_path):
    # JSON client (Antigravity / Claude Code): removes only Electronics AI duplicates.
    before_json = {
        'mcpServers': {
            'eda-agent': {'command': 'py'},
            'electronics-ai-placer': {'command': 'pixi'},
            'electronics-ai-kicad': {'command': 'old-py'},
            'filmcraft': {'command': 'node', 'args': ['keep']},
        }
    }
    definition = {'command': 'python', 'args': ['serve', '--toolset', 'core'], 'env': {'DATA': 'v'}}
    kept_text, _ = clients.render_client(json.dumps(before_json), 'antigravity', definition, prune_duplicates=False)
    assert 'eda-agent' in json.loads(kept_text)['mcpServers']

    pruned_text, changed = clients.render_client(json.dumps(before_json), 'antigravity', definition, prune_duplicates=True)
    assert changed is True
    after_servers = json.loads(pruned_text)['mcpServers']
    assert set(after_servers) == {clients.SERVER_NAME, 'filmcraft'}
    assert after_servers['filmcraft'] == {'command': 'node', 'args': ['keep']}

    # Codex TOML with enabled plugin: strips duplicate tables & .env subtables, preserves comments & unrelated servers.
    before_toml = (
        '# user comment\n'
        '[mcp_servers.solidworks]\ncommand = "sw"\n\n'
        '[mcp_servers.eda-agent]\ncommand = "old-py"\n\n'
        '[mcp_servers.eda-agent.env]\nEDA_AGENT_BACKEND = "kicad"\n\n'
        '[mcp_servers.electronics-ai-placer]\ncommand = "pixi"\n\n'
        '[plugins."mcp-electronics-ai@electronics-ai"]\nenabled = true\n'
    )
    unchanged_toml, unchanged_flag = clients.render_client(before_toml, 'codex', definition, prune_duplicates=False)
    assert unchanged_flag is False and unchanged_toml == before_toml

    pruned_toml, pruned_flag = clients.render_client(before_toml, 'codex', definition, prune_duplicates=True)
    assert pruned_flag is True
    assert '# user comment' in pruned_toml
    parsed = tomllib.loads(pruned_toml)
    assert set(parsed['mcp_servers']) == {'solidworks'}
    assert parsed['plugins']['mcp-electronics-ai@electronics-ai']['enabled'] is True
    assert clients.render_client(pruned_toml, 'codex', definition, prune_duplicates=True) == (pruned_toml, False)

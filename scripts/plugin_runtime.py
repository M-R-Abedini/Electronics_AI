"""Explicit plugin setup and read-only diagnosis; ordinary serving never installs.

Private configuration persists outside the plugin cache. Each launch resolves
the current package's workers, so installing an updated plugin updates its code.
SPDX-License-Identifier: MIT
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
sys.dont_write_bytecode = True
import uuid
import tempfile

ROOT = Path(__file__).resolve().parents[1]
STATE_SCHEMA = 1


def install_runtime(python, root):
    """Install a regular wheel, never an editable dependency on a disposable cache."""
    root = Path(root).resolve()
    lines = []
    for line in (root / 'requirements-runtime.txt').read_text(encoding='utf-8').splitlines():
        if line.strip() == '-e ./eda-agent':
            lines.append((root / 'eda-agent').as_uri())
        elif line.startswith('-c '):
            # pip parses option lines with POSIX shlex even on Windows.
            lines.append('-c "' + (root / line[3:].strip()).as_posix() + '"')
        else:
            lines.append(line)
    with tempfile.TemporaryDirectory(prefix='electronics-ai-runtime-install-') as scratch:
        requirements = Path(scratch) / 'requirements.txt'
        requirements.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        subprocess.run([str(python), '-m', 'pip', 'install', '-r', str(requirements)],
                       cwd=root, check=True, stdout=sys.stderr)
    _try_install_placer_core(python, root)


def _safe_which(cmd: str) -> str | None:
    try:
        return shutil.which(cmd)
    except (AttributeError, OSError):
        return None


def _try_install_placer_core(python, root: Path) -> bool:
    """Install Rust placer_core acceleration if a wheel or Cargo+maturin is available (non-fatal)."""
    try:
        wheel_dir = root / 'wheels'
        if wheel_dir.is_dir():
            wheels = sorted(wheel_dir.glob('placer_core-*.whl'), reverse=True)
            if wheels:
                res = subprocess.run([str(python), '-m', 'pip', 'install', '--no-deps', str(wheels[0])],
                                     cwd=root, check=False, stdout=sys.stderr)
                return res.returncode == 0
        cargo_toml = root / 'crates' / 'placer-core' / 'Cargo.toml'
        if cargo_toml.is_file() and _safe_which('cargo'):
            maturin = _safe_which('maturin')
            if maturin:
                env = dict(os.environ, VIRTUAL_ENV=str(Path(python).resolve().parents[1]))
                res = subprocess.run([maturin, 'develop', '--release', '-m', str(cargo_toml)],
                                     cwd=root, env=env, check=False, stdout=sys.stderr)
                return res.returncode == 0
    except OSError:
        return False
    return False


def data_directory(explicit=None):
    if explicit:
        path = Path(explicit)
    elif os.environ.get('ELECTRONICS_AI_PLUGIN_DATA'):
        path = Path(os.environ['ELECTRONICS_AI_PLUGIN_DATA'])
    else:
        codex = Path(os.environ.get('CODEX_HOME', Path.home() / '.codex'))
        path = codex / 'plugins/data/mcp-electronics-ai'
    if not path.is_absolute():
        raise ValueError('Plugin data directory must be absolute')
    return path.resolve()


def read_object(path):
    value = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    if not isinstance(value, dict):
        raise ValueError(f'Expected a JSON object: {path}')
    return value


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        temporary.write_bytes(json.dumps(value, sort_keys=True, indent=2).encode('utf-8'))
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def existing_file(value, name):
    path = Path(value)
    if not path.is_absolute() or not path.is_file():
        raise ValueError(f'{name} must be an existing absolute file path')
    return path.resolve()


def probe_python(python):
    # Import only dependencies; never import native suite configuration here.
    script = ('import sys,json,importlib.metadata as m; '
              'import mcp,jsonschema,pydantic,psutil,PIL,networkx,numpy,olefile,shapely,scipy; '
              'exec("import win32api,comtypes" if sys.platform == "win32" else ""); '
              'print(json.dumps({"python":list(sys.version_info[:3]),'
              '"packages":{n:m.version(n) for n in ["mcp","jsonschema","pydantic","psutil","Pillow","networkx","numpy","olefile","shapely","scipy"]}}))')
    completed = subprocess.run([str(python), '-I', '-B', '-c', script], capture_output=True,
                               text=True, timeout=45, check=False)
    if completed.returncode:
        raise ValueError('Selected Python lacks required runtime dependencies; run bootstrap or install requirements-runtime.txt')
    info = json.loads(completed.stdout)
    if info['python'][:2] != [3, 12]:
        raise ValueError('The tested plugin runtime requires Python 3.12')
    return info


SUPPORTED_BACKENDS = ('altium', 'kicad')
SUPPORTED_TOOLSETS = ('minimal', 'core', 'full')


def _load_updater(plugin_root=ROOT):
    root = str(Path(plugin_root).resolve())
    if root not in sys.path:
        sys.path.insert(0, root)
    try:
        import suite_updater
        return suite_updater
    except ImportError:
        return None


def validate_template(template, *, allowed_backends=('altium',)):
    backends = template.get('backends')
    if not isinstance(backends, dict) or set(backends) != {'eda', 'libraries'}:
        raise ValueError('Electronics AI requires exactly eda and libraries backends')
    allowed = {'command', 'args', 'env', 'cwd', 'timeout_seconds',
               'startup_timeout_seconds', 'enabled', 'enabled_tools', 'disabled_tools'}
    for name, spec in backends.items():
        if not isinstance(spec, dict) or set(spec) - allowed:
            raise ValueError(f'Invalid or unsupported backend settings: {name}')
        existing_file(spec.get('command', ''), name + ' executable')
        if not isinstance(spec.get('args'), list) or not all(isinstance(x, str) for x in spec['args']):
            raise ValueError(f'{name} args must be a list of strings')
        if not isinstance(spec.get('env', {}), dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in spec.get('env', {}).items()):
            raise ValueError(f'{name} environment must map strings to strings')
        if 'enabled' in spec and not isinstance(spec['enabled'], bool):
            raise ValueError(f'{name} enabled must be boolean')
        for key in ('enabled_tools', 'disabled_tools'):
            if key == 'enabled_tools' and spec.get(key) is None:
                continue
            if key in spec and (not isinstance(spec[key], list) or not all(isinstance(x, str) for x in spec[key])):
                raise ValueError(f'{name} {key} must be tool names')
        for key in ('timeout_seconds', 'startup_timeout_seconds'):
            if key in spec and (isinstance(spec[key], bool) or not isinstance(spec[key], (float, int)) or not 0 < spec[key] <= 86400):
                raise ValueError(f'{name} invalid {key}')
    allowed_set = set(allowed_backends)
    err_msg = ('This plugin requires the Altium backend' if allowed_set == {'altium'}
               else f"Unsupported EDA backend; expected one of {sorted(allowed_set)}")
    for name, filenames in (('eda', {'eda_stdio.py'}),):
        args = backends[name]['args']
        if not args or Path(args[0]).name not in filenames:
            raise ValueError(f'{name}: the coordinated eda_stdio.py wrapper is required')
        if backends[name].get('env', {}).get('EDA_AGENT_BACKEND', 'altium') not in allowed_set:
            raise ValueError(err_msg)
        for index, argument in enumerate(args):
            if argument.startswith('--backend=') and argument.split('=', 1)[1] not in allowed_set:
                raise ValueError(err_msg)
            if argument == '--backend' and (index + 1 == len(args) or args[index + 1] not in allowed_set):
                raise ValueError(err_msg)
    env = backends['eda'].get('env', {})
    for key in ('ELECTRONICS_AI_RUNTIME', 'EDA_AGENT_WORKSPACE'):
        if not isinstance(env.get(key), str) or not Path(env[key]).is_absolute():
            raise ValueError(f'The native worker needs an explicit absolute {key}')
    library = backends['libraries']
    configuration = existing_file(library_configuration_path(library), 'Library configuration')
    settings = read_object(configuration)
    if not isinstance(settings.get('allowed_paths'), list) or not all(isinstance(x, str) and Path(x).is_absolute() for x in settings['allowed_paths']):
        raise ValueError('Library allowed_paths must contain absolute path strings')
    validate_workspace(Path(env['ELECTRONICS_AI_RUNTIME']), Path(env['EDA_AGENT_WORKSPACE']))
    return settings


def library_configuration_path(spec):
    """Require the native Python library worker and its configuration."""
    args = spec.get('args', [])
    if len(args) == 2 and Path(args[0]).name == 'suite_libraries_native.py':
        return args[1]
    raise ValueError('The native library service needs its configuration-file argument')


def validate_workspace(runtime, workspace):
    if not runtime.is_absolute() or not workspace.is_absolute():
        raise ValueError('Native runtime and workspace must be absolute')
    identity = runtime / 'workspace-identity.json'
    if identity.is_file():
        recorded = read_object(identity)
        raw = recorded.get('workspace')
        if recorded.get('schema') != 1 or not isinstance(raw, str) or not Path(raw).is_absolute():
            raise ValueError('Invalid persisted native workspace identity; no configuration changed')
        if os.path.normcase(str(Path(raw).resolve())) != os.path.normcase(str(workspace.resolve())):
            raise ValueError('Persisted native workspace identity conflicts with the selected manifest')


def remap_template(template, plugin_root):
    """Upgrade-safe resolution: runtime settings persist; source paths do not."""
    value = json.loads(json.dumps(template))
    root = Path(plugin_root).resolve()
    for name, script in (('eda', root / 'eda_stdio.py'),):
        if not script.is_file():
            raise ValueError(f'Plugin package is missing its {name} wrapper')
        worker = value['backends'][name]
        worker['args'][0] = str(script)
        worker['cwd'] = str(root)
        # Do not inherit a KiCad/EasyEDA selection from an unrelated client.
        worker.setdefault('env', {}).setdefault('EDA_AGENT_BACKEND', 'altium')
        if name == 'eda':
            args = worker['args']
            for index, argument in enumerate(args):
                if argument == '--toolset' and index + 1 < len(args):
                    args[index + 1] = 'full'
                    break
                if argument.startswith('--toolset='):
                    args[index] = '--toolset=full'
                    break
            else:
                args += ['--toolset', 'full']
            if '--no-dashboard' not in args:
                args.append('--no-dashboard')
    library = value['backends']['libraries']
    configuration = library_configuration_path(library)
    library['command'] = value['backends']['eda']['command']
    library['args'] = [str(root / 'suite_libraries_native.py'), configuration]
    # The gateway constructs NativeLibraries in process; runtime configuration
    # remains private while the selected package provides all executable code.
    return value


def load_state(data):
    state = read_object(data / 'state.json')
    if state.get('schema') != STATE_SCHEMA:
        raise ValueError('Unsupported plugin state schema; run setup again')
    existing_file(state.get('python', ''), 'Python runtime')
    cloud = Path(state.get('cloud_cache', ''))
    if not cloud.is_absolute():
        raise ValueError('Cloud cache must be absolute')
    template = read_object(data / 'backend-template.json')
    return state, template


def persist(data, state, template):
    data.mkdir(parents=True, exist_ok=True)
    if (data / 'state.json').exists() or (data / 'backend-template.json').exists():
        backup = data / 'backups' / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:8])
        backup.mkdir(parents=True)
        for name in ('state.json', 'backend-template.json'):
            if (data / name).exists():
                shutil.copy2(data / name, backup / name)
    # Store the pair in state last; on interruption state hash prevents use of
    # an uncommitted template rather than guessing or launching another engine.
    state['backend_template_sha256'] = hashlib.sha256(json.dumps(template, sort_keys=True).encode()).hexdigest()
    atomic_json(data / 'backend-template.json', template)
    atomic_json(data / 'state.json', state)


def checked_state(data):
    state, template = load_state(data)
    digest = hashlib.sha256(json.dumps(template, sort_keys=True).encode()).hexdigest()
    if state.get('backend_template_sha256') != digest:
        raise ValueError('Plugin state/template pair is incomplete; restore its backup or run setup')
    return state, template


def _allowed_backends_for_state(state: dict) -> tuple[str, ...]:
    return ('altium', 'kicad') if state.get('backend') == 'kicad' else ('altium',)


def doctor_placer(plugin_root=ROOT, *, home=None, probe: bool = True) -> dict:
    """Read-only diagnostic of KiCad placer prerequisites and Claude Code skills sync."""
    src_dir = Path(plugin_root).resolve() / 'eda-agent' / 'src'
    if src_dir.is_dir() and str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))
    report: dict = {}
    try:
        from eda_agent.placer.toolchain import readiness_report
        report = readiness_report(probe=probe)
    except Exception as exc:
        report = {'overall': 'unknown', 'ready_for_routing': False, 'checks': {}, 'remediation': [str(exc)]}
    user_home = Path(home or Path.home())
    codex_home = Path(os.environ['CODEX_HOME']) if (home is None and os.environ.get('CODEX_HOME')) else (user_home / '.codex')
    bundled_root = Path(plugin_root).resolve() / 'skills'
    bundled = sum(1 for c in bundled_root.iterdir() if c.is_dir() and (c / 'SKILL.md').is_file()) if bundled_root.is_dir() else 0

    def _count_managed(skills_dir: Path, *, exclude_command_skills: bool = False) -> dict:
        synced = 0
        command_skills = 0
        if skills_dir.is_dir():
            for child in skills_dir.iterdir():
                marker = child / '.electronics-ai-managed.json'
                if child.is_dir() and marker.is_file():
                    try:
                        meta = json.loads(marker.read_text(encoding='utf-8'))
                    except (OSError, json.JSONDecodeError):
                        meta = {}
                    if meta.get('kind') == 'command_skill':
                        command_skills += 1
                        if exclude_command_skills:
                            continue
                    synced += 1
        out = {'synced': synced, 'bundled': bundled, 'target_root': str(skills_dir)}
        if exclude_command_skills:
            out['command_skills'] = command_skills
        return out

    report['claude_skills'] = _count_managed(user_home / '.claude' / 'skills')
    report['codex_skills'] = _count_managed(codex_home / 'skills')
    report['antigravity_skills'] = _count_managed(user_home / '.gemini' / 'config' / 'skills', exclude_command_skills=True)
    return report


def doctor(data, plugin_root=ROOT, probe=True):
    updater = _load_updater(plugin_root)
    version = updater.read_local_version(plugin_root) if updater else None
    output = {'configured': False, 'ready': False, 'data_directory': str(data),
              'platform': sys.platform, 'native_editor_probed': False,
              'altium_is_separate_prerequisite': True, 'issues': []}
    if version:
        output['version'] = version
    try:
        state, template = checked_state(data)
        backend = state.get('backend', 'altium')
        output['configured'] = True
        output['backend'] = backend
        if state.get('toolset'):
            output['toolset'] = state['toolset']
        library_settings = validate_template(template, allowed_backends=_allowed_backends_for_state(state))
        resolved = remap_template(template, plugin_root)
        output['backends'] = {name: {'enabled': spec.get('enabled', True),
                                     'executable_exists': Path(spec['command']).is_file()}
                              for name, spec in resolved['backends'].items()}
        if backend == 'altium':
            output['altium_executable_exists'] = Path(state['altium_exe']).is_file()
            if not output['altium_executable_exists']:
                output['issues'].append('The configured Altium executable is missing')
            if sys.platform != 'win32':
                output['issues'].append('Native Altium automation requires Windows')
        else:
            output['altium_is_separate_prerequisite'] = False
        cloud = Path(state['cloud_cache'])
        output['cloud_cache_allowed'] = any(cloud.resolve().is_relative_to(Path(path).resolve()) for path in library_settings['allowed_paths'])
        if not output['cloud_cache_allowed']:
            output['issues'].append('Cloud cache is outside the library worker allowlist')
        if probe:
            output['python_runtime'] = probe_python(state['python'])
        output['placer'] = doctor_placer(plugin_root, probe=probe)
        output['ready'] = not output['issues']
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        output['issues'].append(str(error))
    if updater and version:
        if probe:
            output['update'] = updater.check_for_updates(Path(data), version, force=False, allow_network=True)
        else:
            output['update'] = updater.read_cached_update_status(Path(data), version)
    return output


def probe_backend_initialization(manifest, *, timeout_seconds=30, plugin_root=ROOT):
    """Initialize/list the EDA MCP only. Never call a native/editor tool."""
    import asyncio
    # Direct invocation places scripts/, not the plugin root, on sys.path.
    # The launcher is also supported from an unrelated working directory.
    sys.path.insert(0, str(Path(plugin_root).resolve()))
    from suite_stdio import Worker, load_specs, worker_diagnostic
    spec = next((s for s in load_specs(Path(manifest)) if s.name == 'eda'), None)
    if spec is None or not spec.enabled:
        return {'initialized': False, 'status': 'disabled', 'native_editor_probed': False}
    async def run():
        worker = Worker(spec)
        try:
            async with asyncio.timeout(timeout_seconds):
                await worker.request('_capabilities')
                catalog = await worker.request('list_tools')
            return {'initialized': True, 'status': 'ready', 'tool_count': len(catalog.tools),
                    'native_editor_probed': False}
        except Exception as error:
            diagnostic = getattr(error, 'diagnostic', None) or worker.failure_diagnostic
            if diagnostic is None:
                diagnostic = worker_diagnostic(error, worker.phase, dict(os.environ, **spec.env))
            return {'initialized': False, 'status': 'failed', 'diagnostic': diagnostic,
                    'native_editor_probed': False, 'automatic_retry': False}
        finally:
            # This actor only initializes/lists tools. Cancelling its bounded
            # diagnostic cannot interrupt/replay any native design operation.
            if worker.task is not None and not worker.task.done():
                worker.task.cancel()
                await asyncio.gather(worker.task, return_exceptions=True)
            await worker.close()
    return asyncio.run(run())


def launch_configuration(data, plugin_root=ROOT):
    state, template = checked_state(data)
    validate_template(template, allowed_backends=_allowed_backends_for_state(state))
    resolved = remap_template(template, plugin_root)
    encoded = json.dumps(resolved, sort_keys=True, indent=2).encode()
    digest = hashlib.sha256(encoded).hexdigest()
    manifest = data / 'launch-manifests' / (digest + '.json')
    if manifest.exists():
        if manifest.read_bytes() != encoded:
            raise ValueError('A generated launch manifest was changed; inspect it before reconnecting')
    else:
        atomic_json(manifest, resolved)
    return state, manifest


def set_backend(data, backend: str, plugin_root=ROOT, *, altium_exe: Path | None = None) -> dict:
    """Switch the configured EDA backend cleanly between 'altium' and 'kicad'."""
    if backend not in SUPPORTED_BACKENDS:
        raise ValueError(f"Unsupported backend {backend!r}; choose from {SUPPORTED_BACKENDS}")
    state, template = checked_state(data)
    eda_env = template['backends']['eda'].setdefault('env', {})
    eda_env['EDA_AGENT_BACKEND'] = backend
    state['backend'] = backend
    if backend == 'altium':
        exe = Path(altium_exe) if altium_exe else (Path(state['altium_exe']) if state.get('altium_exe') else None)
        if exe is None or not exe.is_file():
            raise ValueError('Switching to altium backend requires an existing --altium-exe')
        state['altium_exe'] = str(exe.resolve())
        eda_env['ALTIUM_EXE'] = str(exe.resolve())
    validate_template(template, allowed_backends=_allowed_backends_for_state(state))
    persist(data, state, template)
    return doctor(data, plugin_root, probe=False)


def setup_kicad(data, plugin_root=ROOT, *, python: Path | None = None,
                runtime_dir: Path | None = None, workspace: Path | None = None,
                toolset: str = 'core', probe=True) -> dict:
    """Configure Electronics AI for KiCad without requiring Altium Designer."""
    if toolset not in SUPPORTED_TOOLSETS:
        raise ValueError(f"Unsupported toolset {toolset!r}; choose from {SUPPORTED_TOOLSETS}")
    root = Path(plugin_root).resolve()
    py_exe = existing_file(python or Path(sys.executable), 'Python runtime')
    runtime = Path(runtime_dir or Path(os.environ.get('LOCALAPPDATA', Path.home() / '.local/share')) / 'ElectronicsAI').resolve()
    work = Path(workspace or (runtime / 'workspace')).resolve()
    validate_workspace(runtime, work)
    cloud = (Path(data) / 'cloud-libraries').resolve()
    cloud.mkdir(parents=True, exist_ok=True)
    library_config = Path(data) / 'libraries.json'
    library_settings = read_object(library_config) if library_config.is_file() else {'allowed_paths': []}
    library_settings['allowed_paths'] = list(dict.fromkeys(library_settings.get('allowed_paths', []) + [str(cloud)]))
    atomic_json(library_config, library_settings)
    if probe:
        probe_python(py_exe)
    common = {
        'ELECTRONICS_AI_RUNTIME': str(runtime),
        'EDA_AGENT_WORKSPACE': str(work),
        'EDA_AGENT_NO_DASHBOARD': '1',
        'EDA_AGENT_BACKEND': 'kicad',
    }
    template = {'backends': {
        'eda': {'command': str(py_exe), 'args': [str(root / 'eda_stdio.py'), '--toolset', 'full', '--no-dashboard'],
                'env': common, 'timeout_seconds': 900},
        'libraries': {'command': str(py_exe), 'args': [str(root / 'suite_libraries_native.py'), str(library_config)],
                      'timeout_seconds': 180},
    }}
    state = {'schema': STATE_SCHEMA, 'python': str(py_exe), 'cloud_cache': str(cloud),
             'backend': 'kicad', 'mode': 'kicad', 'toolset': toolset,
             'configured_at_utc': datetime.now(timezone.utc).isoformat()}
    validate_template(template, allowed_backends=('altium', 'kicad'))
    persist(Path(data), state, template)
    return doctor(Path(data), root, probe=probe)


def bootstrap(args, data, plugin_root=ROOT):
    if sys.platform != 'win32' or sys.version_info[:2] != (3, 12):
        raise ValueError('Bootstrap must run on Windows using Python 3.12')
    altium = existing_file(args.altium_exe, 'Altium executable')
    root = Path(plugin_root).resolve()
    previous = None
    if (data / 'state.json').exists():
        _, previous = checked_state(data)
        validate_template(previous)
    prior_env = previous['backends']['eda']['env'] if previous else {}
    for relative in ('requirements-runtime.txt', 'constraints-windows-py312.txt',
                     'eda-agent/pyproject.toml', 'eda_stdio.py', 'suite_stdio.py',
                     'suite_libraries_native.py'):
        existing_file(root / relative, 'Packaged ' + relative)
    runtime = Path(args.runtime_dir or prior_env.get('ELECTRONICS_AI_RUNTIME') or
                   Path(os.environ.get('LOCALAPPDATA', Path.home() / 'AppData/Local')) / 'ElectronicsAI')
    identity = runtime / 'workspace-identity.json'
    if args.workspace:
        workspace = Path(args.workspace)
    elif prior_env.get('EDA_AGENT_WORKSPACE'):
        workspace = Path(prior_env['EDA_AGENT_WORKSPACE'])
    elif identity.is_file():
        raw = read_object(identity).get('workspace')
        if not isinstance(raw, str):
            raise ValueError('Invalid persisted native workspace identity')
        workspace = Path(raw)
    else:
        workspace = runtime / 'workspace'
    validate_workspace(runtime, workspace)
    runtime, workspace = runtime.resolve(), workspace.resolve()
    if previous:
        for key, selected in (('ELECTRONICS_AI_RUNTIME', runtime), ('EDA_AGENT_WORKSPACE', workspace)):
            if os.path.normcase(str(selected)) != os.path.normcase(str(Path(prior_env[key]).resolve())):
                raise ValueError('Bootstrap cannot replace the existing native workspace identity')
    cloud = data / 'cloud-libraries'
    roots = [str(Path(path).resolve()) for path in args.library_dir]
    if not all(Path(path).is_dir() for path in roots):
        raise ValueError('Library directories must already exist')
    library_config = data / 'libraries.json'
    library_settings = (read_object(library_config) if library_config.is_file() else
                        read_object(library_configuration_path(previous['backends']['libraries'])) if previous else
                        {'allowed_paths': []})
    if not isinstance(library_settings.get('allowed_paths'), list) or not all(isinstance(path, str) and Path(path).is_absolute() for path in library_settings['allowed_paths']):
        raise ValueError('Existing library configuration has an invalid allowlist')
    existing_roots = library_settings['allowed_paths']
    library_settings['allowed_paths'] = list(dict.fromkeys(existing_roots + roots + [str(cloud)]))
    identifier = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:8]
    environment = data / 'runtimes' / identifier / 'python-3.12'
    python = environment / 'Scripts/python.exe'
    data.mkdir(parents=True, exist_ok=True)
    if not python.exists():
        subprocess.run([sys.executable, '-m', 'venv', str(environment)], check=True)
    install_runtime(python, root)
    probe_python(python)
    cloud.mkdir(parents=True, exist_ok=True)
    if library_config.exists():
        saved = data / 'backups' / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:8]) / library_config.name
        saved.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(library_config, saved)
    atomic_json(library_config, library_settings)
    common = {'ALTIUM_EXE': str(altium), 'ELECTRONICS_AI_RUNTIME': str(runtime),
              'EDA_AGENT_WORKSPACE': str(workspace), 'EDA_AGENT_NO_DASHBOARD': '1',
              'EDA_AGENT_BACKEND': 'altium'}
    template = {'backends': {
        'eda': {'command': str(python), 'args': [str(root / 'eda_stdio.py'), '--toolset', 'full', '--no-dashboard'],
                'env': common, 'timeout_seconds': 900},
        'libraries': {'command': str(python), 'args': [str(root / 'suite_libraries_native.py'), str(library_config)], 'timeout_seconds': 180},
    }}
    if previous:
        for name, worker in template['backends'].items():
            old = previous['backends'][name]
            for key in ('enabled', 'enabled_tools', 'disabled_tools', 'timeout_seconds', 'startup_timeout_seconds'):
                if key in old:
                    worker[key] = old[key]
            if name == 'eda':
                worker['env'] = dict(old['env'], ALTIUM_EXE=str(altium))
    validate_template(template)
    state = {'schema': STATE_SCHEMA, 'python': str(python), 'cloud_cache': str(cloud),
             'altium_exe': str(altium), 'mode': 'bootstrapped',
             'configured_at_utc': datetime.now(timezone.utc).isoformat()}
    persist(data, state, template)
    return doctor(data, root)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path)
    parser.add_argument('--plugin-root', type=Path, default=ROOT)
    parser.add_argument('--client', choices=('codex', 'claude-desktop', 'claude-code', 'antigravity', 'cursor', 'windsurf', 'vscode', 'all'),
                        help='Configure clients after successful setup (otherwise no client files change)')
    sub = parser.add_subparsers(dest='operation', required=True)
    diagnose = sub.add_parser('doctor')
    diagnose.add_argument('--probe-backends', action='store_true',
                          help='Read-only MCP initialize/list-tools probe; no native editor commands')
    fresh = sub.add_parser('bootstrap')
    fresh.add_argument('--altium-exe', type=Path, required=True)
    fresh.add_argument('--library-dir', type=Path, action='append', default=[])
    fresh.add_argument('--runtime-dir', type=Path)
    fresh.add_argument('--workspace', type=Path)
    kicad_cmd = sub.add_parser('setup-kicad', help='Configure Electronics AI for KiCad without requiring Altium')
    kicad_cmd.add_argument('--python', type=Path)
    kicad_cmd.add_argument('--runtime-dir', type=Path)
    kicad_cmd.add_argument('--workspace', type=Path)
    kicad_cmd.add_argument('--toolset', choices=SUPPORTED_TOOLSETS, default='core')
    kicad_cmd.add_argument('--prune-duplicates', action='store_true',
                           help='Remove duplicate Electronics AI MCP server entries when configuring clients')
    backend_cmd = sub.add_parser('set-backend', help='Switch the configured EDA backend between altium and kicad')
    backend_cmd.add_argument('--backend', choices=SUPPORTED_BACKENDS, required=True)
    backend_cmd.add_argument('--altium-exe', type=Path)
    serve_cmd = sub.add_parser('serve')
    serve_cmd.add_argument('--toolset', choices=SUPPORTED_TOOLSETS, default=None)
    clients = sub.add_parser('configure-clients')
    clients.add_argument('--apply', action='store_true')
    clients.add_argument('--config', type=Path)
    clients.add_argument('--toolset', choices=SUPPORTED_TOOLSETS, default='core')
    clients.add_argument('--prune-duplicates', action='store_true',
                         help='Safely remove duplicate standalone Electronics AI MCP entries (backed up first)')
    upd = sub.add_parser('update', help='Check, preview, apply, or roll back Electronics AI updates')
    upd.add_argument('--check', action='store_true', help='Only check for newer releases without modifying files')
    upd.add_argument('--dry-run', action='store_true', help='Preview update or rollback steps without modifying disk')
    upd.add_argument('--rollback', action='store_true', help='Roll back the most recent recorded update')
    upd.add_argument('--tag', help='Optional pinned release tag (e.g. v2.1.0); git installs default to origin/main')
    upd.add_argument('--branch', default='main', help='Git branch for fast-forward updates (default: main)')
    upd.add_argument('--skip-deps', action='store_true', help='Skip Python editable/wheel refresh after git pull')
    upd.add_argument('--skip-rust', action='store_true', help='Skip Rust placer_core rebuild even if crates/ changed')
    upd.add_argument('--toolset', choices=SUPPORTED_TOOLSETS, default='core')
    upd.add_argument('--prune-duplicates', action='store_true',
                     help='Remove duplicate standalone Electronics AI MCP entries when syncing --client')
    args = parser.parse_args(argv)
    data = data_directory(args.data_dir)
    try:
        if args.operation == 'bootstrap':
            output = bootstrap(args, data, args.plugin_root)
        elif args.operation == 'setup-kicad':
            output = setup_kicad(data, args.plugin_root, python=args.python,
                                 runtime_dir=args.runtime_dir, workspace=args.workspace,
                                 toolset=args.toolset)
        elif args.operation == 'set-backend':
            output = set_backend(data, args.backend, args.plugin_root, altium_exe=args.altium_exe)
        elif args.operation == 'doctor':
            output = doctor(data, args.plugin_root)
            if args.probe_backends and output['ready']:
                _, manifest = launch_configuration(data, args.plugin_root)
                output['backend_initialization'] = {'eda': probe_backend_initialization(manifest, plugin_root=args.plugin_root)}
                output['backend_initialization_probed'] = True
                if not output['backend_initialization']['eda']['initialized']:
                    output['ready'] = False
                    output['issues'].append('EDA backend MCP initialization failed; inspect its diagnostic')
        elif args.operation == 'configure-clients':
            if not args.client:
                raise ValueError('configure-clients requires --client')
            sys.path.insert(0, str(args.plugin_root))
            from configure_suite import configure_clients
            state, template = checked_state(data)
            if args.apply and state.get('toolset') != args.toolset:
                state['toolset'] = args.toolset
                persist(data, state, template)
            output = configure_clients(args.client, args.plugin_root, state['python'], data,
                                       apply=args.apply, config=args.config,
                                       toolset=args.toolset, prune_duplicates=args.prune_duplicates)
        elif args.operation == 'update':
            updater = _load_updater(args.plugin_root)
            if updater is None:
                raise ValueError('suite_updater.py is missing from this installation')
            configured_python = None
            try:
                state_info, _ = checked_state(data)
                configured_python = Path(state_info['python'])
            except (OSError, ValueError, KeyError):
                state_info = None
            if args.rollback:
                output = updater.run_rollback(data, args.plugin_root, dry_run=args.dry_run)
            else:
                output = updater.run_update(
                    data,
                    args.plugin_root,
                    check_only=args.check,
                    dry_run=args.dry_run,
                    tag=args.tag,
                    branch=args.branch,
                    python_exe=configured_python,
                    skip_deps=args.skip_deps,
                    skip_rust=args.skip_rust,
                )
            if not args.check and not args.dry_run and args.client and state_info is not None:
                sys.path.insert(0, str(args.plugin_root))
                from configure_suite import configure_clients
                output['client_configuration'] = configure_clients(
                    args.client, args.plugin_root, state_info['python'], data,
                    apply=True, toolset=args.toolset, prune_duplicates=args.prune_duplicates,
                )
            if not args.check and not args.dry_run and state_info is not None:
                output['doctor'] = doctor(data, args.plugin_root, probe=False)
        else:
            state, manifest = launch_configuration(data, args.plugin_root)
            selected_toolset = (
                args.toolset
                or os.environ.get('ELECTRONICS_AI_MCP_TOOLSET')
                or state.get('toolset')
                or 'minimal'
            )
            if selected_toolset not in SUPPORTED_TOOLSETS:
                raise ValueError(f"Unsupported toolset {selected_toolset!r}; choose from {SUPPORTED_TOOLSETS}")
            env = dict(os.environ, ELECTRONICS_AI_CLOUD_CACHE=state['cloud_cache'],
                       ELECTRONICS_AI_PLUGIN_DATA=str(data), PYTHONDONTWRITEBYTECODE='1')
            completed = subprocess.run([state['python'], '-B', '-u', str(args.plugin_root / 'suite_stdio.py'),
                                        '--toolset', selected_toolset, '--backend-config', str(manifest)],
                                       cwd=args.plugin_root, env=env, check=False)
            return completed.returncode
        if args.client and args.operation in {'bootstrap', 'setup-kicad'}:
            if output.get('ready', output.get('configured', False)):
                sys.path.insert(0, str(args.plugin_root))
                from configure_suite import configure_clients
                state, _ = checked_state(data)
                output['client_configuration'] = configure_clients(
                    args.client, args.plugin_root, state['python'], data,
                    apply=True,
                    toolset=getattr(args, 'toolset', 'core'),
                    prune_duplicates=bool(getattr(args, 'prune_duplicates', False)),
                )
        print(json.dumps(output, indent=2))
        return 1 if args.operation in {'doctor', 'bootstrap', 'setup-kicad'} and not output['ready'] else 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print('Electronics AI setup: ' + str(error), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())

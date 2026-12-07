"""Configure current Electronics AI clients with atomic, backed-up writes."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import tomllib
import uuid

SERVER_NAME = 'mcp-electronics-ai'
CLIENTS = ('codex', 'claude-desktop', 'claude-code', 'antigravity', 'cursor', 'windsurf', 'vscode')
SUPPORTED_TOOLSETS = ('minimal', 'core', 'full')
DUPLICATE_ELECTRONICS_AI_SERVERS = (
    'eda-agent',
    'electronics-ai-placer',
    'electronics-ai-kicad',
)


def _codex_root(home=None):
    explicit_home = home is not None
    base = Path(home or Path.home())
    if not explicit_home and os.environ.get('CODEX_HOME'):
        return Path(os.environ['CODEX_HOME'])
    return base / '.codex'


def client_config_paths(home=None, appdata=None):
    """Known Windows user-scope files; explicit --config overrides profile variants."""
    base = Path(home or Path.home())
    roaming = Path(appdata or os.environ.get('APPDATA', base / 'AppData/Roaming'))
    devin = roaming / 'devin/mcp_config.json'
    return {
        'codex': _codex_root(home) / 'config.toml',
        'claude-desktop': roaming / 'Claude/claude_desktop_config.json',
        'claude-code': base / '.claude.json',
        'antigravity': base / '.gemini/config/mcp_config.json',
        'cursor': base / '.cursor/mcp.json',
        'windsurf': devin,
        'vscode': roaming / 'Code/User/mcp.json',
    }


def launcher_definition(destination, python, data_directory, *, toolset='core'):
    """Use private runtime state; never bake a developer's backend manifest into clients."""
    if toolset not in SUPPORTED_TOOLSETS:
        raise ValueError(f'Unsupported MCP toolset: {toolset!r}')
    root, python, data = (Path(p).resolve() for p in (destination, python, data_directory))
    if not (root / 'scripts/plugin_runtime.py').is_file() or not python.is_file():
        raise ValueError('Install the suite launcher and Python before configuring clients')
    return {'command': str(python), 'args': ['-B', str(root / 'scripts/plugin_runtime.py'),
            '--data-dir', str(data), '--plugin-root', str(root), 'serve', '--toolset', toolset],
            'env': {'ELECTRONICS_AI_PLUGIN_DATA': str(data), 'PYTHONDONTWRITEBYTECODE': '1'}}


def find_duplicate_servers(text, client):
    """Return any standalone duplicate Electronics AI MCP server names in *text*."""
    if client == 'codex':
        original = tomllib.loads(text) if text else {}
        servers = original.get('mcp_servers', {})
        if not isinstance(servers, dict):
            return []
        return [name for name in DUPLICATE_ELECTRONICS_AI_SERVERS if name in servers]
    try:
        original = json.loads(text or '{}')
    except json.JSONDecodeError:
        return []
    if not isinstance(original, dict):
        return []
    key = 'servers' if client == 'vscode' else 'mcpServers'
    servers = original.get(key, {})
    if not isinstance(servers, dict):
        return []
    return [name for name in DUPLICATE_ELECTRONICS_AI_SERVERS if name in servers]


def render_client(text, client, definition, *, prune_duplicates=False):
    """Preserve unrelated settings. Refuse JSONC rather than silently dropping comments."""
    if client not in CLIENTS:
        raise ValueError('Unknown AI client: ' + client)
    if client == 'codex':
        original = tomllib.loads(text)
        servers = original.get('mcp_servers', {})
        if not isinstance(servers, dict):
            raise ValueError('mcp_servers must be a table')
        # A plugin already registers this endpoint. Do not enable a duplicate.
        plugins = original.get('plugins', {})
        if not isinstance(plugins, dict):
            raise ValueError('plugins must be a table')
        plugin_enabled = any(
            key.startswith('mcp-electronics-ai@') and isinstance(value, dict) and value.get('enabled')
            for key, value in plugins.items()
        )
        duplicates = [name for name in DUPLICATE_ELECTRONICS_AI_SERVERS if name in servers] if prune_duplicates else []
        if plugin_enabled and not duplicates:
            return text, False
        expected = json.loads(json.dumps(original))
        if duplicates:
            exp_servers = expected.get('mcp_servers', {})
            for dup in duplicates:
                exp_servers.pop(dup, None)
        strip_names = set(duplicates)
        if not plugin_enabled:
            new = dict(definition, startup_timeout_sec=60, tool_timeout_sec=900, enabled=True)
            expected.setdefault('mcp_servers', {})[SERVER_NAME] = new
            strip_names.add(SERVER_NAME)
        pieces, cursor = [], 0
        headers = list(_section_headers(text))
        for i, (start, path) in enumerate(headers):
            if len(path) >= 2 and path[0] == 'mcp_servers' and path[1] in strip_names:
                pieces.append(text[cursor:start])
                cursor = headers[i + 1][0] if i + 1 < len(headers) else len(text)
        pieces.append(text[cursor:])
        rendered = ''.join(pieces).rstrip() + '\n'
        if not plugin_enabled:
            rendered = rendered.rstrip() + '\n\n[mcp_servers.mcp-electronics-ai]\n'
            for key, value in new.items():
                if key != 'env':
                    rendered += key + ' = ' + json.dumps(value) + '\n'
            rendered += '\n[mcp_servers.mcp-electronics-ai.env]\n'
            rendered += ''.join(key + ' = ' + json.dumps(value) + '\n' for key, value in new['env'].items())
        if tomllib.loads(rendered) != expected:
            raise ValueError('Cannot safely update inline TOML; use a separate server table')
        return rendered, rendered != text
    try:
        original = json.loads(text or '{}')
    except json.JSONDecodeError as error:
        raise ValueError('Client file is not strict JSON (possibly JSONC). Use the client UI or export strict JSON; no file changed') from error
    if not isinstance(original, dict):
        raise ValueError('Client configuration must be an object')
    key = 'servers' if client == 'vscode' else 'mcpServers'
    servers = original.setdefault(key, {})
    if not isinstance(servers, dict):
        raise ValueError(key + ' must be an object')
    pruned_any = False
    if prune_duplicates:
        for dup in DUPLICATE_ELECTRONICS_AI_SERVERS:
            if dup in servers:
                servers.pop(dup)
                pruned_any = True
    new = dict(definition)
    if client == 'vscode':
        new['type'] = 'stdio'
    if servers.get(SERVER_NAME) == new and not pruned_any:
        return text, False
    servers[SERVER_NAME] = new
    return json.dumps(original, ensure_ascii=False, indent=2) + '\n', True


MANAGED_SKILL_MARKER = '.electronics-ai-managed.json'
MANAGED_COMMANDS_MANIFEST = '.electronics-ai-managed-commands.json'
_SKILL_SKIP_PARTS = {'__pycache__', '.git', '.pytest_cache', '.tmp'}


def sync_client_skills(destination, target_root, *, apply=False, keep_managed_names=()):
    """Atomically sync bundled Electronics AI skills into a client skills directory.

    Existing user-authored skills without our marker file are never overwritten or deleted.
    Stale Electronics AI-managed skill directories removed during skill consolidation are
    pruned safely unless listed in ``keep_managed_names``.
    """
    src_root = Path(destination).resolve() / 'skills'
    target_root = Path(target_root)
    if target_root.is_symlink():
        raise ValueError('Refusing a linked client skills directory: ' + str(target_root))
    discovered = []
    if src_root.is_dir():
        for child in sorted(src_root.iterdir()):
            if child.is_dir() and not child.is_symlink() and (child / 'SKILL.md').is_file():
                discovered.append(child)
    keep_names = {d.name for d in discovered} | set(keep_managed_names)
    rows = []
    for src_dir in discovered:
        dst_dir = target_root / src_dir.name
        if dst_dir.is_symlink():
            raise ValueError('Refusing a linked client skill directory: ' + str(dst_dir))
        marker = dst_dir / MANAGED_SKILL_MARKER
        if dst_dir.exists() and not marker.is_file():
            rows.append({'skill': src_dir.name, 'target': str(dst_dir), 'status': 'skipped_unmanaged'})
            continue
        files = [
            p for p in sorted(src_dir.rglob('*'))
            if p.is_file() and not p.is_symlink()
            and not any(part in _SKILL_SKIP_PARTS for part in p.relative_to(src_dir).parts)
            and p.suffix.lower() != '.pyc'
        ]
        digest = hashlib.sha256()
        for f in files:
            rel = f.relative_to(src_dir).as_posix()
            digest.update(rel.encode('utf-8') + b'\0' + f.read_bytes() + b'\0')
        src_hash = digest.hexdigest()
        existing_hash = None
        if marker.is_file():
            try:
                existing_hash = json.loads(marker.read_text(encoding='utf-8')).get('sha256')
            except (OSError, json.JSONDecodeError):
                existing_hash = None
        changed = existing_hash != src_hash
        if apply and changed:
            target_root.mkdir(parents=True, exist_ok=True)
            staging = target_root / (f'.{src_dir.name}.{uuid.uuid4().hex}.tmp')
            try:
                staging.mkdir(parents=True, exist_ok=False)
                for f in files:
                    rel_path = f.relative_to(src_dir)
                    out_f = staging / rel_path
                    out_f.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(f, out_f)
                (staging / MANAGED_SKILL_MARKER).write_text(
                    json.dumps({'managed_by': SERVER_NAME, 'skill': src_dir.name, 'sha256': src_hash}, indent=2) + '\n',
                    encoding='utf-8',
                )
                if dst_dir.exists():
                    shutil.rmtree(dst_dir)
                os.replace(staging, dst_dir)
            finally:
                if staging.exists():
                    shutil.rmtree(staging, ignore_errors=True)
        rows.append({'skill': src_dir.name, 'target': str(dst_dir),
                     'status': 'synced' if (apply and changed) else ('up_to_date' if not changed else 'pending'),
                     'changed': changed})
    pruned = []
    if target_root.is_dir():
        for existing in sorted(target_root.iterdir()):
            if not existing.is_dir() or existing.is_symlink() or existing.name in keep_names:
                continue
            marker = existing / MANAGED_SKILL_MARKER
            if not marker.is_file():
                continue
            try:
                meta = json.loads(marker.read_text(encoding='utf-8'))
            except (OSError, json.JSONDecodeError):
                continue
            if meta.get('managed_by') != SERVER_NAME:
                continue
            if apply:
                shutil.rmtree(existing)
            pruned.append({'skill': existing.name, 'target': str(existing),
                           'status': 'pruned' if apply else 'pending_prune'})
    return {
        'target_root': str(target_root),
        'discovered': len(discovered),
        'applied': bool(apply),
        'synced': sum(1 for r in rows if r['status'] in ('synced', 'up_to_date')),
        'pruned': pruned,
        'skills': rows,
    }


def _render_antigravity_command_skill(cmd_name: str, raw_text: str) -> str:
    """Convert a .claude/commands/<cmd>.md file into a native Antigravity slash-command SKILL.md."""
    description = f'Run Electronics AI /{cmd_name} workflow.'
    body = raw_text
    if raw_text.startswith('---\n') or raw_text.startswith('---\r\n'):
        parts = raw_text.split('---', 2)
        if len(parts) == 3:
            fm, body = parts[1], parts[2].lstrip('\r\n')
            for line in fm.splitlines():
                if line.strip().lower().startswith('description:'):
                    desc = line.split(':', 1)[1].strip().strip('"').strip("'")
                    if desc:
                        description = desc
                    break
    body = (
        body.replace('skills/electronics-ai/SKILL.md', '../electronics-ai/SKILL.md')
            .replace('skills/electronics-ai/references/', '../electronics-ai/references/')
    )
    return f'---\nname: {cmd_name}\ndescription: {json.dumps(description, ensure_ascii=False)}\n---\n\n# /{cmd_name}\n\n{body.rstrip()}\n'


def sync_client_commands(destination, target_root, *, mode='markdown', apply=False):
    """Sync bundled .claude/commands/*.md into a client's commands/prompts/skills directory safely."""
    src_root = Path(destination).resolve() / '.claude' / 'commands'
    target_root = Path(target_root)
    if target_root.is_symlink():
        raise ValueError('Refusing a linked client commands directory: ' + str(target_root))
    discovered = sorted(p for p in src_root.glob('*.md') if p.is_file() and not p.is_symlink()) if src_root.is_dir() else []
    if mode == 'antigravity_skills':
        rows = []
        for src_file in discovered:
            cmd = src_file.stem
            dst_dir = target_root / cmd
            if dst_dir.is_symlink():
                raise ValueError('Refusing a linked Antigravity command skill directory: ' + str(dst_dir))
            marker = dst_dir / MANAGED_SKILL_MARKER
            if dst_dir.exists() and not marker.is_file():
                rows.append({'command': cmd, 'target': str(dst_dir), 'status': 'skipped_unmanaged'})
                continue
            rendered = _render_antigravity_command_skill(cmd, src_file.read_text(encoding='utf-8')).encode('utf-8')
            src_hash = hashlib.sha256(rendered).hexdigest()
            existing_hash = None
            if marker.is_file():
                try:
                    existing_hash = json.loads(marker.read_text(encoding='utf-8')).get('sha256')
                except (OSError, json.JSONDecodeError):
                    existing_hash = None
            changed = existing_hash != src_hash or not (dst_dir / 'SKILL.md').is_file()
            if apply and changed:
                target_root.mkdir(parents=True, exist_ok=True)
                staging = target_root / (f'.{cmd}.{uuid.uuid4().hex}.tmp')
                try:
                    staging.mkdir(parents=True, exist_ok=False)
                    (staging / 'SKILL.md').write_bytes(rendered)
                    (staging / MANAGED_SKILL_MARKER).write_text(
                        json.dumps({'managed_by': SERVER_NAME, 'skill': cmd, 'kind': 'command_skill', 'sha256': src_hash}, indent=2) + '\n',
                        encoding='utf-8',
                    )
                    if dst_dir.exists():
                        shutil.rmtree(dst_dir)
                    os.replace(staging, dst_dir)
                finally:
                    if staging.exists():
                        shutil.rmtree(staging, ignore_errors=True)
            rows.append({'command': cmd, 'target': str(dst_dir / 'SKILL.md'),
                         'status': 'synced' if (apply and changed) else ('up_to_date' if not changed else 'pending'),
                         'changed': changed})
        return {
            'target_root': str(target_root),
            'discovered': len(discovered),
            'applied': bool(apply),
            'synced': sum(1 for r in rows if r['status'] in ('synced', 'up_to_date')),
            'commands': rows,
        }
    manifest_path = target_root / MANAGED_COMMANDS_MANIFEST
    managed = {}
    if manifest_path.is_file():
        try:
            data = json.loads(manifest_path.read_text(encoding='utf-8'))
            if isinstance(data, dict) and data.get('managed_by') == SERVER_NAME and isinstance(data.get('commands'), dict):
                managed = dict(data['commands'])
        except (OSError, json.JSONDecodeError):
            managed = {}
    rows = []
    new_managed = dict(managed)
    for src_file in discovered:
        dst_file = target_root / src_file.name
        if dst_file.is_symlink():
            raise ValueError('Refusing a linked client command file: ' + str(dst_file))
        raw = src_file.read_bytes()
        src_hash = hashlib.sha256(raw).hexdigest()
        if dst_file.exists() and src_file.name not in managed:
            rows.append({'command': src_file.stem, 'target': str(dst_file), 'status': 'skipped_unmanaged'})
            continue
        existing_hash = hashlib.sha256(dst_file.read_bytes()).hexdigest() if dst_file.is_file() else None
        changed = existing_hash != src_hash
        if apply and changed:
            _atomic_write(dst_file, raw)
            new_managed[src_file.name] = src_hash
        elif apply:
            new_managed[src_file.name] = src_hash
        rows.append({'command': src_file.stem, 'target': str(dst_file),
                     'status': 'synced' if (apply and changed) else ('up_to_date' if not changed else 'pending'),
                     'changed': changed})
    if apply and discovered:
        _atomic_write(manifest_path, (json.dumps({'managed_by': SERVER_NAME, 'commands': new_managed}, indent=2) + '\n').encode('utf-8'))
    return {
        'target_root': str(target_root),
        'discovered': len(discovered),
        'applied': bool(apply),
        'synced': sum(1 for r in rows if r['status'] in ('synced', 'up_to_date')),
        'commands': rows,
    }


def sync_claude_skills(destination, *, home=None, apply=False):
    """Sync bundled Electronics AI skills into ~/.claude/skills for Claude Code."""
    return sync_client_skills(destination, Path(home or Path.home()) / '.claude' / 'skills', apply=apply)


def sync_claude_commands(destination, *, home=None, apply=False):
    """Sync bundled .claude/commands/*.md slash commands into ~/.claude/commands safely."""
    return sync_client_commands(destination, Path(home or Path.home()) / '.claude' / 'commands', mode='markdown', apply=apply)


def sync_codex_skills(destination, *, home=None, apply=False):
    """Sync bundled Electronics AI skills into $CODEX_HOME/skills (or ~/.codex/skills)."""
    return sync_client_skills(destination, _codex_root(home) / 'skills', apply=apply)


def sync_codex_prompts(destination, *, home=None, apply=False):
    """Sync bundled slash commands as Codex custom prompts into $CODEX_HOME/prompts."""
    return sync_client_commands(destination, _codex_root(home) / 'prompts', mode='markdown', apply=apply)


def sync_antigravity_skills_and_commands(destination, *, home=None, apply=False):
    """Sync unified Electronics AI skill + native /<cmd> slash-command skills into ~/.gemini/config/skills."""
    target_root = Path(home or Path.home()) / '.gemini' / 'config' / 'skills'
    cmd_root = Path(destination).resolve() / '.claude' / 'commands'
    cmd_names = [p.stem for p in sorted(cmd_root.glob('*.md')) if p.is_file()] if cmd_root.is_dir() else []
    skills_res = sync_client_skills(destination, target_root, apply=apply, keep_managed_names=cmd_names)
    cmds_res = sync_client_commands(destination, target_root, mode='antigravity_skills', apply=apply)
    return {'skills': skills_res, 'commands': cmds_res}


def configure_clients(client, destination, python, data_directory, *, apply=False,
                      config=None, home=None, appdata=None, sync_skills=True,
                      toolset='core', prune_duplicates=False):
    """Preflight all clients, then atomically write each with byte-exact backups.

    --all means all supported clients, not automatic installation of those apps.
    Any preflight error leaves every client untouched. Publication failure restores
    previously published files only when they still match this operation's bytes.
    """
    selected = CLIENTS if client == 'all' else (client,)
    if config is not None and len(selected) != 1:
        raise ValueError('--config requires one specific --client')
    definition = launcher_definition(destination, python, data_directory, toolset=toolset)
    paths = client_config_paths(home, appdata)
    prepared = []
    for name in selected:
        if name not in paths:
            raise ValueError('Unknown AI client: ' + name)
        raw_path = Path(config).absolute() if config else paths[name].absolute()
        if raw_path.is_symlink():
            raise ValueError('Refusing a linked client configuration: ' + str(raw_path))
        path = raw_path.resolve()
        old = path.read_bytes() if path.exists() else None
        old_text = old.decode('utf-8-sig') if old else ''
        pruned = find_duplicate_servers(old_text, name) if prune_duplicates else []
        rendered, changed = render_client(old_text, name, definition, prune_duplicates=prune_duplicates)
        prepared.append((name, path, old, rendered.encode('utf-8'), changed, pruned))
    summary = {'applied': False, 'toolset': toolset, 'prune_duplicates': bool(prune_duplicates),
               'clients': [{'client': n, 'config': str(p), 'changed': c, 'pruned_servers': pr}
                           for n, p, _, _, c, pr in prepared], 'reconnect_required': True}
    def _sync_selected(do_apply):
        if not sync_skills:
            return
        if 'claude-code' in selected:
            summary['claude_skills'] = sync_claude_skills(destination, home=home, apply=do_apply)
            summary['claude_commands'] = sync_claude_commands(destination, home=home, apply=do_apply)
        if 'codex' in selected:
            summary['codex_skills'] = sync_codex_skills(destination, home=home, apply=do_apply)
            summary['codex_prompts'] = sync_codex_prompts(destination, home=home, apply=do_apply)
        if 'antigravity' in selected:
            ag = sync_antigravity_skills_and_commands(destination, home=home, apply=do_apply)
            summary['antigravity_skills'] = ag['skills']
            summary['antigravity_commands'] = ag['commands']

    if not apply:
        _sync_selected(False)
        return summary
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:8]
    backup = Path(data_directory) / 'client-config-backups' / stamp
    backup.mkdir(parents=True, exist_ok=False)
    published = []
    try:
        for name, path, old, new, changed, _pruned in prepared:
            if not changed:
                continue
            current = path.read_bytes() if path.exists() else None
            if current != old:
                raise RuntimeError('Client config changed during preparation; retry: ' + str(path))
            if old is not None:
                (backup / (name + path.suffix)).write_bytes(old)
            _atomic_write(path, new)
            published.append((path, old, new))
    except BaseException:
        for path, old, new in reversed(published):
            if path.exists() and path.read_bytes() == new:
                if old is None:
                    path.unlink()
                else:
                    _atomic_write(path, old)
        raise
    _sync_selected(True)
    summary.update(applied=True, backup=str(backup))
    (backup / 'manifest.json').write_text(json.dumps(summary, indent=2), encoding='utf-8')
    return summary


def _section_headers(text):
    """Find real table headers, ignoring header-like text in multiline strings."""
    position = 0
    multiline = None
    for line in text.splitlines(keepends=True):
        stripped = line.lstrip()
        if multiline is None and stripped.startswith('['):
            try:
                value = tomllib.loads(stripped)
                path = []
                while isinstance(value, dict) and len(value) == 1:
                    key, value = next(iter(value.items()))
                    path.append(key)
                yield position, tuple(path)
            except tomllib.TOMLDecodeError:
                pass
        i = 0
        quote = None
        while i < len(line):
            if multiline:
                if multiline == '"""' and line[i] == '\\':
                    i += 2
                    continue
                if line.startswith(multiline, i):
                    i += 3
                    multiline = None
                else:
                    i += 1
            elif quote:
                if quote == '"' and line[i] == '\\':
                    i += 2
                elif line[i] == quote:
                    quote = None
                    i += 1
                else:
                    i += 1
            elif line[i] == '#':
                break
            elif line.startswith('"""', i) or line.startswith("'''", i):
                multiline = line[i:i + 3]
                i += 3
            elif line[i] in ('"', "'"):
                quote = line[i]
                i += 1
            else:
                i += 1
        position += len(line)




def _atomic_write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        temporary.write_bytes(content)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)




def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path)
    parser.add_argument('--client', choices=(*CLIENTS, 'all'))
    parser.add_argument('--data-dir', type=Path)
    parser.add_argument('--destination', type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument('--python', type=Path)
    parser.add_argument('--no-sync-skills', action='store_true',
                        help='Do not copy bundled skills into ~/.claude/skills when configuring claude-code')
    parser.add_argument('--toolset', choices=SUPPORTED_TOOLSETS, default='core',
                        help='MCP toolset advertised by mcp-electronics-ai (default: core = 3 suite_* + 11 placer__*)')
    parser.add_argument('--prune-duplicates', action='store_true',
                        help='Safely remove duplicate standalone Electronics AI MCP entries (backed up first)')
    parser.add_argument('--apply', action='store_true', help='otherwise print a read-only configuration plan')
    args = parser.parse_args()
    destination = args.destination.resolve()
    python = args.python or destination / '.venv/Scripts/python.exe'
    if not args.client:
        parser.error('--client is required')
    data = args.data_dir or Path(os.environ.get('CODEX_HOME', Path.home() / '.codex')) / 'plugins/data/mcp-electronics-ai'
    output = configure_clients(args.client, destination, python, data.resolve(),
                               apply=args.apply, config=args.config, sync_skills=not args.no_sync_skills,
                               toolset=args.toolset, prune_duplicates=args.prune_duplicates)
    print(json.dumps(output, indent=2))


if __name__ == '__main__':
    main()

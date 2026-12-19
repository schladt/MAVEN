"""Native interactive Fleet workers. Herdr owns the terminal; the harness owns the turn."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from uuid import uuid4

from . import team_case as case
from .fleet_agy_runtime import executable as process_executable


_ROUTE = {'id', 'harness', 'model', 'effort', 'executable', 'profile'}
_EFFORT = {
    'omp': (None, 'off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'persistent', 'auto'),
    'agy': (None, 'none', 'low', 'medium', 'high', 'xhigh', 'max'),
}
_SETTINGS = 'agy-session-settings.json'


def validate_route(route, profile, permissions):
    if not (isinstance(route, dict) and route.keys() == _ROUTE
            and route['harness'] in ('omp', 'agy') and route['profile'] == profile
            and isinstance(route['id'], str) and re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}', route['id'])
            and isinstance(route['model'], str) and 0 < len(route['model']) <= 256
            and route['model'].isprintable() and not route['model'].startswith(('-', ' '))
            and route['effort'] in _EFFORT[route['harness']]
            and isinstance(route['executable'], str) and Path(route['executable']).is_absolute()
            and permissions in ('safe', 'auto', 'yolo')):
        raise case.TeamInputError('Select an exact saved native worker and safe, auto, or yolo permissions.')


def _native_executable(path):
    try:
        resolved = Path(path).resolve(strict=True)
        st = resolved.stat()
        if (resolved.is_absolute() and stat.S_ISREG(st.st_mode) and st.st_uid in (0, os.getuid())
                and not st.st_mode & 0o6022 and os.access(resolved, os.X_OK)):
            return str(resolved)
    except OSError:
        pass
    raise case.TeamInputError('Restore the selected owner-controlled native executable.')


def _agy_settings(permissions):
    mode, tools, sandbox = {
        'safe': ('', 'request-review', True),
        'auto': ('auto', 'proceed-in-sandbox', True),
        'yolo': ('auto', 'always-proceed', False),
    }[permissions]
    # AGY 1.5.32 supports Auto with a worker-only sandbox override. Omitting
    # permissions preserves native global/workspace Ask and Deny precedence.
    settings = {
        'agentMode': mode,
        'toolPermission': tools,
        'enableTerminalSandbox': sandbox,
        'allowNonWorkspaceAccess': permissions == 'yolo',
        'useG1Credits': False,
        'statusLine': {'enabled': False},
        'title': {'enabled': False},
        'artifactReviewPolicy': 'always-proceed' if permissions == 'yolo' else 'asks-for-review',
    }
    return settings


def _native_config(path):
    error = 'Resolve the native Antigravity configuration error before launching.'
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise case.TeamInputError(error)
            data = stream.read(1024 * 1024 + 1)
    except FileNotFoundError:
        return {}
    if not data.strip():
        return {}
    try:
        if len(data) <= 1024 * 1024:
            value = json.loads(data)
            if isinstance(value, dict):
                return value
    except (ValueError, RecursionError):
        pass
    raise case.TeamInputError(error)


def _agy_customizations(home, cwd, installation):
    """Preserve native customizations; refuse a conflicting active MAVEN bridge."""
    from .fleet_agy import _legacy_hooks, _reviewed_server, configuration
    from .harness import AGY_HOOK_KEY, agy_hooks

    dormant = configuration(installation)['mcp_config.json']['mcpServers']['maven']
    parents = (cwd, *cwd.parents)
    repo = next((p for p in parents if os.path.lexists(p / '.git') or os.path.lexists(p / '.jj')), cwd)
    scopes = [home / '.gemini/config']
    for parent in parents:
        scopes.extend(parent / name for name in ('.agents', '.agent', '_agents', '_agent'))
        if parent == repo:
            break
    for scope in scopes:
        servers = _native_config(scope / 'mcp_config.json').get('mcpServers', {})
        if not isinstance(servers, dict):
            raise case.TeamInputError('This Antigravity configuration has a malformed MCP servers table.')
        if 'maven' in servers and (entry := servers['maven']) != dormant and not _reviewed_server(installation, entry):
            raise case.TeamInputError('This Antigravity configuration exposes a different MAVEN MCP server. '
                                      'Use a native profile and workspace without that server.')
        hooks = _native_config(scope / 'hooks.json')
        if AGY_HOOK_KEY in hooks and hooks[AGY_HOOK_KEY] != agy_hooks(installation)[AGY_HOOK_KEY]:
            raise case.TeamInputError('This Antigravity configuration has a different MAVEN leader hook.')
        legacy = hooks.get('maven-fleet')
        if (isinstance(legacy, dict) and legacy.get('enabled') is not False
                and legacy != _legacy_hooks(installation)['maven-fleet']):
            raise case.TeamInputError('An active MAVEN Fleet hook is configured in Antigravity. '
                                      'Use a native profile and workspace without that hook.')



def prepare(directory, m):
    from . import team_launch as launch

    route, permissions = m['route'], m['worker_permissions']
    validate_route(route, m['profile'], permissions)
    brief = case.private_bytes(directory, 'brief.md', 65536)
    if hashlib.sha256(brief).hexdigest() != m['brief_sha256']:
        raise case.TeamInputError('The original brief changed; restore it before launching.')
    executable = _native_executable(route['executable'])
    args = [executable, '--model', route['model']]
    summary = ('Carry out this assignment once. Do not duplicate work already completed or use MAVEN. '
               'End with a plain-language summary of results, output paths, checks, and anything pending. '
               'Leave the terminal open for review.')
    if route['harness'] == 'omp':
        sessions = directory / 'sessions'
        sessions.mkdir(mode=0o700, exist_ok=True)
        if launch._safe_dir(sessions).stat().st_mode & 0o077 or any(sessions.iterdir()):
            raise case.TeamInputError('The prepared OMP session directory is not private and empty.')
        m.update(omp_environment=launch._environment(m), worker_omp=executable, session_dir=str(sessions))
        # The native @file input reads the brief before the turn without
        # exposing its bytes in Herdr's argv, environment or terminal registry.
        # An empty --only-mcp list means unrestricted discovery, not no MCP.
        # Use the native switch that disables MCP/extensions, with built-ins
        # qualified for an ordinary coding assignment.
        args += ['--session-id', m['session_id'], '--session-dir', str(sessions), '--no-title',
                 '--no-extensions', '--no-skills', '--no-tools', '--tools=read,bash,edit,write,grep,glob,eval']
        if route['effort'] is not None:
            args += ['--thinking', route['effort']]
        args += ['@' + str(directory / 'brief.md'), summary]
    else:
        from . import fleet_agy

        home = fleet_agy.native_home()
        _agy_customizations(home, Path(m['cwd']), m['home'])
        settings = home / '.gemini/antigravity-cli/settings.json'
        if os.path.lexists(settings):
            try:
                personal = fleet_agy._native_json(settings, 1024 * 1024)
            except (OSError, ValueError):
                raise case.TeamInputError('Resolve the native Antigravity settings error before launching.') from None
            if any(personal.get(k) for k in ('modelProvider', 'customModelsConfig', 'gcp', 'orchestrator')):
                raise case.TeamInputError('Use the signed-in native Antigravity subscription, not a model provider override.')
        case.private_write(directory, _SETTINGS, _agy_settings(permissions))
        m.update(agy_environment={'HOME': str(home)}, worker_agy=executable)
        args += ['--settings', str(directory / _SETTINGS)]
        if permissions in ('auto', 'yolo'):
            args += ['--mode', 'auto']
        if route['effort'] is not None:
            args += ['--effort', route['effort']]
        relative = (directory / 'brief.md').relative_to(m['cwd'])
        args += ['--prompt-interactive', f'Read {relative} from the current workspace before doing any work. '
                                        'If you cannot read it, stop and report that. ' + summary]
    # exec makes the harness itself the Herdr root. Strip bridge markers even
    # if the Herdr core inherited them when it started; a dormant legacy
    # server must not mistake this terminal for a managed MCP worker.
    shell = ('umask 077; unset MAVEN_TEAM_DIRECTORY MAVEN_PROPOSAL_DIR MAVEN_MCP_TEAM_DIRECTORY '
             'MAVEN_MCP_TERMINAL_ID MAVEN_AGY_LAUNCH MAVEN_AGY_SUPERVISOR MAVEN_AGY_TOKEN MAVEN_FLEET_INSTANCE; ')
    if route['harness'] == 'agy':
        shell += 'unset GEMINI_API_KEY GOOGLE_API_KEY GOOGLE_APPLICATION_CREDENTIALS GOOGLE_CLOUD_PROJECT; '
    shell += 'exec "$@"'
    m.update(launch_id=str(uuid4()), launch_argv=['/bin/sh', '-c', shell, 'maven-native', *args],
             state='launching', fleet_launch=True, start_acknowledged=False)
    case.save_case(directory, m)


def environment(m, path):
    profile = m['agy_environment'] if m['route']['harness'] == 'agy' else m['omp_environment']
    herdr = {k: os.environ[k] for k in ('HC_SESSION', 'HC_SOCKET', 'XDG_RUNTIME_DIR') if os.environ.get(k)}
    return {**profile, **herdr, 'PATH': path, 'MAVEN_ROLE': 'worker'}


def activity(row):
    """Bounded status fields, without modal text, credentials, or screen content."""
    if row is None:
        return {'terminal_state': 'absent', 'terminal_status': None, 'terminal_turn': None}
    status = (row.get('status') or {}).get('state')
    turn = row.get('turn')
    result = {'terminal_state': row['state'], 'terminal_status': status if status in (
        'idle', 'working', 'done', 'blocked', 'error') else None,
        'terminal_turn': turn if type(turn) is int and turn >= 0 else None}
    if row['state'] == 'finished':
        result.update({k: row.get(k) for k in ('finished_ms', 'exit_code', 'signal')})
    return result


def observe(m, row, *, caller=False):
    from .team_launch import _match, _process_start

    if row is None or _match(row, m)['state'] != 'live':
        raise case.TeamInputError('No exact live native worker terminal.')
    pid = row.get('pid')
    expected = m['worker_agy'] if m['route']['harness'] == 'agy' else m['worker_omp']
    start = _process_start(pid)
    if not start or process_executable(pid) != expected:
        raise case.TeamInputError('The native worker executable or process is not available in the exact terminal.')
    identity = {'pid': pid, 'start': start, 'instance': m['launch_id']}
    if m.get('native_identity', identity) != identity:
        raise case.TeamInputError('The original native process changed; preserve the assignment and do not adopt a replacement.')
    if caller:
        from .team_revival import _caller_pid
        if os.environ.get('HC_TERMINAL_ID') != m['terminal'] or not _caller_pid(pid):
            raise case.TeamInputError('Use a shell descended from the exact native Fleet terminal.')
    state = activity(row)
    app = (row.get('status') or {}).get('app')
    if app not in (None, 'antigravity' if m['route']['harness'] == 'agy' else 'omp'):
        raise case.TeamInputError('The terminal status is not from the assigned native harness.')
    return {**identity, 'terminal': m['terminal'], 'foreground_pid': (row.get('foreground') or {}).get('pid'),
            'status': state['terminal_status'], 'turn': state['terminal_turn']}


def started(observation):
    # No start claim for a started process alone, a startup idle/trust word,
    # or a fast exit without an observed native turn.
    return (observation['status'] in ('working', 'done', 'idle')
            and observation['turn'] is not None and observation['turn'] > 0)

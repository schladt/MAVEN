"""Interactive Antigravity CLI workers. No headless fallback or native keystrokes."""
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import stat
import subprocess
import sys

from . import fleet_agy_runtime as wire
from .fleet_agy_runtime import require


_LEGACY_EVENTS = ('SessionStart', 'PreInvocation', 'PreToolUse', 'PostToolUse', 'Stop')
_LEGACY_MARKS = ('MAVEN_AGY_LAUNCH', 'MAVEN_AGY_SUPERVISOR', 'MAVEN_AGY_TOKEN', 'MAVEN_TEAM_DIRECTORY',
                 'MAVEN_MCP_TEAM_DIRECTORY', 'MAVEN_MCP_TERMINAL_ID')
_CONTEXT_ALLOW = 'mcp(maven/maven_context)'
SETTINGS = {'enableTerminalSandbox': True, 'toolPermission': 'proceed-in-sandbox', 'artifactReviewPolicy': 'asks-for-review',
            'allowNonWorkspaceAccess': False, 'useG1Credits': False, 'modelProvider': ''}


def _adapter(home):
    return [str(Path(home) / 'venv/bin/python'), '-I', '-m', 'tools.fleet_agy']


def configuration(home):
    """Display shared wiring only. Worker identity comes from the launch, never a global setting."""
    python, *args = _adapter(home)
    mcp = {'command': python, 'args': [*args, 'mcp'], 'tools': {'maven_context': {'eager': True}}}
    return {'mcp_config.json': {'mcpServers': {'maven': mcp}}}


def _reviewed_server(home, entry):
    """The reviewed shared adapter is also safe for token-bound legacy workers."""
    from .harness import agy_server

    env = entry.get('env') if isinstance(entry, dict) else None
    if not isinstance(env, dict) or env.get('MAVEN_HOME') != str(home):
        return False
    ca = {'AWS_CA_BUNDLE', 'SSL_CERT_FILE', 'REQUESTS_CA_BUNDLE'}
    if env.keys() != {'MAVEN_HOME'}:
        bundle = env.get('AWS_CA_BUNDLE')
        if (env.keys() != {'MAVEN_HOME', *ca} or not isinstance(bundle, str) or not Path(bundle).is_absolute()
                or any(env[k] != bundle for k in ca)):
            return False
    return entry == agy_server(home, env)


def _legacy_hooks(home):
    """Recognize the old owned bridge exactly; never accept somebody else's hooks."""
    hooks = {}
    for event in _LEGACY_EVENTS:
        handler = {'type': 'command', 'command': 'exec ' + shlex.join([*_adapter(home), event]), 'timeout': 15}
        hooks[event] = [{'matcher': '*', 'hooks': [handler]}] if event.endswith('ToolUse') else [handler]
    return {'maven-fleet': hooks}


def _directory(m):
    from .team_case import assignment_path
    return assignment_path(m['cwd'], m['assignment_id'], m['session_id'])


def _native_dir(path):
    st = path.lstat()
    require(path.is_absolute() and stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid()
            and not st.st_mode & 0o022, 'Use owner-controlled native agy directories without symlinks.')


def native_home():
    """Use the signed-in native HOME, not the Fleet seat name or the MAVEN installation."""
    home = Path.home()
    require(home.resolve(strict=True) == home, 'Use the canonical native agy HOME.')
    for path in (home, home/'.gemini', home/'.gemini/antigravity-cli'):
        _native_dir(path)
    return home


def _native_json(path, limit, *, reviewed=None):
    # Only exact reviewed wiring may retain native nonprivate read permissions.
    # All other legacy files still use the original private-file contract.
    from .team_case import _regular
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        st = os.fstat(stream.fileno())
        if not st.st_size and stat.S_ISREG(st.st_mode):
            raise ValueError('Empty agy configuration. Use tools.fleet_agy config to display the shared bridge.')
        native_mode = reviewed is not None and stat.S_IMODE(st.st_mode) != 0o600
        if native_mode:
            require(stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and st.st_nlink == 1
                    and st.st_mode & stat.S_IRUSR and not st.st_mode & 0o7133,
                    'Preserve existing agy configuration with unsafe permissions.')
        else:
            _regular(st)
        data = stream.read(limit + 1)
    require(len(data) <= limit, 'Native agy configuration exceeds the read limit.')
    value = wire.decode(data)
    if native_mode:
        require(reviewed(value), 'Preserve existing agy configuration that is not the exact reviewed wiring.')
    return value


def _profile(m):
    profile = m['profile']
    require(re.fullmatch(r'[a-z0-9][a-z0-9._-]{0,63}', profile) and not profile.endswith('.')
            and profile == m['route']['profile'] and m['route']['harness'] == 'agy')
    home = native_home()
    if 'agy_environment' in m:
        require(m['agy_environment']['HOME'] == str(home), 'Return to the original native agy HOME.')
    return home


def _check_history_root(m):
    require(m['session_dir'] == str(_profile(m) / '.gemini/antigravity-cli/brain'),
            'Verify the original native agy conversation directory.')


def _wiring(m):
    profile = _profile(m)
    require(not any(c in m['home'] for c in '$\n\r'), 'Fleet adapter paths must be literal, not interpolated.')
    config = profile / '.gemini/config'
    _native_dir(config)
    workspace = Path(m['cwd']) / '.agents'
    require(not os.path.lexists(workspace) or not workspace.is_symlink() and workspace.is_dir(),
            'Preserve the redirected or malformed agy workspace configuration and defer this route.')
    from .harness import agy_hooks

    home = m['home']
    filename = 'mcp_config.json'

    def reviewed_mcp(value):
        servers = value.get('mcpServers')
        return (value.keys() == {'mcpServers'} and isinstance(servers, dict) and servers.keys() == {'maven'}
                and _reviewed_server(home, servers['maven']))

    mcp = _native_json(config / filename, 65536, reviewed=reviewed_mcp)
    require(mcp == configuration(home)[filename] or reviewed_mcp(mcp),
            'The shared agy Fleet bridge does not match. Preserve existing configuration and defer this route.')
    hooks = config / 'hooks.json'
    if os.path.lexists(hooks):
        legacy, leader = _legacy_hooks(home), agy_hooks(home)
        def reviewed_hooks(value):
            return value in (leader, legacy | leader)
        configured = _native_json(hooks, 65536, reviewed=reviewed_hooks)
        require(configured in ({}, legacy) or reviewed_hooks(configured),
                'Preserve existing agy hooks; only the retired Fleet bridge and reviewed leader hooks are recognized.')
    for path in (workspace/'mcp_config.json', workspace/'hooks.json', workspace/'plugins', config/'plugins'):
        require(not os.path.lexists(path) or (path.name == 'plugins' and path.is_dir()
                                              and not path.is_symlink() and not any(path.iterdir())),
                'Conflicting agy workspace or plugin configuration; do not launch this worker.')
    cli = profile / '.gemini/antigravity-cli'
    permissions = {}
    if os.path.lexists(cli/'settings.json'):
        settings = _native_json(cli/'settings.json', 1024 * 1024)
        permissions = settings.get('permissions', {})
        require(isinstance(permissions, dict) and permissions.keys() <= {'allow', 'ask', 'deny'}
                and all(isinstance(rules, list) and all(isinstance(rule, str) for rule in rules)
                        for rules in permissions.values()) and permissions.get('allow', []) in ([], [_CONTEXT_ALLOW]),
                'Native agy permissions conflict with Fleet’s context-only allow rule. Preserve personal settings.')
        require(not any(settings.get(k) for k in ('modelProvider', 'customModelsConfig', 'gcp', 'orchestrator',
                                                   'useG1Credits', 'allowNonWorkspaceAccess'))
                and settings.get('toolPermission', 'request-review') in ('strict', 'request-review', 'proceed-in-sandbox')
                and settings.get('agentMode', '') in ('', 'auto'),
                'Native agy settings conflict with subscription-only use or sandboxed Auto mode. Defer this route.')
    # --settings can replace the whole permissions property. Carry existing
    # Ask/Deny rules into the worker session without widening the Allow list.
    return cli / 'brain', {**permissions, 'allow': [_CONTEXT_ALLOW]}


def _check_wiring(m):
    brain, permissions = _wiring(m)
    require(str(brain) == m['session_dir'] and m.get('agy_permissions', permissions) == permissions,
            'Native agy workspace or permissions changed after staging. Inspect the original worker.')


def _binary(m):
    """Resolve the selected installation afresh; never use a previous launch's target for a new command."""
    path = Path(m['route']['executable'])
    require(path.is_absolute())
    path = path.resolve(strict=True)
    st = path.stat()
    require(stat.S_ISREG(st.st_mode) and st.st_uid in (0, os.getuid()) and not st.st_mode & 0o6022
            and os.access(path, os.X_OK), 'Restore an owner-controlled native agy executable.')
    return str(path)


def _transcript(m, conversation):
    from .reconcile_records import record_uuid
    return Path(m['session_dir']) / record_uuid(conversation) / '.system_generated/logs/transcript.jsonl'


def _prompt(m):
    return ('MAVEN Fleet worker. Call mcp_maven_maven_context with '
            + json.dumps({'cwd': m['cwd'], 'view': 'receipt'}, ensure_ascii=False)
            + '. Then run maven-fleet hello --wait-ready --directory "$MAVEN_TEAM_DIRECTORY" here. '
              'Only after ready load context and follow "$MAVEN_TEAM_DIRECTORY/brief.md". '
              'Never replay prior actions; leave reconcile to the leader. End with a plain-language summary of results, '
              'output paths, checks and anything pending. Leave this terminal open for the leader.')


def _argv(m):
    adapter = _adapter(m['home'])
    status = {'command': 'exec ' + shlex.join([*adapter, 'status']), 'type': 'command',
              'enabled': True, 'stack_with_default': True}
    settings = {**SETTINGS, 'trustedWorkspaces': [m['cwd']], 'statusLine': status}
    if 'agy_permissions' in m:
        settings['permissions'] = dict(sorted(m['agy_permissions'].items()))
    args = [m['worker_agy'], '--mode', 'auto', '--settings', json.dumps(settings), '--model', m['route']['model']]
    if m['route']['effort'] is not None:
        args.extend(['--effort', m['route']['effort']])
    if m.get('prior_launch'):
        args.extend(['--conversation', m['conversation_id']])
    return [*adapter, 'run', m['launch_id'], *args, '--prompt-interactive', _prompt(m)]


def prepare(directory, m, path, *, resume=False):
    from .reconcile_records import record_uuid
    from .team_case import save_case
    route = m['route']
    require(directory == _directory(m) and record_uuid(m['launch_id']) and bool(m.get('prior_launch')) == resume)
    require(route['model'] and not route['model'].startswith('-') and route['model'].isprintable()
            and route['effort'] in (None, 'low', 'medium', 'high', 'xhigh', 'max'))
    require(os.access(_adapter(m['home'])[0], os.X_OK), 'Install the Fleet adapter in this MAVEN environment.')
    try:
        brain, permissions = _wiring(m)
    except FileNotFoundError:
        raise ValueError('Check the existing signed-in agy HOME and shared Fleet bridge before dispatch.') from None
    _binary(m)
    if resume:
        require(m['prior_launch']['launch_id'] != m['launch_id'] and m['session_dir'] == str(brain)
                and m['session_file'] == str(_transcript(m, m['conversation_id'])),
                'The retained native agy conversation changed; do not resume.')
        m.pop('agy_binary', None)
    else:
        require(not m.get('conversation_id') and not m.get('session_file'))
    herdr = {key: os.environ[key] for key in ('HC_SESSION', 'HC_SOCKET', 'XDG_RUNTIME_DIR') if os.environ.get(key)}
    m.update(worker_agy=route['executable'], session_dir=str(brain), agy_token=secrets.token_hex(32), agy_permissions=permissions,
             agy_environment={'HOME': str(_profile(m)), 'PATH': path}, agy_herdr=herdr,
             fleet_launch=True, state='launching', start_acknowledged=False)
    m.pop('native_identity', None)
    m['launch_argv'] = _argv(m)
    save_case(directory, m)


def environment(directory, m, path):
    herdr = m['agy_herdr']
    _check_history_root(m)
    require(directory == _directory(m) and m['agy_environment'] == {'HOME': str(Path.home()), 'PATH': path}
            and herdr.keys() <= {'HC_SESSION', 'HC_SOCKET', 'XDG_RUNTIME_DIR'} and m['launch_argv'] == _argv(m))
    return {**m['agy_environment'], **herdr, 'MAVEN_ROLE': 'worker', 'MAVEN_HOME': m['home'],
            'MAVEN_TEAM_DIRECTORY': str(directory), 'MAVEN_PROPOSAL_DIR': str(directory),
            'MAVEN_AGY_LAUNCH': m['launch_id'], 'MAVEN_AGY_TOKEN': m['agy_token']}


def _record_name(m):
    from .reconcile_records import record_uuid
    return 'agy-runtime-' + record_uuid(m['launch_id']) + '.json'


def _receipt(m):
    from .team_case import private_read
    _check_history_root(m)
    proof = private_read(_directory(m), _record_name(m))
    require(isinstance(proof, dict) and proof.get('launch_id') == m['launch_id'] and proof.get('session_id') == m['session_id']
            and proof.get('terminal') == m['terminal'] and proof.get('terminal_created_at') == m['terminal_created_at']
            and proof.get('token_sha256') == hashlib.sha256(m['agy_token'].encode()).hexdigest()
            and isinstance(proof.get('identity'), dict) and isinstance(proof.get('native'), dict))
    return proof


def native_environment(m):
    """Probe only the original worker HOME, without ambient credentials or leader role."""
    _check_history_root(m)
    return {'HOME': m['agy_environment']['HOME'], 'PATH': m['agy_environment']['PATH'],
            'MAVEN_HOME': m['home'], 'MAVEN_ROLE': 'worker', 'LC_ALL': 'C'}


_CONVERSATION_ROW = re.compile(
    r'([0-9a-f-]{36})\s+\d+(?:\.\d+)?\s*(?:[KMGT]i?)?B\s+\d{4}-\d{2}-\d{2} \d{2}:\d{2}\s+(idle|active)(?:\s+.*)?')


def verify_resumable(m):
    """Read the original profile's native inventory, never a tool-history checkpoint."""
    from .reconcile_records import record_uuid
    root = record_uuid(m['conversation_id'])
    recovery = 'Verify the original idle Antigravity conversation in its native profile before resuming.'
    require(m['session_file'] == str(_transcript(m, root)), recovery)
    env = native_environment(m)
    result = subprocess.run([_binary(m), 'conversations', 'list', '--limit', '0'], cwd=m['cwd'], env=env,
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=15, check=False)
    require(result.returncode == 0 and not result.stderr and len(result.stdout) <= 16 * 1024 * 1024, recovery)
    lines = [line for line in result.stdout.decode().splitlines() if line.strip()]
    count = lines and re.fullmatch(r'Saved conversations: (\d+)(?: \(total [^()]+\))?', lines[0])
    require(count and len(lines) == int(count[1]) + 2
            and lines[1].split() == ['ID', 'SIZE', 'MODIFIED', 'STATUS', 'TITLE'], recovery)
    rows = {}
    for line in lines[2:]:
        row = _CONVERSATION_ROW.fullmatch(line)
        require(row and row[1] not in rows, recovery)
        rows[record_uuid(row[1])] = row[2]
    require(rows.get(root) == 'idle', recovery)


def _transcript_identity(path):
    from .team_case import _regular
    require(path.resolve(strict=True) == path, 'Use the original private agy transcript.')
    st = path.lstat()
    _regular(st)
    return [st.st_dev, st.st_ino]


def worker_context(path, m, required_id=None):
    """Only the current native supervisor can attest a worker MCP context lookup."""
    from .reconcile_records import record_uuid
    proof = _receipt(m)
    context = proof.get('context')
    recovery = ('Call maven_context with the exact project cwd and view="receipt" '
                'in the assigned Antigravity terminal, then rerun maven-fleet hello.')
    require(not proof.get('invalid') and isinstance(context, dict), recovery)
    identity = proof['identity']
    conversation = context.get('conversation_id')
    transcript = _transcript(m, conversation)
    require(identity == m.get('native_identity', identity)
            and context.get('project_id') == m['project_id']
            and context.get('root_sha256') == hashlib.sha256(m['cwd'].encode()).hexdigest()
            and conversation == m.get('conversation_id', conversation)
            and str(transcript) == str(path) == m.get('session_file', str(transcript))
            and context.get('file_id') == _transcript_identity(transcript), recovery)
    call_id = record_uuid(context.get('id'))
    require(required_id in (None, call_id), recovery)
    return call_id


def _verify_account(m, account, tier):
    from .fleet_catalog import verify_agy_identity
    verify_agy_identity(Path(m['home']), m, account, tier)


def live(m, row, *, caller=False):
    from .team_launch import _match, _process_start, same_cwd
    from .team_revival import _caller_pid
    require(row and _match(row, m)['state'] == 'live')
    pid = row['pid']
    fg = row.get('foreground') or {}
    require(type(pid) is int and pid > 1 and type(fg.get('pid')) is int and same_cwd(fg.get('cwd'), m['cwd'])
            and m['launch_argv'] == _argv(m))
    _check_wiring(m)
    _binary(m)
    proof = _receipt(m)
    require(not proof.get('invalid'))
    identity = proof['identity']
    require(fg['pid'] in (pid, proof['native']['pid']) and identity['pid'] == pid and identity['start'] == _process_start(pid)
            and m.get('native_identity', identity) == identity)
    try:
        current = wire.request(pid, m['launch_id'], m['agy_token'], 'observe')
    except OSError:
        raise ValueError('The original agy supervisor is not answering. Do not adopt a replacement worker.') from None
    conversation = current['conversation_id']
    transcript = _transcript(m, conversation)
    require(current['identity'] == identity and current['terminal'] == m['terminal'] and current['role'] == 'worker'
            and current['route'] == m['route'] and current['cwd'] == m['cwd'] and current['native'] == proof['native']
            and m.get('conversation_id', conversation) == conversation and m.get('session_file', str(transcript)) == str(transcript)
            and current['session_file'] == str(transcript))
    require(_transcript_identity(transcript) == current['file_id'])
    native = proof['native']
    # Older supervisors stored the resolved launch target directly in worker_agy.
    require(wire.native_process(native['pid'], pid, native.get('executable', m['worker_agy'])) == native['start'])
    if caller:
        require(not current['active_child'] and _caller_pid(native['pid']) and os.environ.get('HC_TERMINAL_ID') == m['terminal']
                and os.environ.get('MAVEN_ROLE') == 'worker' and os.environ.get('HOME') == m['agy_environment']['HOME']
                and os.environ.get('MAVEN_TEAM_DIRECTORY') == str(_directory(m))
                and all(os.environ.get(k) == v for k, v in m['agy_herdr'].items())
                and os.environ.get('MAVEN_AGY_LAUNCH') == m['launch_id'] and os.environ.get('MAVEN_AGY_TOKEN') == m['agy_token'])
    _verify_account(m, current['account_sha256'], current['plan_tier'])
    return {**identity, 'terminal': m['terminal'], 'session_file': str(transcript), 'observed_name': None,
            'conversation_id': conversation, 'status': current['status'], 'turn': current['turn'],
            'foreground_pid': fg['pid'], 'native_pid': native['pid'], 'active_child': current['active_child']}


def _bridge(op, data=None):
    require(os.environ.get('MAVEN_ROLE') == 'worker')
    payload = {'payload': data, 'terminal': os.environ['HC_TERMINAL_ID'], 'directory': os.environ['MAVEN_TEAM_DIRECTORY'],
               'role': os.environ['MAVEN_ROLE'], 'home': os.environ['HOME'], 'installation': os.environ['MAVEN_HOME']}
    return wire.request(int(os.environ['MAVEN_AGY_SUPERVISOR']), os.environ['MAVEN_AGY_LAUNCH'],
                        os.environ['MAVEN_AGY_TOKEN'], op, payload)


def observe_context(cwd, receipt):
    """Submit only the result computed by the bound native MCP server."""
    _bridge('context', {'cwd': cwd, 'receipt': receipt})


def main():
    op = sys.argv[1] if len(sys.argv) > 1 else ''
    if op == 'config':
        from .project import instance_home
        print(json.dumps(configuration(instance_home()), indent=2))
        return
    if op == 'run':
        from .fleet_agy_runtime_worker import run
        raise SystemExit(run(sys.argv[2:]))
    if op in _LEGACY_EVENTS:
        # Drain old callbacks so the native writer does not see a broken pipe.
        # The payload is neither decoded nor forwarded.
        while sys.stdin.buffer.read(65536):
            pass
        print('{}')
        return
    require(op in ('status', 'mcp'))
    # Unbound personal and plain worker sessions get an empty MCP server.
    # A deny-only worker role is not a launch grant. Partial legacy markers
    # still go through the exact legacy checks, not this unbound path.
    if op == 'mcp' and not any(k in os.environ for k in _LEGACY_MARKS):
        from mcp.server import MCPServer
        MCPServer('MAVEN Fleet', log_level='WARNING').run(transport='stdio')
        return
    try:
        data = None
        if op == 'status':
            try:
                data = wire.decode(sys.stdin.buffer.read(wire.LIMIT + 1))
            except (ValueError, RecursionError):
                pass  # An invalid status from the native process invalidates its proof.
        result = _bridge(op, data)
    except (KeyError, ValueError, OSError, TypeError):
        if op == 'mcp':
            raise SystemExit('Unverified Fleet worker connection.') from None
        result = 'Fleet: hold'
    if op == 'mcp':
        from .mcp.server import main as serve
        os.environ.update(MAVEN_MCP_TEAM_DIRECTORY=os.environ['MAVEN_TEAM_DIRECTORY'],
                          MAVEN_MCP_TERMINAL_ID=os.environ['HC_TERMINAL_ID'])
        serve([], context_observer=observe_context)
    else:
        print(result)


if __name__ == '__main__':
    main()

"""Interactive Antigravity CLI workers. No headless fallback or native keystrokes."""
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import stat
import sys
import time

from . import fleet_agy_runtime as wire
from .fleet_agy_runtime import require


EVENTS = ('SessionStart', 'PreInvocation', 'PreToolUse', 'PostToolUse', 'Stop')
SETTINGS = {'agentMode': '', 'toolPermission': 'strict', 'artifactReviewPolicy': 'asks-for-review',
            'allowNonWorkspaceAccess': False, 'useG1Credits': False, 'modelProvider': ''}
MAX_AGE = 60


def _adapter(home):
    return [str(Path(home) / 'venv/bin/python'), '-I', '-m', 'tools.fleet_agy']


def configuration(home):
    """Display shared wiring only. Worker identity comes from the launch, never a global setting."""
    python, *args = _adapter(home)
    mcp = {'command': python, 'args': [*args, 'mcp'], 'tools': {'maven_context': {'eager': True}}}
    hooks = {}
    for event in EVENTS:
        handler = {'type': 'command', 'command': 'exec ' + shlex.join([python, *args, event]), 'timeout': 15}
        hooks[event] = [{'matcher': '*', 'hooks': [handler]}] if event.endswith('ToolUse') else [handler]
    return {'mcp_config.json': {'mcpServers': {'maven': mcp}}, 'hooks.json': {'maven-fleet': hooks}}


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


def _native_json(path, limit):
    # Native directories can be 0755. Keep the files private without changing
    # directory permissions or treating an empty first-run file as installed.
    from .team_case import _regular
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        st = os.fstat(stream.fileno())
        if not st.st_size and stat.S_ISREG(st.st_mode):
            raise ValueError('Empty agy configuration. Use tools.fleet_agy config to display the shared bridge.')
        _regular(st)
        data = stream.read(limit + 1)
    require(len(data) <= limit, 'Native agy configuration exceeds the read limit.')
    return wire.decode(data)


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
    expected = configuration(m['home'])
    for filename, data in expected.items():
        require(_native_json(config / filename, 65536) == data,
                'The shared agy Fleet bridge does not match. Preserve existing configuration and defer this route.')
    for path in (workspace/'mcp_config.json', workspace/'hooks.json', workspace/'plugins', config/'plugins'):
        require(not os.path.lexists(path) or (path.name == 'plugins' and path.is_dir()
                                              and not path.is_symlink() and not any(path.iterdir())),
                'Conflicting agy workspace or plugin configuration; do not launch this worker.')
    cli = profile / '.gemini/antigravity-cli'
    if os.path.lexists(cli/'settings.json'):
        settings = _native_json(cli/'settings.json', 1024 * 1024)
        require(isinstance(settings.get('permissions', {}), dict) and not settings.get('enableTerminalSandbox'),
                'This worker profile requires explicit review, not a sandboxed shell without Herdr proof.')
        require(not any(settings.get(k) for k in ('modelProvider', 'customModelsConfig', 'gcp', 'orchestrator',
                                                 'useG1Credits', 'allowNonWorkspaceAccess'))
                and settings.get('toolPermission', 'strict') in ('strict', 'request-review')
                and not settings.get('agentMode') and not settings.get('permissions', {}).get('allow'),
                'Native agy settings conflict with subscription-only use or strict review. Defer this route.')
    return cli / 'brain'


def _binary(m):
    path = Path(m['route']['executable'])
    require(path.is_absolute() and os.access(path, os.X_OK))
    path = path.resolve(strict=True)
    st = path.stat()
    require(stat.S_ISREG(st.st_mode) and st.st_uid in (0, os.getuid()) and not st.st_mode & 0o6022,
            'Restore an owner-controlled native agy executable.')
    return str(path), [st.st_dev, st.st_ino, st.st_size, st.st_ctime_ns]


def _digest(path):
    with Path(path).open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def _transcript(m, conversation):
    from .reconcile_records import record_uuid
    return Path(m['session_dir']) / record_uuid(conversation) / '.system_generated/logs/transcript.jsonl'


def _prompt(m):
    return ('MAVEN Fleet worker. Call mcp_maven_maven_context with '
            + json.dumps({'cwd': m['cwd'], 'view': 'receipt'}, ensure_ascii=False)
            + '. Then run maven-fleet hello --wait-ready --directory "$MAVEN_TEAM_DIRECTORY" here. '
              'Only after ready load context and follow "$MAVEN_TEAM_DIRECTORY/brief.md". '
              'Never replay prior actions; leave reconcile to the leader.')


def _argv(m):
    adapter = _adapter(m['home'])
    status = {'command': 'exec ' + shlex.join([*adapter, 'status']), 'type': 'command',
              'enabled': True, 'stack_with_default': True}
    settings = {**SETTINGS, 'trustedWorkspaces': [m['cwd']], 'statusLine': status}
    args = [m['worker_agy'], '--settings', json.dumps(settings), '--model', m['route']['model']]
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
    version = re.fullmatch(r'v?(\d+)\.(\d+)\.(\d+)', route['version'])
    require(version and tuple(map(int, version.groups())) >= (1, 5, 22), 'Fleet requires agy 1.5.22 or newer.')
    require(route['model'] and not route['model'].startswith('-') and route['model'].isprintable()
            and route['effort'] in (None, 'low', 'medium', 'high', 'xhigh', 'max'))
    require(os.access(_adapter(m['home'])[0], os.X_OK), 'Install the Fleet adapter in this MAVEN environment.')
    try:
        brain = _wiring(m)
    except FileNotFoundError:
        raise ValueError('Check the existing signed-in agy HOME and shared Fleet bridge before dispatch.') from None
    binary, pin = _binary(m)
    if resume:
        require(m['prior_launch']['launch_id'] != m['launch_id'] and m['worker_agy'] == binary and m['agy_binary'] == pin
                and m['session_dir'] == str(brain) and m['session_file'] == str(_transcript(m, m['conversation_id'])),
                'The retained native agy conversation or binary changed; do not resume.')
    else:
        require(not m.get('conversation_id') and not m.get('session_file'))
    herdr = {key: os.environ[key] for key in ('HC_SESSION', 'HC_SOCKET', 'XDG_RUNTIME_DIR') if os.environ.get(key)}
    m.update(worker_agy=binary, agy_binary=pin, session_dir=str(brain), agy_token=secrets.token_hex(32),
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
    """Probe only the original HOME and build, without ambient credentials or leader role."""
    require(_binary(m) == (m['worker_agy'], m['agy_binary'])
            and _digest(m['worker_agy']) == _receipt(m)['binary_sha256'])
    return {'HOME': m['agy_environment']['HOME'], 'PATH': m['agy_environment']['PATH'],
            'MAVEN_HOME': m['home'], 'MAVEN_ROLE': 'worker', 'LC_ALL': 'C'}


def verify_record(m):
    from .team_case import private_bytes
    proof = _receipt(m)
    require(proof.get('closed') is True and not proof.get('invalid'),
            'No clean stop from the original agy worker. Preserve this assignment for review.')
    root = proof['conversation_id']
    path = str(_transcript(m, root))
    checkpoint = private_bytes(_directory(m), 'agy-history.json', wire.LIMIT)
    require(proof['identity'] == m.get('native_identity', proof['identity'])
            and root == m.get('conversation_id', root) == wire.decode(checkpoint)['root']
            and path == m.get('session_file', path) and proof['history_sha256'] == hashlib.sha256(checkpoint).hexdigest(),
            'No matching final agy proof and history checkpoint; retain this worker for review.')
    return {'conversation_id': root, 'session_file': path}


def verify_uninvoked(m):
    """A stopped pre-MCP launch is not a completed session or evidence of a missing transcript."""
    from .team_case import private_bytes
    from .reconcile_records import record_uuid

    proof = _receipt(m)
    if 'uninvoked' not in proof:
        return None
    evidence = proof['uninvoked']
    root = proof['conversation_id']
    directory = _directory(m)
    require(not proof.get('invalid') and not proof.get('closed') and evidence['returncode'] == 0
            and evidence['mcp'] is False and evidence['invoked'] is False
            and 0 <= evidence['stopped'] - evidence['observed'] <= MAX_AGE
            and m['launch_argv'] == _argv(m)
            and not any(m.get(k) for k in ('ever_ready', 'start_acknowledged', 'prior_launch', 'resume_boundary',
                                          'native_identity', 'session_file', 'conversation_id'))
            and not any(os.path.lexists(directory/name) for name in ('hello.json', 'report.json')),
            'A never-started disposition requires a fresh, uninvoked original worker with no MCP or hello.')
    if root is None:
        require(evidence['status'] in ('idle', 'authenticating', 'initializing')
                and not any(os.path.lexists(directory/name) for name in ('agy-history.json', 'agy-history.jsonl')))
        return {'conversation_id': None, 'session_file': None}
    checkpoint = private_bytes(directory, 'agy-history.json', wire.LIMIT)
    head = wire.decode(checkpoint)
    require(evidence['status'] == 'idle' and record_uuid(root) == head['root'] and set(head['files']) == {root}
            and proof['history_sha256'] == hashlib.sha256(checkpoint).hexdigest())
    return {'conversation_id': root, 'session_file': str(_transcript(m, root))}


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
            and m['launch_argv'] == _argv(m) and str(_wiring(m)) == m['session_dir']
            and _binary(m) == (m['worker_agy'], m['agy_binary']))
    proof = _receipt(m)
    require(not proof.get('closed') and not proof.get('invalid') and 'uninvoked' not in proof)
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
            and current['session_file'] == str(transcript) and transcript.resolve(strict=True) == transcript)
    age = time.monotonic() - current['observed']
    require(age >= 0)
    if age > MAX_AGE:
        # Only the leader may observe an already acknowledged, quiet turn.
        # Startup and worker-originated operations still require fresh status.
        terminal = row.get('status') or {}
        require(not caller and m.get('start_acknowledged') is True and current['status'] == 'idle'
                and current['turn'] > 0 and not current['active_child']
                and terminal.get('state') in ('idle', 'done') and not terminal.get('kind'))
    st = transcript.stat()
    require(stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and st.st_nlink == 1 and not st.st_mode & 0o077
            and [st.st_dev, st.st_ino] == current['file_id'])
    native = proof['native']
    require(wire.native_process(native['pid'], pid, m['worker_agy']) == native['start'])
    if caller:
        require(not current['active_child'] and _caller_pid(native['pid']) and os.environ.get('HC_TERMINAL_ID') == m['terminal']
                and os.environ.get('MAVEN_ROLE') == 'worker' and os.environ.get('HOME') == m['agy_environment']['HOME']
                and os.environ.get('MAVEN_TEAM_DIRECTORY') == str(_directory(m))
                and all(os.environ.get(k) == v for k, v in m['agy_herdr'].items())
                and os.environ.get('MAVEN_AGY_LAUNCH') == m['launch_id'] and os.environ.get('MAVEN_AGY_TOKEN') == m['agy_token'])
    _verify_account(m, current['account_sha256'], current['plan_tier'])
    return {**identity, 'terminal': m['terminal'], 'session_file': str(transcript), 'observed_name': None,
            'conversation_id': conversation, 'status': current['status'], 'turn': current['turn'], 'foreground_pid': fg['pid']}


def _bridge(op):
    data = None
    if op != 'mcp':
        try:
            data = wire.decode(sys.stdin.buffer.read(wire.LIMIT + 1))
        except (ValueError, RecursionError):
            pass  # Forward an invalid callback, invalidating the whole generation.
    require(os.environ.get('MAVEN_ROLE') == 'worker')
    payload = {'payload': data, 'terminal': os.environ['HC_TERMINAL_ID'], 'directory': os.environ['MAVEN_TEAM_DIRECTORY'],
               'role': os.environ['MAVEN_ROLE'], 'home': os.environ['HOME'], 'installation': os.environ['MAVEN_HOME']}
    deadline = time.monotonic() + 6
    while True:
        result = wire.request(int(os.environ['MAVEN_AGY_SUPERVISOR']), os.environ['MAVEN_AGY_LAUNCH'],
                              os.environ['MAVEN_AGY_TOKEN'], op, payload)
        if op != 'PreInvocation' or result != {'waiting': True}:
            return result
        # The native MCP, hook and status processes can start in any order.
        if time.monotonic() >= deadline:
            return {'terminationBehavior': 'terminate', 'injectSteps': [{'errorMessage': {
                'userMessage': 'Fleet needs current native identity and worker MCP. Inspect this terminal.'}}]}
        time.sleep(0.2)


def main():
    op = sys.argv[1] if len(sys.argv) > 1 else ''
    if op == 'config':
        from .project import instance_home
        print(json.dumps(configuration(instance_home()), indent=2))
        return
    if op == 'run':
        from .fleet_agy_runtime_worker import run
        raise SystemExit(run(sys.argv[2:]))
    require(op in (*EVENTS, 'status', 'mcp'))
    # Shared native wiring also runs in personal sessions. Never expose a leader
    # server there, or let a partially configured worker bypass the proof path.
    if (op != 'status' and os.environ.get('MAVEN_ROLE') != 'worker'
            and not any(k in os.environ for k in ('MAVEN_AGY_LAUNCH', 'MAVEN_AGY_SUPERVISOR',
                                                  'MAVEN_AGY_TOKEN', 'MAVEN_TEAM_DIRECTORY'))):
        if op == 'mcp':
            from mcp.server import MCPServer
            MCPServer('MAVEN Fleet', log_level='WARNING').run(transport='stdio')
        else:
            print('{}')
        return
    try:
        result = _bridge(op)
    except (KeyError, ValueError, OSError, TypeError):
        if op == 'PreToolUse':
            result = {'decision': 'deny', 'reason': 'Fleet worker evidence unavailable.'}
        elif op == 'PreInvocation':
            result = {'terminationBehavior': 'terminate'}
        elif op == 'mcp':
            raise SystemExit('Unverified Fleet worker connection.') from None
        else:
            result = 'Fleet: hold' if op == 'status' else {}
    if op == 'mcp':
        from .mcp.server import main as serve
        os.environ.update(MAVEN_MCP_TEAM_DIRECTORY=os.environ['MAVEN_TEAM_DIRECTORY'],
                          MAVEN_MCP_TERMINAL_ID=os.environ['HC_TERMINAL_ID'])
        serve([])
    else:
        print(result if op == 'status' else json.dumps(result))


if __name__ == '__main__':
    main()

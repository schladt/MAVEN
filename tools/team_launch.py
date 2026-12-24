"""Interactive native workers in pinned Herdr terminals."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import select
import stat
import subprocess
import sys
import time

from . import fleet_plain, team_placement
from .team_case import (TeamInputError, assignment_path, bound_case, case_lock, init_case,
                        load_case, private_read, save_case)
from .team_policy import is_worker


def is_agy(m):
    return m.get('route', {}).get('harness') == 'agy'


def _caller_pid(pid):
    """HC_TERMINAL_ID is a locator. Bind the caller to its actual OS ancestry."""
    from .fleet_agy_runtime import parent
    current = os.getpid()
    while current > 1:
        if current == pid:
            return True
        current = parent(current)
    return False


def worker_path():
    """Keep explicit login choices, then fill customary install locations without running a login shell."""
    home = Path.home()
    brew = '/opt/homebrew/bin' if sys.platform == 'darwin' else '/home/linuxbrew/.linuxbrew/bin'
    usual = (str(Path(sys.executable).parent), str(home / '.local/bin'), str(home / '.bun/bin'),
             str(home / '.cargo/bin'), brew, '/usr/local/bin', '/usr/bin', '/bin', '/usr/sbin', '/sbin')
    dirs = {}
    for entry in (*os.environ.get('PATH', '').split(os.pathsep), *usual):
        if not os.path.isabs(entry) or os.pathsep in entry or '..' in Path(entry).parts:
            continue
        entry = os.path.normpath(entry)
        if entry in dirs:
            continue
        try:
            info = os.stat(entry)
        except OSError:
            continue
        else:
            if not stat.S_ISDIR(info.st_mode) or info.st_mode & stat.S_IWOTH:
                continue
        dirs[entry] = None
    return os.pathsep.join(dirs)


class CoreError(ValueError):
    def __init__(self, kind):
        self.kind = kind
        super().__init__('Herdr: ' + kind)


@contextmanager
def _core(expected=None):
    """Pin one protocol connection to the exact Herdr core."""
    env = {**os.environ, 'PATH': worker_path()}
    p = subprocess.Popen(['hc', 'connect'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, env=env)
    serial = 0
    def call(method, **params):
        nonlocal serial
        serial += 1
        p.stdin.write(json.dumps(dict(jsonrpc='2.0', id=serial, method=method, params=params)).encode() + b'\n')
        p.stdin.flush()
        if not select.select([p.stdout], [], [], 15)[0]:
            raise ValueError('Herdr observation timed out; inspect the original terminal')
        response = json.loads(p.stdout.readline(4 * 1024 * 1024))
        if not isinstance(response, dict) or response.get('id') != serial:
            raise ValueError('Unexpected Herdr response')
        if 'error' in response:
            raise CoreError(response['error'].get('data', {}).get('kind', 'unknown'))
        return response['result']
    try:
        hello = call('hello', generation=1)
        if (hello.get('generation') != 1 or not isinstance(hello.get('core'), dict)
                or not hello['core'].get('id') or expected and hello['core']['id'] != expected):
            raise ValueError('The selected Herdr core does not match the assignment machine')
        for field in ('features', 'methods'):
            values = hello.get(field)
            setattr(call, field, frozenset(values) if isinstance(values, list) and all(isinstance(v, str) for v in values) else frozenset())
        yield call
    finally:
        p.stdin.close()
        p.stdout.close()
        p.kill()
        p.wait()


def _directory(m):
    return assignment_path(m['cwd'], m['assignment_id'], m['session_id'])


def same_cwd(observed, expected):
    # OMP reports /tmp/... for the canonical /private/tmp/... on macOS.
    try:
        return (isinstance(observed, str) and Path(observed).is_absolute()
                and Path(observed).resolve(strict=True) == Path(expected))
    except (OSError, RuntimeError):
        return False


def _labels(m):
    labels = {'maven_session': m['session_id'], 'maven_assignment': m['assignment_id'], 'maven_project': m['project_id']}
    if m.get('launch_id'):
        labels['maven_launch'] = m['launch_id']
    return labels


def _match(row, m):
    if (not isinstance(row, dict) or not re.fullmatch(r't[0-9a-z]+', row.get('address', ''))
            or type(row.get('created_ms')) is not int or row.get('state') not in ('live', 'finished')
            or (row.get('cwd') != m['cwd'] and not same_cwd(row.get('cwd'), m['cwd'])) or row.get('name') != m['name']
            or row.get('argv') != m['launch_argv'] or not isinstance(row.get('labels'), dict)
            # Herdr views and other tools write display metadata (herdr.*, where).
            # All and only MAVEN's own identity claims must match this generation.
            or {k: v for k, v in row['labels'].items() if k.startswith('maven_')} != _labels(m)
            or m.get('terminal') and (m['terminal'], m.get('terminal_created_at')) != (row['address'], row['created_ms'])):
        raise ValueError('Herdr terminal identity changed; preserve it and inspect the original case')
    return row


def _observed(call, m):
    address = m.get('terminal')
    if not isinstance(address, str) or not re.fullmatch(r't[0-9a-z]+', address):
        raise ValueError('No exact local terminal receipt')
    try:
        return _match(call('terminal.get', terminal=address), m)
    except CoreError as e:
        if e.kind == 'not_found':
            return None
        raise


def _profile(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-z0-9][a-z0-9._-]{0,63}', value) or value.endswith('.'):
        raise ValueError('Select an exact OMP profile or default')
    return value


def _safe_dir(path):
    if path.resolve(strict=True) != path or not path.is_dir() or path.stat().st_uid != os.getuid():
        raise ValueError('Unexpected native session directory')
    return path


def _process_start(pid):
    if type(pid) is not int or pid <= 0:
        raise ValueError('Invalid native process identity')
    result = subprocess.run(['ps', '-o', 'lstart=', '-p', str(pid)], capture_output=True, text=True,
                            env={**os.environ, 'PATH': os.defpath, 'LC_ALL': 'C'}, timeout=3)
    if result.returncode == 1 and not result.stdout.strip():
        return None
    if result.returncode or not result.stdout.strip():
        raise ValueError('Unable to verify the native process start')
    return result.stdout.strip()


def _session_file(m):
    root = _directory(m) / 'sessions'
    if m.get('session_dir') != str(root):
        raise ValueError('Unbound session directory')
    paths = list(_safe_dir(root).glob('*_' + m['session_id'] + '.jsonl'))
    if len(paths) != 1:
        raise ValueError('No unique persisted OMP session file yet')
    path = paths[0]
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as f:
        s = os.fstat(f.fileno())
        if not stat.S_ISREG(s.st_mode) or s.st_uid != os.getuid() or s.st_nlink != 1 or s.st_mode & 0o077:
            raise ValueError('Session transcript is not a private regular file')
        header = json.loads(f.readline(65536))
        if header.get('type') == 'title':
            header = json.loads(f.readline(65536))
        if header.get('type') != 'session' or header.get('id') != m['session_id'] or not same_cwd(header.get('cwd'), m['cwd']):
            raise ValueError('Session header does not match the case')
    return str(path)


def plain_observation(manifest, row, *, caller=False):
    """Verify the exact plain native root; this does not authorize terminal input."""
    return fleet_plain.observe(manifest, row, caller=caller)


def _environment(m):
    # Explicit profile selectors take precedence even when the core/leader uses another profile.
    profile = _profile(m['profile'])
    home = Path.home().resolve(strict=True)
    config = os.environ.get('PI_CONFIG_DIR') or '.omp'
    agent = os.environ.get('PI_CODING_AGENT_DIR') or str(home / config / 'agent')
    env = dict(HOME=str(home), PI_CONFIG_DIR=config, PI_CODING_AGENT_DIR=agent,
               OMP_PROFILE='' if profile == 'default' else profile, PI_PROFILE='' if profile == 'default' else profile)
    for key in ('XDG_CONFIG_HOME', 'XDG_CACHE_HOME', 'XDG_STATE_HOME', 'XDG_DATA_HOME', 'XDG_RUNTIME_DIR'):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


def _record_terminal(directory, m, row):
    with case_lock(directory):
        current = load_case(directory)
        if current.get('launch_id') != m.get('launch_id') or current['session_id'] != m['session_id']:
            raise TeamInputError('Launch generation changed; inspect the original assignment.')
        _match(row, current)
        if current['state'] == 'launching':
            current.update(terminal=row['address'], terminal_created_at=row['created_ms'], state='launched')
            save_case(directory, current)
        return current


def _run_worker(call, directory, m, path):
    env = fleet_plain.environment(m, path)
    parent = (m.get('placement') or {}).get('leader')
    if parent:
        owner = _launch_leader(call, m)
        if not owner or (owner['terminal'], owner['created_ms']) != (parent['terminal'], parent['created_ms']):
            raise TeamInputError('The original leader terminal changed. Do not repeat the launch.')
    row = call('terminal.run', argv=m['launch_argv'], name=m['name'], cwd=m['cwd'],
               labels=_labels(m), env=env, outlive_parent=True, no_notify=True,
               **({'parent': parent['terminal']} if parent else {}))
    return _record_terminal(directory, m, row)


def _result(directory, m):
    return {k: m.get(k) for k in ('project_id', 'assignment_id', 'session_id', 'cwd', 'machine', 'profile',
                                  'name', 'state', 'terminal', 'terminal_created_at', 'session_file',
                                  'launch_id')} | {
        'directory': str(directory), 'placement': m.get('placement_receipt'),
        'harness': m['route']['harness'], 'start_acknowledged': m.get('start_acknowledged', False),
        'plain_worker': True, 'worker_permissions': m['worker_permissions'], 'native_identity': m.get('native_identity'),
        'terminal_state': None, 'terminal_status': None, 'terminal_turn': None}


def _hold(directory, m, reason):
    if m['state'] == 'prepared':
        action = 'No terminal launch was requested; inspect the preparation error and original queue entry.'
    elif m['state'] == 'launching':
        action = 'Inspect the original case and use status to recover its labelled terminal. Do not replay the launch.'
    elif m['state'] in ('launched', 'ready'):
        action = ('Inspect this exact terminal; do not relaunch or repeat work. If exited, inspect close-out evidence. '
                  'If still starting, resolve any startup dialog there; use maven-fleet status on this directory.')
    else:
        action = 'Inspect the retained assignment or close-out receipt; do not start another session for this assignment.'
    return _result(directory, m) | {'status': 'hold', 'expected_name': m['name'], 'reason': str(reason),
                                   'next_action': action}


def _launch_leader(call, m):
    from .fleet_dispatch import assignment_leader
    from .fleet_presence import endpoint

    machine, project = m['machine'], m['project_id']
    original = assignment_leader(machine, project, m['assignment_id'])
    leader = endpoint(call, machine, os.environ.get('HC_TERMINAL_ID'), caller=True)
    if (is_worker() or not leader or (leader['session_id'], leader['generation']) != original
            or leader['project_id'] != project or leader['cwd'] != m['cwd'] or leader['profile'] != m['profile']
            or leader['binding'] != m['binding']):
        raise TeamInputError('Use the registered leader in the original workspace and profile.')
    return leader


def _plain_status(directory, m, row):
    from .team_exit import active_holds

    observed = fleet_plain.activity(row)
    if row is None:
        return _hold(directory, m, 'The exact native worker terminal is absent. Do not replay the launch.') | observed
    if row['state'] == 'finished':
        return _result(directory, m) | observed | {
            'status': 'finished', 'next_action': 'Inspect the original output; use maven-fleet close for this directory.'}

    def hold(reason, **extra):
        return _hold(directory, m, reason) | observed | extra

    try:
        observation = plain_observation(m, row)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        if not m.get('native_identity') and not observed['terminal_status']:
            return hold(exc, waiting_for='native_start')
        return hold(exc)
    identity = {k: observation[k] for k in ('pid', 'start', 'instance')}
    started = fleet_plain.started(observation) and not (row.get('status') or {}).get('kind')
    if m.get('native_identity') is None or started and not m.get('start_acknowledged'):
        with case_lock(directory), bound_case(directory) as current:
            _match(row, current)
            if current['state'] not in ('launched', 'ready'):
                return _hold(directory, current, 'Launch changed during observation.') | observed
            if current.get('native_identity', identity) != identity:
                return _hold(directory, current, 'Native process pin changed during observation.') | observed
            current['native_identity'] = identity
            if started and not current.get('start_acknowledged'):
                current.update(state='ready', start_acknowledged=True, ever_ready=True)
                if not is_agy(current):
                    try:
                        current['session_file'] = _session_file(current)
                    except (ValueError, OSError):
                        pass  # The exact native status, not a conversation file, proves this turn.
            save_case(directory, current)
            m = current
    with case_lock(directory.parent):
        holds = active_holds(directory)
    if holds:
        return hold('This native worker has an active hold. Inspect the original terminal without input.')
    if observation['status'] in ('blocked', 'error') or (row.get('status') or {}).get('kind'):
        return hold('Native worker needs attention. Review the original terminal without resending the brief.')
    if not m.get('start_acknowledged'):
        return hold('Waiting for the first observed native turn. Do not resend the brief.', waiting_for='native_start')
    return _result(directory, m) | observed | {'status': 'ready', 'role': 'worker'}


def _status(directory, m, call):
    """One observed transition. Never hold the worker's case lock over a core call."""
    if m.get('terminal'):
        from .team_close import read_disposition
        if closed := read_disposition(m):
            return _result(directory, m) | closed | {'terminal_state': 'finished'}
    if m['state'] == 'launching' and not m.get('terminal'):
        listing = call('terminal.list', all=True, labels=_labels(m))
        rows = [row for row in listing['terminals'] if '/' not in row['address']]
        if len(rows) != 1:
            return _hold(directory, m, 'Launch outcome unknown: no unique terminal receipt. Never replay terminal.run.')
        m = _record_terminal(directory, m, rows[0])
    if m['state'] not in ('launched', 'ready'):
        return _hold(directory, m, 'Assignment is not in a launchable or active state')
    row = _observed(call, m)
    activity = fleet_plain.activity(row)
    if not row or row['state'] != 'live':
        return _plain_status(directory, m, row)
    if m.get('placement') and not m.get('placement_receipt'):
        try:
            _launch_leader(call, m)
            receipt = team_placement.place(call, m)
        except (ValueError, OSError) as exc:
            return _hold(directory, m, f'Herdr pane placement: {exc}') | {
                'next_action': 'Restore the original project layout on this core and rerun maven-fleet status '
                               'for this directory. Keep the existing terminal; do not spawn a replacement.'} | activity
        with case_lock(directory):
            current = load_case(directory)
            _match(row, current)
            if current['state'] not in ('launched', 'ready') or current['placement'] != m['placement']:
                return _hold(directory, current, 'Worker placement changed during startup.')
            if current.get('placement_receipt', receipt) != receipt:
                return _hold(directory, current, 'Conflicting worker placement receipts.')
            current['placement_receipt'] = receipt
            save_case(directory, current)
            m = current
    return _plain_status(directory, m, row)


def _deadline(args, default):
    seconds = getattr(args, 'wait_seconds', default)
    if type(seconds) is not int or not 0 <= seconds <= 300:
        raise TeamInputError('Use an integer --wait-seconds between 0 and 300.')
    return time.monotonic() + seconds


def _drive(directory, m, deadline):
    """Wait only on the original assignment. A timeout or restart never reissues terminal.run."""
    generation = m.get('launch_id')
    while True:
        try:
            with _core(m['machine']) as call:
                result = _status(directory, m, call)
            waiting = result.get('waiting_for')
            if not waiting or result.get('terminal_status') in ('blocked', 'error'):
                return result
            # Check the small local records between observations, not a fresh
            # network connection or transcript scan on each wait tick.
            refresh = time.monotonic() + 3
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return result
                time.sleep(min(remaining, 0.2))
                seen = private_read(directory, 'manifest.json')
                if seen.get('launch_id') != generation or seen.get('session_id') != m['session_id']:
                    return _hold(directory, m, 'Original launch was superseded. Inspect the current assignment.')
                if time.monotonic() >= refresh or seen['state'] != result['state'] or seen.get('start_acknowledged'):
                    break
            m = load_case(directory)
            if m.get('launch_id') != generation:
                return _hold(directory, m, 'Launch changed during the wait. Inspect its original receipt.')
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            return _hold(directory, m, exc)


def status(args):
    directory = Path(args.directory)
    return _drive(directory, load_case(directory), _deadline(args, 0))


def spawn(args):
    _profile(args.profile)
    intent = dict(machine=args.machine, project_id=args.project, assignment_id=args.assignment,
                  profile=args.profile, cwd=args.cwd, binding=args.binding)
    with _core(args.machine) as call:
        seat = _launch_leader(call, intent)
        directory, m = init_case(Path(args.cwd), args.project, args.assignment, args.machine, args.nickname,
                                 args.profile, brief=args.brief, route=args.route, worker_permissions=args.worker_permissions)
        if m['state'] == 'prepared':
            try:
                target = team_placement.plan(call, seat)
                path = worker_path()
                with case_lock(directory), bound_case(directory, active=True) as current:
                    launch = current['state'] == 'prepared'
                    if launch:
                        current['placement'] = target
                        fleet_plain.prepare(directory, current)
                    m = current
                if launch:
                    m = _run_worker(call, directory, m, path)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                if m['state'] != 'launching':
                    return _hold(directory, m, exc)
                # Recover a lost run reply on a fresh connection by its durable labels.
                m = load_case(directory)
    return _drive(directory, m, time.monotonic())


def register(subparsers):
    query = subparsers.add_parser('status', help='Observe the original worker and recover its launch receipt')
    query.add_argument('--directory', required=True)
    query.add_argument('--wait-seconds', type=int, default=0, help='Wait 0–300 seconds for startup')
    query.set_defaults(run=status)

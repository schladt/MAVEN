"""Explicit local Herdr/OMP launches. A launch request, title or PID alone is not a hello."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import stat
import subprocess
import sys
import time
from uuid import uuid4

from . import fleet_plain, team_placement
from .address_names import occupied_workers
from .project import instance_home
from .coordination import CoordinationBusy
from .reconcile_records import record_uuid
from .team_case import (TeamInputError, _regular, assignment_path, bound_case, case_lock, init_case,
                        load_case, private_bytes, private_read, save_case)
from .team_policy import is_worker

REQUIRED_CLIS = ('hc', 'herdr-app', 'omp', 'maven-fleet')
_LEGACY_CLIS = ('hc', 'herdr-app', 'omp', 'maven-team')


def staged_clis(names, *, agy=False):
    if (not isinstance(names, list) or len(names) > 64
            or not all(isinstance(n, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._+-]{0,254}', n) for n in names)
            or len(set(names)) != len(names)):
        raise TeamInputError('required_clis must list unique literal executable basenames, not paths or commands.')
    defaults = ('hc', 'herdr-app', 'agy', 'maven-fleet') if agy else REQUIRED_CLIS
    commands = [*defaults, *(n for n in names if n not in defaults)]
    if len(commands) > 64:
        raise TeamInputError('List at most 64 required CLIs including the defaults.')
    return commands


def is_agy(m):
    return m.get('route', {}).get('harness') == 'agy'


def required_clis(m, *, fleet=False):
    """Old task claims hash the original list. Translate only the next launch, not its evidence."""
    if 'required_clis' not in m:
        return list(REQUIRED_CLIS if fleet or m.get('fleet_launch') else _LEGACY_CLIS)
    commands = m['required_clis']
    if is_agy(m):
        if staged_clis(commands, agy=True) != commands:
            raise TeamInputError('Restore the required native Antigravity worker executables.')
        return commands
    if isinstance(commands, list) and commands[:len(_LEGACY_CLIS)] == list(_LEGACY_CLIS):
        extra = commands[len(_LEGACY_CLIS):]
        if len(commands) > 64 or any(c in _LEGACY_CLIS for c in extra):
            raise TeamInputError('Restore the original staged CLI requirements, including the defaults.')
        current = staged_clis(extra)
        return current if fleet or m.get('fleet_launch') else commands
    if staged_clis(commands) != commands:
        raise TeamInputError('Restore the original staged CLI requirements, including the defaults.')
    return commands


def worker_path():
    """Keep explicit login choices, then fill customary install locations without running a login shell."""
    home = Path.home()
    brew = '/opt/homebrew/bin' if sys.platform == 'darwin' else '/home/linuxbrew/.linuxbrew/bin'
    usual = (str(instance_home() / 'venv/bin'), str(home / '.local/bin'), str(home / '.bun/bin'),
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
    """One protocol connection. A terminal address is never reused *on that core*;
    do not reconnect between the identity check and terminal.rm.
    """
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


def observe_terminal_row(manifest):
    """Return the exact pinned Herdr row, or None if that address is absent."""
    with _core(manifest['machine']) as call:
        return _observed(call, manifest)


def observe_terminal(manifest):
    row = observe_terminal_row(manifest)
    return row['state'] if row else 'absent'


def _predecessor(m):
    previous = m.get('prior_launch')
    if not previous:
        return None
    return {**m, **{key:previous[key] for key in ('terminal', 'terminal_created_at', 'launch_argv', 'launch_id')}}


def all_terminals_absent(m):
    prior = _predecessor(m)
    return observe_terminal(m) == 'absent' and (not prior or observe_terminal(prior) == 'absent')


def _remove_finished(call, m):
    row = _observed(call, m)
    if row is None:
        return
    if row['state'] != 'finished':
        raise ValueError('Worker has not exited; no terminal was removed')
    call('terminal.rm', terminal=row['address'])
    if _observed(call, m) is not None:
        raise ValueError('Terminal removal is not confirmed; inspect without replay')


def remove_terminal(manifest):
    with _core(manifest['machine']) as call:
        prior = _predecessor(manifest)
        if prior:
            current = _observed(call, manifest)
            if current and current['state'] != 'finished':
                raise ValueError('Current worker has not exited; no predecessor was removed')
            _remove_finished(call, prior)
        _remove_finished(call, manifest)


def _profile(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-z0-9][a-z0-9._-]{0,63}', value) or value.endswith('.'):
        raise ValueError('Select an exact OMP profile or default')
    return value


def _safe_dir(path):
    if path.resolve(strict=True) != path or not path.is_dir() or path.stat().st_uid != os.getuid():
        raise ValueError('Unexpected collective or session directory')
    return path


def _record(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as f:
        s = os.fstat(f.fileno())
        if not stat.S_ISREG(s.st_mode) or s.st_uid != os.getuid() or s.st_size > 65536:
            raise ValueError('Invalid collective record')
        value = json.loads(f.read(65537))
        if not isinstance(value, dict):
            raise ValueError('Unknown collective record format')
        return value


def _process_start(pid):
    if type(pid) is not int or pid <= 0:
        raise ValueError('Invalid collective process identity')
    result = subprocess.run(['ps', '-o', 'lstart=', '-p', str(pid)], capture_output=True, text=True,
                            env={**os.environ, 'PATH': os.defpath, 'LC_ALL': 'C'}, timeout=3)
    if result.returncode == 1 and not result.stdout.strip():
        return None
    if result.returncode or not result.stdout.strip():
        raise ValueError('Unable to verify the collective process start')
    return result.stdout.strip()


def _occupied(home, slug, nick):
    root = home / '.agent-collective'
    held = set()
    if not os.path.lexists(root):
        return held
    for profile in _safe_dir(root).iterdir():
        names = profile / 'names'
        if not os.path.lexists(names):
            continue
        for path in _safe_dir(names).iterdir():
            number = occupied_workers(slug, nick, [path.name])
            if not number:
                continue
            claim = _record(path)
            if time.time() - path.stat().st_mtime < 7 * 86400:
                held.update(number)
            elif not claim.get('left'):
                start = _process_start(claim.get('pid'))
                if start and (not claim.get('start') or start == claim['start']):
                    held.update(number)
    return held


class CollectiveError(ValueError):
    """Only verified grants and fixed observation failures cross the worker CLI boundary."""
    def __init__(self, code, reason, observed_name=None):
        super().__init__(reason)
        self.code = code
        self.observed_name = observed_name

    def diagnostic(self, directory, m):
        name, terminal, profile = m['name'], m['terminal'], m['profile']
        if self.code == 'collective_identity_conflict':
            action = 'Inspect the selected profile, original session and terminal; do not rename or use the conflicting peer.'
        elif self.code == 'collective_grant_mismatch':
            action = (f'In that worker’s OMP, submit /callsign {name} and check the granted name. If it is suffixed, '
                      'resolve the collision with the owner; do not displace another session or edit claim files.')
        else:
            action = (f'Check leader status again after OMP startup. If still unregistered, use the registered OMP '
                      f'command /callsign {name} in that worker. If peers says the node is not running, /collective '
                      'also starts it. If startup reports “could not start”, resolve that warning. If neither slash '
                      'command is available, check agent-collective in this profile and retain the case: '
                      '/reload-plugins does not load missing extension hooks into the running worker.')
        return {'error': self.code, 'reason': str(self), 'expected_name': name, 'observed_name': self.observed_name,
                'terminal': terminal, 'profile': profile, 'next_action':
                f'Keep terminal {terminal} (profile {profile}); do not spawn another worker. {action} '
                f'Once the exact grant is current, in the original worker bash tool run mcp__maven_context '
                f'{shlex.quote(m["cwd"])} --view receipt, then maven-fleet hello --wait-ready --directory '
                f'{shlex.quote(str(directory))}. Leader: maven-fleet status --directory {shlex.quote(str(directory))}.'}


def _peer(m, terminal_pid):
    # Presence files may survive a crash. Start with the exact live root process from
    # Herdr, not a name lookup or even a prior presence file with the same session ID.
    if type(terminal_pid) != int or terminal_pid <= 0:
        raise ValueError('No live root process bound to the Herdr terminal')
    try:
        scope = _safe_dir(Path(m['omp_environment']['HOME']) / '.agent-collective' / _profile(m['profile']))
        row = _record(scope / f'{terminal_pid}.json')
    except FileNotFoundError:
        raise CollectiveError('collective_presence_missing',
                              'Live terminal, but no collective presence for its process in the assigned profile.') from None
    name = row.get('callsign')
    where = row.get('where')
    herdr = where.get('herdr') if isinstance(where, dict) else None
    # The extension caps requested names at 24, then may append a numeric collision suffix.
    if (not isinstance(name, str) or len(name) > 255
            or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,23}(?:-[0-9]{3,})?', name)
            or row.get('sessionId') != m['session_id'] or row.get('v') != 2 or row.get('via') != 'omp'
            or row.get('pid') != terminal_pid or not same_cwd(row.get('cwd'), m['cwd'])
            or not isinstance(herdr, dict) or herdr.get('terminal') != m['terminal']):
        raise CollectiveError('collective_identity_conflict', 'Collective presence does not identify this OMP session and terminal.')
    try:
        claim = _record(_safe_dir(scope / 'names') / name)
    except FileNotFoundError:
        raise CollectiveError('collective_claim_inactive', 'Collective presence exists, but its name claim is missing.') from None
    if (claim.get('left') or claim.get('via') != 'omp' or claim.get('sessionId') != m['session_id']
            or not same_cwd(claim.get('cwd'), m['cwd']) or claim.get('pid') != terminal_pid
            or claim.get('start') and _process_start(terminal_pid) != claim['start']):
        raise CollectiveError('collective_claim_inactive', 'No current collective claim bound to this worker process.')
    return name


def _worker_grant(m, pid):
    name = _peer(m, pid)
    if name != m['name']:
        raise CollectiveError('collective_grant_mismatch', f'Collective granted {name!r}, not the expected address.', name)
    return name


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


def _live_identity(m, row, *, caller=False):
    """Bind this terminal generation to the active native session, not a persisted header alone."""
    if m.get('plain_worker') is True:
        return plain_observation(m, row, caller=caller)

    from .fleet_identity import observe
    from .team_revival import _caller_pid

    if not row or row['state'] != 'live':
        raise ValueError('No verified live worker terminal')
    route = m.get('route')
    if route:
        from . import fleet_catalog
        if is_agy(m):
            from . import fleet_agy
            live = fleet_agy.live(m, row, caller=caller)
            if (m.get('native_identity') and m['native_identity'] != {k:live[k] for k in ('pid', 'start', 'instance')}
                    or m.get('conversation_id', live['conversation_id']) != live['conversation_id']
                    or m.get('session_file', live['session_file']) != live['session_file']):
                raise TeamInputError('Native Antigravity worker changed. Preserve this launch for inspection.')
            return live
    pid = row.get('pid')
    start = _process_start(pid)
    if not start or caller and not _caller_pid(pid):
        raise ValueError('Cannot verify the exact worker process generation and caller.')
    path = _session_file(m)
    proof = observe(pid, home=Path(m['omp_environment']['HOME']))
    identity = {'pid': pid, 'start': start}
    if proof is not None:
        if (proof.get('pid') != pid or proof.get('session_id') != m['session_id']
                or proof.get('terminal') != m['terminal'] or proof.get('profile') != m['profile']
                or proof.get('role') != 'worker' or not same_cwd(proof.get('cwd'), m['cwd'])
                or not same_cwd(proof.get('session_file'), path)):
            raise ValueError('Live OMP session does not match the assigned worker. Keep the original evidence.')
        identity['instance'] = record_uuid(proof.get('instance'))
        if route:
            fleet_catalog.verify_omp_identity(Path(m['home']), m, proof.get('account_sha256'))
            model = proof.get('model')
            if (not isinstance(model, dict) or model.get('provider') != route['provider']
                    or f"{model.get('provider')}/{model.get('id')}" != route['model']
                    or 'effort' not in model or model['effort'] != route['effort']):
                raise TeamInputError('The running omp model or effort differs from the selected worker route. Hold this launch.')
    elif route or m.get('fleet_launch') or m.get('native_identity'):
        raise ValueError('Live OMP session proof unavailable. Check the fleet extension in the original worker.')
    if m.get('native_identity', identity) != identity:
        raise ValueError('Worker process or OMP incarnation changed. Do not adopt the replacement.')
    try:
        name = _worker_grant(m, pid)
    except CollectiveError as exc:
        if proof is None or exc.code not in ('collective_presence_missing', 'collective_claim_inactive'):
            raise
        name = None
    return {**identity, 'terminal': m['terminal'], 'observed_name': name, 'session_file': path}


def plain_observation(manifest, row, *, caller=False):
    """Verify the exact plain native root; this does not authorize terminal input."""
    return fleet_plain.observe(manifest, row, caller=caller)


def worker_observation(manifest):
    with _core(manifest['machine']) as call:
        return _live_identity(manifest, _observed(call, manifest), caller=True)


def lease_environment(manifest):
    return {**os.environ, **manifest['omp_environment'], 'PATH': worker_path()}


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


def _prepare(directory, m, path):
    if m.get('plain_worker') is True:
        return fleet_plain.prepare(directory, m)
    if is_agy(m):
        from . import fleet_agy
        m['launch_id'] = str(uuid4())
        return fleet_agy.prepare(directory, m, path)
    if m.get('route'):
        omp = m['route']['executable']
        if not os.access(omp, os.X_OK):
            raise TeamInputError('Restore the selected omp executable before launching.')
    else:
        omp = shutil.which('omp', path=path)
    if not omp or not Path(omp).is_absolute():
        raise ValueError('No absolute OMP executable on PATH')
    sessions = directory / 'sessions'
    sessions.mkdir(mode=0o700, exist_ok=True)
    if _safe_dir(sessions).stat().st_mode & 0o077 or any(sessions.iterdir()):
        raise ValueError('Prepared session directory is not private and empty')
    m.update(omp_environment=_environment(m), worker_omp=omp, session_dir=str(sessions))
    _launch_intent(directory, m, ['--session-id', m['session_id']])


def _launch_intent(directory, m, selector):
    argv = ['/bin/sh', '-c', 'umask 077; exec "$@"', 'maven-worker', m['worker_omp'],
            '--session-dir', m['session_dir'], *selector, '--no-title']
    if 'route' in m:
        route = m['route']
        argv.extend(['--model', route['model']])
        if route['effort'] is not None:
            argv.extend(['--thinking', route['effort']])
    prompt = ('Use this omp worker terminal’s bash tool for maven-fleet, not an eval kernel or another shell. '
              f'In this worker connection call maven_context with exact cwd {m["cwd"]} and view="receipt" '
              f'(through bash, run exactly: mcp__maven_context {shlex.quote(m["cwd"])} --view receipt). '
              f'Then run maven-fleet hello --wait-ready --directory {shlex.quote(str(directory))}. '
              'Only when it returns ready, load normal context and carry out the staged brief. '
              'On awaiting_leader repeat only the same hello wait once. Otherwise follow next_action; '
              'never start on a timeout or repeat prior work. Owner approvals and grants still apply. '
              'Save local project results normally; leave database reconcile to the leader. '
              f'Your brief is {directory / "brief.md"}. End your turn with a plain-language summary of results, '
              'output paths, checks and anything still pending. Leave this terminal open for the leader.')
    if m.get('prior_launch'):
        prompt += ' This is a resumed session: obtain a new worker context result; do not replay earlier actions.'
    # OMP submits positionals in order after interactive startup; these must be separate messages.
    # A loaded extension handles /callsign before the brief. Only its observed claim proves the grant.
    m.update(launch_argv=[*argv, '--', '/callsign ' + m['name'], prompt], state='launching',
             fleet_launch=True, start_acknowledged=False)
    m.pop('native_identity', None)
    save_case(directory, m)  # durable BEFORE terminal.run, including its ambiguous-failure window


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
    if m.get('plain_worker') is True:
        env = fleet_plain.environment(m, path)
    elif is_agy(m):
        from . import fleet_agy
        env = fleet_agy.environment(directory, m, path)
    else:
        herdr = {key: os.environ[key] for key in ('HC_SOCKET', 'HC_SESSION') if os.environ.get(key)}
        env = {**m['omp_environment'], **herdr, 'PATH': path, 'MAVEN_ROLE': 'worker', 'MAVEN_HOME': m['home'],
               'MAVEN_TEAM_DIRECTORY': str(directory), 'MAVEN_PROPOSAL_DIR': str(directory)}
    parent = (m.get('placement') or {}).get('leader') if m.get('plain_worker') else None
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
                                  'observed_name', 'launch_id')} | {
        'directory': str(directory), 'placement': m.get('placement_receipt'),
        'harness': m.get('route', {}).get('harness', 'omp'),
        'start_acknowledged': m.get('start_acknowledged') is True} | (
        {'plain_worker': True, 'worker_permissions': m['worker_permissions'], 'native_identity': m.get('native_identity'),
         'terminal_state': None, 'terminal_status': None, 'terminal_turn': None}
        if m.get('plain_worker') is True else {})


def _hold(directory, m, reason):
    if m['state'] == 'prepared':
        action = 'No terminal launch was requested; resolve the preparation error and use spawn with the original inputs.'
    elif m['state'] == 'launching':
        action = 'Inspect the original case and use status to recover its labelled terminal. Do not replay the launch.'
    elif m['state'] in ('launched', 'ready'):
        action = ('Inspect this exact terminal; do not relaunch or repeat work. If exited, inspect close-out evidence. '
                  'If still starting, resolve any startup dialog there; use maven-fleet status on this directory.')
    else:
        action = 'Inspect the retained assignment or close-out receipt; do not start another session for this assignment.'
    return _result(directory, m) | {'status': 'hold', 'expected_name': m['name'], 'reason': str(reason),
                                   'next_action': action} | (
        reason.diagnostic(directory, m) if isinstance(reason, CollectiveError) else {})


def _launch_leader(call, m, *, spawning=False, managed=False):
    """A selected worker stays with its original seat, including across a leader restart."""
    from .fleet_dispatch import assignment_leader
    from .fleet_presence import endpoint, registered_seat

    machine, project = m['machine'], m['project_id']
    seat = registered_seat(m['home'], machine, project)
    staged = m.get('revival_scope', {}).get('leader')
    original = (assignment_leader(machine, project, m['assignment_id'])
                if seat or os.path.lexists(Path(m['home']) / 'runtime/addressing.sqlite3') else None)
    if spawning and not managed and original is not None:
        raise TeamInputError('This task belongs to the Fleet queue. Use the original picker or recover, not spawn.')
    if not seat and not (managed or original or m.get('route') or staged or os.environ.get('MAVEN_FLEET_INSTANCE')):
        return None  # A manual, unclaimed project does not acquire a leader seat.
    if (is_worker() or os.environ.get('MAVEN_TEAM_DIRECTORY') or os.environ.get('MAVEN_MCP_TEAM_DIRECTORY')
            or not seat or (managed or m.get('route')) and not original
            or original and original != seat
            or staged and (staged['session_id'], staged.get('generation', 0)) != seat):
        raise TeamInputError('Use the original registered leader and seat generation. Do not start a replacement worker.')
    leader = endpoint(call, machine, os.environ.get('HC_TERMINAL_ID'), caller=True)
    if spawning and not managed and leader and leader.get('harness') == 'agy':
        raise TeamInputError('Stage and approve a native AGY leader plan, then dispatch it; do not use legacy spawn.')
    if (not leader or (leader['session_id'], leader['generation']) != seat or leader['project_id'] != project
            or leader['cwd'] != m['cwd'] or original and leader['profile'] != m['profile']
            or not original and staged and leader['profile'] != staged['profile']):
        raise TeamInputError('Use the registered leader in the exact project root and original profile.')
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
    return _result(directory, m) | observed | {'status': 'ready', 'role': 'worker', 'collective_available': False}


def _status(directory, m, call):
    """One observed transition. Never hold the worker's case lock over a core call."""
    plain = m.get('plain_worker') is True
    if plain and m.get('terminal'):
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
        if plain:
            return _plain_status(directory, m, row)
        return _hold(directory, m, 'Worker terminal absent or exited; inspect the original worker') | activity
    terminal_status = activity['terminal_status']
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
    if plain:
        return _plain_status(directory, m, row)

    from .team_work import path_blocked, validate_hello, verify_context

    # Pair the hello with its committed native pin, even if publication raced
    # placement or the leading terminal observation.
    with case_lock(directory):
        m = load_case(directory)
        _match(row, m)
        if m['state'] not in ('launched', 'ready'):
            return _hold(directory, m, 'Launch changed before release.')
        if blocked := path_blocked(m):
            return _hold(directory, m, 'Required executables are missing from the worker shell.') | blocked
        try:
            hello = private_read(directory, 'hello.json')
        except FileNotFoundError:
            hello = None
    prior = m.get('prior_launch')
    if hello is None or prior and hello == prior['hello']:
        return _hold(directory, m, 'Waiting for the current worker hello.') | activity | {'waiting_for': 'hello'}
    try:
        observation = _live_identity(m, row)
        session = observation['session_file']
        if is_agy(m):
            terminal_status = observation['status']
            if terminal_status not in ('working', 'idle'):
                raise TeamInputError('Native Antigravity approval, error or unknown status. Inspect the original worker before release.')
            if observation['conversation_id'] != m.get('conversation_id'):
                raise TeamInputError('The native Antigravity conversation changed. Preserve the existing worker.')
        validate_hello(hello, m)
        if (hello['session_file'] != session or m.get('fleet_launch') and
                m.get('native_identity') != {k: observation[k] for k in ('pid', 'start', 'instance')}):
            raise ValueError('The worker hello does not identify this live OMP generation.')
        verify_context(m, session, hello['context_call_id'])
        if hashlib.sha256(private_bytes(directory, 'brief.md', 65536)).hexdigest() != m['brief_sha256']:
            raise TeamInputError('Staged brief differs from the worker hello; preserve both and resolve the scope')
        if m['state'] == 'launched':
            if is_worker() or os.environ.get('HC_TERMINAL_ID') == m['terminal']:
                raise TeamInputError('Only the leader can release this worker.')
            _launch_leader(call, m)
            if prior and not prior['retired']:
                _remove_finished(call, _predecessor(m))
            with case_lock(directory), bound_case(directory, active=True) as current:
                if current != m or private_read(directory, 'hello.json') != hello:
                    return _hold(directory, current, 'Startup evidence changed. Check this exact launch again.')
                if prior and not prior['retired']:
                    from .address_local import worker_state
                    worker_state(m['home'], m['machine'], m['project_id'], m['assignment_id'], m['session_id'], 'active')
                    prior['retired'] = True
                m.update(state='ready', ever_ready=True, observed_name=hello['observed_name'], session_file=session)
                save_case(directory, m)
        elif m.get('session_file') != session or m.get('observed_name') != hello['observed_name']:
            raise TeamInputError('Saved release disagrees with the current hello; retain this assignment for review.')
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        return _hold(directory, m, exc) | activity | {'terminal_status': terminal_status}
    if m.get('fleet_launch') and m.get('start_acknowledged') is not True:
        return _hold(directory, m, 'Leader released this launch; waiting for the worker to acknowledge it.') | activity | {
            'waiting_for': 'start_acknowledgement', 'terminal_status': terminal_status,
            'next_action': 'Keep this worker. If its hello wait expired, repeat only hello --wait-ready in that worker; '
                           'never repeat the work or dispatch another worker.'}
    return _result(directory, m) | activity | {'status': 'ready', 'role': 'worker', 'terminal_status': terminal_status,
                                   'collective_available': observation['observed_name'] is not None}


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
                if (time.monotonic() >= refresh or seen.get('worker_path_blocked')
                        or seen['state'] != result['state'] or seen.get('start_acknowledged')):
                    break
                if waiting == 'hello' and (directory / 'hello.json').exists():
                    if not seen.get('prior_launch') or private_read(directory, 'hello.json') != seen['prior_launch']['hello']:
                        break
            m = load_case(directory)
            if m.get('launch_id') != generation:
                return _hold(directory, m, 'Launch changed during the wait. Inspect its original receipt.')
        except (OSError, ValueError, CoordinationBusy, subprocess.SubprocessError) as exc:
            return _hold(directory, m, exc)


def status(args):
    directory = Path(args.directory)
    return _drive(directory, load_case(directory), _deadline(args, 0))


def spawn(args):
    deadline = _deadline(args, 90)
    _profile(args.profile)
    managed = getattr(args, 'managed', False)
    plain = getattr(args, 'plain_worker', False)
    if plain and not managed:
        raise TeamInputError('Start a new native Fleet worker from the saved-route picker.')
    plain_options = {'plain_worker': True, 'worker_permissions': args.worker_permissions} if plain else {}
    intent = dict(machine=args.machine, project_id=args.project, assignment_id=args.assignment, profile=args.profile,
                  home=instance_home(), cwd=str(Path(args.cwd)), route=getattr(args, 'route', None))
    with Path(args.brief_file).open('rb') as f:
        brief = f.read(65537).decode('utf-8')
    with _core(args.machine) as call:
        seat = _launch_leader(call, intent, spawning=True, managed=managed)
        directory, m = init_case(Path(args.cwd), args.project, args.assignment, args.machine, args.nickname,
                                 args.profile, brief=brief, core=call, asserted_slug=getattr(args, 'slug', None),
                                 route=getattr(args, 'route', None), **plain_options)
        if m['state'] == 'prepared':
            try:
                target = team_placement.plan(call, m, getattr(args, 'placement', 'tab'), seat if plain else None)
                _launch_leader(call, m, spawning=True, managed=managed)
                path = worker_path()
                with case_lock(directory), bound_case(directory, active=True) as current:
                    launch = current['state'] == 'prepared'
                    if launch:
                        current['placement'] = target
                        _prepare(directory, current, path)
                    m = current
                if launch:
                    m = _run_worker(call, directory, m, path)
            except (OSError, ValueError, CoordinationBusy, subprocess.SubprocessError) as exc:
                if m['state'] != 'launching':
                    return _hold(directory, m, exc)
                # Recover a lost run reply on a fresh connection by its durable labels.
                m = load_case(directory)
    return _drive(directory, m, deadline)


def verify_stopped_session(directory, m):
    """Verify the native session needed for resume, never for ordinary close."""
    if directory != assignment_path(m['cwd'], m['assignment_id'], m['session_id']):
        raise TeamInputError('Select the original stopped assignment directory.')
    if is_agy(m):
        from . import fleet_agy
        fleet_agy._check_history_root(m)
        session = fleet_agy._transcript(m, m['conversation_id'])
        if (str(session) != m['session_file'] or session.resolve(strict=True) != session):
            raise TeamInputError('Restore the original Antigravity conversation path before resuming.')
        fleet_agy.verify_resumable(m)
        return str(session)
    session = _session_file(m)
    if session != m['session_file']:
        raise TeamInputError('The original OMP session path changed.')
    _lease(m, session)
    return session


def _lease(m, session):
    """Check native leases without interpreting or retaining the conversation."""
    exe = shutil.which('omp', path=worker_path())
    if not exe or exe != m['worker_omp'] or not Path(exe).is_absolute():
        raise TeamInputError('Restore the verified OMP executable before resuming.')
    if m.get('route'):
        from .fleet_catalog import verify_worker
        verify_worker(Path(m['home']), m)
    allowed = {'HOME', 'PI_CONFIG_DIR', 'PI_CODING_AGENT_DIR', 'OMP_PROFILE', 'PI_PROFILE',
               'XDG_CONFIG_HOME', 'XDG_CACHE_HOME', 'XDG_STATE_HOME', 'XDG_DATA_HOME', 'XDG_RUNTIME_DIR'}
    if not m['omp_environment'].keys() <= allowed:
        raise TeamInputError('The stored OMP environment contains unexpected variables.')
    ids = [m['session_id']]
    artifacts = Path(session).with_suffix('')
    if os.path.lexists(artifacts):
        for path in _safe_dir(artifacts).rglob('*'):
            if path.is_symlink() or path.name.endswith('.jsonl.gz'):
                raise TeamInputError('Cannot verify leases in the original OMP session tree.')
            if path.suffix != '.jsonl':
                continue
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
                _regular(os.fstat(stream.fileno()))
                header = json.loads(stream.readline(65536))
                if header.get('type') == 'title':
                    header = json.loads(stream.readline(65536))
            if header.get('type') == 'session':
                ids.append(record_uuid(header['id']))
    result = subprocess.run([exe, 'session', 'lease', '--json', '--', *ids], env=lease_environment(m),
                            cwd=m['cwd'], stdin=subprocess.DEVNULL, capture_output=True, timeout=15, check=False)
    if result.returncode or json.loads(result.stdout) != {'held': [], 'unknown': []}:
        raise TeamInputError('The original OMP session or a child has a live or unknown lease.')


def resume(args):
    from .team_work import _current_hello, pin_resume_boundary, verify_context
    deadline = _deadline(args, 90)
    directory = Path(args.directory)
    m = load_case(directory)
    if m.get('plain_worker') is True:
        if m['state'] in ('launching', 'launched', 'ready'):
            return _drive(directory, m, deadline)
        return _hold(directory, m, 'This native worker has no Fleet resume handoff. Inspect its original terminal and retained output.')
    if m['state'] != 'resumable':
        if m.get('launch_id') and m['state'] in ('launching', 'launched', 'ready'):
            return _drive(directory, m, deadline)
        return _hold(directory, m, 'Only an explicitly retained resumable assignment can be resumed.')
    try:
        if not m.get('reason') or not m.get('next_step'):
            raise ValueError('Missing retained reason or next step; do not resume')
        if m.get('prior_launch') and not m['prior_launch']['retired']:
            raise ValueError('Prior cutover is incomplete; inspect its terminal and receipt before proceeding.')
        with _core(m['machine']) as call:
            old = _observed(call, m)
            if not old or old['state'] != 'finished':
                raise ValueError('Resume requires the exact previous finished Herdr terminal.')
            leader = _launch_leader(call, m)
            if 'route' in m:
                from . import fleet_catalog
                fleet_catalog.validate(Path(m['home']), leader, m['route'])
                fleet_catalog.verify_worker(Path(m['home']), m)
            if not is_agy(m) and m['omp_environment'] != _environment(m):
                raise ValueError('Restore the original OMP profile and storage environment before resuming.')
            target = team_placement.plan(call, m, m.get('placement', {}).get('mode', 'workers'))
            path = worker_path()
            # Read-only native probes can wait on omp. Keep the retained assignment
            # intact; reserve only after rechecking every launch input under lock.
            session = verify_stopped_session(directory, m)
            with case_lock(directory):
                hello = _current_hello(private_read(directory, 'hello.json'), m)
            if not hello or hello['session_file'] != session:
                raise ValueError('No matching previous hello; retain the session for close-out.')
            evidence_path = Path(session)
            stamp = evidence_path.lstat()
            native = is_agy(m)
            if native:
                from . import fleet_agy
                boundary = None  # A new agy launch obtains its own MCP receipt.
            else:
                verify_context(m, session, hello['context_call_id'])
                boundary = pin_resume_boundary(session)
            old = _observed(call, m)
            if not old or old['state'] != 'finished':
                raise ValueError('The retained terminal changed during verification; do not resume.')
            _launch_leader(call, m)
            from .team_exit import active_holds
            with case_lock(directory.parent), case_lock(directory), bound_case(directory, active=True) as current:
                live = evidence_path.lstat()
                if (current != m or active_holds(directory)
                        or _current_hello(private_read(directory, 'hello.json'), current) != hello
                        or not os.path.samestat(live, stamp) or live.st_ctime_ns != stamp.st_ctime_ns):
                    raise ValueError('Retained launch changed. Inspect this assignment before resuming.')
                if m.get('prior_launch'):
                    m.setdefault('launch_history', []).append(m['prior_launch'])
                m['prior_launch'] = {key:m[key] for key in ('terminal','terminal_created_at','launch_argv','reason','next_step')}
                m['prior_launch'].update(hello=hello, retired=False, launch_id=m.get('launch_id'),
                                         native_identity=m.get('native_identity'), fleet_launch=m.get('fleet_launch', False),
                                         resume_boundary=m.get('resume_boundary'),
                                         placement_receipt=m.pop('placement_receipt', None))
                m['placement'] = target
                m.pop('worker_path_blocked', None)
                m.pop('exit_attempt', None)
                m.update(launch_id=str(uuid4()), terminal=None, terminal_created_at=None, observed_name=None)
                if native:
                    m.pop('resume_boundary', None)
                    fleet_agy.prepare(directory, m, path, resume=True)
                else:
                    m['resume_boundary'] = boundary
                    _launch_intent(directory, m, ['--resume', session])
            m = _run_worker(call, directory, m, path)
    except (ValueError, OSError, CoordinationBusy, subprocess.SubprocessError) as exc:
        if m['state'] != 'launching':
            return _hold(directory, m, exc)
        m = load_case(directory)
    return _drive(directory, m, deadline)


def register(subparsers):
    launch = subparsers.add_parser('spawn', help='stage and start one fresh local OMP worker in Herdr')
    for option in ('cwd','project','assignment','machine','nickname','profile','brief-file'):
        launch.add_argument('--' + option, required=True)
    launch.add_argument('--slug', help='optional assertion of the project label or stored slug; never overrides its address')
    launch.add_argument('--placement', choices=('tab', 'workers', 'below-leader'), default='tab',
                        help='create a named background tab (default), share the workers tab, or split below this leader')
    launch.set_defaults(run=spawn)
    reopen = subparsers.add_parser('resume', help='resume one explicitly retained, stopped worker by its exact session file')
    reopen.add_argument('--directory', required=True)
    reopen.set_defaults(run=resume)
    query = subparsers.add_parser('status', help='observe the original worker and recover its launch receipt')
    query.add_argument('--directory', required=True)
    query.set_defaults(run=status)
    for parser, default in ((launch, 90), (reopen, 90), (query, 0)):
        parser.add_argument('--wait-seconds', type=int, default=default,
                            help=f'wait up to 0–300 seconds for worker acknowledgement (default: {default})')

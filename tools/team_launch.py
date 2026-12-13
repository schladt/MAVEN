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
import time
from uuid import uuid4

from . import team_placement
from .address_names import occupied_workers
from .project import instance_home
from .team_case import TeamInputError, assignment_path, case_lock, init_case, load_case, private_bytes, private_read, save_case

REQUIRED_CLIS = ('hc', 'herdr-app', 'omp', 'maven-team')


def staged_clis(names):
    if (not isinstance(names, list) or len(names) > 64
            or not all(isinstance(n, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._+-]{0,254}', n) for n in names)
            or len(set(names)) != len(names)):
        raise TeamInputError('required_clis must list unique literal executable basenames, not paths or commands.')
    commands = [*REQUIRED_CLIS, *(n for n in names if n not in REQUIRED_CLIS)]
    if len(commands) > 64:
        raise TeamInputError('List at most 64 required CLIs including the defaults.')
    return commands


def required_clis(m):
    if 'required_clis' not in m:  # Assignment prepared before CLI requirements were recorded.
        return list(REQUIRED_CLIS)
    commands = m['required_clis']
    if staged_clis(commands) != commands:
        raise TeamInputError('Restore the original staged CLI requirements, including the defaults.')
    return commands


def worker_path():
    """Keep explicit login choices, then fill customary install locations without running a login shell."""
    usual = (str(instance_home() / 'venv/bin'), str(Path.home() / '.local/bin'), '/opt/homebrew/bin',
             '/usr/local/bin', '/usr/bin', '/bin', '/usr/sbin', '/sbin')
    dirs = {}
    for entry in (*os.environ.get('PATH', '').split(os.pathsep), *usual):
        if not os.path.isabs(entry) or os.pathsep in entry or '..' in Path(entry).parts:
            continue
        entry = os.path.normpath(entry)
        if entry in dirs:
            continue
        try:
            info = os.stat(entry)
        except FileNotFoundError:
            if entry not in usual:
                continue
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
    p = subprocess.Popen(['hc', 'connect'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, env={**os.environ, 'PATH': worker_path()})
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
    return (isinstance(observed, str) and Path(observed).is_absolute()
            and Path(observed).resolve(strict=True) == Path(expected))


def _labels(m):
    labels = {'maven_session': m['session_id'], 'maven_assignment': m['assignment_id'], 'maven_project': m['project_id']}
    if m.get('launch_id'):
        labels['maven_launch'] = m['launch_id']
    return labels


def _match(row, m):
    if (not isinstance(row, dict) or not re.fullmatch(r't[0-9a-z]+', row.get('address', ''))
            or type(row.get('created_ms')) is not int or row.get('state') not in ('live', 'finished')
            or row.get('cwd') != m['cwd'] or row.get('name') != m['name']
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


def observe_terminal(manifest):
    with _core(manifest['machine']) as call:
        row = _observed(call, manifest)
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
                f'{shlex.quote(m["cwd"])} --view receipt, then maven-team hello --wait-ready --directory '
                f'{shlex.quote(str(directory))}. Leader: maven-team status --directory {shlex.quote(str(directory))}.'}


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


def worker_observation(manifest):
    with _core(manifest['machine']) as call:
        row = _observed(call, manifest)
        if not row or row['state'] != 'live':
            raise ValueError('No verified live worker terminal')
        return {'terminal': manifest['terminal'], 'observed_name': _worker_grant(manifest, row.get('pid')),
                'session_file': _session_file(manifest)}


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
    prompt = ('Use this omp worker terminal’s bash tool for maven-team, not an eval kernel or another shell. '
              f'In this worker connection call maven_context with exact cwd {m["cwd"]} and view="receipt" '
              f'(through bash, run exactly: mcp__maven_context {shlex.quote(m["cwd"])} --view receipt). '
              f'Then run maven-team hello --wait-ready --directory {shlex.quote(str(directory))}. '
              'Only when it returns ready, load normal context and immediately carry out your brief. '
              'No separate start message is needed. Otherwise follow next_action; do not start on a timeout. '
              'Use normal MAVEN tools within your scope, including direct local memory capture. '
              'Owner approvals, grants and evidence checks still apply. Leave all database reconcile operations, '
              'including inspect and verify, to the leader. '
              f'Your staged brief is {directory / "brief.md"}. For journal/report use the team skill JSON examples: '
              'actor="worker", kind="action" for an executed action, verdict="complete" for completed work; '
              'list actual journal event IDs in report.actions. Do not use terminal input to rename yourself.')
    if m.get('prior_launch'):
        prompt += ' This is a resumed session: obtain a new worker context result; do not replay earlier actions.'
    # OMP submits positionals in order after interactive startup; these must be separate messages.
    # A loaded extension handles /callsign before the brief. Only its observed claim proves the grant.
    m.update(launch_argv=[*argv, '--', '/callsign ' + m['name'], prompt], state='launching')
    save_case(directory, m)  # durable BEFORE terminal.run, including its ambiguous-failure window


def _run_worker(call, directory, m, path):
    env = {**m['omp_environment'], 'PATH': path, 'MAVEN_ROLE': 'worker', 'MAVEN_HOME': m['home'],
           'MAVEN_TEAM_DIRECTORY': str(directory), 'MAVEN_PROPOSAL_DIR': str(directory)}
    row = _match(call('terminal.run', argv=m['launch_argv'], name=m['name'], cwd=m['cwd'],
                      labels=_labels(m), env=env, outlive_parent=True, no_notify=True), m)
    m.update(terminal=row['address'], terminal_created_at=row['created_ms'], state='launched')
    save_case(directory, m)


def _hold(directory, m, reason):
    if m['state'] == 'prepared':
        action = 'No terminal launch was requested; resolve the preparation error and use spawn with the original inputs.'
    elif m['state'] == 'launching':
        action = 'Inspect the original case and use status to recover its labelled terminal. Do not replay the launch.'
    elif m['state'] in ('launched', 'ready'):
        action = ('Inspect this exact terminal; do not relaunch or act on the brief. If exited, inspect close-out evidence. '
                  'If still starting, resolve any startup dialog there; run worker context and hello, then recheck leader status.')
    else:
        action = 'Inspect the retained assignment or close-out receipt; do not start another session for this assignment.'
    return {'status': 'hold', 'state': m['state'], 'directory': str(directory), 'session_id': m['session_id'],
            'expected_name': m['name'], 'observed_name': m.get('observed_name'), 'terminal': m.get('terminal'),
            'reason': str(reason), 'next_action': action, 'placement': m.get('placement_receipt')} | (
                reason.diagnostic(directory, m) if isinstance(reason, CollectiveError) else {})


def _status(directory, m, call):
    if m['state'] == 'launching' and not m.get('terminal'):
        listing = call('terminal.list', all=True, labels=_labels(m))
        rows = [row for row in listing['terminals'] if '/' not in row['address']]
        if len(rows) != 1:
            return _hold(directory, m, 'Launch outcome unknown: no unique terminal receipt. Never replay terminal.run.')
        row = _match(rows[0], m)
        m.update(terminal=row['address'], terminal_created_at=row['created_ms'], state='launched')
        save_case(directory, m)
    if m['state'] not in ('launched', 'ready'):
        return _hold(directory, m, 'Assignment is not in a launchable or active state')
    name = session = terminal_status = None
    try:
        row = _observed(call, m)
        if not row or row['state'] != 'live':
            raise ValueError('Worker terminal absent or exited; inspect close-out evidence')
        terminal_status = (row.get('status') or {}).get('state')
        if m.get('placement') and not m.get('placement_receipt'):
            try:
                m['placement_receipt'] = team_placement.place(call, m)
            except (ValueError, OSError) as exc:
                return _hold(directory, m, f'Herdr pane placement: {exc}') | {
                    'next_action': 'Restore the original project layout on this core and rerun maven-team status '
                                   'for this directory. Keep the existing terminal; do not spawn a replacement.'}
            save_case(directory, m)
        name = _worker_grant(m, row.get('pid'))
        session = _session_file(m)
        from .team_work import path_blocked, validate_hello, verify_context
        blocked = path_blocked(m)
        if blocked:
            return _hold(directory, m, 'Required executables are missing from the worker shell.') | blocked
        try:
            hello = private_read(directory, 'hello.json')
        except FileNotFoundError:
            raise ValueError('The collective grant and native session match; waiting for the worker hello.') from None
        validate_hello(hello, {**m, 'observed_name': name, 'session_file': session})
        if hashlib.sha256(private_bytes(directory, 'brief.md', 65536)).hexdigest() != m['brief_sha256']:
            raise ValueError('Staged brief differs from the worker hello; preserve both and resolve the scope')
        if hello.get('observed_name') != name or hello.get('session_file') != session:
            raise ValueError('Current worker presence disagrees with hello')
        verify_context(m, session, hello['context_call_id'])
        prior = m.get('prior_launch')
        if prior and not prior['retired']:
            # Only after a *new* role receipt exists may the stopped predecessor disappear.
            from .address_local import worker_state
            _remove_finished(call, _predecessor(m))
            worker_state(m['home'], m['machine'], m['project_id'], m['assignment_id'], m['session_id'], 'active')
            prior['retired'] = True
    except (ValueError, OSError) as exc:
        if isinstance(exc, CollectiveError):
            name = exc.observed_name
        updates = dict(state='launched', observed_name=name)
        if m['state'] == 'ready':
            updates['ever_ready'] = True
        if session:
            updates['session_file'] = session
        if any(m.get(k) != v for k, v in updates.items()):
            m.update(updates)
            save_case(directory, m)
        return _hold(directory, m, exc) | {'terminal_status': terminal_status}
    if m.get('state') != 'ready' or m.get('session_file') != session or m.get('observed_name') != name:
        m.update(state='ready', ever_ready=True, observed_name=name, session_file=session)
        save_case(directory, m)
    return {k: m[k] for k in ('project_id','assignment_id','session_id','cwd','machine','profile','name','terminal','session_file')} | {
        'status': 'ready', 'directory': str(directory), 'observed_name': name, 'role': 'worker',
        'terminal_status': terminal_status, 'placement': m.get('placement_receipt')}


def status(args):
    directory = Path(args.directory)
    with case_lock(directory):
        m = load_case(directory)
        try:
            with _core(m['machine']) as call:
                return _status(directory, m, call)
        except (ValueError, OSError) as exc:
            return _hold(directory, m, exc)


def spawn(args):
    _profile(args.profile)
    with Path(args.brief_file).open('rb') as f:
        brief = f.read(65537).decode('utf-8')
    with _core(args.machine) as call:
        directory, _ = init_case(Path(args.cwd), args.project, args.assignment, args.machine, args.nickname,
                                 args.profile, brief=brief, core=call, asserted_slug=args.slug)
        with case_lock(directory):
            m = load_case(directory)
            try:
                if m['state'] == 'prepared':
                    m['placement'] = team_placement.plan(call, m, args.placement)
                    path = worker_path()
                    _prepare(directory, m, path)
                    _run_worker(call, directory, m, path)
                return _status(directory, m, call)
            except (ValueError, OSError) as exc:
                return _hold(directory, m, exc)


def resume(args):
    from .team_close import verify_stopped_session
    from .team_work import pin_resume_boundary, read_evidence, verify_context
    directory = Path(args.directory)
    with case_lock(directory.parent), case_lock(directory):
        m = load_case(directory)
        try:
            with _core(m['machine']) as call:
                if m['state'] != 'resumable':
                    if m.get('launch_id') and m['state'] in ('launching', 'launched', 'ready'):
                        return _status(directory, m, call)  # repair a lost receipt, never relaunch
                    return _hold(directory, m, 'Only an explicitly retained resumable assignment can be resumed.')
                if not m.get('reason') or not m.get('next_step'):
                    raise ValueError('Missing retained reason or next step; do not resume')
                if os.path.lexists(directory / 'report.json') or os.path.lexists(directory / 'close-evidence.json'):
                    raise ValueError('A final report or close review already exists; complete close-out, not a resume.')
                if m.get('prior_launch') and not m['prior_launch']['retired']:
                    raise ValueError('Prior cutover is incomplete; inspect its terminal and receipt before proceeding.')
                old = _observed(call, m)
                if not old or old['state'] != 'finished':
                    raise ValueError('Resume requires the exact previous finished Herdr terminal.')
                if m['omp_environment'] != _environment(m):
                    raise ValueError('Restore the original OMP profile and storage environment before resuming.')
                verify_stopped_session(directory, m)
                session = _session_file(m)
                if session != m.get('session_file'):
                    raise ValueError('The native resume path no longer matches the prior launch.')
                hello = read_evidence(directory, m)['hello']
                if not hello or m.get('observed_name') != m['name']:
                    raise ValueError('No verified hello for the previous launch; retain the session for close-out.')
                verify_context(m, session, hello['context_call_id'])
                boundary = pin_resume_boundary(session)
                target = team_placement.plan(call, m, m.get('placement', {}).get('mode', 'workers'))
                # Prior launches are evidence, not mutable targets. Only the immediate predecessor
                # can be awaiting retirement. Older receipts are never traversed for removal.
                if m.get('prior_launch'):
                    m.setdefault('launch_history', []).append(m['prior_launch'])
                m['prior_launch'] = {key:m[key] for key in ('terminal','terminal_created_at','launch_argv','reason','next_step')}
                m['prior_launch'].update(hello=hello, retired=False, launch_id=m.get('launch_id'),
                                         resume_boundary=m.get('resume_boundary'),
                                         placement_receipt=m.pop('placement_receipt', None))
                m['placement'] = target
                path = worker_path()
                m.pop('worker_path_blocked', None)  # An observation belongs to its launch, not the resumed shell.
                m.update(launch_id=str(uuid4()), resume_boundary=boundary, terminal=None, terminal_created_at=None,
                         observed_name=None)
                _launch_intent(directory, m, ['--resume', session])
                _run_worker(call, directory, m, path)
                return _status(directory, m, call)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            return _hold(directory, m, exc)


def register(subparsers):
    launch = subparsers.add_parser('spawn', help='stage and start one fresh local OMP worker in Herdr')
    for option in ('cwd','project','assignment','machine','nickname','profile','brief-file'):
        launch.add_argument('--' + option, required=True)
    launch.add_argument('--slug', help='optional assertion of the project label or stored slug; never overrides its address')
    launch.add_argument('--placement', choices=('workers', 'below-leader'), default='workers',
                        help='place this terminal in the project workers tab (default), or split below this leader pane')
    launch.set_defaults(run=spawn)
    reopen = subparsers.add_parser('resume', help='resume one explicitly retained, stopped worker by its exact session file')
    reopen.add_argument('--directory', required=True)
    reopen.set_defaults(run=resume)
    query = subparsers.add_parser('status', help='recover a launch receipt and verify a fresh worker hello')
    query.add_argument('--directory', required=True)
    query.set_defaults(run=status)

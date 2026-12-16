"""Assignment-local, one-way coordination. No message or receipt is owner authority."""
from contextlib import contextmanager
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time

from . import address_local, fleet_identity, team_case as case, team_launch as launch, team_work as work
from .coordination import CoordinationBusy
from .memory.boundary import BoundaryError
from .reconcile_records import record_uuid

FILE = 'revival.json'
HEADER = 'MAVEN-Team: '
LIMIT = 2
NO_DIALOG = ('I see the regular foreground OMP editor, with its standard Select All, Backspace and Enter bindings, '
             'and no dialog. Prompt text does not matter.')
NOTICE = 'Leader: inspect the assignment files and continue by file check-in; do not send a reply or retry delivery.'
OUTCOMES = {'unknown', 'sent', 'file_only', 'input_unknown', 'not_idle', 'input_refused', 'endpoint_unavailable', 'cycle_stopped'}


def require(ok, message):
    if not ok:
        raise case.TeamInputError(message)


def _terminal(value):
    require(isinstance(value, str) and re.fullmatch(r't[0-9a-z]+', value), 'Expected an exact local Herdr terminal ID.')
    return value


def _caller_pid(pid):
    """HC_TERMINAL_ID is a locator, not a credential. Bind to our OS ancestry."""
    current = os.getpid()
    while current > 1:
        if current == pid:
            return True
        result = subprocess.run(['ps', '-o', 'ppid=', '-p', str(current)], capture_output=True, timeout=3,
                                env={'PATH': os.defpath, 'LC_ALL': 'C'})
        if result.returncode or not result.stdout.strip().isdigit():
            break
        parent = int(result.stdout.strip())
        if parent == current:
            break
        current = parent
    return False


def _endpoint(call, terminal, home, profile, *, caller=False, cwd=None, session=None, native=False):
    row = call('terminal.get', terminal=_terminal(terminal))
    foreground = row.get('foreground') or row
    pid = foreground.get('pid')
    require(row.get('address') == terminal and row.get('state') == 'live' and type(row.get('created_ms')) is int
            and type(pid) is int and pid > 1 and (not caller or _caller_pid(pid)),
            'Cannot bind the exact live terminal process to this invocation.')
    where = foreground.get('cwd') or (row.get('cwd') if pid == row.get('pid') else None)
    require(isinstance(where, str) and Path(where).is_absolute(), 'Verify the foreground project directory.')
    cwd = cwd or str(Path(where).resolve(strict=True))
    require(launch.same_cwd(where, cwd), 'The recorded terminal project no longer matches.')
    # Only the registered leader can stage without Collective. Pin its live
    # extension incarnation instead; partners still need their exact grants.
    proof = fleet_identity.observe(pid, home=home) if native or session is None else None
    if proof:
        require(proof['role'] == 'leader' and proof['terminal'] == terminal and proof['profile'] == profile
                and launch.same_cwd(proof['cwd'], cwd) and session in (None, proof['session_id']),
                'The registered leader no longer matches this terminal.')
        session = proof['session_id']
    elif native:
        raise case.TeamInputError('Restore the original live leader session before sending input.')
    elif session is None:
        scope = launch._safe_dir(Path(home) / '.agent-collective' / launch._profile(profile))
        session = record_uuid(launch._record(scope / f'{pid}.json')['sessionId'])
    try:
        name = launch._peer({'omp_environment': {'HOME': home}, 'profile': profile, 'cwd': cwd,
                             'session_id': session, 'terminal': terminal}, pid)
    except launch.CollectiveError as exc:
        if not proof or exc.code not in ('collective_presence_missing', 'collective_claim_inactive'):
            raise
        name = None
    start = launch._process_start(pid)
    require(start, 'Cannot bind the exact live process generation.')
    return {'session_id': session, 'terminal': terminal, 'created_ms': row['created_ms'], 'pid': pid,
            'start': start, 'profile': profile, 'cwd': cwd, 'name': name,
            **({'instance': proof['instance']} if proof else {})}, row


def _leader(m, endpoint):
    from .fleet_presence import registered_seat
    require(registered_seat(m['home'], m['machine'], m['project_id']) ==
            (endpoint['session_id'], endpoint.get('generation', 0)),
            'The leader seat changed. Use file check-in, not terminal input.')


def brief_metadata(brief, *, agy=False):
    first = brief.split('\n', 1)[0]
    selected = first.startswith(HEADER)
    meta = work._decode(first[len(HEADER):].encode()) if selected else {}
    require(isinstance(meta, dict) and meta.keys() <= {'partners', 'recurring', 'required_clis'},
            'Invalid first-line MAVEN-Team brief metadata.')
    commands = launch.staged_clis(meta.get('required_clis', []), agy=agy)
    return meta, commands, selected and meta.keys() != {'required_clis'}


def stage(call, m, brief):
    """Called once while preparing the case, BEFORE the task claim. No name search."""
    meta, m['required_clis'], selected = brief_metadata(brief, agy=launch.is_agy(m))
    if call is None:
        require(not selected, 'Stage revival scope from the verified registered leader terminal on this core.')
        return None
    partners = meta.get('partners', [])
    require(isinstance(partners, list) and len(partners) <= 16, 'List at most sixteen exact partner session/terminal pairs.')
    recurring = meta.get('recurring')
    now = int(time.time())
    if 'recurring' in meta:
        require(isinstance(recurring, dict) and recurring.keys() == {'cadence_seconds', 'stop_at'} and
                all(type(v) is int for v in recurring.values()) and 0 < recurring['cadence_seconds'] <= recurring['stop_at'] - now,
                'Recurring scope needs a positive cadence in seconds and a future whole Unix stop time.')
    home = str(Path.home().resolve(strict=True))
    try:
        leader, _ = _endpoint(call, os.environ.get('HC_TERMINAL_ID'), home,
                              os.environ.get('OMP_PROFILE') or os.environ.get('PI_PROFILE') or 'default',
                              caller=True, cwd=m['cwd'])
        leader['generation'] = address_local.leader_generation(m['home'], m['machine'], m['project_id'], leader['session_id'])
    except (ValueError, KeyError, OSError, sqlite3.Error, subprocess.SubprocessError):
        # An unclaimed manual project may have no Herdr-hosted leader. Do
        # not silently drop a registered leader's generation on a failed probe.
        from .fleet_presence import registered_seat
        require(not selected and not registered_seat(m['home'], m['machine'], m['project_id']),
                'Stage from the verified registered leader terminal on this core.')
        return None
    if launch.is_agy(m):
        m['leader_home'] = home
    endpoints = [leader]
    for item in partners:
        require(isinstance(item, dict) and item.keys() == {'session_id', 'terminal'},
                'Each named partner needs an exact session_id and terminal in the worker profile.')
        endpoint, _ = _endpoint(call, item['terminal'], home, m['profile'], session=record_uuid(item['session_id']))
        require(all(endpoint['session_id'] != e['session_id'] and endpoint['terminal'] != e['terminal'] for e in endpoints),
                'Duplicate assignment session or terminal in staged brief.')
        endpoints.append(endpoint)
    return {'leader': leader, 'partners': endpoints[1:], 'recurring': recurring, 'staged_at': now}


def new_journal(m):
    return {'schema': 1, 'assignment_id': m['assignment_id'], 'session_id': m['session_id'],
            'paused': False, 'attempts': [], 'last_cue': None, 'notice': None}


def summary(journal, m):
    """Only bounded typed status leaves the private journal, including on remote pulls."""
    require(isinstance(journal, dict) and set(journal) == set(new_journal(m)) and journal['schema'] == 1 and
            all(journal[k] == m[k] for k in ('assignment_id', 'session_id')) and type(journal['paused']) is bool,
            'Recover the original private revival journal; never reset the counter.')
    attempts = journal['attempts']
    require(isinstance(attempts, list) and len(attempts) <= LIMIT and journal['notice'] in OUTCOMES | {None, 'limit', 'paused'},
            'Invalid revival count or notice. Inspect the original case without replay.')
    seen = set()
    cue = journal['last_cue']
    for a in [*attempts, *([cue] if cue is not None else [])]:
        require(isinstance(a, dict) and a['result'] in OUTCOMES and type(a['at']) is int and
                all(record_uuid(a[k]) == a[k] for k in ('request_id', 'sender', 'recipient')) and a['request_id'] not in seen,
                'Invalid revival receipt. Inspect the original case without replay.')
        seen.add(a['request_id'])
    loop = m['revival_scope']['recurring']
    if cue is not None:
        require(loop and cue['sender'] == cue['recipient'] == m['session_id'] and type(cue['due_at']) is int,
                'Invalid recurring self-cue. Preserve the original journal.')
    # Do not put a wall-clock-derived due time into the immutable close-review digest.
    return {'used': len(attempts), 'limit': LIMIT, 'paused': journal['paused'], 'notice': journal['notice'],
            'outcomes': [a['result'] for a in attempts], 'leader_action': NOTICE if journal['notice'] else None,
            'last_cue': {k: cue[k] for k in ('request_id', 'due_at', 'result')} if cue else None}


def next_cue_at(m, view):
    scope = m['revival_scope']
    loop, cue = scope['recurring'], view['last_cue']
    if (not loop or m['state'] != 'ready' or view['paused'] or 'unknown' in view['outcomes']
            or cue and cue['result'] == 'unknown'):
        return None
    cadence, anchor, now = loop['cadence_seconds'], scope['staged_at'], int(time.time())
    # Skip missed slots; an old timer must never be replayed as a new cycle.
    due = max(anchor + max(1, (now - anchor) // cadence) * cadence,
              (cue['due_at'] if cue else anchor) + cadence)
    return due if now < loop['stop_at'] and due < loop['stop_at'] else None


def _staged_endpoint(call, m, expected, *, caller=False):
    home = m['leader_home'] if launch.is_agy(m) else m['omp_environment']['HOME']
    actual, row = _endpoint(call, expected['terminal'], home, expected['profile'], caller=caller,
                            cwd=expected['cwd'], session=expected['session_id'], native='instance' in expected)
    if 'generation' in expected:
        actual['generation'] = address_local.leader_generation(m['home'], m['machine'], m['project_id'], actual['session_id'])
    require(actual == expected, 'Endpoint generation or session changed. Use files, not terminal input.')
    return actual, row


def _observed(call, directory, m, session, *, caller=False):
    scope = m['revival_scope']
    if session == m['session_id']:
        row = launch._observed(call, m)
        require(row and row['state'] == 'live', 'Worker is not the exact live process.')
        live = launch._live_identity(m, row, caller=caller)
        hello = work._current_hello(case.private_read(directory, 'hello.json'), m)
        require(hello and live['session_file'] == m['session_file'] == hello['session_file'],
                'The worker needs its current verified assignment hello.')
        work.verify_context(m, live['session_file'], hello['context_call_id'])
        return {'terminal': m['terminal'], 'name': live['observed_name'], 'session_id': session,
                'start': live['start'], 'profile': m['profile'], 'hello': hello}, row
    expected = next((e for e in [scope['leader'], *scope['partners']] if e['session_id'] == session), None)
    require(expected, 'The selected session is not in the staged assignment.')
    return _staged_endpoint(call, m, expected, caller=caller)


def _sender(call, directory, m):
    terminal = _terminal(os.environ.get('HC_TERMINAL_ID'))
    scope = m['revival_scope']
    _leader(m, scope['leader'])  # An explicit handover invalidates the original pair.
    candidates = [m, scope['leader'], *scope['partners']]
    matches = [c for c in candidates if c['terminal'] == terminal]
    require(len(matches) == 1, 'Sender is not a unique staged assignment member.')
    return _observed(call, directory, m, matches[0]['session_id'], caller=True)[0]


def editor_keys(text):
    # OMP 19.5's default Select All is Super+A, not Ctrl+A (line start).
    # One batch, with no intermediate Enter, Tab, Escape or interrupt. Herdr
    # key names are case-insensitive; do not silently change any literal.
    require(re.fullmatch(r'[-a-z0-9., /\[\]]+', text), 'Notice contains a character outside the supported literal key alphabet.')
    return ['super+a', 'backspace', *('space' if c == ' ' else c for c in text), 'enter']


def _preflight(call, m, target, row, *, no_dialog, expires):
    status, foreground = row.get('status'), row.get('foreground')
    pid = target.get('pid', row['pid'])
    if (not isinstance(status, dict) or status.get('state') not in ('idle', 'working', 'blocked', 'done', 'error')
            or not isinstance(foreground, dict) or foreground.get('pid') != pid):
        return 'input_unknown'
    if status['state'] not in ('idle', 'done') or status.get('kind'):
        return 'not_idle'
    # keys does not inspect the editor or wait on its contents. It does wait
    # for keyboard quiet, cannot atomically exclude a modal, and has no
    # delivery deadline. Never queue it on behalf of an expiring timer.
    if launch.is_agy(m) or not no_dialog or expires is not None or 'terminal.keys' not in call.methods:
        return 'file_only'
    if type(row.get('turn')) is not int or row['turn'] < 0:
        return 'input_unknown'
    if target['session_id'] == m['session_id']:
        current = launch._observed(call, m)
        if not current or current['state'] != 'live':
            return 'endpoint_unavailable'
        live = launch._live_identity(m, current)
        if live['start'] != target['start'] or live['session_file'] != m['session_file']:
            return 'endpoint_unavailable'
    else:
        _, current = _staged_endpoint(call, m, target)
    if type(current.get('turn')) is not int or any(current.get(k) != row.get(k) for k in
            ('address', 'created_ms', 'pid', 'argv', 'cwd', 'state', 'turn')) or (
            (current.get('foreground') or {}).get('pid') != pid or
            {k:v for k,v in (current.get('labels') or {}).items() if k.startswith('maven_')} !=
            {k:v for k,v in (row.get('labels') or {}).items() if k.startswith('maven_')}):
        return 'endpoint_unavailable'
    latest = current.get('status') or {}
    if latest.get('state') not in ('idle', 'done') or latest.get('kind'):
        return 'not_idle'
    return None


def _deliver(call, target, attempt):
    try:
        receipt = call('terminal.keys', terminal=target['terminal'], keys=editor_keys(attempt['text']))
    except launch.CoreError as exc:
        if exc.kind in ('blocked', 'status_mismatch', 'finished', 'not_found', 'precondition_failed'):
            return 'input_refused', None
        raise
    # A keys receipt is not proof of processing, owner intent or approval.
    if isinstance(receipt, dict) and type(receipt.get('turn')) is int and receipt['turn'] >= 0:
        return 'sent', receipt['turn']
    return 'unknown', None


def _result(directory, journal, outcome, *, repeated=False):
    return {'status': 'sent' if outcome == 'sent' else 'unknown' if outcome == 'unknown' else 'blocked',
            'outcome': outcome, 'duplicate_request': repeated, 'used': len(journal['attempts']), 'limit': LIMIT,
            'notice_file': str(directory / FILE), 'next_action': NOTICE, 'owner_authority': False}


@contextmanager
def _locked(directory, original=None, *, pausing=False):
    """Only local reads and durable transitions; never connect to a core here."""
    from .team_exit import _holds
    with case.case_lock(directory.parent), case.case_lock(directory), case.exit_case(directory) as (m, pin, state):
        require(state == 'in_progress', 'The assignment task is not in progress; use file check-in, not terminal input.')
        require(m.get('revival_scope') and m['state'] == 'ready'
                and (not m.get('fleet_launch') or m.get('start_acknowledged') is True)
                and not any(os.path.lexists(p) for p in
                (directory / 'report.json', directory / 'close-evidence.json', directory.parent / (directory.name + '.close.json'))),
                'Use file check-in: no active, ready, staged revival assignment.')
        work._scope(directory, m)
        holds = None if pausing else _holds(directory)
        require(not holds or not holds['sources'], 'A hold is active. Stop terminal input and use file check-in.')
        snapshot = m, pin, holds and holds['revision']
        if original is not None:
            require(snapshot == original, 'The task, launch or holds changed. Use file check-in; do not repeat input.')
            _leader(m, m['revival_scope']['leader'])
        journal = case.private_read(directory, FILE)  # A lost result must never initialize a new counter.
        summary(journal, m)
        yield snapshot, journal


def _prior(directory, journal, request, sender, recipient, due):
    attempts, cue = journal['attempts'], journal['last_cue']
    for a in [*attempts, *([cue] if cue else [])]:
        if a['request_id'] == request:
            require((a['sender'], a['recipient'], a.get('due_at')) == (sender, recipient, due),
                    'Request ID already used for another pair or cycle.')
            return _result(directory, journal, a['result'], repeated=True)
    if journal['paused']:
        return _result(directory, journal, 'paused')
    if any(a['result'] == 'unknown' for a in attempts) or cue and cue['result'] == 'unknown':
        return _result(directory, journal, 'unknown')
    return None


def _reserve(args, call, directory, original, journal, sender):
    m = original[0]
    request, recipient = record_uuid(args.request_id), record_uuid(args.to)
    scope = m['revival_scope']
    require(recipient in {m['session_id'], scope['leader']['session_id'], *(p['session_id'] for p in scope['partners'])},
            'Recipient is not the assigned leader, worker or a partner named in the original brief.')
    self_prompt = sender['session_id'] == recipient
    require(self_prompt == (args.due_at is not None), 'Only a scheduled self-cue takes --due-at, its exact assigned Unix boundary.')
    prior = _prior(directory, journal, request, sender['session_id'], recipient, args.due_at)
    if prior:
        return prior
    now = int(time.time())
    expires = None
    if self_prompt:
        loop = scope['recurring']
        require(recipient == m['session_id'] and loop, 'Self-prompts require a staged recurring worker assignment.')
        cadence = loop['cadence_seconds']
        slot = (now - scope['staged_at']) // cadence
        due = scope['staged_at'] + slot * cadence
        require(slot >= 1 and due == args.due_at and now < loop['stop_at'],
                'The requested scheduled cycle is stale, not due or has stopped. Do not replay old timers.')
        if journal['last_cue'] and journal['last_cue']['due_at'] >= due:
            return _result(directory, journal, 'cycle_already_used')
        expires = min(due + cadence, loop['stop_at'])
    if self_prompt or len(journal['attempts']) < LIMIT:
        try:
            if sender['session_id'] == m['session_id']:
                worker = sender
            elif recipient != m['session_id']:
                worker, _ = _observed(call, directory, m, m['session_id'])
            target, row = _observed(call, directory, m, recipient)
            if recipient == m['session_id']:
                worker = target
            outcome = _preflight(call, m, target, row, no_dialog=args.confirm_no_dialog, expires=expires)
        except (ValueError, KeyError, TypeError, AttributeError, OSError, subprocess.SubprocessError):
            outcome = 'endpoint_unavailable'

    with _locked(directory, original) as (_, current):
        # Sender/recipient observations were unlocked. A concurrent pause,
        # duplicate or uncertain reservation wins over this proposed delivery.
        prior = _prior(directory, current, request, sender['session_id'], recipient, args.due_at)
        if prior:
            return prior
        attempts = current['attempts']
        if not self_prompt and len(attempts) >= LIMIT:
            if current['notice'] != 'limit':
                current['notice'] = 'limit'
                case.private_write(directory, FILE, current)
            return _result(directory, current, 'limit')
        # A different completed submission may already have advanced this
        # terminal since our last get, even if its receipt is now conclusive.
        require(current == journal, 'The revival journal changed during observation. Inspect check-in; do not retry input.')
        if self_prompt and not due <= time.time() < expires:
            outcome = 'cycle_stopped'
        if outcome is None:
            require(case.private_read(directory, 'hello.json') == worker['hello'],
                    'The verified worker hello changed. Use file check-in.')
        # Missing or untypeable callsigns are not sender proof. Use the
        # already verified session UUID, never a guessed or historical name.
        name = sender['name']
        source = name if name and re.fullmatch('[a-z0-9.-]+', name) else sender['session_id']
        prefix = f"[agent via herdr from {source}, assignment {m['assignment_id']}]"
        text = (prefix + f" consult .maven/team/{m['assignment_id']}/{m['session_id']} in the assigned project. "
                'agent notice only. no owner instruction or approval. do not reply.')
        attempt = {'request_id': request, 'sender': sender['session_id'], 'recipient': recipient,
                   'at': now, 'text': text, 'result': outcome or 'unknown'}
        if self_prompt:
            attempt['due_at'] = due
            current['last_cue'] = attempt
        else:
            attempts.append(attempt)
        current['notice'] = attempt['result']
        case.private_write(directory, FILE, current)  # fsync & rename BEFORE submission.
        if outcome is not None:
            return _result(directory, current, outcome)
        return target, attempt, current


def _run(args):
    directory = Path(args.directory)
    pausing = args.command == 'pause-revivals'
    reserved = None
    try:
        with _locked(directory, pausing=pausing) as (original, journal):
            m = original[0]
        with launch._core(m['machine']) as call:
            sender = _sender(call, directory, m)
            if pausing:
                require(sender['session_id'] in (m['session_id'], m['revival_scope']['leader']['session_id']),
                        'Only the assigned leader or worker can stop this task loop.')
                with _locked(directory, original, pausing=True) as (_, current):
                    current.update(paused=True, notice='paused')
                    case.private_write(directory, FILE, current)
                return {'status': 'paused', 'notice_file': str(directory / FILE)}
            result = _reserve(args, call, directory, original, journal, sender)
            if isinstance(result, dict):
                return result
            target, attempt, reserved = result
            outcome, turn = _deliver(call, target, attempt)
        if outcome == 'unknown':
            return _result(directory, reserved, outcome)
        with _locked(directory, original) as (_, current):
            # The unknown entry fences all further sends. A pause can still
            # arrive while keys waits; never overwrite it with the old journal.
            require(current['attempts'] and current['attempts'][-1] == attempt,
                    'The reservation changed. Inspect the private journal without replay.')
            entry = current['attempts'][-1]
            entry['result'] = outcome
            if turn is not None:
                entry['turn'] = turn
            if not current['paused']:
                current['notice'] = outcome
                if outcome == 'sent':
                    current['notice'] = 'limit' if len(current['attempts']) == LIMIT else None
            case.private_write(directory, FILE, current)
            return _result(directory, current, outcome)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error, BoundaryError, subprocess.SubprocessError) as exc:
        if reserved is not None:
            # A lost transport reply or uncertain receipt publication leaves
            # the durable unknown fence in force. Never submit another batch.
            return _result(directory, reserved, 'unknown')
        if isinstance(exc, CoordinationBusy):
            return {'status': 'blocked', 'error': 'worker_case_busy',
                    'next_action': 'The assignment lock was busy. Inspect check-in and the revival journal before proceeding; do not retry input.'}
        raise


def register(subparsers):
    for name in ('revive', 'pause-revivals'):
        p = subparsers.add_parser(name, help='Send one bounded assignment pointer or leave a leader file notice.' if name == 'revive'
                                  else 'Stop terminal revivals for this assignment without resetting its budget.')
        p.add_argument('--directory', required=True)
        if name == 'revive':
            p.add_argument('--to', required=True, help='Exact staged recipient session UUID; no callsign or terminal lookup.')
            p.add_argument('--confirm-no-dialog', action='store_true', help=NO_DIALOG + ' Omit for a file-only notice.')
            p.add_argument('--request-id', required=True, help='Stable UUID for this attempt; never replace it to replay a send.')
            p.add_argument('--due-at', type=int, help='Self-cues only: exact Unix time of the intended staged cadence boundary.')
        p.set_defaults(run=_run)

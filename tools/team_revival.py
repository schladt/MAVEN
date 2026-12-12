"""Assignment-local, one-way coordination. No message or receipt is owner authority."""
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time

from . import team_case as case, team_launch as launch, team_work as work
from .mcp.context import _enrollment
from .reconcile_records import record_uuid

FILE = 'revival.json'
HEADER = 'MAVEN-Team: '
LIMIT = 2
# Proposed guarded RPC, NOT an API of hc 0.1.23. Both advertisements are
# required on the same connection. No alias to terminal.send: an old core
# ignoring an extra parameter must never be able to perform an unsafe paste.
# The contract compares the exact foreground OMP session/process generation
# and expiry at submission, and refuses busy/draft/dialog/unknown immediately.
ATOMIC_METHOD = 'terminal.send_if_unchanged'
ATOMIC_IDLE = 'terminal.send_if_unchanged.omp_idle_empty_no_dialog.v1'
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


def _endpoint(call, terminal, home, profile, *, caller=False, cwd=None, session=None):
    row = call('terminal.get', terminal=_terminal(terminal))
    pid = row.get('pid')
    require(row.get('address') == terminal and row.get('state') == 'live' and type(row.get('created_ms')) is int
            and type(pid) is int and pid > 1 and (not caller or _caller_pid(pid)),
            'Cannot bind the exact live terminal process to this invocation.')
    scope = launch._safe_dir(Path(home) / '.agent-collective' / launch._profile(profile))
    if session is None:
        session = record_uuid(launch._record(scope / f'{pid}.json')['sessionId'])
    cwd = cwd or str(Path(row['cwd']).resolve(strict=True))
    require(launch.same_cwd(row.get('cwd'), cwd), 'The recorded terminal project no longer matches.')
    name = launch._peer({'omp_environment': {'HOME': home}, 'profile': profile, 'cwd': cwd,
                         'session_id': session, 'terminal': terminal}, pid)
    start = launch._process_start(pid)
    require(start, 'Cannot bind the exact live process generation.')
    return {'session_id': session, 'terminal': terminal, 'created_ms': row['created_ms'], 'pid': pid,
            'start': start, 'profile': profile, 'cwd': cwd, 'name': name}, row


def _leader(m, endpoint):
    identity = _enrollment(Path(m['home']), m['project_id'], endpoint['session_id'], 'leader')
    require(identity and identity['machine_id'] == m['machine'], 'No matching current leader seat for this assignment.')


def brief_metadata(brief):
    first = brief.split('\n', 1)[0]
    selected = first.startswith(HEADER)
    meta = work._decode(first[len(HEADER):].encode()) if selected else {}
    require(isinstance(meta, dict) and meta.keys() <= {'partners', 'recurring', 'required_clis'},
            'Invalid first-line MAVEN-Team brief metadata.')
    commands = launch.staged_clis(meta.get('required_clis', []))
    return meta, commands, selected and meta.keys() != {'required_clis'}


def stage(call, m, brief):
    """Called once while preparing the case, BEFORE the task claim. No name search."""
    meta, m['required_clis'], selected = brief_metadata(brief)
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
        _leader(m, leader)
    except (ValueError, KeyError, OSError, sqlite3.Error, subprocess.SubprocessError):
        # Ordinary file-based assignments need not have a Herdr-hosted leader.
        require(not selected, 'Stage MAVEN-Team metadata from the verified registered leader terminal on this core.')
        return None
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


def _observed(call, directory, m, session, *, caller=False):
    scope = m['revival_scope']
    if session == m['session_id']:
        row = launch._observed(call, m)
        require(row and row['state'] == 'live' and (not caller or _caller_pid(row.get('pid'))), 'Worker is not the exact live process.')
        name = launch._peer(m, row.get('pid'))
        path = launch._session_file(m)
        hello = work._current_hello(case.private_read(directory, 'hello.json'), m)
        require(hello and name == m['name'] == m['observed_name'] and path == m['session_file'] == hello['session_file'],
                'The worker needs its current verified assignment hello.')
        work.verify_context(m, path, hello['context_call_id'])
        start = launch._process_start(row['pid'])
        require(start, 'Cannot bind the exact live worker process generation.')
        return {'terminal': m['terminal'], 'name': name, 'session_id': session, 'start': start, 'profile': m['profile']}, row
    expected = next((e for e in [scope['leader'], *scope['partners']] if e['session_id'] == session), None)
    require(expected, 'The selected session is not in the staged assignment.')
    actual, row = _endpoint(call, expected['terminal'], m['omp_environment']['HOME'], expected['profile'], caller=caller,
                            cwd=expected['cwd'], session=session)
    require(actual == expected, 'Endpoint generation or session changed. Use files, not terminal input.')
    return actual, row


def _sender(call, directory, m):
    terminal = _terminal(os.environ.get('HC_TERMINAL_ID'))
    scope = m['revival_scope']
    _leader(m, scope['leader'])  # An explicit handover invalidates the original pair.
    candidates = [m, scope['leader'], *scope['partners']]
    matches = [c for c in candidates if c['terminal'] == terminal]
    require(len(matches) == 1, 'Sender is not a unique staged assignment member.')
    return _observed(call, directory, m, matches[0]['session_id'], caller=True)[0]


def _deliver(call, sender, target, row, attempt, expires):
    status, foreground = row.get('status'), row.get('foreground')
    if (not isinstance(status, dict) or status.get('state') not in ('idle', 'working', 'blocked', 'done', 'error')
            or not isinstance(foreground, dict) or foreground.get('pid') != row['pid']):
        return 'input_unknown'
    if status['state'] != 'idle' or status.get('kind'):
        return 'not_idle'
    # Never infer atomic input safety from status, screen, a version number,
    # a client-side schema, or a caller-controlled CLI or environment option.
    if ATOMIC_IDLE not in call.features or ATOMIC_METHOD not in call.methods:
        return 'file_only'
    try:
        expected = {'created_ms': row['created_ms'], 'pid': row['pid'], 'start': target['start'],
                    'session_id': target['session_id'], 'profile': target['profile']}
        receipt = call(ATOMIC_METHOD, terminal=target['terminal'], caller=sender['terminal'], text=attempt['text'],
                       expected=expected, expires_at=expires, request_id=attempt['request_id'])
    except launch.CoreError as exc:
        if exc.kind in ('blocked', 'status_mismatch', 'finished', 'not_found', 'precondition_failed'):
            return 'input_refused'
        raise
    # A send receipt proves submission, not processing, owner intent or approval.
    if (isinstance(receipt, dict) and receipt.get('sent') is True and receipt.get('request_id') == attempt['request_id']
            and receipt.get('session_id') == target['session_id'] and type(receipt.get('turn')) is int and receipt['turn'] >= 0):
        attempt['turn'] = receipt['turn']
        return 'sent'
    return 'unknown'


def _result(directory, journal, outcome, *, repeated=False):
    return {'status': 'sent' if outcome == 'sent' else 'unknown' if outcome == 'unknown' else 'blocked',
            'outcome': outcome, 'duplicate_request': repeated, 'used': len(journal['attempts']), 'limit': LIMIT,
            'notice_file': str(directory / FILE), 'next_action': NOTICE, 'owner_authority': False}


def _run(args):
    directory = Path(args.directory)
    with case.case_lock(directory.parent), case.case_lock(directory), case.bound_case(directory, active=True) as m:
        require(m.get('revival_scope') and m['state'] == 'ready' and not any(os.path.lexists(p) for p in
                (directory / 'report.json', directory / 'close-evidence.json', directory.parent / (directory.name + '.close.json'))),
                'Use file check-in: no active, ready, staged revival assignment.')
        work._scope(directory, m)
        journal = case.private_read(directory, FILE)  # Never initialize on use, including after a lost result.
        summary(journal, m)
        with launch._core(m['machine']) as call:
            sender = _sender(call, directory, m)
            if args.command == 'pause-revivals':
                require(sender['session_id'] in (m['session_id'], m['revival_scope']['leader']['session_id']),
                        'Only the assigned leader or worker can stop this task loop.')
                journal.update(paused=True, notice='paused')
                case.private_write(directory, FILE, journal)
                return {'status': 'paused', 'notice_file': str(directory / FILE)}
            request, recipient = record_uuid(args.request_id), record_uuid(args.to)
            scope = m['revival_scope']
            require(recipient in {m['session_id'], scope['leader']['session_id'], *(p['session_id'] for p in scope['partners'])},
                    'Recipient is not the assigned leader, worker or a partner named in the original brief.')
            attempts = journal['attempts']
            last_cue = journal['last_cue']
            self_prompt = sender['session_id'] == recipient
            require(self_prompt == (args.due_at is not None), 'Only a scheduled self-cue takes --due-at, its exact assigned Unix boundary.')
            for a in [*attempts, *([last_cue] if last_cue is not None else [])]:
                if a['request_id'] == request:
                    require((a['sender'], a['recipient'], a.get('due_at')) == (sender['session_id'], recipient, args.due_at),
                            'Request ID already used for another pair or cycle.')
                    return _result(directory, journal, a['result'], repeated=True)
            if journal['paused']:
                return _result(directory, journal, 'paused')
            if not self_prompt and len(attempts) >= LIMIT:
                if journal['notice'] != 'limit':
                    journal['notice'] = 'limit'
                    case.private_write(directory, FILE, journal)
                return _result(directory, journal, 'limit')
            if any(a['result'] == 'unknown' for a in attempts) or last_cue and last_cue['result'] == 'unknown':
                return _result(directory, journal, 'unknown')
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
                if last_cue and last_cue['due_at'] >= due:
                    return _result(directory, journal, 'cycle_already_used')
                expires = min(due + cadence, loop['stop_at'])
            prefix = f"[agent via Herdr: {sender['name']}, assignment {m['assignment_id']}]"
            text = (prefix + ' Consult the staged assignment files at ' + json.dumps(str(directory), ensure_ascii=True)
                    + '. Agent notice only; no owner instruction or approval. Do not reply.')
            a = {'request_id': request, 'sender': sender['session_id'], 'recipient': recipient, 'at': now, 'text': text, 'result': 'unknown'}
            if self_prompt:
                a['due_at'] = due
                journal['last_cue'] = a
            else:
                attempts.append(a)
            journal['notice'] = 'unknown'
            case.private_write(directory, FILE, journal)  # fsync & rename BEFORE any possible submission.
            try:
                if m['session_id'] not in (sender['session_id'], recipient):
                    _observed(call, directory, m, m['session_id'])
                target, row = _observed(call, directory, m, recipient)
            except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
                outcome = 'endpoint_unavailable'
            else:
                try:
                    if self_prompt and not due <= time.time() < expires:
                        outcome = 'cycle_stopped'
                    else:
                        outcome = _deliver(call, sender, target, row, a, expires)
                except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
                    outcome = 'unknown'  # Never replay a transport failure, even with a new request ID.
            a['result'] = outcome
            journal['notice'] = 'limit' if len(attempts) == LIMIT and outcome == 'sent' else (None if outcome == 'sent' else outcome)
            case.private_write(directory, FILE, journal)
            return _result(directory, journal, outcome)


def register(subparsers):
    for name in ('revive', 'pause-revivals'):
        p = subparsers.add_parser(name, help='Send one bounded assignment pointer or leave a leader file notice.' if name == 'revive'
                                  else 'Stop terminal revivals for this assignment without resetting its budget.')
        p.add_argument('--directory', required=True)
        if name == 'revive':
            p.add_argument('--to', required=True, help='Exact staged recipient session UUID; no callsign or terminal lookup.')
            p.add_argument('--request-id', required=True, help='Stable UUID for this attempt; never replace it to replay a send.')
            p.add_argument('--due-at', type=int, help='Self-cues only: exact Unix time of the intended staged cadence boundary.')
        p.set_defaults(run=_run)

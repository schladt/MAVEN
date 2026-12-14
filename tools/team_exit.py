"""A supervised, one-terminal OMP handback. Named keys do not reserve the terminal."""
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
from uuid import uuid4

from . import team_case as case, team_launch as launch, team_revival as revival, team_work as work
from .reconcile_records import digest, record_uuid

SOURCES = ('nexus-mac-leader', 'mcode-mac-leader')
_RECOVERY = ('Keep the worker and evidence. Inspect the exact core, terminal, foreground OMP session and holds. '
             'Do not send a prompt, interrupt, kill, or repeat keys. If input was attempted, use exit --verify only.')


def require(ok, message):
    if not ok:
        raise case.TeamInputError(message)


def _holds(directory):
    name = record_uuid(directory.name) + '.exit-holds.json'
    try:
        doc = case.private_read(directory.parent, name)
    except FileNotFoundError:
        return {'assignment_id': record_uuid(directory.parent.name), 'session_id': directory.name, 'revision': 0, 'sources': []}
    require(isinstance(doc, dict) and doc.get('assignment_id') == directory.parent.name and doc.get('session_id') == directory.name
            and type(doc.get('revision')) is int and doc['revision'] > 0 and isinstance(doc.get('sources'), list)
            and all(s in SOURCES for s in doc['sources']) and doc['sources'] == sorted(set(doc['sources'])),
            'Inspect the original private hold record. Do not exit or clean up with unknown hold state.')
    return doc


def active_holds(directory):
    """Read under the assignment parent lock, including during partial native cleanup."""
    return tuple(_holds(directory)['sources'])


def _set_hold(directory, source, release):
    # Retain holds beside the close receipt. A late hold/release must not change
    # files already pinned for purge or depend on the continued existence of those files.
    if os.path.lexists(directory / 'manifest.json'):
        with case.case_lock(directory):
            case.load_case(directory)
    else:
        from . import team_close
        from .turn_memory import LocalApplication
        receipt = json.loads(case.private_bytes(directory.parent, directory.name + '.close.json', 32 * 1024 * 1024))
        app = LocalApplication()
        try:
            team_close._binding(directory, app, receipt)
        finally:
            app.close()
    doc = _holds(directory)
    sources = set(doc['sources'])
    if (source in sources) == release:
        if release:
            sources.remove(source)
        else:
            sources.add(source)
        doc.update(revision=doc['revision'] + 1, sources=sorted(sources))
        case.private_write(directory.parent, directory.name + '.exit-holds.json', doc)
    return {'status': 'hold' if sources else 'released', 'holds': sorted(sources), 'next_action':
            'Stop. Wait for explicit release from every listed issuer.' if sources else
            'Reassess the exact case. For a live worker obtain a new exit request and readiness; never replay attempted input.'}


def _leader(call, directory, m):
    require(os.environ.get('HC_TERMINAL_ID') != m.get('terminal'), 'Do not issue leader exit commands from the target worker terminal.')
    if m.get('revival_scope'):
        sender = revival._sender(call, directory, m)
        require(sender == m['revival_scope']['leader'], 'Use the original registered leader; never exit a worker from a partner terminal.')


def _snapshot(directory, m, row, task_state, *, worker=False, preview_outputs=False):
    ev = work.read_evidence(directory, m, preview_outputs=preview_outputs)
    p = ev.get('report_publication', {})
    require(p.get('status') == 'published' and isinstance(p.get('sha256'), str) and re.fullmatch('[a-f0-9]{64}', p['sha256'])
            and ev['hello'] and ev['report'], 'Obtain a checked-in, command-published final report and current worker hello before exit.')
    report = work.require_handback(ev)
    addendum = ev.get('output_addendum')
    if preview_outputs:
        # Only accept pins independently observed on disk. Ordinary close still
        # reviews later changes; do not rehash large outputs on every status call.
        from .team_close import _output_pin, _retained_path
        require(all(_output_pin(_retained_path(directory, m, o['path'])) == o['sha256'] for o in report['outputs']),
                'A reported or journal-pinned output is missing or changed. Do not accept the addendum.')
    require(task_state in ('in_progress', 'completed') or ev['report']['verdict'] in ('incomplete', 'blocked'),
            'A paused assignment needs a published incomplete or blocked handback. Do not send exit input.')
    pid = row.get('pid')
    if worker:
        work._worker_terminal(directory, m)
        require(revival._caller_pid(pid), 'Run readiness from the exact assigned OMP worker process tree.')
    require(launch._peer(m, pid) == m['name'] == m.get('observed_name') and
            launch._session_file(m) == m.get('session_file') == ev['hello']['session_file'],
            'The live collective name or native session differs from the verified worker hello.')
    work.verify_context(m, m['session_file'], ev['hello']['context_call_id'])
    start = launch._process_start(pid)
    require(start, 'The live worker process generation cannot be verified.')
    return {k: m[k] for k in (*work.IDS, 'machine', 'profile', 'terminal', 'terminal_created_at', 'session_file', 'name')} | {
        'launch_id': m.get('launch_id'), 'pid': pid, 'start': start, 'report_sha256': p['sha256'],
        'context_call_id': ev['hello']['context_call_id'],
        **({'output_addendum_sha256': digest(addendum)} if addendum else {})}, addendum


def _terminal_turn(row):
    state = row.get('status') or {}
    require(state.get('state') in ('working', 'idle', 'done') and not state.get('kind') and
            type(row.get('turn')) is int and row['turn'] >= 0,
            'The worker turn is blocked or unknown. Inspect the original worker before requesting fresh readiness.')
    return state['state'], row['turn']


def _observe(directory, m, call):
    row = launch._observed(call, m)
    require(row is not None, 'The exact worker terminal is absent, not verified finished. Inspect without sending input.')
    if row['state'] == 'finished':
        return {'status': 'finished', 'terminal': m['terminal'], 'next_action': 'maven-team close --directory ' + shlex.quote(str(directory))}
    return {'status': 'incomplete', 'terminal': m['terminal'], 'next_action':
            'The exact terminal is live, not finished. Inspect it without input; rerun exit --verify. Never repeat attempted keys.'}


def _sequence(args, directory, m, call, revision, task_pin, task_state):
    ready = args.command == 'ready-to-exit'
    request = m.get('exit_request')
    if not ready:
        _leader(call, directory, m)
    checking = not ready and args.status
    if not ready and (args.verify or checking and request and request['phase'] == 'attempted'):
        if request:
            require(all(request['target'][k] == m.get(k) for k in (*work.IDS, 'terminal', 'terminal_created_at', 'machine', 'launch_id')),
                    'The requested launch generation changed. Reassess the original case; do not close a replacement.')
        return _observe(directory, m, call)
    require(m['state'] == 'ready' and not os.path.lexists(directory.parent / (directory.name + '.close.json')),
            'Use the original verified ready case, not a stopped, resumed without hello, or closing case.')
    require(not request or request['phase'] != 'attempted', 'One input attempt was already reserved. Never replay, even with a new request. Use exit --verify.')
    row = launch._observed(call, m)
    require(row and row['state'] == 'live', 'Do not send input: inspect this terminal using exit --verify.')
    if not ready and (args.request or args.review_output_pins):
        target, addendum = _snapshot(directory, m, row, task_state,
                                    preview_outputs=args.review_output_pins or args.accept_output_pins is not None)
        if args.review_output_pins:
            return {'status': 'preview', 'addendum': addendum, 'review_sha256': target['output_addendum_sha256']}
        if args.accept_output_pins is not None:
            require(args.accept_output_pins == target['output_addendum_sha256'],
                    'Output review digest changed. Inspect a fresh --review-output-pins preview.')
            if not os.path.lexists(directory / work.OUTPUT_ADDENDUM):
                case.private_create(directory, work.OUTPUT_ADDENDUM, addendum)
            m['reviewed_outputs_sha256'] = target['output_addendum_sha256']
        request = {'id': str(uuid4()), 'target': target, 'task_sha256': task_pin, 'hold_revision': revision, 'phase': 'requested'}
        m['exit_request'] = request
        case.save_case(directory, m)
        return {'status': 'exit_requested', 'request_id': request['id'], 'terminal': m['terminal'],
                'next_action': 'Ask this worker via the existing handback channel to confirm this request; wait for ready-to-exit. No prompt was sent.'}
    require(request and (checking or args.request_id == request['id']) and request['hold_revision'] == revision,
            'A fresh leader request for this assignment is required. Never reuse pre-hold or superseded readiness.')
    require(request['task_sha256'] == task_pin, 'The assignment task changed. Review the current task and obtain a new request and worker confirmation.')
    target, _ = _snapshot(directory, m, row, task_state, worker=ready)
    require(request['target'] == target, 'The session, launch, role hello or published report changed. Reassess with a new request.')
    state, turn = _terminal_turn(row)
    if ready:
        require(args.nothing_pending, 'Confirm work stopped and all pending work was handed back; otherwise stay live.')
        # Herdr increments turn on departure from working. A worker's final bash
        # call normally runs before that transition. Do not accept a later turn.
        settled = turn + (state == 'working')
        require(request['phase'] == 'requested' or request['phase'] == 'ready' and request['settled_turn'] == settled,
                'That readiness is stale. Ask the leader for a new request; do not renew it silently.')
        if request['phase'] == 'requested':
            request.update(phase='ready', settled_turn=settled, nothing_pending=True)
            case.save_case(directory, m)
        return {'status': 'ready_to_exit', 'request_id': request['id'], 'terminal': m['terminal'],
                'report_sha256': target['report_sha256'], 'next_action': 'End this turn. Do not type or take new work; tell the leader immediately if anything changes.'}
    if checking and request['phase'] == 'requested':
        return {'status': 'incomplete', 'request_id': request['id'], 'next_action':
                'The worker has not confirmed this request. Wait without typing. Recheck exit --status.'}
    require(request['phase'] == 'ready' and request['nothing_pending'] is True,
            'Wait for the exact worker’s ready-to-exit confirmation before attempting input.')
    if not checking:
        require(args.confirm_no_dialog and args.confirm_no_hold,
                'Check both hold sources and confirm the regular OMP editor has focus with no dialog. Prompt text is not owner input.')
    # Same verified core connection throughout. We cannot exclude an external key,
    # message, or dialog between get and keys. The supervising leader must do so.
    row = launch._observed(call, m)
    require(row and row['state'] == 'live' and _terminal_turn(row) in (('idle', request['settled_turn']), ('done', request['settled_turn']))
            and row.get('pid') == target['pid'] and (row.get('foreground') or {}).get('pid') == target['pid']
            and launch._process_start(target['pid']) == target['start'],
            'The worker changed turns, is busy, or lost foreground. Do not type. Reassess and obtain fresh worker readiness.')
    if checking:
        return {'status': 'ready_to_exit', 'request_id': request['id'], 'terminal': m['terminal'],
                'report_sha256': target['report_sha256'], 'next_action': 'Check for both named holds and a dialog before issuing exit. No input was sent.'}
    require('terminal.keys' in call.methods, 'This core did not advertise named keys. No input was attempted. '
            'Use a supported Herdr core with the original worker, or supervise the exact idle OMP prompt in person after fresh readiness and no holds.')
    request['phase'] = 'attempted'  # fsync BEFORE any terminal input, including a lost response.
    case.save_case(directory, m)
    try:
        call('terminal.keys', terminal=m['terminal'], keys=revival.editor_keys('/exit'))
        return _observe(directory, m, call)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return {'status': 'unknown', 'terminal': m['terminal'], 'next_action':
                'Exit input may already have arrived. Do not retry, even with a fresh request. Inspect without input: '
                'maven-team exit --directory ' + shlex.quote(str(directory)) + ' --verify'}


def _run(args):
    ready = args.command == 'ready-to-exit'
    directory = Path(args.directory)
    try:
        if not ready:
            require(args.accept_output_pins is None or args.request, 'Use --accept-output-pins only with --request.')
        require(directory == directory.resolve() and directory.is_absolute() and directory.parent.parent.name == 'team'
                and directory.parent.parent.parent.name == '.maven', 'Select the exact absolute private assignment/session path.')
        record_uuid(directory.name)
        record_uuid(directory.parent.name)
        with case.case_lock(directory.parent):
            if not ready and (args.hold or args.release_hold):
                return _set_hold(directory, args.hold or args.release_hold, bool(args.release_hold))
            holds = _holds(directory)
            if holds['sources']:
                return {'status': 'hold', 'holds': holds['sources'], 'next_action': 'Stop the entire sequence. Wait for explicit release by every listed issuer.'}
            with case.case_lock(directory), case.exit_case(directory, observe=not ready and args.verify) as (m, task_pin, task_state):
                with launch._core(m['machine']) as call:
                    return _sequence(args, directory, m, call, holds['revision'], task_pin, task_state)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as exc:
        return {'status': 'blocked', 'error': 'worker_exit_stopped',
                'next_action': str(exc) if isinstance(exc, (case.TeamInputError, work.EvidenceError)) else _RECOVERY}


def register(subparsers):
    leader = subparsers.add_parser('exit', help='Request, supervise or verify one exact worker exit. Never paste, interrupt or kill.',
                                   description='Supervise one worker at a time; do not loop or run exits concurrently. The local lock '
                                               'is per assignment, not a fleet-wide lock. No command watches holds in other sessions.')
    leader.add_argument('--directory', required=True)
    mode = leader.add_mutually_exclusive_group(required=True)
    mode.add_argument('--request', action='store_true', help='Stage a fresh file-only request; invalidates prior readiness.')
    mode.add_argument('--request-id', help='Supervise one confirmed request: replace editor text and type /exit once.')
    mode.add_argument('--status', action='store_true', help='Check current request, worker confirmation and settled state without typing.')
    mode.add_argument('--review-output-pins', action='store_true', help='Preview the missing journal output pins for a published partial report; no exit or write.')
    leader.add_argument('--accept-output-pins', metavar='REVIEW_SHA256', help='With --request, accept only the exact reviewed legacy output addendum.')
    mode.add_argument('--verify', action='store_true', help='Read-only: only finished permits normal close.')
    mode.add_argument('--hold', choices=SOURCES, help='Record a received stop from this source; do not infer release.')
    mode.add_argument('--release-hold', choices=SOURCES, help='Relay an explicit release from this exact issuer; requires fresh readiness.')
    leader.add_argument('--confirm-no-dialog', action='store_true', help=revival.NO_DIALOG)
    leader.add_argument('--confirm-no-hold', action='store_true', help='I checked for current Nexus and maven-code holds; neither has stopped this sequence.')
    worker = subparsers.add_parser('ready-to-exit', help='Confirm one final published handback from inside the exact worker.')
    worker.add_argument('--directory', required=True)
    worker.add_argument('--request-id', required=True)
    worker.add_argument('--nothing-pending', action='store_true', required=True)
    for parser in (leader, worker):
        parser.set_defaults(run=_run)

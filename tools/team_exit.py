"""A supervised, one-terminal OMP handback. Named keys do not reserve the terminal."""
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import re
import shlex
from types import SimpleNamespace
from uuid import uuid4

from . import address_local, fleet_presence, team_policy
from . import team_case as case, team_launch as launch, team_revival as revival, team_work as work
from .address_names import canonical_name, machine_id
from .coordination import CoordinationBusy
from .reconcile_records import digest, record_uuid

_RESERVED = object()
_FAILURES = (*fleet_presence.UNAVAILABLE, AttributeError, CoordinationBusy)
_RECOVERY = ('Keep the worker and evidence. Inspect the exact core, terminal, foreground OMP session and holds. '
             'Do not send a prompt, interrupt, kill, or repeat keys. If input was attempted, use exit --verify only.')


def require(ok, message):
    if not ok:
        raise case.TeamInputError(message)


def _source(name):
    if not isinstance(name, str):
        return False
    parts = name.rsplit('-', 2)
    return len(parts) == 3 and name == canonical_name(parts[0], parts[1])


def _issuer(m, seat):
    return {'project_id': m['project_id'], 'machine': m['machine'], 'session_id': seat[0], 'generation': seat[1]}


def _valid_issuer(value):
    return (isinstance(value, dict) and record_uuid(value['project_id']) and machine_id(value['machine'])
            and record_uuid(value['session_id']) and type(value['generation']) is int and value['generation'] >= 0)


def _holds(directory):
    name = record_uuid(directory.name) + '.exit-holds.json'
    try:
        doc = case.private_read(directory.parent, name)
    except FileNotFoundError:
        return {'assignment_id': record_uuid(directory.parent.name), 'session_id': directory.name,
                'revision': 0, 'sources': [], 'issuers': {}}
    require(isinstance(doc, dict) and doc.get('assignment_id') == directory.parent.name and doc.get('session_id') == directory.name
            and type(doc.get('revision')) is int and doc['revision'] > 0 and isinstance(doc.get('sources'), list)
            and all(_source(s) for s in doc['sources']) and doc['sources'] == sorted(set(doc['sources'])),
            'Inspect the original private hold record. Do not exit or clean up with unknown hold state.')
    # Legacy stops carry only a name. Never infer a session from that label or
    # silently convert an existing stop into one owned by the current caller.
    if 'issuers' not in doc:
        doc['issuers'] = dict.fromkeys(doc['sources'])
    require(isinstance(doc['issuers'], dict) and doc['issuers'].keys() == set(doc['sources'])
            and all(v is None or _valid_issuer(v) for v in doc['issuers'].values()),
            'Inspect the original issuer receipts. Do not act on ambiguous holds.')
    return doc


def active_holds(directory):
    """Read under the assignment parent lock, including during partial native cleanup."""
    return tuple(_holds(directory)['sources'])


@contextmanager
def _hold_case(directory):
    # Holds live beside the receipt, not inside the tree pinned for purge.
    with case.case_lock(directory.parent):
        if os.path.lexists(directory / 'manifest.json'):
            with case.case_lock(directory), case.bound_case(directory) as m:
                yield m
        else:
            from . import team_close
            from .turn_memory import LocalApplication
            receipt = json.loads(case.private_bytes(directory.parent, directory.name + '.close.json', 32 * 1024 * 1024))
            with closing(LocalApplication()) as app:
                yield team_close._binding(directory, app, receipt)


def _set_hold(directory, args):
    release = args.release_hold is not None
    with _hold_case(directory) as m:
        name = canonical_name(m['slug'], m['nickname'])
        if release:
            prior_holds = _holds(directory)
    # Never challenge a live process under project, assignment or seat locks.
    with launch._core(m['machine']) as call:
        seat = _leader(call, directory, m, automatic=False, release=release)
    require(seat, 'Record or release a hold from the registered leader for this project and machine.')
    actor = _issuer(m, seat)
    with _hold_case(directory) as current, _reservation(m, seat, False):
        require(current == m, 'The assignment changed. Inspect the original worker and holds.')
        doc = _holds(directory)
        issuers = doc['issuers']
        if release:
            require(doc == prior_holds, 'The hold receipt changed. Inspect it and obtain the exact issuer’s release.')
            source = args.release_hold
            require(source in issuers, 'Select an exact outstanding issuer. Never infer a release.')
            prior = issuers[source]
            if prior is not None and prior != actor:
                require(prior == dict(actor, generation=args.issued_generation)
                        and prior['generation'] < actor['generation'],
                        'Only the original issuing session can release this hold. After explicit handover back, '
                        'verify the original instruction and supply --issued-generation from the hold receipt.')
                doc.setdefault('returned_releases', []).append(
                    dict(source=source, issued=prior, released_by=actor, revision=doc['revision'] + 1))
            else:
                require(args.issued_generation is None, 'Use --issued-generation only for a returned issuer.')
            del issuers[source]
        else:
            require(args.hold is True or args.hold == name, 'Use --hold for your own registered project and machine only.')
            if name in issuers:
                return _held(doc)
            issuers[name] = actor
        doc.update(revision=doc['revision'] + 1, sources=sorted(issuers))
        case.private_write(directory.parent, directory.name + '.exit-holds.json', doc)
        if issuers:
            return _held(doc)
        return {'status': 'released', 'holds': [], 'next_action':
                'Reassess the exact case. For a live worker obtain a new exit request and readiness; never replay attempted input.'}


def _dispatch(m):
    from .fleet_dispatch import assignment_leader
    if m.get('fleet_launch'):
        return assignment_leader(m['machine'], m['project_id'], m['assignment_id'])


def _staged(m):
    if m.get('revival_scope'):
        leader = m['revival_scope']['leader']
        return leader['session_id'], leader.get('generation', 0)


def _leader(call, directory, m, automatic, *, release=False):
    terminal = os.environ.get('HC_TERMINAL_ID')
    require(terminal != m.get('terminal'), 'Do not issue leader exit commands from the target worker terminal.')
    original = _dispatch(m)
    require(original or not automatic, 'Only an original Fleet dispatch can start automatic exit supervision.')
    expected = original or _staged(m)
    if not expected or release:
        seat = fleet_presence.registered_seat(Path(m['home']), m['machine'], m['project_id'])
        if not expected and not seat:
            require(not m.get('route') and not os.environ.get('MAVEN_FLEET_INSTANCE'),
                    'Use the registered leader for the exact project and machine, not a different Fleet session.')
            return None  # An unclaimed, manually supervised assignment.
        require(seat and (not expected or seat[0] == expected[0] and seat[1] >= expected[1]),
                'Use the original registered leader of this assignment.')
    else:
        seat = expected
    require(not team_policy.is_worker() and not os.environ.get('MAVEN_TEAM_DIRECTORY')
            and not os.environ.get('MAVEN_MCP_TEAM_DIRECTORY'), 'Supervise this assignment from its registered leader.')
    if not original and expected == seat:
        sender = revival._sender(call, directory, m)
        require(sender == m['revival_scope']['leader'], 'Use the original registered leader; never exit a worker from a partner terminal.')
    else:
        # Dispatch pins the seat across a restart; an unstaged manual worker
        # may have a different profile but cannot belong to another project.
        sender = fleet_presence.endpoint(call, m['machine'], terminal, caller=True)
        require(sender and sender['role'] == 'leader' and sender['machine_id'] == m['machine']
                and (sender['session_id'], sender['generation']) == seat and sender['session_id'] != m['session_id']
                and sender['project_id'] == m['project_id'] and sender['cwd'] == m['cwd']
                and (not original or sender['profile'] == m['profile'])
                and (not m.get('revival_scope') or _staged(m) == expected),
                'Use the original registered Fleet leader and seat generation for this assignment.')
    return seat


def _request_seat(m, request):
    if 'leader' not in request:
        # Old requests have a verifiable owner only when the assignment itself
        # pins one. Never let a newly registered seat adopt manual readiness.
        return _dispatch(m) or _staged(m)
    leader = request['leader']
    if leader is not None:
        require(_valid_issuer(leader) and leader['project_id'] == m['project_id'] and leader['machine'] == m['machine'],
                'Inspect the original exit request and registered leader.')
        return leader['session_id'], leader['generation']


@contextmanager
def _reservation(m, seat, automatic):
    from .fleet_dispatch import _open
    # Exclude handover, including handover away and back, through the local
    # request/attempt fsync. Never hold the seat across a Herdr call.
    with closing(_open(Path(m['home']))) as db:
        db.execute('BEGIN IMMEDIATE')
        if seat is None:
            require(not db.execute('SELECT 1 FROM leaders WHERE machine=? AND project=?',
                                   (m['machine'], m['project_id'])).fetchone(),
                    'A registered leader must request fresh readiness for this project and machine.')
        else:
            require(address_local.seat_generation(db, m['machine'], m['project_id'], seat[0]) == seat[1],
                    'The Fleet leader seat changed. Preserve the worker and inspect the original assignment.')
        if automatic:
            require(db.execute("SELECT 1 FROM workers WHERE machine=? AND project=? AND assignment=? AND session=? "
                               "AND number=? AND state='active'",
                               (m['machine'], m['project_id'], m['assignment_id'], m['session_id'], m['number'])).fetchone(),
                    'Preserve the retained worker. Its original active Fleet reservation is unavailable.')
        yield


def _review_outputs(directory, m):
    # Hash retained deliverables outside the assignment and project locks. At
    # acceptance, compare the addendum (including report and journal pins) again.
    from .team_close import _output_pin, _retained_path
    with case.case_lock(directory):
        ev = work.read_evidence(directory, m, preview_outputs=True)
    report = work.require_handback(ev)
    require(all(_output_pin(_retained_path(directory, m, o['path'])) == o['sha256'] for o in report['outputs']),
            'A reported or journal-pinned output is missing or changed. Do not accept the addendum.')
    return digest(ev['output_addendum'])


def _snapshot(directory, m, live, hello, task_state, *, preview_outputs, automatic):
    ev = work.read_evidence(directory, m, preview_outputs=preview_outputs)
    p = ev.get('report_publication', {})
    require(p.get('status') == 'published' and isinstance(p.get('sha256'), str) and re.fullmatch('[a-f0-9]{64}', p['sha256'])
            and ev['hello'] and ev['report'], 'Obtain a checked-in, command-published final report and current worker hello before exit.')
    require(ev['hello'] == hello, 'The verified worker hello changed. Reassess the original launch.')
    report = work.require_handback(ev)
    if automatic:
        require(report['verdict'] == 'complete', 'Keep this worker for review of its partial handback.')
        require(all(event['status'] == 'confirmed' for event in ev['journal']),
                'An action is not confirmed. Keep the worker and verify the evidence without repeating work.')
    addendum = ev.get('output_addendum')
    require(task_state in ('in_progress', 'completed') or ev['report']['verdict'] in ('incomplete', 'blocked'),
            'A paused assignment needs a published incomplete or blocked handback. Do not send exit input.')
    return {k: m[k] for k in (*work.IDS, 'machine', 'profile', 'terminal', 'terminal_created_at', 'session_file', 'name')} | {
        'launch_id': m.get('launch_id'), 'pid': live['pid'], 'start': live['start'], 'report_sha256': p['sha256'],
        **({'conversation_id': m['conversation_id']} if launch.is_agy(m) else {}),
        'context_call_id': ev['hello']['context_call_id'],
        **({'output_addendum_sha256': digest(addendum)} if addendum else {})}, addendum


def _turn_observation(m, row, live):
    if not launch.is_agy(m):
        return row
    # Herdr's editor state describes omp, not interactive Antigravity.
    # The supervisor binds the child, process group, turn and native status.
    foreground = live['foreground_pid']
    require(type(foreground) is int and foreground > 0 and row.get('pid') == live['pid']
            and (row.get('foreground') or {}).get('pid') == foreground,
            'Antigravity no longer owns this foreground. Verify the supervisor and original child without typing.')
    return {**row, 'turn': live['turn'], 'status': {'state': live['status']}, 'verified_foreground': foreground}


def _in_foreground(m, row, identity):
    expected = row['verified_foreground'] if launch.is_agy(m) else identity['pid']
    return (row.get('foreground') or {}).get('pid') == expected


def _terminal_turn(row):
    state = row.get('status') or {}
    require(state.get('state') in ('working', 'idle', 'done') and not state.get('kind') and
            type(row.get('turn')) is int and row['turn'] >= 0,
            'The worker turn is blocked or unknown. Inspect the original worker before requesting fresh readiness.')
    return state['state'], row['turn']


def _observation(directory, m, row):
    require(row is not None, 'The exact worker terminal is absent, not verified finished. Inspect without sending input.')
    if row['state'] == 'finished':
        return {'status': 'finished', 'terminal': m['terminal'], 'next_action': 'maven-fleet close --directory ' + shlex.quote(str(directory))}
    return {'status': 'incomplete', 'terminal': m['terminal'], 'next_action':
            'The exact terminal is live, not finished. Inspect it without input; rerun exit --verify. Never repeat attempted keys.'}


def _requested(m, request):
    action = ('Use exit --notify with this request ID for the Herdr readiness message. Check exit --status before manual exit.'
              if launch.is_agy(m) else
              'Ask this worker via the existing handback channel to confirm this request; wait for ready-to-exit. No prompt was sent.')
    return {'status': 'exit_requested', 'request_id': request['id'], 'terminal': m['terminal'], 'next_action': action}


def _advance(args, directory, m, row, revision, task_pin, target, addendum, seat):
    """Local state transition only. No other result permits terminal input."""
    ready = args.command == 'ready-to-exit'
    checking = not ready and args.status
    request = m.get('exit_request')
    if not ready and (args.request or args.review_output_pins):
        if args.review_output_pins:
            return {'status': 'preview', 'addendum': addendum, 'review_sha256': target['output_addendum_sha256']}
        if args.accept_output_pins is not None:
            require(args.accept_output_pins == target['output_addendum_sha256'],
                    'Output review digest changed. Inspect a fresh --review-output-pins preview.')
            if not os.path.lexists(directory / work.OUTPUT_ADDENDUM):
                case.private_create(directory, work.OUTPUT_ADDENDUM, addendum)
            m['reviewed_outputs_sha256'] = target['output_addendum_sha256']
        request = {'id': str(uuid4()), 'target': target, 'task_sha256': task_pin, 'hold_revision': revision,
                   'leader': _issuer(m, seat) if seat else None, 'phase': 'requested'}
        m['exit_request'] = request
        case.save_case(directory, m)
        return _requested(m, request)
    require(request and (checking or args.request_id == request['id']) and request['hold_revision'] == revision,
            'A fresh leader request for this assignment is required. Never reuse pre-hold or superseded readiness.')
    require(request['task_sha256'] == task_pin, 'The assignment task changed. Review the current task and obtain a new request and worker confirmation.')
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
        if args.command == 'supervise' or args.notify:
            return _requested(m, request)
        return {'status': 'incomplete', 'request_id': request['id'], 'next_action':
                'The worker has not confirmed this request. Wait without typing. Recheck exit --status.'}
    require(request['phase'] == 'ready' and request['nothing_pending'] is True,
            'Wait for the exact worker’s ready-to-exit confirmation before attempting input.')
    if not checking:
        require(args.confirm_no_dialog and args.confirm_no_hold,
                'Check all holds and confirm the regular OMP editor has focus with no dialog. Prompt text is not owner input.')
    require(state in ('idle', 'done') and turn == request['settled_turn']
            and _in_foreground(m, row, target),
            'The worker changed turns, is busy, or lost foreground. Do not type. Reassess and obtain fresh worker readiness.')
    if launch.is_agy(m):
        require(checking, 'Antigravity requires supervised native exit. Never use omp keys.')
        return {'status': 'ready_to_exit', 'request_id': request['id'], 'terminal': m['terminal'],
                'report_sha256': target['report_sha256'], 'next_action':
                'Verify no holds or dialogs. Supervise the exact native Antigravity exit in person, then use exit --verify. No keys sent.'}
    if checking:
        return {'status': 'ready_to_exit', 'request_id': request['id'], 'terminal': m['terminal'],
                'report_sha256': target['report_sha256'], 'next_action': 'Check for holds and a dialog before issuing exit. No input was sent.'}
    request['phase'] = 'attempted'  # fsync BEFORE any terminal input, including a lost response.
    case.save_case(directory, m)
    return _RESERVED


def _held(holds):
    return {'status': 'hold', 'holds': holds['sources'], 'issuers': holds['issuers'],
            'next_action': 'Stop the entire sequence. Wait for explicit release by every listed issuer.'}


def _sequence(args, directory, m, call, revision, task_pin, task_state):
    ready = args.command == 'ready-to-exit'
    notifying = not ready and args.command == 'exit' and args.notify is not None
    automatic = args.command == 'supervise' or notifying
    request = m.get('exit_request')
    if notifying:
        require(launch.is_agy(m) and request and request['id'] == record_uuid(args.notify)
                and request['phase'] == 'requested' and task_state == 'completed',
                'Notify only the current completed Antigravity handback. Inspect exit --status without typing.')
        args.status = True
    seat = None if ready else _leader(call, directory, m, automatic)
    observing = not ready and (args.verify or args.status and request and request['phase'] == 'attempted')
    if request and not observing and (ready or not args.request and not args.review_output_pins):
        issuer = _request_seat(m, request)
        if ready:
            seat = issuer
        else:
            require(issuer == seat, 'The supervising seat changed. Obtain a fresh leader request and readiness.')
    if observing and request:
        require(all(request['target'][k] == m.get(k) for k in (*work.IDS, 'terminal', 'terminal_created_at', 'machine', 'launch_id')),
                'The requested launch generation changed. Reassess the original case; do not close a replacement.')
    if not observing:
        require(m['state'] == 'ready' and (not m.get('fleet_launch') or m.get('start_acknowledged') is True),
                'Use the original released worker after it acknowledges this launch.')
        require(not request or request['phase'] != 'attempted',
                'One input attempt was already reserved. Never replay, even with a new request. Use exit --verify.')
        if ready:
            work._worker_terminal(directory, m)
        if not ready and args.request_id is not None:
            require(not launch.is_agy(m), 'Never use omp editor keys for Antigravity. Check exit --status and supervise native exit in person.')
            require('terminal.keys' in call.methods, 'This core did not advertise named keys. No input was attempted. '
                    'Use a supported Herdr core with the original worker, or supervise the exact idle OMP prompt in person after fresh readiness and no holds.')
    row = launch._observed(call, m)
    if automatic and row and row['state'] == 'finished':
        observing = True
    if observing:
        result = _observation(directory, m, row)
        if automatic and result['status'] == 'incomplete':
            result['status'] = 'verify_required'
    else:
        require(row and row['state'] == 'live', 'Do not send input: inspect this terminal using exit --verify.')
        live = launch._live_identity(m, row, caller=ready)
        row = _turn_observation(m, row, live)
        hello = work._current_hello(case.private_read(directory, 'hello.json'), m)
        require(hello and live['session_file'] == m.get('session_file') == hello['session_file'],
                'The live native session differs from the verified worker hello.')
        work.verify_context(m, live['session_file'], hello['context_call_id'])
        review = not ready and (args.review_output_pins or args.accept_output_pins is not None)
        if review:
            reviewed = _review_outputs(directory, m)
        if automatic or not ready and (args.status or args.request_id is not None) and request and request['phase'] == 'ready':
            # Use the same core connection. Herdr cannot reserve focus or
            # exclude external input between get and keys; the supervisor must.
            state, turn = _terminal_turn(row)
            if automatic:
                require(state in ('idle', 'done') and _in_foreground(m, row, live),
                        'Wait for the original worker to finish its work in the foreground. Do not type.')
            row = launch._observed(call, m)
            require(row and row['state'] == 'live', 'The worker is no longer live. Use exit --verify.')
            latest = launch._live_identity(m, row)
            row = _turn_observation(m, row, latest)
            require(all(latest[k] == live[k] for k in ('pid', 'start', 'session_file')),
                    'The live worker generation changed. Do not send input.')
            if automatic:
                require(_terminal_turn(row) in (('idle', turn), ('done', turn))
                        and _in_foreground(m, row, latest),
                        'The worker changed turns or lost foreground. Recheck the handback without typing.')

    with case.case_lock(directory.parent):
        holds = _holds(directory)
        if holds['sources']:
            return _held(holds)
        require(holds['revision'] == revision, 'A hold intervened. Obtain a fresh request and readiness.')
        with case.case_lock(directory):
            if not observing or automatic:
                require(not os.path.lexists(directory.parent / (directory.name + '.close.json'))
                        and not (automatic and os.path.lexists(directory / 'close-evidence.json')),
                        'Do not send input to a closing assignment.')
                if observing:
                    # A stopped session has no live endpoint. Corroborate the
                    # published handback but never create or renew readiness.
                    live, review = m['native_identity'], False
                    hello = work._current_hello(case.private_read(directory, 'hello.json'), m)
                target, addendum = _snapshot(directory, m, live, hello, task_state, preview_outputs=review, automatic=automatic)
                if review:
                    require(reviewed == target['output_addendum_sha256'], 'The output review changed. Review the exact files again.')
                if automatic and observing and request:
                    require(request['target'] == target, 'The original exit target changed. Inspect it without sending input.')
            with case.exit_case(directory, observe=not ready and args.verify) as (current, pin, _), _reservation(m, seat, automatic):
                require(current == m and pin == task_pin,
                        'The assignment, launch or request changed. Check exit --status; never replay attempted input.')
                if observing:
                    return result
                result = _advance(args, directory, m, row, revision, task_pin, target, addendum, seat)
                if automatic and result['status'] == 'exit_requested':
                    result['peer'] = latest.get('observed_name')
                if not notifying or result['status'] != 'exit_requested':
                    return result

    # Only the fixed readiness question may reach a worker after publication.
    # All case, seat and project locks are released before Herdr delivery.
    from . import fleet_routes
    sender = fleet_presence.endpoint(call, m['machine'], os.environ['HC_TERMINAL_ID'], caller=True)
    require(sender and (sender['session_id'], sender['generation']) == seat and sender['project_id'] == m['project_id'],
            'The original leader is no longer available. Do not relay this request.')
    target = {**m['native_identity'], 'machine_id': m['machine'], 'created_ms': m['terminal_created_at'],
              'activity': {k: latest[k] for k in ('foreground_pid', 'status', 'turn')},
              **{k: m[k] for k in ('session_id', 'project_id', 'terminal', 'conversation_id', 'cwd')}}
    body = ('Has all work stopped and been handed back? Only if nothing is pending, run '
            f'maven-fleet ready-to-exit --directory "$MAVEN_TEAM_DIRECTORY" --request-id {args.notify} --nothing-pending. '
            'Otherwise report what remains. Stay open; do not exit yourself.')
    return fleet_routes._agy_send(call, sender, target, directory, args.notify,
                                  digest(['handback', str(directory), request['target']]), body, handback=True)


def _select(directory):
    require(directory == directory.resolve() and directory.is_absolute() and directory.parent.parent.name == 'team'
            and directory.parent.parent.parent.name == '.maven', 'Select the exact absolute private assignment/session path.')
    record_uuid(directory.name)
    record_uuid(directory.parent.name)


def _blocked(exc):
    if isinstance(exc, CoordinationBusy):
        return {'status': 'blocked', 'error': 'worker_case_busy', 'next_action':
                'Stop. The assignment lock was busy. Check holds and exit --status after contention clears; never replay attempted input.'}
    return {'status': 'blocked', 'error': 'worker_exit_stopped',
            'next_action': str(exc) if isinstance(exc, (case.TeamInputError, work.EvidenceError)) else _RECOVERY}


def _matches(m, key, value):
    if key == 'native_identity':
        return value.items() <= m[key].items()
    # Initial launches have no launch_id; the dispatcher retains a null pin.
    actual = m.get(key) if key == 'launch_id' else m[key]
    return type(actual) is type(value) and actual == value


def supervise(directory, expected, task_pin):
    """Recover or stage one file-only request. Only the manual CLI can reserve keys."""
    request_id = None
    try:
        _select(directory)
        with case.case_lock(directory.parent):
            holds = _holds(directory)
            with case.case_lock(directory), case.exit_case(directory) as (m, pin, state):
                require(expected and all(_matches(m, key, value) for key, value in expected.items())
                        and m['state'] == 'ready' and m.get('start_acknowledged') is True and m.get('native_identity', {}).get('instance'),
                        'Keep the original acknowledged Fleet worker. Check the exact launch and native identity.')
                if 'exit_request' in m:
                    request = m['exit_request']
                    request_id = record_uuid(request['id'])
                if holds['sources']:
                    return _held(holds) | ({'request_id': request_id} if request_id else {})
                require(state == 'completed' and pin == task_pin,
                        'Wait for the exact bound task to be completed and all pending work and approvals to settle.')
                if request_id:
                    require(request['phase'] in ('requested', 'ready', 'attempted') and request['task_sha256'] == pin
                            and request['hold_revision'] == holds['revision'],
                            'The retained request is stale. Inspect exit --status; never replay attempted input.')
        args = SimpleNamespace(command='supervise', request=request_id is None, status=request_id is not None,
                               request_id=None, verify=False, review_output_pins=False, accept_output_pins=None)
        with launch._core(m['machine']) as call:
            result = _sequence(args, directory, m, call, holds['revision'], pin, state)
    except _FAILURES as exc:
        result = _blocked(exc)
    if request_id:
        result['request_id'] = request_id
    return result


def _run(args):
    ready = args.command == 'ready-to-exit'
    directory = Path(args.directory)
    attempted = False
    try:
        if not ready:
            require(args.accept_output_pins is None or args.request, 'Use --accept-output-pins only with --request.')
        _select(directory)
        if not ready:
            require(args.issued_generation is None or args.release_hold, 'Use --issued-generation only with --release-hold.')
            if args.hold is not None or args.release_hold is not None:
                return _set_hold(directory, args)
        with case.case_lock(directory.parent):
            holds = _holds(directory)
            if holds['sources']:
                return _held(holds)
            with case.case_lock(directory), case.exit_case(directory, observe=not ready and args.verify) as snapshot:
                m, task_pin, task_state = snapshot
        with launch._core(m['machine']) as call:
            result = _sequence(args, directory, m, call, holds['revision'], task_pin, task_state)
            if result is not _RESERVED:
                return result
            attempted = True
            receipt = call('terminal.keys', terminal=m['terminal'], keys=revival.editor_keys('/exit'))
            require(isinstance(receipt, dict) and type(receipt.get('turn')) is int and receipt['turn'] >= 0,
                    'No valid keys receipt.')
            result = _observation(directory, m, launch._observed(call, m))
            # An issuer can stop close-out while the already reserved batch
            # is in flight. Never advise closing a replacement or held case.
            with case.case_lock(directory.parent):
                latest = _holds(directory)
                if latest['sources']:
                    return _held(latest)
                with case.case_lock(directory):
                    require(latest['revision'] == holds['revision'] and case.private_read(directory, 'manifest.json') == m,
                            'The launch or holds changed during exit. Use exit --verify.')
            return result
    except _FAILURES as exc:
        if attempted:
            return {'status': 'unknown', 'terminal': m['terminal'], 'next_action':
                    'Exit input may already have arrived. Do not retry, even with a fresh request. Inspect without input: '
                    'maven-fleet exit --directory ' + shlex.quote(str(directory)) + ' --verify'}
        return _blocked(exc)


def register(subparsers):
    leader = subparsers.add_parser('exit', help='Request, supervise or verify one exact worker exit. Never paste, interrupt or kill.',
                                   description='Supervise one worker at a time; do not loop or run exits concurrently. The local lock '
                                               'is per assignment, not a fleet-wide lock. No command watches holds in other sessions.')
    leader.add_argument('--directory', required=True)
    mode = leader.add_mutually_exclusive_group(required=True)
    mode.add_argument('--request', action='store_true', help='Stage a fresh file-only request; invalidates prior readiness.')
    mode.add_argument('--notify', metavar='REQUEST_UUID', help='Ask the original agy worker for readiness over Herdr once. Never exits.')
    mode.add_argument('--request-id', help='Supervise one confirmed request: replace editor text and type /exit once.')
    mode.add_argument('--status', action='store_true', help='Check current request, worker confirmation and settled state without typing.')
    mode.add_argument('--review-output-pins', action='store_true', help='Preview the missing journal output pins for a published partial report; no exit or write.')
    leader.add_argument('--accept-output-pins', metavar='REVIEW_SHA256', help='With --request, accept only the exact reviewed legacy output addendum.')
    mode.add_argument('--verify', action='store_true', help='Read-only: only finished permits normal close.')
    mode.add_argument('--hold', nargs='?', const=True, metavar='ISSUER', help='Stop as this assignment’s registered leader. Optional exact canonical leader name.')
    mode.add_argument('--release-hold', metavar='ISSUER', help='Explicitly release your own hold, or relay an exact legacy issuer’s release.')
    leader.add_argument('--issued-generation', type=int, help='After handover back to the original session, confirm the original hold generation.')
    leader.add_argument('--confirm-no-dialog', action='store_true', help=revival.NO_DIALOG)
    leader.add_argument('--confirm-no-hold', action='store_true', help='I checked all current holds and no issuer has stopped this sequence.')
    worker = subparsers.add_parser('ready-to-exit', help='Confirm one final published handback from inside the exact worker.')
    worker.add_argument('--directory', required=True)
    worker.add_argument('--request-id', required=True)
    worker.add_argument('--nothing-pending', action='store_true', required=True)
    for parser in (leader, worker):
        parser.set_defaults(run=_run)

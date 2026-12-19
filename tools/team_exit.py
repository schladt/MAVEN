"""Type one literal exit into the exact idle worker. Never replay an attempted input."""
from contextlib import closing, contextmanager
import os
from pathlib import Path
import re
import shlex

from . import address_local, fleet_presence, team_policy
from . import team_case as case, team_launch as launch, team_revival as revival
from .address_names import canonical_name, machine_id
from .coordination import CoordinationBusy
from .reconcile_records import digest, record_uuid
from .setup_common import SetupPending

_FAILURES = (*fleet_presence.UNAVAILABLE, AttributeError, CoordinationBusy, SetupPending)
_RECOVERY = ('Inspect the original core, terminal, native worker and holds without input. '
             'If input was attempted, use exit --verify; never repeat the keys.')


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
    """Read under the assignment parent lock."""
    return tuple(_holds(directory)['sources'])


@contextmanager
def _hold_case(directory):
    with case.case_lock(directory.parent), case.case_lock(directory), case.bound_case(directory) as m:
        yield m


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
                'Reassess the exact case with exit --status. Never replay attempted input.'}


def _dispatch(m):
    from .fleet_dispatch import assignment_leader
    if m.get('fleet_launch'):
        return assignment_leader(m['machine'], m['project_id'], m['assignment_id'])


def _staged(m):
    if m.get('revival_scope'):
        leader = m['revival_scope']['leader']
        return leader['session_id'], leader.get('generation', 0)


def _leader(call, directory, m, automatic, *, release=False, require_idle=False):
    terminal = os.environ.get('HC_TERMINAL_ID')
    require(terminal != m.get('terminal'), 'Do not issue leader exit commands from the target worker terminal.')
    require(not team_policy.is_worker() and not os.environ.get('MAVEN_TEAM_DIRECTORY')
            and not os.environ.get('MAVEN_MCP_TEAM_DIRECTORY'), 'Supervise this assignment from its registered leader.')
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
                and (not original or m.get('plain_worker') is True or sender['profile'] == m['profile'])
                and (not m.get('revival_scope') or _staged(m) == expected),
                'Use the original registered Fleet leader and seat generation for this assignment.')
        if require_idle:
            require(sender.get('can_exit') is True, 'Wait until the registered leader is idle with no pending input or approvals.')
    return seat


@contextmanager
def _reservation(m, seat, automatic):
    from .fleet_dispatch import _open
    # Exclude handover, including handover away and back, through the local
    # transition. Never hold the seat across a Herdr call.
    with closing(_open(Path(m['home']))) as db:
        db.execute('BEGIN IMMEDIATE')
        if seat is None:
            require(not db.execute('SELECT 1 FROM leaders WHERE machine=? AND project=?',
                                   (m['machine'], m['project_id'])).fetchone(),
                    'Use the registered leader for this project and machine.')
        else:
            require(address_local.seat_generation(db, m['machine'], m['project_id'], seat[0]) == seat[1],
                    'The Fleet leader seat changed. Preserve the worker and inspect the original assignment.')
        if automatic:
            require(db.execute("SELECT 1 FROM workers WHERE machine=? AND project=? AND assignment=? AND session=? "
                               "AND number=? AND state='active'",
                               (m['machine'], m['project_id'], m['assignment_id'], m['session_id'], m['number'])).fetchone(),
                    'Preserve the retained worker. Its original active Fleet reservation is unavailable.')
        yield db


def _select(directory):
    require(directory == directory.resolve() and directory.is_absolute() and directory.parent.parent.name == 'team'
            and directory.parent.parent.parent.name == '.maven', 'Select the exact absolute private assignment/session path.')
    record_uuid(directory.name)
    record_uuid(directory.parent.name)


def _matches(m, key, value):
    actual = m.get(key)
    if key == 'native_identity':
        return isinstance(actual, dict) and isinstance(value, dict) and all(
            _matches(actual, part, pin) for part, pin in value.items())
    # Initial launches omit launch_id and the dispatch retains a null pin.
    return (key in m or key == 'launch_id') and type(actual) is type(value) and actual == value


def _dispatch_matches(m, expected):
    pins = {'assignment_id', 'session_id', 'terminal', 'terminal_created_at', 'binding', 'launch_id'}
    return (isinstance(expected, dict) and pins <= expected.keys()
            and m.get('fleet_launch') is True
            and (m.get('plain_worker') is True or (m.get('start_acknowledged') is True
                 and isinstance(expected.get('native_identity'), dict) and expected['native_identity'].get('instance')))
            and all(_matches(m, key, value) for key, value in expected.items()))


def _held(holds):
    return {'status': 'hold', 'holds': holds['sources'], 'issuers': holds['issuers'],
            'next_action': 'Stop the entire sequence. Wait for explicit release by every listed issuer.'}


def _blocked(exc):
    if isinstance(exc, CoordinationBusy):
        return {'status': 'blocked', 'error': 'worker_case_busy', 'next_action':
                'The assignment is busy. Check holds and exit --status; do not replay attempted input.'}
    return {'status': 'blocked', 'error': 'worker_exit_stopped',
            'next_action': str(exc) if isinstance(exc, case.TeamInputError) else _RECOVERY}


def _attempt_target(m):
    return {k: m.get(k) for k in ('assignment_id', 'session_id', 'terminal', 'terminal_created_at', 'launch_id',
                                  'native_identity')}


def _attempted(m):
    if m.get('exit_attempt') == _attempt_target(m):
        return True
    # The old request protocol omitted the native instance, but pinned the
    # original process generation and launch. It is not evidence about a revival.
    old = m.get('exit_request')
    if not isinstance(old, dict) or old.get('phase') != 'attempted':
        return False
    target = old.get('target')
    identity = m.get('native_identity') or {}
    fields = ('assignment_id', 'session_id', 'project_id', 'machine', 'profile',
              'name', 'terminal', 'terminal_created_at', 'session_file')
    return (isinstance(target, dict)
            and all(k in target and _matches(m, k, target[k]) for k in fields)
            and _matches(m, 'launch_id', target.get('launch_id'))
            and all(k in identity and k in target and _matches(identity, k, target[k]) for k in ('pid', 'start'))
            and (not launch.is_agy(m) or _matches(m, 'conversation_id', target.get('conversation_id'))))


def _quiet(row):
    status = row.get('status') or {}
    return (status.get('state') in ('idle', 'done') and not status.get('kind')
            and type(row.get('turn')) is int and row['turn'] >= 0)


_AGY_EDITOR_HINT = '> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)'
_AGY_NARROW_HINT = '> Auto mode: edits & safe commands auto-approved (shi...'
_AGY_FOOTER = re.compile(r'\? for shortcuts {2,}(?P<auto>auto · )?[^·]+ · (?:none|low|medium|high|xhigh|max)')
_OMP_BAND = re.compile(r' π > .+ > .+ > .+─+(?:◀ ⚙\ufe0f? (?P<jobs>[0-9]+))?')
_OMP_BACKGROUND_ROW = re.compile(r'  ⟳ \S(?:.*\S)? {2,}[0-9]\S*(?: [0-9]\S*)*')


def _plain_prompt(text, cols, *, agy):
    # Trust only a bottom editor frame from the complete on-screen read, not
    # an old prompt in scrollback. Other styles and orientations fail shut.
    lines = text.rstrip(' \r\n').split('\n')
    if agy:
        if len(lines) < 4:
            return False
        top, editor, bottom, footer = (line.rstrip(' \r') for line in lines[-4:])
        if len(top) != cols or len(top) < 4 or top.strip('─') or bottom != top:
            return False
        native = _AGY_FOOTER.fullmatch(footer)
        if not native:
            return False
        # The observed narrow auto-mode placeholder has one exact spelling.
        # Never treat arbitrary clipped text (which can be a draft) as empty.
        return (editor in ('>', _AGY_EDITOR_HINT)
                or editor == _AGY_NARROW_HINT and native['auto'] is not None
                and max(len(editor), len(footer)) <= len(top) < len(_AGY_EDITOR_HINT))
    # OMP's default status-band composer paints the gutter only on the first
    # editor row; any subsequent visible text follows it, not the status band.
    if len(lines) < 3:
        return False
    gap, band, editor = (line.rstrip(' \r') for line in lines[-3:])
    if editor != '╰─' or not (native := _OMP_BAND.fullmatch(band)):
        return False
    # The native background row and a positive band job count corroborate
    # each other. Job titles and elapsed-time units are presentation only.
    return not gap or (
        len(lines) >= 4 and not lines[-4].strip() and bool((native['jobs'] or '').lstrip('0'))
        and _OMP_BACKGROUND_ROW.fullmatch(gap) is not None
    )


def _empty_editor(call, m, row):
    if row.get('screen') != 'exact':
        return False
    screen = call('terminal.read', terminal=m['terminal'], lines=0)
    if screen.get('how') != 'screen' or screen.get('complete') is not True or screen.get('why'):
        return False
    return _plain_prompt(screen['text'], row.get('cols'), agy=launch.is_agy(m))


def _live_turn(m, row):
    require(_quiet(row), 'Wait for this worker to be idle or done without a modal or permission prompt. Do not type.')
    foreground = (row.get('foreground') or {}).get('pid')
    if m.get('plain_worker') is True:
        require(m.get('native_identity'), 'Wait for the original live worker process to be pinned. Do not type.')
        live = launch.plain_observation(m, row)
        require(foreground == live['foreground_pid'] == live['pid'],
                'The pinned native worker is not in the foreground. Do not type.')
        return row['turn'], foreground
    live = launch._live_identity(m, row)
    require(m.get('native_identity', {}).get('instance') and live['session_file'] == m.get('session_file'),
            'The live native session is not the original acknowledged worker.')
    agy = launch.is_agy(m)
    # The native probe verifies both the supervisor and its child. Herdr can
    # report either process as foreground for the same bound agy conversation.
    require(foreground == (live['foreground_pid'] if agy else live['pid']),
            'The native worker is not in the foreground. Do not type.')
    if agy:
        require(live['active_child'] is False and live['status'] in ('idle', 'done')
                and type(live['turn']) is int and live['turn'] >= 0,
                'Wait for native Antigravity to have no work or permission dialog pending. Do not type.')
        return row['turn'], live['turn'], foreground
    return row['turn'], foreground


def _observation(directory, m, row, *, attempted=False):
    require(row is not None, 'The exact worker terminal is absent, not verified finished.')
    if row['state'] == 'finished':
        outcome = _finished_outcome(row) if m.get('plain_worker') is True else {}
        return {'status': 'finished', 'terminal': m['terminal'], **outcome,
                'next_action': 'maven-fleet close --directory ' + shlex.quote(str(directory))}
    return {'status': 'verify_required' if attempted else 'incomplete', 'terminal': m['terminal'],
            'next_action': 'The exact terminal is still live. Inspect without input; use exit --verify. Never repeat attempted keys.'}


def _finished_outcome(row):
    require(row and row['state'] == 'finished',
            'Keep the exact finished terminal available. A live, missing or replaced terminal is not proof.')
    stamp = row.get('finished_ms')
    require(type(stamp) is int and 0 <= stamp < 2**63,
            'Herdr has no valid finish timestamp for the exact terminal. Do not infer an exit or release its number.')
    code, signal = row.get('exit_code'), row.get('signal')
    require(all(value is None or type(value) is int and -2**31 <= value < 2**31 for value in (code, signal)),
            'Herdr returned an invalid exit code or signal. Inspect the original terminal.')
    return {'finished_ms': stamp, 'exit_code': code, 'signal': signal}


def _manual_exit(directory, m):
    return {'status': 'manual_exit_required', 'terminal': m['terminal'],
            'next_action': 'MAVEN could not verify a safe automatic exit. Check the original worker tab '
                           'for an empty editor and no modal or approval, then run: maven-fleet exit --directory '
                           + shlex.quote(str(directory)) + ' --confirm-no-dialog'}


def _completed(task):
    data = task['data']
    return (data['state'] == 'completed' and not data.get('pending_work') and not data.get('pending_approvals')
            and 'team_close' not in data)


def _check_snapshot(current, task, m, pin):
    require(current == m and digest(task) == pin,
            'The task or launch changed. Inspect exit --status before any input.')


def _exit(directory, *, expected=None, task_pin=None, send=False, verify=False):
    reserved = attempted = False
    automatic = expected is not None
    try:
        _select(directory)
        with case.case_lock(directory.parent):
            holds = _holds(directory)
            with case.case_lock(directory), case._bound_case(directory) as (m, task):
                plain = m.get('plain_worker') is True
                if holds['sources'] and not plain:
                    return _held(holds)
                require(not automatic or _dispatch_matches(m, expected),
                        'Inspect the original dispatch, exact launch and native worker.')
                pin = digest(task)
                require(not automatic or pin == task_pin, 'The bound task changed. Review its current state.')
                prior = _attempted(m)
        with launch._core(m['machine']) as call:
            row = launch._observed(call, m)
            finished = bool(row and row['state'] == 'finished')
            plain_finished = plain and finished
            if holds['sources'] and not plain_finished:
                return _held(holds)
            observing = verify or prior or finished
            plain_auto = False
            if observing:
                result = _observation(directory, m, row, attempted=prior)
            else:
                require(row and row['state'] == 'live', 'The exact worker is absent. Do not send keys.')
                require(m['state'] == 'ready' and (plain or not m.get('fleet_launch') or m.get('start_acknowledged') is True),
                        'Use the exact released worker.')
                require(_completed(task), 'Complete the exact bound task and settle pending work and approvals before exit.')
                turn = _live_turn(m, row)
                result = {'status': 'ready_to_exit', 'terminal': m['terminal'],
                          'next_action': 'After checking the empty editor, use maven-fleet exit --directory '
                                         + shlex.quote(str(directory)) + ' --confirm-no-dialog once.'}
                plain_auto = plain and {'terminal.keys', 'terminal.read'} <= call.methods
            reserving = send and not observing and (not plain or not automatic or plain_auto)
            seat = _leader(call, directory, m, automatic, require_idle=automatic and reserving)
            if reserving:
                if not plain:
                    require('terminal.keys' in call.methods, 'This core did not advertise named keys. No input was attempted.')
                row = launch._observed(call, m)
                if plain and row and row['state'] == 'finished':
                    result = _observation(directory, m, row)
                    plain_finished = observing = True
                    reserving = False
                else:
                    require(row and row['state'] == 'live' and _live_turn(m, row) == turn,
                            'The worker changed turns, lost foreground or stopped. Inspect without typing.')
            if plain and not observing and (not plain_auto or not _empty_editor(call, m, row)):
                result = _manual_exit(directory, m)
                plain_auto = False
                # Only an explicit confirmation can reserve a supervised fallback.
                reserving = send and not automatic
            with case.case_lock(directory.parent):
                latest = _holds(directory)
                if not plain_finished:
                    if latest['sources']:
                        return _held(latest)
                    require(latest['revision'] == holds['revision'], 'A hold intervened. Reassess without input.')
                with (case.case_lock(directory), case._bound_case(directory, exiting=reserving) as (current, task),
                      _reservation(m, seat, not observing and (automatic or send))):
                    _check_snapshot(current, task, m, pin)
                    if not reserving:
                        return result
                    # Persist the no-replay guard before handing off or sending input.
                    m['exit_attempt'] = _attempt_target(m)
                    case.save_case(directory, m)
                    reserved = True
            if plain and not plain_auto:
                return {'status': 'manual_exit_reserved', 'terminal': m['terminal'],
                        'next_action': f"In the original worker tab ({m['terminal']}), type /exit once only "
                                       'if it is still idle, its editor is visibly empty and no dialog, approval '
                                       'or hold intervened. Do not clear or overwrite a draft. Nothing was sent. '
                                       'Verify with: maven-fleet exit --directory '
                                       + shlex.quote(str(directory)) + ' --verify'}
            if plain_auto:
                row = launch._observed(call, m)
                if row and row['state'] == 'finished':
                    return _observation(directory, m, row)
                require(row and _live_turn(m, row) == turn and _empty_editor(call, m, row),
                        'The original worker changed or its editor is no longer known empty.')
                with case.case_lock(directory.parent):
                    latest = _holds(directory)
                    if latest['sources']:
                        return _held(latest)
                    require(latest['revision'] == holds['revision'], 'A hold intervened. Use exit --verify.')
                    with case.case_lock(directory), case._bound_case(directory) as (current, task), _reservation(m, seat, True):
                        _check_snapshot(current, task, m, pin)
                # Herdr keys cannot atomically bind input to the screen/turn:
                # a person can still start typing after the last observation.
                # Never clear the editor and never replay an uncertain delivery.
            attempted = True
            keys = [*'/exit', 'enter'] if plain or launch.is_agy(m) else revival.editor_keys('/exit')
            receipt = call('terminal.keys', terminal=m['terminal'], keys=keys)
            require(isinstance(receipt, dict) and type(receipt.get('turn')) is int and receipt['turn'] >= 0,
                    'Herdr did not confirm keys.')
            result = _observation(directory, m, launch._observed(call, m), attempted=True)
            with case.case_lock(directory.parent):
                if not (plain and result['status'] == 'finished'):
                    latest = _holds(directory)
                    if latest['sources']:
                        return _held(latest)
                    require(latest['revision'] == holds['revision'], 'A hold intervened. Use exit --verify.')
                with case.case_lock(directory), case._bound_case(directory) as (current, task), _reservation(m, seat, False):
                    _check_snapshot(current, task, m, pin)
            return result
    except _FAILURES as exc:
        if reserved:
            message = ('Exit input may already have arrived. Do not repeat it.' if attempted else
                       'Exit was reserved but no keys were sent. Preserve the reservation.')
            return {'status': 'verify_required', 'terminal': m['terminal'],
                    'next_action': message + ' Inspect with: maven-fleet exit --directory '
                                   + shlex.quote(str(directory)) + ' --verify'}
        return _blocked(exc)


def supervise(directory, expected, task_pin, *, send=False):
    """Observe or exit the original dispatch; only idle leader recovery opts into keys."""
    return _exit(Path(directory), expected=expected if expected is not None else {}, task_pin=task_pin, send=send)


def _run(args):
    directory = Path(args.directory)
    try:
        require(args.issued_generation is None or args.release_hold is not None,
                'Use --issued-generation only with --release-hold.')
        if args.hold is not None or args.release_hold is not None:
            _select(directory)
            return _set_hold(directory, args)
    except _FAILURES as exc:
        return _blocked(exc)
    return _exit(directory, send=args.confirm_no_dialog, verify=args.verify)


def register(subparsers):
    parser = subparsers.add_parser('exit', help='Observe, hold or type /exit once for an exact worker.')
    parser.add_argument('--directory', required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--status', action='store_true', help='Check whether the exact worker can exit without typing.')
    mode.add_argument('--verify', action='store_true', help='Read only: check whether the original terminal is finished.')
    mode.add_argument('--hold', nargs='?', const=True, metavar='ISSUER', help='Stop as your own registered project leader.')
    mode.add_argument('--release-hold', metavar='ISSUER', help='Explicitly release the exact issuer’s hold.')
    mode.add_argument('--confirm-no-dialog', action='store_true',
                      help='Confirm the original worker has an empty editor and no dialog. Send /exit once, '
                           'or reserve manual input if the plain editor cannot be verified.')
    parser.add_argument('--issued-generation', type=int, help='After handover back, confirm the original hold generation.')
    parser.set_defaults(run=_run)

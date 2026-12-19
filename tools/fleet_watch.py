"""Observe Fleet from the native leader, without introducing a worker control plane."""
from contextlib import contextmanager
import fcntl
import json
import os
import re
import select
import subprocess
import time
from uuid import uuid4

from . import fleet_dispatch, fleet_presence, fleet_routes, team_case, team_exit, team_launch, team_placement
from .address_names import canonical_name
from .project import instance_home
from .reconcile_records import digest, record_uuid

_SEAT = ('machine_id', 'project_id', 'session_id', 'generation', 'binding', 'profile', 'nickname', 'cwd')
_PIN = (*_SEAT, 'terminal', 'created_ms', 'pid', 'start', 'instance')
_STATES = {'hold', 'unknown', 'task_hold', 'launch_failed'}
_EVENT_TYPES = {'created', 'restarted', 'lost', 'finished', 'removed', 'status', 'turn', 'foreground', 'labels'}
_DEFINITE_REFUSALS = {'blocked', 'status_mismatch', 'finished', 'not_found'}
_FINAL = {'done', 'unexpected_exit', 'handback'}
_FILE = 'notices.json'


def _directory(seat, *, create=False):
    runtime = team_case._private_dir(instance_home() / 'runtime')
    key = digest([seat[k] for k in _SEAT])
    return team_case._private_dir(runtime / ('fleet-watch-' + key), create=create)


def _load(directory):
    try:
        return team_case.private_read(directory, _FILE)
    except FileNotFoundError:
        return {}


def watching(seat):
    """Observe the watcher lease without creating a state directory or starting work."""
    try:
        with _exclusive(_directory(seat)) as available:
            return not available
    except FileNotFoundError:
        return False


def pending_notices(seat):
    """Safe projection for manual recovery, including uncertain delivery (never replay it)."""
    try:
        receipts = _load(_directory(seat))
    except FileNotFoundError:
        return []
    return [dict(assignment_id=assignment, status=notice['status'], delivery=notice['delivery'])
            for assignment, notice in receipts.items() if notice['delivery'] != 'sent' and notice['current']]


@contextmanager
def _exclusive(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def _transition(item):
    state, status, turn = item.get('state'), item.get('terminal_status'), item.get('terminal_turn')
    if item.get('terminal_state') == 'finished' or item.get('finished_ms') is not None or state in ('stopped', 'exited'):
        return 'unexpected_exit', item.get('finished_ms')
    if status == 'done' and item.get('start_acknowledged') is True and type(turn) is int and turn > 0:
        return 'done', turn
    if status in ('blocked', 'error'):
        return status, turn
    if state in _STATES:
        return state, None
    return None


def _observe(result, previous):
    items = {row['assignment_id']: row for row in result['items'] if row.get('plain_worker') is True}
    closeouts = {row['assignment_id']: row for row in result['closeouts']
                 if row.get('plain_worker') is True or row['assignment_id'] in items}
    receipts = {}
    for assignment in previous.keys() | items.keys() | closeouts.keys():
        row, closeout, prior = items.get(assignment), closeouts.get(assignment), previous.get(assignment)
        if closeout and closeout.get('status') == 'closed':
            continue  # Routine verified closure needs no new leader turn.
        change = _transition(row) if row else None
        if closeout and (not change or change[0] in ('done', 'unexpected_exit')):
            change = 'handback', closeout.get('status')
            row = closeout | (row or {})
        if change:
            assignment = record_uuid(assignment)
            token = digest([row.get('launch_id'), row.get('terminal_created_at'), *change])
            if prior and prior['key'] == token:
                receipts[assignment] = prior | {'current': True}
            else:
                receipts[assignment] = dict(status=change[0], key=token, delivery='pending', current=True)
        elif prior and row:
            receipts[assignment] = prior | {'current': False}
        elif prior and (prior['status'] in _FINAL or prior['delivery'] == 'unknown') and prior['delivery'] != 'sent':
            receipts[assignment] = prior
    return receipts


def _verify(call, original):
    fresh = fleet_presence.sender(call, fleet_presence.core_id(call), fleet_presence.registry()[0], leader_only=True)
    if any(fresh.get(k) != original[k] for k in _PIN):
        raise team_case.TeamInputError('Fleet watcher leader changed. Start recovery from the current leader.')
    return fresh


def _quiet_input(call, seat):
    address = seat['terminal']
    row = call('terminal.get', terminal=address)
    pid, cwd = fleet_presence.process(row, address)
    state = row.get('status') or {}
    word = state.get('state')
    if (row['created_ms'] != seat['created_ms'] or pid != seat['pid'] or not row.get('foreground')
            or not team_launch.same_cwd(cwd, seat['cwd']) or team_launch._process_start(pid) != seat['start']
            or word not in ('idle', 'done') or state.get('kind') or 'terminal.send' not in call.methods):
        return None
    # A freshly verified OMP leader can attest to the editor directly, even
    # with inline suggestions and widgets. A negative answer always wins.
    if word == 'done' and type(row.get('turn')) is not int:
        return None
    if 'can_receive' in seat:
        if seat['can_receive'] is not True:
            return None
    elif word == 'done' and ('terminal.read' not in call.methods or not team_exit._empty_editor(
            call, {'terminal': address, 'route': {'harness': seat.get('harness', 'omp')}}, row)):
        return None
    return word, row.get('turn')


def _deliver(directory, seat, receipts):
    pending = [assignment for assignment, notice in sorted(receipts.items())
               if notice['current'] and notice['delivery'] == 'pending'][:32]
    if not pending:
        return
    with team_launch._core(seat['machine_id']) as call:
        fresh = _verify(call, seat)
        if fresh['can_exit'] is not True or not (quiet := _quiet_input(call, fresh)):
            return
        address = seat['terminal']
        body = ('Verified Fleet worker changes: ' + ', '.join(f'{assignment}: {receipts[assignment]["status"]}'
                for assignment in pending) + '. Inspect /fleet-pending or maven-fleet recover. '
                'This notice does not authorize launches, input to workers, or approvals.')
        prompt = fleet_routes._prompt('herdr', seat, str(uuid4()), body)
        # A crash or lost reply after this point might have delivered the input.
        # Reserve durably before sending; retry only a known pre-delivery refusal.
        for assignment in pending:
            receipts[assignment]['delivery'] = 'unknown'
        team_case.private_write(directory, _FILE, receipts)
        try:
            fresh = _verify(call, seat)
            if fresh['can_exit'] is not True or _quiet_input(call, fresh) != quiet:
                delivery = 'pending'
            else:
                guard = {'if': 'idle'} if quiet[0] == 'idle' else {}
                reply = call('terminal.send', terminal=address, text=prompt, force=False, **guard)
                delivery = 'sent' if isinstance(reply, dict) and type(reply.get('turn')) is int and reply['turn'] >= 0 else 'unknown'
        except team_launch.CoreError as exc:
            delivery = 'pending' if exc.kind in _DEFINITE_REFUSALS else 'unknown'
        except fleet_presence.UNAVAILABLE:
            return
        if delivery != 'unknown':
            for assignment in pending:
                receipts[assignment]['delivery'] = delivery
            team_case.private_write(directory, _FILE, receipts)


@contextmanager
def _events():
    env = {**os.environ, 'PATH': team_launch.worker_path()}
    with subprocess.Popen(['hc', 'events', '--json'], stdout=subprocess.PIPE, stdin=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, env=env, bufsize=0) as child:
        try:
            yield child.stdout
        finally:
            child.kill()


def _messages(stream, deadline):
    """Yield JSON lines; None is a one-shot deadline, not an observation heartbeat."""
    buffer = bytearray()
    heartbeat = time.monotonic() + 45
    while True:
        now = time.monotonic()
        timer = deadline()
        if timer is not None and timer <= now:
            yield None
            continue
        if b'\n' in buffer:
            end = buffer.index(10)
            line = bytes(buffer[:end])
            del buffer[:end + 1]
            try:
                event = json.loads(line)
            except ValueError:
                return  # Reconnect for a bounded fresh snapshot after a malformed line.
            if not isinstance(event, dict):
                return
            yield event
            continue
        wake = min(heartbeat, timer) if timer is not None else heartbeat
        if not select.select([stream], [], [], max(0, wake - now))[0]:
            if time.monotonic() >= heartbeat:
                return
            continue
        chunk = os.read(stream.fileno(), 65536)
        if not chunk:
            return
        heartbeat = time.monotonic() + 45
        buffer.extend(chunk)
        if len(buffer) > 4 * 1024 * 1024:
            return


def _trigger(event, seat, terminals):
    if event is None or (type(event.get('seq')) is int and isinstance(event.get('terminals'), list)):
        return 'reconcile'  # CLI emits a bare snapshot, including after `missed`.
    if event.get('jsonrpc') != '2.0' or event.get('method') != 'event':
        return None
    params = event.get('params', {})
    if not isinstance(params, dict) or params.get('type') not in _EVENT_TYPES:
        return None
    address = params.get('terminal')
    if not isinstance(address, str):
        return None
    if address == seat['terminal']:
        return 'stop' if params['type'] in ('finished', 'removed', 'lost', 'restarted') else 'reconcile'
    if address in terminals:
        return 'reconcile'
    data = params.get('data')
    if params['type'] == 'created' and isinstance(data, dict):
        labels = data.get('labels')
        if isinstance(labels, dict) and labels.get('maven_project') == seat['project_id']:
            return 'reconcile'
    return None


def _run_watch(seat, directory):
    receipts = _load(directory)
    terminals = set()
    deadline = None
    last_deadline = None

    def reconcile():
        nonlocal receipts, terminals, deadline, last_deadline
        with team_launch._core(seat['machine_id']) as call:
            fresh = _verify(call, seat)
        result = fleet_dispatch.recover_for_watch(fresh, send=True)
        current = _observe(result, receipts)
        if current != receipts:
            team_case.private_write(directory, _FILE, current)
        receipts = current
        terminals = {row['terminal'] for row in result['items'] if row.get('terminal')}
        deadlines = [row['startup_deadline_ms'] for row in result['items']
                     if type(row.get('startup_deadline_ms')) is int
                     and (last_deadline is None or row['startup_deadline_ms'] > last_deadline)]
        if deadlines:
            next_ms = min(deadlines)
            deadline = (next_ms, time.monotonic() + max(0, next_ms / 1000 - time.time()))
        else:
            deadline = None
        try:
            _deliver(directory, seat, receipts)
        except fleet_presence.UNAVAILABLE:
            # A verified recovery is still useful if the foreground changes
            # before delivery can be attempted. Keep its receipt for review.
            pass
        return result['pending']

    # Reconcile before subscribing so an empty queue needs no background service.
    # The first snapshot covers changes between this observation and subscription.
    if not reconcile():
        return 'empty'
    for _ in range(2):
        with _events() as stream:
            watermark = None
            for event in _messages(stream, lambda: deadline[1] if deadline else None):
                if event is not None:
                    if type(event.get('seq')) is int and isinstance(event.get('terminals'), list):
                        watermark = event['seq']
                    elif event.get('method') == 'missed':
                        watermark = None  # Await the replacement snapshot before acting on facts.
                        continue
                    elif event.get('method') == 'event':
                        params = event.get('params')
                        sequence = params.get('seq') if isinstance(params, dict) else None
                        if watermark is None or type(sequence) is not int or sequence <= watermark:
                            continue
                        watermark = sequence
                trigger = _trigger(event, seat, terminals)
                if trigger == 'stop':
                    return 'leader_stopped'
                if trigger != 'reconcile':
                    continue
                if event is None:
                    last_deadline, deadline = deadline[0], None
                try:
                    if not reconcile():
                        return 'empty'
                except fleet_presence.UNAVAILABLE:
                    # An event may find a temporary foreground command or a busy
                    # core. Wait for the next event, not repeated observations.
                    continue
    return 'stream_unavailable'


def _name_seat(seat):
    """Repair presentation only at watcher entry, never claim or focus a pane."""
    try:
        _, slugs = fleet_presence.registry()
        slug = slugs.get(seat['project_id'])
        if slug:
            with team_launch._core(seat['machine_id']) as call:
                fresh = _verify(call, seat)
                team_placement.name_leader(call, fresh['terminal'], fresh['created_ms'],
                                           canonical_name(slug, fresh['nickname']))
    except fleet_presence.UNAVAILABLE:
        pass  # Display naming is not a lifecycle or routing prerequisite.


def _run(args):
    seat = fleet_routes.current_leader()
    if (seat['role'] != 'leader' or not seat['instance'] or record_uuid(args.session) != seat['session_id']
            or str(team_case._canonical(args.cwd)) != seat['cwd'] or not re.fullmatch(r't[0-9a-z]+', seat['terminal'])):
        raise team_case.TeamInputError('Use the current live leader session and its exact bound project root.')
    directory = _directory(seat, create=True)
    with _exclusive(directory) as acquired:
        if acquired:
            _name_seat(seat)
            status = _run_watch(seat, directory)
        else:
            status = 'already_watching'
    result = {'status': status}
    if status == 'stream_unavailable':
        result['next_action'] = 'Use maven-fleet recover from the original leader to review outstanding notices.'
    return result


def register(commands):
    parser = commands.add_parser('watch', help='Observe this leader’s Fleet from Herdr events.')
    parser.add_argument('--cwd', required=True)
    parser.add_argument('--session', required=True, help='current registered leader session UUID')
    parser.set_defaults(run=_run)

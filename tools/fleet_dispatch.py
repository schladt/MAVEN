"""Leader-local FIFO admission, durable launch intent and supervised handback."""
from contextlib import closing, contextmanager
from datetime import date
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import NamedTemporaryFile
import time
from types import SimpleNamespace
from uuid import UUID, uuid5

from . import address_local, fleet_routes, team_case, team_exit, team_launch, team_policy
from .fleet_presence import UNAVAILABLE
from .memory import validation
from .project import instance_home
from .reconcile import local_write
from .reconcile_local import _directory, _private_database, StaleView
from .reconcile_records import MAX_BATCH, digest, record_uuid
from .team_case import TeamInputError
from .turn_memory import LocalApplication

DEFAULT_LIMIT = 5
_START_WINDOW = 90
_QUEUE = 'fleet_jobs JOIN fleet_requests USING(machine,project,assignment,request)'
_COLUMNS = ('id,assignment,request,binding,profile,nickname,brief_sha256,state,started,session,terminal,created,launch,'
            'instance,observed,revision,leader,generation,origin')
_HOLDS = {
    'launch_failed': 'Preparation failed. Inspect the original assignment before requesting a launch.',
    'unknown': 'Inspect the original case and use status on its exact directory. Do not repeat the launch.',
    'hold': 'Inspect the retained worker and its status or close receipt. Do not start a replacement.',
    'awaiting_start': 'Waiting for the worker start acknowledgment. Use recover; do not relaunch.',
    'task_hold': 'Inspect the bound task and local write outcome before assigning any further work.',
    'handover_hold': 'The original leader, profile or nickname changed. Review this assignment and hand it back explicitly; '
                     'do not automatically transfer, repeat or restart the work.',
}


def _input():
    raw = sys.stdin.buffer.read(512 * 1024 + 1)
    try:
        if len(raw) > 512 * 1024:
            raise ValueError
        data = validation.decode_json(raw.decode('utf-8'))
        validation.fields(data, {'title', 'brief'}, {'assignment', 'scope'})
        validation.text(data['title'], 240)
        validation.text(data['brief'], 65536)
        if len(data['brief'].encode()) > 65536 or not data['title'].isprintable():
            raise ValueError
        if 'assignment' in data:
            record_uuid(data['assignment'])
        if 'scope' in data:
            validation.text(data['scope'], 240)
            if not data['scope'].isprintable():
                raise ValueError
        validation.reject_secrets(data)
        return data
    except (validation.MemoryError, ValueError):
        raise TeamInputError('Supply sanitized JSON: title (1–240 characters), brief (1–65536 bytes), '
                             'optional assignment UUID and optional single-line scope. Do not include secrets.') from None


def _leader(args):
    if team_policy.is_worker() or os.environ.get('MAVEN_TEAM_DIRECTORY') or os.environ.get('MAVEN_MCP_TEAM_DIRECTORY'):
        raise TeamInputError('Dispatch from the registered project leader, not a worker.')
    seat = fleet_routes.current_leader()
    if (seat['role'] != 'leader' or record_uuid(args.session) != seat['session_id']
            or str(team_case._canonical(args.cwd)) != seat['cwd']
            or not seat['instance']):
        raise TeamInputError('Use the current live leader session and its exact bound project root.')
    if args.command == 'dispatch' and args.origin == 'owner' and args.request not in seat['requests']:
        raise TeamInputError('Use the request ID of the current owner input in this leader.')
    return seat


def _open(home, *, read_only=False):
    # Share the allocator's private database: seat changes, reservations and
    # out-of-band worker allocations must be visible in one bounded transaction.
    runtime = home / 'runtime'
    path = runtime / 'addressing.sqlite3'
    _directory(home, private=True, create=False)
    _directory(runtime, private=True, create=False)
    _private_database(path, create=False)
    mode = 'ro' if read_only else 'rw'
    db = sqlite3.connect(path.as_uri() + '?mode=' + mode, uri=True, isolation_level=None, timeout=1)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA trusted_schema=OFF')
    if not read_only:
        db.execute('PRAGMA synchronous=FULL')
        db.execute('PRAGMA secure_delete=ON')
    return db


def assignment_leader(machine, project, assignment):
    """Return the original seat, never the sender of a later follow-up or the current seat."""
    with closing(_open(instance_home(), read_only=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='fleet_jobs'").fetchone():
            return None  # A manual assignment can predate the dispatcher.
        row = db.execute(f'SELECT leader,generation FROM {_QUEUE} WHERE machine=? AND project=? AND assignment=?',
                         (machine, project, assignment)).fetchone()
        return tuple(row) if row else None


# One assignment owns one FIFO position. Multiple request IDs can point to
# that position, never submit another brief into an already running worker.
_SCHEMA = (
    '''CREATE TABLE IF NOT EXISTS fleet_limits (
        machine TEXT, project TEXT, capacity INTEGER NOT NULL CHECK(capacity BETWEEN 1 AND 999),
        PRIMARY KEY(machine, project))''',
    '''CREATE TABLE IF NOT EXISTS fleet_jobs (
        id INTEGER PRIMARY KEY, machine TEXT, project TEXT, assignment TEXT, request TEXT,
        binding TEXT, profile TEXT, nickname TEXT, scope TEXT, payload TEXT, brief_sha256 TEXT, state TEXT, started REAL,
        session TEXT, terminal TEXT, created INTEGER, launch TEXT, instance TEXT, observed TEXT, revision INTEGER DEFAULT 0,
        UNIQUE(machine, project, assignment))''',
    '''CREATE INDEX IF NOT EXISTS fleet_pending ON fleet_jobs(machine, project, id) WHERE state != 'closed' ''',
    '''CREATE TABLE IF NOT EXISTS fleet_requests (
        machine TEXT, project TEXT, request TEXT, assignment TEXT, fingerprint TEXT,
        origin TEXT, leader TEXT, generation INTEGER, PRIMARY KEY(machine, project, request))''',
)


class _Fleet:
    def __init__(self, db, app, seat):
        self.db, self.app, self.seat = db, app, seat
        self.key = seat['machine_id'], seat['project_id']
        self.root = Path(seat['cwd'])
        with app.local(self.root, project_id=self.key[1]) as store:
            self.cohort = {k: store.binding[k] for k in ('instance_id', 'recovery_epoch')}
            if store.root != self.root or seat['binding'] != digest([str(self.root), *self.cohort.values()]):
                raise TeamInputError('Select the exact project root and binding of the live leader.')
        self.binding = digest([str(app.home), seat['binding']])
        self.actor = seat['session_id'], seat['generation'], seat['profile'], seat['nickname']
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='fleet_jobs'").fetchone():
            with self.write():
                for statement in _SCHEMA:
                    db.execute(statement)

    @contextmanager
    def write(self):
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            if address_local.seat_generation(self.db, *self.key, self.seat['session_id']) != self.seat['generation']:
                raise TeamInputError('The leader seat changed. Inspect the queue from its current holder.')
            yield

    def limit(self):
        row = self.db.execute('SELECT capacity FROM fleet_limits WHERE machine=? AND project=?', self.key).fetchone()
        return row[0] if row else DEFAULT_LIMIT

    def configure(self, limit):
        if not 1 <= limit <= 999:
            raise TeamInputError('Set the worker limit between 1 and 999.')
        with self.write():
            self.db.execute('INSERT INTO fleet_limits VALUES (?,?,?) ON CONFLICT(machine,project) '
                            'DO UPDATE SET capacity=excluded.capacity', (*self.key, limit))

    def submit(self, args, data):
        request = record_uuid(args.request)
        assignment = data.get('assignment') or str(uuid5(UUID(self.key[1]), f'fleet:{self.key[0]}:{request}'))
        fingerprint = digest([args.origin, data])
        payload = json.dumps(data, ensure_ascii=False)
        pin = sha256(data['brief'].encode()).hexdigest()
        scope = digest(data['scope'].strip().casefold()) if 'scope' in data else None
        if 'assignment' in data and not self.db.execute(
            'SELECT 1 FROM fleet_jobs WHERE machine=? AND project=? AND assignment=?', (*self.key, assignment)
        ).fetchone():
            with team_case._binding(self.root, self.key[1], assignment, starting=True) as (_, cohort, task, _):
                if cohort != self.cohort or 'team_assignment' in task['data'] or 'team_close' in task['data']:
                    raise TeamInputError('Select an unassigned active task or inspect its existing worker.')
        with self.write():
            prior = self.db.execute('SELECT fingerprint FROM fleet_requests WHERE machine=? AND project=? AND request=?',
                                    (*self.key, request)).fetchone()
            if prior:
                if prior[0] != fingerprint:
                    raise TeamInputError('This request already has different inputs. Inspect its original queue entry.')
                return True
            self.db.execute('INSERT INTO fleet_requests VALUES (?,?,?,?,?,?,?,?)',
                            (*self.key, request, assignment, fingerprint, args.origin, self.seat['session_id'],
                             self.seat['generation']))
            self.db.execute('''INSERT INTO fleet_jobs (machine,project,assignment,request,binding,profile,nickname,
                             scope,payload,brief_sha256,state) VALUES (?,?,?,?,?,?,?,?,?,?,'admitted')
                             ON CONFLICT(machine,project,assignment) DO NOTHING''',
                            (*self.key, assignment, request, self.binding, self.seat['profile'], self.seat['nickname'],
                             scope, payload, pin))
        return False

    def _stage_task(self, job):
        # An interrupted admission can be recovered by inspecting the exact
        # deterministic record. Never replace another record or reopen a task.
        data = json.loads(job['payload'])
        task = job['assignment']
        with self.app.local(self.root, project_id=self.key[1]) as store:
            if store.root != self.root or not self.cohort.items() <= store.binding.items():
                raise TeamInputError('Restore the project binding that accepted this request.')
            token = store.context_view(active=False, nexus=False)['token']
            entry = store.lookup(task, token)
            if not entry and 'assignment' not in data:
                value = {'title': data['title'], 'state': 'open', 'added_on': date.today().isoformat()}
                result = local_write(store, token, 'task', value, 'Create the requested fleet assignment', record_id=task)
                entry = store.lookup(task, result['token'])
            record = entry['record'] if entry else {}
            body = record.get('data', {})
            if (record.get('kind') != 'task' or body.get('state') not in ('open', 'in_progress')
                    or 'team_assignment' in body or 'team_close' in body
                    or 'assignment' not in data and body.get('title') != data['title']):
                raise TeamInputError('Select a live, unassigned project task.')

    def _ours(self, job):
        return (job['leader'], job['generation'], job['profile'], job['nickname']) == self.actor

    def _prepare(self):
        jobs = self.db.execute(f"SELECT id,assignment,payload FROM {_QUEUE} WHERE machine=? AND project=? "
                               "AND binding=? AND leader=? AND generation=? AND profile=? AND nickname=? "
                               "AND state='admitted' ORDER BY id", (*self.key, self.binding, *self.actor)).fetchall()
        for job in jobs:
            try:
                self._stage_task(job)
                state = 'queued'
            except StaleView:
                continue  # A changed local snapshot must first be read again by recover.
            except UNAVAILABLE:
                state = 'task_hold'
            with self.write():
                self.db.execute("UPDATE fleet_jobs SET state=? WHERE id=? AND state='admitted'", (state, job['id']))

    def _claim(self):
        if not self.db.execute(f"SELECT 1 FROM {_QUEUE} WHERE machine=? AND project=? AND binding=? "
                               "AND leader=? AND generation=? AND profile=? AND nickname=? AND state='queued' LIMIT 1",
                               (*self.key, self.binding, *self.actor)).fetchone():
            return None
        with self.write():
            held = {r[0] for r in self.db.execute("SELECT assignment FROM workers WHERE machine=? AND project=? "
                                                 "AND state NOT IN ('closed','abandoned')", self.key)}
            jobs = self.db.execute(f"SELECT id,assignment,scope,binding,state,leader,generation,profile,nickname FROM {_QUEUE} "
                                   "WHERE machine=? AND project=? AND state NOT IN ('closed','abandoned') ORDER BY id", self.key).fetchall()
            scopes = set()
            for job in jobs:
                if job['state'] not in ('admitted', 'queued', 'task_hold'):
                    held.add(job['assignment'])
                    if job['scope']:
                        scopes.add(job['scope'])
            if len(held) >= self.limit():
                return None
            for job in jobs:
                if job['binding'] != self.binding or not self._ours(job) or job['scope'] in scopes:
                    continue
                if job['state'] == 'admitted':
                    break  # An earlier admission has not finished creating its task yet.
                if job['state'] == 'queued' and job['assignment'] not in held:
                    return self.db.execute("UPDATE fleet_jobs SET state='launching',started=? WHERE id=? RETURNING *",
                                           (time.time(), job['id'])).fetchone()

    def _directory(self, job, worker):
        if job['session'] and job['session'] != worker['session']:
            raise TeamInputError('The worker session changed; inspect the original assignment.')
        return team_case.assignment_path(self.root, job['assignment'], worker['session'])

    def _expected(self, job, worker):
        return dict(machine=self.key[0], project_id=self.key[1], assignment_id=job['assignment'],
                    session_id=worker['session'], number=worker['number'], binding=self.cohort,
                    home=str(self.app.home), cwd=str(self.root), profile=job['profile'],
                    nickname=job['nickname'], brief_sha256=job['brief_sha256'])

    def _verify(self, job, worker, manifest):
        if not self._expected(job, worker).items() <= manifest.items():
            raise TeamInputError('The assignment no longer matches the retained launch request.')
        if job['terminal']:
            identity = {'terminal': job['terminal'], 'terminal_created_at': job['created'], 'launch_id': job['launch']}
            if manifest.get('launch_id') == job['launch']:
                if (any(manifest.get(k) != v for k, v in identity.items()) or job['instance'] and
                        manifest.get('native_identity', {}).get('instance') != job['instance']):
                    raise TeamInputError('The worker incarnation changed without a new launch.')
            elif not any(identity.items() <= prior.items() for prior in
                         [*manifest.get('launch_history', []), manifest.get('prior_launch', {})]):
                raise TeamInputError('The replacement launch has no matching predecessor.')

    def _record(self, job, state, manifest=None, observed=None):
        # A late observer may not roll back a newer start acknowledgment or closure.
        with self.write():
            if manifest is None:
                self.db.execute('UPDATE fleet_jobs SET state=?,observed=?,revision=revision+1 WHERE id=? AND revision=?',
                                (state, observed, job['id'], job['revision']))
            else:
                self.db.execute('''UPDATE fleet_jobs SET state=?,session=?,terminal=?,created=?,launch=?,
                                   instance=?,observed=?,payload=NULL,revision=revision+1 WHERE id=? AND revision=?''',
                                (state, manifest['session_id'], manifest.get('terminal'),
                                 manifest.get('terminal_created_at'), manifest.get('launch_id'),
                                 manifest.get('native_identity', {}).get('instance'), observed, job['id'], job['revision']))

    def _worker(self, job):
        return self.db.execute('SELECT session,number,state FROM workers WHERE machine=? AND project=? AND assignment=?',
                               (*self.key, job['assignment'])).fetchone()

    def _observe(self, job, result=None):
        worker = self._worker(job)
        if not worker:
            if job['state'] == 'launching' and (result is not None or time.time() - job['started'] >= _START_WINDOW):
                self._record(job, 'unknown')
            return
        directory = self._directory(job, worker)
        if worker['state'] in ('closed', 'abandoned'):
            receipt = json.loads(team_case.private_bytes(directory.parent, directory.name + '.close.json', 32 * 1024 * 1024))
            self._verify(job, worker, receipt['manifest'])
            if receipt.get('phase') != worker['state']:
                raise TeamInputError('Inspect the original close receipt before releasing capacity.')
            self._record(job, worker['state'], receipt['manifest'])
            return
        if result is None and not self._ours(job):
            return  # A successor may observe closure, never release the original worker.
        if result is None and job['state'] == 'launching' and time.time() - job['started'] < 2:
            return  # Do not contend with an in-flight terminal.run.
        stamp = _stamp(directory)
        if result is None and stamp == job['observed']:
            if job['state'] == 'awaiting_start' and time.time() - job['started'] >= _START_WINDOW:
                self._record(job, 'hold', observed=stamp)
            return
        from_spawn = result is not None
        m = team_case.load_case(directory)
        self._verify(job, worker, m)
        if (job['state'] == 'ready' and m['state'] == 'ready' and m.get('exit_request')
                and job['launch'] == m.get('launch_id')):
            # Launch is settled. An exit transition changes the manifest too;
            # re-running startup against a stopped worker would lose the handback.
            self._record(job, 'ready', m, stamp)
            return
        if result is None and m['state'] in ('launching', 'launched', 'ready'):
            result = team_launch.status(SimpleNamespace(directory=str(directory), wait_seconds=0))
            stamp = _stamp(directory)
            m = team_case.load_case(directory)
            self._verify(job, worker, m)
        if m['state'] == 'prepared':
            state = 'launch_failed'
        elif m['state'] == 'launching':
            state = 'unknown'
            if from_spawn:
                stamp = None  # One status observation can recover a lost terminal.run response.
        elif m['state'] not in ('launched', 'ready'):
            state = 'hold'
        elif (result and result.get('status') == 'ready' and result.get('start_acknowledged') is True
              and result.get('session_id') == worker['session'] and result.get('terminal') == m['terminal']
              and result.get('launch_id') == m.get('launch_id') and m.get('start_acknowledged') is True
              and m['state'] == 'ready'):
            state = 'ready'
        elif (result and result.get('waiting_for') in ('hello', 'start_acknowledgement')
              and result.get('terminal_status') not in ('blocked', 'error') and time.time() - job['started'] < _START_WINDOW):
            state = 'awaiting_start'
            # A hello/ack can arrive between the observation and our local snapshot.
            if m.get('start_acknowledged') or result['waiting_for'] == 'hello' and (directory / 'hello.json').exists():
                stamp = None
        else:
            state = 'hold'
        if state != job['state'] or stamp != job['observed']:
            self._record(job, state, m, stamp)

    def _recover(self):
        jobs = self.db.execute(f"SELECT {_COLUMNS} FROM {_QUEUE} WHERE machine=? AND project=? AND binding=? "
                               "AND state NOT IN ('admitted','queued','task_hold','closed','abandoned') ORDER BY id",
                               (*self.key, self.binding)).fetchall()
        for job in jobs:
            try:
                self._observe(job)
            except UNAVAILABLE:
                # An unavailable observation is a hold, not a reason to poll
                # the core every second. A changed case permits another read.
                worker = self._worker(job)
                stamp = None
                if worker and worker['state'] not in ('closed', 'abandoned'):
                    try:
                        stamp = _stamp(self._directory(job, worker))
                    except (OSError, ValueError):
                        pass
                if job['state'] != 'unknown' or stamp != job['observed']:
                    self._record(job, 'unknown', observed=stamp)

    def _closeout(self, job, task):
        worker = self._worker(job)
        if not worker or worker['state'] in ('resumable', 'closed', 'abandoned'):
            return None
        directory = self._directory(job, worker)
        if os.path.lexists(directory.parent / (directory.name + '.close.json')):
            return dict(status='review_pending', next_action='Inspect the retained close receipt. Resume the existing review or cleanup, never send keys.')
        if worker['state'] == 'incomplete':
            return dict(status='review_pending', next_action='Review the stopped worker and retained evidence; do not restart or delete it.')
        if (worker['state'] != 'active' or job['state'] != 'ready' or not job['terminal'] or not job['instance']
                or task['data'].get('pending_approvals') or task['data'].get('pending_work')):
            return dict(status='hold', next_action='Resolve pending work, approvals or launch uncertainty before handback.')
        expected = self._expected(job, worker)
        expected.update(terminal=job['terminal'], terminal_created_at=job['created'], launch_id=job['launch'],
                        native_identity={'instance': job['instance']})
        return team_exit.supervise(directory, expected, digest(task))

    def supervise(self):
        # Task completion (often after several inline approvals) does not
        # change the launch stamp. Read only this seat's outstanding claims.
        jobs = self.db.execute(f"SELECT {_COLUMNS} FROM {_QUEUE} WHERE machine=? AND project=? AND binding=? "
                               "AND leader=? AND generation=? AND profile=? AND nickname=? AND session IS NOT NULL "
                               "AND state NOT IN ('closed','abandoned') ORDER BY id", (*self.key, self.binding, *self.actor)).fetchall()
        if not jobs:
            return []
        completed = []
        with self.app.local(self.root, project_id=self.key[1]) as store:
            if store.root != self.root or not self.cohort.items() <= store.binding.items():
                raise TeamInputError('Restore the project binding that accepted this request.')
            token = store.context_view(active=False, nexus=False)['token']
            for offset in range(0, len(jobs), MAX_BATCH):
                batch = jobs[offset:offset + MAX_BATCH]
                # Unlike read(), this projection isolates a missing assignment
                # instead of suppressing notices for every other worker.
                rows, _ = store.read_for_write([job['assignment'] for job in batch], token)
                for job, row in zip(batch, rows, strict=True):
                    task = row.get('record', {})
                    if task.get('kind') == 'task' and task['data']['state'] == 'completed' and 'team_close' not in task['data']:
                        completed.append((job, task))
        # Never hold a project or queue transaction during live verification.
        notices = []
        for job, task in completed:
            try:
                result = self._closeout(job, task)
            except UNAVAILABLE:
                result = dict(status='blocked', next_action='Inspect the exact assignment, holds and handback evidence. Do not send input.')
            if result:
                item = self._item(job)
                notices.append({k: item[k] for k in ('assignment_id', 'session_id', 'terminal', 'directory')} | result)
        return notices

    def _launch(self, job, wait_seconds):
        # The only side-effecting launch call, after the claim has committed.
        # No queue, allocator or project lock spans staging, Herdr or worker startup.
        data = json.loads(job['payload'])
        content = data['brief'].encode()
        if sha256(content).hexdigest() != job['brief_sha256']:
            raise TeamInputError('The queued brief changed. Inspect this request before proceeding.')
        with NamedTemporaryFile(dir=self.app.home / 'runtime') as brief:
            brief.write(content)
            brief.flush()
            return team_launch.spawn(SimpleNamespace(cwd=str(self.root), project=self.key[1],
                                     assignment=job['assignment'], machine=self.key[0], nickname=self.seat['nickname'],
                                     profile=self.seat['profile'], slug=None, brief_file=brief.name,
                                     placement='tab', wait_seconds=wait_seconds))

    def service(self, *, recover=False, explicit_request=None):
        if recover:
            self._recover()
        self._prepare()
        # Take one durable position at a time. Never strand a batch of unattempted launches.
        while job := self._claim():
            try:
                result = self._launch(job, _START_WINDOW if job['request'] == explicit_request else 0)
                self._observe(job, result)
            except UNAVAILABLE:
                self._record(job, 'unknown')

    def _item(self, job):
        if job['binding'] != self.binding:
            raise TeamInputError('Restore the original project binding, machine nickname and profile for this queue.')
        state = job['state']
        if state not in ('closed', 'abandoned') and not self._ours(job):
            state = 'handover_hold'
        elif state == 'admitted':
            state = 'queued'
        status = 'hold' if state in _HOLDS and state != 'unknown' else state
        directory = team_case.assignment_path(self.root, job['assignment'], job['session']) if job['session'] else None
        result = dict(status=status, state=state, request_id=job['request'], assignment_id=job['assignment'],
                      project_id=self.key[1], machine=self.key[0], origin=job['origin'],
                      session_id=job['session'], terminal=job['terminal'],
                      terminal_created_at=job['created'], launch_id=job['launch'], instance=job['instance'],
                      directory=str(directory) if directory else None,
                      start_acknowledged=state == 'ready')
        if state in _HOLDS:
            result['next_action'] = _HOLDS[state]
        return result

    def view(self, command, *, request=None, assignment=None):
        pending = f"FROM {_QUEUE} WHERE machine=? AND project=? AND binding=? AND state NOT IN ('closed','abandoned')"
        key = (*self.key, self.binding)
        if request is None and assignment is None:
            rows = self.db.execute(f'SELECT {_COLUMNS} {pending} ORDER BY id', key)
            items = [self._item(row) for row in rows]
            status = {'queue': 'queue', 'recover': 'recovered', 'configure': 'configured'}[command]
            return dict(status=status, items=items, limit=self.limit(), pending=bool(items))
        if request is not None:
            link = self.db.execute('SELECT assignment,origin FROM fleet_requests WHERE machine=? AND project=? AND request=?',
                                   (*self.key, record_uuid(request))).fetchone()
            if not link:
                raise TeamInputError('No such request in the selected project and machine queue.')
            assignment = link['assignment']
        row = self.db.execute(f'SELECT {_COLUMNS} FROM {_QUEUE} WHERE machine=? AND project=? AND assignment=?',
                              (*self.key, record_uuid(assignment))).fetchone()
        if not row:
            raise TeamInputError('No such assignment in the selected project and machine queue.')
        result = self._item(row) | dict(limit=self.limit(), pending=bool(
            self.db.execute(f'SELECT 1 {pending} LIMIT 1', key).fetchone()))
        if request is not None:
            result.update(request_id=request, origin=link['origin'])
            if request != row['request']:
                result.update(original_request_id=row['request'], followup=True)
                result.setdefault('next_action', 'Use the original assignment. No additional brief or message was sent.')
        return result


def _stamp(directory):
    # Stop re-probing held/ready workers on each leader tick. An operator's
    # manual status, resume or hello makes the retained case observable again.
    times = []
    for name in ('manifest.json', 'hello.json'):
        try:
            st = (directory / name).lstat()
            times.append((st.st_ino, st.st_mtime_ns))
        except FileNotFoundError:
            times.append(None)
    return json.dumps(times)


def _run(args):
    data = _input() if args.command == 'dispatch' else None
    seat = _leader(args)
    with closing(LocalApplication()) as app, closing(_open(app.home)) as db:
        fleet = _Fleet(db, app, seat)
        if args.command == 'dispatch':
            repeated = fleet.submit(args, data)
            if not repeated:
                fleet.service(explicit_request=args.request if args.origin == 'explicit' else None)
            return fleet.view('dispatch', request=args.request) | {'duplicate_request': repeated}
        if args.command == 'supervise':
            return dict(status='supervised', closeouts=fleet.supervise())
        if args.command == 'configure':
            fleet.configure(args.limit)
        elif args.command == 'recover':
            fleet.service(recover=True)
            if not args.launch_only:
                return fleet.view('recover') | {'closeouts': fleet.supervise()}
        else:
            return fleet.view('queue', request=args.request, assignment=args.assignment)
        return fleet.view(args.command)


def register(commands):
    for name, description in (
        ('dispatch', 'dispatch sanitized JSON {title,brief,assignment?,scope?} from this live leader'),
        ('queue', 'list pending work or inspect an exact local request or assignment'),
        ('recover', 'recover launches, queued work and outstanding supervised handbacks, without replay'),
        ('supervise', 'stage or inspect file-only exit requests for this leader’s completed assignments; no launch or keys'),
        ('configure', 'set the local project and machine worker limit (default 5)'),
    ):
        parser = commands.add_parser(name, help=description, description=description)
        parser.add_argument('--cwd', required=True)
        parser.add_argument('--session', required=True, help='current registered leader session UUID')
        if name == 'dispatch':
            parser.add_argument('--request', required=True, help='stable UUID for this request')
            parser.add_argument('--origin', choices=('explicit', 'owner'), default='explicit')
        elif name == 'recover':
            parser.add_argument('--launch-only', action='store_true', help='Defer handback while an owner turn or approval is pending.')
        elif name == 'queue':
            selector = parser.add_mutually_exclusive_group()
            selector.add_argument('--request')
            selector.add_argument('--assignment')
        elif name == 'configure':
            parser.add_argument('--limit', type=int, required=True)
        parser.set_defaults(run=_run)

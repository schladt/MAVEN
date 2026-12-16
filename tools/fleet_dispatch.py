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

from . import address_local, fleet_catalog, fleet_routes, team_case, team_close, team_exit, team_launch, team_policy
from .fleet_presence import UNAVAILABLE
from .memory import validation
from .project import instance_home
from .reconcile import local_write
from .reconcile_local import _directory, _private_database, StaleView
from .reconcile_records import MAX_BATCH, digest, record_uuid
from .team_case import TeamInputError
from .turn_memory import LocalApplication

DEFAULT_LIMIT = 5
_SETTINGS_REQUEST = str(UUID(int=0))
_START_WINDOW = 90
_QUEUE = 'fleet_jobs JOIN fleet_requests USING(machine,project,assignment,request)'
_COLUMNS = ('id,assignment,request,binding,profile,nickname,brief_sha256,state,started,session,terminal,created,launch,'
            'instance,observed,revision,leader,generation,origin,route,choice,admission')
_HOLDS = {
    'launch_failed': 'Preparation failed. Inspect the original assignment before requesting a launch.',
    'unknown': 'Inspect the original case and use status on its exact directory. Do not repeat the launch.',
    'hold': 'Inspect the retained worker and its status or close receipt. Do not start a replacement.',
    'awaiting_start': 'Waiting for the worker start acknowledgment. Use recover; do not relaunch.',
    'task_hold': 'Inspect the bound task and local write outcome before assigning any further work.',
    'handover_hold': 'The original leader, profile or nickname changed. Review this assignment and hand it back explicitly; '
                     'do not automatically transfer, repeat or restart the work.',
}


def _input(*, revise=False):
    raw = sys.stdin.buffer.read(512 * 1024 + 1)
    try:
        if len(raw) > 512 * 1024:
            raise ValueError
        data = validation.decode_json(raw.decode('utf-8'))
        if revise:
            validation.fields(data, {'brief'}, set())
        else:
            validation.fields(data, {'title', 'brief'}, {'assignment', 'scope'})
            validation.text(data['title'], 240)
        validation.text(data['brief'], 65536)
        if len(data['brief'].encode()) > 65536 or not data.get('title', ' ').isprintable():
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
    if (args.command in ('intake', 'revise') or args.command == 'dispatch' and args.origin == 'owner') and args.request not in seat['requests']:
        raise TeamInputError('Use the request ID of the current owner input in this leader.')
    if args.command in ('select', 'cancel') or args.command == 'settings' and args.preset is not None:
        choice = dict(request=_SETTINGS_REQUEST if args.command == 'settings' else args.request,
                      revision=args.revision, preset=getattr(args, 'preset', None))
        if seat.get('choices') != [choice]:
            raise TeamInputError('Use the original leader’s native /fleet controls. A command alone is not an owner selection.')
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
    '''CREATE TABLE IF NOT EXISTS fleet_intakes (
        machine TEXT, project TEXT, request TEXT, seat TEXT NOT NULL, configured INTEGER NOT NULL,
        prompt_digest TEXT NOT NULL, created INTEGER NOT NULL, disposition TEXT,
        PRIMARY KEY(machine, project, request))''',
    '''CREATE INDEX IF NOT EXISTS fleet_unsubmitted ON fleet_intakes(machine,project,seat,prompt_digest)
       WHERE disposition IS NULL''',
    '''CREATE TABLE IF NOT EXISTS fleet_cancellations (
        machine TEXT, project TEXT, request TEXT, original TEXT, binding TEXT, choice TEXT,
        PRIMARY KEY(machine, project, request))''',
    '''CREATE TABLE IF NOT EXISTS fleet_settings (
        scope TEXT PRIMARY KEY, route TEXT NOT NULL, revision INTEGER NOT NULL)''',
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
        self.settings_key = digest([self.key, self.binding, seat['profile']])
        self.intake_seat = digest([self.settings_key, self.actor])
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='fleet_intakes'").fetchone():
            with self.write():
                for statement in _SCHEMA:
                    db.execute(statement)
                # Pre-selection jobs already have an admitted place and their
                # original omp launch semantics. Never reinterpret a saved job.
                if not db.execute("SELECT 1 FROM pragma_table_info('fleet_jobs') WHERE name='admission'").fetchone():
                    db.execute('ALTER TABLE fleet_jobs ADD COLUMN route TEXT')
                    db.execute('ALTER TABLE fleet_jobs ADD COLUMN choice TEXT')
                    db.execute('ALTER TABLE fleet_jobs ADD COLUMN admission INTEGER')
                    db.execute('UPDATE fleet_jobs SET admission=id')
                    db.execute('CREATE UNIQUE INDEX fleet_order ON fleet_jobs(admission)')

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

    def _settings(self):
        row = self.db.execute('SELECT route,revision FROM fleet_settings WHERE scope=?', (self.settings_key,)).fetchone()
        return (json.loads(row[0]), row[1]) if row else (None, 0)

    def settings(self, args):
        saved, version = self._settings()
        result = dict(status='settings', version=version, current=_summary(saved) if saved else None)
        if not args.harness:
            if args.preset is not None:
                raise TeamInputError('Choose a harness first.')
            return result
        catalog = fleet_catalog.manual_choices(self.app.home, self.seat, args.harness)
        options = [x for x in catalog['options'] if x['eligible'] and x['route']['harness'] == args.harness]
        # Bind only what the owner is choosing. A meter tick need not invalidate a dialog.
        routes = [x['route'] for x in options]
        revision = int(digest([self.settings_key, self.actor, version, args.harness, routes])[:13], 16) + 1
        if args.preset is None:
            unavailable = [{k: x[k] for k in ('label', 'model', 'effort', 'pool', 'reason') if k in x}
                           for x in catalog['options'] if x['harness'] == args.harness and not x['eligible']]
            return result | dict(revision=revision, options=[_summary(r) for r in routes], unavailable=unavailable,
                                 reason=catalog.get('unavailable', {}).get(args.harness))
        chosen = [r for r in routes if r['id'] == args.preset]
        if args.revision != revision or len(chosen) != 1:
            raise TeamInputError('Worker availability changed. Choose again with /fleet.')
        route = chosen[0]
        fleet_catalog.validate(self.app.home, self.seat, route)
        with self.write():
            if self._settings()[1] != version:
                raise TeamInputError('Another selection was saved. Reopen /fleet.')
            self.db.execute('INSERT OR REPLACE INTO fleet_settings VALUES (?,?,?)',
                            (self.settings_key, json.dumps(route), version + 1))
        return dict(status='settings', version=version + 1, current=_summary(route))

    def _ticket(self, request):
        row = self.db.execute('SELECT * FROM fleet_intakes WHERE machine=? AND project=? AND request=?',
                              (*self.key, record_uuid(request))).fetchone()
        if row and row['seat'] != self.intake_seat:
            raise TeamInputError('Return to the original leader session, machine, project and profile.')
        return row

    @staticmethod
    def _intake_item(row):
        state = row['disposition'] or 'awaiting_brief'
        revision = int(digest([row['seat'], row['request'], row['configured'], row['prompt_digest']])[:13], 16) + 1
        return dict(status=state, state=state, request_id=row['request'], configured=row['configured'],
                    created=row['created'], prompt_digest=row['prompt_digest'], revision=revision,
                    next_action='Use /fleet-pending in the original leader to resume or cancel.' if not row['disposition']
                    else 'Inspect the original disposition. Do not submit another assignment.')

    def intake(self, args):
        """Reserve an owner gesture before agent delivery. No prompt, task, launch or quota probe."""
        request = record_uuid(args.request)
        with self.write():
            row = self._ticket(request)
            if args.assignment:
                # A continuation consumes this ticket before sending. Even a lost
                # reply cannot subsequently create a second, independent worker.
                if not row or row['disposition']:
                    raise TeamInputError('Check the original follow-up receipt. Do not resend.')
                job = self.db.execute(f'SELECT {_COLUMNS} FROM {_QUEUE} WHERE machine=? AND project=? AND assignment=?',
                                      (*self.key, record_uuid(args.assignment))).fetchone()
                if not job or job['state'] != 'ready' or not self._ours(job) or job['binding'] != self.binding:
                    raise TeamInputError('Check the original worker in this project. Do not start a replacement.')
                self.db.execute("UPDATE fleet_intakes SET disposition='followup' WHERE machine=? AND project=? AND request=?",
                                (*self.key, request))
                return self._item(job)
            if (not args.prompt_digest or len(args.prompt_digest) != 64
                    or any(c not in '0123456789abcdef' for c in args.prompt_digest)
                    or not args.configured or args.configured != self._settings()[1]):
                raise TeamInputError('Worker settings changed. Review /fleet before delegating.')
            if row:
                if row['configured'] != args.configured or row['prompt_digest'] != args.prompt_digest:
                    raise TeamInputError('This delegation already has different inputs. Check /fleet-pending.')
            else:
                if self.db.execute('SELECT 1 FROM fleet_requests WHERE machine=? AND project=? AND request=?',
                                   (*self.key, request)).fetchone():
                    raise TeamInputError('This request already has a queue entry. Inspect that assignment.')
                if self.db.execute('SELECT 1 FROM fleet_intakes WHERE machine=? AND project=? AND seat=? '
                                   'AND prompt_digest=? AND disposition IS NULL',
                                   (*self.key, self.intake_seat, args.prompt_digest)).fetchone():
                    raise TeamInputError('This delegation is already pending. Resume or cancel it with /fleet-pending.')
                self.db.execute('INSERT INTO fleet_intakes VALUES (?,?,?,?,?,?,?,NULL)',
                                (*self.key, request, self.intake_seat, args.configured, args.prompt_digest, int(time.time())))
                row = self._ticket(request)
            return self._intake_item(row)

    def _retired(self, request):
        return self.db.execute('SELECT original,binding,choice FROM fleet_cancellations '
                               'WHERE machine=? AND project=? AND request=?', (*self.key, request)).fetchone()

    def _release_cancelled(self, assignment):
        previous = self.db.execute("SELECT request,binding,choice FROM fleet_jobs WHERE machine=? AND project=? "
                                   "AND assignment=? AND state='cancelled'", (*self.key, assignment)).fetchone()
        if not previous:
            return
        if previous['binding'] != self.binding:
            raise TeamInputError('Restore the original project binding before reassigning this task.')
        # Archive the cancellation for every original request, including
        # aliases and clarifications. Never redirect an old UUID to new work.
        self.db.execute('''INSERT OR IGNORE INTO fleet_cancellations
                           SELECT machine,project,request,?,?,? FROM fleet_requests
                           WHERE machine=? AND project=? AND assignment=?''', (*previous, *self.key, assignment))
        self.db.execute("DELETE FROM fleet_jobs WHERE machine=? AND project=? AND assignment=? AND state='cancelled'",
                        (*self.key, assignment))

    def submit(self, args, data):
        request = record_uuid(args.request)
        assignment = data.get('assignment') or str(uuid5(UUID(self.key[1]), f'fleet:{self.key[0]}:{request}'))
        fingerprint = digest([args.origin, data])
        payload = json.dumps(data, ensure_ascii=False)
        pin = sha256(data['brief'].encode()).hexdigest()
        scope = digest(data['scope'].strip().casefold()) if 'scope' in data else None
        saved, version = self._settings()
        requested = getattr(args, 'configured', None)
        ticket = self._ticket(request)
        if ticket and (ticket['disposition'] or args.origin != 'owner' or requested != ticket['configured']):
            raise TeamInputError('Use the original pending delegation in this leader. Do not start another worker.')
        if not self.db.execute('SELECT 1 FROM fleet_requests WHERE machine=? AND project=? AND request=?',
                               (*self.key, request)).fetchone():
            if requested is not None and (not saved or version != requested):
                raise TeamInputError('Fleet configuration changed. No new worker started.')
            if saved:
                if requested is not None:
                    offer = fleet_catalog.manual_choices(self.app.home, self.seat, saved['harness'])
                    if not any(x['eligible'] and x['route'] == saved for x in offer['options']):
                        raise TeamInputError('Saved worker unavailable. Check sign-in or choose another with /fleet.')
                fleet_catalog.validate(self.app.home, self.seat, saved)
        if 'assignment' in data and not self.db.execute(
            "SELECT 1 FROM fleet_jobs WHERE machine=? AND project=? AND assignment=? AND state!='cancelled' "
            "UNION ALL SELECT 1 FROM fleet_requests WHERE machine=? AND project=? AND request=?",
            (*self.key, assignment, *self.key, request)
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
            if self._settings()[1] != version:
                raise TeamInputError('Fleet configuration changed. No new worker started.')
            if self._ticket(request) != ticket:
                raise TeamInputError('This delegation changed. Inspect its original disposition.')
            if ticket:
                if not self.db.execute('DELETE FROM fleet_intakes WHERE machine=? AND project=? AND request=? '
                                       'AND seat=? AND disposition IS NULL', (*self.key, request, self.intake_seat)).rowcount:
                    raise TeamInputError('This delegation was already handled. Inspect its original disposition.')
            self._release_cancelled(assignment)
            self.db.execute('INSERT INTO fleet_requests VALUES (?,?,?,?,?,?,?,?)',
                            (*self.key, request, assignment, fingerprint, args.origin, self.seat['session_id'],
                             self.seat['generation']))
            self.db.execute('''INSERT INTO fleet_jobs (machine,project,assignment,request,binding,profile,nickname,
                             scope,payload,brief_sha256,state,route,admission) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,
                             CASE WHEN ? THEN (SELECT coalesce(max(admission),0)+1 FROM fleet_jobs) END)
                             ON CONFLICT(machine,project,assignment) DO NOTHING''',
                            (*self.key, assignment, request, self.binding, self.seat['profile'], self.seat['nickname'],
                             scope, payload, pin, 'admitted' if saved else 'awaiting_selection',
                             json.dumps(saved) if saved else None, bool(saved)))
        return False

    def _offer(self, job):
        data = json.loads(job['payload'])
        offer = fleet_catalog.choices(self.app.home, self.seat)
        # Honor constraints on deferred pre-upgrade briefs, never infer new ones from prose.
        harness = data.get('harness')
        if harness:
            offer['options'] = [x for x in offer['options'] if x['harness'] == harness]
        revision = int(digest([job['request'], job['assignment'], self.binding, self.actor,
                               job['revision'], data, offer])[:13], 16) + 1
        return offer | dict(revision=revision, title=data['title'], harness=harness)

    def _pending(self, request):
        job = self.db.execute(f'SELECT {_COLUMNS},payload FROM {_QUEUE} WHERE machine=? AND project=? AND request=?',
                              (*self.key, record_uuid(request))).fetchone()
        if not job or job['binding'] != self.binding or not self._ours(job):
            raise TeamInputError('Inspect the original selection from the leader that received it.')
        return job

    def choose(self, request, *, revision=None, preset=None):
        if ticket := self._ticket(request):
            if (preset is not None or ticket['disposition'] not in (None, 'cancelled')
                    or revision != self._intake_item(ticket)['revision']):
                raise TeamInputError('Review the current delegation in /fleet-pending.')
            with self.write():
                return bool(self.db.execute("UPDATE fleet_intakes SET disposition='cancelled' WHERE machine=? AND project=? "
                                            "AND request=? AND disposition IS NULL", (*self.key, request)).rowcount)
        if retired := self._retired(request):
            if preset is None and request == retired['original'] and json.loads(retired['choice']) == [revision, None]:
                return False
            raise TeamInputError('This request was cancelled. Inspect its retained disposition.')
        job = self._pending(request)
        if job['state'] not in ('awaiting_selection', 'route_hold'):
            if job['choice'] and json.loads(job['choice']) == [revision, preset]:
                return False
            raise TeamInputError('A different choice already settled this request. Inspect its original queue entry.')
        offer = self._offer(job)
        if revision != offer['revision']:
            return None  # A fresh choice is required; never resubmit the old gesture.
        selected = None
        if preset is not None:
            matches = [item for item in offer['options'] if item['id'] == preset and item['eligible']]
            if len(matches) != 1:
                raise TeamInputError('Choose one currently eligible preset. Never switch providers implicitly.')
            route = matches[0]['route']
            try:
                fleet_catalog.validate(self.app.home, self.seat, route)
            except (OSError, ValueError):
                return None
            selected = json.dumps(route)
        with self.write():
            # The claimant sees a route only after the native decision commits.
            # Deferred tickets occupy no slot or place in the scope FIFO.
            state = 'admitted' if selected else 'cancelled'
            changed = self.db.execute('''UPDATE fleet_jobs SET state=?,choice=?,route=?,revision=revision+1,
                payload=CASE WHEN ? THEN payload END,
                admission=CASE WHEN ? THEN coalesce(admission,(SELECT coalesce(max(admission),0)+1 FROM fleet_jobs)) END
                WHERE id=? AND revision=? AND request=? AND state IN ('awaiting_selection','route_hold')''',
                (state, json.dumps([revision, preset]), selected, bool(selected), bool(selected), job['id'], job['revision'], request))
            if not changed.rowcount:
                current = self._pending(request)
                if current['choice'] and json.loads(current['choice']) == [revision, preset]:
                    return False
                raise TeamInputError('Selection changed while the picker was open. Inspect the same request.')
        return True

    def revise(self, args, clarification):
        request, assignment = record_uuid(args.request), record_uuid(args.assignment)
        fingerprint = digest(['clarification', assignment, clarification])
        with self.write():
            if self._ticket(request):
                raise TeamInputError('Use the original delegation in /fleet-pending, not a clarification.')
            row = self.db.execute(f'SELECT {_COLUMNS},payload FROM {_QUEUE} WHERE machine=? AND project=? AND assignment=?',
                                  (*self.key, assignment)).fetchone()
            if not row or row['binding'] != self.binding or not self._ours(row):
                raise TeamInputError('Return to the original leader and pending assignment.')
            prior = self.db.execute('SELECT fingerprint FROM fleet_requests WHERE machine=? AND project=? AND request=?',
                                    (*self.key, request)).fetchone()
            if prior:
                if prior[0] != fingerprint:
                    raise TeamInputError('That clarification already has different inputs.')
                retired = self._retired(request)
                return retired['original'] if retired else row['request']
            if row['state'] != 'awaiting_selection':
                raise TeamInputError('The assignment is no longer awaiting selection. Check the original worker.')
            data = json.loads(row['payload'])
            data['brief'] += '\n\nClarification: ' + clarification
            raw = data['brief'].encode()
            if len(raw) > 65536:
                raise TeamInputError('Keep the combined brief within 65536 bytes.')
            self.db.execute('INSERT INTO fleet_requests VALUES (?,?,?,?,?,?,?,?)',
                            (*self.key, request, assignment, fingerprint, 'owner', *self.actor[:2]))
            self.db.execute('UPDATE fleet_jobs SET payload=?,brief_sha256=?,revision=revision+1 WHERE id=?',
                            (json.dumps(data), sha256(raw).hexdigest(), row['id']))
            return row['request']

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
                                   "WHERE machine=? AND project=? AND admission IS NOT NULL AND state NOT IN ('closed','abandoned') "
                                   "ORDER BY admission", self.key).fetchall()
            scopes = set()
            for job in jobs:
                if job['state'] not in ('admitted', 'queued', 'task_hold', 'route_hold'):
                    held.add(job['assignment'])
                    if job['scope']:
                        scopes.add(job['scope'])
            if len(held) >= self.limit():
                return None
            for job in jobs:
                if job['scope'] in scopes:
                    continue
                if job['scope']:
                    # An earlier held admission reserves its scope, not capacity.
                    scopes.add(job['scope'])
                if job['binding'] != self.binding or not self._ours(job):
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
                    nickname=job['nickname'], brief_sha256=job['brief_sha256'],
                    **({'route': json.loads(job['route'])} if job['route'] else {}))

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
        native = job['route'] and json.loads(job['route'])['harness'] == 'agy'
        native_start = native and job['state'] == 'awaiting_start'
        # A permission prompt can hold a worker just after acknowledgment.
        # Stop and the final idle status may arrive in either order.
        watch_launch = job['launch'] if native and job['state'] == 'hold' else None
        stamp = _stamp(directory, watch_launch=watch_launch)
        if result is None and not native_start and stamp == job['observed']:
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
            if not watch_launch or result.get('status') == 'ready':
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
              and (team_launch.is_agy(m) or result.get('terminal_status') not in ('blocked', 'error'))
              and time.time() - job['started'] < _START_WINDOW):
            state = 'awaiting_start'
            # A hello/ack can arrive between the observation and our local snapshot.
            if m.get('start_acknowledged') or result['waiting_for'] == 'hello' and (directory / 'hello.json').exists():
                stamp = None
        else:
            state = 'hold'
        if state != job['state'] or stamp != job['observed']:
            self._record(job, state, m, stamp)

    def _native_activity(self, item):
        """Display evidence only. A finished Herdr turn is not a published report."""
        from . import fleet_agy, team_work
        if item['harness'] != 'agy' or item['state'] not in ('awaiting_start', 'hold', 'ready') or not item['directory']:
            return
        directory = Path(item['directory'])
        try:
            m = team_case.load_case(directory)
            if m.get('launch_id') != item['launch_id'] or m.get('exit_request'):
                return
            try:
                proof = fleet_agy._receipt(m)
            except FileNotFoundError:
                proof = {}
            if proof.get('invalid'):
                item['attention'] = proof.get('reason') or 'Antigravity startup verification failed. Inspect this worker.'
                return
            with team_launch._core(m['machine']) as call:
                row = team_launch._observed(call, m)
            status = (row.get('status') or {}) if row else {}
            if not row or row['state'] != 'live':
                item['attention'] = 'Antigravity exited. Check the original report and work before closing.'
            elif status.get('state') == 'blocked':
                item['attention'] = ('Review the folder trust prompt in Antigravity.' if status.get('msg') == 'Trust this folder?'
                                     else 'Antigravity needs input. Review the prompt in the worker tab.')
            elif status.get('state') == 'error':
                item['attention'] = 'Antigravity reported an error. Inspect the worker tab.'
            elif status.get('state') == 'done' and not (directory / team_work.REPORT_RECEIPT).exists():
                item['attention'] = ('Turn ended without a report. Check the work before marking it complete.'
                                     if m.get('start_acknowledged') else
                                     'Startup stopped before acknowledgment. The worker did not start the assignment.')
            elif item['state'] == 'hold':
                item['attention'] = 'Startup not confirmed. Check the original worker’s hello and permissions.'
        except UNAVAILABLE:
            item['attention'] = 'Cannot verify Antigravity status. Inspect the original worker tab.'

    def _recover(self):
        jobs = self.db.execute(f"SELECT {_COLUMNS} FROM {_QUEUE} WHERE machine=? AND project=? AND binding=? "
                               "AND state NOT IN ('awaiting_selection','cancelled','admitted','queued','task_hold','closed','abandoned') ORDER BY id",
                               (*self.key, self.binding)).fetchall()
        for job in jobs:
            if job['state'] == 'route_hold':
                if self._ours(job):
                    try:
                        fleet_catalog.validate(self.app.home, self.seat, json.loads(job['route']))
                    except UNAVAILABLE:
                        continue
                    self._record(job, 'queued')
                continue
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
        expected = self._expected(job, worker)
        expected.update(terminal=job['terminal'], terminal_created_at=job['created'], launch_id=job['launch'],
                        native_identity={'instance': job['instance']})
        if os.path.lexists(directory.parent / (directory.name + '.close.json')):
            outcome = team_close.cleanup_reviewed(directory, expected)
            if outcome['status'] == 'closed':
                self._observe(job)
                return None
            return outcome
        if not task or task['data']['state'] != 'completed' or 'team_close' in task['data']:
            return None
        if worker['state'] == 'incomplete':
            return dict(status='review_pending', next_action='Review the stopped worker and retained evidence; do not restart or delete it.')
        if (worker['state'] != 'active' or job['state'] != 'ready' or not job['terminal'] or not job['instance']
                or task['data'].get('pending_approvals') or task['data'].get('pending_work')):
            return dict(status='hold', next_action='Resolve pending work, approvals or launch uncertainty before handback.')
        return team_exit.supervise(directory, expected, digest(task))

    def supervise(self):
        # Task completion (often after several inline approvals) does not
        # change the launch stamp. Read only this seat's outstanding claims.
        jobs = self.db.execute(f"SELECT {_COLUMNS} FROM {_QUEUE} WHERE machine=? AND project=? AND binding=? "
                               "AND leader=? AND generation=? AND profile=? AND nickname=? AND session IS NOT NULL "
                               "AND state NOT IN ('closed','abandoned') ORDER BY id", (*self.key, self.binding, *self.actor)).fetchall()
        if not jobs:
            return []
        candidates = []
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
                    if task.get('kind') == 'task':
                        candidates.append((job, task))
        # Never hold a project or queue transaction during live verification.
        notices = []
        for job, task in candidates:
            try:
                result = self._closeout(job, task)
            except UNAVAILABLE:
                result = dict(status='blocked', next_action='Inspect the exact assignment, holds and handback evidence. Do not send input.')
            if result:
                item = self._item(job)
                notices.append({k: item[k] for k in ('assignment_id', 'session_id', 'terminal', 'directory', 'harness')} | result)
        return notices

    def _launch(self, job, wait_seconds):
        # The only side-effecting launch call, after the claim has committed.
        # No queue, allocator or project lock spans staging, Herdr or worker startup.
        data = json.loads(job['payload'])
        route = json.loads(job['route']) if job['route'] else None
        if route:
            try:
                fleet_catalog.validate(self.app.home, self.seat, route)
            except (OSError, ValueError):
                # No external effect occurred, unlike an ambiguous terminal.run.
                self._record(job, 'route_hold')
                return None
        content = data['brief'].encode()
        if sha256(content).hexdigest() != job['brief_sha256']:
            raise TeamInputError('The queued brief changed. Inspect this request before proceeding.')
        with NamedTemporaryFile(dir=self.app.home / 'runtime') as brief:
            brief.write(content)
            brief.flush()
            return team_launch.spawn(SimpleNamespace(cwd=str(self.root), project=self.key[1],
                                     assignment=job['assignment'], machine=self.key[0], nickname=self.seat['nickname'],
                                     profile=self.seat['profile'], slug=None, brief_file=brief.name,
                                     placement='tab', wait_seconds=wait_seconds, route=route, managed=True))

    def service(self, *, recover=False, explicit_request=None):
        if recover:
            self._recover()
        self._prepare()
        # Take one durable position at a time. Never strand a batch of unattempted launches.
        while job := self._claim():
            try:
                result = self._launch(job, _START_WINDOW if job['request'] == explicit_request else 0)
                if result is not None:
                    self._observe(job, result)
            except UNAVAILABLE:
                self._record(job, 'unknown')

    def _item(self, job):
        if job['binding'] != self.binding:
            raise TeamInputError('Restore the original project binding, machine nickname and profile for this queue.')
        state = job['state']
        if state not in ('closed', 'abandoned', 'cancelled') and not self._ours(job):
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
                      harness='omp',
                      start_acknowledged=state == 'ready')
        if state in ('awaiting_selection', 'route_hold'):
            current = self._pending(job['request'])
            if current['state'] != state:
                return self._item(current)
            offer = self._offer(current)
            result['harness'] = offer.get('harness')
            result.update(revision=offer['revision'], title=offer['title'])
            result['options'] = _display(offer)
            result['next_action'] = ('Choose a worker with /fleet-pending.'
                                     if any(item['eligible'] for item in result['options']) else
                                     'No qualified worker preset. Check catalog show and refresh local route evidence.')
            if state == 'route_hold':
                result.update(status='awaiting_selection', state='awaiting_selection', stale=True,
                              next_action='This worker is unavailable. Open /fleet-pending to choose again.')
        elif job['route']:
            route = json.loads(job['route'])
            result['harness'] = route['harness']
            result['route'] = _summary(route)
        if state in _HOLDS:
            result['next_action'] = _HOLDS[state]
        return result

    def view(self, command, *, request=None, assignment=None):
        pending = f"FROM {_QUEUE} WHERE machine=? AND project=? AND binding=? AND state NOT IN ('closed','abandoned','cancelled')"
        key = (*self.key, self.binding)
        if request is None and assignment is None:
            rows = self.db.execute(f'SELECT {_COLUMNS} {pending} ORDER BY id', key)
            items = [self._item(row) for row in rows]
            if command == 'recover':
                for item in items:
                    self._native_activity(item)
            if command == 'queue':
                items.extend(self._intake_item(row) for row in self.db.execute(
                    'SELECT * FROM fleet_intakes WHERE machine=? AND project=? AND seat=? AND disposition IS NULL ORDER BY rowid',
                    (*self.key, self.intake_seat)))
            status = {'queue': 'queue', 'recover': 'recovered', 'configure': 'configured'}[command]
            return dict(status=status, items=items, limit=self.limit(), pending=bool(items))
        if request is not None:
            if ticket := self._ticket(request):
                return self._intake_item(ticket)
            link = self.db.execute('SELECT assignment,origin FROM fleet_requests WHERE machine=? AND project=? AND request=?',
                                   (*self.key, record_uuid(request))).fetchone()
            if not link:
                raise TeamInputError('No such request in the selected project and machine queue.')
            assignment = link['assignment']
        row = self.db.execute(f'SELECT {_COLUMNS} FROM {_QUEUE} WHERE machine=? AND project=? AND assignment=?',
                              (*self.key, record_uuid(assignment))).fetchone()
        retired = self._retired(request) if request is not None else None
        if retired:
            if retired['binding'] != self.binding:
                raise TeamInputError('Restore the original project binding to inspect this cancellation.')
            original = retired['original']
            result = dict(status='cancelled', state='cancelled', assignment_id=assignment, project_id=self.key[1],
                          machine=self.key[0], start_acknowledged=False, session_id=None, directory=None, terminal=None)
        else:
            if not row:
                raise TeamInputError('No such assignment in the selected project and machine queue.')
            original = row['request']
            result = self._item(row)
        result.update(limit=self.limit(), pending=bool(self.db.execute(f'SELECT 1 {pending} LIMIT 1', key).fetchone()))
        if command == 'queue' and not retired:
            self._native_activity(result)
        if request is not None:
            result.update(request_id=request, origin=link['origin'])
            if request != original:
                result.update(original_request_id=original, followup=True,
                              next_action=f'No additional brief or message was sent. Inspect the original request {original}.')
        return result


def _summary(route):
    return {k: route[k] for k in ('id', 'harness', 'provider', 'account', 'pool', 'model', 'effort')}


def _display(offer):
    return [{k: item[k] for k in ('id', 'label', 'eligible', 'reason', 'refresh', 'harness') if k in item} |
            {k: item['route'][k] for k in ('harness', 'provider', 'account', 'pool', 'model', 'effort') if k in item.get('route', {})}
            for item in offer['options']]


def _stamp(directory, *, watch_launch=None):
    # Stop re-probing held/ready workers on each leader tick. An operator's
    # manual status, resume or hello makes the retained case observable again.
    names = ('manifest.json', 'hello.json')
    if watch_launch:
        from .fleet_agy import _record_name
        from .fleet_agy_history import CHECKPOINT
        names += (CHECKPOINT, _record_name({'launch_id': watch_launch}))
    times = []
    for name in names:
        try:
            st = (directory / name).lstat()
            times.append((st.st_ino, st.st_mtime_ns))
        except FileNotFoundError:
            times.append(None)
    return json.dumps(times)


def _run(args):
    data = _input(revise=args.command == 'revise') if args.command in ('dispatch', 'revise') else None
    seat = _leader(args)
    with closing(LocalApplication()) as app, closing(_open(app.home)) as db:
        fleet = _Fleet(db, app, seat)
        if args.command == 'intake':
            return fleet.intake(args)
        if args.command == 'dispatch':
            repeated = fleet.submit(args, data)
            if not repeated and db.execute("SELECT 1 FROM fleet_jobs WHERE machine=? AND project=? AND request=? "
                                           "AND state='admitted'", (*fleet.key, args.request)).fetchone():
                fleet.service(explicit_request=args.request if args.origin == 'explicit' else None)
            return fleet.view('dispatch', request=args.request) | {'duplicate_request': repeated}
        if args.command == 'revise':
            original = fleet.revise(args, data['brief'])
            return fleet.view('queue', request=original)
        if args.command in ('select', 'cancel'):
            changed = fleet.choose(args.request, revision=args.revision, preset=getattr(args, 'preset', None))
            if changed and args.command == 'select':
                fleet.service()
            result = fleet.view('queue', request=args.request)
            if changed is None:
                result.update(stale=True, next_action='The brief or available workers changed. Reopen /fleet-pending.')
            return result | {'duplicate_request': changed is False}
        if args.command == 'settings':
            return fleet.settings(args)
        if args.command == 'supervise':
            return dict(status='supervised', closeouts=fleet.supervise())
        if args.command == 'configure':
            fleet.configure(args.limit)
        elif args.command == 'recover':
            fleet.service(recover=True)
            if not args.launch_only:
                notices = fleet.supervise()
                return fleet.view('recover') | {'closeouts': notices}
        else:
            return fleet.view('queue', request=args.request, assignment=args.assignment)
        return fleet.view(args.command)


def register(commands):
    for name, description in (
        ('intake', 'reserve a marked request for the native leader, without storing the prompt or launching'),
        ('dispatch', 'dispatch sanitized JSON {title,brief,assignment?,scope?} from this live leader'),
        ('settings', 'inspect or save the worker selected in the native /fleet dialog'),
        ('select', 'commit one choice from the active native Fleet picker'),
        ('cancel', 'cancel an unadmitted request in the active native Fleet picker'),
        ('revise', 'append one fresh owner clarification to a pending brief'),
        ('queue', 'list pending work or inspect an exact local request or assignment'),
        ('recover', 'recover launches, queued work and outstanding supervised handbacks, without replay'),
        ('supervise', 'stage or inspect file-only exit requests for this leader’s completed assignments; no launch or keys'),
        ('configure', 'set the local project and machine worker limit (default 5)'),
    ):
        parser = commands.add_parser(name, help=description, description=description)
        parser.add_argument('--cwd', required=True)
        parser.add_argument('--session', required=True, help='current registered leader session UUID')
        if name == 'intake':
            parser.add_argument('--request', required=True)
            parser.add_argument('--configured', type=int)
            source = parser.add_mutually_exclusive_group(required=True)
            source.add_argument('--prompt-digest')
            source.add_argument('--assignment')
        elif name == 'dispatch':
            parser.add_argument('--request', required=True, help='stable UUID for this request')
            parser.add_argument('--origin', choices=('explicit', 'owner'), default='explicit')
            parser.add_argument('--configured', type=int, help='require this exact saved worker revision')
        elif name == 'settings':
            parser.add_argument('--harness', choices=('omp', 'agy'))
            parser.add_argument('--revision', type=int)
            parser.add_argument('--preset')
        elif name in ('select', 'cancel', 'revise'):
            parser.add_argument('--request', required=True)
            if name == 'revise':
                parser.add_argument('--assignment', required=True)
            else:
                parser.add_argument('--revision', type=int, required=True)
                if name == 'select':
                    parser.add_argument('--preset', required=True)
        elif name == 'recover':
            parser.add_argument('--launch-only', action='store_true', help='Defer handback while an owner turn or approval is pending.')
        elif name == 'queue':
            selector = parser.add_mutually_exclusive_group()
            selector.add_argument('--request')
            selector.add_argument('--assignment')
        elif name == 'configure':
            parser.add_argument('--limit', type=int, required=True)
        parser.set_defaults(run=_run)

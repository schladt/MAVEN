"""Leader-local FIFO admission, durable launch intent and supervised handback."""
from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from types import SimpleNamespace
from uuid import UUID, uuid5

from . import address_local, fleet_catalog, fleet_routes, team_case, team_close, team_exit, team_launch, team_policy
from .fleet_presence import UNAVAILABLE
from .memory import validation
from .maven import portfolio
from .maven.fleet import profile, workspace
from .maven.store import Store
from .maven.peer_revision import digest
from .maven.portfolio import uid
from .team_case import TeamInputError

MAX_BATCH = 50

DEFAULT_LIMIT = 5
_SETTINGS_REQUEST = str(UUID(int=0))
_START_WINDOW = 90
_QUEUE = 'fleet_jobs JOIN fleet_requests USING(machine,project,assignment,request)'
_COLUMNS = ('id,assignment,request,binding,profile,nickname,brief_sha256,state,started,session,terminal,created,launch,'
            'instance,observed,revision,leader,generation,origin,route')
_HOLDS = {
    'launch_failed': 'Preparation failed. Inspect the original assignment before requesting a launch.',
    'unknown': 'Inspect the original case and use status on its exact directory. Do not repeat the launch.',
    'hold': 'Inspect the retained worker and its status or close receipt. Do not start a replacement.',
    'awaiting_start': 'Waiting for evidence the first worker turn started. Inspect the original terminal; do not relaunch.',
    'task_hold': 'Inspect the bound task and local write outcome before assigning any further work.',
    'handover_hold': 'The original leader, profile or nickname changed. Review this assignment and hand it back explicitly; '
                     'do not automatically transfer, repeat or restart the work.',
}


def _plan(data):
    validation.fields(data, {'workers'}, set())
    if not isinstance(data['workers'], list) or not 1 <= len(data['workers']) <= MAX_BATCH:
        raise ValueError
    members = {}
    for item in data['workers']:
        validation.fields(item, {'key', 'title', 'brief'}, {'depends_on', 'scope', 'assignment'})
        key = item['key']
        if not isinstance(key, str) or not 1 <= len(key) <= 48 or not key.isascii() or not all(
                c.isalnum() or c in '_-' for c in key) or key in members:
            raise ValueError
        validation.text(item['title'], 240)
        validation.text(item['brief'], 65536)
        if not item['title'].isprintable() or len(item['brief'].encode()) > 65536:
            raise ValueError
        if 'scope' in item:
            validation.text(item['scope'], 240)
            if not item['scope'].isprintable():
                raise ValueError
        if 'assignment' in item:
            uid(item['assignment'])
        deps = item.get('depends_on', [])
        if not isinstance(deps, list) or len(deps) >= MAX_BATCH or not all(isinstance(dep, str) for dep in deps):
            raise ValueError
        if len(set(deps)) != len(deps):
            raise ValueError
        members[key] = item
    # Preserve input order among ready nodes; forward references are fine, cycles/missing keys are not.
    ordered = []
    settled = set()
    while len(ordered) < len(members):
        for key, item in members.items():
            if key not in settled and settled.issuperset(item.get('depends_on', [])):
                ordered.append(item)
                settled.add(key)
                break
        else:
            raise ValueError
    return ordered


def _input():
    raw = sys.stdin.buffer.read(512 * 1024 + 1)
    try:
        if len(raw) > 512 * 1024:
            raise ValueError
        data = validation.decode_json(raw.decode('utf-8'))
        if isinstance(data, dict) and 'workers' not in data:
            validation.fields(data, {'title', 'brief'}, {'assignment', 'scope'})
            data = {'workers': [dict(key='work', **data)]}
        validation.reject_secrets(data)
        return {'workers': _plan(data)}
    except (validation.MemoryError, ValueError):
        raise TeamInputError('Supply a sanitized workers list with unique keys, titles, briefs and acyclic depends_on keys, '
                             'or a single title and brief. Do not include secrets.') from None


def _leader(args):
    if team_policy.is_worker():
        raise TeamInputError('Dispatch from the registered project leader, not a worker.')
    if getattr(args, 'owner', False):
        from .fleet_leader import owner_seat
        if not args.terminal:
            raise TeamInputError('Use --owner with the exact AGY --terminal.')
        return owner_seat(args)
    if getattr(args, 'terminal', None):
        raise TeamInputError('Use --terminal only with explicit local owner settings.')
    seat = fleet_routes.current_leader()
    if (seat['role'] != 'leader' or uid(args.session) != seat['session_id']
            or str(team_case._canonical(args.cwd)) != seat['cwd']
            or not seat['instance']):
        raise TeamInputError('Use the current live leader session and its exact bound project root.')
    if (args.command == 'intake' or args.command == 'dispatch' and args.origin == 'owner') and args.request not in seat['requests']:
        raise TeamInputError('Use the request ID of the current owner input in this leader.')
    if seat.get('harness') == 'agy' and (args.command == 'settings' and args.preset is not None
                                        or args.command == 'permissions' and args.set):
        raise TeamInputError('Change native AGY worker settings from the private owner UI or shell with --owner.')
    if args.command == 'cancel' or args.command == 'settings' and args.preset is not None:
        preset = getattr(args, 'preset', None)
        if args.command == 'settings' and getattr(args, 'permissions', None):
            preset += ':' + args.permissions
        choice = dict(request=_SETTINGS_REQUEST if args.command == 'settings' else args.request,
                      revision=args.revision, preset=preset)
        if seat.get('choices') != [choice]:
            raise TeamInputError('Use the original leader’s native /fleet controls. A command alone is not an owner selection.')
    return seat


def assignment_leader(machine, project, assignment):
    """Return the original seat, never the sender of a later follow-up or the current seat."""
    with closing(address_local.connect(profile(), read_only=True)) as db:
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
    '''CREATE TABLE IF NOT EXISTS fleet_settings (
        scope TEXT PRIMARY KEY, route TEXT NOT NULL, revision INTEGER NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS fleet_limits (
        machine TEXT, project TEXT, capacity INTEGER NOT NULL CHECK(capacity BETWEEN 1 AND 999),
        PRIMARY KEY(machine, project))''',
    '''CREATE TABLE IF NOT EXISTS fleet_jobs (
        id INTEGER PRIMARY KEY, machine TEXT, project TEXT, assignment TEXT, request TEXT,
        binding TEXT, profile TEXT, nickname TEXT, scope TEXT, payload TEXT, brief_sha256 TEXT, state TEXT, started REAL,
        session TEXT, terminal TEXT, created INTEGER, launch TEXT, instance TEXT, observed TEXT, revision INTEGER DEFAULT 0, route TEXT NOT NULL,
        UNIQUE(machine, project, assignment))''',
    '''CREATE INDEX IF NOT EXISTS fleet_pending ON fleet_jobs(machine, project, id) WHERE state != 'closed' ''',
    '''CREATE TABLE IF NOT EXISTS fleet_requests (
        machine TEXT, project TEXT, request TEXT, assignment TEXT, fingerprint TEXT,
        origin TEXT, leader TEXT, generation INTEGER, PRIMARY KEY(machine, project, request))''',
    '''CREATE TABLE IF NOT EXISTS fleet_batches (
        machine TEXT, project TEXT, request TEXT, binding TEXT NOT NULL, actor TEXT NOT NULL,
        fingerprint TEXT NOT NULL, permissions TEXT NOT NULL,
        PRIMARY KEY(machine,project,request))''',
    '''CREATE TABLE IF NOT EXISTS fleet_batch_members (
        machine TEXT, project TEXT, batch TEXT, request TEXT, member TEXT NOT NULL, dependencies TEXT NOT NULL,
        PRIMARY KEY(machine,project,request), UNIQUE(machine,project,batch,member))''',
    '''CREATE TABLE IF NOT EXISTS fleet_permissions (
        machine TEXT, profile TEXT, harness TEXT, preset TEXT NOT NULL,
        PRIMARY KEY(machine,profile,harness))''',
)


class _Fleet:
    def __init__(self, db, store, seat):
        self.db, self.store, self.seat = db, store, seat
        self.key = seat['machine_id'], seat['project_id']
        self.root = Path(seat['cwd'])
        self.binding = seat['binding']
        self.actor = seat['session_id'], seat['generation'], seat['profile'], seat['nickname']
        self.settings_key = digest([self.key, self.binding, seat['profile']])
        self.intake_seat = digest([self.settings_key, self.actor])
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='fleet_intakes'").fetchone():
            with self.write():
                for statement in _SCHEMA:
                    db.execute(statement)

    @contextmanager
    def tasks(self, *, write=False):
        with self.store.transaction(write=write):
            project, bound = workspace(self.store, self.root)
            if project != self.key[1] or bound['revision'] != self.binding:
                raise TeamInputError('Restore the original Fleet workspace binding.')
            yield self.store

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
            self.db.execute('INSERT INTO fleet_limits(machine,project,capacity) VALUES (?,?,?) ON CONFLICT(machine,project) '
                            'DO UPDATE SET capacity=excluded.capacity', (*self.key, limit))

    def _settings(self):
        row = self.db.execute('SELECT route,revision FROM fleet_settings WHERE scope=?', (self.settings_key,)).fetchone()
        return (json.loads(row[0]), row[1]) if row else (None, 0)

    def _permission(self, harness):
        row = self.db.execute('SELECT preset FROM fleet_permissions WHERE machine=? AND profile=? AND harness=?',
                              (self.key[0], self.seat['profile'], harness)).fetchone()
        return row[0] if row else 'safe'

    def _settings_version(self, saved, version):
        if saved:
            return int(digest([version, self._permission(saved['harness'])])[:13], 16) + 1
        return version

    def settings(self, args):
        saved, serial = self._settings()
        version = self._settings_version(saved, serial)
        result = dict(status='settings', version=version, current=_summary(saved) if saved else None)
        if saved:
            result['permissions'] = self._permission(saved['harness'])
        if not args.harness:
            if args.preset is not None:
                raise TeamInputError('Choose a harness first.')
            return result
        permission = self._permission(args.harness)
        catalog = fleet_catalog.plain_choices(self.store.root, self.seat, args.harness)
        options = [x for x in catalog['options'] if x['eligible'] and x['route']['harness'] == args.harness]
        # Bind only what the owner is choosing. A meter tick need not invalidate a dialog.
        routes = [x['route'] for x in options]
        revision = int(digest([self.settings_key, self.actor, version, args.harness, routes, permission])[:13], 16) + 1
        if args.preset is None:
            unavailable = [{k: x[k] for k in ('label', 'model', 'effort', 'reason') if k in x}
                           for x in catalog['options'] if x['harness'] == args.harness and not x['eligible']]
            return result | dict(revision=revision, options=[_summary(r) for r in routes], unavailable=unavailable,
                                 permissions=permission, reason=catalog.get('reason') or
                                 catalog.get('unavailable', {}).get(args.harness))
        chosen = [r for r in routes if r['id'] == args.preset]
        if args.revision != revision or len(chosen) != 1:
            raise TeamInputError('Worker availability changed. Choose again with /fleet.')
        route = chosen[0]
        chosen_permission = getattr(args, 'permissions', None)
        if chosen_permission and args.harness != 'agy':
            raise TeamInputError('OMP already uses its native permission settings.')
        with self.write():
            if self._settings()[1] != serial or self._permission(args.harness) != permission:
                raise TeamInputError('Another selection was saved. Reopen /fleet.')
            if chosen_permission:
                self._set_permission(args.harness, chosen_permission)
            self.db.execute('INSERT INTO fleet_settings(scope,route,revision) VALUES (?,?,?) ON CONFLICT(scope) DO UPDATE SET route=excluded.route,revision=excluded.revision',
                            (self.settings_key, json.dumps(route), serial + 1))
        return dict(status='settings', version=self._settings_version(route, serial + 1), current=_summary(route),
                    permissions=chosen_permission or permission)

    def _set_permission(self, harness, preset):
        self.db.execute('INSERT INTO fleet_permissions(machine,profile,harness,preset) VALUES (?,?,?,?) ON CONFLICT(machine,profile,harness) DO UPDATE SET preset=excluded.preset',
                        (self.key[0], self.seat['profile'], harness, preset))

    def permissions(self, args):
        # This is the trusted local operator CLI. The OMP picker uses `settings`
        # with a pinned native owner gesture and does not call this setter.
        if args.set:
            with self.write():
                self._set_permission('agy', args.set)
        return dict(status='permissions', harness='agy', current=self._permission('agy'),
                    scope='this machine and leader profile, across projects, new AGY workers only')

    def _ticket(self, request):
        row = self.db.execute('SELECT * FROM fleet_intakes WHERE machine=? AND project=? AND request=?',
                              (*self.key, uid(request))).fetchone()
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
        """Reserve an owner gesture before agent delivery. No prompt, task or launch is stored here."""
        request = uid(args.request)
        with self.write():
            row = self._ticket(request)
            if args.assignment:
                # A continuation consumes this ticket before sending. Even a lost
                # reply cannot subsequently create a second, independent worker.
                if not row or row['disposition']:
                    raise TeamInputError('Check the original follow-up receipt. Do not resend.')
                job = self.db.execute(f'SELECT {_COLUMNS} FROM {_QUEUE} WHERE machine=? AND project=? AND assignment=?',
                                      (*self.key, uid(args.assignment))).fetchone()
                if not job or job['state'] != 'ready' or not self._ours(job) or job['binding'] != self.binding:
                    raise TeamInputError('Check the original worker in this project. Do not start a replacement.')
                self.db.execute("UPDATE fleet_intakes SET disposition='followup' WHERE machine=? AND project=? AND request=?",
                                (*self.key, request))
                return self._item(job)
            if (not args.prompt_digest or len(args.prompt_digest) != 64
                    or any(c not in '0123456789abcdef' for c in args.prompt_digest)
                    or not args.configured or args.configured != self._settings_version(*self._settings())):
                raise TeamInputError('Worker settings changed. Review /fleet before delegating.')
            if row:
                if row['configured'] != args.configured or row['prompt_digest'] != args.prompt_digest:
                    raise TeamInputError('This delegation already has different inputs. Check /fleet-pending.')
            else:
                if self._batch(request) or self.db.execute(
                        'SELECT 1 FROM fleet_requests WHERE machine=? AND project=? AND request=?',
                        (*self.key, request)).fetchone():
                    raise TeamInputError('This request already has a queue entry. Inspect that assignment.')
                if self.db.execute('SELECT 1 FROM fleet_intakes WHERE machine=? AND project=? AND seat=? '
                                   'AND prompt_digest=? AND disposition IS NULL',
                                   (*self.key, self.intake_seat, args.prompt_digest)).fetchone():
                    raise TeamInputError('This delegation is already pending. Resume or cancel it with /fleet-pending.')
                self.db.execute('INSERT INTO fleet_intakes(machine,project,request,seat,configured,prompt_digest,created,disposition) VALUES (?,?,?,?,?,?,?,NULL)',
                                (*self.key, request, self.intake_seat, args.configured, args.prompt_digest, int(time.time())))
                row = self._ticket(request)
            return self._intake_item(row)

    def cancel(self, request, revision):
        with self.write():
            ticket = self._ticket(request)
            if (not ticket or ticket['disposition'] not in (None, 'cancelled')
                    or revision != self._intake_item(ticket)['revision']):
                raise TeamInputError('Review the current delegation in /fleet-pending.')
            self.db.execute("UPDATE fleet_intakes SET disposition='cancelled' WHERE machine=? AND project=? AND request=?",
                            (*self.key, request))
        return self._intake_item(self._ticket(request))

    def _batch(self, request):
        return self.db.execute('SELECT * FROM fleet_batches WHERE machine=? AND project=? AND request=?',
                               (*self.key, request)).fetchone()

    def _member(self, request):
        return self.db.execute('''SELECT batch,member,dependencies,permissions FROM fleet_batch_members
            JOIN fleet_batches USING(machine,project) WHERE machine=? AND project=?
            AND fleet_batch_members.request=? AND fleet_batches.request=batch''', (*self.key, request)).fetchone()

    def submit_batch(self, args, data):
        request = uid(args.request)
        ordered = data['workers']
        bound = digest(self.actor)
        fingerprint = digest([args.origin, data])
        existing = self._batch(request)
        if existing:
            if (existing['fingerprint'], existing['binding'], existing['actor']) != (fingerprint, self.binding, bound):
                raise TeamInputError('This batch already has different inputs or a different leader. Inspect the original.')
            return True
        saved, serial = self._settings()
        version = self._settings_version(saved, serial)
        ticket = self._ticket(request)
        requested = getattr(args, 'configured', None)
        if (not saved or requested is not None and requested != version
                or (args.origin == 'owner') != bool(ticket)
                or ticket and (ticket['disposition'] or requested != ticket['configured'])):
            raise TeamInputError('Use the original owner request and saved worker settings. No worker started.')
        permission = self._permission(saved['harness'])
        route = fleet_catalog.validate_plain(self.store.root, self.seat, saved, discover=True)
        encoded = json.dumps(route)
        requests = {item['key']: str(uuid5(UUID(request), 'worker:' + item['key'])) for item in ordered}
        assignments = {item['key']: item.get('assignment') or
                       str(uuid5(UUID(self.key[1]), f'fleet:{self.key[0]}:{requests[item["key"]]}'))
                       for item in ordered}
        if len(set(assignments.values())) != len(ordered):
            raise TeamInputError('Each worker in a plan needs a separate assignment.')
        with self.tasks() as store:
            for item in ordered:
                if 'assignment' in item:
                    task = store.get(self.key[1], 'task', item['assignment'])
                    if (not task or task['data']['state'] not in ('open', 'in_progress') or task['data'].get('moved_to')
                            or 'team_assignment' in task['data']):
                        raise TeamInputError('Select unassigned active tasks for the worker plan.')
        with self.write():
            if raced := self._batch(request):
                if (raced['fingerprint'], raced['binding'], raced['actor']) == (fingerprint, self.binding, bound):
                    return True
                raise TeamInputError('This batch changed. Inspect the original request.')
            if (self._settings()[1] != serial or self._permission(route['harness']) != permission
                    or self._ticket(request) != ticket
                    or self.db.execute('SELECT 1 FROM fleet_requests WHERE machine=? AND project=? AND request=?',
                                       (*self.key, request)).fetchone()):
                raise TeamInputError('Worker settings or the original owner request changed. No worker started.')
            if ticket:
                self.db.execute('DELETE FROM fleet_intakes WHERE machine=? AND project=? AND request=?',
                                (*self.key, request))
            self.db.execute('INSERT INTO fleet_batches(machine,project,request,binding,actor,fingerprint,permissions) VALUES (?,?,?,?,?,?,?)',
                            (*self.key, request, self.binding, bound, fingerprint, permission))
            for item in ordered:
                key = item['key']
                sub, assignment = requests[key], assignments[key]
                deps = json.dumps([assignments[dep] for dep in item.get('depends_on', [])])
                scope = digest(item['scope'].strip().casefold()) if 'scope' in item else None
                if self.db.execute('SELECT 1 FROM fleet_jobs WHERE machine=? AND project=? AND assignment=?',
                                   (*self.key, assignment)).fetchone():
                    raise TeamInputError('A task already has a Fleet worker. Send a follow-up to the original assignment.')
                payload = json.dumps({k: item[k] for k in ('title', 'brief', 'assignment') if k in item},
                                     ensure_ascii=False)
                pin = sha256(item['brief'].encode()).hexdigest()
                self.db.execute('INSERT INTO fleet_batch_members(machine,project,batch,request,member,dependencies) VALUES (?,?,?,?,?,?)',
                                (*self.key, request, sub, key, deps))
                self.db.execute('INSERT INTO fleet_requests(machine,project,request,assignment,fingerprint,origin,leader,generation) VALUES (?,?,?,?,?,?,?,?)',
                                (*self.key, sub, assignment, digest([request, key]), args.origin, *self.actor[:2]))
                self.db.execute('''INSERT INTO fleet_jobs (machine,project,assignment,request,binding,profile,nickname,
                    scope,payload,brief_sha256,state,route) VALUES (?,?,?,?,?,?,?,?,?,?,'admitted',?)''',
                    (*self.key, assignment, sub, self.binding, self.seat['profile'], self.seat['nickname'],
                     scope, payload, pin, encoded))
        return False

    def view_batch(self, request, batch):
        if batch['binding'] != self.binding or batch['actor'] != digest(self.actor):
            raise TeamInputError('Inspect the batch from the original leader and project binding.')
        rows = self.db.execute(f'''SELECT {_COLUMNS} FROM {_QUEUE} WHERE (machine,project,request) IN
            (SELECT machine,project,request FROM fleet_batch_members WHERE machine=? AND project=? AND batch=?)
            ORDER BY id''', (*self.key, request)).fetchall()
        items = [self._item(row) for row in rows]
        return dict(status=items[0]['status'] if len(items) == 1 else 'batch', state='batch', request_id=request,
                    items=items, limit=self.limit(),
                    pending=any(x['state'] != 'closed' for x in items))

    def _completed_dependencies(self, requests):
        pins = {dep for request in requests if (member := self._member(request))
                for dep in json.loads(member['dependencies'])}
        if not pins:
            return set()
        completed = set()
        with self.tasks() as store:
            for task_id in pins:
                task = store.get(self.key[1], 'task', task_id)
                if (task and not task['data'].get('moved_to') and team_exit._completed(task)
                        and task['data'].get('team_assignment', {}).get('binding') == self.binding):
                    completed.add(task_id)
        return completed

    def _stage_task(self, job):
        data = json.loads(job['payload'])
        task = job['assignment']
        with self.tasks(write=True) as store:
            record = store.get(self.key[1], 'task', task)
            if not record and 'assignment' not in data:
                portfolio.handle(store, 'task.save', dict(project_id=self.key[1], id=task,
                    data=dict(title=data['title']), request_id='fleet-task:' + task))
                return
            if (not record or record['data']['state'] not in ('open', 'in_progress') or record['data'].get('moved_to')
                    or 'team_assignment' in record['data'] or 'assignment' not in data and record['data']['title'] != data['title']):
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
            except UNAVAILABLE:
                state = 'task_hold'
            with self.write():
                self.db.execute("UPDATE fleet_jobs SET state=? WHERE id=? AND state='admitted'", (state, job['id']))

    def _claim(self):
        candidates = self.db.execute(f"SELECT request FROM {_QUEUE} WHERE machine=? AND project=? AND binding=? "
                                     "AND leader=? AND generation=? AND profile=? AND nickname=? AND state='queued'",
                                     (*self.key, self.binding, *self.actor)).fetchall()
        if not candidates:
            return None
        complete = self._completed_dependencies(row['request'] for row in candidates)
        with self.write():
            held = {r[0] for r in self.db.execute("SELECT assignment FROM workers WHERE machine=? AND project=? "
                                                 "AND state != 'closed'", self.key)}
            jobs = self.db.execute(f"SELECT id,assignment,scope,binding,state,leader,generation,profile,nickname,request FROM {_QUEUE} "
                                   "WHERE machine=? AND project=? AND state != 'closed' "
                                   "ORDER BY id", self.key).fetchall()
            scopes = set()
            for job in jobs:
                if job['state'] not in ('admitted', 'queued', 'task_hold', 'route_hold'):
                    held.add(job['assignment'])
                    if job['scope']:
                        scopes.add(job['scope'])
            if len(held) >= self.limit():
                return None
            for job in jobs:
                member = self._member(job['request']) if job['state'] == 'queued' else None
                if (job['scope'] in scopes or member and
                        not complete.issuperset(json.loads(member['dependencies']))):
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
                    session_id=worker['session'], number=worker['number'], binding=self.binding,
                    home=str(self.store.root), cwd=str(self.root), profile=job['profile'],
                    nickname=job['nickname'], brief_sha256=job['brief_sha256'],
                    route=json.loads(job['route']))

    def _verify(self, job, worker, manifest):
        if not self._expected(job, worker).items() <= manifest.items():
            raise TeamInputError('The assignment no longer matches the retained launch request.')
        if job['terminal']:
            identity = {'terminal': job['terminal'], 'terminal_created_at': job['created'], 'launch_id': job['launch']}
            if (not identity.items() <= manifest.items() or job['instance'] and
                    manifest.get('native_identity', {}).get('instance') != job['instance']):
                raise TeamInputError('The original worker incarnation changed.')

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

    def _observe_plain(self, job, worker, directory, result):
        m = team_case.load_case(directory)
        self._verify(job, worker, m)
        if result is None and m['state'] in ('launching', 'launched', 'ready'):
            result = team_launch.status(SimpleNamespace(directory=str(directory), wait_seconds=0))
            m = team_case.load_case(directory)
            self._verify(job, worker, m)
        result = result or {}
        terminal = result.get('terminal_status')
        started = m.get('start_acknowledged') is True
        facts = {k: result[k] for k in ('terminal_state', 'terminal_status', 'terminal_turn', 'finished_ms',
                                        'exit_code', 'signal') if k in result}
        if (attention := result.get('reason')) and result.get('status') not in ('ready', 'awaiting_start'):
            facts['attention'] = attention
        if m['state'] == 'prepared':
            state = 'launch_failed'
        elif not m.get('terminal'):
            state = 'unknown'
        elif result.get('terminal_state') == 'finished' or terminal in ('blocked', 'error'):
            state = 'hold'
        elif started:
            state = 'ready' if m['state'] == 'ready' and result.get('status') == 'ready' else 'hold'
        elif terminal == 'working' and m.get('native_identity') and result.get('waiting_for') == 'native_start':
            # Herdr can keep turn 0 until the first long turn finishes. Do not
            # report unconfirmed startup or consider an initial idle a result.
            state = 'running'
        elif time.time() < job['started'] + _START_WINDOW:
            state = 'awaiting_start'
        else:
            state = 'hold'
            facts['attention'] = 'Startup not confirmed. Inspect the original worker; do not relaunch.'
        facts['start_acknowledged'] = started
        stamp = json.dumps(facts, sort_keys=True)
        if state != job['state'] or stamp != job['observed']:
            self._record(job, state, m, stamp)

    def _observe(self, job, result=None):
        worker = self._worker(job)
        if not worker:
            if job['state'] == 'launching' and (result is not None or time.time() - job['started'] >= _START_WINDOW):
                self._record(job, 'unknown')
            return
        directory = self._directory(job, worker)
        if worker['state'] == 'closed':
            manifest = team_case.load_case(directory)
            self._verify(job, worker, manifest)
            closed = team_close.disposition(self.db, manifest)
            if not closed:
                raise TeamInputError('The exact Herdr finish receipt is missing.')
            self._record(job, 'closed', manifest, json.dumps(closed))
            return
        if result is None and not self._ours(job):
            return  # A successor may observe closure, never release the original worker.
        if result is None and job['state'] == 'launching' and time.time() - job['started'] < 2:
            return  # Do not contend with an in-flight terminal.run.
        self._observe_plain(job, worker, directory, result)

    def _recover(self):
        jobs = self.db.execute(f"SELECT {_COLUMNS} FROM {_QUEUE} WHERE machine=? AND project=? AND binding=? "
                               "AND state NOT IN ('admitted','queued','task_hold','closed') ORDER BY id",
                               (*self.key, self.binding)).fetchall()
        for job in jobs:
            if job['state'] == 'route_hold':
                if self._ours(job):
                    try:
                        route = json.loads(job['route'])
                        fleet_catalog.validate_plain(self.store.root, self.seat, route)
                    except UNAVAILABLE:
                        continue
                    self._record(job, 'queued')
                continue
            try:
                self._observe(job)
            except UNAVAILABLE:
                if job['state'] != 'unknown':
                    self._record(job, 'unknown')

    def _closeout(self, job, task, *, send):
        worker = self._worker(job)
        if not worker or worker['state'] == 'closed':
            return None
        if not task or task['data']['state'] != 'completed':
            return None
        directory = self._directory(job, worker)
        expected = self._expected(job, worker)
        expected.update(terminal=job['terminal'], terminal_created_at=job['created'], launch_id=job['launch'])
        if job['instance']:
            expected['native_identity'] = {'instance': job['instance']}
        if not job['terminal']:
            return dict(status='hold', next_action='Verify the original terminal before handback.')
        if task['data'].get('pending_approvals') or task['data'].get('pending_work'):
            return dict(status='hold', next_action='Resolve pending work and approvals before handback.')
        keys = send and worker['state'] == 'active' and job['state'] == 'ready' and bool(job['instance'])
        outcome = team_exit.supervise(directory, expected, task['revision'], send=keys)
        if outcome['status'] == 'finished':
            outcome = team_close.close_finished(directory, expected)
            if outcome['status'] == 'closed':
                self._observe(job)
                return outcome
        return outcome

    def supervise(self, *, send=False):
        # Task completion (often after several inline approvals) does not
        # change the launch stamp. Read only this seat's outstanding claims.
        jobs = self.db.execute(f"SELECT {_COLUMNS} FROM {_QUEUE} WHERE machine=? AND project=? AND binding=? "
                               "AND leader=? AND generation=? AND profile=? AND nickname=? AND session IS NOT NULL "
                               "AND state != 'closed' ORDER BY id", (*self.key, self.binding, *self.actor)).fetchall()
        if not jobs:
            return []
        candidates = []
        with self.tasks() as store:
            for job in jobs:
                task = store.get(self.key[1], 'task', job['assignment'])
                if task and not task['data'].get('moved_to'):
                    candidates.append((job, task))
        # Never hold a project or queue transaction during live verification.
        notices = []
        for job, task in candidates:
            try:
                result = self._closeout(job, task, send=send)
            except UNAVAILABLE:
                result = dict(status='blocked', next_action='Inspect the exact assignment, terminal and holds. Do not send input.')
            if result:
                item = self._item(job)
                notices.append({k: item[k] for k in ('assignment_id', 'session_id', 'terminal', 'directory', 'harness',
                                                     'plain_worker', 'launch_id', 'terminal_created_at') if k in item} | result)
        return notices

    def _launch(self, job):
        # The only side-effecting launch call, after the claim has committed.
        # No queue, allocator or project lock spans staging, Herdr or worker startup.
        data = json.loads(job['payload'])
        route = json.loads(job['route'])
        member = self._member(job['request'])
        if not self._completed_dependencies([job['request']]).issuperset(json.loads(member['dependencies'])):
            self._record(job, 'queued')
            return None
        try:
            fleet_catalog.validate_plain(self.store.root, self.seat, route)
        except (OSError, ValueError):
            self._record(job, 'route_hold')
            return None
        if sha256(data['brief'].encode()).hexdigest() != job['brief_sha256']:
            raise TeamInputError('The queued brief changed. Inspect this request before proceeding.')
        return team_launch.spawn(SimpleNamespace(cwd=str(self.root), project=self.key[1], binding=self.binding,
                                 assignment=job['assignment'], machine=self.key[0], nickname=self.seat['nickname'],
                                 profile=self.seat['profile'], brief=data['brief'], route=route,
                                 worker_permissions=member['permissions']))

    def service(self):
        self._prepare()
        # Take one durable position at a time. Never strand a batch of unattempted launches.
        while job := self._claim():
            try:
                result = self._launch(job)
                if result is not None:
                    self._observe(job, result)
            except UNAVAILABLE:
                self._record(job, 'unknown')

    def _item(self, job):
        if job['binding'] != self.binding:
            raise TeamInputError('Restore the original project binding, machine nickname and profile for this queue.')
        state = job['state']
        member = self._member(job['request'])
        directory = team_case.assignment_path(self.root, job['assignment'], job['session']) if job['session'] else None
        close = None
        if directory and (worker := self._worker(job)) and worker['state'] == 'closed':
            manifest = team_case.load_case(directory)
            self._verify(job, worker, manifest)
            close = team_close.disposition(self.db, manifest)
            if close:
                state = 'closed'
        if state != 'closed' and not self._ours(job):
            state = 'handover_hold'
        elif state == 'admitted':
            state = 'queued'
        route = json.loads(job['route'])
        status = 'hold' if state in _HOLDS and state != 'unknown' else state
        result = dict(status=status, state=state, request_id=job['request'], assignment_id=job['assignment'],
                      project_id=self.key[1], machine=self.key[0], origin=job['origin'],
                      session_id=job['session'], terminal=job['terminal'],
                      terminal_created_at=job['created'], launch_id=job['launch'], instance=job['instance'],
                      directory=str(directory) if directory else None,
                      harness=route['harness'], route=_summary(route), start_acknowledged=state == 'ready',
                      plain_worker=True, member=member['member'], batch=member['batch'],
                      depends_on=json.loads(member['dependencies']))
        if job['observed']:
            result.update(json.loads(job['observed']))
        if close:
            result.update(close)
            result.pop('attention', None)
        if state == 'awaiting_start':
            result.update(status='starting', startup_deadline_ms=int((job['started'] + _START_WINDOW) * 1000))
        if state == 'route_hold':
            result.update(status='hold', next_action='The selected native executable is unavailable. Restore it; Fleet will not switch models.')
        if state in _HOLDS:
            result['next_action'] = _HOLDS[state]
        return result

    def view(self, command, *, request=None, assignment=None):
        pending = f"FROM {_QUEUE} WHERE machine=? AND project=? AND binding=? AND state != 'closed'"
        key = (*self.key, self.binding)
        if request is None and assignment is None:
            rows = self.db.execute(f'SELECT {_COLUMNS} {pending} ORDER BY id', key)
            items = [item for row in rows if (item := self._item(row))['state'] != 'closed']
            if command == 'queue':
                items.extend(self._intake_item(row) for row in self.db.execute(
                    'SELECT * FROM fleet_intakes WHERE machine=? AND project=? AND seat=? AND disposition IS NULL ORDER BY rowid',
                    (*self.key, self.intake_seat)))
            status = {'queue': 'queue', 'recover': 'recovered', 'configure': 'configured'}[command]
            return dict(status=status, items=items, limit=self.limit(), pending=bool(items))
        if request is not None:
            if batch := self._batch(uid(request)):
                return self.view_batch(request, batch)
            if ticket := self._ticket(request):
                return self._intake_item(ticket)
            link = self.db.execute('SELECT assignment,origin FROM fleet_requests WHERE machine=? AND project=? AND request=?',
                                   (*self.key, uid(request))).fetchone()
            if not link:
                raise TeamInputError('No such request in the selected project and machine queue.')
            assignment = link['assignment']
        row = self.db.execute(f'SELECT {_COLUMNS} FROM {_QUEUE} WHERE machine=? AND project=? AND assignment=?',
                              (*self.key, uid(assignment))).fetchone()
        if not row:
            raise TeamInputError('No such assignment in the selected project and machine queue.')
        return self._item(row) | dict(limit=self.limit(), pending=bool(self.db.execute(f'SELECT 1 {pending} LIMIT 1', key).fetchone()))


def _summary(route):
    return {k: route[k] for k in ('id', 'harness', 'model', 'effort')}


def recover_for_watch(seat, *, send=False):
    """Recover one verified leader's retained work; no new owner request is inferred."""
    with closing(Store(profile())) as store, closing(address_local.connect(store.root)) as db:
        fleet = _Fleet(db, store, seat)
        fleet._recover()
        notices = fleet.supervise(send=send and seat.get('can_exit') is True)
        fleet.service()
        return fleet.view('recover') | {'closeouts': notices}


def _run(args):
    approved = getattr(args, 'approved_plan', False)
    data = _input() if args.command in ('dispatch', 'stage-plan') and not approved else None
    seat = _leader(args)
    with closing(Store(profile())) as store, closing(address_local.connect(store.root)) as db:
        fleet = _Fleet(db, store, seat)
        if args.command == 'intake':
            return fleet.intake(args)
        if args.command == 'stage-plan':
            from .fleet_intent import stage
            if 'workers' not in data:
                raise TeamInputError('Stage one complete sanitized workers plan.')
            return stage(fleet, args.request, data)
        if args.command == 'dispatch':
            if seat.get('harness') == 'agy':
                if not approved or args.origin != 'explicit' or args.configured is not None:
                    raise TeamInputError('Stage the native plan and obtain explicit owner approval before dispatch.')
                from .fleet_intent import approved_plan
                data, args.configured = approved_plan(fleet, args.request)
            elif approved:
                raise TeamInputError('Only the verified native AGY leader may dispatch this approved plan.')
            repeated = fleet.submit_batch(args, data)
            fleet.service()
            return fleet.view('dispatch', request=args.request) | {'duplicate_request': repeated}
        if args.command == 'cancel':
            return fleet.cancel(args.request, args.revision)
        if args.command == 'settings':
            return fleet.settings(args)
        if args.command == 'permissions':
            return fleet.permissions(args)
        if args.command == 'supervise':
            return dict(status='supervised', closeouts=fleet.supervise())
        if args.command == 'configure':
            fleet.configure(args.limit)
        elif args.command == 'recover':
            fleet._recover()
            notices = [] if args.launch_only else fleet.supervise(send=args.exit_idle and seat.get('can_exit') is True)
            fleet.service()
            if not args.launch_only:
                from .fleet_watch import pending_notices
                return fleet.view('recover') | {'closeouts': notices, 'notices': pending_notices(seat)}
        else:
            return fleet.view('queue', request=args.request, assignment=args.assignment)
        return fleet.view(args.command)


def register(commands):
    for name, description in (
        ('intake', 'reserve a marked request for the native leader, without storing the prompt or launching'),
        ('dispatch', 'dispatch a sanitized workers plan from this registered leader'),
        ('stage-plan', 'stage a native AGY leader plan for private owner review; never dispatch'),
        ('settings', 'inspect or save the worker selected in the native /fleet dialog'),
        ('permissions', 'inspect or explicitly set the local AGY permission preset across projects'),
        ('cancel', 'cancel an unadmitted request in the active native Fleet picker'),
        ('queue', 'list pending work or inspect an exact local request or assignment'),
        ('recover', 'recover launches, queued work and outstanding supervised handbacks, without replay'),
        ('supervise', 'inspect completed assignments and close stopped workers; no launch or keys'),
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
        elif name in ('dispatch', 'stage-plan'):
            parser.add_argument('--request', required=True, help='stable UUID for this request')
            if name == 'dispatch':
                parser.add_argument('--origin', choices=('explicit', 'owner'), default='explicit')
                parser.add_argument('--configured', type=int, help='require this exact saved worker revision')
                parser.add_argument('--approved-plan', action='store_true', help='use the exact approved AGY plan, not stdin')
        elif name == 'settings':
            parser.add_argument('--owner', action='store_true', help='explicit choice from a local owner shell or dashboard')
            parser.add_argument('--terminal', help='exact local AGY leader terminal for --owner')
            parser.add_argument('--harness', choices=('omp', 'agy'))
            parser.add_argument('--revision', type=int)
            parser.add_argument('--preset')
            parser.add_argument('--permissions', choices=('safe', 'auto', 'yolo'))
        elif name == 'permissions':
            parser.add_argument('--owner', action='store_true', help='explicit choice from a local owner shell or dashboard')
            parser.add_argument('--terminal', help='exact local AGY leader terminal for --owner')
            parser.add_argument('--set', choices=('safe', 'auto', 'yolo'))
        elif name == 'cancel':
            parser.add_argument('--request', required=True)
            parser.add_argument('--revision', type=int, required=True)
        elif name == 'recover':
            mode = parser.add_mutually_exclusive_group()
            mode.add_argument('--launch-only', action='store_true', help='Defer handback while an owner turn or approval is pending.')
            mode.add_argument('--exit-idle', action='store_true', help='Idle native leader may exit verified completed workers.')
        elif name == 'queue':
            selector = parser.add_mutually_exclusive_group()
            selector.add_argument('--request')
            selector.add_argument('--assignment')
        elif name == 'configure':
            parser.add_argument('--limit', type=int, required=True)
        parser.set_defaults(run=_run)

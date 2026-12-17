"""Local session assignments. One private installation DB, independent of cwd/omp profile."""
from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3

from .address_names import machine_id
from .reconcile_local import _directory, _private_database
from .reconcile_records import record_uuid
from .uninstall.common import read_private, save_private


def _route_path(home, observer):
    root = Path(home)
    if not root.is_absolute():
        raise ValueError('select an absolute installation home')
    return root / 'runtime' / 'address-routes' / (machine_id(observer) + '.json')


def save_routes(home, observer, routes):
    """Explicit local settings only: no machine registration or network probe."""
    from .address_resolve import validate_routes
    path = _route_path(home, observer)
    checked = validate_routes(routes, observer)
    save_private(path, checked)


def read_routes(home, observer):
    from .address_resolve import validate_routes
    path = _route_path(home, observer)
    return validate_routes(read_private(path), observer)


_HELD_NUMBER = ("CREATE UNIQUE INDEX IF NOT EXISTS held_number ON workers(machine, project, number) "
                "WHERE state NOT IN ('closed','abandoned')")


@contextmanager
def _transaction(home):
    home = Path(home)
    if not home.is_absolute():
        raise ValueError('select an absolute installation home')
    _directory(home, private=True, create=False)
    root = home / 'runtime'
    _directory(root, private=True)
    path = root / 'addressing.sqlite3'
    _private_database(path)
    with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, isolation_level=None)) as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS workers (machine TEXT, project TEXT, assignment TEXT, session TEXT NOT NULL, number INTEGER NOT NULL CHECK(number BETWEEN 1 AND 999), state TEXT NOT NULL, PRIMARY KEY(machine, project, assignment))')
        db.execute(_HELD_NUMBER)
        db.execute('CREATE TABLE IF NOT EXISTS leaders (machine TEXT, project TEXT, session TEXT NOT NULL, PRIMARY KEY(machine, project))')
        yield db
        db.commit()


def _number(db, key, assignment, session, occupied):
    old = db.execute('SELECT number,session,state FROM workers WHERE machine=? AND project=? AND assignment=?', (*key, assignment)).fetchone()
    if old:
        if old[2] in ('closed', 'abandoned') or old[1] != session:
            raise ValueError('assignment is closed or bound to another session; use its recorded IDs, not the worker number')
        return old[0]
    taken = set(occupied)
    if any(type(n) is not int or not 1 <= n <= 999 for n in taken):
        raise ValueError('occupied entries must be worker numbers 1–999')
    taken.update(n for n, in db.execute("SELECT number FROM workers WHERE machine=? AND project=? AND state NOT IN ('closed','abandoned')", key))
    for n in range(1, 1000):
        if n not in taken:
            db.execute("INSERT INTO workers VALUES (?,?,?,?,?, 'active')", (*key, assignment, session, n))
            return n
    raise ValueError('all 999 worker numbers held or reserved; resume a held assignment, finish its close-out, or wait for a collective reservation to clear')


def worker_number(home, machine, project, assignment, *, session=None, occupied):
    key = machine_id(machine), record_uuid(project)
    assignment = record_uuid(assignment)
    with _transaction(home) as db:
        return _number(db, key, assignment, record_uuid(session) if session is not None else assignment, occupied)


def worker_hold(home, machine, project, assignment, session, number):
    """Inspect the original number without allocating or reopening a missing hold."""
    key = machine_id(machine), record_uuid(project), record_uuid(assignment), record_uuid(session), number
    home = Path(home)
    root = home / 'runtime'
    path = root / 'addressing.sqlite3'
    _directory(home, private=True, create=False)
    _directory(root, private=True, create=False)
    _private_database(path, create=False)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        row = db.execute('SELECT state FROM workers WHERE machine=? AND project=? AND assignment=? AND session=? AND number=?',
                         key).fetchone()
        if row is None:
            raise ValueError('No matching assignment/session number hold')
        return row[0]


def _abandon_worker(m):
    """Release only a receipted incomplete hold, never a later user of its number."""
    with _transaction(m['home']) as db:
        # Migrate the legacy partial index once, in the same transaction as the first release.
        sql, = db.execute("SELECT sql FROM sqlite_schema WHERE type='index' AND name='held_number'").fetchone()
        if "'abandoned'" not in sql:
            db.execute('DROP INDEX held_number')
            db.execute(_HELD_NUMBER)
        key = tuple(m[k] for k in ('machine', 'project_id', 'assignment_id', 'session_id', 'number'))
        if db.execute("UPDATE workers SET state='abandoned' WHERE machine=? AND project=? AND assignment=? "
                      "AND session=? AND number=? AND state='incomplete'", key).rowcount != 1:
            raise ValueError('The original incomplete hold changed. Preserve the abandonment receipt.')


def worker_state(home, machine, project, assignment, session, state):
    """Administrative abandonment is separate. Never reopen a released assignment."""
    if state not in ('active', 'resumable', 'incomplete', 'closed'):
        raise ValueError('expected active, resumable, incomplete or closed')
    key = machine_id(machine), record_uuid(project), record_uuid(assignment), record_uuid(session)
    with _transaction(home) as db:
        if db.execute("UPDATE workers SET state=? WHERE machine=? AND project=? AND assignment=? AND session=? AND (state NOT IN ('closed','abandoned') OR state=?)",
                      (state, *key, state)).rowcount != 1:
            raise ValueError('assignment/session not found or already closed; verify the original IDs')
    return {'assignment_id': assignment, 'session_id': session, 'state': state}


def register_leader(home, machine, project, session, *, proof=None):
    """Claim an empty local seat; an unmanaged second session cannot become a managed worker in place."""
    key = machine_id(machine), record_uuid(project)
    session = record_uuid(session)
    with _transaction(home) as db:
        holder = _leader(db, key, session)
        if holder == session and proof is not None:
            _save_leader_proof(db, key, session, proof)
    if holder != session:
        return {'status': 'occupied', 'leader_session_id': holder,
                'next_action': 'Keep the existing leader. Have it launch a worker for the task, or explicitly hand over.'}
    return {'status': 'registered', 'role': 'leader', 'session_id': session}


def _leader(db, key, session):
    db.execute('INSERT INTO leaders VALUES (?,?,?) ON CONFLICT(machine,project) DO NOTHING', (*key, session))
    return db.execute('SELECT session FROM leaders WHERE machine=? AND project=?', key).fetchone()[0]


def assign_role(home, machine, project, session, *, occupied):
    """Explicit interactive registration. Never expire a leader by age or process exit."""
    key = machine_id(machine), record_uuid(project)
    session = record_uuid(session)
    with _transaction(home) as db:
        if _leader(db, key, session) == session:
            return {'role': 'leader', 'worker_number': None}
        return {'role': 'worker', 'worker_number': _number(db, key, session, session, occupied)}


def seat_generation(db, machine, project, session):
    """Inspect a seat in the caller's transaction, including handovers back to the same UUID."""
    key = machine_id(machine), record_uuid(project)
    holder = db.execute('SELECT session FROM leaders WHERE machine=? AND project=?', key).fetchone()
    if holder is None or holder[0] != record_uuid(session):
        raise ValueError('No matching current leader seat')
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='leader_generations'").fetchone():
        return 0  # Pre-fleet seat, never transferred under the new protocol.
    row = db.execute('SELECT revision FROM leader_generations WHERE machine=? AND project=?', key).fetchone()
    return row[0] if row else 0


def leader_generation(home, machine, project, session):
    home = Path(home)
    path = home / 'runtime' / 'addressing.sqlite3'
    _directory(home, private=True, create=False)
    _directory(path.parent, private=True, create=False)
    _private_database(path, create=False)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('BEGIN')
        return seat_generation(db, machine, project, session)


def leader_proof(db, machine, project, generation):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='leader_proofs'").fetchone():
        return None
    row = db.execute('SELECT proof FROM leader_proofs WHERE machine=? AND project=? AND revision=?',
                     (machine, project, generation)).fetchone()
    return json.loads(row[0]) if row else None


def _save_leader_proof(db, key, session, proof):
    generation = seat_generation(db, *key, session)
    db.execute('CREATE TABLE IF NOT EXISTS leader_proofs (machine TEXT, project TEXT, revision INTEGER NOT NULL, '
               'proof TEXT NOT NULL, PRIMARY KEY(machine, project))')
    old = leader_proof(db, *key, generation)
    if old is not None:
        if old != proof:
            raise ValueError('The registered leader incarnation changed. Use explicit handover; do not reuse its session UUID.')
        return
    db.execute('INSERT OR REPLACE INTO leader_proofs VALUES (?,?,?,?)',
               (*key, generation, json.dumps(proof, sort_keys=True)))


def refresh_leader_proof(home, machine, project, session, generation, *, previous, current):
    """Rebind the same authenticated native session; never replace a different seat."""
    key = machine_id(machine), record_uuid(project)
    with _transaction(home) as db:
        if seat_generation(db, *key, session) != generation or leader_proof(db, *key, generation) != previous:
            raise ValueError('The leader seat changed. Inspect the original registered session.')
        db.execute('UPDATE leader_proofs SET proof=? WHERE machine=? AND project=? AND revision=?',
                   (json.dumps(current, sort_keys=True), *key, generation))


def handover(home, machine, project, expected_session, successor, *, proof=None):
    key = machine_id(machine), record_uuid(project)
    expected_session, successor = record_uuid(expected_session), record_uuid(successor)
    if expected_session == successor:
        raise ValueError('handover needs a different successor session')
    with _transaction(home) as db:
        if db.execute('UPDATE leaders SET session=? WHERE machine=? AND project=? AND session=?',
                      (successor, *key, expected_session)).rowcount != 1:
            raise ValueError('leader changed or not registered; check the current assignment before handover')
        db.execute('CREATE TABLE IF NOT EXISTS leader_generations (machine TEXT, project TEXT, revision INTEGER NOT NULL, '
                   'PRIMARY KEY(machine, project))')
        db.execute('INSERT INTO leader_generations VALUES (?,?,1) ON CONFLICT(machine,project) '
                   'DO UPDATE SET revision=revision+1', key)
        if proof is not None:
            _save_leader_proof(db, key, successor, proof)
    return {'role': 'leader', 'session_id': successor}

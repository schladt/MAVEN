"""Local session assignments. One private installation DB, independent of cwd/omp profile."""
from contextlib import closing, contextmanager
import json
import os
import re
import stat
from pathlib import Path
import sqlite3

from .maven import clocks

from .address_names import machine_id
from .maven.portfolio import uid
from .maven.private_files import read_private, save_private, private_directory


def _route_path(home, observer):
    root = Path(home)
    if not root.is_absolute():
        raise ValueError('select an absolute installation home')
    return root / 'runtime' / 'address-routes' / (machine_id(observer) + '.json')


def validate_routes(routes, observer):
    """Require unique aliases and an explicit self route on the observing core."""
    machine_id(observer)
    if not isinstance(routes, dict) or routes.get(observer) != 'self':
        raise ValueError('routes must identify the observer as self')
    aliases = set()
    for stable, alias in routes.items():
        machine_id(stable)
        if not isinstance(alias, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', alias):
            raise ValueError('invalid configured machine alias')
        if alias.casefold() in aliases:
            raise ValueError('duplicate configured machine alias')
        aliases.add(alias.casefold())
    return routes


def save_routes(home, observer, routes):
    """Explicit local settings only: no machine registration or network probe."""

    path = _route_path(home, observer)
    checked = validate_routes(routes, observer)
    save_private(path, checked)


def read_routes(home, observer):

    path = _route_path(home, observer)
    return validate_routes(read_private(path), observer)


_HELD_NUMBER = ("CREATE UNIQUE INDEX IF NOT EXISTS held_number ON workers(machine, project, number) "
                "WHERE state != 'closed'")


def connect(home, *, read_only=False, create=False):
    root = Path(home) / 'runtime'
    if not root.is_absolute() or not create and not root.is_dir():
        raise ValueError('Select an initialized absolute MAVEN profile.')
    private_directory(Path(home))
    private_directory(root)
    path = root / 'addressing.sqlite3'
    if create:
        os.close(os.open(path, os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600))
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o077:
        raise ValueError('Use an owner-private Fleet database.')
    mode = 'ro' if read_only else 'rw'
    db = (sqlite3.connect if read_only else clocks.connect)(path.as_uri() + '?mode=' + mode, uri=True, isolation_level=None, timeout=1)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA trusted_schema=OFF')
    if not read_only:
        db.execute('PRAGMA secure_delete=ON')
    return db


@contextmanager
def _transaction(home):
    with closing(connect(home, create=True)) as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS workers (machine TEXT, project TEXT, assignment TEXT, session TEXT NOT NULL, number INTEGER NOT NULL CHECK(number BETWEEN 1 AND 999), state TEXT NOT NULL, PRIMARY KEY(machine, project, assignment))')
        db.execute(_HELD_NUMBER)
        db.execute('CREATE TABLE IF NOT EXISTS leaders (machine TEXT, project TEXT, session TEXT NOT NULL, PRIMARY KEY(machine, project))')
        db.execute('CREATE TABLE IF NOT EXISTS leader_generations (machine TEXT, project TEXT, revision INTEGER NOT NULL, PRIMARY KEY(machine, project))')
        db.execute('CREATE TABLE IF NOT EXISTS leader_proofs (machine TEXT, project TEXT, revision INTEGER NOT NULL, proof TEXT NOT NULL, PRIMARY KEY(machine, project))')
        db.execute('CREATE TABLE IF NOT EXISTS machines (id TEXT PRIMARY KEY, nickname TEXT UNIQUE NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS slugs (project TEXT PRIMARY KEY, slug TEXT UNIQUE NOT NULL)')
        yield db
        db.commit()


def _number(db, key, assignment, session, occupied):
    old = db.execute('SELECT number,session,state FROM workers WHERE machine=? AND project=? AND assignment=?', (*key, assignment)).fetchone()
    if old:
        if old[2] == 'closed' or old[1] != session:
            raise ValueError('assignment is closed or bound to another session; use its recorded IDs, not the worker number')
        return old[0]
    taken = set(occupied)
    if any(type(n) is not int or not 1 <= n <= 999 for n in taken):
        raise ValueError('occupied entries must be worker numbers 1–999')
    taken.update(n for n, in db.execute("SELECT number FROM workers WHERE machine=? AND project=? AND state != 'closed'", key))
    for n in range(1, 1000):
        if n not in taken:
            db.execute("INSERT INTO workers(machine,project,assignment,session,number,state) VALUES (?,?,?,?,?, 'active')", (*key, assignment, session, n))
            return n
    raise ValueError('all 999 worker numbers held or reserved; finish an assignment or wait for a reservation to clear')


def worker_number(home, machine, project, assignment, *, session=None, occupied):
    key = machine_id(machine), uid(project)
    assignment = uid(assignment)
    with _transaction(home) as db:
        return _number(db, key, assignment, uid(session) if session is not None else assignment, occupied)


def worker_hold(home, machine, project, assignment, session, number):
    """Inspect the original number without allocating or reopening a missing hold."""
    key = machine_id(machine), uid(project), uid(assignment), uid(session), number
    with closing(connect(home, read_only=True)) as db:
        row = db.execute('SELECT state FROM workers WHERE machine=? AND project=? AND assignment=? AND session=? AND number=?',
                         key).fetchone()
        if row is None:
            raise ValueError('No matching assignment/session number hold')
        return row[0]




def register_leader(home, machine, project, session, *, proof=None):
    """Claim an empty local seat; an unmanaged second session cannot become a managed worker in place."""
    key = machine_id(machine), uid(project)
    session = uid(session)
    with _transaction(home) as db:
        holder = _leader(db, key, session)
        if holder == session and proof is not None:
            _save_leader_proof(db, key, session, proof)
    if holder != session:
        return {'status': 'occupied', 'leader_session_id': holder,
                'next_action': 'Keep the existing leader. Have it launch a worker for the task, or explicitly hand over.'}
    return {'status': 'registered', 'role': 'leader', 'session_id': session}


def _leader(db, key, session):
    db.execute('INSERT INTO leaders(machine,project,session) VALUES (?,?,?) ON CONFLICT(machine,project) DO NOTHING', (*key, session))
    return db.execute('SELECT session FROM leaders WHERE machine=? AND project=?', key).fetchone()[0]


def seat_generation(db, machine, project, session):
    """Inspect a seat in the caller's transaction, including handovers back to the same UUID."""
    key = machine_id(machine), uid(project)
    holder = db.execute('SELECT session FROM leaders WHERE machine=? AND project=?', key).fetchone()
    if holder is None or holder[0] != uid(session):
        raise ValueError('No matching current leader seat')
    row = db.execute('SELECT revision FROM leader_generations WHERE machine=? AND project=?', key).fetchone()
    return row[0] if row else 0


def leader_generation(home, machine, project, session):
    with closing(connect(home, read_only=True)) as db:
        db.execute('BEGIN')
        return seat_generation(db, machine, project, session)


def leader_proof(db, machine, project, generation):
    row = db.execute('SELECT proof FROM leader_proofs WHERE machine=? AND project=? AND revision=?',
                     (machine, project, generation)).fetchone()
    return json.loads(row[0]) if row else None


def _save_leader_proof(db, key, session, proof):
    generation = seat_generation(db, *key, session)
    old = leader_proof(db, *key, generation)
    if old is not None:
        if old != proof:
            raise ValueError('The registered leader incarnation changed. Use explicit handover; do not reuse its session UUID.')
        return
    db.execute('INSERT INTO leader_proofs(machine,project,revision,proof) VALUES (?,?,?,?) ON CONFLICT(machine,project) DO UPDATE SET revision=excluded.revision,proof=excluded.proof',
               (*key, generation, json.dumps(proof, sort_keys=True)))


def refresh_leader_proof(home, machine, project, session, generation, *, previous, current):
    """Rebind the same authenticated native session; never replace a different seat."""
    key = machine_id(machine), uid(project)
    with _transaction(home) as db:
        if seat_generation(db, *key, session) != generation or leader_proof(db, *key, generation) != previous:
            raise ValueError('The leader seat changed. Inspect the original registered session.')
        db.execute('UPDATE leader_proofs SET proof=? WHERE machine=? AND project=? AND revision=?',
                   (json.dumps(current, sort_keys=True), *key, generation))


def handover(home, machine, project, expected_session, successor, *, proof=None):
    key = machine_id(machine), uid(project)
    expected_session, successor = uid(expected_session), uid(successor)
    if expected_session == successor:
        raise ValueError('handover needs a different successor session')
    with _transaction(home) as db:
        if db.execute('UPDATE leaders SET session=? WHERE machine=? AND project=? AND session=?',
                      (successor, *key, expected_session)).rowcount != 1:
            raise ValueError('leader changed or not registered; check the current assignment before handover')
        db.execute('INSERT INTO leader_generations(machine,project,revision) VALUES (?,?,1) ON CONFLICT(machine,project) '
                   'DO UPDATE SET revision=revision+1', key)
        if proof is not None:
            _save_leader_proof(db, key, successor, proof)
    return {'role': 'leader', 'session_id': successor}

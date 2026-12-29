"""Release the exact finished worker number without changing the task or deleting files."""
from contextlib import closing
from pathlib import Path
import time
from types import SimpleNamespace

from . import address_local, team_case, team_exit, team_launch
from .maven.peer_revision import digest


def _allocation_key(m):
    return tuple(m[k] for k in ('machine', 'project_id', 'assignment_id', 'session_id', 'number'))


def _close_key(m):
    # These launch fields are stable even if the worker exited before a native
    # observation was saved. A different launch cannot inherit this receipt.
    return (*_allocation_key(m), digest({k: m.get(k) for k in (
        'binding', 'cwd', 'launch_id', 'terminal', 'terminal_created_at', 'launch_argv', 'name',
    )}))


def disposition(db, m):
    """Read the committed close facts for the exact plain launch, even if Herdr is absent."""
    if m.get('plain_worker') is not True or not db.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='fleet_close_receipts'"
    ).fetchone():
        return None
    row = db.execute('SELECT finished_ms, exit_code, signal, closed_ms FROM fleet_close_receipts '
                     'WHERE machine=? AND project=? AND assignment=? AND session=? AND number=? AND launch_pin=?',
                     _close_key(m)).fetchone()
    if row is not None:
        finished_ms, exit_code, signal, closed_ms = row
        return dict(status='closed', finished_ms=finished_ms, exit_code=exit_code, signal=signal, closed_ms=closed_ms)
    return None


def read_disposition(m):
    """Read a plain launch's close receipt without mutating the allocator or contacting Herdr."""
    with closing(address_local.connect(m['home'], read_only=True)) as db:
        return disposition(db, m)


def _record_close(db, m, outcome):
    if receipt := disposition(db, m):
        return receipt
    db.execute('''CREATE TABLE IF NOT EXISTS fleet_close_receipts (
        machine TEXT NOT NULL, project TEXT NOT NULL, assignment TEXT NOT NULL, session TEXT NOT NULL,
        number INTEGER NOT NULL, launch_pin TEXT NOT NULL, finished_ms INTEGER NOT NULL,
        exit_code INTEGER, signal INTEGER, closed_ms INTEGER NOT NULL,
        PRIMARY KEY(machine, project, assignment, session)
    )''')
    closed_ms = time.time_ns() // 1_000_000
    db.execute('INSERT INTO fleet_close_receipts(machine,project,assignment,session,number,launch_pin,finished_ms,exit_code,signal,closed_ms) VALUES (?,?,?,?,?,?,?,?,?,?)',
               (*_close_key(m), outcome['finished_ms'], outcome['exit_code'], outcome['signal'], closed_ms))
    return dict(status='closed', closed_ms=closed_ms, **outcome)


def _closed_result(directory, m, task, receipt=None):
    return {'status': 'closed', 'assignment_id': m['assignment_id'], 'session_id': m['session_id'],
            'retained_directory': str(directory), 'task_state': task['data']['state'], 'task_state_changed': False,
            'number_released': True} | (receipt or {})


def close_finished(directory, expected):
    """Close the original dispatch only after Herdr proves its terminal finished."""
    return close(SimpleNamespace(directory=directory),
                 expected=expected if expected is not None else {})


def close(args, *, expected=None):
    directory = Path(args.directory)
    automatic = expected is not None
    try:
        team_exit._select(directory)
        with team_case.case_lock(directory.parent), team_case.case_lock(directory):
            with team_case._bound_case(directory) as (m, task):
                team_exit.require(not automatic or team_exit._dispatch_matches(m, expected),
                                  'Inspect the original dispatch and exact launch; do not close a replacement.')
                if receipt := read_disposition(m):
                    return _closed_result(directory, m, task, receipt)
                pin = task['revision']
        with team_launch._core(m['machine']) as call:
            seat = team_exit._leader(call, m)
            outcome = team_exit._finished_outcome(team_launch._observed(call, m))
        with (team_case.case_lock(directory.parent), team_case.case_lock(directory),
              team_case._bound_case(directory, exclusive=True) as (current, task),
              team_exit._reservation(m, seat, False) as db):
            team_exit._check_snapshot(current, task, m, pin)
            team_exit.require(db.execute("UPDATE workers SET state='closed' WHERE machine=? AND project=? "
                                         "AND assignment=? AND session=? AND number=?", _allocation_key(m)).rowcount,
                              'The exact assignment no longer owns this worker number.')
            receipt = _record_close(db, m, outcome)
            db.commit()
        return _closed_result(directory, m, task, receipt)
    except team_exit._FAILURES as exc:
        return {'status': 'incomplete',
                'next_action': str(exc) if isinstance(exc, team_case.TeamInputError)
                else 'Check the original terminal, bound task, holds and worker number. Preserve all files and retry close.'}


def register(subparsers):
    parser = subparsers.add_parser('close', help='Release the exact finished worker number.')
    parser.add_argument('--directory', required=True)
    parser.set_defaults(run=close)

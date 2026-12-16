"""Release the exact finished worker number without changing the task or deleting files."""
from pathlib import Path
import shlex
from types import SimpleNamespace

from . import address_local, team_case, team_exit, team_launch
from .memory.validation import reject_secrets
from .reconcile_records import digest


def _set_disposition(db, directory, m, *, resumable, reason, next_step):
    key = tuple(m[k] for k in ('machine', 'project_id', 'assignment_id', 'session_id', 'number'))
    row = db.execute('SELECT state FROM workers WHERE machine=? AND project=? AND assignment=? AND session=? AND number=?',
                     key).fetchone()
    team_exit.require(row is not None, 'The exact assignment no longer owns this worker number.')
    held, = row
    if resumable:
        team_exit.require(held in ('active', 'incomplete', 'resumable'),
                          'The worker number no longer belongs to a retained assignment.')
        if m['state'] == 'resumable':
            team_exit.require((m['reason'], m['next_step']) == (reason, next_step),
                              'Use the original resumable disposition; do not replace its reason or next step.')
        else:
            team_case.save_case(directory, {**m, 'state': 'resumable', 'reason': reason, 'next_step': next_step})
        state = 'resumable'
    else:
        team_exit.require(m['state'] != 'resumable' and held in ('active', 'incomplete', 'closed'),
                          'Keep the worker number for the original resumable or retired assignment.')
        state = 'closed'
    if state != held:
        db.execute('UPDATE workers SET state=? WHERE machine=? AND project=? AND assignment=? AND session=? AND number=?',
                   (state, *key))
    return state


def close_finished(directory, expected):
    """Close the original dispatch only after Herdr proves its terminal finished."""
    return close(SimpleNamespace(directory=directory, resumable=False, reason=None, next_step=None),
                 expected=expected if expected is not None else {})


def close(args, *, expected=None):
    directory = Path(args.directory)
    resumable = args.resumable
    reason, next_step = args.reason, args.next_step
    automatic = expected is not None
    try:
        team_exit._select(directory)
        if resumable:
            team_exit.require(all(isinstance(t, str) and t.strip() and t.isprintable() and len(t) <= 512
                                  for t in (reason, next_step)),
                              'Use --resumable with a short, sanitized --reason and --next-step.')
            reject_secrets([reason, next_step])
        else:
            team_exit.require(reason is None and next_step is None, 'Use --reason and --next-step only with --resumable.')
        with team_case.case_lock(directory.parent):
            holds = team_exit._holds(directory)
            if holds['sources']:
                return team_exit._held(holds)
            with team_case.case_lock(directory), team_case._bound_case(directory) as (m, task):
                team_exit.require(not automatic or team_exit._dispatch_matches(m, expected),
                                  'Inspect the original dispatch and exact launch; do not close a replacement.')
                if resumable:
                    team_exit.require(task['data']['state'] == 'in_progress',
                                      'Keep the bound task in progress to retain the worker for resume.')
                pin = digest(task)
        # Herdr and native stopped-session probes run without local locks.
        with team_launch._core(m['machine']) as call:
            seat = team_exit._leader(call, directory, m, automatic)
            row = team_launch._observed(call, m)
            team_exit.require(row and row['state'] == 'finished',
                              'Keep the exact finished terminal available. A live, missing or replaced terminal is not proof.')
        if resumable:
            team_launch.verify_stopped_session(directory, m)
        with team_case.case_lock(directory.parent):
            latest = team_exit._holds(directory)
            if latest['sources']:
                return team_exit._held(latest)
            team_exit.require(latest['revision'] == holds['revision'], 'A hold intervened. Reassess the original case.')
            with team_case.case_lock(directory), team_case._bound_case(directory, exclusive=True) as (current, task):
                team_exit._check_snapshot(current, task, m, pin)
                txn = team_exit._reservation(m, seat, False) if seat else address_local._transaction(m['home'])
                with txn as db:
                    if seat is None:
                        team_exit.require(not db.execute('SELECT 1 FROM leaders WHERE machine=? AND project=?',
                                                         (m['machine'], m['project_id'])).fetchone(),
                                          'Use the registered leader for this project and machine.')
                    disposition = _set_disposition(db, directory, m, resumable=resumable, reason=reason, next_step=next_step)
                    if seat:
                        db.commit()
        if disposition == 'resumable':
            return {'status': 'resumable', 'reason': reason, 'next_step': next_step,
                    'worker_resume_target': m['session_file'], 'worker_profile': m['profile'],
                    'next_action': 'maven-fleet resume --directory ' + shlex.quote(str(directory))}
        return {'status': 'closed', 'assignment_id': m['assignment_id'], 'session_id': m['session_id'],
                'retained_directory': str(directory), 'task_state': task['data']['state'], 'task_state_changed': False,
                'number_released': True}
    except team_exit._FAILURES as exc:
        return {'status': 'incomplete',
                'next_action': str(exc) if isinstance(exc, team_case.TeamInputError)
                else 'Check the original terminal, bound task, holds and worker number. Preserve all files and retry close.'}


def register(subparsers):
    parser = subparsers.add_parser('close', help='Release the exact finished worker number, or explicitly retain it for resume.')
    parser.add_argument('--directory', required=True)
    parser.add_argument('--resumable', action='store_true')
    parser.add_argument('--reason')
    parser.add_argument('--next-step')
    parser.set_defaults(run=close)

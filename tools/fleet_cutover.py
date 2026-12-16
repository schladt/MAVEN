"""Read-only gate before replacing a legacy worker CLI in a selected installation."""
from contextlib import ExitStack, closing, contextmanager
import fcntl
import os
import sqlite3
import subprocess


def _managed_workers(home):
    from tools.address_names import machine_id
    from tools.reconcile_local import _directory, _private_database
    from tools.reconcile_records import record_uuid

    path = home / 'runtime/addressing.sqlite3'
    _directory(home, private=True, create=False)
    _directory(path.parent, private=True, create=False)
    if not os.path.lexists(path):
        return []
    try:
        _private_database(path, create=False)
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0)) as db:
            db.execute('PRAGMA trusted_schema=OFF')
            # Interactive second sessions use the same UUID for both columns;
            # they were never launched against the managed worker command.
            rows = db.execute("SELECT machine, project, assignment, session, number, state FROM workers "
                              "WHERE state IS NOT 'closed' AND state IS NOT 'abandoned' AND assignment IS NOT session ORDER BY 1,2,3")
            workers = []
            for machine, project, assignment, session, number, state in rows:
                if state not in ('active', 'resumable', 'incomplete') or type(number) is not int or not 1 <= number <= 999:
                    raise ValueError('Invalid worker registration')
                workers.append(dict(machine=machine_id(machine), project_id=record_uuid(project),
                                    assignment_id=record_uuid(assignment), session_id=record_uuid(session),
                                    number=number, state=state))
            return workers
    except (OSError, ValueError, sqlite3.Error) as error:
        raise ValueError(f'Cannot verify legacy maven-team consumers. Preserve and inspect {path} before updating.') from error


def _stopped_case(home, worker, directory, locks):
    from tools import team_case, team_launch
    from tools.team_exit import active_holds
    from tools.uninstall.common import read_private

    manifest = read_private(directory / 'manifest.json')
    if (not isinstance(manifest, dict) or manifest.get('schema') != 1 or manifest.get('home') != str(home)
            or any(manifest.get(key) != value for key, value in worker.items() if key != 'state')
            or directory != team_case.assignment_path(manifest['cwd'], worker['assignment_id'], worker['session_id'])
            or team_launch.observe_terminal(manifest) != 'finished'):
        raise ValueError('Cannot verify the exact finished legacy Herdr terminal.')
    session = team_launch.verify_stopped_session(directory, manifest) if worker['state'] == 'resumable' else None

    # The installer may already hold registry.lock. Never wait for a case
    # writer which may itself be waiting for project access under that lock.
    for path in (directory.parent, directory):
        fd = os.open(team_case._private_dir(path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        locks.callback(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if read_private(directory / 'manifest.json') != manifest or active_holds(directory):
        raise ValueError('The original assignment changed or a hold is active.')
    return session


@contextmanager
def legacy_case_review(home, directories):
    """Hold verified stopped cases through replacement; never infer a project root."""
    from tools.harness import _active_manifest
    from tools.update import _record_path

    venv = home / 'venv'
    previous = _active_manifest(home).get('owned', {}).get(str(venv), {})
    legacy = os.path.lexists(venv / 'bin/maven-team') or 'bin/maven-team' in previous
    if not legacy and os.path.lexists(home / 'runtime/addressing.sqlite3'):
        from tools.uninstall.common import checked_path
        record = _record_path(venv)
        legacy = (not os.path.lexists(venv / 'bin/maven-fleet') or record is None
                  or 'maven-team' in checked_path(record.with_name('entry_points.txt')).read_text())
    workers = _managed_workers(home) if legacy and os.path.lexists(home / 'runtime') else []
    supplied = {(p.parent.name, p.name): p for p in directories}
    if len(supplied) != len(directories):
        raise ValueError('Supply each original --legacy-case directory only once.')
    reviewed, blocked = [], []
    with ExitStack() as locks:
        for worker in workers:
            key = worker['assignment_id'], worker['session_id']
            case = f"{worker['machine']} project={worker['project_id']} .maven/team/{key[0]}/{key[1]} ({worker['state']})"
            directory = supplied.pop(key, None)
            if worker['state'] == 'active' or not directory:
                blocked.append(case)
                continue
            try:
                session = _stopped_case(home, worker, directory, locks)
            except (KeyError, OSError, TypeError, ValueError, subprocess.SubprocessError):
                blocked.append(case + ': original case, finished terminal or resumable session not verified')
            else:
                reviewed.append(f'{case}: {directory}' + (f'; resumable session: {session}' if session else ''))
        if blocked:
            raise ValueError('Cannot replace maven-team while workers are active or unverified:\n' + '\n'.join(blocked)
                             + '\nUse the current installation to finish and close active workers or mark them resumable. '
                             'For each retained resumable or incomplete case, repeat with --legacy-case ABSOLUTE_CASE_DIRECTORY '
                             'to verify stopped native sessions. Keep all original evidence.')
        if supplied:
            raise ValueError('Each --legacy-case must match an outstanding registration in the selected installation.')
        yield reviewed

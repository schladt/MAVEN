"""Read-only gate before replacing a legacy worker CLI in a selected installation."""
from contextlib import ExitStack, closing, contextmanager
import fcntl
import os
import sqlite3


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
    from tools import team_case, team_close
    from tools.uninstall.common import read_private

    # The installer may already hold registry.lock. Never wait for a case
    # writer which may itself be waiting for project access under that lock.
    for path in (directory.parent, directory):
        fd = os.open(team_case._private_dir(path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        locks.callback(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    manifest = read_private(directory / 'manifest.json')
    if (not isinstance(manifest, dict) or manifest.get('schema') != 1 or manifest.get('home') != str(home)
            or any(manifest.get(key) != value for key, value in worker.items())
            or directory != team_case.assignment_path(manifest['cwd'], worker['assignment_id'], worker['session_id'])):
        raise ValueError('Case does not match the original registration')
    # Reuse the exact native session tree and joint root/child lease check,
    # without opening mutable project stores, launching workers or closing cases.
    if worker['state'] == 'incomplete' and not os.path.lexists(manifest['session_file']):
        from tools.team_exit import active_holds
        if active_holds(directory) or os.path.lexists(directory.parent / (directory.name + '.close.json')):
            raise ValueError('Inspect the outstanding hold or interrupted handback.')
        proof = team_close._stopped_incomplete(directory, manifest)
        return proof['sessions'], proof['evidence_sha256']
    _, _, sessions = team_close._native(directory, manifest, pre_hello=True)
    if worker['session_id'] not in sessions:
        raise ValueError('Missing original session')
    return sorted(sessions), None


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
            from tools import team_close
            try:
                ids, retained = _stopped_case(home, worker, directory, locks)
            except team_close._FAILURES:
                blocked.append(case + ': original case or stopped root/child leases not verified')
            else:
                note = f'; missing native history, retained evidence {retained}; still incomplete' if retained else ''
                reviewed.append(f'{case}: {directory}; stopped sessions: {", ".join(ids)}{note}')
        if blocked:
            raise ValueError('Cannot replace maven-team while workers are active or unverified:\n' + '\n'.join(blocked)
                             + '\nUse the current installation to finish and close active workers or mark them resumable. '
                             'For each retained resumable or incomplete case, repeat with --legacy-case ABSOLUTE_CASE_DIRECTORY '
                             'to verify stopped native sessions. Keep all original evidence.')
        if supplied:
            raise ValueError('Each --legacy-case must match an outstanding registration in the selected installation.')
        yield reviewed

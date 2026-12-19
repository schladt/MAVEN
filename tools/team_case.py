"""Local assignment files. They are not project records, cloud handoffs or an approval store."""
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from .address_local import worker_number
from .address_names import canonical_name, machine_id, machine_nickname
from .address_registry import stored_slug
from .coordination import bounded_lock
from .reconcile_records import digest, record_uuid
from .turn_memory import LocalApplication


class TeamInputError(ValueError):
    """A content-free, actionable diagnostic suitable for the operator."""


def _canonical(path):
    path = Path(path)
    if not path.is_absolute() or path != path.resolve():
        raise TeamInputError('Select an absolute local path without symlinks or parent traversal.')
    return path


def _private_dir(path, *, create=False):
    path = _canonical(path)
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
        raise TeamInputError('Team state directory must be owner-private (0700).')
    return path


@contextmanager
def case_lock(directory, *, timeout=2.0):
    """Bound contention on the existing directory lock, including pre-fleet holders."""
    fd = os.open(_private_dir(directory), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with bounded_lock(fd, fcntl.LOCK_EX, timeout, 'Assignment busy; check the original assignment before retrying.'):
            yield
    finally:
        os.close(fd)


def _file(directory, name):
    if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,159}', name):
        raise TeamInputError('Expected one team artifact filename, not a path.')
    return _private_dir(directory) / name


def _regular(st):
    if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1
            or stat.S_IMODE(st.st_mode) != 0o600):
        raise TeamInputError('Expected a single owner-private regular team file (0600).')


def private_bytes(directory, name, limit):
    path = _file(directory, name)
    with os.fdopen(os.open(path, os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDONLY), 'rb') as stream:
        _regular(os.fstat(stream.fileno()))
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise TeamInputError('Team artifact exceeds its read limit; preserve it for review.')
    return data


def _put(directory, name, data, *, exclusive=False):
    path = _file(directory, name)
    try:
        _regular(path.lstat())
    except FileNotFoundError:
        pass
    fd, tmp = tempfile.mkstemp(dir=directory, prefix='.staging-')
    try:
        with os.fdopen(fd, 'wb') as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        if exclusive:
            os.link(tmp, path)
            os.unlink(tmp)
        else:
            os.replace(tmp, path)
        dfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        Path(tmp).unlink(missing_ok=True)


def private_write_bytes(directory, name, data):
    _put(directory, name, data)


def _json(data):
    return (json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(',', ':'), sort_keys=True) + '\n').encode()


def private_write(directory, name, data):
    _put(directory, name, _json(data))


def private_create(directory, name, data):
    _put(directory, name, _json(data), exclusive=True)


def private_read(directory, name):
    return json.loads(private_bytes(directory, name, 1024 * 1024))


def assignment_path(root, assignment_id, session_id):
    return _canonical(root) / '.maven' / 'team' / record_uuid(assignment_id) / record_uuid(session_id)


def _local_only(root, rel):
    # Third-party sync clients can watch arbitrary paths. Operators identify
    # additional watched roots explicitly; this is not a claim about backups.
    home = Path.home()
    roots = [home / 'Library' / 'CloudStorage', home / 'Library' / 'Mobile Documents',
             home / 'Dropbox', home / 'OneDrive', home / 'Google Drive']
    roots.extend(Path(p).expanduser() for p in os.environ.get('MAVEN_SYNC_ROOTS', '').split(os.pathsep) if p)
    if any((root / rel).is_relative_to(p.resolve()) for p in roots):
        raise TeamInputError('Team files cannot be staged inside a cloud-synced directory; select a local checkout.')
    if not any(os.path.lexists(d / '.git') for d in (root, *root.parents)):
        return
    from .team_launch import worker_path
    def git(*args):
        return subprocess.run(['git', '-C', str(root), *args], capture_output=True, check=False,
                              env={k:v for k,v in os.environ.items() if not k.startswith('GIT_')} | {'PATH': worker_path()},
                              timeout=10)
    tracked = git('ls-files', '-z', '--', '.maven/team')
    if (tracked.returncode or tracked.stdout or
            git('check-ignore', '-q', '--', '.maven/team/').returncode != 0):
        raise TeamInputError('Exclude .maven/team from Git and remove any tracked team files before spawning.')


@contextmanager
def _binding(cwd, project, task, *, starting, active=False, exiting=False, exclusive=False):
    app = LocalApplication()
    try:
        # Ordinary observations share the replica. Only short, local transition
        # reservations must exclude task edits between the check and the fsync.
        with app.local(cwd, project_id=project, exclusive=exclusive or active or exiting) as store:
            if store.root != cwd:
                raise TeamInputError('Select the exact bound project root for this assignment.')
            token = store.context_view(active=False, nexus=False)['token']
            row = store.read([task], token, include_history=False)[0]['record']
            if row.get('kind') != 'task' or starting and row['data'].get('state') not in ('open', 'in_progress'):
                raise TeamInputError('Select an open or in-progress assignment task in the project before launching.')
            if active and row['data'].get('state') != 'in_progress':
                raise TeamInputError('The assignment task is not in progress; use file check-in, not terminal input.')
            if exiting and (row['data'].get('state') == 'cancelled' or 'team_close' in row['data']):
                raise TeamInputError('The assignment is cancelled or already closed. Do not send exit input.')
            yield (str(app.home), {key: store.binding[key] for key in ('instance_id', 'recovery_epoch')},
                   row, store.selection['label'])
    finally:
        app.close()


def _task_identity(directory, m):
    fields = ('project_id', 'assignment_id', 'session_id', 'machine', 'nickname', 'profile', 'number', 'name', 'cwd')
    identity = {**{key: m[key] for key in fields}, 'directory': str(directory)}
    if 'revival_scope' in m:
        identity['revival_scope_sha256'] = hashlib.sha256(_json([m['brief_sha256'], m['revival_scope']])).hexdigest()
    if 'required_clis' in m:
        identity['required_clis_sha256'] = hashlib.sha256(_json([m['brief_sha256'], m['required_clis']])).hexdigest()
    if 'route' in m:
        identity['route_sha256'] = digest(m['route'])
    if m.get('plain_worker') is True:
        identity.update(plain_worker=True, worker_permissions=m['worker_permissions'], brief_sha256=m['brief_sha256'])
    return identity


def _claim_task(directory, m):
    """Pin identity on the existing task. Preparing a session is not evidence of a launch."""
    from .reconcile import local_write
    identity = _task_identity(directory, m)
    app = LocalApplication()
    try:
        with app.local(m['cwd'], project_id=m['project_id'], exclusive=True) as store:
            if str(store.root) != m['cwd'] or any(store.binding[k] != v for k,v in m['binding'].items()):
                raise TeamInputError('Project binding changed before assignment; inspect its prepared session.')
            token = store.context_view(active=False, nexus=False)['token']
            record = store.read([m['assignment_id']], token, include_history=False)[0]['record']
            if record.get('kind') != 'task' or record['data'].get('state') not in ('open', 'in_progress'):
                raise TeamInputError('The assignment task is no longer open; inspect without launching.')
            data = record['data']
            if 'team_assignment' in data and data['team_assignment'] != identity:
                raise TeamInputError('Task already belongs to another worker assignment. Inspect the original session.')
            if data.get('team_assignment') == identity and data.get('state') == 'in_progress':
                return
            updated = dict(data, state='in_progress', team_assignment=identity)
            result = local_write(store, token, 'task', updated, 'Prepare the worker assignment (not launch confirmation)',
                                 record_id=m['assignment_id'])
            if store.read([m['assignment_id']], result['token'], include_history=False)[0]['record']['data'] != updated:
                raise TeamInputError('Task claim has no exact readback; inspect it before launching.')
    finally:
        app.close()


@contextmanager
def _bound_case(directory, *, _recover_preparation=False, active=False, exiting=False, exclusive=False):
    directory = _private_dir(directory)
    m = private_read(directory, 'manifest.json')
    if (not isinstance(m, dict) or m.get('schema') != 1 or
            assignment_path(m['cwd'], m['assignment_id'], m['session_id']) != directory or
            m['name'] != canonical_name(m['slug'], m['nickname'], m['number'])):
        raise TeamInputError('Assignment manifest does not identify this exact session directory.')
    _private_dir(directory.parent)
    _private_dir(directory.parent.parent)
    with _binding(Path(m['cwd']), record_uuid(m['project_id']), m['assignment_id'], starting=False,
                  active=active, exiting=exiting, exclusive=exclusive) as (home, binding, row, _):
        claim = row['data'].get('team_assignment')
        if home != m['home'] or binding != m['binding']:
            raise TeamInputError('Assignment no longer belongs to the selected installation and project binding.')
        if not (_recover_preparation and claim is None) and claim != _task_identity(directory, m):
            raise TeamInputError('Task no longer claims this worker session. Preserve the original assignment for review.')
        yield m, row


@contextmanager
def bound_case(directory, *, _recover_preparation=False, active=False):
    """Retain the project binding/task lock when an operation must serialize with a task pause."""
    with _bound_case(directory, _recover_preparation=_recover_preparation, active=active) as (m, _):
        yield m


@contextmanager
def exit_case(directory, *, observe=False):
    """Pin a short local reservation against task edits. Release before terminal I/O."""
    with _bound_case(directory, exiting=not observe) as (m, task):
        yield m, digest(task), task['data']['state']


def load_case(directory, *, _recover_preparation=False):
    with bound_case(directory, _recover_preparation=_recover_preparation) as m:
        return m


def save_case(directory, manifest):
    private_write(directory, 'manifest.json', manifest)


def init_case(cwd, project_id, assignment_id, machine, nick, profile, *, brief, core=None, occupied=None,
              asserted_slug=None, route=None, plain_worker=False, worker_permissions=None):
    """Prepare exactly one fresh session per assignment; a retry recovers its UUID, not a second worker."""
    root = _canonical(cwd)
    assignment = record_uuid(assignment_id)
    base = root / '.maven' / 'team'
    _local_only(root, base.relative_to(root))
    if not isinstance(brief, str) or not brief.strip() or len(brief.encode()) > 64 * 1024:
        raise TeamInputError('Supply a nonempty sanitized brief of at most 64 KiB.')
    scope = dict(cwd=str(root), project_id=record_uuid(project_id), assignment_id=assignment,
                 machine=machine_id(machine), nickname=machine_nickname(nick),
                 profile=machine_id(profile), brief_sha256=hashlib.sha256(brief.encode()).hexdigest())
    if route is not None:
        scope['route'] = route
    if plain_worker:
        from .fleet_plain import validate_route
        validate_route(route, scope['profile'], worker_permissions)
        scope.update(plain_worker=True, worker_permissions=worker_permissions)
    elif worker_permissions is not None:
        raise TeamInputError('Worker permissions apply only to a new native Fleet worker.')
    with _binding(root, project_id, assignment, starting=True) as snapshot:
        home, binding, row, label = snapshot
        claim = row['data'].get('team_assignment')
    _private_dir(base, create=True)
    parent = _private_dir(base / assignment, create=True)
    with case_lock(parent):
        children = list(parent.iterdir())
        if children:
            if len(children) != 1 or not children[0].is_dir():
                raise TeamInputError('Assignment already has close-out or incomplete state; inspect it before launching.')
            session = record_uuid(children[0].name)
        else:
            session = str(uuid4())
        # Pin directory identity before allocating. A crash can be retried with
        # the same UUID and the same SQLite number; no pid/name heuristics.
        directory = _private_dir(parent / session, create=True)
    from . import team_revival

    def recover():
        previous = load_case(directory, _recover_preparation=True)
        if (previous.get('route') != route or previous.get('plain_worker', False) != plain_worker
                or any(previous.get(k) != v for k,v in scope.items()) or previous['binding'] != binding):
            raise TeamInputError('Assignment was already prepared with different inputs; inspect its original session.')
        if hashlib.sha256(private_bytes(directory, 'brief.md', 65536)).hexdigest() != scope['brief_sha256']:
            raise TeamInputError('Prepared brief changed; inspect the assignment before launching.')
        if claim is None:
            if not plain_worker:
                # An interrupted preparation has no immutable task claim to check yet.
                from .team_launch import is_agy, required_clis
                if team_revival.brief_metadata(brief, agy=is_agy(previous))[1] != required_clis(previous, fleet=True):
                    raise TeamInputError('Prepared CLI requirements differ from the original brief; do not launch.')
            _claim_task(directory, previous)
        return directory, previous

    if os.path.lexists(directory / 'manifest.json'):
        with case_lock(parent):
            return recover()

    # Discovery may contact Herdr or another store. Recheck the exact reservation
    # after it completes, so a second dispatcher adopts only the winning manifest.
    from .reconcile_local import StaleView
    try:
        slug = stored_slug(Path(home), project_id, label)
    except StaleView:
        # A concurrent first assignment may have won the Nexus slug CAS.
        # Re-read the committed mapping only after a definite rejection.
        slug = stored_slug(Path(home), project_id, label)
    if asserted_slug is not None and asserted_slug not in (slug, label):
        raise TeamInputError(f'Bound project uses {slug!r}; omit --slug to use its stored address.')
    if occupied is None:
        if plain_worker:
            occupied = set()
        else:
            from .team_launch import _occupied
            occupied = _occupied(Path.home().resolve(strict=True), slug, nick)
    m = dict(scope, slug=slug, schema=1, home=home, binding=binding, session_id=session, terminal=None, state='prepared')
    members = None if plain_worker else team_revival.stage(core, m, brief)
    with case_lock(parent):
        if list(parent.iterdir()) != [directory]:
            raise TeamInputError('Assignment changed during preparation; inspect the original case.')
        if os.path.lexists(directory / 'manifest.json'):
            return recover()
        if members is not None:
            m['revival_scope'] = members
            initial = team_revival.new_journal(m)
            if os.path.lexists(directory / team_revival.FILE):
                if private_read(directory, team_revival.FILE) != initial:
                    raise TeamInputError('An earlier revival journal exists. Recover the original assignment without resetting it.')
            else:
                private_create(directory, team_revival.FILE, initial)
        number = worker_number(home, machine, project_id, assignment, session=session, occupied=occupied)
        m.update(number=number, name=canonical_name(slug, nick, number))
        private_write_bytes(directory, 'brief.md', brief.encode())
        private_create(directory, 'manifest.json', m)
        _claim_task(directory, m)
        return directory, m

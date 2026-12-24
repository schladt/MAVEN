"""Private local worker cases linked to native portfolio tasks."""
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

from .address_local import worker_number
from .address_names import canonical_name, machine_id, machine_nickname
from .address_registry import stored_slug
from .coordination import bounded_lock
from .maven import fleet, portfolio
from .maven.store import Store
from .maven.peer_revision import digest
from .maven.portfolio import uid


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
    """Bound contention on the private case directory lock."""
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
    return _canonical(root) / '.maven' / 'team' / uid(assignment_id) / uid(session_id)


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
    home = fleet.profile()
    with closing(Store(home)) as store, store.transaction(write=exclusive or active or exiting):
        bound, workspace = fleet.workspace(store, cwd)
        if bound != project:
            raise TeamInputError('Select the exact bound project root for this assignment.')
        row = store.get(project, 'task', task)
        if not row or row['data'].get('moved_to') or starting and row['data'].get('state') not in ('open', 'in_progress'):
            raise TeamInputError('Select an open or in-progress assignment task before launching.')
        if active and row['data'].get('state') != 'in_progress':
            raise TeamInputError('The assignment task is not in progress.')
        if exiting and row['data'].get('state') == 'cancelled':
            raise TeamInputError('The assignment is cancelled. Do not send exit input.')
        yield str(home), workspace['revision'], row, store


def _task_identity(directory, m):
    fields = ('project_id', 'assignment_id', 'session_id', 'machine', 'nickname', 'profile', 'number', 'name',
              'cwd', 'binding', 'plain_worker', 'worker_permissions', 'brief_sha256')
    return dict({key: m[key] for key in fields}, directory=str(directory), route_sha256=digest(m['route']))


def _claim_task(directory, m):
    """Pin identity on the existing task. Preparation is not evidence of a launch."""
    project, assignment = m['project_id'], m['assignment_id']
    with _binding(Path(m['cwd']), project, assignment, starting=True, exclusive=True) as (home, binding, row, store):
        if home != m['home'] or binding != m['binding']:
            raise TeamInputError('Project binding changed before assignment; inspect its prepared session.')
        identity = _task_identity(directory, m)
        claim = row['data'].get('team_assignment')
        if claim and claim != identity:
            raise TeamInputError('Task already belongs to another worker assignment. Inspect the original session.')
        if not claim or row['data']['state'] != 'in_progress':
            portfolio.handle(store, 'task.save', dict(project_id=project, id=assignment, expected=row['revision'],
                             request_id=str(uuid4()), data=dict(state='in_progress', team_assignment=identity)))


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
    with _binding(Path(m['cwd']), uid(m['project_id']), m['assignment_id'], starting=False,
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




def load_case(directory, *, _recover_preparation=False):
    with bound_case(directory, _recover_preparation=_recover_preparation) as m:
        return m


def save_case(directory, manifest):
    private_write(directory, 'manifest.json', manifest)


def init_case(cwd, project_id, assignment_id, machine, nick, profile, *, brief, route, worker_permissions):
    """Prepare exactly one fresh session per assignment; a retry recovers its UUID, not a second worker."""
    root = _canonical(cwd)
    assignment = uid(assignment_id)
    base = root / '.maven' / 'team'
    _local_only(root, base.relative_to(root))
    if not isinstance(brief, str) or not brief.strip() or len(brief.encode()) > 64 * 1024:
        raise TeamInputError('Supply a nonempty sanitized brief of at most 64 KiB.')
    scope = dict(cwd=str(root), project_id=uid(project_id), assignment_id=assignment,
                 machine=machine_id(machine), nickname=machine_nickname(nick),
                 profile=machine_id(profile), brief_sha256=hashlib.sha256(brief.encode()).hexdigest())
    from .fleet_plain import validate_route
    validate_route(route, scope['profile'], worker_permissions)
    scope.update(plain_worker=True, route=route, worker_permissions=worker_permissions)
    with _binding(root, project_id, assignment, starting=True) as snapshot:
        home, binding, row, store = snapshot
        label = store.get(project_id, 'project', project_id)['data']['title']
        claim = row['data'].get('team_assignment')
    _private_dir(base.parent, create=True)
    _private_dir(base, create=True)
    parent = _private_dir(base / assignment, create=True)
    with case_lock(parent):
        children = list(parent.iterdir())
        if children:
            if len(children) != 1 or not children[0].is_dir():
                raise TeamInputError('Assignment already has close-out or incomplete state; inspect it before launching.')
            session = uid(children[0].name)
        else:
            session = str(uuid4())
        # Pin directory identity before allocating. A crash can be retried with
        # the same UUID and the same SQLite number; no pid/name heuristics.
        directory = _private_dir(parent / session, create=True)

    def recover():
        previous = load_case(directory, _recover_preparation=True)
        if any(previous.get(k) != v for k,v in scope.items()) or previous['binding'] != binding:
            raise TeamInputError('Assignment was already prepared with different inputs; inspect its original session.')
        if hashlib.sha256(private_bytes(directory, 'brief.md', 65536)).hexdigest() != scope['brief_sha256']:
            raise TeamInputError('Prepared brief changed; inspect the assignment before launching.')
        if claim is None:
            _claim_task(directory, previous)
        return directory, previous

    if os.path.lexists(directory / 'manifest.json'):
        with case_lock(parent):
            return recover()

    slug = stored_slug(Path(home), project_id, label)
    m = dict(scope, slug=slug, schema=1, home=home, binding=binding, session_id=session, terminal=None, state='prepared')
    with case_lock(parent):
        if list(parent.iterdir()) != [directory]:
            raise TeamInputError('Assignment changed during preparation; inspect the original case.')
        if os.path.lexists(directory / 'manifest.json'):
            return recover()
        number = worker_number(home, machine, project_id, assignment, session=session, occupied=())
        m.update(number=number, name=canonical_name(slug, nick, number))
        private_write_bytes(directory, 'brief.md', brief.encode())
        private_create(directory, 'manifest.json', m)
        _claim_task(directory, m)
        return directory, m

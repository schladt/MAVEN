"""Optional local evidence for a memory context. Never discover, enroll or contact a session."""
from contextlib import closing
from hashlib import sha256
from importlib.metadata import Distribution
import json
import os
from pathlib import Path
import re
import sqlite3
import tomllib

from tools import team_case
from tools.address_names import canonical_name, machine_id
from tools.address_registry import MACHINES, SLUG_MAP, registry_id, validate_registry_record
from tools.project import load_project
from tools.reconcile_local import LocalStore, _directory, _private_database
from tools.reconcile_records import record_uuid


def serving_build(root):
    """Snapshot the distribution supplying this module, never another installation on sys.path."""
    try:
        metadata = list(root.glob('maven_cloud_memory-*.dist-info'))
        if len(metadata) == 1:
            record = (metadata[0] / 'RECORD').read_bytes()
            return {'source': 'wheel-record', 'version': Distribution.at(metadata[0]).version,
                    'sha256': sha256(record).hexdigest()}
        if not metadata:
            from tools.update import _checkout_files
            project = (root / 'pyproject.toml').read_bytes()
            version = tomllib.loads(project.decode())['project']['version']
            files = _checkout_files(root)
            files['pyproject.toml'] = sha256(project).hexdigest()
            return {'source': 'checkout', 'version': version,
                    'sha256': sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()}
    except (OSError, ValueError, KeyError):
        pass
    return {'source': 'unavailable', 'version': None, 'sha256': None}


def _enrollment(home, project, session, role, *, timeout=0):
    # address_local's writing transaction would create the schema and reserve roles.
    runtime = home / 'runtime'
    path = runtime / 'addressing.sqlite3'
    _directory(home, private=True, create=False)
    _directory(runtime, private=True, create=False)
    _private_database(path, create=False)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=timeout)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        rows = db.execute('SELECT machine, NULL, NULL FROM leaders WHERE project=? AND session=?' if role == 'leader'
                          else "SELECT w.machine, w.assignment, w.number FROM workers w WHERE w.project=? AND "
                               "w.session=? AND w.state IN ('active','resumable') AND NOT EXISTS (SELECT 1 FROM "
                               "leaders l WHERE l.machine=w.machine AND l.project=w.project AND l.session=w.session)",
                          (project, session)).fetchmany(2)
    if len(rows) == 1:
        machine, assignment, number = rows[0]
        result = {'project_id': project, 'session_id': session, 'machine_id': machine_id(machine), 'role': role}
        if role == 'worker':
            if type(number) is not int or not 1 <= number <= 999:
                return None
            result.update(assignment_id=record_uuid(assignment), worker_number=number)
        return result


def _records(scope, keys):
    root = Path(scope['root'])
    project = scope['project_id']
    binding = load_project(root)
    if binding['project_id'] != project:
        raise ValueError('project changed')
    path = LocalStore(root, project).path
    if path.resolve(strict=True) != path:
        raise ValueError('untrusted store path')
    store = LocalStore.open_copy(path, project, read_only=True)
    return binding, [row['record'] for row in store.read(keys, scope['token'].split('.')[1], include_history=False)]


def _worker_address(home, active, directory, identity):
    # Derive every path from the selected project and pinned IDs, never from manifest fields.
    root = Path(active['root'])
    if directory != team_case.assignment_path(root, identity['assignment_id'], identity['session_id']):
        return None
    team_case._private_dir(directory.parent.parent)
    team_case._private_dir(directory.parent)
    m = team_case.private_read(directory, 'manifest.json')
    binding, (task,) = _records(active, [identity['assignment_id']])
    terminal = os.environ.get('MAVEN_MCP_TERMINAL_ID', '')
    if (not isinstance(m, dict) or type(m.get('schema')) is not int or m['schema'] != 1 or
            not re.fullmatch(r't[0-9a-z]+', terminal) or m.get('terminal') != terminal or
            m.get('state') not in ('launched', 'ready') or m['machine'] != identity['machine_id'] or
            any(m[key] != identity[key] for key in ('project_id', 'session_id', 'assignment_id')) or
            m['cwd'] != str(root) or m['number'] != identity['worker_number'] or m['home'] != str(home) or
            m['binding'] != {key: binding[key] for key in ('instance_id', 'recovery_epoch')} or
            task['kind'] != 'task' or task['data'].get('state') != 'in_progress' or
            task['data'].get('team_assignment') != team_case._task_identity(directory, m)):
        return None
    name = canonical_name(m['slug'], m['nickname'], m['number'])
    if name == m['name']:
        return {**identity, 'project_slug': m['slug'], 'machine_nickname': m['nickname'], 'expected_address': name}


def _registry_address(nexus, identity):
    if not isinstance(nexus, dict):
        return identity
    try:
        project = nexus['project_id']
        kinds = (SLUG_MAP, MACHINES)
        _, rows = _records(nexus, [registry_id(project, typ) for typ in kinds])
        if any(validate_registry_record(row, project) != typ for row, typ in zip(rows, kinds)):
            return identity
        slug = rows[0]['data']['projects'][identity['project_id']]
        nick = rows[1]['data']['machines'][identity['machine_id']]['nickname']
        name = canonical_name(slug, nick, identity.get('worker_number'))
        return {**identity, 'project_slug': slug, 'machine_nickname': nick, 'expected_address': name}
    except (ValueError, OSError, KeyError, TypeError, sqlite3.Error):
        return identity  # Enrollment still exists when the optional display mapping is unavailable.


def expected_identity(home, cwd, context, session_id):
    active = context.get('active')
    role = os.environ.get('MAVEN_ROLE') or 'leader'
    # Never trust raw inherited Herdr/team environment in a potentially shared
    # stdio process. Only the per-launch argv selectors carry worker identity.
    hint = os.environ.get('MAVEN_MCP_TEAM_DIRECTORY')
    if not active or role not in ('worker', 'leader') or not (session_id or hint):
        return None
    try:
        root = Path(active['root'])
        if not Path(cwd).resolve(strict=True).is_relative_to(root):
            return None  # An unbound cwd reading fallback Nexus is not enrolled in Nexus.
        if hint:
            directory = Path(hint)
            if role != 'worker' or directory.parent.parent != root / '.maven' / 'team':
                return None
            if session_id is not None and session_id != directory.name:
                return None
            session_id = directory.name
        identity = _enrollment(home, record_uuid(active['project_id']), record_uuid(session_id), role)
        if identity is None:
            return None
        if hint:
            return _worker_address(home, active, directory, identity)
        if role == 'worker' and identity['assignment_id'] != session_id:
            return None  # A managed case requires its own launch context, not a UUID from another caller.
        nexus = active if context.get('nexus') == 'same_as_active' else context.get('nexus')
        return _registry_address(nexus, identity)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, sqlite3.Error):
        # Stale/malformed optional hints convey neither authority nor private diagnostics.
        return None

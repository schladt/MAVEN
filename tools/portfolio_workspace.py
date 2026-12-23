"""Run bounded project operations on enrolled Herdr machines, without an agent session."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
from uuid import UUID, uuid5

from tools import fleet_presence, fleet_routes, team_launch
from tools.coordination import ensure_available, portfolio_detach_state, private_lock
from tools.memory.boundary import BoundaryError, private_path, read_private, save_private
from tools.nexus import load_nexus
from tools.project import ProjectError, default_environment, instance_home, load_project, require_binding, _initialize
from tools.reconcile_records import record_uuid
from tools.team_policy import require_reconcile_leader
from tools.turn_memory import LocalApplication


LIMIT = 8 * 1024 * 1024
_PENDING_ATTACH = '.maven/portfolio-attach.json'


def machine():
    with team_launch._core() as call:
        return fleet_presence.core_id(call)


def machines():
    observer = machine()
    enrolled, _ = fleet_presence.registry()
    routes = fleet_routes._routes(observer)
    with team_launch._core(observer) as call:
        online = {(m['id'], m['name']) for m in call('machine.list')['machines'] if m['state'] == 'connected'}
    return [{'id': mid, 'label': entry['nickname'], 'online': mid == observer or (mid, routes.get(mid)) in online}
            for mid, entry in enrolled.items()]


def workspace_id(project_id, mid, path):
    return str(uuid5(UUID(project_id), f'maven-workspace:{mid}:{path}'))


def _bound(root, selection, project_id=None):
    binding = load_project(root)
    require_binding(binding, selection)
    if project_id and binding['project_id'] != project_id:
        raise ValueError('Workspace belongs to another project; binding preserved')
    return binding['project_id']


def _preserved_archive(path):
    if not path.name.startswith('.maven-preserved-'):
        return False
    try:
        record_uuid(path.name.removeprefix('.maven-preserved-'))
    except ValueError:
        return False
    return True


def discover(selection):
    """Migrate only previously enabled folders, never initialize an unbound directory."""
    prefix = instance_home()
    root = Path(selection['root'])
    paths = {root}
    if (prefix / 'runtime/sessions.json').is_file():
        with private_lock(prefix, 'runtime/registry.lock', shared=True, timeout=5):
            sessions = read_private(prefix, 'runtime/sessions.json')['sessions']
        paths.update(Path(s['root']) for s in sessions.values() if s.get('root'))
    paths = {p for p in paths if not _preserved_archive(p)}
    # Sessionless installations keep no per-session directory; include immediate sibling bindings.
    if root.parent not in (Path.home(), Path(root.anchor)):
        paths.update(p for p in root.parent.iterdir() if not _preserved_archive(p)
                     and not p.is_symlink() and (p / '.maven/project.json').is_file())
    found, skipped, errors = [], {}, []
    for path in sorted(paths):
        try:
            if not path.is_absolute() or path.resolve() != path:
                skipped[str(path)] = 'Path is not an absolute, canonical workspace path.'
                continue
            if not (path / '.maven/project.json').is_file():
                skipped[str(path)] = 'No MAVEN project binding found.'
                continue
            receipt = portfolio_detach_state(path)
            if receipt and receipt['state'] == 'detached':
                continue
            if private_path(path, _PENDING_ATTACH).exists():
                skipped[str(path)] = 'An earlier attachment is unconfirmed. Review it before retrying.'
                continue
            ensure_available(prefix, path)
            binding = load_project(path)
            try:
                require_binding(binding, selection)
            except ProjectError:
                skipped[str(path)] = 'Project is not bound to this MAVEN instance and recovery epoch.'
                continue
            found.append({'project_id': binding['project_id'], 'path': str(path)})
        except (BoundaryError, OSError, ValueError):
            errors.append(f'{path}: Could not verify workspace. Check permissions and project configuration.')
    return {'found': found, 'skipped': list(skipped), 'skip_reasons': skipped, 'errors': errors}


def destination(path, adopt, selection, pid=None):
    if not isinstance(path, str) or not path.strip() or not path.isprintable() or type(adopt) is not bool:
        raise ValueError('Choose an absolute destination and whether to adopt it')
    root = Path(path)
    if (not root.is_absolute() or path != str(root) or root.resolve() != root or
            root in (Path(root.anchor), Path.home()) or root.is_relative_to(instance_home()) or
            root.is_relative_to(selection['root']) or Path(selection['root']).is_relative_to(root)):
        raise ValueError('Use a canonical absolute workspace outside Nexus and the installation')
    if os.path.lexists(root / '.maven/project.json'):
        if not pid:
            raise ValueError('Workspace is already bound; attach that exact project instead')
        _bound(root, selection, pid)
    elif (root / '.maven').is_symlink() or (root / '.maven/reconcile').exists():
        raise ValueError('Cannot adopt an unbound local store')
    elif adopt and not root.is_dir():
        raise ValueError('Adopt requires an existing directory')
    elif not adopt and os.path.lexists(root):
        raise ValueError('Destination exists; explicitly choose adopt')
    elif not adopt and not root.parent.is_dir():
        raise ValueError('Choose an existing parent directory')
    return root


def _bind(selection, pid, path, adopt):
    root = destination(path, adopt, selection, pid)
    if not (root / '.maven/project.json').is_file():
        if not adopt:
            root.mkdir(mode=0o700)
        if root.resolve() != root:
            raise ValueError('Workspace path changed')
        _initialize(SimpleNamespace(root=root, env=default_environment(), project_id=pid,
                                    branch=None, remote=None, accepted_url=None, check=[], create=False,
                                    name=None, source_origin=None, source_excerpt=None, request_key=None))
        # A failed registration must not be retried by legacy workspace discovery.
        save_private(root, _PENDING_ATTACH, {'project_id': pid})
    _bound(root, selection, pid)
    return {'project_id': pid, 'path': str(root)}


def device(body):
    require_reconcile_leader()
    selection = load_nexus(instance_home())
    if (not selection or 'invalid' in selection or body['machine_id'] != machine() or
            any(body[k] != selection[k] for k in ('instance_id', 'recovery_epoch', 'project_id'))):
        raise ValueError('Wrong Nexus, machine or instance')
    op = body['method']
    if op == 'discover':
        return discover(selection)
    pid, path = body['target'], body['path']
    if op == 'validate':
        destination(path, body['adopt'], selection, pid)
        return {'path': path}
    record_uuid(pid)
    if op == 'bind':
        return _bind(selection, pid, path, body['adopt'])
    root = Path(path)
    if not root.is_absolute() or root.resolve() != root or workspace_id(pid, body['machine_id'], path) != body['workspace_id']:
        raise ValueError('Workspace identity changed')
    _bound(root, selection, pid)
    if op == 'detach':
        from tools.portfolio_detach import detach
        return detach(selection, pid, root, body['workspace_id'], body['revision'])
    if op == 'restore':
        from tools.portfolio_detach import restore
        restore(selection, pid, root, body['workspace_id'])
        private_path(root, _PENDING_ATTACH).unlink(missing_ok=True)
        return True
    with closing(LocalApplication()) as app, app.reconcile_store(root, project_id=pid) as (store, (_, binding)):
        require_binding(binding, selection)
        if op == 'receive':
            from tools.memory.environment import configured_client
            from tools.memory.reconcile_cloud import CloudStore
            with closing(configured_client(app.env)) as client:
                require_binding(binding, client.config)
                store.replica.receive(store, CloudStore(client, pid))
            return True
        if op not in {'inventory', 'read', 'apply', 'lookup', 'handoff_digest', 'receipt_view', 'routing_records'}:
            raise ValueError('Unknown workspace operation')
        return getattr(store, op)(*body['args'], **body['kwargs'])


def invoke(selection, mid, method, **params):
    observer = machine()
    body = {k: selection[k] for k in ('instance_id', 'recovery_epoch', 'project_id')}
    body.update(machine_id=mid, method=method, **params)
    if mid == observer:
        return device(body)
    route = fleet_routes.verified_route(observer, mid)
    wire = json.dumps(body, separators=(',', ':'), ensure_ascii=False).encode()
    if len(wire) >= LIMIT:
        raise ValueError('Workspace operation exceeds transport size')
    response = subprocess.run(['hc', 'exec', '--on', route, '--timeout', '120', '-i', '--',
                               '/bin/sh', '-c', 'exec "${MAVEN_HOME:-$HOME/.maven}/venv/bin/maven-portfolio" device'],
                              env={**os.environ, 'PATH': team_launch.worker_path()},
                              input=wire, capture_output=True, timeout=130)
    if response.returncode == 2 and response.stdout.startswith(b'{'):
        error = json.loads(response.stdout)
        if error.get('status') == 'failed':
            if isinstance(error.get('code'), str):
                from tools.memory.client import MemoryClientError
                raise MemoryClientError(error['code'], detail=error.get('detail'))
            raise ValueError(error['error'])
    if response.returncode or len(response.stdout) >= LIMIT or b'[hc] output cut:' in response.stderr:
        raise ValueError('Workspace did not confirm the operation. Inspect that machine before retrying.')
    result = json.loads(response.stdout)
    if result['machine_id'] != mid or result['method'] != method:
        raise ValueError('Unexpected workspace reply')
    return result['result']


class UnavailableWorkspace:
    """Never reinterpret a rejected local binding as an unregistered or remote one."""

    def inventory(self):
        raise ValueError('Workspace unavailable')


class RemoteStore:
    """Expose the reconciliation subset only; data is transmitted on stdin, never argv."""
    def __init__(self, selection, pid, entry):
        self.project_id = pid
        self.entry = entry
        self.nexus = selection
        self.selection = {'mode': 'nexus' if pid == selection['project_id'] else 'project'}
        self.replica = self

    def _call(self, method, *args, **kwargs):
        return invoke(self.nexus, self.entry['machine_id'], method, target=self.project_id,
                      path=self.entry['path'], workspace_id=self.entry['id'], args=args, kwargs=kwargs)

    def receive(self, store, cloud):
        return self._call('receive')

    def inventory(self):
        return self._call('inventory')

    def read(self, *args, **kwargs):
        return self._call('read', *args, **kwargs)

    def lookup(self, *args, **kwargs):
        return self._call('lookup', *args, **kwargs)

    def apply(self, *args, **kwargs):
        return self._call('apply', *args, **kwargs)

    def handoff_digest(self, *args):
        return self._call('handoff_digest', *args)

    def receipt_view(self, *args, **kwargs):
        return self._call('receipt_view', *args, **kwargs)

    def routing_records(self, *args):
        return self._call('routing_records', *args)

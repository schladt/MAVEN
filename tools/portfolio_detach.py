"""Detach one clean workspace without deleting or publishing its local memory."""
from contextlib import closing, contextmanager
from os.path import lexists
from pathlib import Path
import sqlite3

from tools import portfolio_workspace
from tools.coordination import (
    LOCK_TIMEOUT, PORTFOLIO_DETACH, CoordinationError, ensure_available, portfolio_detach_state,
    private_lock, project_binding_lock,
)
from tools.memory.boundary import private_path
from tools.memory.client import DEFINITIVE_MUTATION_ERRORS, MemoryClientError
from tools.memory.environment import configured_client
from tools.memory.portfolio import REVISION_RE
from tools.memory.reconcile_cloud import CloudStore
from tools.nexus import load_nexus
from tools.portfolio_registry import registry
from tools.project import instance_home, load_project, require_binding
from tools.reconcile_local import LocalStore
from tools.reconcile_records import digest, record_uuid
from tools.reconcile_redaction import Replica
from tools.team_policy import require_reconcile_leader
from tools.uninstall.common import save_private

_LOCK = '.maven/portfolio-detach.lock'
_RETRY = ('Detach outcome is not confirmed. Keep this workspace fenced and resume detach with the original '
          'workspace ID and revision; do not start a different detach.')


def _binding(home, selection, root, pid):
    ensure_available(home, root, portfolio_recovery=True)
    if load_nexus(home) != selection:
        raise ValueError('The installed Nexus binding changed. Inspect the original workspace.')
    binding = load_project(root)
    require_binding(binding, selection)
    if binding['project_id'] != pid:
        raise ValueError('This workspace no longer belongs to the reviewed project.')
    return binding


@contextmanager
def _destination(selection, pid, root, workspace_id):
    require_reconcile_leader()
    pid, workspace_id = record_uuid(pid), record_uuid(workspace_id)
    home, root = instance_home(), Path(root)
    if (not selection or 'invalid' in selection or pid == selection['project_id'] or not root.is_absolute()
            or not root.is_dir() or root.resolve(strict=True) != root):
        raise ValueError('Select the exact non-Nexus destination workspace.')
    mid = portfolio_workspace.machine()
    if portfolio_workspace.workspace_id(pid, mid, str(root)) != workspace_id:
        raise ValueError('Workspace ID does not match this machine and path.')
    with project_binding_lock(home, root):
        binding = _binding(home, selection, root, pid)
    with private_lock(root, _LOCK, timeout=LOCK_TIMEOUT), closing(configured_client(home / '.env')) as client:
        require_binding(binding, client.config)
        receipt_identity = dict(schema=1, root=str(root), machine_id=mid, workspace_id=workspace_id,
                                project_id=pid, nexus_id=selection['project_id'], binding=digest(binding))
        yield home, root, client, receipt_identity


def _receipt(root, identity):
    receipt = portfolio_detach_state(root)
    if receipt is not None and (set(receipt) != identity.keys() | {'state', 'revision', 'local_token'}
                                or any(receipt.get(key) != value for key, value in identity.items())
                                or not _is_revision(receipt.get('revision'))):
        raise ValueError('The retained detach receipt belongs to a different binding. Preserve it for recovery.')
    return receipt


def _same_binding(home, selection, root, identity):
    if digest(_binding(home, selection, root, identity['project_id'])) != identity['binding']:
        raise ValueError('The workspace binding changed during detach. Preserve its original receipt.')


def _is_revision(value):
    return isinstance(value, str) and REVISION_RE.fullmatch(value) is not None


def _project(client, identity):
    projects = registry(client, identity['nexus_id'], 'list')['projects']
    project = next((item for item in projects if item['id'] == identity['project_id']), None)
    if project is None:
        raise ValueError('The exact cloud project is unavailable. Preserve the local workspace.')
    return project


def _attached(project, identity):
    for row in project['workspaces']:
        if row['id'] == identity['workspace_id']:
            if (row['machine_id'], row['path']) != (identity['machine_id'], identity['root']):
                raise ValueError('Cloud workspace identity differs from the reviewed machine and path.')
            return True
    return False


def _markers(cloud):
    return {(item['kind'], item['id'], item.get('project_id')) for page in cloud.marker_pages() for item in page}


def _require_no_pending(cloud):
    page = cloud.handoff('pending')
    if page['items'] or page['next_after_id'] is not None:
        raise ValueError('Legacy handoffs are still pending or claimed. Reconcile before detaching this workspace.')


def _read_local(root, pid):
    if lexists(root / '.maven/pending-memory.json'):
        raise ValueError('A legacy local write is unresolved. Recover it before detaching this workspace.')
    sessions = private_path(root, '.maven/runtime/sessions')
    if sessions.exists():
        for session in sessions.iterdir():
            if session.is_symlink() or lexists(session / 'pending-memory.json'):
                raise ValueError('A legacy session write is unresolved or unsafe. Recover it before detaching this workspace.')
    path = LocalStore(root, pid).path
    if path.parent.is_symlink():
        raise ValueError('Workspace memory directory is not safe to inspect.')
    try:
        path.lstat()
    except FileNotFoundError:
        # A never-opened store is empty; an orphaned SQLite sidecar is not.
        if any(lexists(str(path) + suffix) for suffix in ('-journal', '-wal', '-shm')):
            raise ValueError('Workspace SQLite evidence is incomplete; preserve it for recovery.') from None
        return {'items': [], 'token': None}
    return LocalStore.open_copy(path, pid, read_only=True).inventory()


def _inventory_digests(view):
    return {item['id']: (item['kind'], item['digest']) for item in view['items']}


def _require_markers(replica, pid, markers):
    if ('project', pid, None) in markers:
        raise ValueError('Project has a terminal marker; preserve this workspace for recovery.')
    local_markers = {(item['kind'], item['id'], item.get('project_id')) for item in replica.targets()
                     if item.get('project_id') == pid or item['kind'] == 'project' and item['id'] == pid
                     or item['kind'] not in ('project', 'project_record')}
    if markers != local_markers:
        raise ValueError('Terminal markers differ. Reconcile their delivery before detaching this workspace.')


def _require_clean(root, replica, pid, expected, markers):
    _require_markers(replica, pid, markers)
    try:
        local = _read_local(root, pid)
    except sqlite3.Error:
        raise ValueError('Workspace memory could not be read safely; preserve it for recovery.') from None
    observed = _inventory_digests(local)
    if (observed != expected or any(observed.get(key, (None,))[0] != 'erased'
                                    for _, key, scope in markers if scope == pid)):
        raise ValueError('Workspace and cloud memory differ. Reconcile before detaching this workspace.')
    return local['token']


def _finish(home, selection, root, identity, prior, state):
    with project_binding_lock(home, root, shared=False):
        _same_binding(home, selection, root, identity)
        if _receipt(root, identity) != prior:
            raise ValueError('The detach receipt changed. Preserve the original workspace.')
        save_private(root / PORTFOLIO_DETACH, {**prior, 'state': state})


def detach(selection, pid, root, workspace_id, revision):
    """Verify clean inventories, fence local writers, and detach the exact registry revision."""
    if not _is_revision(revision):
        raise ValueError('Use the exact reviewed portfolio revision.')
    with _destination(selection, pid, root, workspace_id) as (home, root, client, identity):
        prior = _receipt(root, identity)
        active = prior is not None and prior['state'] in ('submitting', 'detached')
        if active and prior['revision'] != revision:
            raise ValueError(_RETRY)
        project = _project(client, identity)
        if not _attached(project, identity):
            if not active:
                raise ValueError('The exact workspace is not registered; no local binding was changed.')
            if prior['state'] != 'detached':
                _finish(home, selection, root, identity, prior, 'detached')
            return {'project': project}
        if project['revision'] != revision or active and prior['state'] == 'detached':
            raise ValueError('Cloud workspace revision changed. Inspect it before detaching or reattaching.')

        cloud = CloudStore(client, pid)
        replica = Replica(home, selection['instance_id'])
        markers = _markers(cloud)
        with replica.locked(shared=True):
            _require_markers(replica, pid, markers)
        _require_no_pending(cloud)
        snapshot = cloud.inventory()
        with replica.locked(shared=True), project_binding_lock(home, root, shared=False):
            _same_binding(home, selection, root, identity)
            if _receipt(root, identity) != prior:
                raise ValueError('The detach receipt changed. Preserve the original workspace.')
            token = _require_clean(root, replica, pid, _inventory_digests(snapshot), markers)
            if active and token != prior['local_token']:
                raise ValueError('Local memory changed despite the pending fence. Preserve the original receipt.')
            intent = {**identity, 'state': 'submitting', 'revision': revision, 'local_token': token}
            if not active:
                save_private(root / PORTFOLIO_DETACH, intent)

        # The durable receipt, not a global lock held across AWS HTTP, keeps
        # participating workspace writers out until the result is known.
        try:
            if _markers(cloud) != markers:
                raise ValueError('Terminal marker delivery changed during detach. Review the workspace again.')
            _require_no_pending(cloud)
            cloud.read([], snapshot['token'])
        except (MemoryClientError, OSError, ValueError):
            if not active:  # No detach request sent by this or an earlier attempt.
                _finish(home, selection, root, identity, intent, 'refused')
            raise
        try:
            result = registry(client, identity['nexus_id'], 'detach', project_id=pid,
                              workspace_id=workspace_id, revision=revision)
            if result['project']['id'] != pid or _attached(result['project'], identity):
                raise MemoryClientError('outcome_unknown')
        except MemoryClientError as error:
            if not active and error.code in DEFINITIVE_MUTATION_ERRORS:
                _finish(home, selection, root, identity, intent, 'refused')
                raise
            raise MemoryClientError('outcome_unknown', detail=_RETRY) from error
        except (OSError, ValueError, KeyError) as error:
            raise MemoryClientError('outcome_unknown', detail=_RETRY) from error
        try:
            _finish(home, selection, root, identity, intent, 'detached')
        except (OSError, ValueError, CoordinationError) as error:
            raise MemoryClientError('outcome_unknown', detail=_RETRY) from error
        return result


def restore(selection, pid, root, workspace_id):
    """Reactivate this preserved local binding only after its cloud attachment."""
    with _destination(selection, pid, root, workspace_id) as (home, root, client, identity):
        receipt = _receipt(root, identity)
        if receipt is None or receipt['state'] in ('restored', 'refused'):
            return
        project = _project(client, identity)
        if (not _attached(project, identity) or project['revision'] == receipt['revision']
                or project['state'] == 'archived'):
            raise ValueError('Cloud attachment is not confirmed at a newer revision. ' + _RETRY)

        @contextmanager
        def open_for_markers():
            # Keep ordinary access fenced while delivering erasures learned
            # after detach. Replica owns its lock first, as in ordinary receive.
            with project_binding_lock(home, root, shared=False):
                _same_binding(home, selection, root, identity)
                if _receipt(root, identity) != receipt:
                    raise ValueError('The detach receipt changed. Preserve the original workspace.')
                yield LocalStore(root, pid)

        Replica(home, selection['instance_id']).receive_unlocked(open_for_markers, CloudStore(client, pid), pid)
        fresh = _project(client, identity)
        if fresh['revision'] != project['revision'] or not _attached(fresh, identity):
            raise ValueError('Cloud attachment changed during restoration. Keep the local fence and inspect it.')
        # The newer registry revision fences off a late original detach request.
        _finish(home, selection, root, identity, receipt, 'restored')

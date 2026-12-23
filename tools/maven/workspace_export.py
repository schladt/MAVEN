"""Read one legacy workspace without opening a writable LocalApplication or draining handoffs."""
from pathlib import Path

from tools.coordination import ensure_available, project_binding_lock
from tools.nexus import load_nexus
from tools.portfolio_detach import _read_local, _require_markers
from tools.portfolio_records import _read_envelopes
from tools.portfolio_workspace import machine, workspace_id
from tools.project import instance_home, load_project, require_binding
from tools.reconcile_local import LocalStore
from tools.reconcile_redaction import Replica
from tools.team_policy import require_reconcile_leader


def read_workspace(selection, project_id, workspace, markers):
    require_reconcile_leader()
    home = instance_home()
    mid = machine()
    root = Path(workspace['path'])
    current = load_nexus(home)
    if (not current or any(current[k] != selection[k] for k in ('instance_id', 'project_id', 'recovery_epoch'))
            or mid != workspace['machine_id'] or root.resolve(strict=True) != root
            or workspace_id(project_id, mid, str(root)) != workspace['id']):
        raise ValueError('Wrong installation, machine or workspace')
    replica = Replica(home, selection['instance_id'])
    expected = {tuple(entry) for entry in markers}
    with project_binding_lock(home, root):
        ensure_available(home, root)
        binding = load_project(root)
        require_binding(binding, current)
        if binding['project_id'] != project_id:
            raise ValueError('Workspace project changed')
        _require_markers(replica, project_id, expected)
        view = _read_local(root, project_id)
        if view['token'] is None:
            # _read_local has already rejected pending writes and orphan sidecars.
            _require_markers(replica, project_id, expected)
            return {'machine': mid, 'workspace': workspace['id'], 'project': project_id,
                    'token': None, 'rows': []}
        index = {item['id']: item for item in view['items']}
        for kind, rid, scope in expected:
            if ((kind == 'record' or (kind == 'project_record' and scope == project_id)) and rid in index
                    and index[rid]['kind'] != 'erased'):
                raise ValueError('Deliver redaction markers before exporting the workspace')
        path = LocalStore(root, project_id).path
        store = LocalStore.open_copy(path, project_id, read_only=True)
        rows = _read_envelopes(store, list(index), index, view['token'])
        _require_markers(replica, project_id, expected)
        return {'machine': mid, 'workspace': workspace['id'], 'project': project_id,
                'token': view['token'], 'rows': list(rows.values())}

"""Local Fleet profile and workspace selection, shared by CLI and worker observation."""
from contextlib import contextmanager
from contextvars import ContextVar
import os
from pathlib import Path

from . import portfolio, recovery


_root = ContextVar('fleet_root', default=None)


def profile():
    return _root.get() or Path(os.environ.get('MAVEN_ROOT') or Path.home() / '.local/share/maven/profile')


@contextmanager
def use_profile(root):
    """Bridge observations belong to the serving Store, not the service's environment."""
    token = _root.set(root)
    try:
        yield
    finally:
        _root.reset(token)


def workspace(store, cwd):
    """Require exactly one locally enrolled, still attached physical project root."""
    rows = [row for row in store.list(kind='workspace') if row['data'].get('path') == str(cwd)
            and row['data'].get('device_id') == store.device_id and not row['data'].get('detached')]
    if len(rows) != 1:
        raise ValueError('Select the exact enrolled project workspace for Fleet.')
    row = rows[0]
    project = portfolio.uid(row['project_id'])
    current = store.get(project, 'project', project)
    if (not current or current['data'].get('state') != 'active' or store.revoked(store.device_id)
            or recovery.held(store, capability='network')
            or not portfolio._binding(store, project, row['data']).items() <= row['data'].items()
            or not store.db.execute('SELECT 1 FROM hm_revisions WHERE revision=? AND origin=?',
                                    (row['revision'], store.device_id)).fetchone()):
        raise ValueError('Restore the original active project, local binding and workspace before using Fleet.')
    return project, row

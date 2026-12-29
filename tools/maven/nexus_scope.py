"""Device-local Nexus selection, never derived from replicated project metadata."""
import json
from pathlib import Path
import sqlite3

from .private_files import read_private, save_private
from . import portfolio
from .store import Store


def _workspace(store, project, directory=None):
    # Store.list omits conflicts. A disputed, detached or replaced nested
    # workspace must not silently fall through to an authorized ancestor.
    cwd = (directory or Path.cwd()).resolve(strict=True)
    if directory is not None and cwd != directory:
        return False
    rows = [json.loads(row[0]) for row in store.db.execute(
        "SELECT body FROM hm_revisions WHERE visible=1 AND kind='workspace'")]
    for path in (cwd, *cwd.parents):
        matches = [r for r in rows if r['data'].get('device_id') == store.device_id
                   and r['data'].get('path') == str(path)]
        if not matches:
            continue
        active = [r for r in matches if not r['data'].get('detached')]
        if len(active) != 1:
            return False
        row = active[0]
        data = row['data']
        return (row['project_id'] == project and row['origin'] == store.device_id
                and data.get('detached') is False
                and portfolio._binding(store, project, data).items() <= data.items()
                and store.get(project, 'workspace', row['id'])['revision'] == row['revision'])
    return False


def reviewer_session(store):
    """The one local Inbox Reviewer session. Its queue belongs to the installed Inbox integration."""
    if not store.db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='hm_inbox_reviewer'").fetchone():
        return None
    row = store.db.execute('SELECT session FROM hm_inbox_reviewer WHERE singleton=1').fetchone()
    return row[0] if row else None


def nexus_home(store):
    """The selected Nexus project and its one bound local workspace, for a process running elsewhere."""
    try:
        selection = read_private(store.root / 'nexus-project')
        project = selection['project_id']
        paths = [Path(row['data']['path']) for row in store.list(project, 'workspace')
                 if row['data'].get('device_id') == store.device_id and not row['data'].get('detached')]
        home, = [path for path in paths if _workspace(store, project, path)]
        _check(store, project, selection['device_id'], home)
        return project, home
    except (KeyError, TypeError, ValueError, OSError):
        raise ValueError('Select Nexus on this machine first: run maven nexus from its one bound workspace.') from None


def _check(store, project, device, directory=None):
    portfolio.uid(project)
    if (portfolio.uid(device) != store.device_id or store.revoked(device)
            or not store.db.execute('SELECT 1 FROM hm_profile WHERE singleton=1 AND device=?', (device,)).fetchone()):
        raise ValueError('Nexus requires the current, non-revoked profile device.')
    current = store.get(project, 'project', project)
    if not current or current['data'].get('state') != 'active':
        raise ValueError(f'Nexus requires an active project: {project}.')
    if not _workspace(store, project, directory):
        raise ValueError(f'Run nexus from a uniquely bound local workspace for {project}.')


def configure(store: Store, project_id: str) -> dict:
    """Select Nexus from the operator's cwd, without changing shared records."""
    selection = dict(device_id=store.device_id, project_id=project_id)
    with store.transaction():
        _check(store, project_id, store.device_id)
        save_private(store.root / 'nexus-project', selection)
    return selection


def verified_nexus(store: Store, project_id: str, device_id: str) -> bool:
    """Recheck on every privileged call in the caller's Store snapshot."""
    try:
        if read_private(store.root / 'nexus-project') != dict(device_id=device_id, project_id=project_id):
            return False
        _check(store, project_id, device_id)
        return True
    except (KeyError, TypeError, ValueError, OSError, sqlite3.Error, RecursionError):
        return False

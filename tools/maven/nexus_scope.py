"""Read-only Nexus identity check in the caller's existing Store snapshot."""
from __future__ import annotations

import json
from pathlib import Path
import re
import sqlite3

from . import activation, migration, peer_identity, peer_revision as rev, peer_stream, portfolio
from .hooks.adapters import resolve_workspace_project
from .store import Store


def _workspace(store, project):
    # Store.list omits conflicted documents. Include every visible head so a
    # disputed nested binding cannot silently fall through to an ancestor.
    cwd = Path.cwd().resolve(strict=True)
    rows = [json.loads(row[0]) for row in store.db.execute(
        "SELECT body FROM hm_revisions WHERE visible=1 AND kind='workspace'")]
    if resolve_workspace_project(cwd, rows, store.device_id) != project:
        return False
    for path in (cwd, *cwd.parents):
        matches = [r for r in rows if r['data'].get('device_id') == store.device_id
                   and r['data'].get('path') == str(path) and not r['data'].get('detached')]
        if not matches:
            continue
        if len(matches) != 1:
            return False
        row = matches[0]
        rev.validate(row)
        data = row['data']
        return (row['project_id'] == project and row['origin'] == store.device_id
                and data == dict(portfolio._binding(store, project, data), detached=False)
                and store.get(project, 'workspace', row['id'])['revision'] == row['revision'])
    return False


def _signed_import(store, primary, item):
    # A present head or a request ID resembling an import is not a receipt.
    row = store.db.execute('''SELECT signature FROM hm_revisions r
        WHERE r.revision=? AND r.origin=? AND r.ready=1 AND EXISTS (
            SELECT 1 FROM hm_received h WHERE h.peer=? AND h.origin=? AND h.revision=r.revision)''',
        (item['revision'], primary, primary, primary)).fetchone()
    if not row or item['origin'] != primary or item['parents']:
        return False
    rev.validate(item)
    peer_identity.verify(store, primary, peer_stream._raw('edit', item['revision']), row['signature'])
    return True


def _replica(store, original, run, batch, index):
    # Import tables are intentionally local. The counterpart signed the
    # original project and its separately imported workspace in the same run.
    # A later owner rebind may legitimately point at a different directory.
    candidate, state, _ = activation._load(store)
    primary = candidate['peer_id']
    if (candidate['role'] != 'replica' or candidate['run_id'] != run or 'pins' not in state
            or not _signed_import(store, primary, original)):
        return False
    project = original['project_id']
    for row in store.db.execute('''SELECT body FROM hm_revisions WHERE visible=1
                                  AND project_id=? AND kind='workspace_pending' ''', (project,)):
        item = json.loads(row[0])
        data = item['data']
        legacy = data.get('_legacy', {})
        if (item['project_id'] == project and item['kind'] == 'workspace_pending'
                and item['id'] == data.get('workspace_id') == legacy.get('legacy_id')
                and legacy.get('legacy_project_id') == project and legacy.get('legacy_kind') == 'workspace'
                and legacy.get('rehearsal_id') == run and data.get('status') == 'pending_rebind'
                and re.fullmatch(re.escape(batch) + ':ws:' + index + ':[0-9]+', item['request_id'])
                and store.get(project, 'workspace_pending', item['id'])['revision'] == item['revision']
                and _signed_import(store, primary, item)):
            return True
    return False


def _imported(store, project, current):
    history = store.history(project, 'project', project)
    original, = (item for item in history if not item['parents'])
    rev.validate(original)
    data = original['data']
    legacy = data['_legacy']
    if (original['project_id'] != project or original['id'] != project or original['kind'] != 'project'
            or data['is_nexus'] is not True or data['legacy_is_nexus'] is not True or data['state'] == 'archived'
            or current['_legacy'] != legacy or current['legacy_is_nexus'] is not True
            or legacy['legacy_id'] != project or legacy['legacy_project_id'] != project
            or legacy['legacy_kind'] != 'project'):
        return False
    # Reproduce the importer commitment from the immutable initial revision,
    # not the latest title/description, which the owner is free to edit.
    source = dict(id=project, label=data['title'], description=data['description'], state=data['state'],
                  is_nexus=True, folderless=data['folderless'], revision=data['legacy_registry_revision'])
    pin = migration._sha256_bytes(migration._canonical_bytes(source))
    run = rev.identifier(legacy['rehearsal_id'])
    request = re.fullmatch(r'(pi-' + re.escape(run) + r'-[0-9a-f]{8}):proj:([0-9]+)', original['request_id'])
    if not request or pin != legacy['legacy_digest']:
        return False
    db = store.db
    if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='hm_transition'").fetchone():
        transition = activation._one(store, 'hm_transition')
        if transition['stage'] != 'verified' or transition['run_id'] != run:
            return False
        if transition['role'] == 'replica':
            return _replica(store, original, run, *request.groups())
        if transition['role'] != 'primary':
            return False
    return original['origin'] == store.device_id and db.execute('''
        SELECT 1 FROM portfolio_import_records r JOIN portfolio_import_runs u USING(rehearsal_id)
        WHERE u.verified=1 AND r.rehearsal_id=? AND r.legacy_key=? AND r.record_digest=?
        AND r.dest_project_id=? AND r.dest_kind='project' AND r.dest_record_id=?''',
        (run, f'{project}|project|{project}', pin, project, project)).fetchone() is not None


def verified_nexus(store: Store, project_id: str, device_id: str) -> bool:
    """Recheck on every privileged call. Caller owns transaction, activation and disclosure policy."""
    try:
        project = portfolio.uid(project_id)
        if (portfolio.uid(device_id) != store.device_id or store.revoked(device_id)
                or not store.db.execute('SELECT 1 FROM hm_profile WHERE singleton=1 AND device=?', (device_id,)).fetchone()):
            return False
        current = store.get(project, 'project', project)
        if not current or current['data'].get('state') != 'active' or current['data'].get('is_nexus') is not True:
            return False
        # A second current claim is ambiguous, even if it has unresolved heads.
        if store.db.execute('''SELECT 1 FROM hm_revisions WHERE visible=1 AND kind='project' AND project_id<>?
                AND json_extract(body,'$.data.is_nexus')=1 AND json_extract(body,'$.data.state') IS NOT 'archived'
                LIMIT 1''', (project,)).fetchone():
            return False
        return _workspace(store, project) and _imported(store, project, current['data'])
    except (KeyError, TypeError, ValueError, OSError, sqlite3.Error, RecursionError):
        return False

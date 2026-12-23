"""Convert an operator-verified PostgreSQL text export plus enrolled workspace observations.

The caller verifies the complete export before capture. Never open a cloud client,
repair a workspace, drain handoffs, or pick a winning version by timestamp.
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3

from tools.nexus import NEXUS_TAG, load_nexus
from tools.portfolio_workspace import machine, workspace_id
from tools.project import instance_home
from tools.reconcile_records import canonical, digest, record_uuid, redaction_target
from tools.team_policy import require_reconcile_leader
from . import portfolio_export

_ZERO = '00000000-0000-0000-0000-000000000000'


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _pin(*parts):
    # PostgreSQL concat_ws skips NULL (notably a missing lifecycle generation).
    return sha256(':'.join(x for x in parts if x is not None).encode()).hexdigest()


def _time(text):
    if text is None:
        return None
    stamp = datetime.fromisoformat(text)
    _require(stamp.tzinfo is not None, 'Expected an offset-aware timestamp')
    return stamp.isoformat()


def _controls(db):
    # Only 027 delivery markers may be compared to a workspace replica. Narrow
    # restore denials and visibility restrictions are additional import fences.
    delivered, controls = set(), set()
    for kind, rid, scope, delivery in db.execute('''
            SELECT kind,id,project_id,1 FROM redaction_markers
            UNION ALL SELECT kind,id,project,0 FROM narrow_absent_ids'''):
        target = dict(kind=kind, id=rid)
        if kind == 'project_record':
            target['project_id'] = scope
        else:
            _require(scope == _ZERO, 'Unexpected scope on a global denial')
        redaction_target(target)
        marker = (kind, rid, target.get('project_id'))
        if delivery:
            delivered.add(marker)
        controls.add(marker)
    for (rid,) in db.execute("""SELECT id FROM records WHERE kind='source'
                              AND (visibility_state <> 'visible' OR archived_at IS NOT NULL)"""):
        controls.add(('source', record_uuid(rid), None))
    return delivered, controls


def _projects(db, selection, controls):
    # 034 portfolio_project_json includes owner project entities predating the
    # registry. Join *current* citations and versions per 006 memory_visible;
    # a lifecycle archive is not the same as hiding the underlying entity.
    projects = {}
    tokens = {}
    for row in db.execute('''
            SELECT r.id,r.revision,r.visibility_state,r.archived_at,m.data,m.tags,
                   l.archived,l.generation,pp.state,pp.description,pp.version,
                   EXISTS (SELECT 1 FROM record_versions v
                           WHERE v.record_id=r.id AND v.revision=r.revision) AS version_present
            FROM records r JOIN memory_items m ON m.id=r.id
            LEFT JOIN project_lifecycle l ON l.project_id=r.id
            LEFT JOIN portfolio_projects pp ON pp.project_id=r.id
            WHERE r.kind='entity' AND r.data_scope='owner' AND m.project_id IS NULL
              AND json_extract(m.data,'$.entity_type')='project' ORDER BY r.id'''):
        pid = record_uuid(row['id'])
        if (row['visibility_state'] != 'visible' or row['archived_at'] is not None
                or ('record', pid, None) in controls or ('project', pid, None) in controls):
            controls.add(('project', pid, None))
            continue
        sources = db.execute('''SELECT c.source_id,s.visibility_state,s.archived_at FROM record_sources c
                                LEFT JOIN records s ON s.id=c.source_id
                                WHERE c.record_id=? AND c.revision=?''', (pid, row['revision'])).fetchall()
        _require(row['version_present'] and sources and all(s[1] for s in sources),
                 'Incomplete project version or citation lineage')
        if any(state != 'visible' or archived is not None or ('source', sid, None) in controls
               or ('record', sid, None) in controls for sid, state, archived in sources):
            controls.add(('project', pid, None))
            continue
        _require(pid not in projects and row['archived'] in (None, 'true', 'false', 't', 'f')
                 and row['state'] in (None, 'active', 'paused', 'archived'), 'Invalid project directory')
        is_nexus = NEXUS_TAG in json.loads(row['tags'])
        archived = (row['archived'] in ('true', 't') or row['state'] == 'archived'
                    or ('lifecycle', pid, None) in controls)
        state = 'archived' if archived else row['state'] or 'active'
        epoch = selection['recovery_epoch']
        revision = _pin('portfolio', pid, epoch, row['revision'], row['generation'] or '0', row['version'] or '0')
        projects[pid] = dict(id=pid, label='Nexus' if is_nexus else json.loads(row['data'])['name'][:240],
                             description=row['description'] or '', state=state, revision=revision,
                             is_nexus=is_nexus, workspaces=[])
        tokens[pid] = (pid, epoch, row['revision'], row['generation'])
    active = [p['id'] for p in projects.values() if p['is_nexus'] and p['state'] != 'archived']
    _require(active == [selection['project_id']], 'Wrong or ambiguous active Nexus identity')
    seen = set()
    for row in db.execute('''SELECT workspace_id,project_id,machine_id,path,attached_at,last_sync,
                                    last_reconcile,status,pending FROM portfolio_workspaces
                             WHERE detached_at IS NULL ORDER BY attached_at,workspace_id'''):
        pid, wid, mid, path = row['project_id'], row['workspace_id'], row['machine_id'], row['path']
        _require(pid in projects and wid not in seen and wid == workspace_id(pid, mid, path),
                 'Orphaned, duplicate or mismatched workspace')
        seen.add(wid)
        projects[pid]['workspaces'].append(dict(id=wid, machine_id=mid, path=path,
            attached_at=_time(row['attached_at']), last_sync=_time(row['last_sync']),
            last_reconcile=_time(row['last_reconcile']), status=row['status'],
            pending=None if row['pending'] is None else int(row['pending'])))
    return projects, tokens


def _inventory(db, projects):
    heads, rows = {}, defaultdict(list)
    for pid, version, count in db.execute('SELECT project_id,version,record_count FROM reconcile_projects'):
        _require(pid in projects and pid not in heads, 'Orphaned or repeated reconciliation inventory')
        heads[pid] = record_uuid(version), int(count)
    for pid, rid, wire, item in db.execute('SELECT project_id,id,wire,item FROM reconcile_records ORDER BY project_id,id'):
        _require(pid in heads, 'Missing reconciliation inventory')
        envelope, index = json.loads(wire), json.loads(item)
        _require(isinstance(envelope, dict) and set(envelope) == {'record', 'history'}
                 and isinstance(envelope['record'], dict) and isinstance(index, dict), 'Invalid exported record')
        record = envelope['record']
        _require(record.get('id') == rid == index.get('id')
                 and index.get('kind') == ('erased' if record.get('erased') else record.get('kind'))
                 and canonical(envelope) == wire and sha256(wire.encode()).hexdigest() == index.get('digest'),
                 'Reconciliation inventory does not match the exported wire')
        rows[pid].append(envelope)
    for pid, (_, expected) in heads.items():
        _require(len(rows[pid]) == expected, 'Incomplete exported reconciliation inventory')
    return heads, rows


def _relevant(markers, pid):
    return {(kind, rid, scope) for kind, rid, scope in markers
            if (kind != 'project_record' or scope == pid) and (kind != 'project' or rid == pid)}


def capture(directory: Path) -> dict:
    """Return the complete schema-1 legacy_portfolio input, including archives."""
    require_reconcile_leader()
    started = datetime.now(timezone.utc).isoformat()
    path = directory / 'maven.sqlite3'
    _require(path.is_absolute() and path.resolve(strict=True) == path and path.is_file()
             and not any(os.path.lexists(str(path) + suffix) for suffix in ('-wal', '-shm', '-journal')),
             'Expected a sealed standalone portfolio database')
    local = load_nexus(instance_home())
    _require(local and 'invalid' not in local, 'No valid local Nexus selection')
    selection = {k: record_uuid(local[k]) for k in ('instance_id', 'recovery_epoch', 'project_id')}
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        db.row_factory = sqlite3.Row
        identity = db.execute('SELECT instance_id,recovery_epoch,data_scope FROM service_state').fetchall()
        _require(len(identity) == 1 and tuple(identity[0]) == (selection['instance_id'], selection['recovery_epoch'], 'owner_memory'),
                 'Export and local installation are not the same owner binding')
        _require(not db.execute("SELECT 1 FROM handoff_queue WHERE state IN ('pending','claimed') LIMIT 1").fetchone(),
                 'Unsettled handoffs require explicit recovery')
        delivered, controls = _controls(db)
        projects, tokens = _projects(db, selection, controls)
        heads, inventory = _inventory(db, projects)

    observer = machine()
    boundaries, envelopes = [], []
    for pid, project in projects.items():
        cloud = inventory[pid]
        version = heads[pid][0] if pid in heads else 'empty'
        sources = {'cloud': digest(cloud) if project['state'] == 'archived' else _pin(*tokens[pid], version)}
        markers = _relevant(controls, pid)
        if pid == selection['project_id']:
            # A retired project no longer has a directory entry. Carry its
            # content-free denials once without re-creating that project.
            markers.update(m for m in controls if m[0] == 'project' or
                           (m[0] == 'project_record' and m[2] not in projects))
        blocked = {rid for kind, rid, scope in markers if kind == 'record' or
                   (kind == 'project_record' and scope == pid)}

        def observe(origin, rows):
            for row in rows:
                record = row['record']
                _require(record['id'] not in blocked or record.get('erased'), 'Terminally excluded data in source')
                envelopes.append(dict(project_id=pid, origin=origin, **row))

        observe('cloud', cloud)
        expected = sorted(_relevant(delivered, pid))
        for ws in project['workspaces']:
            result = portfolio_export._workspace(observer, selection, pid, ws, expected)
            _require((result['machine'], result['workspace'], result['project']) == (ws['machine_id'], ws['id'], pid)
                     and (result['token'] or not result['rows']), 'Unpinned workspace observations')
            sources[ws['id']] = result['token']
            observe(ws['id'], result['rows'])
        boundaries.append(dict(project_id=pid, markers=sorted(markers), sources=sources))
    return dict(schema=1, binding=selection, projects=list(projects.values()), boundaries=boundaries,
                envelopes=envelopes, counts=portfolio_export.compare(envelopes), capture='legacy_portfolio',
                include_archive=True, started_at=started, primary_core=observer)

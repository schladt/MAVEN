"""Offline transition input. Capture a whole enrolled portfolio; never reconcile into the old stores."""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import zlib

from tools import fleet_routes, team_launch
from tools.memory.admin import _admin_transaction
from tools.memory.boundary import save_private
from tools.memory.client import selected_session
from tools.memory.environment import configured_client, load_environment, memory_config
from tools.memory.reconcile_cloud import CloudStore
from tools.nexus import load_nexus
from tools.portfolio_detach import _markers, _require_no_pending
from tools.portfolio_records import _read_envelopes
from tools.portfolio_registry import registry
from tools.portfolio_workspace import machine
from tools.project import default_environment, instance_home, require_binding
from tools.reconcile_records import accept_change, canonical, digest, validate_project_envelope
from tools.team_policy import require_reconcile_leader
from . import workspace_export


def _archive(project, values):
    # The ordinary inventory endpoint intentionally refuses archived projects. Never
    # reactivate one or infer that a refused inventory was empty. Use the existing
    # privileged control, physical cluster, actor and redaction-ledger checks.
    config = memory_config(values)
    session = selected_session(config, admin=True, environment=values)
    params = {'p': project['id'], 'epoch': config['recovery_epoch']}
    query = """SELECT (maven.portfolio_project_json(p, CAST(:epoch AS uuid))->>'revision')
                FROM (SELECT CAST(:p AS uuid) AS p) q
                WHERE maven.memory_visible(p) AND maven.project_archived(p)
                AND NOT maven.redaction_marked('project', p)
                AND NOT EXISTS (SELECT FROM maven.handoff_queue WHERE project_id=p
                                AND state IN ('claimed','pending'))"""
    with _admin_transaction(config, session) as (db, tx, _, _):
        if db.scalar(query, params, tx) != project['revision']:
            raise ValueError('Archived scope changed, unavailable, or has unsettled work')
        rows = []
        p = {'p': project['id']}
        count = db.scalar('SELECT COALESCE((SELECT record_count FROM maven.reconcile_projects '
                          'WHERE project_id=CAST(:p AS uuid)),0)', p, tx)
        cursor = ''
        while True:
            page = json.loads(db.json_scalar('''(WITH page AS (
                SELECT id, wire, sum(octet_length(wire)+1) OVER (ORDER BY id) AS bytes
                FROM maven.reconcile_records WHERE project_id=CAST(:p AS uuid) AND id::text > :cursor
                ORDER BY id LIMIT 50)
                SELECT COALESCE(json_agg(wire::json ORDER BY id),'[]') FROM page WHERE bytes<=540672)''',
                {**p, 'cursor': cursor}, tx))
            if not page:
                break
            for envelope in page:
                validate_project_envelope(envelope, project['id'])
                if envelope['record']['id'] <= cursor:
                    raise ValueError('Archived page is not strictly ordered')
                cursor = envelope['record']['id']
                rows.append(envelope)
        if count != len(rows) or db.scalar(query, params, tx) != project['revision']:
            raise ValueError('Incomplete archive')
        return digest(rows), rows


def _workspace(observer, selection, pid, ws, markers):
    mid = ws['machine_id']
    if mid == observer:
        return workspace_export.read_workspace(selection, pid, ws, markers)
    route = fleet_routes.verified_route(observer, mid)
    # The candidate is not installed on the source. Send this fixed reader to the
    # existing isolated interpreter; no project paths, arguments or rows in argv.
    reader = Path(workspace_export.__file__).read_bytes()
    data = canonical([selection, pid, ws, markers]).encode()
    command = (reader + b'\nimport json, sys, zlib\nparams=json.loads(' + repr(data).encode()
               + b')\nsys.stdout.buffer.write(zlib.compress(json.dumps(read_workspace(*params)).encode()))\n')
    proc = subprocess.run(['hc', 'exec', '--on', route, '--timeout', '120', '-i', '--', '/bin/sh', '-ec',
                           'exec "${MAVEN_HOME:-$HOME/.maven}/venv/bin/python" -IB -'], input=command,
                          capture_output=True, timeout=130, env={**os.environ, 'PATH': team_launch.worker_path()})
    if proc.returncode or b'[hc] output cut:' in proc.stderr or fleet_routes.verified_route(observer, mid) != route:
        raise ValueError('Remote read did not complete on the pinned machine')
    result = json.loads(zlib.decompress(proc.stdout))
    if (result['machine'], result['workspace'], result['project']) != (mid, ws['id'], pid):
        raise ValueError('Remote workspace changed')
    return result


def _project(project, selection, observer, admin_archive):
    pid = project['id']
    values = load_environment(default_environment())
    with closing(configured_client(values=values)) as client:
        require_binding({'schema': 2, **selection}, client.config)
        cloud = CloudStore(client, pid)
        markers = sorted(_markers(cloud))
        if ('project', pid, None) in markers:
            raise ValueError('Retired project in directory')
        if project['state'] == 'archived':
            if not admin_archive:
                raise ValueError('Include archived projects explicitly with --include-archive')
            token, rows = _archive(project, values)
        else:
            _require_no_pending(cloud)
            inv = cloud.inventory()
            token = inv['token']
            index = {row['id']: row for row in inv['items']}
            rows = list(_read_envelopes(cloud, list(index), index, token).values())
        sources = {'cloud': token}
        envelopes = [dict(project_id=pid, origin='cloud', **row) for row in rows]
        for ws in project['workspaces']:
            result = _workspace(observer, selection, pid, ws, markers)
            if ws['id'] in sources:
                raise ValueError('Repeated workspace')
            sources[ws['id']] = result['token']
            envelopes.extend(dict(project_id=pid, origin=ws['id'], **row) for row in result['rows'])
        if sorted(_markers(cloud)) != markers:
            raise ValueError('Redaction controls advanced during capture')
        blocked = {key for kind, key, scope in markers
                   if kind == 'record' or (kind == 'project_record' and scope == pid)}
        for row in envelopes:
            record = row['record']
            if record['id'] in blocked and not record.get('erased'):
                raise ValueError('Terminally excluded data in source')
        return {'project_id': pid, 'markers': markers, 'sources': sources}, envelopes


def _dominates(tip, copies):
    for prior in copies:
        try:
            accept_change(prior, tip)
        except ValueError:
            return False
    return True


def compare(envelopes):
    groups = {}
    for entry in envelopes:
        pid, rid = entry['project_id'], entry['record']['id']
        envelope = {'record': entry['record'], 'history': entry['history']}
        validate_project_envelope(envelope, pid)
        by_origin = groups.setdefault((pid, rid), {})
        if entry['origin'] in by_origin:
            raise ValueError('Repeated record in a single source')
        by_origin[entry['origin']] = envelope
    totals = Counter(observations=len(envelopes), distinct=len(groups))
    for copies in groups.values():
        versions = {digest(row): row for row in copies.values()}
        totals['deduplicated'] += len(copies) - len(versions)
        if 'cloud' not in copies:
            totals['local_only'] += 1
        if any(row['record'].get('erased') for row in versions.values()):
            totals['erased'] += 1
        elif len(versions) > 1:
            if any(_dominates(row, versions.values()) for row in versions.values()):
                totals['descendant'] += 1
            else:
                totals['divergent'] += 1
    return dict(totals)


def capture(*, include_archive=False):
    require_reconcile_leader()
    started = datetime.now(timezone.utc).isoformat()
    observer = machine()
    local = load_nexus(instance_home())
    selection = {k: local[k] for k in ('instance_id', 'recovery_epoch', 'project_id')}
    with closing(configured_client(default_environment())) as client:
        require_binding({'schema': 2, **selection}, client.config)
        def directory():
            return registry(client, selection['project_id'], 'list')['projects']
        projects = directory()
        # Older directories retain the Nexus tag on retired predecessors. Keep
        # their UUIDs and historical tags, but never select an archived leader.
        if [p['id'] for p in projects if p['is_nexus'] and p['state'] != 'archived'] != [selection['project_id']]:
            raise ValueError('Wrong Nexus identity')
        boundaries, envelopes = [], []
        with ThreadPoolExecutor(2) as pool:
            for boundary, rows in pool.map(lambda p: _project(p, selection, observer, include_archive), projects):
                boundaries.append(boundary)
                envelopes.extend(rows)
        if projects != directory():
            raise ValueError('Portfolio changed during capture')
    return dict(schema=1, binding=selection, projects=projects, boundaries=boundaries, envelopes=envelopes,
                counts=compare(envelopes), capture='legacy_portfolio', include_archive=include_archive,
                started_at=started, primary_core=observer)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--include-archive', action='store_true', help='Use the configured admin reader for archived projects')
    parser.add_argument('--destination', type=Path, required=True, help='New private directory outside synced paths')
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        root = args.destination.absolute()
        watched = [Path(p).expanduser().resolve() for p in os.getenv('MAVEN_SYNC_ROOTS', '').split(os.pathsep) if p]
        if (root != root.resolve() or root.parent.stat().st_uid != os.getuid() or root.parent.stat().st_mode & 0o077
                or any(root.is_relative_to(p) for p in watched)
                or any(p.name.casefold() in ('cloudstorage', 'dropbox', 'onedrive', 'google drive')
                       or (p / '.git').exists() or (p / '.maven/project.json').exists() for p in root.parents)):
            raise ValueError('Require a physical private parent directory')
        root.mkdir(mode=0o700)
        doc = capture(include_archive=args.include_archive)
        save_private(root, 'portfolio.json', doc)
        print(canonical(dict(status='captured', projects=len(doc['projects']),
                             workspaces=sum(len(p['workspaces']) for p in doc['projects']),
                             sha256=digest(doc), counts=doc['counts'])))
    except Exception as exc:
        print(canonical({'status': 'held', 'reason': type(exc).__name__, 'code': getattr(exc, 'code', None),
                         'line': _source_line(exc)}), file=sys.stderr)
        return 1
    return 0


def _source_line(exc):
    frame = exc.__traceback__
    while frame.tb_next:
        frame = frame.tb_next
    return Path(frame.tb_frame.f_code.co_filename).name + ':' + str(frame.tb_lineno)


if __name__ == '__main__':
    raise SystemExit(main())

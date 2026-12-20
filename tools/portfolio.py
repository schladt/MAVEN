"""Nexus portfolio: one cloud identity per project, zero or more physical workspaces."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing, ExitStack
from datetime import datetime, timezone
from pathlib import Path
import re
import subprocess
from uuid import UUID, uuid5

from tools import portfolio_workspace as ws
from tools.memory.boundary import BoundaryError
from tools.memory.client import MemoryClientError
from tools.memory.environment import configured_client
from tools.memory.reconcile_cloud import CloudStore
from tools.nexus import load_nexus
from tools.project import default_environment, instance_home, require_binding
from tools.reconcile_records import record_uuid
from tools.team_policy import require_reconcile_leader
from tools.turn_memory import LocalApplication


_UNAVAILABLE = (BoundaryError, MemoryClientError, OSError, ValueError, subprocess.TimeoutExpired)
# Both dashboards share four concurrent cloud slots. Discovery runs on devices instead.
_CLOUD_PROJECT_LIMIT = 2


def _now():
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def _parallel(items, operation, *, limit=6):
    if not items:
        return
    with ThreadPoolExecutor(max_workers=min(limit, len(items))) as pool:
        running = {pool.submit(operation, item): item for item in items}
        for future in as_completed(running):
            try:
                result = future.result()
            except _UNAVAILABLE as exc:
                result = {'status': 'failed', 'error': getattr(exc, 'code', None) or
                          (str(exc) if isinstance(exc, ValueError) else 'Operation unavailable')}
            yield running[future], result


def _entry(projects, pid):
    project = projects.get(record_uuid(pid))
    if not project:
        raise ValueError('Unknown project in this Nexus')
    return project


def _files(client, selection, project):
    from tools.portfolio_records import records
    pid, mid = project['id'], ws.machine()
    rid = str(uuid5(UUID(pid), 'nexus-working-directory:' + mid))
    existing = records(client, pid, 'records', kind='entity')['items']
    saved = next((r for r in existing if r['id'] == rid), None)
    parent = Path(selection['root']) / 'projects'
    slug = re.sub('[^a-z0-9]+', '-', project['label'].casefold()).strip('-')[:80] or 'project'
    folder = parent / (saved['data']['folder'] if saved else f'{slug}-{pid[:8]}')
    if (folder.parent != parent or not folder.name.endswith('-' + pid[:8]) or
            parent.is_symlink() or folder.is_symlink() or (folder / '.maven').exists()):
        raise ValueError('Unsafe or separately bound working directory')
    parent.mkdir(mode=0o700, exist_ok=True)
    folder.mkdir(mode=0o700, exist_ok=True)
    if not saved:
        records(client, pid, 'save', id=rid, kind='entity', revision=None,
                data={'type': 'working-directory', 'name': project['label'], 'machine_id': mid,
                      'folder': folder.name, 'path': str(folder)})
    return {'path': str(folder), 'machine_id': mid}


def _sync_project(client, selection, project, mode, choices, emit):
    from tools.portfolio_sync import synchronize
    from tools.portfolio_registry import registry
    pid = project['id']
    cloud = CloudStore(client, pid)
    cloud.selection = {'mode': 'nexus' if pid == selection['project_id'] else 'project'}
    rows, stores = {}, {}
    emit({'status': 'inspecting'})
    try:
        observer = ws.machine() if project['workspaces'] else None
    except _UNAVAILABLE:
        observer = None
    with ExitStack() as stack:
        for entry in project['workspaces']:
            wid = entry['id']
            try:
                if observer is None:
                    raise ValueError('Herdr unavailable')
                if entry['machine_id'] == observer:
                    root = Path(entry['path'])
                    if root.resolve() != root or ws.workspace_id(pid, observer, str(root)) != wid:
                        raise ValueError('Workspace path or identity changed')
                    app = stack.enter_context(closing(LocalApplication()))
                    store, (actual, binding) = stack.enter_context(app.reconcile_store(root, project_id=pid))
                    if actual != root:
                        raise ValueError('Workspace root changed')
                    require_binding(binding, client.config)
                else:
                    store = ws.RemoteStore(selection, pid, entry)
                stores[wid] = store
                rows[wid] = {**entry, 'status': 'ready'}
            except _UNAVAILABLE as exc:
                rows[wid] = {**entry, 'status': 'unavailable', 'error': getattr(exc, 'code', 'Check machine, binding and sign-in')}
            emit({'status': 'inspecting', 'workspaces': list(rows.values())})
        if len(stores) != len(rows):
            if choices:
                raise ValueError('Reconnect all workspaces before resolving a conflict')
            # Include missing participants so the merger cannot claim full coverage.
            for entry in project['workspaces']:
                if entry['id'] not in stores:
                    stores[entry['id']] = ws.UnavailableWorkspace()

        def update(event):
            # A progress count is not the reviewed list of conflict versions.
            if isinstance(event.get('conflicts'), int):
                event['conflict_count'] = event.pop('conflicts')
            emit(event)
        result = synchronize(cloud, stores, mode=mode, choices=choices, progress=update)
    for report in result.get('workspaces', []):
        wid = report['id']
        previous = rows[wid]
        rows[wid] = {**previous, **report}
        if previous['status'] == 'unavailable':
            rows[wid].update(status='unavailable', error=previous['error'])
    for wid, row in rows.items():
        ok = row['status'] == 'synced'
        if ok:
            row['last_sync'] = _now()
            if mode == 'reconcile':
                row['last_reconcile'] = row['last_sync']
        try:
            registry(client, selection['project_id'], 'report', project_id=pid, workspace_id=wid,
                     last_sync=row.get('last_sync'), last_reconcile=row.get('last_reconcile'),
                     status=row['status'], pending=row.get('pending'))
        except _UNAVAILABLE:
            row['error'] = 'Could not publish workspace status'
            result['status'] = 'partial'
    if any(w['status'] != 'synced' for w in rows.values()) and result['status'] in ('synced', 'cloud_current', 'cloud_only'):
        result['status'] = 'partial'
    return {**result, 'workspaces': list(rows.values())}


def _migrate(client, selection, projects, machines, progress):
    from tools.portfolio_registry import registry
    nexus_id = selection['project_id']
    results = []
    for machine, scan in _parallel(machines, lambda m: ws.invoke(selection, m['id'], 'discover')):
        mid = machine['id']
        outcome = {'id': mid, 'label': machine['label'], 'status': 'complete', 'workspaces': [],
                   'coverage': 'Registered sessions and enabled Nexus siblings only; attach other roots by path.'}
        if 'found' not in scan:
            outcome.update(status='unavailable', error=scan['error'])
        else:
            for found in scan['found']:
                pid, path = found['project_id'], found['path']
                wid = ws.workspace_id(pid, mid, path)
                try:
                    project = _entry(projects, pid)
                    if not any(w['id'] == wid for w in project['workspaces']):
                        registry(client, nexus_id, 'attach', project_id=pid, workspace_id=wid, machine_id=mid, path=path)
                    status = 'registered'
                except _UNAVAILABLE as exc:
                    status, outcome['status'] = 'unavailable', 'partial'
                    found = {**found, 'error': getattr(exc, 'code', None) or 'Registration not confirmed'}
                outcome['workspaces'].append(dict(found, id=wid, machine_id=mid, status=status))
            if scan['skipped']:
                outcome.update(skipped=scan['skipped'], skip_reasons=scan.get('skip_reasons', {}))
            if scan.get('errors'):
                outcome.update(status='partial', errors=scan['errors'])
        results.append(outcome)
        progress(outcome)
    return {'status': 'complete' if results and all(r['status'] == 'complete' for r in results) else 'partial',
            'projects': results}


def _workspace(selection, spec, pid):
    if not isinstance(spec, dict) or spec.keys() != {'machine_id', 'path', 'adopt'}:
        raise ValueError('Choose a machine, absolute path and create or adopt')
    mid = spec['machine_id']
    if not any(m['id'] == mid and m['online'] for m in ws.machines()):
        raise ValueError('Select an online enrolled machine')
    ws.invoke(selection, mid, 'validate', target=pid, path=spec['path'], adopt=spec['adopt'])


def _attach(client, selection, spec, pid, revision):
    from tools.portfolio_registry import registry
    mid, path = spec['machine_id'], spec['path']
    bound = ws.invoke(selection, mid, 'bind', target=pid, path=path, adopt=spec['adopt'])
    if bound != {'path': path, 'project_id': pid}:
        raise ValueError('Destination did not confirm the requested project')
    wid = ws.workspace_id(pid, mid, path)
    try:
        reply = registry(client, selection['project_id'], 'attach', project_id=pid,
                         workspace_id=wid, machine_id=mid, path=path, revision=revision)
    except _UNAVAILABLE as exc:
        listing = registry(client, selection['project_id'], 'list')['projects']
        current = next((p for p in listing if p['id'] == pid), None)
        if not current or not any(w['id'] == wid and w['machine_id'] == mid and w['path'] == path
                                  for w in current['workspaces']):
            raise ValueError(f'Bound project {pid}; registration unconfirmed. Inspect the same machine and path before retrying.') from exc
        reply = {'project': current}
    try:
        ws.invoke(selection, mid, 'restore', target=pid, path=path, workspace_id=wid)
        report = _sync_project(client, selection, reply['project'], 'sync', None, lambda _: None)
    except _UNAVAILABLE as exc:
        report = {'status': 'partial', 'error': getattr(exc, 'code', 'Workspace activation or sync not confirmed')}
    return {**reply, 'bound': True, 'registered': True, 'sync': report}


def _request(client, selection, body, progress, *, open_client):
    from tools.portfolio_records import records
    from tools.portfolio_registry import registry
    args = dict(body)
    op = args.pop('op')
    nexus_id = selection['project_id']
    directory = registry(client, nexus_id, 'list')['projects']
    projects = {p['id']: p for p in directory}
    if nexus_id not in projects:
        raise ValueError('Configured Nexus is unavailable in this directory')
    pid = args.pop('project_id', None)
    if op == 'list':
        try:
            machines = ws.machines()
        except _UNAVAILABLE:
            machines = []
        return {'projects': directory, 'machines': machines, 'nexus_id': nexus_id}
    if op == 'inventory':
        tasks, errors = [], []
        active = [p for p in directory if p['state'] == 'active']
        try:
            observer = ws.machine() if any(p['workspaces'] for p in active) else None
        except _UNAVAILABLE:
            observer = None
        for p in active:
            p['local'] = p['id'] == nexus_id or any(w['machine_id'] == observer for w in p['workspaces'])
        def inspect(p):
            with open_client() as reader:
                return records(reader, p['id'], 'records', kind=['task', 'brief'])
        for p, result in _parallel(active, inspect, limit=_CLOUD_PROJECT_LIMIT):
            if 'items' not in result:
                errors.append(f"{p['label']}: {result['error']}")
            else:
                for item in result['items']:
                    if item['kind'] == 'brief':
                        p['brief'] = item['data']
                    else:
                        tasks.append(dict(item, project_id=p['id']))
        return {'projects': active, 'tasks': tasks, 'errors': errors, 'nexus_id': nexus_id,
                'brief': projects[nexus_id].get('brief', {})}
    if op == 'migrate':
        if pid is not None:
            raise ValueError('Workspace discovery is portfolio-wide. Attach a known single path explicitly.')
        return _migrate(client, selection, projects, ws.machines(), progress)
    if op in ('sync', 'reconcile'):
        if 'choices' in args:
            if not pid:
                raise ValueError('Choose one project for conflict resolution')
            if not isinstance(args['choices'], list) or any(
                    not isinstance(c, dict) or not c.get('expected_revisions') for c in args['choices']):
                raise ValueError('Include every reviewed version for conflict resolution')
        targets = [_entry(projects, pid)] if pid is not None else [p for p in directory if p['state'] != 'archived']
        def one(p):
            if p['state'] == 'archived':
                raise ValueError('Reopen this project before synchronizing')
            with open_client() as worker:
                result = _sync_project(worker, selection, p, op, args.get('choices'),
                                       lambda event: progress({**event, 'id': p['id'], 'label': p['label']}))
            return result
        outcomes = []
        for p, result in _parallel(targets, one, limit=_CLOUD_PROJECT_LIMIT):
            outcome = {**result, 'id': p['id'], 'label': p['label']}
            progress(outcome)
            outcomes.append(outcome)
        complete = all(r['status'] in ('synced', 'cloud_current', 'cloud_only') for r in outcomes)
        return {'status': 'complete' if complete else 'partial', 'projects': outcomes}
    if op == 'create':
        spec = args.pop('workspace', None)
        if spec is not None:
            _workspace(selection, spec, pid)
        pid = record_uuid(pid)
        created = registry(client, nexus_id, 'create', project_id=pid, label=args['label'],
                           description=args.get('description', ''))
        if spec is None:
            return created
        try:
            return _attach(client, selection, spec, pid, created['project']['revision'])
        except _UNAVAILABLE as exc:
            raise ValueError(f'Cloud project {pid} exists. Check the original workspace before attaching again.') from exc
    project = _entry(projects, pid)
    if op in ('attach', 'detach', 'lifecycle'):
        if pid == nexus_id and op != 'attach':
            raise ValueError('Nexus must remain active and bound')
        if op == 'attach':
            if project['state'] == 'archived':
                raise ValueError('Reopen the project before adding a workspace')
            revision = args.pop('revision', project['revision'])
            if revision != project['revision']:
                raise ValueError('Project changed; refresh before attaching')
            _workspace(selection, args, pid)
            return _attach(client, selection, args, pid, revision)
        if op == 'detach':
            wid = record_uuid(args['workspace_id'])
            target = next((w for w in project['workspaces'] if w['id'] == wid), None)
            # A lost cloud reply can leave a fenced local receipt but no directory entry.
            # Only the original destination can verify and finalize that receipt.
            if target is None:
                target = args
            if (not target.get('machine_id') or not target.get('path') or
                    args.get('machine_id', target['machine_id']) != target['machine_id'] or
                    args.get('path', target['path']) != target['path'] or
                    wid != ws.workspace_id(pid, target['machine_id'], target['path'])):
                raise ValueError('Use the original registered workspace, machine and path')
            return ws.invoke(selection, target['machine_id'], 'detach', target=pid, path=target['path'],
                             workspace_id=wid, revision=args['revision'])
        return registry(client, nexus_id, op, project_id=pid, **args)
    if op == 'context':
        return {'project': project, **records(client, pid, 'records')}
    if op not in {'records', 'save', 'undo', 'move', 'associate', 'files'}:
        raise ValueError('Unknown project operation')
    if op != 'records' and project['state'] == 'archived':
        raise ValueError('Reactivate this project before editing')
    if op == 'move' and _entry(projects, args['destination_id'])['state'] != 'active':
        raise ValueError('Choose an active destination')
    if 'is_nexus' in args:
        raise ValueError('Project identity comes from the configured Nexus binding')
    if op == 'files':
        return _files(client, selection, project)
    return records(client, pid, op, is_nexus=pid == nexus_id, **args)


def run(request, progress=lambda _: None, *, expected_nexus=None):
    require_reconcile_leader()
    if not isinstance(request, dict) or not isinstance(request.get('op'), str):
        raise ValueError('Expected a project operation')
    selection = load_nexus(instance_home())
    if not selection or 'invalid' in selection or (expected_nexus and expected_nexus != selection['project_id']):
        raise ValueError('This installation needs a valid Nexus binding')
    # Independent requests.Session per concurrent project; pin every client to this cohort.
    from contextlib import contextmanager

    @contextmanager
    def open_client():
        with closing(configured_client(default_environment())) as client:
            require_binding({'schema': 2, **{k: selection[k] for k in ('instance_id', 'recovery_epoch')}}, client.config)
            yield client

    with open_client() as client:
        return _request(client, selection, request, progress, open_client=open_client)

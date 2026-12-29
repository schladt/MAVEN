"""Typed portfolio operations shared by the service, native views and project clients."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime
from hashlib import sha256
import json
from pathlib import Path
from uuid import UUID, uuid5, NAMESPACE_URL

from . import clocks

# The unassigned inbox is a namespace, never a project or a grant.
INBOX = 'inbox'
STATES = {'open': 'Not started', 'in_progress': 'In progress', 'blocked': 'Blocked',
          'completed': 'Completed', 'cancelled': 'Dropped'}
CLOSED = {'completed', 'cancelled'}
PROJECT_STATES = {'proposed', 'active', 'paused', 'completed', 'archived'}
KINDS = {'project', 'container', 'task', 'knowledge', 'workspace', 'focus'}


def digest(value):
    return sha256(json.dumps(value, allow_nan=False, ensure_ascii=False, sort_keys=True,
                             separators=(',', ':')).encode()).hexdigest()


def required(value, name):
    if not isinstance(value, str) or not value.strip() or '\x00' in value:
        raise ValueError(f'Supply a nonempty {name}.')
    return value


def uid(value):
    if str(UUID(required(value, 'UUID'))) != value:
        raise ValueError('Use a canonical UUID.')
    return value


def ref(value, project):
    if isinstance(value, str):
        return project, required(value, 'reference')
    if not isinstance(value, dict):
        raise ValueError('Provide an ID or a project_id/id reference.')
    return required(value.get('project_id'), 'project_id'), required(value.get('id'), 'id')


def _refs(data, project, field):
    refs = data.get(field, [])
    if not isinstance(refs, list):
        raise ValueError(f'{field} must be a list.')
    return [ref(item, project) for item in refs]


def _destination(address, lookup):
    """A move preserves references to the original address, including on remote peers."""
    visited = set()
    while address not in visited:
        data = lookup(address)
        if not data or not data.get('moved_to'):
            return address, data
        visited.add(address)
        address = data['moved_to'], address[1]
    return address, None


def _record(store, kind, address):
    p, key = address
    row = store.get(p, kind, key)
    return row['data'] if row else None


def _check_graph(store, project, kind, key, data, field):
    def edges(p, node):
        if field == 'parent':
            return [ref(node['parent'], p)] if node.get('parent') else []
        return _refs(node, p, field)

    seen = set()
    todo = edges(project, data)
    while todo:
        (p, k), item = _destination(todo.pop(), lambda a: _record(store, kind, a))
        if (p, k) == (project, key):
            raise ValueError(f'Circular {field} reference. Remove the link and retry.')
        if (p, k) in seen:
            continue
        seen.add((p, k))
        if not item:
            raise ValueError(f'Resolve the missing or circular {field} reference first.')
        todo.extend(edges(p, item))


def _task(store, project, key, data, old, owner):
    data.setdefault('state', 'open')
    data.setdefault('priority', 3)
    data.setdefault('owner', 'owner')
    if data['state'] not in STATES or type(data['priority']) is not int or not 1 <= data['priority'] <= 4:
        raise ValueError('Choose a valid task state and P1 through P4.')
    if type(data.get('rank', 0)) is not int:
        raise ValueError('Use an integer rank.')
    for field in ('due', 'start', 'follow_up'):
        if value := data.get(field):
            if not isinstance(value, str):
                raise ValueError('Use an ISO date or a timestamp with a UTC offset.')
            if len(value) == 10:
                date.fromisoformat(value)
            elif datetime.fromisoformat(value).tzinfo is None:
                raise ValueError('Include a timezone offset for timed commitments.')
    for field in ('parent', 'blocked_by'):
        _check_graph(store, project, 'task', key, data, field)
    if not owner and any(old.get(k) != data.get(k) for k in ('requires_signoff', 'criteria')):
        raise ValueError('Only the owner can change acceptance requirements.')
    for field in ('criteria', 'checklist'):
        rows = data.get(field, [])
        if not isinstance(rows, list) or any(not isinstance(r, dict) or not r.get('title') or
                                             type(r.get('done', False)) is not bool for r in rows):
            raise ValueError(f'Provide {field} items with a title and Boolean done flag.')
    if data['state'] == 'completed' and old.get('state') != 'completed':
        if data.get('requires_signoff') and not owner:
            raise ValueError('Delivered, not accepted. Request owner sign-off.')
        if any(not c.get('done') for c in data.get('criteria', []) if c.get('required', True)):
            raise ValueError('Finish the required acceptance criteria before completing.')
        if any(_destination(dep, lambda a: _record(store, 'task', a))[1]['state'] != 'completed'
               for dep in _refs(data, project, 'blocked_by')):
            raise ValueError('Complete or explicitly remove unmet prerequisites first.')


def workspace_bindings(store, project_id=None):
    """Display saved bindings without probing the filesystem or granting workspace access."""
    from .version_fleet import machine_names
    names = machine_names(store)
    return [{'project_id': row['project_id'], 'device_id': data['device_id'], 'path': data['path'],
             'local': data['device_id'] == store.device_id,
             'machine_name': names.get(data['device_id'], 'Device ' + data['device_id'][:8])}
            for row in store.iter_list(project_id, 'workspace')
            if not (data := row['data']).get('detached') and data.get('path') and data.get('device_id')]


def _binding(store, project, data):
    if data.get('device_id') != store.device_id:
        raise ValueError('Review this binding on the exact destination device.')
    path = Path(required(data.get('path'), 'absolute directory'))
    if not path.is_absolute() or path == path.parent or path.resolve(strict=True) != path or not path.is_dir():
        raise ValueError('Choose a real, canonical, non-root directory.')
    if path.is_relative_to(store.root.resolve()) or store.root.resolve().is_relative_to(path):
        raise ValueError('Keep the private profile outside project directories.')
    return {'project_id': project, 'device_id': store.device_id, 'path': str(path),
            'inode': path.stat().st_ino}


def _validate(store, p, kind, key, data, old, owner):
    if kind in ('project', 'container', 'task', 'knowledge'):
        required(data.get('title'), 'title')
    if kind == 'project':
        if p != key:
            raise ValueError('The project record must match its UUID.')
        uid(p)
        data.setdefault('state', 'active')
        if data['state'] not in PROJECT_STATES:
            raise ValueError('Choose a valid project lifecycle state.')
        if data.get('container') and not store.get(INBOX, 'container', data['container']):
            raise ValueError('Select an existing container.')
        if data['state'] in ('archived', 'completed') and old.get('state') != data['state']:
            active = sorted(t['revision'] for t in store.list(p, 'task')
                            if t['data']['state'] not in CLOSED and not t['data'].get('moved_to'))
            if active and data.get('reviewed_open') != active:
                raise ValueError('Review open commitments and provide their exact revisions in reviewed_open.')
    elif kind == 'container':
        _check_graph(store, INBOX, 'container', key, data, 'parent')
    elif kind == 'task':
        _task(store, p, key, data, old, owner)
    elif kind == 'knowledge':
        required(data.get('body'), 'knowledge body')
        data.setdefault('status', 'proposed')
        if data['status'] not in ('proposed', 'accepted', 'superseded', 'historical'):
            raise ValueError('Choose a valid knowledge status.')
        if not owner and data['status'] != 'proposed':
            raise ValueError('Only the owner can accept or retire a knowledge item.')
    elif kind == 'focus':
        target = ref(data['task'], p)
        if not store.get(target[0], 'task', target[1]):
            raise ValueError('Select an existing task to pin.')


def _save(store, kind, args, owner):
    request_id = required(args.get('request_id'), 'request_id')
    key = required(args.get('id', str(uuid5(NAMESPACE_URL, 'maven:' + request_id))), 'record ID')
    p = args.get('project_id', INBOX)
    if kind == 'project':
        p = key = args.get('project_id', key)
    elif kind == 'container':
        p = INBOX
    if kind not in ('project', 'container') and p != INBOX and not store.get(p, 'project', p):
        raise ValueError('Open or create the project first.')
    if not isinstance(args.get('data'), dict):
        raise ValueError('Supply a data object with the changed fields.')
    if kind == 'project' and args['data'].keys() & {'is_nexus', 'legacy_is_nexus', '_legacy'}:
        raise ValueError('Project edits cannot assign Nexus authority or import provenance.')
    current = store.get(p, kind, key)
    expected = args.get('expected')
    if expected != (current and current['revision']):
        raise ValueError('Stale revision. Read the current record and compare the changes.')
    old = current['data'] if current else {}
    if old.get('moved_to') or 'moved_to' in args['data']:
        raise ValueError('Use task.move or follow the existing relocation.')
    data = {**old, **args['data']}
    if kind == 'workspace':
        if not owner or p == INBOX:
            raise ValueError('Select the real project and review the workspace locally.')
        stamp = _binding(store, p, data)
        if args.get('preview') != digest(stamp) or (current and not stamp.items() <= old.items()):
            raise ValueError('The directory changed. Review workspace.preview on this device.')
        if not data.get('detached'):
            for other in store.list(kind='workspace'):
                d = other['data']
                if ((other['project_id'], other['id']) != (p, key) and not d.get('detached')
                        and d.get('device_id') == store.device_id and d.get('path') == stamp['path']):
                    raise ValueError('Detach the existing workspace binding first.')
        data = {**stamp, 'detached': bool(data.get('detached'))}
    _validate(store, p, kind, key, data, old, owner)
    return store.put(p, kind, key, data, expected=expected, request_id=request_id)


def _move(store, args):
    source, key = args['project_id'], args['id']
    target = args['destination']
    if source == target:
        raise ValueError('Choose a different destination.')
    item = store.get(source, 'task', key)
    if not item or item['revision'] != args['expected'] or item['data'].get('moved_to'):
        raise ValueError('Reload the original task before moving.')
    data = dict(item['data'])
    if data.get('parent'):
        data['parent'] = dict(zip(('project_id', 'id'), ref(data['parent'], source)))
    data['blocked_by'] = [{'project_id': p, 'id': k} for p, k in _refs(data, source, 'blocked_by')]
    data['origin'] = {'project_id': source, 'id': key, 'revision': item['revision']}
    data['_scope'] = {**data.get('_scope', {}), 'projects': sorted({source, *data.get('_scope', {}).get('projects', [])})}
    dest = _save(store, 'task', dict(project_id=target, id=key, data=data, request_id=args['request_id'] + ':destination'), True)
    store.put(source, 'task', key, {**item['data'], 'moved_to': target}, expected=item['revision'], request_id=args['request_id'])
    return dest


def _with_times(store, rows):
    """One projection query for the visible revisions. Never mutate stored history."""
    if not rows:
        return rows
    by_revision = {r['revision']: r for r in rows}
    for stamp in store.db.execute('''WITH roots AS (
            SELECT doc, min(saved_by_us) AS seen FROM hm_revisions INDEXED BY hm_observed
            WHERE saved_by_us IS NOT NULL AND json_array_length(body,'$.parents')=0
              AND json_type(body,'$.data.origin') IS NULL GROUP BY doc HAVING count(*)=1)
            SELECT revision,author_created_at_us,author_updated_at_us,created_at_us,saved_by_us,seen,
                   imported_at_us,import_basis,event_at_us
            FROM hm_revisions LEFT JOIN roots USING(doc)
            WHERE revision IN (SELECT value FROM json_each(?))''', (json.dumps(list(by_revision)),)):
        row = by_revision[stamp['revision']]
        data = row['data']
        row.update(created_at=clocks.iso(stamp['author_created_at_us']), updated_at=clocks.iso(stamp['author_updated_at_us']),
                   recorded_at=clocks.iso(stamp['created_at_us']))
        if not row['created_at'] and stamp['seen']:
            row['created_by_time'] = clocks.iso(stamp['seen'])
        if not row['updated_at'] and stamp['saved_by_us']:
            row['saved_by'] = clocks.iso(stamp['saved_by_us'])
        if row['kind'] in clocks.EVENT_FIELDS:
            row.pop('authored', None)
        if stamp['event_at_us'] is not None:
            row.update(clocks.event_fields(row['kind'], stamp['event_at_us']))
        if stamp['imported_at_us'] is not None:
            row.update(imported_at=clocks.iso(stamp['imported_at_us']), import_basis=stamp['import_basis'])
        if row['kind'] in ('task', 'knowledge'):
            _legacy_dates(row, data)
    return rows


def _legacy_dates(row, data):
    # Projection only. Do not turn a calendar day into midnight or carry a
    # source write forward as a later revision's modification time.
    day = data.get('added_on')
    if isinstance(day, str) and len(day) == 10:
        try:
            day = date.fromisoformat(day).isoformat()
        except ValueError:
            pass
        else:
            basis = data.get('added_on_basis')
            row['imported_on' if basis == 'Import date; original creation date unknown.' else 'added_on'] = day
    provenance = data.get('legacy_provenance')
    written = provenance.get('written_at') if isinstance(provenance, dict) else None
    if clocks.micros(written) is not None:
        row['legacy_written_at'] = written
    history = data.get('legacy_history')
    if isinstance(history, list) and history:
        times = [(us, item['written_at']) for item in history if isinstance(item, dict)
                 and (us := clocks.micros(item.get('written_at'))) is not None]
        if times:
            row['legacy_first_write'] = min(times)[1]
            row.setdefault('legacy_written_at', max(times)[1])


def task_view(store, project=None):
    rows = store.list(kind='task')
    index = {(r['project_id'], r['id']): r['data'] for r in rows}
    dependents = defaultdict(list)
    children = defaultdict(Counter)
    visible = []
    for row in rows:
        p, key, data = row['project_id'], row['id'], row['data']
        if data.get('moved_to'):
            continue
        if data.get('parent'):
            parent, _ = _destination(ref(data['parent'], p), index.get)
            children[parent][data['state']] += 1
        unmet = []
        for dep in _refs(data, p, 'blocked_by'):
            dep, prerequisite = _destination(dep, index.get)
            if not prerequisite or prerequisite.get('state') != 'completed':
                unmet.append(dep)
                if data['state'] not in CLOSED:
                    dependents[dep].append((p, key))
        if project is None or p == project:
            state = 'blocked' if unmet and data['state'] not in CLOSED else data['state']
            visible.append({**row, 'state': state, 'label': STATES[state], 'unmet': unmet})
    for row in visible:
        address = row['project_id'], row['id']
        counts = children[address]
        row['unlocks'] = dependents[address]
        row['progress'] = {'completed': counts['completed'], 'total': counts.total(), 'dropped': counts['cancelled']}
    _with_times(store, visible)
    return sorted(visible, key=lambda r: (r['state'] in CLOSED, r['data'].get('priority', 3),
                                          r['data'].get('rank', 0), r['data'].get('due') or '~', r['id']))


def _prior(store, p, kind, key, revision):
    for item in store.history(p, kind, key):
        if item['revision'] == revision:
            return item
    raise ValueError('Historical revision unavailable. Check retained history.')


def _undo(store, args, owner):
    p, kind, key = args['project_id'], args['kind'], args['id']
    if kind not in ('task', 'project', 'knowledge'):
        raise ValueError('Use the dedicated recovery or provider workflow for this record.')
    before = _prior(store, p, kind, key, args['before'])
    after = _prior(store, p, kind, key, args['after'])
    if before['revision'] not in after['parents']:
        raise ValueError('Choose adjacent revisions from this record history.')
    current = store.get(p, kind, key)
    a, b, data = before['data'], after['data'], dict(current['data'])
    missing = object()
    fields, held = [], []
    for field in sorted(a.keys() | b.keys()):
        if a.get(field, missing) == b.get(field, missing):
            continue
        if field in ('_scope', 'moved_to', 'origin') or data.get(field, missing) != b.get(field, missing):
            held.append(field)
        else:
            fields.append(field)
            if field in a:
                data[field] = a[field]
            else:
                data.pop(field, None)
    view = {'project_id': p, 'kind': kind, 'id': key, 'before': args['before'], 'after': args['after'],
            'expected': current['revision'], 'restore': fields, 'held': held, 'result': data}
    token = digest(view)
    if 'preview' not in args:
        return {**view, 'preview': token}
    if not owner or token != args['preview'] or not fields:
        raise ValueError('Review the current undo preview. No change was applied.')
    _validate(store, p, kind, key, data, current['data'], owner)
    restored = store.put(p, kind, key, data, expected=current['revision'], request_id=args['request_id'])
    return {'record': restored, 'held': held}


def handle(store, op, args, *, owner=False):
    kind, _, action = op.partition('.')
    p = args.get('project_id')
    if op == 'workspace.preview':
        stamp = _binding(store, uid(p), args['data'])
        return {'binding': stamp, 'preview': digest(stamp)}
    if op == 'activity.undo':
        return _undo(store, args, owner)
    if op == 'task.move' and owner:
        return _move(store, args)
    if op == 'task.list':
        items = task_view(store, p)
        return {'items': items, 'counts': dict(Counter(i['state'] for i in items))}
    if op == 'knowledge.search':
        limit = args.get('limit', 50)
        if type(limit) is not int or not 1 <= limit <= 250:
            raise ValueError('Choose a search limit from 1 to 250.')
        kinds = ['knowledge'] if args.get('kind') == 'knowledge' else None
        rows = list(store.iter_search(required(args.get('query'), 'query'), project_id=p, kinds=kinds, limit=limit))
        _with_times(store, [r for r in rows if r['kind'] == 'knowledge'])
        return {'items': rows}
    if kind in KINDS:
        if action == 'save':
            return _save(store, kind, args, owner)
        if action == 'list':
            rows = store.list(p, kind)
            return {'items': _with_times(store, rows) if kind == 'knowledge' else rows}
        if action == 'get':
            record = store.get(p or INBOX, kind, args['id'])
            if record and kind in ('task', 'knowledge'):
                _with_times(store, [record])
            return {'record': record}
        if action == 'history':
            return {'items': _with_times(store, store.history(p or INBOX, kind, args['id']))}
    raise ValueError('Select a supported portfolio operation and check its authority.')

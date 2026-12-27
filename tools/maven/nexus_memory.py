"""Portfolio reads for the verified local Nexus MCP, never a wire-selectable role."""
from contextlib import closing, contextmanager
from itertools import islice

from . import continuity, peer_revision, portfolio, recovery, service
from .nexus_scope import verified_nexus
from .store import Store


EVIDENCE = ('project', 'task', 'knowledge', 'decision', 'note', 'instruction', 'focus',
            'inventory.asset', 'inventory.location', 'memory_item', 'turn')


def _visible(store, row):
    return (not row['data'].get('moved_to') and continuity._is_model_permitted(
        store, row['project_id'], row['kind'], row['id'], row['data']))


def authorized(store, project, device):
    return (verified_nexus(store, project, device) and not recovery.held(store)
            and store.permitted(project, 'project', project, destination='model'))


@contextmanager
def snapshot(root, project, status, *, probe=False):
    # The stdio process owns the physical cwd. Never accept an asserted path or
    # Nexus flag over IPC. Check the same snapshot used for the returned rows.
    if not probe:
        service.request(root, 'system.status', {}, instance=status['instance'])
    with closing(Store(root)) as store, store.transaction(write=False):
        if not authorized(store, project, status['device_id']):
            if not probe:
                raise ValueError('Nexus access changed. Reconnect in the enrolled Nexus workspace.')
            yield None
            return
        yield store


def projects(store):
    return {r['project_id']: {'project_id': r['project_id'], 'title': r['data']['title'],
                              'state': r['data']['state']}
            for r in store.list(kind='project') if r['id'] == r['project_id'] and _visible(store, r)}


def require_project(store, project_id):
    row = store.get(portfolio.uid(project_id), 'project', project_id)
    if not row or not _visible(store, row):
        raise ValueError('Project unavailable to Nexus. Check the UUID and local sharing policy.')
    return project_id


def _page(store, rows, limit, offset):
    if not 1 <= limit <= 250 or offset < 0:
        raise ValueError('Use a limit of 1 to 250 and a nonnegative offset.')
    # Filter before pagination: withdrawn records must not displace eligible hits.
    visible = (row for row in rows if _visible(store, row))
    items = list(islice(visible, offset, offset + limit))
    more = len(items) == limit and next(visible, None) is not None
    return {'items': items, 'next_offset': offset + limit if more else None}


def search(store, query, project_id, limit, offset):
    if project_id is not None:
        require_project(store, project_id)
    rows = store.iter_search(portfolio.required(query, 'query'), project_id, kinds=EVIDENCE)
    if project_id is None:
        directory = projects(store)
        rows = (row for row in rows if row['project_id'] in directory)
    return _page(store, rows, limit, offset)


def records(store, project_id, kind, record_id, history, limit, offset):
    require_project(store, project_id)
    if kind not in EVIDENCE:
        raise ValueError('Select a project evidence kind: ' + ', '.join(EVIDENCE))
    if record_id is None:
        if history:
            raise ValueError('Select an exact record ID for revision history.')
        rows = store.iter_list(project_id, kind)
    else:
        current = store.get(project_id, kind, record_id)
        if not current or not _visible(store, current):
            rows = ()
        elif history:
            rows = (peer_revision.public(row) for row in store.history(project_id, kind, record_id))
        else:
            rows = (current,)
    return _page(store, rows, limit, offset)


def secret_inventory(store, entries):
    # Do not return provider references, vault/item paths, envelopes, or local keys.
    fields = ('project_id', 'secret_id', 'mode', 'access_mode', 'scope', 'version', 'authorized_consumers',
              'requires_approval', 'revoked', 'rotation_required', 'updated_at')
    return {'items': [{key: entry[key] for key in fields if key in entry} for entry in entries
                      if store.permitted(entry['project_id'], 'secret_entry', entry['secret_id'], destination='model')]}

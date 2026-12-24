"""Disposable Fleet workspaces backed by native portfolio records."""
from contextlib import closing
from uuid import uuid4

from tools.maven import portfolio
from tools.maven.store import Store


def uid():
    return str(uuid4())


def bind(home, root, project, label='Test'):
    with closing(Store(home)) as store:
        store.put(project, 'project', project, dict(title=label, state='active'), expected=None, request_id=uid())
        data = portfolio._binding(store, project, dict(device_id=store.device_id, path=str(root)))
        return store.put(project, 'workspace', 'local', dict(data, detached=False),
                         expected=None, request_id=uid())['revision']


def task(home, project, key, **fields):
    with closing(Store(home)) as store, store.transaction(write=True):
        row = store.get(project, 'task', key)
        if fields:
            portfolio.handle(store, 'task.save', dict(project_id=project, id=key, request_id=uid(),
                                                      expected=row and row['revision'], data=fields))
            row = store.get(project, 'task', key)
        return row


def register(home, machine, project, session, root, binding, terminal='t1', pid=101, created_ms=123):
    from tools import address_local
    proof = dict(cwd=str(root), terminal=terminal, created_ms=created_ms, pid=pid, start='start',
                 binding=binding, profile='default', executable='/fixture/omp')
    address_local.register_leader(home, machine, project, session, proof=proof)
    return proof

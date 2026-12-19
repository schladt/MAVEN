"""Signed Nexus portfolio registry client facade.

All registry reads and writes go through the signed IAM cloud service
authenticated via the designated Nexus project (immutable 'maven-home' tag).
Dependency imports stay lazy to avoid public tools import cycles.
"""
from __future__ import annotations

from typing import Any

_OP_SPECS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    'list': (frozenset(), frozenset()),
    'create': (frozenset({'project_id', 'label'}), frozenset({'description'})),
    'lifecycle': (frozenset({'project_id', 'state', 'revision'}), frozenset()),
    'attach': (frozenset({'project_id', 'workspace_id', 'machine_id', 'path'}), frozenset({'revision'})),
    'detach': (frozenset({'project_id', 'workspace_id', 'revision'}), frozenset()),
    'report': (
        frozenset({'project_id', 'workspace_id'}),
        frozenset({'last_sync', 'last_reconcile', 'status', 'pending'}),
    ),
}


def _check_args(op: str, kwargs: dict[str, Any]) -> None:
    from tools.memory.client import MemoryClientError
    if not isinstance(op, str) or op not in _OP_SPECS:
        raise MemoryClientError('invalid_request', detail='unknown portfolio registry operation')
    required, optional = _OP_SPECS[op]
    missing = required - kwargs.keys()
    extra = kwargs.keys() - required - optional
    if missing or extra:
        parts = []
        if missing:
            parts.append('requires ' + ', '.join(sorted(missing)))
        if extra:
            parts.append('does not accept ' + ', '.join(sorted(extra)))
        raise MemoryClientError('invalid_request', detail='; '.join(parts))


def registry(client: Any, nexus_id: str, op: str, **kwargs: Any) -> dict[str, Any]:
    """Execute one durable portfolio registry operation through Nexus.

    Operations:
    - 'list': returns {'projects': [{id, label, description, state, revision, is_nexus, workspaces}]}
      including existing legacy projects even before registration.
    - 'create'(project_id, label, description=''): atomically creates a cloud-only project entity.
    - 'lifecycle'(project_id, state, revision): transitions active/paused/archived with revision fence.
    - 'attach'(project_id, workspace_id, machine_id, path, revision=None): binds a unique
      machine/path workspace; explicit reattach of a previously detached workspace on the
      exact same project/machine/path requires the current project revision fence.
    - 'detach'(project_id, workspace_id, revision): detaches a workspace with revision fence.
    - 'report'(project_id, workspace_id, last_sync?, last_reconcile?, status?, pending?):
      records workspace sync/reconcile status telemetry.
    """
    from tools.memory.client import MemoryClientError
    from tools.memory.reconcile_cloud import portfolio as call_portfolio

    _check_args(op, kwargs)
    if op == 'list':
        projects: list[dict[str, Any]] = []
        seen: set[str] = set()
        cursor: str | None = None
        token: str | None = None
        while True:
            page_args: dict[str, Any] = {}
            if cursor is not None:
                page_args['after_id'] = cursor
                page_args['expected_list_token'] = token
            page = call_portfolio(client, nexus_id, 'list', **page_args)
            if token is None:
                token = page['list_token']
            elif page['list_token'] != token:
                raise MemoryClientError('snapshot_incomplete')
            batch = page['projects']
            for project in batch:
                pid = project['id']
                if pid in seen or (cursor is not None and pid <= cursor):
                    raise MemoryClientError('snapshot_incomplete')
                seen.add(pid)
            projects.extend(batch)
            next_after = page['next_after_id']
            if next_after is None:
                return {'projects': projects}
            if not batch or (cursor is not None and next_after <= cursor):
                raise MemoryClientError('snapshot_incomplete')
            cursor = next_after

    payload = dict(kwargs)
    if op == 'create' and payload.get('description') is None:
        payload['description'] = ''
    if op == 'attach' and payload.get('revision') is None:
        payload.pop('revision', None)
    result = call_portfolio(client, nexus_id, op, **payload)
    return {'project': result['project']}

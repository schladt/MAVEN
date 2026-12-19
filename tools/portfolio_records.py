"""Portfolio cloud record operations over CloudStore.

Supports reading all record kinds (including preserved v1 records), guarded
creates/updates, history-preserving undo, cross-project task moves, canonical
comms-pointer associations with deduplication against existing pointers and
pending handoffs, and idempotent retries.

Callers are responsible for verifying the designated Nexus and project
membership/state before invoking ``records``.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime
import re
from typing import Any
from uuid import UUID, uuid4, uuid5

OPS = frozenset({'records', 'save', 'undo', 'move', 'associate'})
_SHA256 = re.compile(r'[0-9a-f]{64}\Z')
_DATE_ONLY = re.compile(r'\d{4}-\d{2}-\d{2}\Z')
_UNDO_TAG = re.compile(r'\[restored:([0-9a-f]{64})\]')
_TASK_ACTION_UNDO_TAG = re.compile(
    r'MAVEN//NEXUS task undo \[request_id:[0-9a-f-]{36}\] '
    r'\[base:[0-9a-f]{64}\] \[result:([0-9a-f]{64})\]'
)
_REQUEST_TAG = re.compile(r'\[request_id:([0-9a-f-]{36})\]')
_TEAM_LIFECYCLE_FIELDS = ('team_assignment', 'team_close')
_HANDOFF_UNSUPPORTED = frozenset({'unsupported_operation', 'client_incompatible'})

_OP_ALLOWED_KWARGS = {
    'records': frozenset({'kind', 'include_history', 'ids'}),
    'save': frozenset({'id', 'kind', 'data', 'revision', 'reason', 'request_id'}),
    'undo': frozenset({'id', 'revision', 'reason', 'request_id'}),
    'move': frozenset({'id', 'revision', 'destination_id', 'reason', 'request_id'}),
    'associate': frozenset({
        'source', 'id', 'thread_id', 'date', 'name', 'channel',
        'participants', 'why', 'related', 'conversation', 'until',
        'reason', 'request_id',
    }),
}


def _reconcile_records():
    import tools.reconcile_records as mod
    return mod


def _cloud_store(client, project_id: str):
    from tools.memory.reconcile_cloud import CloudStore
    return CloudStore(client, project_id)


def _client_error(code: str, *, detail: str | None = None):
    from tools.memory.client import MemoryClientError
    return MemoryClientError(code, detail=detail)


def _is_client_error(exc: BaseException) -> bool:
    from tools.memory.client import MemoryClientError
    return isinstance(exc, MemoryClientError)


def _reject_secrets(value: Any) -> None:
    from tools.memory.validation import MemoryError as ValidationError, reject_secrets
    try:
        reject_secrets(value)
    except ValidationError as exc:
        raise ValueError(exc.metadata.get('detail') or 'credential material is not ordinary project memory') from None


def _require_uuid(value: Any, name: str) -> str:
    rr = _reconcile_records()
    try:
        return rr.record_uuid(value)
    except ValueError:
        raise ValueError(f'{name} must be a canonical lowercase UUID') from None


def _require_revision(value: Any, name: str = 'revision') -> str:
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise ValueError(f'{name} must be a 64-character lowercase hex digest')
    return value


def _validate_single_line(value: Any, maximum: int, name: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or '\x00' in value:
        raise ValueError(f'{name} must be nonempty text of at most {maximum} characters')
    if not value.isprintable():
        raise ValueError(f'{name} must be single-line printable text')
    return value


def _validate_comms_date(value: Any, name: str) -> str:
    if isinstance(value, str) and len(value) <= 40:
        try:
            if _DATE_ONLY.fullmatch(value):
                date.fromisoformat(value)
                return value
            if 'T' in value and datetime.fromisoformat(value).utcoffset() is not None:
                return value
        except ValueError:
            pass
    raise ValueError(f'{name} must be a calendar date (YYYY-MM-DD) or ISO-8601 timestamp with UTC offset')


def _validate_reason(reason: Any, *, default: str, suffix: str = '', request_id: str | None = None) -> str:
    if reason is None:
        base = default
    else:
        if not isinstance(reason, str) or not reason.strip() or '\x00' in reason:
            raise ValueError('reason must be nonempty text')
        base = reason
    parts = [base]
    if suffix:
        parts.append(suffix)
    if request_id is not None and f'[request_id:{request_id}]' not in base:
        parts.append(f'[request_id:{request_id}]')
    combined = ' '.join(parts)
    if len(combined) > 512:
        raise ValueError('reason exceeds 512 characters')
    return combined


def _reason_request_id(reason: str) -> str | None:
    match = _REQUEST_TAG.search(reason)
    return match.group(1) if match else None


def _content_digest(record: dict[str, Any]) -> str:
    rr = _reconcile_records()
    return rr.digest({'kind': record['kind'], 'data': record['data']})


def comms_pointer_id(project_id: str, source: str, item_id: str, thread_id: str | None = None) -> str:
    """Return the canonical destination-scoped UUIDv5 for a comms-pointer matching tools.memory.handoff."""
    from tools.memory.handoff import create_id

    pid = _require_uuid(project_id, 'project_id')
    _validate_single_line(source, 320, 'source')
    _validate_single_line(item_id, 512, 'id')
    if thread_id not in (None, ''):
        _validate_single_line(thread_id, 512, 'thread_id')
    return create_id(pid, None, 0, 'entity', {'source': source, 'id': item_id, 'thread_id': thread_id})


def moved_task_id(destination_id: str, source_project_id: str, source_task_id: str) -> str:
    """Return the deterministic destination-scoped UUIDv5 for a cross-project task move."""
    rr = _reconcile_records()
    dst = _require_uuid(destination_id, 'destination_id')
    src = _require_uuid(source_project_id, 'project_id')
    tid = _require_uuid(source_task_id, 'id')
    return str(uuid5(UUID(dst), rr.canonical(['portfolio-move', src, tid])))


def _format_record(
    envelope: dict[str, Any],
    *,
    include_history: bool = False,
    project_id: str | None = None,
) -> dict[str, Any]:
    rr = _reconcile_records()
    rec = envelope['record']
    item: dict[str, Any] = {
        'id': rec['id'],
        'kind': rec['kind'],
        'data': deepcopy(rec['data']),
        'revision': rr.digest(envelope),
        'written_at': rec['written_at'],
    }
    if project_id is not None:
        item['project_id'] = project_id
    if include_history:
        item['history'] = deepcopy(envelope['history'])
    return item


def _index_inventory(inv: dict[str, Any]) -> dict[str, dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for entry in inv['items']:
        rid = entry['id']
        if rid in by_id:
            raise _client_error('snapshot_incomplete')
        by_id[rid] = entry
    return by_id


def _read_envelopes(
    store,
    ids: list[str],
    inv_by_id: dict[str, dict[str, Any]],
    token: str,
) -> dict[str, dict[str, Any]]:
    """Read pinned envelopes in MAX_BATCH chunks and verify exact digest/kind parity."""
    rr = _reconcile_records()
    result: dict[str, dict[str, Any]] = {}
    for start in range(0, len(ids), rr.MAX_BATCH):
        batch = ids[start:start + rr.MAX_BATCH]
        envelopes = store.read(batch, token)
        if len(envelopes) != len(batch):
            raise _client_error('snapshot_incomplete')
        for expected_id, envelope in zip(batch, envelopes):
            rec = envelope['record']
            if rec['id'] != expected_id:
                raise _client_error('snapshot_incomplete')
            inv_item = inv_by_id.get(expected_id)
            if inv_item is None or rr.digest(envelope) != inv_item['digest']:
                raise _client_error('snapshot_incomplete')
            is_erased = bool(rec.get('erased'))
            if is_erased != (inv_item.get('kind') == 'erased'):
                raise _client_error('snapshot_incomplete')
            if not is_erased and rec['kind'] != inv_item['kind']:
                raise _client_error('snapshot_incomplete')
            result[expected_id] = envelope
    return result


def _pending_handoffs(store) -> list[dict[str, Any]]:
    """Read all pending/claimed handoffs, tolerating older services without handoff support."""
    rr = _reconcile_records()
    items: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        args = {'after_id': cursor} if cursor is not None else {}
        try:
            page = store.handoff('pending', **args)
        except Exception as exc:
            if _is_client_error(exc) and exc.code in _HANDOFF_UNSUPPORTED and cursor is None:
                return []
            raise
        batch = page.get('items') if isinstance(page, dict) else None
        if not isinstance(batch, list) or 'next_after_id' not in page:
            raise _client_error('snapshot_incomplete')
        for item in batch:
            key = rr.record_uuid(item.get('id') if isinstance(item, dict) else None)
            if cursor is not None and key <= cursor:
                raise _client_error('snapshot_incomplete')
            cursor = key
            items.append(item)
        next_cursor = page['next_after_id']
        if next_cursor is None:
            return items
        if not batch or next_cursor != cursor:
            raise _client_error('snapshot_incomplete')


def _dedup_list(values: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in values:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _normalize_record_data(kind: str, data: dict[str, Any]) -> dict[str, Any]:
    """Deep-copy data and deduplicate repeated structured references without altering unrelated fields."""
    rr = _reconcile_records()
    cleaned = deepcopy(data)
    if kind == 'task' and isinstance(cleaned.get('sources'), list):
        sources = cleaned['sources']
        if all(
            isinstance(item, dict)
            and isinstance(item.get('source'), str)
            and isinstance(item.get('id'), str)
            for item in sources
        ):
            seen: dict[tuple[str, str], str] = {}
            deduped = []
            for item in sources:
                key = (item['source'], item['id'])
                encoded = rr.canonical(item)
                if key in seen:
                    if seen[key] != encoded:
                        raise ValueError('Duplicate task source reference with conflicting details')
                    continue
                seen[key] = encoded
                deduped.append(item)
            cleaned['sources'] = deduped
    elif kind == 'entity' and cleaned.get('type') == 'comms-pointer':
        for field in ('participants', 'related'):
            if isinstance(cleaned.get(field), list) and all(isinstance(x, str) for x in cleaned[field]):
                cleaned[field] = _dedup_list(cleaned[field])
    return cleaned


def _guard_worker_lifecycle_fields(
    previous_record: dict[str, Any] | None,
    new_kind: str,
    new_data: dict[str, Any],
) -> None:
    rr = _reconcile_records()
    if new_kind != 'task':
        if any(field in new_data for field in _TEAM_LIFECYCLE_FIELDS):
            raise ValueError('Worker lifecycle metadata cannot be authored on ordinary records')
        if previous_record and previous_record.get('kind') == 'task':
            before = previous_record.get('data') if isinstance(previous_record.get('data'), dict) else {}
            if any(field in before for field in _TEAM_LIFECYCLE_FIELDS):
                raise ValueError('Keep team_assignment and team_close unchanged on a task')
        return
    before = previous_record['data'] if previous_record and previous_record.get('kind') == 'task' else {}
    for field in _TEAM_LIFECYCLE_FIELDS:
        if (field in before) != (field in new_data) or (
            field in before and rr.canonical(before[field]) != rr.canonical(new_data[field])
        ):
            raise ValueError('Keep team_assignment and team_close unchanged on a task')


def _guard_registry_record(
    project_id: str,
    record_id: str,
    new_kind: str,
    new_data: dict[str, Any],
    previous_record: dict[str, Any] | None = None,
) -> None:
    from tools.address_registry import MACHINES, SLUG_MAP, registry_id, registry_type

    reserved_ids = {registry_id(project_id, SLUG_MAP), registry_id(project_id, MACHINES)}
    if record_id in reserved_ids or registry_type(new_kind, new_data) is not None:
        raise ValueError('Address registry records cannot be authored or edited through ordinary record operations')
    if previous_record is not None and registry_type(previous_record.get('kind'), previous_record.get('data')) is not None:
        raise ValueError('Address registry records cannot be modified or replaced through ordinary record operations')


def _guard_nexus_and_preference_scope(
    new_kind: str,
    new_data: dict[str, Any],
    previous_record: dict[str, Any] | None = None,
    *,
    is_nexus: bool | None = None,
) -> None:
    if new_kind == 'profile' and is_nexus is False:
        raise ValueError('Owner profile belongs only in the designated Nexus project')
    if new_kind == 'preference':
        if is_nexus is False and new_data.get('scope') == 'nexus':
            raise ValueError('Nexus-scoped preferences belong only in the designated Nexus project')
        if previous_record is not None:
            old_kind = previous_record.get('kind')
            old_data = previous_record.get('data') if isinstance(previous_record.get('data'), dict) else {}
            if old_kind == 'preference' or (old_kind == 'setting' and old_data.get('category') == 'preference'):
                old_scope = old_data.get('scope')
                if old_scope is not None and old_scope != new_data.get('scope'):
                    raise ValueError('A correction cannot change preference scope')


def _check_linked_plans(
    store,
    inv_by_id: dict[str, dict[str, Any]],
    token: str,
    task_id: str,
) -> bool:
    plan_ids = [rid for rid, item in inv_by_id.items() if item.get('kind') == 'plan']
    if not plan_ids:
        return False
    plans = _read_envelopes(store, plan_ids, inv_by_id, token)
    return any(env['record']['data'].get('task_id') == task_id for env in plans.values())


def _find_predecessor_for_revision(
    envelope: dict[str, Any],
    expected_revision: str,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Return (prior_envelope, transition_entry) if removing one history entry yields expected_revision."""
    rr = _reconcile_records()
    history = envelope['history']
    for i in range(len(history) - 1, -1, -1):
        entry = history[i]
        prior_envelope = {
            'record': entry['record'],
            'history': history[:i] + history[i + 1:],
        }
        if rr.digest(prior_envelope) == expected_revision:
            return prior_envelope, entry
    return None


def _parse_undo_reason(reason: str) -> tuple[str, str] | None:
    match = _UNDO_TAG.search(reason)
    if match:
        return match.group(1), 'content'
    match = _TASK_ACTION_UNDO_TAG.fullmatch(reason)
    if match:
        return match.group(1), 'task_data'
    return None


def _undo_target(envelope: dict[str, Any]) -> dict[str, Any] | None:
    """Compute the logical prior record to restore via stack semantics over append-only history."""
    rr = _reconcile_records()
    history = envelope['history']
    if not history:
        return None
    stack: list[dict[str, Any]] = []
    for i, entry in enumerate(history):
        before = entry['record']
        after = history[i + 1]['record'] if i + 1 < len(history) else envelope['record']
        parsed = _parse_undo_reason(entry['reason'])
        if parsed is not None and stack:
            target_hash, mode = parsed
            top = stack[-1]
            if mode == 'content' and target_hash == _content_digest(top) and target_hash == _content_digest(after):
                stack.pop()
                continue
            if (
                mode == 'task_data'
                and top.get('kind') == 'task'
                and after.get('kind') == 'task'
                and target_hash == rr.digest(top['data'])
                and target_hash == rr.digest(after['data'])
            ):
                stack.pop()
                continue
        stack.append(before)
    return stack[-1] if stack else None


def _pointer_matches(existing: dict[str, Any], source: str, item_id: str, thread_id: str | None) -> bool:
    if existing.get('type') != 'comms-pointer' or existing.get('source') != source:
        return False
    existing_id = existing.get('id')
    existing_thread = existing.get('thread_id')
    if isinstance(existing_id, str) and existing_id == item_id:
        return True
    if thread_id and isinstance(existing_thread, str) and existing_thread == thread_id:
        return True
    existing_key = existing_thread or existing_id
    incoming_key = thread_id or item_id
    return isinstance(existing_key, str) and existing_key == incoming_key


def _apply_verified(store, changes: list[dict[str, Any]], token: str) -> dict[str, dict[str, Any]]:
    """Apply changes and read back exact saved records under the acknowledged token.

    Any lost, unconfirmed, or mismatched write/readback response raises
    ``MemoryClientError('outcome_unknown')``.
    """
    from tools.memory.client import DEFINITIVE_MUTATION_ERRORS, MemoryClientError

    rr = _reconcile_records()
    ordered_ids = [env['record']['id'] for env in changes]
    expected_ids = set(ordered_ids)
    try:
        result = store.apply(changes, token)
    except MemoryClientError as exc:
        if exc.code in DEFINITIVE_MUTATION_ERRORS:
            raise
        raise _client_error('outcome_unknown') from None

    changed_ids = set(result.get('changed', [])) if isinstance(result, dict) else set()
    new_token = result.get('token') if isinstance(result, dict) else None
    if not isinstance(new_token, str) or not _SHA256.fullmatch(new_token) or new_token == token or not expected_ids <= changed_ids:
        raise _client_error('outcome_unknown')

    confirmed: dict[str, dict[str, Any]] = {}
    try:
        for start in range(0, len(ordered_ids), rr.MAX_BATCH):
            batch_ids = ordered_ids[start:start + rr.MAX_BATCH]
            batch_expected = changes[start:start + rr.MAX_BATCH]
            readback = store.read(batch_ids, new_token)
            if not isinstance(readback, list) or len(readback) != len(batch_ids):
                raise _client_error('outcome_unknown')
            for expected_env, actual_env in zip(batch_expected, readback):
                if (
                    not isinstance(actual_env, dict)
                    or rr.digest(actual_env) != rr.digest(expected_env)
                    or rr.canonical(actual_env) != rr.canonical(expected_env)
                ):
                    raise _client_error('outcome_unknown')
                confirmed[expected_env['record']['id']] = actual_env
    except MemoryClientError:
        raise _client_error('outcome_unknown') from None
    return confirmed


def _op_records(
    client,
    project_id: str,
    *,
    kind: str | list[str] | tuple[str, ...] | set[str] | frozenset[str] | None = None,
    include_history: bool = False,
    ids: list[str] | tuple[str, ...] | set[str] | frozenset[str] | None = None,
) -> dict[str, Any]:
    rr = _reconcile_records()
    valid_kinds = rr.KINDS | rr.V2_KINDS
    kind_filter: set[str] | None = None
    if kind is not None:
        if isinstance(kind, str):
            if kind not in valid_kinds:
                raise ValueError(f'Unknown record kind: {kind}')
            kind_filter = {kind}
        elif isinstance(kind, (list, tuple, set, frozenset)) and kind:
            kind_filter = set()
            for entry in kind:
                if not isinstance(entry, str) or entry not in valid_kinds:
                    raise ValueError(f'Unknown record kind: {entry}')
                kind_filter.add(entry)
        else:
            raise ValueError('kind must be a valid record kind string or nonempty collection of kinds')
    if type(include_history) is not bool:
        raise ValueError('include_history must be a boolean')
    id_filter: set[str] | None = None
    if ids is not None:
        if not isinstance(ids, (list, tuple, set, frozenset)):
            raise ValueError('ids must be a list of canonical UUIDs')
        id_filter = {_require_uuid(rid, 'ids item') for rid in ids}

    store = _cloud_store(client, project_id)
    inv = store.inventory()
    inv_by_id = _index_inventory(inv)

    wanted: list[str] = []
    for entry in inv['items']:
        if entry.get('kind') == 'erased' or entry.get('erased') is True:
            continue
        if kind_filter is not None and entry['kind'] not in kind_filter:
            continue
        if id_filter is not None and entry['id'] not in id_filter:
            continue
        wanted.append(entry['id'])

    if not wanted:
        return {'items': []}

    envelopes = _read_envelopes(store, wanted, inv_by_id, inv['token'])
    return {
        'items': [_format_record(envelopes[rid], include_history=include_history) for rid in wanted],
    }


def _op_save(
    client,
    project_id: str,
    *,
    id: str | None = None,
    kind: Any = None,
    data: Any = None,
    revision: str | None = None,
    reason: str | None = None,
    request_id: str | None = None,
    is_nexus: bool | None = None,
) -> dict[str, Any]:
    rr = _reconcile_records()
    if kind is None:
        raise ValueError('kind is required')
    if data is None or not isinstance(data, dict):
        raise ValueError('data must be an object')
    req_id = _require_uuid(request_id, 'request_id') if request_id is not None else None
    expected_rev = _require_revision(revision) if revision is not None else None

    if id is None:
        if expected_rev is not None:
            raise ValueError('revision requires an existing record id')
        if kind == 'brief':
            record_id = rr.brief_id(project_id)
        elif kind == 'profile':
            record_id = rr.profile_id(project_id)
        elif req_id is not None:
            record_id = str(uuid5(UUID(project_id), rr.canonical(['portfolio-record', req_id])))
        else:
            record_id = str(uuid4())
    else:
        record_id = _require_uuid(id, 'id')

    cleaned_data = _normalize_record_data(kind, data)
    rr._json(cleaned_data)
    _reject_secrets(cleaned_data)
    rr.validate_current_data(kind, cleaned_data)
    _guard_registry_record(project_id, record_id, kind, cleaned_data)
    _guard_nexus_and_preference_scope(kind, cleaned_data, is_nexus=is_nexus)
    if expected_rev is None or kind != 'task':
        _guard_worker_lifecycle_fields(None, kind, cleaned_data)

    # Validate reserved brief/profile IDs fail fast before contacting cloud.
    probe_reason = _validate_reason(
        reason,
        default=f'{"Create" if expected_rev is None else "Update"} {kind} record',
        request_id=req_id,
    )
    probe_env = rr.make_change(None, kind, cleaned_data, probe_reason, record_id=record_id)
    rr.validate_project_envelope(probe_env, project_id, strict_current=True)

    store = _cloud_store(client, project_id)
    inv = store.inventory()
    inv_by_id = _index_inventory(inv)
    token = inv['token']

    existing_item = inv_by_id.get(record_id)
    if existing_item is not None and existing_item.get('kind') == 'erased':
        raise _client_error('erased_record')

    existing_env = _read_envelopes(store, [record_id], inv_by_id, token)[record_id] if existing_item else None

    if expected_rev is None:
        # Create-only semantics: never overwrite an existing record.
        if existing_env is not None:
            rec = existing_env['record']
            if (
                not existing_env['history']
                and rec['kind'] == kind
                and rr.canonical(rec['data']) == rr.canonical(cleaned_data)
            ):
                return {'record': _format_record(existing_env), 'changed': False}
            raise ValueError('Record already exists; supply current revision to update')
        if kind == 'plan':
            task_item = inv_by_id.get(cleaned_data['task_id'])
            if task_item is None or task_item.get('kind') != 'task':
                raise ValueError('plan.task_id must name an existing task in this project')
        change = rr.make_change(None, kind, cleaned_data, probe_reason, record_id=record_id)
        rr.validate_project_envelope(change, project_id, strict_current=True)
        confirmed = _apply_verified(store, [change], token)[record_id]
        return {'record': _format_record(confirmed), 'changed': True}

    # Update semantics: require existing record at expected_rev (or proven idempotent retry).
    if existing_env is None:
        raise ValueError('Record not found at expected revision')

    current_rev = rr.digest(existing_env)
    if current_rev != expected_rev:
        pred = _find_predecessor_for_revision(existing_env, expected_rev)
        if pred is not None:
            _, transition = pred
            rec = existing_env['record']
            req_matches = req_id is None or _reason_request_id(transition['reason']) == req_id
            reason_matches = reason is None or transition['reason'] == probe_reason
            if (
                req_matches
                and reason_matches
                and rec['kind'] == kind
                and rr.canonical(rec['data']) == rr.canonical(cleaned_data)
            ):
                return {'record': _format_record(existing_env), 'changed': False}
        raise ValueError('Revision conflict: record changed concurrently')

    old_rec = existing_env['record']
    _guard_registry_record(project_id, record_id, kind, cleaned_data, old_rec)
    _guard_nexus_and_preference_scope(kind, cleaned_data, old_rec, is_nexus=is_nexus)
    _guard_worker_lifecycle_fields(old_rec, kind, cleaned_data)

    if old_rec['kind'] == kind and rr.canonical(old_rec['data']) == rr.canonical(cleaned_data):
        return {'record': _format_record(existing_env), 'changed': False}

    if kind == 'plan':
        task_item = inv_by_id.get(cleaned_data['task_id'])
        if task_item is None or task_item.get('kind') != 'task':
            raise ValueError('plan.task_id must name an existing task in this project')
    if old_rec['kind'] == 'task' and kind != 'task':
        if _check_linked_plans(store, inv_by_id, token, record_id):
            raise ValueError('Task kind cannot change while a plan names it in task_id')

    change = rr.make_change(existing_env, kind, cleaned_data, probe_reason, record_id=record_id)
    rr.accept_change(existing_env, change)
    rr.validate_project_envelope(change, project_id, strict_current=True)
    confirmed = _apply_verified(store, [change], token)[record_id]
    return {'record': _format_record(confirmed), 'changed': True}


def _op_undo(
    client,
    project_id: str,
    *,
    id: Any = None,
    revision: Any = None,
    reason: str | None = None,
    request_id: str | None = None,
    is_nexus: bool | None = None,
) -> dict[str, Any]:
    rr = _reconcile_records()
    record_id = _require_uuid(id, 'id')
    expected_rev = _require_revision(revision)
    req_id = _require_uuid(request_id, 'request_id') if request_id is not None else None
    if reason is not None:
        _validate_reason(reason, default='Undo record change', suffix='[restored:' + '0' * 64 + ']', request_id=req_id)

    store = _cloud_store(client, project_id)
    inv = store.inventory()
    inv_by_id = _index_inventory(inv)
    token = inv['token']

    existing_item = inv_by_id.get(record_id)
    if existing_item is None:
        raise ValueError('Record not found')
    if existing_item.get('kind') == 'erased':
        raise _client_error('erased_record')

    existing_env = _read_envelopes(store, [record_id], inv_by_id, token)[record_id]
    current_rev = rr.digest(existing_env)

    if current_rev != expected_rev:
        pred = _find_predecessor_for_revision(existing_env, expected_rev)
        if pred is not None:
            prior_env, transition = pred
            expected_target = _undo_target(prior_env)
            parsed_undo = _parse_undo_reason(transition['reason'])
            req_matches = req_id is None or _reason_request_id(transition['reason']) == req_id
            if (
                expected_target is not None
                and parsed_undo is not None
                and req_matches
                and existing_env['record']['kind'] == expected_target['kind']
                and rr.canonical(existing_env['record']['data']) == rr.canonical(expected_target['data'])
            ):
                return {'record': _format_record(existing_env), 'changed': False}
        raise ValueError('Revision conflict: record changed concurrently')

    target = _undo_target(existing_env)
    if target is None:
        raise ValueError('Record has no prior change to undo')

    current_rec = existing_env['record']
    target_kind = target['kind']
    target_data = deepcopy(target['data'])
    _guard_registry_record(project_id, record_id, target_kind, target_data, current_rec)
    _guard_nexus_and_preference_scope(target_kind, target_data, current_rec, is_nexus=is_nexus)
    _guard_worker_lifecycle_fields(current_rec, target_kind, target_data)

    if current_rec['kind'] == target_kind and rr.canonical(current_rec['data']) == rr.canonical(target_data):
        return {'record': _format_record(existing_env), 'changed': False}

    rr.validate_current_data(target_kind, target_data)

    if target_kind == 'plan':
        task_item = inv_by_id.get(target_data['task_id'])
        if task_item is None or task_item.get('kind') != 'task':
            raise ValueError('Cannot undo plan: referenced task_id does not exist in this project')
    if current_rec['kind'] == 'task' and target_kind != 'task':
        if _check_linked_plans(store, inv_by_id, token, record_id):
            raise ValueError('Cannot undo task kind change while a plan names it in task_id')

    undo_reason = _validate_reason(
        reason,
        default='Undo record change',
        suffix=f'[restored:{_content_digest(target)}]',
        request_id=req_id,
    )
    change = rr.make_change(existing_env, target_kind, target_data, undo_reason, record_id=record_id)
    rr.accept_change(existing_env, change)
    rr.validate_project_envelope(change, project_id, strict_current=True)
    confirmed = _apply_verified(store, [change], token)[record_id]
    return {'record': _format_record(confirmed), 'changed': True}


def _build_moved_task_data(
    source_data: dict[str, Any],
    *,
    source_project_id: str,
    source_id: str,
    source_revision: str,
) -> dict[str, Any]:
    dest_data = deepcopy(source_data)
    prior_from = dest_data.pop('reassigned_from', None)
    dest_data.pop('reassigned_to', None)
    if prior_from is not None:
        history = list(dest_data.get('reassigned_history', [])) if isinstance(dest_data.get('reassigned_history'), list) else []
        history.append(prior_from)
        dest_data['reassigned_history'] = history
    dest_data['reassigned_from'] = {
        'project_id': source_project_id,
        'id': source_id,
        'revision': source_revision,
    }
    return dest_data


def _build_cancelled_source_data(
    source_data: dict[str, Any],
    *,
    destination_id: str,
    dest_record_id: str,
) -> dict[str, Any]:
    cancelled = deepcopy(source_data)
    if cancelled.get('state') == 'completed':
        cancelled.pop('completed_on', None)
    cancelled['state'] = 'cancelled'
    cancelled['reassigned_to'] = {
        'project_id': destination_id,
        'id': dest_record_id,
    }
    return cancelled


def _handoff_references_record(pending: list[dict[str, Any]], record_id: str) -> bool:
    for item in pending:
        payload = item.get('payload')
        if not isinstance(payload, dict):
            continue
        for action in payload.get('actions', []):
            if isinstance(action, dict) and action.get('id') == record_id:
                return True
    return False


def _op_move(
    client,
    project_id: str,
    *,
    id: Any = None,
    revision: Any = None,
    destination_id: Any = None,
    reason: str | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    rr = _reconcile_records()
    source_id = _require_uuid(id, 'id')
    expected_rev = _require_revision(revision)
    dest_project_id = _require_uuid(destination_id, 'destination_id')
    req_id = _require_uuid(request_id, 'request_id') if request_id is not None else None
    if dest_project_id == project_id:
        raise ValueError('destination_id must differ from project_id')

    dest_record_id = moved_task_id(dest_project_id, project_id, source_id)
    cancel_reason = _validate_reason(
        reason,
        default=f'Move task to project {dest_project_id}',
        suffix=f'[moved_to:{dest_project_id}/{dest_record_id}]',
        request_id=req_id,
    )
    create_reason = _validate_reason(
        reason,
        default=f'Moved task from project {project_id}',
        suffix=f'[moved_from:{project_id}/{source_id}]',
        request_id=req_id,
    )

    src_store = _cloud_store(client, project_id)
    dst_store = _cloud_store(client, dest_project_id)

    src_inv = src_store.inventory()
    src_by_id = _index_inventory(src_inv)
    src_token = src_inv['token']

    dst_inv = dst_store.inventory()
    dst_by_id = _index_inventory(dst_inv)
    dst_token = dst_inv['token']

    src_item = src_by_id.get(source_id)
    if src_item is None:
        raise ValueError('Source task not found')
    if src_item.get('kind') == 'erased':
        raise _client_error('erased_record')

    dst_item = dst_by_id.get(dest_record_id)
    if dst_item is not None and dst_item.get('kind') == 'erased':
        raise _client_error('erased_record')

    src_env = _read_envelopes(src_store, [source_id], src_by_id, src_token)[source_id]
    dst_env = _read_envelopes(dst_store, [dest_record_id], dst_by_id, dst_token)[dest_record_id] if dst_item else None

    src_rec = src_env['record']
    if src_rec['kind'] != 'task':
        raise ValueError('Only task records can be moved across projects')
    src_data = src_rec['data']
    if any(field in src_data for field in _TEAM_LIFECYCLE_FIELDS):
        raise ValueError('Cannot move a team-assigned or team-closed task across projects')

    src_rev = rr.digest(src_env)
    already_cancelled = False
    base_data = src_data

    if src_rev != expected_rev:
        pred = _find_predecessor_for_revision(src_env, expected_rev)
        if pred is not None:
            prior_env, transition = pred
            prior_rec = prior_env['record']
            req_matches = req_id is None or _reason_request_id(transition['reason']) == req_id
            if (
                req_matches
                and prior_rec.get('kind') == 'task'
                and src_data.get('state') == 'cancelled'
                and src_data.get('reassigned_to') == {'project_id': dest_project_id, 'id': dest_record_id}
            ):
                already_cancelled = True
                base_data = prior_rec['data']
            else:
                raise ValueError('Revision conflict: source task changed concurrently')
        else:
            raise ValueError('Revision conflict: source task changed concurrently')

    if not already_cancelled and src_data.get('state') == 'cancelled' and isinstance(src_data.get('reassigned_to'), dict):
        raise ValueError('Source task was already moved to another project')

    dest_data = _normalize_record_data(
        'task',
        _build_moved_task_data(
            base_data,
            source_project_id=project_id,
            source_id=source_id,
            source_revision=expected_rev,
        ),
    )
    cancelled_source = _build_cancelled_source_data(
        base_data,
        destination_id=dest_project_id,
        dest_record_id=dest_record_id,
    )

    rr._json(dest_data)
    _reject_secrets(dest_data)
    rr.validate_current_data('task', dest_data)
    rr.validate_current_data('task', cancelled_source)

    if dst_env is not None:
        dst_rec = dst_env['record']
        if (
            already_cancelled
            and dst_rec['kind'] == 'task'
            and rr.canonical(dst_rec['data']) == rr.canonical(dest_data)
        ):
            return {
                'record': _format_record(dst_env, project_id=dest_project_id),
                'changed': False,
                'source': {
                    'id': source_id,
                    'project_id': project_id,
                    'revision': src_rev,
                    'written_at': src_rec['written_at'],
                    'state': 'cancelled',
                },
            }
        raise ValueError('Destination task already exists')

    # Guard linked plans and pending handoffs before modifying either project.
    if not already_cancelled:
        if _check_linked_plans(src_store, src_by_id, src_token, source_id):
            raise ValueError('Cannot move task while plans in the source project reference it')
        if _handoff_references_record(_pending_handoffs(src_store), source_id):
            raise ValueError('Cannot move task while a pending handoff references it')
    if _handoff_references_record(_pending_handoffs(dst_store), dest_record_id):
        raise ValueError('Cannot move task while a pending handoff targets its destination ID')

    dst_change = rr.make_change(None, 'task', dest_data, create_reason, record_id=dest_record_id)
    rr.validate_project_envelope(dst_change, dest_project_id, strict_current=True)

    # Step 1: cancel source first so there are never two active copies.
    if not already_cancelled:
        src_change = rr.make_change(src_env, 'task', cancelled_source, cancel_reason, record_id=source_id)
        rr.accept_change(src_env, src_change)
        rr.validate_project_envelope(src_change, project_id, strict_current=True)
        final_src_env = _apply_verified(src_store, [src_change], src_token)[source_id]
    else:
        final_src_env = src_env

    # Step 2: create destination task and confirm exact readback.
    confirmed_dst = _apply_verified(dst_store, [dst_change], dst_token)[dest_record_id]

    return {
        'record': _format_record(confirmed_dst, project_id=dest_project_id),
        'changed': True,
        'source': {
            'id': source_id,
            'project_id': project_id,
            'revision': rr.digest(final_src_env),
            'written_at': final_src_env['record']['written_at'],
            'state': 'cancelled',
        },
    }


def _op_associate(
    client,
    project_id: str,
    *,
    source: Any = None,
    id: Any = None,
    thread_id: Any = None,
    date: Any = None,
    name: Any = None,
    channel: Any = 'meeting',
    participants: Any = None,
    why: Any = 'Owner association',
    related: Any = None,
    conversation: Any = None,
    until: Any = None,
    reason: str | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    rr = _reconcile_records()
    from tools.memory.handoff import validate_payload
    from tools.memory.validation import MemoryError as ValidationError

    src = _validate_single_line(source, 320, 'source')
    item_id = _validate_single_line(id, 512, 'id')
    if thread_id not in (None, ''):
        thread_val: str | None = _validate_single_line(thread_id, 512, 'thread_id')
    else:
        thread_val = thread_id
    date_val = _validate_comms_date(date, 'date')
    name_val = _validate_single_line(name, 240, 'name')
    channel_val = _validate_single_line(channel, 80, 'channel')
    why_val = _validate_single_line(why, 400, 'why')
    req_id = _require_uuid(request_id, 'request_id') if request_id is not None else None

    if participants is None:
        part_list: list[str] = []
    elif isinstance(participants, list):
        part_list = _dedup_list([_validate_single_line(p, 240, 'participant') for p in participants])
        if len(part_list) > 32:
            raise ValueError('participants cannot exceed 32 entries')
    else:
        raise ValueError('participants must be a list of strings')

    if related is None:
        rel_list: list[str] = []
    elif isinstance(related, list):
        rel_list = _dedup_list([_require_uuid(rid, 'related item') for rid in related])
        if len(rel_list) > 32:
            raise ValueError('related cannot exceed 32 entries')
    else:
        raise ValueError('related must be a list of canonical UUIDs')

    pointer_data: dict[str, Any] = {
        'type': 'comms-pointer',
        'name': name_val,
        'channel': channel_val,
        'source': src,
        'id': item_id,
        'thread_id': thread_val,
        'date': date_val,
        'participants': part_list,
        'why': why_val,
        'related': rel_list,
    }
    if conversation is not None:
        pointer_data['conversation'] = _validate_single_line(conversation, 512, 'conversation')
    if until is not None:
        pointer_data['until'] = _validate_comms_date(until, 'until')

    pointer_id = comms_pointer_id(project_id, src, item_id, thread_val)
    if pointer_id in (rr.brief_id(project_id), rr.profile_id(project_id)):
        raise ValueError('comms-pointer ID cannot collide with reserved brief or profile ID')
    _guard_registry_record(project_id, pointer_id, 'entity', pointer_data)

    try:
        validate_payload({'actions': [{'op': 'create', 'id': pointer_id, 'kind': 'entity', 'data': pointer_data}]})
    except ValidationError as exc:
        raise ValueError(exc.metadata.get('detail') or 'Invalid comms-pointer fields') from None

    store = _cloud_store(client, project_id)
    inv = store.inventory()
    inv_by_id = _index_inventory(inv)
    token = inv['token']

    pointer_inv = inv_by_id.get(pointer_id)
    if pointer_inv is not None and pointer_inv.get('kind') == 'erased':
        raise _client_error('erased_record')

    for rid in rel_list:
        rel_item = inv_by_id.get(rid)
        if rel_item is None:
            raise ValueError(f'Related record not found in project: {rid}')
        if rel_item.get('kind') == 'erased':
            raise _client_error('erased_record')

    # Inspect canonical ID and all live entity records to deduplicate repeated references.
    entity_ids = [rid for rid, item in inv_by_id.items() if item.get('kind') == 'entity']
    if pointer_id in inv_by_id and pointer_id not in entity_ids:
        raise ValueError('Canonical comms-pointer ID already belongs to a non-entity record')

    entities = _read_envelopes(store, entity_ids, inv_by_id, token) if entity_ids else {}

    existing_env: dict[str, Any] | None = None
    if pointer_id in entities:
        existing_env = entities[pointer_id]
        if existing_env['record']['data'].get('type') != 'comms-pointer':
            raise ValueError('Canonical comms-pointer ID already belongs to a non-pointer entity')
    else:
        for rid in entity_ids:
            candidate = entities[rid]
            if _pointer_matches(candidate['record']['data'], src, item_id, thread_val):
                existing_env = candidate
                break

    if existing_env is not None:
        existing_rec = existing_env['record']
        existing_data = existing_rec['data']
        raw_parts = existing_data.get('participants', [])
        raw_rels = existing_data.get('related', [])
        if (
            not isinstance(raw_parts, list)
            or not isinstance(raw_rels, list)
            or not all(isinstance(x, str) for x in raw_parts)
            or not all(isinstance(x, str) for x in raw_rels)
        ):
            raise ValueError('Existing comms-pointer has invalid participants or related list')
        if all(p in raw_parts for p in part_list) and all(r in raw_rels for r in rel_list):
            return {'record': _format_record(existing_env), 'changed': False}
        merged_parts = _dedup_list([*raw_parts, *part_list])
        merged_rels = _dedup_list([*raw_rels, *rel_list])
        if len(merged_parts) > 32:
            raise ValueError('Combined participants cannot exceed 32 entries')
        if len(merged_rels) > 32:
            raise ValueError('Combined related records cannot exceed 32 entries')
        # Check pending handoffs before mutating an existing pointer.
        if _handoff_references_record(_pending_handoffs(store), existing_rec['id']):
            raise ValueError('A pending handoff already targets this communication pointer')
        # Preserve original provenance fields; only append newly discovered links/participants.
        updated_data = deepcopy(existing_data)
        updated_data['participants'] = merged_parts
        updated_data['related'] = merged_rels
        update_reason = _validate_reason(
            reason,
            default='Update communication association',
            request_id=req_id,
        )
        change = rr.make_change(existing_env, 'entity', updated_data, update_reason, record_id=existing_rec['id'])
        rr.accept_change(existing_env, change)
        rr.validate_project_envelope(change, project_id, strict_current=True)
        confirmed = _apply_verified(store, [change], token)[existing_rec['id']]
        return {'record': _format_record(confirmed), 'changed': True}

    # Check prior pending/claimed handoffs so we never duplicate an undrained handoff.
    for handoff_item in _pending_handoffs(store):
        payload = handoff_item.get('payload')
        if not isinstance(payload, dict):
            continue
        for action in payload.get('actions', []):
            if not isinstance(action, dict):
                continue
            action_id = action.get('id')
            action_data = action.get('data') if isinstance(action.get('data'), dict) else {}
            is_pointer_action = action.get('op') == 'create' and action.get('kind') == 'entity'
            matches_ref = is_pointer_action and _pointer_matches(action_data, src, item_id, thread_val)
            if action_id == pointer_id and not matches_ref:
                raise ValueError('A pending handoff already targets this comms-pointer ID')
            if matches_ref:
                existing_rel = set(action_data.get('related', [])) if isinstance(action_data.get('related'), list) else set()
                if not set(rel_list) <= existing_rel:
                    raise ValueError(
                        'A pending handoff already stages this communication pointer; '
                        'drain it before linking additional related records'
                    )
                return {
                    'record': {
                        'id': action_id,
                        'kind': 'entity',
                        'data': deepcopy(action_data),
                        'revision': handoff_item['digest'],
                        'written_at': handoff_item['created_at'],
                    },
                    'changed': False,
                    'pending_handoff': {
                        'id': handoff_item['id'],
                        'state': handoff_item['state'],
                        'digest': handoff_item['digest'],
                    },
                }

    create_reason = _validate_reason(
        reason,
        default='Associate communication',
        request_id=req_id,
    )
    change = rr.make_change(None, 'entity', pointer_data, create_reason, record_id=pointer_id)
    rr.validate_project_envelope(change, project_id, strict_current=True)
    confirmed = _apply_verified(store, [change], token)[pointer_id]
    return {'record': _format_record(confirmed), 'changed': True}


_HANDLERS = {
    'records': _op_records,
    'save': _op_save,
    'undo': _op_undo,
    'move': _op_move,
    'associate': _op_associate,
}


def records(client, project_id: str, op: str, *, is_nexus: bool | None = None, **kwargs) -> dict[str, Any]:
    """Execute a guarded cloud record operation for one project via CloudStore."""
    if client is None:
        raise ValueError('client is required')
    pid = _require_uuid(project_id, 'project_id')
    if not isinstance(op, str) or op not in _HANDLERS:
        raise ValueError(f'Unknown records operation: {op!r}')
    if is_nexus is not None and type(is_nexus) is not bool:
        raise ValueError('is_nexus must be a boolean')
    extra = set(kwargs) - _OP_ALLOWED_KWARGS[op]
    if extra:
        raise ValueError(f'Unsupported arguments for {op}: {", ".join(sorted(extra))}')
    if op in ('save', 'undo'):
        return _HANDLERS[op](client, pid, is_nexus=is_nexus, **kwargs)
    return _HANDLERS[op](client, pid, **kwargs)

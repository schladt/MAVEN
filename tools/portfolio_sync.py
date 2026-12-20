"""Multi-way portfolio synchronization and conflict resolution across cloud and workspaces.

Coordinates one authoritative cloud store (`CloudStore` or compatible store) with zero or
more available `LocalStore`-compatible workspace adapters (local SQLite or remote proxies).
All sibling `tools.*` imports remain lazy to avoid module import cycles.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
import sqlite3
from types import SimpleNamespace


_MISSING = object()
_CONFLICT = object()
_HEX64 = re.compile(r'[0-9a-f]{64}\Z')
_UNCERTAIN_CODES = frozenset({
    'outcome_unknown', 'transport_unavailable', 'service_response_unavailable', 'snapshot_incomplete',
})
_TERMINAL_STATES = frozenset({'completed', 'cancelled', 'done', 'superseded', 'closed', 'retired'})
_SUBSTANTIVE_FIELDS = frozenset({
    'title', 'body', 'steps', 'rationale', 'observed', 'when_to_use', 'verification',
    'task_id', 'completion_check', 'summary', 'description',
})
_LIFECYCLE_FIELDS = frozenset({'team_assignment', 'team_close'})
_HANDOFF_CONFLICT_CODES = frozenset({
    'erased_record', 'idempotency_conflict', 'claim_conflict',
    'record_unavailable', 'dependency_unavailable', 'dependency_conflict',
})
_HANDOFF_UNSUPPORTED_CODES = frozenset({'unsupported_operation', 'client_incompatible'})
_APPLY_ROUTE = '/v1/reconcile/apply'


class _HandoffTransient(Exception):
    """Transient workspace/proxy failure during handoff preflight (not a handoff conflict)."""


def _deps():
    from tools.address_registry import (
        MACHINES, SLUG_MAP, registry_type, validate_registry_change, validate_registry_record,
    )
    from tools.memory.client import MemoryClientError
    from tools.memory.handoff import validate_payload
    from tools.memory.reconcile_transport import TAXONOMY_VERSION
    from tools.memory.validation import MemoryError as InvalidPayload, request_limit
    from tools.reconcile_handoff import Conflict as HandoffConflict, _advance
    from tools.reconcile_local import StaleView
    from tools.reconcile_records import (
        MAX_BATCH, V2_KINDS, TaxonomyError, accept_change, canonical, combine_history,
        digest, record_uuid, summarize, validate_current_data, validate_project_envelope,
    )
    from tools.reconcile_routing import derive_rules

    return SimpleNamespace(
        MACHINES=MACHINES,
        SLUG_MAP=SLUG_MAP,
        registry_type=registry_type,
        validate_registry_change=validate_registry_change,
        validate_registry_record=validate_registry_record,
        MemoryClientError=MemoryClientError,
        validate_payload=validate_payload,
        TAXONOMY_VERSION=TAXONOMY_VERSION,
        InvalidPayload=InvalidPayload,
        request_limit=request_limit,
        HandoffConflict=HandoffConflict,
        advance_handoff=_advance,
        StaleView=StaleView,
        MAX_BATCH=MAX_BATCH,
        V2_KINDS=V2_KINDS,
        TaxonomyError=TaxonomyError,
        accept_change=accept_change,
        canonical=canonical,
        combine_history=combine_history,
        digest=digest,
        record_uuid=record_uuid,
        summarize=summarize,
        validate_current_data=validate_current_data,
        validate_project_envelope=validate_project_envelope,
        derive_rules=derive_rules,
    )


def _emit(progress, event):
    if progress is not None:
        progress(dict(event))


def _by_id(inventory):
    if not isinstance(inventory, dict) or not isinstance(inventory.get('items'), list) or not isinstance(inventory.get('token'), str):
        raise ValueError('store inventory must return {token, items}')
    index = {}
    for item in inventory['items']:
        if not isinstance(item, dict) or 'id' not in item or 'digest' not in item:
            raise ValueError('inventory item missing id or digest')
        index[item['id']] = item
    return index


def _chunks(values, size):
    for start in range(0, len(values), size):
        yield values[start:start + size]


def _covers(entry, parents, deps):
    versions = {deps.digest(h['record']) for h in entry['history']} | {deps.digest(entry['record'])}
    entries = {deps.digest(h) for h in entry['history']}
    return all(
        deps.digest(p['record']) in versions and all(deps.digest(h) in entries for h in p['history'])
        for p in parents
    )


def _fresh_timestamp(parents):
    now = datetime.now(timezone.utc)
    latest = max(
        (datetime.fromisoformat(p['record']['written_at']).astimezone(timezone.utc) for p in parents),
        default=None,
    )
    if latest is not None and now <= latest:
        now = latest + timedelta(microseconds=1)
    return now.isoformat(timespec='microseconds').replace('+00:00', 'Z')


def _apply_header_bytes(deps):
    return len(deps.canonical({
        'changes': [],
        'project_id': '0' * 36,
        'instance_id': '0' * 36,
        'recovery_epoch': '0' * 36,
        'expected_token': '0' * 64,
        'taxonomy_version': deps.TAXONOMY_VERSION,
    }).encode('utf-8'))


def _error_code(exc, deps, *, default='store_error'):
    if isinstance(exc, deps.MemoryClientError):
        return exc.code
    if isinstance(exc, deps.StaleView):
        return 'view_conflict'
    return default


def _is_nexus_forbidden(record, stores, deps):
    kind = record.get('kind')
    if kind != 'profile' and not deps.registry_type(kind, record.get('data')):
        return False
    return any(
        isinstance(getattr(store, 'selection', None), dict) and store.selection.get('mode') != 'nexus'
        for store in stores.values()
    )


def _validate_choice_schema(choices, deps):
    if choices is None:
        return {}
    if not isinstance(choices, list):
        raise ValueError('choices must be a list')
    parsed = {}
    for raw in choices:
        if not isinstance(raw, dict):
            raise ValueError('each choice must be an object')
        rid = deps.record_uuid(raw.get('id'))
        if rid in parsed:
            raise ValueError('duplicate record id in choices')
        reason = raw.get('reason')
        if reason is not None and (not isinstance(reason, str) or not reason.strip() or len(reason) > 512):
            raise ValueError('choice reason must be nonblank text of at most 512 characters')
        expected_revisions = raw.get('expected_revisions')
        if expected_revisions is not None:
            if not isinstance(expected_revisions, dict) or not expected_revisions:
                raise ValueError('expected_revisions must be a nonempty mapping')
            if 'cloud' not in expected_revisions:
                raise ValueError('expected_revisions must include cloud')
            for ws_id, rev in expected_revisions.items():
                if not isinstance(ws_id, str) or not ws_id.strip():
                    raise ValueError('expected_revisions keys must be nonblank store IDs')
                if rev != 'absent' and (not isinstance(rev, str) or not _HEX64.fullmatch(rev)):
                    raise ValueError(f'invalid expected revision for {ws_id}')
        is_merge = 'kind' in raw or 'data' in raw or raw.get('workspace_id') == 'merge'
        if is_merge:
            if 'kind' not in raw or 'data' not in raw:
                raise ValueError('merge choice requires both kind and data')
            ws_id = raw.get('workspace_id', 'merge')
            if not isinstance(ws_id, str) or not ws_id.strip():
                raise ValueError('choice workspace_id must be a nonblank string')
            rev = raw.get('revision')
            if rev is not None and (not isinstance(rev, str) or not _HEX64.fullmatch(rev)):
                raise ValueError('choice revision must be a 64-character hex digest')
            if rev is not None and ws_id == 'merge':
                raise ValueError('revision requires a concrete workspace_id')
            if expected_revisions is not None and rev is not None and expected_revisions.get(ws_id) != rev:
                raise ValueError('choice revision contradicts expected_revisions')
            parsed[rid] = {
                'id': rid,
                'merge': True,
                'workspace_id': ws_id,
                'revision': rev,
                'kind': raw['kind'],
                'data': raw['data'],
                'reason': reason or 'Resolve conflict with merged version',
                'expected_revisions': dict(expected_revisions) if expected_revisions is not None else None,
            }
        else:
            ws_id = raw.get('workspace_id')
            if not isinstance(ws_id, str) or not ws_id.strip():
                raise ValueError('choice workspace_id must be a nonblank string')
            rev = raw.get('revision')
            if not isinstance(rev, str) or not _HEX64.fullmatch(rev):
                raise ValueError('choice requires a valid 64-character revision digest')
            if expected_revisions is not None and expected_revisions.get(ws_id) != rev:
                raise ValueError('choice revision contradicts expected_revisions')
            parsed[rid] = {
                'id': rid,
                'merge': False,
                'workspace_id': ws_id,
                'revision': rev,
                'reason': reason or f'Resolve conflict using {ws_id}',
                'expected_revisions': dict(expected_revisions) if expected_revisions is not None else None,
            }
    return parsed


def _choice_offline_stores(choice, ws_ids, active_ws, indexes):
    offline = set(ws_ids) - set(active_ws)
    expected = choice.get('expected_revisions')
    if expected is not None:
        offline |= set(expected) - set(indexes)
    if not choice['merge'] and choice['workspace_id'] not in indexes:
        offline.add(choice['workspace_id'])
    return sorted(offline)


def _check_choice_preconditions(rid, choice, ws_ids, active_ws, indexes):
    """Return (reason, detail) if choice preconditions fail, else None."""
    offline = _choice_offline_stores(choice, ws_ids, active_ws, indexes)
    if offline:
        return 'offline_competitor', f"cannot resolve while store(s) unavailable: {', '.join(offline)}"
    expected = choice.get('expected_revisions')
    if expected is not None:
        unobserved = sorted(set(indexes) - set(expected))
        if unobserved:
            return 'choice_revision_mismatch', f"unobserved store(s) appeared since inspection: {', '.join(unobserved)}"
        mismatched = sorted(
            sid for sid in indexes
            if indexes[sid].get(rid, {}).get('digest', 'absent') != expected[sid]
        )
        if mismatched:
            return 'choice_revision_mismatch', f"record changed on {', '.join(mismatched)} since conflict was inspected"
    return None


def _read_store_records(store, ids, index, token, deps):
    wanted = [rid for rid in ids if rid in index]
    by_id = {}
    for chunk in _chunks(wanted, deps.MAX_BATCH):
        records = store.read(chunk, token)
        if not isinstance(records, list) or len(records) != len(chunk):
            raise deps.StaleView('incomplete record snapshot')
        for rid, env in zip(chunk, records):
            if not isinstance(env, dict) or not isinstance(env.get('record'), dict):
                raise deps.StaleView('malformed record snapshot')
            if env['record'].get('id') != rid or deps.digest(env) != index[rid]['digest']:
                raise deps.StaleView('record digest changed since inventory')
            by_id[rid] = env
    return by_id


def _handoff_receipt_ok(value, project_id, item, state):
    return (
        isinstance(value, dict)
        and value.get('id') == item['id']
        and value.get('project_id') == project_id
        and value.get('digest') == item['digest']
        and value.get('state') == state
    )


def _drain_handoffs(cloud, project_id, cloud_index, cloud_token, ws_stores, ws_indexes, ws_tokens, deps):
    report = {
        'status': 'checked',
        'delivered': 0,
        'awaiting_verification': 0,
        'conflicts': 0,
        'conflict_ids': [],
    }
    if not hasattr(cloud, 'handoff'):
        report['status'] = 'not_supported'
        return report, cloud_token, False, None

    changed_cloud = False
    routing_token = None
    cursor = None
    header_bytes = _apply_header_bytes(deps)
    max_apply_bytes = deps.request_limit(_APPLY_ROUTE)

    def record_conflict(key):
        report['status'] = 'pending'
        report['conflicts'] += 1
        report['next_action'] = 'Review the listed handoff IDs and current targets before changing the approved action.'
        if len(report['conflict_ids']) < 50:
            report['conflict_ids'].append(key)

    def deliver_item(item):
        nonlocal cloud_token, changed_cloud
        payload = item.get('payload')
        deps.validate_payload(payload)
        if (
            item.get('digest') != deps.digest(payload)
            or item.get('project_id') != project_id
            or item.get('state') not in ('pending', 'claimed')
        ):
            raise deps.HandoffConflict()
        created_at = item.get('created_at')
        if not isinstance(created_at, str):
            raise deps.HandoffConflict()
        accepted = datetime.fromisoformat(created_at)
        if accepted.utcoffset() is None:
            raise deps.HandoffConflict()
        stamp = accepted.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')

        # Check any local/remote workspace receipt journal for digest conflict; never misclassify
        # transient proxy/transport failures from RemoteStore as handoff conflicts.
        for ws_id, ws in ws_stores.items():
            if hasattr(ws, 'handoff_digest'):
                try:
                    applied_digest = ws.handoff_digest(item['id'], ws_tokens[ws_id])
                except Exception as exc:
                    raise _HandoffTransient(str(exc)) from exc
                if applied_digest is not None and applied_digest != item['digest']:
                    raise deps.HandoffConflict()

        actions = payload['actions']
        ids = [action['id'] for action in actions]
        related = {rid for action in actions if action.get('kind') == 'entity' for rid in action['data']['related']}
        all_indexes = (cloud_index, *ws_indexes.values())
        if any(idx.get(key, {}).get('kind') == 'erased' for key in related.union(ids) for idx in all_indexes):
            raise deps.HandoffConflict()
        if any(key not in cloud_index for key in related.difference(ids)):
            raise deps.HandoffConflict()

        current = _read_store_records(cloud, ids, cloud_index, cloud_token, deps)
        to_cloud = []
        for action in actions:
            key = action['id']
            target = deps.advance_handoff(action, current.get(key), stamp=stamp)
            deps.validate_project_envelope(target, project_id, strict_current=True)
            if target != current.get(key):
                to_cloud.append(target)

        if len(to_cloud) > deps.MAX_BATCH:
            raise deps.HandoffConflict()
        if len(to_cloud) > 1:
            size = header_bytes + len(to_cloud) - 1
            for entry in to_cloud:
                size += len(deps.canonical(entry).encode('utf-8'))
                if size > max_apply_bytes:
                    raise deps.HandoffConflict()

        args = {'id': item['id'], 'digest': item['digest']}
        try:
            claimed = cloud.handoff('claim', **args)
        except deps.MemoryClientError as exc:
            if exc.code != 'claim_conflict':
                raise
            status = cloud.handoff('status', id=item['id'])
            if any(_handoff_receipt_ok(status, project_id, item, st) for st in ('delivered', 'rejected', 'cancelled', 'rerouted')):
                return
            raise
        if not _handoff_receipt_ok(claimed, project_id, item, 'claimed'):
            raise deps.HandoffConflict()

        report['awaiting_verification'] += 1
        if to_cloud:
            changed_cloud = True
            res = cloud.apply(to_cloud, cloud_token)
            if not _validate_apply_result(res, [e['record']['id'] for e in to_cloud], cloud_token):
                raise deps.MemoryClientError('outcome_unknown')
            cloud_token = res['token']
            for entry in to_cloud:
                cloud_index[entry['record']['id']] = deps.summarize(entry)

        verified_records = _read_store_records(cloud, ids, cloud_index, cloud_token, deps)
        for action in actions:
            deps.advance_handoff(action, verified_records.get(action['id']), replay=True)

        try:
            receipt = cloud.handoff('ack', expected_token=cloud_token, **args)
        except deps.MemoryClientError as exc:
            if exc.code not in _UNCERTAIN_CODES:
                raise
            receipt = cloud.handoff('status', id=item['id'])
        if not _handoff_receipt_ok(receipt, project_id, item, 'delivered'):
            raise deps.MemoryClientError('outcome_unknown')
        report['delivered'] += 1
        report['awaiting_verification'] -= 1

    try:
        while True:
            page = cloud.handoff('pending', **({'after_id': cursor} if cursor else {}))
            items = page.get('items') if isinstance(page, dict) else None
            if not isinstance(items, list) or 'next_after_id' not in page:
                raise deps.MemoryClientError('snapshot_incomplete')
            if cursor is None and isinstance(page.get('routing_token'), str):
                routing_token = page['routing_token']
            for item in items:
                key = deps.record_uuid(item.get('id') if isinstance(item, dict) else None)
                if cursor is not None and key <= cursor:
                    raise deps.MemoryClientError('snapshot_incomplete')
                cursor = key
                try:
                    deliver_item(item)
                except (deps.StaleView, _HandoffTransient):
                    raise
                except (ValueError, deps.InvalidPayload):
                    record_conflict(key)
                except deps.MemoryClientError as exc:
                    if exc.code not in _HANDOFF_CONFLICT_CODES:
                        raise
                    record_conflict(key)
            if page['next_after_id'] is None:
                break
            if not items or page['next_after_id'] != cursor:
                raise deps.MemoryClientError('snapshot_incomplete')
    except Exception as exc:
        if isinstance(exc, deps.MemoryClientError) and exc.code in _HANDOFF_UNSUPPORTED_CODES:
            report['status'] = 'not_supported'
            report['next_action'] = 'Use an installation with the handoff service; ordinary record sync still works.'
        else:
            report['status'] = 'pending'
            report['next_action'] = 'Inspect this project again to verify pending handoffs; do not resubmit them.'
            if isinstance(exc, _HandoffTransient):
                report['error'] = _error_code(exc.__cause__, deps, default='workspace_unavailable')
            else:
                report['error'] = _error_code(exc, deps, default='handoff_unavailable')
    return report, cloud_token, changed_cloud, routing_token


def _publish_routing(cloud, cloud_index, cloud_token, ws_indexes, envelope_cache, deps):
    if not hasattr(cloud, 'handoff'):
        return {'status': 'not_supported'}
    try:
        needed = []
        records = []
        for rid, item in sorted(cloud_index.items()):
            if item.get('kind') not in ('brief', 'entity'):
                continue
            if any(idx.get(rid, {}).get('kind') == 'erased' for idx in ws_indexes.values()):
                return {
                    'status': 'refresh_pending',
                    'reason': 'erasure_pending',
                    'next_action': 'Reconcile pending erasures before refreshing routing.',
                }
            cached = envelope_cache.get(rid)
            if cached is not None and deps.digest(cached) == item['digest']:
                records.append(cached['record'])
            else:
                needed.append(rid)
        if needed:
            fetched = _read_store_records(cloud, needed, cloud_index, cloud_token, deps)
            for rid in needed:
                records.append(fetched[rid]['record'])
        rules, skipped = deps.derive_rules(records)
        result = cloud.handoff('publish', rules=rules, expected_token=cloud_token)
        if not isinstance(result, dict) or result.get('token') != cloud_token:
            raise deps.MemoryClientError('snapshot_incomplete')
        return {'status': 'current', 'rules': len(rules), 'ignored_inputs': skipped}
    except deps.MemoryClientError as exc:
        if exc.code in _HANDOFF_UNSUPPORTED_CODES:
            return {'status': 'not_supported'}
        return {
            'status': 'refresh_pending',
            'reason': exc.code,
            'next_action': 'Routing publication was not confirmed. Verify this project again against the latest cloud view.',
        }
    except Exception:
        return {
            'status': 'refresh_pending',
            'next_action': 'Check the routing-rules record and verify this project again.',
        }


def _find_common_ancestor(tips, all_parents, deps):
    """Find a unique, unambiguous lowest common ancestor record across divergent tips."""
    version_maps = []
    entry_sets = []
    for tip in tips:
        vmap = {deps.digest(tip['record']): tip['record']}
        es = set()
        for h in tip['history']:
            vmap[deps.digest(h['record'])] = h['record']
            es.add(deps.digest(h))
        version_maps.append(vmap)
        entry_sets.append(es)

    common_digests = set.intersection(*(set(vm.keys()) for vm in version_maps))
    if not common_digests:
        return None
    common_entries = set.intersection(*entry_sets)

    records_by_digest = {rd: version_maps[0][rd] for rd in common_digests}
    ranked = sorted(
        common_digests,
        key=lambda rd: (datetime.fromisoformat(records_by_digest[rd]['written_at']).astimezone(timezone.utc), rd),
    )
    latest_digest = ranked[-1]
    latest_time = datetime.fromisoformat(records_by_digest[latest_digest]['written_at']).astimezone(timezone.utc)
    if len(ranked) >= 2:
        prev_time = datetime.fromisoformat(records_by_digest[ranked[-2]]['written_at']).astimezone(timezone.utc)
        if prev_time == latest_time:
            return None

    earlier = common_digests - {latest_digest}
    if earlier:
        holding = [p for p in all_parents if deps.digest(p['record']) == latest_digest]
        covered_by_store = any(
            earlier <= {deps.digest(h['record']) for h in env['history']}
            for env in holding
        )
        if not covered_by_store:
            common_entry_records = {
                deps.digest(h['record'])
                for h in tips[0]['history']
                if deps.digest(h) in common_entries
            }
            if not earlier <= common_entry_records:
                return None

    return records_by_digest[latest_digest]


def _merge_sources(base_val, tip_vals, deps):
    def index_list(val):
        if val is _MISSING:
            return [], {}
        if not isinstance(val, list):
            return None, None
        order, mapping = [], {}
        for item in val:
            if not isinstance(item, dict) or not isinstance(item.get('source'), str) or not isinstance(item.get('id'), str):
                return None, None
            key = (item['source'], item['id'])
            if key in mapping:
                return None, None
            order.append(key)
            mapping[key] = item
        return order, mapping

    base_order, base_map = index_list(base_val)
    if base_map is None:
        return _CONFLICT
    tip_maps = []
    all_keys = set(base_map)
    for val in tip_vals:
        _, tmap = index_list(val)
        if tmap is None:
            return _CONFLICT
        tip_maps.append(tmap)
        all_keys.update(tmap)

    merged_map = {}
    for key in all_keys:
        b = base_map.get(key, _MISSING)
        b_canon = None if b is _MISSING else deps.canonical(b)
        changed = {
            (None if (v := tmap.get(key, _MISSING)) is _MISSING else deps.canonical(v)): v
            for tmap in tip_maps
            if (None if tmap.get(key, _MISSING) is _MISSING else deps.canonical(tmap.get(key, _MISSING))) != b_canon
        }
        if not changed:
            if b is not _MISSING:
                merged_map[key] = b
        elif len(changed) == 1:
            chosen = next(iter(changed.values()))
            if chosen is not _MISSING:
                merged_map[key] = chosen
        else:
            return _CONFLICT

    result = [merged_map[k] for k in base_order if k in merged_map]
    result.extend(merged_map[k] for k in sorted(k for k in merged_map if k not in base_map))
    return _MISSING if not result and base_val is _MISSING else result


def _merge_unique_str_list(base_val, tip_vals):
    if base_val is not _MISSING and (not isinstance(base_val, list) or any(not isinstance(x, str) for x in base_val)):
        return _CONFLICT
    base_list = [] if base_val is _MISSING else list(base_val)
    base_set = set(base_list)
    tip_sets = []
    all_items = set(base_set)
    for val in tip_vals:
        if val is _MISSING:
            tip_sets.append(set())
        elif isinstance(val, list) and all(isinstance(x, str) for x in val):
            s = set(val)
            tip_sets.append(s)
            all_items.update(s)
        else:
            return _CONFLICT
    kept = []
    for item in base_list:
        if item not in kept and all(item in ts for ts in tip_sets):
            kept.append(item)
    kept.extend(sorted(item for item in all_items if item not in base_set))
    return kept


def _merge_registry_dict(base_val, tip_vals, reg_type, deps):
    if base_val is not _MISSING and not isinstance(base_val, dict):
        return _CONFLICT
    base_dict = base_val if isinstance(base_val, dict) else {}
    tip_dicts = []
    all_keys = set(base_dict)
    for val in tip_vals:
        if not isinstance(val, dict):
            return _CONFLICT
        tip_dicts.append(val)
        all_keys.update(val)
    merged = {}
    for key in all_keys:
        b = base_dict.get(key, _MISSING)
        b_canon = None if b is _MISSING else deps.canonical(b)
        changed = {
            (None if (v := td.get(key, _MISSING)) is _MISSING else deps.canonical(v)): v
            for td in tip_dicts
            if (None if td.get(key, _MISSING) is _MISSING else deps.canonical(td.get(key, _MISSING))) != b_canon
        }
        if not changed:
            if b is not _MISSING:
                merged[key] = b
        elif len(changed) == 1:
            chosen = next(iter(changed.values()))
            if chosen is _MISSING:
                if reg_type == deps.SLUG_MAP:
                    return _CONFLICT
            else:
                merged[key] = chosen
        else:
            return _CONFLICT
    return merged


def _merge_scalar(base_val, tip_vals, deps, *, has_base):
    if not has_base:
        distinct = {(None if v is _MISSING else deps.canonical(v)): v for v in tip_vals}
        return next(iter(distinct.values())) if len(distinct) == 1 else _CONFLICT
    b_canon = None if base_val is _MISSING else deps.canonical(base_val)
    changed = {
        (None if v is _MISSING else deps.canonical(v)): v
        for v in tip_vals
        if (None if v is _MISSING else deps.canonical(v)) != b_canon
    }
    if not changed:
        return base_val
    return next(iter(changed.values())) if len(changed) == 1 else _CONFLICT


def _try_compatible_merge(rid, tips, all_parents, project_id, active_stores, deps):
    """Attempt a lossless, deterministic compatible merge; return envelope or None on conflict."""
    kinds = {t['record']['kind'] for t in tips}
    if len(kinds) != 1:
        return None
    kind = next(iter(kinds))
    if kind not in deps.V2_KINDS or kind == 'profile':
        return None

    base = _find_common_ancestor(tips, all_parents, deps)
    if base is not None and base.get('kind') != kind:
        return None

    reg_types = {deps.registry_type(kind, t['record']['data']) for t in tips}
    if len(reg_types) != 1:
        return None
    reg_type = next(iter(reg_types))

    # Special case 1: Address registries (project-slug-map / machine-directory) with or without common base.
    if reg_type is not None:
        map_field = 'projects' if reg_type == deps.SLUG_MAP else 'machines'
        base_data = base['data'] if base is not None else {}
        all_keys = set(base_data).union(*(t['record']['data'].keys() for t in tips))
        merged_data = {}
        for key in all_keys:
            b = base_data.get(key, _MISSING)
            tvals = [t['record']['data'].get(key, _MISSING) for t in tips]
            val = (
                _merge_registry_dict(b, tvals, reg_type, deps)
                if key == map_field
                else _merge_scalar(b, tvals, deps, has_base=base is not None)
            )
            if val is _CONFLICT:
                return None
            if val is not _MISSING:
                merged_data[key] = val
        candidate_record = {'id': rid, 'written_at': _fresh_timestamp(all_parents), 'kind': kind, 'data': merged_data}
        if _is_nexus_forbidden(candidate_record, active_stores, deps):
            return None
        try:
            deps.validate_current_data(kind, merged_data)
            deps.validate_registry_record(candidate_record, project_id)
            for tip in tips:
                deps.validate_registry_change(candidate_record, tip['record'], reg_type, preserve=True)
            envelope = deps.combine_history(candidate_record, tips, 'Merge compatible address registry changes')
            deps.validate_project_envelope(envelope, project_id, strict_current=True)
            for parent in all_parents:
                deps.accept_change(parent, envelope)
            return envelope
        except ValueError:
            return None

    # Special case 2: Deterministic comms-pointer created concurrently with identical core fields.
    if base is None:
        if kind != 'entity' or not all(t['record']['data'].get('type') == 'comms-pointer' for t in tips):
            return None
        all_keys = set().union(*(t['record']['data'].keys() for t in tips))
        merged_data = {}
        for key in all_keys:
            tvals = [t['record']['data'].get(key, _MISSING) for t in tips]
            val = (
                _merge_unique_str_list(_MISSING, tvals)
                if key in ('related', 'participants')
                else _merge_scalar(_MISSING, tvals, deps, has_base=False)
            )
            if val is _CONFLICT:
                return None
            if val is not _MISSING:
                merged_data[key] = val
        candidate_record = {'id': rid, 'written_at': _fresh_timestamp(all_parents), 'kind': kind, 'data': merged_data}
        try:
            deps.validate_current_data(kind, merged_data)
            envelope = deps.combine_history(candidate_record, tips, 'Merge duplicate comms-pointer associations')
            deps.validate_project_envelope(envelope, project_id, strict_current=True)
            for parent in all_parents:
                deps.accept_change(parent, envelope)
            return envelope
        except ValueError:
            return None

    # General N-way field-level merge against unique common ancestor `base`.
    base_data = base['data']
    all_keys = set(base_data).union(*(t['record']['data'].keys() for t in tips))

    changed_by_tip = [
        {
            key for key in all_keys
            if (None if base_data.get(key, _MISSING) is _MISSING else deps.canonical(base_data[key]))
            != (None if t['record']['data'].get(key, _MISSING) is _MISSING else deps.canonical(t['record']['data'][key]))
        }
        for t in tips
    ]
    for i, keys_i in enumerate(changed_by_tip):
        tdata_i = tips[i]['record']['data']
        if 'state' in keys_i and tdata_i.get('state') in _TERMINAL_STATES:
            if any(j != i and (keys_j & _SUBSTANTIVE_FIELDS) for j, keys_j in enumerate(changed_by_tip)):
                return None
        if keys_i & _LIFECYCLE_FIELDS:
            if any(j != i and (keys_j & (_LIFECYCLE_FIELDS | {'state'})) for j, keys_j in enumerate(changed_by_tip)):
                return None

    merged_data = {}
    is_comms_pointer = kind == 'entity' and base_data.get('type') == 'comms-pointer'
    for key in all_keys:
        b = base_data.get(key, _MISSING)
        tvals = [t['record']['data'].get(key, _MISSING) for t in tips]
        val = _merge_scalar(b, tvals, deps, has_base=True)
        if val is _CONFLICT:
            if key == 'sources' and kind == 'task':
                val = _merge_sources(b, tvals, deps)
            elif is_comms_pointer and key in ('related', 'participants'):
                val = _merge_unique_str_list(b, tvals)
        if val is _CONFLICT:
            return None
        if val is not _MISSING:
            merged_data[key] = val

    candidate_record = {'id': rid, 'written_at': _fresh_timestamp(all_parents), 'kind': kind, 'data': merged_data}
    if _is_nexus_forbidden(candidate_record, active_stores, deps):
        return None
    try:
        deps.validate_current_data(kind, merged_data)
        deps.validate_registry_record(candidate_record, project_id)
        envelope = deps.combine_history(candidate_record, tips, 'Merge compatible concurrent changes')
        deps.validate_project_envelope(envelope, project_id, strict_current=True)
        for parent in all_parents:
            deps.accept_change(parent, envelope)
        return envelope
    except ValueError:
        return None


def _validate_winner(winner, parents, project_id, stores, deps, *, is_choice=False):
    """Validate candidate winning envelope; return (reason, detail) on failure else None."""
    if _is_nexus_forbidden(winner['record'], stores, deps):
        return 'nexus_only_record', 'profile and address registries may only be synced in the configured Nexus'
    try:
        deps.validate_project_envelope(winner, project_id, strict_current=True)
        reg_type = deps.validate_registry_record(winner['record'], project_id)
        for parent in parents:
            deps.validate_registry_change(winner['record'], parent['record'], reg_type, preserve=False)
            deps.accept_change(parent, winner)
        return None
    except deps.TaxonomyError as exc:
        return ('invalid_choice' if is_choice else 'unconverted_record'), str(exc)
    except ValueError as exc:
        if is_choice:
            msg = str(exc)
            reason = 'registry_conflict' if 'registry' in msg.lower() or 'slug' in msg.lower() else 'invalid_choice'
            return reason, msg
        return 'invalid_record', str(exc)


def _conflict_entry(rid, reason, detail, store_order, envelopes_by_store, deps):
    versions = []
    kinds = set()
    for sid in store_order:
        env = envelopes_by_store[sid].get(rid)
        if env is None:
            continue
        rec = env['record']
        kind = 'erased' if rec.get('erased') else rec.get('kind', 'unknown')
        kinds.add(kind)
        versions.append({
            'workspace_id': sid,
            'revision': deps.digest(env),
            'kind': kind,
            'written_at': rec['written_at'],
            'data': None if rec.get('erased') else rec.get('data'),
            'summary': deps.summarize(env)['summary'],
        })
    return {
        'id': rid,
        'kind': next(iter(kinds)) if len(kinds) == 1 else ('unknown' if not kinds else 'mixed'),
        'reason': reason,
        'detail': detail,
        'versions': versions,
    }


class _Groups:
    def __init__(self, keys):
        self.parents = {k: k for k in keys}

    def root(self, key):
        while key != self.parents[key]:
            self.parents[key] = self.parents[self.parents[key]]
            key = self.parents[key]
        return key

    def join(self, first, second):
        if first in self.parents and second in self.parents:
            self.parents[self.root(second)] = self.root(first)

    def ordered(self):
        groups = {}
        for key in self.parents:
            groups.setdefault(self.root(key), []).append(key)
        return list(groups.values())


def _plan_task_id(record):
    if record.get('kind') == 'plan':
        target = record.get('data', {}).get('task_id')
        if isinstance(target, str):
            return target
    return None


def _check_dependencies_and_batch(
    resolved,
    store_order,
    stores,
    indexes,
    tokens,
    envelopes_by_store,
    conflicts,
    deps,
):
    """Validate plan/task referential integrity, evict broken items to conflicts, and batch atomically."""
    retyped_candidates = {
        rid for rid, env in resolved.items()
        if env['record'].get('kind', 'erased') not in ('task', 'erased')
        and any(indexes[sid].get(rid, {}).get('kind') == 'task' for sid in store_order)
    }
    existing_plans = {}
    if retyped_candidates:
        for sid in store_order:
            plan_ids = [
                pid for pid, item in indexes[sid].items()
                if item.get('kind') == 'plan' and pid not in envelopes_by_store[sid]
            ]
            erased_anywhere = {
                pid for pid in plan_ids
                if any(indexes[other].get(pid, {}).get('kind') == 'erased' for other in store_order)
            }
            readable = [pid for pid in plan_ids if pid not in erased_anywhere]
            if readable:
                envelopes_by_store[sid].update(
                    _read_store_records(stores[sid], readable, indexes[sid], tokens[sid], deps)
                )
            for pid, item in indexes[sid].items():
                if item.get('kind') != 'plan':
                    continue
                if pid in erased_anywhere:
                    existing_plans[(sid, pid)] = 'erased'
                else:
                    env = envelopes_by_store[sid].get(pid)
                    existing_plans[(sid, pid)] = _plan_task_id(env['record']) if env is not None else None

    while True:
        evicted = []
        for rid, env in list(resolved.items()):
            rec = env['record']
            target_kind = 'erased' if rec.get('erased') else rec.get('kind')
            if target_kind == 'plan':
                tid = _plan_task_id(rec)
                for sid in store_order:
                    if indexes[sid].get(rid, {}).get('digest') == deps.digest(env):
                        continue
                    t_kind = (
                        ('erased' if resolved[tid]['record'].get('erased') else resolved[tid]['record'].get('kind'))
                        if tid in resolved
                        else indexes[sid].get(tid, {}).get('kind')
                    )
                    if t_kind != 'task':
                        evicted.append((rid, 'dependency_conflict', 'plan.task_id must name an existing task in this project'))
                        break
            elif target_kind not in ('task', 'erased'):
                for sid in store_order:
                    if indexes[sid].get(rid, {}).get('kind') != 'task':
                        continue
                    if indexes[sid].get(rid, {}).get('digest') == deps.digest(env):
                        continue
                    blocked = any(
                        psid == sid
                        and old_tid in (rid, 'erased')
                        and not (
                            pid in resolved
                            and (resolved[pid]['record'].get('erased') or _plan_task_id(resolved[pid]['record']) != rid)
                        )
                        for (psid, pid), old_tid in existing_plans.items()
                    )
                    if blocked:
                        evicted.append((rid, 'dependency_conflict', 'cannot retype a task while an existing plan names it'))
                        break
        if not evicted:
            break
        for rid, reason, detail in evicted:
            if rid in resolved:
                del resolved[rid]
                conflicts[rid] = _conflict_entry(rid, reason, detail, store_order, envelopes_by_store, deps)

    groups = _Groups(sorted(resolved))
    for rid, env in resolved.items():
        tid = _plan_task_id(env['record'])
        if tid in resolved:
            groups.join(tid, rid)
        for (_, pid), old_tid in existing_plans.items():
            if old_tid == rid and pid in resolved:
                groups.join(rid, pid)

    # Bound each batch's total envelope bytes by CloudStore's apply limit (1 MiB), which also
    # keeps RemoteStore proxy payloads well below their 8 MiB transport cap.
    header_bytes = _apply_header_bytes(deps)
    max_apply_bytes = deps.request_limit(_APPLY_ROUTE)
    batches, current, size, count = [], [], header_bytes, 0

    for group in groups.ordered():
        entries = [resolved[rid] for rid in group]
        g_count = len(entries)
        weight = sum(len(deps.canonical(e).encode('utf-8')) for e in entries) + max(g_count - 1, 0)
        if g_count > deps.MAX_BATCH or header_bytes + weight > max_apply_bytes:
            for rid in group:
                del resolved[rid]
                conflicts[rid] = _conflict_entry(
                    rid, 'batch_limit_exceeded',
                    'record or atomic dependency group exceeds batch transport limits',
                    store_order, envelopes_by_store, deps,
                )
            continue
        if current and (len(current) + g_count > deps.MAX_BATCH or size + weight + bool(count and g_count) > max_apply_bytes):
            batches.append(current)
            current, size, count = [], header_bytes, 0
        current.extend(group)
        size += weight + bool(count and g_count)
        count += g_count

    if current:
        batches.append(current)
    return batches


def _validate_apply_result(res, expected_ids, old_token):
    if not isinstance(res, dict):
        return False
    token, changed = res.get('token'), res.get('changed')
    if not isinstance(token, str) or not isinstance(changed, list):
        return False
    expected_set = set(expected_ids)
    return (
        len(changed) == len(expected_set)
        and set(changed) == expected_set
        and bool(expected_set) == (token != old_token)
    )


def _verify_store(store, expected_token, expected_digests, *, full, is_cloud, deps):
    if full:
        inv = (
            store.inventory_at(expected_token)
            if is_cloud and hasattr(store, 'inventory_at')
            else store.inventory()
        )
        idx = _by_id(inv)
        if inv['token'] != expected_token:
            return False, 'view_conflict'
        if {rid: item['digest'] for rid, item in idx.items()} != expected_digests:
            return False, 'digest_mismatch'
        return True, None
    store.read([], expected_token)
    return True, None


def synchronize(cloud, workspaces, *, mode='reconcile', choices=None, progress=None) -> dict:
    """Multi-way reconcile or incremental sync across cloud and available workspaces."""
    deps = _deps()
    if mode not in ('reconcile', 'sync'):
        raise ValueError("mode must be 'reconcile' or 'sync'")
    if progress is not None and not callable(progress):
        raise ValueError('progress must be callable')
    if not isinstance(workspaces, dict):
        raise ValueError('workspaces must be a dict mapping workspace_id to adapter')

    project_id = deps.record_uuid(getattr(cloud, 'project_id', None))
    ws_ids = sorted(workspaces.keys())
    for ws_id in ws_ids:
        if not isinstance(ws_id, str) or not ws_id.strip():
            raise ValueError('workspace_id must be a nonblank string')
        if ws_id == 'cloud':
            raise ValueError("workspace_id 'cloud' is reserved")
        ws_pid = getattr(workspaces[ws_id], 'project_id', None)
        if ws_pid is not None and deps.record_uuid(ws_pid) != project_id:
            raise ValueError(f'workspace {ws_id} belongs to a different project')

    parsed_choices = _validate_choice_schema(choices, deps)
    _emit(progress, {
        'phase': 'inspect', 'status': 'running', 'mode': mode,
        'project_id': project_id, 'workspace_count': len(ws_ids),
    })

    errors = []
    ws_state = {
        ws_id: {'status': 'pending', 'pending': None, 'token': None, 'applied': [], 'error': None}
        for ws_id in ws_ids
    }
    had_partial_error = False
    had_uncertain = False
    uncertain_ids = []

    active_ws, ws_indexes, ws_tokens = {}, {}, {}

    def fail_ws(ws_id, phase, exc, *, remove_from_active=True, uncertain=False, operation=None):
        nonlocal had_partial_error, had_uncertain
        code = _error_code(exc, deps, default='outcome_unknown' if uncertain else 'store_error')
        is_uncertain = uncertain and (code in _UNCERTAIN_CODES or isinstance(exc, (OSError, sqlite3.Error)))
        ws_state[ws_id]['status'] = 'uncertain' if is_uncertain else ('stale' if code == 'view_conflict' else 'error')
        ws_state[ws_id]['error'] = code
        detail = exc.detail if isinstance(exc, deps.MemoryClientError) else str(exc)
        if operation:
            detail = f'{operation}: {detail}' if detail else operation
        errors.append({'workspace_id': ws_id, 'phase': phase, 'code': code, 'detail': detail or code})
        had_partial_error = True
        if is_uncertain:
            had_uncertain = True
        if remove_from_active:
            active_ws.pop(ws_id, None)
            ws_indexes.pop(ws_id, None)
            ws_tokens.pop(ws_id, None)
        return is_uncertain

    # Step 1: Deliver redaction markers and acquire pinned snapshots for cloud + available workspaces.
    for ws_id in ws_ids:
        ws = workspaces[ws_id]
        replica = getattr(ws, 'replica', None)
        if replica is not None:
            try:
                replica.receive(ws, cloud)
            except Exception as exc:
                fail_ws(ws_id, 'inspect', exc, operation='Cloud marker check')
                continue
        try:
            inv = ws.inventory()
            ws_indexes[ws_id] = _by_id(inv)
            ws_tokens[ws_id] = inv['token']
            ws_state[ws_id]['token'] = inv['token']
            active_ws[ws_id] = ws
        except Exception as exc:
            fail_ws(ws_id, 'inspect', exc)

    cloud_inv = cloud.inventory()
    cloud_index = _by_id(cloud_inv)
    cloud_token = cloud_inv['token']

    for ws_id in list(active_ws):
        ws = active_ws[ws_id]
        try:
            ws.read([], ws_tokens[ws_id])
        except Exception as exc:
            if isinstance(exc, deps.StaleView):
                try:
                    inv = ws.inventory()
                    ws_indexes[ws_id] = _by_id(inv)
                    ws_tokens[ws_id] = inv['token']
                    ws_state[ws_id]['token'] = inv['token']
                    cloud.read([], cloud_token)
                    ws.read([], ws_tokens[ws_id])
                    continue
                except Exception as retry_exc:
                    exc = retry_exc
            fail_ws(ws_id, 'inspect', exc)

    # Step 2: Drain approved legacy handoffs via the existing cloud handoff protocol.
    _emit(progress, {'phase': 'handoffs', 'status': 'running', 'project_id': project_id})
    handoffs, cloud_token, handoff_changed_cloud, routing_token = _drain_handoffs(
        cloud, project_id, cloud_index, cloud_token, active_ws, ws_indexes, ws_tokens, deps,
    )
    if handoffs['status'] == 'pending':
        had_partial_error = True
        if handoffs.get('awaiting_verification', 0) > 0:
            had_uncertain = True
    _emit(progress, {
        'phase': 'handoffs',
        'status': handoffs['status'],
        'project_id': project_id,
        'delivered': handoffs['delivered'],
        'conflict_count': handoffs['conflicts'],
    })

    if handoff_changed_cloud:
        for ws_id in list(active_ws):
            try:
                active_ws[ws_id].read([], ws_tokens[ws_id])
            except Exception as exc:
                fail_ws(ws_id, 'handoffs', exc)

    store_order = ['cloud', *sorted(active_ws)]
    stores = {'cloud': cloud, **active_ws}
    indexes = {'cloud': cloud_index, **ws_indexes}
    tokens = {'cloud': cloud_token, **ws_tokens}

    all_ids = sorted(set().union(*(idx.keys() for idx in indexes.values())))
    offline_only_choices = {}
    for rid, choice in parsed_choices.items():
        if rid not in all_ids:
            offline = _choice_offline_stores(choice, ws_ids, active_ws, indexes)
            if offline:
                offline_only_choices[rid] = (
                    'offline_competitor',
                    f"cannot resolve while store(s) unavailable: {', '.join(offline)}",
                )
            else:
                raise ValueError(f'choice references unknown record: {rid}')

    differing_ids = [
        rid for rid in all_ids
        if len({indexes[sid].get(rid, {}).get('digest') for sid in store_order}) > 1
        or None in {indexes[sid].get(rid, {}).get('digest') for sid in store_order}
        or rid in parsed_choices
    ]

    _emit(progress, {
        'phase': 'analyze', 'status': 'running', 'project_id': project_id,
        'total': len(all_ids), 'different': len(differing_ids),
    })

    # Step 3: Batch-read envelopes for differing records (never disclosing live counterparts of erasures).
    erased_ids = {
        rid for rid in differing_ids
        if any(indexes[sid].get(rid, {}).get('kind') == 'erased' for sid in store_order)
    }
    envelopes_by_store = {sid: {} for sid in store_order}

    for sid in list(store_order):
        wanted = [
            rid for rid in differing_ids
            if rid in indexes[sid] and (rid not in erased_ids or indexes[sid][rid].get('kind') == 'erased')
        ]
        if not wanted:
            continue
        try:
            envelopes_by_store[sid] = _read_store_records(stores[sid], wanted, indexes[sid], tokens[sid], deps)
        except Exception as exc:
            code = _error_code(exc, deps)
            if sid == 'cloud':
                errors.append({'workspace_id': 'cloud', 'phase': 'read', 'code': code, 'detail': str(exc)})
                return _finalize_result(
                    mode=mode, project_id=project_id, cloud_token=tokens['cloud'], verified=False,
                    ws_ids=ws_ids, ws_state=ws_state, active_ws=active_ws, indexes=indexes,
                    conflicts={}, applied_cloud=[], merged_ids=[], resolved_choice_ids=[],
                    erased_applied_ids=[], handoffs=handoffs, routing={'status': 'skipped'},
                    errors=errors, uncertain_ids=uncertain_ids, had_partial_error=True,
                    had_uncertain=had_uncertain, progress=progress,
                )
            fail_ws(sid, 'read', exc)
            store_order.remove(sid)
            stores.pop(sid, None)
            indexes.pop(sid, None)
            tokens.pop(sid, None)
            envelopes_by_store.pop(sid, None)

    differing_ids = [
        rid for rid in differing_ids
        if len({indexes[sid].get(rid, {}).get('digest') for sid in store_order}) > 1
        or None in {indexes[sid].get(rid, {}).get('digest') for sid in store_order}
        or rid in parsed_choices
    ]
    erased_ids = {
        rid for rid in differing_ids
        if any(indexes[sid].get(rid, {}).get('kind') == 'erased' for sid in store_order)
    }

    # Step 4: Resolve each differing record.
    resolved = {}
    conflicts = {
        rid: _conflict_entry(rid, reason, detail, store_order, envelopes_by_store, deps)
        for rid, (reason, detail) in offline_only_choices.items()
    }
    merged_ids = []
    resolved_choice_ids = []
    erased_propagated_ids = []

    for rid in differing_ids:
        choice = parsed_choices.get(rid)
        if rid in erased_ids:
            markers = [
                envelopes_by_store[sid][rid]
                for sid in store_order
                if rid in envelopes_by_store[sid] and envelopes_by_store[sid][rid]['record'].get('erased')
            ]
            winner = min(
                markers,
                key=lambda e: (
                    datetime.fromisoformat(e['record']['written_at']).astimezone(timezone.utc),
                    e['record']['written_at'],
                    deps.digest(e),
                ),
            )
            if choice is not None:
                if choice['merge']:
                    raise ValueError(f'erased record {rid} cannot be restored')
                pre_fail = _check_choice_preconditions(rid, choice, ws_ids, active_ws, indexes)
                if pre_fail is not None:
                    conflicts[rid] = _conflict_entry(rid, pre_fail[0], pre_fail[1], store_order, envelopes_by_store, deps)
                    continue
                chosen_item = indexes.get(choice['workspace_id'], {}).get(rid)
                if chosen_item is None or chosen_item.get('kind') != 'erased':
                    raise ValueError(f'erased record {rid} cannot be restored')
                if chosen_item['digest'] != choice['revision']:
                    conflicts[rid] = _conflict_entry(
                        rid, 'choice_revision_mismatch',
                        'chosen erasure revision no longer matches the store',
                        store_order, envelopes_by_store, deps,
                    )
                    continue
                resolved_choice_ids.append(rid)
            resolved[rid] = winner
            erased_propagated_ids.append(rid)
            continue

        present = {sid: envelopes_by_store[sid][rid] for sid in store_order if rid in envelopes_by_store[sid]}
        parents = list(present.values())
        if not parents:
            if choice is not None:
                pre_fail = _check_choice_preconditions(rid, choice, ws_ids, active_ws, indexes)
                if pre_fail is not None:
                    conflicts[rid] = _conflict_entry(rid, pre_fail[0], pre_fail[1], store_order, envelopes_by_store, deps)
            continue

        if choice is not None:
            pre_fail = _check_choice_preconditions(rid, choice, ws_ids, active_ws, indexes)
            if pre_fail is not None:
                conflicts[rid] = _conflict_entry(rid, pre_fail[0], pre_fail[1], store_order, envelopes_by_store, deps)
                continue

            unique_parents = list({deps.digest(p): p for p in parents}.values())
            choice_tips = [
                env for env in unique_parents
                if not any(other is not env and _covers(other, [env], deps) for other in unique_parents)
            ]
            if choice['merge']:
                if choice['workspace_id'] != 'merge' and choice['revision'] is not None:
                    c_ws = choice['workspace_id']
                    if c_ws not in present or deps.digest(present[c_ws]) != choice['revision']:
                        conflicts[rid] = _conflict_entry(
                            rid, 'choice_revision_mismatch',
                            f'revision on {c_ws} changed since conflict was inspected',
                            store_order, envelopes_by_store, deps,
                        )
                        continue
                try:
                    deps.validate_current_data(choice['kind'], choice['data'])
                except ValueError as exc:
                    conflicts[rid] = _conflict_entry(rid, 'invalid_choice', str(exc), store_order, envelopes_by_store, deps)
                    continue
                matches = [
                    p for p in parents
                    if p['record']['kind'] == choice['kind']
                    and deps.digest(p['record']['data']) == deps.digest(choice['data'])
                ]
                source = next((p for p in matches if _covers(p, parents, deps)), matches[0] if matches else None)
                if source is None:
                    source = {
                        'record': {
                            'id': rid, 'written_at': _fresh_timestamp(parents),
                            'kind': choice['kind'], 'data': choice['data'],
                        },
                        'history': [],
                    }
                winner = (
                    source if _covers(source, parents, deps)
                    else deps.combine_history(source['record'], choice_tips, choice['reason'])
                )
            else:
                c_ws = choice['workspace_id']
                chosen_env = present.get(c_ws)
                if chosen_env is None or deps.digest(chosen_env) != choice['revision']:
                    conflicts[rid] = _conflict_entry(
                        rid, 'choice_revision_mismatch',
                        f'chosen revision on {c_ws} does not match current store state',
                        store_order, envelopes_by_store, deps,
                    )
                    continue
                winner = (
                    chosen_env if _covers(chosen_env, parents, deps)
                    else deps.combine_history(chosen_env['record'], choice_tips, choice['reason'])
                )

            err = _validate_winner(winner, parents, project_id, stores, deps, is_choice=True)
            if err is not None:
                conflicts[rid] = _conflict_entry(rid, err[0], err[1], store_order, envelopes_by_store, deps)
                continue
            resolved[rid] = winner
            resolved_choice_ids.append(rid)
            continue

        unique_envs = list({deps.digest(env): env for env in parents}.values())

        # Case 4a: Absent propagation or 4b: linear fast-forward.
        candidate = unique_envs[0] if len(unique_envs) == 1 else next(
            (env for env in unique_envs if _covers(env, unique_envs, deps)), None
        )
        if candidate is not None:
            err = _validate_winner(candidate, parents, project_id, stores, deps)
            if err is not None:
                conflicts[rid] = _conflict_entry(rid, err[0], err[1], store_order, envelopes_by_store, deps)
                continue
            resolved[rid] = candidate
            continue

        tips = [
            env for env in unique_envs
            if not any(other is not env and _covers(other, [env], deps) for other in unique_envs)
        ]

        # Case 4c: Identical current kind + data across tips, differing only in history.
        if len({(t['record']['kind'], deps.canonical(t['record']['data'])) for t in tips}) == 1:
            cloud_env = present.get('cloud')
            chosen_tip = (
                cloud_env if cloud_env is not None and any(deps.digest(t) == deps.digest(cloud_env) for t in tips)
                else min(tips, key=lambda e: (e['record']['written_at'], deps.digest(e)))
            )
            try:
                winner = deps.combine_history(
                    chosen_tip['record'], tips, 'Merge identical record versions with divergent histories',
                )
            except ValueError as exc:
                conflicts[rid] = _conflict_entry(rid, 'invalid_record', str(exc), store_order, envelopes_by_store, deps)
                continue
            err = _validate_winner(winner, parents, project_id, stores, deps)
            if err is not None:
                conflicts[rid] = _conflict_entry(rid, err[0], err[1], store_order, envelopes_by_store, deps)
                continue
            resolved[rid] = winner
            merged_ids.append(rid)
            continue

        # Case 4d: Compatible incremental N-way merge.
        merged = _try_compatible_merge(rid, tips, parents, project_id, stores, deps)
        if merged is not None:
            resolved[rid] = merged
            merged_ids.append(rid)
            continue

        # Case 4e: Genuine conflict requiring explicit owner choice.
        if len({t['record']['kind'] for t in tips}) > 1:
            reason, detail = 'kind_mismatch', 'concurrent edits changed the record kind incompatibly'
        elif any(deps.registry_type(t['record']['kind'], t['record']['data']) for t in tips):
            reason, detail = 'registry_conflict', 'conflicting address registry assignments require explicit resolution'
        else:
            reason, detail = 'divergent_edits', 'incompatible concurrent edits across stores require explicit resolution'
        conflicts[rid] = _conflict_entry(rid, reason, detail, store_order, envelopes_by_store, deps)

    # Step 5: Check task/plan dependencies and schedule atomic batches.
    batches = _check_dependencies_and_batch(
        resolved, store_order, stores, indexes, tokens, envelopes_by_store, conflicts, deps,
    )

    expected_digests = {
        sid: {rid: item['digest'] for rid, item in indexes[sid].items()}
        for sid in store_order
    }
    applied_cloud = []
    completed_batch_ids = set()
    routing_touched = handoff_changed_cloud
    resolved_choice_set = set(resolved_choice_ids)
    cloud_apply_failed = False

    # Step 6: Conditional writes (cloud first, then each active workspace).
    _emit(progress, {
        'phase': 'apply', 'status': 'running', 'project_id': project_id,
        'completed_batches': 0, 'total_batches': len(batches), 'applied': 0,
    })

    for batch_idx, batch_ids in enumerate(batches, start=1):
        # For any batch containing explicit conflict resolutions, re-verify every active workspace
        # token immediately before mutating cloud so a concurrent sibling edit never gets overwritten.
        if any(rid in resolved_choice_set for rid in batch_ids):
            sibling_changed = False
            for ws_id in list(active_ws):
                try:
                    active_ws[ws_id].read([], tokens[ws_id])
                except Exception as exc:
                    fail_ws(ws_id, 'apply', exc, remove_from_active=True)
                    sibling_changed = True
            if sibling_changed:
                cloud_apply_failed = True
                break

        cloud_changes = [
            resolved[rid] for rid in batch_ids
            if indexes['cloud'].get(rid, {}).get('digest') != deps.digest(resolved[rid])
        ]
        if cloud_changes:
            cloud_change_ids = [e['record']['id'] for e in cloud_changes]
            try:
                res = cloud.apply(cloud_changes, tokens['cloud'])
                if not _validate_apply_result(res, cloud_change_ids, tokens['cloud']):
                    raise deps.MemoryClientError('outcome_unknown')
            except Exception as exc:
                code = _error_code(exc, deps, default='outcome_unknown')
                errors.append({'workspace_id': 'cloud', 'phase': 'apply', 'code': code, 'detail': str(exc)})
                had_partial_error = True
                cloud_apply_failed = True
                if code in _UNCERTAIN_CODES or isinstance(exc, (OSError, sqlite3.Error)):
                    had_uncertain = True
                    uncertain_ids.extend(cloud_change_ids)
                break
            tokens['cloud'] = res['token']
            for env in cloud_changes:
                rid = env['record']['id']
                item = deps.summarize(env)
                indexes['cloud'][rid] = item
                expected_digests['cloud'][rid] = item['digest']
                envelopes_by_store['cloud'][rid] = env
                applied_cloud.append(rid)
                if item.get('kind') in ('brief', 'entity', 'erased'):
                    routing_touched = True
        else:
            try:
                cloud.read([], tokens['cloud'])
            except Exception as exc:
                code = _error_code(exc, deps)
                errors.append({'workspace_id': 'cloud', 'phase': 'apply', 'code': code, 'detail': str(exc)})
                had_partial_error = True
                cloud_apply_failed = True
                break

        completed_batch_ids.update(batch_ids)

        for ws_id in list(active_ws):
            ws_changes = [
                resolved[rid] for rid in batch_ids
                if indexes[ws_id].get(rid, {}).get('digest') != deps.digest(resolved[rid])
            ]
            if not ws_changes:
                continue
            ws_change_ids = [e['record']['id'] for e in ws_changes]
            try:
                res = active_ws[ws_id].apply(ws_changes, tokens[ws_id])
                if not _validate_apply_result(res, ws_change_ids, tokens[ws_id]):
                    raise deps.MemoryClientError('outcome_unknown')
            except Exception as exc:
                is_uncertain = fail_ws(ws_id, 'apply', exc, remove_from_active=True, uncertain=True)
                if is_uncertain:
                    uncertain_ids.extend(ws_change_ids)
                continue
            tokens[ws_id] = res['token']
            ws_state[ws_id]['token'] = res['token']
            for env in ws_changes:
                rid = env['record']['id']
                item = deps.summarize(env)
                indexes[ws_id][rid] = item
                expected_digests[ws_id][rid] = item['digest']
                envelopes_by_store[ws_id][rid] = env
                ws_state[ws_id]['applied'].append(rid)

        _emit(progress, {
            'phase': 'apply', 'status': 'running', 'project_id': project_id,
            'completed_batches': batch_idx, 'total_batches': len(batches),
            'applied': len(applied_cloud) + sum(len(ws_state[w]['applied']) for w in ws_ids),
        })

    # Step 7: Refresh routing projection when handoffs are supported and warranted.
    if handoffs['status'] == 'not_supported':
        routing = {'status': 'not_supported'}
    elif had_uncertain or had_partial_error:
        routing = {'status': 'skipped'}
    elif routing_token is not None and routing_token == tokens['cloud']:
        routing = {'status': 'current'}
    elif mode == 'reconcile' or routing_touched or routing_token is not None:
        routing = _publish_routing(
            cloud, indexes['cloud'], tokens['cloud'],
            {w: indexes[w] for w in active_ws},
            envelopes_by_store['cloud'],
            deps,
        )
    else:
        routing = {'status': 'skipped'}

    # Step 8: Post-apply verification of reachable counterparts (never bypass uncertainty
    # or claim global coverage when any replica is unavailable or failed).
    _emit(progress, {'phase': 'verify', 'status': 'running', 'project_id': project_id})
    cloud_verified = False
    ws_verified = set()
    if not had_uncertain and not cloud_apply_failed:
        full_verify = (
            mode == 'reconcile'
            or bool(applied_cloud)
            or any(ws_state[w]['applied'] for w in ws_ids)
            or handoff_changed_cloud
        )
        try:
            ok, err_code = _verify_store(
                cloud, tokens['cloud'], expected_digests['cloud'],
                full=full_verify, is_cloud=True, deps=deps,
            )
            if ok:
                cloud_verified = True
            else:
                had_partial_error = True
                errors.append({'workspace_id': 'cloud', 'phase': 'verify', 'code': err_code, 'detail': 'cloud state changed during verification'})
        except Exception as exc:
            had_partial_error = True
            errors.append({'workspace_id': 'cloud', 'phase': 'verify', 'code': _error_code(exc, deps), 'detail': str(exc)})

        if cloud_verified:
            for ws_id in list(active_ws):
                try:
                    ok, err_code = _verify_store(
                        active_ws[ws_id], tokens[ws_id], expected_digests[ws_id],
                        full=full_verify, is_cloud=False, deps=deps,
                    )
                    if ok:
                        ws_verified.add(ws_id)
                    else:
                        had_partial_error = True
                        ws_state[ws_id]['status'] = 'stale' if err_code == 'view_conflict' else 'uncertain'
                        ws_state[ws_id]['error'] = err_code
                        errors.append({'workspace_id': ws_id, 'phase': 'verify', 'code': err_code, 'detail': 'workspace state changed during verification'})
                except Exception as exc:
                    fail_ws(ws_id, 'verify', exc, remove_from_active=False)

    verified = bool(
        cloud_verified
        and not had_uncertain
        and not had_partial_error
        and len(ws_verified) == len(ws_ids)
    )

    return _finalize_result(
        mode=mode,
        project_id=project_id,
        cloud_token=tokens['cloud'],
        verified=verified,
        cloud_verified=cloud_verified,
        ws_verified=ws_verified,
        ws_ids=ws_ids,
        ws_state=ws_state,
        active_ws=active_ws,
        indexes=indexes,
        conflicts=conflicts,
        applied_cloud=applied_cloud,
        merged_ids=[rid for rid in merged_ids if rid in completed_batch_ids],
        resolved_choice_ids=[rid for rid in resolved_choice_ids if rid in completed_batch_ids],
        erased_applied_ids=[rid for rid in erased_propagated_ids if rid in completed_batch_ids],
        handoffs=handoffs,
        routing=routing,
        errors=errors,
        uncertain_ids=uncertain_ids,
        had_partial_error=had_partial_error,
        had_uncertain=had_uncertain,
        progress=progress,
    )


def _finalize_result(
    *,
    mode,
    project_id,
    cloud_token,
    verified,
    ws_ids,
    ws_state,
    active_ws,
    indexes,
    conflicts,
    applied_cloud,
    merged_ids,
    resolved_choice_ids,
    erased_applied_ids,
    handoffs,
    routing,
    errors,
    uncertain_ids,
    had_partial_error,
    had_uncertain,
    progress,
    cloud_verified=False,
    ws_verified=(),
):
    cloud_idx = indexes['cloud']
    workspace_reports = []
    handoffs_ok = handoffs.get('status') != 'pending'
    for ws_id in ws_ids:
        state = ws_state[ws_id]
        ws_idx = indexes.get(ws_id)
        if ws_idx is not None:
            keys = set(cloud_idx) | set(ws_idx)
            pending = sum(cloud_idx.get(rid, {}).get('digest') != ws_idx.get(rid, {}).get('digest') for rid in keys)
            pending += sum(
                1 for rid, c in conflicts.items()
                if any(v['workspace_id'] == ws_id for v in c['versions'])
                and cloud_idx.get(rid, {}).get('digest') == ws_idx.get(rid, {}).get('digest')
            )
            state['pending'] = pending
            if state['error'] is None:
                if (
                    pending == 0
                    and cloud_verified
                    and ws_id in ws_verified
                    and not had_uncertain
                    and handoffs_ok
                    and ws_id in active_ws
                ):
                    state['status'] = 'synced'
                elif conflicts:
                    state['status'] = 'conflict'
                else:
                    state['status'] = 'pending'
        workspace_reports.append({
            'id': ws_id,
            'status': state['status'],
            'pending': state['pending'],
            'token': state['token'],
            'applied': len(state['applied']),
            'error': state['error'],
        })

    conflict_list = [conflicts[rid] for rid in sorted(conflicts)]
    any_ws_pending = any(w['pending'] is None or w['pending'] > 0 or w['status'] != 'synced' for w in workspace_reports)

    if had_uncertain or had_partial_error or not verified or handoffs.get('status') == 'pending':
        overall = 'partial'
    elif conflict_list:
        overall = 'conflict'
    elif not ws_ids:
        overall = 'cloud_current'
    elif not any_ws_pending:
        overall = 'synced'
    else:
        overall = 'partial'

    result = {
        'status': overall,
        'mode': mode,
        'project_id': project_id,
        'cloud_token': cloud_token,
        'verified': verified,
        'workspaces': workspace_reports,
        'conflicts': conflict_list,
        'applied': {
            'cloud': list(applied_cloud),
            'workspaces': {ws_id: list(ws_state[ws_id]['applied']) for ws_id in ws_ids},
            'merged': sorted(set(merged_ids)),
            'resolved': sorted(set(resolved_choice_ids)),
            'erased': sorted(set(erased_applied_ids)),
        },
        'handoffs': handoffs,
        'routing': routing,
        'errors': errors,
        'uncertain_ids': sorted(set(uncertain_ids)),
    }
    _emit(progress, {
        'phase': 'complete',
        'status': overall,
        'project_id': project_id,
        'verified': verified,
        'conflict_count': len(conflict_list),
        'applied_cloud': len(applied_cloud),
    })
    return result

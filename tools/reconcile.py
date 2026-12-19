"""Project-scoped helpers for the reconcile skill. No session, background loop or sync cursor."""
from __future__ import annotations

from collections import OrderedDict
from datetime import datetime
from pathlib import Path
import stat
from typing import NamedTuple
from uuid import UUID, uuid4

from tools.address_registry import registry_id, registry_type, validate_registry_change, validate_registry_record
from tools.project import ProjectError, load_project, project_label
from tools.reconcile_records import (
    TaxonomyError, brief_id, combine_history, digest, make_change, profile_id, tombstone,
    validate_current_data, validate_project_envelope,
)
from tools.reconcile_local import StaleView
from tools.team_policy import require_reconcile_leader


def select_project(cwd: str | Path, home: Path, *, use_nexus=False) -> dict | None:
    from tools.coordination import require_portfolio_attachment
    from tools.nexus import NEXUS_LABEL, load_nexus

    folder = Path(cwd).expanduser()
    if not folder.is_absolute() or not folder.is_dir():
        raise ProjectError('supply an absolute workspace directory')
    folder = folder.resolve()
    selected = load_nexus(home)
    if use_nexus:
        if not selected or 'invalid' in selected:
            raise ProjectError('Nexus is not configured for this installation')
        root = Path(selected['root'])
        require_portfolio_attachment(root)
    else:
        from tools.project_switch import barrier_path
        switching = home / 'runtime/project-switches'
        root = None
        for candidate in (folder, *folder.parents):
            if switching.exists() and barrier_path(home, candidate).exists():
                raise ProjectError('folder switch in progress; do not select an enclosing project')
            binding = candidate / '.maven/project.json'
            try:
                mode = binding.parent.lstat().st_mode
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(mode):
                raise ProjectError('project configuration directory is unsafe or a symlink')
            require_portfolio_attachment(candidate)
            try:
                binding_mode = binding.lstat().st_mode
            except FileNotFoundError:
                # A removed binding beside an existing record store is not an
                # untracked folder. Do not redirect its writes to an ancestor/Nexus.
                orphan = binding.parent / 'reconcile'
                if orphan.exists() or orphan.is_symlink():
                    raise ProjectError('local memory is missing its project binding')
            else:
                if not stat.S_ISREG(binding_mode):
                    raise ProjectError('project binding must be a regular file and not a symlink')
                root = candidate
                break
        if root is None:
            return None
    project = load_project(root)
    if project['schema'] != 2:
        raise ProjectError('legacy binding; review a project switch before using sessionless memory')
    is_nexus = bool(selected and selected.get('root') == str(root) and
                   all(selected.get(key) == project[key] for key in ('project_id', 'instance_id', 'recovery_epoch')))
    if use_nexus and not is_nexus:
        raise ProjectError('configured Nexus binding changed')
    return {'root': str(root), 'project_id': project['project_id'], 'mode': 'nexus' if is_nexus else 'project',
            'label': NEXUS_LABEL if is_nexus else project_label(root, project)}


def _by_id(inventory):
    return {item['id']: item for item in inventory['items']}


class ProposalCapture(NamedTuple):
    delivery_id: str
    sha256: str
    prior: dict | None  # From the same bound snapshot as the receipt/precondition check.
    expected_target: str | None  # None retains the legacy project-token guard.


class RecordCapture(NamedTuple):
    prior: dict | None
    versions: dict[str, str]


def local_write(store, expected_token, kind, data, reason, *, record_id=None, erase=False, proposal=None,
                conditional=None):
    if conditional is not None and (not record_id or proposal is not None):
        raise ValueError('record guard requires an explicit ordinary capture ID')
    if not erase:
        validate_current_data(kind, data)
    if kind == 'profile':
        if getattr(store, 'selection', {}).get('mode') != 'nexus':
            raise TaxonomyError('profile may only be written to the configured Nexus')
        reserved = profile_id(store.project_id)
        if record_id is not None and record_id != reserved:
            raise TaxonomyError('profile requires its reserved Nexus record ID')
        record_id = reserved
    typ = registry_type(kind, data)
    create_registry = typ and record_id is None
    if typ:
        if getattr(store, 'selection', {}).get('mode') != 'nexus':
            raise TaxonomyError('address registries may only be authored in the configured Nexus')
        if create_registry:
            record_id = registry_id(store.project_id, typ)
    if kind == 'brief' and not record_id:
        record_id = brief_id(store.project_id)
    if erase and (not record_id or kind is not None or data is not None):
        raise ValueError('erasure requires an existing exact ID and no kind or data')
    record_id = record_id or str(uuid4())
    snapshot = proposal or conditional
    prior = snapshot.prior if snapshot is not None else store.lookup(record_id, expected_token)
    if create_registry and prior:
        raise ValueError('address registry already exists; update it by exact record ID and token')
    if erase and prior is None:
        raise ValueError('unknown local record; read the affected record before erasing')
    if prior and prior['record'].get('erased') and not erase:
        raise ValueError('erased records cannot be restored')
    entry = (tombstone(prior, record_id=record_id) if erase else
             make_change(prior, kind, data, reason, record_id=record_id))
    if conditional is not None:
        result = store.apply([entry], expected_token, strict_current=True, expected_versions=conditional.versions)
    elif proposal is None:
        result = store.apply([entry], expected_token, strict_current=True)
    else:
        journal = (proposal.delivery_id, proposal.sha256 + ':' + digest(entry), [record_id])
        result = store.apply([entry], expected_token, strict_current=True, handoff=journal,
                             expected_target=proposal.expected_target)
    return {'status': 'local', 'id': record_id, **result, 'cloud_checked': False}


# Ephemeral in-process pinned snapshot cache (never persisted). Every cache hit still
# enforces marker-first delivery and verifies both live tokens before reusing entries.
_SNAPSHOT_CACHE: OrderedDict = OrderedDict()
_SNAPSHOT_CACHE_MAX = 4
_SNAPSHOT_ITEM_LIMIT = 50_000


def _snapshot_key(local, cloud, local_token, cloud_token):
    cfg = getattr(getattr(cloud, 'client', None), 'config', None) or {}
    cloud_scope = ((cfg.get('instance_id'), cfg.get('recovery_epoch')) if cfg
                   else (str(getattr(cloud, 'path', id(cloud))),))
    return (str(local.path), local.project_id, cloud_scope, local_token, cloud_token)


def _views(local, cloud, local_token=None, cloud_token=None, *, use_cache=False):
    require_reconcile_leader()
    # The signed marker-only route remains available even when ordinary project
    # access is forbidden. Never read/disclose either live inventory or upload a
    # reviewed payload before durably accepting this delivery.
    if local.replica is not None:
        local.replica.receive(local, cloud)
    if use_cache and local_token is not None and cloud_token is not None:
        key = _snapshot_key(local, cloud, local_token, cloud_token)
        cached = _SNAPSHOT_CACHE.get(key)
        if cached is not None:
            local.read([], local_token)
            cloud.read([], cloud_token)
            local.read([], local_token)
            _SNAPSHOT_CACHE.move_to_end(key)
            return {'token': local_token, 'items': list(cached[0])}, {'token': cloud_token, 'items': list(cached[1])}
    left = local.inventory()
    if local_token is not None and left['token'] != local_token:
        raise StaleView('local project changed; inspect again')
    right = (cloud.inventory_at(cloud_token) if cloud_token is not None and hasattr(cloud, 'inventory_at')
             else cloud.inventory())
    if cloud_token is not None and right['token'] != cloud_token:
        raise StaleView('cloud project changed; inspect again')
    # A matching local token on both sides of the cloud read proves that the snapshots coexisted.
    local.read([], left['token'])
    if len(left['items']) + len(right['items']) <= _SNAPSHOT_ITEM_LIMIT:
        key = _snapshot_key(local, cloud, left['token'], right['token'])
        _SNAPSHOT_CACHE[key] = (tuple(left['items']), tuple(right['items']))
        _SNAPSHOT_CACHE.move_to_end(key)
        while len(_SNAPSHOT_CACHE) > _SNAPSHOT_CACHE_MAX:
            _SNAPSHOT_CACHE.popitem(last=False)
    return left, right


def inspect_views(local, cloud, *, verify=False, after_id=None, limit=100, local_token=None, cloud_token=None,
                  include_agreed=False, use_cache=False, _expected_digests=None):
    if not 1 <= limit <= 200 or bool(local_token) != bool(cloud_token) or (after_id and not local_token):
        raise ValueError('invalid page or missing pinned view')
    left, right = _views(local, cloud, local_token, cloud_token,
                         use_cache=use_cache and not verify and local_token is not None and cloud_token is not None)
    a, b = _by_id(left), _by_id(right)
    inbox = None
    if after_id is None and hasattr(cloud, 'handoff') and (verify or not local_token and not cloud_token):
        from tools.reconcile_handoff import Inbox, publish
        inbox = Inbox(local, cloud, a, b, left['token'], right['token'])
        handoffs = inbox.drain()
        if inbox.reinspect:
            left, right = _views(local, cloud)
            a, b = _by_id(left), _by_id(right)
    keys = sorted(a.keys() | b.keys())
    def same(key):
        return key in a and key in b and a[key]['digest'] == b[key]['digest']
    different = sum(not same(key) for key in keys)
    result = {'project_id': local.project_id, 'local_token': left['token'], 'cloud_token': right['token'],
              'total': len(keys), 'different': different,
              'status': 'synced' if not different else 'review_required'}
    if inbox is not None:
        result['handoffs'] = handoffs
        if handoffs['status'] == 'not_supported':
            result['routing'] = {'status': 'not_supported'}
        else:
            result['routing'] = publish(local, cloud, left['token'], right['token'], a, b)
    if _expected_digests is not None:
        if (left['token'], right['token']) != (local_token, cloud_token):
            raise StaleView('Project changed during verification')
        expected_a, expected_b = _expected_digests
        if ({k: v['digest'] for k, v in a.items()} != expected_a
                or {k: v['digest'] for k, v in b.items()} != expected_b):
            raise StaleView('Unexpected project changes')
    if verify or not different and not include_agreed:
        return result
    if after_id is not None and after_id not in a and after_id not in b:
        raise ValueError('unknown inventory page boundary')
    remaining = [key for key in keys if after_id is None or key > after_id]
    def item(key):
        if same(key):
            return {'both': a[key]}
        # A marker bars disclosure of the stale counterpart, including its summary.
        if a.get(key, {}).get('kind') == 'erased' or b.get(key, {}).get('kind') == 'erased':
            return {'id': key, 'erased': True}
        return {'id': key, 'local': a.get(key), 'cloud': b.get(key)}
    return {**result, 'items': [item(key) for key in remaining[:limit]],
            'next_after_id': remaining[limit - 1] if len(remaining) > limit else None}


def _details(local, cloud, ids, a, b, local_token, cloud_token):
    if not 1 <= len(ids) <= 50 or len(set(ids)) != len(ids) or any(str(UUID(key)) != key for key in ids):
        raise ValueError('supply 1–50 distinct canonical record IDs')
    if any(key not in a and key not in b for key in ids):
        raise ValueError('unknown record in reviewed project')
    erased = {key for key in ids if a.get(key, {}).get('kind') == 'erased' or b.get(key, {}).get('kind') == 'erased'}
    def fetch(store, index, token):
        wanted = [key for key in ids if key in index and (key not in erased or index[key]['kind'] == 'erased')]
        records = store.read(wanted, token) if wanted else []
        by_id = {e['record']['id']: e for e in records}
        if by_id.keys() != set(wanted) or any(digest(e) != index[k]['digest'] for k, e in by_id.items()):
            raise StaleView('incomplete record snapshot')
        return by_id
    return fetch(local, a, local_token), fetch(cloud, b, cloud_token)


def read_details(local, cloud, ids, local_token, cloud_token, *, include_history=False):
    left, right = _views(local, cloud, local_token, cloud_token, use_cache=True)
    a, b = _details(local, cloud, ids, _by_id(left), _by_id(right), local_token, cloud_token)
    # Validate complete envelopes against the reviewed digests before projecting what the caller asked for.
    def visible(entry):
        return entry if include_history or entry is None else {'record': entry['record']}
    return {'status': 'review', 'records': [
        {'id': key, 'local': visible(a.get(key)), 'cloud': visible(b.get(key))} for key in ids]}


def _covers(entry, parents):
    """A previously accepted write may already contain the complete intended merge."""
    versions = {digest(h['record']) for h in entry['history']} | {digest(entry['record'])}
    entries = {digest(h) for h in entry['history']}
    return all(digest(p['record']) in versions and all(digest(h) in entries for h in p['history'])
               for p in parents)


def _resolve(local, cloud, choices, a, b, local_token, cloud_token):
    """Resolve this pinned read batch without writing either store."""
    local_entries, cloud_entries = _details(local, cloud, [c['id'] for c in choices], a, b, local_token, cloud_token)
    for choice in choices:
        key, take = choice['id'], choice['take']
        reason = choice.get('reason')
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 512:
            raise TaxonomyError('Each choice requires a nonblank reason of at most 512 characters')
        if take not in ('local', 'cloud', 'merge', 'erasure'):
            raise TaxonomyError('Choose local, cloud, merge, or an existing erasure')
        if ('kind' in choice or 'data' in choice) != (take == 'merge') or (
                take == 'merge' and not {'kind', 'data'} <= choice.keys()):
            raise TaxonomyError('Only merge choices supply both kind and data')
        parents = [entries[key] for entries in (local_entries, cloud_entries) if key in entries]
        markers = [entry for entry in parents if entry['record'].get('erased')]
        if markers:
            entry = min(markers, key=lambda e: (datetime.fromisoformat(e['record']['written_at']), e['record']['written_at']))
        else:
            local_entry = local_entries.get(key)
            descendant = None
            if local_entry and a[key]['digest'] != b.get(key, {}).get('digest'):
                try:
                    validate_project_envelope(local_entry, local.project_id, strict_current=True)
                except TaxonomyError as exc:
                    descendant = cloud_entries.get(key)
                    if not descendant or not _covers(descendant, [local_entry]):
                        raise TaxonomyError(f'Unconverted offline record {key}: {exc}. '
                                            'Use maven-taxonomy to convert it locally before reconciling.') from None
            if take == 'merge':
                validate_current_data(choice['kind'], choice['data'])
                if choice['kind'] == 'profile' and getattr(local, 'selection', {}).get('mode') != 'nexus':
                    raise TaxonomyError('profile may only be authored in the configured Nexus')
                matches = [p for p in parents if p['record']['kind'] == choice['kind']
                           and digest(p['record']['data']) == digest(choice['data'])]
                source = next((p for p in matches if _covers(p, parents)), matches[0] if matches else None)
                if source is None:
                    source = make_change(parents[0], choice['kind'], choice['data'], choice['reason'], record_id=key)
            elif take in ('local', 'cloud'):
                # Never resurrect a pre-conversion version of a converted descendant.
                source = descendant or (local_entries if take == 'local' else cloud_entries).get(key)
                if source is None:
                    raise ValueError('chosen side has no such record')
            else:
                raise ValueError('choose local, cloud, merge, or propagate an existing erasure')
            entry = source if _covers(source, parents) else combine_history(source['record'], parents, choice['reason'])
        record = entry['record']
        typ = validate_registry_record(record, local.project_id)
        if typ:
            if getattr(local, 'selection', {}).get('mode') != 'nexus':
                raise TaxonomyError('address registries may only be reconciled in the configured Nexus')
        # Keep every tip's current assignments: two divergent branches both
        # count; an ancestor must not veto its descendant's explicit rename.
        for parent in parents:
            keep = typ and not any(other is not parent and other != parent and _covers(other, [parent])
                                   for other in parents)
            validate_registry_change(record, parent['record'], typ, preserve=keep)
        hashed = digest(entry)
        if hashed != a.get(key, {}).get('digest') or hashed != b.get(key, {}).get('digest'):
            validate_project_envelope(entry, local.project_id, strict_current=True)
        yield key, entry, hashed


def apply_review(local, cloud, choices, local_token, cloud_token):
    """Low-level, single atomic pair of CAS operations (not an MCP review receipt)."""
    if not choices or not local_token or not cloud_token:
        raise ValueError('apply requires choices and both observed tokens')
    left, right = _views(local, cloud, local_token, cloud_token)
    a, b = _by_id(left), _by_id(right)
    ids, to_cloud, to_local = [], [], []
    for key, entry, hashed in _resolve(local, cloud, choices, a, b, local_token, cloud_token):
        ids.append(key)
        if a.get(key, {}).get('digest') != hashed:
            to_local.append(entry)
        if b.get(key, {}).get('digest') != hashed:
            to_cloud.append(entry)
    # CAS even when there is nothing to upload: a new unrelated cloud record invalidates this review.
    local.read([], local_token)
    result = cloud.apply(to_cloud, cloud_token)
    local_result = local.apply(to_local, local_token, strict_current=True)
    return {'status': 'applied', 'verify_required': True, 'local_token': local_result['token'],
            'cloud_token': result['token'], 'ids': ids}

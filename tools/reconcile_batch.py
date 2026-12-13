"""Whole-project review receipts and bounded transport of explicit decisions. No sync cursor on disk."""
from dataclasses import dataclass
import hmac
import json
from secrets import token_bytes
import sqlite3

from tools.memory.client import MemoryClientError
from tools.memory.reconcile_transport import TAXONOMY_VERSION
from tools.memory.validation import request_limit
from tools.reconcile import _by_id, _details, _resolve, _views, inspect_views
from tools.reconcile_local import StaleView
from tools.reconcile_records import MAX_BATCH, TaxonomyError, canonical, record_uuid
from tools.team_policy import require_reconcile_leader

# Losing the MCP process invalidates receipts; never persist an authorization to apply.
_REVIEW_KEY = token_bytes(32)
_DISPLAY_BYTES = 12 * 1024
_ROUTE = '/v1/reconcile/apply'
# These validated wire fields have fixed widths in every service request.
_HEADER_BYTES = len(canonical({'changes': [], 'project_id': '0'*36, 'instance_id': '0'*36,
                               'recovery_epoch': '0'*36, 'expected_token': '0'*64,
                               'taxonomy_version': TAXONOMY_VERSION}).encode())
_RECOVER = 'Preserve local work. Start a fresh whole-project review, inspect the actual records and reconsider. Never replay an interrupted apply.'


class ReviewRequired(ValueError):
    next_action = ('Start a fresh whole-project review (action="review", no tokens or cursor). Read every page; '
                   'continue with its review_cursor and both original tokens (local_token and cloud_token). '
                   'Then apply explicit choices with those tokens and the final review_receipt.')


def _proof(project, lt, ct, boundary):
    return hmac.digest(_REVIEW_KEY, canonical([project, lt, ct, boundary]).encode(), 'sha256').hex()


def _require_proof(value, project, lt, ct, boundary):
    if not isinstance(value, str) or not value.isascii() or not hmac.compare_digest(value, _proof(project, lt, ct, boundary)):
        raise ReviewRequired('Read a complete whole-project review on this connection before applying its choices')


def review_project(local, cloud, *, local_token=None, cloud_token=None, review_cursor=None, limit=100):
    """Read all underlying service inventory pages; bound *display* without silently clipping records."""
    require_reconcile_leader()
    after = None
    if review_cursor is not None:
        after, _, proof = review_cursor.partition('.')
        record_uuid(after)
        _require_proof(proof, local.project_id, local_token, cloud_token, after)
    elif local_token is not None or cloud_token is not None:
        raise ReviewRequired('Start whole-project review without tokens; continue with its cursor and both tokens')
    page = inspect_views(local, cloud, after_id=after, local_token=local_token, cloud_token=cloud_token,
                         include_agreed=True, limit=limit)
    items = page.pop('items')
    more = page.pop('next_after_id') is not None
    # Reserve space for the trailing proof. Count escaped, pretty-printed JSON conservatively.
    size = len(json.dumps(page, ensure_ascii=True, indent=2)) + 320
    for i, item in enumerate(items):
        width = len(json.dumps(item, ensure_ascii=True, indent=2)) + 16
        if not i and size + width > _DISPLAY_BYTES:
            # The full skill index adds discovery hints that duplicate its summary. Never clip
            # an ID, digest, summary or side, and never claim a record body was reviewed.
            sides = [side for side in ('both', 'local', 'cloud') if (item.get(side) or {}).get('kind') == 'skill']
            if sides:
                item = {**item, **{side: {k: v for k, v in item[side].items() if k not in ('name', 'when_to_use')}
                                   for side in sides}, 'omitted_skill_hints': sides,
                        'read_id_for_details': item.get('both', item)['id']}
                items[i] = item
                width = len(json.dumps(item, ensure_ascii=True, indent=2)) + 16
        if size + width > _DISPLAY_BYTES:
            if not i:
                raise TaxonomyError('Inventory row exceeds the bounded review display; no review receipt issued')
            del items[i:]
            more = True
            break
        size += width
    project, lt, ct = local.project_id, page['local_token'], page['cloud_token']
    if 'handoffs' in page:
        # Inbox delivery and routing publication precede this display. Check their final pins.
        cloud.read([], ct)
        local.read([], lt)
    if more:
        last = items[-1].get('both', items[-1])['id']
        return {**page, 'items': items, 'review_cursor': last + '.' + _proof(project, lt, ct, last)}
    return {**page, 'items': items, 'review_receipt': _proof(project, lt, ct, 'complete')}


def _chunks(rows):
    for start in range(0, len(rows), MAX_BATCH):
        yield rows[start:start + MAX_BATCH]


@dataclass(frozen=True)
class _Fact:
    kind: str
    task: str | None
    write_local: bool
    write_cloud: bool
    wire_bytes: int


class _Groups:
    """Connected components of explicit bundles and task/plan references, in review order."""
    def __init__(self, keys):
        self.parents = {k: k for k in keys}

    def root(self, key):
        while key != self.parents[key]:
            self.parents[key] = self.parents[self.parents[key]]
            key = self.parents[key]
        return key

    def join(self, first, second):
        self.parents[self.root(second)] = self.root(first)

    def ordered(self):
        groups = {}
        for key in self.parents:
            groups.setdefault(self.root(key), []).append(key)
        return groups.values()


def _plan_task(record):
    # A preserved V1 plan need not have had a task_id. Changed plans already passed V2 validation.
    target = record.get('data', {}).get('task_id') if record.get('kind') == 'plan' else None
    return target if isinstance(target, str) else None


def _dependencies(local, cloud, a, b, lt, ct, facts, groups):
    for index, side in ((a, 'write_local'), (b, 'write_cloud')):
        retyped = set()
        for key, fact in facts.items():
            if fact.task in facts:
                groups.join(fact.task, key)
            if not getattr(fact, side):
                continue
            if fact.kind == 'plan':
                kind = facts[fact.task].kind if fact.task in facts else index.get(fact.task, {}).get('kind')
                if kind != 'task':
                    raise TaxonomyError('plan.task_id must name a task after applying these choices')
            if index.get(key, {}).get('kind') == 'task' and fact.kind not in ('task', 'erased'):
                retyped.add(key)
        if not retyped:
            continue
        # A retyped task must leave no existing plan pointing to it *in that transaction*.
        # Inventory summaries deliberately omit task_id. Inspect old plan bodies only on this path.
        plans = [k for k, item in index.items() if item['kind'] == 'plan']
        for ids in _chunks(plans):
            left, right = _details(local, cloud, ids, a, b, lt, ct)
            prior = left if index is a else right
            for key in ids:
                if key not in prior:  # Never retrieve stale data opposite an erasure marker.
                    targets = retyped
                else:
                    old = _plan_task(prior[key]['record'])
                    targets = (old,) if old in retyped else ()
                for task in targets:
                    if key not in facts or not getattr(facts[key], side) or facts[key].task == task:
                        raise TaxonomyError('Cannot retype a task while an existing plan may still name it; review its plan first')
                    groups.join(task, key)


def _schedule(local, cloud, choices, bundles, a, b, lt, ct):
    selected = {record_uuid(c['id']): c for c in choices}
    if not selected or len(selected) != len(choices):
        raise TaxonomyError('Supply distinct, explicitly reasoned choices')
    groups = _Groups(selected)
    for bundle in bundles:
        if not bundle or any(key not in selected for key in bundle):
            raise TaxonomyError('Each dependency group must contain only explicitly chosen IDs')
        for key in bundle[1:]:
            groups.join(bundle[0], key)
    # Keep only lightweight metadata across the whole project. Envelopes (up to 512 KiB each)
    # are read/merged again in bounded batches after ALL choices and constraints pass.
    facts = {}
    for chunk in _chunks(choices):
        for key, entry, hashed in _resolve(local, cloud, chunk, a, b, lt, ct):
            record = entry['record']
            kind = record.get('kind', 'erased')
            if kind == 'erased' and selected[key]['take'] != 'erasure':
                raise TaxonomyError('Use an explicit erasure choice to propagate an existing marker')
            upload = b.get(key, {}).get('digest') != hashed
            facts[key] = _Fact(kind, _plan_task(record),
                               a.get(key, {}).get('digest') != hashed, upload,
                               len(canonical(entry).encode()) if upload else 0)
    _dependencies(local, cloud, a, b, lt, ct, facts, groups)
    batches, current, size, uploads = [], [], _HEADER_BYTES, 0
    maximum = request_limit(_ROUTE)
    for group in groups.ordered():
        count = sum(facts[k].write_cloud for k in group)
        weight = sum(facts[k].wire_bytes for k in group) + max(count - 1, 0)
        if len(group) > MAX_BATCH or _HEADER_BYTES + weight > maximum:
            raise TaxonomyError('A record or indivisible dependency group exceeds the atomic apply limit; nothing was submitted')
        if len(current) + len(group) > MAX_BATCH or size + weight + bool(uploads and count) > maximum:
            batches.append(current)
            current, size, uploads = [], _HEADER_BYTES, 0
        current.extend(selected[k] for k in group)
        size += weight + bool(uploads and count)
        uploads += count
    batches.append(current)
    return batches


def _digests(index):
    return {key: item['digest'] for key, item in index.items()}


def apply_project(local, cloud, choices, local_token, cloud_token, review_receipt, *, groups=()):
    require_reconcile_leader()
    _require_proof(review_receipt, local.project_id, local_token, cloud_token, 'complete')
    lt, ct = local_token, cloud_token
    left, right = _views(local, cloud, lt, ct)
    a, b = _by_id(left), _by_id(right)
    batches = _schedule(local, cloud, choices, groups, a, b, lt, ct)
    expected_a, expected_b = _digests(a), _digests(b)
    completed = []
    phase = 'refresh'
    uploading, downloaded = [], []
    try:
        for batch in batches:
            left, right = _views(local, cloud, lt, ct)
            a, b = _by_id(left), _by_id(right)
            if _digests(a) != expected_a or _digests(b) != expected_b:
                raise StaleView('Unexpected project changes')
            upload, download = [], []
            for key, entry, hashed in _resolve(local, cloud, batch, a, b, lt, ct):
                if expected_b.get(key) != hashed:
                    upload.append(entry)
                    expected_b[key] = hashed
                if expected_a.get(key) != hashed:
                    download.append(entry)
                    expected_a[key] = hashed
            uploading = [e['record']['id'] for e in upload]
            downloaded = [e['record']['id'] for e in download]
            local.read([], lt)
            phase = 'cloud_apply'
            result = cloud.apply(upload, ct)
            if len(result['changed']) != len(uploading) or set(result['changed']) != set(uploading):
                raise MemoryClientError('outcome_unknown')
            ct = result['token']
            phase = 'local_apply'
            result = local.apply(download, lt, strict_current=True)
            if result['changed'] != downloaded:
                raise MemoryClientError('outcome_unknown')
            lt = result['token']
            completed.extend(c['id'] for c in batch)
            phase = 'refresh'
        phase = 'verify'
        verified = inspect_views(local, cloud, verify=True, local_token=lt, cloud_token=ct)
        if (verified['local_token'], verified['cloud_token']) != (lt, ct):
            raise StaleView('Project changed during verification')
        # Check actual final post-images, not just the number of remaining differences.
        left, right = _views(local, cloud, lt, ct)
        if _digests(_by_id(left)) != expected_a or _digests(_by_id(right)) != expected_b:
            raise StaleView('Unexpected project changes')
        return {**verified, 'applied_ids': completed, 'batches': len(batches), 'verified': True}
    except (MemoryClientError, StaleView, ValueError, OSError, sqlite3.Error) as error:
        code = (error.code if isinstance(error, MemoryClientError) else 'view_conflict' if isinstance(error, StaleView)
                else 'outcome_unknown' if phase in ('cloud_apply', 'local_apply') and isinstance(error, (OSError, sqlite3.Error))
                else 'apply_interrupted')
        uncertain = code == 'outcome_unknown'
        return {'status': 'uncertain' if uncertain else 'blocked', 'error': code, 'phase': phase,
                'applied_ids': completed, 'cloud_applied_ids': uploading if phase == 'local_apply' else [],
                'uncertain_ids': (uploading if phase == 'cloud_apply' else downloaded if phase == 'local_apply' else []) if uncertain else [],
                'verified': False, 'next_action': _RECOVER}

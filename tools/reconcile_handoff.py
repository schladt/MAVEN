"""Deliver only the approved target effects, independently of any other reconcile choices."""
from datetime import datetime, timezone
import sqlite3

from tools.memory.client import MemoryClientError
from tools.memory.handoff import validate_payload
from tools.memory.reconcile_transport import TAXONOMY_VERSION
from tools.memory.validation import MemoryError as InvalidPayload, request_limit
from tools.reconcile_local import StaleView
from tools.reconcile_records import MAX_BATCH, accept_change, canonical, combine_history, digest, record_uuid, validate_project_envelope
from tools.reconcile_routing import derive_rules


_REASON = 'Apply approved communication handoff'
_UNCERTAIN = {'outcome_unknown', 'transport_unavailable', 'service_response_unavailable', 'snapshot_incomplete'}
# These header values have fixed UTF-8 widths in every valid cloud apply request.
_APPLY_OVERHEAD = len(canonical({'instance_id': '0' * 36, 'recovery_epoch': '0' * 36, 'project_id': '0' * 36,
                                 'expected_token': '0' * 64, 'taxonomy_version': TAXONOMY_VERSION, 'changes': []}))


class Conflict(ValueError):
    """A deliberate edit, missing prerequisite or corrupt item; never disclose record content."""


def _sources(record, wanted):
    sources = record.get('data', {}).get('sources', [])
    if not isinstance(sources, list):
        raise Conflict()
    present = {}
    for source in sources:
        if not isinstance(source, dict) or not all(isinstance(source.get(k), str) for k in ('source', 'id')):
            raise Conflict()
        key = source['source'], source['id']
        if key in wanted:
            if key in present or source != wanted[key]:
                raise Conflict()
            present[key] = source
    return present


def _advance(action, prior, *, stamp=None, replay=False):
    """Build only an authorized change. Replay proves effects; it never reintroduces a removed source."""
    key = action['id']
    if action['op'] == 'create':
        if prior is None and not replay:
            return {'record': {'id': key, 'kind': action['kind'], 'data': action['data'], 'written_at': stamp},
                    'history': []}
        if prior is None or prior['record'].get('kind') != action['kind'] or prior['record']['data'] != action['data']:
            raise Conflict()
        return prior
    if prior is None or prior['record'].get('kind') != 'task':
        raise Conflict()
    wanted = {(s['source'], s['id']): s for s in action['sources']}
    present = _sources(prior['record'], wanted)
    data = prior['record']['data']
    missing = {k: v for k, v in wanted.items() if k not in present}
    changes = {}
    if action['op'] == 'complete_task':
        when = action['completed_on']
        if 'results' in action:
            if 'results' in data and data['results'] != action['results']:
                raise Conflict()
            if 'results' not in data:
                changes['results'] = action['results']
        if data['state'] == 'completed':
            if data.get('completed_on') != when or missing or changes:
                raise Conflict()
            return prior
        if (data['state'] != action['expected_state'] or data.get('completed_on') not in (None, when)
                or any(h['record']['data'].get('state') == 'completed'
                       and h['record']['data'].get('completed_on') == when for h in prior['history'])):
            raise Conflict()
        changes.update(state='completed', completed_on=when)
    if missing:
        if any(_sources(revision['record'], missing) for revision in prior['history']
               if revision['record']['kind'] == 'task'):
            raise Conflict()
        changes['sources'] = [*data.get('sources', []), *missing.values()]
    if not changes:
        return prior
    if replay:
        raise Conflict()
    return combine_history({**prior['record'], 'data': {**data, **changes}, 'written_at': stamp}, [prior], _REASON)


def _pair(action, local, cloud, applied, stamp):
    if action['op'] != 'create' and cloud is None:
        # Approval to patch is NOT approval to publish an as-yet local task.
        raise Conflict()
    if applied:
        _advance(action, local, replay=True)
    # The upload is derived ONLY from the pinned cloud parent and approved payload.
    # A matching local current does not authorize disclosure of unrelated local history.
    cloud_target = _advance(action, cloud, stamp=stamp)
    if local is None or local == cloud:
        return cloud_target, cloud_target
    local_target = _advance(action, local, stamp=stamp)
    try:
        accept_change(local, cloud_target)
    except ValueError:
        if local_target['record']['data'] == cloud_target['record']['data']:
            # Preserve both actual histories locally; normal explicit reconcile
            # reviews the remaining history difference before any later upload.
            local_target = combine_history(cloud_target['record'], [local, cloud_target], _REASON)
        return local_target, cloud_target
    return cloud_target, cloud_target


def _read_targets(store, ids, inventory, token):
    wanted = [key for key in ids if key in inventory]
    records = store.read(wanted, token) if wanted else []
    by_id = {e['record']['id']: e for e in records}
    if by_id.keys() != set(wanted) or any(digest(e) != inventory[k]['digest'] for k, e in by_id.items()):
        raise StaleView('incomplete handoff target snapshot')
    return by_id


def _receipt(value, local, item, state):
    return (isinstance(value, dict) and value.get('id') == item['id'] and value.get('project_id') == local.project_id
            and value.get('digest') == item['digest'] and value.get('state') == state)


class Inbox:
    def __init__(self, local, cloud, a, b, local_token, cloud_token):
        self.local, self.cloud = local, cloud
        self.local_token, self.cloud_token = local_token, cloud_token
        self.a, self.b = a, b
        self.reinspect = False
        self.report = {'status': 'checked', 'delivered': 0, 'awaiting_verification': 0, 'conflicts': 0, 'conflict_ids': []}

    def _deliver(self, item):
        local, cloud = self.local, self.cloud
        payload = item.get('payload')
        validate_payload(payload)
        if (item.get('digest') != digest(payload) or item.get('project_id') != local.project_id
                or item.get('state') not in ('pending', 'claimed')):
            raise Conflict()
        # A logical version is authored once, not separately on every receiving device.
        if not isinstance(item.get('created_at'), str):
            raise Conflict()
        accepted = datetime.fromisoformat(item['created_at'])
        if accepted.utcoffset() is None:
            raise Conflict()
        stamp = accepted.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')
        applied = local.handoff_digest(item['id'], self.local_token)
        if applied is not None and applied != item['digest']:
            raise Conflict()
        actions = payload['actions']
        ids = [action['id'] for action in actions]
        related = {rid for action in actions if action.get('kind') == 'entity' for rid in action['data']['related']}
        if any(index.get(key, {}).get('kind') == 'erased' for key in related.union(ids) for index in (self.a, self.b)):
            raise Conflict()
        if any(key not in self.a or key not in self.b for key in related.difference(ids)):
            raise Conflict()
        a = _read_targets(local, ids, self.a, self.local_token)
        b = _read_targets(cloud, ids, self.b, self.cloud_token)
        to_local, to_cloud = [], []
        for action in actions:
            key = action['id']
            left, right = _pair(action, a.get(key), b.get(key), applied is not None, stamp)
            for entry in (left,) if left is right else (left, right):
                validate_project_envelope(entry, local.project_id, strict_current=True)
            if left != a.get(key):
                to_local.append(left)
            if right != b.get(key):
                to_cloud.append(right)
        if len(to_cloud) > 1:
            size = _APPLY_OVERHEAD + len(to_cloud) - 1
            limit = request_limit('/v1/reconcile/apply')
            for entry in to_cloud:
                size += len(canonical(entry).encode())
                if size > limit:
                    raise Conflict()  # Do not claim an atomic bundle that its transport cannot carry.
        # Claim AFTER preflight but BEFORE staging. A stale page cannot apply after cancellation/reroute.
        args = {'id': item['id'], 'digest': item['digest']}
        try:
            claimed = cloud.handoff('claim', **args)
        except MemoryClientError as exc:
            if exc.code != 'claim_conflict':
                raise
            status = cloud.handoff('status', id=item['id'])
            if any(_receipt(status, local, item, state) for state in ('delivered', 'rejected', 'cancelled', 'rerouted')):
                return  # A concurrent reviewer/replica finished first. No local write or new delivery claim.
            raise
        if not _receipt(claimed, local, item, 'claimed'):
            raise Conflict()
        journal = (item['id'], item['digest'], related.union(ids))
        if to_local or applied is None:
            self.reinspect |= bool(to_local)
            self.local_token = local.apply(to_local, self.local_token, handoff=journal)['token']
        self.report['awaiting_verification'] += 1
        if to_cloud:
            self.reinspect = True  # Including a lost reply after a successful apply.
            self.cloud_token = cloud.apply(to_cloud, self.cloud_token)['token']
        for entries, index in ((to_local, self.a), (to_cloud, self.b)):
            for entry in entries:
                index[entry['record']['id']] = {'kind': entry['record']['kind'], 'digest': digest(entry)}
        # Pin both actual target snapshots again. CAS ack also checks the effects under the cloud lock.
        b = _read_targets(cloud, ids, self.b, self.cloud_token)
        a = _read_targets(local, ids, self.a, self.local_token)
        for action in actions:
            for records in (a, b):
                _advance(action, records.get(action['id']), replay=True)
        try:
            receipt = cloud.handoff('ack', expected_token=self.cloud_token, **args)
        except MemoryClientError as exc:
            if exc.code not in _UNCERTAIN:
                raise
            receipt = cloud.handoff('status', id=item['id'])  # Never retry an uncertain mutation.
        if not _receipt(receipt, local, item, 'delivered'):
            raise MemoryClientError('outcome_unknown')
        self.report['delivered'] += 1
        self.report['awaiting_verification'] -= 1

    def drain(self):
        cursor = None
        try:
            while True:
                page = self.cloud.handoff('pending', **({'after_id': cursor} if cursor else {}))
                items = page.get('items') if isinstance(page, dict) else None
                if not isinstance(items, list) or 'next_after_id' not in page:
                    raise MemoryClientError('snapshot_incomplete')
                for item in items:
                    key = record_uuid(item.get('id') if isinstance(item, dict) else None)
                    if cursor is not None and key <= cursor:
                        raise MemoryClientError('snapshot_incomplete')
                    cursor = key
                    try:
                        self._deliver(item)
                    except StaleView:
                        raise
                    except (ValueError, InvalidPayload):
                        self._conflict(key)
                    except MemoryClientError as exc:
                        if exc.code not in ('erased_record', 'idempotency_conflict', 'claim_conflict', 'record_unavailable',
                                            'dependency_unavailable', 'dependency_conflict'):
                            raise
                        self._conflict(key)
                if page['next_after_id'] is None:
                    break
                if not items or page['next_after_id'] != cursor:
                    raise MemoryClientError('snapshot_incomplete')
        except (MemoryClientError, ValueError, sqlite3.Error, OSError) as exc:
            self.report['status'] = 'pending'
            self.report['next_action'] = 'Inspect this project again to verify pending handoffs; do not resubmit them.'
            if isinstance(exc, MemoryClientError) and exc.code in ('unsupported_operation', 'client_incompatible'):
                self.report['status'] = 'not_supported'
                self.report['next_action'] = 'Use an installation with the handoff service; ordinary record reconcile still works.'
            if isinstance(exc, StaleView) or isinstance(exc, MemoryClientError) and exc.code in (
                    'view_conflict', 'project_archived', 'project_unavailable', 'context_stale', 'not_authorized'):
                self.reinspect = True
        return self.report

    def _conflict(self, key):
        self.report['status'] = 'pending'
        self.report['conflicts'] += 1
        self.report['next_action'] = 'Review the listed handoff IDs and current targets before changing the approved action.'
        if len(self.report['conflict_ids']) < 50:
            self.report['conflict_ids'].append(key)


def _cloud_routing_inputs(local, cloud, local_token, cloud_token, a, b):
    # Reuse local inputs only where their entire envelope matches the cloud snapshot.
    # Never expose a cloud predecessor of a locally erased routing input.
    changed = []
    for key, entry in b.items():
        if entry['kind'] not in ('brief', 'entity'):
            continue
        left = a.get(key)
        if left and left['kind'] == 'erased':
            raise StaleView('Reconcile the pending erasure before refreshing routing.')
        if not left or left['digest'] != entry['digest']:
            changed.append(key)
    for record in local.routing_records(local_token):
        key = record['id']
        if key in b and a[key]['digest'] == b[key]['digest']:
            yield record
    for start in range(0, len(changed), MAX_BATCH):
        for envelope in _read_targets(cloud, changed[start:start + MAX_BATCH], b, cloud_token).values():
            yield envelope['record']


def publish(local, cloud, local_token, cloud_token, a, b):
    try:
        rules, skipped = derive_rules(_cloud_routing_inputs(local, cloud, local_token, cloud_token, a, b))
        local.read([], local_token)
        result = cloud.handoff('publish', rules=rules, expected_token=cloud_token)
        if not isinstance(result, dict) or result.get('token') != cloud_token:
            raise MemoryClientError('snapshot_incomplete')
        return {'status': 'current', 'rules': len(rules), 'ignored_inputs': skipped}
    except MemoryClientError as exc:
        return {'status': 'refresh_pending', 'reason': exc.code,
                'next_action': 'Routing publication was not confirmed. Verify this project again against the latest cloud view.'}
    except (InvalidPayload, ValueError, sqlite3.Error, OSError):
        return {'status': 'refresh_pending', 'next_action': 'Check the routing-rules record and verify this project again.'}

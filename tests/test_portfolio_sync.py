"""Isolated synthetic tests for tools.portfolio_sync multi-way reconciliation."""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import UUID

from tools.address_registry import MACHINES, SLUG_MAP, registry_id
from tools.memory.client import MemoryClientError
from tools.memory.reconcile_cloud import CloudStore
from tools.portfolio_sync import synchronize
from tools.reconcile_handoff import Inbox
from tools.reconcile_local import LocalStore, StaleView
from tools.reconcile_records import brief_id, canonical, digest, make_change, summarize, tombstone


def uid(n: int) -> str:
    return str(UUID(int=n))


def task_data(title: str = 'Task', state: str = 'open', **extra) -> dict:
    return {'title': title, 'state': state, 'added_on': '2026-12-01', **extra}


def entity_data(name: str, entity_type: str = 'fixture', **extra) -> dict:
    return {'type': entity_type, 'name': name, **extra}


def source_item(n: int, note: str = 'Evidence') -> dict:
    return {
        'source': 'email:owner@example.com',
        'id': f'msg-{n}',
        'thread_id': f'thread-{n}',
        'date': '2026-12-05',
        'note': note,
    }


def comms_pointer_data(n: int, *, related=None, participants=None, why: str = 'Owner association') -> dict:
    return {
        'type': 'comms-pointer',
        'name': f'Thread {n}',
        'channel': 'email',
        'source': 'email:owner@example.com',
        'id': f'msg-{n}',
        'thread_id': f'thread-{n}',
        'date': '2026-12-05',
        'participants': list(participants or []),
        'why': why,
        'related': list(related or []),
    }


def put(store, record_id: str, kind: str, data: dict, reason: str = 'Synthetic edit') -> dict:
    token = store.inventory()['token']
    prior = store.lookup(record_id, token)
    entry = make_change(prior, kind, data, reason, record_id=record_id)
    store.apply([entry], token)
    return entry


def erase(store, record_id: str) -> dict:
    token = store.inventory()['token']
    prior = store.lookup(record_id, token)
    entry = tombstone(prior, record_id=record_id)
    store.apply([entry], token)
    return entry


def read_one(store, record_id: str) -> dict | None:
    token = store.inventory()['token']
    return store.lookup(record_id, token)


def seed_all(stores, entries: list[dict]) -> None:
    for store in stores:
        for start in range(0, len(entries), 50):
            store.apply(entries[start:start + 50], store.inventory()['token'])


class SyntheticCloud(LocalStore):
    """Synthetic cloud store supporting inventory_at, handoffs, routing, and fault injection."""

    def __init__(self, root: Path, project_id: str):
        super().__init__(root, project_id)
        self.inbox: dict[str, dict] = {}
        self.rules = None
        self.routing_token = None
        self.apply_batches: list[list[dict]] = []
        self.read_calls: list[list[str]] = []
        self.before_apply = None
        self.after_apply = None
        self.handoff_unsupported = False

    def inventory_at(self, expected_token: str | None):
        inv = self.inventory()
        if expected_token is not None and inv['token'] != expected_token:
            raise StaleView('cloud token changed')
        return inv

    def read(self, ids: list[str], expected_token: str, *, include_history: bool = True) -> list[dict]:
        self.read_calls.append(list(ids))
        return super().read(ids, expected_token, include_history=include_history)

    def apply(self, changes: list[dict], expected_token: str, **kwargs) -> dict:
        self.apply_batches.append(list(changes))
        if self.before_apply:
            self.before_apply(len(self.apply_batches), changes)
        result = super().apply(changes, expected_token, **kwargs)
        if self.after_apply:
            self.after_apply(len(self.apply_batches), changes, result)
        return result

    def queue_handoff(self, n: int, *actions: dict, created_at: str = '2026-12-05T12:30:00+00:00') -> str:
        payload = {'actions': list(actions)}
        hid = uid(n)
        self.inbox[hid] = {
            'id': hid,
            'project_id': self.project_id,
            'payload': payload,
            'digest': digest(payload),
            'state': 'pending',
            'created_at': created_at,
        }
        return hid

    def handoff(self, op: str, **args) -> dict:
        if self.handoff_unsupported:
            raise MemoryClientError('unsupported_operation')
        if op == 'publish':
            self.read([], args['expected_token'])
            self.rules = args['rules']
            self.routing_token = args['expected_token']
            return {'token': args['expected_token']}
        if op == 'pending':
            rows = sorted(
                k for k, v in self.inbox.items()
                if k > args.get('after_id', '') and v['state'] in ('pending', 'claimed')
            )
            return {
                'items': [dict(self.inbox[k]) for k in rows[:1]],
                'next_after_id': rows[0] if len(rows) > 1 else None,
                'routing_token': self.routing_token,
            }
        row = self.inbox[args['id']]
        if op != 'status':
            if row['digest'] != args['digest'] or row['state'] not in ('pending', 'claimed'):
                raise MemoryClientError('claim_conflict')
            if op == 'ack':
                self.read([], args['expected_token'])
                row['state'] = 'delivered'
                row.pop('payload', None)
            elif op == 'claim':
                row['state'] = 'claimed'
            else:
                raise AssertionError(f'unexpected handoff op: {op}')
        return {k: v for k, v in row.items() if k != 'payload'}


class MinimalRemoteProxy:
    """Thin proxy exposing ONLY inventory/read/apply (no LocalStore inheritance)."""

    def __init__(self, backing: LocalStore):
        self._backing = backing
        self.read_calls: list[list[str]] = []
        self.apply_batches: list[list[dict]] = []

    def inventory(self) -> dict:
        return self._backing.inventory()

    def read(self, ids: list[str], expected_token: str) -> list[dict]:
        self.read_calls.append(list(ids))
        return self._backing.read(ids, expected_token)

    def apply(self, changes: list[dict], expected_token: str) -> dict:
        self.apply_batches.append(list(changes))
        return self._backing.apply(changes, expected_token)


class PortfolioSyncTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project_id = uid(9000)
        self.cloud = SyntheticCloud(self.root / 'cloud', self.project_id)
        self.ws1 = LocalStore(self.root / 'ws1', self.project_id)
        self.ws2 = LocalStore(self.root / 'ws2', self.project_id)
        self.ws3 = LocalStore(self.root / 'ws3', self.project_id)
        for store in (self.cloud, self.ws1, self.ws2, self.ws3):
            store.root.mkdir(mode=0o700)

    def _stores(self):
        return (self.cloud, self.ws1, self.ws2, self.ws3)

    # ---- Cloud-only & input validation ----

    def test_cloud_only_returns_cloud_current_and_drains_handoffs(self):
        put(self.cloud, uid(1), 'task', task_data('Existing task'))
        res = synchronize(self.cloud, {}, mode='reconcile')
        self.assertEqual(res['status'], 'cloud_current')
        self.assertTrue(res['verified'])
        self.assertEqual(res['workspaces'], [])
        self.assertEqual(res['conflicts'], [])
        self.assertEqual(res['handoffs']['status'], 'checked')

        # Now queue a legacy handoff and drain with 0 workspaces.
        new_task = uid(2)
        self.cloud.queue_handoff(100, {'op': 'create', 'id': new_task, 'kind': 'task', 'data': task_data('From handoff')})
        res2 = synchronize(self.cloud, {}, mode='reconcile')
        self.assertEqual(res2['status'], 'cloud_current')
        self.assertTrue(res2['verified'])
        self.assertEqual(res2['handoffs']['delivered'], 1)
        self.assertEqual(res2['routing']['status'], 'current')
        self.assertEqual(read_one(self.cloud, new_task)['record']['data']['title'], 'From handoff')

    def test_cloud_only_conflicting_handoff_never_reports_cloud_current(self):
        missing_task = uid(50)
        self.cloud.queue_handoff(101, {'op': 'append_sources', 'id': missing_task, 'sources': [source_item(1)]})
        res = synchronize(self.cloud, {}, mode='reconcile')
        self.assertEqual(res['status'], 'partial')
        self.assertFalse(res['verified'])
        self.assertEqual(res['handoffs']['status'], 'pending')
        self.assertEqual(res['handoffs']['conflicts'], 1)
        self.assertEqual(res['handoffs']['conflict_ids'], [uid(101)])

    def test_validation_rejects_bad_arguments(self):
        with self.assertRaisesRegex(ValueError, 'mode'):
            synchronize(self.cloud, {}, mode='invalid')
        with self.assertRaisesRegex(ValueError, 'reserved'):
            synchronize(self.cloud, {'cloud': self.ws1})
        with self.assertRaisesRegex(ValueError, 'callable'):
            synchronize(self.cloud, {}, progress='not-callable')
        other = LocalStore(self.root / 'other', uid(9999))
        other.root.mkdir(mode=0o700)
        with self.assertRaisesRegex(ValueError, 'different project'):
            synchronize(self.cloud, {'ws_other': other})
        with self.assertRaisesRegex(ValueError, 'unknown record'):
            synchronize(self.cloud, {'ws1': self.ws1}, choices=[{
                'id': uid(777), 'workspace_id': 'ws1', 'revision': 'a' * 64,
            }])
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            put(self.cloud, uid(1), 'task', task_data('T'))
            rev = self.cloud.inventory()['items'][0]['digest']
            synchronize(self.cloud, {'ws1': self.ws1}, choices=[
                {'id': uid(1), 'workspace_id': 'cloud', 'revision': rev},
                {'id': uid(1), 'workspace_id': 'cloud', 'revision': rev},
            ])

    # ---- Multi-way propagation, fast-forward, history-only merge ----

    def test_multiway_propagation_and_linear_fast_forward(self):
        # Independent creations on all 4 stores.
        put(self.cloud, uid(1), 'task', task_data('Cloud task'))
        put(self.ws1, uid(2), 'task', task_data('WS1 task'))
        put(self.ws2, uid(3), 'task', task_data('WS2 task'))
        put(self.ws3, uid(4), 'task', task_data('WS3 task'))

        # Linear chain for uid(5): ws2 at v1, cloud at v2, ws1 at v3, ws3 absent.
        v1 = make_change(None, 'task', task_data('V1'), 'v1', record_id=uid(5))
        v2 = make_change(v1, 'task', task_data('V2'), 'v2', record_id=uid(5))
        v3 = make_change(v2, 'task', task_data('V3'), 'v3', record_id=uid(5))
        self.ws2.apply([v1], self.ws2.inventory()['token'])
        self.cloud.apply([v2], self.cloud.inventory()['token'])
        self.ws1.apply([v3], self.ws1.inventory()['token'])

        events = []
        res = synchronize(
            self.cloud,
            {'ws1': self.ws1, 'ws2': self.ws2, 'ws3': MinimalRemoteProxy(self.ws3)},
            mode='reconcile',
            progress=events.append,
        )
        self.assertEqual(res['status'], 'synced')
        self.assertTrue(res['verified'])
        self.assertEqual(res['conflicts'], [])
        self.assertEqual([w['status'] for w in res['workspaces']], ['synced', 'synced', 'synced'])
        self.assertEqual([w['pending'] for w in res['workspaces']], [0, 0, 0])

        for store in self._stores():
            self.assertEqual(len(store.inventory()['items']), 5)
            self.assertEqual(read_one(store, uid(5))['record']['data']['title'], 'V3')
            self.assertEqual(len(read_one(store, uid(5))['history']), 2)

        phases = [e['phase'] for e in events]
        self.assertEqual(phases[0], 'inspect')
        self.assertIn('handoffs', phases)
        self.assertIn('analyze', phases)
        self.assertIn('apply', phases)
        self.assertIn('verify', phases)
        self.assertEqual(phases[-1], 'complete')

    def test_identical_current_with_divergent_history_merges_cleanly(self):
        base = make_change(None, 'task', task_data('Start'), 'init', record_id=uid(10))
        seed_all((self.cloud, self.ws1, self.ws2), [base])
        # ws1 goes Start -> MidA -> Final; ws2 goes Start -> MidB -> Final.
        a1 = make_change(base, 'task', task_data('MidA'), 'ws1 step 1', record_id=uid(10))
        a2 = make_change(a1, 'task', task_data('Final'), 'ws1 step 2', record_id=uid(10))
        b1 = make_change(base, 'task', task_data('MidB'), 'ws2 step 1', record_id=uid(10))
        b2 = make_change(b1, 'task', task_data('Final'), 'ws2 step 2', record_id=uid(10))
        self.ws1.apply([a2], self.ws1.inventory()['token'])
        self.ws2.apply([b2], self.ws2.inventory()['token'])

        res = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': self.ws2})
        self.assertEqual(res['status'], 'synced')
        self.assertIn(uid(10), res['applied']['merged'])
        for store in (self.cloud, self.ws1, self.ws2):
            env = read_one(store, uid(10))
            self.assertEqual(env['record']['data']['title'], 'Final')
            titles = {h['record']['data']['title'] for h in env['history']}
            self.assertTrue({'Start', 'MidA', 'MidB'} <= titles)

    # ---- Compatible incremental merges ----

    def test_compatible_three_way_disjoint_field_and_sources_merge(self):
        base = make_change(
            None, 'task',
            task_data('Launch prep', sources=[source_item(1, 'Initial thread')]),
            'init', record_id=uid(20),
        )
        seed_all((self.cloud, self.ws1, self.ws2), [base])

        # ws1 updates priority and appends source 2.
        put(self.ws1, uid(20), 'task', task_data(
            'Launch prep', priority='high',
            sources=[source_item(1, 'Initial thread'), source_item(2, 'WS1 evidence')],
        ), 'ws1 update')
        # ws2 updates owner, due_date, and appends source 3.
        put(self.ws2, uid(20), 'task', task_data(
            'Launch prep', owner='Mike', due_date='2026-12-25',
            sources=[source_item(1, 'Initial thread'), source_item(3, 'WS2 evidence')],
        ), 'ws2 update')

        res = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': self.ws2}, mode='sync')
        self.assertEqual(res['status'], 'synced')
        self.assertTrue(res['verified'])
        self.assertEqual(res['applied']['merged'], [uid(20)])

        for store in (self.cloud, self.ws1, self.ws2):
            env = read_one(store, uid(20))
            data = env['record']['data']
            self.assertEqual(data['priority'], 'high')
            self.assertEqual(data['owner'], 'Mike')
            self.assertEqual(data['due_date'], '2026-12-25')
            self.assertEqual([s['id'] for s in data['sources']], ['msg-1', 'msg-2', 'msg-3'])
            # Base (preserved under each branch's edit reason) + both divergent tips.
            hist_priorities = {h['record']['data'].get('priority') for h in env['history']}
            hist_owners = {h['record']['data'].get('owner') for h in env['history']}
            self.assertIn('high', hist_priorities)
            self.assertIn('Mike', hist_owners)
            self.assertEqual(len(env['history']), 4)

    def test_conflicting_source_edit_surfaces_conflict(self):
        base = make_change(
            None, 'task', task_data('Audit', sources=[source_item(1, 'Original')]),
            'init', record_id=uid(21),
        )
        seed_all((self.cloud, self.ws1, self.ws2), [base])
        put(self.ws1, uid(21), 'task', task_data('Audit', sources=[source_item(1, 'Note A')]))
        put(self.ws2, uid(21), 'task', task_data('Audit', sources=[source_item(1, 'Note B')]))

        res = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': self.ws2}, mode='sync')
        self.assertEqual(res['status'], 'conflict')
        self.assertEqual(len(res['conflicts']), 1)
        self.assertEqual(res['conflicts'][0]['id'], uid(21))
        self.assertEqual(res['conflicts'][0]['reason'], 'divergent_edits')

    def test_concurrent_comms_pointer_creation_merges_related_and_participants(self):
        pid = uid(22)
        put(self.ws1, pid, 'entity', comms_pointer_data(9, related=[uid(101)], participants=['Alice']))
        put(self.ws2, pid, 'entity', comms_pointer_data(9, related=[uid(102)], participants=['Bob']))

        res = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': self.ws2})
        self.assertEqual(res['status'], 'synced')
        self.assertEqual(res['applied']['merged'], [pid])
        merged = read_one(self.cloud, pid)['record']['data']
        self.assertEqual(merged['related'], [uid(101), uid(102)])
        self.assertEqual(merged['participants'], ['Alice', 'Bob'])

    def test_address_registry_compatible_merge_and_conflict(self):
        slug_rid = registry_id(self.project_id, SLUG_MAP)
        mach_rid = registry_id(self.project_id, MACHINES)
        for store in (self.cloud, self.ws1, self.ws2):
            store.selection = {'mode': 'nexus'}

        # Disjoint slug additions (even without common base) merge compatibly.
        put(self.ws1, slug_rid, 'entity', {
            'type': SLUG_MAP, 'name': 'Project slugs', 'projects': {uid(501): 'alpha'},
        })
        put(self.ws2, slug_rid, 'entity', {
            'type': SLUG_MAP, 'name': 'Project slugs', 'projects': {uid(502): 'beta'},
        })
        # Conflicting machine nickname for the same machine ID must conflict (nicknames are 1-5 lowercase chars).
        put(self.ws1, mach_rid, 'entity', {
            'type': MACHINES, 'name': 'Machine directory',
            'machines': {'mach-01': {'nickname': 'mac'}},
        })
        put(self.ws2, mach_rid, 'entity', {
            'type': MACHINES, 'name': 'Machine directory',
            'machines': {'mach-01': {'nickname': 'lap'}},
        })

        res = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': self.ws2})
        self.assertEqual(res['status'], 'conflict')
        self.assertIn(slug_rid, res['applied']['merged'])
        self.assertEqual(
            read_one(self.cloud, slug_rid)['record']['data']['projects'],
            {uid(501): 'alpha', uid(502): 'beta'},
        )
        self.assertEqual([c['id'] for c in res['conflicts']], [mach_rid])
        self.assertEqual(res['conflicts'][0]['reason'], 'registry_conflict')

    def test_terminal_state_vs_substantive_edit_conflicts_instead_of_auto_merging(self):
        base = make_change(None, 'task', task_data('Ship v2'), 'init', record_id=uid(23))
        seed_all((self.cloud, self.ws1, self.ws2), [base])
        put(self.ws1, uid(23), 'task', task_data('Ship v2', state='completed', completed_on='2026-12-10'))
        put(self.ws2, uid(23), 'task', task_data('Ship v2 with migration checklist', state='open'))

        res = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': self.ws2})
        self.assertEqual(res['status'], 'conflict')
        self.assertEqual([c['id'] for c in res['conflicts']], [uid(23)])

    def test_criss_cross_history_refuses_ambiguous_auto_merge(self):
        # Construct criss-cross: v1 -> v2 (ws1) and v1 -> v3 (ws2);
        # then branch A combines (v2, v3) keeping title='A', and branch B combines (v2, v3) keeping title='B' + priority='high'.
        v1 = make_change(None, 'task', task_data('Base'), 'init', record_id=uid(24))
        v2 = make_change(v1, 'task', task_data('Title A'), 'branch A', record_id=uid(24))
        v3 = make_change(v1, 'task', task_data('Title B'), 'branch B', record_id=uid(24))
        # Different merge reasons on v2/v3 history entries without a single shared post-merge ancestor.
        from tools.reconcile_records import combine_history
        cross_a = combine_history(
            {'id': uid(24), 'written_at': '2026-12-10T00:00:01Z', 'kind': 'task', 'data': task_data('Title A')},
            [v2, v3], 'Merge A',
        )
        cross_b = combine_history(
            {'id': uid(24), 'written_at': '2026-12-10T00:00:02Z', 'kind': 'task', 'data': task_data('Title B', priority='high')},
            [v2, v3], 'Merge B',
        )
        self.ws1.apply([cross_a], self.ws1.inventory()['token'])
        self.ws2.apply([cross_b], self.ws2.inventory()['token'])

        res = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': self.ws2})
        self.assertEqual(res['status'], 'conflict')
        self.assertEqual([c['id'] for c in res['conflicts']], [uid(24)])

    # ---- Conflict resolution & conditional revision checks ----

    def test_conflict_resolution_by_workspace_id_cloud_and_custom_merge(self):
        c1, c2, clean = uid(30), uid(31), uid(32)
        base1 = make_change(None, 'task', task_data('Shared 1'), 'init', record_id=c1)
        base2 = make_change(None, 'task', task_data('Shared 2'), 'init', record_id=c2)
        seed_all((self.cloud, self.ws1, self.ws2), [base1, base2])

        put(self.cloud, c1, 'task', task_data('Cloud version 1'))
        put(self.ws1, c1, 'task', task_data('WS1 version 1'))
        put(self.ws2, c1, 'task', task_data('WS2 version 1'))

        put(self.cloud, c2, 'task', task_data('Cloud version 2'))
        put(self.ws1, c2, 'task', task_data('WS1 version 2'))

        put(self.ws1, clean, 'task', task_data('Clean new task'))

        # First pass syncs `clean` and reports both conflicts with exact versions.
        first = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': self.ws2}, mode='reconcile')
        self.assertEqual(first['status'], 'conflict')
        self.assertTrue(first['verified'])
        self.assertEqual([c['id'] for c in first['conflicts']], [c1, c2])
        self.assertEqual(read_one(self.cloud, clean)['record']['data']['title'], 'Clean new task')
        self.assertEqual(read_one(self.ws2, clean)['record']['data']['title'], 'Clean new task')

        versions_c1 = {v['workspace_id']: v for v in first['conflicts'][0]['versions']}
        self.assertEqual(set(versions_c1), {'cloud', 'ws1', 'ws2'})

        # Resolve c1 by picking ws1's exact revision, and c2 via custom merged data.
        second = synchronize(
            self.cloud,
            {'ws1': self.ws1, 'ws2': self.ws2},
            mode='reconcile',
            choices=[
                {'id': c1, 'workspace_id': 'ws1', 'revision': versions_c1['ws1']['revision']},
                {'id': c2, 'kind': 'task', 'data': task_data('Combined version 2'), 'reason': 'Merged wording'},
            ],
        )
        self.assertEqual(second['status'], 'synced')
        self.assertTrue(second['verified'])
        self.assertEqual(second['conflicts'], [])
        self.assertEqual(second['applied']['resolved'], [c1, c2])

        for store in (self.cloud, self.ws1, self.ws2):
            e1 = read_one(store, c1)
            self.assertEqual(e1['record']['data']['title'], 'WS1 version 1')
            # Cloud and WS2 versions preserved in history.
            h1_titles = {h['record']['data']['title'] for h in e1['history']}
            self.assertTrue({'Shared 1', 'Cloud version 1', 'WS2 version 1'} <= h1_titles)

            e2 = read_one(store, c2)
            self.assertEqual(e2['record']['data']['title'], 'Combined version 2')
            h2_titles = {h['record']['data']['title'] for h in e2['history']}
            self.assertTrue({'Shared 2', 'Cloud version 2', 'WS1 version 2'} <= h2_titles)

    def test_stale_choice_revision_and_expected_revisions_prevent_blind_overwrite(self):
        rid = uid(33)
        base = make_change(None, 'task', task_data('Init'), 'init', record_id=rid)
        seed_all((self.cloud, self.ws1, self.ws2), [base])
        put(self.cloud, rid, 'task', task_data('Cloud edit'))
        put(self.ws1, rid, 'task', task_data('WS1 edit 1'))

        first = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': self.ws2})
        versions = {v['workspace_id']: v['revision'] for v in first['conflicts'][0]['versions']}

        # Concurrent edit on ws1 invalidates the observed revision.
        put(self.ws1, rid, 'task', task_data('WS1 edit 2'))
        res = synchronize(
            self.cloud,
            {'ws1': self.ws1, 'ws2': self.ws2},
            choices=[{'id': rid, 'workspace_id': 'ws1', 'revision': versions['ws1']}],
        )
        self.assertEqual(res['status'], 'conflict')
        self.assertEqual(res['conflicts'][0]['reason'], 'choice_revision_mismatch')
        self.assertEqual(read_one(self.cloud, rid)['record']['data']['title'], 'Cloud edit')

        # expected_revisions also guards non-chosen stores.
        res2 = synchronize(
            self.cloud,
            {'ws1': self.ws1, 'ws2': self.ws2},
            choices=[{
                'id': rid,
                'workspace_id': 'cloud',
                'revision': versions['cloud'],
                'expected_revisions': {'cloud': versions['cloud'], 'ws1': versions['ws1']},
            }],
        )
        self.assertEqual(res2['status'], 'conflict')
        self.assertEqual(res2['conflicts'][0]['reason'], 'choice_revision_mismatch')

    # ---- Erasure precedence & privacy ----

    def test_erasure_propagates_without_reading_live_counterparts(self):
        rid = uid(40)
        entry = make_change(None, 'task', task_data('Sensitive task'), 'init', record_id=rid)
        seed_all((self.cloud, self.ws1, self.ws2), [entry])
        erase(self.ws1, rid)

        proxy2 = MinimalRemoteProxy(self.ws2)
        self.cloud.read_calls.clear()
        res = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': proxy2})
        self.assertEqual(res['status'], 'synced')
        self.assertEqual(res['applied']['erased'], [rid])

        # Privacy invariant: neither cloud nor ws2 was ever asked to read the live payload.
        self.assertFalse(any(rid in call for call in self.cloud.read_calls))
        self.assertFalse(any(rid in call for call in proxy2.read_calls))

        for store in (self.cloud, self.ws1, self.ws2):
            self.assertTrue(read_one(store, rid)['record'].get('erased'))

    def test_choice_cannot_restore_erased_record(self):
        rid = uid(41)
        entry = make_change(None, 'task', task_data('To erase'), 'init', record_id=rid)
        seed_all((self.cloud, self.ws1), [entry])
        cloud_rev = self.cloud.inventory()['items'][0]['digest']
        erase(self.ws1, rid)

        with self.assertRaisesRegex(ValueError, 'erased'):
            synchronize(
                self.cloud,
                {'ws1': self.ws1},
                choices=[{'id': rid, 'workspace_id': 'cloud', 'revision': cloud_rev}],
            )

    # ---- Dependencies & >50 batching ----

    def test_large_batch_keeps_task_and_plan_atomic(self):
        task_id, plan_id = uid(600), uid(1)  # plan_id sorts far ahead of task_id
        task = make_change(None, 'task', task_data('Parent task'), 'init', record_id=task_id)
        plan = make_change(
            None, 'plan',
            {'task_id': task_id, 'steps': ['Step 1'], 'state': 'approved', 'completion_check': 'Verified'},
            'init', record_id=plan_id,
        )
        extras = [make_change(None, 'entity', entity_data(f'Item {i}'), 'init', record_id=uid(i)) for i in range(2, 56)]
        seed_all((self.ws1,), [task, plan, *extras])

        proxy2 = MinimalRemoteProxy(self.ws2)
        res = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': proxy2})
        self.assertEqual(res['status'], 'synced')
        self.assertTrue(res['verified'])
        self.assertEqual(len(self.cloud.inventory()['items']), 56)
        self.assertEqual(len(self.ws2.inventory()['items']), 56)

        for batches in (self.cloud.apply_batches, proxy2.apply_batches):
            self.assertGreaterEqual(len(batches), 2)
            self.assertTrue(all(len(b) <= 50 for b in batches))
            batch_id_sets = [{e['record']['id'] for e in b} for b in batches]
            self.assertTrue(any({task_id, plan_id} <= ids for ids in batch_id_sets))

    def test_plan_referencing_conflicted_or_missing_task_evicted_to_conflict(self):
        task_id, plan_id = uid(610), uid(611)
        # Task is conflicting between ws1 (task) and ws2 (decision with same ID).
        put(self.ws1, task_id, 'task', task_data('Task A'))
        put(self.ws2, task_id, 'decision', {'title': 'Decision B', 'state': 'proposed', 'rationale': 'Different kind'})
        put(self.ws1, plan_id, 'plan', {
            'task_id': task_id, 'steps': ['Do it'], 'state': 'proposed', 'completion_check': 'Done',
        })

        res = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': self.ws2})
        self.assertEqual(res['status'], 'conflict')
        reasons = {c['id']: c['reason'] for c in res['conflicts']}
        self.assertEqual(reasons[task_id], 'kind_mismatch')
        self.assertEqual(reasons[plan_id], 'dependency_conflict')

    # ---- Legacy handoff drain & routing ----

    def test_handoff_drain_propagates_to_all_workspaces_and_publishes_routing(self):
        existing = uid(701)
        created = uid(702)
        pointer = uid(703)
        base_task = make_change(None, 'task', task_data('Prior task'), 'init', record_id=existing)
        brief = make_change(
            None, 'brief',
            {'summary': 'Portfolio test', 'people': [{'name': 'Jane Doe', 'email': 'jane@acme.example'}]},
            'init', record_id=brief_id(self.project_id),
        )
        seed_all((self.cloud, self.ws1, self.ws2), [base_task, brief])

        self.cloud.queue_handoff(
            710,
            {'op': 'create', 'id': created, 'kind': 'task', 'data': task_data('Handoff task')},
            {'op': 'create', 'id': pointer, 'kind': 'entity', 'data': comms_pointer_data(1, related=[created])},
        )
        self.cloud.queue_handoff(
            711,
            {
                'op': 'complete_task',
                'id': existing,
                'expected_state': 'open',
                'completed_on': '2026-12-06',
                'results': 'Completed via email',
                'sources': [source_item(5, 'Done email')],
            },
        )

        res = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': MinimalRemoteProxy(self.ws2)})
        self.assertEqual(res['status'], 'synced')
        self.assertTrue(res['verified'])
        self.assertEqual(res['handoffs']['status'], 'checked')
        self.assertEqual(res['handoffs']['delivered'], 2)
        self.assertEqual(res['routing']['status'], 'current')
        self.assertIsNotNone(self.cloud.rules)

        for store in (self.cloud, self.ws1, self.ws2):
            self.assertEqual(read_one(store, created)['record']['data']['title'], 'Handoff task')
            self.assertEqual(read_one(store, pointer)['record']['data']['related'], [created])
            done = read_one(store, existing)['record']['data']
            self.assertEqual(done['state'], 'completed')
            self.assertEqual(done['results'], 'Completed via email')

    def test_handoff_crash_recovery_from_prior_local_commit_and_lost_ack(self):
        target, existing = uid(720), uid(721)
        seed_all((self.cloud, self.ws1, self.ws2), [make_change(None, 'task', task_data('Prior'), 'init', record_id=existing)])
        hid = self.cloud.queue_handoff(
            722,
            {'op': 'create', 'id': target, 'kind': 'task', 'data': task_data('Delivered once')},
            {'op': 'append_sources', 'id': existing, 'sources': [source_item(9)]},
        )

        # Simulate legacy Inbox crash after local commit on ws1, before cloud.apply.
        ws1_inv = self.ws1.inventory()
        cloud_inv = self.cloud.inventory()
        inbox = Inbox(
            self.ws1, self.cloud,
            {i['id']: i for i in ws1_inv['items']},
            {i['id']: i for i in cloud_inv['items']},
            ws1_inv['token'], cloud_inv['token'],
        )
        with patch.object(self.cloud, 'apply', side_effect=MemoryClientError('transport_unavailable')):
            inbox.drain()
        self.assertIsNone(read_one(self.cloud, target))
        self.assertIsNotNone(read_one(self.ws1, target))

        # Now lose ack reply after server commits ack; portfolio_sync checks status and finishes cleanly.
        orig_handoff = self.cloud.handoff

        def lose_ack(op, **args):
            result = orig_handoff(op, **args)
            if op == 'ack':
                raise MemoryClientError('outcome_unknown')
            return result

        with patch.object(self.cloud, 'handoff', side_effect=lose_ack):
            res = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': self.ws2})
        self.assertEqual(res['status'], 'synced')
        self.assertEqual(res['handoffs']['delivered'], 1)
        self.assertEqual(self.cloud.inbox[hid]['state'], 'delivered')
        for store in (self.cloud, self.ws1, self.ws2):
            self.assertEqual(read_one(store, target)['record']['data']['title'], 'Delivered once')
            self.assertEqual(len(read_one(store, existing)['record']['data']['sources']), 1)

    def test_handoff_uncertain_ack_never_reports_synced(self):
        target = uid(730)
        self.cloud.queue_handoff(731, {'op': 'create', 'id': target, 'kind': 'task', 'data': task_data('Pending ack')})
        orig_handoff = self.cloud.handoff

        def drop_ack_before_commit(op, **args):
            if op == 'ack':
                raise MemoryClientError('outcome_unknown')
            return orig_handoff(op, **args)

        with patch.object(self.cloud, 'handoff', side_effect=drop_ack_before_commit):
            res = synchronize(self.cloud, {'ws1': self.ws1})
        self.assertEqual(res['status'], 'partial')
        self.assertFalse(res['verified'])
        self.assertEqual(res['handoffs']['status'], 'pending')
        self.assertEqual(res['handoffs']['awaiting_verification'], 1)

    def test_handoff_blocked_by_erasure_on_workspace(self):
        target = uid(740)
        seed_all((self.cloud, self.ws1, self.ws2), [make_change(None, 'task', task_data('Old'), 'init', record_id=target)])
        erase(self.ws2, target)
        hid = self.cloud.queue_handoff(741, {'op': 'append_sources', 'id': target, 'sources': [source_item(3)]})

        res = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': self.ws2})
        self.assertEqual(res['status'], 'partial')
        self.assertEqual(res['handoffs']['status'], 'pending')
        self.assertEqual(res['handoffs']['conflict_ids'], [hid])
        # Erasure still propagated cleanly across stores without resurrecting the record.
        self.assertTrue(read_one(self.cloud, target)['record'].get('erased'))

    def test_handoff_not_supported_does_not_block_sync(self):
        self.cloud.handoff_unsupported = True
        put(self.ws1, uid(750), 'task', task_data('Normal sync'))
        res = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': self.ws2})
        self.assertEqual(res['status'], 'synced')
        self.assertEqual(res['handoffs']['status'], 'not_supported')
        self.assertEqual(res['routing']['status'], 'not_supported')

    # ---- Partial failures, uncertainty safety, fast-path sync, replica hook ----

    def test_remote_marker_failure_keeps_the_cloud_reason_and_blocks_workspace_writes(self):
        import io
        from contextlib import redirect_stdout
        from tools import portfolio_cli, portfolio_workspace as ws

        remote = ws.RemoteStore(dict(instance_id=uid(1), recovery_epoch=uid(2), project_id=self.project_id),
                                self.project_id, dict(machine_id='other', id='ws2', path='/projects/client'))
        failure = MemoryClientError('temporarily_unavailable', detail='HTTP 503 · retry budget exhausted')

        def run_device(argv, **kwargs):
            output = io.StringIO()
            with patch.object(sys, 'stdin', io.TextIOWrapper(io.BytesIO(kwargs['input']))), redirect_stdout(output):
                code = portfolio_cli.main(['device'])
            return subprocess.CompletedProcess(argv, code, output.getvalue().encode(), b'')

        with patch.object(ws, 'machine', return_value='here'), patch.object(ws.fleet_routes, 'verified_route',
                return_value='other'), patch.object(portfolio_cli, 'device', side_effect=failure), \
                patch.object(ws.subprocess, 'run', side_effect=run_device):
            result = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': remote})
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(result['errors'], [{'workspace_id': 'ws2', 'phase': 'inspect',
                         'code': failure.code, 'detail': f'Cloud marker check: {failure.detail}'}])
        self.assertEqual(next(w for w in result['workspaces'] if w['id'] == 'ws2')['applied'], 0)

    def test_partial_workspace_failure_syncs_healthy_workspaces_and_never_reports_synced(self):
        put(self.ws1, uid(801), 'task', task_data('Healthy write'))

        class FailingWorkspace:
            project_id = self.project_id

            def inventory(self):
                raise ConnectionError('remote host unreachable')

            def read(self, ids, expected_token):
                raise ConnectionError('remote host unreachable')

            def apply(self, changes, expected_token):
                raise ConnectionError('remote host unreachable')

        res = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': self.ws2, 'ws_dead': FailingWorkspace()})
        self.assertEqual(res['status'], 'partial')
        self.assertFalse(res['verified'])
        by_ws = {w['id']: w for w in res['workspaces']}
        self.assertEqual(by_ws['ws_dead']['status'], 'error')
        self.assertIsNone(by_ws['ws_dead']['pending'])
        # Reachable healthy counterparts were individually verified against cloud and confirmed synced.
        self.assertEqual(by_ws['ws1']['status'], 'synced')
        self.assertEqual(by_ws['ws1']['pending'], 0)
        self.assertEqual(by_ws['ws2']['status'], 'synced')
        self.assertEqual(by_ws['ws2']['pending'], 0)
        self.assertEqual(read_one(self.cloud, uid(801))['record']['data']['title'], 'Healthy write')
        self.assertEqual(read_one(self.ws2, uid(801))['record']['data']['title'], 'Healthy write')

    def test_sync_with_unavailable_replica_confirms_healthy_workspace_without_claiming_global_sync(self):
        entry = make_change(None, 'task', task_data('Agreed work'), 'init', record_id=uid(802))
        seed_all((self.cloud, self.ws1), [entry])

        class UnavailableReplica:
            def inventory(self):
                raise ValueError('Workspace is unavailable')

            def read(self, ids, expected_token):
                raise ValueError('Workspace is unavailable')

            def apply(self, changes, expected_token):
                raise ValueError('Workspace is unavailable')

        res = synchronize(self.cloud, {'ws1': self.ws1, 'ws_offline': UnavailableReplica()}, mode='sync')
        self.assertEqual(res['status'], 'partial')
        self.assertFalse(res['verified'])
        by_ws = {w['id']: w for w in res['workspaces']}
        self.assertEqual(by_ws['ws1']['status'], 'synced')
        self.assertEqual(by_ws['ws1']['pending'], 0)
        self.assertEqual(by_ws['ws_offline']['status'], 'error')
        self.assertIsNone(by_ws['ws_offline']['pending'])

    def test_uncertainty_on_one_workspace_prevents_marking_sibling_synced(self):
        put(self.ws1, uid(803), 'task', task_data('Uncertain sibling write'))

        class UncertainApplyProxy(MinimalRemoteProxy):
            def apply(self, changes, expected_token):
                raise MemoryClientError('outcome_unknown')

        res = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': UncertainApplyProxy(self.ws2)})
        self.assertEqual(res['status'], 'partial')
        self.assertFalse(res['verified'])
        self.assertEqual(res['uncertain_ids'], [uid(803)])
        by_ws = {w['id']: w for w in res['workspaces']}
        self.assertEqual(by_ws['ws2']['status'], 'uncertain')
        self.assertNotEqual(by_ws['ws1']['status'], 'synced')

    def test_uncertain_cloud_apply_stops_workspace_writes_and_reports_partial(self):
        put(self.ws1, uid(810), 'task', task_data('Upload candidate'))

        def fail_cloud(idx, changes):
            raise MemoryClientError('outcome_unknown')

        self.cloud.before_apply = fail_cloud
        res = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': self.ws2})
        self.assertEqual(res['status'], 'partial')
        self.assertFalse(res['verified'])
        self.assertEqual(res['uncertain_ids'], [uid(810)])
        self.assertIsNone(read_one(self.ws2, uid(810)))

    def test_stale_cloud_apply_makes_zero_workspace_writes(self):
        put(self.ws1, uid(815), 'task', task_data('WS1 task'))

        def mutate_cloud(idx, changes):
            self.cloud.before_apply = None
            put(self.cloud, uid(816), 'task', task_data('Concurrent cloud write'))

        self.cloud.before_apply = mutate_cloud
        res = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': self.ws2})
        self.assertEqual(res['status'], 'partial')
        self.assertFalse(res['verified'])
        self.assertEqual(res['uncertain_ids'], [])
        self.assertIsNone(read_one(self.ws2, uid(815)))

    def test_post_apply_drift_caught_by_verification(self):
        put(self.ws1, uid(820), 'task', task_data('Will drift'))

        def sneak_write(idx, changes, result):
            # Concurrent edit right after cloud.apply succeeds.
            put(self.ws2, uid(821), 'task', task_data('Sneaky concurrent write'))

        self.cloud.after_apply = sneak_write
        res = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': self.ws2})
        self.assertEqual(res['status'], 'partial')
        self.assertFalse(res['verified'])

    def test_sync_mode_fast_path_skips_record_reads_when_already_agreed(self):
        seed_all((self.cloud, self.ws1, self.ws2), [
            make_change(None, 'task', task_data(f'T{i}'), 'init', record_id=uid(830 + i))
            for i in range(5)
        ])
        proxy1 = MinimalRemoteProxy(self.ws1)
        self.cloud.read_calls.clear()
        self.cloud.apply_batches.clear()

        res = synchronize(self.cloud, {'ws1': proxy1, 'ws2': self.ws2}, mode='sync')
        self.assertEqual(res['status'], 'synced')
        self.assertTrue(res['verified'])
        # Only empty-list pin checks (`[]`), zero record body reads and zero applies!
        self.assertTrue(all(call == [] for call in self.cloud.read_calls))
        self.assertTrue(all(call == [] for call in proxy1.read_calls))
        self.assertEqual(self.cloud.apply_batches, [])
        self.assertEqual(proxy1.apply_batches, [])

    def test_workspace_replica_hook_runs_before_inventory(self):
        order = []

        class SpyReplica:
            def receive(self, ws, cloud):
                order.append(('receive', ws, cloud))

        self.ws1.replica = SpyReplica()
        orig_inv = self.ws1.inventory

        def spy_inv():
            order.append(('inventory', self.ws1))
            return orig_inv()

        with patch.object(self.ws1, 'inventory', side_effect=spy_inv):
            res = synchronize(self.cloud, {'ws1': self.ws1})
        self.assertEqual(res['status'], 'synced')
        self.assertEqual(order[0][0], 'receive')
        self.assertEqual(order[1][0], 'inventory')

    def test_module_keeps_tools_imports_lazy(self):
        code = (
            "import sys, tools.portfolio_sync; "
            "eager = [m for m in sys.modules if m.startswith('tools.') and m != 'tools.portfolio_sync']; "
            "assert not eager, f'unexpected eager imports: {eager}'"
        )
        proc = subprocess.run(
            [sys.executable, '-c', code],
            cwd=str(Path(__file__).resolve().parent.parent),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

    def test_conflict_resolution_picking_cloud_explicitly(self):
        rid = uid(840)
        base = make_change(None, 'decision', {'title': 'DB', 'state': 'proposed', 'rationale': 'Initial'}, 'init', record_id=rid)
        seed_all((self.cloud, self.ws1, self.ws2), [base])
        put(self.cloud, rid, 'decision', {'title': 'DB', 'state': 'accepted', 'rationale': 'Cloud decision'})
        put(self.ws1, rid, 'decision', {'title': 'DB', 'state': 'proposed', 'rationale': 'WS1 decision'})

        first = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': self.ws2})
        self.assertEqual(first['status'], 'conflict')
        cloud_rev = next(v['revision'] for v in first['conflicts'][0]['versions'] if v['workspace_id'] == 'cloud')

        second = synchronize(
            self.cloud,
            {'ws1': self.ws1, 'ws2': self.ws2},
            choices=[{'id': rid, 'workspace_id': 'cloud', 'revision': cloud_rev}],
        )
        self.assertEqual(second['status'], 'synced')
        self.assertEqual(second['applied']['resolved'], [rid])
        for store in (self.cloud, self.ws1, self.ws2):
            env = read_one(store, rid)
            self.assertEqual(env['record']['data']['rationale'], 'Cloud decision')
            self.assertIn('WS1 decision', {h['record']['data']['rationale'] for h in env['history']})

    def test_unconverted_v1_record_surfaces_conflict_without_crashing(self):
        rid = uid(845)
        legacy = {
            'record': {
                'id': rid,
                'written_at': '2025-01-01T00:00:00Z',
                'kind': 'note',
                'data': {'text': 'Unconverted v1 note'},
            },
            'history': [],
        }
        self.ws1.apply([legacy], self.ws1.inventory()['token'], strict_current=False)
        put(self.ws1, uid(846), 'task', task_data('Valid v2 task'))

        res = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': self.ws2})
        self.assertEqual(res['status'], 'conflict')
        self.assertEqual([c['id'] for c in res['conflicts']], [rid])
        self.assertEqual(res['conflicts'][0]['reason'], 'unconverted_record')
        # Valid v2 task still synced cleanly across all stores.
        self.assertEqual(read_one(self.cloud, uid(846))['record']['data']['title'], 'Valid v2 task')
        self.assertEqual(read_one(self.ws2, uid(846))['record']['data']['title'], 'Valid v2 task')

    def test_retyping_task_referenced_by_existing_plan_evicted_to_conflict(self):
        task_id, plan_id = uid(850), uid(851)
        task = make_change(None, 'task', task_data('Linked task'), 'init', record_id=task_id)
        plan = make_change(
            None, 'plan',
            {'task_id': task_id, 'steps': ['Step 1'], 'state': 'approved', 'completion_check': 'Done'},
            'init', record_id=plan_id,
        )
        seed_all((self.cloud, self.ws1), [task, plan])
        # ws2 has only task (no plan) and retypes task -> decision.
        self.ws2.apply([task], self.ws2.inventory()['token'])
        put(self.ws2, task_id, 'decision', {'title': 'Retyped', 'state': 'proposed', 'rationale': 'Changed kind'})

        res = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': self.ws2})
        self.assertEqual(res['status'], 'conflict')
        reasons = {c['id']: c['reason'] for c in res['conflicts']}
        self.assertEqual(reasons[task_id], 'dependency_conflict')
        self.assertEqual(read_one(self.cloud, task_id)['record']['kind'], 'task')

    def test_workspace_stale_during_apply_syncs_other_workspace_and_reports_partial(self):
        put(self.ws1, uid(860), 'task', task_data('Shared upload'))

        class StaleOnApplyProxy(MinimalRemoteProxy):
            def apply(self, changes, expected_token):
                raise StaleView('workspace changed concurrently')

        res = synchronize(self.cloud, {
            'ws1': self.ws1,
            'ws2': StaleOnApplyProxy(self.ws2),
            'ws3': MinimalRemoteProxy(self.ws3),
        })
        self.assertEqual(res['status'], 'partial')
        self.assertFalse(res['verified'])
        by_ws = {w['id']: w for w in res['workspaces']}
        self.assertEqual(by_ws['ws2']['status'], 'stale')
        self.assertEqual(by_ws['ws2']['error'], 'view_conflict')
        self.assertEqual(by_ws['ws2']['pending'], 1)
        self.assertEqual(read_one(self.cloud, uid(860))['record']['data']['title'], 'Shared upload')
        self.assertEqual(read_one(self.ws3, uid(860))['record']['data']['title'], 'Shared upload')

    def test_handoff_local_receipt_digest_mismatch_conflicts(self):
        target = uid(870)
        hid = self.cloud.queue_handoff(871, {'op': 'create', 'id': target, 'kind': 'task', 'data': task_data('From queue')})
        # Plant a conflicting local applied_handoff digest on ws1.
        self.ws1.apply([], self.ws1.inventory()['token'], handoff=(hid, '0' * 64, [target]))

        res = synchronize(self.cloud, {'ws1': self.ws1})
        self.assertEqual(res['status'], 'partial')
        self.assertEqual(res['handoffs']['status'], 'pending')
        self.assertEqual(res['handoffs']['conflict_ids'], [hid])
        self.assertIsNone(read_one(self.cloud, target))

    # ---- Second-pass: complete expected_revisions, stale sibling/causal updates, offline competitors ----

    def test_complete_expected_revisions_succeeds_including_absent_workspace(self):
        rid = uid(880)
        base = make_change(None, 'task', task_data('Base'), 'init', record_id=rid)
        seed_all((self.cloud, self.ws1, self.ws2), [base])
        put(self.ws1, rid, 'task', task_data('WS1 branch'))
        put(self.ws2, rid, 'task', task_data('WS2 branch'))
        # ws3 does not have rid ('absent').

        first = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': self.ws2, 'ws3': self.ws3})
        self.assertEqual(first['status'], 'conflict')
        revs = {v['workspace_id']: v['revision'] for v in first['conflicts'][0]['versions']}
        expected_map = {'cloud': revs['cloud'], 'ws1': revs['ws1'], 'ws2': revs['ws2'], 'ws3': 'absent'}

        res = synchronize(
            self.cloud,
            {'ws1': self.ws1, 'ws2': self.ws2, 'ws3': self.ws3},
            choices=[{
                'id': rid,
                'workspace_id': 'ws1',
                'revision': revs['ws1'],
                'expected_revisions': expected_map,
            }],
        )
        self.assertEqual(res['status'], 'synced')
        self.assertTrue(res['verified'])
        for store in self._stores():
            self.assertEqual(read_one(store, rid)['record']['data']['title'], 'WS1 branch')

    def test_stale_sibling_causal_update_invalidates_choice_even_when_chosen_unchanged(self):
        rid = uid(881)
        base = make_change(None, 'task', task_data('Base'), 'init', record_id=rid)
        seed_all((self.cloud, self.ws1, self.ws2), [base])
        put(self.ws1, rid, 'task', task_data('WS1 branch'))
        put(self.ws2, rid, 'task', task_data('WS2 branch v1'))

        first = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': self.ws2})
        revs = {v['workspace_id']: v['revision'] for v in first['conflicts'][0]['versions']}

        # Competing sibling ws2 makes a causal update after inspection; ws1 is unchanged!
        put(self.ws2, rid, 'task', task_data('WS2 branch v2 (important followup)'))

        res = synchronize(
            self.cloud,
            {'ws1': self.ws1, 'ws2': self.ws2},
            choices=[{
                'id': rid,
                'workspace_id': 'ws1',
                'revision': revs['ws1'],
                'expected_revisions': {'cloud': revs['cloud'], 'ws1': revs['ws1'], 'ws2': revs['ws2']},
            }],
        )
        self.assertEqual(res['status'], 'conflict')
        self.assertEqual(res['conflicts'][0]['reason'], 'choice_revision_mismatch')
        self.assertIn('ws2', res['conflicts'][0]['detail'])
        # Zero overwrites on any store.
        self.assertEqual(read_one(self.cloud, rid)['record']['data']['title'], 'Base')
        self.assertEqual(read_one(self.ws2, rid)['record']['data']['title'], 'WS2 branch v2 (important followup)')

    def test_absent_sibling_becoming_present_invalidates_choice(self):
        rid = uid(882)
        base = make_change(None, 'task', task_data('Base'), 'init', record_id=rid)
        seed_all((self.cloud, self.ws1, self.ws2), [base])
        put(self.ws1, rid, 'task', task_data('WS1 branch'))
        put(self.ws2, rid, 'task', task_data('WS2 branch'))

        first = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': self.ws2, 'ws3': self.ws3})
        revs = {v['workspace_id']: v['revision'] for v in first['conflicts'][0]['versions']}

        # ws3 was 'absent' at inspection time and then created its own version.
        put(self.ws3, rid, 'task', task_data('WS3 late creation'))

        res = synchronize(
            self.cloud,
            {'ws1': self.ws1, 'ws2': self.ws2, 'ws3': self.ws3},
            choices=[{
                'id': rid,
                'workspace_id': 'ws1',
                'revision': revs['ws1'],
                'expected_revisions': {'cloud': revs['cloud'], 'ws1': revs['ws1'], 'ws2': revs['ws2'], 'ws3': 'absent'},
            }],
        )
        self.assertEqual(res['status'], 'conflict')
        self.assertEqual(res['conflicts'][0]['reason'], 'choice_revision_mismatch')
        self.assertIn('ws3', res['conflicts'][0]['detail'])
        self.assertEqual(read_one(self.cloud, rid)['record']['data']['title'], 'Base')

    def test_causal_cloud_update_invalidates_choice(self):
        rid = uid(883)
        base = make_change(None, 'task', task_data('Base'), 'init', record_id=rid)
        seed_all((self.cloud, self.ws1, self.ws2), [base])
        put(self.ws1, rid, 'task', task_data('WS1 branch'))
        put(self.ws2, rid, 'task', task_data('WS2 branch'))

        first = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': self.ws2})
        revs = {v['workspace_id']: v['revision'] for v in first['conflicts'][0]['versions']}

        # Cloud advances causally after inspection (e.g., direct cloud edit).
        put(self.cloud, rid, 'task', task_data('Direct cloud update'))

        res = synchronize(
            self.cloud,
            {'ws1': self.ws1, 'ws2': self.ws2},
            choices=[{
                'id': rid,
                'workspace_id': 'ws1',
                'revision': revs['ws1'],
                'expected_revisions': {'cloud': revs['cloud'], 'ws1': revs['ws1'], 'ws2': revs['ws2']},
            }],
        )
        self.assertEqual(res['status'], 'conflict')
        self.assertEqual(res['conflicts'][0]['reason'], 'choice_revision_mismatch')
        self.assertIn('cloud', res['conflicts'][0]['detail'])
        self.assertEqual(read_one(self.cloud, rid)['record']['data']['title'], 'Direct cloud update')

    def test_new_workspace_appearing_after_inspection_invalidates_choice(self):
        rid = uid(884)
        base = make_change(None, 'task', task_data('Base'), 'init', record_id=rid)
        seed_all((self.cloud, self.ws1, self.ws2), [base])
        put(self.ws1, rid, 'task', task_data('WS1 branch'))
        put(self.ws2, rid, 'task', task_data('WS2 branch'))

        # Owner inspected with only ws1 and ws2 online.
        first = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': self.ws2})
        revs = {v['workspace_id']: v['revision'] for v in first['conflicts'][0]['versions']}

        # ws3 comes online before resolution (even if absent on ws3).
        res = synchronize(
            self.cloud,
            {'ws1': self.ws1, 'ws2': self.ws2, 'ws3': self.ws3},
            choices=[{
                'id': rid,
                'workspace_id': 'ws1',
                'revision': revs['ws1'],
                'expected_revisions': {'cloud': revs['cloud'], 'ws1': revs['ws1'], 'ws2': revs['ws2']},
            }],
        )
        self.assertEqual(res['status'], 'conflict')
        self.assertEqual(res['conflicts'][0]['reason'], 'choice_revision_mismatch')
        self.assertIn('ws3', res['conflicts'][0]['detail'])
        self.assertEqual(read_one(self.cloud, rid)['record']['data']['title'], 'Base')

    def test_offline_competitor_invalidates_choice_whether_omitted_or_failing(self):
        rid = uid(885)
        base = make_change(None, 'task', task_data('Base'), 'init', record_id=rid)
        seed_all((self.cloud, self.ws1, self.ws2), [base])
        put(self.ws1, rid, 'task', task_data('WS1 branch'))
        put(self.ws2, rid, 'task', task_data('WS2 branch'))

        first = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': self.ws2})
        revs = {v['workspace_id']: v['revision'] for v in first['conflicts'][0]['versions']}
        choice = {
            'id': rid,
            'workspace_id': 'ws1',
            'revision': revs['ws1'],
            'expected_revisions': {'cloud': revs['cloud'], 'ws1': revs['ws1'], 'ws2': revs['ws2']},
        }

        # Case 1: ws2 went offline before synchronize (omitted from workspaces dict).
        res_omitted = synchronize(self.cloud, {'ws1': self.ws1}, choices=[choice])
        self.assertEqual(res_omitted['status'], 'conflict')
        self.assertEqual(res_omitted['conflicts'][0]['reason'], 'offline_competitor')
        self.assertIn('ws2', res_omitted['conflicts'][0]['detail'])
        self.assertEqual(read_one(self.cloud, rid)['record']['data']['title'], 'Base')

        # Case 2: ws2 passed in workspaces but fails inventory (even without expected_revisions).
        class OfflineWs:
            project_id = self.project_id

            def inventory(self):
                raise ValueError('Workspace did not confirm the operation.')

            def read(self, ids, expected_token):
                raise ValueError('Workspace did not confirm the operation.')

            def apply(self, changes, expected_token):
                raise ValueError('Workspace did not confirm the operation.')

        res_failed = synchronize(
            self.cloud,
            {'ws1': self.ws1, 'ws2': OfflineWs()},
            choices=[{'id': rid, 'workspace_id': 'ws1', 'revision': revs['ws1']}],
        )
        self.assertEqual(res_failed['status'], 'partial')
        self.assertEqual(res_failed['conflicts'][0]['reason'], 'offline_competitor')
        self.assertEqual(read_one(self.cloud, rid)['record']['data']['title'], 'Base')

    def test_midflight_sibling_causal_edit_before_cloud_apply_aborts_without_cloud_write(self):
        rid = uid(886)
        base = make_change(None, 'task', task_data('Base'), 'init', record_id=rid)
        seed_all((self.cloud, self.ws1, self.ws2), [base])
        put(self.ws1, rid, 'task', task_data('WS1 branch'))
        put(self.ws2, rid, 'task', task_data('WS2 branch'))

        first = synchronize(self.cloud, {'ws1': self.ws1, 'ws2': self.ws2})
        revs = {v['workspace_id']: v['revision'] for v in first['conflicts'][0]['versions']}

        # Wrap ws2 so after Step 3 reads rid, ws2 immediately receives a concurrent causal edit
        # BEFORE Step 6 can call cloud.apply().
        mutated = {'done': False}

        class MutatingAfterReadProxy(MinimalRemoteProxy):
            def read(self, ids, expected_token):
                out = super().read(ids, expected_token)
                if ids and not mutated['done']:
                    mutated['done'] = True
                    put(self._backing, rid, 'task', task_data('WS2 mid-flight causal edit'))
                return out

        self.cloud.apply_batches.clear()
        res = synchronize(
            self.cloud,
            {'ws1': self.ws1, 'ws2': MutatingAfterReadProxy(self.ws2)},
            choices=[{
                'id': rid,
                'workspace_id': 'ws1',
                'revision': revs['ws1'],
                'expected_revisions': {'cloud': revs['cloud'], 'ws1': revs['ws1'], 'ws2': revs['ws2']},
            }],
        )
        self.assertEqual(res['status'], 'partial')
        self.assertFalse(res['verified'])
        # Pre-apply sibling pin check aborted BEFORE cloud.apply() was called!
        self.assertEqual(self.cloud.apply_batches, [])
        self.assertEqual(read_one(self.cloud, rid)['record']['data']['title'], 'Base')

    def test_expected_revisions_schema_validation(self):
        rid = uid(887)
        put(self.cloud, rid, 'task', task_data('T'))
        rev = self.cloud.inventory()['items'][0]['digest']
        with self.assertRaisesRegex(ValueError, 'include cloud'):
            synchronize(self.cloud, {'ws1': self.ws1}, choices=[{
                'id': rid, 'workspace_id': 'ws1', 'revision': rev,
                'expected_revisions': {'ws1': rev},
            }])
        with self.assertRaisesRegex(ValueError, 'contradicts'):
            synchronize(self.cloud, {'ws1': self.ws1}, choices=[{
                'id': rid, 'workspace_id': 'cloud', 'revision': rev,
                'expected_revisions': {'cloud': '0' * 64},
            }])

    # ---- Real CloudStore & RemoteStore coordination ----

    def test_real_cloud_store_routing_and_legacy_handoff_drain(self):
        # Build a real CloudStore backed by an in-memory signed service client enforcing exact wire formats.
        backing = LocalStore(self.root / 'real_cloud_db', self.project_id)
        backing.root.mkdir(mode=0o700)
        brief_rec = make_change(
            None, 'brief',
            {'summary': 'Real CloudStore project', 'people': [{'name': 'Pat Lee', 'email': 'pat@corp.example'}]},
            'init', record_id=brief_id(self.project_id),
        )
        backing.apply([brief_rec], backing.inventory()['token'])
        self.ws1.apply([brief_rec], self.ws1.inventory()['token'])

        created_task = uid(890)
        hid = uid(891)
        payload = {'actions': [{'op': 'create', 'id': created_task, 'kind': 'task', 'data': task_data('Legacy handoff task')}]}
        inbox = {
            hid: {
                'id': hid,
                'project_id': self.project_id,
                'payload': payload,
                'digest': digest(payload),
                'state': 'pending',
                'created_at': '2026-12-06T10:00:00+00:00',
            }
        }
        state = {'routing_token': None, 'publish_calls': 0, 'rules': None}

        def hex_token(raw: str) -> str:
            return digest(raw)

        class FakeCloudClient:
            config = {'instance_id': uid(1), 'recovery_epoch': uid(2)}

            def invoke(self, route, request):
                inv = backing.inventory()
                cur_tok = hex_token(inv['token'])
                if route == '/v1/reconcile/inventory':
                    if 'expected_token' in request and request['expected_token'] != cur_tok:
                        raise MemoryClientError('view_conflict')
                    return {'status': 'ready', 'data': {
                        'token': cur_tok, 'items': inv['items'], 'next_after_id': None, 'total': len(inv['items']),
                    }}
                if route == '/v1/reconcile/read':
                    if request['expected_token'] != cur_tok:
                        raise MemoryClientError('view_conflict')
                    recs = backing.read(request['ids'], inv['token']) if request['ids'] else []
                    return {'status': 'ready', 'data': {'token': cur_tok, 'records': recs, 'remaining': 0}}
                if route == '/v1/reconcile/apply':
                    if request['expected_token'] != cur_tok:
                        raise MemoryClientError('view_conflict')
                    res = backing.apply(request['changes'], inv['token'])
                    return {'status': 'ready', 'data': {'token': hex_token(res['token']), 'changed': res['changed']}}
                if route == '/v1/reconcile/handoff':
                    op = request['op']
                    if op == 'pending':
                        rows = [dict(v) for k, v in sorted(inbox.items())
                                if k > request.get('after_id', '') and v['state'] in ('pending', 'claimed')]
                        return {'status': 'ready', 'data': {
                            'items': rows[:4], 'next_after_id': None, 'routing_token': state['routing_token'],
                        }}
                    if op == 'publish':
                        if request['expected_token'] != cur_tok:
                            raise MemoryClientError('view_conflict')
                        state['publish_calls'] += 1
                        state['rules'] = request['rules']
                        state['routing_token'] = cur_tok
                        return {'status': 'ready', 'data': {'token': cur_tok}}
                    row = inbox[request['id']]
                    if op == 'claim':
                        row['state'] = 'claimed'
                    elif op == 'ack':
                        if request['expected_token'] != cur_tok:
                            raise MemoryClientError('view_conflict')
                        row['state'] = 'delivered'
                        row.pop('payload', None)
                    return {'status': 'ready', 'data': {k: v for k, v in row.items() if k != 'payload'}}
                raise AssertionError(f'unexpected route: {route}')

        real_cloud = CloudStore(FakeCloudClient(), self.project_id)
        events = []
        first = synchronize(real_cloud, {'ws1': self.ws1, 'ws2': MinimalRemoteProxy(self.ws2)}, progress=events.append)
        self.assertEqual(first['status'], 'synced')
        self.assertTrue(first['verified'])
        self.assertEqual(first['handoffs']['delivered'], 1)
        self.assertEqual(first['routing']['status'], 'current')
        self.assertEqual(state['publish_calls'], 1)
        self.assertEqual(read_one(self.ws1, created_task)['record']['data']['title'], 'Legacy handoff task')
        self.assertEqual(read_one(self.ws2, created_task)['record']['data']['title'], 'Legacy handoff task')

        # Progress events use conflict_count (int), never colliding with list-valued conflicts.
        for event in events:
            self.assertNotIn('conflicts', event)

        # Second reconcile when routing_token already matches cloud_token skips redundant publish!
        second = synchronize(real_cloud, {'ws1': self.ws1, 'ws2': MinimalRemoteProxy(self.ws2)})
        self.assertEqual(second['status'], 'synced')
        self.assertEqual(second['routing']['status'], 'current')
        self.assertEqual(state['publish_calls'], 1)

        # Direct cloud write invalidates routing_token; sync mode refreshes stale routing automatically!
        put(backing, uid(892), 'entity', {'type': 'person', 'name': 'Alex Rivera', 'email': 'alex@partner.example'})
        third = synchronize(real_cloud, {'ws1': self.ws1, 'ws2': MinimalRemoteProxy(self.ws2)}, mode='sync')
        self.assertEqual(third['status'], 'synced')
        self.assertEqual(third['routing']['status'], 'current')
        self.assertEqual(state['publish_calls'], 2)

    def test_remote_store_transient_handoff_digest_failure_is_not_misclassified_as_conflict(self):
        target = uid(895)
        self.cloud.queue_handoff(896, {'op': 'create', 'id': target, 'kind': 'task', 'data': task_data('Queued')})

        class RemoteProxyFailingHandoffDigest(MinimalRemoteProxy):
            def handoff_digest(self, hid, token):
                # Mirrors tools.portfolio_workspace.invoke() failure on remote disconnect.
                raise ValueError('Workspace did not confirm the operation. Inspect that machine before retrying.')

        res = synchronize(self.cloud, {'ws1': RemoteProxyFailingHandoffDigest(self.ws1)})
        self.assertEqual(res['status'], 'partial')
        self.assertEqual(res['handoffs']['status'], 'pending')
        self.assertEqual(res['handoffs']['conflicts'], 0)
        self.assertEqual(res['handoffs']['conflict_ids'], [])
        self.assertEqual(res['handoffs']['error'], 'workspace_unavailable')


if __name__ == '__main__':
    unittest.main()

"""Isolated offline tests for tools/portfolio_records.py (Contract #2)."""
from __future__ import annotations

from copy import deepcopy
import sys
import unittest
from uuid import uuid4

from tools.memory.client import MemoryClientError
from tools.memory.handoff import create_id as handoff_create_id
from tools.memory.validation import MemoryError as ValidationError, validate as validate_wire
from tools.portfolio_records import comms_pointer_id, moved_task_id, records
from tools.reconcile_records import (
    accept_change,
    brief_id,
    canonical,
    digest,
    make_change,
    profile_id,
    summarize,
    tombstone,
    validate_project_envelope,
)


CONFIG = {
    'instance_id': str(uuid4()),
    'recovery_epoch': str(uuid4()),
}


class FakeCloudClient:
    """In-memory multi-project reconcile service enforcing MAVEN wire/CAS invariants."""

    def __init__(self, *, handoff_supported: bool = True, inventory_page_size: int = 1000):
        self.config = dict(CONFIG)
        self.projects: dict[str, dict[str, dict]] = {}
        self.handoffs: dict[str, list[dict]] = {}
        self.handoff_supported = handoff_supported
        self.inventory_page_size = inventory_page_size
        self.calls: list[tuple[str, dict]] = []
        self.hooks: dict[str, list] = {}

    def ensure_project(self, project_id: str) -> None:
        self.projects.setdefault(project_id, {})
        self.handoffs.setdefault(project_id, [])

    def put_raw(self, project_id: str, envelope: dict) -> dict:
        self.ensure_project(project_id)
        env = deepcopy(envelope)
        self.projects[project_id][env['record']['id']] = env
        return env

    def add_pending_handoff(
        self,
        project_id: str,
        payload: dict,
        *,
        handoff_id: str | None = None,
        state: str = 'pending',
        created_at: str = '2026-12-19T01:00:00Z',
    ) -> dict:
        self.ensure_project(project_id)
        item = {
            'id': handoff_id or str(uuid4()),
            'created_at': created_at,
            'project_id': project_id,
            'state': state,
            'digest': digest(payload),
            'payload': deepcopy(payload),
        }
        self.handoffs[project_id].append(item)
        self.handoffs[project_id].sort(key=lambda row: row['id'])
        return deepcopy(item)

    def add_hook(self, route: str, fn) -> None:
        self.hooks.setdefault(route, []).append(fn)

    def token(self, project_id: str) -> str:
        store = self.projects.get(project_id, {})
        items = [summarize(store[rid]) for rid in sorted(store)]
        return digest({'project_id': project_id, 'items': items})

    def invoke(self, route: str, request: dict) -> dict:
        self.calls.append((route, deepcopy(request)))
        try:
            validate_wire(route, request)
        except ValidationError as exc:
            raise MemoryClientError(exc.status, detail=exc.metadata.get('detail')) from None

        if route in self.hooks and self.hooks[route]:
            hook = self.hooks[route].pop(0)
            override = hook(route, request, self)
            if override is not None:
                return override

        pid = request['project_id']
        if pid not in self.projects:
            raise MemoryClientError('project_unavailable')

        action = route.rsplit('/', 1)[-1]
        if action == 'inventory':
            return self._inventory(pid, request)
        if action == 'read':
            return self._read(pid, request)
        if action == 'apply':
            return self._apply(pid, request)
        if action == 'handoff':
            return self._handoff(pid, request)
        raise MemoryClientError('unsupported_operation')

    def _inventory(self, pid: str, request: dict) -> dict:
        tok = self.token(pid)
        if 'expected_token' in request and request['expected_token'] != tok:
            raise MemoryClientError('view_conflict')
        store = self.projects[pid]
        all_items = [summarize(store[rid]) for rid in sorted(store)]
        after = request.get('after_id')
        filtered = [item for item in all_items if after is None or item['id'] > after]
        limit = min(request.get('limit', self.inventory_page_size), self.inventory_page_size)
        page = filtered[:limit]
        next_after = page[-1]['id'] if len(filtered) > len(page) else None
        return {
            'status': 'ready',
            'data': {
                'token': tok,
                'items': page,
                'total': len(all_items),
                'next_after_id': next_after,
            },
        }

    def _read(self, pid: str, request: dict) -> dict:
        tok = self.token(pid)
        if request['expected_token'] != tok:
            raise MemoryClientError('view_conflict')
        store = self.projects[pid]
        ids = request['ids']
        out = []
        for rid in ids:
            if rid not in store:
                raise MemoryClientError('record_unavailable')
            out.append(deepcopy(store[rid]))
        return {
            'status': 'ready',
            'data': {
                'token': tok,
                'records': out,
                'remaining': 0,
            },
        }

    def _apply(self, pid: str, request: dict) -> dict:
        tok = self.token(pid)
        if request['expected_token'] != tok:
            raise MemoryClientError('view_conflict')
        store = self.projects[pid]
        changes = request['changes']
        for env in changes:
            validate_project_envelope(env, pid, strict_current=True)
            rid = env['record']['id']
            prev = store.get(rid)
            if prev is not None and prev['record'].get('erased'):
                raise MemoryClientError('erased_record')
            try:
                accept_change(prev, env)
            except ValueError as exc:
                raise MemoryClientError('invalid_request', detail=str(exc)) from None

        changed = []
        next_store = deepcopy(store)
        for env in changes:
            rid = env['record']['id']
            if next_store.get(rid) != env:
                next_store[rid] = deepcopy(env)
                changed.append(rid)

        # Enforce plan.task_id and retyped_tasks invariants like reconcile_transport.
        for rid in changed:
            rec = next_store[rid]['record']
            if rec.get('kind') == 'plan':
                tid = rec['data']['task_id']
                target = next_store.get(tid)
                if not target or target['record'].get('kind') != 'task':
                    raise MemoryClientError('invalid_request', detail='plan.task_id must name an existing task')
            prev = store.get(rid)
            if prev and prev['record'].get('kind') == 'task' and rec.get('kind') != 'task':
                if any(
                    not e['record'].get('erased')
                    and e['record'].get('kind') == 'plan'
                    and e['record']['data'].get('task_id') == rid
                    for e in next_store.values()
                ):
                    raise MemoryClientError('invalid_request', detail='linked task cannot change kind')

        self.projects[pid] = next_store
        return {
            'status': 'ready',
            'data': {
                'token': self.token(pid),
                'changed': changed,
            },
        }

    def _handoff(self, pid: str, request: dict) -> dict:
        if not self.handoff_supported:
            raise MemoryClientError('unsupported_operation')
        if request['op'] != 'pending':
            raise MemoryClientError('unsupported_operation')
        after = request.get('after_id')
        rows = [
            deepcopy(row)
            for row in self.handoffs.get(pid, [])
            if row['state'] in ('pending', 'claimed') and (after is None or row['id'] > after)
        ]
        page = rows[:4]
        next_after = page[-1]['id'] if len(rows) > 4 else None
        return {
            'status': 'ready',
            'data': {
                'items': page,
                'next_after_id': next_after,
                'routing_token': None,
            },
        }


def _task_data(title: str = 'Ship release', **extra) -> dict:
    return {'title': title, 'state': 'open', 'added_on': '2026-12-19', **extra}


class PortfolioRecordsValidationTests(unittest.TestCase):
    def setUp(self):
        self.project_id = str(uuid4())
        self.client = FakeCloudClient()
        self.client.ensure_project(self.project_id)

    def test_invalid_inputs_fail_before_cloud_calls(self):
        with self.assertRaises(ValueError):
            records(None, self.project_id, 'records')
        with self.assertRaises(ValueError):
            records(self.client, 'not-a-uuid', 'records')
        with self.assertRaises(ValueError):
            records(self.client, self.project_id, 'delete')
        with self.assertRaises(ValueError):
            records(self.client, self.project_id, 'records', bogus=1)
        with self.assertRaises(ValueError):
            records(self.client, self.project_id, 'records', kind='erased')
        with self.assertRaises(ValueError):
            records(self.client, self.project_id, 'records', kind=[])
        with self.assertRaises(ValueError):
            records(self.client, self.project_id, 'records', include_history='yes')
        with self.assertRaises(ValueError):
            records(self.client, self.project_id, 'records', ids='not-a-list')
        with self.assertRaises(ValueError):
            records(self.client, self.project_id, 'save', kind='task', data=_task_data(), revision='a' * 64)
        with self.assertRaises(ValueError):
            records(self.client, self.project_id, 'save', kind='note', data={'title': 'legacy'})
        with self.assertRaises(ValueError):
            records(self.client, self.project_id, 'save', kind='task', data={'title': 'missing added_on', 'state': 'open'})
        with self.assertRaises(ValueError):
            records(self.client, self.project_id, 'save', kind='task', data=_task_data(password='secret'))
        with self.assertRaises(ValueError):
            records(self.client, self.project_id, 'save', id=str(uuid4()), kind='brief', data={'summary': 'wrong id'})
        with self.assertRaises(ValueError):
            records(self.client, self.project_id, 'undo', id=str(uuid4()), revision='bad')
        with self.assertRaises(ValueError):
            records(self.client, self.project_id, 'move', id=str(uuid4()), revision='a' * 64, destination_id=self.project_id)
        self.assertEqual(self.client.calls, [])

    def test_lazy_imports_avoid_eager_cloudstore_cycle(self):
        # Reloading in isolation should not eagerly pull in CloudStore or reconcile_records.
        saved = {k: sys.modules.pop(k) for k in list(sys.modules) if k in (
            'tools.portfolio_records', 'tools.memory.reconcile_cloud', 'tools.reconcile_records'
        )}
        try:
            import tools.portfolio_records as pr
            self.assertIn('records', dir(pr))
            self.assertNotIn('tools.memory.reconcile_cloud', sys.modules)
            self.assertNotIn('tools.reconcile_records', sys.modules)
        finally:
            sys.modules.update(saved)


class PortfolioRecordsReadTests(unittest.TestCase):
    def setUp(self):
        self.project_id = str(uuid4())
        self.client = FakeCloudClient(inventory_page_size=20)
        self.client.ensure_project(self.project_id)

    def test_reads_all_v2_and_legacy_v1_kinds_filters_and_excludes_erased(self):
        task_id = str(uuid4())
        v2_samples = [
            (profile_id(self.project_id), 'profile', {'body': 'Owner profile'}),
            (brief_id(self.project_id), 'brief', {'summary': 'Project brief'}),
            (str(uuid4()), 'preference', {'title': 'Concise', 'summary': 'Keep concise', 'scope': 'project'}),
            (str(uuid4()), 'skill', {'name': 'deploy', 'when_to_use': 'On release', 'steps': ['Build'], 'verification': 'Pass'}),
            (str(uuid4()), 'reference', {'name': 'API', 'read_when': 'Before edits', 'state': 'active', 'as_of': '2026-12-19', 'body': 'Spec'}),
            (task_id, 'task', _task_data('Core task')),
            (str(uuid4()), 'decision', {'title': 'Use cloud', 'state': 'accepted', 'rationale': 'Uniform store'}),
            (str(uuid4()), 'risk', {'title': 'Latency', 'state': 'open'}),
            (str(uuid4()), 'plan', {'task_id': task_id, 'steps': ['Step 1'], 'state': 'approved', 'completion_check': 'Tests green'}),
            (str(uuid4()), 'entity', {'type': 'person', 'name': 'Alex'}),
            (str(uuid4()), 'outcome', {'title': 'Shipped', 'occurred_on': '2026-12-19', 'observed': 'All green'}),
        ]
        created = {}
        for rid, kind, data in v2_samples:
            res = records(self.client, self.project_id, 'save', id=rid, kind=kind, data=data)
            self.assertTrue(res['changed'])
            created[kind] = res['record']

        # Add an unconverted legacy v1 record and an erased record directly in cloud.
        legacy_id = str(uuid4())
        legacy_env = make_change(None, 'note', {'title': 'Old v1 note', 'body': 'Preserved'}, 'legacy', record_id=legacy_id)
        self.client.put_raw(self.project_id, legacy_env)

        erased_id = str(uuid4())
        self.client.put_raw(self.project_id, tombstone(None, record_id=erased_id))

        all_res = records(self.client, self.project_id, 'records')
        kinds_found = {item['kind'] for item in all_res['items']}
        self.assertEqual(kinds_found, {k for _, k, _ in v2_samples} | {'note'})
        self.assertNotIn(erased_id, {item['id'] for item in all_res['items']})
        self.assertTrue(all('history' not in item for item in all_res['items']))

        # Single kind filter & collection kind filter.
        notes = records(self.client, self.project_id, 'records', kind='note')
        self.assertEqual(len(notes['items']), 1)
        self.assertEqual(notes['items'][0]['id'], legacy_id)

        subset = records(self.client, self.project_id, 'records', kind=['task', 'decision'])
        self.assertEqual({item['kind'] for item in subset['items']}, {'task', 'decision'})

        # ids filter excludes erased and absent IDs.
        by_ids = records(
            self.client, self.project_id, 'records',
            ids=[task_id, legacy_id, erased_id, str(uuid4())],
            include_history=True,
        )
        self.assertEqual({item['id'] for item in by_ids['items']}, {task_id, legacy_id})
        self.assertTrue(all(item['history'] == [] for item in by_ids['items']))

    def test_reads_more_than_max_batch_records(self):
        ids = []
        for i in range(65):
            rid = str(uuid4())
            env = make_change(None, 'task', _task_data(f'Task {i}'), 'seed', record_id=rid)
            self.client.put_raw(self.project_id, env)
            ids.append(rid)

        res = records(self.client, self.project_id, 'records', kind='task')
        self.assertEqual(len(res['items']), 65)
        self.assertEqual({item['id'] for item in res['items']}, set(ids))


class PortfolioRecordsSaveTests(unittest.TestCase):
    def setUp(self):
        self.project_id = str(uuid4())
        self.client = FakeCloudClient()
        self.client.ensure_project(self.project_id)

    def test_create_reserved_brief_and_profile_when_id_omitted(self):
        brief = records(self.client, self.project_id, 'save', kind='brief', data={'summary': 'Nexus brief'})
        profile = records(self.client, self.project_id, 'save', kind='profile', data={'body': 'Owner'})
        self.assertEqual(brief['record']['id'], brief_id(self.project_id))
        self.assertEqual(profile['record']['id'], profile_id(self.project_id))

    def test_create_only_guards_against_overwrite_and_supports_idempotent_retry(self):
        req_id = str(uuid4())
        first = records(self.client, self.project_id, 'save', kind='task', data=_task_data('Alpha'), request_id=req_id)
        self.assertTrue(first['changed'])

        # Retrying exact same create with same request_id or explicit id is idempotent.
        calls_before = len(self.client.calls)
        retry_req = records(self.client, self.project_id, 'save', kind='task', data=_task_data('Alpha'), request_id=req_id)
        self.assertFalse(retry_req['changed'])
        self.assertEqual(retry_req['record'], first['record'])
        self.assertFalse(any(r.endswith('/apply') for r, _ in self.client.calls[calls_before:]))

        retry_id = records(self.client, self.project_id, 'save', id=first['record']['id'], kind='task', data=_task_data('Alpha'))
        self.assertFalse(retry_id['changed'])
        self.assertEqual(retry_id['record'], first['record'])

        # Different content with revision=None MUST fail (no overwrite).
        with self.assertRaisesRegex(ValueError, 'already exists'):
            records(self.client, self.project_id, 'save', id=first['record']['id'], kind='task', data=_task_data('Beta'))
        with self.assertRaisesRegex(ValueError, 'already exists'):
            records(self.client, self.project_id, 'save', kind='task', data=_task_data('Beta'), request_id=req_id)

        # Once edited (history non-empty), create-only with original data MUST fail.
        updated = records(
            self.client, self.project_id, 'save',
            id=first['record']['id'], kind='task', data=_task_data('Beta'), revision=first['record']['revision'],
        )
        self.assertTrue(updated['changed'])
        with self.assertRaisesRegex(ValueError, 'already exists'):
            records(self.client, self.project_id, 'save', id=first['record']['id'], kind='task', data=_task_data('Beta'))

    def test_update_preserves_history_rejects_stale_and_handles_idempotent_retry(self):
        created = records(self.client, self.project_id, 'save', kind='task', data=_task_data('V1'))
        rid, rev1 = created['record']['id'], created['record']['revision']

        # No-op save with same data does not write.
        calls_before = len(self.client.calls)
        noop = records(self.client, self.project_id, 'save', id=rid, kind='task', data=_task_data('V1'), revision=rev1)
        self.assertFalse(noop['changed'])
        self.assertFalse(any(r.endswith('/apply') for r, _ in self.client.calls[calls_before:]))

        req = str(uuid4())
        updated = records(
            self.client, self.project_id, 'save',
            id=rid, kind='task', data=_task_data('V2', state='in_progress'),
            revision=rev1, request_id=req,
        )
        self.assertTrue(updated['changed'])
        rev2 = updated['record']['revision']
        self.assertNotEqual(rev2, rev1)

        # Verify history preserved V1.
        fetched = records(self.client, self.project_id, 'records', ids=[rid], include_history=True)['items'][0]
        self.assertEqual(len(fetched['history']), 1)
        self.assertEqual(fetched['history'][0]['record']['data']['title'], 'V1')

        # Retrying the exact same update (e.g. after lost network response) is idempotent.
        retry = records(
            self.client, self.project_id, 'save',
            id=rid, kind='task', data=_task_data('V2', state='in_progress'),
            revision=rev1, request_id=req,
        )
        self.assertFalse(retry['changed'])
        self.assertEqual(retry['record']['revision'], rev2)

        # Retrying rev1 with different data OR different request_id fails as conflict.
        with self.assertRaisesRegex(ValueError, 'Revision conflict'):
            records(self.client, self.project_id, 'save', id=rid, kind='task', data=_task_data('V3'), revision=rev1)
        with self.assertRaisesRegex(ValueError, 'Revision conflict'):
            records(
                self.client, self.project_id, 'save',
                id=rid, kind='task', data=_task_data('V2', state='in_progress'),
                revision=rev1, request_id=str(uuid4()),
            )

    def test_converts_legacy_v1_record_while_preserving_v1_history(self):
        rid = str(uuid4())
        legacy = make_change(None, 'note', {'title': 'Legacy note'}, 'v1', record_id=rid)
        self.client.put_raw(self.project_id, legacy)
        rev = digest(legacy)

        converted = records(
            self.client, self.project_id, 'save',
            id=rid, kind='preference',
            data={'title': 'Converted pref', 'summary': 'Converted from note', 'scope': 'project'},
            revision=rev, reason='Convert v1 note',
        )
        self.assertTrue(converted['changed'])
        item = records(self.client, self.project_id, 'records', ids=[rid], include_history=True)['items'][0]
        self.assertEqual(item['kind'], 'preference')
        self.assertEqual(item['history'][0]['record']['kind'], 'note')

    def test_guards_task_team_fields_linked_plans_and_dedups_sources(self):
        src1 = {'source': 'gmail:a@b.test', 'id': 'm1', 'thread_id': 't1', 'date': '2026-12-19', 'note': 'n1'}
        created = records(
            self.client, self.project_id, 'save',
            kind='task', data=_task_data('Dedup', sources=[src1, dict(src1)]),
        )
        self.assertEqual(created['record']['data']['sources'], [src1])

        # Conflicting duplicate source reference fails.
        with self.assertRaisesRegex(ValueError, 'Duplicate task source'):
            records(
                self.client, self.project_id, 'save',
                kind='task', data=_task_data('Conflict', sources=[src1, {**src1, 'note': 'different'}]),
            )

        # Cannot forge team_assignment on save.
        with self.assertRaisesRegex(ValueError, 'team_assignment'):
            records(
                self.client, self.project_id, 'save',
                kind='task', data=_task_data('Team', team_assignment={'team': 'x'}),
            )

        # Linked plan blocks retyping task.
        tid = created['record']['id']
        plan = records(
            self.client, self.project_id, 'save',
            kind='plan',
            data={'task_id': tid, 'steps': ['One'], 'state': 'approved', 'completion_check': 'Done'},
        )
        self.assertTrue(plan['changed'])
        with self.assertRaisesRegex(ValueError, 'Task kind cannot change'):
            records(
                self.client, self.project_id, 'save',
                id=tid, kind='decision',
                data={'title': 'Converted', 'state': 'accepted', 'rationale': 'Test'},
                revision=created['record']['revision'],
            )

        # Plan targeting missing or non-task ID is rejected before apply.
        with self.assertRaisesRegex(ValueError, 'plan.task_id'):
            records(
                self.client, self.project_id, 'save',
                kind='plan',
                data={'task_id': str(uuid4()), 'steps': ['One'], 'state': 'proposed', 'completion_check': 'Done'},
            )

        # Existing team_assignment may remain unchanged on edit, but cannot be altered or stripped.
        claimed_id = str(uuid4())
        claimed_env = make_change(None, 'task', _task_data('Claimed', team_assignment={'team': 'alpha'}), 'claim', record_id=claimed_id)
        self.client.put_raw(self.project_id, claimed_env)
        edited = records(
            self.client, self.project_id, 'save',
            id=claimed_id, kind='task',
            data=_task_data('Claimed edited', team_assignment={'team': 'alpha'}),
            revision=digest(claimed_env),
        )
        self.assertTrue(edited['changed'])
        with self.assertRaisesRegex(ValueError, 'team_assignment'):
            records(
                self.client, self.project_id, 'save',
                id=claimed_id, kind='task',
                data=_task_data('Stripped'),
                revision=edited['record']['revision'],
            )

        # Updating absent record with non-None revision or saving over erased record fails.
        with self.assertRaisesRegex(ValueError, 'not found'):
            records(
                self.client, self.project_id, 'save',
                id=str(uuid4()), kind='task', data=_task_data('Ghost'), revision='a' * 64,
            )
        erased_id = str(uuid4())
        self.client.put_raw(self.project_id, tombstone(None, record_id=erased_id))
        with self.assertRaises(MemoryClientError) as ctx:
            records(self.client, self.project_id, 'save', id=erased_id, kind='task', data=_task_data('Restore'))
        self.assertEqual(ctx.exception.code, 'erased_record')


class PortfolioRecordsUndoTests(unittest.TestCase):
    def setUp(self):
        self.project_id = str(uuid4())
        self.client = FakeCloudClient()
        self.client.ensure_project(self.project_id)

    def test_multistep_undo_preserves_history_and_supports_idempotent_retry(self):
        v1 = records(self.client, self.project_id, 'save', kind='task', data=_task_data('V1'))['record']
        rid = v1['id']
        # Cannot undo a brand-new record with no history.
        with self.assertRaisesRegex(ValueError, 'no prior change'):
            records(self.client, self.project_id, 'undo', id=rid, revision=v1['revision'])

        v2 = records(self.client, self.project_id, 'save', id=rid, kind='task', data=_task_data('V2'), revision=v1['revision'])['record']
        v3 = records(self.client, self.project_id, 'save', id=rid, kind='task', data=_task_data('V3'), revision=v2['revision'])['record']

        # First undo restores V2 while keeping V1, V2, V3 in history.
        req = str(uuid4())
        u1 = records(self.client, self.project_id, 'undo', id=rid, revision=v3['revision'], request_id=req)
        self.assertTrue(u1['changed'])
        self.assertEqual(u1['record']['data']['title'], 'V2')

        # Retrying the same undo after an uncertain network drop is idempotent.
        u1_retry = records(self.client, self.project_id, 'undo', id=rid, revision=v3['revision'], request_id=req)
        self.assertFalse(u1_retry['changed'])
        self.assertEqual(u1_retry['record'], u1['record'])

        # Second undo restores V1.
        u2 = records(self.client, self.project_id, 'undo', id=rid, revision=u1['record']['revision'])
        self.assertTrue(u2['changed'])
        self.assertEqual(u2['record']['data']['title'], 'V1')

        # History is strictly append-only (4 entries: V1, V2, V3, V2-restored).
        item = records(self.client, self.project_id, 'records', ids=[rid], include_history=True)['items'][0]
        self.assertEqual(len(item['history']), 4)

        # Third undo has nothing earlier left to undo.
        with self.assertRaisesRegex(ValueError, 'no prior change'):
            records(self.client, self.project_id, 'undo', id=rid, revision=u2['record']['revision'])

        # Editing after undo pushes V1 back onto undo stack.
        v4 = records(self.client, self.project_id, 'save', id=rid, kind='task', data=_task_data('V4'), revision=u2['record']['revision'])['record']
        u3 = records(self.client, self.project_id, 'undo', id=rid, revision=v4['revision'])
        self.assertTrue(u3['changed'])
        self.assertEqual(u3['record']['data']['title'], 'V1')

    def test_undo_rejects_stale_erased_and_unconverted_v1_target(self):
        v1 = records(self.client, self.project_id, 'save', kind='task', data=_task_data('V1'))['record']
        v2 = records(self.client, self.project_id, 'save', id=v1['id'], kind='task', data=_task_data('V2'), revision=v1['revision'])['record']
        with self.assertRaisesRegex(ValueError, 'Revision conflict'):
            records(self.client, self.project_id, 'undo', id=v1['id'], revision=v1['revision'])

        # Legacy v1 converted to v2 cannot be undone back to invalid v1 kind.
        legacy_id = str(uuid4())
        legacy = make_change(None, 'note', {'title': 'Old'}, 'v1', record_id=legacy_id)
        self.client.put_raw(self.project_id, legacy)
        conv = records(
            self.client, self.project_id, 'save',
            id=legacy_id, kind='preference',
            data={'title': 'Pref', 'summary': 'Pref', 'scope': 'project'},
            revision=digest(legacy),
        )['record']
        with self.assertRaises(ValueError):
            records(self.client, self.project_id, 'undo', id=legacy_id, revision=conv['revision'])

        erased_id = str(uuid4())
        self.client.put_raw(self.project_id, tombstone(None, record_id=erased_id))
        with self.assertRaises(MemoryClientError) as ctx:
            records(self.client, self.project_id, 'undo', id=erased_id, revision='a' * 64)
        self.assertEqual(ctx.exception.code, 'erased_record')

    def test_undo_recognizes_task_actions_undo_markers(self):
        rid = str(uuid4())
        d1 = _task_data('Step 1')
        d2 = _task_data('Step 2')
        d3 = _task_data('Step 3')
        e1 = make_change(None, 'task', d1, 'create', record_id=rid)
        e2 = make_change(e1, 'task', d2, 'edit 1', record_id=rid)
        e3 = make_change(e2, 'task', d3, 'edit 2', record_id=rid)
        # Simulate a task_actions.py undo of d3 -> d2.
        req = str(uuid4())
        reason = f'MAVEN//NEXUS task undo [request_id:{req}] [base:{digest(e3)}] [result:{digest(d2)}]'
        e4 = make_change(e3, 'task', d2, reason, record_id=rid)
        self.client.put_raw(self.project_id, e4)

        # Next undo via portfolio_records should pop d2 and restore d1 (not ping-pong back to d3).
        res = records(self.client, self.project_id, 'undo', id=rid, revision=digest(e4))
        self.assertTrue(res['changed'])
        self.assertEqual(res['record']['data']['title'], 'Step 1')


class PortfolioRecordsMoveTests(unittest.TestCase):
    def setUp(self):
        self.src_pid = str(uuid4())
        self.dst_pid = str(uuid4())
        self.third_pid = str(uuid4())
        self.client = FakeCloudClient()
        for pid in (self.src_pid, self.dst_pid, self.third_pid):
            self.client.ensure_project(pid)

    def test_move_cancels_source_creates_dest_preserves_provenance_and_is_idempotent(self):
        created = records(
            self.client, self.src_pid, 'save',
            kind='task', data=_task_data('Migrate billing', priority='high', notes='Important context'),
        )['record']
        src_id, src_rev = created['id'], created['revision']

        req = str(uuid4())
        moved = records(
            self.client, self.src_pid, 'move',
            id=src_id, revision=src_rev, destination_id=self.dst_pid, request_id=req,
        )
        self.assertTrue(moved['changed'])
        expected_dest_id = moved_task_id(self.dst_pid, self.src_pid, src_id)
        self.assertEqual(moved['record']['id'], expected_dest_id)
        self.assertEqual(moved['record']['project_id'], self.dst_pid)
        self.assertEqual(moved['record']['data']['title'], 'Migrate billing')
        self.assertEqual(moved['record']['data']['priority'], 'high')
        self.assertEqual(moved['record']['data']['reassigned_from'], {
            'project_id': self.src_pid, 'id': src_id, 'revision': src_rev,
        })
        self.assertEqual(moved['source']['state'], 'cancelled')

        # Verify source was cancelled with reassigned_to and preserved its history.
        src_item = records(self.client, self.src_pid, 'records', ids=[src_id], include_history=True)['items'][0]
        self.assertEqual(src_item['data']['state'], 'cancelled')
        self.assertEqual(src_item['data']['reassigned_to'], {'project_id': self.dst_pid, 'id': expected_dest_id})
        self.assertEqual(len(src_item['history']), 1)
        self.assertEqual(src_item['history'][0]['record']['data']['state'], 'open')

        # Full idempotent retry returns changed=False and does not write.
        calls_before = len(self.client.calls)
        retry = records(
            self.client, self.src_pid, 'move',
            id=src_id, revision=src_rev, destination_id=self.dst_pid, request_id=req,
        )
        self.assertFalse(retry['changed'])
        self.assertEqual(retry['record'], moved['record'])
        self.assertFalse(any(r.endswith('/apply') for r, _ in self.client.calls[calls_before:]))

        # Moving already-moved source to a third project fails (both with old and new revision).
        with self.assertRaises(ValueError):
            records(self.client, self.src_pid, 'move', id=src_id, revision=src_rev, destination_id=self.third_pid)
        with self.assertRaisesRegex(ValueError, 'already moved'):
            records(self.client, self.src_pid, 'move', id=src_id, revision=src_item['revision'], destination_id=self.third_pid)

        # Chained move B -> C preserves multi-hop provenance.
        hop2 = records(
            self.client, self.dst_pid, 'move',
            id=moved['record']['id'], revision=moved['record']['revision'], destination_id=self.third_pid,
        )
        self.assertTrue(hop2['changed'])
        self.assertEqual(hop2['record']['data']['reassigned_from']['project_id'], self.dst_pid)
        self.assertEqual(hop2['record']['data']['reassigned_history'], [
            {'project_id': self.src_pid, 'id': src_id, 'revision': src_rev},
        ])

    def test_partial_move_failure_resumes_idempotently_without_duplication(self):
        created = records(self.client, self.src_pid, 'save', kind='task', data=_task_data('Resume me'))['record']
        src_id, src_rev = created['id'], created['revision']

        # Let step 1 (source apply) succeed, fail step 2 (dest apply) with transport_unavailable.
        apply_count = {'n': 0}

        def fail_second_apply(route, request, client):
            apply_count['n'] += 1
            if apply_count['n'] == 2:
                raise MemoryClientError('transport_unavailable')
            return None

        self.client.add_hook('/v1/reconcile/apply', fail_second_apply)
        self.client.add_hook('/v1/reconcile/apply', fail_second_apply)

        with self.assertRaises(MemoryClientError) as ctx:
            records(self.client, self.src_pid, 'move', id=src_id, revision=src_rev, destination_id=self.dst_pid)
        self.assertEqual(ctx.exception.code, 'outcome_unknown')

        # Source is cancelled; destination has nothing yet.
        src_after = records(self.client, self.src_pid, 'records', ids=[src_id])['items'][0]
        self.assertEqual(src_after['data']['state'], 'cancelled')
        self.assertEqual(records(self.client, self.dst_pid, 'records')['items'], [])

        # Retry completes step 2 cleanly without touching source again.
        resumed = records(self.client, self.src_pid, 'move', id=src_id, revision=src_rev, destination_id=self.dst_pid)
        self.assertTrue(resumed['changed'])
        dst_items = records(self.client, self.dst_pid, 'records')['items']
        self.assertEqual(len(dst_items), 1)
        self.assertEqual(dst_items[0]['id'], resumed['record']['id'])

    def test_move_guards_non_task_linked_plans_team_assignment_and_pending_handoffs(self):
        # Non-task cannot move.
        dec = records(
            self.client, self.src_pid, 'save',
            kind='decision', data={'title': 'Keep', 'state': 'accepted', 'rationale': 'Local'},
        )['record']
        with self.assertRaisesRegex(ValueError, 'Only task'):
            records(self.client, self.src_pid, 'move', id=dec['id'], revision=dec['revision'], destination_id=self.dst_pid)

        # Task with linked plan cannot move.
        task = records(self.client, self.src_pid, 'save', kind='task', data=_task_data('Planned'))['record']
        records(
            self.client, self.src_pid, 'save',
            kind='plan', data={'task_id': task['id'], 'steps': ['Step'], 'state': 'approved', 'completion_check': 'OK'},
        )
        with self.assertRaisesRegex(ValueError, 'plans in the source project'):
            records(self.client, self.src_pid, 'move', id=task['id'], revision=task['revision'], destination_id=self.dst_pid)

        # Task with team_assignment cannot move.
        team_tid = str(uuid4())
        team_env = make_change(None, 'task', _task_data('Claimed', team_assignment={'team': 'alpha'}), 'claim', record_id=team_tid)
        self.client.put_raw(self.src_pid, team_env)
        with self.assertRaisesRegex(ValueError, 'team-assigned'):
            records(self.client, self.src_pid, 'move', id=team_tid, revision=digest(team_env), destination_id=self.dst_pid)

        # Task with pending handoff in source cannot move.
        t2 = records(self.client, self.src_pid, 'save', kind='task', data=_task_data('Handoff target'))['record']
        self.client.add_pending_handoff(self.src_pid, {
            'actions': [{
                'op': 'append_sources',
                'id': t2['id'],
                'sources': [{'source': 'mail:x', 'id': 'm1', 'thread_id': None, 'date': '2026-12-19', 'note': 'ref'}],
            }],
        })
        with self.assertRaisesRegex(ValueError, 'pending handoff'):
            records(self.client, self.src_pid, 'move', id=t2['id'], revision=t2['revision'], destination_id=self.dst_pid)

    def test_move_completed_task_and_preflight_destination_unavailable_leaves_source_untouched(self):
        completed = records(
            self.client, self.src_pid, 'save',
            kind='task', data=_task_data('Finished', state='completed', completed_on='2026-12-18'),
        )['record']
        # Destination project unavailable -> fails before cancelling source.
        missing_dst = str(uuid4())
        with self.assertRaises(MemoryClientError) as ctx:
            records(
                self.client, self.src_pid, 'move',
                id=completed['id'], revision=completed['revision'], destination_id=missing_dst,
            )
        self.assertEqual(ctx.exception.code, 'project_unavailable')
        src_check = records(self.client, self.src_pid, 'records', ids=[completed['id']])['items'][0]
        self.assertEqual(src_check['revision'], completed['revision'])

        # Destination erased at target ID -> fails before cancelling source.
        dest_id = moved_task_id(self.dst_pid, self.src_pid, completed['id'])
        self.client.put_raw(self.dst_pid, tombstone(None, record_id=dest_id))
        with self.assertRaises(MemoryClientError) as ctx:
            records(
                self.client, self.src_pid, 'move',
                id=completed['id'], revision=completed['revision'], destination_id=self.dst_pid,
            )
        self.assertEqual(ctx.exception.code, 'erased_record')
        self.assertEqual(
            records(self.client, self.src_pid, 'records', ids=[completed['id']])['items'][0]['revision'],
            completed['revision'],
        )

        # Valid move of completed task to third_pid preserves completed_on on destination, removes on cancelled source.
        moved = records(
            self.client, self.src_pid, 'move',
            id=completed['id'], revision=completed['revision'], destination_id=self.third_pid,
        )
        self.assertEqual(moved['record']['data']['state'], 'completed')
        self.assertEqual(moved['record']['data']['completed_on'], '2026-12-18')
        src_after = records(self.client, self.src_pid, 'records', ids=[completed['id']])['items'][0]
        self.assertEqual(src_after['data']['state'], 'cancelled')
        self.assertNotIn('completed_on', src_after['data'])


class PortfolioRecordsAssociateTests(unittest.TestCase):
    def setUp(self):
        self.project_id = str(uuid4())
        self.client = FakeCloudClient()
        self.client.ensure_project(self.project_id)

    def test_creates_canonical_comms_pointer_matching_handoff_id_and_dedups(self):
        task = records(self.client, self.project_id, 'save', kind='task', data=_task_data('Follow up'))['record']
        res = records(
            self.client, self.project_id, 'associate',
            source='gmail:owner@example.com',
            id='msg-100',
            thread_id='thr-42',
            date='2026-12-19T14:30:00Z',
            name='Q4 kickoff',
            channel='email',
            participants=['Alice', 'Alice', 'Bob'],
            why='Review association',
            related=[task['id'], task['id']],
        )
        self.assertTrue(res['changed'])
        rec = res['record']
        self.assertEqual(rec['kind'], 'entity')
        expected_id = handoff_create_id(self.project_id, str(uuid4()), 0, 'entity', rec['data'])
        self.assertEqual(rec['id'], expected_id)
        self.assertEqual(rec['id'], comms_pointer_id(self.project_id, 'gmail:owner@example.com', 'msg-100', 'thr-42'))
        self.assertEqual(rec['data']['type'], 'comms-pointer')
        self.assertEqual(rec['data']['participants'], ['Alice', 'Bob'])
        self.assertEqual(rec['data']['related'], [task['id']])

        # Repeated association with different name/why does NOT overwrite provenance and returns changed=False.
        calls_before = len(self.client.calls)
        dup = records(
            self.client, self.project_id, 'associate',
            source='gmail:owner@example.com',
            id='msg-101',
            thread_id='thr-42',
            date='2026-12-20',
            name='Different title should not overwrite',
            why='Different why',
            participants=['Alice'],
        )
        self.assertFalse(dup['changed'])
        self.assertEqual(dup['record'], rec)
        self.assertFalse(any(r.endswith('/apply') for r, _ in self.client.calls[calls_before:]))

        # New participant/related link appends while preserving original provenance and history.
        task2 = records(self.client, self.project_id, 'save', kind='task', data=_task_data('Second task'))['record']
        enriched = records(
            self.client, self.project_id, 'associate',
            source='gmail:owner@example.com',
            id='msg-102',
            thread_id='thr-42',
            date='2026-12-21',
            name='Should still keep Q4 kickoff',
            participants=['Charlie'],
            related=[task2['id']],
        )
        self.assertTrue(enriched['changed'])
        self.assertEqual(enriched['record']['id'], rec['id'])
        self.assertEqual(enriched['record']['data']['name'], 'Q4 kickoff')
        self.assertEqual(enriched['record']['data']['why'], 'Review association')
        self.assertEqual(enriched['record']['data']['participants'], ['Alice', 'Bob', 'Charlie'])
        self.assertEqual(enriched['record']['data']['related'], [task['id'], task2['id']])
        hist = records(self.client, self.project_id, 'records', ids=[rec['id']], include_history=True)['items'][0]['history']
        self.assertEqual(len(hist), 1)

    def test_dedups_preexisting_non_canonical_pointer(self):
        manual_id = str(uuid4())
        manual_env = make_change(
            None, 'entity',
            {
                'type': 'comms-pointer', 'name': 'Manual link', 'channel': 'slack',
                'source': 'slack:work', 'id': 'ts-1', 'thread_id': 'ts-1',
                'date': '2026-12-18', 'participants': [], 'why': 'Manual', 'related': [],
            },
            'manual', record_id=manual_id,
        )
        self.client.put_raw(self.project_id, manual_env)

        res = records(
            self.client, self.project_id, 'associate',
            source='slack:work', id='ts-1', thread_id='ts-1',
            date='2026-12-19', name='Duplicate attempt', channel='slack',
        )
        self.assertFalse(res['changed'])
        self.assertEqual(res['record']['id'], manual_id)
        self.assertEqual(len(records(self.client, self.project_id, 'records', kind='entity')['items']), 1)

    def test_dedups_prior_pending_handoffs_across_multiple_pages(self):
        # Seed 5 unrelated pending handoffs (> 4 page size) plus 1 matching comms-pointer handoff.
        for i in range(5):
            tid = str(uuid4())
            self.client.add_pending_handoff(self.project_id, {
                'actions': [{'op': 'create', 'id': tid, 'kind': 'task', 'data': _task_data(f'Unrelated {i}')}],
            })

        ptr_data = {
            'type': 'comms-pointer', 'name': 'Board call', 'channel': 'meeting',
            'source': 'calendar:work', 'id': 'evt-99', 'thread_id': None,
            'date': '2026-12-19', 'participants': ['Dana'], 'why': 'Prior handoff', 'related': [],
        }
        ptr_id = comms_pointer_id(self.project_id, 'calendar:work', 'evt-99', None)
        staged = self.client.add_pending_handoff(self.project_id, {
            'actions': [{'op': 'create', 'id': ptr_id, 'kind': 'entity', 'data': ptr_data}],
        })

        calls_before = len(self.client.calls)
        res = records(
            self.client, self.project_id, 'associate',
            source='calendar:work', id='evt-99', thread_id=None,
            date='2026-12-19', name='Board call',
        )
        self.assertFalse(res['changed'])
        self.assertEqual(res['record']['id'], ptr_id)
        self.assertEqual(res['pending_handoff']['id'], staged['id'])
        self.assertFalse(any(r.endswith('/apply') for r, _ in self.client.calls[calls_before:]))

        # Adding a new related UUID while a pending handoff stages the same pointer raises conflict.
        task = records(self.client, self.project_id, 'save', kind='task', data=_task_data('Link'))['record']
        with self.assertRaisesRegex(ValueError, 'pending handoff'):
            records(
                self.client, self.project_id, 'associate',
                source='calendar:work', id='evt-99', thread_id=None,
                date='2026-12-19', name='Board call', related=[task['id']],
            )

    def test_associate_degrades_when_handoff_unsupported_but_fails_when_unavailable(self):
        older = FakeCloudClient(handoff_supported=False)
        older.ensure_project(self.project_id)
        created = records(
            older, self.project_id, 'associate',
            source='meeting:zoom', id='z-1', thread_id=None,
            date='2026-12-19', name='Standup',
        )
        self.assertTrue(created['changed'])

        # If handoff check fails due to transport outage, do NOT silently skip dedup.
        self.client.add_hook('/v1/reconcile/handoff', lambda *_: (_ for _ in ()).throw(MemoryClientError('transport_unavailable')))
        with self.assertRaises(MemoryClientError) as ctx:
            records(
                self.client, self.project_id, 'associate',
                source='meeting:zoom', id='z-2', thread_id=None,
                date='2026-12-19', name='Standup 2',
            )
        self.assertEqual(ctx.exception.code, 'transport_unavailable')

    def test_associate_validates_related_and_erased_pointer(self):
        with self.assertRaisesRegex(ValueError, 'Related record not found'):
            records(
                self.client, self.project_id, 'associate',
                source='mail:x', id='m1', thread_id=None,
                date='2026-12-19', name='Missing related', related=[str(uuid4())],
            )

        erased_rel = str(uuid4())
        self.client.put_raw(self.project_id, tombstone(None, record_id=erased_rel))
        with self.assertRaises(MemoryClientError) as ctx:
            records(
                self.client, self.project_id, 'associate',
                source='mail:x', id='m2', thread_id=None,
                date='2026-12-19', name='Erased related', related=[erased_rel],
            )
        self.assertEqual(ctx.exception.code, 'erased_record')

        ptr_id = comms_pointer_id(self.project_id, 'mail:x', 'm3', None)
        self.client.put_raw(self.project_id, tombstone(None, record_id=ptr_id))
        with self.assertRaises(MemoryClientError) as ctx:
            records(
                self.client, self.project_id, 'associate',
                source='mail:x', id='m3', thread_id=None,
                date='2026-12-19', name='Erased pointer',
            )
        self.assertEqual(ctx.exception.code, 'erased_record')

    def test_associate_defaults_claimed_handoff_and_validation(self):
        # Defaults: channel='meeting', participants=[], why='Owner association', related=[], empty string thread_id.
        res = records(
            self.client, self.project_id, 'associate',
            source='meeting:cal', id='cal-1', thread_id='',
            date='2026-12-19', name='Sync call',
            conversation='conv-1', until='2026-12-19T15:00:00Z',
        )
        self.assertTrue(res['changed'])
        data = res['record']['data']
        self.assertEqual(data['channel'], 'meeting')
        self.assertEqual(data['participants'], [])
        self.assertEqual(data['why'], 'Owner association')
        self.assertEqual(data['related'], [])
        self.assertEqual(data['conversation'], 'conv-1')
        self.assertEqual(data['until'], '2026-12-19T15:00:00Z')

        # Claimed handoff also deduplicates without writing.
        ptr_id = comms_pointer_id(self.project_id, 'signal:me', 'sig-1', 'grp-1')
        staged = self.client.add_pending_handoff(
            self.project_id,
            {
                'actions': [{
                    'op': 'create', 'id': ptr_id, 'kind': 'entity',
                    'data': {
                        'type': 'comms-pointer', 'name': 'Signal thread', 'channel': 'signal',
                        'source': 'signal:me', 'id': 'sig-1', 'thread_id': 'grp-1',
                        'date': '2026-12-19', 'participants': [], 'why': 'Prior', 'related': [],
                    },
                }],
            },
            state='claimed',
        )
        deduped = records(
            self.client, self.project_id, 'associate',
            source='signal:me', id='sig-1', thread_id='grp-1',
            date='2026-12-19', name='Signal thread', channel='signal',
        )
        self.assertFalse(deduped['changed'])
        self.assertEqual(deduped['pending_handoff']['state'], 'claimed')
        self.assertEqual(deduped['pending_handoff']['id'], staged['id'])

        # Validation rejects multiline strings and bad dates before touching cloud.
        calls_before = len(self.client.calls)
        with self.assertRaises(ValueError):
            records(
                self.client, self.project_id, 'associate',
                source='mail:x', id='m4', thread_id=None,
                date='2026-12-19', name='Line 1\nLine 2',
            )
        with self.assertRaises(ValueError):
            records(
                self.client, self.project_id, 'associate',
                source='mail:x', id='m5', thread_id=None,
                date='not-a-date', name='Bad date',
            )
        self.assertEqual(len(self.client.calls), calls_before)


class PortfolioRecordsHardeningTests(unittest.TestCase):
    def setUp(self):
        self.project_id = str(uuid4())
        self.client = FakeCloudClient()
        self.client.ensure_project(self.project_id)

    def test_propagates_unavailable_archived_stale_and_view_conflict(self):
        missing_pid = str(uuid4())
        with self.assertRaises(MemoryClientError) as ctx:
            records(self.client, missing_pid, 'records')
        self.assertEqual(ctx.exception.code, 'project_unavailable')

        for code in ('project_archived', 'context_stale', 'not_authorized', 'transport_unavailable'):
            with self.subTest(code=code):
                self.client.add_hook('/v1/reconcile/inventory', lambda _r, _req, _c, c=code: (_ for _ in ()).throw(MemoryClientError(c)))
                with self.assertRaises(MemoryClientError) as err:
                    records(self.client, self.project_id, 'records')
                self.assertEqual(err.exception.code, code)

        # Concurrent view_conflict between inventory and apply propagates cleanly.
        created = records(self.client, self.project_id, 'save', kind='task', data=_task_data('Race'))['record']
        self.client.add_hook('/v1/reconcile/apply', lambda *_: (_ for _ in ()).throw(MemoryClientError('view_conflict')))
        with self.assertRaises(MemoryClientError) as ctx:
            records(
                self.client, self.project_id, 'save',
                id=created['id'], kind='task', data=_task_data('Race 2'), revision=created['revision'],
            )
        self.assertEqual(ctx.exception.code, 'view_conflict')

        # Concurrent view_conflict between inventory and read propagates cleanly (no partial results).
        self.client.add_hook('/v1/reconcile/read', lambda *_: (_ for _ in ()).throw(MemoryClientError('view_conflict')))
        with self.assertRaises(MemoryClientError) as ctx:
            records(self.client, self.project_id, 'records', ids=[created['id']])
        self.assertEqual(ctx.exception.code, 'view_conflict')

        # Empty ids still verifies project availability.
        with self.assertRaises(MemoryClientError) as ctx:
            records(self.client, missing_pid, 'records', ids=[])
        self.assertEqual(ctx.exception.code, 'project_unavailable')

    def test_detects_digest_mismatch_between_inventory_and_read(self):
        created = records(self.client, self.project_id, 'save', kind='task', data=_task_data('Original'))['record']
        tampered = make_change(None, 'task', _task_data('Tampered'), 'tamper', record_id=created['id'])

        def corrupt_read(_route, request, _client):
            return {'status': 'ready', 'data': {'token': request['expected_token'], 'records': [tampered], 'remaining': 0}}

        self.client.add_hook('/v1/reconcile/read', corrupt_read)
        with self.assertRaises(MemoryClientError) as ctx:
            records(self.client, self.project_id, 'records', ids=[created['id']])
        self.assertEqual(ctx.exception.code, 'snapshot_incomplete')

    def test_detects_empty_apply_receipt_as_outcome_unknown(self):
        def empty_apply(_route, request, _client):
            return {'status': 'ready', 'data': {'token': request['expected_token'], 'changed': []}}

        self.client.add_hook('/v1/reconcile/apply', empty_apply)
        with self.assertRaises(MemoryClientError) as ctx:
            records(self.client, self.project_id, 'save', kind='task', data=_task_data('Unconfirmed'))
        self.assertEqual(ctx.exception.code, 'outcome_unknown')

    def test_apply_verified_reads_back_under_acknowledged_token_and_maps_unconfirmed_to_outcome_unknown(self):
        # Verify successful save performs readback under the acknowledged token returned by apply.
        self.client.calls.clear()
        created = records(self.client, self.project_id, 'save', kind='task', data=_task_data('Verified'))
        self.assertTrue(created['changed'])
        expected_token = self.client.token(self.project_id)
        read_calls = [req for route, req in self.client.calls if route == '/v1/reconcile/read']
        self.assertTrue(read_calls)
        self.assertEqual(read_calls[-1]['expected_token'], expected_token)
        self.assertEqual(read_calls[-1]['ids'], [created['record']['id']])

        # Any error on post-apply readback (view_conflict, transport_unavailable, snapshot_incomplete) -> outcome_unknown.
        for code in ('view_conflict', 'transport_unavailable', 'snapshot_incomplete', 'record_unavailable'):
            with self.subTest(readback_error=code):
                self.client.add_hook('/v1/reconcile/read', lambda _r, _req, _c, c=code: (_ for _ in ()).throw(MemoryClientError(c)))
                with self.assertRaises(MemoryClientError) as ctx:
                    records(self.client, self.project_id, 'save', kind='task', data=_task_data(f'Err {code}'))
                self.assertEqual(ctx.exception.code, 'outcome_unknown')

        # Tampered/mismatched envelope returned by post-apply readback -> outcome_unknown.
        tid = str(uuid4())
        tampered = make_change(None, 'task', _task_data('Wrong content'), 'tamper', record_id=tid)

        def tampered_readback(_route, request, _client):
            return {'status': 'ready', 'data': {'token': request['expected_token'], 'records': [tampered], 'remaining': 0}}

        self.client.add_hook('/v1/reconcile/read', tampered_readback)
        with self.assertRaises(MemoryClientError) as ctx:
            records(self.client, self.project_id, 'save', id=tid, kind='task', data=_task_data('Expected content'))
        self.assertEqual(ctx.exception.code, 'outcome_unknown')

        # Non-definitive transport error during apply itself -> outcome_unknown.
        for code in ('transport_unavailable', 'warming', 'aws_service_unavailable'):
            with self.subTest(apply_error=code):
                self.client.add_hook('/v1/reconcile/apply', lambda _r, _req, _c, c=code: (_ for _ in ()).throw(MemoryClientError(c)))
                with self.assertRaises(MemoryClientError) as ctx:
                    records(self.client, self.project_id, 'save', kind='task', data=_task_data(f'Apply {code}'))
                self.assertEqual(ctx.exception.code, 'outcome_unknown')

    def test_comms_pointer_ids_match_handoff_create_id_and_rerouted(self):
        from tools.memory.handoff import rerouted

        cases = [
            ('gmail:owner@example.com', 'msg-1', 'thr-1'),
            ('gmail:owner@example.com', 'msg-2', ''),
            ('calendar:work', 'evt-3', None),
            ('slack:acme', '1700000000.000100', 'C123/1700000000.000100'),
        ]
        for src, item_id, thread_id in cases:
            with self.subTest(src=src, item_id=item_id, thread_id=thread_id):
                data = {
                    'type': 'comms-pointer', 'name': 'Item', 'channel': 'mail',
                    'source': src, 'id': item_id, 'thread_id': thread_id,
                    'date': '2026-12-19', 'participants': [], 'why': 'Test', 'related': [],
                }
                expected = handoff_create_id(self.project_id, str(uuid4()), 0, 'entity', data)
                self.assertEqual(comms_pointer_id(self.project_id, src, item_id, thread_id), expected)

        # Also verify rerouted handoff rebinds to the exact same comms_pointer_id in destination.
        dst_pid = str(uuid4())
        payload = {
            'actions': [{
                'op': 'create',
                'id': comms_pointer_id(self.project_id, 'gmail:a@b.test', 'm1', 't1'),
                'kind': 'entity',
                'data': {
                    'type': 'comms-pointer', 'name': 'Reroute', 'channel': 'mail',
                    'source': 'gmail:a@b.test', 'id': 'm1', 'thread_id': 't1',
                    'date': '2026-12-19', 'participants': [], 'why': 'Test', 'related': [],
                },
            }],
        }
        mapped = rerouted(payload, dst_pid, str(uuid4()))
        self.assertEqual(
            mapped['actions'][0]['id'],
            comms_pointer_id(dst_pid, 'gmail:a@b.test', 'm1', 't1'),
        )

    def test_guards_registry_worker_lifecycle_preferences_and_profile_outside_nexus(self):
        from tools.address_registry import MACHINES, SLUG_MAP, registry_id

        # Address registry types and reserved IDs cannot be authored via ordinary record saves.
        calls_before = len(self.client.calls)
        for reg_type, payload in (
            (SLUG_MAP, {'type': SLUG_MAP, 'name': 'Project slugs', 'projects': {}}),
            (MACHINES, {'type': MACHINES, 'name': 'Machine directory', 'machines': {}}),
        ):
            with self.assertRaisesRegex(ValueError, 'Address registry'):
                records(self.client, self.project_id, 'save', kind='entity', data=payload)
            with self.assertRaisesRegex(ValueError, 'Address registry'):
                records(
                    self.client, self.project_id, 'save',
                    id=registry_id(self.project_id, reg_type),
                    kind='entity', data={'type': 'person', 'name': 'Spoof'},
                )

        # Ordinary non-task records (preferences, decisions, entities) cannot author worker lifecycle metadata.
        with self.assertRaisesRegex(ValueError, 'Worker lifecycle'):
            records(
                self.client, self.project_id, 'save',
                kind='preference',
                data={'title': 'Pref', 'summary': 'Summary', 'scope': 'project', 'team_assignment': {'t': 1}},
            )
        with self.assertRaisesRegex(ValueError, 'Worker lifecycle'):
            records(
                self.client, self.project_id, 'save',
                kind='decision',
                data={'title': 'Dec', 'state': 'accepted', 'rationale': 'R', 'team_close': {'done': True}},
            )

        # Profile and Nexus-scoped preferences are rejected when is_nexus=False.
        with self.assertRaisesRegex(ValueError, 'designated Nexus'):
            records(
                self.client, self.project_id, 'save',
                kind='profile', data={'body': 'Owner'}, is_nexus=False,
            )
        with self.assertRaisesRegex(ValueError, 'designated Nexus'):
            records(
                self.client, self.project_id, 'save',
                kind='preference',
                data={'title': 'Global', 'summary': 'Always concise', 'scope': 'nexus'},
                is_nexus=False,
            )
        self.assertEqual(len(self.client.calls), calls_before)

        # Profile and Nexus-scoped preference succeed when is_nexus=True; project-scoped preference succeeds when is_nexus=False.
        prof = records(
            self.client, self.project_id, 'save',
            kind='profile', data={'body': 'Owner in Nexus'}, is_nexus=True,
        )
        self.assertTrue(prof['changed'])
        nexus_pref = records(
            self.client, self.project_id, 'save',
            kind='preference',
            data={'title': 'Global', 'summary': 'Always concise', 'scope': 'nexus'},
            is_nexus=True,
        )
        self.assertTrue(nexus_pref['changed'])
        proj_pref = records(
            self.client, self.project_id, 'save',
            kind='preference',
            data={'title': 'Local', 'summary': 'Project style', 'scope': 'project'},
            is_nexus=False,
        )
        self.assertTrue(proj_pref['changed'])

        # Editing a preference cannot change its scope (project <-> nexus).
        with self.assertRaisesRegex(ValueError, 'change preference scope'):
            records(
                self.client, self.project_id, 'save',
                id=proj_pref['record']['id'],
                kind='preference',
                data={'title': 'Local', 'summary': 'Promoted', 'scope': 'nexus'},
                revision=proj_pref['record']['revision'],
                is_nexus=True,
            )

        # Existing address registry record cannot be modified or undone via ordinary operations.
        reg_id = registry_id(self.project_id, SLUG_MAP)
        reg_v1 = make_change(None, 'entity', {'type': SLUG_MAP, 'name': 'Slugs', 'projects': {}}, 'init', record_id=reg_id)
        reg_v2 = make_change(reg_v1, 'entity', {'type': SLUG_MAP, 'name': 'Slugs', 'projects': {self.project_id: 'alpha'}}, 'claim', record_id=reg_id)
        self.client.put_raw(self.project_id, reg_v2)
        with self.assertRaisesRegex(ValueError, 'Address registry'):
            records(self.client, self.project_id, 'undo', id=reg_id, revision=digest(reg_v2))

        # Retyping a claimed task to strip team_assignment is rejected.
        claimed_id = str(uuid4())
        claimed_env = make_change(None, 'task', _task_data('Claimed', team_assignment={'team': 'w1'}), 'claim', record_id=claimed_id)
        self.client.put_raw(self.project_id, claimed_env)
        with self.assertRaisesRegex(ValueError, 'team_assignment'):
            records(
                self.client, self.project_id, 'save',
                id=claimed_id, kind='decision',
                data={'title': 'Bypass', 'state': 'accepted', 'rationale': 'No'},
                revision=digest(claimed_env),
            )

        # Ordinary working-directory entity (used by portfolio.py _files) remains allowed.
        wd = records(
            self.client, self.project_id, 'save',
            kind='entity',
            data={'type': 'working-directory', 'name': 'Proj', 'machine_id': 'm1', 'folder': 'proj-1234', 'path': '/tmp/proj-1234'},
            is_nexus=False,
        )
        self.assertTrue(wd['changed'])


if __name__ == '__main__':
    unittest.main()

"""Whole-project MCP orchestration, using two disposable stores and deterministic commit boundaries."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import UUID

from tools.memory.client import MemoryClientError
from tools.reconcile import inspect_views
from tools.reconcile_batch import apply_project, review_project
from tools.reconcile_local import LocalStore, StaleView
from tools.reconcile_records import canonical, make_change


def key(n):
    return str(UUID(int=n))


def entity(n, **fields):
    return make_change(None, 'entity', {'type': 'fixture', 'name': f'Item {n}', **fields}, 'fixture', record_id=key(n))


def choose(n, side='local'):
    return {'id': key(n), 'take': side, 'reason': 'Reviewed independent observation'}


def seed(store, records):
    for start in range(0, len(records), 50):
        LocalStore.apply(store, records[start:start + 50], store.inventory()['token'])


class CloudBoundary(LocalStore):
    def __init__(self, root, project):
        super().__init__(root, project)
        self.requests = []
        self.before = self.after = None

    def apply(self, changes, expected_token):
        self.requests.append(changes)
        if self.before:
            self.before(len(self.requests))
        result = super().apply(changes, expected_token)
        if self.after:
            self.after(len(self.requests))
        return result


class WholeProjectTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.local = LocalStore(Path(tmp.name) / 'local', key(3000))
        self.cloud = CloudBoundary(Path(tmp.name) / 'cloud', key(3000))
        for store in (self.local, self.cloud):
            store.root.mkdir(mode=0o700)

    def review(self, limit=100):
        page = review_project(self.local, self.cloud, limit=limit)
        pins = {key: page[key] for key in ('local_token', 'cloud_token')}
        items = list(page['items'])
        while 'review_cursor' in page:
            self.assertNotIn('review_receipt', page)
            page = review_project(self.local, self.cloud, **pins, review_cursor=page['review_cursor'], limit=limit)
            items.extend(page['items'])
        return {**pins, 'review_receipt': page['review_receipt']}, items

    def apply(self, pins, choices, **opts):
        return apply_project(self.local, self.cloud, choices, **pins, **opts)

    def test_complete_display_not_raw_tokens_or_partial_page_unlocks_apply(self):
        shared = entity(2)
        seed(self.local, [entity(1), shared, entity(3)])
        seed(self.cloud, [shared])
        first = review_project(self.local, self.cloud, limit=1)
        pins = {k: first[k] for k in ('local_token', 'cloud_token')}
        third = inspect_views(self.local, self.cloud, **pins, limit=1, after_id=key(2))
        self.assertNotIn('review_receipt', third)
        self.assertNotIn('review_receipt', first)
        for proof in (None, first['review_cursor'], pins['local_token']):
            with self.assertRaisesRegex(ValueError, 'complete whole-project review'):
                self.apply({**pins, 'review_receipt': proof}, [choose(3)])
        forged = first['review_cursor'].replace(key(1), key(2), 1)
        with self.assertRaisesRegex(ValueError, 'complete whole-project review'):
            review_project(self.local, self.cloud, **pins, review_cursor=forged)
        reviewed, items = self.review(limit=1)
        self.assertEqual([row.get('both', row)['id'] for row in items], list(map(key, (1, 2, 3))))
        self.assertEqual(items[1]['both']['summary'], 'Item 2')
        result = self.apply(reviewed, [choose(3)])
        self.assertEqual((result['verified'], result['status'], result['different']), (True, 'review_required', 1))
        self.assertEqual(self.cloud.requests[0][0]['record']['id'], key(3))
        with self.assertRaises(StaleView):
            self.apply(reviewed, [choose(1)])

    def test_stale_continuation_and_invalid_last_choice_make_no_writes(self):
        seed(self.local, [entity(i) for i in range(1, 54)])
        first = review_project(self.local, self.cloud, limit=2)
        pins = {k: first[k] for k in ('local_token', 'cloud_token')}
        seed(self.cloud, [entity(55)])
        with self.assertRaises(StaleView):
            review_project(self.local, self.cloud, **pins, review_cursor=first['review_cursor'])
        reviewed, _ = self.review()
        choices = [choose(i) for i in range(1, 54)]
        for last in (choose(53, 'cloud'), {**choose(53), 'reason': '  '}, choose(1)):
            with self.assertRaises(ValueError):
                self.apply(reviewed, [*choices[:-1], last])
        self.assertEqual(self.cloud.requests, [])

    def test_greater_than_page_and_batch_task_and_plan_stay_atomic(self):
        task = make_change(None, 'task', {'title': 'Build fixture', 'added_on': '2026-12-11', 'state': 'open'},
                           'fixture', record_id=key(52))
        plan = make_change(None, 'plan', {'task_id': key(52), 'steps': ['Build'], 'state': 'proposed',
                           'completion_check': 'Fixture exists'}, 'fixture', record_id=key(1))
        seed(self.local, [task, plan, *(entity(i) for i in range(2, 52))])
        reviewed, items = self.review(limit=7)
        self.assertEqual([row['id'] for row in items], [key(i) for i in range(1, 53)])
        result = self.apply(reviewed, [choose(i) for i in range(1, 53)])
        self.assertEqual((result['verified'], result['status'], result['batches']), (True, 'synced', 2))
        batches = [{e['record']['id'] for e in batch} for batch in self.cloud.requests]
        self.assertTrue(any({key(52), key(1)} <= batch for batch in batches))
        self.assertTrue(all(len(batch) <= 50 for batch in batches))
        self.assertCountEqual(result['applied_ids'], [key(i) for i in range(1, 53)])

    def test_invalid_retype_and_oversized_explicit_group_preflight_whole_set(self):
        task = make_change(None, 'task', {'title': 'Check', 'added_on': '2026-12-11', 'state': 'open'},
                           'fixture', record_id=key(55))
        plan = make_change(None, 'plan', {'task_id': key(55), 'steps': ['Check'], 'state': 'approved',
                           'completion_check': 'Done'}, 'fixture', record_id=key(56))
        seed(self.cloud, [task, plan])
        seed(self.local, [entity(i) for i in range(1, 54)])
        reviewed, _ = self.review()
        choices = [choose(i) for i in range(1, 54)]
        with self.assertRaisesRegex(ValueError, 'indivisible'):
            self.apply(reviewed, choices, groups=[[c['id'] for c in choices]])
        with self.assertRaisesRegex(ValueError, 'retype'):
            self.apply(reviewed, [*choices, {**choose(55, 'merge'), 'kind': 'risk',
                                            'data': {'title': 'Unverified', 'state': 'open'}}])
        self.assertEqual(self.cloud.requests, [])

    def test_bound_is_exact_wire_including_multibyte_history_header_and_comma(self):
        records = []
        for i in range(1, 4):
            prior = entity(i, observation='海' * 300)
            records.append(make_change(prior, 'entity', {'name': 'Current', 'type': 'fixture'}, 'Updated', record_id=key(i)))
        seed(self.local, records)
        # Real cloud requests have fixed-width UUIDs and token. Exactly two wire envelopes fit.
        def wire(entries):
            return len(canonical({'changes': entries, 'expected_token': 'f'*64, 'project_id': key(3000),
                                  'instance_id': key(3001), 'recovery_epoch': key(3002), 'taxonomy_version': 2}).encode())
        limit = wire(records[:2])
        self.assertGreater(wire(records), limit)
        reviewed, _ = self.review()
        with patch('tools.reconcile_batch.request_limit', return_value=limit - 1):
            with self.assertRaisesRegex(ValueError, 'indivisible'):
                self.apply(reviewed, [choose(i) for i in range(1, 4)], groups=[[key(2), key(3)]])
        self.assertEqual(self.cloud.requests, [])
        with patch('tools.reconcile_batch.request_limit', return_value=limit):
            result = self.apply(reviewed, [choose(i) for i in range(1, 4)])
        self.assertEqual(result['status'], 'synced')
        self.assertEqual(self.cloud.requests, [records[:2], records[2:]])
        self.assertTrue(all(wire(batch) <= limit for batch in self.cloud.requests))

    def test_single_oversize_lossless_merge_blocked_before_any_upload(self):
        seed(self.local, [entity(1), entity(2, body='界' * 90_000)])
        seed(self.cloud, [entity(2, body='山' * 90_000)])
        reviewed, _ = self.review()
        with self.assertRaisesRegex(ValueError, 'with history exceeds'):
            self.apply(reviewed, [choose(1), choose(2)])
        self.assertEqual(self.cloud.requests, [])

    def test_other_id_changes_between_batches_do_not_become_a_fresh_authorization(self):
        seed(self.local, [entity(i) for i in range(1, 53)])
        reviewed, _ = self.review()
        def insert(count):
            if count == 1:
                seed(self.cloud, [entity(900)])
        self.cloud.after = insert
        result = self.apply(reviewed, [choose(i) for i in range(1, 53)])
        self.assertEqual((result['status'], result['error'], result['verified']), ('blocked', 'view_conflict', False))
        self.assertCountEqual(result['applied_ids'], [key(i) for i in range(1, 51)])
        self.assertEqual(len(self.cloud.requests), 1)
        self.assertIsNone(self.cloud.lookup(key(51), self.cloud.inventory()['token']))
        self.assertIsNotNone(self.cloud.lookup(key(900), self.cloud.inventory()['token']))

    def test_cloud_commit_then_local_conflict_identifies_confirmed_side(self):
        seed(self.local, [entity(1)])
        seed(self.cloud, [entity(2)])
        reviewed, _ = self.review()
        self.cloud.after = lambda _: seed(self.local, [entity(3)])
        result = self.apply(reviewed, [choose(1), choose(2, 'cloud')])
        self.assertEqual((result['status'], result['phase'], result['applied_ids'], result['cloud_applied_ids']),
                         ('blocked', 'local_apply', [], [key(1)]))
        self.assertIsNone(self.local.lookup(key(2), self.local.inventory()['token']))

    def test_lost_second_reply_preserves_uncertainty_without_replay(self):
        seed(self.local, [entity(i) for i in range(1, 53)])
        reviewed, _ = self.review()
        def lose(count):
            if count == 2:
                raise MemoryClientError('outcome_unknown')
        self.cloud.after = lose
        result = self.apply(reviewed, [choose(i) for i in range(1, 53)])
        self.assertEqual((result['status'], result['uncertain_ids'], result['verified']),
                         ('uncertain', [key(51), key(52)], False))
        self.assertCountEqual(result['applied_ids'], [key(i) for i in range(1, 51)])
        self.assertEqual(len(self.cloud.requests), 2)
        self.assertEqual(inspect_views(self.local, self.cloud, verify=True)['status'], 'synced')

    def test_final_verify_accepts_unordered_exact_receipt_not_missing_or_duplicate_ids(self):
        seed(self.local, [entity(1), entity(2)])
        reviewed, _ = self.review()
        original = self.cloud.apply
        def reversed_receipt(changes, expected):
            result = original(changes, expected)
            return {**result, 'changed': list(reversed(result['changed']))}
        with patch.object(self.cloud, 'apply', side_effect=reversed_receipt):
            self.assertEqual(self.apply(reviewed, [choose(2), choose(1)])['status'], 'synced')
        for i, invalid in ((3, []), (4, [key(4), key(4)]), (5, [key(99)])):
            seed(self.local, [entity(i)])
            reviewed, _ = self.review()
            def bad_receipt(changes, expected):
                return {**original(changes, expected), 'changed': invalid}
            with patch.object(self.cloud, 'apply', side_effect=bad_receipt):
                result = self.apply(reviewed, [choose(i)])
            self.assertEqual((result['status'], result['uncertain_ids']), ('uncertain', [key(i)]))

    def test_oversize_skill_hints_omit_neither_side_nor_bounded_summary(self):
        def large(char):
            return make_change(None, 'skill', {'name': char*120, 'when_to_use': char*400, 'steps': ['Do it'],
                               'verification': 'Checked'}, 'fixture', record_id=key(7))
        seed(self.local, [large('\U0001d6c2')])
        seed(self.cloud, [large('\U0001d6c3')])
        with patch('tools.reconcile_batch._DISPLAY_BYTES', 12 * 1024):
            reviewed, items = self.review()
        row, = items
        self.assertEqual(row['read_id_for_details'], key(7))
        self.assertCountEqual(row['omitted_skill_hints'], ['local', 'cloud'])
        for side, store in [('local', self.local), ('cloud', self.cloud)]:
            expected, = store.inventory()['items']
            self.assertEqual(row[side], {k: v for k, v in expected.items() if k not in ('name', 'when_to_use')})
        self.assertEqual(self.apply(reviewed, [choose(7)])['status'], 'synced')

    def test_fresh_review_and_final_verify_deliver_approved_handoffs_not_cursor_reads(self):
        try:
            from test_handoff_delivery import Endpoint, task
        except ModuleNotFoundError:
            from tests.test_handoff_delivery import Endpoint, task
        self.cloud = Endpoint(self.cloud.root, self.cloud.project_id)
        seed(self.local, [entity(1), entity(2)])
        def queue(n):
            return self.cloud.queue(n, {'op': 'create', 'kind': 'task', 'id': key(n + 10), 'data': task()})
        first = queue(100)
        page = review_project(self.local, self.cloud, limit=1)
        self.assertEqual((self.cloud.inbox[first]['state'], page['routing']['status']), ('delivered', 'current'))
        second = queue(200)
        pins = {k: page[k] for k in ('local_token', 'cloud_token')}
        while 'review_cursor' in page:
            page = review_project(self.local, self.cloud, **pins, review_cursor=page['review_cursor'], limit=1)
            self.assertNotIn('handoffs', page)
        self.assertEqual(self.cloud.inbox[second]['state'], 'pending')
        result = self.apply({**pins, 'review_receipt': page['review_receipt']}, [choose(1), choose(2)])
        self.assertEqual(self.cloud.inbox[second]['state'], 'delivered')
        self.assertEqual((result['status'], result['phase'], result['verified']), ('blocked', 'verify', False))
        self.assertCountEqual(result['applied_ids'], [key(1), key(2)])
        self.assertEqual(self.cloud.routing_token, self.cloud.inventory()['token'])

    def test_review_combines_pinned_service_pages_without_caller_paging_transport(self):
        from unittest.mock import Mock
        from tools.memory.reconcile_cloud import CloudStore
        from tools.reconcile_records import summarize
        items = [summarize(entity(i)) for i in range(1, 8)]
        token = 'd' * 64
        boundaries = []
        def invoke(route, body):
            if route.endswith('/handoff'):
                raise MemoryClientError('unsupported_operation')
            if route.endswith('/read'):
                self.assertEqual((body['ids'], body['expected_token']), ([], token))
                return {'status': 'ready', 'data': {'token': token, 'records': [], 'remaining': 0}}
            self.assertTrue(route.endswith('/inventory'))
            after = body.get('after_id')
            boundaries.append((after, body.get('expected_token')))
            remaining = [item for item in items if not after or item['id'] > after]
            return {'status': 'ready', 'data': {'token': token, 'total': len(items), 'items': remaining[:3],
                    'next_after_id': remaining[2]['id'] if len(remaining) > 3 else None}}
        client = Mock(config={'instance_id': key(2001), 'recovery_epoch': key(2002)}, invoke=invoke)
        cloud = CloudStore(client, self.local.project_id)
        reads = []
        original_invoke = invoke
        def counted_invoke(route, body):
            if route.endswith('/read'):
                reads.append((body['ids'], body['expected_token']))
            return original_invoke(route, body)
        client.invoke = counted_invoke
        first = review_project(self.local, cloud, limit=4)
        self.assertEqual(boundaries, [(None, None), (key(3), token), (key(6), token)])
        tail = review_project(self.local, cloud, local_token=first['local_token'], cloud_token=token,
                              review_cursor=first['review_cursor'])
        # Continuation page reuses the pinned in-memory snapshot after verifying live tokens.
        self.assertEqual(len(boundaries), 3)
        self.assertIn(([], token), reads)
        self.assertEqual([r['cloud'] for r in first['items'] + tail['items']], items)
        self.assertIn('review_receipt', tail)

    def test_compact_display_paging_honors_limit_200_and_avoids_redundant_apply_reads(self):
        records = [entity(i) for i in range(1, 201)]
        seed(self.local, records)
        inv_calls = {'local': 0, 'cloud': 0}
        read_ids = []
        orig_local_inv = self.local.inventory
        orig_cloud_inv = self.cloud.inventory
        orig_local_read = self.local.read
        def count_local_inv(*a, **kw):
            inv_calls['local'] += 1
            return orig_local_inv(*a, **kw)
        def count_cloud_inv(*a, **kw):
            inv_calls['cloud'] += 1
            return orig_cloud_inv(*a, **kw)
        def count_local_read(ids, *a, **kw):
            if ids:
                read_ids.append(list(ids))
            return orig_local_read(ids, *a, **kw)
        with patch.object(self.local, 'inventory', side_effect=count_local_inv), \
                patch.object(self.cloud, 'inventory', side_effect=count_cloud_inv), \
                patch.object(self.local, 'read', side_effect=count_local_read):
            page = review_project(self.local, self.cloud, limit=200)
            self.assertNotIn('review_cursor', page)
            self.assertEqual(len(page['items']), 200)
            self.assertEqual((inv_calls['local'], inv_calls['cloud']), (1, 1))
            result = apply_project(self.local, self.cloud, [choose(i) for i in range(1, 201)],
                                   page['local_token'], page['cloud_token'], page['review_receipt'])
        self.assertEqual((result['verified'], result['status'], result['batches']), (True, 'synced', 4))
        # Review fetched once, apply reused pinned snapshot and envelopes, verify ran once.
        self.assertEqual((inv_calls['local'], inv_calls['cloud']), (2, 2))
        self.assertEqual(sum(len(chunk) for chunk in read_ids), 200)

    def test_apply_envelope_cache_cap_falls_back_to_batch_resolution(self):
        seed(self.local, [entity(i, note='x' * 200) for i in range(1, 56)])
        reviewed, _ = self.review()
        with patch('tools.reconcile_batch._ENVELOPE_CACHE_BYTES', 4096):
            result = self.apply(reviewed, [choose(i) for i in range(1, 56)])
        self.assertEqual((result['verified'], result['status'], result['batches']), (True, 'synced', 2))
        self.assertCountEqual(result['applied_ids'], [key(i) for i in range(1, 56)])

    def test_stepped_apply_cursor_resumes_cleanly_and_rejects_tamper_replay_and_conflicts(self):
        from tools.reconcile_batch import ReviewRequired
        seed(self.local, [entity(i) for i in range(1, 121)])
        reviewed, _ = self.review(limit=200)
        choices = [choose(i) for i in range(1, 121)]
        step1 = apply_project(self.local, self.cloud, choices, **reviewed, budget=0.0)
        self.assertEqual(step1['status'], 'apply_in_progress')
        self.assertEqual((step1['batches'], step1['completed_batches'], step1['total_batches'], step1['remaining_batches']),
                         (1, 1, 3, 2))
        self.assertEqual(len(step1['applied_ids']), 50)
        self.assertFalse(step1['verified'])
        # Tampered cursor, wrong tokens, or extra choices/receipt are rejected without advancing.
        with self.assertRaises(ReviewRequired):
            apply_project(self.local, self.cloud, choices, step1['local_token'], step1['cloud_token'],
                          apply_cursor=step1['apply_cursor'])
        with self.assertRaises(ReviewRequired):
            apply_project(self.local, self.cloud, [], step1['local_token'], step1['cloud_token'],
                          review_receipt=reviewed['review_receipt'], apply_cursor=step1['apply_cursor'])
        with self.assertRaises(ReviewRequired):
            apply_project(self.local, self.cloud, [], step1['local_token'], step1['cloud_token'],
                          apply_cursor='not-a-uuid.bad')
        step2 = apply_project(self.local, self.cloud, [], step1['local_token'], step1['cloud_token'],
                              apply_cursor=step1['apply_cursor'], budget=0.0)
        self.assertEqual((step2['status'], step2['completed_batches'], step2['remaining_batches'], len(step2['applied_ids'])),
                         ('apply_in_progress', 2, 1, 100))
        # Replaying an already-consumed cursor is rejected.
        with self.assertRaises(ReviewRequired):
            apply_project(self.local, self.cloud, [], step1['local_token'], step1['cloud_token'],
                          apply_cursor=step1['apply_cursor'])
        # Wrong token paired with a live cursor consumes it and fails closed.
        bad = step2['apply_cursor'][:-1] + ('0' if step2['apply_cursor'][-1] != '0' else '1')
        # First finish cleanly via a second stepped flow, then test conflict and outcome_unknown.
        step3 = apply_project(self.local, self.cloud, [], step2['local_token'], step2['cloud_token'],
                              apply_cursor=step2['apply_cursor'], budget=0.0)
        self.assertEqual((step3['status'], step3['verified'], step3['batches']), ('synced', True, 3))
        self.assertCountEqual(step3['applied_ids'], [key(i) for i in range(1, 121)])
        with self.assertRaises(ReviewRequired):
            apply_project(self.local, self.cloud, [], step2['local_token'], step2['cloud_token'],
                          apply_cursor=bad)

        # Concurrent external cloud edit between steps stops with view_conflict and NO cursor.
        seed(self.local, [entity(i) for i in range(201, 261)])
        reviewed2, _ = self.review(limit=200)
        s1 = apply_project(self.local, self.cloud, [choose(i) for i in range(201, 261)], **reviewed2, budget=0.0)
        self.assertEqual(s1['status'], 'apply_in_progress')
        seed(self.cloud, [entity(999)])
        conflict = apply_project(self.local, self.cloud, [], s1['local_token'], s1['cloud_token'],
                                 apply_cursor=s1['apply_cursor'])
        self.assertEqual((conflict['status'], conflict['error'], conflict['phase'], conflict['verified']),
                         ('blocked', 'view_conflict', 'refresh', False))
        self.assertNotIn('apply_cursor', conflict)

        # outcome_unknown never returns an apply_cursor.
        seed(self.local, [entity(i) for i in range(301, 361)])
        reviewed3, _ = self.review(limit=200)
        self.cloud.after = lambda _: (_ for _ in ()).throw(MemoryClientError('outcome_unknown'))
        uncertain = apply_project(self.local, self.cloud, [choose(i) for i in range(301, 361)], **reviewed3, budget=0.0)
        self.assertEqual((uncertain['status'], uncertain['error'], uncertain['verified']),
                         ('uncertain', 'outcome_unknown', False))
        self.assertNotIn('apply_cursor', uncertain)

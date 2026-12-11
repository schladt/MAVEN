"""Local delivery failure boundaries. Real disposable SQLite stores; no network or installed data."""
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import UUID

from tools.memory.client import MemoryClientError
from tools.reconcile import inspect_views
from tools.reconcile_local import LocalStore
from tools.reconcile_records import brief_id, digest, make_change


def uid(n):
    return str(UUID(int=n))


def source(n):
    return dict(source='fixture:qa', id=str(n), thread_id='topic', date='2026-01-05', note='Fixture evidence')


def task(title='Review fixture'):
    return dict(title=title, state='open', added_on='2026-01-01')


def put(store, key, kind, data):
    token = store.inventory()['token']
    entry = make_change(store.lookup(key, token), kind, data, 'Fixture change', record_id=key)
    store.apply([entry], token)
    return entry


def saved(store, key):
    return store.lookup(key, store.inventory()['token'])


class Endpoint(LocalStore):
    def __init__(self, *args):
        super().__init__(*args)
        self.inbox = {}
        self.rules = None
        self.routing_token = None

    def queue(self, n, *actions):
        payload = dict(actions=list(actions))
        key = uid(n)
        self.inbox[key] = dict(id=key, project_id=self.project_id, payload=payload, digest=digest(payload),
                               state='pending', created_at='2026-01-05T12:30:00+00:00')
        return key

    def handoff(self, op, **args):
        if op == 'publish':
            self.read([], args['expected_token'])
            self.rules = args['rules']
            self.routing_token = args['expected_token']
            return dict(token=args['expected_token'])
        if op == 'pending':
            rows = sorted(k for k, v in self.inbox.items() if k > args.get('after_id', '')
                          and v['state'] in ('pending', 'claimed'))
            # One item per page exercises paging even when earlier items have just been acked.
            return dict(items=[dict(self.inbox[k]) for k in rows[:1]], next_after_id=rows[0] if len(rows) > 1 else None,
                        routing_token=self.routing_token)
        row = self.inbox[args['id']]
        if op != 'status':
            if row['digest'] != args['digest'] or row['state'] not in ('pending', 'claimed'):
                raise MemoryClientError('claim_conflict')
            if op == 'ack':
                self.read([], args['expected_token'])
                row['state'] = 'delivered'
                del row['payload']
            elif op == 'claim':
                row['state'] = 'claimed'
            else:
                raise AssertionError(op)
        return {k: v for k, v in row.items() if k != 'payload'}


class HandoffDeliveryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.a, self.b, self.cloud = (cls(root / str(i), uid(999)) for i, cls in enumerate((LocalStore, LocalStore, Endpoint)))
        for store in (self.a, self.b, self.cloud):
            store.root.mkdir(mode=0o700)

    def replicate(self, key, kind, data):
        entry = put(self.cloud, key, kind, data)
        for store in (self.a, self.b):
            store.apply([entry], store.inventory()['token'])

    def test_crash_after_atomic_local_commit_and_lost_ack_on_second_replica(self):
        target, existing = uid(1), uid(2)
        self.replicate(existing, 'task', task('Prior task'))
        item = self.cloud.queue(10, dict(op='create', id=target, kind='task', data=task()),
                                dict(op='append_sources', id=existing, sources=[source(1)]))
        with patch.object(self.cloud, 'apply', side_effect=MemoryClientError('transport_unavailable')):
            first = inspect_views(self.a, self.cloud)
        self.assertEqual((first['status'], self.cloud.inbox[item]['state']), ('review_required', 'claimed'))
        self.assertEqual(self.a.handoff_digest(item, first['local_token']), self.cloud.inbox[item]['digest'])
        self.assertIsNone(saved(self.cloud, target))
        call = self.cloud.handoff
        def lose_ack(op, **args):
            result = call(op, **args)
            if op == 'ack':
                raise MemoryClientError('outcome_unknown')
            return result
        with patch.object(self.cloud, 'handoff', side_effect=lose_ack):
            second = inspect_views(self.b, self.cloud, verify=True)
        self.assertEqual((second['status'], second['handoffs']['delivered']), ('synced', 1))
        self.assertEqual(inspect_views(self.a, self.cloud)['status'], 'synced')
        self.assertEqual(saved(self.cloud, target), saved(self.a, target))
        self.assertEqual(saved(self.cloud, existing)['record']['data']['sources'], [source(1)])
        self.assertEqual(len(saved(self.cloud, existing)['history']), 1)

    def test_receipt_and_all_targets_roll_back_on_local_storage_error(self):
        item = self.cloud.queue(10, *(dict(op='create', kind='task', id=uid(k), data=task(str(k))) for k in (1, 2)))
        token = self.a.inventory()['token']
        with sqlite3.connect(self.a.path) as db:
            db.execute("CREATE TRIGGER stop_second BEFORE INSERT ON records WHEN NEW.id='" + uid(2) + "' "
                       "BEGIN SELECT RAISE(ABORT, 'fixture interruption'); END")
        result = inspect_views(self.a, self.cloud)
        self.assertEqual(result['handoffs']['status'], 'pending')
        self.assertEqual(self.a.inventory(), {'items': [], 'token': token})
        self.assertIsNone(self.a.handoff_digest(item, token))
        self.assertIsNone(saved(self.cloud, uid(1)))

    def test_erased_and_removed_and_wrong_kind_targets_do_not_block_other_pages(self):
        deleted, edited, wrong = uid(1), uid(2), uid(3)
        self.replicate(deleted, 'task', task())
        self.replicate(edited, 'task', {**task(), 'sources': [source(1)]})
        self.replicate(wrong, 'entity', dict(type='contact', name='Fixture Contact'))
        put(self.a, edited, 'task', task())  # Explicit evidence removal after a prior version.
        self.a.install_redactions([deleted])
        for n, key in enumerate((deleted, edited, wrong), 10):
            self.cloud.queue(n, dict(op='append_sources', id=key, sources=[source(1)]))
        self.cloud.queue(20, dict(op='create', id=uid(4), kind='task', data=task('Unaffected')))
        result = inspect_views(self.a, self.cloud)
        self.assertEqual((result['handoffs']['conflicts'], result['handoffs']['delivered']), (3, 1))
        self.assertTrue(saved(self.a, deleted)['record']['erased'])
        self.assertNotIn('sources', saved(self.a, edited)['record']['data'])
        self.assertEqual(saved(self.a, uid(4)), saved(self.cloud, uid(4)))

    def test_reopened_task_and_journal_do_not_reinstate_approved_effects(self):
        key = uid(1)
        self.replicate(key, 'task', task())
        item = self.cloud.queue(10, dict(op='complete_task', id=key, expected_state='open', completed_on='2026-01-05',
                                        sources=[source(1)]))
        with patch.object(self.cloud, 'apply', side_effect=MemoryClientError('outcome_unknown')):
            inspect_views(self.a, self.cloud)
        local = saved(self.a, key)['record']['data']
        self.assertEqual((local['state'], local['completed_on'], local['sources']), ('completed', '2026-01-05', [source(1)]))
        put(self.a, key, 'task', task('Reopened by owner'))
        result = inspect_views(self.a, self.cloud)
        self.assertEqual(result['handoffs']['conflict_ids'], [item])
        self.assertEqual(saved(self.cloud, key)['record']['data']['state'], 'open')
        self.a.install_redactions([key])
        self.assertIsNone(self.a.handoff_digest(item, self.a.inventory()['token']))

    def test_completion_preserves_unrelated_divergence_and_conflicts_on_competing_state(self):
        target, conflict = uid(1), uid(2)
        for key in (target, conflict):
            self.replicate(key, 'task', task())
        put(self.a, target, 'task', task('Unpublished local wording'))
        put(self.cloud, target, 'task', task('Concurrent cloud wording'))
        put(self.cloud, conflict, 'task', {**task(), 'state': 'blocked'})
        for n, key in enumerate((target, conflict), 10):
            self.cloud.queue(n, dict(op='complete_task', id=key, expected_state='open', completed_on='2026-01-06', sources=[source(1)]))
        result = inspect_views(self.a, self.cloud)
        self.assertEqual((result['status'], result['handoffs']['conflict_ids']), ('review_required', [uid(11)]))
        for store, title in ((self.a, 'Unpublished local wording'), (self.cloud, 'Concurrent cloud wording')):
            self.assertEqual(saved(store, target)['record']['data'], {**task(title), 'state': 'completed',
                                                                       'completed_on': '2026-01-06', 'sources': [source(1)]})
        self.assertEqual(saved(self.cloud, conflict)['record']['data']['state'], 'blocked')
        self.assertEqual(result['routing']['status'], 'current')

    def test_oversize_atomic_bundle_is_left_unclaimed(self):
        item = self.cloud.queue(10, *(dict(op='create', id=uid(n), kind='task', data=task(str(n))) for n in (1, 2)))
        # Scaled-down transport bound: each individual record fits, both together cannot.
        with patch('tools.reconcile_handoff.request_limit', return_value=600):
            result = inspect_views(self.a, self.cloud)
        self.assertEqual((result['handoffs']['status'], result['handoffs']['conflict_ids']), ('pending', [item]))
        self.assertEqual(self.cloud.inbox[item]['state'], 'pending')
        self.assertIsNone(saved(self.a, uid(1)))

    def test_pointer_accounts_and_group_members_do_not_become_contact_domains(self):
        for n, data in enumerate((
                dict(type='contact', name='One Owner', aliases=['Owner Alias'], email='owner@owner.test'),
                dict(type='comms-pointer', name='Meeting notice', source='gmail:owner@owner.test', thread_id='a/b',
                     participants=['One Owner <owner@owner.test>', 'Guest <guest@guest.test>']),
                dict(type='comms-pointer', name='Signal fixture', source='signal:fixture', thread_id='digest',
                     conversation='group:G/+=', participants=['Group Guest'])), 1):
            self.replicate(uid(n), 'entity', data)
        self.assertEqual(inspect_views(self.a, self.cloud)['routing']['status'], 'current')
        self.assertEqual({(r['kind'], r['value']) for r in self.cloud.rules}, {
            ('person', 'guest'), ('person', 'guest@guest.test'), ('thread', 'gmail:owner@owner.test/a/b'),
        })

    def test_bounded_slack_pointers_do_not_route_future_dms_or_channel_messages(self):
        for n, conv in enumerate(('D123', 'G456', 'C789'), 1):
            self.replicate(uid(n), 'entity', dict(type='comms-pointer', name='Bounded evidence', source='slack:work',
                           thread_id=f'T:{conv}:123.4', conversation=conv, until='2026-12-01', participants=[]))
        inspect_views(self.a, self.cloud)
        self.assertEqual({(r['kind'], r['value']) for r in self.cloud.rules},
                         {('thread', f'slack:work/T:{conv}:123.4') for conv in ('D123', 'G456', 'C789')})

    def test_approved_effects_never_upload_unpublished_history_even_with_equal_currents(self):
        new, existing = uid(1), uid(2)
        self.replicate(existing, 'task', task('Approved wording'))
        for key in (new, existing):
            put(self.a, key, 'task', task('Unpublished fixture wording'))
            put(self.a, key, 'task', task('Approved wording'))
        self.cloud.queue(10, dict(op='create', kind='task', id=new, data=task('Approved wording')),
                         dict(op='append_sources', id=existing, sources=[source(1)]))
        result = inspect_views(self.a, self.cloud)
        self.assertEqual((result['status'], result['handoffs']['delivered']), ('review_required', 1))
        for key in (new, existing):
            local_titles = [h['record']['data']['title'] for h in saved(self.a, key)['history']]
            self.assertIn('Unpublished fixture wording', local_titles)
            self.assertNotIn('Unpublished fixture wording', str(saved(self.cloud, key)))
        self.assertEqual(saved(self.cloud, existing)['record']['data']['sources'], [source(1)])
        self.assertEqual(saved(self.cloud, new)['history'], [])

    def test_completion_never_replaces_results_and_incomplete_replay_is_not_proof(self):
        for n, prior in enumerate(({}, {'results': 'Local conclusion'}, {'state': 'completed', 'completed_on': '2026-01-06',
                                  'sources': [source(1)]}, {'results': 'Keep earlier conclusion'}), 1):
            self.replicate(uid(n), 'task', {**task(), **prior})
            action = dict(op='complete_task', id=uid(n), expected_state='open', completed_on='2026-01-06', sources=[source(1)])
            self.cloud.queue(10 + n, action if n == 4 else {**action, 'results': 'Verified'})
        result = inspect_views(self.a, self.cloud)
        self.assertEqual(result['handoffs']['conflict_ids'], [uid(12), uid(13)])
        self.assertEqual(saved(self.cloud, uid(1))['record']['data']['results'], 'Verified')
        self.assertEqual(saved(self.a, uid(2))['record']['data']['state'], 'open')
        self.assertNotIn('results', saved(self.a, uid(3))['record']['data'])
        self.assertEqual(saved(self.cloud, uid(4))['record']['data']['results'], 'Keep earlier conclusion')

    def test_invalid_bundle_or_changed_evidence_does_not_partially_stage(self):
        existing, target = uid(1), uid(2)
        self.replicate(existing, 'task', {**task(), 'sources': [{**source(1), 'note': 'Prior reviewed note'}]})
        self.cloud.queue(10, dict(op='create', id=target, kind='task', data=task()),
                         dict(op='append_sources', id=existing, sources=[source(1)]))
        self.cloud.queue(11, dict(op='create', id=uid(3), kind='entity', data={'type': 'routing-rules', 'name': 'Not a pointer'}))
        result = inspect_views(self.a, self.cloud)
        self.assertEqual(result['handoffs']['conflict_ids'], [uid(10), uid(11)])
        self.assertIsNone(saved(self.a, target))
        self.assertIsNone(saved(self.a, uid(3)))
        self.assertEqual(saved(self.cloud, existing)['record']['data']['sources'][0]['note'], 'Prior reviewed note')

    def test_verified_no_change_projects_and_retires_rules_without_raw_data(self):
        brief, override, pointer = brief_id(self.a.project_id), uid(1), uid(2)
        self.replicate(brief, 'brief', dict(owner='Me Only', people=['Me Only', {'name': 'A Person', 'email': 'a@fixture.test'}],
                                            organizations=['Fixture Org'], purpose='Never project this prose'))
        self.replicate(override, 'entity', dict(type='routing-rules', name='Review rules',
                       include={'meeting_title': ['  Weekly   Review '], 'slack_conversation': ['slack:Fixture/C999'],
                                'signal_group': ['signal:fixture/group:explicit'],
                                'thread': ['whatsapp:fixture/approved@g.us']}, exclude={'email_domain': ['Private.Test']}))
        self.replicate(pointer, 'entity', dict(type='comms-pointer', name='Never Index Pointer Name', source='slack:Fixture',
                       thread_id='TEAM:C123:TS', participants=['Many', 'Other', 'Members'], why='Never project this either'))
        self.replicate(uid(4), 'entity', dict(type='comms-pointer', name='Group excerpt',
                       source='whatsapp:fixture', thread_id='group@g.us'))
        self.replicate(uid(3), 'entity', dict(type='contact', name='A Contact', email='contact@Gmail.com'))
        whole = inspect_views(self.a, self.cloud, verify=True)
        self.assertEqual((whole['status'], whole['routing']['status']), ('synced', 'current'))
        rules = {(r['kind'], r['value'], r['mode'], r['record_id']) for r in self.cloud.rules}
        self.assertEqual(rules, {('person', 'a person', 'include', brief), ('person', 'a@fixture.test', 'include', brief),
                                 ('email_domain', 'fixture.test', 'include', brief), ('organization', 'fixture org', 'include', brief),
                                 ('person', 'a contact', 'include', uid(3)), ('person', 'contact@gmail.com', 'include', uid(3)),
                                 ('meeting_title', 'weekly review', 'include', override), ('email_domain', 'private.test', 'exclude', override),
                                 ('slack_conversation', 'slack:Fixture/C999', 'include', override),
                                 ('signal_group', 'signal:fixture/group:explicit', 'include', override),
                                 ('thread', 'whatsapp:fixture/approved@g.us', 'include', override),
                                 ('thread', 'slack:Fixture/TEAM:C123:TS', 'include', pointer)})
        # A prior client published an over-broad rule at this same project token.
        self.cloud.rules.append(dict(kind='slack_conversation', value='slack:Fixture/C123', mode='include', record_id=pointer))
        self.assertEqual(inspect_views(self.a, self.cloud, verify=True)['routing']['status'], 'current')
        self.assertFalse(any(r['value'] == 'slack:Fixture/C123' for r in self.cloud.rules))
        entry = put(self.a, override, 'entity', dict(type='routing-rules', name='Retired rules', state='retired'))
        self.assertEqual(inspect_views(self.a, self.cloud)['status'], 'review_required')
        self.cloud.apply([entry], self.cloud.inventory()['token'])
        self.assertEqual(inspect_views(self.a, self.cloud)['routing']['status'], 'current')
        self.assertFalse(any(r['record_id'] == override for r in self.cloud.rules))

    def test_delivery_refreshes_cloud_rules_without_publishing_unreviewed_local_edits(self):
        brief, task_id, pointer = brief_id(self.a.project_id), uid(2), uid(3)
        self.replicate(brief, 'brief', {'meeting_titles': ['Cloud meeting']})
        self.replicate(task_id, 'task', task())
        inspect_views(self.a, self.cloud, verify=True)
        old_token = self.cloud.routing_token
        put(self.a, brief, 'brief', {'meeting_titles': ['Unreviewed local title']})
        put(self.a, uid(4), 'entity', dict(type='routing-rules', name='Local only', include={'keyword':['unpublished']}))
        put(self.cloud, pointer, 'entity', dict(type='comms-pointer', name='Cloud only', source='fixture:qa', thread_id='topic'))
        self.cloud.queue(10, dict(op='append_sources', id=task_id, sources=[source(1)]))
        result = inspect_views(self.a, self.cloud, verify=True)
        self.assertEqual((result['status'], result['routing']['status'], result['handoffs']['delivered']),
                         ('review_required', 'current', 1))
        self.assertNotEqual(old_token, self.cloud.routing_token)
        self.assertEqual(self.cloud.routing_token, self.cloud.inventory()['token'])
        self.assertEqual({(r['kind'], r['value']) for r in self.cloud.rules},
                         {('meeting_title', 'cloud meeting'), ('thread', 'fixture:qa/topic')})
        self.assertIsNone(saved(self.cloud, uid(4)))
        self.assertEqual(saved(self.a, brief)['record']['data']['meeting_titles'], ['Unreviewed local title'])
        self.a.install_redactions([brief])
        with patch.object(self.cloud, 'read', wraps=self.cloud.read) as read:
            self.assertEqual(inspect_views(self.a, self.cloud, verify=True)['routing']['status'], 'refresh_pending')
        self.assertFalse(any(brief in call.args[0] for call in read.call_args_list))

    def test_optional_route_failure_never_turns_a_verified_sync_into_a_failed_sync(self):
        call = self.cloud.handoff
        def service(op, **args):
            if op == 'publish':
                raise MemoryClientError('view_conflict')
            return call(op, **args)
        with patch.object(self.cloud, 'handoff', side_effect=service):
            result = inspect_views(self.a, self.cloud)
        self.assertEqual((result['status'], result['routing']['status']), ('synced', 'refresh_pending'))
        self.assertEqual(result['routing']['reason'], 'view_conflict')
        with patch.object(self.cloud, 'handoff', side_effect=MemoryClientError('unsupported_operation')):
            result = inspect_views(self.a, self.cloud)
        self.assertEqual((result['status'], result['handoffs']['status']), ('synced', 'not_supported'))

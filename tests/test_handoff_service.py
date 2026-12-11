"""Focused, disposable PostgreSQL and offline service acceptance for approved handoffs."""
import unittest
from uuid import uuid4
from unittest.mock import Mock, patch

from test_memory_concurrency import literal
from test_reconcile_cloud import CONFIG, TARGET, PostgreSQLReconciliationFixture, entity, event
from tools.memory import admin, service
from tools.memory.client import MemoryClientError
from tools.memory.handoff import create_id
from tools.memory.reconcile_cloud import CloudStore
from tools.memory.validation import CLIENT_PROTOCOL
from tools.reconcile_records import digest, make_change, tombstone


def uid():
    return str(uuid4())


def task(key=None):
    return {'op': 'create', 'id': key or uid(), 'kind': 'task',
            'data': {'title': 'Fixture action', 'state': 'open', 'added_on': '2026-01-15'}}


def pointer(related=()):
    return {'op': 'create', 'id': uid(), 'kind': 'entity', 'data': {
        'type': 'comms-pointer', 'name': 'Fixture', 'channel': 'mail', 'source': 'mail:fixture', 'id': 'item',
        'thread_id': 'thread', 'date': '2026-01-15T09:00:00Z', 'participants': [], 'why': 'Review follow-up',
        'related': list(related)}}


def envelope(action, old=None, **fields):
    return make_change(old, action['kind'], {**action['data'], **fields}, 'fixture', record_id=action['id'])


class HandoffBoundaryTests(unittest.TestCase):
    def test_reject_extra_raw_or_spoofed_fields_before_store_or_network(self):
        ok = task()
        base = {**TARGET, 'project_id': uid(), 'op': 'enqueue', 'id': uid()}
        cases = [{'actions': [{**ok, 'data': {**ok['data'], 'raw_message': 'synthetic'}}]},
                 {'actions': [ok, ok]}, {'actions': [ok] * 17},
                 {'actions': [{**ok, 'kind': 'entity'}]},
                 {'actions': [{'op': 'append_sources', 'id': uid(), 'sources': [{'source': 'x', 'id': 'item'}]}]}]
        with patch.object(service, 'configuration', return_value=CONFIG), patch.object(service, 'make_store') as db:
            for payload in cases:
                self.assertEqual(service.handler(event('handoff', {**base, 'payload': payload}), None)['statusCode'], 422)
            db.assert_not_called()
        client = Mock(config=CONFIG)
        with self.assertRaisesRegex(MemoryClientError, 'invalid_request'):
            CloudStore(client, uid()).handoff('pending', project_id=uid())
        client.invoke.assert_not_called()

    def test_no_partial_inbox_or_receipt_for_another_project(self):
        client = Mock(config=CONFIG)
        project, key = uid(), uid()
        store = CloudStore(client, project)
        row = {'id': key, 'project_id': uid(), 'state': 'delivered', 'digest': 'c' * 64, 'created_at': '2026-01-15T08:00:00Z'}
        client.invoke.return_value = {'status': 'ready', 'data': row}
        with self.assertRaisesRegex(MemoryClientError, 'outcome_unknown'):
            store.handoff('ack', id=key, digest=row['digest'], expected_token='a' * 64)
        client.invoke.return_value = {'status': 'ready', 'data': {'items': [{**row, 'state': 'pending',
            'project_id': project, 'payload': {'actions': [task()]}}], 'next_after_id': None, 'routing_token': None}}
        with self.assertRaisesRegex(MemoryClientError, 'snapshot_incomplete'):
            store.handoff('pending')


class HandoffDirectoryFixture(PostgreSQLReconciliationFixture):
    def directory(self, **options):
        page = self.cloud.handoff('directory', **options)
        rows = list(page['projects'])
        while page['next_after_id']:
            page = self.cloud.handoff('directory', after_id=page['next_after_id'],
                                      expected_directory_token=page['directory_token'], **options)
            rows.extend(page['projects'])
        return {r['project_id']: r for r in rows}

    def routing(self):
        return {p: (r['rules_status'], r['rules']) for p, r in self.directory(include_stale=True).items()}


class HandoffUpgradeSQLTests(HandoffDirectoryFixture):
    @classmethod
    def setUpClass(cls):
        migrations = admin.migrations()
        i = next(i for i, row in enumerate(migrations) if row[0] == '032_handoff_routing_scope.sql')
        cls.upgrade = migrations[i][2]
        with patch.object(admin, 'migrations', return_value=migrations[:i]):
            super().setUpClass()

    def test_upgrade_pins_only_provably_current_publications(self):
        old = self.create_cloud()
        for project in (self.cloud, old):
            project.handoff('publish', expected_token=project.inventory()['token'], rules=[])
        old.apply([envelope(task())], old.inventory()['token'])
        legacy = self.cloud.handoff('directory')
        self.conn.query('BEGIN;\n' + ';\n'.join(self.upgrade) + ';\nCOMMIT;')
        self.assertEqual(self.cloud.handoff('directory'), legacy)
        self.assertEqual(self.routing(), {self.project: ('current', []), old.project_id: ('unavailable', None)})
        self.cloud.apply([envelope(task())], self.cloud.inventory()['token'])
        self.assertEqual(self.routing(), {self.project: ('stale', []), old.project_id: ('unavailable', None)})
        old.handoff('publish', expected_token=old.inventory()['token'], rules=[])
        self.assertEqual(self.routing()[old.project_id], ('current', []))


class HandoffSQLTests(HandoffDirectoryFixture):
    def submit(self, *actions, cloud=None, key=None):
        return (cloud or self.cloud).handoff('enqueue', id=key or uid(), payload={'actions': list(actions)})

    def change(self, op, receipt, cloud=None, **args):
        return (cloud or self.cloud).handoff(op, id=receipt['id'], digest=receipt['digest'], **args)

    def apply(self, *records):
        return self.cloud.apply(list(records), self.cloud.inventory()['token'])['token']

    def check_error(self, error, fn, *args, **kwargs):
        with self.assertRaisesRegex(MemoryClientError, error):
            fn(*args, **kwargs)

    def test_catalog_snapshot_includes_unpublished_and_hides_stale_or_invisible_rules(self):
        for _ in range(4):
            self.create_cloud()
        page = self.cloud.handoff('directory')
        self.assertIsNotNone(page['next_after_id'])
        second = self.create_cloud(label='same name is not an identity')
        self.check_error('view_conflict', self.cloud.handoff, 'directory', after_id=page['next_after_id'],
                         expected_directory_token=page['directory_token'])
        self.assertEqual(self.directory()[second.project_id],
                         {'project_id': second.project_id, 'label': 'same name is not an identity', 'rules': None})
        self.assertEqual(self.routing()[second.project_id], ('unavailable', None))
        record = entity(); token = self.apply(record)
        rule = {'kind': 'person', 'value': 'Example', 'mode': 'include', 'record_id': record['record']['id']}
        self.cloud.handoff('publish', expected_token=token, rules=[rule])
        self.assertEqual(self.directory()[self.project]['rules'], [rule])
        self.assertEqual(self.routing()[self.project], ('current', [rule]))
        current = self.cloud.handoff('directory', include_stale=True)
        self.apply(envelope(task()))
        self.check_error('view_conflict', self.cloud.handoff, 'directory', include_stale=True,
                         after_id=current['next_after_id'], expected_directory_token=current['directory_token'])
        self.check_error('view_conflict', self.cloud.handoff, 'publish', expected_token=token, rules=[rule])
        self.assertIsNone(self.directory()[self.project]['rules'])
        self.assertEqual(self.routing()[self.project], ('stale', [rule]))
        self.assertIsNone(self.cloud.handoff('pending')['routing_token'])
        stale = self.cloud.handoff('directory', include_stale=True)
        changed = self.apply(envelope(task()))
        self.cloud.handoff('directory', include_stale=True, after_id=stale['next_after_id'],
                           expected_directory_token=stale['directory_token'])
        self.assertEqual(self.routing()[self.project], ('stale', [rule]))
        self.check_error('view_conflict', self.cloud.handoff, 'publish', expected_token=changed, rules=[{**rule, 'record_id': uid()}])
        self.cloud.handoff('publish', expected_token=changed, rules=[])
        self.assertEqual(self.directory()[self.project]['rules'], [])
        self.check_error('view_conflict', self.cloud.handoff, 'directory', include_stale=True,
                         after_id=stale['next_after_id'], expected_directory_token=stale['directory_token'])
        self.assertEqual(self.routing()[self.project], ('current', []))
        second.handoff('publish', expected_token=second.inventory()['token'], rules=[])
        second.apply([envelope(task())], second.inventory()['token'])
        self.assertEqual(self.routing()[second.project_id], ('stale', []))
        self.conn.query(f"UPDATE maven.records SET visibility_state='forgotten' WHERE id='{second.project_id}';")
        self.assertNotIn(second.project_id, self.directory())
        self.assertNotIn(second.project_id, self.routing())
        self.check_error('project_unavailable', second.handoff, 'pending')

    def test_revised_project_identity_and_restored_epoch_require_new_publication(self):
        self.cloud.handoff('publish', expected_token=self.cloud.inventory()['token'], rules=[])
        self.apply(envelope(task()))
        revised = {**self.project_body(self.project, 'Renamed project'), 'expected_revision': 1}
        result = self.conn.json("maven.memory_request('/v1/memory/write'," + literal(revised)
                                + f",'{digest(revised)}',NULL,'fixture',{CLIENT_PROTOCOL})->'result'")
        self.assertEqual(result['revision'], 2)
        self.assertEqual(self.routing()[self.project], ('unavailable', None))
        self.cloud.handoff('publish', expected_token=self.cloud.inventory()['token'], rules=[])
        self.assertEqual(self.routing()[self.project], ('current', []))
        epoch = uid()
        self.addCleanup(self.conn.query, f"UPDATE maven.service_state SET recovery_epoch='{TARGET['recovery_epoch']}';")
        self.conn.query(f"UPDATE maven.service_state SET recovery_epoch='{epoch}';")
        with patch.dict(CONFIG, recovery_epoch=epoch):
            self.assertEqual(self.routing()[self.project], ('unavailable', None))

    def test_idempotent_receipt_requires_all_pinned_effects_and_disallows_scope_substitution(self):
        a, b = task(), task(); receipt = self.submit(a, b); arguments = {'id': receipt['id'], 'digest': receipt['digest']}
        self.assertEqual(receipt['digest'], digest({'actions': [a, b]}))
        self.assertEqual(self.submit(a, b, key=receipt['id']), receipt)
        self.check_error('idempotency_conflict', self.submit, b, a, key=receipt['id'])
        other = self.create_cloud()
        self.assertEqual(other.handoff('pending')['items'], [])
        self.check_error('record_unavailable', other.handoff, 'ack', **arguments, expected_token=other.inventory()['token'])
        self.assertEqual(self.cloud.handoff('claim', **arguments)['state'], 'claimed')
        for op in ('cancel', 'reject', 'reroute'):
            self.check_error('claim_conflict', self.cloud.handoff, op, **arguments,
                             **({'destination_project_id': other.project_id} if op == 'reroute' else {}))
        token = self.apply(envelope(a)); self.check_error('dependency_unavailable', self.cloud.handoff, 'ack', **arguments, expected_token=token)
        current = self.apply(envelope(b)); self.check_error('view_conflict', self.cloud.handoff, 'ack', **arguments, expected_token=token)
        ack = self.cloud.handoff('ack', **arguments, expected_token=current)
        self.assertEqual(ack['state'], 'delivered')
        self.assertEqual(self.cloud.handoff('ack', **arguments, expected_token=current), ack)
        self.assertEqual(self.cloud.handoff('pending')['items'], [])
        self.assertEqual(self.cloud.handoff('status', id=receipt['id']), ack)
        self.assertEqual(self.conn.query(f"SELECT payload IS NULL FROM maven.handoff_queue WHERE project_id='{self.project}' AND id='{receipt['id']}';"), ['t'])

    def test_completion_proof_and_evidence_identity(self):
        a = task(); old = envelope(a); self.apply(old)
        source = {'source': 'mail:fixture', 'id': 'one', 'thread_id': None, 'date': '2026-01-15', 'note': 'Reviewed'}
        op = {'op': 'complete_task', 'id': a['id'], 'expected_state': 'open', 'completed_on': '2026-01-16', 'sources': [source]}
        receipt = self.submit(op)
        with_result = self.submit({**op, 'results': 'Verified'})
        old = envelope(a, old, results='Existing result'); self.apply(old)
        self.check_error('dependency_conflict', self.change, 'claim', with_result)
        for changes in ({'state': 'in_progress', 'sources': [source]}, {'state': 'completed', 'completed_on': '2026-01-16'},
                        {'state': 'completed', 'completed_on': '2026-01-16', 'sources': [{**source, 'note': 'different'}]}):
            old = envelope(a, old, **changes); token = self.apply(old)
            self.check_error('dependency_conflict', self.change, 'ack', receipt, expected_token=token)
        old = envelope(a, old, title='Edited elsewhere', state='completed', completed_on='2026-01-16', sources=[source]); token = self.apply(old)
        self.assertEqual(self.change('ack', receipt, expected_token=token)['state'], 'delivered')
        self.check_error('dependency_conflict', self.change, 'ack', with_result, expected_token=token)
        old = envelope(a, old, state='completed', completed_on='2026-01-16', sources=[source], results='Verified')
        token = self.apply(old)
        self.assertEqual(self.change('ack', with_result, expected_token=token)['state'], 'delivered')
        appended = self.submit({'op': 'append_sources', 'id': a['id'], 'sources': [source]})
        self.assertEqual(self.change('ack', appended, expected_token=token)['state'], 'delivered')

    def test_terminal_and_atomically_rerouted_items_cannot_also_be_delivered(self):
        dest = self.create_cloud(); a = task(); ptr = pointer([a['id']]); old = self.submit(a, ptr)
        moved = self.change('reroute', old, destination_project_id=dest.project_id)
        self.assertNotEqual(moved['digest'], old['digest']); self.assertEqual(moved['project_id'], dest.project_id)
        self.assertEqual(self.change('reroute', old, destination_project_id=dest.project_id), moved)
        self.assertEqual(self.cloud.handoff('status', id=old['id'])['state'], 'rerouted')
        self.check_error('claim_conflict', self.change, 'ack', old, expected_token=self.cloud.inventory()['token'])
        items = dest.handoff('pending')['items']; self.assertEqual(len(items), 1)
        new_a, new_ptr = items[0]['payload']['actions']
        self.assertEqual(new_a['id'], create_id(dest.project_id, old['id'], 0, 'task', a['data']))
        self.assertEqual(new_ptr['data']['related'], [new_a['id']])
        self.assertEqual(self.change('cancel', moved, dest)['state'], 'cancelled')
        self.check_error('claim_conflict', self.change, 'claim', moved, dest)
        self.assertEqual(dest.handoff('pending')['items'], [])
        collision = self.submit(task()); self.submit(task(), cloud=dest, key=collision['id'])
        self.check_error('idempotency_conflict', self.change, 'reroute', collision, destination_project_id=dest.project_id)
        self.assertEqual(self.change('reject', collision)['state'], 'rejected')

    def test_restore_or_tombstone_scrubs_related_staging_and_rules_without_new_record(self):
        dep = task(); record = envelope(dep); token = self.apply(record); item = self.submit(pointer([dep['id']]))
        rule = {'kind': 'keyword', 'mode': 'include', 'value': 'fixture', 'record_id': dep['id']}
        self.cloud.handoff('publish', rules=[rule], expected_token=token)
        self.apply(envelope(task()))
        self.assertEqual(self.routing()[self.project], ('stale', [rule]))
        self.apply(tombstone(record, record_id=dep['id']))
        self.assertEqual(self.cloud.handoff('status', id=item['id'])['state'], 'erased')
        self.assertIsNone(self.cloud.handoff('status', id=item['id'])['digest'])
        self.assertEqual(self.conn.query(f"SELECT count(*) FROM maven.handoff_rules WHERE project_id='{self.project}';"), ['0'])
        self.assertEqual(self.routing()[self.project], ('unavailable', None))
        self.check_error('erased_record', self.submit, pointer([dep['id']]))
        for narrow in (False, True):
            absent = task(); waiting = self.submit(absent, pointer([absent['id']]))
            self.conn.query("UPDATE maven.service_state SET state='maintenance' WHERE singleton;")
            if narrow:
                self.assertEqual(self.conn.query(f"SELECT maven.narrow_replay_project('{self.project}','{absent['id']}',true);"), ['t'])
            else:
                targets = [{'kind': 'project_record', 'id': absent['id'], 'project_id': self.project}]
                self.assertTrue(self.conn.json(f"maven.redaction_replay('{uid()}',{literal(targets)})")['live_data_redacted'])
            self.conn.query("UPDATE maven.service_state SET state='ready' WHERE singleton;")
            self.assertEqual(self.cloud.handoff('status', id=waiting['id'])['state'], 'erased')
            self.check_error('erased_record', self.submit, absent)

    def test_archive_holds_then_revalidates_and_never_allows_old_epoch_pending_work(self):
        other = self.create_cloud(); receipt = self.submit(task(), cloud=other); original = other.inventory()['token']
        other.handoff('publish', expected_token=original, rules=[])
        self.conn.query('INSERT INTO maven.project_lifecycle(project_id,archived,generation,action_key,actor_id) '
                        f"VALUES('{other.project_id}',true,1,repeat('b',64),'fixture');")
        self.assertNotIn(other.project_id, self.directory()); self.check_error('project_archived', other.handoff, 'pending')
        self.assertNotIn(other.project_id, self.routing())
        self.conn.query(f"UPDATE maven.project_lifecycle SET archived=false,generation=2 WHERE project_id='{other.project_id}';")
        self.assertIsNone(self.directory()[other.project_id]['rules'])
        self.assertEqual(self.routing()[other.project_id], ('unavailable', None))
        self.assertEqual(other.handoff('pending')['items'][0]['id'], receipt['id'])
        # Model a restored prior-epoch receipt without changing shared fixture identity.
        self.conn.query(f"UPDATE maven.handoff_queue SET epoch='{uid()}' WHERE project_id='{other.project_id}';")
        self.assertEqual(other.handoff('pending')['items'], [])
        self.check_error('context_stale', other.handoff, 'status', id=receipt['id'])

    def test_claim_serializes_with_cancel_on_another_connection(self):
        receipt = self.submit(task())
        header = {**TARGET, 'project_id': self.project, 'id': receipt['id'], 'digest': receipt['digest']}
        concurrent = self.connect()
        self.conn.query('BEGIN;')
        self.assertEqual(self.conn.json(f"maven.handoff_request({literal({**header, 'op': 'claim'})})")['result']['state'], 'claimed')
        concurrent.send(f"SELECT maven.handoff_request({literal({**header, 'op': 'cancel'})})#>>'{{result,status}}';")
        self.conn.query('COMMIT;')
        self.assertEqual(concurrent.read(), ['claim_conflict'])
        self.assertEqual(self.cloud.handoff('pending')['items'][0]['state'], 'claimed')

    def test_project_erasure_scrubs_forwarded_pending_payload_across_route(self):
        dest = self.create_cloud()
        source_item = self.submit(task())
        moved = self.change('reroute', source_item, destination_project_id=dest.project_id)
        target = literal([{'kind': 'project', 'id': self.project}])
        plan = self.conn.json(f"maven.redaction_review({target})")
        result = self.conn.json(f"maven.redaction_apply('{uid()}',{target},'{plan['plan_digest']}')")
        self.assertTrue(result['live_data_redacted'])
        self.check_error('project_unavailable', self.cloud.handoff, 'pending')
        self.assertEqual(dest.handoff('pending')['items'], [])
        scrubbed = dest.handoff('status', id=moved['id'])
        self.assertEqual((scrubbed['state'], scrubbed['digest']), ('erased', None))

    def test_service_fence_rolls_back_the_entire_transfer(self):
        dest = self.create_cloud()
        old = self.submit(task())
        control = self.client.store.control()
        with patch.object(self.client.store, 'control', side_effect=[control, {**control, 'state': 'maintenance'}]):
            self.check_error('context_stale', self.change, 'reroute', old, destination_project_id=dest.project_id)
        self.assertEqual(dest.handoff('pending')['items'], [])
        self.assertEqual(self.cloud.handoff('pending')['items'][0]['id'], old['id'])

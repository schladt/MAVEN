"""Folderless review → MAVEN service/real Postgres → two SQLite replicas. No AWS or vault."""
from argparse import Namespace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

try:  # Test discovery adds the tests folder to sys.path.
    from test_reconcile_cloud import PostgreSQLReconciliationFixture
except ModuleNotFoundError:
    from tests.test_reconcile_cloud import PostgreSQLReconciliationFixture
from tools.handoff_cli import request
from tools.memory.client import MemoryClientError
from tools.reconcile import apply_review, inspect_views, local_write
from tools.reconcile_local import LocalStore


class HandoffPilot(PostgreSQLReconciliationFixture):
    def test_folderless_review_delivery_two_replicas_and_clean_reconcile(self):
        remote = self.create_cloud(label='Synthetic remote project')
        directory = lambda: {p['project_id']: p for p in request(
            self.cloud, Namespace(op='directory'), self.project)['projects']}
        self.assertIsNone(directory()[remote.project_id]['rules'])
        review_id = str(uuid4())
        source = {'source': 'test:pilot', 'id': 'synthetic-1', 'thread_id': 'fixture',
                  'date': '2026-12-01', 'note': 'Synthetic handoff pilot'}
        data = {'title': 'Synthetic follow-up', 'state': 'open', 'added_on': '2026-12-01', 'sources': [source]}
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            payload = root / 'approved.json'
            payload.write_text(json.dumps({'actions': [{'op': 'create', 'kind': 'task', 'data': data}]}))
            payload.chmod(0o600)
            submit = Namespace(op='enqueue', id=review_id, payload=payload)
            receipt = request(remote, submit, None)
            self.assertEqual(receipt['state'], 'pending')
            self.assertEqual(request(remote, submit, None)['digest'], receipt['digest'])
            self.assertEqual(self.cloud.handoff('pending')['items'], [])
            a, b = [LocalStore(root / d, remote.project_id) for d in ('machine-a', 'machine-b')]
            for replica in (a, b):
                replica.root.mkdir(mode=0o700)
            inspect_views(a, remote)
            self.assertEqual(remote.handoff('status', id=review_id)['state'], 'delivered')
            self.assertEqual(remote.handoff('pending')['items'], [])
            self.assertEqual(request(remote, submit, None)['state'], 'delivered')
            items = a.inventory()['items']
            self.assertEqual(len(items), 1)
            rid = items[0]['id']
            self.assertEqual(a.read([rid], a.inventory()['token'])[0]['record']['data'], data)
            # A second device receives the project record, not another queue action.
            view = inspect_views(b, remote)
            self.assertEqual(view['different'], 1)
            apply_review(b, remote, [{'id':rid, 'take':'cloud', 'reason':'Approved synthetic handoff'}],
                         view['local_token'], view['cloud_token'])
            self.assertEqual(inspect_views(b, remote, verify=True)['status'], 'synced')
            self.assertEqual(b.read([rid], b.inventory()['token']), a.read([rid], a.inventory()['token']))
            # A separate project edit becomes routing evidence only after it verifies.
            rule_id = str(uuid4())
            local_write(a, a.inventory()['token'], 'entity', {'type':'routing-rules', 'name':'Pilot rules',
                        'include':{'email_domain':['fixture.invalid']}}, 'Synthetic override', record_id=rule_id)
            view = inspect_views(a, remote)
            apply_review(a, remote, [{'id':rule_id,'take':'local','reason':'Reviewed synthetic rule'}],
                         view['local_token'], view['cloud_token'])
            previous = directory()[remote.project_id]
            self.assertEqual((previous['rules_status'], previous['rules']), ('stale', []))
            self.assertEqual(inspect_views(a, remote, verify=True)['status'], 'synced')
            self.assertIn({'kind':'email_domain','value':'fixture.invalid','mode':'include','record_id':rule_id},
                          directory()[remote.project_id]['rules'])
            done_id = str(uuid4())
            evidence = {**source, 'id': 'synthetic-2', 'note': 'Verified completion'}
            payload.write_text(json.dumps({'actions': [{'op': 'complete_task', 'id': rid, 'expected_state': 'open',
                'completed_on': '2026-12-02', 'results': 'Synthetic work verified', 'sources': [evidence]}]}))
            request(remote, Namespace(op='enqueue', id=done_id, payload=payload), None)
            # Delivery writes a task, then a publication can lose its CAS. The
            # verified project data and the status of its routing are distinct.
            original = remote.handoff
            def lose_publish(op, **args):
                if op == 'publish':
                    raise MemoryClientError('view_conflict')
                return original(op, **args)
            with patch.object(remote, 'handoff', side_effect=lose_publish):
                delivered = inspect_views(a, remote, verify=True)
            self.assertEqual((delivered['status'], delivered['handoffs']['delivered'], delivered['routing']['reason']),
                             ('synced', 1, 'view_conflict'))
            last = directory()[remote.project_id]
            self.assertEqual(last['rules_status'], 'stale')
            self.assertEqual([r['value'] for r in last['rules']], ['fixture.invalid'])
            self.assertEqual(inspect_views(a, remote, verify=True)['routing']['status'], 'current')
            self.assertEqual(directory()[remote.project_id]['rules_status'], 'current')
            self.assertEqual(remote.handoff('status', id=done_id)['state'], 'delivered')
            completed = a.read([rid], a.inventory()['token'])[0]['record']['data']
            self.assertEqual(completed, {**data, 'state':'completed','completed_on':'2026-12-02',
                                        'results':'Synthetic work verified','sources':[source,evidence]})
            self.assertFalse(self.cloud.inventory()['items'])

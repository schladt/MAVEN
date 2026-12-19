"""Offline boundary, client, packaging, and disposable PostgreSQL tests for Nexus portfolio registry."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

from test_reconcile_cloud import (
    CONFIG,
    Endpoint,
    PostgreSQLReconciliationFixture,
    TARGET,
    entity,
    event,
    ready,
)
from tools.memory import admin, client as memory_client, deployment, service, store as memory_store
from tools.memory.client import MemoryClient, MemoryClientError
from tools.memory.portfolio import NEXUS_LABEL, NEXUS_TAG, normalize_workspace_path
from tools.memory.reconcile_cloud import CloudStore
from tools.memory.store import Store, control_document
from tools.memory.validation import CLIENT_PROTOCOL, MemoryError, validate
from tools.portfolio_registry import registry
from tools.reconcile_records import canonical, digest

REV_A = 'a' * 64
REV_B = 'b' * 64
TOKEN_A = 'c' * 64


def uid() -> str:
    return str(uuid4())


def sample_workspace(ws_id: str | None = None, *, machine_id: str = 'mac-1', path: str = '/work/alpha',
                     last_sync: str | None = None, last_reconcile: str | None = None,
                     status: str | None = None, pending: int | None = None) -> dict:
    return {
        'id': ws_id or uid(),
        'machine_id': machine_id,
        'path': path,
        'attached_at': '2026-12-19T01:00:00+00:00',
        'last_sync': last_sync,
        'last_reconcile': last_reconcile,
        'status': status,
        'pending': pending,
    }


def sample_project(project_id: str | None = None, *, label: str = 'Alpha', description: str = '',
                   state: str = 'active', revision: str = REV_A, is_nexus: bool = False,
                   workspaces: list[dict] | None = None) -> dict:
    return {
        'id': project_id or uid(),
        'label': NEXUS_LABEL if is_nexus else label,
        'description': description,
        'state': state,
        'revision': revision,
        'is_nexus': is_nexus,
        'workspaces': list(workspaces or []),
    }


class PortfolioBoundaryTests(unittest.TestCase):
    def test_lazy_import_of_public_module(self):
        root = Path(__file__).resolve().parents[1]
        probe = (
            f'import sys; sys.path.insert(0, {str(root)!r}); '
            'import tools.portfolio_registry; '
            'assert "tools.memory.client" not in sys.modules; '
            'assert "tools.memory.reconcile_cloud" not in sys.modules; '
            'print("lazy_ok")'
        )
        result = subprocess.run([sys.executable, '-I', '-c', probe], cwd=root,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'lazy_ok')

    def test_portfolio_route_requires_client_role_and_refuses_approval_role(self):
        nexus = uid()
        body = {**TARGET, 'nexus_id': nexus, 'op': 'list'}
        with patch.object(service, 'configuration', return_value=CONFIG), patch.object(service, 'make_store') as factory:
            factory.return_value.perform.return_value = ({'projects': [], 'list_token': TOKEN_A, 'next_after_id': None}, 0)
            denied = service.handler(event('portfolio', body, role='MavenApproval'), None)
            self.assertEqual(denied['statusCode'], 403)
            self.assertEqual(json.loads(denied['body'])['status'], 'not_authorized')
            factory.assert_not_called()

            allowed = service.handler(event('portfolio', body, role='MavenClient'), None)
            self.assertEqual(allowed['statusCode'], 200)
            factory.return_value.perform.assert_called_once_with(
                '/v1/reconcile/portfolio',
                body,
                'arn:aws:sts::123456789012:assumed-role/MavenClient/session',
                client_protocol=CLIENT_PROTOCOL,
            )

    def test_invalid_inputs_and_secrets_rejected_before_store(self):
        nexus, pid, ws = uid(), uid(), uid()
        base = {**TARGET, 'nexus_id': nexus}
        bad_bodies = [
            {**base, 'op': 'delete'},
            {**base, 'op': 'list', 'after_id': pid},  # missing expected_list_token
            {**base, 'op': 'list', 'limit': 0},
            {**base, 'op': 'list', 'limit': 201},
            {**base, 'op': 'list', 'limit': True},
            {**base, 'op': 'list', 'extra': 'no'},
            {**base, 'op': 'create', 'project_id': pid, 'label': ''},
            {**base, 'op': 'create', 'project_id': pid, 'label': 'Nexus'},
            {**base, 'op': 'create', 'project_id': pid, 'label': '  nexus  '},
            {**base, 'op': 'create', 'project_id': pid, 'label': 'Bad\nLine'},
            {**base, 'op': 'create', 'project_id': pid, 'label': 'AKIA1234567890ABCDEF'},
            {**base, 'op': 'create', 'project_id': pid, 'label': 'Valid', 'description': '-----BEGIN PRIVATE KEY-----'},
            {**base, 'op': 'lifecycle', 'project_id': pid, 'state': 'deleted', 'revision': REV_A},
            {**base, 'op': 'lifecycle', 'project_id': pid, 'state': 'paused', 'revision': 'not-hex'},
            {**base, 'op': 'lifecycle', 'project_id': nexus, 'state': 'paused', 'revision': REV_A},
            {**base, 'op': 'lifecycle', 'project_id': nexus, 'state': 'archived', 'revision': REV_A},
            {**base, 'op': 'attach', 'project_id': pid, 'workspace_id': ws, 'machine_id': 'm1', 'path': 'relative/path'},
            {**base, 'op': 'attach', 'project_id': pid, 'workspace_id': ws, 'machine_id': 'm1', 'path': '/'},
            {**base, 'op': 'attach', 'project_id': pid, 'workspace_id': ws, 'machine_id': 'm1', 'path': '/a/../b'},
            {**base, 'op': 'attach', 'project_id': pid, 'workspace_id': ws, 'machine_id': 'm1', 'path': '/a//b'},
            {**base, 'op': 'attach', 'project_id': pid, 'workspace_id': ws, 'machine_id': ' m1 ', 'path': '/work/a'},
            {**base, 'op': 'attach', 'project_id': pid, 'workspace_id': ws, 'machine_id': 'm1', 'path': '/work/a', 'revision': 'bad'},
            {**base, 'op': 'detach', 'project_id': pid, 'workspace_id': ws, 'revision': 'short'},
            {**base, 'op': 'report', 'project_id': pid, 'workspace_id': ws, 'pending': -1},
            {**base, 'op': 'report', 'project_id': pid, 'workspace_id': ws, 'pending': True},
            {**base, 'op': 'report', 'project_id': pid, 'workspace_id': ws, 'status': 'Bad Status'},
            {**base, 'op': 'report', 'project_id': pid, 'workspace_id': ws, 'last_sync': '2026-12-19T01:00:00'},
        ]
        with patch.object(service, 'configuration', return_value=CONFIG), patch.object(service, 'make_store') as factory:
            for body in bad_bodies:
                with self.subTest(body=body):
                    reply = service.handler(event('portfolio', body), None)
                    self.assertEqual(reply['statusCode'], 422)
                    self.assertEqual(json.loads(reply['body'])['status'], 'invalid_request')
            factory.assert_not_called()

    def test_workspace_path_normalization(self):
        self.assertEqual(normalize_workspace_path('/Users/me/proj'), '/Users/me/proj')
        self.assertEqual(normalize_workspace_path('/Users/me/proj/'), '/Users/me/proj')
        self.assertEqual(normalize_workspace_path('/Users/me/proj///'), '/Users/me/proj')
        for bad in ('/', '///', 'relative/dir', '/a/./b', '/a/../b', '/a//b', ' /a/b', '/a/b\n'):
            with self.subTest(bad=bad), self.assertRaises(MemoryError):
                normalize_workspace_path(bad)

    def test_store_dispatch_reads_without_tx_and_writes_inside_fenced_tx(self):
        state = {**control_document(CONFIG, 'ready'), 'redaction_checkpoint': 'f' * 64}
        store = Store(CONFIG, None, None, None)
        store.control = Mock(return_value=state)
        tx_ctx = MagicMock()
        tx_ctx.__enter__.return_value = 'tx-1'
        tx_ctx.__exit__.return_value = False
        store.db = MagicMock()
        store.db.transaction.return_value = tx_ctx
        nexus, pid, ws = uid(), uid(), uid()
        list_result = {'projects': [], 'list_token': TOKEN_A, 'next_after_id': None}
        store.db.json_scalar.return_value = canonical({'service_state': state, 'authority_generation': 3, 'result': list_result})

        out, gen = store.perform('/v1/reconcile/portfolio', validate('/v1/reconcile/portfolio', {
            **TARGET, 'nexus_id': nexus, 'op': 'list'}), 'arn:actor', client_protocol=CLIENT_PROTOCOL)
        self.assertEqual((out, gen), (list_result, 3))
        store.db.transaction.assert_not_called()
        self.assertEqual(store.control.call_count, 2)

        proj = sample_project(pid, workspaces=[sample_workspace(ws, path='/work/proj')])
        store.db.json_scalar.return_value = canonical({'service_state': state, 'authority_generation': 4, 'result': {'project': proj}})
        store.control.reset_mock()
        out, gen = store.perform('/v1/reconcile/portfolio', validate('/v1/reconcile/portfolio', {
            **TARGET, 'nexus_id': nexus, 'op': 'attach', 'project_id': pid, 'workspace_id': ws,
            'machine_id': 'mac-1', 'path': '/work/proj/'}), 'arn:actor', client_protocol=CLIENT_PROTOCOL)
        self.assertEqual((out, gen), ({'project': proj}, 4))
        store.db.transaction.assert_called_once_with(timeouts=False)
        call_values = store.db.json_scalar.call_args.args[1]
        self.assertEqual(call_values['actor'], 'arn:actor')
        sent = json.loads(call_values['request'])
        self.assertEqual(sent['path'], '/work/proj')
        self.assertEqual(sent['normalized_path'], '/work/proj')

    def test_workspace_conflict_maps_to_409(self):
        with self.assertRaises(MemoryError) as caught:
            memory_store.route_result({'status': 'workspace_conflict'})
        self.assertEqual((caught.exception.status, caught.exception.http_status), ('workspace_conflict', 409))


class PortfolioClientAndFacadeTests(unittest.TestCase):
    def _client_config(self):
        return {
            'cluster_arn': 'arn:aws:rds:us-east-1:123456789012:cluster:fixture',
            'app_secret_arn': 'arn:aws:secretsmanager:us-east-1:123456789012:secret:app',
            'admin_secret_arn': 'arn:aws:secretsmanager:us-east-1:123456789012:secret:admin',
            'database': 'maven', 'journal_bucket': 'fixture-memory-test', 'region': 'us-east-1',
            'instance_id': TARGET['instance_id'], 'recovery_epoch': TARGET['recovery_epoch'],
            'client_role_arn': 'arn:aws:iam::123456789012:role/memory-client',
            'admin_role_arn': 'arn:aws:iam::123456789012:role/memory-admin',
            'approval_role_arn': 'arn:aws:iam::123456789012:role/memory-approval',
            'endpoint': 'https://fixture123.execute-api.us-east-1.amazonaws.com', 'schema_version': 2,
        }

    def test_client_retry_and_unsupported_operation_boundaries(self):
        client = MemoryClient(self._client_config(), Mock())
        self.addCleanup(client.close)
        nexus, pid = uid(), uid()
        list_req = {**TARGET, 'nexus_id': nexus, 'op': 'list'}
        write_req = {**TARGET, 'nexus_id': nexus, 'op': 'create', 'project_id': pid, 'label': 'Alpha'}

        # Read-only list retries warming and succeeds.
        client._post = Mock(side_effect=[
            (503, {'status': 'warming'}),
            (200, {'status': 'ready', 'data': {'projects': [], 'list_token': TOKEN_A, 'next_after_id': None}, 'authority_generation': 1}),
        ])
        with patch.object(memory_client.time, 'sleep'):
            res = client.invoke('/v1/reconcile/portfolio', list_req)
        self.assertEqual(res['status'], 'ready')
        self.assertEqual(client._post.call_count, 2)

        # Mutation does not retry transport failure; raises outcome_unknown.
        client._post = Mock(side_effect=MemoryClientError('transport_unavailable'))
        with self.assertRaisesRegex(MemoryClientError, 'outcome_unknown'):
            client.invoke('/v1/reconcile/portfolio', write_req)
        client._post.assert_called_once()

        # Definitive workspace_conflict does not retry.
        client._post = Mock(return_value=(409, {'status': 'workspace_conflict'}))
        with self.assertRaisesRegex(MemoryClientError, 'workspace_conflict'):
            client.invoke('/v1/reconcile/portfolio', write_req)
        client._post.assert_called_once()

        # Missing SQL function (SQLSTATE 42883) maps to unsupported_operation.
        client._post = Mock(return_value=(500, {'status': 'database_statement_rejected', 'detail': 'SQLSTATE: 42883'}))
        with self.assertRaisesRegex(MemoryClientError, 'unsupported_operation'):
            client.invoke('/v1/reconcile/portfolio', list_req)

    def test_registry_list_paginates_and_rejects_inconsistent_pages(self):
        nexus = uid()
        p1, p2 = sorted([uid(), uid()])
        proj1 = sample_project(p1, label='First')
        proj2 = sample_project(p2, label='Second')
        client = Mock(config=CONFIG)
        client.invoke.side_effect = [
            ready({'projects': [proj1], 'list_token': TOKEN_A, 'next_after_id': p1}),
            ready({'projects': [proj2], 'list_token': TOKEN_A, 'next_after_id': None}),
        ]
        result = registry(client, nexus, 'list')
        self.assertEqual(result, {'projects': [proj1, proj2]})
        self.assertEqual(client.invoke.call_count, 2)
        self.assertEqual(client.invoke.call_args_list[1].args[1]['after_id'], p1)
        self.assertEqual(client.invoke.call_args_list[1].args[1]['expected_list_token'], TOKEN_A)

        # Mismatched continuation token fails closed.
        client.invoke.side_effect = [
            ready({'projects': [proj1], 'list_token': TOKEN_A, 'next_after_id': p1}),
            ready({'projects': [proj2], 'list_token': 'd' * 64, 'next_after_id': None}),
        ]
        with self.assertRaisesRegex(MemoryClientError, 'snapshot_incomplete'):
            registry(client, nexus, 'list')

    def test_registry_rejects_unknown_ops_and_mismatched_mutation_replies(self):
        nexus, pid, ws = uid(), uid(), uid()
        client = Mock(config=CONFIG)
        with self.assertRaisesRegex(MemoryClientError, 'invalid_request'):
            registry(client, nexus, 'bogus')
        with self.assertRaisesRegex(MemoryClientError, 'invalid_request'):
            registry(client, nexus, 'list', project_id=pid)
        with self.assertRaisesRegex(MemoryClientError, 'invalid_request'):
            registry(client, nexus, 'create', project_id=pid)
        client.invoke.assert_not_called()

        # Reply for wrong project_id fails with outcome_unknown.
        client.invoke.return_value = ready({'project': sample_project(uid())})
        with self.assertRaisesRegex(MemoryClientError, 'outcome_unknown'):
            registry(client, nexus, 'create', project_id=pid, label='Alpha', description='Desc')

        # Reply missing newly attached workspace fails with outcome_unknown.
        client.invoke.return_value = ready({'project': sample_project(pid, workspaces=[])})
        with self.assertRaisesRegex(MemoryClientError, 'outcome_unknown'):
            registry(client, nexus, 'attach', project_id=pid, workspace_id=ws, machine_id='m1', path='/work/a')


class PortfolioPackagingTests(unittest.TestCase):
    def test_deployment_build_packages_portfolio_route_runtime_and_migration(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / 'package'
            manifest = deployment.build(
                out,
                notification_email='owner@example.com',
                account_id='123456789012',
                caller_principal_arn='arn:aws:iam::123456789012:user/owner',
                availability_zones=('us-east-1a', 'us-east-1b'),
            )
            template_bytes = (out / 'template.json').read_bytes()
            self.assertLessEqual(len(template_bytes), 51200)
            template = json.loads(template_bytes)
            resources = template['Resources']
            self.assertEqual(resources['ReconcilePortfolioRoute']['Properties']['RouteKey'], 'POST /v1/reconcile/portfolio')
            self.assertEqual(resources['ReconcilePortfolioRoute']['Properties']['AuthorizationType'], 'AWS_IAM')
            self.assertIn('ReconcilePortfolioInvokePermission', resources)
            self.assertIn('ReconcilePortfolioRoute', manifest['permissions'])
            self.assertIn('ReconcilePortfolioInvokePermission', manifest['permissions'])
            invoke_resources = resources['MemoryClientRole']['Properties']['Policies'][0]['PolicyDocument']['Statement'][0]['Resource']
            self.assertTrue(any('POST/v1/reconcile/portfolio' in str(item) for item in invoke_resources))

            # Source hashes include portfolio runtime, all local portfolio modules, and migration 034.
            for key in (
                'tools/memory/portfolio.py',
                'tools/portfolio.py',
                'tools/portfolio_cli.py',
                'tools/portfolio_detach.py',
                'tools/portfolio_records.py',
                'tools/portfolio_registry.py',
                'tools/portfolio_sync.py',
                'tools/portfolio_workspace.py',
                'tools/memory/migrations/034_portfolio_registry.sql',
            ):
                self.assertIn(key, manifest['source_sha256'])

            # Execute bundled runtime-index.py in isolated Python to prove portfolio module works in Lambda bundle.
            runtime_code = (out / 'runtime-index.py').read_text(encoding='utf-8')
            self.assertEqual(hashlib.sha256(runtime_code.encode()).hexdigest(), manifest['runtime_sha256'])
            probe = """
from tools.memory.validation import MemoryError, validate
from tools.memory.portfolio import normalize_workspace_path
nid = '10000000-0000-4000-8000-000000000001'
validate('/v1/reconcile/portfolio', {
    'instance_id': nid, 'recovery_epoch': nid, 'nexus_id': nid, 'op': 'list'
})
assert normalize_workspace_path('/work/demo/') == '/work/demo'
try:
    validate('/v1/reconcile/portfolio', {
        'instance_id': nid, 'recovery_epoch': nid, 'nexus_id': nid,
        'op': 'lifecycle', 'project_id': nid, 'state': 'archived', 'revision': 'a' * 64
    })
except MemoryError:
    print('bundled portfolio contract enforced')
else:
    raise AssertionError('bundled runtime allowed archiving Nexus')
"""
            executed = subprocess.run([sys.executable, '-I', '-c', runtime_code + probe],
                                      cwd=directory, capture_output=True, text=True, timeout=15)
            self.assertEqual(executed.returncode, 0, executed.stderr)
            self.assertEqual(executed.stdout.strip(), 'bundled portfolio contract enforced')


class PostgreSQLPortfolioRegistryTests(PostgreSQLReconciliationFixture):
    def setUp(self):
        self.conn = self.connect()
        self.client = Endpoint(self.conn)
        self.nexus_id = self._create_project_entity('MAVEN Home', tags=[NEXUS_TAG])

    def _create_project_entity(self, name: str, *, project_id: str | None = None, tags: list[str] | None = None) -> str:
        from test_memory_concurrency import literal
        pid = project_id or uid()
        body = {
            'record_id': pid,
            'request_key': uid(),
            'expected_revision': 0,
            'kind': 'entity',
            'classification': 'Sensitive',
            'data_scope': 'owner',
            'data': {'entity_type': 'project', 'name': name, 'aliases': []},
            'tags': list(tags or []),
            'source': {'origin': 'test', 'excerpt': 'project fixture'},
            'change_reason': 'fixture',
        }
        res = self.conn.json("maven.memory_request('/v1/memory/write'," + literal(body)
                             + f",'{digest(body)}',NULL,'fixture',{CLIENT_PROTOCOL})->'result'")
        self.assertEqual(res['revision'], 1)
        return pid

    def test_nexus_tag_auth_label_and_legacy_projects_visible_before_registration(self):
        legacy_active = self._create_project_entity('Legacy Active')
        legacy_archived = self._create_project_entity('Legacy Archived')
        spoof_nexus = self._create_project_entity('Nexus', tags=[])
        self.conn.query(
            "INSERT INTO maven.project_lifecycle(project_id,archived,generation,action_key,actor_id) "
            f"VALUES('{legacy_archived}',true,1,repeat('a',64),'fixture');")

        # Non-Nexus project (even named 'Nexus' without immutable 'maven-home' tag) is refused.
        for bad_nexus in (legacy_active, spoof_nexus):
            with self.assertRaisesRegex(MemoryClientError, 'not_authorized'):
                registry(self.client, bad_nexus, 'list')
            with self.assertRaisesRegex(MemoryClientError, 'not_authorized'):
                registry(self.client, bad_nexus, 'create', project_id=uid(), label='Denied')

        # Unknown Nexus UUID is refused.
        with self.assertRaisesRegex(MemoryClientError, 'project_unavailable'):
            registry(self.client, uid(), 'list')

        # List through Nexus returns Nexus with new label 'Nexus' plus all legacy projects.
        listed = {p['id']: p for p in registry(self.client, self.nexus_id, 'list')['projects']}
        self.assertEqual(listed[self.nexus_id]['label'], 'Nexus')
        self.assertTrue(listed[self.nexus_id]['is_nexus'])
        self.assertEqual(listed[self.nexus_id]['state'], 'active')
        self.assertEqual(listed[legacy_active]['label'], 'Legacy Active')
        self.assertEqual(listed[legacy_active]['description'], '')
        self.assertEqual(listed[legacy_active]['state'], 'active')
        self.assertEqual(listed[legacy_active]['workspaces'], [])
        self.assertEqual(listed[legacy_archived]['label'], 'Legacy Archived')
        self.assertEqual(listed[legacy_archived]['state'], 'archived')

        # Adopting legacy project preserves UUID and transitions lifecycle cleanly.
        paused = registry(self.client, self.nexus_id, 'lifecycle', project_id=legacy_active,
                          state='paused', revision=listed[legacy_active]['revision'])['project']
        self.assertEqual(paused['id'], legacy_active)
        self.assertEqual(paused['state'], 'paused')
        self.assertNotEqual(paused['revision'], listed[legacy_active]['revision'])

    def test_atomic_cloud_only_create_idempotency_and_cloud_store_compat(self):
        pid = uid()
        created = registry(self.client, self.nexus_id, 'create', project_id=pid,
                           label='Cloud Only', description='No local folder yet')['project']
        self.assertEqual(created['id'], pid)
        self.assertEqual(created['label'], 'Cloud Only')
        self.assertEqual(created['description'], 'No local folder yet')
        self.assertEqual(created['state'], 'active')
        self.assertEqual(created['workspaces'], [])

        # Exact retry is idempotent.
        again = registry(self.client, self.nexus_id, 'create', project_id=pid,
                         label='Cloud Only', description='No local folder yet')['project']
        self.assertEqual(again, created)

        # Different label or description for same UUID conflicts.
        with self.assertRaisesRegex(MemoryClientError, 'idempotency_conflict'):
            registry(self.client, self.nexus_id, 'create', project_id=pid, label='Other Name', description='No local folder yet')
        with self.assertRaisesRegex(MemoryClientError, 'idempotency_conflict'):
            registry(self.client, self.nexus_id, 'create', project_id=pid, label='Cloud Only', description='Different')

        # Cloud-only project immediately supports CloudStore inventory/apply and handoff directory.
        cloud = CloudStore(self.client, pid)
        inv = cloud.inventory()
        self.assertEqual(inv['items'], [])
        rec = entity('cloud-first note')
        applied = cloud.apply([rec], inv['token'])
        self.assertEqual(applied['changed'], [rec['record']['id']])
        self.assertEqual(len(cloud.inventory()['items']), 1)

    def test_lifecycle_syncs_archive_barrier_and_revision_idempotency(self):
        pid = uid()
        proj = registry(self.client, self.nexus_id, 'create', project_id=pid, label='Lifecycle Test')['project']
        rev0 = proj['revision']

        # Pause -> idempotent replay with rev0 -> stale different transition fails.
        paused = registry(self.client, self.nexus_id, 'lifecycle', project_id=pid, state='paused', revision=rev0)['project']
        self.assertEqual(paused['state'], 'paused')
        self.assertEqual(
            registry(self.client, self.nexus_id, 'lifecycle', project_id=pid, state='paused', revision=rev0)['project'],
            paused,
        )
        with self.assertRaisesRegex(MemoryClientError, 'revision_conflict'):
            registry(self.client, self.nexus_id, 'lifecycle', project_id=pid, state='archived', revision=rev0)

        # Archive enforces project_archived on CloudStore and blocks workspace attach.
        archived = registry(self.client, self.nexus_id, 'lifecycle', project_id=pid,
                            state='archived', revision=paused['revision'])['project']
        self.assertEqual(archived['state'], 'archived')
        cloud = CloudStore(self.client, pid)
        with self.assertRaisesRegex(MemoryClientError, 'project_archived'):
            cloud.inventory()
        with self.assertRaisesRegex(MemoryClientError, 'project_archived'):
            registry(self.client, self.nexus_id, 'attach', project_id=pid, workspace_id=uid(),
                     machine_id='mac-1', path='/work/archived')

        # Reactivate restores CloudStore access.
        reactivated = registry(self.client, self.nexus_id, 'lifecycle', project_id=pid,
                               state='active', revision=archived['revision'])['project']
        self.assertEqual(reactivated['state'], 'active')
        self.assertEqual(cloud.inventory()['items'], [])

    def test_workspace_attach_path_exclusivity_detach_and_report(self):
        p1, p2 = uid(), uid()
        registry(self.client, self.nexus_id, 'create', project_id=p1, label='Proj One')
        registry(self.client, self.nexus_id, 'create', project_id=p2, label='Proj Two')
        ws1, ws2, ws3 = uid(), uid(), uid()

        # Attach normalizes trailing slash and is idempotent.
        attached = registry(self.client, self.nexus_id, 'attach', project_id=p1, workspace_id=ws1,
                            machine_id='mac-1', path='/work/shared/')['project']
        self.assertEqual(len(attached['workspaces']), 1)
        self.assertEqual(attached['workspaces'][0]['path'], '/work/shared')
        self.assertEqual(
            registry(self.client, self.nexus_id, 'attach', project_id=p1, workspace_id=ws1,
                     machine_id='mac-1', path='/work/shared')['project'],
            attached,
        )

        # Same workspace_id with different path/project conflicts.
        with self.assertRaisesRegex(MemoryClientError, 'idempotency_conflict'):
            registry(self.client, self.nexus_id, 'attach', project_id=p1, workspace_id=ws1,
                     machine_id='mac-1', path='/work/different')
        with self.assertRaisesRegex(MemoryClientError, 'idempotency_conflict'):
            registry(self.client, self.nexus_id, 'attach', project_id=p2, workspace_id=ws1,
                     machine_id='mac-2', path='/work/other')

        # Another project cannot reuse the same (machine_id, path).
        with self.assertRaisesRegex(MemoryClientError, 'workspace_conflict'):
            registry(self.client, self.nexus_id, 'attach', project_id=p2, workspace_id=ws2,
                     machine_id='mac-1', path='/work/shared')

        # Same path on a DIFFERENT machine is allowed.
        other_machine = registry(self.client, self.nexus_id, 'attach', project_id=p2, workspace_id=ws2,
                                 machine_id='mac-2', path='/work/shared')['project']
        self.assertEqual(len(other_machine['workspaces']), 1)

        # Report updates telemetry and preserves prior timestamp when omitted/None.
        t_sync = '2026-12-19T01:10:00+00:00'
        t_rec = '2026-12-19T01:15:00+00:00'
        rep1 = registry(self.client, self.nexus_id, 'report', project_id=p1, workspace_id=ws1,
                        last_sync=t_sync, last_reconcile=None, status='synced', pending=0)['project']
        self.assertEqual(rep1['workspaces'][0]['status'], 'synced')
        self.assertEqual(rep1['workspaces'][0]['pending'], 0)
        self.assertIsNotNone(rep1['workspaces'][0]['last_sync'])
        self.assertIsNone(rep1['workspaces'][0]['last_reconcile'])
        rep2 = registry(self.client, self.nexus_id, 'report', project_id=p1, workspace_id=ws1,
                        last_sync=None, last_reconcile=t_rec, status='conflict', pending=2)['project']
        self.assertEqual(rep2['workspaces'][0]['last_sync'], rep1['workspaces'][0]['last_sync'])
        self.assertIsNotNone(rep2['workspaces'][0]['last_reconcile'])
        self.assertEqual(rep2['workspaces'][0]['status'], 'conflict')
        self.assertEqual(rep2['workspaces'][0]['pending'], 2)

        # Detach requires current revision, is idempotent on retry, and STILL prevents another project reusing path.
        rev_before_detach = rep2['revision']
        detached = registry(self.client, self.nexus_id, 'detach', project_id=p1, workspace_id=ws1,
                            revision=rev_before_detach)['project']
        self.assertEqual(detached['workspaces'], [])
        self.assertNotEqual(detached['revision'], rev_before_detach)
        self.assertEqual(
            registry(self.client, self.nexus_id, 'detach', project_id=p1, workspace_id=ws1,
                     revision=rev_before_detach)['project'],
            detached,
        )
        with self.assertRaisesRegex(MemoryClientError, 'record_unavailable'):
            registry(self.client, self.nexus_id, 'report', project_id=p1, workspace_id=ws1,
                     last_sync=t_sync, last_reconcile=t_rec, status='synced', pending=0)
        # Never reuse existing workspace path for another project, even after detach.
        with self.assertRaisesRegex(MemoryClientError, 'workspace_conflict'):
            registry(self.client, self.nexus_id, 'attach', project_id=p2, workspace_id=ws3,
                     machine_id='mac-1', path='/work/shared')
        # Another project cannot reattach the detached workspace_id either, even with a revision.
        p2_rev = {p['id']: p['revision'] for p in registry(self.client, self.nexus_id, 'list')['projects']}[p2]
        with self.assertRaisesRegex(MemoryClientError, 'idempotency_conflict'):
            registry(self.client, self.nexus_id, 'attach', project_id=p2, workspace_id=ws1,
                     machine_id='mac-1', path='/work/shared', revision=p2_rev)
        # Automatic migration (attach without revision fence) must NOT silently reattach an intentionally detached workspace.
        with self.assertRaisesRegex(MemoryClientError, 'revision_conflict'):
            registry(self.client, self.nexus_id, 'attach', project_id=p1, workspace_id=ws1,
                     machine_id='mac-1', path='/work/shared')
        # Stale pre-detach revision cannot reattach.
        with self.assertRaisesRegex(MemoryClientError, 'revision_conflict'):
            registry(self.client, self.nexus_id, 'attach', project_id=p1, workspace_id=ws1,
                     machine_id='mac-1', path='/work/shared', revision=rev_before_detach)
        # Explicit reattach of the exact workspace_id on the same project/machine/path WITH current revision succeeds,
        # resets stale telemetry, and is idempotent on retry with that same revision.
        reattached = registry(self.client, self.nexus_id, 'attach', project_id=p1, workspace_id=ws1,
                              machine_id='mac-1', path='/work/shared', revision=detached['revision'])['project']
        self.assertEqual([w['id'] for w in reattached['workspaces']], [ws1])
        self.assertNotEqual(reattached['revision'], detached['revision'])
        self.assertIsNone(reattached['workspaces'][0]['last_sync'])
        self.assertIsNone(reattached['workspaces'][0]['last_reconcile'])
        self.assertIsNone(reattached['workspaces'][0]['status'])
        self.assertIsNone(reattached['workspaces'][0]['pending'])
        self.assertEqual(
            registry(self.client, self.nexus_id, 'attach', project_id=p1, workspace_id=ws1,
                     machine_id='mac-1', path='/work/shared', revision=detached['revision'])['project'],
            reattached,
        )
        # Detach again, then confirm a fresh workspace_id on that detached path also requires the revision fence.
        detached2 = registry(self.client, self.nexus_id, 'detach', project_id=p1, workspace_id=ws1,
                             revision=reattached['revision'])['project']
        self.assertEqual(detached2['workspaces'], [])
        with self.assertRaisesRegex(MemoryClientError, 'revision_conflict'):
            registry(self.client, self.nexus_id, 'attach', project_id=p1, workspace_id=ws3,
                     machine_id='mac-1', path='/work/shared')
        fresh = registry(self.client, self.nexus_id, 'attach', project_id=p1, workspace_id=ws3,
                         machine_id='mac-1', path='/work/shared', revision=detached2['revision'])['project']
        self.assertEqual([w['id'] for w in fresh['workspaces']], [ws3])

    def test_redaction_scrubs_portfolio_rows_and_blocks_resurrection(self):
        pid, ws = uid(), uid()
        registry(self.client, self.nexus_id, 'create', project_id=pid, label='Redact Me', description='Secret project')
        registry(self.client, self.nexus_id, 'attach', project_id=pid, workspace_id=ws,
                 machine_id='mac-1', path='/work/redact')
        self.conn.query(
            f"INSERT INTO maven.redaction_markers(kind,id,project_id) VALUES('project','{pid}','00000000-0000-0000-0000-000000000000');"
            f"INSERT INTO maven.redaction_work(tx,kind,id,project_id) VALUES(pg_current_xact_id(),'project','{pid}','00000000-0000-0000-0000-000000000000');"
        )
        self.assertEqual(self.conn.query(f"SELECT count(*) FROM maven.portfolio_projects WHERE project_id='{pid}';"), ['0'])
        self.assertEqual(self.conn.query(f"SELECT count(*) FROM maven.portfolio_workspaces WHERE project_id='{pid}';"), ['0'])
        self.assertEqual(self.conn.query(f"SELECT count(*) FROM maven.portfolio_workspace_paths WHERE project_id='{pid}';"), ['0'])
        listed_ids = {p['id'] for p in registry(self.client, self.nexus_id, 'list')['projects']}
        self.assertNotIn(pid, listed_ids)
        with self.assertRaisesRegex(MemoryClientError, 'erased_record'):
            registry(self.client, self.nexus_id, 'create', project_id=pid, label='Resurrect')

    def test_paged_list_and_stale_token_conflict(self):
        from tools.memory.reconcile_cloud import portfolio as call_portfolio
        created_ids = [uid() for _ in range(4)]
        for i, pid in enumerate(created_ids):
            registry(self.client, self.nexus_id, 'create', project_id=pid, label=f'Paged {i}')
        page1 = call_portfolio(self.client, self.nexus_id, 'list', limit=2)
        self.assertEqual(len(page1['projects']), 2)
        self.assertIsNotNone(page1['next_after_id'])
        page2 = call_portfolio(self.client, self.nexus_id, 'list', limit=2,
                               after_id=page1['next_after_id'], expected_list_token=page1['list_token'])
        self.assertEqual(len(page2['projects']), 2)
        # Mutating portfolio invalidates the prior list_token for continuation.
        registry(self.client, self.nexus_id, 'create', project_id=uid(), label='Concurrent Create')
        with self.assertRaisesRegex(MemoryClientError, 'view_conflict'):
            call_portfolio(self.client, self.nexus_id, 'list', limit=2,
                           after_id=page1['next_after_id'], expected_list_token=page1['list_token'])

    def test_maven_app_privilege_boundary_on_portfolio_objects(self):
        # Verify maven_app (if created via bootstrap_app) gets ONLY portfolio_request EXECUTE
        # and zero table/helper privileges matching admin._verify_application.
        self.conn.query('BEGIN;')
        self.addCleanup(self.conn.query, 'ROLLBACK;')
        self.conn.query("DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='maven_app') "
                        "THEN CREATE ROLE maven_app NOLOGIN; END IF; END $$;")
        self.conn.query("GRANT USAGE ON SCHEMA maven TO maven_app;")
        self.conn.query("GRANT EXECUTE ON FUNCTION maven.portfolio_request(jsonb,text) TO maven_app;")
        self.assertEqual(
            self.conn.query("SELECT has_function_privilege('maven_app', 'maven.portfolio_request(jsonb,text)', 'EXECUTE');"),
            ['t'],
        )
        self.assertEqual(
            self.conn.query(
                "SELECT count(*) FROM pg_proc p WHERE p.pronamespace='maven'::regnamespace "
                "AND starts_with(p.proname,'portfolio_') "
                "AND p.oid <> 'maven.portfolio_request(jsonb,text)'::regprocedure "
                "AND has_function_privilege('maven_app', p.oid, 'EXECUTE');"
            ),
            ['0'],
        )
        self.assertEqual(
            self.conn.query(
                "SELECT count(*) FROM pg_class c WHERE c.relnamespace='maven'::regnamespace "
                "AND starts_with(c.relname,'portfolio_') AND c.relkind IN ('r','v') "
                "AND (has_table_privilege('maven_app', c.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER,REFERENCES') "
                "OR has_any_column_privilege('maven_app', c.oid, 'SELECT,INSERT,UPDATE,REFERENCES'));"
            ),
            ['0'],
        )


class PostgreSQLPortfolioUpgradeTests(PostgreSQLReconciliationFixture):
    @classmethod
    def setUpClass(cls):
        migrations = admin.migrations()
        idx = next(i for i, row in enumerate(migrations) if row[0] == '034_portfolio_registry.sql')
        cls.upgrade_034 = migrations[idx][2]
        with patch.object(admin, 'migrations', return_value=migrations[:idx]):
            super().setUpClass()

    def test_upgrade_033_to_034_preserves_legacy_projects_and_grants_maven_app(self):
        from test_memory_concurrency import literal
        conn = self.connect()
        conn.query('BEGIN;')
        self.addCleanup(conn.query, 'ROLLBACK;')
        conn.query("DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='maven_app') "
                   "THEN CREATE ROLE maven_app NOLOGIN; END IF; END $$;")
        nexus_id = uid()
        legacy_id = uid()
        for pid, name, tags in ((nexus_id, 'MAVEN Home', [NEXUS_TAG]), (legacy_id, 'Pre-034 Legacy', [])):
            body = {
                'record_id': pid, 'request_key': uid(), 'expected_revision': 0,
                'kind': 'entity', 'classification': 'Sensitive', 'data_scope': 'owner',
                'data': {'entity_type': 'project', 'name': name, 'aliases': []},
                'tags': tags, 'source': {'origin': 'test', 'excerpt': 'pre-upgrade'}, 'change_reason': 'fixture',
            }
            self.assertEqual(
                conn.json("maven.memory_request('/v1/memory/write'," + literal(body)
                          + f",'{digest(body)}',NULL,'fixture',{CLIENT_PROTOCOL})->'result'")['revision'],
                1,
            )
        conn.query(';\n'.join(self.upgrade_034) + ';')
        # Conditional grant in 034 automatically granted EXECUTE to existing maven_app role.
        self.assertEqual(
            conn.query("SELECT has_function_privilege('maven_app', 'maven.portfolio_request(jsonb,text)', 'EXECUTE');"),
            ['t'],
        )
        from contextlib import nullcontext
        client = Endpoint(conn)
        # Use the migration transaction: a nested COMMIT would leak the cluster-wide role.
        client.store.db.transaction = lambda **kwargs: nullcontext(conn)
        listed = {p['id']: p for p in registry(client, nexus_id, 'list')['projects']}
        self.assertEqual(listed[nexus_id]['label'], 'Nexus')
        self.assertTrue(listed[nexus_id]['is_nexus'])
        self.assertEqual(listed[legacy_id]['label'], 'Pre-034 Legacy')
        self.assertEqual(listed[legacy_id]['state'], 'active')
        ws = uid()
        adopted = registry(client, nexus_id, 'attach', project_id=legacy_id, workspace_id=ws,
                           machine_id='mac-1', path='/work/legacy')['project']
        self.assertEqual(adopted['id'], legacy_id)
        self.assertEqual([w['id'] for w in adopted['workspaces']], [ws])


if __name__ == '__main__':
    unittest.main()

"""End-to-end PostgreSQL acceptance tests for portfolio create, adopt, attach, lost-ack, and revision fencing."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from test_reconcile_cloud import (
    CONFIG,
    Endpoint,
    PostgreSQLReconciliationFixture,
    SQLTransport,
    TARGET,
    ready,
)
from tools import portfolio, portfolio_detach, portfolio_workspace as ws
from tools.coordination import portfolio_detach_state
from tools.memory import environment as memory_env
from tools.memory.boundary import save_private
from tools.memory.client import MemoryClientError
from tools.memory.store import Store, control_document
from tools.memory.validation import CLIENT_PROTOCOL, MemoryError, validate
from tools.nexus import save_nexus
from tools.portfolio_registry import registry
from tools.project import load_project, project_label
from tools.reconcile_local import LocalStore


def ident() -> str:
    return str(uuid4())


CLIENT_CONFIG = {
    'cluster_arn': 'arn:aws:rds:us-east-1:123456789012:cluster:fixture',
    'app_secret_arn': 'arn:aws:secretsmanager:us-east-1:123456789012:secret:app',
    'admin_secret_arn': 'arn:aws:secretsmanager:us-east-1:123456789012:secret:admin',
    'database': 'maven',
    'journal_bucket': CONFIG['journal_bucket'],
    'region': 'us-east-1',
    'instance_id': TARGET['instance_id'],
    'recovery_epoch': TARGET['recovery_epoch'],
    'client_role_arn': 'arn:aws:iam::123456789012:role/MavenClient',
    'admin_role_arn': 'arn:aws:iam::123456789012:role/MavenAdmin',
    'approval_role_arn': 'arn:aws:iam::123456789012:role/MavenApproval',
    'endpoint': 'https://fixture123.execute-api.us-east-1.amazonaws.com',
    'schema_version': 2,
}

ENV_VALUES = {f'MAVEN_MEMORY_{key.upper()}': str(value) for key, value in CLIENT_CONFIG.items()}


class AttachSQLTransport(SQLTransport):
    """Extend SQLTransport with maven.memory_request so real tools.project._initialize reads PostgreSQL."""

    def json_scalar(self, expression, values, tx=None, **kwargs):
        if expression.startswith('maven.memory_request('):
            from test_memory_concurrency import literal
            route = values['route'].replace("'", "''")
            req = literal(json.loads(values['request']))
            req_hash = 'NULL' if values['request_hash'] is None else f"'{values['request_hash']}'"
            cand_hash = 'NULL' if values['candidate_hash'] is None else f"'{values['candidate_hash']}'"
            actor = values['actor'].replace("'", "''")
            proto = int(values['protocol'])
            return '\n'.join(self.conn.query(
                f"SELECT maven.memory_request('{route}',{req},{req_hash},{cand_hash},'{actor}',{proto});"))
        return super().json_scalar(expression, values, tx, **kwargs)


class AttachClient(Endpoint):
    """Real PostgreSQL-backed signed service client with close() and optional fault injection."""

    config = CLIENT_CONFIG

    def __init__(self, conn, *, owns_conn=False, hook=None):
        self._conn = conn
        self._owns_conn = owns_conn
        self._hook = hook
        self.store = Store(CONFIG, None, None, None)
        self.store.db = AttachSQLTransport(conn)
        self.store.control = lambda: {**control_document(CONFIG, 'ready'), 'redaction_checkpoint': 'a' * 64}
        self.actions = []

    def close(self):
        if self._owns_conn:
            self._conn.close()

    def _execute(self, route, request):
        self.actions.append(route.rsplit('/', 1)[1])
        try:
            result, _ = self.store.perform(route, validate(route, request), 'fixture', client_protocol=CLIENT_PROTOCOL)
        except MemoryError as exc:
            raise MemoryClientError(exc.status, detail=exc.metadata.get('detail')) from None
        return ready(result)

    def invoke(self, route, request):
        if self._hook is not None:
            return self._hook(route, request, self._execute)
        return self._execute(route, request)


class PortfolioAttachAcceptanceTests(PostgreSQLReconciliationFixture):
    @staticmethod
    def project_body(project_id, label):
        return dict(PostgreSQLReconciliationFixture.project_body(project_id, label), tags=['maven-home'])

    def setUp(self):
        self.conn = self.connect()
        self.client = AttachClient(self.conn)
        self.nexus_id = ident()
        self.create_cloud(self.nexus_id, 'Nexus')
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.prefix = self.base / 'instance'
        self.prefix.mkdir(mode=0o700)
        self.nexus_root = self.base / 'Nexus'
        self.nexus_root.mkdir(mode=0o700)
        self.mid = uuid4().hex
        save_private(self.nexus_root, '.maven/project.json',
                     dict(TARGET, schema=2, project_id=self.nexus_id, root=str(self.nexus_root)))
        self.selection = save_nexus(
            self.prefix,
            root=self.nexus_root,
            project_id=self.nexus_id,
            **TARGET,
            consent={'origin': 'test', 'excerpt': 'synthetic acceptance fixture'},
        )
        self._fault_hook = None
        self.enterContext(patch.dict(os.environ, MAVEN_HOME=str(self.prefix), MAVEN_ROLE='leader'))
        self.enterContext(patch.object(ws, 'machine', return_value=self.mid))
        self.enterContext(patch.object(ws, 'machines', return_value=[
            {'id': self.mid, 'label': 'Local fixture', 'online': True},
        ]))
        self.enterContext(patch.object(memory_env, 'load_environment', return_value=dict(ENV_VALUES)))
        self.enterContext(patch.object(memory_env, 'configured_client', side_effect=self._open_client))
        self.enterContext(patch.object(portfolio, 'configured_client', side_effect=self._open_client))
        self.enterContext(patch.object(portfolio_detach, 'configured_client', side_effect=self._open_client))

    def _open_client(self, *args, **kwargs):
        from test_memory_concurrency import Connection
        conn = Connection(self.dsn, helpers=False)
        return AttachClient(conn, owns_conn=True, hook=self._fault_hook)

    def _run(self, request: dict) -> dict:
        return portfolio.run(request, expected_nexus=self.nexus_id)

    def test_discovery_separates_skips_from_inspection_and_registration_failures(self):
        other = self.base / 'OtherInstance'
        save_private(other, '.maven/project.json',
                     dict(TARGET, schema=2, project_id=ident(), root=str(other), instance_id=ident()))
        result = self._run({'op': 'migrate'})
        machine = result['projects'][0]
        self.assertEqual((result['status'], machine['status']), ('complete', 'complete'))
        self.assertEqual(machine['skipped'], [str(other)])
        self.assertIn('instance', machine['skip_reasons'][str(other)])
        self.assertEqual([(w['path'], w['status']) for w in machine['workspaces']],
                         [(str(self.nexus_root), 'registered')])

        invalid = self.base / 'Invalid'
        save_private(invalid, '.maven/project.json', {'schema': 99})
        result = self._run({'op': 'migrate'})
        self.assertEqual(result['status'], 'partial')
        self.assertIn(str(invalid), result['projects'][0]['errors'][0])
        (invalid / '.maven/project.json').unlink()

        unknown = self.base / 'Unknown'
        save_private(unknown, '.maven/project.json',
                     dict(TARGET, schema=2, project_id=ident(), root=str(unknown)))
        result = self._run({'op': 'migrate'})
        machine = result['projects'][0]
        self.assertEqual((result['status'], machine['status']), ('partial', 'partial'))
        self.assertEqual([w['path'] for w in machine['workspaces'] if w['status'] == 'unavailable'],
                         [str(unknown)])

    def test_create_with_new_physical_workspace_binds_registers_and_syncs(self):
        pid = ident()
        root = self.base / 'Alpha'
        result = self._run({
            'op': 'create',
            'project_id': pid,
            'label': 'Advisory Alpha',
            'description': 'Created with physical root',
            'workspace': {'machine_id': self.mid, 'path': str(root), 'adopt': False},
        })
        expected_wid = ws.workspace_id(pid, self.mid, str(root))
        self.assertTrue(result['bound'])
        self.assertTrue(result['registered'])
        self.assertEqual(result['project']['id'], pid)
        self.assertEqual(result['project']['label'], 'Advisory Alpha')
        self.assertEqual(result['project']['description'], 'Created with physical root')
        self.assertEqual([w['id'] for w in result['project']['workspaces']], [expected_wid])
        self.assertEqual(result['sync']['status'], 'synced')

        # Real _initialize wrote owner-private binding and project name on disk.
        binding = load_project(root)
        self.assertEqual(binding['schema'], 2)
        self.assertEqual(binding['project_id'], pid)
        self.assertEqual(binding['instance_id'], TARGET['instance_id'])
        self.assertEqual(binding['recovery_epoch'], TARGET['recovery_epoch'])
        self.assertEqual(binding['root'], str(root))
        self.assertEqual(project_label(root, binding), 'Advisory Alpha')

        # Durable cloud registry matches.
        listed = {p['id']: p for p in registry(self.client, self.nexus_id, 'list')['projects']}
        self.assertIn(pid, listed)
        self.assertEqual([w['path'] for w in listed[pid]['workspaces']], [str(root)])
        self.assertEqual(listed[pid]['workspaces'][0]['status'], 'synced')

    def test_adopt_and_attach_second_path_converges_and_protects_foreign_binding(self):
        pid = ident()
        first = self.base / 'Primary'
        self._run({
            'op': 'create',
            'project_id': pid,
            'label': 'Dual Workspace',
            'workspace': {'machine_id': self.mid, 'path': str(first), 'adopt': False},
        })
        tid = ident()
        self._run({
            'op': 'save',
            'project_id': pid,
            'id': tid,
            'kind': 'task',
            'data': {'title': 'Converge to adopted root', 'added_on': '2026-12-19', 'state': 'open'},
            'revision': None,
        })

        # Prepare an existing directory with an ordinary file to adopt as a second workspace.
        second = self.base / 'Secondary'
        second.mkdir(mode=0o700)
        note = second / 'existing-work.txt'
        note.write_text('keep me untouched\n', encoding='utf-8')

        attached = self._run({
            'op': 'attach',
            'project_id': pid,
            'machine_id': self.mid,
            'path': str(second),
            'adopt': True,
        })
        wid1 = ws.workspace_id(pid, self.mid, str(first))
        wid2 = ws.workspace_id(pid, self.mid, str(second))
        self.assertTrue(attached['bound'])
        self.assertTrue(attached['registered'])
        self.assertEqual({w['id'] for w in attached['project']['workspaces']}, {wid1, wid2})
        self.assertEqual(attached['sync']['status'], 'synced')
        self.assertEqual(note.read_text(encoding='utf-8'), 'keep me untouched\n')
        self.assertEqual(load_project(second)['project_id'], pid)

        # Cloud task converged into the newly adopted local store.
        local_second = LocalStore(second, pid)
        records = local_second.read([tid], local_second.inventory()['token'])
        self.assertEqual(records[0]['record']['data']['title'], 'Converge to adopted root')

        # A directory bound to another project cannot be adopted onto pid.
        other_pid = ident()
        foreign = self.base / 'Foreign'
        self._run({
            'op': 'create',
            'project_id': other_pid,
            'label': 'Foreign Project',
            'workspace': {'machine_id': self.mid, 'path': str(foreign), 'adopt': False},
        })
        with self.assertRaisesRegex(ValueError, 'belongs to another project'):
            self._run({
                'op': 'attach',
                'project_id': pid,
                'machine_id': self.mid,
                'path': str(foreign),
                'adopt': True,
            })
        self.assertEqual(load_project(foreign)['project_id'], other_pid)

    def test_attach_lost_ack_recovers_after_commit_and_fails_closed_before_commit(self):
        pid = ident()
        self._run({'op': 'create', 'project_id': pid, 'label': 'Lost Ack Project'})

        # 1. Post-commit lost ACK: SQL commits attach, then transport drops response with outcome_unknown.
        committed_root = self.base / 'CommittedRoot'
        committed_root.mkdir(mode=0o700)
        dropped = {'once': False}

        def drop_after_commit(route, request, execute):
            result = execute(route, request)
            if route == '/v1/reconcile/portfolio' and request.get('op') == 'attach' and not dropped['once']:
                dropped['once'] = True
                raise MemoryClientError('outcome_unknown')
            return result

        self._fault_hook = drop_after_commit
        try:
            recovered = self._run({
                'op': 'attach',
                'project_id': pid,
                'machine_id': self.mid,
                'path': str(committed_root),
                'adopt': True,
            })
        finally:
            self._fault_hook = None
        self.assertTrue(dropped['once'])
        self.assertTrue(recovered['bound'])
        self.assertTrue(recovered['registered'])
        self.assertEqual(recovered['sync']['status'], 'synced')
        wid = ws.workspace_id(pid, self.mid, str(committed_root))
        self.assertEqual([w['id'] for w in recovered['project']['workspaces']], [wid])

        # 2. Pre-commit failure: attach never executes SQL; orchestration must fail closed without claiming registered.
        uncommitted_root = self.base / 'UncommittedRoot'
        uncommitted_root.mkdir(mode=0o700)

        def fail_before_commit(route, request, execute):
            if route == '/v1/reconcile/portfolio' and request.get('op') == 'attach':
                raise MemoryClientError('outcome_unknown')
            return execute(route, request)

        self._fault_hook = fail_before_commit
        try:
            with self.assertRaisesRegex(ValueError, 'registration unconfirmed'):
                self._run({
                    'op': 'attach',
                    'project_id': pid,
                    'machine_id': self.mid,
                    'path': str(uncommitted_root),
                    'adopt': True,
                })
        finally:
            self._fault_hook = None
        listed = {p['id']: p for p in registry(self.client, self.nexus_id, 'list')['projects']}
        self.assertEqual([w['id'] for w in listed[pid]['workspaces']], [wid])
        discovery = self._run({'op': 'migrate'})
        self.assertIn(str(uncommitted_root), discovery['projects'][0]['skipped'])
        listed = {p['id']: p for p in registry(self.client, self.nexus_id, 'list')['projects']}
        self.assertEqual([w['id'] for w in listed[pid]['workspaces']], [wid])

    def test_stale_revision_refusal_and_explicit_reattach_after_verified_detach(self):
        pid = ident()
        first = self.base / 'ManagedRoot'
        created = self._run({
            'op': 'create',
            'project_id': pid,
            'label': 'Revision Fenced',
            'workspace': {'machine_id': self.mid, 'path': str(first), 'adopt': False},
        })
        stale_rev = created['project']['revision']
        wid = ws.workspace_id(pid, self.mid, str(first))

        # Advance project revision via lifecycle pause.
        paused = self._run({'op': 'lifecycle', 'project_id': pid, 'state': 'paused', 'revision': stale_rev})
        paused_rev = paused['project']['revision']
        self.assertNotEqual(paused_rev, stale_rev)

        # 1. Stale caller revision is refused BEFORE creating/binding the target folder.
        second = self.base / 'NeverCreated'
        with self.assertRaisesRegex(ValueError, 'Project changed; refresh before attaching'):
            self._run({
                'op': 'attach',
                'project_id': pid,
                'machine_id': self.mid,
                'path': str(second),
                'adopt': False,
                'revision': stale_rev,
            })
        self.assertFalse(second.exists())

        # 2. Concurrent revision race after initial directory list is refused at the registry boundary.
        raced = {'done': False}
        third = self.base / 'raced' / 'RaceRoot'
        third.mkdir(mode=0o700, parents=True)

        def advance_before_attach(route, request, execute):
            if route == '/v1/reconcile/portfolio' and request.get('op') == 'attach' and not raced['done']:
                raced['done'] = True
                registry(self.client, self.nexus_id, 'lifecycle', project_id=pid,
                         state='active', revision=paused_rev)
            return execute(route, request)

        self._fault_hook = advance_before_attach
        try:
            with self.assertRaisesRegex(ValueError, 'registration unconfirmed'):
                self._run({
                    'op': 'attach',
                    'project_id': pid,
                    'machine_id': self.mid,
                    'path': str(third),
                    'adopt': True,
                    'revision': paused_rev,
                })
        finally:
            self._fault_hook = None
        self.assertTrue(raced['done'])
        current = {p['id']: p for p in registry(self.client, self.nexus_id, 'list')['projects']}[pid]
        self.assertEqual(current['state'], 'active')
        self.assertEqual([w['id'] for w in current['workspaces']], [wid])

        # 3. Verified detach fences first locally; migrate does NOT reattach it; explicit attach reattaches exact wid.
        detached = self._run({
            'op': 'detach',
            'project_id': pid,
            'workspace_id': wid,
            'revision': current['revision'],
        })
        detached_rev = detached['project']['revision']
        self.assertEqual(detached['project']['workspaces'], [])
        self.assertEqual(portfolio_detach_state(first)['state'], 'detached')

        # Automatic migration skips intentionally detached workspaces.
        self._run({'op': 'migrate'})
        after_migrate = {p['id']: p for p in registry(self.client, self.nexus_id, 'list')['projects']}[pid]
        self.assertEqual(after_migrate['workspaces'], [])

        # Stale pre-detach revision cannot reattach.
        with self.assertRaisesRegex(ValueError, 'Project changed; refresh before attaching'):
            self._run({
                'op': 'attach',
                'project_id': pid,
                'machine_id': self.mid,
                'path': str(first),
                'adopt': True,
                'revision': current['revision'],
            })

        # Explicit reattach with current post-detach revision reattaches exact wid and clears local detach fence.
        reattached = self._run({
            'op': 'attach',
            'project_id': pid,
            'machine_id': self.mid,
            'path': str(first),
            'adopt': True,
            'revision': detached_rev,
        })
        self.assertTrue(reattached['bound'])
        self.assertTrue(reattached['registered'])
        self.assertEqual([w['id'] for w in reattached['project']['workspaces']], [wid])
        self.assertEqual(reattached['sync']['status'], 'synced')
        self.assertEqual(portfolio_detach_state(first)['state'], 'restored')


if __name__ == '__main__':
    unittest.main()

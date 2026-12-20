"""Exercise Nexus orchestration with isolated worktrees and the existing PostgreSQL service fixture."""
from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from test_reconcile_cloud import PostgreSQLReconciliationFixture, TARGET
from tools import portfolio, portfolio_workspace as ws
from tools.memory.boundary import save_private
from tools.nexus import save_nexus, load_nexus
from tools.reconcile_local import LocalStore


def ident():
    return str(uuid4())


class Workspaces(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.prefix = self.base / 'instance'
        self.nexus = self.base / 'Nexus'
        self.pid = ident()
        self.mid = uuid4().hex
        self.enterContext(patch.dict(os.environ, MAVEN_HOME=str(self.prefix), MAVEN_ROLE='leader'))
        self.enterContext(patch.object(ws, 'machine', return_value=self.mid))
        self.bind(self.nexus, self.pid)
        self.selection = save_nexus(self.prefix, root=self.nexus, project_id=self.pid, **TARGET,
                                    consent={'origin': 'test', 'excerpt': 'synthetic'})

    def bind(self, root, pid):
        root.mkdir(mode=0o700)
        save_private(root, '.maven/project.json', dict(TARGET, schema=2, project_id=pid, root=str(root)))

    def test_discovery_preserves_bindings_and_skips_other_instances(self):
        other = self.base / 'Other'
        alt = self.base / 'Another'
        self.bind(other, self.pid)
        self.bind(alt, ident())
        save_private(alt, '.maven/project.json', {**TARGET, 'schema': 2, 'project_id': ident(),
                                                'root': str(alt), 'instance_id': ident()})
        (self.prefix / 'nexus.json').rename(self.prefix / 'home.json')
        old = (self.prefix / 'home.json').read_bytes()
        result = ws.invoke(self.selection, self.mid, 'discover')
        self.assertEqual({i['path'] for i in result['found']}, {str(self.nexus), str(other)})
        self.assertEqual(result['skipped'], [str(alt)])
        self.assertIn('instance', result['skip_reasons'][str(alt)])
        self.assertEqual((self.prefix / 'home.json').read_bytes(), old)
        self.assertEqual(load_nexus(self.prefix)['project_id'], self.pid)
        self.assertEqual(ws.invoke(self.selection, self.mid, 'discover'), result)

    def test_discovery_excludes_preserved_archives_but_not_similarly_named_projects(self):
        archive = self.base / ('.maven-preserved-' + ident())
        sibling = self.base / ('.maven-preserved-' + ident())
        project = self.base / '.maven-preserved-research'
        missing = self.base / 'gone'
        for root in (archive, sibling, project):
            self.bind(root, ident())
        save_private(self.prefix, 'runtime/sessions.json', {'sessions': {
            'old': {'root': str(archive)}, 'missing': {'root': str(missing)},
        }})
        result = ws.invoke(self.selection, self.mid, 'discover')
        self.assertEqual({w['path'] for w in result['found']}, {str(self.nexus), str(project)})
        self.assertEqual(result['skipped'], [str(missing)])
        self.assertIn('binding', result['skip_reasons'][str(missing)])
        self.assertEqual(result['errors'], [])

    def test_explicit_create_and_adopt_never_rebind_or_follow_links(self):
        root = self.base / 'Client'
        self.assertEqual(ws.destination(str(root), False, self.selection), root)
        with self.assertRaises(ValueError):
            ws.destination(str(root), True, self.selection)
        root.mkdir()
        self.assertEqual(ws.destination(str(root), True, self.selection), root)
        link = self.base / 'link'
        link.symlink_to(root, target_is_directory=True)
        for path, adopt in [(link, True), (root, False), (Path('relative'), False),
                            (self.nexus / 'projects', False), (self.prefix / 'root', False)]:
            with self.subTest(path=path), self.assertRaises(ValueError):
                ws.destination(str(path), adopt, self.selection)
        bound = self.base / 'existing'
        self.bind(bound, ident())
        with self.assertRaises(ValueError):
            ws.destination(str(bound), True, self.selection, self.pid)

    def test_device_rechecks_exact_binding_and_worker_role(self):
        wid = ws.workspace_id(self.pid, self.mid, str(self.nexus))
        store = ws.RemoteStore(self.selection, self.pid, dict(id=wid, machine_id=self.mid, path=str(self.nexus)))
        token = store.inventory()['token']
        self.assertEqual(token, LocalStore(self.nexus, self.pid).inventory()['token'])
        with patch.dict(os.environ, MAVEN_ROLE='worker'), self.assertRaises(ValueError):
            store.inventory()
        store.entry['id'] = ident()
        with self.assertRaises(ValueError):
            store.inventory()
        with self.assertRaises(ValueError):
            ws.device(dict(TARGET, project_id=self.pid, machine_id=uuid4().hex, method='discover'))

    def test_sync_and_reconcile_bound_concurrent_projects_without_skipping_any(self):
        from contextlib import nullcontext
        from threading import Barrier, Lock

        projects = [dict(id=pid, label=pid, state='active', workspaces=[])
                    for pid in [self.pid, ident(), ident(), ident()]]
        for op in ('sync', 'reconcile'):
            pair, lock = Barrier(2, timeout=3), Lock()
            active = peak = 0

            def synchronize(client, selection, project, mode, choices, emit):
                nonlocal active, peak
                with lock:
                    active += 1
                    peak = max(peak, active)
                pair.wait()
                with lock:
                    active -= 1
                return {'status': 'synced'}

            with self.subTest(op=op), patch('tools.portfolio_registry.registry', return_value={'projects': projects}), \
                    patch.object(portfolio, '_sync_project', synchronize):
                result = portfolio._request(None, self.selection, {'op': op}, lambda _: None, open_client=nullcontext)
                self.assertEqual(peak, 2)
                self.assertCountEqual([p['id'] for p in result['projects']], [p['id'] for p in projects])

    def test_mcp_cannot_operate_from_another_project(self):
        import asyncio
        from tools.mcp.server import MavenApplication, create_server
        other = self.base / 'Client'
        self.bind(other, ident())
        app = MavenApplication(home=self.prefix)
        self.addCleanup(app.close)
        server = create_server(app)
        with patch.object(portfolio, 'configured_client', side_effect=AssertionError('unexpected cloud access')):
            result = asyncio.run(server.call_tool('maven_portfolio', {'cwd': str(other), 'request': {'op': 'reconcile'}}))
        self.assertEqual(result.structured_content['status'], 'blocked')


class PortfolioRoundTrip(PostgreSQLReconciliationFixture):
    def setUp(self):
        self.conn = self.connect()
        from test_reconcile_cloud import Endpoint
        self.client = Endpoint(self.conn)
        self.project = ident()
        self.create_cloud(self.project, 'Nexus')
        self.selection = dict(TARGET, project_id=self.project, root=self.enterContext(tempfile.TemporaryDirectory()))

    @staticmethod
    def project_body(project_id, label):
        return dict(PostgreSQLReconciliationFixture.project_body(project_id, label), tags=['maven-home'])

    def operation(self, op, **kw):
        from contextlib import contextmanager
        from test_memory_concurrency import Connection
        from test_reconcile_cloud import Endpoint

        @contextmanager
        def open_client():
            conn = Connection(self.dsn, helpers=False)
            try:
                yield Endpoint(conn)
            finally:
                conn.close()

        return portfolio._request(self.client, self.selection, {'op': op, **kw}, lambda _: None,
                                  open_client=open_client)

    def test_cloud_only_project_history_and_files_are_independent_from_nexus(self):
        pid, tid = ident(), ident()
        created = self.operation('create', label='Synthetic Advisory', description='Fixture', project_id=pid)['project']
        self.assertEqual((created['id'], created['workspaces']), (pid, []))
        with self.assertRaisesRegex(ValueError, 'identity'):
            self.operation('save', project_id=pid, is_nexus=True, kind='profile', data={'body': 'Not Nexus'})
        with self.assertRaisesRegex(ValueError, 'reviewed version'):
            self.operation('reconcile', project_id=pid, choices=[{'id': tid, 'workspace_id': 'cloud'}])
        task = {'title': 'Read scope', 'added_on': '2026-12-01', 'state': 'open'}
        item = self.operation('save', project_id=pid, id=tid, kind='task', data=task, revision=None)['record']
        changed = self.operation('save', project_id=pid, id=tid, kind='task', data=dict(task, title='Review scope'),
                                 revision=item['revision'])['record']
        restored = self.operation('undo', project_id=pid, id=tid, revision=changed['revision'])['record']
        self.assertEqual(restored['data']['title'], task['title'])
        self.assertEqual(self.operation('records', project_id=self.project, kind='task')['items'], [])
        with patch.object(ws, 'machine', return_value=uuid4().hex):
            path = Path(self.operation('files', project_id=pid)['path'])
            self.assertEqual(path, Path(self.operation('files', project_id=pid)['path']))
            self.assertTrue(path.is_dir())
            self.assertFalse((path / '.maven').exists())
        self.assertEqual(self.operation('context', project_id=pid)['project']['workspaces'], [])
        report = self.operation('reconcile', project_id=pid)
        self.assertEqual(report['status'], 'complete', report)

    def test_multi_workspace_convergence_and_offline_status(self):
        from tools.portfolio_registry import registry
        from tools.reconcile import local_write
        pid, mid, tid = ident(), uuid4().hex, ident()
        self.operation('create', label='Physical fixture', project_id=pid)
        root = Path(self.selection['root']).resolve()
        stores = []
        for name in ('work', 'other'):
            path = root / name
            path.mkdir(mode=0o700)
            save_private(path, '.maven/project.json', dict(TARGET, schema=2, project_id=pid, root=str(path)))
            registry(self.client, self.project, 'attach', project_id=pid, machine_id=mid, path=str(path),
                     workspace_id=ws.workspace_id(pid, mid, str(path)))
            stores.append(LocalStore(path, pid))
        first, second = stores
        local_write(first, first.inventory()['token'], 'task', {
            'title': 'Original work', 'state': 'open', 'added_on': '2026-12-01',
        }, 'Synthetic work', record_id=tid)
        prefix = root / 'prefix'
        prefix.mkdir(mode=0o700)
        with patch.dict(os.environ, MAVEN_HOME=str(prefix)), patch.object(ws, 'machine', return_value=mid):
            result = self.operation('reconcile', project_id=pid)
            self.assertEqual(result['status'], 'complete', result)
            self.assertEqual(second.read([tid], second.inventory()['token'])[0]['record']['data']['title'], 'Original work')
            inventory = self.operation('inventory')
            self.assertIn((pid, tid), {(t['project_id'], t['id']) for t in inventory['tasks']})
            self.assertTrue(next(p for p in inventory['projects'] if p['id'] == pid)['local'])
            (root / 'other').rename(root / 'unavailable')
            result = self.operation('sync', project_id=pid)
            self.assertEqual(result['status'], 'partial', result)
            self.assertEqual({w['status'] for w in result['projects'][0]['workspaces']}, {'unavailable', 'synced'})

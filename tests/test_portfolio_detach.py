"""Destination detach with disposable local memory and deterministic cloud replies."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from test_reconcile_cloud import Endpoint, PostgreSQLReconciliationFixture, TARGET
from tools import portfolio_detach as detach
from tools.coordination import CoordinationError, ensure_available, portfolio_detach_state
from tools.memory.boundary import save_private
from tools.memory.client import MemoryClientError
from tools.nexus import save_nexus
from tools.portfolio_workspace import workspace_id
from tools.reconcile import local_write, select_project
from tools.reconcile_local import LocalStore
from tools.turn_memory import LocalApplication


def uid():
    return str(uuid4())


class DetachTests(TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home, self.nexus, self.root, self.other = (self.base / name for name in ('install', 'Nexus', 'project', 'other'))
        self.home.mkdir(mode=0o700)
        self.ids = dict(instance_id=uid(), recovery_epoch=uid())
        self.mid, self.pid, self.nid, self.oid = 'fixture-host', uid(), uid(), uid()
        for root, pid in ((self.nexus, self.nid), (self.root, self.pid), (self.other, self.oid)):
            root.mkdir(mode=0o700)
            save_private(root, '.maven/project.json', dict(schema=2, root=str(root), project_id=pid, **self.ids))
        self.selection = save_nexus(self.home, root=self.nexus, project_id=self.nid, **self.ids,
                                    consent={'origin': 'fixture', 'excerpt': 'Select Nexus.'})
        self.wid = workspace_id(self.pid, self.mid, str(self.root))
        self.row = dict(id=self.wid, machine_id=self.mid, path=str(self.root))
        self.project = dict(id=self.pid, revision='1' * 64, state='active', workspaces=[self.row.copy()])
        self.revision = self.project['revision']
        self.enterContext(patch.dict(os.environ, HOME=str(self.base), MAVEN_HOME=str(self.home), MAVEN_ROLE='leader'))
        self.enterContext(patch.object(detach.portfolio_workspace, 'machine', return_value=self.mid))
        self.client = Mock(config=self.ids.copy())
        self.configure = self.enterContext(patch.object(detach, 'configured_client', return_value=self.client))
        self.registry = self.enterContext(patch.object(detach, 'registry', side_effect=self.registry_call))
        self.cloud = Mock()
        self.cloud.marker_pages.side_effect = lambda project=None: iter([self.markers.copy()])
        self.cloud.inventory.side_effect = lambda: {'token': self.cloud_token, 'items': self.items.copy()}
        self.cloud.handoff.side_effect = self.pending
        self.cloud.read.side_effect = self.cloud_read
        self.enterContext(patch.object(detach, 'CloudStore', return_value=self.cloud))
        self.app = self.enterContext(closing(LocalApplication()))
        self.local = LocalStore(self.root, self.pid)
        self.cloud_token = 'a' * 64
        self.items, self.markers, self.pending_items, self.writes = [], [], [], []
        self.before_submit = lambda: None
        self.after_submit = lambda: None

    def cloud_read(self, ids, token):
        self.assertEqual(ids, [])
        if token != self.cloud_token:
            raise MemoryClientError('view_conflict')
        return []

    def pending(self, op):
        self.assertEqual(op, 'pending')  # Detach must not claim, acknowledge, drain, or publish.
        return {'items': self.pending_items.copy(), 'next_after_id': None, 'routing_token': None}

    def registry_call(self, client, nexus_id, op, **kwargs):
        self.assertIs(client, self.client)
        self.assertEqual(nexus_id, self.nid)
        if op == 'list':
            return {'projects': [self.project.copy()]}
        self.assertEqual(op, 'detach')
        self.assertEqual(kwargs, dict(project_id=self.pid, workspace_id=self.wid, revision=self.revision))
        self.writes.append(kwargs)
        self.before_submit()
        self.project.update(revision='2' * 64, workspaces=[])
        self.after_submit()
        return {'project': self.project.copy()}

    def put(self, root=None):
        with self.app.local(root or self.root) as store:
            return local_write(store, store.inventory()['token'], 'risk',
                               {'title': 'Synthetic local work', 'state': 'open'}, 'Fixture local edit')['id']

    def detach(self, revision=None, *, workspace=None):
        return detach.detach(self.selection, self.pid, self.root, workspace or self.wid, revision or self.revision)

    def restore(self):
        return detach.restore(self.selection, self.pid, self.root, self.wid)

    def state(self):
        receipt = portfolio_detach_state(self.root)
        return receipt['state'] if receipt else None

    def test_clean_detach_preserves_files_and_fences_even_an_open_store(self):
        self.put()
        self.items = self.local.inventory()['items']
        config = self.root / '.maven/project.json'
        original = (config.read_bytes(), self.local.path.read_bytes())
        with self.app.reconcile_store(self.root) as (opened, _):
            def concurrent_workspace_attempts():
                # Confirm no global/instance lock is held across registry I/O.
                with ThreadPoolExecutor(max_workers=2) as pool:
                    other = pool.submit(self.put, self.other)
                    stale = pool.submit(opened.inventory)
                    self.assertTrue(other.result(timeout=3))
                    with self.assertRaisesRegex(CoordinationError, 'awaiting confirmation'):
                        stale.result(timeout=3)
                with self.assertRaises(CoordinationError):
                    ensure_available(self.home, self.root)
            self.before_submit = concurrent_workspace_attempts
            self.assertEqual(self.detach()['project']['workspaces'], [])
            with self.assertRaises(CoordinationError):
                opened.inventory()
        self.assertEqual(self.state(), 'detached')
        self.assertEqual((config.read_bytes(), self.local.path.read_bytes()), original)
        self.assertEqual(self.writes, [dict(project_id=self.pid, workspace_id=self.wid, revision=self.revision)])
        self.assertEqual(self.detach()['project']['workspaces'], [])
        self.assertEqual(len(self.writes), 1)
        self.cloud.apply.assert_not_called()
        self.configure.assert_called_with(self.home / '.env')

    def test_detached_child_cannot_fall_back_even_if_old_binding_file_missing(self):
        self.detach()
        self.assertFalse(self.local.path.exists())  # Inspecting a never-opened workspace creates no SQLite store.
        (self.root / '.maven/project.json').unlink()
        sub = self.root / 'nested'
        sub.mkdir()
        with self.assertRaisesRegex(CoordinationError, 'reattach'):
            select_project(sub, self.home)

    def test_dirty_workspace_and_late_local_writer_never_detach(self):
        def commit_after_cloud_read():
            self.put()
            return {'token': self.cloud_token, 'items': []}
        self.cloud.inventory.side_effect = commit_after_cloud_read
        with self.assertRaisesRegex(ValueError, 'memory differ'):
            self.detach()
        self.assertIsNone(self.state())
        self.assertEqual(self.writes, [])
        self.assertEqual(len(self.local.inventory()['items']), 1)

    def test_unfinished_legacy_local_write_is_not_silently_detached(self):
        pending = '.maven/runtime/sessions/' + uid() + '/pending-memory.json'
        save_private(self.root, pending, {'request': 'unresolved fixture'})
        original = (self.root / pending).read_bytes()
        with self.assertRaisesRegex(ValueError, 'legacy session write'):
            self.detach()
        self.assertEqual((self.root / pending).read_bytes(), original)
        self.assertEqual(self.writes, [])
        self.assertIsNone(self.state())

    def test_pending_claim_and_undelivered_terminal_marker_block_before_inventory(self):
        self.pending_items = [{'state': 'claimed'}]
        with self.assertRaisesRegex(ValueError, 'pending or claimed'):
            self.detach()
        self.pending_items = []
        self.markers = [{'kind': 'project_record', 'id': uid(), 'project_id': self.pid}]
        with self.assertRaisesRegex(ValueError, 'Terminal markers differ'):
            self.detach()
        self.assertEqual(self.writes, [])
        self.assertIsNone(self.state())
        self.cloud.inventory.assert_not_called()

    def test_new_handoff_or_changed_cloud_snapshot_before_submit_reopens_local(self):
        for change in ('handoff', 'inventory'):
            with self.subTest(change=change):
                self.cloud_token, self.pending_items = 'a' * 64, []
                def snapshot():
                    if change == 'handoff':
                        self.pending_items = [{'state': 'pending'}]
                    else:
                        self.cloud_token = 'b' * 64
                    return {'token': 'a' * 64, 'items': []}
                self.cloud.inventory.side_effect = snapshot
                exc = ValueError if change == 'handoff' else MemoryClientError
                with self.assertRaises(exc):
                    self.detach()
                self.assertEqual(self.state(), 'refused')
                self.assertEqual(select_project(self.root, self.home)['project_id'], self.pid)
                self.assertEqual(self.writes, [])

    def test_stale_revision_wrong_machine_and_wrong_cohort_fail_before_fence(self):
        with self.assertRaisesRegex(ValueError, 'revision changed'):
            self.detach('e' * 64)
        with self.assertRaisesRegex(ValueError, 'machine and path'):
            self.detach(workspace=workspace_id(self.pid, 'different', str(self.root)))
        self.client.config['recovery_epoch'] = uid()
        with self.assertRaisesRegex(ValueError, 'recovery epoch'):
            self.detach()
        self.assertEqual(self.writes, [])
        self.assertIsNone(self.state())

    def test_lost_reply_preserves_fence_and_verifies_absence_without_second_mutation(self):
        self.after_submit = Mock(side_effect=MemoryClientError('outcome_unknown'))
        with self.assertRaisesRegex(MemoryClientError, 'outcome_unknown'):
            self.detach()
        self.assertEqual(self.state(), 'submitting')
        with self.assertRaisesRegex(CoordinationError, 'awaiting confirmation'):
            self.put()
        with self.assertRaises(ValueError):
            self.detach('2' * 64)
        self.assertEqual(self.detach()['project']['workspaces'], [])
        self.assertEqual(self.state(), 'detached')
        self.assertEqual(len(self.writes), 1)
        with self.assertRaisesRegex(ValueError, 'attachment is not confirmed'):
            self.restore()
        self.project.update(revision='3' * 64, workspaces=[self.row.copy()])
        self.restore()
        self.assertEqual(self.state(), 'restored')
        self.assertTrue(self.put())

    def test_lost_request_recovery_resumes_exact_revision_only(self):
        self.before_submit = Mock(side_effect=MemoryClientError('outcome_unknown'))
        with self.assertRaises(MemoryClientError):
            self.detach()
        with self.assertRaisesRegex(ValueError, 'attachment is not confirmed'):
            self.restore()
        self.before_submit = lambda: None
        result = self.detach()
        self.assertEqual(result['project']['workspaces'], [])
        self.assertEqual(self.writes[0], self.writes[1])
        self.assertEqual(self.state(), 'detached')

    def test_unavailable_service_neither_detaches_nor_reopens_a_detached_workspace(self):
        self.cloud.inventory.side_effect = MemoryClientError('transport_unavailable')
        with self.assertRaisesRegex(MemoryClientError, 'transport_unavailable'):
            self.detach()
        self.assertEqual(self.writes, [])
        self.assertIsNone(self.state())
        self.cloud.inventory.side_effect = None
        self.cloud.inventory.return_value = {'token': self.cloud_token, 'items': []}
        self.detach()
        self.project.update(revision='3' * 64, workspaces=[self.row.copy()])
        self.cloud.marker_pages.side_effect = MemoryClientError('transport_unavailable')
        with self.assertRaisesRegex(MemoryClientError, 'transport_unavailable'):
            self.restore()
        self.assertEqual(self.state(), 'detached')
        with self.assertRaises(CoordinationError):
            self.put()

    def test_definitive_rejection_reopens_workspace_without_deleting_evidence(self):
        self.before_submit = Mock(side_effect=MemoryClientError('revision_conflict'))
        with self.assertRaisesRegex(MemoryClientError, 'revision_conflict'):
            self.detach()
        self.assertEqual(self.state(), 'refused')
        self.assertTrue(self.put())

    def test_reattach_delivers_erasure_before_reopening_preserved_store(self):
        target = self.put()
        self.items = self.local.inventory()['items']
        self.detach()
        self.project.update(revision='3' * 64, workspaces=[self.row.copy()])
        self.markers = [{'kind': 'project_record', 'id': target, 'project_id': self.pid}]
        self.restore()
        with self.app.local(self.root) as store:
            saved = store.inventory()
            self.assertEqual([(item['id'], item['kind']) for item in saved['items']], [(target, 'erased')])
            self.assertEqual(store.lookup(target, saved['token'])['history'], [])


class DetachPostgreSQL(PostgreSQLReconciliationFixture):
    @staticmethod
    def project_body(project_id, label):
        return {**PostgreSQLReconciliationFixture.project_body(project_id, label), 'tags': ['maven-home']}

    def test_destination_detach_and_reattach_against_real_registry(self):
        base = Path(self.enterContext(TemporaryDirectory())).resolve()
        home, nexus, root = base / 'install', base / 'Nexus', base / 'workspace'
        home.mkdir(mode=0o700)
        pid = uid()
        for folder, project in ((nexus, self.project), (root, pid)):
            folder.mkdir(mode=0o700)
            save_private(folder, '.maven/project.json', dict(TARGET, schema=2, root=str(folder), project_id=project))
        selection = save_nexus(home, root=nexus, project_id=self.project, **TARGET,
                               consent={'origin': 'fixture', 'excerpt': 'Select Nexus.'})
        registry = detach.registry
        registry(self.client, self.project, 'create', project_id=pid, label='Disposable destination')
        mid = 'disposable-host'
        wid = workspace_id(pid, mid, str(root))
        attached = registry(self.client, self.project, 'attach', project_id=pid, workspace_id=wid,
                            machine_id=mid, path=str(root))['project']
        with (patch.dict(os.environ, HOME=str(base), MAVEN_HOME=str(home), MAVEN_ROLE='leader'),
              patch.object(detach.portfolio_workspace, 'machine', return_value=mid),
              patch.object(detach, 'configured_client',
                           side_effect=lambda _: Mock(wraps=self.client, config=Endpoint.config, close=Mock()))):
            result = detach.detach(selection, pid, root, wid, attached['revision'])['project']
            self.assertEqual(result['workspaces'], [])
            self.assertEqual(portfolio_detach_state(root)['state'], 'detached')
            self.assertEqual(detach.detach(selection, pid, root, wid, attached['revision']), {'project': result})
            registry(self.client, self.project, 'attach', project_id=pid, workspace_id=wid,
                     machine_id=mid, path=str(root), revision=result['revision'])
            detach.restore(selection, pid, root, wid)
            self.assertEqual(select_project(root, home)['project_id'], pid)

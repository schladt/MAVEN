"""Synthetic profiles only. No service, live identity, native keyring or provider."""
from contextlib import chdir, closing
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from tests.maven_keys import MemoryKeys
from tools.maven import cli, fleet, harness_install, portfolio
from tools.maven.hooks.adapters import resolve_workspace_project
from tools.maven.nexus_scope import configure, verified_nexus
from tools.maven.peer_revision import digest
from tools.maven.store import Store


def _bind(store, project, path):
    data = dict(device_id=store.device_id, path=str(Path(path).resolve(strict=True)))
    stamp = portfolio._binding(store, project, data)
    return store.put(project, 'workspace', str(uuid4()), dict(stamp, detached=False),
                     expected=None, request_id=str(uuid4()))


def _project(store, project, path, **fields):
    store.put(project, 'project', project, dict(title='Directory', state='active', **fields),
              expected=None, request_id=str(uuid4()))
    return _bind(store, project, path)


def seed_nexus(store, project_id, path):
    binding = _project(store, project_id, path)
    with chdir(path):
        configure(store, project_id)
    return binding


class NexusScope(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.cwd = self.base / 'work'
        self.cwd.mkdir()
        self.enterContext(chdir(self.cwd))
        self.store = self.profile('primary')
        self.pid = str(uuid4())

    def profile(self, name):
        return self.enterContext(closing(Store(self.base / name, key_store=MemoryKeys())))

    def denied(self):
        self.assertFalse(verified_nexus(self.store, self.pid, self.store.device_id))
        with self.assertRaises(ValueError):
            configure(self.store, self.pid)

    def test_renumbered_workspaces_resolve_without_reenrollment(self):
        s = self.store
        second = self.base / 'second'
        second.mkdir()
        projects = [(self.pid, self.cwd), (str(uuid4()), second)]
        saved = []
        for pid, path in projects:
            ws = _project(s, pid, path)
            saved.append(s.put(pid, 'workspace', ws['id'], dict(ws['data'], device=path.stat().st_dev + 1),
                               expected=ws['revision'], request_id=str(uuid4())))
        before = s.db.total_changes
        rows = s.list(kind='workspace')
        self.assertCountEqual(harness_install._load_workspaces_from_store(s.root), projects)
        for (pid, path), row in zip(projects, saved):
            self.assertEqual(resolve_workspace_project(path, rows, s.device_id), pid)
            self.assertEqual(fleet.workspace(s, path), (pid, row))
        self.assertEqual(s.db.total_changes, before)
        configure(s, self.pid)
        self.assertTrue(verified_nexus(s, self.pid, s.device_id))
        self.assertCountEqual(s.list(kind='workspace'), saved)

        row = saved[0]
        args = dict(project_id=self.pid, id=row['id'], data=dict(row['data'], detached=True),
                    expected=row['revision'], request_id='detach')
        preview = portfolio.handle(s, 'workspace.preview', args)
        self.assertNotIn('device', preview['binding'])
        detached = portfolio.handle(s, 'workspace.save', dict(args, preview=preview['preview']), owner=True)
        self.assertEqual(detached['data'], dict(preview['binding'], detached=True))
        self.denied()
        with self.assertRaises(ValueError):
            fleet.workspace(s, self.cwd)
        self.assertEqual(harness_install._load_workspaces_from_store(s.root), [projects[1]])

    def test_equal_inode_and_basename_do_not_alias_projects(self):
        s = self.store
        other = self.base / 'second' / self.cwd.name
        other.mkdir(parents=True)
        foreign = str(uuid4())
        _project(s, self.pid, self.cwd)
        s.put(foreign, 'project', foreign, dict(title='Other', state='active'),
              expected=None, request_id='other')
        # Simulate two volumes reporting the same inode without mounting a filesystem.
        inode = self.cwd.stat().st_ino
        original = Path.stat

        def same_inode(path, **kwargs):
            info = original(path, **kwargs)
            return os.stat_result((info.st_mode, inode, *info[2:])) if path == other else info

        with patch.object(Path, 'stat', same_inode), \
                patch.object(Path, 'lstat', lambda path: same_inode(path, follow_symlinks=False)):
            self.assertIsNone(resolve_workspace_project(other, s.list(kind='workspace'), s.device_id))
            args = dict(project_id=foreign, id='other', request_id='bind-other',
                        data=dict(device_id=s.device_id, path=str(other)))
            preview = portfolio.handle(s, 'workspace.preview', args)
            self.assertEqual(preview['binding'], dict(args['data'], project_id=foreign, inode=inode))
            saved = portfolio.handle(s, 'workspace.save', dict(args, preview=preview['preview']), owner=True)
            self.assertNotIn('device', saved['data'])
            rows = s.list(kind='workspace')
            self.assertEqual(resolve_workspace_project(other, rows, s.device_id), foreign)
            self.assertEqual(resolve_workspace_project(self.cwd, rows, s.device_id), self.pid)
            self.assertCountEqual(harness_install._load_workspaces_from_store(s.root),
                                  [(self.pid, self.cwd), (foreign, other)])
            with self.assertRaisesRegex(ValueError, 'Detach'):
                portfolio.handle(s, 'workspace.save', dict(args, id='duplicate', request_id='duplicate',
                                 preview=preview['preview']), owner=True)

    def test_nearest_invalid_root_never_inherits_parent_or_environment(self):
        s = self.store
        parent = _project(s, self.pid, self.cwd)
        other = str(uuid4())
        child = self.cwd / 'nested'
        child.mkdir()
        nested = _project(s, other, child)
        self.assertEqual(resolve_workspace_project(child, [parent, nested], s.device_id), other)
        self.assertIsNone(resolve_workspace_project(child, [nested], str(uuid4())))
        for patch_data in (dict(detached=True), dict(inode=child.stat().st_ino + 1),
                           dict(project_id=self.pid)):
            stale = dict(nested, data=dict(nested['data'], **patch_data))
            self.assertIsNone(resolve_workspace_project(child, [parent, stale], s.device_id,
                                                        env_project_id=self.pid))
        _bind(s, other, child)
        self.assertIsNone(resolve_workspace_project(child, s.list(kind='workspace'), s.device_id))
        self.assertEqual(harness_install._load_workspaces_from_store(s.root), [(self.pid, self.cwd)])
        with self.assertRaises(ValueError):
            fleet.workspace(s, child)

    def test_replacement_cannot_claim_old_registration_or_create_another(self):
        s = self.store
        old = _project(s, self.pid, self.cwd)
        self.cwd.rename(self.base / 'retained')
        self.cwd.mkdir()
        args = dict(project_id=self.pid, id=old['id'], expected=old['revision'], request_id='edit',
                    data=dict(old['data'], detached=True))
        args['preview'] = portfolio.handle(s, 'workspace.preview', args)['preview']
        with self.assertRaisesRegex(ValueError, 'directory changed'):
            portfolio.handle(s, 'workspace.save', args, owner=True)
        with self.assertRaisesRegex(ValueError, 'Detach'):
            portfolio.handle(s, 'workspace.save', dict(args, id='duplicate', expected=None,
                             data=old['data'], request_id='duplicate'), owner=True)
        with self.assertRaises(ValueError):
            fleet.workspace(s, self.cwd)
        self.assertEqual(s.list(kind='workspace'), [old])
        self.assertEqual(harness_install._load_workspaces_from_store(s.root), [])

    def test_operator_selects_nexus_only_from_the_bound_workspace(self):
        s = self.store
        _project(s, self.pid, self.cwd)
        args = ['--root', str(s.root), 'nexus', self.pid]
        with patch.object(cli, 'Store', side_effect=lambda path: Store(path, key_store=MemoryKeys())), \
                patch.object(cli, 'emit') as output:
            with chdir(self.base):
                self.assertEqual(cli.main(args), 2)
            self.assertFalse(verified_nexus(s, self.pid, s.device_id))
            self.assertEqual(cli.main(args), 0)
            output.assert_called_with(dict(device_id=s.device_id, project_id=self.pid))
        self.assertTrue(verified_nexus(s, self.pid, s.device_id))

    def test_selection_and_binding_rechecked_in_caller_transaction(self):
        s = self.store
        ws = seed_nexus(s, self.pid, self.cwd)
        current = s.get(self.pid, 'project', self.pid)
        s.put(self.pid, 'project', self.pid, dict(current['data'], title='Renamed'),
              expected=current['revision'], request_id='rename')
        with s.transaction():
            before = s.db.total_changes
            self.assertTrue(verified_nexus(s, self.pid, s.device_id))
            self.assertFalse(verified_nexus(s, self.pid, str(uuid4())))
            self.assertTrue(s.db.in_transaction)
            self.assertEqual(before, s.db.total_changes)
            s.put(self.pid, 'workspace', ws['id'], dict(ws['data'], detached=True),
                  expected=ws['revision'], request_id='detach')
            self.denied()

    def test_flags_and_environment_neither_grant_nor_override_local_selection(self):
        s = self.store
        _project(s, self.pid, self.cwd, is_nexus=True, legacy_is_nexus=True)
        with patch.dict(os.environ, MAVEN_PROJECT_ID=self.pid, MAVEN_NEXUS_PROJECT_ID=self.pid):
            self.assertFalse(verified_nexus(s, self.pid, s.device_id))
        self.assertEqual(configure(s, self.pid), dict(device_id=s.device_id, project_id=self.pid))
        other = str(uuid4())
        path = self.base / 'other'
        path.mkdir()
        _project(s, other, path)
        for bad in ('not-a-uuid', str(uuid4()), other):
            with self.assertRaises(ValueError):
                configure(s, bad)
        self.assertTrue(verified_nexus(s, self.pid, s.device_id))
        with chdir(path):
            configure(s, other)
            self.assertTrue(verified_nexus(s, other, s.device_id))
        self.assertFalse(verified_nexus(s, self.pid, s.device_id))

    def test_copied_setting_does_not_select_another_device(self):
        s = self.store
        seed_nexus(s, self.pid, self.cwd)
        other = self.profile('replica')
        _project(other, self.pid, self.cwd)
        setting = other.root / 'nexus-project'
        setting.write_bytes((s.root / setting.name).read_bytes())
        setting.chmod(0o600)
        for device in (s.device_id, other.device_id):
            self.assertFalse(verified_nexus(other, self.pid, device))
        configure(other, self.pid)
        self.assertTrue(verified_nexus(other, self.pid, other.device_id))
        setting.write_text('{')
        self.assertFalse(verified_nexus(other, self.pid, other.device_id))

    def test_wrong_profile_and_revoked_device(self):
        s = self.store
        seed_nexus(s, self.pid, self.cwd)
        s.db.execute('UPDATE hm_profile SET device=?', (str(uuid4()),))
        self.denied()
        s.db.execute('UPDATE hm_profile SET device=?', (s.device_id,))
        s.apply_controls([dict(origin=str(uuid4()), tag=digest(['device', s.device_id]),
                               deny=['*'], revocation=True)])
        self.denied()

    def test_archived_project(self):
        s = self.store
        seed_nexus(s, self.pid, self.cwd)
        project = s.get(self.pid, 'project', self.pid)
        s.put(self.pid, 'project', self.pid, dict(project['data'], state='archived'),
              expected=project['revision'], request_id='archive')
        self.denied()

    def test_ambiguous_local_binding_even_for_same_project(self):
        seed_nexus(self.store, self.pid, self.cwd)
        _bind(self.store, self.pid, self.cwd)
        self.denied()

    def test_nested_workspace_and_replaced_directory_do_not_inherit_scope(self):
        s = self.store
        seed_nexus(s, self.pid, self.cwd)
        child = self.cwd / 'other'
        child.mkdir()
        with chdir(child):
            self.assertTrue(verified_nexus(s, self.pid, s.device_id))
            other = str(uuid4())
            ws = _project(s, other, child)
            self.denied()
            s.put(other, 'workspace', ws['id'], dict(ws['data'], detached=True),
                  expected=ws['revision'], request_id='detach')
            self.denied()
        self.cwd.rename(self.base / 'old')
        self.cwd.mkdir()
        with chdir(self.cwd):
            self.denied()

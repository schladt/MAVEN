"""Disposable enrollments and synthetic Herdr replies only."""
from contextlib import closing, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from tests.maven_keys import MemoryKeys
from tests.test_maven_activation import exchange
from tests.test_maven_nexus_scope import _project
from tests.test_maven_peer_transport import _pair
from tools.maven import peer_hc, peer_identity, sync
from tools.maven.focused_workspace import resolve
from tools.maven.store import Store


class FocusedWorkspace(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.store = self.open('local')
        self.work = self.base / 'work'
        self.child = self.work / 'child'
        self.child.mkdir(parents=True)
        self.project = str(uuid4())
        _project(self.store, self.project, self.work)
        self.local = dict(machine=None, terminal='t7', cwd=str(self.child))
        self.channel = self.enterContext(patch.object(peer_hc, 'channel', side_effect=AssertionError('Unexpected hc')))

    def open(self, name):
        return self.enterContext(closing(Store(self.base / name, key_store=MemoryKeys())))

    def test_physical_cwd_and_project_state(self):
        alias = self.base / 'alias'
        alias.symlink_to(self.child)
        self.assertEqual(resolve(self.store, dict(self.local, cwd=str(alias))),
                         dict(status='matched', project_id=self.project))
        sibling = self.base / 'work-other'
        sibling.mkdir()
        self.assertEqual(resolve(self.store, dict(self.local, cwd=str(sibling))), dict(status='unbound'))
        for fields in (dict(cwd='child'), dict(cwd=str(self.child / 'missing')), dict(terminal='box/t7'),
                       dict(terminal='box/t7', machine='other'), dict(terminal='work'), dict(machine='self')):
            self.assertEqual(resolve(self.store, dict(self.local, **fields)), dict(status='unavailable'))
        current = self.store.get(self.project, 'project', self.project)
        for state, expected in [('paused', dict(status='unavailable')),
                                ('archived', dict(status='archived', project_id=self.project))]:
            current = self.store.put(self.project, 'project', self.project, dict(current['data'], state=state),
                                     expected=current['revision'], request_id=state)
            self.assertEqual(resolve(self.store, self.local), expected)

    def test_closest_enrollment_blocks_parent(self):
        nested = str(uuid4())
        row = _project(self.store, nested, self.child)
        self.assertEqual(resolve(self.store, self.local), dict(status='matched', project_id=nested))
        self.child.rename(self.base / 'original')
        self.child.mkdir()
        self.assertEqual(resolve(self.store, self.local), dict(status='unavailable'))
        self.store.put(nested, 'workspace', row['id'], dict(row['data'], detached=True),
                       expected=row['revision'], request_id='detach')
        self.assertEqual(resolve(self.store, self.local), dict(status='detached'))
        _project(self.store, str(uuid4()), self.child)
        _project(self.store, str(uuid4()), self.child)
        self.assertEqual(resolve(self.store, self.local), dict(status='ambiguous'))

    def test_disputed_child_never_disappears_into_parent(self):
        other = self.open('other')
        _pair(self.store, other)
        project = str(uuid4())
        row = _project(self.store, project, self.child)
        other.put(project, 'workspace', row['id'], dict(row['data'], detached=True),
                  expected=None, request_id='competing')
        exchange(self.store, other)
        self.assertEqual(resolve(self.store, self.local), dict(status='ambiguous'))

    def test_remote_needs_enrolled_route_live_cwd_and_exact_device(self):
        other = self.open('other')
        _pair(self.store, other)
        project = str(uuid4())
        _project(other, project, self.work)
        exchange(self.store, other)
        remote = dict(self.local, machine='box', terminal='box/t7')
        self.assertEqual(resolve(self.store, remote), dict(status='unavailable'))
        machine = dict(name='box', state='connected', id='b' * 32)
        row = dict(address='box/t7', state='live', cwd=remote['cwd'], foreground=dict(cwd=remote['cwd']))

        def call(method, **params):
            if method == 'machine.list':
                return dict(machines=[machine])
            self.assertEqual((method, params), ('terminal.get', dict(terminal='box/t7')))
            return row

        self.channel.side_effect = lambda core, stop=None: nullcontext(call)
        sync.handle(self.store, 'peer.herdr.configure', dict(
            peer_id=other.device_id, local_core='a' * 32, remote_core=machine['id'], receiver=False,
            route='box', remote_root=str(other.root), remote_python='/opt/fixture/bin/python'))
        self.assertEqual(resolve(self.store, self.local), dict(status='matched', project_id=self.project))
        self.work.rename(self.base / 'moved-locally')
        before = self.store.db.total_changes
        for address in ('t7', 'box/t7'):
            self.assertEqual(resolve(self.store, dict(remote, terminal=address)), dict(status='matched', project_id=project))
        for target, change in [(machine, dict(id='c' * 32)), (machine, dict(state='offline')),
                               (row, dict(address='box/t8')), (row, dict(state='finished')),
                               (row, dict(foreground=None)), (row, dict(foreground=dict(cwd='/elsewhere')))]:
            with patch.dict(target, change):
                self.assertEqual(resolve(self.store, remote), dict(status='unavailable'))
        self.assertEqual(self.store.db.total_changes, before)
        peer_identity.revoke(self.store, other.device_id)
        self.assertEqual(resolve(self.store, remote), dict(status='unavailable'))

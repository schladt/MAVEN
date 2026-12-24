"""Synthetic profiles only. No service, live identity, native keyring or provider."""
from contextlib import chdir, closing
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from tests.maven_keys import MemoryKeys
from tests.test_maven_activation import advance, candidate
from tests.test_maven_peer_transport import _pair
from tools.maven import peer_stream, portfolio, portfolio_import
from tools.maven.nexus_scope import verified_nexus
from tools.maven.store import Store


def _bind(store, project, path):
    data = dict(device_id=store.device_id, path=str(Path(path).resolve(strict=True)))
    args = dict(project_id=project, data=data)
    review = portfolio.handle(store, 'workspace.preview', args)
    return portfolio.handle(store, 'workspace.save', dict(args, id=str(uuid4()), preview=review['preview'],
                                                          request_id=str(uuid4())), owner=True)


def seed_nexus(store, project_id, path, run_id='cutover'):
    """Seed the existing importer and owner binding. Leave activation to the calling fixture."""
    project = dict(id=project_id, label='Imported directory', state='active', is_nexus=True, revision='a' * 64,
                   workspaces=[dict(id=str(uuid4()), machine_id='source', path=str(Path(path).resolve(strict=True)))])
    result = portfolio_import.import_portfolio(store, projects=[project], envelopes=[], rehearsal_id=run_id)
    if not result['verified']:
        raise AssertionError('Synthetic portfolio import did not verify')
    return _bind(store, project_id, path)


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

    def verified(self, store=None):
        store = store or self.store
        with store.transaction(write=False):
            return verified_nexus(store, self.pid, store.device_id)

    def test_verified_import_and_physical_workspace_are_rechecked_in_caller_transaction(self):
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
            self.assertFalse(verified_nexus(s, self.pid, s.device_id))

    def test_title_flags_copied_provenance_and_environment_are_not_grants(self):
        real = str(uuid4())
        other = self.base / 'other'
        other.mkdir()
        seed_nexus(self.store, real, other)
        fake = self.profile('untrusted')
        origin = self.store.history(real, 'project', real)[0]
        fake.put(real, 'project', real, origin['data'], expected=None, request_id=origin['request_id'])
        _bind(fake, real, self.cwd)
        with patch.dict(os.environ, MAVEN_PROJECT_ID=real, MAVEN_NEXUS_PROJECT_ID=real):
            self.assertFalse(verified_nexus(fake, real, fake.device_id))
            self.assertFalse(verified_nexus(self.store, real, self.store.device_id))
        self.store.put(self.pid, 'project', self.pid, dict(title='Nexus', state='active', is_nexus=True),
                       expected=None, request_id='forged')
        _bind(self.store, self.pid, self.cwd)
        self.assertFalse(self.verified())
        with chdir(other):
            self.assertFalse(verified_nexus(self.store, real, self.store.device_id))

    def test_invalid_receipt_and_archived_project_fail_closed(self):
        s = self.store
        seed_nexus(s, self.pid, self.cwd)
        for sql in ("UPDATE portfolio_import_runs SET verified=0", "UPDATE portfolio_import_records SET record_digest='fake'",
                    "UPDATE hm_profile SET device='other'"):
            with self.subTest(sql=sql):
                s.db.execute('SAVEPOINT changed')
                s.db.execute(sql)
                self.assertFalse(self.verified())
                s.db.execute('ROLLBACK TO changed')
                s.db.execute('RELEASE changed')
        project = s.get(self.pid, 'project', self.pid)
        s.put(self.pid, 'project', self.pid, dict(project['data'], state='archived'),
              expected=project['revision'], request_id='archive')
        self.assertFalse(self.verified())

    def test_nested_workspace_and_replaced_directory_do_not_inherit_scope(self):
        seed_nexus(self.store, self.pid, self.cwd)
        child = self.cwd / 'other'
        child.mkdir()
        with chdir(child):
            self.assertTrue(self.verified())
            other = str(uuid4())
            self.store.put(other, 'project', other, dict(title='Other'), expected=None, request_id='other')
            _bind(self.store, other, child)
            self.assertFalse(self.verified())
        self.cwd.rename(self.base / 'old')
        self.cwd.mkdir()
        with chdir(self.cwd):
            self.assertFalse(self.verified())

    def test_signed_primary_import_and_independent_local_rebind_on_replica(self):
        primary, replica = self.store, self.profile('replica')
        candidate(primary, replica, 'primary')
        candidate(replica, primary, 'replica')
        seed_nexus(primary, self.pid, self.cwd)
        advance(primary, 'local')
        advance(replica, 'pairing')
        _pair(primary, replica)
        for node in (primary, replica):
            advance(node, 'network')
        packet = peer_stream.outbound(primary, replica.device_id)
        peer_stream.ingest(replica, primary.device_id, packet)
        self.assertFalse(self.verified(replica))
        local = self.base / 'independent'
        local.mkdir()
        _bind(replica, self.pid, local)
        with chdir(local):
            self.assertTrue(self.verified(replica))
            for sql in ("UPDATE hm_revisions SET signature=NULL WHERE kind='project'",
                        "UPDATE hm_revisions SET signature=NULL WHERE kind='workspace_pending'",
                        "DELETE FROM hm_received", "UPDATE hm_transition SET run_id='other'"):
                with self.subTest(sql=sql):
                    replica.db.execute('SAVEPOINT changed')
                    replica.db.execute(sql)
                    self.assertFalse(self.verified(replica))
                    replica.db.execute('ROLLBACK TO changed')
                    replica.db.execute('RELEASE changed')

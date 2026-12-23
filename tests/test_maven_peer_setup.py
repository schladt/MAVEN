"""Offline review and CAS tests. No challenge callbacks, terminal input or OS keychain."""
from contextlib import closing, contextmanager, redirect_stderr
import io
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from tests.maven_keys import MemoryKeys
from tests.test_maven_peer_transport import _pair
from tools.maven import peer_hc, peer_herdr, peer_identity, peer_setup, peer_routes
from tools.maven.peer_revision import canonical, digest
from tools.maven.store import Store


class PeerSetup(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.keys = MemoryKeys()
        self.local, self.peer = self.open('local'), self.open('peer')
        _pair(self.local, self.peer)
        self.args = dict(peer_id=self.peer.device_id, local_core='a' * 32, remote_core='b' * 32,
                         route='counterpart', receiver=False, remote_root=str(self.peer.root),
                         remote_python='/opt/releases/v2/venv/bin/python', interval=60)
        self.enterContext(patch.object(peer_hc, 'channel', self.channel))

    def open(self, name):
        return self.enterContext(closing(Store(self.root / name, key_store=self.keys)))

    @contextmanager
    def channel(self, core):
        self.assertEqual(core, 'a' * 32)
        def call(method):
            self.assertEqual(method, 'machine.list')
            return dict(machines=[dict(name='counterpart', id='b' * 32, state='connected')])
        yield call

    def proposed(self, replace=None, **changes):
        return peer_setup._route(self.local, self.local.device_id, {**self.args, **changes}, replace)

    def fixture(self, db, review):
        # Simulate the already enrolled route or concurrent setup on a second
        # connection, without exercising or impersonating any owner prompt.
        config = str(uuid4())
        signature = peer_identity.sign(self.local, peer_herdr._approval(review, config))
        db.execute('INSERT OR REPLACE INTO hm_herdr(peer,configuration,review,signature,receiver) VALUES(?,?,?,?,?)',
                   (self.peer.device_id, config, canonical(review), signature, 0))
        return config

    def test_argument_surface_has_no_confirmation_or_command_channel(self):
        argv = ['--root', str(self.local.root), '--role', 'initiator', '--local-id', self.local.device_id,
                '--peer-id', self.peer.device_id, '--local-core', 'a' * 32, '--remote-core', 'b' * 32,
                '--route', 'counterpart', '--receiver-root', str(self.peer.root),
                '--receiver-python', self.args['remote_python']]
        parser = peer_setup._parser()
        options = parser.parse_args(argv)
        for flag in ('--approved', '--code', '--preview', '--program', '--token', '--replace'):
            with self.subTest(flag), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                parser.parse_args([*argv, flag, 'yes'])
        with redirect_stderr(io.StringIO()), self.assertRaisesRegex(ValueError, 'foreground'):
            peer_setup._run(options)
        self.assertIsNone(self.local.db.execute('SELECT 1 FROM hm_herdr').fetchone())

    def test_preview_pins_both_enrolled_endpoints_without_keys_or_writes(self):
        before = self.local.db.total_changes
        preview, existing = self.proposed()
        self.assertIsNone(existing)
        self.assertEqual(self.local.db.total_changes, before)
        self.assertEqual(preview['preview'], digest(preview['review']))
        for key, value in self.args.items():
            self.assertEqual(preview['review'][key], value)
        for name, store in [('local', self.local), ('remote', self.peer)]:
            self.assertEqual(preview['review'][name + '_pin'], peer_identity.identity(store)['fingerprint'])
        self.assertEqual(preview['review']['device_id'], self.local.device_id)
        self.assertNotIn('certificate', preview['review'])
        with self.assertRaises(ValueError):
            self.proposed(remote_core='c' * 32)
        with self.assertRaises(ValueError):
            peer_setup._route(self.local, self.peer.device_id, self.args, None)
        with self.assertRaises(ValueError):
            self.proposed(peer_id=str(uuid4()))

    def test_missing_ambiguous_revoked_and_tcp_peers_never_retarget(self):
        fresh = self.open('fresh')
        with self.assertRaises(ValueError):
            peer_setup._route(fresh, fresh.device_id, self.args, None)
        self.assertEqual(fresh.db.execute('SELECT count(*) FROM hm_identities').fetchone()[0], 0)
        _pair(fresh, self.local)
        with self.assertRaisesRegex(ValueError, 'sole enrolled'):
            self.proposed()
        peer_identity.revoke(self.local, fresh.device_id)
        peer_routes.configure(self.local, self.peer.device_id, '127.0.0.1', 6543, server=False)
        with self.assertRaisesRegex(ValueError, 'TCP'):
            self.proposed()
        peer_routes.disable(self.local, self.peer.device_id)
        peer_identity.revoke(self.local, self.peer.device_id)
        with self.assertRaises(ValueError):
            self.proposed()

    def test_rerun_preserves_receipts_and_only_explicit_rotation_is_reviewable(self):
        proposed, _ = self.proposed()
        config = self.fixture(self.local.db, proposed['review'])
        self.local.db.execute('UPDATE hm_herdr SET verified=300,watermark=70')
        before = self.local.db.total_changes
        self.assertEqual(self.proposed(), (proposed, config))
        self.assertEqual(self.local.db.total_changes, before)
        new = '/opt/releases/v3/venv/bin/python'
        for replace in (None, str(uuid4())):
            with self.assertRaises(ValueError):
                self.proposed(replace, remote_python=new)
        for changes in (dict(interval=120), dict(remote_root='/different')):
            with self.assertRaisesRegex(ValueError, 'Only the installed'):
                self.proposed(config, remote_python=new, **changes)
        rotation, pending = self.proposed(config, remote_python=new)
        self.assertIsNone(pending)
        self.assertEqual(rotation['replaces']['review'], proposed['review'])
        self.assertNotEqual(rotation['preview'], proposed['preview'])
        peer_setup._guard(self.local, self.peer.device_id, rotation)
        self.local.db.execute('UPDATE hm_herdr SET watermark=71')
        installed = self.fixture(self.local.db, rotation['review'])
        self.assertEqual(self.proposed(remote_python=new)[1], installed)

    def test_compare_at_insert_rejects_intervening_create_or_rotation(self):
        other = self.open('local')
        proposed, _ = self.proposed()
        peer_setup._guard(self.local, self.peer.device_id, proposed)
        old = self.fixture(other.db, proposed['review'])
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'Stale route'):
            self.fixture(self.local.db, proposed['review'])
        self.local = self.open('local')
        rotation, _ = self.proposed(old, remote_python='/opt/releases/v3/venv/bin/python')
        peer_setup._guard(self.local, self.peer.device_id, rotation)
        newer = self.fixture(other.db, proposed['review'])
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'Stale route'):
            self.fixture(self.local.db, rotation['review'])
        self.assertEqual(self.proposed()[1], newer)

    def test_modified_signed_evidence_not_treated_as_idempotent(self):
        proposed, _ = self.proposed()
        self.fixture(self.local.db, proposed['review'])
        self.local.db.execute("UPDATE hm_herdr SET signature='untrusted'")
        with self.assertRaises(ValueError):
            self.proposed()

    def test_physical_venv_allows_leaf_symlink_not_moving_release_or_module_swap(self):
        prefix = self.root / 'releases/v2/venv'
        (prefix / 'bin').mkdir(parents=True)
        (prefix / 'pyvenv.cfg').touch()
        exe = prefix / 'bin/python'
        exe.symlink_to(Path(sys.executable).resolve())
        module = prefix / 'receiver.py'
        module.touch()
        args = dict(self.args, receiver=True, remote_python=str(exe))
        with patch.object(sys, 'prefix', str(prefix)), patch.object(sys, 'executable', str(exe)), \
                patch.object(peer_herdr, '__file__', str(module)):
            initial = peer_setup._release(args)
            module.write_text('changed')
            self.assertNotEqual(peer_setup._release(args), initial)
            os.chmod(module, 0o666)
            with self.assertRaisesRegex(ValueError, 'permissions'):
                peer_setup._release(args)
        current = self.root / 'current'
        current.symlink_to(prefix, target_is_directory=True)
        for receiver in (False, True):
            with self.assertRaisesRegex(ValueError, 'physical'):
                peer_setup._release(dict(args, receiver=receiver, remote_python=str(current / 'bin/python')))

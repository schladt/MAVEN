"""Offline signed route configuration and conflict tests."""
from contextlib import closing, contextmanager, redirect_stderr
import io
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from tests.maven_keys import MemoryKeys
from tests.test_maven_peer_transport import _pair
from tools.maven import peer_hc, peer_herdr, peer_identity, peer_setup, peer_routes
from tools.maven.peer_revision import canonical
from tools.maven.store import Store


class PeerSetup(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.keys = MemoryKeys()
        self.local, self.peer = self.open('local'), self.open('peer')
        _pair(self.local, self.peer)
        self.args = dict(peer_id=self.peer.device_id, local_core='a' * 32, remote_core='b' * 32,
                         route='counterpart', receiver=False, remote_root=str(self.peer.root),
                         remote_python='/opt/current/venv/bin/python', interval=60)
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
        with patch.object(peer_setup, 'Store', lambda root: Store(root, key_store=self.keys)):
            first = peer_setup._run(options)
            again = peer_setup._run(options)
        self.assertEqual(first['state'], 'configured')
        self.assertEqual(again, dict(state='already_configured', configuration=first['configuration']))
        review, config = peer_herdr._authorized(self.local, self.peer.device_id, False)
        self.assertEqual(config, first['configuration'])
        self.assertEqual(review['remote_core'], self.args['remote_core'])

    def test_preview_pins_both_enrolled_endpoints_without_keys_or_writes(self):
        before = self.local.db.total_changes
        review, prior, existing = self.proposed()
        self.assertIsNone(existing)
        self.assertIsNone(prior)
        self.assertEqual(self.local.db.total_changes, before)
        for key, value in self.args.items():
            self.assertEqual(review[key], value)
        for name, store in [('local', self.local), ('remote', self.peer)]:
            self.assertEqual(review[name + '_pin'], peer_identity.identity(store)['fingerprint'])
        self.assertEqual(review['device_id'], self.local.device_id)
        self.assertNotIn('certificate', review)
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

    def test_physical_pin_and_new_release_share_one_installed_route(self):
        proposed, _, _ = self.proposed()
        old = dict(proposed, remote_python='/opt/releases/v1/venv/bin/python')
        config = self.fixture(self.local.db, old)
        before = self.local.db.total_changes
        self.assertEqual(self.proposed()[2], config)
        self.assertEqual(self.proposed(remote_python='/opt/releases/v2/venv/bin/python')[2], config)
        self.assertEqual(self.local.db.total_changes, before)
        with self.assertRaisesRegex(ValueError, 'Route already installed'):
            self.proposed(remote_python='/other/releases/v1/venv/bin/python')

    def test_rerun_preserves_receipts_and_only_explicit_rotation_is_allowed(self):
        proposed, _, _ = self.proposed()
        config = self.fixture(self.local.db, proposed)
        self.local.db.execute('UPDATE hm_herdr SET verified=300,watermark=70')
        before = self.local.db.total_changes
        self.assertEqual(self.proposed()[2], config)
        self.assertEqual(self.local.db.total_changes, before)
        new = '/other/current/venv/bin/python'
        for replace in (None, str(uuid4())):
            with self.assertRaises(ValueError):
                self.proposed(replace, remote_python=new)
        for changes in (dict(interval=120), dict(remote_root='/different')):
            with self.assertRaisesRegex(ValueError, 'Only the installed'):
                self.proposed(config, remote_python=new, **changes)
        rotation, prior, pending = self.proposed(config, remote_python=new)
        self.assertIsNone(pending)
        self.local.db.execute('UPDATE hm_herdr SET watermark=71')
        installed = peer_herdr._configure(self.local, rotation, prior, sole_peer=True)
        self.assertEqual(self.proposed(remote_python=new)[2], installed['configuration'])

    def test_compare_at_insert_rejects_intervening_create_or_rotation(self):
        other = self.open('local')
        proposed, prior, _ = self.proposed()
        old = self.fixture(other.db, proposed)
        with self.assertRaisesRegex(ValueError, 'Route changed'):
            peer_herdr._configure(self.local, proposed, prior, sole_peer=True)
        rotation, prior, _ = self.proposed(old, remote_python='/other/current/venv/bin/python')
        newer = self.fixture(other.db, proposed)
        with self.assertRaisesRegex(ValueError, 'Route changed'):
            peer_herdr._configure(self.local, rotation, prior, sole_peer=True)
        self.assertEqual(self.proposed()[2], newer)

    def test_modified_signed_evidence_not_treated_as_idempotent(self):
        proposed, _, _ = self.proposed()
        self.fixture(self.local.db, proposed)
        self.local.db.execute("UPDATE hm_herdr SET signature='untrusted'")
        with self.assertRaises(ValueError):
            self.proposed()

    def test_receiver_allows_only_current_slot_and_virtualenv_python_leaf_symlink(self):
        prefix = self.root / 'releases/v2/venv'
        (prefix / 'bin').mkdir(parents=True)
        (prefix / 'pyvenv.cfg').touch()
        (prefix / 'bin/python').symlink_to(Path(sys.executable).resolve())
        module = prefix / 'receiver.py'
        module.touch()
        current = self.root / 'current'
        current.symlink_to('releases/v2', target_is_directory=True)
        exe = current / 'venv/bin/python'
        args = dict(self.args, receiver=True, remote_python=str(exe))
        with patch.object(sys, 'prefix', str(prefix)), patch.object(sys, 'executable', str(exe)), \
                patch.object(peer_herdr, '__file__', str(module)):
            initial = peer_setup._release(args)
            module.write_text('changed')
            self.assertNotEqual(peer_setup._release(args), initial)
            os.chmod(module, 0o666)
            with self.assertRaisesRegex(ValueError, 'permissions'):
                peer_setup._release(args)
            prefix.rename(self.root / 'outside')
            prefix.symlink_to(self.root / 'outside', target_is_directory=True)
            with self.assertRaisesRegex(ValueError, 'outside the active release'):
                peer_setup._release(args)
            current.unlink()
            current.symlink_to('outside', target_is_directory=True)
            with self.assertRaisesRegex(ValueError, 'installed release'):
                peer_setup._release(args)
        for receiver in (False, True):
            for alias in ('current/bin/python', 'latest/venv/bin/python', 'active/venv/bin/python'):
                with self.subTest(alias=alias, receiver=receiver), self.assertRaises(ValueError):
                    peer_setup._release(dict(args, receiver=receiver, remote_python=str(self.root / alias)))

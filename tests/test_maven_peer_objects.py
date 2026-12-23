"""Owner-selected object transfer over real loopback TLS, using only temporary files."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tests.maven_keys import MemoryKeys
from tests.test_maven_peer_transport import HOST, _connect, _pair, _port
from tools.maven import inventory, objects, peer_objects, peer_stream
from tools.maven.store import Store


def _serve(root, keys, args):
    with closing(Store(root, key_store=keys)) as server:
        return peer_objects.handle(server, 'peer.object.serve', args)


class PeerObjectsTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.a = self.enterContext(closing(Store(root / 'a', key_store=MemoryKeys())))
        self.b = self.enterContext(closing(Store(root / 'b', key_store=MemoryKeys())))
        _pair(self.a, self.b)
        self.worker = self.enterContext(ThreadPoolExecutor(max_workers=1))
        self.data = bytes(range(256)) * 4096 + b'last range'
        source = root / 'original'
        source.write_bytes(self.data)
        digest = sha256(self.data).hexdigest()
        self.source = source
        self.meta = dict(project_id='p', asset_id='asset', name='original',
                         locations=[dict(path=str(source), machine_id=self.a.device_id, digest=digest,
                                         size=len(self.data), available=True)],
                         policy=dict(transfer='selected', allowed_devices=[self.b.device_id]))
        item = inventory.handle(self.a, 'inventory.asset.upsert', self.meta)
        self.sync(self.a, self.b)
        self.assertEqual(self.b.get('p', 'inventory.asset', 'asset'), self.a.get('p', 'inventory.asset', 'asset'))
        self.assertFalse(objects.path(self.b, digest).exists())
        objects.handle(self.a, 'object.pin', dict(project_id='p', id='asset', expected=item['revision'],
                                                   path=str(source)))
        self.route = dict(host=HOST, project_id='p', kind='inventory.asset', id='asset', digest=digest,
                          size=len(self.data), timeout=3)
        self.dest = objects.path(self.b, digest)

    @staticmethod
    def sync(sender, recipient):
        batch = peer_stream.outbound(sender, recipient.device_id)
        return peer_stream.ingest(recipient, sender.device_id, batch)

    def start(self, **options):
        route = dict(self.route, port=_port())
        serving = dict(route, peer_id=self.b.device_id)
        pulling = dict(route, peer_id=self.a.device_id, **options)
        listener = self.worker.submit(_serve, self.a.root, self.a.key_store, serving)
        return listener, lambda: peer_objects.handle(self.b, 'peer.object.pull', pulling)

    def transfer(self, **options):
        listener, pull = self.start(**options)
        received = _connect(listener, pull)
        sent = listener.result()
        self.assertEqual(sent['sent_bytes'], received['received_bytes'])
        return received

    def test_resume_verifies_prefix_and_publishes_only_complete_original(self):
        first = self.transfer(range_limit=1)
        self.assertTrue(first['more'])
        self.assertFalse(first['published'])
        self.assertFalse(self.dest.exists())
        second = self.transfer()
        self.assertEqual(second['offset'], first['next_offset'])
        self.assertEqual(second['received_bytes'], len(b'last range'))
        self.assertTrue(second['published'])
        self.assertEqual(self.dest.read_bytes(), self.data)
        self.assertEqual(self.transfer()['received_bytes'], 0)

    def test_withdrawal_cleans_original_cache_and_partial_but_not_inventory_source(self):
        self.transfer(range_limit=1)
        partial, = (self.b.root / 'partial').iterdir()
        self.a.erase('p', 'inventory.asset', 'asset')
        self.sync(self.a, self.b)
        self.assertFalse(partial.exists())
        self.assertFalse(objects.path(self.a, self.route['digest']).exists())
        self.assertEqual(self.source.read_bytes(), self.data)
        self.assertEqual(self.b.list(), [])
        self.assertEqual(self.b.cleanup_pending(), 0)

    def test_device_scope_withdrawal_removes_published_copy_on_receiver_only(self):
        self.transfer()
        epoch = self.b.projection_epoch()
        self.a.restrict('project', 'p', devices=[self.b.device_id])
        self.sync(self.a, self.b)
        self.assertGreater(self.b.projection_epoch(), epoch)
        self.assertFalse(self.dest.exists())
        self.assertTrue(objects.path(self.a, self.route['digest']).exists())
        self.assertFalse(self.b.search('original'))

    def test_shared_address_needs_an_independent_authorized_binding(self):
        item = inventory.handle(self.a, 'inventory.asset.upsert', dict(self.meta, asset_id='second'))
        digest = self.route['digest']
        obj = objects.path(self.a, digest)
        with self.assertRaisesRegex(ValueError, 'verified copy'):
            objects.authorize(self.a, self.b.device_id, 'p', 'inventory.asset', 'second', digest, len(self.data))
        objects.handle(self.a, 'object.pin', dict(project_id='p', id='second', path=str(self.source),
                                                   expected=item['revision']))
        self.a.erase('p', 'inventory.asset', 'asset')
        self.assertEqual(obj.read_bytes(), self.data)
        with self.assertRaises(ValueError):
            objects.authorize(self.a, self.b.device_id, 'p', 'inventory.asset', 'asset', digest, len(self.data))
        self.a.erase('p', 'inventory.asset', 'second')
        self.assertFalse(obj.exists())

    def test_initialized_profile_retries_retired_bytes_on_reopen(self):
        self.transfer()
        with patch('tools.maven.peer_bytes.os.unlink', side_effect=PermissionError):
            self.b.erase('p', 'inventory.asset', 'asset')
        self.assertTrue(self.dest.exists())
        self.assertEqual(self.b.cleanup_pending(), 1)
        with closing(Store(self.b.root, key_store=self.b.key_store)) as reopened:
            self.assertEqual(reopened.cleanup_pending(), 0)
            self.assertFalse(self.dest.exists())
            self.assertEqual(reopened.list(), [])

    def test_replacement_never_unlinked_and_cleanup_remains_visible_after_restart(self):
        self.transfer()
        self.dest.unlink()
        self.dest.symlink_to(self.source)
        self.b.erase('p', 'inventory.asset', 'asset')
        with closing(Store(self.b.root, key_store=self.b.key_store)) as reopened:
            self.assertEqual(reopened.cleanup_pending(), 1)
            self.assertTrue(self.dest.is_symlink())
            self.assertEqual(self.source.read_bytes(), self.data)
            self.assertEqual(reopened.list(), [])

    def test_policy_change_after_final_hash_prevents_install(self):
        verify = objects._verify

        def during_hash(obj, digest, size):
            result = verify(obj, digest, size)
            if self.b.root in obj.parents:
                self.b.restrict('project', 'p', destinations=['direct'])
            return result

        with patch.object(objects, '_verify', during_hash):
            listener, pull = self.start()
            with self.assertRaisesRegex(ValueError, 'Direct transfer'):
                _connect(listener, pull)
            self.assertEqual(listener.result()['sent_bytes'], len(self.data))
        self.assertFalse(self.dest.exists())
        self.assertFalse(list((self.b.root / 'partial').iterdir()))

    def test_pin_revalidates_revision_after_verification(self):
        item = inventory.handle(self.a, 'inventory.asset.upsert', dict(self.meta, asset_id='new'))
        verify = objects._verify

        def during_hash(obj, digest, size):
            result = verify(obj, digest, size)
            if obj.parent.name == 'partial':
                self.a.erase('p', 'inventory.asset', 'new')
            return result

        with patch.object(objects, '_verify', during_hash), self.assertRaisesRegex(ValueError, 'Refresh'):
            objects.handle(self.a, 'object.pin', dict(project_id='p', id='new', expected=item['revision'],
                                                       path=str(self.source)))
        self.a.erase('p', 'inventory.asset', 'asset')
        self.assertFalse(objects.path(self.a, self.route['digest']).exists())

    def test_corrupt_prefix_restarts_instead_of_installing_bad_bytes(self):
        self.transfer(range_limit=1)
        stage, = (self.b.root / 'partial').iterdir()
        with stage.open('r+b') as stream:
            stream.write(b'broken')
        result = self.transfer()
        self.assertEqual(result['offset'], 0)
        self.assertEqual(self.dest.read_bytes(), self.data)

    def test_tampered_original_never_reaches_receiver(self):
        source = objects.path(self.a, self.route['digest'])
        source.chmod(0o600)
        with source.open('r+b') as stream:
            stream.write(b'wrong')
        listener, pull = self.start()
        with self.assertRaises(ValueError):
            _connect(listener, pull)
        with self.assertRaisesRegex(ValueError, 'digest'):
            listener.result()
        self.assertFalse(self.dest.exists())
        self.assertFalse(any(p.stat().st_size for p in (self.b.root / 'partial').iterdir()))

    def test_different_local_selections_cannot_retarget_a_listener(self):
        inventory.handle(self.b, 'inventory.asset.upsert', dict(self.meta, asset_id='other'))
        self.route['id'] = 'other'
        route = dict(self.route, port=_port())
        listener = self.worker.submit(_serve, self.a.root, self.a.key_store,
                                      dict(route, id='asset', peer_id=self.b.device_id))
        with self.assertRaises(ValueError):
            _connect(listener, lambda: peer_objects.handle(self.b, 'peer.object.pull',
                                                           dict(route, peer_id=self.a.device_id)))
        with self.assertRaisesRegex(ValueError, 'selected object'):
            listener.result()
        self.assertFalse(self.dest.exists())

    def test_partial_does_not_bypass_policy_or_selection_on_resume(self):
        self.transfer(range_limit=1)
        self.a.restrict('project', 'p', destinations=['direct'])
        denied = dict(self.route, port=_port(), peer_id=self.b.device_id)
        with self.assertRaisesRegex(ValueError, 'Direct transfer'):
            peer_objects.handle(self.a, 'peer.object.serve', denied)
        inventory.handle(self.b, 'inventory.asset.upsert', dict(self.meta, policy={'transfer': 'reference'}))
        with self.assertRaisesRegex(ValueError, 'selection'):
            peer_objects.handle(self.b, 'peer.object.pull', dict(denied, peer_id=self.a.device_id))
        self.assertFalse(self.dest.exists())

"""Disconnected delivery using disposable profiles and a local shared folder."""
from contextlib import closing
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from tests.maven_keys import MemoryKeys
from tools.maven import peer_identity, peer_pickup, peer_stream
from tools.maven.store import Store


class PeerPickupTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.folder = self.root / 'exchange'
        self.folder.mkdir()
        self.a = self.enterContext(closing(Store(self.root / 'a', key_store=MemoryKeys())))
        self.b = self.enterContext(closing(Store(self.root / 'b', key_store=MemoryKeys())))
        for local, remote in ((self.a, self.b), (self.b, self.a)):
            identity = peer_identity.identity(remote)
            peer_identity.admit(local, identity, identity['fingerprint'])
        self.note = self.a.put('p', 'note', 'id', {'text': 'private payload for the other computer'},
                               expected=None, request_id='first')

    def publish(self):
        return Path(peer_pickup.publish(self.a, self.b.device_id, self.folder)['path'])

    def pickup(self):
        return peer_pickup.pickup(self.b, self.a.device_id, self.folder)

    def test_renames_and_duplicates_are_one_delivery_with_replayable_receipts(self):
        path = self.publish()
        sealed = path.read_bytes()
        self.assertNotIn(self.note['data']['text'].encode(), sealed)
        path.rename(path.with_name('copy without extension'))
        path.with_name('renamed (2).bin').write_bytes(sealed)
        self.assertIsNone(self.b.get('p', 'note', 'id'))
        published = peer_stream.status(self.a, self.b.device_id)
        self.assertEqual(published['published_unconfirmed'], 1)
        self.assertEqual(published['received_by_peer'], 0)
        result = self.pickup()
        self.assertEqual((result['batches'], result['accepted']), (1, 1))
        self.assertEqual(self.b.get('p', 'note', 'id'), self.note)
        self.assertEqual(self.pickup()['accepted'], 0)

        # The return trip is a separate publication, not a shared-folder lock.
        reply = peer_pickup.publish(self.b, self.a.device_id, self.folder)
        self.assertNotEqual(Path(reply['path']).parent, path.parent)
        for _ in range(2):
            result = peer_pickup.pickup(self.a, self.b.device_id, self.folder)
            self.assertEqual(result['batches'], 1)
            self.assertEqual(result['coverage']['received_by_peer'], 1)
            self.assertEqual(result['coverage']['published_unconfirmed'], 0)
        self.assertEqual(peer_stream.outbound(self.a, self.b.device_id, delayed=True)['events'], [])

    def test_bad_newer_input_blocks_old_content_then_withdrawal_wins(self):
        old = self.publish()
        old.rename(old.with_name('z'))
        self.a.erase('p', 'note', 'id')
        current = self.publish()
        current = current.rename(current.with_name('a'))
        sealed = current.read_bytes()
        for bad in (b'', sealed[:-1], bytes([sealed[0] ^ 1]) + sealed[1:]):
            current.write_bytes(bad)
            with self.assertRaises(ValueError):
                self.pickup()
            self.assertIsNone(self.b.get('p', 'note', 'id'))
        current.write_bytes(sealed)
        result = self.pickup()
        self.assertEqual(result['accepted'], 0)
        self.assertIsNone(self.b.get('p', 'note', 'id'))
        current.unlink()
        self.assertEqual(self.pickup()['accepted'], 0)
        self.assertIsNone(self.b.get('p', 'note', 'id'))

    def test_reordered_parent_and_child_do_not_rollback_or_repeat(self):
        first = self.publish()
        saved = first.rename(self.root / 'in transit')
        changed = self.a.put('p', 'note', 'id', {'text': 'new version'},
                             expected=self.note['revision'], request_id='second')
        self.publish()
        self.assertEqual(self.pickup()['coverage']['delayed_gaps'], [[1, 1]])
        saved.rename(first)
        result = self.pickup()
        self.assertEqual(result['coverage']['delayed_gaps'], [])
        self.assertEqual(result['held'], 0)
        self.assertEqual(self.b.get('p', 'note', 'id'), changed)
        self.assertEqual(self.pickup()['accepted'], 0)

    def test_refuse_links_oversize_and_revoked_sender(self):
        path = self.publish()
        saved = path.rename(self.root / 'outside')
        path.symlink_to(saved)
        with self.assertRaises(ValueError):
            self.pickup()
        path.unlink()
        with path.open('wb') as output:
            output.truncate(8 * 1024 * 1024)
        with self.assertRaises(ValueError):
            self.pickup()
        saved.replace(path)
        peer_identity.revoke(self.b, self.a.device_id)
        with self.assertRaises(ValueError):
            self.pickup()
        self.assertIsNone(self.b.get('p', 'note', 'id'))

    def test_route_directory_must_not_redirect_publication(self):
        path = self.publish()
        elsewhere = self.root / 'elsewhere'
        elsewhere.mkdir()
        path.parent.rename(self.root / 'detached')
        path.parent.symlink_to(elsewhere, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.publish()
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_capacity_guard_and_no_overwrite(self):
        path = self.publish()
        blob = path.read_bytes()
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        space = os.fstatvfs(fd)
        with self.assertRaisesRegex(ValueError, 'Insufficient'):
            peer_pickup._require_capacity(fd, space.f_blocks * space.f_frsize + 1)
        path.write_bytes(b'already occupied')
        with self.assertRaises(FileExistsError):
            peer_pickup._install(fd, blob)
        self.assertEqual(list(path.parent.iterdir()), [path])
        self.assertEqual(path.read_bytes(), b'already occupied')

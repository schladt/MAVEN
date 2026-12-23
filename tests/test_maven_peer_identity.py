"""Device enrollment, public-key operations and isolated mutual TLS handshakes."""
import base64
import hashlib
from pathlib import Path
import ssl
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.maven_keys import MemoryKeys
from tools.maven import peer_identity as peer
from tools.maven.store import Store


def enroll(local, remote):
    card = peer.identity(remote)
    return peer.admit(local, card, card['fingerprint'])


def handshake(client, server):
    # Drive real OpenSSL on both sides, without a listener, worker or timeout.
    ci, co, si, so = (ssl.MemoryBIO() for _ in range(4))
    alice = client.wrap_bio(ci, co)
    bob = server.wrap_bio(si, so, server_side=True)
    pending = {alice, bob}
    while pending:
        for conn, outbound, inbound in ((alice, co, si), (bob, so, ci)):
            if conn not in pending:
                continue
            try:
                conn.do_handshake()
            except ssl.SSLWantReadError:
                pass
            else:
                pending.remove(conn)
            if outbound.pending:
                inbound.write(outbound.read())
        if pending and not ci.pending and not si.pending:
            raise AssertionError('TLS handshake stalled')
    return alice, bob


class PeerIdentityTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.keys = MemoryKeys()
        self.a = self.open('a')
        self.b = self.open('b')

    def open(self, name):
        store = Store(self.root / name, key_store=self.keys)
        self.addCleanup(store.close)
        return store

    def test_persisted_public_pin_does_not_silently_rotate_on_key_loss(self):
        card = peer.identity(self.a)
        signed = peer.sign(self.a, b'local')
        reopened = self.open('a')
        self.assertEqual(peer.identity(reopened), card)
        peer.verify(reopened, self.a.device_id, b'local', signed)
        address, secret = self.keys.values.popitem()
        for path in self.a.root.iterdir():
            if path.is_file():
                contents = path.read_bytes()
                self.assertNotIn(secret.encode(), contents)
                self.assertNotIn(base64.b64decode(secret)[:32], contents)
        with self.assertRaises(ValueError):
            peer.identity(reopened)
        self.assertFalse(self.keys.values)
        peer.identity(self.b)
        self.keys.values[address] = next(iter(self.keys.values.values()))
        with self.assertRaises(ValueError):
            peer.sign(self.a, b'wrong credential')
        self.keys.values[address] = 'broken'
        with self.assertRaises(ValueError):
            peer.identity(self.a)
        self.keys.values[address] = secret
        self.assertEqual(peer.identity(self.a), card)

    def test_unavailable_native_backend_does_not_break_open_or_allow_fallback(self):
        with patch.dict(sys.modules, {'keyring': None, 'keyring.errors': None}):
            store = Store(self.root / 'offline')
            self.addCleanup(store.close)
            self.assertEqual(peer.peers(store), [])
            with self.assertRaisesRegex(ValueError, 'credential store'):
                peer.identity(store)

    def test_failed_credential_write_does_not_publish_a_device(self):
        class Locked(MemoryKeys):
            def set_password(self, service, account, password):
                raise PermissionError('blocked ' + password)

        self.a.key_store = Locked()
        with self.assertRaises(ValueError) as exc:
            peer.identity(self.a)
        self.assertNotIn('blocked', str(exc.exception))
        self.assertEqual(peer.identity(self.open('a'))['device_id'], self.a.device_id)

    def test_validate_fingerprint_certificate_and_device_as_one_identity(self):
        card = peer.identity(self.b)
        der = base64.b64decode(card['certificate'])
        tampered = der[:-1] + bytes([der[-1] ^ 1])
        forged = dict(card, certificate=base64.b64encode(tampered).decode(),
                      fingerprint=hashlib.sha256(tampered).hexdigest())
        for invalid in (forged, dict(card, device_id=self.open('other').device_id),
                        dict(card, certificate='A' * 4096), dict(card, endpoint='localhost'),
                        dict(card, fingerprint='0' * 64), peer.identity(self.a)):
            with self.assertRaises(ValueError):
                peer.admit(self.a, invalid, invalid['fingerprint'])
        with self.assertRaises(ValueError):
            peer.admit(self.a, card, '0' * 64)
        self.assertEqual(peer.peers(self.a), [])
        summary = enroll(self.a, self.b)
        self.assertEqual(enroll(self.a, self.b), summary)
        self.assertEqual(peer.peers(self.open('a')), [summary])
        self.assertEqual(peer.trusted(self.a, self.b.device_id), card)

    def test_replacement_with_a_valid_new_certificate_for_same_uuid_is_refused(self):
        # Clone the empty profile before either instance has generated keys.
        clone = self.open('clone')
        self.b.db.backup(clone.db)
        clone.close()
        replacement = self.open('clone')
        replacement.key_store = MemoryKeys()
        self.assertEqual(replacement.device_id, self.b.device_id)
        old = enroll(self.a, self.b)
        self.assertNotEqual(old['fingerprint'], peer.identity(replacement)['fingerprint'])
        with self.assertRaises(ValueError):
            enroll(self.a, replacement)
        self.assertEqual(peer.peers(self.a), [old])

    def test_origin_requires_enrollment_and_canonical_signature(self):
        signature = peer.sign(self.a, b'edit')
        with self.assertRaises(ValueError):
            peer.verify(self.b, self.a.device_id, b'edit', signature)
        enroll(self.b, self.a)
        peer.verify(self.b, self.a.device_id, b'edit', signature)
        for raw, sig in ((b'changed', signature), (b'edit', signature + '\n'),
                         (b'edit', signature[:-3] + '!=='), (b'edit', None)):
            with self.assertRaises(ValueError):
                peer.verify(self.b, self.a.device_id, raw, sig)

    def test_batch_requires_exact_sender_and_recipient_and_intact_bytes(self):
        c = self.open('c')
        enroll(self.a, self.b)
        enroll(self.b, self.a)
        enroll(self.b, c)
        enroll(c, self.a)
        raw = b'private batch contents'
        blob = peer.seal(self.a, self.b.device_id, raw)
        self.assertNotIn(raw, blob)
        self.assertNotEqual(blob, peer.seal(self.a, self.b.device_id, raw))
        self.assertEqual(peer.unseal(self.b, self.a.device_id, blob), raw)
        for offset in (0, 64, len(blob) - 1):
            altered = bytearray(blob)
            altered[offset] ^= 1
            with self.assertRaises(ValueError):
                peer.unseal(self.b, self.a.device_id, bytes(altered))
        for invalid in (blob[:32], blob[:-1], blob + b'extra'):
            with self.assertRaises(ValueError):
                peer.unseal(self.b, self.a.device_id, invalid)
        with self.assertRaises(ValueError):
            peer.unseal(self.b, c.device_id, blob)
        with self.assertRaises(ValueError):
            peer.unseal(c, self.a.device_id, blob)

    def test_mutual_tls_refuses_another_enrolled_identity_on_either_side(self):
        c = self.open('c')
        enroll(self.a, self.b)
        enroll(self.b, self.a)
        enroll(self.a, c)
        enroll(self.b, c)
        client = peer.tls(self.a, self.b.device_id, server=False)
        server = peer.tls(self.b, self.a.device_id, server=True)
        alice, bob = handshake(client, server)
        peer.check_socket(self.a, self.b.device_id, alice)
        peer.check_socket(self.b, self.a.device_id, bob)
        with self.assertRaises(ValueError):
            peer.check_socket(self.a, c.device_id, alice)
        with self.assertRaises(ssl.SSLError):
            handshake(peer.tls(self.a, c.device_id, server=False), server)
        with self.assertRaises(ssl.SSLError):
            handshake(client, peer.tls(self.b, c.device_id, server=True))
        peer.revoke(self.a, self.b.device_id)
        with self.assertRaises(ValueError):
            peer.check_socket(self.a, self.b.device_id, alice)

    def test_revocation_survives_reopen_and_blocks_old_and_new_traffic(self):
        enroll(self.a, self.b)
        enroll(self.b, self.a)
        blob = peer.seal(self.b, self.a.device_id, b'queued')
        sig = peer.sign(self.b, b'old edit')
        target = self.b.device_id
        peer.revoke(self.a, target)
        local = self.open('a')
        self.assertTrue(peer.peers(local)[0]['revoked'])
        with self.assertRaises(ValueError):
            enroll(local, self.b)
        with self.assertRaises(ValueError):
            peer.trusted(local, target)
        with self.assertRaises(ValueError):
            peer.verify(local, target, b'old edit', sig)
        with self.assertRaises(ValueError):
            peer.unseal(local, target, blob)
        with self.assertRaises(ValueError):
            peer.seal(local, target, b'new edit')
        with self.assertRaises(ValueError):
            peer.tls(local, target, server=True)

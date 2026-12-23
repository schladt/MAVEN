"""Disposable profiles and real loopback TLS. No installed key store."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import socket
import struct
from tempfile import TemporaryDirectory
from time import monotonic
import unittest

from tests.maven_keys import MemoryKeys
from tools.maven import peer_identity, peer_transport
from tools.maven.store import Store


HOST = '127.0.0.1'


def _port():
    with socket.socket() as reservation:
        reservation.bind((HOST, 0))
        return reservation.getsockname()[1]


def _serve(root, keys, expected, port):
    with closing(Store(root, key_store=keys)) as server:
        return peer_transport.exchange(server, expected, HOST, port, server=True, timeout=3)


def _connect(listener, connect):
    # A refusal while the other thread is opening its profile is pre-handshake:
    # it cannot have consumed the single accept or sent any data.
    while True:
        try:
            return connect()
        except ValueError as exc:
            if not isinstance(exc.__cause__, ConnectionRefusedError) or listener.done():
                raise


def _pair(a, b):
    for local, remote in ((a, b), (b, a)):
        identity = peer_identity.identity(remote)
        peer_identity.admit(local, identity, identity['fingerprint'])


class PeerTransportTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.a = self.profile('a')
        self.b = self.profile('b')
        _pair(self.a, self.b)
        self.worker = self.enterContext(ThreadPoolExecutor(max_workers=1))

    def profile(self, name):
        return self.enterContext(closing(Store(self.root / name, key_store=MemoryKeys())))

    def exchange(self, client, server):
        port = _port()
        listener = self.worker.submit(_serve, server.root, server.key_store, client.device_id, port)
        result = _connect(listener, lambda: peer_transport.exchange(client, server.device_id, HOST, port, timeout=3))
        return result, listener.result()

    def test_both_directions_and_final_receipt_survive_reconnect(self):
        a, b = self.a, self.b
        left = a.put('p', 'note', 'left', {'text': 'left'}, expected=None, request_id='left')
        right = b.put('p', 'note', 'right', {'text': 'right'}, expected=None, request_id='right')
        for result in self.exchange(a, b):
            self.assertEqual(result['accepted'], 1)
            self.assertFalse(result['more'])
            self.assertEqual(result['coverage']['received_by_peer'], 1)
            self.assertFalse(result['coverage']['pending_changes'])
            self.assertTrue(result['coverage']['matched_at'])
            self.assertGreaterEqual(result['rounds'], 2)
        self.assertEqual(a.get('p', 'note', 'right'), right)
        self.assertEqual(b.get('p', 'note', 'left'), left)
        for result in self.exchange(b, a):
            self.assertEqual(result['accepted'], 0)
            self.assertEqual(result['rounds'], 1)

    def test_large_parent_arrives_with_child_in_one_exchange(self):
        # A small head alone does not prove its >512 KiB parent was transported.
        parent = self.a.put('p', 'note', 'history', {'text': 'local history ' * 40960},
                            expected=None, request_id='base')
        child = self.a.put('p', 'note', 'history', {'text': 'edited'},
                           expected=parent['revision'], request_id='child')
        sent, received = self.exchange(self.a, self.b)
        self.assertEqual(received['accepted'], 2)
        self.assertEqual(received['held'], 0)
        self.assertEqual(sent['coverage']['received_by_peer'], 2)
        self.assertEqual(self.b.get('p', 'note', 'history'), child)

    def test_listener_refuses_different_enrolled_device_at_same_address(self):
        other = self.profile('other')
        _pair(other, self.b)
        self.b.put('p', 'note', 'private', {'text': 'private'}, expected=None, request_id='only-a')
        port = _port()
        listener = self.worker.submit(_serve, self.b.root, self.b.key_store, self.a.device_id, port)
        with self.assertRaises(ValueError):
            _connect(listener, lambda: peer_transport.exchange(other, self.b.device_id, HOST, port, timeout=3))
        with self.assertRaises(ValueError):
            listener.result()
        self.assertIsNone(other.get('p', 'note', 'private'))

    def test_private_literals_only_and_no_network_while_locked(self):
        for host in ('localhost', '0.0.0.0', '::', '8.8.8.8', '192.0.2.1', '169.254.1.1',
                     '2001:db8::1', '::ffff:8.8.8.8', 'fe80::1%en0', '127.1', 1):
            with self.subTest(host=host), self.assertRaises(ValueError):
                peer_transport._address(host)
        for host in (HOST, '::1', '10.0.1.1', '172.31.0.1', '192.168.1.1', 'fd00::1'):
            self.assertEqual(str(peer_transport._address(host)), host)
        with self.a.transaction(), self.assertRaisesRegex(ValueError, 'transaction'):
            peer_transport.exchange(self.a, self.b.device_id, HOST, 1)

    def test_idle_listener_has_a_deadline(self):
        with self.assertRaisesRegex(ValueError, 'timed out'):
            peer_transport.exchange(self.a, self.b.device_id, HOST, _port(), server=True, timeout=0.02)

    def test_unknown_types_oversize_partial_and_ambiguous_frames_fail_closed(self):
        duplicate = b'{"more":true,"more":false}'
        for tag, size, body in ((b'HM\x01X', 2, b'{}'), (b'HM\x02R', 2, b'{}'),
                                (b'HM\x01R', 0, b''), (b'HM\x01R', 2**32 - 1, b''),
                                (b'HM\x01R', 3, b'{'), (b'HM\x01R', len(duplicate), duplicate)):
            sender, receiver = socket.socketpair()
            with sender, receiver, self.subTest(tag=tag, size=size):
                sender.sendall(struct.pack('!4sI', tag, size) + body)
                sender.shutdown(socket.SHUT_WR)
                with self.assertRaises(ValueError):
                    peer_transport._receive(receiver, monotonic() + 1)

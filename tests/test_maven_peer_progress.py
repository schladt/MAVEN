"""Synthetic disconnected routes, sealed pickup and exact signed delivery progress."""
from contextlib import closing
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tests.maven_keys import MemoryKeys
from tests.test_maven_peer_transport import HOST, _pair
from tools.maven import peer_identity, peer_pickup, peer_routes, peer_stream, peer_transport
from tools.maven.store import Store


def add(node, key, text='example', **data):
    return node.put('p', 'task', key, dict(data, title=text), expected=None, request_id=key)


def send(a, b):
    batch = peer_stream.outbound(a, b.device_id)
    peer_stream.ingest(b, a.device_id, batch)
    return batch


def delayed(a, b):
    batch = peer_stream.outbound(a, b.device_id, delayed=True)
    peer_stream.authorize(a, b.device_id, batch)
    peer_stream.published(a, b.device_id, batch)
    return batch


def deliver(a, b, batch):
    return peer_stream.ingest(b, a.device_id, batch, delayed=True)


class PeerProgress(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.a, self.b = (self.enterContext(closing(Store(self.root / name, key_store=MemoryKeys())))
                          for name in ('a', 'b'))
        _pair(self.a, self.b)

    def test_no_idle_wal_and_real_bind_failure_stays_visible(self):
        a, b = self.a, self.b
        with socket.socket() as occupied:
            occupied.bind((HOST, 0))
            occupied.listen()
            port = occupied.getsockname()[1]
            peer_routes.configure(a, b.device_id, HOST, port, True)
            result, = peer_routes.tick(a)['attempts']
            self.assertEqual(result['state'], 'unconfirmed')
            first = peer_routes.status(a, b.device_id)
            with patch.object(peer_routes.time, 'time', return_value=first['next_attempt'] + 1):
                retry, = peer_routes.tick(a)['attempts']
            self.assertGreater(retry['retry_in'], result['retry_in'])
        failure = peer_routes.status(a, b.device_id)
        self.assertTrue(failure['error'])
        self.assertEqual(failure['failures'], 2)
        self.assertEqual(peer_routes.tick(a)['attempts'], [])
        wal = a.root / 'maven.sqlite3-wal'
        before = wal.stat().st_size, a.db.total_changes
        connect = peer_transport.connection

        def short(*args, **kwargs):
            return connect(*args, **dict(kwargs, timeout=0.01))

        # Short, real idle accept deadlines; no synthetic peer or simulated error.
        with patch.object(peer_transport, 'connection', short), patch.object(peer_routes.time, 'time', return_value=failure['next_attempt'] + 1):
            for _ in range(4):
                attempt, = peer_routes.tick(a)['attempts']
                self.assertEqual(attempt['state'], 'idle')
                self.assertGreater(attempt['retry_in'], 0)
        self.assertEqual((wal.stat().st_size, a.db.total_changes), before)
        self.assertEqual(peer_routes.status(a, b.device_id), failure)

    def test_receipted_direct_history_does_not_replay_after_erase(self):
        a, b = self.a, self.b
        add(a, 'gone')
        keep = add(a, 'keep')
        send(a, b)
        send(b, a)
        a.erase('p', 'task', 'gone')
        fresh = add(a, 'new')
        packet = send(a, b)
        self.assertEqual([e['item']['revision'] for e in packet['events']], [fresh['revision']])
        self.assertEqual(b.list(), [keep, fresh])
        send(b, a)
        self.assertFalse(peer_stream.status(a, b.device_id)['withdrawals_unconfirmed'])
        self.assertEqual(send(a, b)['events'], [])

    def test_simultaneous_bulk_erase_and_delayed_publication_crossing_before_ack(self):
        a, b = self.a, self.b
        pairs = ((a, b, 'a'), (b, a, 'b'))
        folder = self.root / 'relay'
        folder.mkdir()

        def cross(expected_count):
            # Both sides finish publishing *all* pages before either sees a reply.
            for source, target, _ in pairs:
                count = 0
                while True:
                    page = peer_pickup.publish(source, target.device_id, folder)
                    path = Path(page['path'])
                    envelope = peer_identity.unseal(target, source.device_id, path.read_bytes())
                    packet = peer_transport.decode_batch(envelope)
                    count += len(packet['events'])
                    self.assertLessEqual(count, expected_count)
                    if not page['more']:
                        break
                self.assertEqual(count, expected_count)
            for source, target, _ in pairs:
                result = peer_pickup.pickup(target, source.device_id, folder)
                self.assertEqual(result['accepted'], expected_count)
                self.assertEqual(peer_pickup.pickup(target, source.device_id, folder)['accepted'], 0)

        for source, _, prefix in pairs:
            with source.transaction():
                for i in range(101):
                    add(source, prefix + str(i), 'withdrawn' if i < 100 else 'retained')
        cross(101)
        cross(0)
        for source, _, prefix in pairs:
            with source.transaction():
                for i in range(100):
                    source.erase('p', 'task', prefix + str(i))
                for i in range(259):
                    add(source, prefix + '-new-' + str(i))
        cross(259)
        cross(0)
        cross(0)
        self.assertEqual(a.list(), b.list())
        for source, target, _ in pairs:
            self.assertEqual(source.search('withdrawn'), [])
            self.assertEqual(len(source.search('retained')), 2)
            coverage = peer_stream.status(source, target.device_id)
            self.assertEqual(coverage['withdrawals_unconfirmed'], 0)
            self.assertEqual(coverage['published_unconfirmed'], 0)
            self.assertEqual(coverage['received_by_peer'], 360)
            self.assertEqual(send(source, target)['events'], [])

    def test_offline_first_pickup_after_withdrawal_gets_every_survivor(self):
        a, b = self.a, self.b
        add(a, 'erase', 'never disclose')
        survivor = add(a, 'keep')
        folder = self.root / 'offline'
        folder.mkdir()
        old = peer_pickup.publish(a, b.device_id, folder)
        a.erase('p', 'task', 'erase')
        new = peer_pickup.publish(a, b.device_id, folder)
        self.assertGreater(new['generation'], old['generation'])
        self.assertFalse(new['more'])
        a.close()  # No receipt or subsequent publication can rescue a missing survivor.
        result = peer_pickup.pickup(b, a.device_id, folder)
        self.assertEqual(result['accepted'], 1)
        self.assertEqual(b.list(), [survivor])
        self.assertEqual(b.search('disclose'), [])
        self.assertEqual(peer_pickup.pickup(b, a.device_id, folder)['accepted'], 0)

    def test_inbound_control_preserves_only_senders_readable_immutable_generation(self):
        a, b = self.a, self.b
        c = self.enterContext(closing(Store(self.root / 'c', key_store=MemoryKeys())))
        _pair(a, c)
        _pair(b, c)
        add(a, 'erase')
        survivor = add(a, 'keep')
        send(a, b)
        delayed(a, c)
        for_b = delayed(a, b)
        staged = peer_stream.outbound(a, c.device_id, delayed=True)
        b.erase('p', 'task', 'erase')
        send(b, a)
        with self.assertRaises(ValueError):
            peer_stream.authorize(a, c.device_id, staged)
        for_c = delayed(a, c)
        self.assertGreater(for_c['generation'], staged['generation'])
        self.assertEqual([e['item']['id'] for e in for_c['events']], ['keep'])
        deliver(a, c, for_c)
        self.assertEqual(c.list(), [survivor])
        echo = delayed(a, b)
        self.assertEqual(echo['generation'], for_b['generation'])
        self.assertEqual(echo['events'], [])
        deliver(a, b, echo)
        deliver(a, b, for_b)
        self.assertEqual(b.list(), [survivor])

    def test_gap_retry_and_receipts_across_generations_preserve_confirmed_islands(self):
        a, b = self.a, self.b
        packets = []
        for name in ('one', 'two', 'three'):
            add(a, name)
            packets.append(delayed(a, b))
        deliver(a, b, packets[2])
        deliver(a, b, packets[0])
        ack = delayed(b, a)
        self.assertEqual(ack['receipts'][0]['ranges'], [[1, 1], [3, 3]])
        deliver(b, a, ack)
        hole = delayed(a, b)
        self.assertEqual([e['item']['id'] for e in hole['events']], ['two'])
        deliver(a, b, hole)
        self.assertEqual(deliver(a, b, packets[1])['accepted'], 0)
        self.assertTrue(deliver(b, a, ack)['replayed'])
        a.erase('p', 'task', 'one')
        add(a, 'four')
        current = delayed(a, b)
        # The lost reply to the repair means 'two' is still unconfirmed.
        # 'three' has a signed receipt and must not be republished.
        self.assertEqual([e['item']['id'] for e in current['events']], ['two', 'four'])
        self.assertEqual(deliver(a, b, current)['accepted'], 1)
        final = send(b, a)
        self.assertEqual([r['ranges'] for r in final['receipts']], [[[1, 3]], [[1, 2]]])
        self.assertEqual(delayed(a, b)['events'], [])
        self.assertEqual(a.list(), b.list())

    def test_controls_receipts_and_signatures_reserved_before_near_limit_page(self):
        a, b = self.a, self.b
        with a.transaction():
            for i in range(100):
                add(a, str(i))
        add(b, 'return')
        send(a, b)
        send(b, a)
        with a.transaction():
            for i in range(100):
                a.erase('p', 'task', str(i))
            # Four permitted revisions fit without controls but not with them.
            for i in range(4):
                add(a, 'large-' + str(i), 'é' * 522000, source_id='new-source')
        a.restrict('source', 'new-source', destinations=['backup'])
        page = send(a, b)
        self.assertEqual(len(page['events']), 3)
        self.assertEqual(len(page['controls']), 101)
        self.assertTrue(page['receipts'])
        self.assertLessEqual(len(peer_transport.encode_batch(page)), 4 * 1024 * 1024)
        self.assertEqual(b.export_records(), b.history('p', 'task', 'return'))
        send(b, a)
        last = send(a, b)
        self.assertEqual([e['item']['id'] for e in last['events']], ['large-3'])
        self.assertEqual(len(last['controls']), 101)
        self.assertEqual(a.list(), b.list())

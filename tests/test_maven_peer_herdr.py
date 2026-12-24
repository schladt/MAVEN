"""Disposable stores, synthetic Herdr RPC and process pipes. No host keyring or network."""
import base64
from contextlib import closing, contextmanager
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from tests.maven_keys import MemoryKeys
from tests.test_maven_activation import advance, candidate
from tests.test_maven_peer_transport import _pair
from tools.maven import peer_hc, peer_herdr, peer_identity, peer_integrity, peer_stream, sync
from tools.maven.peer_revision import canonical
from tools.maven.store import Store


class HerdrExchange(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.keys = MemoryKeys()
        self.a, self.b = self.open('sender'), self.open('receiver')
        _pair(self.a, self.b)
        self.rows = [dict(name='other', id='b' * 32, state='connected')]
        # A checkout test can run under a real release venv. Only activate()
        # should opt into the installed-receiver branch.
        python = self.root / 'fixture/bin/python'
        python.parent.mkdir(parents=True)
        python.symlink_to(Path(sys.executable).resolve())
        self.enterContext(patch.object(sys, 'executable', str(python)))
        self.receiver_python = sys.executable
        self.packets = []
        self.sessions = []
        self.response = None
        self.docs = {}
        self.watches = {}
        self.enterContext(patch.object(peer_hc, 'channel', self.channel))
        self.addCleanup(self.close_watches)

    def close_watches(self):
        for watch in self.watches.values():
            watch.close()
        self.watches.clear()

    def open(self, name):
        return self.enterContext(closing(Store(self.root / name, key_store=self.keys)))

    @contextmanager
    def channel(self, core, stop=None):
        self.sessions.append(core)
        self.assertIn(core, ('a' * 32, 'b' * 32))
        self.assertFalse(self.a.db.in_transaction or self.b.db.in_transaction)
        yield self.call

    def call(self, method, **params):
        if method == 'machine.list':
            return {'machines': self.rows}
        if method == 'doc.get':
            return self.docs.get(params['name'], dict(version=0, value=None))
        if method == 'doc.set':
            self.assertNotIn('on', params)
            name = params['name']
            self.assertEqual(params['version'], self.docs.get(name, {}).get('version', 0))
            self.docs[name] = dict(value=params['value'], version=params['version'] + 1)
            return {'version': params['version'] + 1}
        self.assertEqual(method, 'machine.exec')
        self.assertEqual(params['on'], 'other')
        self.assertNotIn('line', params)
        self.assertEqual(params['argv'], [self.receiver_python, '-IB', '-m', 'tools.maven.peer_herdr', 'receive',
                                          str(self.b.root)])
        packet = base64.b64decode(params['input'], validate=True)
        self.assertNotIn(b'private payload', packet)
        self.packets.append(packet)
        reply = peer_herdr.receive(self.b, packet)
        if self.response:
            reply = self.response(reply)
        return dict(stdout=base64.b64encode(reply).decode(), code=0, truncated=False, timed_out=False)

    def args(self, receiver):
        return dict(peer_id=self.a.device_id if receiver else self.b.device_id,
                    local_core=('b' if receiver else 'a') * 32, remote_core=('a' if receiver else 'b') * 32,
                    receiver=receiver, remote_root=str(self.b.root), remote_python=sys.executable, route='other')

    def configure(self, receiver, **changes):
        store = self.b if receiver else self.a
        args = {**self.args(receiver), **changes}
        preview = sync.handle(store, 'peer.herdr.preview', args)
        return sync.handle(store, 'peer.herdr.configure', dict(args, preview=preview['preview'], approved=True))

    def routes(self):
        self.configure(True)
        self.configure(False)
        self.sessions.clear()

    def status(self, store):
        return sync.handle(store, 'peer.status', {})['peers'][0]

    def step(self):
        return sync.tick(self.a)['attempts'][0]['state']

    def due(self):
        self.a.db.execute('UPDATE hm_herdr SET due=0')

    def add(self, node, key):
        return node.put('p', 'note', key, {'body': 'private payload'}, expected=None, request_id=key)

    def activate(self, name):
        prefix = self.root / 'releases-v0.2'
        venv = prefix / 'releases' / name / 'venv'
        (venv / 'bin').mkdir(parents=True)
        (venv / 'bin/python').symlink_to(Path(sys.executable).resolve())
        (venv / 'pyvenv.cfg').touch()
        (venv / 'peer_herdr.py').touch()
        (prefix / 'next').symlink_to(venv.parent.relative_to(prefix), target_is_directory=True)
        (prefix / 'next').replace(prefix / 'current')
        self.receiver_python = str(prefix / 'current/venv/bin/python')
        return venv

    @contextmanager
    def receiver(self, venv):
        with patch.object(sys, 'executable', self.receiver_python), patch.object(sys, 'prefix', str(venv)), \
                patch.object(peer_herdr, '__file__', str(venv / 'peer_herdr.py')):
            yield

    def pin_physical(self, store, receiver, venv):
        args = dict(self.args(receiver), interval=60, remote_python=str(venv / 'bin/python'))
        config = str(uuid4())
        with store.transaction(write=False):
            review = peer_herdr._proof(store, args)
        signature = peer_identity.sign(store, peer_herdr._approval(review, config))
        store.db.execute('INSERT INTO hm_herdr(peer,configuration,review,signature,receiver) VALUES(?,?,?,?,?)',
                         (args['peer_id'], config, canonical(review), signature, receiver))

    def test_enrolled_physical_pins_follow_two_switches_without_resigning(self):
        first = self.activate('one')
        self.pin_physical(self.a, False, first)
        self.pin_physical(self.b, True, first)
        def evidence():
            return [tuple(s.db.execute('SELECT configuration,review,signature FROM hm_herdr').fetchone())
                    for s in (self.a, self.b)]
        original = evidence()
        for release in ('two', 'three'):
            active = self.activate(release)
            with self.receiver(active):
                self.add(self.a, release)
                self.add(self.b, 'remote-' + release)
                self.assertEqual(self.step(), 'exchanged')
                self.assertEqual(self.a.list(), self.b.list())
                self.assertEqual(evidence(), original)

    def test_equivalent_launch_does_not_authorize_modified_signed_path(self):
        first = self.activate('one')
        self.pin_physical(self.a, False, first)
        self.a.db.execute("UPDATE hm_herdr SET review=json_set(review,'$.remote_python',?)",
                          (self.receiver_python,))
        self.assertEqual(self.step(), 'unconfirmed')
        self.assertFalse(self.packets)

    def test_stable_and_physical_reviews_share_wakes_but_not_another_virtualenv(self):
        old = self.activate('one')
        self.pin_physical(self.a, False, old)
        active = self.activate('two')
        with self.receiver(active):
            self.configure(True)
            self.assertEqual(self.poll(self.a)[0]['state'], 'exchanged')
            self.add(self.b, 'wake')
            self.poll(self.b)
            self.assertEqual(self.poll(self.a)[0]['state'], 'exchanged')
            self.assertEqual(self.a.list(), self.b.list())
            self.add(self.a, 'pending')
            for obj, attr, wrong in ((sys, 'executable', old / 'bin/python'), (sys, 'prefix', old),
                                     (peer_herdr, '__file__', old / 'peer_herdr.py')):
                with self.subTest(attr=attr), patch.object(obj, attr, str(wrong)):
                    self.due()
                    self.assertEqual(self.step(), 'unconfirmed')
                    self.assertIsNone(self.b.get('p', 'note', 'pending'))
            self.due()
            self.assertEqual(self.step(), 'exchanged')
            self.assertEqual(self.a.list(), self.b.list())

    def test_only_exact_release_layout_follows_current(self):
        for path in ('/opt/v1/venv/bin/python', '/opt/releases/id/bin/python', '/opt/releases/id/venv/bin/python3',
                     '/opt/releases/id/nested/venv/bin/python', '/opt/releases/../venv/bin/python'):
            with self.subTest(path=path):
                self.assertEqual(peer_herdr.receiver_python(path), path)

    def test_exact_native_review_is_required_on_both_sides(self):
        args = self.args(False)
        review = sync.handle(self.a, 'peer.herdr.preview', args)
        for changes in ({}, {'approved': 1}, {'approved': True, 'interval': 40}, {'approved': True, 'argv': ['other']},
                        {'approved': True, 'remote_python': '/bin/sh'}, {'approved': True, 'route': '-other'}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                sync.handle(self.a, 'peer.herdr.configure', {**args, 'preview': review['preview'], **changes})
        self.configure(False)
        self.add(self.a, 'a')
        self.assertEqual(self.step(), 'unconfirmed')
        self.assertEqual(self.b.list(), [])
        self.configure(True, route='different')
        self.due()
        self.assertEqual(self.step(), 'unconfirmed')
        self.assertEqual(self.b.list(), [])
        self.assertEqual(self.a.export_records()[0]['id'], 'a')

    def test_resumed_service_transfers_both_directions_and_idles_without_writes(self):
        self.routes()
        a, b = self.a, self.b
        with a.transaction():
            for i in range(270):
                self.add(a, str(i))
        expected = self.add(b, 'remote')
        self.assertEqual(self.status(a)['route']['remaining'], 270)
        stop = threading.Event()
        with patch('tools.maven.store.Store', side_effect=lambda root: Store(root, key_store=self.keys)), \
                patch.object(stop, 'wait', side_effect=lambda _: stop.set()):
            sync.run(a.root, stop)
        self.assertEqual(self.sessions.count('a' * 32), 1)
        self.assertEqual(len(self.packets), 3)
        self.assertEqual(a.get('p', 'note', 'remote'), expected)
        self.assertEqual(a.list(), b.list())
        for store in (a, b):
            status = self.status(store)
            self.assertTrue(status['route']['complete'])
            self.assertEqual(status['route']['remaining'], 0)
            before = store.db.total_changes, len(self.sessions)
            self.assertEqual(sync.tick(store)['attempts'], [])
            self.assertEqual(before, (store.db.total_changes, len(self.sessions)))
        self.assertEqual(self.status(a)['received_by_peer'], 270)
        self.add(a, 'new')
        self.assertEqual(self.step(), 'exchanged')
        self.assertEqual(len(self.packets), 5)
        self.assertEqual(a.list(), b.list())
        remote = self.add(b, 'while-idle')
        self.assertEqual(sync.tick(b)['attempts'], [])
        self.due()
        self.assertEqual(self.step(), 'exchanged')
        self.assertEqual(a.get('p', 'note', 'while-idle'), remote)

    def test_retry_on_loss_duplicates_replay_and_ack_binding(self):
        self.routes()
        item = self.add(self.a, 'first')
        cache = []
        def lose(reply):
            cache.append(reply)
            raise TimeoutError()
        self.response = lose
        self.assertEqual(self.step(), 'unconfirmed')
        self.assertEqual(self.b.list(), [item])
        self.assertEqual(self.status(self.a)['route']['remaining'], 1)
        with self.assertRaises(ValueError):
            peer_herdr.receive(self.b, self.packets[0])
        self.response = lambda reply: cache[0]
        self.due()
        self.assertEqual(self.step(), 'unconfirmed')
        self.assertEqual(self.status(self.a)['received_by_peer'], 0)
        self.response = None
        self.due()
        self.assertEqual(self.step(), 'exchanged')
        self.assertEqual(self.b.history('p', 'note', 'first'), self.a.history('p', 'note', 'first'))
        self.assertTrue(self.status(self.a)['route']['complete'])

    def test_duplicate_or_wrong_route_never_executes_and_reconnects(self):
        self.routes()
        original = self.rows[0]
        for rows in ([], [original, original], [dict(original, id='a' * 32)], [dict(original, state='offline')]):
            self.rows = rows
            self.due()
            self.assertEqual(self.step(), 'unconfirmed')
            self.assertFalse(sync.tick(self.a)['attempts'])
            self.assertFalse(self.packets)
        self.rows = [original]
        self.due()
        self.assertEqual(self.step(), 'exchanged')
        self.assertEqual(self.status(self.a)['route']['failures'], 0)

    def test_inflight_disable_never_accepts_the_reply(self):
        self.routes()
        self.add(self.b, 'pending')
        def disable(reply):
            sync.handle(self.a, 'peer.disable', {'peer_id': self.b.device_id})
            return reply
        self.response = disable
        self.assertEqual(self.step(), 'unconfirmed')
        self.assertFalse(self.status(self.a)['route']['enabled'])
        self.assertEqual(self.a.list(), [])

    def test_tampered_config_and_revocation_do_not_send(self):
        self.routes()
        self.a.db.execute("UPDATE hm_herdr SET review=json_set(review,'$.remote_root','/other')")
        self.assertEqual(self.step(), 'unconfirmed')
        self.assertFalse(self.packets)
        self.assertFalse(self.status(self.a)['route']['enabled'])
        self.configure(False)
        sync.handle(self.a, 'peer.revoke', {'peer_id': self.b.device_id})
        self.assertFalse(sync.tick(self.a)['attempts'])
        self.assertFalse(self.status(self.a)['route']['enabled'])
        with self.assertRaises(ValueError):
            self.configure(False)

    def test_policy_withdrawal_wakes_and_filters_revisions(self):
        self.routes()
        self.add(self.a, 'old')
        self.assertEqual(self.step(), 'exchanged')
        self.a.restrict('project', 'p', devices=[self.b.device_id])
        self.assertEqual(self.step(), 'exchanged')
        self.assertEqual(self.b.list(), [])
        self.assertEqual(self.status(self.a)['withdrawals_unconfirmed'], 0)
        self.assertEqual(self.status(self.a)['route']['remaining'], 0)

    def test_managed_authority_drift_stops_background_before_connection(self):
        candidate(self.a, self.b, 'primary')
        advance(self.a, 'local')
        with self.assertRaises(ValueError):
            self.configure(False)
        advance(self.a, 'network')
        self.routes()
        self.a.db.execute('UPDATE hm_authority SET decision=?', ('c' * 64,))
        self.assertEqual(sync.tick(self.a), {'attempts': [], 'held': True})
        self.assertFalse(self.sessions)

    def poll(self, store):
        for watch in self.watches.values():
            watch.next_poll = 0
        return sync.tick(store, watches=self.watches)['attempts']

    def test_fast_passive_wake_and_idle_no_process_or_write_per_probe(self):
        self.routes()
        passive = {}
        self.poll(self.a)
        item = self.add(self.b, 'secret-title')
        self.assertEqual(sync.tick(self.b, watches=passive)['attempts'], [])
        token, = self.docs.values()
        self.assertEqual(len(token['value']), 120)
        for secret in ('secret-title', 'private payload', self.b.device_id, str(self.b.root)):
            self.assertNotIn(secret, str(self.docs))
        self.assertEqual(self.poll(self.a)[0]['state'], 'exchanged')
        self.assertEqual(self.a.list(), [item])
        self.assertEqual(self.status(self.b)['route']['sent'], 1)
        self.assertEqual(self.status(self.b)['route']['remaining'], 0)
        self.assertEqual(self.sessions.count('a' * 32), 1)
        before = self.a.db.total_changes, self.b.db.total_changes, len(self.sessions), len(self.packets)
        for _ in range(5):
            self.assertEqual(self.poll(self.a), [])
            self.assertEqual(sync.tick(self.b, watches=passive)['attempts'], [])
        self.assertEqual(before, (self.a.db.total_changes, self.b.db.total_changes, len(self.sessions), len(self.packets)))
        token['version'] += 1
        self.assertEqual(self.poll(self.a), [])  # copied signature, wrong document version
        token['value'] = 'invalid'
        self.assertEqual(self.poll(self.a), [])
        # Neither an invalid document nor its absence can suppress heartbeat.
        self.due()
        self.assertEqual(self.poll(self.a)[0]['state'], 'exchanged')

    def test_reconnection_accelerates_but_does_not_trust_changed_machine(self):
        self.routes()
        self.poll(self.a)
        self.rows[0]['state'] = 'offline'
        self.add(self.a, 'from-local')
        self.assertEqual(self.poll(self.a)[0]['state'], 'unconfirmed')
        self.a.db.execute('UPDATE hm_herdr SET due=due+200')
        self.rows[0].update(state='connected', id='c' * 32)
        self.assertEqual(self.poll(self.a), [])
        self.assertFalse(self.b.list())
        self.rows[0]['id'] = 'b' * 32
        self.assertEqual(self.poll(self.a)[0]['state'], 'exchanged')
        self.assertEqual(self.a.list(), self.b.list())
        sync.handle(self.a, 'peer.disable', {'peer_id': self.b.device_id})
        self.assertEqual(self.poll(self.a), [])
        self.assertFalse(self.watches)

    def test_daily_sweep_progress_restart_and_sticky_hold(self):
        self.routes()
        for i in range(5):
            self.add(self.b, str(i))
        with patch.object(peer_integrity, '_ROWS', 2):
            self.poll(self.b)
            self.assertEqual(peer_integrity.status(self.b)['checked'], 2)
            reopened = self.open('receiver')
            self.poll(reopened)
            self.assertEqual(peer_integrity.status(reopened)['checked'], 4)
            self.poll(reopened)
        report = sync.handle(self.b, 'peer.status', {})['integrity']
        self.assertEqual((report['state'], report['checked']), ('verified', 5))
        self.b.db.execute("UPDATE hm_revisions SET body=json_set(body,'$.data.body','invalid') WHERE id='3'")
        self.b.db.execute('UPDATE hm_peer_integrity SET due=0')
        self.assertTrue(sync.tick(self.b, watches=self.watches)['held'])
        self.assertEqual(peer_integrity.status(reopened)['state'], 'failed')
        self.assertEqual(peer_integrity.status(reopened)['last_verified'], report['last_verified'])
        self.assertFalse(self.status(reopened)['route']['complete'])
        with self.assertRaisesRegex(ValueError, 'integrity'):
            peer_stream.outbound(self.b, self.a.device_id)
        self.assertEqual(self.step(), 'unconfirmed')
        self.assertEqual(self.a.list(), [])

    def test_unavailable_doc_method_preserves_authenticated_exchange(self):
        self.routes()
        call = self.call
        def old_core(method, **params):
            if method.startswith('doc.'):
                raise ValueError('Unsupported')
            return call(method, **params)
        with patch.object(self, 'call', old_core):
            self.poll(self.b)
            remote = self.add(self.b, 'pending')
            self.assertEqual(self.poll(self.a)[0]['state'], 'exchanged')
        self.assertEqual(self.a.list(), [remote])
        self.assertFalse(self.docs)

    def test_scope_change_before_disclosure_holds_packet(self):
        self.routes()
        self.add(self.a, 'old')
        original = peer_stream.outbound
        def withdraw(store, peer):
            packet = original(store, peer)
            store.erase('p', 'note', 'old')
            return packet
        with patch.object(peer_stream, 'outbound', withdraw):
            self.assertEqual(self.step(), 'unconfirmed')
        self.assertFalse(self.packets)


class Carrier(unittest.TestCase):
    def test_exec_budget_covers_requested_duration_and_bounded_reply_margin(self):
        code = '''import json, sys
for line in sys.stdin.buffer:
    req = json.loads(line)
    print(json.dumps(dict(id=req['id'],result=dict(code=0))), flush=True)
'''
        with subprocess.Popen([sys.executable, '-IB', '-c', code], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, bufsize=0) as child:
            try:
                call = peer_hc._rpc(child, None)
                for seconds, limit in ((90, 105), (570, 585), (600, 615)):
                    with self.subTest(seconds=seconds), patch.object(peer_hc, 'time') as clock:
                        # Advance the clock before writing, without sleeping or sending to a host.
                        clock.monotonic.side_effect = [0, limit]
                        with self.assertRaises(TimeoutError):
                            call('machine.exec', timeout=seconds)
                        clock.monotonic.side_effect = [0] + [limit - 1] * 10
                        self.assertEqual(call('machine.exec', timeout=seconds), {'code': 0})
                for timeout in (0, 601, True, '570'):
                    with self.assertRaises(ValueError):
                        call('machine.exec', timeout=timeout)
                with patch.object(peer_hc, 'time') as clock:
                    clock.monotonic.side_effect = [0, 10]
                    with self.assertRaises(TimeoutError):
                        call('machine.list')
            finally:
                child.kill()

    def test_large_frame_roundtrip_on_bounded_process_pipes(self):
        code = '''import json, sys
for line in sys.stdin.buffer:
    r = json.loads(line)
    print(json.dumps(dict(id=r['id'],result=r['params'])),flush=True)
'''
        with subprocess.Popen([sys.executable, '-IB', '-c', code], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, bufsize=0) as child:
            try:
                call = peer_hc._rpc(child, None)
                payload = 'x' * (peer_hc.LIMIT * 4 // 3)
                self.assertEqual(call('loopback', input=payload)['input'], payload)
                self.assertEqual(call('second', item='two'), {'item': 'two'})
            finally:
                child.kill()

    def test_truncation_timeout_or_untrusted_exit_is_not_a_receipt(self):
        route = dict(route='other', remote_root='/sample', remote_python='/bin/python')
        for changed in (dict(truncated=True), dict(timed_out=True), dict(code=None), dict(code=False),
                        dict(signal=9), dict(stdout='not valid!')):
            result = dict(truncated=False, timed_out=False, code=0, stdout='QQ==')
            result.update(changed)
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                peer_hc.exchange(lambda *a, **k: result, route, b'x')

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import unittest

from tests.maven_keys import MemoryKeys
from tests.test_maven_peer_transport import HOST, _connect, _port
from tests.test_maven_timestamps import outdate
from tools.maven import peer_identity, peer_revision, peer_routes, peer_stream, recovery, sync
from tools.maven.store import Store


def send(a, b):
    packet = peer_stream.outbound(a, b.device_id)
    return peer_stream.ingest(b, a.device_id, packet)


def edit(store, data, request, *, record='task'):
    old = store.get('p', 'task', record)
    return store.put('p', 'task', record, data, expected=old and old['revision'], request_id=request)


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.keys = MemoryKeys()
        self.nodes = [self.open(n) for n in 'abc']
        self.a, self.b, self.c = self.nodes
        for a in self.nodes:
            public = sync.handle(a, 'peer.identity', {})
            for b in self.nodes:
                if b != a:
                    args = dict(identity=public, fingerprint=public['fingerprint'])
                    preview = sync.handle(b, 'peer.preview', args)
                    sync.handle(b, 'peer.admit', dict(args, preview=preview['preview'], approved=True))

    def open(self, name):
        return self.enterContext(closing(Store(self.base / name, key_store=self.keys)))

    def base_record(self):
        initial = edit(self.a, {'priority': 1, 'notes': [], 'due': 'Monday'}, 'initial')
        send(self.a, self.b)
        send(self.a, self.c)
        return initial

    def test_peers_replicate_both_ways_after_their_outdated_triggers_are_replaced(self):
        first = self.base_record()
        for store in (self.a, self.b):
            store.close()
            self.assertTrue(outdate(store.root / 'maven.sqlite3'))
        a, b = self.open('a'), self.open('b')
        post = edit(a, {'title': 'From a'}, 'from-a')
        send(a, b)
        self.assertEqual(b.get('p', 'task', 'task')['revision'], post['revision'])
        reply = edit(b, {'title': 'From b'}, 'from-b')
        send(b, a)
        self.assertEqual(a.get('p', 'task', 'task')['revision'], reply['revision'])
        for store in (a, b):
            self.assertIn(first['revision'], [r['revision'] for r in store.history('p', 'task', 'task')])
            self.assertFalse(store.db.execute('SELECT 1 FROM hm_revisions WHERE created_at_us IS NULL').fetchone())

    def test_author_dates_survive_peer_signature_relay_and_visibility(self):
        from tools.maven import clocks, portfolio
        first = edit(self.a, dict(title='First', state='open'), 'create')
        born = portfolio.task_view(self.a)[0]['created_at']
        post = edit(self.a, dict(title='Post', state='open'), 'post')
        modified = portfolio.task_view(self.a)[0]['updated_at']
        for a, b in ((self.a, self.b), (self.b, self.c)):
            send(a, b)
            row, = portfolio.task_view(b)
            self.assertEqual((row['created_at'], row['updated_at']), (born, modified))
            self.assertEqual(row['revision'], post['revision'])
            self.assertEqual(b.history('p', 'task', 'task')[0]['authored'], [clocks.micros(born)] * 2)
        tampered = self.a.export_records()[0]
        tampered['authored'][1] = None
        with self.assertRaisesRegex(ValueError, 'integrity'):
            self.c.restore_records([tampered])
        self.assertEqual(self.c.history('p', 'task', 'task')[0]['revision'], first['revision'])

    def test_provider_writes_and_replication_preserve_event_not_authorship(self):
        from tools.maven import clocks, portfolio
        for kind, field in (('vault_message','collected_at'), ('cal_event','observed_at'),
                            ('vault_checkpoint','updated_at'), ('vault_gap','updated_at')):
            first, second = '2020-01-01T01:02:03.123456Z', '2020-01-02T02:03:04.654321Z'
            prior = None
            for seq, event in enumerate((first, second)):
                data = {'created_at': first, 'updated_at': second, field: event}
                saved = self.a.put('p',kind,'one',data,expected=prior,request_id=f'{kind}-{seq}')
                prior = saved['revision']
            send(self.a, self.b)
            original = self.a.history('p',kind,'one')
            self.c.restore_records(original[::-1])
            for node in self.nodes:
                history = node.history('p',kind,'one')
                self.assertEqual(history, original[::-1] if node is self.c else original)
                self.assertTrue(all('authored' not in item for item in history))
                rows = portfolio._with_times(node, history)
                for row in rows:
                    self.assertEqual(row['event_at'], clocks.iso(clocks.micros(row['data'][field])))
                    self.assertEqual(row['event_basis'], field)
                    self.assertIsNone(row['created_at'])
                    self.assertIsNone(row['updated_at'])
                    self.assertGreater(clocks.micros(row['recorded_at']), clocks.micros(second))
                latest = [c for c in node.changes_since(0)['items'] if c['kind']==kind][-1]
                self.assertEqual(latest['event_at'], clocks.iso(clocks.micros(second)))
                self.assertIsNone(latest['updated_at'])
                self.assertTrue(latest['recorded_at'])

    def test_independent_offline_edits_lost_ack_restart_and_new_project(self):
        a, b = self.a, self.b
        first = self.base_record()
        left = edit(a, dict(first['data'], priority=2), 'priority')
        right = edit(b, dict(first['data'], notes=['offline']), 'annotation')
        self.assertEqual(b.search('offline'), [right])
        sent = peer_stream.outbound(b, a.device_id)
        self.assertEqual(peer_stream.ingest(a, b.device_id, sent)['accepted'], 1)
        a.close(); b.close()
        a, b = self.open('a'), self.open('b')
        self.assertTrue(peer_stream.ingest(a, b.device_id, sent)['replayed'])
        self.assertEqual(send(b, a)['accepted'], 0)
        send(a, b); send(b, a)
        result = a.get('p', 'task', 'task')
        self.assertEqual(result['data'], {'priority': 2, 'notes': ['offline'], 'due': 'Monday'})
        self.assertEqual(b.search('offline'), [result])
        history = a.history('p', 'task', 'task')
        self.assertEqual(len(history), 4)
        self.assertEqual(history[-1]['parents'], sorted([left['revision'], right['revision']]))
        self.assertEqual(peer_stream.outbound(b, a.device_id)['events'], [])
        future = b.put('later', 'task', 'task', {'title': 'future'}, expected=None, request_id='future')
        send(b, a)
        self.assertEqual(a.list('later'), [future])
        self.assertEqual(sync.handle(b, 'peer.reconcile', {})['peers'][0]['state'], 'unconfirmed')

    def test_three_distinct_delivery_orders_reduce_to_same_merge_without_clock(self):
        base = self.base_record()['data']
        a, b, c = self.nodes
        edits = [edit(a, dict(base, priority=2), 'x'), edit(b, dict(base, due=None), 'y'),
                 edit(c, dict(base, notes=['third']), 'z')]
        packets = [(i, j, peer_stream.outbound(i, j.device_id)) for i, j in ((a,b),(b,c),(c,a),(b,a),(a,c),(c,b))]
        for sender, receiver, packet in packets:
            peer_stream.ingest(receiver, sender.device_id, packet)
        for node in self.nodes:
            self.assertEqual(node.list(), a.list())
            self.assertEqual(node.list()[0]['data'], {'priority': 2, 'due': None, 'notes': ['third']})
            self.assertEqual(node.history('p','task','task')[-1]['parents'], sorted(r['revision'] for r in edits))
        for sender, receiver, _ in packets:
            send(sender, receiver)
        self.assertEqual(c.list(), b.list())
        self.assertEqual(a.list(), b.list())

    def test_disconnected_equivalent_observations_converge_as_one_whole_record(self):
        a, b, c = self.nodes
        observations = [
            ('vault_message', dict(body='Same', version=1, location=dict(bucket='inbox', observed_at='first'),
                                   collected_at='first', vault_revision=4),
             dict(location=dict(bucket='inbox', observed_at='second'), collected_at='second', vault_revision=2)),
            ('cal_event', dict(title='Review', observed_at='first'), dict(observed_at='second')),
            ('cal_source', dict(enabled=True, preferred_machine='one', collector_device='one', counts={'new': 1},
                                window={'days': 2}, last_attempt_at='first', last_success_at='first'),
             dict(collector_device='two', last_attempt_at='second', last_success_at='second')),
            ('vault_checkpoint', dict(collection_model='shared', cursor='one', revision=3, held=False,
                                      device_id='one', updated_at='first'), dict(device_id='two', updated_at='second')),
        ]
        for kind, left, changes in observations:
            for node, data in ((a, left), (b, dict(left, **changes))):
                node.put('p', kind, 'record', data, expected=None, request_id=kind)
        send(a, b)
        send(b, a)
        send(b, c)
        send(a, c)
        for kind, left, changes in observations:
            result = a.get('p', kind, 'record')
            self.assertIn(result['data'], (left, dict(left, **changes)))
            for node in self.nodes:
                self.assertEqual(node.list('p', kind), [result])
                self.assertEqual(len(node.history('p', kind, 'record')), 3)
                self.assertFalse(node.conflicts())

    def test_provider_and_authority_changes_never_mix_fields_across_peers(self):
        cases = [
            ('vault_message', {'body': 'new'}, {'collected_at': 'later'}),
            ('vault_message', {'location': {'folders': ['Archive']}}, {'vault_revision': 3}),
            ('vault_message', {'credential_withheld': True}, {'collected_at': 'later'}),
            ('vault_message', {'erased': True}, {'vault_revision': 3}),
            ('vault_message', {'_scope': {'projects': ['other']}}, {'collected_at': 'later'}),
            ('cal_event', {'start': 'later'}, {'observed_at': 'later'}),
            ('cal_source', {'preferred_machine': 'other'}, {'counts': {'seen': 2}}),
            ('cal_source', {'enabled': False}, {'collector_device': 'other'}),
            ('cal_source', {'counts': {'events': 2}}, {'last_success_at': 'later'}),
            ('cal_source', {'window': {'days': 3}}, {'last_attempt_at': 'later'}),
            ('vault_checkpoint', {'held': True}, {'device_id': 'other'}),
            ('vault_checkpoint', {'cursor': 'new'}, {'updated_at': 'later'}),
            ('vault_checkpoint', {'collection_model': 'device_local', 'device_id': 'one'},
             {'collection_model': 'device_local', 'device_id': 'two'}),
            ('collector_route', {'device_id': 'other'}, {'checkpoint': 'changed'}),
            ('effect_operation', {'approval': {'actor_channel': 'owner_direct'}}, {'target': 'changed'}),
            ('job_workflow', {'activation_approval': {'approved_on_device': 'one'}}, {'steps': ['changed']}),
        ]
        for index, (kind, _, _) in enumerate(cases):
            self.a.put('p', kind, str(index), {'collection_model': 'shared'}, expected=None, request_id=str(index))
        send(self.a, self.b)
        for index, (kind, left, right) in enumerate(cases):
            for node, changes in ((self.a, left), (self.b, right)):
                base = node.get('p', kind, str(index))
                node.put('p', kind, str(index), dict(base['data'], **changes),
                         expected=base['revision'], request_id='update-' + str(index))
        send(self.b, self.a)
        send(self.a, self.b)
        for node in (self.a, self.b):
            self.assertEqual({(r['kind'], r['id']) for r in node.conflicts()},
                             {(kind, str(i)) for i, (kind, _, _) in enumerate(cases)})
            self.assertEqual(node.list('p'), [])

    def test_historical_field_merge_is_verified_but_not_a_current_provider_choice(self):
        address = ('p', 'cal_event', 'event')
        base = self.a.put(*address, dict(title='Before', start='morning'), expected=None, request_id='base')
        send(self.a, self.b)
        left = self.a.put(*address, dict(title='After', start='morning'), expected=base['revision'], request_id='title')
        right = self.b.put(*address, dict(title='Before', start='evening'), expected=base['revision'], request_id='start')
        parents = [left['revision'], right['revision']]
        historical = peer_revision.make(*address, dict(title='After', start='evening'), parents)
        forged = peer_revision.make(*address, dict(title='Not observed', start='evening'), parents)
        send(self.a, self.c)
        send(self.b, self.c)
        with self.assertRaisesRegex(ValueError, 'Unverified automatic merge'):
            self.c.restore_records([forged])
        send(self.b, self.a)
        self.a.restore_records([historical])
        send(self.a, self.c)
        self.assertEqual({r['revision'] for r in self.c.conflicts()[0]['heads']}, set(parents))
        child = peer_revision.make(*address, dict(title='Confirmed', start='evening'),
                                   [historical['revision']], self.a.device_id, 'confirmation')
        self.a.restore_records([child])
        send(self.a, self.c)
        self.assertEqual(self.c.get(*address), peer_revision.public(child))
        self.assertIn(historical, self.c.history(*address))

    def test_deadline_conflict_stale_resolution_and_disjoint_progress(self):
        base = self.base_record()['data']
        a,b,c = self.nodes
        for store, day in zip(self.nodes, ('Tuesday','Saturday','Friday')):
            edit(store, dict(base, due=day), day)
        other = edit(b, {'title':'unrelated'}, 'progress', record='other')
        send(b, a)
        self.assertEqual(a.list(), [other])
        self.assertEqual(a.search('Tuesday'), [])
        with self.assertRaisesRegex(ValueError, 'Concurrent'):
            a.get('p','task','task')
        conflict, = sync.handle(a, 'peer.conflicts', {})['items']
        args = dict(project_id='p',kind='task',id='task', data=dict(base,due='Sunday'), request_id='decision',
                    heads=[r['revision'] for r in conflict['heads']])
        self.assertEqual({r['data']['due'] for r in conflict['heads']}, {'Tuesday','Saturday'})
        send(c,a)
        with self.assertRaisesRegex(ValueError, 'Stale'):
            sync.handle(a, 'peer.resolve', args)
        args['heads'] = [r['revision'] for r in a.conflicts()[0]['heads']]
        chosen = sync.handle(a, 'peer.resolve', args)
        send(a,b); send(a,c)
        for store in self.nodes:
            self.assertEqual(store.get('p','task','task'), chosen)
            self.assertFalse(store.conflicts())

    def test_deliberate_revert_not_mistaken_for_unchanged_priority(self):
        first = self.base_record()
        edit(self.a, dict(first['data'], priority=2), 'write')
        revert = edit(self.a, first['data'], 'revert')
        self.assertNotEqual(first['revision'], revert['revision'])
        edit(self.b, dict(first['data'], priority=3), 'concurrent')
        send(self.a, self.b)
        self.assertEqual({r['data']['priority'] for r in self.b.conflicts()[0]['heads']}, {1, 3})

    def test_missing_base_is_held_per_record_then_released(self):
        a,b = self.a,self.b
        edit(a, {'title':'base'}, 'one')
        newer = edit(a, {'title':'child'}, 'two')
        independent = edit(a, {'title':'unrelated'}, 'three', record='second')
        batch = peer_stream.outbound(a, b.device_id)
        later = deepcopy(batch)
        later['events'].pop(0)
        later['sequence'] += 1
        del later['signature']
        later['signature'] = peer_identity.sign(a, peer_stream._raw('batch', later))
        self.assertEqual(peer_stream.ingest(b, a.device_id, later)['held'], 1)
        self.assertEqual(b.search('child'), [])
        self.assertEqual(b.list(), [independent])
        self.assertEqual(peer_stream.status(b,a.device_id)['received_ranges'][0]['ranges'], [[2,3]])
        send(b,a)
        self.assertEqual(len(peer_stream.outbound(a,b.device_id)['events']), 1)
        self.assertEqual(peer_stream.ingest(b,a.device_id,batch)['held'], 0)
        self.assertEqual(b.search('child'), [newer])

    def test_long_history_incremental_and_immutable(self):
        previous = None
        for n in range(18):
            previous = edit(self.a, {'priority': n, 'description':'x'*32000}, str(n))
        self.assertGreater(len(json.dumps(self.a.history('p','task','task'))), 512*1024)
        self.assertEqual(send(self.a, self.b)['accepted'], 18)
        self.assertEqual(self.b.get('p','task','task'), previous)
        send(self.b, self.a)
        edit(self.a, {'priority':19}, 'last')
        batch = peer_stream.outbound(self.a, self.b.device_id)
        self.assertEqual(len(batch['events']), 1)
        self.assertLess(len(json.dumps(batch)), 4096)
        tampered = deepcopy(batch)
        tampered['events'][0]['item']['data']['priority'] = 0
        with self.assertRaises(ValueError):
            peer_stream.ingest(self.b, self.a.device_id, tampered)
        self.assertEqual(self.b.list(), [previous])

    def test_no_excluded_metadata_and_former_holder_receipt(self):
        a,b,c = self.nodes
        edit(a, {'title':'confidentialword', 'source_id':'sensitive-source'}, 'rr', record='restricted-id')
        edit(a, {'title':'summary', '_scope':{'sources':['sensitive-source']}}, 'dd', record='mixed')
        send(a,b)
        result = a.restrict('source','sensitive-source', devices=[b.device_id,c.device_id])
        self.assertEqual(result['unconfirmed'], [b.device_id])
        self.assertTrue(b.search('confidentialword'))
        eligible = edit(a, {'title':'general'}, 'ok', record='ok')
        packet = peer_stream.outbound(a, c.device_id)
        self.assertEqual(packet['controls'], [])
        self.assertEqual([r['position'] for r in packet['events']], [1])
        for term in ('restricted-id','confidentialword','sensitive-source','mixed'):
            self.assertNotIn(term, json.dumps(packet))
        peer_stream.ingest(c, a.device_id, packet)
        send(a,b)
        self.assertEqual(b.list(), [eligible])
        self.assertEqual(b.search('summary'), [])
        self.assertEqual(c.list(), [eligible])
        self.assertEqual(len(a.list()), 3)
        send(b,a)
        self.assertEqual(peer_stream.status(a,b.device_id)['withdrawals_unconfirmed'],0)

    def test_pending_batch_invalidation_and_direct_only_policy(self):
        a,b = self.a,self.b
        item = edit(a, {'title':'private'}, 'one')
        old = peer_stream.outbound(a, b.device_id, delayed=True)
        self.assertEqual(peer_stream.outbound(a, b.device_id, delayed=True), old)
        a.restrict('project','p', destinations=['delayed','backup'])
        with self.assertRaises(ValueError):
            peer_stream.authorize(a, b.device_id, old)
        current = peer_stream.outbound(a,b.device_id,delayed=True)
        self.assertGreater(current['generation'], old['generation'])
        self.assertEqual(current['events'], [])
        self.assertEqual(a.export_records(), [])
        send(a,b)
        self.assertEqual(b.list(), [item])
        self.assertEqual(b.export_records(), [])

    def test_revocation_notice_blocks_previously_sealed_batch_on_third_device(self):
        a, b, c = self.nodes
        edit(b, {'title': 'unpublished'}, 'before')
        old = peer_stream.outbound(b, c.device_id, delayed=True)
        sync.handle(a, 'peer.revoke', {'peer_id': b.device_id})
        send(a, c)
        with self.assertRaisesRegex(ValueError, 'revoked'):
            peer_stream.ingest(c, b.device_id, old, delayed=True)
        self.assertEqual(c.list(), [])
        self.assertTrue(sync.handle(c, 'peer.status', {'peer_id': b.device_id})['peers'][0]['revoked'])

    def test_old_holder_loses_copy_when_sensitive_dependency_added_later(self):
        a, b = self.a, self.b
        edit(a, {'title': 'formerly allowed'}, 'v1')
        send(a, b)
        edit(a, {'title': 'derived', '_scope': {'sources': ['later']}}, 'v2')
        a.restrict('source', 'later', devices=[b.device_id])
        send(a, b)
        self.assertEqual(b.list(), [])
        self.assertEqual(b.search('formerly'), [])
        self.assertEqual(len(a.history('p', 'task', 'task')), 2)

    def test_automatic_route_reopens_after_restart_and_reports_actual_agreement(self):
        a, b = self.a, self.b
        record = edit(b, {'title':'offline'}, 'offline')
        route = dict(host=HOST, port=_port())
        sync.handle(a, 'peer.configure', dict(route, peer_id=b.device_id, server=True))

        def background():
            with closing(Store(a.root, key_store=self.keys)) as reopened:
                return sync.tick(reopened)

        with ThreadPoolExecutor(max_workers=1) as pool:
            worker = pool.submit(background)
            result = _connect(worker, lambda: sync.handle(b, 'peer.sync', dict(route, peer_id=a.device_id)))
            self.assertTrue(result['coverage']['matched_at'])
            self.assertEqual(worker.result()['attempts'][0]['state'], 'exchanged')
        self.assertEqual(a.search('offline'), [record])
        state = sync.handle(a,'peer.status', {'peer_id': b.device_id})['peers'][0]
        self.assertTrue(state['matched_at'])
        self.assertIsNotNone(state['route']['last_verified'])
        edit(a, {'title':'local only'}, 'after')
        self.assertIsNone(peer_stream.status(a, b.device_id)['matched_at'])

    def test_missing_middle_revision_holds_previous_search_until_complete(self):
        a, b = self.a, self.b
        edit(a, {'title':'older'}, 'one')
        send(a,b); send(b,a)
        edit(a, {'title':'between'}, 'two')
        final = edit(a, {'title':'newer'}, 'three')
        complete = peer_stream.outbound(a,b.device_id)
        later = deepcopy(complete)
        later['events'].pop(0)
        later['sequence'] += 1
        del later['signature']
        later['signature'] = peer_identity.sign(a, peer_stream._raw('batch', later))
        self.assertEqual(peer_stream.ingest(b,a.device_id,later)['held'],1)
        self.assertFalse(b.search('older'))
        self.assertIsNone(b.get('p','task','task'))
        peer_stream.ingest(b,a.device_id,complete)
        self.assertEqual(b.list(),[final])

    def test_sender_relay_cannot_revive_offboarded_origin_or_its_grant(self):
        a, b, c = self.nodes
        retained = edit(b, {'title':'retained'}, 'r1')
        b.put('p','effect_grant','g', {'created_by_device': b.device_id, 'title':'grantterm'},
              expected=None, request_id='issue')
        send(b,a)
        edit(b, {'title':'forbidden'}, 'r2')
        send(b,c)
        independent = edit(c, {'title':'independent'}, 'own', record='own')
        packet = peer_stream.outbound(c, a.device_id)
        before = a.projection_epoch()
        peer_identity.revoke(a,b.device_id)
        self.assertTrue(a.revoked(b.device_id))
        self.assertGreater(a.projection_epoch(), before)
        result = peer_stream.ingest(a, c.device_id, packet)
        self.assertGreater(result['refused'], 0)
        self.assertEqual(a.search('retained'), [retained])
        self.assertEqual(a.search('independent'), [independent])
        self.assertEqual(a.search('forbidden'), [])
        self.assertEqual(a.search('grantterm'), [])
        self.assertIsNone(a.get('p','effect_grant','g'))
        self.assertEqual(len(a.history('p','effect_grant','g')), 1)
        with self.assertRaisesRegex(ValueError, 'revoked'):
            a.put('p','effect_grant','g', {}, expected=None, request_id='recreate')
        epoch = a.projection_epoch()
        peer_identity.revoke(a,b.device_id)
        self.assertEqual(self.open('a').projection_epoch(), epoch)

    def test_durable_authority_hold_prevents_due_route_and_inflight_exchange(self):
        a, b = self.a, self.b
        route = dict(peer_id=b.device_id, host=HOST, port=_port(), server=False)
        sync.handle(a, 'peer.configure', route)
        edit(b, {'title':'not imported'}, 'held')
        incoming = peer_stream.outbound(b, a.device_id)
        outgoing = peer_stream.outbound(a, b.device_id)
        recovery._ensure_schema(a)
        a.db.execute('''INSERT INTO recovery_authority_generations
              (generation_id,generation_num,effect_generation,mode,source_backup_id,created_at,release_preview_digest)
              VALUES('restore',1,1,'restore','test','2026-01-01','review')''')
        reopened = self.open('a')
        self.assertTrue(recovery.held(reopened))
        self.assertEqual(sync.tick(reopened), {'held': True, 'attempts': []})
        self.assertEqual(peer_routes.status(reopened, b.device_id)['failures'], 0)
        with self.assertRaisesRegex(ValueError, 'recovery hold'):
            peer_stream.authorize(a,b.device_id,outgoing)
        with self.assertRaisesRegex(ValueError, 'recovery hold'):
            peer_stream.ingest(a,b.device_id,incoming)
        with self.assertRaisesRegex(ValueError, 'recovery hold'):
            sync.handle(a,'peer.publish',dict(peer_id=b.device_id,directory=str(self.base)))
        self.assertEqual(a.list(), [])

    def test_config_is_local_only_and_failures_back_off(self):
        a,b = self.a,self.b
        self.assertEqual(sync.tick(a)['attempts'], [])
        with socket.socket() as unavailable:
            unavailable.bind(('127.0.0.1',0))
            route = dict(peer_id=b.device_id,host='127.0.0.1',port=unavailable.getsockname()[1],server=False)
            unavailable.close()
            sync.handle(a,'peer.configure',route)
            failure, = sync.tick(a)['attempts']
            self.assertEqual(failure['state'], 'unconfirmed')
            self.assertEqual(sync.tick(a)['attempts'], [])
        health = sync.handle(a,'peer.status',{'peer_id':b.device_id})['peers'][0]
        self.assertEqual(health['route']['failures'],1)
        self.assertIsNone(health['route']['last_verified'])
        self.assertEqual(a.export_records(), [])
        sync.handle(a,'peer.revoke',{'peer_id':b.device_id})
        self.assertFalse(sync.handle(a,'peer.status',{'peer_id':b.device_id})['peers'][0]['route']['enabled'])
        with self.assertRaises(ValueError):
            sync.handle(a,'peer.configure',route)
        with self.assertRaises(ValueError):
            sync.handle(a,'peer.sql',{'sql':'select 1'})

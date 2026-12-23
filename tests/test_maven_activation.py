"""No production importer, provider, OS keyring or live route in these drills."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tests.maven_keys import MemoryKeys
from tools.maven import activation, peer_identity, peer_stream, recovery, sync
from tools.maven.peer_revision import digest
from tools.maven.store import Store


def candidate(store, peer, role):
    with store.transaction():
        store.db.execute('''CREATE TABLE hm_transition(singleton INTEGER PRIMARY KEY, run_id TEXT,
                            stage TEXT, manifest TEXT, role TEXT)''')
        store.db.execute("INSERT INTO hm_transition VALUES(1,'cutover','verified',?,?)", ('a' * 64, role))
        store.db.execute('''CREATE TABLE hm_authority(singleton INTEGER PRIMARY KEY, manifest TEXT,
                            device_id TEXT, peer_id TEXT, decision TEXT)''')
        store.db.execute('INSERT INTO hm_authority VALUES(1,?,?,?,?)',
                         ('a' * 64, store.device_id, peer.device_id, 'b' * 64))


def call(store, op, **args):
    activation.guard(store, op, args)
    if op.startswith('peer.'):
        return sync.handle(store, op, args)
    if op.startswith('recovery.'):
        return recovery.handle(store, op, args)
    return activation.handle(store, op, args)


def advance(store, stage, **args):
    request = dict(stage=stage, **args)
    review = call(store, 'activation.preview', **request)
    return call(store, 'activation.advance', **request, preview=review['preview'])


def exchange(a, b):
    for sender, recipient in ((a, b), (b, a), (a, b)):
        packet = peer_stream.outbound(sender, recipient.device_id)
        peer_stream.ingest(recipient, sender.device_id, packet)


class ActivationTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.keys = MemoryKeys()
        self.a, self.b = self.open('primary'), self.open('replica')
        candidate(self.a, self.b, 'primary')
        candidate(self.b, self.a, 'replica')

    def open(self, name):
        return self.enterContext(closing(Store(self.root / name, key_store=self.keys)))

    def deny(self, store, op, **args):
        with self.subTest(op=op, args=args), self.assertRaises(ValueError):
            activation.guard(store, op, args)

    def locked(self, store):
        for capability in (None, 'network', 'jobs', 'unknown'):
            self.assertTrue(activation.held(store, capability))
        for action in ('task.get', 'task.save', 'view.snapshot', 'peer.identity', 'peer.sync', 'collect.run', 'effect.submit'):
            self.deny(store, action)

    def pair(self):
        advance(self.a, 'local')
        advance(self.b, 'pairing')
        primary, replica = (call(s, 'peer.identity') for s in (self.a, self.b))
        for node, public in ((self.a, replica), (self.b, primary)):
            args = dict(identity=public, fingerprint=public['fingerprint'])
            reviewed = call(node, 'peer.preview', **args)
            self.deny(node, 'peer.admit', **args, approved=True)
            call(node, 'peer.admit', **args, preview=reviewed['preview'], approved=True)
            advance(node, 'network')

    def test_no_synthetic_or_rehearsal_activation_even_with_production_shaped_tables(self):
        fresh = self.open('unmarked')
        self.locked(fresh)
        with self.assertRaises(ValueError):
            advance(fresh, 'local')
        for name, statement in (('rehearsal', 'CREATE TABLE maven_rehearsal(created_at TEXT)'),
                                ('legacy', 'CREATE TABLE migration_manifests AS SELECT 1'),
                                ('restore', 'CREATE TABLE recovery_authority_generations AS SELECT 1')):
            node = self.open(name)
            candidate(node, self.b, 'primary')
            node.db.execute(statement)
            with self.subTest(name=name), self.assertRaises(ValueError):
                advance(node, 'local')
            self.locked(node)

    def test_missing_invalid_or_changed_operator_evidence_fails_closed(self):
        a = self.a
        self.locked(a)
        for stage in ('building', 'held', 'unknown', 'active'):
            a.db.execute('UPDATE hm_transition SET stage=?', (stage,))
            with self.subTest(stage=stage), self.assertRaises(ValueError):
                advance(a, 'local')
        a.db.execute("UPDATE hm_transition SET stage='verified'")
        a.db.execute('ALTER TABLE hm_authority RENAME TO absent')
        self.assertEqual(call(a, 'activation.status')['stage'], 'held')
        with self.assertRaises(ValueError):
            call(a, 'activation.preview', stage='local', owner_confirmed=True, backup_verified=True)
        a.db.execute('ALTER TABLE absent RENAME TO hm_authority')
        review = call(a, 'activation.preview', stage='local')
        a.db.execute('UPDATE hm_authority SET decision=?', ('c' * 64,))
        with self.assertRaises(ValueError):
            call(a, 'activation.advance', stage='local', preview=review['preview'])
        advance(a, 'local')
        for field, value in (('decision', 'bad'), ('decision', 'd' * 64), ('manifest', '0' * 64),
                             ('device_id', self.b.device_id), ('peer_id', a.device_id)):
            with self.subTest(field=field):
                a.db.execute('SAVEPOINT drift')
                a.db.execute(f'UPDATE hm_authority SET {field}=?', (value,))
                self.locked(a)
                a.db.execute('ROLLBACK TO drift')
                a.db.execute('RELEASE drift')
        a.db.execute("UPDATE hm_transition SET run_id='rerun'")
        self.locked(a)
        with self.assertRaises(ValueError):
            advance(a, 'local')

    def test_explicit_stage_order_no_skip_or_replay(self):
        a, b = self.a, self.b
        for s, target in ((a, 'pairing'), (b, 'local'), (a, 'network'), (b, 'converged'), (a, 'provider')):
            with self.subTest(stage=target), self.assertRaises(ValueError):
                advance(s, target)
        preview = call(a, 'activation.preview', stage='local')['preview']
        for extra in ({'backup_verified': True}, {'decision': 'b' * 64}, {'owner': True}, {'peer_id': b.device_id}):
            with self.assertRaises(ValueError):
                call(a, 'activation.advance', stage='local', preview=preview, **extra)
        with self.assertRaises(ValueError):
            call(a, 'activation.advance', stage='local', preview=True)
        call(a, 'activation.advance', stage='local', preview=preview)
        with self.assertRaises(ValueError):
            call(a, 'activation.advance', stage='local', preview=preview)
        activation.guard(a, 'task.save', {})
        self.assertFalse(activation.held(a, None))
        self.assertTrue(activation.held(a, 'network'))
        self.deny(a, 'peer.configure', peer_id=b.device_id)
        self.deny(a, 'collect.run', sources=['s'])
        self.deny(a, 'peer.preview', identity=peer_identity.identity(self.open('unexpected')))
        with self.assertRaises(ValueError):
            advance(a, 'network')
        advance(b, 'pairing')
        self.deny(b, 'task.list')
        self.assertTrue(activation.held(b, None))

    def test_network_is_only_the_pinned_pair_and_replica_waits_for_agreement(self):
        self.pair()
        a, b = self.a, self.b
        for node, peer in ((a, b), (b, a)):
            self.assertFalse(activation.held(node, 'network'))
            self.assertTrue(activation.held(node, 'jobs'))
            activation.guard(node, 'peer.sync', {'peer_id': peer.device_id})
            self.deny(node, 'peer.sync', peer_id=node.device_id)
            self.deny(node, 'peer.admit', identity={}, approved=True)
            self.deny(node, 'peer.publish', peer_id=peer.device_id)
            self.deny(node, 'peer.reconcile', routes=[])
            self.deny(node, 'effect.approve')
            self.deny(node, 'job.activate')
            self.deny(node, 'collect.run', sources=['s'])
        self.deny(b, 'task.save')
        self.assertTrue(activation.held(b, None))
        with self.assertRaises(ValueError):
            advance(b, 'converged')
        a.put('p', 'task', 't', {'title': 'Shared'}, expected=None, request_id='create')
        exchange(a, b)
        with self.assertRaises(ValueError):
            advance(b, 'provider', sources=['replica-mail'])
        self.assertEqual(advance(b, 'converged')['stage'], 'converged')
        self.assertFalse(activation.held(b, None))
        activation.guard(b, 'task.save', {})
        with self.assertRaises(ValueError):
            advance(b, 'provider', sources=['replica-mail'])
        exchange(a, b)
        advance(b, 'provider', sources=['replica-mail'])
        activation.guard(b, 'collect.run', {'sources': ['replica-mail']})
        activation.guard(b, 'task.save', {})
        self.assertFalse(activation.held(b, None))
        self.assertTrue(activation.held(b, 'jobs'))
        self.deny(a, 'collect.run', sources=['replica-mail'])
        with self.assertRaises(ValueError):
            advance(b, 'provider', calendars=['replica-calendar'])
        exchange(a, b)
        advance(b, 'provider', calendars=['replica-calendar'])
        activation.guard(b, 'collect.run', {'calendars': ['replica-calendar']})
        activation.guard(b, 'collect.run', {'sources': ['replica-mail'], 'calendars': ['replica-calendar']})
        third = peer_identity.identity(self.open('third'))
        peer_identity.admit(a, third, third['fingerprint'])
        self.locked(a)
        peer_identity.revoke(b, a.device_id)
        self.locked(b)

    def test_single_source_requires_fresh_proof_and_an_exact_recomputed_preview(self):
        self.pair()
        a, b = self.a, self.b
        with self.assertRaises(ValueError):
            advance(a, 'provider', sources=['mail'])
        exchange(a, b)
        with patch.object(activation, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime.now(timezone.utc) + timedelta(minutes=6)
            with self.assertRaises(ValueError):
                advance(a, 'provider', sources=['mail'])
        for invalid in ({}, {'sources': []}, {'sources': ['mail', 'mail']}, {'sources': [True]},
                        {'sources': ['*']}, {'sources': ['mail'], 'calendars': []}, {'sources': ['mail'], 'force': True}):
            with self.subTest(args=invalid), self.assertRaises(ValueError):
                advance(a, 'provider', **invalid)
        review = call(a, 'activation.preview', stage='provider', sources=['mail'])
        with self.assertRaises(ValueError):
            call(a, 'activation.advance', stage='provider', calendars=['mail'], preview=review['preview'])
        a.put('p', 'task', 'later', {'title': 'Pending'}, expected=None, request_id='pending')
        with self.assertRaises(ValueError):
            call(a, 'activation.advance', stage='provider', sources=['mail'], preview=review['preview'])
        exchange(a, b)
        advance(a, 'provider', sources=['mail'])
        activation.guard(a, 'collect.run', {'sources': ['mail']})
        for args in ({}, {'sources': ['other']}, {'calendars': ['mail']}, {'sources': ['mail'], 'calendars': []}):
            self.deny(a, 'collect.run', **args)
        for op in ('calendar_adapter.collect', 'vault.connector_invoke', 'job.run_now', 'effect.submit', 'inbox.execute'):
            self.deny(a, op)
        with self.assertRaises(ValueError):
            advance(a, 'provider', calendars=['calendar'])
        exchange(a, b)
        advance(a, 'provider', calendars=['calendar'])
        activation.guard(a, 'collect.run', {'sources': ['mail']})
        activation.guard(a, 'collect.run', {'calendars': ['calendar']})
        self.assertTrue(activation.held(a, 'jobs'))

    def test_provider_subset_restart_and_changed_binding_requires_new_singleton_review(self):
        self.pair()
        a, b = self.a, self.b
        versions = {('sources', 'same'): 1, ('sources', 'other'): 1, ('calendars', 'same'): 1}

        def pin(store, selection):
            (kind, (value,)), = selection.items()
            return digest([store.device_id, kind, value, versions[kind, value]])

        a.provider_pin = pin
        selection = {'sources': ['same', 'other'], 'calendars': ['same']}
        for kind, value in versions:
            exchange(a, b)
            advance(a, 'provider', **{kind: [value]})
        a = self.open('primary')
        self.deny(a, 'collect.run', sources=['same'])
        a.provider_pin = pin
        activation.guard(a, 'collect.run', selection)
        for invalid in ({}, {'sources': []}, {'calendars': ['other']}, {'sources': ['same', 'same']},
                        {'sources': ['same', 'missing']}, {'sources': ['other'], 'force': True},
                        {'sources': [True]}, {'calendars': ['*']}):
            self.deny(a, 'collect.run', **invalid)
        exchange(a, b)
        with self.assertRaisesRegex(ValueError, 'already enabled'):
            advance(a, 'provider', sources=['same'])
        versions['sources', 'same'] += 1
        self.deny(a, 'collect.run', **selection)
        activation.guard(a, 'collect.run', {'calendars': ['same'], 'sources': ['other']})
        with self.assertRaisesRegex(ValueError, 'binding'):
            call(a, 'activation.preview', stage='active')
        review = call(a, 'activation.preview', stage='provider', sources=['same'])
        versions['sources', 'same'] += 1
        with self.assertRaisesRegex(ValueError, 'Stale'):
            call(a, 'activation.advance', stage='provider', sources=['same'], preview=review['preview'])
        advance(a, 'provider', sources=['same'])
        activation.guard(a, 'collect.run', selection)
        with self.assertRaisesRegex(ValueError, 'fresh'):
            call(a, 'activation.preview', stage='active')
        exchange(a, b)
        review = call(a, 'activation.preview', stage='active')
        versions['calendars', 'same'] += 1
        with self.assertRaisesRegex(ValueError, 'binding'):
            call(a, 'activation.advance', stage='active', preview=review['preview'], owner_confirmed=True)
        versions['calendars', 'same'] -= 1
        call(a, 'activation.advance', stage='active', preview=review['preview'], owner_confirmed=True)
        activation.guard(a, 'collect.run', selection)
        versions['sources', 'same'] += 1
        self.deny(a, 'collect.run', **selection)
        activation.guard(a, 'collect.run', {'calendars': ['same']})
        self.deny(a, 'collect.run')
        self.deny(a, 'collect.run', sources=['unapproved'])
        self.deny(a, 'calendar_adapter.collect', source_ids=['unapproved'])
        self.deny(a, 'vault.connector_invoke')
        self.deny(self.open('primary'), 'collect.run', calendars=['same'])

    def test_active_requires_direct_agreement_owner_and_surviving_authority(self):
        self.pair()
        a, b = self.a, self.b
        with self.assertRaises(ValueError):
            call(a, 'activation.preview', stage='active')
        exchange(a, b)
        with self.assertRaises(ValueError):
            call(b, 'activation.preview', stage='active')
        advance(b, 'converged')
        with self.assertRaises(ValueError):
            call(b, 'activation.preview', stage='active')
        exchange(a, b)
        for node in (a, b):
            review = call(node, 'activation.preview', stage='active')
            args = dict(stage='active', preview=review['preview'])
            for extra in ({}, {'owner_confirmed': False}, {'owner_confirmed': 1}, {'owner_confirmed': True, 'force': True}):
                with self.assertRaises(ValueError):
                    call(node, 'activation.advance', **args, **extra)
            with patch.object(activation, 'datetime', wraps=datetime) as clock:
                clock.now.return_value = datetime.now(timezone.utc) + timedelta(minutes=6)
                with self.assertRaisesRegex(ValueError, 'fresh'):
                    call(node, 'activation.advance', **args, owner_confirmed=True)
            self.assertTrue(recovery.held(node, capability='jobs'))
            self.deny(node, 'job.run_now')
            call(node, 'activation.advance', **args, owner_confirmed=True)
            node = self.open(node.root.name)
            self.assertEqual(call(node, 'activation.status')['stage'], 'active')
            for capability in (None, 'network', 'jobs'):
                self.assertFalse(recovery.held(node, capability=capability))
            self.assertTrue(activation.held(node, 'unknown'))
            for op in ('effect.approve', 'job.run_now', 'workforce.list', 'inbox.execute'):
                activation.guard(node, op, {})
            self.deny(node, 'collect.run', sources=['none'])
            self.deny(node, 'peer.sync', peer_id=node.device_id)
            for next_stage in ('active', 'network', 'provider'):
                with self.assertRaises(ValueError):
                    call(node, 'activation.preview', stage=next_stage)
            node.db.execute('DROP TABLE hm_authority')
            self.assertTrue(activation.managed(node))
            self.assertTrue(recovery.held(node, capability='jobs'))
            self.locked(node)
            self.deny(node, 'activation.advance', **args, owner_confirmed=True)
            self.deny(node, 'job.run_now')
            self.assertEqual(call(node, 'activation.status')['stage'], 'held')
            self.assertEqual(call(node, 'activation.stop')['stage'], 'stopped')

    def test_network_replica_resolves_exact_heads_and_limits_object_peer(self):
        a, b = self.a, self.b
        for op in ('peer.object.pull', 'peer.object.serve'):
            self.deny(a, op, peer_id=b.device_id)
        self.pair()
        for op in ('peer.object.pull', 'peer.object.serve'):
            activation.guard(b, op, {'peer_id': a.device_id})
            self.deny(b, op, peer_id=b.device_id)
            self.deny(b, op)
        for node, title in ((a, 'first'), (b, 'second')):
            node.put('p', 'task', 't', {'title': title}, expected=None, request_id=title)
        exchange(a, b)
        with self.assertRaises(ValueError):
            advance(b, 'converged')
        conflict, = call(b, 'peer.conflicts')['items']
        heads = [row['revision'] for row in conflict['heads']]
        args = dict(project_id='p', kind='task', id='t', request_id='resolve', data={'title': 'chosen'})
        self.deny(b, 'peer.resolve', **args, heads=heads, peer_id=b.device_id)
        with self.assertRaises(ValueError):
            call(b, 'peer.resolve', **args, heads=[heads[0], '0' * 64])
        call(b, 'peer.resolve', **args, heads=heads)
        exchange(a, b)
        advance(b, 'converged')
        self.assertEqual(a.get('p', 'task', 't')['data'], {'title': 'chosen'})

    def test_scoped_backup_without_restore_or_path_override(self):
        a = self.a
        self.deny(a, 'recovery.backup.create')
        advance(a, 'local')
        a.put('p', 'task', 'one', {'title': 'Protected'}, expected=None, request_id='first')
        self.deny(a, 'recovery.backup.create', object_paths={})
        self.deny(a, 'recovery.backup.create', destination_name='outside')
        self.deny(a, 'recovery.authority.release')
        self.deny(a, 'recovery.restore')
        key = 'disposable backup activation drill'
        saved = call(a, 'recovery.backup.create', destination=str(self.root / 'independent'), key=key)
        proof = call(a, 'recovery.backup.verify', backup_dir=saved['backup_dir'], key=key)
        self.assertEqual(proof['revision_count'], 1)
        self.assertEqual(call(a, 'recovery.backup.list')['backups'][0]['backup_id'], proof['backup_id'])
        self.assertTrue(recovery.held(a, capability='jobs'))
        self.assertTrue(recovery.held(a, capability='network'))

    def test_restart_stop_and_bad_state_never_reopen_authority(self):
        self.pair()
        a = self.open('primary')
        self.assertFalse(activation.held(a, 'network'))
        self.assertEqual(call(a, 'activation.stop'), {'stage': 'stopped'})
        reopened = self.open('primary')
        self.locked(reopened)
        self.assertEqual(call(reopened, 'activation.status')['stage'], 'stopped')
        with self.assertRaises(ValueError):
            advance(reopened, 'local')
        self.b.db.execute("UPDATE hm_activation SET state='{}'")
        self.locked(self.b)
        with self.assertRaises(ValueError):
            advance(self.b, 'pairing')
        self.assertEqual(call(self.b, 'activation.stop')['stage'], 'stopped')

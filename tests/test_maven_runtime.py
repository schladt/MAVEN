from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
import io
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from tools.maven import cli, service
from tools.maven.runtime import Runtime
from tools.maven.service import encode, listener, receive, request, serve
from tools.maven.store import Store


class OwnerTransition(unittest.TestCase):
    def test_staged_pairing_uses_owner_channel_and_requires_fresh_agreement(self):
        from tests.maven_keys import MemoryKeys
        from tests.test_maven_activation import candidate, exchange
        from tools.maven import recovery

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        keys = MemoryKeys()

        def factory(path):
            return Store(path, key_store=keys)

        def owner(node, op, **args):
            return node.dispatch(op, args, channel='owner')

        def advance(node, stage):
            args = dict(stage=stage)
            with self.assertRaises(ValueError):
                node.dispatch('activation.advance', args, channel='ui')
            self.assertEqual(owner(node, 'activation.advance', **args)['stage'], stage)

        a, b = [self.enterContext(closing(factory(root / name))) for name in ('primary', 'replica')]
        candidate(a, b, 'primary')
        candidate(b, a, 'replica')
        mac, gen = [Runtime(s.root, store_factory=factory) for s in (a, b)]
        advance(mac, 'local')
        advance(gen, 'pairing')
        for node, other in ((mac, gen), (gen, mac)):
            peer = owner(other, 'peer.identity')
            args = dict(identity=peer, fingerprint=peer['fingerprint'])
            review = owner(node, 'peer.preview', **args)
            owner(node, 'peer.admit', **args, preview=review['preview'])
        for node in (mac, gen):
            advance(node, 'network')
        with self.assertRaises(ValueError):
            owner(gen, 'view.snapshot')
        with self.assertRaises(ValueError):
            owner(mac, 'activation.preview', stage='active')
        exchange(a, b)
        advance(gen, 'converged')
        self.assertTrue(recovery.held(b, capability='jobs'))
        exchange(a, b)
        for node in (mac, gen):
            advance(node, 'active')
            self.assertEqual(owner(node, 'view.snapshot')['tasks'], [])
        self.assertFalse(recovery.held(b, capability='jobs'))
        owner(mac, 'activation.stop')
        self.assertTrue(recovery.held(a, capability='network'))


    def test_herdr_configuration_uses_enrolled_endpoints_from_local_operator_only(self):
        from contextlib import nullcontext
        from tests.maven_keys import MemoryKeys
        from tests.test_maven_peer_transport import _pair
        from tools.maven import peer_hc
        from tools.maven.service import _dispatch

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        keys = MemoryKeys()

        def factory(path):
            return Store(path, key_store=keys)

        a, b = [self.enterContext(closing(factory(root / name))) for name in ('host', 'passive')]
        _pair(a, b)
        runtime = Runtime(b.root, store_factory=factory)
        python = root / 'fixture/bin/python'
        python.parent.mkdir(parents=True)
        python.symlink_to(Path(sys.executable).resolve())
        self.enterContext(patch.object(sys, 'executable', str(python)))
        route = dict(peer_id=a.device_id, local_core='a' * 32, remote_core='b' * 32, receiver=True,
                     route='counterpart', remote_root=str(b.root), remote_python=str(python))
        self.enterContext(patch.object(peer_hc, 'channel', return_value=nullcontext()))
        message = dict(op='peer.herdr.configure', args=route, protocol=1)
        with self.assertRaises(ValueError):
            runtime.ui_call(message['op'], route)
        with self.assertRaises(ValueError):
            _dispatch(runtime, dict(message, args=dict(route, peer_id=str(uuid4()))))
        self.assertFalse(runtime.dispatch('peer.status', {})['peers'][0]['route']['enabled'])
        result = _dispatch(runtime, message)
        self.assertTrue(result['enabled'])
        self.assertEqual(result['peer_id'], a.device_id)


class LocalWork(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir='/tmp')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'peer'
        self.runtime = Runtime(self.root)
        self.pid = str(uuid4())
        self.q('project.save', id=self.pid, request_id='project', data={'title': 'Orchid'})

    def q(self, op, **args):
        args.setdefault('project_id', self.pid)
        return self.runtime.dispatch(op, args)

    def save(self, key, expected=None, **data):
        return self.q('task.save', id=key, request_id=str(uuid4()), data=data, expected=expected)['revision']

    def test_running_build_tracks_startup_not_current_link_or_marker_changes(self):
        prefix = self.root.parent
        release = prefix / 'releases' / 'first'
        module = release / 'venv/lib/tools/maven/runtime.py'
        module.parent.mkdir(parents=True)
        module.touch()
        current = prefix / 'current'
        current.symlink_to(release, target_is_directory=True)
        marker = release / 'fast-dev.json'

        def build(status):
            return status['build_id'], status['mode'], status['dirty']

        with patch.object(sys, 'prefix', str(current / 'venv')):
            self.assertEqual(build(Runtime(self.root).status()), ('source', 'source', False))
            with patch('tools.maven.runtime.__file__', str(module)):
                normal = Runtime(self.root)
                marker.write_text(json.dumps(dict(build_id='fast-dev-123', files=['tools/maven/runtime.py'])))
                fast = Runtime(self.root)
                marker.write_text('{')
                self.assertEqual(build(Runtime(self.root).status()), (None, 'fast-dev', True))
                other = prefix / 'releases/second/venv'
                other.mkdir(parents=True)
                current.unlink()
                current.symlink_to(other.parent, target_is_directory=True)
                self.assertEqual(build(Runtime(self.root).status()), ('source', 'source', False))
                self.assertEqual(build(normal.dispatch('system.status', {})), ('first', 'release', False))
                self.assertEqual(build(fast.dispatch('system.status', {})), ('fast-dev-123', 'fast-dev', True))
                self.assertEqual(build(fast.dispatch('view.snapshot', {})['health']), ('fast-dev-123', 'fast-dev', True))

    def test_folderless_restart_task_history_replay_and_lookup(self):
        args = dict(id='schedule', request_id='first', data={'title': 'Validate fountain'})
        rev = self.q('task.save', **args)['revision']
        for state in ('in_progress', 'blocked', 'cancelled', 'open', 'completed', 'open'):
            rev = self.save('schedule', rev, state=state)
        before = self.runtime.device
        self.runtime = Runtime(self.root)
        self.assertEqual(before, self.runtime.device)
        self.assertEqual(self.q('knowledge.search', query='fountain')['items'][0]['revision'], rev)
        self.assertTrue(self.q('task.save', **args)['replayed'])
        self.assertEqual(self.q('operation.lookup', request_id='first')['status'], 'saved_here')
        with self.assertRaisesRegex(ValueError, 'already used'):
            self.q('task.save', **dict(args, data={'title': 'Other'}))
        self.assertEqual([r['data']['state'] for r in self.q('task.history', id='schedule')['items']],
                         ['open', 'in_progress', 'blocked', 'cancelled', 'open', 'completed', 'open'])
        self.assertEqual(self.q('changes.read', sequence=0)['items'][-1]['id'], 'schedule')

    def test_task_times_survive_replay_move_and_undo_with_untimed_history(self):
        args = dict(id='dated', request_id='created', data={'title': 'Initial'})
        first = self.q('task.save', **args)
        second = self.save('dated', first['revision'], title='Changed')
        self.assertTrue(self.q('task.save', **args)['replayed'])
        history = self.q('task.history', id='dated')['items']
        created = history[0]['created_at']
        self.assertTrue(created)
        self.assertEqual(created, history[0]['updated_at'])
        self.assertEqual(created, history[1]['created_at'])
        self.assertEqual(self.q('task.list')['items'][0]['updated_at'], history[1]['updated_at'])
        self.assertEqual(self.q('view.snapshot')['tasks'][0]['created_at'], created)
        undo = dict(project_id=self.pid, kind='task', id='dated', before=first['revision'], after=second)
        preview = self.q('activity.undo', **undo)
        self.assertEqual(preview['restore'], ['title'])
        self.runtime.dispatch('activity.undo', dict(undo, preview=preview['preview'], request_id='undo'), channel='owner')
        current = self.q('task.get', id='dated')['record']
        self.assertEqual(current['created_at'], created)
        self.assertEqual(current['data']['title'], 'Initial')
        target = str(uuid4())
        self.runtime.dispatch('project.save', dict(id=target, project_id=target, request_id='destination',
                                                  data={'title': 'Destination'}))
        self.runtime.dispatch('task.move', dict(project_id=self.pid, id='dated', destination=target,
                              expected=current['revision'], request_id='move'), channel='owner')
        self.assertEqual(self.q('task.get', project_id=target, id='dated')['record']['created_at'], created)
        changes = self.q('changes.read', sequence=0)['items']
        self.assertEqual([c['updated_at'] for c in changes if c['id'] == 'dated'][:2],
                         [created, history[1]['updated_at']])

    def test_legacy_source_dates_are_not_current_edits(self):
        written = '2020-01-05T12:00:00.987654Z'
        rev = self.save('prior', title='Imported', added_on='2020-01-02', legacy_provenance={'written_at': written},
                        legacy_history=[{'written_at':'2020-01-03T11:00:00Z'}])
        self.save('other', title='Only import known', added_on='2020-03-02',
                  added_on_basis='Import date; original creation date unknown.')
        self.save('prior', rev, state='completed')
        for op, key in [('view.snapshot', 'tasks'), ('task.list', 'items'), ('agent.tasks', 'items')]:
            rows = {r['id']: r for r in self.q(op)[key]}
            self.assertEqual(rows['other']['imported_on'], '2020-03-02')
            self.assertNotIn('added_on', rows['other'])
            self.assertEqual(rows['prior']['added_on'], '2020-01-02')
            self.assertEqual(rows['prior']['legacy_written_at'], written)
            self.assertEqual(rows['prior']['legacy_first_write'], '2020-01-03T11:00:00Z')
            self.assertNotIn('legacy_provenance', rows['prior']['data'])
            self.assertIsNotNone(rows['prior']['updated_at'])
            self.assertNotEqual(rows['prior']['updated_at'], written)
        first, last = self.q('task.history', id='prior')['items']
        self.assertIsNone(first['updated_at'])
        self.assertEqual(self.q('task.get', id='prior')['record']['updated_at'], last['updated_at'])

    def test_knowledge_original_write_is_not_a_later_edit(self):
        written = '2019-05-06T17:05:04.009912Z'
        rev = self.q('knowledge.save', id='k', request_id='source', data=dict(title='Archive', body='archived',
                     legacy_provenance=dict(written_at=written)))['revision']
        self.q('knowledge.save', id='k', expected=rev, request_id='native', data=dict(body='revised'))
        for row in (self.q('knowledge.list')['items'][0], self.q('knowledge.search',query='revised',kind='knowledge')['items'][0],
                    self.q('knowledge.get',id='k')['record']):
            self.assertEqual(row['legacy_written_at'],written)
            self.assertTrue(row['updated_at'])
            self.assertNotEqual(row['updated_at'],written)
        first, last = self.q('knowledge.history', id='k')['items']
        self.assertIsNone(first['updated_at'])
        self.assertEqual(last['updated_at'], row['updated_at'])
        changes = [r for r in self.q('changes.read',sequence=0)['items'] if r['id']=='k']
        self.assertEqual(changes[0]['legacy_written_at'], written)
        self.assertNotIn('legacy_written_at', changes[1])

    def test_landing_view_excludes_import_history_without_losing_it_on_edit(self):
        history = [{'body': 'imported evidence' * 100}]
        rev = self.save('legacy', title='Check correspondence', legacy_history=history)
        for op, key in [('view.snapshot', 'tasks'), ('task.list', 'items'), ('agent.tasks', 'items')]:
            row, = self.q(op)[key]
            self.assertNotIn('legacy_history', row['data'])
            self.assertEqual((row['id'], row['revision']), ('legacy', rev))
        self.save('legacy', rev, state='completed')
        saved = self.q('task.get', id='legacy')['record']
        self.assertEqual(saved['data']['legacy_history'], history)
        self.assertEqual(saved['data']['state'], 'completed')

    def test_graph_and_derived_blockers(self):
        a = self.save('a', title='A')
        b = self.save('b', title='B', blocked_by=['a'], parent='a')
        for field in ('blocked_by', 'parent'):
            with self.assertRaisesRegex(ValueError, 'Circular'):
                self.save('a', a, **{field: ['b'] if field == 'blocked_by' else 'b'})
        a = self.save('a', a, state='cancelled')
        self.assertEqual(self.q('task.list')['counts'], {'blocked': 1, 'cancelled': 1})
        with self.assertRaisesRegex(ValueError, 'prerequisites'):
            self.save('b', b, state='completed')
        self.save('a', a, state='completed')
        self.assertEqual(self.q('task.list')['counts'], {'open': 1, 'completed': 1})
        self.save('b', b, state='blocked', blocker='Vendor')
        self.assertEqual(self.q('task.list')['counts']['blocked'], 1)

    def test_moved_prerequisite_updates_progress_and_completion_without_rewriting_dependents(self):
        new = str(uuid4())
        self.q('project.save', project_id=new, id=new, request_id='destination', data={'title': 'Other'})
        parent = self.save('a', title='Original')
        child = self.save('b', title='Dependent', blocked_by=['a'], parent='a')
        dest = self.runtime.dispatch('task.move', dict(project_id=self.pid, id='a', expected=parent,
                                                       destination=new, request_id='move'), channel='owner')
        view = self.q('task.list', project_id=new)['items'][0]
        self.assertEqual(view['unlocks'], [(self.pid, 'b')])
        self.assertEqual(view['progress']['total'], 1)
        with self.assertRaisesRegex(ValueError, 'prerequisites'):
            self.save('b', child, state='completed')
        self.q('task.save', project_id=new, id='a', data={'state': 'completed'},
               expected=dest['revision'], request_id='done')
        self.save('b', child, state='completed')
        self.assertEqual(self.q('task.list', project_id=new)['items'][0]['progress']['completed'], 1)

    def test_folderless_project_later_bound_on_second_device_converges(self):
        from tests.maven_keys import MemoryKeys
        from tests.test_maven_peer_transport import _pair
        from tests.test_maven_sync import send
        other = Runtime(self.root.parent / 'other')
        project = self.root.parent / 'forest'
        project.mkdir()
        with closing(Store(self.root, key_store=MemoryKeys())) as first, closing(
                Store(other.root, key_store=MemoryKeys())) as second:
            _pair(first, second)
            send(first, second)
            args = dict(project_id=self.pid, id='secondary', request_id='attach',
                        data={'device_id': other.device, 'path': str(project.resolve())})
            preview = other.dispatch('workspace.preview', args)['preview']
            other.dispatch('workspace.save', dict(args, preview=preview), channel='owner')
            send(second, first)
            self.assertEqual(first.list(kind='project'), second.list(kind='project'))
            self.assertEqual(first.list(kind='workspace'), second.list(kind='workspace'))
            self.assertEqual(self.q('workspace.get', id='secondary')['record']['data']['device_id'], other.device)

    def test_guarded_undo_retains_later_work(self):
        a = self.save('a', title='Original', priority=2)
        b = self.save('a', a, title='Changed', priority=1)
        args = dict(project_id=self.pid, kind='task', id='a', before=a, after=b, request_id='undo')
        token = self.q('activity.undo', **args)['preview']
        self.save('a', b, priority=4, note='retain')
        with self.assertRaises(ValueError):
            self.runtime.dispatch('activity.undo', dict(args, preview=token), channel='owner')
        preview = self.q('activity.undo', **args)
        self.assertEqual(preview['held'], ['priority'])
        restored = self.runtime.dispatch('activity.undo', dict(args, preview=preview['preview']), channel='owner')
        data = restored['record']['data']
        self.assertEqual((data['title'], data['priority'], data['note']), ('Original', 4, 'retain'))

    def test_model_exclusion_does_not_hide_owner_data(self):
        self.save('a', title='Fern')
        self.save('b', title='Fern private')
        with closing(Store(self.root)) as store:
            store.restrict('record', {'project_id': self.pid, 'kind': 'task', 'id': 'b'}, destinations=['model'])
        self.assertEqual([r['id'] for r in self.q('agent.search', query='fern')['items']], ['a'])
        self.assertEqual(len(self.q('knowledge.search', query='fern')['items']), 2)
        for op in ('peer.erase', 'effect.approve', 'secret.get', 'discussion.accept'):
            with self.assertRaises(ValueError):
                self.runtime.ui_call(op, {'owner': True})

    def test_six_workers_takeover_reuse_and_stale_result(self):
        self.save('task', title='Validate six parts')

        def send(op, **args):
            return self.runtime.dispatch('workforce.' + op, dict(project_id=self.pid, request_id=str(uuid4()), **args),
                                         channel='owner')

        def assign(n, pin=None, turn=0):
            pin = pin or dict(machine='local', terminal=f't{n}', terminal_created_at=1,
                              launch_id=str(uuid4()), session_id=str(uuid4()))
            return send('assign', pin=pin, turn=turn, task_id='task', assignment_id=str(uuid4()), model='selected',
                        harness='omp' if n % 2 else 'agy', scope=f'part-{n}', brief=f'Check part {n}')

        records = [assign(n) for n in range(6)]
        with self.assertRaisesRegex(ValueError, 'worker_limit'):
            assign(7)
        first = records[0]
        pin = first['data']['pin']
        ref = dict(assignment_id=first['id'], expected=first['revision'], pin=pin, turn=1)
        handback = dict(status='delivered', summary='6 cases', brief_digest=first['data']['brief_digest'])
        with self.assertRaisesRegex(ValueError, 'terminal'):
            send('observe', **dict(ref, pin=dict(pin, terminal_created_at=2)), **handback)
        ref['expected'] = send('takeover', **ref)['revision']
        with self.assertRaisesRegex(ValueError, 'takeover'):
            send('observe', **ref, **handback)
        ref['expected'] = send('release', **ref)['revision']
        ref['turn'] = 2
        ref['expected'] = send('observe', **ref, **handback, cost_micros=17)['revision']
        send('accept', **ref, verification='Compared all six results')
        self.runtime = Runtime(self.root)
        reused = assign(7, pin, 2)
        ref.update(assignment_id=reused['id'], expected=reused['revision'])
        for turn, digest in ((2, reused['data']['brief_digest']), (3, handback['brief_digest'])):
            with self.assertRaisesRegex(ValueError, 'post-brief'):
                send('observe', **dict(ref, turn=turn), **dict(handback, brief_digest=digest))
        cap = self.q('workforce.list')['capacity']
        self.assertEqual((cap['active'], cap['known_cost_micros']), (6, 17))

    def test_untrusted_authority_and_private_input(self):
        from tools.maven.service import _dispatch
        for op, field in [('recovery.restore', 'key'), ('secret.native.set', 'value_b64'),
                          ('secret.1password.register', 'service_account_token'),
                          ('secret.access.set', 'value')]:
            args = {field: 'synthetic'}
            with self.assertRaisesRegex(ValueError, 'Omit secret'):
                _dispatch(self.runtime, dict(protocol=1, op=op, args=args))
            with patch('socket.socket', side_effect=AssertionError('opened wire for private input')):
                with self.assertRaisesRegex(ValueError, 'Omit secret'):
                    request(self.root, op, args)
        for op, args in [('effect.approve', {'actor_channel': 'owner_direct'}), ('job.schedule_tick', {'now': '2030'}),
                         ('effect.record_outcome', {}), ('inbox.execute', {'outcomes': {}}),
                         ('peer.admit', {'approved': True}), ('discussion.start', {'owner_approved': True})]:
            with self.assertRaises(ValueError):
                self.runtime.dispatch(op, args, channel='owner')
        self.assertEqual(self.q('machine.status')['device_id'], self.runtime.device)

    def test_local_secret_never_sent_to_service_or_echoed_on_failure(self):
        from tools.maven import cli
        value = 'disposable-sensitive-input'
        op = 'secret.os_store.put_local'
        with patch.object(cli, 'request', return_value=self.runtime.status()) as wire, \
                patch.object(cli.getpass, 'getpass', return_value=value):
            result = cli._call(self.root, op, {'key': 'example'}, None)
            self.assertTrue(result['stored'])
            self.assertNotIn(value, json.dumps(result))
            wire.assert_called_once_with(self.root, 'system.status', {}, instance=None)
            with patch.object(Runtime, 'dispatch', side_effect=ValueError(value)):
                with self.assertRaisesRegex(ValueError, 'Private operation failed') as error:
                    cli._call(self.root, op, {'key': 'example'}, None)
            self.assertNotIn(value, str(error.exception))
            self.assertNotIn(value, str(wire.call_args_list))

    def test_local_effect_decision_keeps_scope_and_rejects_stale_preview(self):
        from tools.maven.service import _dispatch
        proposed = self.q('effect.propose', operation_id='op1', action_type='mail.move', target='message',
                          payload={'folder': 'Review'}, target_versions={'version': 'a'},
                          assigned_peer=self.runtime.device,
                          recovery_generation=self.q('effect.generation.get')['generation'])
        args = dict(project_id=self.pid, operation_id='op1', approval_id='decision', preview_digest='stale')
        message = dict(protocol=1, op='effect.approve', args=args)
        with self.assertRaisesRegex(ValueError, 'preview_digest'):
            _dispatch(self.runtime, message)
        args['preview_digest'] = proposed['preview_digest']
        with self.assertRaises(ValueError):
            self.runtime.ui_call('effect.approve', args)
        self.assertEqual(self.q('effect.get', operation_id='op1')['status'], 'proposed')
        self.assertEqual(_dispatch(self.runtime, message)['approval']['actor_channel'], 'owner_direct')
        with self.assertRaisesRegex(ValueError, 'dedicated'):
            self.runtime.dispatch('effect.resolve_uncertain', {'operation_id': 'op1',
                                  'verified_outcome': 'confirmed_applied'}, channel='owner')

    def test_binding_replacement_and_signoff(self):
        project = self.root.parent / 'bound'
        project.mkdir()
        args = dict(project_id=self.pid, id='work', request_id='bind',
                    data={'device_id': self.runtime.device, 'path': str(project.resolve())})
        preview = self.q('workspace.preview', **args)['preview']
        project.rename(project.with_name('old'))
        project.mkdir()
        with self.assertRaisesRegex(ValueError, 'directory changed'):
            self.runtime.dispatch('workspace.save', dict(args, preview=preview), channel='owner')
        args = dict(project_id=self.pid, id='sign', request_id='create', data={'title': 'Review', 'requires_signoff': True})
        rev = self.runtime.dispatch('task.save', args, channel='owner')['revision']
        with self.assertRaisesRegex(ValueError, 'sign-off'):
            self.save('sign', rev, state='completed')
        self.assertEqual(self.q('task.get', id='sign')['record']['revision'], rev)

    def test_rehearsal_cannot_activate_on_restart(self):
        root = self.root.parent / 'candidate'
        with closing(Store(root)) as store:
            store.db.execute('CREATE TABLE maven_rehearsal(created_at TEXT)')
        reopened = Runtime(root)
        for op in ('job.schedule_tick', 'peer.tick', 'effect.propose'):
            with self.subTest(op=op), self.assertRaisesRegex(ValueError, 'hold'):
                reopened.dispatch(op, {}, channel='owner')
        self.assertEqual(self.q('project.get', id=self.pid)['record']['data']['title'], 'Orchid')

    def test_collection_waits_through_multiple_waves_and_recovery_only(self):
        selection = {'sources': [f'slack:{i}' for i in range(9)], 'calendars': ['one', 'two', 'three']}
        report = {'items': [{'source': s, 'status': 'complete'} for s in selection['sources']],
                  'calendars': [{'source': c, 'status': 'complete'} for c in selection['calendars']]}
        instance = self.runtime.instance
        # Hold the real reply across three ordinary RPC deadlines without a long sleep.
        with patch.object(service, '_RPC_TIMEOUT', .05), listener(self.root) as server, ThreadPoolExecutor(2) as pool:
            waiting = pool.submit(cli._call, self.root, 'collect.run', selection, instance)
            with server.accept()[0] as client:
                self.assertEqual(receive(client), dict(op='collect.run', protocol=1, args=selection, instance=instance))
                for op in ('system.status', 'collect.status', 'collect.progress'):
                    ordinary = pool.submit(request, self.root, op, {})
                    with server.accept()[0] as other:
                        self.assertEqual(receive(other)['op'], op)
                        with self.assertRaises(TimeoutError):
                            ordinary.result(timeout=2)
                        self.assertTrue(ordinary.done())
                    self.assertFalse(waiting.done())
                client.sendall(encode(dict(protocol=1, instance=instance, result=report)))
            self.assertEqual(waiting.result(timeout=2), report)

    def test_collection_disconnect_after_submission_is_unknown_and_not_replayed(self):
        selection = {'sources': ['slack:work']}
        instance = self.runtime.instance

        def command():
            output = io.StringIO()
            with patch.object(cli, '_body', return_value=selection), redirect_stdout(output):
                code = cli.main(['--root', str(self.root), 'call', 'collect.run', '--instance', instance])
            return code, json.loads(output.getvalue())

        self.assertEqual(command()[1]['status'], 'unavailable')
        with ThreadPoolExecutor(1) as pool, listener(self.root) as server:
            with patch.object(service, 'receive', side_effect=KeyboardInterrupt):
                interrupted = pool.submit(command)
                with server.accept()[0] as client:
                    self.assertEqual(receive(client)['op'], 'collect.run')
                self.assertEqual(interrupted.result(timeout=2)[1]['status'], 'outcome_unknown')
            for reply in (b'', encode({'protocol': 1, 'instance': instance, 'result': {}})[:-1],
                          encode({'protocol': 1, 'instance': 'another', 'result': {}}),
                          encode({'protocol': 1, 'instance': instance})):
                with self.subTest(size=len(reply)):
                    outcome = pool.submit(command)
                    with server.accept()[0] as client:
                        self.assertEqual(receive(client)['args'], selection)
                        client.sendall(reply)
                    code, result = outcome.result(timeout=2)
                    self.assertEqual((code, result['status']), (2, 'outcome_unknown'))
                    self.assertIn('collect.status', result['next_action'])
                    self.assertNotIn('slack:work', result['next_action'])
            outcome = pool.submit(command)
            with server.accept()[0] as client:
                self.assertEqual(receive(client)['op'], 'collect.run')
                client.sendall(encode(dict(protocol=1, instance=instance, error='Account disabled.')))
            self.assertEqual(outcome.result(timeout=2), (2, {'status': 'unavailable', 'next_action': 'Account disabled.'}))
            limited = pool.submit(request, self.root, 'collect.run', selection, timeout=.05)
            with server.accept()[0] as client:
                self.assertEqual(receive(client)['op'], 'collect.run')
                with self.assertRaises(service.OutcomeUnknown):
                    limited.result(timeout=2)
            server.setblocking(False)
            with self.assertRaises(BlockingIOError):
                server.accept()

    def test_long_mail_apply_outlasts_the_deadline_and_a_lost_reply_is_unknown(self):
        args = {'effect_ids': ['eff-1', 'eff-2']}

        def command():
            output = io.StringIO()
            with patch.object(cli, '_body', return_value=args), redirect_stdout(output):
                code = cli.main(['--root', str(self.root), 'call', 'mail_adapter.apply'])
            return code, json.loads(output.getvalue())

        with patch.object(service, '_RPC_TIMEOUT', .05), listener(self.root) as server, ThreadPoolExecutor(1) as pool:
            waiting = pool.submit(command)
            with server.accept()[0] as client:
                self.assertEqual(receive(client)['args'], args)
                with self.assertRaises(TimeoutError):
                    waiting.result(timeout=.3)
                client.sendall(encode(dict(protocol=1, instance='x', result={'ok': True})))
            self.assertEqual(waiting.result(timeout=2), (0, {'ok': True}))
            lost = pool.submit(command)
            with server.accept()[0] as client:
                receive(client)
            code, result = lost.result(timeout=2)
            self.assertEqual((code, result['status']), (2, 'outcome_unknown'))
            self.assertIn('mail_adapter.verify', result['next_action'])
            self.assertNotIn('eff-1', result['next_action'])
            server.setblocking(False)
            with self.assertRaises(BlockingIOError):
                server.accept()

    def test_service_singleton_negotiation_and_lost_ack(self):
        started = threading.Event()
        runtime = self.runtime
        thread = threading.Thread(target=serve, args=(runtime,), kwargs={'ready': lambda _: started.set()})
        thread.start()
        try:
            self.assertTrue(started.wait(5))
            with self.assertRaisesRegex(ValueError, 'already served'):
                with listener(self.root):
                    self.fail('second server opened')
            self.assertEqual(request(self.root, 'system.status', {})['instance'], runtime.instance)
            args = dict(project_id=self.pid, id='a', request_id='disconnected', data={'title': 'A'})
            with socket.socket(socket.AF_UNIX) as client:
                client.connect(str(self.root / 'h.sock'))
                client.sendall(encode(dict(op='task.save', protocol=1, args=args)))
            change = request(self.root, 'changes.read', {'sequence': 1, 'wait': 2})
            self.assertEqual(change['items'][0]['id'], 'a')
            self.assertTrue(request(self.root, 'task.save', args)['replayed'])
            with self.assertRaises(ValueError):
                request(self.root, 'task.save', dict(args, id='b', request_id='blocked'), instance='stale')
            self.assertEqual(request(self.root, 'task.list', {})['counts'], {'open': 1})
            with socket.socket(socket.AF_UNIX) as client:
                client.connect(str(self.root / 'h.sock'))
                client.sendall(encode(dict(op='task.save', protocol=0, args={})))
                self.assertIn('error', receive(client))
        finally:
            runtime.stop.set()
            thread.join(timeout=5)
        self.assertFalse((self.root / 'h.sock').exists())

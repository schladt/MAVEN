from contextlib import closing
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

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
            review = owner(node, 'activation.preview', stage=stage)
            args = dict(stage=stage, preview=review['preview'])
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


    def test_herdr_configuration_reviews_live_endpoints_without_granting_wire_authority(self):
        import sys
        from unittest.mock import patch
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
        route = dict(peer_id=a.device_id, local_core='a' * 32, remote_core='b' * 32, receiver=True,
                     route='counterpart', remote_root=str(b.root), remote_python=sys.executable)
        self.enterContext(patch.object(peer_hc, 'channel', return_value=nullcontext()))
        args = dict(route, preview=runtime.dispatch('peer.herdr.preview', route)['preview'])
        message = dict(op='peer.herdr.configure', args=args, protocol=1, review=True)
        reviewed = []
        def approve(op, args, preview):
            reviewed.append(preview['review'])
            return True
        with self.assertRaises(ValueError):
            _dispatch(runtime, dict(message, review=False), approve)
        with self.assertRaises(ValueError):
            _dispatch(runtime, dict(message, args=dict(args, remote_core='c' * 32)), approve)
        self.assertFalse(reviewed)
        self.assertFalse(runtime.dispatch('peer.status', {})['peers'][0]['route']['enabled'])
        result = _dispatch(runtime, message, approve)
        self.assertTrue(result['enabled'])
        self.assertEqual(reviewed[0]['remote_core'], route['remote_core'])
        self.assertEqual(reviewed[0]['peer_id'], a.device_id)
        self.assertEqual(reviewed[0]['device_id'], b.device_id)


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
        for op in ('peer.erase', 'effect.approve', 'secret.get', 'ui.discuss.receipt'):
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

    def test_untrusted_authority_and_console_input(self):
        from tools.maven.service import _dispatch
        reviewed = []
        def review(op, args, preview):
            reviewed.append(op)
            return True

        for op, field in [('recovery.restore', 'key'), ('secret.native.set', 'value_b64'),
                          ('secret.1password.set_service_token', 'value')]:
            with self.assertRaisesRegex(ValueError, 'Omit secret'):
                _dispatch(self.runtime, dict(protocol=1, review=True, op=op, args={field: 'synthetic'}), review)
        self.assertEqual(reviewed, [])
        for op, args in [('effect.approve', {'actor_channel': 'owner_direct'}), ('job.schedule_tick', {'now': '2030'}),
                         ('effect.record_outcome', {}), ('inbox.execute', {'outcomes': {}}),
                         ('peer.admit', {'approved': True}), ('ui.discuss.receipt', {})]:
            with self.assertRaises(ValueError):
                self.runtime.dispatch(op, args, channel='owner')
        self.assertEqual(self.q('machine.status')['device_id'], self.runtime.device)

    def test_approval_console_sees_current_target_no_wire_presence(self):
        from tools.maven.service import _dispatch
        proposed = self.q('effect.propose', operation_id='op1', action_type='mail.move', target='message',
                          payload={'folder': 'Review'}, target_versions={'version': 'a'},
                          requires_owner_presence=True, assigned_peer=self.runtime.device,
                          recovery_generation=self.q('effect.generation.get')['generation'])
        args = dict(project_id=self.pid, operation_id='op1', approval_id='reviewed', preview_digest='stale')
        request_data = dict(protocol=1, op='effect.approve', args=args, review=True, verified_presence=True)
        seen = []
        def confirm(op, args, preview):
            seen.append((preview['target'], preview['payload']))
            return True
        with self.assertRaisesRegex(ValueError, 'Stale approval'):
            _dispatch(self.runtime, request_data, confirm)
        self.assertEqual(seen, [])
        args['preview_digest'] = proposed['preview_digest']
        with self.assertRaisesRegex(ValueError, 'presence'):
            _dispatch(self.runtime, request_data, confirm)
        self.assertEqual(seen, [('message', {'folder': 'Review'})])
        self.assertEqual(self.q('effect.get', operation_id='op1')['status'], 'proposed')
        accepted = _dispatch(self.runtime, request_data, lambda op, args, preview: 'owner_os_presence')
        self.assertTrue(accepted['approval']['presence_verified'])
        with self.assertRaisesRegex(ValueError, 'dedicated'):
            self.runtime.dispatch('effect.resolve_uncertain', {'operation_id': 'op1',
                                  'verified_outcome': 'confirmed_applied'}, channel='owner')

    def test_console_uses_resolved_project_for_default_grant(self):
        from tools.maven.service import _dispatch
        self.runtime.dispatch('effect.grant.create', {
            'grant_id': 'one', 'action_types': ['mail.move'], 'targets': ['m1'], 'max_uses': 1,
            'expires_at': '2099-01-01T00:00:00Z',
        }, channel='owner')
        effect = self.runtime.dispatch('effect.propose', {
            'operation_id': 'default', 'action_type': 'mail.move', 'target': 'm1',
            'payload': {'folder': 'Review'}, 'grant_id': 'one', 'assigned_peer': self.runtime.device,
            'recovery_generation': 1,
        }, channel='owner')
        seen = []
        with self.assertRaisesRegex(ValueError, 'declined'):
            _dispatch(self.runtime, {'op': 'effect.approve', 'protocol': 1, 'review': True,
                      'args': {'operation_id': 'default', 'preview_digest': effect['preview_digest']}},
                      lambda op, args, preview: seen.append(preview['grant']['grant_id']))
        self.assertEqual(seen, ['one'])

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

    def test_rehearsal_cannot_claim_a_live_profile_or_activate_on_restart(self):
        manifest = {'rehearsal_id': 'probe', 'expected_scopes': ['portfolio'], 'sources': [
            {'source_id': 'isolated', 'source_type': 'portfolio', 'schema_version': '1',
             'export_boundary': 'synthetic', 'records': [], 'objects': [], 'controls': []}]}
        with self.assertRaisesRegex(ValueError, 'fresh'):
            self.runtime.dispatch('migration.manifest.create', manifest, channel='owner')
        root = self.root.parent / 'candidate'
        Runtime(root).dispatch('migration.manifest.create', manifest, channel='owner')
        reopened = Runtime(root)
        for op in ('job.schedule_tick', 'peer.tick', 'effect.propose'):
            with self.subTest(op=op), self.assertRaisesRegex(ValueError, 'hold'):
                reopened.dispatch(op, {}, channel='owner')
        self.assertEqual(self.q('project.get', id=self.pid)['record']['data']['title'], 'Orchid')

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
            for options in ({'instance': 'stale'}, {'review': True}):
                with self.assertRaises(ValueError):
                    request(self.root, 'task.save', dict(args, id='b', request_id='blocked'), **options)
            self.assertEqual(request(self.root, 'task.list', {})['counts'], {'open': 1})
            with socket.socket(socket.AF_UNIX) as client:
                client.connect(str(self.root / 'h.sock'))
                client.sendall(encode(dict(op='task.save', protocol=0, args={})))
                self.assertIn('error', receive(client))
        finally:
            runtime.stop.set()
            thread.join(timeout=5)
        self.assertFalse((self.root / 'h.sock').exists())

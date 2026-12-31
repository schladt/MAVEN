"""Real temporary bindings, seats, name claims and receipts; no live host or agent input."""
import argparse
import base64
from contextlib import nullcontext
import io
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import UUID

from tests.team_home_fixture import bind, task, register
from tools import address_cli, address_local, fleet_agy_leader, fleet_identity, fleet_presence, fleet_routes, team_case, team_launch
from tools.address_registry import enroll_machine, stored_slug


def uid(n):
    return str(UUID(int=n))


class RouteTests(TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = self.base / 'install'
        self.home.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, {'HOME': str(self.base), 'MAVEN_ROOT': str(self.home),
                                                 'HC_TERMINAL_ID': 't1', 'MAVEN_ROLE': 'leader'}, clear=True))
        self.proofs, self.rows = {}, {}
        for n, label in [(1, 'Source'), (2, 'Books')]:
            root = self.base / label
            root.mkdir(mode=0o700)
            binding = bind(self.home, root, uid(n), label)
            register(self.home, 'local', uid(n), uid(100 + n), root, binding, 't' + str(n), n + 10, n)
            self.terminal(n, root, uid(100 + n))
        stored_slug(self.home, uid(2), 'Books')
        for stable, nickname in [('local', 'src'), ('other', 'lab'), ('offline', 'off')]:
            enroll_machine(self.home, stable, nickname)
        address_local.save_routes(self.home, 'local', {'local': 'self', 'other': 'BOX', 'offline': 'AWAY'})
        self.remote = dict(project_id=uid(2), machine_id='other', session_id=uid(103), role='leader', profile='default',
                           label='Books', cwd='/work/books', instance=uid(203), start='before', terminal='t3',
                           created_ms=22, pid=33, binding='other-binding', generation=0)
        self.rows['BOX/t3'] = dict(address='BOX/t3', state='live', created_ms=22, pid=33,
                                   foreground=dict(pid=33, cwd='/work/books'), status={'state': 'idle'})
        self.machine, self.sent, self.probes = 'other', [], []
        self.on_send = None
        self.on_read = None
        self.screen = {}
        self.enterContext(patch.object(team_launch, '_core', lambda expected=None: nullcontext(self.rpc)))
        self.enterContext(patch.object(fleet_identity, 'observe', lambda pid, **kw: self.proofs.get(pid)))
        self.enterContext(patch.object(team_launch, '_process_start', return_value='start'))
        self.enterContext(patch.object(team_launch, '_caller_pid', return_value=True))
        self.enterContext(patch.object(fleet_presence, '_native_process', return_value='/fixture/omp'))
        self.agy_births = {}
        self.enterContext(patch.object(fleet_agy_leader, '_live', side_effect=self.agy_process))
        self.enterContext(patch.object(fleet_agy_leader, 'process_birth', side_effect=self.agy_births.get))
        self.enterContext(patch.object(fleet_agy_leader, '_caller_pid', return_value=True))
        self.enterContext(patch.object(fleet_agy_leader, '_hook_parent', return_value=True))
        self.parser = argparse.ArgumentParser()
        fleet_routes.register(self.parser.add_subparsers(dest='command'))

    def terminal(self, n, root, session, role='leader'):
        pid, address = n + 10, 't' + str(n)
        self.proofs[pid] = dict(pid=pid, instance=uid(200 + n), profile='default', session_id=session, role=role,
                                terminal=address, cwd=str(root), requests=[uid(50)], session_file=str(root / 'session'))
        self.rows[address] = dict(address=address, state='live', created_ms=n, cwd=str(root), pid=pid,
                                  foreground=dict(pid=pid, cwd=str(root)), status={'state': 'idle'})

    def agy_process(self, call, terminal):
        row = call('terminal.get', terminal=terminal)
        pid = row['foreground']['pid']
        birth = self.agy_births.get(pid)
        if not birth:
            raise ValueError('The fixture PID is no longer live')
        return dict(machine_id='local', cwd=row['cwd'], terminal=terminal, created_ms=row['created_ms'],
                    pid=pid, start='start', birth=birth, executable='/fixture/agy')

    def agy_hook(self, n, session):
        row = self.rows['t' + str(n)]
        pid = row['foreground']['pid']
        self.agy_births.setdefault(pid, f'birth-{pid}')
        transcript = (self.base / '.gemini/antigravity-cli/brain' / session /
                      '.system_generated/logs/transcript_full.jsonl')
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.touch(mode=0o600)
        with patch.dict(os.environ, HC_TERMINAL_ID=row['address']):
            fleet_agy_leader.observe(self.home, dict(hookEventName='SessionStart', conversationId=session, rootConversationId=session,
                                       transcriptPath=str(transcript), cwd=row['cwd'], workspacePaths=[row['cwd']]))
        return transcript

    def rpc(self, op, **params):
        if op == 'server.status':
            return {'core': {'id': 'local'}}
        if op == 'machine.list':
            return {'machines': [dict(name='BOX', id=self.machine, state='connected'),
                                 dict(name='AWAY', id='offline', state='needs_login')]}
        if op == 'machine.exec':
            self.probes.append(params['on'])
            body = dict(status='observed', machine_id='other', leaders=[self.remote], unverified=[])
            return dict(code=0, timed_out=False, truncated=False, stdout=base64.b64encode(json.dumps(body).encode()))
        if op == 'terminal.list':
            return {'terminals': list(self.rows.values())}
        if op == 'terminal.get':
            return self.rows[params['terminal']]
        if op == 'terminal.read':
            if self.on_read:
                self.on_read()
            return self.screen
        if op == 'terminal.send':
            self.sent.append(params)
            if self.on_send:
                raise self.on_send
            return {'turn': 4}
        self.fail(op)

    def cli(self, *argv, body='Inspect the totals.'):
        args = self.parser.parse_args(argv)
        with patch('sys.stdin', io.StringIO(body)):
            return args.run(args)

    def test_prefer_local_project_but_never_redirect_machine_or_stale_pin(self):
        found = self.cli('find', '--project', 'books')
        self.assertEqual(found['target']['session_id'], uid(102))
        self.assertEqual(found['unreachable'], ['offline'])
        self.assertEqual({r['machine_id'] for r in found['leaders']}, {'local', 'other'})
        self.assertEqual(self.cli('find', '--label', 'Books', '--machine', 'lab')['target']['session_id'], uid(103))
        self.assertEqual(self.cli('find', '--project', uid(2), '--machine', 'off')['status'], 'unavailable')
        self.assertEqual(self.cli('find', '--project', uid(2), '--session', uid(404))['status'], 'unavailable')
        self.rows['t2']['created_ms'] += 1
        result = self.cli('send', '--project', uid(2), '--pin', found['target']['pin'], '--request', uid(50))
        self.assertEqual(result['status'], 'unavailable')
        self.assertFalse(self.sent)

    def test_duplicate_unregistered_session_cannot_redirect_registered_seat(self):
        self.terminal(4, self.base / 'Books', uid(102))
        result = self.cli('send', '--project', uid(2), '--request', uid(50))
        self.assertEqual(result['status'], 'sent')
        self.assertEqual([call['terminal'] for call in self.sent], ['t2'])

    def test_unbound_socket_or_replaced_seat_is_not_a_verified_leader(self):
        self.proofs[12]['terminal'] = 't9'
        result = self.cli('list', '--machine', 'local', '--project', uid(2))
        self.assertEqual(result['leaders'], [])
        self.assertEqual(result['unverified'], ['local'])
        self.proofs[12]['terminal'] = 't2'
        address_local.handover(self.home, 'local', uid(2), uid(102), uid(105))
        self.assertEqual(self.cli('list', '--machine', 'local', '--project', uid(2))['leaders'], [])
        address_local.handover(self.home, 'local', uid(2), uid(105), uid(102))
        with sqlite3.connect(self.home / 'runtime/addressing.sqlite3') as db:
            db.row_factory = sqlite3.Row
            self.assertEqual(address_local.seat_generation(db, 'local', uid(2), uid(102)), 2)
        db.close()

    def test_caller_requires_invoking_pid_and_live_instance(self):
        with patch.dict(os.environ, MAVEN_FLEET_PID='11', MAVEN_FLEET_INSTANCE=uid(201)):
            self.assertEqual(fleet_routes.current_leader()['requests'], [uid(50)])
            os.environ['MAVEN_FLEET_INSTANCE'] = uid(403)
            with self.assertRaises(ValueError):
                fleet_routes.current_leader()
        with patch.object(team_launch, '_caller_pid', return_value=False), self.assertRaises(ValueError):
            fleet_routes.current_leader()

    def test_remapped_alias_neither_probed_nor_used_for_checkin(self):
        self.machine = 'unexpected'
        result = self.cli('find', '--project', uid(2), '--machine', 'other')
        self.assertEqual(result['unreachable'], ['other'])
        self.assertFalse(self.probes)
        with self.assertRaises(ValueError):
            fleet_routes.verified_route('local', 'other')

    def test_only_remote_verified_target_receives_ordinary_pinned_agent_prompt(self):
        del self.rows['t2']
        args = ('send', '--project', uid(2), '--request', uid(51))
        self.assertEqual(self.cli(*args)['status'], 'sent')
        self.assertTrue(self.cli(*args)['duplicate_request'])
        self.assertEqual(self.cli(*args, body='Changed request')['status'], 'conflict')
        self.assertEqual(len(self.sent), 1)
        sent = self.sent[0]
        self.assertEqual((sent['terminal'], sent['if'], sent.get('force', False)), ('BOX/t3', 'idle', False))
        self.assertTrue(sent['text'].startswith('[agent via Herdr: request=' + uid(51)))
        self.assertIn('not owner input', sent['text'])
        self.assertIn('machine=local terminal=t1', sent['text'])

    def test_completed_turn_is_deliverable_without_forcing_a_dialog(self):
        self.rows['BOX/t3']['status'] = {'state': 'done'}
        result = self.cli('send', '--project', uid(2), '--machine', 'other', '--request', uid(85))
        self.assertEqual(result['status'], 'sent')
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn('if', self.sent[0])
        self.assertFalse(self.sent[0].get('force'))
        self.rows['BOX/t3']['status']['kind'] = 'confirmation'
        self.assertEqual(self.cli('send', '--project', uid(2), '--machine', 'other', '--request', uid(86))['status'], 'blocked')
        self.assertEqual(len(self.sent), 1)

    def test_recycled_remote_terminal_and_refused_input_never_retarget(self):
        self.rows['BOX/t3']['created_ms'] += 1
        result = self.cli('send', '--project', uid(2), '--machine', 'other', '--request', uid(52))
        self.assertEqual(result['status'], 'blocked')
        self.rows['t2']['status'] = {'state': 'blocked'}
        self.assertEqual(self.cli('send', '--project', uid(2), '--request', uid(53))['status'], 'blocked')
        self.assertFalse(self.sent)

    def test_remote_alias_is_verified_on_target_not_on_observer(self):
        self.remote.update(cwd='/private/tmp/remote-project', foreground_cwd='/tmp/remote-project')
        self.rows['BOX/t3']['foreground']['cwd'] = '/tmp/remote-project'
        result = self.cli('send', '--project', uid(2), '--machine', 'other', '--request', uid(57))
        self.assertEqual(result['status'], 'sent')
        self.assertEqual(self.sent[0]['terminal'], 'BOX/t3')

    def test_foreground_project_change_before_delivery_never_sends(self):
        self.rows['BOX/t3']['foreground']['cwd'] = '/work/other'
        result = self.cli('send', '--project', uid(2), '--machine', 'other', '--request', uid(55))
        self.assertEqual(result['status'], 'blocked')
        self.assertFalse(self.sent)

    def test_new_seat_cannot_read_old_delivery_by_reusing_request(self):
        args = ('send', '--project', uid(2), '--machine', 'other', '--request', uid(56))
        self.assertEqual(self.cli(*args)['status'], 'sent')
        address_local.handover(self.home, 'local', uid(1), uid(101), uid(104))
        address_local.handover(self.home, 'local', uid(1), uid(104), uid(101))
        self.assertEqual(self.cli(*args)['status'], 'blocked')
        self.assertEqual(len(self.sent), 1)

    def test_no_replay_after_timeout_or_refusal(self):
        for n, exc, status in [(1, TimeoutError(), 'unknown'), (2, team_launch.CoreError('blocked'), 'blocked')]:
            self.on_send = exc
            args = ('send', '--project', uid(2), '--machine', 'local', '--request', uid(60 + n))
            self.assertEqual(self.cli(*args)['status'], status)
            self.assertEqual(self.cli(*args)['status'], status)
            self.assertEqual(len(self.sent), n)

    def test_no_control_sequences_or_slash_commands(self):
        for body in ('/exit', '  /clear ', 'Hello\n/exit', 'insert\x1b[A'):
            self.assertEqual(self.cli('send', '--project', uid(2), '--request', uid(61), body=body)['status'], 'blocked')
        self.assertFalse(self.sent)

    def test_leader_messages_use_exact_canonical_address(self):
        self.assertEqual(self.cli('find', '--to', 'books-src-leader')['target']['terminal'], 't2')
        self.assertEqual(self.cli('find', '--to', 'books-lab-leader')['target']['terminal'], 't3')
        self.assertEqual(self.cli('find', '--to', 'books-lab-leader', '--machine', 'src')['status'], 'blocked')
        args = ('send', '--to', 'books-src-leader', '--request', uid(70))
        self.assertEqual(self.cli(*args)['status'], 'sent')
        self.assertEqual(self.cli(*args)['status'], 'sent')
        self.assertEqual([sent['terminal'] for sent in self.sent], ['t2'])
        receipt = self.home / 'runtime/fleet-messages' / (uid(70) + '.json')
        self.assertNotIn('Inspect the totals.', receipt.read_text())
        self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)

    def leave_books_unregistered(self):
        with address_local._transaction(self.home) as db:
            db.execute('DELETE FROM leaders WHERE project=?', (uid(2),))
            db.execute('DELETE FROM leader_proofs WHERE project=?', (uid(2),))

    def register_address(self, op, n, session, *extra):
        row = self.rows['t' + str(n)]
        with patch.dict(os.environ, HC_TERMINAL_ID=row['address']), patch('sys.stdout', new_callable=io.StringIO) as out, \
                patch('sys.stderr', new_callable=io.StringIO) as err, \
                patch('tools.team_placement.name_leader', return_value=True):
            code = address_cli.main([op, '--cwd', row['cwd'], '--project', uid(min(n, 2)),
                                     '--machine', 'local', '--session', session, *extra])
            return code, json.loads(err.getvalue() if code else out.getvalue())

    def test_registered_native_leaders_need_no_extension(self):
        self.leave_books_unregistered()
        extension = self.proofs.pop(11)
        del self.proofs[12]
        with patch.object(fleet_presence, '_native_process', side_effect=lambda pid: '/fixture/omp' if pid == 11 else '/fixture/agy'):
            self.assertEqual(self.register_address('register-leader', 1, uid(101))[0], 0)
            self.assertEqual(self.register_address('register-leader', 2, uid(102))[0], 2)
            transcript = self.agy_hook(2, uid(102))
            self.assertEqual(self.register_address('register-leader', 2, uid(105))[0], 2)
            code, leader = self.register_address('register-leader', 2, uid(102))
            self.assertEqual((code, leader['name'], leader['pane_named']), (0, 'books-src-leader', True))
            original = fleet_routes.current_leader()
            self.assertEqual((original['requests'], original['choices'], original['can_exit']), ([], [], False))
            self.proofs[11] = extension
            with patch.dict(os.environ, MAVEN_FLEET_PID='11', MAVEN_FLEET_INSTANCE=extension['instance']):
                authenticated = fleet_routes.current_leader()
                self.assertEqual((authenticated['instance'], authenticated['requests']), (original['instance'], [uid(50)]))
            del self.proofs[11]
            self.assertEqual(self.cli('send', '--to', 'books-src-leader', '--request', uid(75))['status'], 'sent')
            found = self.cli('find', '--to', 'books-src-leader')
            self.assertEqual(found['target']['session_id'], uid(102))
            self.assertNotIn(str(transcript), json.dumps(found))
            self.rows['t2']['created_ms'] += 1
            self.assertEqual(self.cli('find', '--to', 'books-src-leader')['status'], 'unavailable')
            self.assertEqual(self.register_address('register-leader', 2, uid(102))[0], 2)
            self.assertEqual(fleet_routes.current_leader()['instance'], original['instance'])

    def test_original_verified_omp_session_recovers_after_process_restart_only(self):
        with patch.object(fleet_presence, '_native_process', return_value='/fixture/omp'):
            self.assertEqual(self.register_address('register-leader', 1, uid(101))[0], 0)
            original = fleet_routes.current_leader()
            self.terminal(4, self.base / 'Source', uid(101))
            with patch.dict(os.environ, HC_TERMINAL_ID='t4'):
                with self.assertRaises(ValueError):
                    fleet_routes.current_leader()  # The old incarnation is still alive.
                with patch.object(team_launch, '_process_start', side_effect=lambda pid: None if pid == 11 else 'new'):
                    recovered = fleet_routes.current_leader()
                    self.assertEqual((recovered['session_id'], recovered['terminal'], recovered['generation']),
                                     (uid(101), 't4', original['generation']))
                    self.assertNotEqual(recovered['instance'], original['instance'])
                    with self.assertRaises(ValueError):
                        fleet_presence.endpoint(self.rpc, 'local', 't1')

    def test_discovery_ignores_plain_and_unregistered_agy_but_flags_missing_enrolled_proof(self):
        self.leave_books_unregistered()
        root = self.base / 'Books'
        self.terminal(4, root, uid(104))
        self.terminal(5, root, uid(105), role='worker')
        del self.proofs[12], self.proofs[14], self.proofs[15]
        self.rows['t5']['labels'] = {'maven_assignment': uid(91)}
        self.agy_births[14] = 'ordinary-agy'
        self.agy_hook(2, uid(102))
        with patch.object(fleet_presence, '_native_process', side_effect=lambda pid: '/fixture/agy' if pid != 11 else '/fixture/omp'):
            self.assertEqual(self.register_address('register-leader', 2, uid(102))[0], 0)
            directory, name = fleet_agy_leader._location(self.home, self.agy_process(self.rpc, 't2'))
            (directory / name).unlink()
            result = fleet_presence.leaders(self.rpc, 'local')
            self.assertEqual(result['unverified'], ['t2'])
            self.assertEqual([entry['terminal'] for entry in result['leaders']], ['t1'])

    def test_agy_restart_requires_its_conversation_and_a_gone_previous_birth(self):
        self.leave_books_unregistered()
        root = self.base / 'Books'
        self.terminal(4, root, uid(102))
        del self.proofs[12], self.proofs[14]
        self.agy_hook(2, uid(102))
        with patch.object(fleet_presence, '_native_process', side_effect=lambda pid: '/fixture/omp' if pid == 11 else '/fixture/agy'):
            self.assertEqual(self.register_address('register-leader', 2, uid(102))[0], 0)
            with patch.dict(os.environ, HC_TERMINAL_ID='t2'):
                original = fleet_routes.current_leader()
            self.agy_hook(4, uid(102))
            with patch.dict(os.environ, HC_TERMINAL_ID='t4'):
                with self.assertRaises(ValueError):
                    fleet_routes.current_leader()  # Same native UUID, but the original process remains live.
                del self.agy_births[12]
                self.agy_hook(4, uid(104))
                with self.assertRaises(ValueError):
                    fleet_routes.current_leader()  # A different active conversation cannot claim the old seat.
                self.agy_hook(4, uid(102))
                new = fleet_routes.current_leader()
                self.assertEqual((new['session_id'], new['terminal'], new['generation']),
                                 (original['session_id'], 't4', original['generation']))
                self.assertNotEqual(new['instance'], original['instance'])
            self.assertEqual(self.cli('find', '--to', 'books-src-leader')['target']['terminal'], 't4')

    def test_native_handover_pins_successor_not_old_terminal(self):
        self.leave_books_unregistered()
        self.terminal(4, self.base / 'Books', uid(104))
        del self.proofs[12], self.proofs[14]
        self.agy_hook(2, uid(102))
        self.agy_hook(4, uid(104))
        with patch.object(fleet_presence, '_native_process', side_effect=lambda pid: '/fixture/omp' if pid == 11 else '/fixture/agy'):
            self.assertEqual(self.register_address('register-leader', 2, uid(102))[0], 0)
            occupied = self.register_address('register-leader', 4, uid(104))[1]
            self.assertEqual((occupied['status'], occupied['leader_session_id']), ('occupied', uid(102)))
            self.assertEqual(self.register_address('handover', 4, uid(105), '--to', uid(104))[0], 2)
            with patch.object(fleet_agy_leader, '_caller_pid', return_value=False):
                self.assertEqual(self.register_address('handover', 4, uid(102), '--to', uid(104))[0], 2)
            self.assertEqual(self.cli('find', '--to', 'books-src-leader')['target']['terminal'], 't2')
            self.assertEqual(self.register_address('handover', 4, uid(102), '--to', uid(104))[0], 0)
            self.assertEqual(self.cli('find', '--to', 'books-src-leader')['target']['terminal'], 't4')

    def worker(self, *, agy=False):
        root = self.base / 'Source'
        task(self.home, uid(1), uid(80), title='Review', state='open')
        harness = 'agy' if agy else 'omp'
        route = dict(harness=harness, id='synthetic', model='synthetic-model', effort='low',
                     executable='/fixture/' + harness, profile='default')
        directory, m = team_case.init_case(root, uid(1), uid(80), 'local', 'src', 'default', brief='Review.',
                                           route=route, worker_permissions='safe')
        self.terminal(5, root, m['session_id'], 'worker')
        del self.proofs[15]
        m.update(terminal='t5', terminal_created_at=5, state='ready', launch_id=uid(205),
                 launch_argv=[route['executable']], fleet_launch=True, start_acknowledged=True)
        m['worker_' + harness] = route['executable']
        m['native_identity'] = dict(pid=15, start='start', instance=uid(205))
        self.rows['t5'].update(argv=m['launch_argv'], name=m['name'], labels=team_launch._labels(m), turn=4)
        team_case.save_case(directory, m)
        self.enterContext(patch('tools.fleet_dispatch.assignment_leader', return_value=(uid(101), 0)))
        self.enterContext(patch('tools.fleet_plain.process_executable', return_value=route['executable']))
        return directory, m

    def test_plain_followup_requires_an_exact_quiet_launch_without_hello(self):
        directory, m = self.worker()
        send = dict(directory=directory, machine='local', session_id=m['session_id'], request_id=uid(85),
                    message='Inspect synthetic totals.')
        row = self.rows['t5']
        row['status'] = {'state': 'done'}
        self.assertEqual(fleet_routes.send_followup(**send)['status'], 'blocked')
        row['status'] = {'state': 'idle', 'kind': 'permission'}
        self.assertEqual(fleet_routes.send_followup(**dict(send, request_id=uid(86)))['status'], 'blocked')
        row['status'] = {'state': 'idle'}
        row['labels']['maven_launch'] = uid(206)
        self.assertEqual(fleet_routes.send_followup(**dict(send, request_id=uid(87)))['status'], 'blocked')
        row['labels']['maven_launch'] = m['launch_id']
        self.assertFalse(self.sent)
        self.assertEqual(fleet_routes.send_followup(**dict(send, request_id=uid(88)))['status'], 'sent')
        self.assertEqual(fleet_routes.send_followup(**dict(send, request_id=uid(89)))['status'], 'blocked')
        self.assertEqual([(call['terminal'], call['if'], call.get('force')) for call in self.sent], [('t5', 'idle', None)])

    def test_plain_done_checks_the_empty_composer_and_rechecks_native_turn(self):
        directory, m = self.worker()
        send = dict(directory=directory, machine='local', session_id=m['session_id'], request_id=uid(95),
                    message='Inspect synthetic totals.')
        row = self.rows['t5']
        row.update(status={'state': 'done'}, screen='exact', cols=80)
        empty = 'result\n\n π > mode > model > cwd────────\n╰─'
        self.screen = dict(how='screen', complete=True, text=empty + ' draft')
        self.assertEqual(fleet_routes.send_followup(**send)['status'], 'blocked')
        self.screen['text'] = empty
        self.on_read = lambda: row.update(turn=row['turn'] + 1)
        self.assertEqual(fleet_routes.send_followup(**dict(send, request_id=uid(96)))['status'], 'blocked')
        self.assertFalse(self.sent)
        self.on_read = None
        self.assertEqual(fleet_routes.send_followup(**dict(send, request_id=uid(97)))['status'], 'sent')
        sent, = self.sent
        self.assertEqual(sent['terminal'], 't5')
        self.assertNotIn('if', sent)
        self.assertFalse(sent.get('force'))

    def test_plain_narrow_agy_done_followup_holds_drafts_and_stale_turns(self):
        directory, manifest = self.worker(agy=True)
        request = dict(directory=directory, machine='local', session_id=manifest['session_id'],
                       message='Inspect synthetic totals.')
        row = self.rows['t5']
        row.update(status={'app': 'antigravity', 'state': 'done'}, screen='exact', cols=58)
        border = '─' * row['cols']
        empty = '\n'.join((border, '> Auto mode: edits & safe commands auto-approved (shi...',
                           border, '? for shortcuts                 auto · Gemini Neon · high'))
        self.screen = dict(how='screen', complete=True, text=empty.replace(' (shi...', ' draft...'))
        self.assertEqual(fleet_routes.send_followup(**request, request_id=uid(80))['status'], 'blocked')
        self.screen['text'] = empty
        with patch.dict(row, status={'state': 'done', 'kind': 'permission'}):
            self.assertEqual(fleet_routes.send_followup(**request, request_id=uid(81))['status'], 'blocked')
        self.on_read = lambda: row.update(turn=row['turn'] + 1)
        self.assertEqual(fleet_routes.send_followup(**request, request_id=uid(82))['status'], 'blocked')
        self.assertFalse(self.sent)
        self.on_read = None
        self.assertEqual(fleet_routes.send_followup(**request, request_id=uid(83))['status'], 'sent')
        sent, = self.sent
        self.assertEqual(sent['terminal'], 't5')
        self.assertFalse(sent.get('force'))

    def test_plain_followup_timeout_does_not_switch_transport(self):
        directory, m = self.worker(agy=True)
        send = dict(directory=directory, machine='local', session_id=m['session_id'], request_id=uid(91),
                    message='Inspect synthetic totals.')
        self.on_send = TimeoutError()
        result = fleet_routes.send_followup(**send)
        self.assertEqual((result['status'], result['transport']), ('unknown', 'herdr'))
        self.assertTrue(fleet_routes.send_followup(**send)['duplicate_request'])
        self.assertEqual([call['terminal'] for call in self.sent], ['t5'])

    def test_plain_worker_can_reach_exact_leader_without_fleet_environment(self):
        self.worker(agy=True)
        with patch.dict(os.environ, MAVEN_ROLE='', HC_TERMINAL_ID='t5'), \
                patch('tools.team_launch._caller_pid', return_value=True):
            self.assertEqual(self.cli('send', '--to', 'books-src-leader', '--request', uid(94))['status'], 'sent')
            with self.assertRaises(ValueError):
                fleet_routes.current_leader()
        sent, = self.sent
        self.assertEqual(sent['terminal'], 't2')
        self.assertIn('role=worker', sent['text'])


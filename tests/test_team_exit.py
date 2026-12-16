"""No external Herdr connection; one synthetic case and a strict in-process keys endpoint."""
import argparse
import hashlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
import os
import unittest
from unittest.mock import patch

from tools import address_local, fleet_dispatch, fleet_presence
from tools import team_case as case, team_exit, team_launch as launch, team_revival as revival
from tools.coordination import CoordinationBusy, project_binding_lock
from tools.reconcile import local_write
from tools.turn_memory import LocalApplication
import test_team_work as evidence_tests


class Core:
    methods = {'terminal.keys', 'terminal.get'}

    def __init__(self, m, directory):
        self.directory = directory
        self.row = {'address': m['terminal'], 'created_ms': m['terminal_created_at'], 'labels': launch._labels(m),
                    'cwd': m['cwd'], 'argv': m['launch_argv'], 'name': m['name'], 'state': 'live', 'pid': 12345,
                    'foreground': {'pid': 12345}, 'turn': 7, 'status': {'state': 'idle'}}
        self.keys = []
        self.messages = []
        self.lose_reply = False
        self.receipt = {'turn': 7}
        self.on_call = None
        self.leader = None

    def __call__(self, method, **params):
        if self.leader and method == 'terminal.get' and params == {'terminal': self.leader['address']}:
            return deepcopy(self.leader)
        if params['terminal'] != 't4':
            raise AssertionError('Never resolve or operate on a second address')
        if self.on_call:
            self.on_call(method)
        if method == 'terminal.get':
            return deepcopy(self.row)
        if method == 'terminal.send':
            self.messages.append(params)
            return self.receipt
        if method != 'terminal.keys' or params != {'terminal':'t4', 'keys':['super+a', 'backspace', '/', 'e', 'x', 'i', 't', 'enter']}:
            raise AssertionError('Only exact literal named keys to the confirmed worker')
        if case.private_read(self.directory, 'manifest.json')['exit_request']['phase'] != 'attempted':
            raise AssertionError('Input before durable no-replay intent')
        self.keys.append(params)
        if self.lose_reply:
            raise OSError('connection lost after input')
        return self.receipt


class ExitTests(unittest.TestCase):
    def setUp(self):
        # Reuse a genuine synthetic binding, worker hello, native context proof and report publisher.
        w = self.w = evidence_tests.WorkerEvidenceTests()
        self.addCleanup(w.doCleanups)
        w.setUp()
        os.environ.pop('MAVEN_FLEET_INSTANCE', None)
        w.m.update(terminal_created_at=23, launch_argv=['omp-fixture'], omp_environment={'HOME': str(w.home.parent)})
        case.save_case(w.directory, w.m)
        w.start()
        self.d = w.directory
        self.core = Core(w.m, self.d)
        self.enterContext(patch.object(launch, '_core', lambda machine: nullcontext(self.core) if machine == 'work-node' else self.fail('wrong core')))
        # Historical hello has a callsign, but the worker no longer has
        # Collective presence. Require fresh native proof, including ancestry.
        self.identity = {**w.m['native_identity'], 'terminal': w.m['terminal'], 'profile': w.m['profile'],
                         'session_id': w.m['session_id'], 'session_file': str(w.session_file), 'role': 'worker', 'cwd': w.m['cwd']}
        self.enterContext(patch('tools.fleet_identity.observe', return_value=self.identity))
        self.enterContext(patch.object(launch, '_session_file', return_value=str(w.session_file)))
        self.enterContext(patch.object(launch, '_process_start', return_value='worker process start'))
        self.ancestor = self.enterContext(patch.object(revival, '_caller_pid', return_value=True))
        self.parser = argparse.ArgumentParser()
        team_exit.register(self.parser.add_subparsers(dest='command', required=True))

    def publish(self):
        result = self.w.cmd('report', self.w.report())
        self.assertEqual(result['status'], 'reported', result)

    def invoke(self, command, *flags):
        args = self.parser.parse_args([command, '--directory', str(self.d), *flags])
        return args.run(args)

    def leader(self, *flags):
        with patch.dict(os.environ, MAVEN_ROLE='leader', HC_TERMINAL_ID='t1', MAVEN_TEAM_DIRECTORY='', MAVEN_MCP_TEAM_DIRECTORY=''):
            return self.invoke('exit', *flags)

    def request(self):
        result = self.leader('--request')
        self.assertEqual(result['status'], 'exit_requested', result)
        return result['request_id']

    def attest(self, request):
        return self.invoke('ready-to-exit', '--request-id', request, '--nothing-pending')

    def execute(self, request):
        return self.leader('--request-id', request, '--confirm-no-dialog', '--confirm-no-hold')

    def ready(self):
        self.publish()
        request = self.request()
        result = self.attest(request)
        self.assertEqual(result['status'], 'ready_to_exit', result)
        return request

    def test_native_foreground_must_be_attested_child_of_the_exact_supervisor(self):
        agy = {'route': {'harness': 'agy'}}
        row = dict(self.core.row, foreground={'pid': 18264})
        live = dict(pid=row['pid'], foreground_pid=18264, turn=12, status='idle')
        current = team_exit._turn_observation(agy, row, live)
        self.assertEqual(team_exit._terminal_turn(current), ('idle', 12))
        self.assertTrue(team_exit._in_foreground(agy, current, live))
        self.assertFalse(team_exit._in_foreground({}, current, live))
        for invalid in (dict(row, pid=99), dict(row, foreground={'pid': 12345}), dict(row, foreground=None)):
            with self.assertRaises(ValueError):
                team_exit._turn_observation(agy, invalid, live)

    def test_native_agy_exit_key_sequence_refused_even_after_supervised_confirmation(self):
        request = self.ready()
        with patch.object(launch, 'is_agy', return_value=True):
            self.assertEqual(self.execute(request)['status'], 'blocked')
        self.assertFalse(self.core.keys)
        self.assertEqual(case.load_case(self.d)['exit_request']['phase'], 'ready')

    def change_at_final_get(self, change):
        gets = 0
        def observe(method):
            nonlocal gets
            if method == 'terminal.get':
                gets += 1
                if gets == 2:
                    change()
        self.core.on_call = observe

    def edit_task(self, **fields):
        m = self.w.m
        with LocalApplication().local(m['cwd'], project_id=m['project_id']) as store:
            token = store.orient()['token']
            data = store.lookup(m['assignment_id'], token)['record']['data']
            local_write(store, token, 'task', {**data, **fields}, 'Synthetic task update', record_id=m['assignment_id'])

    def register_leader(self):
        m = self.w.m
        self.source = 'demo-wrk-leader'
        self.sender = dict(session_id=evidence_tests.uid(), terminal='t1', cwd=m['cwd'], instance=evidence_tests.uid(),
                           role='leader', pid=54321, profile=m['profile'], requests=[])
        self.core.leader = dict(address='t1', created_ms=37, state='live', pid=54321, cwd=m['cwd'])
        self.seat = (m['machine'], m['project_id'], self.sender['session_id'])
        address_local.register_leader(self.w.home, *self.seat)
        self.enterContext(patch.object(fleet_presence, '_caller_pid', return_value=True))
        self.enterContext(patch.dict(os.environ, OMP_PROFILE=m['profile'], MAVEN_FLEET_PID='54321',
                                     MAVEN_FLEET_INSTANCE=self.sender['instance']))
        self.enterContext(patch('tools.fleet_identity.observe', lambda pid, **kw: self.sender if pid == 54321 else self.identity))
        self.expected = {k: m[k] for k in (*team_exit.work.IDS, 'terminal', 'terminal_created_at', 'machine')}
        self.expected.update(launch_id=m.get('launch_id'), native_identity={'instance': self.identity['instance']})

    def dispatch(self):
        self.register_leader()
        self.enterContext(patch.object(fleet_dispatch, 'assignment_leader', return_value=(self.seat[2], 0)))

    def task_pin(self):
        with case.exit_case(self.d) as (_, pin, _):
            return pin

    def supervise(self, pin, **changes):
        with patch.dict(os.environ, MAVEN_ROLE='leader', HC_TERMINAL_ID='t1', MAVEN_TEAM_DIRECTORY='', MAVEN_MCP_TEAM_DIRECTORY=''):
            return team_exit.supervise(self.d, self.expected | changes, pin)

    def test_completed_dispatch_recovers_one_request_through_manual_exit_after_restart(self):
        self.dispatch()
        self.publish()
        self.assertEqual(self.supervise(self.task_pin())['status'], 'blocked')
        self.assertNotIn('exit_request', case.load_case(self.d))
        # This staged sender predates a restart. The live caller must prove
        # the same session and untransferred seat, not reuse that stale PID.
        m = case.load_case(self.d)
        m['revival_scope'] = dict(leader={**self.sender, 'pid': 111, 'terminal': 't8'}, partners=[], recurring=None, staged_at=1)
        case.private_create(self.d, revival.FILE, revival.new_journal(m))
        case.save_case(self.d, m)
        self.edit_task(state='completed', team_assignment=case._task_identity(self.d, m))
        pin = self.task_pin()
        self.core.row['status']['state'] = 'done'
        with patch.object(launch, '_worker_grant', return_value=m['name']):
            first = self.supervise(pin)
        self.assertEqual(first['status'], 'exit_requested', first)
        self.assertEqual(first['peer'], m['name'])
        req = first['request_id']
        again = self.supervise(pin)
        self.assertEqual((again['status'], again['request_id'], again['peer']), ('exit_requested', req, None))
        self.assertEqual(self.execute(req)['status'], 'blocked')
        self.assertEqual(self.attest(req)['status'], 'ready_to_exit')
        ready = self.supervise(pin)
        self.assertEqual((ready['status'], ready['request_id']), ('ready_to_exit', req))
        self.assertNotIn('peer', ready)
        self.assertFalse(self.core.keys)
        self.assertEqual(self.execute(req)['status'], 'incomplete')
        verify = self.supervise(pin)
        self.assertEqual((verify['status'], verify['request_id']), ('verify_required', req))
        self.core.row['state'] = 'finished'
        stopped = self.supervise(pin)
        self.assertEqual((stopped['status'], stopped['request_id']), ('finished', req))
        self.assertEqual(len(self.core.keys), 1)

    def test_native_handback_sends_one_fixed_herdr_question_without_exiting(self):
        w = self.w = evidence_tests.AntigravityEvidenceTests()
        self.addCleanup(w.doCleanups)
        w.setUp()
        w.m.update(launch_argv=['agy-fixture'])
        case.save_case(w.directory, w.m)
        self.assertEqual(w.cmd('hello')['status'], 'hello')
        w.release()
        self.assertEqual(w.cmd('hello', None, '--wait-ready')['status'], 'ready')
        w.m = case.load_case(w.directory)
        self.d, self.core = w.directory, Core(w.m, w.directory)
        self.core.row['foreground']['cwd'] = w.m['cwd']
        self.identity = dict(w.obs, status='idle', turn=7, foreground_pid=12345)
        self.enterContext(patch('tools.fleet_agy.live', return_value=self.identity))
        self.dispatch()
        self.publish()
        self.edit_task(state='completed')
        request = self.supervise(self.task_pin())
        self.assertEqual(request['status'], 'exit_requested', request)
        self.assertFalse(self.core.messages)
        req = request['request_id']
        self.assertEqual(self.leader('--notify', evidence_tests.uid())['status'], 'blocked')
        with patch.dict(self.identity, status='blocked'):
            self.assertEqual(self.leader('--notify', req)['status'], 'blocked')
        self.assertFalse(self.core.messages)
        result = self.leader('--notify', req)
        self.assertEqual(result['status'], 'sent', result)
        self.assertTrue(self.leader('--notify', req)['duplicate_request'])
        self.assertEqual(len(self.core.messages), 1)
        text = self.core.messages[0]['text']
        self.assertIn('ready-to-exit', text)
        self.assertIn('--request-id ' + req, text)
        self.assertNotIn('/exit', text)
        self.assertEqual(self.leader('--status')['status'], 'incomplete')
        self.assertEqual(self.attest(req)['status'], 'ready_to_exit')
        self.assertEqual(self.leader('--notify', req)['status'], 'blocked')
        self.assertFalse(self.core.keys)

    def test_automatic_request_requires_exact_pins_and_idle_foreground(self):
        self.dispatch()
        self.publish()
        self.edit_task(state='completed')
        pin = self.task_pin()
        self.assertEqual(self.supervise('0'*64)['status'], 'blocked')
        for changes in (dict(launch_id=evidence_tests.uid()), dict(native_identity={'instance': evidence_tests.uid()}),
                        dict(terminal='t9'), dict(terminal_created_at=24), dict(machine='elsewhere')):
            self.assertEqual(self.supervise(pin, **changes)['status'], 'blocked')
        for edit in ({'status': {'state':'working'}}, {'status': {'state':'blocked','kind':'question'}},
                     {'foreground': {'pid':555}}, {'address':'t8'}, {'created_ms':24}):
            with self.subTest(edit=edit), patch.dict(self.core.row, edit):
                self.assertEqual(self.supervise(pin)['status'], 'blocked')
        with patch.dict(self.identity, instance=evidence_tests.uid()):
            self.assertEqual(self.supervise(pin)['status'], 'blocked')
        with patch.dict(self.sender, session_id=evidence_tests.uid()):
            self.assertEqual(self.supervise(pin)['status'], 'blocked')
        self.change_at_final_get(lambda: self.edit_task(title='Task changed during verification'))
        self.assertEqual(self.supervise(pin)['status'], 'blocked')
        self.assertNotIn('exit_request', case.load_case(self.d))
        self.assertFalse(self.core.keys)

    def test_automatic_request_never_supersedes_manual_or_pre_hold_confirmation(self):
        self.dispatch()
        self.publish()
        self.edit_task(state='completed')
        pin = self.task_pin()
        req = self.request()
        self.assertEqual(self.supervise(pin)['request_id'], req)
        self.assertEqual(self.attest(req)['status'], 'ready_to_exit')
        saved = case.load_case(self.d)['exit_request']
        self.assertEqual(self.leader('--hold')['holds'], [self.source])
        self.assertEqual(self.supervise(pin)['status'], 'hold')
        self.assertEqual(self.leader('--release-hold', self.source)['status'], 'released')
        stale = self.supervise(pin)
        self.assertEqual((stale['status'], stale['request_id']), ('blocked', req))
        self.assertEqual(case.load_case(self.d)['exit_request'], saved)
        self.assertFalse(self.core.keys)

    def test_returned_seat_cannot_reserve_request_after_handover(self):
        self.dispatch()
        self.publish()
        self.edit_task(state='completed')
        pin = self.task_pin()
        def transfer():
            successor = evidence_tests.uid()
            address_local.handover(self.w.home, *self.seat, successor)
            address_local.handover(self.w.home, *self.seat[:2], successor, self.seat[2])
        self.change_at_final_get(transfer)
        self.assertEqual(self.supervise(pin)['status'], 'blocked')
        self.assertEqual(self.supervise(pin)['status'], 'blocked')
        self.assertNotIn('exit_request', case.load_case(self.d))
        self.assertFalse(self.core.keys)

    def test_no_automatic_request_for_unconfirmed_action(self):
        self.dispatch()
        event = self.w.event(status='unknown')
        self.assertEqual(self.w.cmd('journal', event)['status'], 'journaled')
        self.assertEqual(self.w.cmd('report', self.w.report(actions=[event['event_id']]))['status'], 'reported')
        self.edit_task(state='completed')
        result = self.supervise(self.task_pin())
        self.assertEqual(result['status'], 'blocked')
        self.assertIn('not confirmed', result['next_action'])
        self.assertNotIn('exit_request', case.load_case(self.d))

    def test_no_automatic_request_for_incomplete_publication(self):
        self.dispatch()
        self.assertEqual(self.w.cmd('report', self.w.report(verdict='incomplete'))['status'], 'reported')
        self.edit_task(state='completed')
        self.assertEqual(self.supervise(self.task_pin())['status'], 'blocked')
        self.assertNotIn('exit_request', case.load_case(self.d))

    def test_automatic_request_respects_acknowledgement_resumption_and_close(self):
        self.dispatch()
        self.publish()
        self.edit_task(state='completed')
        pin = self.task_pin()
        m = case.load_case(self.d)
        for edit in (dict(start_acknowledged=False), dict(state='resumable'), dict(state='incomplete')):
            case.save_case(self.d, m | edit)
            self.assertEqual(self.supervise(pin)['status'], 'blocked')
        case.save_case(self.d, m)
        self.core.row['state'] = 'finished'
        self.assertEqual(self.supervise(pin)['status'], 'finished')
        self.core.row['state'] = 'live'
        worker = self.w.home, m['machine'], m['project_id'], m['assignment_id'], m['session_id']
        address_local.worker_state(*worker, 'resumable')
        self.assertEqual(self.supervise(pin)['status'], 'blocked')
        address_local.worker_state(*worker, 'active')
        case.private_create(self.d.parent, self.d.name + '.close.json', {'phase': 'cleanup'})
        self.assertEqual(self.supervise(pin)['status'], 'blocked')
        self.assertNotIn('exit_request', case.load_case(self.d))
        self.assertFalse(self.core.keys)

    def test_native_proof_without_presence_requires_ack_and_current_incarnation(self):
        self.publish()
        m = case.load_case(self.d)
        case.save_case(self.d, {**m, 'start_acknowledged': False})
        self.assertEqual(self.leader('--request')['status'], 'blocked')
        case.save_case(self.d, m)
        req = self.request()
        self.assertEqual(self.attest(req)['status'], 'ready_to_exit')
        with patch.dict(self.identity, instance=evidence_tests.uid()):
            self.assertEqual(self.execute(req)['status'], 'blocked')
        self.assertFalse(self.core.keys)
        self.assertEqual(self.execute(req)['status'], 'incomplete')
        self.assertEqual(case.load_case(self.d)['observed_name'], m['observed_name'])

    def test_get_and_keys_allow_exclusive_project_and_case_access(self):
        req = self.ready()
        def unlocked(method):
            with patch('tools.coordination.LOCK_TIMEOUT', 0), case.case_lock(self.d.parent, timeout=0), \
                    case.case_lock(self.d, timeout=0), project_binding_lock(self.w.home, self.w.root, shared=False):
                if method == 'terminal.keys':
                    self.assertEqual(case.private_read(self.d, 'manifest.json')['exit_request']['phase'], 'attempted')
        self.core.on_call = unlocked
        self.assertEqual(self.execute(req)['status'], 'incomplete')
        self.assertEqual(len(self.core.keys), 1)

    def test_last_observation_cannot_overwrite_concurrent_hold_or_release(self):
        self.register_leader()
        req = self.ready()
        source = self.source
        def intervene():
            self.assertEqual(self.leader('--hold', source)['status'], 'hold')
            self.assertEqual(self.leader('--release-hold', source)['status'], 'released')
        self.change_at_final_get(intervene)
        self.assertEqual(self.execute(req)['status'], 'blocked')
        self.assertEqual(self.execute(req)['status'], 'blocked')
        self.assertFalse(self.core.keys)

    def test_hold_during_reserved_keys_stops_close_without_replaying(self):
        self.register_leader()
        req = self.ready()
        source = self.source
        def intervene(method):
            if method == 'terminal.keys':
                self.assertEqual(self.leader('--hold', source)['status'], 'hold')
                self.core.row['state'] = 'finished'
        self.core.on_call = intervene
        self.assertEqual(self.execute(req)['status'], 'hold')
        self.assertEqual(self.leader('--release-hold', source)['status'], 'released')
        self.assertEqual(self.execute(req)['status'], 'blocked')
        self.assertEqual(self.leader('--verify')['status'], 'finished')
        self.assertEqual(len(self.core.keys), 1)

    def test_task_edit_during_observation_blocks_reservation_even_while_active(self):
        req = self.ready()
        self.change_at_final_get(lambda: self.edit_task(title='Revised assignment'))
        self.assertEqual(self.execute(req)['status'], 'blocked')
        self.assertEqual(case.load_case(self.d)['exit_request']['phase'], 'ready')
        self.assertFalse(self.core.keys)

    def test_late_generation_change_is_not_replaced_by_stale_consent(self):
        req = self.ready()
        replacement = {**case.load_case(self.d), 'launch_id': evidence_tests.uid()}
        self.change_at_final_get(lambda: case.save_case(self.d, replacement))
        self.assertEqual(self.execute(req)['status'], 'blocked')
        self.assertEqual(case.load_case(self.d), replacement)
        self.assertFalse(self.core.keys)

    def test_busy_before_attempt_then_invalid_receipt_never_replays(self):
        req = self.ready()
        with patch.object(case, 'case_lock', side_effect=CoordinationBusy('busy')):
            self.assertEqual(self.execute(req)['error'], 'worker_case_busy')
        self.assertFalse(self.core.keys)
        self.core.receipt = {'turn': False}
        result = self.execute(req)
        self.assertEqual(result['status'], 'unknown')
        self.assertIn('maven-fleet exit --directory', result['next_action'])
        self.assertEqual(self.execute(req)['status'], 'blocked')
        self.assertEqual(self.leader('--request')['status'], 'blocked')
        self.assertEqual(self.leader('--verify')['status'], 'incomplete')
        self.assertEqual(len(self.core.keys), 1)

    def test_no_missing_readiness_or_unpublished_report_shortcut(self):
        self.assertEqual(self.leader('--request')['status'], 'blocked')
        case.private_write(self.d, 'report.json', self.w.report())
        self.assertEqual(self.leader('--request')['status'], 'blocked')
        self.assertEqual(self.attest('unrequested')['status'], 'blocked')
        self.assertFalse(self.core.keys)

    def partial_exit(self, verdict, state):
        m = self.w.m
        with LocalApplication().local(m['cwd'], project_id=m['project_id']) as store:
            token = store.orient()['token']
            data = store.lookup(m['assignment_id'], token)['record']['data']
            local_write(store, token, 'task', {**data, 'state':state}, 'Synthetic task state', record_id=m['assignment_id'])
        self.assertEqual(self.w.cmd('report', self.w.report(verdict=verdict, summary='No access to verify.',
                         open_questions=['Who will verify?']))['status'], 'reported')
        req = self.request()
        self.assertEqual(self.attest(req)['status'], 'ready_to_exit')
        self.execute(req)
        self.assertEqual(len(self.core.keys), 1)
        self.core.row['state'] = 'finished'
        self.assertEqual(self.leader('--verify')['status'], 'finished')

    def test_exit_with_published_blocked_report_and_task(self):
        self.partial_exit('blocked', 'blocked')

    def test_exit_with_published_incomplete_report(self):
        self.partial_exit('incomplete', 'in_progress')

    def test_partial_report_with_active_owner_workflow_cannot_exit(self):
        workflow = dict(workflow_id=evidence_tests.uid(), interaction_id='turn-owner', status='active', event_ids=[])
        self.assertEqual(self.w.cmd('report', self.w.report(verdict='blocked', owner_workflows=[workflow]))['status'], 'reported')
        self.assertIn('owner workflow', self.leader('--request')['next_action'])
        self.assertFalse(self.core.keys)

    def test_partial_publication_refuses_omissions_before_freezing_report(self):
        pins = [dict(path='a', sha256='1'*64)]
        event = self.w.event(outputs=pins)
        self.assertEqual(self.w.cmd('journal', event)['status'], 'journaled')
        for verdict in ('incomplete','blocked'):
            for actions, error in (([], 'every published event_id'), ([event['event_id']], 'exact output')):
                result = self.w.cmd('report', self.w.report(verdict=verdict, actions=actions))
                self.assertEqual(result['status'], 'blocked')
                self.assertIn(error, result['next_action'])
                self.assertFalse((self.d/'report.json').exists())
        self.assertEqual(self.w.cmd('report', self.w.report(verdict='incomplete', actions=[event['event_id']],
                                                           outputs=pins))['status'], 'reported')

    def test_review_addendum_preserves_legacy_publication_and_exit_handshake(self):
        pins = []
        for i in range(19):
            path = self.w.root / f'file-{i}'
            path.write_bytes(str(i).encode())
            pins.append(dict(path=path.name, sha256=hashlib.sha256(path.read_bytes()).hexdigest()))
        events = [self.w.event(outputs=pins[i::12]) for i in range(12)]
        for e in events:
            self.assertEqual(self.w.cmd('journal', e)['status'], 'journaled')
        report = self.w.report(verdict='incomplete', actions=[e['event_id'] for e in events], outputs=pins[:2])
        work = team_exit.work
        case.private_create(self.d,'report.json',report)
        published = (self.d/'report.json').read_bytes()
        self.assertEqual(self.leader('--review-output-pins')['status'], 'blocked')
        case.private_create(self.d,work.REPORT_RECEIPT,work._receipt(self.w.m,hashlib.sha256(published).hexdigest()))
        originals = {n:(self.d/n).read_bytes() for n in ('journal.jsonl','report.json',work.REPORT_RECEIPT)}
        self.assertEqual(self.leader('--request')['status'], 'blocked')
        preview = self.leader('--review-output-pins')
        self.assertEqual(preview['status'], 'preview', preview)
        self.assertCountEqual(preview['addendum']['outputs'], pins[2:])
        self.assertFalse((self.d/work.OUTPUT_ADDENDUM).exists())
        self.assertEqual(self.leader('--request','--accept-output-pins','0'*64)['status'], 'blocked')
        (self.w.root/'file-18').write_bytes(b'changed')
        self.assertEqual(self.leader('--request','--accept-output-pins',preview['review_sha256'])['status'], 'blocked')
        self.assertFalse((self.d/work.OUTPUT_ADDENDUM).exists())
        (self.w.root/'file-18').write_bytes(b'18')
        request = self.leader('--request','--accept-output-pins',preview['review_sha256'])
        self.assertEqual(request['status'], 'exit_requested', request)
        self.assertFalse(self.core.keys)
        case.private_write(self.d,work.OUTPUT_ADDENDUM,{**preview['addendum'],'outputs':pins})
        self.assertEqual(self.attest(request['request_id'])['status'], 'blocked')
        case.private_write(self.d,work.OUTPUT_ADDENDUM,preview['addendum'])
        self.assertEqual(self.attest(request['request_id'])['status'], 'ready_to_exit')
        self.execute(request['request_id'])
        self.assertEqual(len(self.core.keys),1)
        self.assertEqual({n:(self.d/n).read_bytes() for n in originals}, originals)

    def test_ready_is_worker_scoped_and_new_request_supersedes_it(self):
        self.publish()
        # Supervising another assignment needs no role switch; the target still cannot supervise itself.
        self.assertEqual(self.invoke('exit', '--request')['status'], 'blocked')
        with patch.dict(os.environ, HC_TERMINAL_ID='t5'):
            staged = self.invoke('exit', '--request')
        self.assertEqual(staged['status'], 'exit_requested')
        req = staged['request_id']
        self.assertEqual(self.execute(req)['status'], 'blocked')
        self.assertEqual(self.leader('--status')['status'], 'incomplete')
        with patch.dict(os.environ, HC_TERMINAL_ID='t5'):
            self.assertEqual(self.attest(req)['status'], 'blocked')
        self.ancestor.return_value = False
        self.assertEqual(self.attest(req)['status'], 'blocked')
        self.ancestor.return_value = True
        self.assertEqual(self.attest(req)['status'], 'ready_to_exit')
        self.assertEqual(self.leader('--status')['status'], 'ready_to_exit')
        self.request()
        self.assertEqual(self.execute(req)['status'], 'blocked')
        self.assertFalse(self.core.keys)

    def test_foreground_turn_generation_and_supervision_must_still_match(self):
        req = self.ready()
        for edit in ({'turn':8}, {'pid':555}, {'address':'t8'}, {'created_ms':24}, {'foreground': {'pid':555}},
                     {'status':{'state':'blocked','kind':'question'}}, {'status':{'state':'working'}}, {'labels':{}}):
            with self.subTest(edit=edit), patch.dict(self.core.row, edit):
                self.assertEqual(self.execute(req)['status'], 'blocked')
        self.assertEqual(self.leader('--request-id', req, '--confirm-no-hold')['status'], 'blocked')
        self.assertEqual(self.leader('--request-id', req, '--confirm-no-dialog')['status'], 'blocked')
        with patch.object(self.core, 'methods', {'terminal.get'}):
            self.assertEqual(self.execute(req)['status'], 'blocked')
        self.assertFalse(self.core.keys)

    def test_two_concurrent_leaders_cannot_repeat_an_uncertain_attempt(self):
        req = self.ready()
        self.core.lose_reply = True
        # Threads share their process environment; set role once outside the race.
        with patch.dict(os.environ, MAVEN_ROLE='leader', HC_TERMINAL_ID='t1'), ThreadPoolExecutor(2) as pool:
            flags = ('exit','--request-id',req,'--confirm-no-dialog','--confirm-no-hold')
            results = [f.result(timeout=10) for f in [pool.submit(self.invoke, *flags), pool.submit(self.invoke, *flags)]]
        self.assertCountEqual([r['status'] for r in results], ['unknown','blocked'])
        self.assertEqual(len(self.core.keys), 1)
        self.assertEqual(self.leader('--request')['status'], 'blocked')
        self.assertEqual(self.leader('--verify')['status'], 'incomplete')
        self.core.row['state'] = 'finished'
        verified = self.leader('--verify')
        self.assertEqual((verified['status'], verified['terminal']), ('finished','t4'))
        self.assertIn('maven-fleet close --directory', verified['next_action'])
        self.assertEqual(len(self.core.keys), 1)

    def test_worker_last_tool_turn_settles_before_keys_idle_is_not_finished(self):
        self.publish()
        req = self.request()
        self.core.row['status']['state'] = 'working'
        self.assertEqual(self.attest(req)['status'], 'ready_to_exit')
        self.core.row.update(turn=8, status={'state':'done'})
        self.assertEqual(self.execute(req)['status'], 'incomplete')
        self.assertEqual(self.execute(req)['status'], 'blocked')
        self.assertEqual(len(self.core.keys), 1)

    def test_legacy_holds_survive_new_issuer_and_never_revive_readiness(self):
        self.register_leader()
        req = self.ready()
        legacy = ['alpha-old-leader', 'beta-old-leader']
        path = self.d.name + '.exit-holds.json'
        case.private_create(self.d.parent, path, dict(assignment_id=self.d.parent.name, session_id=self.d.name,
                                                       sources=legacy, revision=4))
        self.assertEqual(self.leader('--status')['holds'], legacy)
        self.assertEqual(self.leader('--hold', self.source)['holds'], [*legacy, self.source])
        self.assertEqual(self.leader('--hold')['holds'], [*legacy, self.source])
        self.assertEqual(case.private_read(self.d.parent, path)['revision'], 5)
        self.assertEqual(self.invoke('exit', '--release-hold', legacy[0])['status'], 'blocked')
        self.assertEqual(self.leader('--release-hold', 'missing-old-leader')['status'], 'blocked')
        self.assertEqual(self.leader('--release-hold', legacy[0])['holds'], [legacy[1], self.source])
        self.assertEqual(self.leader('--release-hold', self.source)['issuers'], {legacy[1]: None})
        self.assertEqual(self.leader('--request')['status'], 'hold')
        self.assertEqual(self.leader('--verify')['status'], 'hold')
        self.assertEqual(self.execute(req)['status'], 'hold')
        self.assertEqual(self.leader('--release-hold', legacy[1])['status'], 'released')
        self.assertEqual(case.private_read(self.d.parent, path)['revision'], 8)
        self.assertEqual(self.execute(req)['status'], 'blocked')
        self.assertNotEqual(req, self.request())
        self.assertFalse(self.core.keys)

    def test_registered_manual_project_rejects_other_leaders_and_workers(self):
        self.publish()
        self.assertEqual(self.leader('--hold')['status'], 'blocked')
        self.register_leader()
        self.assertEqual(self.leader('--hold', 'other-wrk-leader')['status'], 'blocked')
        self.assertEqual(self.leader('--hold', 'demo-xyz-leader')['status'], 'blocked')
        for identity in (dict(role='worker'), dict(session_id=evidence_tests.uid())):
            with patch.dict(self.sender, identity):
                self.assertEqual(self.leader('--request')['status'], 'blocked')
                self.assertEqual(self.leader('--hold')['status'], 'blocked')
        self.assertNotIn('exit_request', case.load_case(self.d))
        result = self.leader('--hold')
        self.assertEqual(result['issuers'][self.source], dict(project_id=self.seat[1], machine=self.seat[0],
                                                               session_id=self.seat[2], generation=0))
        with patch.dict(os.environ, HC_TERMINAL_ID='t1'):
            self.assertEqual(self.invoke('exit', '--release-hold', self.source)['status'], 'blocked')
        other = dict(role='leader', machine_id=self.seat[0], project_id=self.seat[1], session_id=self.seat[2],
                     generation=0, cwd=self.w.m['cwd'], profile=self.w.m['profile'])
        for changed in (dict(machine_id='other-node'), dict(project_id=evidence_tests.uid()),
                        dict(cwd=self.w.m['cwd'] + '/other'), dict(generation=1)):
            with patch.object(fleet_presence, 'endpoint', return_value=other | changed):
                self.assertEqual(self.leader('--release-hold', self.source)['status'], 'blocked')
        self.assertEqual(team_exit.active_holds(self.d), (self.source,))
        self.assertFalse(self.core.keys)

    def test_hold_requires_original_session_after_explicit_return_and_preserves_dispatch_pin(self):
        self.dispatch()
        self.publish()
        original = self.leader('--hold')['issuers'][self.source]
        successor = evidence_tests.uid()
        address_local.handover(self.w.home, *self.seat, successor)
        with patch.dict(self.sender, session_id=successor):
            self.assertEqual(self.leader('--release-hold', self.source, '--issued-generation', '0')['status'], 'blocked')
        address_local.handover(self.w.home, *self.seat[:2], successor, self.seat[2])
        self.assertEqual(self.leader('--release-hold', self.source)['status'], 'blocked')
        self.assertEqual(self.leader('--release-hold', self.source, '--issued-generation', '1')['status'], 'blocked')
        self.assertEqual(self.leader('--status')['issuers'][self.source], original)
        self.assertEqual(self.leader('--release-hold', self.source, '--issued-generation', '0')['status'], 'released')
        audit, = case.private_read(self.d.parent, self.d.name + '.exit-holds.json')['returned_releases']
        self.assertEqual(audit['issued'], original)
        self.assertEqual(audit['released_by'], dict(original, generation=2))
        self.assertEqual(self.leader('--request')['status'], 'blocked')
        self.assertFalse(self.core.keys)

    def test_handover_during_hold_release_or_after_manual_readiness_cannot_adopt_either(self):
        self.register_leader()
        self.publish()
        request = self.request()
        successor = evidence_tests.uid()
        address_local.handover(self.w.home, *self.seat, successor)
        self.assertEqual(self.attest(request)['status'], 'blocked')
        with patch.dict(self.sender, session_id=successor):
            self.assertEqual(self.leader('--status')['status'], 'blocked')
            fresh = self.request()
            self.assertEqual(self.attest(fresh)['status'], 'ready_to_exit')
        address_local.handover(self.w.home, *self.seat[:2], successor, self.seat[2])
        self.assertEqual(self.execute(fresh)['status'], 'blocked')
        self.assertEqual(self.leader('--hold')['status'], 'hold')
        endpoint = fleet_presence.endpoint
        def transfer(*args, **kwargs):
            result = endpoint(*args, **kwargs)
            address_local.handover(self.w.home, *self.seat, successor)
            return result
        with patch.object(fleet_presence, 'endpoint', side_effect=transfer):
            self.assertEqual(self.leader('--release-hold', self.source)['status'], 'blocked')
        with patch.dict(self.sender, session_id=successor):
            self.assertEqual(self.leader('--release-hold', self.source, '--issued-generation', '2')['status'], 'blocked')
        self.assertEqual(team_exit.active_holds(self.d), (self.source,))
        self.assertFalse(self.core.keys)

    def test_unclaimed_manual_readiness_cannot_cross_new_registration(self):
        request = self.ready()
        self.change_at_final_get(self.register_leader)
        self.assertEqual(self.execute(request)['status'], 'blocked')
        self.assertEqual(self.execute(request)['status'], 'blocked')
        self.assertFalse(self.core.keys)

    def test_pre_upgrade_dispatch_request_uses_original_seat_not_new_readiness(self):
        self.dispatch()
        request = self.ready()
        m = case.load_case(self.d)
        del m['exit_request']['leader']
        case.save_case(self.d, m)
        self.assertEqual(self.leader('--status')['request_id'], request)
        self.assertEqual(self.execute(request)['status'], 'incomplete')
        self.assertEqual(self.execute(request)['status'], 'blocked')
        self.assertEqual(len(self.core.keys), 1)

    def test_replaced_generation_or_changed_publication_does_not_authorize_keys(self):
        req = self.ready()
        m = case.private_read(self.d, 'manifest.json')
        # Even on the same terminal address, a relabelled launch cannot inherit consent.
        replacement = {**m, 'launch_id': evidence_tests.uid()}
        case.save_case(self.d, replacement)
        with patch.dict(self.core.row, labels=launch._labels(replacement)):
            self.assertEqual(self.execute(req)['status'], 'blocked')
            self.assertEqual(self.leader('--verify')['status'], 'blocked')
        case.save_case(self.d, m)
        case.private_write(self.d, 'report.json', self.w.report(summary='Edited after handback.'))
        self.assertEqual(self.execute(req)['status'], 'blocked')
        self.assertFalse(self.core.keys)

    def test_foreign_closed_or_paused_task_cannot_exit(self):
        req = self.ready()
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            self.edit_task(state='blocked')
            self.assertEqual(self.execute(req)['status'], 'blocked')
            self.edit_task(state='completed')
            self.assertEqual(self.execute(req)['status'], 'blocked')  # exact task changed after consent
            self.assertNotEqual(req, self.request())  # still the very same claimed assignment
            self.edit_task(team_close={'session_id': evidence_tests.uid()})
            self.assertEqual(self.leader('--request')['status'], 'blocked')
        self.assertFalse(self.core.keys)

"""No external Herdr connection; one synthetic case and a strict in-process keys endpoint."""
import argparse
import hashlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
import os
import unittest
from unittest.mock import patch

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
        self.lose_reply = False
        self.receipt = {'turn': 7}
        self.on_call = None

    def __call__(self, method, **params):
        if params['terminal'] != 't4':
            raise AssertionError('Never resolve or operate on a second address')
        if self.on_call:
            self.on_call(method)
        if method == 'terminal.get':
            return deepcopy(self.row)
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
        with patch.dict(os.environ, MAVEN_ROLE='leader', HC_TERMINAL_ID='t1'):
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
        req = self.ready()
        source = team_exit.SOURCES[0]
        def intervene():
            self.assertEqual(self.leader('--hold', source)['status'], 'hold')
            self.assertEqual(self.leader('--release-hold', source)['status'], 'released')
        self.change_at_final_get(intervene)
        self.assertEqual(self.execute(req)['status'], 'blocked')
        self.assertEqual(self.execute(req)['status'], 'blocked')
        self.assertFalse(self.core.keys)

    def test_hold_during_reserved_keys_stops_close_without_replaying(self):
        req = self.ready()
        source = team_exit.SOURCES[1]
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

    def test_holds_survive_release_of_another_issuer_and_never_revive_readiness(self):
        req = self.ready()
        for source in team_exit.SOURCES:
            self.assertEqual(self.leader('--hold', source)['status'], 'hold')
        self.assertEqual(self.leader('--release-hold', team_exit.SOURCES[0])['status'], 'hold')
        self.assertEqual(self.leader('--request')['status'], 'hold')
        self.assertEqual(self.leader('--verify')['status'], 'hold')
        self.assertEqual(self.execute(req)['status'], 'hold')
        self.assertEqual(self.leader('--release-hold', team_exit.SOURCES[1])['status'], 'released')
        self.assertEqual(self.execute(req)['status'], 'blocked')
        self.assertNotEqual(req, self.request())
        self.assertFalse(self.core.keys)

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

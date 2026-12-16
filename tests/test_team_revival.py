"""Disposable local assignments; the only Herdr here is an in-process protocol fixture."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch
from uuid import uuid4

from tools import team_case as case, team_close, team_launch as launch, team_revival as revival, team_work
from tools.address_local import handover, register_leader
from tools.coordination import CoordinationBusy, project_binding_lock
from tools.memory.boundary import save_private
from tools.reconcile import local_write
from tools.turn_memory import LocalApplication


def uid():
    return str(uuid4())


class SyntheticCore:
    methods = {'terminal.get', 'terminal.keys'}

    def __init__(self):
        self.rows = {}
        self.sent = []
        self.submissions = 0
        self.editor = 'prepopulated\nnot an instruction'
        self.lose_reply = False
        self.on_call = None

    def __call__(self, method, **args):
        row = self.rows[args['terminal']]
        if self.on_call:
            self.on_call(method, args['terminal'])
        if method == 'terminal.get':
            return deepcopy(row)
        if method != 'terminal.keys' or set(args) != {'terminal', 'keys'} or 'terminal.keys' not in self.methods:
            raise AssertionError('Unexpected or unsafe delivery method')
        self.submissions += 1
        keys = args['keys']
        if keys[:2] != ['super+a', 'backspace'] or keys[-1] != 'enter':
            raise AssertionError('Do not submit the previous contents of the editor')
        self.editor = ''.join(' ' if k == 'space' else k for k in keys[2:-1])
        self.before_delivery(self.editor)
        self.sent.append({'terminal':args['terminal'], 'text':self.editor})
        if self.lose_reply:
            raise OSError('lost reply after submission')
        return {'turn': len(self.sent)}


class StagingProcessTests(unittest.TestCase):
    def test_identifies_own_parent_with_empty_caller_path(self):
        with patch.dict(os.environ, PATH=''):
            self.assertTrue(revival._caller_pid(os.getppid()))


class RevivalTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home, self.root = self.base / 'install', self.base / 'project'
        for p in (self.home, self.root):
            p.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, HOME=str(self.base), MAVEN_HOME=str(self.home), MAVEN_ROLE='leader',
                                    HC_TERMINAL_ID='t1', OMP_PROFILE='fixture'))
        self.project, self.task, self.leader, self.partner = (uid() for _ in range(4))
        save_private(self.root, '.maven/project.json', {'schema': 2, 'root': str(self.root), 'project_id': self.project,
                                                       'instance_id': uid(), 'recovery_epoch': uid()})
        from team_home_fixture import configure_addresses
        configure_addresses(self.home, self.root, 'test')
        self.data = {'title': 'Disposable', 'state': 'in_progress', 'added_on': '2026-12-11'}
        with LocalApplication().local(self.root, project_id=self.project) as store:
            local_write(store, store.orient()['token'], 'task', self.data, 'Synthetic assignment', record_id=self.task)
        register_leader(self.home, 'machine', self.project, self.leader)
        self.core = SyntheticCore()
        self.enterContext(patch.object(launch, '_core', lambda expected: nullcontext(self.core) if expected == 'machine' else self.fail('wrong core')))
        self.enterContext(patch.object(launch, '_process_start', side_effect=lambda pid: f'start {pid}'))
        self.caller = 101
        self.enterContext(patch.object(revival, '_caller_pid', side_effect=lambda pid: pid == self.caller))
        self.clock = 10000
        self.enterContext(patch.object(revival.time, 'time', side_effect=lambda: self.clock))
        self.peer(101, 't1', self.leader, 'lead')
        self.peer(103, 't3', self.partner, 'explicit-partner')
        meta = {'partners': [{'session_id': self.partner, 'terminal': 't3'}], 'recurring': {'cadence_seconds': 30, 'stop_at': 10300},
                'required_clis': ['jq']}
        self.d, self.m = case.init_case(self.root, self.project, self.task, 'machine', 'mac', 'fixture', occupied=[],
                                         core=self.core, brief=revival.HEADER + json.dumps(meta) + '\nRead the files.')
        self.worker = self.m['session_id']
        self.peer(102, 't2', self.worker, self.m['name'])
        sessions = self.d / 'sessions'
        sessions.mkdir(mode=0o700)
        native = sessions / ('fixture_' + self.worker + '.jsonl')
        rows = [{'type': 'session', 'id': self.worker, 'cwd': str(self.root)},
                {'type': 'message', 'message': {'role': 'assistant', 'content': [{'type': 'toolCall', 'id': 'ctx',
                 'name': 'maven_context', 'arguments': {'cwd': str(self.root)}}]}},
                {'type': 'message', 'message': {'role': 'toolResult', 'toolName': 'maven_context', 'toolCallId': 'ctx', 'isError': False,
                 'content': [{'type': 'text', 'text': json.dumps({'status': 'consulted', 'team_role': 'worker',
                  'active': {'project_id': self.project, 'root': str(self.root)}})}]}}]
        native.write_text(''.join(json.dumps(row) + '\n' for row in rows)); native.chmod(0o600)
        identity = {'pid': 102, 'start': 'start 102', 'instance': uid()}
        self.m.update(terminal='t2', terminal_created_at=102, launch_argv=['fixture'], state='ready', session_dir=str(sessions),
                      session_file=str(native), observed_name=self.m['name'], omp_environment={'HOME': str(self.base)},
                      fleet_launch=True, start_acknowledged=True, native_identity=identity)
        self.proof = {**identity, 'terminal': 't2', 'profile': 'fixture', 'session_id': self.worker,
                      'session_file': str(native), 'role': 'worker', 'cwd': str(self.root)}
        self.enterContext(patch('tools.fleet_identity.observe', side_effect=lambda pid, **kw: self.proof if pid == 102 else None))
        self.core.rows['t2'].update(name=self.m['name'], argv=['fixture'], labels=launch._labels(self.m))
        case.save_case(self.d, self.m)
        hello = {k: self.m[k] for k in ('schema', *team_work.IDS, 'machine', 'profile', 'cwd', 'terminal', 'observed_name',
                                        'session_file', 'brief_sha256')}
        case.private_create(self.d, 'hello.json', {**hello, 'role': 'worker', 'context_call_id': 'ctx',
                                                  'resolved_clis': {n:'/fixture/'+n for n in self.m['required_clis']}})
        case.private_write_bytes(self.d, 'journal.jsonl', b'')
        def reserved(text):
            attempt = self.journal()['attempts'][-1]
            self.assertEqual((attempt['text'], attempt['result']), (text, 'unknown'))
        self.core.before_delivery = reserved
        self.parser = argparse.ArgumentParser()
        sub = self.parser.add_subparsers(dest='command'); revival.register(sub); team_work.register(sub)
        self.clock += 30

    def test_tool_only_header_preserves_ordinary_verified_leader_scope(self):
        m = dict(self.m)
        scope = revival.stage(self.core, m, 'MAVEN-Team: {"required_clis":["jq"]}\nPractice.')
        self.assertEqual(scope['leader']['session_id'], self.leader)
        self.assertEqual((scope['partners'], scope['recurring']), ([], None))
        self.assertEqual(m['required_clis'], [*launch.REQUIRED_CLIS, 'jq'])

    def peer(self, pid, terminal, session, name):
        self.core.rows[terminal] = {'pid': pid, 'address': terminal, 'created_ms': pid, 'state': 'live',
                                    'status': {'state': 'idle'}, 'foreground': {'pid': pid}, 'turn': 3, 'cwd': str(self.root)}
        scope = self.base / '.agent-collective' / 'fixture'
        (scope / 'names').mkdir(parents=True, exist_ok=True)
        presence = {'v': 2, 'via': 'omp', 'pid': pid, 'sessionId': session, 'callsign': name, 'cwd': str(self.root),
                    'where': {'herdr': {'terminal': terminal}}}
        (scope / f'{pid}.json').write_text(json.dumps(presence))
        (scope / 'names' / name).write_text(json.dumps(presence))

    def journal(self):
        return case.private_read(self.d, revival.FILE)

    def cmd(self, command, *opts):
        args = self.parser.parse_args([command, '--directory', str(self.d), *opts])
        return args.run(args)

    def send(self, to=None, request=None, due=None, no_dialog=True):
        options = ['--confirm-no-dialog'] if no_dialog else []
        if due is not None:
            options.extend(['--due-at', str(due)])
        return self.cmd('revive', '--to', to or self.worker, '--request-id', request or uid(), *options)

    def test_worker_without_presence_can_receive_and_send_by_verified_uuid(self):
        (self.base / '.agent-collective/fixture/102.json').unlink()
        self.assertEqual(self.send()['status'], 'sent')
        self.caller = 102
        with patch.dict(os.environ, HC_TERMINAL_ID='t2', MAVEN_ROLE='worker'):
            self.assertEqual(self.send(self.leader)['status'], 'sent')
        self.assertTrue(self.core.sent[-1]['text'].startswith(f'[agent via herdr from {self.worker}, assignment {self.task}]'))

    def test_absent_unproven_partner_or_sender_still_refused(self):
        scope = self.base / '.agent-collective/fixture'
        (scope / '103.json').unlink()
        self.assertEqual(self.send(self.partner)['outcome'], 'endpoint_unavailable')
        (scope / '101.json').unlink()
        with self.assertRaises(launch.CollectiveError):
            self.send()
        self.assertFalse(self.core.sent)

    def test_release_without_ack_or_replaced_native_worker_cannot_receive(self):
        case.save_case(self.d, {**self.m, 'start_acknowledged': False})
        with self.assertRaisesRegex(case.TeamInputError, 'active'):
            self.send()
        case.save_case(self.d, self.m)
        with patch.dict(self.proof, instance=uid()):
            self.assertEqual(self.send()['outcome'], 'endpoint_unavailable')
        self.assertFalse(self.core.sent)

    def test_no_project_or_case_locks_across_transport_and_pause_survives_ack(self):
        def unlocked(method, terminal):
            with patch('tools.coordination.LOCK_TIMEOUT', 0), case.case_lock(self.d.parent, timeout=0), \
                    case.case_lock(self.d, timeout=0), project_binding_lock(self.home, self.root, shared=False):
                if method == 'terminal.keys':
                    self.assertEqual(self.journal()['attempts'][-1]['result'], 'unknown')
            if method == 'terminal.keys':
                self.assertEqual(self.cmd('pause-revivals')['status'], 'paused')
        self.core.on_call = unlocked
        self.assertEqual(self.send()['status'], 'sent')
        self.assertEqual(self.send()['outcome'], 'paused')
        self.assertEqual(self.journal()['notice'], 'paused')
        self.assertEqual(len(self.core.sent), 1)

    def test_changed_active_task_during_preflight_cannot_reserve(self):
        def change(method, terminal):
            if terminal == 't2':
                self.core.on_call = None
                with LocalApplication().local(self.root, project_id=self.project) as store:
                    token = store.inventory()['token']
                    task = store.lookup(self.task, token)['record']['data']
                    local_write(store, token, 'task', {**task, 'title': 'Reassigned'}, 'Synthetic edit', record_id=self.task)
        self.core.on_call = change
        with self.assertRaisesRegex(case.TeamInputError, 'task'):
            self.send()
        self.assertEqual((self.journal()['attempts'], self.core.sent), ([], []))

    def test_hold_during_observation_stops_input_even_after_release(self):
        def intervene(method, terminal):
            if terminal == 't2':
                self.core.on_call = None
                with case.case_lock(self.d.parent):
                    # A complete hold/release intervened before the final observation.
                    case.private_create(self.d.parent, self.d.name + '.exit-holds.json',
                                        dict(assignment_id=self.task, session_id=self.d.name, revision=2, sources=[]))
        self.core.on_call = intervene
        with self.assertRaisesRegex(case.TeamInputError, 'holds'):
            self.send()
        self.assertEqual((self.journal()['attempts'], self.core.sent), ([], []))

    def test_busy_before_reservation_neither_sends_nor_spends_an_attempt(self):
        with patch.object(case, 'case_lock', side_effect=CoordinationBusy('busy')):
            self.assertEqual(self.send()['error'], 'worker_case_busy')
        self.assertEqual((self.journal()['attempts'], self.core.sent), ([], []))

    def test_later_turn_and_changed_launch_cannot_inherit_preflight(self):
        gets = 0
        def change(method, terminal):
            nonlocal gets
            if method == 'terminal.get' and terminal == 't2':
                gets += 1
                if gets == 2:
                    self.core.rows['t2']['turn'] += 1
                elif gets == 4:
                    case.save_case(self.d, {**self.m, 'launch_id': uid()})
        self.core.on_call = change
        self.assertEqual(self.send()['outcome'], 'endpoint_unavailable')
        with self.assertRaisesRegex(case.TeamInputError, 'launch'):
            self.send()
        self.assertEqual((len(self.journal()['attempts']), self.core.sent), (1, []))

    def test_busy_during_receipt_leaves_durable_unknown_for_all_request_ids(self):
        request = uid()
        lock = case.case_lock
        def contend(directory):
            if self.core.sent:
                raise CoordinationBusy('busy')
            return lock(directory)
        with patch.object(case, 'case_lock', side_effect=contend):
            self.assertEqual(self.send(request=request)['status'], 'unknown')
        self.assertTrue(self.send(request=request)['duplicate_request'])
        self.assertEqual(self.send()['outcome'], 'unknown')
        self.assertEqual(self.journal()['attempts'][0]['result'], 'unknown')
        self.assertEqual(len(self.core.sent), 1)

    def test_shared_limit_literal_prefix_and_checkin_notice(self):
        self.assertEqual(self.send()['status'], 'sent')
        expected = f'[agent via herdr from lead, assignment {self.task}] '
        self.assertTrue(self.core.sent[0]['text'].startswith(expected))
        self.caller = 103
        with patch.dict(os.environ, HC_TERMINAL_ID='t3', MAVEN_ROLE='outsider-label'):
            sent = self.send()
        self.assertEqual((sent['status'], sent['owner_authority']), ('sent', False))
        self.assertTrue(self.core.sent[1]['text'].startswith(f'[agent via herdr from explicit-partner, assignment {self.task}] '))
        self.caller = 101
        third = self.send(self.partner)
        self.assertEqual((third['status'], third['outcome'], third['used'], self.core.submissions), ('blocked', 'limit', 2, 2))
        self.assertEqual(case.private_read(self.d, revival.FILE)['notice'], 'limit')
        checkin = self.cmd('checkin')['revival']
        self.assertIn('file check-in', checkin['leader_action']); self.assertEqual(checkin['outcomes'], ['sent', 'sent'])
        self.assertIn(revival.FILE, team_close._files(self.d, self.m, []))

    def test_no_fallback_to_legacy_paste_or_input_without_dialog_check(self):
        self.core.methods = {'terminal.get', 'terminal.send'}
        result = self.send(self.partner)
        self.assertEqual((result['status'], result['outcome'], self.core.sent), ('blocked', 'file_only', []))
        self.assertEqual(Path(result['notice_file']), self.d / revival.FILE)
        self.assertEqual(self.cmd('checkin')['revival']['notice'], 'file_only')
        self.core.methods.add('terminal.keys')
        self.assertEqual(self.send(no_dialog=False)['outcome'], 'file_only')
        self.assertFalse(self.core.sent)

    def test_untrusted_sender_unnamed_recipient_and_modified_staged_metadata(self):
        with self.assertRaisesRegex(case.TeamInputError, 'Recipient'):
            self.send(uid())
        self.caller = 199
        with patch.dict(os.environ, MAVEN_ROLE='leader', HC_TERMINAL_ID='t1'), self.assertRaisesRegex(case.TeamInputError, 'invocation'):
            self.send()
        with patch.dict(os.environ, HC_TERMINAL_ID='t99'), self.assertRaisesRegex(case.TeamInputError, 'Sender'):
            self.send()
        self.caller = 101
        m = case.load_case(self.d); m['revival_scope']['partners'][0]['session_id'] = uid(); case.save_case(self.d, m)
        with self.assertRaisesRegex(case.TeamInputError, 'claims'):
            self.send(self.partner)
        self.assertEqual((self.journal()['attempts'], self.core.sent), ([], []))

    def test_busy_or_reported_dialog_never_types(self):
        self.core.rows['t2']['status']['state'] = 'working'
        self.assertEqual(self.send()['outcome'], 'not_idle'); self.assertEqual(self.core.submissions, 0)
        self.core.rows['t2']['status'] = {'state': 'idle', 'kind': 'permission'}
        self.assertEqual(self.send()['outcome'], 'not_idle'); self.assertEqual(self.core.sent, [])

    def test_prepopulated_composer_submits_only_the_fixed_notice_to_the_bound_recipient(self):
        self.core.editor = '/callsign not-authorized'
        self.assertEqual(self.send(self.partner)['outcome'], 'sent')
        self.assertEqual(self.core.sent, [{'terminal':'t3', 'text':self.journal()['attempts'][0]['text']}])
        self.assertNotIn('not-authorized', self.core.editor)
        self.assertIn(f'.maven/team/{self.task}/{self.worker}', self.core.editor)

    def test_uncertain_and_duplicate_requests_never_send_again(self):
        self.core.lose_reply = True
        req = uid()
        self.assertEqual(self.send(request=req)['status'], 'unknown')
        self.assertTrue(self.send(request=req)['duplicate_request'])
        self.assertEqual(self.send(request=uid())['status'], 'unknown')
        self.assertEqual((len(self.core.sent), self.cmd('checkin')['revival']['outcomes']), (1, ['unknown']))

    def test_due_worker_self_notice_sticky_pause_and_frozen_assignment(self):
        self.caller = 102; self.clock -= 1
        with patch.dict(os.environ, HC_TERMINAL_ID='t2', MAVEN_ROLE='worker'):
            with self.assertRaisesRegex(case.TeamInputError, 'not due'):
                self.send(due=10030)
            self.clock += 1
            self.assertEqual(self.send(due=10030)['outcome'], 'file_only')
            self.assertTrue(self.journal()['last_cue']['text'].startswith(f"[agent via herdr from {self.m['name']}, assignment {self.task}]"))
            self.cmd('pause-revivals'); self.clock += 60
            self.assertEqual(self.send(due=self.clock)['outcome'], 'paused')
            self.assertEqual(self.journal()['last_cue']['due_at'], 10030)
        self.caller = 101
        case.private_create(self.d, 'report.json', {})
        with self.assertRaisesRegex(case.TeamInputError, 'active'):
            self.send()

    def test_recurring_worker_can_begin_three_cycles_without_spending_revival_budget(self):
        self.caller = 102
        with patch.dict(os.environ, HC_TERMINAL_ID='t2', MAVEN_ROLE='worker'):
            for due in (10030, 10060, 10090):
                self.clock = due
                self.assertEqual(self.send(due=due)['outcome'], 'file_only')
                self.assertEqual(self.send(due=due)['outcome'], 'cycle_already_used')
            with self.assertRaisesRegex(case.TeamInputError, 'stale'):
                self.send(due=10030)
        self.caller = 101
        summary = self.cmd('checkin')['revival']
        self.assertEqual((summary['used'], summary['last_cue']['due_at'], summary['next_cue_at']), (0, 10090, 10120))
        self.assertFalse(self.core.sent)
        self.assertEqual(self.send()['status'], 'sent'); self.assertEqual(self.send()['status'], 'sent')
        self.assertEqual(self.send()['outcome'], 'limit')

    def test_uncertain_self_cue_is_not_retried_in_a_new_slot(self):
        # A prior journal can contain an uncertain timed submission. Do not
        # downgrade or reissue it after updating to a core with file-only cues.
        self.caller = 102
        with patch.dict(os.environ, HC_TERMINAL_ID='t2', MAVEN_ROLE='worker'):
            self.assertEqual(self.send(due=self.clock)['outcome'], 'file_only')
            journal = self.journal()
            journal['last_cue']['result'] = 'unknown'
            case.private_write(self.d, revival.FILE, journal)
            self.clock += 30
            self.assertEqual(self.send(due=self.clock)['outcome'], 'unknown')
        self.assertFalse(self.core.sent)

    def test_foreground_change_at_final_observation_never_types(self):
        observed = revival._observed
        def changing(call, directory, manifest, session, **opts):
            result = observed(call, directory, manifest, session, **opts)
            if session == self.worker:
                self.core.rows['t2']['foreground']['pid'] += 1
            return result
        with patch.object(revival, '_observed', side_effect=changing):
            self.assertEqual(self.send()['outcome'], 'endpoint_unavailable')
        self.assertFalse(self.core.sent)

    def test_unknown_foreground_and_stopped_task_refuse_before_delivery(self):
        self.core.rows['t2']['foreground'] = None
        self.assertEqual(self.send()['outcome'], 'input_unknown')
        with LocalApplication().local(self.root, project_id=self.project) as store:
            token = store.inventory()['token']
            task = store.lookup(self.task, token)['record']['data']
            local_write(store, token, 'task', {**task, 'state': 'blocked'}, 'Synthetic pause', record_id=self.task)
        with self.assertRaisesRegex(case.TeamInputError, 'not in progress'):
            self.send()
        self.assertEqual(self.core.submissions, 0)

    def test_handover_back_to_same_uuid_never_restores_input_authority(self):
        successor = uid()
        handover(self.home, 'machine', self.project, self.leader, successor)
        handover(self.home, 'machine', self.project, successor, self.leader)
        with self.assertRaisesRegex(case.TeamInputError, 'leader seat'):
            self.send()
        self.assertFalse(self.core.sent)
        self.assertEqual(self.journal()['attempts'], [])

    def test_shell_root_is_not_the_foreground_leader(self):
        self.core.rows['t1'].update(pid=900, cwd=str(self.base), foreground={'pid': 101, 'cwd': str(self.root)})
        self.caller = 102
        with patch.dict(os.environ, HC_TERMINAL_ID='t2', MAVEN_ROLE='worker'):
            self.assertEqual(self.send(self.leader)['status'], 'sent')
            self.core.rows['t1']['foreground']['pid'] = 900
            self.assertEqual(self.send(self.leader)['outcome'], 'endpoint_unavailable')
        self.assertEqual([item['terminal'] for item in self.core.sent], ['t1'])

    def test_replaced_endpoint_and_leader_handover_do_not_inherit_membership(self):
        self.core.rows['t3']['created_ms'] += 1
        self.assertEqual(self.send(self.partner)['outcome'], 'endpoint_unavailable')
        handover(self.home, 'machine', self.project, self.leader, uid())
        with self.assertRaisesRegex(case.TeamInputError, 'leader seat'):
            self.send()
        self.assertFalse(self.core.sent)

    def test_completed_concurrent_send_invalidates_preflight(self):
        def intervene(method, terminal):
            if terminal == 't2':
                self.core.on_call = None
                self.assertEqual(self.send()['status'], 'sent')
        self.core.on_call = intervene
        with self.assertRaisesRegex(case.TeamInputError, 'journal changed'):
            self.send()
        self.assertEqual((len(self.core.sent), len(self.journal()['attempts'])), (1, 1))

    def test_concurrent_callers_cannot_exceed_shared_budget(self):
        self.assertEqual(self.send()['outcome'], 'sent')
        request = uid()
        started, release = Event(), Event()
        check = self.core.before_delivery
        def in_flight(text):
            check(text)
            started.set()
            self.assertTrue(release.wait(5))
        self.core.before_delivery = in_flight
        with ThreadPoolExecutor(max_workers=3) as pool:
            second = pool.submit(self.send, request=request)
            try:
                self.assertTrue(started.wait(5))
                duplicate = pool.submit(self.send, request=request)
                other = pool.submit(self.send)
                self.assertTrue(duplicate.result(timeout=3)['duplicate_request'])
                self.assertEqual(other.result(timeout=3)['outcome'], 'unknown')
            finally:
                release.set()
            self.assertEqual(second.result(timeout=3)['outcome'], 'sent')
        self.assertEqual(self.send()['outcome'], 'limit')
        self.assertEqual(len(self.core.sent), 2)

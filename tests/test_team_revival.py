"""Disposable local assignments; the only Herdr here is an in-process protocol fixture."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from tools import team_case as case, team_close, team_launch as launch, team_revival as revival, team_work
from tools.address_local import handover, register_leader
from tools.memory.boundary import save_private
from tools.reconcile import local_write
from tools.turn_memory import LocalApplication


def uid():
    return str(uuid4())


class SyntheticCore:
    methods = {'terminal.get', 'terminal.send', revival.ATOMIC_METHOD}
    features = frozenset()  # Today's core: idle is not proof of an empty prompt.

    def __init__(self):
        self.rows = {}
        self.sessions = {}
        self.sent = []
        self.submissions = 0
        self.input = 'empty'
        self.lose_reply = False

    def __call__(self, method, **args):
        row = self.rows[args['terminal']]
        if method == 'terminal.get':
            return deepcopy(row)
        if method != revival.ATOMIC_METHOD or set(args) != {'expected', 'expires_at', 'request_id', 'caller', 'terminal', 'text'}:
            raise AssertionError('Unexpected or unsafe delivery method')
        if revival.ATOMIC_IDLE not in self.features:
            raise AssertionError('Legacy Herdr send would wait on drafts')
        self.submissions += 1
        live = {'created_ms': row['created_ms'], 'pid': row['pid'], 'start': f"start {row['pid']}",
                'session_id': self.sessions[args['terminal']], 'profile': 'fixture'}
        if args['expected'] != live or args['expires_at'] is not None and revival.time.time() >= args['expires_at']:
            raise launch.CoreError('precondition_failed')
        if self.input != 'empty' or row['status']['state'] != 'idle':
            raise launch.CoreError('blocked')  # Refuse at delivery, even AFTER an idle observation.
        self.before_delivery(args['request_id'])
        self.sent.append(dict(args))
        if self.lose_reply:
            raise OSError('lost reply after submission')
        return {'sent': True, 'request_id': args['request_id'], 'session_id': live['session_id'], 'turn': len(self.sent)}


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
        self.m.update(terminal='t2', terminal_created_at=102, launch_argv=['fixture'], state='ready', session_dir=str(sessions),
                      session_file=str(native), observed_name=self.m['name'], omp_environment={'HOME': str(self.base)})
        self.core.rows['t2'].update(name=self.m['name'], argv=['fixture'], labels=launch._labels(self.m))
        case.save_case(self.d, self.m)
        hello = {k: self.m[k] for k in ('schema', *team_work.IDS, 'machine', 'profile', 'cwd', 'terminal', 'observed_name',
                                        'session_file', 'brief_sha256')}
        case.private_create(self.d, 'hello.json', {**hello, 'role': 'worker', 'context_call_id': 'ctx',
                                                  'resolved_clis': {n:'/fixture/'+n for n in self.m['required_clis']}})
        case.private_write_bytes(self.d, 'journal.jsonl', b'')
        def reserved(request):
            journal = self.journal()
            receipts = [*journal['attempts'], journal['last_cue']]
            self.assertEqual([a['result'] for a in receipts if a and a['request_id'] == request], ['unknown'])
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
        self.core.sessions[terminal] = session
        self.core.rows[terminal] = {'pid': pid, 'address': terminal, 'created_ms': pid, 'state': 'live',
                                    'status': {'state': 'idle'}, 'foreground': {'pid': pid}, 'cwd': str(self.root)}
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

    def send(self, to=None, request=None, due=None):
        options = [] if due is None else ['--due-at', str(due)]
        return self.cmd('revive', '--to', to or self.worker, '--request-id', request or uid(), *options)

    def test_shared_limit_literal_prefix_and_checkin_notice(self):
        self.core.features = {revival.ATOMIC_IDLE}
        self.assertEqual(self.send()['status'], 'sent')
        expected = f'[agent via Herdr: lead, assignment {self.task}] '
        self.assertTrue(self.core.sent[0]['text'].startswith(expected))
        self.caller = 103
        with patch.dict(os.environ, HC_TERMINAL_ID='t3', MAVEN_ROLE='outsider-label'):
            sent = self.send()
        self.assertEqual((sent['status'], sent['owner_authority']), ('sent', False))
        self.assertTrue(self.core.sent[1]['text'].startswith(f'[agent via Herdr: explicit-partner, assignment {self.task}] '))
        self.caller = 101
        third = self.send(self.partner)
        self.assertEqual((third['status'], third['outcome'], third['used'], self.core.submissions), ('blocked', 'limit', 2, 2))
        self.assertEqual(case.private_read(self.d, revival.FILE)['notice'], 'limit')
        checkin = self.cmd('checkin')['revival']
        self.assertIn('file check-in', checkin['leader_action']); self.assertEqual(checkin['outcomes'], ['sent', 'sent'])
        self.assertIn(revival.FILE, team_close._files(self.d, self.m, []))

    def test_no_invented_capability_or_send_on_current_core(self):
        self.core.methods = {'terminal.get', 'terminal.send'}
        result = self.send(self.partner)
        self.assertEqual((result['status'], result['outcome'], self.core.sent), ('blocked', 'file_only', []))
        self.assertEqual(Path(result['notice_file']), self.d / revival.FILE)
        self.assertEqual(self.cmd('checkin')['revival']['notice'], 'file_only')
        self.core.features = {revival.ATOMIC_IDLE}  # A feature name without its guarded method cannot enable legacy send.
        self.assertEqual(self.send()['outcome'], 'file_only')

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

    def test_busy_and_dialog_opened_after_inspection_never_paste(self):
        self.core.features = {revival.ATOMIC_IDLE}
        self.core.rows['t2']['status']['state'] = 'working'
        self.assertEqual(self.send()['outcome'], 'not_idle'); self.assertEqual(self.core.submissions, 0)
        self.core.rows['t2']['status']['state'] = 'idle'; self.core.input = 'dialog'
        self.assertEqual(self.send()['outcome'], 'input_refused'); self.assertEqual(self.core.sent, [])

    def test_draft_and_unknown_input_are_not_queued(self):
        self.core.features = {revival.ATOMIC_IDLE}
        for state in ('draft', 'unknown'):
            self.core.input = state
            self.assertEqual(self.send()['outcome'], 'input_refused')
        self.core.input = 'empty'
        self.assertFalse(self.core.sent)

    def test_uncertain_and_duplicate_requests_never_send_again(self):
        self.core.features = {revival.ATOMIC_IDLE}; self.core.lose_reply = True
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
            self.assertTrue(self.journal()['last_cue']['text'].startswith(f"[agent via Herdr: {self.m['name']}, assignment {self.task}]"))
            self.cmd('pause-revivals'); self.clock += 60
            self.assertEqual(self.send(due=self.clock)['outcome'], 'paused')
            self.assertEqual(self.journal()['last_cue']['due_at'], 10030)
        self.caller = 101
        case.private_create(self.d, 'report.json', {})
        with self.assertRaisesRegex(case.TeamInputError, 'active'):
            self.send()

    def test_recurring_worker_can_begin_three_cycles_without_spending_revival_budget(self):
        self.core.features = {revival.ATOMIC_IDLE}
        self.caller = 102
        with patch.dict(os.environ, HC_TERMINAL_ID='t2', MAVEN_ROLE='worker'):
            for due in (10030, 10060, 10090):
                self.clock = due
                self.assertEqual(self.send(due=due)['status'], 'sent')
                self.assertEqual(self.send(due=due)['outcome'], 'cycle_already_used')
            with self.assertRaisesRegex(case.TeamInputError, 'stale'):
                self.send(due=10030)
        self.caller = 101
        summary = self.cmd('checkin')['revival']
        self.assertEqual((summary['used'], summary['last_cue']['due_at'], summary['next_cue_at']), (0, 10090, 10120))
        self.assertEqual(len(self.core.sent), 3)
        self.assertEqual(self.send()['status'], 'sent'); self.assertEqual(self.send()['status'], 'sent')
        self.assertEqual(self.send()['outcome'], 'limit')

    def test_uncertain_self_cue_is_not_retried_in_a_new_slot(self):
        self.core.features = {revival.ATOMIC_IDLE}
        self.core.lose_reply = True
        self.caller = 102
        with patch.dict(os.environ, HC_TERMINAL_ID='t2', MAVEN_ROLE='worker'):
            self.assertEqual(self.send(due=self.clock)['outcome'], 'unknown')
            self.clock += 30
            self.assertEqual(self.send(due=self.clock)['outcome'], 'unknown')
        self.assertEqual(len(self.core.sent), 1)

    def test_session_replaced_between_observation_and_guarded_submission(self):
        self.core.features = {revival.ATOMIC_IDLE}
        self.core.sessions['t2'] = uid()  # Old observation still matches; actual recipient at submission does not.
        self.assertEqual(self.send()['outcome'], 'input_refused')
        self.assertFalse(self.core.sent)

    def test_unknown_foreground_and_stopped_task_refuse_before_delivery(self):
        self.core.features = {revival.ATOMIC_IDLE}
        self.core.rows['t2']['foreground'] = None
        self.assertEqual(self.send()['outcome'], 'input_unknown')
        with LocalApplication().local(self.root, project_id=self.project) as store:
            token = store.inventory()['token']
            task = store.lookup(self.task, token)['record']['data']
            local_write(store, token, 'task', {**task, 'state': 'blocked'}, 'Synthetic pause', record_id=self.task)
        with self.assertRaisesRegex(case.TeamInputError, 'not in progress'):
            self.send()
        self.assertEqual(self.core.submissions, 0)

    def test_replaced_endpoint_and_leader_handover_do_not_inherit_membership(self):
        self.core.rows['t3']['created_ms'] += 1
        self.assertEqual(self.send(self.partner)['outcome'], 'endpoint_unavailable')
        handover(self.home, 'machine', self.project, self.leader, uid())
        with self.assertRaisesRegex(case.TeamInputError, 'leader seat'):
            self.send()
        self.assertFalse(self.core.sent)

    def test_concurrent_callers_cannot_exceed_shared_budget(self):
        self.core.features = {revival.ATOMIC_IDLE}
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda _: self.send()['outcome'], range(3)))
        self.assertCountEqual(results, ['sent', 'sent', 'limit'])
        self.assertEqual(len(self.core.sent), 2)

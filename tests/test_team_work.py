"""Offline synthetic worker/leader cases. Never open a live transcript or invoke hc/omp."""
import argparse
from copy import deepcopy
from contextlib import redirect_stdout
import hashlib
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import shlex
from subprocess import CompletedProcess, PIPE, Popen
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from tools import team_case, team_cli, team_proposals, team_work as work
from tools.coordination import project_binding_lock
from tools.memory.boundary import save_private
from tools.reconcile import local_write
from tools.turn_memory import LocalApplication


def uid():
    return str(uuid4())


def payload(doc):
    return (json.dumps(doc) + '\n').encode()


class _WorkerCase(unittest.TestCase):
    route = None

    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = base / 'synthetic project'
        self.home = base / 'install'
        for path in (self.root, self.home):
            path.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, HOME=str(base), MAVEN_HOME=str(self.home), MAVEN_ROLE='leader',
                                    AWS_EC2_METADATA_DISABLED='true'))
        project, task = uid(), uid()
        save_private(self.root, '.maven/project.json', dict(schema=2, root=str(self.root), project_id=project,
                                                           instance_id=uid(), recovery_epoch=uid()))
        with LocalApplication().local(self.root, project_id=project) as store:
            local_write(store, store.orient()['token'], 'task', {'title': 'Practice', 'state': 'in_progress',
                        'added_on': '2026-12-11'}, 'Synthetic assignment', record_id=task)
        from team_home_fixture import configure_addresses
        configure_addresses(self.home, self.root, 'demo')
        self.directory, self.m = team_case.init_case(self.root, project, task, 'work-node', 'wrk', 'fixture', occupied=[],
                                                     brief='MAVEN-Team: {"required_clis":["fixture-review"]}\nOnly synthetic test files.',
                                                     route=self.route)
        self.session_file = base / ('2026-12-11_' + self.m['session_id'] + '.jsonl')
        self.m.update(state='launched', terminal='t4', terminal_created_at=23, fleet_launch=True)
        team_case.save_case(self.directory, self.m)
        self.base = {'schema': 1, **{key: self.m[key] for key in work.IDS}}
        self.obs = {'terminal': 't4', 'session_file': str(self.session_file), 'observed_name': self.m['name'],
                    'pid': 12345, 'start': 'worker process start', 'instance': uid()}
        self.observe = self.enterContext(patch('tools.team_launch.worker_observation', return_value=self.obs))
        self.bin = base / 'worker bins'
        self.bin.mkdir()
        self.commands = ('hc', 'herdr-app', 'agy' if self.route else 'omp', 'maven-fleet', 'fixture-review')
        for name in self.commands:
            (self.bin / name).touch(mode=0o700)
        self.enterContext(patch.dict(os.environ, MAVEN_ROLE='worker', MAVEN_TEAM_DIRECTORY=str(self.directory),
                                    HC_TERMINAL_ID='t4', MAVEN_PROPOSAL_DIR=str(self.directory), PATH=str(self.bin)))
        self.run_hc = self.enterContext(patch.object(work.subprocess, 'run', side_effect=AssertionError('no live commands')))
        self.parser = argparse.ArgumentParser()
        work.register(self.parser.add_subparsers())

    def cmd(self, action, doc=None, *options, directory=None):
        args = self.parser.parse_args([action, '--directory', str(directory or self.directory), *options])
        data = payload(doc) if doc is not None else b''
        with patch.object(sys, 'stdin', SimpleNamespace(buffer=BytesIO(data))):
            return args.run(args)

    def entries(self, *, bridge=False, receipt=False, call_id='call-1'):
        name = 'bash' if bridge else 'mcp__maven_context'
        args = {'command': 'mcp__maven_context ' + shlex.quote(str(self.root))} if bridge else {'cwd': str(self.root)}
        context = {'status': 'consulted', 'team_role': 'worker', 'active': {'root': str(self.root),
                   'project_id': self.m['project_id'], 'brief': 'private context must not be copied'}}
        if receipt:
            if bridge:
                args['command'] += ' --view receipt'
            else:
                args['view'] = 'receipt'
            context = {'status': 'partial', 'team_role': 'worker', 'project_id': self.m['project_id'],
                       'root_sha256': hashlib.sha256(str(self.root).encode()).hexdigest()}
        return [{'type': 'session', 'version': 3, 'cwd': str(self.root), 'id': self.m['session_id']},
                {'type': 'message', 'id': 'message-' + call_id, 'message': {'role': 'assistant', 'content': [{'type': 'thinking',
                 'thinking': 'not public testimony'}, {'type': 'toolCall', 'id': call_id, 'name': name, 'arguments': args}]}},
                {'type': 'message', 'id': 'result-' + call_id, 'message': {'role': 'toolResult', 'toolName': name, 'toolCallId': call_id,
                 'isError': False, 'content': [{'type': 'text', 'text': json.dumps(context)}]}}]

    def transcript(self, rows):
        self.session_file.write_bytes(b''.join(map(payload, rows)))
        self.session_file.chmod(0o600)

    def finish(self, *paths, summary='Delivered the fixture.'):
        options = [flag for path in paths for flag in ('--output', path)]
        return self.cmd('report', None, '--summary', summary, *options)

    def operation(self, ident, name, args, text='Written', *, error=False):
        return [{'type': 'message', 'id': 'message-' + ident, 'message': {'role': 'assistant', 'content': [
                    {'type': 'toolCall', 'id': ident, 'name': name, 'arguments': args}]}},
                {'type': 'message', 'id': 'result-' + ident, 'message': {'role': 'toolResult', 'toolName': name,
                    'toolCallId': ident, 'isError': error, 'content': [{'type': 'text', 'text': text}]}}]

    def append(self, *rows):
        with self.session_file.open('ab') as out:
            for row in rows:
                out.write(payload(row))

    def start(self):
        self.transcript(self.entries() + [
            {'type': 'message', 'id': 'turn-owner', 'message': {'role': 'user', 'content': 'Check the fixture.'}},
            {'type': 'message', 'id': 'call-only-turn', 'message': {'role': 'assistant', 'content': [
                {'type': 'toolCall', 'id': 'call-review', 'name': 'read', 'arguments': {'path': 'fixture-result'}}]}},
            {'type': 'message', 'id': 'result-review', 'message': {'role': 'toolResult', 'toolName': 'read',
             'toolCallId': 'call-review', 'isError': False, 'content': [{'type': 'text', 'text': 'some-result-text'}]}}])
        self.assertEqual(self.cmd('hello')['status'], 'hello')
        self.release()
        self.assertEqual(self.cmd('hello', None, '--wait-ready')['status'], 'ready')
        self.m = team_case.load_case(self.directory)

    def release(self):
        self.m = team_case.load_case(self.directory)
        self.m.update(state='ready', session_file=str(self.session_file), observed_name=self.obs['observed_name'])
        team_case.save_case(self.directory, self.m)

    def event(self, **kw):
        return {**self.base, 'event_id': uid(), 'scope': self.m['assignment_id'], 'actor': 'worker', 'kind': 'action',
                'operation': 'Checked the synthetic output.', 'operation_id': 'call-review', 'status': 'confirmed',
                'outputs': [], 'proposals': [], **kw}

    def report(self, **kw):
        return {**self.base, 'verdict': 'complete', 'summary': 'Synthetic output reviewed.', 'sources': ['receipt-7'],
                'observations': ['Receipt was present.'], 'inferences': [], 'open_questions': [], 'actions': [],
                'decisions': [], 'owner_workflows': [], 'proposals': [], 'outputs': [], **kw}


class AntigravityEvidenceTests(_WorkerCase):
    route = {'id': 'synthetic', 'harness': 'agy', 'provider': 'google', 'account': 'fixture', 'pool': 'synthetic',
             'model': 'fixture', 'effort': None, 'profile': 'fixture',
             'executable': '/synthetic/agy', 'proof': 'c' * 64}

    def setUp(self):
        super().setUp()
        from tools.fleet_agy_history import record
        conversation = uid()
        brain = self.home / 'brain'
        self.session_file = brain / conversation / '.system_generated/logs/transcript.jsonl'
        self.session_file.parent.mkdir(parents=True)
        self.transcript([{'native': 'synthetic'}])
        self.obs.update(conversation_id=conversation, session_file=str(self.session_file), observed_name=None)
        self.m.update(session_dir=str(brain), launch_id=uid())
        team_case.save_case(self.directory, self.m)
        common = {'conversationId': conversation, 'rootConversationId': conversation, 'cwd': str(self.root),
                  'transcriptPath': str(self.session_file), 'lastUserInput': 'private prompt'}
        record(self.directory, self.m, common | {'hookEventName': 'SessionStart'})
        result = {'status': 'consulted', 'team_role': 'worker', 'project_id': self.m['project_id'],
                  'root_sha256': hashlib.sha256(str(self.root).encode()).hexdigest()}
        for step, call, output in [(1, {'id': 'context', 'name': 'mcp_maven_maven_context',
                                        'args': {'cwd': str(self.root), 'view': 'receipt',
                                                 'toolSummary': 'Load worker receipt'}}, json.dumps(result)),
                                   (2, {'id': 'call-review', 'name': 'read_file', 'args': {'Path': 'fixture'}}, 'sensitive result')]:
            event = common | {'toolCall': call, 'stepIdx': step}
            record(self.directory, self.m, event | {'hookEventName': 'PreToolUse'})
            record(self.directory, self.m, event | {'hookEventName': 'PostToolUse', 'result': output})

    def native_tool(self, step, ident, name, args, *, result='Written', error=''):
        from tools.fleet_agy_history import record
        event = {'conversationId': self.m['conversation_id'], 'rootConversationId': self.m['conversation_id'],
                 'cwd': str(self.root), 'transcriptPath': str(self.session_file), 'stepIdx': step,
                 'toolCall': {'id': ident, 'name': name, 'args': args}}
        record(self.directory, self.m, event | {'hookEventName': 'PreToolUse'})
        if result is not None:
            record(self.directory, self.m, event | {'hookEventName': 'PostToolUse', 'error': error, 'result': result})

    def test_summary_uses_authenticated_native_tools_not_current_report(self):
        self.assertEqual(self.cmd('hello')['status'], 'hello')
        self.release()
        self.assertEqual(self.cmd('hello', None, '--wait-ready')['status'], 'ready')
        (self.root / 'example').write_bytes(b'private contents')
        (self.root / 'fix').write_bytes(b'fixed')
        self.native_tool(3, 'actual-write', 'write_to_file', {'TargetFile': str(self.root / 'example'),
                         'CodeContent': 'private contents', 'Overwrite': True, 'toolSummary': 'not a journal operation'})
        self.native_tool(4, 'actual-edit', 'replace_file_content', {'TargetFile': str(self.root / 'fix'),
                         'ReplacementContent': 'fixed'}, result='Updated')
        self.native_tool(5, 'report', 'run_command', {'CommandLine':
                         'maven-fleet report --directory "$MAVEN_TEAM_DIRECTORY" --summary "Delivered the fixture."'}, result=None)
        self.assertEqual(self.finish(), {'status': 'reported', 'verdict': 'complete'})
        page = self.cmd('checkin')
        self.assertEqual([e['operation_id'] for e in page['journal']], ['actual-write', 'actual-edit'])
        self.assertEqual(page['report']['outputs'], [{'path': path, 'sha256': hashlib.sha256(content).hexdigest()}
                         for path, content in [('example', b'private contents'), ('fix', b'fixed')]])
        self.assertNotIn('private contents', json.dumps(page))

    def test_native_failure_never_confirms_an_existing_file(self):
        self.assertEqual(self.cmd('hello')['status'], 'hello')
        self.release()
        self.assertEqual(self.cmd('hello', None, '--wait-ready')['status'], 'ready')
        (self.root / 'fixture').touch()
        self.native_tool(3, 'failed-write', 'write_file', {'Path': 'fixture', 'Content': ''}, error='private refusal')
        result = self.finish('fixture')
        self.assertEqual(result['status'], 'blocked')
        self.assertIn('journal-ids', result['next_action'])
        self.assertNotIn('private refusal', json.dumps(result))
        self.assertEqual((self.directory / 'journal.jsonl').read_bytes(), b'')
        self.assertFalse((self.directory / 'report.json').exists())

    def test_native_receipt_acknowledgement_and_handback(self):
        with patch.object(work, '_session_stream', side_effect=AssertionError('not OMP')):
            self.assertEqual(self.cmd('hello')['status'], 'hello')
            self.release()
            self.assertEqual(self.m['conversation_id'], self.obs['conversation_id'])
            self.assertNotEqual(self.m['session_id'], self.m['conversation_id'])
            self.assertEqual(self.cmd('journal-ids')['status'], 'blocked')
            self.assertEqual(self.cmd('hello', None, '--wait-ready')['status'], 'ready')
            listing = self.cmd('journal-ids')
            self.assertEqual(listing['operations'], [
                {'operation_id': 'context', 'role': 'tool', 'tool_name': 'mcp_maven_maven_context'},
                {'operation_id': 'call-review', 'role': 'tool', 'tool_name': 'read_file'}])
            for extra in ({'actor': 'owner'}, {'kind': 'owner_decision'}, {'approval_excerpt': 'yes'},
                          {'operation_id': 'invented'}, {'owner_workflow_id': uid()}):
                self.assertEqual(self.cmd('journal', self.event(**extra))['status'], 'blocked')
            event = self.event()
            self.assertEqual(self.cmd('journal', event)['status'], 'journaled')
            report = self.report(actions=[event['event_id']])
            with patch.dict(self.obs, conversation_id=uid()):
                self.assertEqual(self.cmd('report', report)['status'], 'blocked')
            self.assertEqual(self.cmd('report', report)['status'], 'reported')
            page = self.cmd('checkin')
            self.assertEqual(page['hello']['conversation_id'], self.obs['conversation_id'])
            self.assertEqual(page['report_publication']['status'], 'published')
            self.assertNotIn('sensitive result', json.dumps(page))

    def test_live_observation_must_match_hook_root_and_transcript(self):
        for change in ({'conversation_id': uid()}, {'session_file': str(self.root / 'other.jsonl')}):
            with patch.dict(self.obs, change):
                self.assertEqual(self.cmd('hello')['status'], 'blocked')
        self.assertNotIn('conversation_id', team_case.load_case(self.directory))
        self.assertFalse((self.directory / 'hello.json').exists())


class WorkerEvidenceTests(_WorkerCase):
    def test_summary_pins_observed_outputs_and_preserves_manual_testimony_on_retry(self):
        self.start()
        manual = self.event()
        self.assertEqual(self.cmd('journal', manual)['status'], 'journaled')
        content = 'private-file-contents\n'
        (self.root / 'a file').write_text(content)
        (self.root / 'b').write_text('final')
        (self.root / 'c').write_text('edit')
        self.append(*self.operation('hello', 'bash', {'command': 'maven-fleet hello --wait-ready --directory '
                                                     + shlex.quote(str(self.directory))}, 'ready'),
                    *self.operation('first', 'write', {'path': 'b', 'content': 'initial'}),
                    *self.operation('second', 'write', {'path': str(self.root / 'a file'), 'content': content}),
                    *self.operation('edit', 'edit', {'input': '@@:open b\n@@:find\ninitial\n@@:rep\nfinal\n'
                                                      '@@:open c\n@@:find\nold\n@@:rep\nedit'}, 'Updated files.'),
                    *self.operation('publication', 'bash', {'command':
                        'maven-fleet report --directory "$MAVEN_TEAM_DIRECTORY" --summary "Delivered the fixture." --output c'})[:1])
        expected = {'status': 'reported', 'verdict': 'complete'}
        self.assertEqual(self.finish('c'), expected)
        page = self.cmd('checkin')
        self.assertEqual(page['journal'][0], manual)
        batch = page['journal'][1:]
        self.assertEqual([e['operation_id'] for e in batch], ['first', 'second', 'edit'])
        self.assertTrue(all((e['actor'], e['kind'], e['status']) == ('worker', 'action', 'confirmed') for e in batch))
        pins = [{'path': p, 'sha256': hashlib.sha256((self.root / p).read_bytes()).hexdigest()} for p in ('a file', 'b', 'c')]
        self.assertEqual([e['outputs'] for e in batch], [[], pins[:1], pins[1:]])
        self.assertEqual(page['report']['outputs'], pins)
        self.assertEqual(page['report']['actions'], [e['event_id'] for e in page['journal']])
        self.assertNotIn('private-file-contents', str(page))
        self.assertEqual(self.finish('c'), expected)
        self.assertEqual(self.finish(summary='Changed.')['status'], 'blocked')
        self.assertEqual(self.cmd('checkin'), page)

    def test_summary_rejects_unobserved_changed_and_unsafe_outputs_before_append(self):
        self.start()
        (self.root / 'file').write_bytes(b'current')
        (self.root / 'unrelated').write_bytes(b'current')
        (self.root / 'alias').symlink_to(self.root / 'file')
        (self.root / 'link').symlink_to(self.root, target_is_directory=True)
        (self.root / 'directory').mkdir()
        (self.root / 'escaped').hardlink_to(self.root / 'unrelated')
        self.append(*self.operation('valid', 'write', {'path': 'file', 'content': 'current'}))
        for output in ('unrelated', 'fixture-result', str(self.root / 'file'), '../file', '.maven/project.json', 'alias'):
            with self.subTest(output=output):
                self.assertEqual(self.finish(output)['status'], 'blocked')
        self.assertEqual(self.finish('file', 'file')['status'], 'blocked')
        self.assertEqual(self.cmd('report', None, '--output', 'file')['status'], 'blocked')
        self.assertEqual(self.cmd('report', None, '--summary', 'ok', '--input-file', 'draft')['status'], 'blocked')
        self.assertEqual(self.finish(summary='password=private')['status'], 'blocked')
        prefix = self.session_file.read_bytes()
        for path in ('alias', 'link/file', 'escaped', 'directory', 'missing', '../other', '.git/config', '.MAVEN/project.json',
                     str(self.home / 'private'), 'file:1', 'local://private', 'file'):
            with self.subTest(path=path):
                self.session_file.write_bytes(prefix)
                self.append(*self.operation('unsafe', 'write', {'path': path, 'content': 'changed' if path == 'file' else 'current'}))
                self.assertEqual(self.finish()['status'], 'blocked')
        self.assertEqual((self.directory / 'journal.jsonl').read_bytes(), b'')
        self.assertFalse((self.directory / 'report.json').exists())

    def test_summary_rejects_hidden_incomplete_or_ambiguous_evidence_without_appending(self):
        self.start()
        (self.root / 'file').write_bytes(b'current')
        call, result = self.operation('observed', 'write', {'path': 'file', 'content': 'current'})
        prefix = self.session_file.read_bytes()
        for rows in ([call], [result], [result, call], [call, call, result], [call, result, result],
                     [call | {'hidden': True}, result], [call, result | {'visibility': 'private'}],
                     [call, result | {'message': result['message'] | {'toolName': 'read'}}],
                     [call, result | {'message': result['message'] | {'isError': True}}],
                     [call, result | {'message': result['message'] | {'isError': None}}],
                     [call, result | {'message': result['message'] | {'content': []}}],
                     [call, result | {'message': result['message'] | {'content': [
                         {'type': 'text', 'channel': 'analysis', 'text': 'private'}]}}],
                     [call, result | {'message': result['message'] | {'content': [{'type':'text', 'text':'Failed'}]}}],
                     [call, result, {'type':'message', 'id':'observed', 'message':{'role':'user', 'content':'private'}}]):
            with self.subTest(rows=rows):
                self.session_file.write_bytes(prefix)
                self.append(*rows)
                blocked = self.finish('file')
                self.assertEqual(blocked['status'], 'blocked')
                self.assertNotIn('private', str(blocked))
                self.assertEqual((self.directory / 'journal.jsonl').read_bytes(), b'')
                self.assertFalse((self.directory / 'report.json').exists())

    def test_summary_reuses_manual_write_and_confirms_local_receipt_without_disclosing_arguments(self):
        self.start()
        saved = uid()
        (self.root / 'result').write_text('file contents')
        self.append(*self.operation('manual-write', 'write', {'path': 'result', 'content': 'file contents'}),
                    *self.operation('capture', 'mcp__maven_local_write', {'cwd': str(self.root), 'project_id': self.m['project_id'],
                                    'kind': 'outcome', 'data': {'title': 'private details'}, 'id': saved},
                                    json.dumps({'status': 'local', 'id': saved, 'token': 'private token'})))
        manual = self.event(operation_id='manual-write', operation='Saved the fixture.')
        self.assertEqual(self.cmd('journal', manual)['status'], 'journaled')
        self.assertEqual(self.finish('result')['status'], 'reported')
        page = self.cmd('checkin')
        self.assertEqual(page['journal'][0], manual)
        self.assertEqual([e['operation_id'] for e in page['journal']], ['manual-write', 'capture'])
        self.assertIn(saved, page['journal'][1]['operation'])
        self.assertEqual(page['report']['outputs'], [{'path': 'result', 'sha256': hashlib.sha256(b'file contents').hexdigest()}])
        self.assertNotIn('private details', str(page))
        self.assertNotIn('private token', str(page))

    def test_summary_links_only_completed_synchronous_commands_never_their_arbitrary_arguments(self):
        self.start()
        (self.root / 'private.txt').write_text('not a deliverable')
        self.append(*self.operation('command', 'bash', {'command': 'wc -l private.txt'}, '0 private.txt'))
        self.assertEqual(self.finish('private.txt')['status'], 'blocked')
        self.assertEqual(self.finish()['status'], 'reported')
        page = self.cmd('checkin')
        self.assertEqual([e['operation_id'] for e in page['journal']], ['command'])
        self.assertEqual(page['report']['outputs'], [])
        self.assertNotIn('private.txt', str(page))

    def test_summary_does_not_claim_unsupported_or_failed_actions(self):
        self.start()
        prefix = self.session_file.read_bytes()
        for name, args, text in [('bash', {'command': 'test'}, 'failure\n[exit code 1]'),
                                 ('bash', {'command': 'something', 'async': True}, 'started'),
                                 ('mcp__maven_local_write', {'project_id': self.m['project_id']}, '{"status":"blocked"}'),
                                 ('custom_tool', {'path': 'file'}, 'It worked')]:
            with self.subTest(name=name, args=args):
                self.session_file.write_bytes(prefix)
                self.append(*self.operation('work', name, args, text))
                self.assertEqual(self.finish()['status'], 'blocked')
                self.assertEqual((self.directory / 'journal.jsonl').read_bytes(), b'')
                self.assertFalse((self.directory / 'report.json').exists())

    def test_interrupted_summary_batch_is_reused_and_receipt_cannot_be_recreated(self):
        self.start()
        (self.root / 'file').write_text('fixed')
        before = self.session_file.read_bytes()
        self.append(*self.operation('actual', 'edit', {'path': 'file', 'oldText': 'old', 'newText': 'fixed'}, 'Updated.'))
        complete = self.session_file.read_bytes()
        create = team_case.private_create
        with patch.object(team_case, 'private_create', side_effect=OSError):
            self.assertEqual(self.finish()['status'], 'blocked')
        journal = (self.directory / 'journal.jsonl').read_bytes()
        self.assertEqual(json.loads(journal)['operation_id'], 'actual')
        self.assertFalse((self.directory / 'report.json').exists())
        self.session_file.write_bytes(before)
        self.assertEqual(self.finish()['status'], 'blocked')
        self.assertFalse((self.directory / 'report.json').exists())
        self.session_file.write_bytes(complete)

        def interrupt(directory, name, doc):
            if name == work.REPORT_RECEIPT:
                raise OSError
            create(directory, name, doc)

        with patch.object(team_case, 'private_create', side_effect=interrupt):
            self.assertEqual(self.finish()['status'], 'blocked')
        self.assertEqual(self.finish()['status'], 'blocked')
        self.assertEqual((self.directory / 'journal.jsonl').read_bytes(), journal)
        self.assertEqual(self.cmd('checkin')['report_publication']['reason'], 'receipt_missing')

    def test_summary_never_fills_in_owner_authority(self):
        self.start()
        decision = self.event(kind='owner_decision', actor='owner', operation_id='turn-owner')
        self.assertEqual(self.cmd('journal', decision)['status'], 'journaled')
        blocked = self.finish()
        self.assertEqual(blocked['status'], 'blocked')
        self.assertIn('JSON', blocked['next_action'])
        page = self.cmd('checkin')
        self.assertEqual(page['journal'], [decision])
        self.assertIsNone(page['report'])

    def test_read_only_summary_does_not_invent_an_action(self):
        self.start()
        self.assertEqual(self.finish(summary='Inspected the fixture.')['status'], 'reported')
        page = self.cmd('checkin')
        self.assertEqual(page['journal'], [])
        self.assertEqual(page['report']['actions'], [])
        self.assertEqual(page['report']['outputs'], [])

    def test_start_wait_preserves_hello_on_timeout_and_observes_only_own_release(self):
        self.transcript(self.entries(receipt=True))
        with patch.object(work, 'time') as clock:
            clock.monotonic.side_effect = [0, 91]
            timed = self.cmd('hello', None, '--wait-ready')
        self.assertEqual(timed['status'], 'awaiting_leader')
        self.assertEqual(set(timed), {*work.IDS, 'status', 'resolved_clis', 'next_action'})
        saved = team_case.load_case(self.directory)
        self.assertEqual(saved['state'], 'launched')
        self.assertFalse(saved.get('start_acknowledged'))
        self.assertEqual(saved['native_identity'], {k: self.obs[k] for k in ('pid', 'start', 'instance')})
        self.assertEqual(team_case.private_read(self.directory, 'hello.json')['context_call_id'], 'call-1')
        self.release()
        with patch.dict(os.environ, HC_TERMINAL_ID='t9'):
            self.assertEqual(self.cmd('hello', None, '--wait-ready')['status'], 'blocked')
        for verb, doc in (('journal-ids', None), ('journal', self.event(operation_id='call-1')), ('report', self.report())):
            self.assertIn('--wait-ready', self.cmd(verb, doc)['next_action'])
        self.assertFalse(team_case.load_case(self.directory).get('start_acknowledged'))
        self.assertEqual(self.cmd('hello', None, '--wait-ready')['status'], 'ready')
        self.assertIs(team_case.load_case(self.directory)['start_acknowledged'], True)
        repeat = self.cmd('hello', None, '--wait-ready')
        self.assertEqual(repeat['status'], 'blocked')
        self.assertIn('already acknowledged', repeat['next_action'])
        self.assertEqual(self.cmd('report', self.report())['status'], 'reported')

    def test_worker_waits_for_leader_to_recover_lost_terminal_receipt(self):
        self.transcript(self.entries(receipt=True))
        intent = self.m | {'state': 'launching', 'terminal': None, 'terminal_created_at': None}
        team_case.save_case(self.directory, intent)
        with patch.object(work, 'time') as clock:
            clock.monotonic.side_effect = [0, 91]
            timeout = self.cmd('hello', None, '--wait-ready')
        self.assertEqual(timeout['status'], 'blocked')
        self.assertIn('terminal receipt', timeout['next_action'])
        self.observe.assert_not_called()
        self.assertEqual(team_case.load_case(self.directory), intent)
        self.assertFalse((self.directory / 'hello.json').exists())

        def recover(_):
            with team_case.case_lock(self.directory):
                if team_case.load_case(self.directory)['state'] == 'launching':
                    team_case.save_case(self.directory, self.m)
                else:
                    self.release()
        with patch.object(work, 'time') as clock:
            clock.monotonic.side_effect = [0, 1, 2, 3, 4]
            clock.sleep.side_effect = recover
            answer = self.cmd('hello', None, '--wait-ready')
        self.assertEqual(answer['status'], 'ready')
        self.assertIs(team_case.load_case(self.directory)['start_acknowledged'], True)

    def test_lost_receipt_wait_never_adopts_a_different_generation_or_terminal(self):
        self.transcript(self.entries(receipt=True))
        intent = self.m | {'state': 'launching', 'terminal': None, 'terminal_created_at': None}
        for change in ({'terminal': 't9'}, {'launch_id': uid()}):
            with self.subTest(change=change), patch.object(work, 'time') as clock:
                team_case.save_case(self.directory, intent)
                clock.monotonic.side_effect = [0, 1]
                clock.sleep.side_effect = lambda _: team_case.save_case(self.directory, self.m | change)
                self.assertEqual(self.cmd('hello', None, '--wait-ready')['status'], 'blocked')
                self.observe.assert_not_called()
                self.assertFalse((self.directory / 'hello.json').exists())

    def test_delayed_release_observed_without_holding_case_during_core_wait(self):
        self.transcript(self.entries(receipt=True))
        def observe(m):
            # The leader must be able to take this lock while the core is responding.
            with team_case.case_lock(self.directory):
                self.assertFalse(team_case.load_case(self.directory).get('start_acknowledged'))
            return self.obs
        self.observe.side_effect = observe
        with patch.object(work, 'time') as clock:
            clock.monotonic.side_effect = [0, 61, 62, 63]
            clock.sleep.side_effect = lambda _: self.release()
            answer = self.cmd('hello', None, '--wait-ready')
        self.assertEqual(answer['status'], 'ready')
        self.assertIs(team_case.load_case(self.directory)['start_acknowledged'], True)

    def test_deadline_during_release_verification_does_not_commit_start(self):
        self.transcript(self.entries(receipt=True))
        self.assertEqual(self.cmd('hello')['status'], 'hello')
        self.release()
        with patch.object(work, 'time') as clock:
            clock.monotonic.side_effect = [0, 89, 91]
            result = self.cmd('hello', None, '--wait-ready')
        self.assertEqual(result['status'], 'awaiting_leader')
        self.assertFalse(team_case.load_case(self.directory).get('start_acknowledged'))
        self.assertEqual(self.cmd('hello', None, '--wait-ready')['status'], 'ready')

    def test_changed_generation_cannot_publish_hello_or_acknowledge_successor(self):
        self.transcript(self.entries(receipt=True))
        def replace(m):
            team_case.save_case(self.directory, m | {'launch_id': uid()})
            return self.obs
        self.observe.side_effect = replace
        self.assertEqual(self.cmd('hello')['status'], 'blocked')
        self.assertFalse((self.directory / 'hello.json').exists())
        self.assertNotIn('native_identity', team_case.load_case(self.directory))
        self.observe.side_effect = None
        self.assertEqual(self.cmd('hello')['status'], 'hello')
        self.release()
        def swap_at_release(m):
            self.observe.side_effect = replace
            return self.obs
        self.observe.side_effect = swap_at_release
        self.assertEqual(self.cmd('hello', None, '--wait-ready')['status'], 'blocked')
        self.assertFalse(team_case.load_case(self.directory).get('start_acknowledged'))

    def test_release_revalidates_worker_receipt_identity_and_active_task(self):
        self.transcript(self.entries(receipt=True))
        self.assertEqual(self.cmd('hello')['status'], 'hello')
        self.release()
        for change in ({'pid': 12346}, {'start': 'later'}, {'instance': uid()}, {'terminal': 't9'},
                       {'session_file': str(self.home / 'other')}, {'observed_name': 'other-worker'}):
            with self.subTest(change=change):
                self.observe.side_effect = [self.obs, self.obs | change]
                self.assertEqual(self.cmd('hello', None, '--wait-ready')['status'], 'blocked')
                self.assertFalse(team_case.load_case(self.directory).get('start_acknowledged'))
        def changed_context(m):
            self.transcript(self.entries(receipt=True, call_id='replacement'))
            return self.obs
        def replace_at_release(m):
            self.observe.side_effect = changed_context
            return self.obs
        self.observe.side_effect = replace_at_release
        self.assertEqual(self.cmd('hello', None, '--wait-ready')['status'], 'blocked')
        self.assertFalse(team_case.load_case(self.directory).get('start_acknowledged'))
        self.observe.side_effect = None
        with LocalApplication().local(self.root, project_id=self.m['project_id']) as store:
            token = store.orient()['token']
            ident = self.m['assignment_id']
            data = store.lookup(ident, token)['record']['data']
            local_write(store, token, 'task', data | {'state': 'blocked'}, 'Paused synthetic assignment', record_id=ident)
        self.assertIn('not in progress', self.cmd('hello', None, '--wait-ready')['next_action'])
        self.assertFalse(team_case.load_case(self.directory).get('start_acknowledged'))

    def test_lost_acknowledgement_result_does_not_authorize_a_second_start(self):
        self.transcript(self.entries(receipt=True))
        self.assertEqual(self.cmd('hello')['status'], 'hello')
        self.release()
        save = team_case.save_case
        def interrupted(directory, m):
            save(directory, m)
            raise OSError
        with patch.object(team_case, 'save_case', side_effect=interrupted):
            uncertain = self.cmd('hello', None, '--wait-ready')
        self.assertIn('unconfirmed', uncertain['next_action'])
        self.assertIs(team_case.load_case(self.directory)['start_acknowledged'], True)
        self.assertIn('already acknowledged', self.cmd('hello', None, '--wait-ready')['next_action'])

    def test_native_only_hello_survives_grant_appearance_and_requires_its_pin(self):
        with patch.dict(self.obs, observed_name=None):
            self.start()
        saved = team_case.private_read(self.directory, 'hello.json')
        self.assertIsNone(saved['observed_name'])
        self.assertEqual(self.cmd('hello')['status'], 'hello')
        self.assertEqual(self.cmd('checkin')['hello'], saved)
        team_case.save_case(self.directory, self.m | {'native_identity': None})
        self.assertEqual(self.cmd('checkin')['status'], 'blocked')
        self.assertEqual(self.cmd('report', self.report())['status'], 'blocked')
        team_case.save_case(self.directory, self.m)
        with patch.dict(self.obs, observed_name=None):
            self.assertEqual(self.cmd('report', self.report())['status'], 'reported')
        self.assertEqual(self.cmd('checkin')['report_publication']['status'], 'published')

    def test_grant_loss_preserves_hello_and_publication_without_accepting_null_actor_or_replacement(self):
        self.start()
        saved = team_case.private_read(self.directory, 'hello.json')
        event = self.event()
        with patch.dict(self.obs, observed_name=None):
            self.assertEqual(self.cmd('hello')['status'], 'hello')
            for malformed in (event | {'actor': None}, {k: v for k, v in event.items() if k != 'actor'}):
                self.assertEqual(self.cmd('journal', malformed)['status'], 'blocked')
            self.assertEqual(self.cmd('journal', event | {'actor': self.m['name']})['status'], 'journaled')
            report = self.report(actions=[event['event_id']])
            with patch.dict(self.obs, instance=uid()):
                self.assertEqual(self.cmd('report', report)['status'], 'blocked')
                self.assertFalse((self.directory / work.REPORT_RECEIPT).exists())
            self.assertEqual(self.cmd('report', report)['status'], 'reported')
        checked = self.cmd('checkin')
        self.assertEqual((checked['hello'], checked['journal'], checked['report']), (saved, [event], report))

    def test_hello_reports_every_missing_executable_before_using_hc_and_recovers(self):
        self.transcript(self.entries())
        (self.bin / 'hc').unlink()
        (self.bin / 'fixture-review').chmod(0o600)
        resolved = {name: str(self.bin / name) for name in ('herdr-app', 'omp', 'maven-fleet')}
        self.m['omp_environment'] = {'PATH': '/not-the-worker-shell'}
        team_case.save_case(self.directory, self.m)
        blocked = self.cmd('hello')
        self.assertEqual((blocked['status'], blocked['error'], blocked['resolved_clis'], blocked['missing_clis']),
                         ('blocked', 'worker_clis_missing', resolved, ['hc', 'fixture-review']))
        self.assertIn('PATH', blocked['next_action'])
        self.assertFalse((self.directory / 'hello.json').exists())
        self.assertFalse((self.directory / 'journal.jsonl').exists())
        self.observe.assert_not_called()
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            self.assertEqual(self.cmd('checkin'), blocked)
        (self.bin / 'hc').touch(mode=0o700)
        (self.bin / 'fixture-review').chmod(0o700)
        ready = self.cmd('hello')
        self.assertEqual(ready['status'], 'hello')
        paths = {name: str(self.bin / name) for name in self.commands}
        self.assertEqual(ready['resolved_clis'], paths)
        with patch.dict(os.environ, MAVEN_ROLE='leader', PATH=''):
            self.assertEqual(self.cmd('checkin')['hello']['resolved_clis'], paths)

    def test_path_loss_cannot_reopen_an_acknowledged_launch(self):
        self.start()
        with patch.dict(os.environ, PATH=''):
            for options in (('--wait-ready',), ()):
                refused = self.cmd('hello', None, *options)
                self.assertEqual(refused['status'], 'blocked')
                self.assertIn('already acknowledged', refused['next_action'])
        self.assertEqual(team_case.load_case(self.directory), self.m)
        self.assertIn('already acknowledged', self.cmd('hello', None, '--wait-ready')['next_action'])
        self.assertEqual(self.cmd('report', self.report())['status'], 'reported')

    def test_legacy_failed_retest_blocks_stale_success_until_corrected_on_worker_path(self):
        self.start()
        for key in ('fleet_launch', 'native_identity', 'start_acknowledged'):
            self.m.pop(key)
        team_case.save_case(self.directory, self.m)
        original = (self.directory / 'hello.json').read_bytes()
        event = self.event()
        self.assertEqual(self.cmd('journal', event)['status'], 'journaled')
        second = self.bin.with_name('next bins')
        second.mkdir()
        (self.bin / 'fixture-review').rename(second / 'fixture-review')
        blocked = self.cmd('hello')
        self.assertEqual((blocked['status'], blocked['missing_clis']), ('blocked', ['fixture-review']))
        self.assertEqual(team_case.load_case(self.directory)['state'], 'launched')
        self.assertEqual((self.directory / 'hello.json').read_bytes(), original)
        self.assertIs(team_case.load_case(self.directory)['ever_ready'], True)
        self.assertFalse(team_case.load_case(self.directory).get('start_acknowledged'))
        self.assertEqual(self.cmd('report', self.report())['status'], 'blocked')
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            self.assertEqual(self.cmd('checkin'), blocked)
        # A relative search entry must still produce the actual absolute executable path.
        with patch.dict(os.environ, PATH=os.pathsep.join((str(self.bin), os.path.relpath(second)))):
            result = self.cmd('hello')
        self.assertEqual(result['status'], 'hello')
        self.assertEqual(Path(result['resolved_clis']['fixture-review']).resolve(), second / 'fixture-review')
        self.assertTrue(Path(result['resolved_clis']['fixture-review']).is_absolute())
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            checked = self.cmd('checkin')
        self.assertEqual(checked['hello']['resolved_clis'], result['resolved_clis'])
        self.assertEqual(checked['journal'], [event])

    def test_historical_hello_read_without_paths_but_legacy_retest_needs_defaults(self):
        self.start()
        # Reconstitute a pre-PATH assignment and its original testimony.
        brief = b'Historical synthetic work.'
        for key in ('required_clis', 'fleet_launch', 'native_identity', 'start_acknowledged'):
            self.m.pop(key)
        self.m['brief_sha256'] = hashlib.sha256(brief).hexdigest()
        team_case.private_write_bytes(self.directory, 'brief.md', brief)
        team_case.save_case(self.directory, self.m)
        # Older task claims did not carry the later executable-list pin either.
        with patch.dict(os.environ, MAVEN_ROLE='leader'), LocalApplication().local(
                self.root, project_id=self.m['project_id']) as store:
            ident = self.m['assignment_id']
            token = store.orient()['token']
            data = store.read([ident], token, include_history=False)[0]['record']['data']
            del data['team_assignment']['required_clis_sha256']
            local_write(store, token, 'task', data, 'Historical synthetic claim', record_id=ident)
        historical = team_case.private_read(self.directory, 'hello.json')
        del historical['resolved_clis']
        historical['brief_sha256'] = self.m['brief_sha256']
        team_case.private_write(self.directory, 'hello.json', historical)
        with patch.dict(os.environ, MAVEN_ROLE='leader', PATH=''):
            self.assertEqual(self.cmd('checkin')['hello'], historical)
        with patch.dict(os.environ, PATH=''):
            blocked = self.cmd('hello')
        self.assertEqual(blocked['missing_clis'], ['hc', 'herdr-app', 'omp', 'maven-fleet'])
        self.assertEqual(blocked['resolved_clis'], {})
        self.assertEqual(team_case.private_read(self.directory, 'hello.json'), historical)
        recovered = self.cmd('hello')
        self.assertEqual(recovered['status'], 'hello')
        self.assertEqual(set(recovered['resolved_clis']), {'hc', 'herdr-app', 'omp', 'maven-fleet'})
        archived = historical | {'resolved_clis': {k: '/bin/' + k for k in ('hc', 'herdr-app', 'omp', 'maven-team')}}
        team_case.private_write(self.directory, 'hello.json', archived)
        self.assertEqual(self.cmd('checkin')['hello'], archived)
        with patch.dict(self.obs, observed_name=None):
            self.assertEqual(self.cmd('hello')['status'], 'blocked')

    def test_resume_preserves_legacy_pins_but_checks_current_executable(self):
        self.start()
        for key in ('fleet_launch', 'native_identity', 'start_acknowledged'):
            self.m.pop(key)
        self.m['required_clis'] = ['hc', 'herdr-app', 'omp', 'maven-team', 'fixture-review']
        with patch.dict(os.environ, MAVEN_ROLE='leader'), LocalApplication().local(
                self.root, project_id=self.m['project_id']) as store:
            ident = self.m['assignment_id']
            token = store.orient()['token']
            data = store.lookup(ident, token)['record']['data']
            data['team_assignment'] = team_case._task_identity(self.directory, self.m)
            local_write(store, token, 'task', data, 'Historical CLI pin', record_id=ident)
        old = team_case.private_read(self.directory, 'hello.json')
        old['resolved_clis'] = {name: '/legacy/' + name for name in self.m['required_clis']}
        team_case.private_write(self.directory, 'hello.json', old)
        team_case.save_case(self.directory, self.m)
        self.assertEqual(self.cmd('checkin')['hello'], old)
        self.m.update(prior_launch={'hello': old, 'terminal': 't4'}, resume_boundary=work.pin_resume_boundary(self.session_file),
                      terminal='t5', launch_id=uid(), fleet_launch=True, state='launched')
        team_case.save_case(self.directory, self.m)
        self.assertIsNone(self.cmd('checkin')['hello'])
        with self.session_file.open('ab') as stream:
            stream.writelines(map(payload, self.entries(receipt=True, call_id='resumed')[1:]))
        with patch.dict(os.environ, HC_TERMINAL_ID='t5'), patch.dict(self.obs, terminal='t5', instance=uid(), observed_name=None):
            result = self.cmd('hello')
        self.assertEqual(set(result['resolved_clis']), set(self.commands))
        current = team_case.load_case(self.directory)
        self.assertEqual(current['prior_launch']['hello'], old)
        self.assertEqual(current['required_clis'], self.m['required_clis'])
        self.assertEqual(self.cmd('checkin')['hello']['context_call_id'], 'resumed')

    def test_checkin_rejects_incomplete_or_relative_resolution_for_new_assignment(self):
        self.start()
        hello = team_case.private_read(self.directory, 'hello.json')
        paths = hello.pop('resolved_clis')
        incomplete = {name: path for name, path in paths.items() if name != 'fixture-review'}
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            for receipt in (hello, hello | {'resolved_clis': incomplete},
                            hello | {'resolved_clis': paths | {'hc': 'bin/hc'}}):
                with self.subTest(receipt=receipt):
                    team_case.private_write(self.directory, 'hello.json', receipt)
                    self.assertEqual(self.cmd('checkin')['status'], 'blocked')

    def test_hello_requires_actual_paired_result_not_user_prose_or_shell_echo(self):
        rows = self.entries(bridge=True)
        for label in ('wrong-session', 'wrong-project', 'other-result', 'shell-echo', 'owner-paste', 'failed', 'no-role'):
            with self.subTest(label=label):
                data = deepcopy(rows)
                block = data[1]['message']['content'][1]
                result = data[2]['message']
                if label == 'wrong-session':
                    data[0]['id'] = uid()
                elif label == 'wrong-project':
                    result['content'][0]['text'] = result['content'][0]['text'].replace(self.m['project_id'], uid())
                elif label == 'other-result':
                    result['toolCallId'] = 'another-call'
                elif label == 'shell-echo':
                    block['arguments']['command'] += '; printf "%s" "$FAKE"'
                elif label == 'owner-paste':
                    result['role'] = 'user'
                elif label == 'failed':
                    result['isError'] = True
                else:
                    result['content'][0]['text'] = result['content'][0]['text'].replace('team_role', 'pretend_role')
                self.transcript(data)
                self.assertEqual(self.cmd('hello')['status'], 'blocked')
                self.assertFalse((self.directory / 'hello.json').exists())
        alias = self.root.parent / 'reported-cwd'
        alias.symlink_to(self.root, target_is_directory=True)
        rows[0]['cwd'] = str(alias)
        title = b'{"type":"title","v":1,"title":"Synthetic worker"}'.ljust(255) + b'\n'
        self.session_file.write_bytes(title + b''.join(map(payload, rows)))
        self.session_file.chmod(0o600)
        with patch.dict(self.obs, observed_name='wrong-002'):
            self.assertEqual(self.cmd('hello')['status'], 'blocked')
        self.assertEqual(self.cmd('hello')['status'], 'hello')
        raw = (self.directory / 'hello.json').read_bytes()
        self.assertNotIn(b'private context', raw)
        self.assertNotIn(b'not public testimony', raw)
        self.assertEqual(json.loads(raw)['context_call_id'], 'call-1')
        with self.assertRaises(ValueError):
            work.verify_context(self.m, self.session_file, 'wrong-call')

    def test_truncated_omp_display_is_not_proof_but_standalone_compact_retry_is(self):
        rows = self.entries(bridge=True)
        block = rows[-1]['message']['content'][0]
        full = json.loads(block['text'])
        full['active']['brief'] = 'x' * 98000
        line = json.dumps(full)
        # Native bash display, not the raw-output artifact. Its visible prefix includes the correct identity.
        block['text'] = (line[:765] + '…\n\n[Some lines truncated to 768 bytes. '
                         'Use local://1.log:raw:1-1 to read line 1 whole]')
        self.transcript(rows)
        failure = self.cmd('hello')
        self.assertEqual(failure['status'], 'blocked')
        self.assertIn('--view receipt', failure['next_action'])
        self.assertFalse((self.directory / 'hello.json').exists())

        retry = self.entries(bridge=True, receipt=True, call_id='fresh')[1:]
        self.transcript(rows + retry)
        self.assertEqual(self.cmd('hello')['status'], 'hello')
        self.assertEqual(team_case.private_read(self.directory, 'hello.json')['context_call_id'], 'fresh')
        work.verify_context(self.m, self.session_file, 'fresh')
        with self.assertRaises(ValueError):
            work.verify_context(self.m, self.session_file, 'call-1')

    def test_large_direct_context_and_opaque_rows_need_no_private_artifact(self):
        rows = self.entries()
        block = rows[-1]['message']['content'][0]
        full = json.loads(block['text'])
        full['active']['brief'] = 'x' * 98000
        block['text'] = json.dumps(full)
        self.transcript(rows)
        self.assertEqual(self.cmd('hello')['status'], 'hello')
        self.assertNotIn(b'xxxx', (self.directory / 'hello.json').read_bytes())

        oversized = self.entries(call_id='too-large')[1:]
        full['active']['brief'] = 'x' * work.SESSION_LINE_LIMIT
        oversized[-1]['message']['content'][0]['text'] = json.dumps(full)
        opaque = {'type': 'message', 'message': {'role': 'user', 'content': full['active']['brief']}}
        self.transcript(rows + oversized)
        self.assertEqual(self.cmd('hello')['status'], 'blocked')  # No fallback to call-1.
        retry = self.entries(receipt=True, call_id='after-opaque')[1:]
        self.transcript(rows + oversized + [opaque] + retry)
        self.assertEqual(self.cmd('hello')['status'], 'hello')
        self.assertEqual(team_case.private_read(self.directory, 'hello.json')['context_call_id'], 'after-opaque')

    def test_later_invalid_receipt_cannot_fall_back_to_earlier_context(self):
        good = self.entries()
        for label in ('status', 'role', 'project', 'root', 'cwd', 'session-id', 'id', 'duplicate', 'failed',
                      'filter', 'private', 'ambiguous-id'):
            with self.subTest(label=label):
                rows = self.entries(bridge=label in ('filter', 'ambiguous-id'), receipt=True, call_id='retry')[1:]
                call, msg = rows[0]['message']['content'][1], rows[1]['message']
                block = msg['content'][0]
                result = json.loads(block['text'])
                if label in ('status', 'role', 'project', 'root'):
                    key = {'status': 'status', 'role': 'team_role', 'project': 'project_id', 'root': 'root_sha256'}[label]
                    result[key] = 'wrong'
                    block['text'] = json.dumps(result)
                elif label == 'cwd':
                    call['arguments']['cwd'] = str(self.home)
                elif label == 'session-id':
                    call['arguments']['session_id'] = uid()
                elif label == 'id':
                    msg['toolCallId'] = 'some-other-call'
                elif label == 'duplicate':
                    block['text'] = '{"team_role":"leader",' + block['text'][1:]
                elif label == 'failed':
                    msg['isError'] = True
                elif label == 'filter':
                    call['arguments']['command'] += ' | jq -c .'
                elif label == 'ambiguous-id':
                    rows[0]['message']['content'].append({**call, 'arguments': {'command': 'echo manufactured'}})
                else:
                    block['visibility'] = 'private'
                self.transcript(good + rows)
                self.assertEqual(self.cmd('hello')['status'], 'blocked')
                self.assertFalse((self.directory / 'hello.json').exists())

    def test_resumed_hello_needs_new_call_and_result_after_the_pinned_eof(self):
        self.start()
        event = self.event()
        self.assertEqual(self.cmd('journal', event)['status'], 'journaled')
        old_hello = team_case.private_read(self.directory, 'hello.json')
        rows = self.entries(bridge=True, receipt=True)
        call = payload(rows[1]).replace(b'call-1', b'call-2')
        result = payload(rows[2]).replace(b'call-1', b'call-2')
        with self.session_file.open('ab') as f:
            f.write(call)  # Before resume, the call existed but its result did not.
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            boundary = work.pin_resume_boundary(self.session_file)
        prefix = self.session_file.read_bytes()
        prior = {'hello': old_hello, 'terminal': 't4', 'fleet_launch': True, 'native_identity': self.m.pop('native_identity')}
        self.m.pop('start_acknowledged')
        self.m.update(prior_launch=prior, resume_boundary=boundary, terminal='t5', launch_id=uid(), state='launched')
        team_case.save_case(self.directory, self.m)
        with patch.dict(os.environ, HC_TERMINAL_ID='t5'), patch.dict(self.obs, terminal='t5', instance=uid()):
            self.assertEqual(self.cmd('hello')['status'], 'blocked')  # Old successful call is insufficient.
            with self.session_file.open('ab') as f:
                f.write(result)
            self.assertEqual(self.cmd('hello')['status'], 'blocked')  # A new result for an old call is insufficient.
            suffix = result + (call + result).replace(b'call-2', b'call-3')
            self.session_file.write_bytes(prefix.replace(b'testimony', b'altered!!') + suffix)
            self.assertEqual(self.cmd('hello')['status'], 'blocked')  # Same inode and size, rewritten prefix.
            self.session_file.write_bytes(prefix + suffix)
            team_case.private_write(self.directory, 'hello.json', old_hello | {'context_call_id': 'another-call'})
            self.assertEqual(self.cmd('hello')['status'], 'blocked')  # Existing evidence was not the pinned old hello.
            team_case.private_write(self.directory, 'hello.json', old_hello)
            team_case.private_write(self.directory, 'report.json', self.report())
            self.assertEqual(self.cmd('hello')['status'], 'blocked')  # Do not overwrite a finalized case.
            (self.directory / 'report.json').unlink()
            self.assertEqual(self.cmd('hello')['status'], 'hello')
            self.assertEqual(self.cmd('hello')['status'], 'hello')  # Same resumed proof is idempotent.
        new = team_case.private_read(self.directory, 'hello.json')
        self.assertEqual((new['terminal'], new['context_call_id']), ('t5', 'call-3'))
        self.assertEqual(team_case.private_read(self.directory, 'manifest.json')['prior_launch']['hello'], old_hello)
        self.assertEqual(json.loads((self.directory / 'journal.jsonl').read_bytes()), event)

    def test_resume_prefix_cannot_end_midline_or_move_to_a_replacement_file(self):
        self.start()
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            original = self.session_file.read_bytes()
            self.session_file.write_bytes(original.rstrip(b'\n'))
            with self.assertRaises(ValueError):
                work.pin_resume_boundary(self.session_file)
            self.session_file.write_bytes(original)
            boundary = work.pin_resume_boundary(self.session_file)
        self.session_file.rename(self.session_file.with_suffix('.old'))
        self.transcript(self.entries())
        with self.assertRaisesRegex(ValueError, 'identity or length'):
            work.verify_context(self.m | {'resume_boundary': boundary}, self.session_file, 'call-1')

    def test_scope_identity_and_private_schema_rejections_leave_original_journal(self):
        self.start()
        event = self.event()
        self.assertEqual(self.cmd('journal', event)['event_id'], event['event_id'])
        self.assertEqual(self.cmd('journal', event)['event_id'], event['event_id'])
        for change in [dict(session_id=uid()), dict(scope=uid()), dict(event_id=uid(), operation='api_key=example'),
                       dict(event_id=uid(), private_reasoning='never solicit this'), dict(event_id=uid(), status='approved'),
                       dict(event_id=uid(), outputs=[{'path': '../escape', 'sha256': '1' * 64}]),
                       dict(event_id=uid(), outputs=[{'path': 'out', 'sha256': 'bad'}]), dict(operation='Other action')]:
            with self.subTest(fields=list(change)):
                self.assertEqual(self.cmd('journal', event | change)['status'], 'blocked')
        with patch.dict(os.environ, HC_TERMINAL_ID='t7'):
            self.assertEqual(self.cmd('journal', self.event())['status'], 'blocked')
        team_case.private_write_bytes(self.directory, 'brief.md', b'Different scope')
        self.assertEqual(self.cmd('journal', self.event())['status'], 'blocked')
        self.assertEqual((self.directory / 'journal.jsonl').read_bytes().count(b'\n'), 1)
        self.assertEqual(json.loads((self.directory / 'journal.jsonl').read_bytes()), event)

    def test_new_journal_ids_are_visible_native_operations_not_labels_or_result_rows(self):
        self.start()
        call = {'type': 'toolCall', 'id': 'actual-delegation', 'name': 'task', 'arguments': {'name': 'Child'}}
        noise = [
            {'type': 'message', 'id': 'private-turn', 'hidden': True,
             'message': {'role': 'user', 'content': 'private-text'}},
            {'type': 'message', 'id': 'thinking-turn', 'message': {'role': 'assistant',
             'content': [{'type': 'thinking', 'text': 'private-thought'}, call | {'id': 'private-call', 'channel': 'analysis'}]}},
            {'type': 'message', 'id': 'hidden-user-blocks', 'message': {'role': 'user',
             'content': [{'type': 'text', 'visibility': 'private', 'text': 'private-user'}]}},
            {'type': 'message', 'id': 'hidden-msg', 'message': {'role': 'assistant', 'hidden': True,
             'content': [call | {'id': 'hidden-message-call'}]}},
            {'type': 'message', 'message': {'role': 'assistant', 'content': [call | {'id': 'not-a-native-row'}]}},
            {'type': 'message', 'id': 'delegate-turn', 'message': {'role': 'assistant', 'content': [call]}},
            {'type': 'message', 'id': 'assistant-reply', 'message': {'role': 'assistant', 'content': 'raw-visible-label'}},
            {'type': 'message', 'id': 'ambiguous-turn', 'message': {'role': 'assistant',
             'content': [call | {'id': 'duplicate'}, call | {'id': 'duplicate'}]}}]
        with self.session_file.open('ab') as out:
            for row in noise:
                out.write(payload(row))
        child = self.session_file.with_suffix('')
        child.mkdir()
        (child / 'Child.jsonl').write_bytes(payload({'type': 'session', 'version': 3, 'id': uid(),
            'cwd': str(self.root), 'parentSession': str(self.session_file), 'forkTrigger': 'task'}) +
            payload({'type': 'message', 'id': 'child-turn', 'message': {'role': 'assistant',
                    'content': [call | {'id': 'child-only'}]}}))
        listed = self.cmd('journal-ids')['operations']
        self.assertIn({'operation_id': 'actual-delegation', 'role': 'tool', 'tool_name': 'task'}, listed)
        self.assertIn({'operation_id': 'assistant-reply', 'role': 'assistant'}, listed)
        for ident in ('private-turn', 'thinking-turn', 'private-call', 'hidden-user-blocks', 'hidden-message-call',
                      'result-review', 'call-only-turn', 'delegate-turn', 'child-only', 'not-a-native-row', 'fixture-result',
                      'some-result-text', 'raw-visible-label'):
            with self.subTest(ident=ident):
                self.assertNotIn(ident, str(listed))
                rejected = self.cmd('journal', self.event(operation_id=ident))
                self.assertIn('journal-ids', rejected['next_action'])
                self.assertNotIn(ident, str(rejected))
        self.assertIn('journal-ids', self.cmd('journal', self.event(operation_id='duplicate'))['next_action'])
        self.assertEqual((self.directory / 'journal.jsonl').read_bytes(), b'')
        for ident in ('assistant-reply', 'actual-delegation'):
            self.assertEqual(self.cmd('journal', self.event(operation_id=ident))['status'], 'journaled')
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            self.assertEqual(self.cmd('journal-ids')['status'], 'blocked')

    def test_journal_id_pages_and_validation_use_same_root_without_disclosing_message_text(self):
        self.start()
        with self.session_file.open('ab') as out:
            for idx in range(40):
                out.write(payload({'type': 'message', 'id': 'turn-' + str(idx),
                                   'message': {'role': 'user', 'content': 'not for diagnostic stdout'}}))
        page = self.cmd('journal-ids')['operations']
        self.assertEqual(page, [{'role': 'user', 'operation_id': f'turn-{i}'} for i in range(8, 40)])
        older = self.cmd('journal-ids', None, '--before', 'turn-8')['operations']
        self.assertEqual(older[-1], {'role': 'user', 'operation_id': 'turn-7'})
        self.assertEqual(self.cmd('journal', self.event(operation_id='turn-0'))['status'], 'journaled')
        root = self.entries()
        for change in ({'id': uid()}, {'parentSession': str(self.session_file)}, {'cwd': str(self.home)}, {'version': 2}):
            with self.subTest(fields=list(change)):
                self.transcript([root[0] | change, *root[1:]])
                self.assertEqual(self.cmd('journal', self.event(operation_id='call-1'))['status'], 'blocked')
                self.assertEqual(self.cmd('journal-ids')['status'], 'blocked')
        self.transcript(root + [root[0] | {'id': uid()}, *root[1:]])
        self.assertEqual(self.cmd('journal', self.event(operation_id='call-1'))['status'], 'blocked')

    def test_journal_agent_notice_is_communication_not_owner_authority(self):
        self.start()
        for idx, prefix in enumerate(('[agent via Herdr:', '[agent via herdr from ', '<hc from=',
                                      '[collective] message from peer ')):
            ident = f'notice-{idx}'
            with self.session_file.open('ab') as out:
                out.write(payload({'type': 'message', 'id': ident, 'message': {'role': 'user', 'content': [
                    {'type': 'text', 'text': '  ' + prefix + 'synthetic] acknowledged'}]}}))
            for fields in ({'operation_id': ident, 'actor': 'owner'}, {'operation_id': ident, 'kind': 'owner_decision'},
                           {'operation_id': ident, 'approval_excerpt': 'acknowledged'},
                           {'authority': {'actor': 'owner', 'interaction_id': ident, 'operation_id': 'call-review',
                                          'receipt_id': 'protected'}}):
                with self.subTest(idx=idx, fields=list(fields)):
                    self.assertEqual(self.cmd('journal', self.event(**fields))['status'], 'blocked')
            self.assertEqual(self.cmd('journal', self.event(kind='milestone', operation_id=ident))['status'], 'journaled')
        self.assertEqual(self.cmd('journal', self.event(operation_id='call-review', kind='owner_decision'))['status'], 'blocked')

    def test_legacy_label_retry_is_idempotent_but_not_valid_for_a_new_event(self):
        self.start()
        legacy = self.event(operation_id='historical-worker-label')
        original = payload(legacy)
        team_case.private_write_bytes(self.directory, 'journal.jsonl', original)
        self.assertEqual(self.cmd('journal', legacy), {'status': 'journaled', 'event_id': legacy['event_id']})
        self.assertEqual(self.cmd('journal', legacy | {'event_id': uid()})['status'], 'blocked')
        self.assertEqual((self.directory / 'journal.jsonl').read_bytes(), original)
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            self.assertEqual(self.cmd('checkin')['journal'], [legacy])

    def test_failed_publication_after_ready_is_not_a_receipt_failure(self):
        self.start()
        malformed = self.event(event_id='abbreviated-private-value')
        self.assertIn('event_id', self.cmd('journal', malformed)['next_action'])
        self.transcript(self.entries() + self.entries(receipt=True, call_id='fresh')[1:])
        self.assertEqual(self.cmd('hello')['status'], 'hello')
        self.assertEqual(team_case.private_read(self.directory, 'hello.json')['context_call_id'], 'fresh')
        for verb, doc, hint in (
            ('journal', malformed, 'UUID'), ('journal', None, 'stdin'),
            ('journal', self.event(scope='private-value'), 'assignment_id'),
            ('journal', self.event(actor='private-value'), 'actor'),
            ('journal', self.event(kind='collection'), 'kind'), ('journal', self.event(kind='proposal'), 'kind'),
            ('journal', self.event(status='private-value'), 'confirmed'),
            ('journal', self.event(operation='private-value\nanother line'), 'operation'),
            ('report', {'private-value': 1}, 'Missing required fields'),
            ('report', self.report() | {'private-value': 1}, 'Unexpected fields'),
            ('report', self.report(actions=['private-value']), 'actions[0]'),
            ('report', self.report(actions=[uid()]), 'published journal event_id'),
            ('report', self.report(observations=[{'private-value': 1}]), 'observations[0]'),
            ('report', self.report(verdict='private-value'), 'verdict'),
            ('report', self.report(proposals=[{'proposal_id': uid(), 'record_id': uid(), 'sha256': 'f' * 64}]),
             'maven-proposal validate'),
        ):
            with self.subTest(verb=verb, hint=hint):
                result = self.cmd(verb, doc)
                self.assertEqual(result['status'], 'blocked')
                self.assertIn(hint, result['next_action'])
                self.assertNotIn('private-value', json.dumps(result))
        self.assertEqual((self.directory / 'journal.jsonl').read_bytes(), b'')
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            self.assertEqual(self.cmd('checkin')['status'], 'awaiting_report')

    def test_staged_recovery_requires_original_ready_worker_and_preserves_evidence(self):
        self.start()
        result_file = self.root / 'result'
        result_file.write_bytes(b'Already completed.')
        output = {'path': 'result', 'sha256': hashlib.sha256(result_file.read_bytes()).hexdigest()}
        proposal = {**self.base, 'proposal_id': uid(), 'record_id': uid(), 'use_home': False,
                    'expected_token': '0' * 64 + '.' + uid(), 'kind': 'risk', 'reason': 'Synthetic review',
                    'data': {'title': 'Review after hand-back', 'state': 'open'}}
        team_case.private_write_bytes(self.directory, proposal['proposal_id'] + '.json', payload(proposal))
        receipt = team_proposals.validate(proposal['proposal_id'])
        pin = {key: receipt[key] for key in ('proposal_id', 'record_id', 'sha256')}
        prepared_file = self.directory / (pin['proposal_id'] + '.json')
        prepared = prepared_file.read_bytes()
        event = self.event(outputs=[output], proposals=[pin])
        report = self.report(actions=[event['event_id']], outputs=[output], proposals=[pin])
        evt, draft = 'event-draft.json', 'report-unsubmitted.json'
        team_case.private_write_bytes(self.directory, evt, payload(event))
        team_case.private_write_bytes(self.directory, draft, payload(report))

        def submit(verb, name):
            return self.cmd(verb, None, '--input-file', name)

        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            self.assertIn('assigned worker terminal', submit('journal', evt)['next_action'])
        with patch.dict(os.environ, HC_TERMINAL_ID='t7'):
            self.assertIn('assigned worker terminal', submit('report', draft)['next_action'])
        with patch.dict(self.obs, session_file=str(self.home / 'other-session')):
            self.assertIn('native session', submit('journal', evt)['next_action'])
        team_case.save_case(self.directory, self.m | {'state': 'launched'})
        self.assertIn('ready', submit('journal', evt)['next_action'])
        team_case.save_case(self.directory, self.m)
        self.assertIn('published journal event_id', submit('report', draft)['next_action'])
        self.assertEqual((self.directory / 'journal.jsonl').read_bytes(), b'')
        self.assertFalse((self.directory / 'report.json').exists())

        self.assertEqual(submit('journal', evt), {'status': 'journaled', 'event_id': event['event_id']})
        for incomplete in (self.report(), report | {'outputs': []}, report | {'proposals': []}):
            self.assertEqual(self.cmd('report', incomplete)['status'], 'blocked')
        self.assertEqual(submit('report', draft)['status'], 'reported')
        final = (self.directory / 'report.json').stat()
        receipt = self.directory / work.REPORT_RECEIPT
        receipt_inode = receipt.stat().st_ino
        self.assertEqual(submit('report', draft)['status'], 'reported')
        self.assertEqual(receipt.stat().st_ino, receipt_inode)
        self.assertEqual(submit('journal', evt)['status'], 'journaled')
        self.assertIn('different final report', self.cmd('report', report | {'summary': 'Rewritten.'})['next_action'])
        self.assertIn('final report', self.cmd('journal', self.event())['next_action'])
        self.assertEqual((self.directory / 'report.json').stat().st_ino, final.st_ino)
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            result = self.cmd('checkin')
        self.assertEqual((result['status'], result['journal'], result['report']), ('checked_in', [event], report))
        self.assertEqual(result['report_publication'], {'status': 'published', 'sha256':
                         hashlib.sha256((self.directory / 'report.json').read_bytes()).hexdigest()})
        self.assertEqual((self.directory / draft).read_bytes(), payload(report))
        self.assertEqual(prepared_file.read_bytes(), prepared)
        self.assertEqual(result_file.read_bytes(), b'Already completed.')

    def test_interrupted_publication_never_blesses_the_remaining_report_on_retry(self):
        self.start()
        report = self.report()
        create = team_case.private_create

        def stop_before_receipt(directory, name, doc):
            if name == work.REPORT_RECEIPT:
                raise OSError('private-value')
            create(directory, name, doc)

        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            pending = self.cmd('checkin')
        self.assertEqual((pending['status'], pending['report_publication']),
                         ('awaiting_report', {'status': 'absent', 'sha256': None}))
        with patch.object(team_case, 'private_create', side_effect=stop_before_receipt):
            stopped = self.cmd('report', report)
        self.assertEqual(stopped['status'], 'blocked')
        self.assertIn('checkin', stopped['next_action'])
        self.assertNotIn('private-value', str(stopped))
        self.assertEqual(self.cmd('report', report)['status'], 'blocked')
        self.assertFalse((self.directory / work.REPORT_RECEIPT).exists())
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            staged = self.cmd('checkin')
        self.assertEqual((staged['status'], staged['report']), ('report_unverified', report))
        self.assertEqual(staged['report_publication'], {'status': 'unverified', 'reason': 'receipt_missing',
                         'sha256': hashlib.sha256((self.directory / 'report.json').read_bytes()).hexdigest()})

    def test_uncertain_publication_with_both_files_visible_allows_exact_retry(self):
        self.start()
        report = self.report()
        create = team_case.private_create

        def stop_after_receipt(directory, name, doc):
            create(directory, name, doc)
            if name == work.REPORT_RECEIPT:
                raise OSError

        with patch.object(team_case, 'private_create', side_effect=stop_after_receipt):
            self.assertEqual(self.cmd('report', report)['status'], 'blocked')
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            self.assertEqual(self.cmd('checkin')['report_publication']['status'], 'published')
        self.assertEqual(self.cmd('report', report)['status'], 'reported')
        self.assertEqual(self.cmd('report', report | {'summary': 'Changed.'})['status'], 'blocked')

    def test_receipt_requires_exact_scope_and_report_bytes(self):
        self.start()
        report = self.report()
        self.assertEqual(self.cmd('report', report)['status'], 'reported')
        path = self.directory / 'report.json'
        receipt_path = self.directory / work.REPORT_RECEIPT
        original = path.read_bytes()
        receipt = receipt_path.read_bytes()
        for field in work.IDS:
            with self.subTest(field=field):
                team_case.private_write(self.directory, receipt_path.name, json.loads(receipt) | {field: uid()})
                with patch.dict(os.environ, MAVEN_ROLE='leader'):
                    checked = self.cmd('checkin')
                self.assertEqual((checked['status'], checked['report_publication']['reason'], checked['report']),
                                 ('report_unverified', 'receipt_mismatch', report))
                self.assertEqual(self.cmd('report', report)['status'], 'blocked')
        receipt_path.write_bytes(b'{')
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            checked = self.cmd('checkin')
            self.assertEqual((checked['report_publication']['reason'], checked['report']), ('receipt_mismatch', report))
            receipt_path.chmod(0o644)
            self.assertEqual(self.cmd('checkin')['report_publication']['reason'], 'receipt_unreadable')
        receipt_path.chmod(0o600)
        receipt_path.write_bytes(receipt)
        # Same JSON testimony, different stored bytes (no terminating newline).
        changed = original.removesuffix(b'\n')
        path.write_bytes(changed)
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            checked = self.cmd('checkin')
        self.assertEqual((checked['status'], checked['report']), ('report_unverified', report))
        self.assertEqual(checked['report_publication'], {'status': 'unverified', 'reason': 'receipt_mismatch',
                         'sha256': hashlib.sha256(changed).hexdigest()})
        path.unlink()
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            self.assertEqual(self.cmd('checkin')['report_publication'], {'status': 'unverified', 'sha256': None,
                                                                         'reason': 'report_missing'})
        self.assertEqual(self.cmd('report', report)['status'], 'blocked')
        self.assertFalse(path.exists())

    def test_publication_aliases_are_canonical_not_authority_or_looser_storage(self):
        self.start()
        event = self.event()
        report = self.report(actions=[event['event_id']])
        own = self.m['name']
        foreign = own + '-other'
        for change in ({'actor': foreign}, {'authority': {'actor': own, 'interaction_id': 'turn',
                       'operation_id': 'op', 'receipt_id': 'claimed'}}):
            self.assertIn('actor', self.cmd('journal', event | change)['next_action'])
        self.assertEqual(self.cmd('journal', event | {'actor': own})['status'], 'journaled')
        self.assertEqual(self.cmd('journal', event)['event_id'], event['event_id'])
        self.assertEqual(self.cmd('report', report | {'verdict': 'completed'}), {'status': 'reported', 'verdict': 'complete'})
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            result = self.cmd('checkin')
            self.assertEqual((result['journal'], result['report']), ([event], report))
            # Alias handling is a worker submission feature, never a relaxation of the stored artifact schema.
            team_case.private_write(self.directory, 'report.json', report | {'verdict': 'completed'})
            self.assertIn('verdict', self.cmd('checkin')['next_action'])
            team_case.private_write_bytes(self.directory, 'journal.jsonl', payload(event | {'actor': own}))
            self.assertIn('Stored journal record 1', self.cmd('checkin')['next_action'])

    def test_prepublication_lock_timeout_and_uncertain_write_have_distinct_recovery(self):
        self.start()
        event = self.event()
        with project_binding_lock(self.home, self.root, shared=False), patch('tools.coordination.LOCK_TIMEOUT', 0):
            blocked = self.cmd('journal', event)
            self.assertEqual(blocked['error'], 'worker_case_busy')
            self.assertIn('published nothing', blocked['next_action'])
        self.assertEqual((self.directory / 'journal.jsonl').read_bytes(), b'')

        write = team_case.private_write_bytes
        def fail_after_publication(*args):
            write(*args)
            raise OSError('private-value')
        with patch.object(team_case, 'private_write_bytes', side_effect=fail_after_publication):
            uncertain = self.cmd('journal', event)
        self.assertIn('checkin', uncertain['next_action'])
        self.assertNotIn('private-value', json.dumps(uncertain))
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            self.assertEqual(self.cmd('checkin')['journal'], [event])
        self.assertEqual(self.cmd('journal', event)['status'], 'journaled')
        self.assertEqual(self.cmd('report', self.report(actions=[event['event_id']]))['status'], 'reported')

    def test_cli_exit_status_reports_blocked_even_with_json_stdout(self):
        self.start()
        argv = ['report', '--directory', str(self.directory)]
        for data, hint in ((b'plain text', 'UTF-8 JSON'), (payload(self.report(actions=[uid()])), 'event_id')):
            out = StringIO()
            with redirect_stdout(out), patch.object(sys, 'stdin', SimpleNamespace(buffer=BytesIO(data))):
                self.assertEqual(team_cli.main(argv), 2)
            blocked = json.loads(out.getvalue())
            self.assertEqual(blocked['status'], 'blocked')
            self.assertIn(hint, blocked['next_action'])
        # Actual process exit from the public entrypoint, outside the verified terminal (no live hc calls).
        env = os.environ.copy()
        del env['HC_TERMINAL_ID']
        with Popen([sys.executable, '-m', 'tools.team_cli', *argv], env=env, stdin=PIPE, stdout=PIPE, stderr=PIPE) as proc:
            stdout, stderr = proc.communicate(input=payload(self.report()), timeout=10)
            self.assertEqual(proc.returncode, 2, stderr)
            self.assertIn('assigned worker terminal', json.loads(stdout)['next_action'])

    def test_draft_input_rejects_paths_nonprivate_files_and_invalid_json(self):
        self.start()
        draft = self.directory / 'draft.json'
        team_case.private_write_bytes(self.directory, draft.name, payload(self.report()))
        (self.directory / 'linked.json').symlink_to(draft)
        for name in (str(draft), '../draft.json', 'missing.json', 'linked.json', 'report.json'):
            with self.subTest(name=name):
                self.assertEqual(self.cmd('report', None, '--input-file', name)['status'], 'blocked')
        for raw, mode, hint in ((payload(self.report()), 0o644, '0600'),
                                (payload(self.report()) * 2, 0o600, 'JSON'),
                                (b'{"schema":1,"schema":1}', 0o600, 'duplicate'),
                                (b'\xff', 0o600, 'UTF-8'), (b'', 0o600, 'empty'),
                                (b' ' * (work.DOC_LIMIT + 1), 0o600, 'limit')):
            with self.subTest(mode=mode, hint=hint):
                draft.write_bytes(raw)
                draft.chmod(mode)
                result = self.cmd('report', None, '--input-file', draft.name)
                self.assertIn(hint, result['next_action'])
        self.assertFalse((self.directory / 'report.json').exists())

    def test_direct_decision_report_requires_owner_interaction_and_exact_accepted_record(self):
        self.start()
        ident = uid()
        owner = self.event(kind='owner_decision', actor='owner', operation_id='turn-owner')
        self.assertEqual(self.cmd('journal', owner)['status'], 'journaled')
        def submit(pin, interaction='turn-owner'):
            decision = dict(decision_id=ident, entry_sha256=pin, interaction_id=interaction)
            return self.cmd('report', self.report(actions=[owner['event_id']], decisions=[decision]))
        self.assertEqual(submit('0' * 64)['status'], 'blocked')
        with LocalApplication().local(self.root, project_id=self.m['project_id']) as store:
            data = {'title': 'Use fixture', 'rationale': 'Owner chose fixture', 'state': 'proposed'}
            token = local_write(store, store.orient()['token'], 'decision', data, 'Synthetic choice', record_id=ident)['token']
            original = store.inventory(kind='decision')['items'][0]['digest']
        self.assertEqual(submit(original)['status'], 'blocked')
        with LocalApplication().local(self.root, project_id=self.m['project_id']) as store:
            local_write(store, token, 'decision', data | {'state': 'accepted'}, 'Confirmed choice', record_id=ident)
            accepted = store.inventory(kind='decision')['items'][0]['digest']
        self.assertEqual(submit(original)['status'], 'blocked')
        self.assertEqual(submit(accepted, 'call-review')['status'], 'blocked')
        self.assertEqual(submit(accepted)['status'], 'reported')
        self.assertEqual(self.cmd('checkin')['report']['decisions'],
                         [{'decision_id': ident, 'entry_sha256': accepted, 'interaction_id': 'turn-owner'}])

    def test_owner_decision_and_forwarded_proposal_are_not_execution(self):
        self.start()
        proposal_id, record_id, workflow_id = uid(), uid(), uid()
        proposal = {**self.base, 'proposal_id': proposal_id, 'record_id': record_id, 'use_home': False,
                    'expected_token': '0' * 64 + '.' + uid(), 'kind': 'decision', 'reason': 'Synthetic scope decision',
                    'data': {'title': 'Separate review', 'rationale': 'Keep the synthetic review separate.', 'state': 'accepted'}}
        team_case.private_write_bytes(self.directory, proposal_id + '.json', payload(proposal))
        receipt = team_proposals.validate(proposal_id)
        pin = {k: receipt[k] for k in ('proposal_id', 'record_id', 'sha256')}
        owner = self.event(kind='owner_decision', actor='owner', operation_id='turn-owner', owner_workflow_id=workflow_id)
        forwarded = self.event(kind='forwarded_proposal', status='attempted', owner_workflow_id=workflow_id, proposals=[pin],
                               authority={'actor': 'leader', 'interaction_id': 'turn-owner', 'operation_id': 'op-review',
                                          'receipt_id': 'receipt-7'})
        for event in (owner, forwarded):
            self.assertEqual(self.cmd('journal', event)['status'], 'journaled')
        report = self.report(actions=[owner['event_id'], forwarded['event_id']], proposals=[pin],
                             decisions=[dict(decision_id=record_id, proposal_id=proposal_id, interaction_id='turn-owner')],
                             owner_workflows=[dict(workflow_id=workflow_id, interaction_id='turn-owner', status='handed_back',
                                                   event_ids=[owner['event_id'], forwarded['event_id']])])
        self.assertEqual(self.cmd('report', report)['status'], 'reported')
        for change in [dict(actions=[uid()]), dict(proposals=[pin | {'sha256': 'f' * 64}]),
                       dict(decisions=[report['decisions'][0] | {'interaction_id': 'turn-missing'}]),
                       dict(owner_workflows=[report['owner_workflows'][0] | {'workflow_id': uid()}])]:
            with self.subTest(fields=list(change)):
                self.assertEqual(self.cmd('report', report | change)['status'], 'blocked')
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            checkin = self.cmd('checkin', None, '--offset', '2', '--limit', '1')
        self.assertEqual((checkin['journal'], checkin['report'], checkin['next_offset']), ([forwarded], report, None))
        self.assertTrue(checkin['testimony_only'])
        self.assertEqual(checkin['transport'], 'local_files')
        with LocalApplication().local(self.root, project_id=self.m['project_id']) as store:
            self.assertNotIn(record_id, {row['id'] for row in store.inventory()['items']})

    def test_remote_pull_anchors_machine_case_and_offsets_before_reading_worker_evidence(self):
        self.start()
        remote_root = Path('/disposable/nonlocal/project')
        remote = remote_root / '.maven' / 'team' / self.m['assignment_id'] / self.m['session_id']
        opts = ('--machine', 'work-node', '--observer', 'leader-node', '--cwd', str(self.root),
                '--assignment-id', self.m['assignment_id'], '--session-id', self.m['session_id'], '--offset', '2', '--limit', '1')
        manifest = self.m | {'cwd': str(remote_root)}
        hello = team_case.private_read(self.directory, 'hello.json') | {'cwd': str(remote_root)}
        events = [self.event() for _ in range(3)]
        for event in events:
            self.assertEqual(self.cmd('journal', event)['status'], 'journaled')
        report = self.report(actions=[e['event_id'] for e in events])
        self.assertEqual(self.cmd('report', report)['status'], 'reported')
        published = (self.directory / 'report.json').read_bytes()
        receipt = (self.directory / work.REPORT_RECEIPT).read_bytes()
        files = {'manifest.json': [payload(manifest)], 'hello.json': [payload(hello)],
                 'journal.jsonl': list(map(payload, events))}
        calls = []

        def hc(argv, **unused):
            self.assertEqual(argv[:5], ['hc', 'file', 'read', '--on', 'routed-host'])
            self.assertEqual(Path(argv[-1]).parent, remote)
            name = Path(argv[-1]).name
            lines = files.get(name)
            if name in ('report.json', work.REPORT_RECEIPT):
                self.assertEqual(len(argv), 6)  # Pull the full file without line projection.
                raw = b''.join(lines or [])
            else:
                self.assertEqual((argv[5], argv[7]), ('--offset', '--limit'))
                start, limit = int(argv[6]) - 1, int(argv[8])
                calls.append((name, start, limit))
                raw = b''.join((lines or [])[start:start + limit])
            return CompletedProcess(argv, 3 if lines is None else 0, raw, b'')

        self.run_hc.side_effect = hc
        route = self.enterContext(patch('tools.fleet_routes.verified_route', return_value='routed-host'))
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            route.side_effect = ValueError
            self.assertEqual(self.cmd('checkin', None, *opts, directory=remote)['status'], 'blocked')
            self.assertFalse(calls)
            route.assert_called_once_with('leader-node', 'work-node')
            route.side_effect = None
            files['manifest.json'] = [payload(manifest | {'session_id': uid()})]
            self.assertEqual(self.cmd('checkin', None, *opts, directory=remote)['status'], 'blocked')
            self.assertEqual([c[0] for c in calls], ['manifest.json'])
            files['manifest.json'] = [payload(manifest)]
            result = self.cmd('checkin', None, *opts, directory=remote)
        self.assertEqual((result['status'], result['transport'], result['journal'], result['next_offset']),
                         ('awaiting_report', 'herdr_file_pull', [events[1]], 3))
        self.assertIn(('journal.jsonl', 1, 2), calls)
        self.assertIn('next_action', result)
        self.assertEqual(result['report_publication'], {'status': 'absent', 'sha256': None})
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            for raw, proof, expected in [(published, None, 'receipt_missing'), (published, b'{', 'receipt_mismatch'),
                                         (published.rstrip(b'\n'), receipt, 'receipt_mismatch'), (published, receipt, None)]:
                with self.subTest(expected=expected):
                    files['report.json'] = [raw]
                    if proof is not None:
                        files[work.REPORT_RECEIPT] = [proof]
                    page = self.cmd('checkin', None, *opts, directory=remote)
                    self.assertEqual((page['status'], page['report'], page['journal']),
                                     ('report_unverified' if expected else 'checked_in', report, [events[1]]))
                    self.assertEqual(page['report_publication']['sha256'], hashlib.sha256(raw).hexdigest())
                    self.assertEqual(page['report_publication'].get('reason'), expected)
                    self.assertEqual(page['report_publication']['status'], 'unverified' if expected else 'published')


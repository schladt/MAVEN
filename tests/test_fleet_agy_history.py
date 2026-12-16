"""Synthetic Antigravity CLI hook streams and read-only CLI table fixtures only."""
import hashlib
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from tools import fleet_agy_history as history, team_case, team_readback, team_work as work


def uid():
    return str(uuid4())


class NativeHistoryTests(unittest.TestCase):
    spec = {'TypeName': 'research', 'Role': 'review', 'Prompt': 'Check the fixture.'}

    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root, self.child = uid(), uid()
        self.brain = base / 'profile/.gemini/antigravity-cli/brain'
        self.m = {'route': {'harness': 'agy'}, 'cwd': str(base), 'project_id': uid(), 'assignment_id': uid(),
                  'session_id': uid(), 'launch_id': uid(), 'session_dir': str(self.brain), 'conversation_id': self.root,
                  'session_file': str(self.path(self.root))}
        self.case = team_case.assignment_path(base, self.m['assignment_id'], self.m['session_id'])
        self.case.mkdir(mode=0o700, parents=True)
        self.start(self.root)
        self.receipt = {'team_role': 'worker', 'status': 'partial', 'project_id': self.m['project_id'],
                        'root_sha256': hashlib.sha256(str(base).encode()).hexdigest()}
        self.args = {'cwd': str(base), 'view': 'receipt'}
        self.run = self.enterContext(patch.object(subprocess, 'run', side_effect=AssertionError('offline only')))

    def path(self, sid):
        return self.brain / sid / '.system_generated/logs/transcript.jsonl'

    def emit(self, kind, sid=None, **fields):
        sid = sid or self.root
        data = {'hookEventName': kind, 'cwd': self.m['cwd'], 'conversationId': sid, 'rootConversationId': self.root,
                'transcriptPath': str(self.path(sid)), 'lastUserInput': 'private user message',
                'metadata': {'thinking': 'private reasoning'}, **fields}
        history.record(self.case, self.m, data)

    def start(self, sid):
        path = self.path(sid)
        path.parent.mkdir(parents=True)
        self.emit('SessionStart', sid)
        path.write_bytes(b'{"opaque":"private transcript"}\n')
        path.chmod(0o600)

    def call(self, ident, step, *, sid=None, name='mcp_maven_maven_context', args=None, result=None, **post):
        call = {'id': ident, 'name': name, 'args': self.args if args is None else args}
        self.emit('PreToolUse', sid, toolCall=call, stepIdx=step)
        self.emit('PostToolUse', sid, **{'toolCall': call, 'stepIdx': step,
                  'result': json.dumps(self.receipt) if result is None else result, **post})

    def context(self):
        return history.worker_context(self.m['session_file'], self.m)

    def preview(self):
        return history.native(self.case, self.m, live_preview=True)

    def test_projection_keeps_only_typed_calls_and_public_results(self):
        self.call('lazy', 3, name='call_mcp_tool', args={'ServerName': 'maven', 'ToolName': 'maven_context',
                                                       'Arguments': json.dumps(self.args)})
        self.call('delegate', 4, name='invoke_subagent', args={'Subagents': [self.spec]}, result='started')
        self.start(self.child)
        self.call('read', 1, sid=self.child, name='read_file', args={'Path': 'fixture'}, result='public result')
        self.call('failed', 2, sid=self.child, name='read_file', result='', error='private error detail')
        self.emit('Stop', self.child, fullyIdle=True)
        self.emit('Stop', fullyIdle=True)
        self.assertEqual(self.context(), 'lazy')
        ids = work._journal_ids(self.m['session_file'], self.m, None)['operations']
        self.assertEqual([row['operation_id'] for row in ids], ['lazy', 'delegate'])
        self.assertNotIn('Arguments', json.dumps(ids))
        gaps = set()
        with patch.object(history, 'lease') as lease:
            entries, pins, sessions = history.native(self.case, self.m, gaps=gaps)
        lease.assert_called_once_with(self.m, list(sessions))
        self.assertEqual(sessions, {sid: str(self.path(sid)) for sid in (self.root, self.child)})
        self.assertEqual(set(pins), {'agy-history.json', 'agy-history.jsonl'})
        self.assertIn('opaque_history', gaps)
        self.assertEqual(entries[self.child + ':call:read']['result']['text'], ['public result'])
        self.assertTrue(entries[self.child + ':call:failed']['result']['is_error'])
        projection = json.dumps(entries) + history.history_path(self.m).read_text()
        for secret in ('private user message', 'private transcript', 'private reasoning', 'private error detail'):
            self.assertNotIn(secret, projection)

    def test_native_summary_is_outer_metadata_only(self):
        wrapped = {'ServerName': 'maven', 'ToolName': 'maven_context', 'Arguments': self.args}
        self.call('wrapped', 1, name='call_mcp_tool', args=wrapped | {'toolSummary': 'Load context'})
        self.assertEqual(self.context(), 'wrapped')
        self.call('nested', 2, name='call_mcp_tool', args=wrapped | {'Arguments': self.args | {'toolSummary': 'extra'}})
        with self.assertRaises(work.EvidenceError):
            self.context()
        direct = self.args | {'toolSummary': 'Load receipt'}
        self.call('direct', 3, args=direct)
        self.assertEqual(self.context(), 'direct')
        for step, extra in enumerate(({'toolSummary': {}}, {'unknown': 'extra'}, {'cwd': '/different'}), 4):
            self.call(f'bad-{step}', step, args=direct | extra)
            with self.assertRaises(work.EvidenceError):
                self.context()
        work.verify_context(self.m, self.m['session_file'], 'direct')

    def test_no_prose_shell_echo_child_or_old_context_as_fresh_receipt(self):
        self.call('echo', 1, name='run_command', args={'CommandLine': 'echo ...'})
        self.start(self.child)
        self.call('child', 1, sid=self.child)
        with self.assertRaises(work.EvidenceError):
            self.context()
        self.call('real', 3)
        self.assertEqual(self.context(), 'real')
        for step, changes in enumerate(({'args': {**self.args, 'cwd': '/different'}}, {'error': 'failed'},
                                         {'result': json.dumps(self.receipt | {'team_role': 'leader'})},
                                         {'result': '{"status":"consulted",' + json.dumps(self.receipt)[1:]},
                                         {'name': 'call_mcp_tool', 'args': {'ServerName': 'elsewhere',
                                          'ToolName': 'maven_context', 'Arguments': self.args}}), 4):
            with self.subTest(step=step):
                self.call('retry-' + str(step), step, **changes)
                with self.assertRaises(work.EvidenceError):
                    self.context()
                work.verify_context(self.m, self.m['session_file'], 'real')

    def test_current_command_is_not_already_an_observed_operation(self):
        self.call('receipt', 1)
        call = {'id': 'current', 'name': 'run_command', 'args': {'CommandLine': 'maven-fleet journal-ids'}}
        self.emit('PreToolUse', toolCall=call, stepIdx=4)
        self.assertEqual(self.context(), 'receipt')
        ops = list(history.journal_operations(self.m['session_file'], self.m))
        self.assertEqual(ops, [('receipt', 'tool', 'mcp_maven_maven_context')])
        self.call('later', 6)
        with self.assertRaises(work.EvidenceError):
            self.context()

    def test_unobserved_delegation_cannot_be_closed(self):
        self.call('delegate', 3, name='invoke_subagent', args=self.spec, result='started')
        self.emit('Stop', fullyIdle=True)
        with self.assertRaisesRegex(work.EvidenceError, 'child'):
            history.native(self.case, self.m)

    def test_singleton_and_batch_keep_all_nested_children(self):
        second, third = uid(), uid()
        self.call('single', 1, name='invoke_subagent', args=self.spec, result='started')
        self.start(self.child)
        self.call('batch', 1, sid=self.child, name='invoke_subagent',
                  args={'Subagents': [self.spec, self.spec | {'Role': 'second'}]}, result='started')
        self.start(second)
        self.call('second', 1, sid=second, name='read_file', args={'Path': 'fixture'}, result='second output')
        for sid in (self.root, self.child, second):
            self.emit('Stop', sid, fullyIdle=True)
        with self.assertRaisesRegex(work.EvidenceError, 'child'):
            history.native(self.case, self.m)
        self.start(third)
        self.call('third', 1, sid=third, name='read_file', args={'Path': 'fixture'}, result='third output')
        self.emit('Stop', third, fullyIdle=True)
        with patch.object(history, 'lease'):
            entries, _, sessions = history.native(self.case, self.m)
        self.assertEqual(set(sessions), {self.root, self.child, second, third})
        self.assertEqual(entries[third + ':call:third']['result']['text'], ['third output'])
        self.assertEqual(entries[self.root + ':call:single']['arguments'], self.spec)

    def test_failed_native_operations_cannot_supply_confirmed_testimony(self):
        self.call('failed', 1, name='invoke_subagent', args=self.spec, result='rejected', error='denied')
        self.call('shell', 2, name='run_command', args={'CommandLine': 'false'},
                  result='Command exited with code 1.\n\nCommand output:\nfailed')
        self.call('empty', 3, name='read_file', args={'Path': 'fixture'}, result='')
        self.emit('Stop', fullyIdle=True)
        with patch.object(history, 'lease'):
            entries, _, ids = history.native(self.case, self.m)
        self.assertTrue(entries[self.root + ':call:failed']['result']['is_error'])
        self.assertEqual(set(ids), {self.root})
        for name in ('failed', 'shell', 'empty'):
            with self.subTest(name=name), self.assertRaisesRegex(work.EvidenceError, 'cannot confirm'):
                work._verify_journal_operation(self.m['session_file'], self.m, {'status': 'confirmed', 'operation_id': name})

    def test_declined_read_does_not_block_hello_or_supply_testimony(self):
        self.call('context', 1)
        path = self.path(self.root)
        with path.open('ab') as out:
            out.write(b'{"step_index":2}\n')
        self.emit('PreToolUse', toolCall={'id':'read', 'name':'read_file', 'args':{'Path':'fixture'}}, stepIdx=3)
        with path.open('ab') as out:
            out.write(b'{"step_index":3,"type":"GENERIC","status":"CANCELED","source":"MODEL"}\n')
        with self.assertRaises(work.EvidenceError):
            self.context()  # Not yet pinned by a later callback.
        self.emit('PreToolUse', toolCall={'id':'hello', 'name':'run_command', 'args':{}}, stepIdx=5)
        self.assertEqual(self.context(), 'context')
        with self.assertRaises(work.EvidenceError):
            history.verify_operation(self.m['session_file'], self.m, {'operation_id':'read', 'status':'confirmed'})
        entries = self.preview()[0]
        self.assertNotIn('result', entries[self.root + ':call:read'])
        path.write_bytes(path.read_bytes().replace(b'CANCELED', b'FINISHED'))
        with self.assertRaises(work.EvidenceError):
            self.context()

    def test_wrong_step_cancellation_cannot_clear_a_pending_read(self):
        self.emit('PreToolUse', toolCall={'id':'read', 'name':'read_file', 'args':{}}, stepIdx=3)
        with self.path(self.root).open('ab') as out:
            out.write(b'{"step_index":4,"type":"GENERIC","status":"CANCELED","source":"MODEL"}\n')
        self.call('context', 5)
        with self.assertRaises(work.EvidenceError):
            self.context()

    def test_orphan_post_hook_cannot_attest_denied_or_skipped_call(self):
        self.emit('PostToolUse', toolCall={'id': 'denied', 'name': 'mcp_maven_maven_context', 'args': self.args},
                  stepIdx=3, result=json.dumps(self.receipt))
        with self.assertRaises(work.EvidenceError):
            self.context()

    def test_unpaired_or_modified_calls_cannot_be_credited(self):
        self.call('good', 3)
        self.emit('PreToolUse', toolCall={'id': 'retry', 'name': 'mcp_maven_maven_context', 'args': self.args}, stepIdx=6)
        with self.assertRaises(work.EvidenceError):
            self.context()
        self.emit('PostToolUse', toolCall={'id': 'retry', 'name': 'mcp_maven_maven_context', 'args': {}},
                  stepIdx=6, result=json.dumps(self.receipt))
        with self.assertRaises(work.EvidenceError):
            self.preview()

    def test_duplicate_call_or_result_cannot_be_a_second_receipt(self):
        self.call('one', 1)
        self.call('one', 2)
        with self.assertRaises(work.EvidenceError):
            work.verify_context(self.m, self.m['session_file'], 'one')

    def test_unknown_visibility_root_cwd_and_path_fail_closed(self):
        for changes in ({'visibility': 'hidden'}, {'rootConversationId': self.child}, {'cwd': '/another-project'},
                        {'transcriptPath': str(self.path(self.child))}):
            with self.subTest(changes=changes), self.assertRaises(work.EvidenceError):
                self.emit('Stop', fullyIdle=True, **changes)

    def test_only_complete_idle_history_can_stop_or_resume(self):
        self.call('real', 2)
        self.emit('Stop', fullyIdle=False)
        with self.assertRaises(work.EvidenceError):
            work.pin_resume_boundary(self.m['session_file'], self.m)
        self.emit('Stop', fullyIdle=True)
        boundary = work.pin_resume_boundary(self.m['session_file'], self.m)
        self.m.update(resume_boundary=boundary, launch_id=uid(), prior_launch={'hello': {'context_call_id': 'real'}})
        self.emit('SessionStart')
        with self.assertRaises(work.EvidenceError):
            self.context()
        self.call('new', 8)
        self.assertEqual(self.context(), 'new')
        with self.assertRaises(work.EvidenceError):
            work.verify_context(self.m, self.m['session_file'], 'real')
        self.m['resume_boundary'] = {**boundary, 'sha256': '0' * 64}
        with self.assertRaises(work.EvidenceError):
            self.context()

    def test_rewinds_rewrites_and_extra_unobserved_tail_are_not_evidence(self):
        self.call('one', 4)
        path = self.path(self.root)
        with path.open('ab') as out:
            out.write(b'{"step": 2}\n')
        self.emit('Stop', fullyIdle=True)
        original = path.read_bytes()
        for changed in (original.replace(b'private', b'changed'), original[:-3], original + b'{}\n'):
            path.write_bytes(changed)
            with self.assertRaises(work.EvidenceError):
                self.preview()
        path.write_bytes(original)
        self.call('rewind', 2)
        with self.assertRaises(work.EvidenceError):
            self.context()

    def test_history_deletion_replacement_and_truncation_are_not_accepted(self):
        self.call('context', 1)
        path = history.history_path(self.m)
        original = path.read_bytes()
        for changed in (original.replace(b'context', b'changed'), original[:original.index(b'\n') + 1]):
            path.write_bytes(changed)
            with self.assertRaises(work.EvidenceError):
                self.context()
        team_case.private_write_bytes(self.case, path.name, original)
        with self.assertRaises(work.EvidenceError):
            self.context()

    def test_partial_and_changed_native_transcript_files_are_not_accepted(self):
        self.call('context', 1)
        path = self.path(self.root)
        path.chmod(0o644)
        with self.assertRaises(work.EvidenceError):
            self.context()
        path.chmod(0o600)
        with path.open('ab') as out:
            out.write(b'{"partial":')
        with self.assertRaises(work.EvidenceError):
            self.emit('Stop', fullyIdle=True)

    def test_stopped_reader_rejects_missing_tool_result_or_stop(self):
        self.call('context', 1)
        with self.assertRaises(work.EvidenceError):
            history.native(self.case, self.m)
        self.emit('PreToolUse', toolCall={'id': 'missing', 'name': 'read_file', 'args': {}}, stepIdx=3)
        self.emit('Stop', fullyIdle=True)
        with self.assertRaises(work.EvidenceError):
            history.native(self.case, self.m)

    def test_only_exact_native_command_failure_is_routine(self):
        args = {'CommandLine': 'maven-fleet hello --directory ' + str(self.case), 'WaitMsBeforeAsync': 8000}
        text = 'Command exited with code 2.\n\nCommand output:\n' + json.dumps(
            {'status': 'blocked', 'error': 'worker_case_busy', 'next_action': work._BUSY_RECOVERY})
        row = {'disposition': 'nonmaterial', 'events': [], 'decisions': []}
        self.call('hello', 2, name='run_command', args=args, result=text)
        entry = self.preview()[0][self.root + ':call:hello']
        self.assertTrue(team_readback.routine_nonmaterial(entry, row, self.case))
        entry['arguments']['CommandLine'] += '; echo extra'
        self.assertFalse(team_readback.routine_nonmaterial(entry, row, self.case))

    def probes(self, *outputs):
        if 'conversation_id' in self.m:
            proof = {k: self.m[k] for k in ('conversation_id', 'session_file')}
            self.enterContext(patch('tools.fleet_agy.verify_record', return_value=proof))
        self.enterContext(patch('tools.fleet_agy.native_environment', return_value={'HOME': '/synthetic'}))
        binary = Path(self.m['cwd']) / 'agy'
        binary.write_bytes(b'synthetic, never executed')
        binary.chmod(0o700)
        self.m['route']['executable'] = str(binary)
        self.run.side_effect = [subprocess.CompletedProcess([], 0, output.encode(), b'') for output in outputs]

    def inventory(self, status='idle'):
        return ('Saved conversations: 2 (total 8.0 MB)\nID SIZE MODIFIED STATUS TITLE\n'
                f'{self.root} 5.0 MB 2026-12-15 14:30 idle A\n{self.child} 3.0 MB 2026-12-15 14:31 {status} B\n')

    def tree(self):
        return ('Matched 1 main conversation(s) and 1 subagent(s) to delete (8.0 MB on disk):\nID SIZE MODIFIED ROLE TITLE\n'
                f'{self.root} 5.0 MB 2026-12-15 14:30 main A\n└─ {self.child} 3.0 MB 2026-12-15 14:31 subagent B\n'
                'Dry run only; no changes made.\n')

    def single_tree(self):
        return ('Matched 1 main conversation(s) and 0 subagent(s) to delete (5.0 MB on disk):\nID SIZE MODIFIED ROLE TITLE\n'
                f'{self.root} 5.0 MB 2026-12-15 14:30 main A\nDry run only; no changes made.\n')

    def root_only(self):
        return self.inventory().replace(': 2 (', ': 1 (').rsplit(self.child, 1)[0]

    def test_independent_main_absence_only_for_reviewed_single_conversation(self):
        self.probes(self.root_only(), self.single_tree(), 'Saved conversations: 0 (total 0 B)\n')
        self.assertFalse(history.deleted(self.m, [self.root]))
        self.assertTrue(history.deleted(self.m, [self.root]))
        self.assertEqual([call.args[0] for call in self.run.call_args_list], [
            [self.m['route']['executable'], 'conversations', 'list', '--limit', '0'],
            [self.m['route']['executable'], 'conversations', 'clean', '--dry-run', self.root],
            [self.m['route']['executable'], 'conversations', 'list', '--limit', '0']])
        self.assertTrue(all(call.kwargs['env'] == {'HOME': '/synthetic'} for call in self.run.call_args_list))

    def test_main_only_list_requires_complete_matching_idle_tree(self):
        self.start(self.child)
        self.probes(self.root_only(), self.tree(), self.root_only(), self.single_tree(), self.root_only(),
                    'Skipped active conversation tree.\n' + self.tree(), self.inventory(), self.tree().replace(self.child, uid()))
        ids = [self.root, self.child]
        history.lease(self.m, ids)
        self.assertEqual(self.run.call_args.args[0][-2:], ['--dry-run', self.root])
        for reason in ('missing child', 'active skip', 'other child'):
            with self.subTest(reason=reason), self.assertRaises(work.EvidenceError):
                history.lease(self.m, ids)

    def test_ambiguous_or_active_inventory_never_proves_release(self):
        self.start(self.child)
        self.probes(self.inventory('active'), self.inventory().replace(self.root, self.child),
                    self.inventory().replace(': 2 (', ': 3 ('), 'Saved conversations: 0\n')
        for reason in ('active', 'duplicate', 'truncated', 'missing root'):
            with self.subTest(reason=reason), self.assertRaises(work.EvidenceError):
                history.lease(self.m, [self.root, self.child])

    def test_never_infer_child_deletion_from_missing_main(self):
        self.start(self.child)
        self.probes(self.inventory(), self.inventory().replace(self.root, uid()), 'Saved conversations: 0\n')
        with self.assertRaises(work.EvidenceError):
            history.deleted(self.m, [self.root])
        for reason in ('still present', 'orphan visible', 'child status hidden'):
            with self.subTest(reason=reason), self.assertRaisesRegex(work.EvidenceError, 'omit children'):
                history.deleted(self.m, [self.root, self.child])

    def test_uninvoked_session_start_requires_positive_stop_proof_and_idle_tree(self):
        proof = {k: self.m.pop(k) for k in ('session_file', 'conversation_id')}
        self.path(self.root).unlink()  # SessionStart preceded transcript creation.
        self.probes(self.root_only(), self.single_tree(), self.root_only().replace('idle', 'active'))
        with patch('tools.fleet_agy.verify_uninvoked', return_value=proof) as verify:
            entries, pins, sessions = history.native(self.case, self.m, pre_hello=True)
            self.assertEqual(entries, {})
            self.assertEqual(set(pins), {history.HISTORY, history.CHECKPOINT})
            self.assertEqual(sessions, {self.root: proof['session_file']})
            with self.assertRaises(work.EvidenceError):
                history.native(self.case, self.m, pre_hello=True)
            verify.return_value = None
            with self.assertRaises(work.EvidenceError):
                history.native(self.case, self.m, pre_hello=True)

    def test_no_conversation_requires_positive_empty_inventory_and_no_history(self):
        self.m.pop('conversation_id')
        self.m.pop('session_file')
        self.probes(self.root_only(), 'Saved conversations: 0\n')
        with patch('tools.fleet_agy.verify_uninvoked', return_value={'conversation_id': None, 'session_file': None}):
            with self.assertRaises(work.EvidenceError):
                history.native(self.case, self.m, pre_hello=True)
            self.m['session_id'] = uid()
            directory = history.history_path(self.m).parent
            directory.mkdir(mode=0o700)
            with self.assertRaises(work.EvidenceError):
                history.native(directory, self.m, pre_hello=True)
            self.assertEqual(history.native(directory, self.m, pre_hello=True), ({}, {}, {}))

    def test_preinvocation_proof_cannot_conceal_tools(self):
        proof = {k: self.m.pop(k) for k in ('session_file', 'conversation_id')}
        self.call('exposed', 1)
        self.emit('Stop', fullyIdle=True)
        with patch('tools.fleet_agy.verify_uninvoked', return_value=proof):
            with self.assertRaises(work.EvidenceError):
                history.native(self.case, self.m, pre_hello=True)

    def test_preinvocation_proof_cannot_conceal_an_active_stop(self):
        proof = {k: self.m.pop(k) for k in ('session_file', 'conversation_id')}
        self.emit('Stop', fullyIdle=False)
        with patch('tools.fleet_agy.verify_uninvoked', return_value=proof):
            with self.assertRaises(work.EvidenceError):
                history.native(self.case, self.m, pre_hello=True)

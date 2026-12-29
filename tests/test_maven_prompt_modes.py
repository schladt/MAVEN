"""Instruction-only requests use normal native continuity, not a second execution path."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from tools.maven.hooks import adapters, agy_hook_runner


class PromptModes(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.workspace = self.root / 'workspace'
        self.workspace.mkdir()
        self.logs = self.root / 'brain/test/.system_generated/logs'
        self.logs.mkdir(parents=True)
        self.transcript = self.logs / 'transcript.jsonl'
        self.pid = str(uuid4())

    def test_native_agy_uses_normal_restore_and_capture_without_a_tool_gate_or_plan_writer(self):
        shipped = json.loads((adapters.hooks_dir() / 'agy_hooks.json').read_text())
        rendered = adapters.render_agy_hooks(['python3', '-B', '-m', 'tools.maven.hooks.agy_hook_runner'],
                                             root_path=self.root, workspace_scoped=True)
        for doc in (rendered, shipped):
            self.assertNotIn('PreToolUse', doc['maven'])
        calls = []

        def request(op, args):
            calls.append(op)
            if op == 'memory.restore':
                return dict(rendered_context='ordinary memory', delivery_id='restore')
            return {}

        for command in ('/chat-only', '/plan-only'):
            calls.clear()
            text = f'Explain the migration {command}'
            self.transcript.write_text(json.dumps(dict(step_index=0, type='USER_INPUT', content=text)) + '\n' +
                                       json.dumps(dict(step_index=1, type='PLANNER_RESPONSE', content='# Migration')) + '\n')

            def event(name, **kw):
                payload = dict(hookEventName=name, lastUserInput=text, conversationId=str(command[1:]),
                               cwd=str(self.workspace), transcriptPath=str(self.transcript), **kw)
                return agy_hook_runner.process_hook_event(request, payload, project_id=self.pid, runtime_root=self.root)

            self.assertEqual(event('PreToolUse', toolCall={'name': 'read_file'}), {})
            self.assertEqual(calls, [])
            steps = event('PreInvocation')['injectSteps']
            self.assertEqual([s['systemMessage']['systemMessage'] for s in steps], ['ordinary memory'])
            self.assertEqual(event('Stop', executionNum=0, terminationReason='NO_TOOL_CALL'), {'decision': 'allow'})
            self.assertIn('turn.capture', calls)
            self.assertFalse([op for op in calls if op.startswith('discussion.')])
            self.assertEqual(list(self.workspace.iterdir()), [])

    def test_suffixes_and_answers_advance_normal_incremental_cursors(self):
        sessions = self.root / 'sessions'
        sessions.mkdir()
        for parser, path in [(adapters.parse_omp_transcript, sessions / 's.jsonl'),
                             (adapters.parse_agy_transcript, self.transcript)]:
            def append(role, content):
                with path.open('a') as out:
                    out.write(json.dumps(dict(role=role, content=content)) + '\n')
            append('user', 'topic /plan-only')
            first = parser(path)
            self.assertEqual([e['content'] for e in first['events']], ['topic /plan-only'])
            self.assertEqual(first['next_byte_offset'], path.stat().st_size)
            append('assistant', 'plan')
            append('user', 'MAVEN request: /chat-only question')
            append('assistant', 'answer')
            tail = parser(path, byte_offset=first['next_byte_offset'])
            self.assertEqual([e['content'] for e in tail['events']],
                             ['plan', 'MAVEN request: /chat-only question', 'answer'])
            self.assertEqual(tail['next_byte_offset'], path.stat().st_size)

    def test_truncated_rows_never_publish_previews_borrow_sibling_or_block_complete_rows(self):
        rows = [dict(type='USER_INPUT', step_index=0, content='partial input'),
                dict(type='PLANNER_RESPONSE', step_index=1, content='partial response'),
                dict(type='SYSTEM_MESSAGE', step_index=2, metadata={'maven_delivery_id': 'unverified'}),
                dict(type='COMPACTION', step_index=3, summary='partial summary')]
        (self.logs / 'transcript_full.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in rows))
        compact = ''.join(json.dumps(dict(row, truncated_fields=['content'])) + '\n' for row in rows)
        complete = json.dumps(dict(type='USER_INPUT', step_index=4, content='<USER_REQUEST>next</USER_REQUEST>metadata'))
        self.transcript.write_text(compact + complete)
        first = adapters.parse_agy_transcript(self.transcript)
        self.assertEqual(first['events'], [])
        self.assertEqual(first['confirmed_deliveries'], [])
        self.assertEqual(first['compactions'], [])
        self.assertEqual(first['next_byte_offset'], len(compact.encode()))
        with self.transcript.open('a') as out:
            out.write('\n')
        tail = adapters.parse_agy_transcript(self.transcript, byte_offset=first['next_byte_offset'])
        self.assertEqual([e['content'] for e in tail['events']], ['next'])

    def test_omp_only_forwards_typed_commands_and_keeps_capture_active(self):
        runner = self.root / 'runner'
        runner.write_text('#!/bin/sh\ncat >/dev/null\necho "$4" >> calls\necho "{}"\n')
        runner.chmod(0o700)
        (self.root / 'hook.mjs').write_text(adapters.render_omp_extension(runner, self.root, self.pid))
        driver = r'''
import ext from './hook.mjs';
import assert from 'node:assert/strict';
import fs from 'node:fs';
const hooks = {}, commands = {}, sent = [];
ext({on: (n,f) => hooks[n] = f, registerCommand: (n,s) => commands[n] = s.handler,
     sendUserMessage: text => sent.push(text)});
const ctx = {cwd:process.argv[2], sessionManager:{getSessionId:()=> 'test',getSessionFile:()=> 'session.jsonl'}};
const start = prompt => hooks.before_agent_start({prompt,systemPrompt:['base']},ctx);
for (const command of ['chat-only','plan-only']) {
  await commands[command]('explain', ctx);
  const typed = sent.pop();
  assert.equal(typed, `MAVEN request: /${command} explain`);
  for (const prompt of [typed, `explain /${command}`]) {
    assert.equal((await start(prompt))?.systemPrompt, undefined);
    assert.equal(hooks.tool_call?.({toolName:'read'},ctx)?.block,undefined);
    await hooks.agent_end({messages:[{role:'assistant',stopReason:'stop',content:'# Plan'}]},ctx);
  }
}
assert.deepEqual(fs.readdirSync(ctx.cwd),[]);
assert.equal(fs.readFileSync('calls','utf8').split('\n').filter(op=>op==='turn.capture').length,4);
for (const role of ['review','approver']) {
  await commands[role]('my change',ctx);
  assert.ok((await start(sent.pop())).message.includes(`maven-${role}`));
}
for (const name of ['recall','maven-recall','memory-status']) {
  await commands[name]('history /chat-only',ctx);
  assert.deepEqual(sent,[]);
}
'''
        result = subprocess.run(['node', '--input-type=module', '-', self.workspace], input=driver,
                                cwd=self.root, env={'HOME': str(self.root), 'PATH': os.environ['PATH']},
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)

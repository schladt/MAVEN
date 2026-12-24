"""Native turn controls, with no user profile, network or provider."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tools.maven.hooks import adapters, agy_hook_runner


class PromptModes(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.logs = self.root / 'brain' / 'test' / '.system_generated' / 'logs'
        self.logs.mkdir(parents=True)
        self.transcript = self.logs / 'transcript_full.jsonl'
        self.workspace = self.root / 'spaces & apostrophe\'s'
        self.workspace.mkdir()

    def agy(self, event, text, **kwargs):
        return agy_hook_runner.process_hook_event(
            lambda op, args: self.fail(f'unexpected service operation: {op}'),
            dict(hookEventName=event, lastUserInput=text, conversationId='test', cwd=str(self.workspace),
                 transcriptPath=str(self.transcript), **kwargs),
            project_id=None, runtime_root=self.root, target_kind='workspace')

    def test_agy_denies_even_without_binding_and_does_not_touch_state(self):
        for text in ('/chat-only', 'ask\n/chat-only  ', '/plan-only ask /chat-only',
                     'ask /chat-only /plan-only', '/recall status /chat-only', '/review diff /chat-only'):
            self.assertIn('/chat-only', str(self.agy('PreInvocation', text)))
            for event in ('SessionStart', 'PostInvocation', 'PostToolUse'):
                self.assertEqual(self.agy(event, text), {})
            self.assertEqual(self.agy('PreToolUse', text)['decision'], 'deny')
            self.assertEqual(self.agy('Stop', text, terminationReason='NO_TOOL_CALL'), {'decision': 'allow'})
        for ordinary in ('do it', 'compare /chat-only to this', '`/chat-only`', 'a/plan-only', '/chat-onlyish'):
            self.assertEqual(self.agy('PreToolUse', ordinary), {})
        self.assertFalse((self.root / 'hook_state').exists())
        self.assertEqual(list(self.workspace.iterdir()), [])
        for name in ('run_command', 'write_file', 'call_mcp_tool', 'invoke_subagent'):
            result = subprocess.run([sys.executable, '-B', '-m', 'tools.maven.hooks.agy_hook_runner'],
                input=json.dumps(dict(hookEventName='PreToolUse', lastUserInput='do this /plan-only',
                                      toolCall={'name': name})), capture_output=True, text=True, check=True,
                env={'PATH': os.environ['PATH'], 'HOME': str(self.root)})
            self.assertEqual(json.loads(result.stdout)['decision'], 'deny')

    def test_agy_saves_only_current_visible_plan_once_and_preserves_existing_files(self):
        text = 'Migration; $(touch bad)\n/plan-only'
        rows = [dict(type='USER_INPUT', content='prior'), dict(type='PLANNER_RESPONSE', content='old'),
                dict(type='USER_INPUT', step_index=2, content=f'<USER_REQUEST>\n{text}\n</USER_REQUEST>\n<meta>'),
                dict(type='PLANNER_RESPONSE', content='# Migration\n1. Prepare', thinking='private')]
        self.transcript.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        self.assertIn('Markdown', str(self.agy('PreInvocation', text)))
        self.agy('Stop', text, terminationReason='USER_CANCELED')
        self.assertFalse(list(self.workspace.iterdir()))
        self.assertEqual(self.agy('Stop', 'other /plan-only', terminationReason='NO_TOOL_CALL')['decision'], 'continue')
        self.assertFalse(list(self.workspace.iterdir()))
        self.agy('Stop', text, terminationReason='NO_TOOL_CALL')
        plan, = self.workspace.iterdir()
        self.assertEqual(plan.suffix, '.md')
        self.assertEqual(plan.read_text(), '# Migration\n1. Prepare\n')
        plan.write_text('user edits')
        self.agy('Stop', text, terminationReason='NO_TOOL_CALL')
        self.assertEqual(list(self.workspace.iterdir()), [plan])
        self.assertEqual(plan.read_text(), 'user edits')

    def test_incremental_capture_never_backfills_controls_or_their_answers(self):
        sessions = self.root / 'sessions'
        sessions.mkdir()
        for parser, path in [(adapters.parse_omp_transcript, sessions / 's.jsonl'),
                             (adapters.parse_agy_transcript, self.transcript)]:
            def append(role, content):
                with path.open('a') as file:
                    file.write(json.dumps(dict(role=role, content=content)) + '\n')
            append('user', 'before')
            append('user', 'topic /plan-only')
            first = parser(path)
            self.assertEqual([e['content'] for e in first['events']], ['before'])
            append('assistant', 'private plan')
            append('user', 'MAVEN request: /chat-only question')
            append('assistant', 'private answer')
            append('user', 'after')
            append('assistant', 'normal')
            second = parser(path, byte_offset=first['next_byte_offset'])
            self.assertEqual([e['content'] for e in second['events']], ['after', 'normal'])
            self.assertEqual(second['next_byte_offset'], path.stat().st_size)

    def test_omp_blocks_tools_saves_one_plan_and_resets_per_session(self):
        runner = self.root / 'unexpected'
        runner.write_text('#!/bin/sh\ntouch unexpected-call\n')
        runner.chmod(0o700)
        (self.root / 'hook.mjs').write_text(adapters.render_omp_extension(runner, self.root, target_kind='workspace'))
        driver = r'''
import ext from './hook.mjs';
import assert from 'node:assert/strict';
import fs from 'node:fs';
const hooks = {}, commands = {}, sent = [];
ext({on: (n,f) => hooks[n] = f, registerCommand: (n,s) => commands[n] = s.handler,
     sendUserMessage: text => sent.push(text)});
const ctx = {cwd:process.argv[2], sessionManager:{getSessionId:()=> 'test'}};
const start = prompt => hooks.before_agent_start({prompt,systemPrompt:['base']},ctx);
const answer = {messages:[{role:'assistant',stopReason:'stop',content:[{type:'thinking',thinking:'no'},
  {type:'text',text:'# Plan\nCheck inputs.'}]}]};
for (const text of ['Explain\n/chat-only  ', '/chat-only', 'both /chat-only /plan-only', '/plan-only ask /chat-only']) {
  assert.match((await start(text)).systemPrompt.at(-1), /chat-only/);
  for (const toolName of ['write','bash','read','task','maven_fleet_intake','eval'])
    assert.equal(hooks.tool_call({toolName},ctx).block,true);
  assert.equal(hooks.tool_call({toolName:'write'},{sessionManager:{getSessionId:()=> 'other'}}),undefined);
  await hooks.session_before_compact({},ctx);
  await hooks.agent_end(answer,ctx);
}
assert.deepEqual(fs.readdirSync(ctx.cwd),[]);
for (const name of ['review','approver','recall','maven-recall','memory-status','discuss-pull']) {
  await commands[name]('diff /chat-only',ctx);
  assert.match((await start(sent.pop())).systemPrompt.at(-1), /chat-only/);
  await hooks.agent_end(answer,ctx);
}
await commands['plan-only']('$(touch bad)',ctx);
assert.match((await start(sent.pop())).systemPrompt.at(-1), /Markdown/);
assert.ok(hooks.tool_call({toolName:'write'},ctx).block);
await hooks.agent_end(answer,ctx);
const [plan] = fs.readdirSync(ctx.cwd);
assert.match(plan,/\.md$/);
assert.equal(fs.readFileSync(`${ctx.cwd}/${plan}`,'utf8'),'# Plan\nCheck inputs.\n');
await start('cancelled /plan-only');
await hooks.agent_end({messages:[{...answer.messages[0],stopReason:'aborted'}]},ctx);
assert.deepEqual(fs.readdirSync(ctx.cwd),[plan]);
assert.equal(fs.existsSync('unexpected-call'),false);
for (const text of ['next', '`/chat-only`', 'say /plan-only in the middle', 'path/chat-only']) {
  await start(text);
  assert.equal(hooks.tool_call({toolName:'read'},ctx),undefined);
}
assert.ok(fs.existsSync('unexpected-call'));
for (const role of ['review','approver']) {
  await commands[role]('my change',ctx);
  const res = await start(sent.pop());
  assert.ok(res.message.includes(`maven-${role}`));
}
'''
        result = subprocess.run(['node', '--input-type=module', '-', self.workspace], input=driver,
                                text=True, cwd=self.root, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)

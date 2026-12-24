"""Native turn controls, with no user profile, network or provider."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from maven_resources import resource_path
from tools.harness import _fleet_source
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
        self.agy('Stop', text, executionNum=0, terminationReason='USER_CANCELED')
        self.assertFalse(list(self.workspace.iterdir()))
        self.assertEqual(self.agy('Stop', 'other /plan-only', executionNum=0,
                                  terminationReason='NO_TOOL_CALL')['decision'], 'continue')
        self.assertFalse(list(self.workspace.iterdir()))
        self.assertEqual(self.agy('Stop', text, executionNum=0, terminationReason='NO_TOOL_CALL'), {'decision': 'allow'})
        plan, = self.workspace.iterdir()
        self.assertEqual(plan.suffix, '.md')
        self.assertEqual(plan.read_text(), '# Migration\n1. Prepare\n')
        plan.write_text('user edits')
        self.assertEqual(self.agy('Stop', text, executionNum=0, terminationReason='NO_TOOL_CALL'), {'decision': 'allow'})
        self.assertEqual(list(self.workspace.iterdir()), [plan])
        self.assertEqual(plan.read_text(), 'user edits')

    def test_agy_uses_complete_steps_and_keeps_compact_log_offsets(self):
        full = self.transcript
        self.transcript = full.with_name('transcript.jsonl')
        text = 'scope ' * 1200 + '/plan-only'
        answer = '# Migration\n' + 'Long step\n' * 1200 + 'Final step'
        rows = [
            dict(type='USER_INPUT', step_index=0, content='<USER_REQUEST>ordinary</USER_REQUEST>'),
            dict(type='PLANNER_RESPONSE', step_index=1, content='complete answer'),
            dict(type='USER_INPUT', step_index=2, content=f'<USER_REQUEST>{text}</USER_REQUEST>\n<metadata>'),
            dict(type='PLANNER_RESPONSE', step_index=3, content=answer, thinking='not visible'),
        ]
        full.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        compact = [json.dumps(dict(row, content='preview', truncated_fields=['content'])) + '\n' for row in rows]
        self.transcript.write_text(''.join(compact))
        self.assertEqual(self.agy('Stop', text, executionNum=0, terminationReason='NO_TOOL_CALL'), {'decision': 'allow'})
        plan, = self.workspace.iterdir()
        self.assertEqual(plan.read_text(), answer + '\n')
        parsed = adapters.parse_agy_transcript(self.transcript)
        self.assertEqual([e['content'] for e in parsed['events']], ['ordinary', 'complete answer'])
        self.assertEqual(parsed['next_byte_offset'], len(''.join(compact[:2]).encode()))
        with self.transcript.open('a') as stream:
            stream.write(json.dumps(dict(type='USER_INPUT', step_index=4, content='next')) + '\n')
        resumed = adapters.parse_agy_transcript(self.transcript, byte_offset=parsed['next_byte_offset'])
        self.assertEqual([e['content'] for e in resumed['events']], ['next'])
        self.assertEqual(resumed['next_byte_offset'], self.transcript.stat().st_size)

    def test_agy_missing_or_ambiguous_full_steps_never_publish_previews_or_drafts(self):
        full = self.transcript
        self.transcript = full.with_name('transcript.jsonl')
        text = 'migration /plan-only'
        user = dict(type='USER_INPUT', step_index=0, content=text)
        answer = dict(type='PLANNER_RESPONSE', step_index=2, content='# Complete')
        preview = dict(answer, content='partial', truncated_fields=['content'])
        draft = dict(type='PLANNER_RESPONSE', step_index=1, content='draft')
        self.transcript.write_text(''.join(json.dumps(row) + '\n' for row in [user, draft, preview]))
        for replacement in ([], [dict(answer, step_index=3)], [dict(answer, type='USER_INPUT')],
                            [preview], [answer, answer], [dict(answer, content='')]):
            with self.subTest(replacement=replacement):
                full.write_text(''.join(json.dumps(row) + '\n' for row in replacement))
                self.assertEqual(self.agy('Stop', text, executionNum=0, terminationReason='NO_TOOL_CALL')['decision'],
                                 'continue')
                self.assertFalse(list(self.workspace.iterdir()))
        full.unlink()
        unsafe = self.root / 'other.jsonl'
        unsafe.write_text(json.dumps(answer) + '\n')
        full.symlink_to(unsafe)
        self.assertEqual(self.agy('Stop', text, executionNum=0, terminationReason='NO_TOOL_CALL')['decision'], 'continue')
        self.assertFalse(list(self.workspace.iterdir()))

        # An unreadable user suffix must not allow a later answer into memory.
        self.transcript.write_text(json.dumps(dict(user, content='migration', truncated_fields=['content'])) + '\n'
                                   + json.dumps(answer) + '\n')
        for sibling in ('symlink', 'missing'):
            with self.subTest(sibling=sibling):
                if sibling == 'missing':
                    full.unlink()
                parsed = adapters.parse_agy_transcript(self.transcript)
                self.assertEqual(parsed['events'], [])
                self.assertEqual(parsed['next_byte_offset'], 0)
                self.assertEqual(self.agy('Stop', text, executionNum=0, terminationReason='NO_TOOL_CALL')['decision'],
                                 'continue')
                self.assertFalse(list(self.workspace.iterdir()))

    def test_agy_only_first_stop_can_request_a_notice_or_save(self):
        text = 'topic /plan-only'
        self.transcript.write_text(json.dumps(dict(type='USER_INPUT', step_index=0, content=text)) + '\n')
        def stop(**flags):
            return self.agy('Stop', text, terminationReason='NO_TOOL_CALL', **flags)['decision']
        self.assertEqual(stop(executionNum=0, continuationActive=False), 'continue')
        for continuation in ({}, {'executionNum': 1}, {'executionNum': 0, 'continuationActive': True},
                             {'executionNum': False}, {'executionNum': '0'}):
            self.assertEqual(stop(**continuation), 'allow')
        with self.transcript.open('a') as out:
            out.write(json.dumps(dict(type='PLANNER_RESPONSE', content='Sorry, the plan was not saved.')) + '\n')
        for continuation in ({}, {'executionNum': 1}, {'executionNum': 0, 'continuationActive': True}):
            self.assertEqual(stop(**continuation), 'allow')
        self.assertFalse(list(self.workspace.iterdir()))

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
            latest = path.stat().st_size
            append('user', 'MAVEN request: /chat-only question')
            tail = parser(path, byte_offset=first['next_byte_offset'])
            self.assertEqual(tail['events'], [])
            self.assertEqual(tail['next_byte_offset'], latest)
            append('assistant', 'private answer')
            append('user', 'after')
            append('assistant', 'normal')
            second = parser(path, byte_offset=tail['next_byte_offset'])
            self.assertEqual([e['content'] for e in second['events']], ['after', 'normal'])
            self.assertEqual(second['next_byte_offset'], path.stat().st_size)

    def test_shared_modes_suppress_fleet_and_preserve_omp_system_blocks(self):
        cases = [
            ('/fleet explain\n/chat-only   ', 'chat-only'),
            ('/fleet describe /plan-only', 'plan-only'),
            ('/chat-only explain /fleet', 'chat-only'),
            ('/plan-only describe /fleet', 'plan-only'),
            ('/fleet decide /chat-only /plan-only', 'chat-only'),
            ('/fleet decide /plan-only /chat-only', 'chat-only'),
            ('/fleet say `/chat-only`', None),
            ('/fleet discuss /plan-only then decide', None),
            ('/fleet inspect path/chat-only', None),
            ('/fleet ignore /plan-onlyish', None),
        ]
        for prompt, mode in cases:
            self.assertEqual(adapters.prompt_mode(prompt), mode, prompt)
        (self.root / 'continuity.mjs').write_text(adapters.render_omp_extension('/usr/bin/false', self.root,
                                                                              target_kind='nexus'))
        (self.root / 'fleet.mjs').write_text(_fleet_source(resource_path('templates/harness/maven-fleet.js'),
                                                          self.root / 'maven-fleet'))
        driver = r'''
import assert from 'node:assert/strict';
import continuity from './continuity.mjs';
import fleet from './fleet.mjs';
const hooks = {}, lead = {};
const field = () => ({optional(){}});
const api = handlers => ({on: (k,v) => handlers[k]=v, registerCommand(){}, registerTool(){},
  zod:{string:field,array:field,object:field}});
continuity(api(hooks));
fleet(api(lead));
const ctx = {agent:{kind:'main'}, sessionManager:{getSessionId:()=> 'shared'}, setTimeout(){}};
for (const [prompt,mode] of JSON.parse(process.argv[2])) {
  const intake = lead.input({source:'interactive',text:prompt},ctx);
  assert.equal(Boolean(intake?.handled), !mode, prompt);
  const policy = await hooks.before_agent_start({prompt},ctx);
  assert.equal(Boolean(hooks.tool_call({toolName:'bash'},ctx)?.block), Boolean(mode), prompt);
  if (mode) assert.match(policy.systemPrompt.at(-1),new RegExp(`^/${mode} `));
}
for (const [systemPrompt,blocks] of [['long policy',['long policy']], [['a','b'],['a','b']], [undefined,[]]]) {
  const result = await hooks.before_agent_start({prompt:'request /chat-only',systemPrompt},ctx);
  assert.deepEqual(result.systemPrompt.slice(0,-1),blocks);
  assert.match(result.systemPrompt.at(-1),/^\/chat-only /);
}
'''
        result = subprocess.run(['node', '--input-type=module', '-', json.dumps(cases)], input=driver,
                                text=True, cwd=self.root, capture_output=True,
                                env={'HOME': str(self.root), 'PATH': os.environ['PATH'], 'HC_TERMINAL_ID': 't1'})
        self.assertEqual(result.returncode, 0, result.stderr)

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

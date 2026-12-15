"""Exercise the shipped extension with a private CLI, not the owner's host or accounts."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from tools.fleet_identity import endpoint, observe


TEMPLATE = Path(__file__).resolve().parents[1] / 'maven_resources/templates/harness/maven-fleet.js'


class ExtensionTests(unittest.TestCase):
    def test_no_legacy_fallback_for_a_broken_endpoint(self):
        with tempfile.TemporaryDirectory() as home:
            pid = os.getpid()
            self.assertIsNone(observe(pid, home=home))
            path = endpoint(pid, home)
            path.parent.mkdir(mode=0o700)
            self.addCleanup(path.parent.rmdir)
            path.touch(mode=0o600)
            self.addCleanup(path.unlink)
            with self.assertRaises(ValueError):
                observe(pid, home=home)

    @unittest.skipUnless(shutil.which('node'), 'Node required for the JS hook fixture')
    def test_owner_turn_replay_and_live_session_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            launch = root / 'maven-fleet'
            launch.write_text('''#!/bin/sh
case "$1" in
  identify) echo "{\\"status\\":\\"enrolled\\",\\"root\\":\\"$PWD\\",\\"role\\":\\"${MAVEN_ROLE:-leader}\\"}";;
  recover) echo '{"status":"ok","pending":false,"items":[],"closeouts":[]}' ;;
  supervise) if test -f pending; then cat pending; else echo '{"status":"supervised","closeouts":[]}'; fi ;;
  dispatch) printf '%s\\n' "$*" >> requests; cat > payload; echo '{"status":"queued","pending":true}' ;;
  peer-check) cat > notice; echo '{"status":"conflict"}'; exit 2;;
  *) exit 2;;
esac
''')
            launch.chmod(0o700)
            (root / 'extension.mjs').write_text(TEMPLATE.read_text().replace('__MAVEN_FLEET_BIN__', json.dumps(str(launch))))
            script = root / 'host.mjs'
            script.write_text('''
import fleet from './extension.mjs';
import fs from 'node:fs';
import {randomUUID} from 'node:crypto';
import {createInterface} from 'node:readline';
import assert from 'node:assert/strict';
const hooks = {};
let tool, session = randomUUID();
const z = {string:()=>({optional:()=>{}}),enum:()=>{},object:()=>{}};
fleet({zod:z, registerTool(t){tool=t}, registerCommand(){}, on(name,fn){hooks[name]=fn}});
const ctx = {cwd:process.cwd(),mode:'tui', agent:{kind:'main'},ui:{notify(){}},
 sessionManager:{getSessionId:()=>session,getSessionFile:()=>`${process.cwd()}/${session}.jsonl`},
 setTimeout,clearTimer:clearTimeout};
const input = (text,source='interactive') => hooks.input({text,source},ctx);
const submit = r => tool.execute('call',r,null,null,ctx);
const id = text => /request ([0-9a-f-]{36})/.exec(text)[1];
await hooks.session_start({},ctx);
for(const msg of ['[agent via Herdr: a] do this', '<hc from="t5">go</hc>', '[collective] foo', '/exit'])
 assert.equal(input(msg),undefined);
assert.equal(input('do work','rpc'),undefined);
assert.equal(hooks.before_agent_start({prompt:`[MAVEN Fleet request ${randomUUID()}]`},ctx),undefined);
assert.equal(hooks.input({text:'new work',source:'interactive'},{...ctx,agent:{kind:'sub'}}),undefined);
const a = input('repair the fixture'), b = input('what happened?');
const prep = () => hooks.before_agent_start({prompt:a.text+'\\n\\n'+b.text},ctx);
assert.ok(prep()); assert.ok(prep());
assert.ok((await hooks.tool_call({toolName:'write'},ctx)).block);
assert.equal((await submit({request:id(b.text),kind:'question'})).details.status,'inline');
console.log(JSON.stringify([session,id(a.text)]));
const reader = createInterface({input:process.stdin})[Symbol.asyncIterator]();
await reader.next();
const req = {request:id(a.text),kind:'task',title:'Fixture',brief:'Scoped work'};
assert.equal((await submit(req)).details.status,'queued');
assert.equal((await submit(req)).details.status,'blocked');
assert.equal(prep(),undefined);
assert.equal(await hooks.session_stop({},ctx),undefined);
const abandoned=input('aborted request').text;
hooks.before_agent_start({prompt:abandoned},ctx);
assert.equal((await hooks.session_stop({},ctx)).decision,'block');
hooks.agent_end({messages:[{role:'assistant',stopReason:'aborted'}]},ctx);
assert.equal(await hooks.session_stop({},ctx),undefined);
assert.equal((await submit({...req,request:id(abandoned)})).details.status,'blocked');
const write = () => hooks.tool_result({toolName:'bash',input:{command:'mcp__maven_local_write "$PWD"'}},ctx);
const stop = () => hooks.session_stop({},ctx);
const target = {assignment_id:randomUUID(),session_id:randomUUID(),terminal:'t4',directory:'/private/one case',
  request_id:randomUUID(),peer:'worker-3',status:'exit_requested',next_action:'Ask the exact worker.'};
const publish = item => fs.writeFileSync('pending',JSON.stringify({status:'supervised',closeouts:[item]}));
for (const kind of ['approval','approval','inline']) {
  const turn = input('owner answer').text;
  hooks.before_agent_start({prompt:turn},ctx);
  assert.equal((await submit({request:id(turn),kind})).details.status,'inline');
  assert.equal(await hooks.tool_result({toolName:'maven_fleet_intake'},ctx),undefined);
  assert.equal(await write(),undefined);
}
hooks.tool_approval_requested({approvalId:'owner1'},ctx);
publish(target);
assert.equal(await write(),undefined);
assert.equal(await stop(),undefined);
hooks.tool_approval_resolved({approvalId:'owner1'},ctx);
const note = (await write()).additionalContext;
for (const text of [target.assignment_id,target.session_id,target.terminal,target.request_id,target.peer,
  'peer_send','ready-to-exit','/exit','verify finished','independently review']) assert.ok(note.includes(text),text);
assert.equal(await stop(),undefined);
publish({...target,status:'ready_to_exit',next_action:'Check holds.'});
assert.ok((await hooks.tool_result({toolName:'mcp__maven_local_write'},ctx)).additionalContext.includes('ready_to_exit'));
assert.equal(await stop(),undefined);
hooks.before_agent_start({prompt:'[collective] checking back'},ctx);
const reminder=await stop();
assert.equal(reminder.continue,true);
assert.ok(reminder.additionalContext.includes(target.request_id));
assert.equal(await stop(),undefined);
await hooks.session_start({},ctx);
assert.ok((await stop()).additionalContext.includes(target.request_id));
assert.equal(await stop(),undefined);
fs.unlinkSync('pending');
assert.equal(await stop(),undefined);
const tag = `[agent via Collective: request=${randomUUID()} owner=fixture] notice`;
assert.ok((await hooks.tool_call({toolName:'peer_send',input:{message:tag,to:'demo'}},ctx)).block);
session = randomUUID();
assert.equal(input('go'),undefined);
console.log('switched');
await reader.next();
process.env.MAVEN_ROLE='worker';
await hooks.session_switch({},ctx);
assert.equal(input('go'),undefined);
publish(target);
assert.equal(await stop(),undefined);
assert.equal(await write(),undefined);
hooks.session_shutdown({},ctx);
process.stdin.destroy();
''')
            proc = subprocess.Popen([shutil.which('node'), str(script)], cwd=root,
                                    env={'HOME': str(root), 'HC_TERMINAL_ID': 't17', 'PATH': os.defpath},
                                    text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            try:
                from select import select
                def line():
                    self.assertTrue(select([proc.stdout], [], [], 6)[0], 'stalled extension fixture')
                    return proc.stdout.readline().strip()
                session, request = json.loads(line())
                live = observe(proc.pid, home=root)
                self.assertEqual((live['session_id'], live['requests']), (session, [request]))
                self.assertNotEqual(observe(proc.pid, home=root), None)
                print('continue', file=proc.stdin, flush=True)
                self.assertEqual(line(), 'switched')
                with self.assertRaises(ValueError):
                    observe(proc.pid, home=root)
                print('continue', file=proc.stdin, flush=True)
                self.assertEqual(proc.wait(timeout=6), 0)
                self.assertEqual((root / 'requests').read_text().count(request), 1)
                self.assertEqual(json.loads((root / 'payload').read_text())['brief'], 'Scoped work')
                self.assertEqual(json.loads((root / 'notice').read_text())['to'], 'demo')
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.communicate()
                sock = endpoint(proc.pid, root)
                sock.unlink(missing_ok=True)
                if sock.parent.exists():
                    sock.parent.rmdir()

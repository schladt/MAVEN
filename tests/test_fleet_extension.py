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
  recover) echo '{"status":"ok","pending":false,"items":[]}' ;;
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
assert.equal(hooks.session_stop({},ctx),undefined);
const abandoned=input('aborted request').text;
hooks.before_agent_start({prompt:abandoned},ctx);
assert.equal(hooks.session_stop({},ctx).decision,'block');
hooks.agent_end({messages:[{role:'assistant',stopReason:'aborted'}]},ctx);
assert.equal(hooks.session_stop({},ctx),undefined);
assert.equal((await submit({...req,request:id(abandoned)})).details.status,'blocked');
const tag = `[agent via Collective: request=${randomUUID()} owner=fixture] notice`;
assert.ok((await hooks.tool_call({toolName:'peer_send',input:{message:tag,to:'demo'}},ctx)).block);
session = randomUUID();
assert.equal(input('go'),undefined);
console.log('switched');
await reader.next();
process.env.MAVEN_ROLE='worker';
await hooks.session_switch({},ctx);
assert.equal(input('go'),undefined);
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

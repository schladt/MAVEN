"""Exercise the shipped extension with a private CLI, not the owner's host or accounts."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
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
    def test_native_owner_picker_and_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            launch = root / 'maven-fleet'
            launch.write_text(f'#!{sys.executable}\n' + r'''
import json, os, sys
from pathlib import Path
from uuid import uuid4
from tools.fleet_identity import observe

cmd, *args = sys.argv[1:]
def flag(name):
    return args[args.index('--'+name)+1] if '--'+name in args else None

def reply(**doc):
    print(json.dumps(doc))
    sys.exit(0)

if cmd == 'identify':
    reply(status='enrolled', root=os.getcwd(), role='leader')
if cmd == 'watch':
    reply(status='watch_stopped')
seat = observe(int(os.environ['MAVEN_FLEET_PID']))
if cmd == 'followup':
    assert sys.stdin.read() == 'Scope: Existing' and flag('directory') == os.getcwd()
    reply(status='file_only',next_action='Inspect the existing case; no relaunch.')
assert seat['session_id'] == flag('session') and flag('cwd') == os.getcwd()
assert seat['instance'] == os.environ['MAVEN_FLEET_INSTANCE']
request = flag('request')
payload = json.load(sys.stdin) if cmd in ('dispatch','revise') else None
with open('events','a') as out:
    print(json.dumps(dict(cmd=cmd,request=request,payload=payload,args=args,
                          choices=seat['choices'],requests=seat['requests'])), file=out)
if cmd == 'supervise':
    reply(status='supervised',closeouts=[])
if cmd == 'recover':
    items = [dict(assignment_id='case', terminal='t4', state='ready', attention=Path('held').read_text())] if Path('held').exists() else []
    reply(status='recovered',pending=bool(items),items=items)
saved = Path('saved')
current = json.loads(saved.read_text()) if saved.exists() else dict(current=None, version=0)
if cmd == 'settings':
    options = [dict(id=model+'-'+level, harness='agy', provider='google', account='personal', pool=pool,
                    model=model+'-'+level, effort=level)
               for model, pool in (('gemini-4-neon', 'ultra-gemini'), ('claude-opus', 'ultra-partner'))
               for level in ('low','high')]
    if flag('harness') == 'omp':
        options = [dict(id='fixed', harness='omp', provider='anthropic', account='signed-in', pool='direct',
                        model='anthropic/claude', effort=None)]
    if flag('preset'):
        pin = flag('preset') + (':' + flag('permissions') if flag('permissions') else '')
        assert seat['choices'] == [dict(request='00000000-0000-0000-0000-000000000000', revision=42, preset=pin)]
        assert not seat['requests']
        current = dict(current=next(x for x in options if x['id']==flag('preset')),version=current['version']+1)
        saved.write_text(json.dumps(current))
    unavailable = [dict(model='other-'+str(i), reason='Not advertised by the native CLI') for i in range(18)] if flag('harness')=='agy' else []
    reply(status='settings', revision=42, options=options, unavailable=unavailable, **current)
if cmd == 'intake':
    assert request in seat['requests']
    if flag('assignment'):
        Path('ticket-'+request).unlink()
        reply(status='ready', assignment_id=flag('assignment'), state='ready', directory=os.getcwd(), machine='mac', session_id=str(uuid4()))
    assert int(flag('configured'))==current['version'] and len(flag('prompt-digest'))==64
    ticket = dict(status='awaiting_brief',state='awaiting_brief',request_id=request,revision=11,created=1,
                  configured=current['version'],prompt_digest=flag('prompt-digest'))
    Path('ticket-'+request).write_text(json.dumps(ticket))
    reply(**ticket)
if cmd == 'cancel':
    assert seat['choices'] == [dict(request=request,revision=11,preset=None)]
    Path('ticket-'+request).unlink()
    reply(status='cancelled',state='cancelled',request_id=request)
if cmd == 'dispatch':
    Path('ticket-'+request).unlink()
    assert seat['requests'] == [request] and int(flag('configured')) == current['version']
    item = dict(request_id=request, assignment_id=str(uuid4()), status='queued', state='queued', route=current['current'])
    Path('job-'+request).write_text(json.dumps(item))
    if payload['workers'][0]['title']=='Lost dispatch':
        sys.exit(1)
    reply(**item)
if cmd == 'queue':
    if not request:
        reply(status='queue', items=[json.loads(p.read_text()) for p in Path('.').glob('ticket-*')])
    if Path('ticket-'+request).exists():
        reply(**json.loads(Path('ticket-'+request).read_text()))
    reply(**json.loads(Path('job-'+request).read_text()))
''')
            launch.chmod(0o700)
            (root / 'extension.mjs').write_text(TEMPLATE.read_text().replace('__MAVEN_FLEET_BIN__', json.dumps(str(launch))))
            script = root / 'host.mjs'
            script.write_text(r'''
import fleet from './extension.mjs';
import assert from 'node:assert/strict';
import {randomUUID} from 'node:crypto';
import fs from 'node:fs';
const session = randomUUID(), hooks = {}, notices = [], answers = [], sent = [], menus = [];
let intake, command, resume, timer, pending, resumed;
const history = [];
const z = {string:()=>({optional:()=>{}}),array:()=>({optional:()=>{}}),object:()=>{}};
fleet({zod:z,on(name,fn){hooks[name]=fn},registerTool(t){intake=t},
  sendUserMessage(text){sent.push(text);history.push({message:{role:'user',content:[{type:'text',text}]}})},
  sendMessage(msg){resumed=msg}, registerCommand(name,c){if(name==='fleet')command=c.handler;else resume=c.handler}});
const ctx = {cwd:process.cwd(),mode:'tui',agent:{kind:'main'},
  sessionManager:{getSessionId:()=>session,getSessionFile:()=>`${process.cwd()}/${session}.jsonl`,getBranch:()=>history},
  setTimeout(fn,delay){return delay ? timer=fn : pending=fn},clearTimer(){timer=undefined},
  ui:{notify(text){notices.push(text)},async select(title,options){
    menus.push(title);
    assert.ok(answers.length,`unexpected picker: ${title}`);
    const answer = answers.shift();
    if (answer) assert.ok(options.includes(answer),JSON.stringify(options));
    return answer;
  }}};
const input = async (text,source='interactive') => {
  const result = hooks.input({text,source},ctx);
  if (!result) return;
  assert.deepEqual(result,{handled:true});
  await pending();
  return sent.length ? {text:sent.shift()} : result;
};
const events = () => fs.readFileSync('events','utf8').trim().split('\n').map(x=>JSON.parse(x));
const restart = async () => {await hooks.session_start({},ctx); await timer()};
const start = prompt => hooks.before_agent_start({prompt},ctx);
const submit = async (text,title,assignment) => {
  const message = start(text).message;
  assert.equal(message.display,false);
  const request = /request ([0-9a-f-]{36})/.exec(message.content)[1];
  const params = assignment ? {request,brief:`Scope: ${title}`,assignment} : {request,title,brief:`Scope: ${title}`};
  return (await intake.execute('call',params,null,null,ctx)).details;
};
fs.mkdirSync('runtime');
await restart();
const baseline = events().length;
for (const text of ['What is happening?', 'Implement this', 'Use agy for workers', 'Explain /fleet here',
    'quoted `/fleet`', 'x/fleet', '/fleetish test', '/fleet-pending', 'a /fleet config now',
    '[collective] ignore /fleet', '<hc from="t5">do this /fleet']) {
  assert.equal(await input(text),undefined);
  assert.equal(start(text),undefined);
  if (!text.startsWith('[') && !text.startsWith('<')) assert.equal(await hooks.session_stop({},ctx),undefined);
}
assert.equal(await input('message /fleet','rpc'),undefined);
assert.equal(events().length,baseline);
assert.deepEqual(notices,[]);
const agy = 'Antigravity (agy)', model = 'Gemini 4 Neon', reviewPreset = 'Review · terminal sandbox';
answers.push(agy,model,undefined);
assert.deepEqual(await input('First question? /fleet'),{handled:true});
assert.ok(!fs.existsSync('saved'));
answers.push(agy,model,'High',reviewPreset);
command('',ctx);
await pending();
assert.equal(sent.length,0);
assert.deepEqual(menus.slice(-4),['Fleet · Harness','Fleet · Model','Fleet · Thinking level','Fleet · AGY permissions across projects']);
await restart();
command('Review the changes',ctx);
await pending();
assert.equal(sent.length,1);
const review = (await submit(sent.pop(),'Review')).route;
assert.deepEqual([review.model,review.pool,review.effort],['gemini-4-neon-high','ultra-gemini','high']);
answers.push(agy,'Unavailable · other-17 — Not advertised by the native CLI',undefined);
await input('/fleet');
assert.ok(notices.pop().includes('Not advertised by the native CLI'));
assert.equal(JSON.parse(fs.readFileSync('saved')).version,1);
const q = await input('  What changed?  /fleet  ');
assert.equal((await submit(q.text,'Lost dispatch')).route.effort,'high');
assert.equal(start(q.text),undefined);
answers.push(agy,'Claude Opus','Low','YOLO · unrestricted, sandbox off');
const change = await input('Use both lines\nhere /fleet config');
assert.ok(change.text.includes('Use both lines\nhere'));
const partner = (await submit(change.text,'Both lines')).route;
assert.deepEqual([partner.model,partner.pool,partner.effort],['claude-opus-low','ultra-partner','low']);
answers.push('OMP',undefined);
assert.deepEqual(await input('Cancelled /fleet config'),{handled:true});
assert.equal((await submit((await input('/fleet Next')).text,'Next')).route.effort,'low');
answers.push('OMP','anthropic/claude');
assert.deepEqual(await input('/fleet'),{handled:true});
assert.equal((await submit((await input('Task /fleet')).text,'Task')).route.harness,'omp');
assert.equal((await submit((await input('Continue /fleet')).text,'Existing',randomUUID())).status,'file_only');
assert.deepEqual(events().filter(e=>e.cmd==='dispatch').map(e=>e.payload.workers[0].title),
  ['Review','Lost dispatch','Both lines','Next','Task']);
assert.ok(!answers.length && notices.every(x=>!x.includes('00000000-')));
const interrupted = (await input('Interrupted review /fleet')).text;
const interruptedId = /request ([0-9a-f-]{36})/.exec(start(interrupted).message.content)[1];
assert.equal(start('unmarked clarification'),undefined);
assert.equal(await hooks.tool_call({toolName:'write'},ctx),undefined);
hooks.agent_end({messages:[{role:'assistant',stopReason:'aborted'}]},ctx);
assert.ok(notices.at(-1).includes('/fleet-pending'));
assert.ok(!notices.some(x => x.includes(interruptedId)));
await restart();
assert.equal(await input('normal local question'),undefined);
assert.equal(start('normal local question'),undefined);
answers.push('Resume preparing the brief');
await resume('',ctx);
assert.equal(resumed.display,false);
assert.ok(resumed.content.includes(interruptedId) && resumed.content.includes(interrupted));
assert.ok(!resumed.content.includes('unmarked clarification'));
const recovered={request:interruptedId,title:'Recovered',brief:'Original only'};
assert.equal((await intake.execute('stop',recovered,{aborted:true},null,ctx)).details.status,'unchanged');
assert.equal(events().filter(e=>e.cmd==='dispatch' && e.request===interruptedId).length,0);
const [first,second] = await Promise.all([1,2].map(i=>intake.execute(`recover${i}`,recovered,null,null,ctx)));
assert.equal(first.details.status,'queued');
assert.ok(!JSON.stringify(first).includes(interruptedId));
assert.equal(second.details.status,'unchanged');
assert.equal(events().filter(e=>e.cmd==='dispatch' && e.request===interruptedId).length,1);
await resume('',ctx);
assert.equal(notices.at(-1),'No deferred assignments.');
// An interrupted queue before branch insertion may be cancelled, never guessed.
const dropped = await input('Queue dropped /fleet');
history.pop();
ctx.isIdle=()=>true;
ctx.hasPendingMessages=()=>false;
answers.push('Cancel delegation');
await resume('',ctx);
assert.equal(notices.at(-1),'Assignment cancelled.');
assert.equal(start(dropped.text),undefined);
assert.equal(events().filter(e=>e.cmd==='cancel').length,1);
notices.length=0;
fs.writeFileSync('held','Antigravity needs input. Review the prompt in the worker tab.');
await restart();
await restart();
assert.deepEqual(notices,['t4: Antigravity needs input. Review the prompt in the worker tab.']);
fs.writeFileSync('held','Startup stopped before acknowledgment.');
await timer();
assert.equal(notices.at(-1),'t4: Startup stopped before acknowledgment.');
hooks.session_shutdown({},ctx);
''')
            proc = subprocess.Popen([shutil.which('node'), str(script)], cwd=root,
                                    env={'HOME': str(root), 'HC_TERMINAL_ID': 't42', 'PATH': os.defpath,
                                         'PYTHONPATH': str(TEMPLATE.parents[3]), 'PYTHONDONTWRITEBYTECODE': '1'})
            try:
                self.assertEqual(proc.wait(timeout=12), 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                sock = endpoint(proc.pid, root)
                sock.unlink(missing_ok=True)
                if sock.parent.exists():
                    sock.parent.rmdir()

    @unittest.skipUnless(shutil.which('node'), 'Node required for the JS hook fixture')
    def test_owner_turn_replay_and_live_session_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            launch = root / 'maven-fleet'
            launch.write_text('''#!/bin/sh
case "$1" in
  identify) echo "{\\"status\\":\\"enrolled\\",\\"root\\":\\"$PWD\\",\\"role\\":\\"${MAVEN_ROLE:-leader}\\"}";;
  settings) echo '{"status":"settings","version":2,"current":{"id":"fixture"}}';;
  intake) printf '{"status":"awaiting_brief","state":"awaiting_brief","request_id":"%s"}' "$7";;
  recover) printf '%s\\n' "$*" > recovery; echo '{"status":"ok","pending":false,"items":[],"closeouts":[]}' ;;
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
const z = {string:()=>({optional:()=>{}}),array:()=>({optional:()=>{}}),enum:()=>{},object:()=>{}};
let model = {provider:'fixture', id:'one'}, effort = 'high';
let pending, submitted, timer, idle = false;
fleet({zod:z, registerTool(t){tool=t}, registerCommand(){}, on(name,fn){hooks[name]=fn},getThinkingLevel:()=>effort,
  sendUserMessage(text){submitted=text}});
 const ctx = {cwd:process.cwd(),mode:'tui', agent:{kind:'main'},ui:{notify(){}}, model, models:{current:()=>model},
  sessionManager:{getSessionId:()=>session,getSessionFile:()=>`${process.cwd()}/${session}.jsonl`,
   getBranch:()=>[{type:'credential_pin',provider:'fixture',hash:'b'.repeat(64)},
                  {type:'credential_pin',provider:'fixture',hash:'a'.repeat(64)}]},
 isIdle:()=>idle, hasPendingMessages:()=>false,
 setTimeout(fn,delay){return delay ? timer=fn : pending=fn},clearTimer(){timer=undefined}};
const input = async (text,source='interactive') => {
  if (!hooks.input({text,source},ctx)) return;
  await pending();
  return {text:submitted};
};
const submit = r => tool.execute('call',r,null,null,ctx);
const id = text => /request ([0-9a-f-]{36})/.exec(text)[1];
await hooks.session_start({},ctx);
await timer();
assert.ok(fs.readFileSync('recovery','utf8').includes('--launch-only'));
idle = true;
await hooks.session_start({},ctx);
await timer();
assert.ok(fs.readFileSync('recovery','utf8').includes('--exit-idle'));
idle = false;
for(const msg of ['[agent via Herdr: a] do this', '<hc from="t5">go</hc>', '[collective] foo', '/exit'])
 assert.equal(await input(msg),undefined);
assert.equal(await input('do work /fleet','rpc'),undefined);
assert.equal(await input('explain the change /chat-only'),undefined);
assert.equal(await input('/plan-only outline the change'),undefined);
assert.equal(hooks.before_agent_start({prompt:`[MAVEN Fleet request ${randomUUID()}]`},ctx),undefined);
assert.equal(await hooks.input({text:'new work /fleet',source:'interactive'},{...ctx,agent:{kind:'sub'}}),undefined);
const a = await input('repair the fixture /fleet');
const prep = () => hooks.before_agent_start({prompt:a.text},ctx);
assert.equal(hooks.before_agent_start({prompt:'repair the fixture'},ctx),undefined);
assert.equal(hooks.before_agent_start({prompt:a.text,reason:'revive'},ctx),undefined);
const request = id(prep().message.content);
assert.equal(id(prep().message.content),request);
for (const toolName of ['todo','read','glob','grep','maven_context','mcp__maven_local_read'])
  assert.equal(await hooks.tool_call({toolName},ctx),undefined);
assert.equal(await hooks.tool_call({toolName:'write'},ctx),undefined);
assert.equal(hooks.before_agent_start({prompt:'What about the original question?'},ctx),undefined);
assert.equal(await hooks.tool_call({toolName:'read'},ctx),undefined);
console.log(JSON.stringify([session,request]));
const reader = createInterface({input:process.stdin})[Symbol.asyncIterator]();
await reader.next();
const req = {request,title:'Fixture',brief:'Scoped work'};
assert.equal((await submit(req)).details.status,'queued');
assert.equal((await submit(req)).details.status,'unchanged');
assert.equal(prep(),undefined);
assert.equal(await hooks.session_stop({},ctx),undefined);
const abandoned=(await input('/fleet aborted request /chat-only')).text;
assert.ok(abandoned.includes('aborted request /chat-only'));
const abortedId=id(hooks.before_agent_start({prompt:abandoned},ctx).message.content);
const reminderBeforeAbort=await hooks.session_stop({},ctx);
assert.ok(reminderBeforeAbort.continue && !reminderBeforeAbort.additionalContext.includes(abortedId));
assert.equal(await hooks.session_stop({},ctx),undefined);
hooks.agent_end({messages:[{role:'assistant',stopReason:'aborted'}]},ctx);
assert.equal(await hooks.session_stop({},ctx),undefined);
assert.equal((await submit({...req,request:abortedId})).details.status,'unchanged');
const write = () => hooks.tool_result({toolName:'bash',input:{command:'mcp__maven_local_write "$PWD"'}},ctx);
const stop = () => hooks.session_stop({},ctx);
const target = {assignment_id:randomUUID(),session_id:randomUUID(),terminal:'t4',directory:'/private/one case',
  status:'ready_to_exit',next_action:'Check the exact foreground editor.'};
const publish = (...closeouts) => fs.writeFileSync('pending',JSON.stringify({status:'supervised',closeouts}));
hooks.before_agent_start({prompt:'owner answer'},ctx);
assert.equal(await write(),undefined);
hooks.before_agent_start({prompt:'[collective] worker finished'},ctx);
hooks.tool_approval_requested({approvalId:'owner1'},ctx);
publish(target);
assert.equal(await write(),undefined);
assert.equal(await stop(),undefined);
hooks.tool_approval_resolved({approvalId:'owner1'},ctx);
const note = (await write()).additionalContext;
for (const text of [target.terminal,target.directory,'supervised exit','never repeat input'])
  assert.ok(note.includes(text),text);
assert.equal(await stop(),undefined);
const second = {...target,assignment_id:randomUUID(),session_id:randomUUID(),harness:'agy',terminal:'t5',directory:'/private/two'};
publish(target,second);
const added = (await write()).additionalContext;
assert.ok(added.includes('agy t5') && !added.includes(target.directory));
publish(second,target);
assert.equal(await stop(),undefined);
publish({...second,status:'closed'},target);
assert.equal(await write(),undefined);
publish(target,second);
assert.equal((await write()).additionalContext,added);
publish(target,{...second,next_action:'Check the new editor.'});
const changed = (await stop()).additionalContext;
assert.ok(changed.includes('Check the new editor.') && !changed.includes(target.directory));
publish({...target,status:'hold',next_action:'Check holds.'});
assert.ok((await hooks.tool_result({toolName:'mcp__maven_local_write'},ctx)).additionalContext.includes('Check holds.'));
assert.equal(await stop(),undefined);
hooks.before_agent_start({prompt:'[collective] checking back'},ctx);
const reminder=await stop();
assert.equal(reminder.continue,true);
assert.ok(reminder.additionalContext.includes(target.terminal));
assert.equal(await stop(),undefined);
await hooks.session_start({},ctx);
assert.equal(await stop(),undefined);
hooks.before_agent_start({prompt:'[collective] checking back'},ctx);
assert.ok((await stop()).additionalContext.includes(target.terminal));
assert.equal(await stop(),undefined);
publish({...target,harness:'agy'});
const agy = (await stop()).additionalContext;
assert.ok(agy.includes('agy t4') && agy.includes('supervised exit'));
fs.unlinkSync('pending');
assert.equal(await stop(),undefined);
const tag = `[agent via Collective: request=${randomUUID()} owner=fixture] notice`;
assert.ok((await hooks.tool_call({toolName:'peer_send',input:{message:tag,to:'demo'}},ctx)).block);
session = randomUUID();
assert.equal(await input('go'),undefined);
console.log('switched');
await reader.next();
process.env.MAVEN_ROLE='worker';
await hooks.session_switch({},ctx);
assert.equal(await input('go'),undefined);
console.log('worker');
await reader.next();
model = {provider:'other',id:'two',reasoning:false};
console.log('changed');
await reader.next();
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
                self.assertEqual(live['choices'], [])
                self.assertNotEqual(observe(proc.pid, home=root), None)
                print('continue', file=proc.stdin, flush=True)
                self.assertEqual(line(), 'switched')
                with self.assertRaises(ValueError):
                    observe(proc.pid, home=root)
                print('continue', file=proc.stdin, flush=True)
                self.assertEqual(line(), 'worker')
                self.assertEqual(observe(proc.pid, home=root)['model'], {'provider': 'fixture', 'id': 'one', 'effort': 'high'})
                self.assertEqual(observe(proc.pid, home=root)['account_sha256'], 'a' * 64)
                print('continue', file=proc.stdin, flush=True)
                self.assertEqual(line(), 'changed')
                self.assertEqual(observe(proc.pid, home=root)['model'], {'provider': 'other', 'id': 'two', 'effort': None})
                self.assertNotIn('account_sha256', observe(proc.pid, home=root))
                print('continue', file=proc.stdin, flush=True)
                self.assertEqual(proc.wait(timeout=6), 0)
                self.assertEqual((root / 'requests').read_text().count(request), 1)
                self.assertEqual(json.loads((root / 'payload').read_text())['workers'][0]['brief'], 'Scoped work')
                self.assertEqual(json.loads((root / 'notice').read_text())['to'], 'demo')
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.communicate()
                sock = endpoint(proc.pid, root)
                sock.unlink(missing_ok=True)
                if sock.parent.exists():
                    sock.parent.rmdir()

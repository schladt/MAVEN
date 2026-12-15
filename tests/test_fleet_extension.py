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
    mode = json.loads(Path('mode').read_text()) if Path('mode').exists() else dict(mode='auto',revision=1)
    reply(status='enrolled', root=os.getcwd(), role='leader', delegation=mode)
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
if cmd == 'mode':
    selection = dict(mode=flag('set'), revision=int(flag('revision'))+1)
    Path('mode').write_text(json.dumps(selection))
    if selection['mode'] == 'off':
        sys.exit(1)  # The setting survived; refreshing must not apply it twice.
    reply(status='delegation', **selection)
if cmd == 'auto':
    enabled = Path('auto-on')
    if flag('set'):
        assert flag('revision') == '42'
        if flag('set') == 'enable':
            enabled.touch()
            sys.exit(1)  # lose the acknowledgement, not the committed policy
        enabled.unlink()
        reply(status='auto_policy',enabled=False)
    options = [dict(id='one',label='Pool A',eligible=True),
               dict(id='two',label='Pool B',eligible=False,reason='needs evidence')]
    reply(status='auto_policy',revision=42,enabled=enabled.exists(),
          options=options if Path('approved').exists() else [])
if cmd == 'dispatch':
    item = dict(request_id=request,assignment_id=str(uuid4()),title=payload['title'],
                revision=2**51+1,state='awaiting_selection',mode='manual',suggest='second',
                last='first',
                options=[dict(id='first',label='Offline omp',eligible=True,harness='omp',provider='demo',model='alpha',effort=None),
                         dict(id='second',label='Offline agy',eligible=True,reason='Task keyword match. daily 75%'),
                         dict(id='alt',label='Alternative',eligible=True,harness='omp',provider='demo',model='beta',effort='high'),
                         dict(id='third',label='Blocked',eligible=False,reason='quota unknown')])
    if item['title'] == 'Auto':
        item.update(mode='auto',state='queued')
    if item['title'] == 'Existing worker':
        item.update(mode='auto',state='ready',directory=os.getcwd(),machine='fixture',session_id=str(uuid4()))
    if item['title'].startswith('Linked'):
        item.update(original_request_id=str(uuid4()),followup=True)
        if item['title'] == 'Linked ready':
            item.update(state='ready')
    if item['title'] == 'Empty':
        item.update(options=[],suggest=None,next_action='Review offline inventory.')
else:
    items = [json.loads(path.read_text()) for path in Path().glob('job-*')]
    if cmd == 'recover' or cmd == 'queue' and not request and not flag('assignment'):
        reply(status='ok',items=items,closeouts=[],pending=bool(items))
    if flag('assignment'):
        item = next(x for x in items if x['assignment_id'] == flag('assignment'))
    else:
        item = next(x for x in items if x['request_id'] == request)
    if cmd == 'queue':
        reply(**item)
    if cmd == 'revise':
        item.update(revision=item['revision']+1,mode='auto')
    else:
        assert cmd in ('select','cancel') and int(flag('revision')) == item['revision']
        assert item['state'] == 'awaiting_selection'
        if item['title'] == 'Changed':
            item.update(stale=True,revision=item['revision']+1)
        else:
            item['state'] = 'cancelled' if cmd == 'cancel' else 'queued'
item['status'] = item['state']
Path('job-'+item['request_id']).write_text(json.dumps(item))
if (cmd,item['title']) in [('dispatch','Lost dispatch'),('select','Lost select')]:
    sys.exit(1)
reply(**item)
''')
            launch.chmod(0o700)
            (root / 'extension.mjs').write_text(TEMPLATE.read_text().replace('__MAVEN_FLEET_BIN__', json.dumps(str(launch))))
            script = root / 'host.mjs'
            script.write_text(r'''
import fleet from './extension.mjs';
import assert from 'node:assert/strict';
import {randomUUID} from 'node:crypto';
import fs from 'node:fs';
const session = randomUUID(), hooks = {}, notices = [], dialogs = [];
let intake, command, timer, visible = false;
const z = {string:()=>({optional:()=>{}}),enum:()=>{},object:()=>{}};
fleet({zod:z,on(name,fn){hooks[name]=fn},registerTool(t){assert.equal(t.name,'maven_fleet_intake');intake=t},
  registerCommand(name,c){if(name==='fleet')command=c.handler}});
const ctx = {cwd:process.cwd(),mode:'tui',agent:{kind:'main'},
  sessionManager:{getSessionId:()=>session,getSessionFile:()=>`${process.cwd()}/${session}.jsonl`},
  setTimeout(fn){return timer=fn},clearTimer(){timer=undefined},
  ui:{notify(text){notices.push(text)},confirm(title,review){return this.select(title,review)},async select(title,options){
    assert.ok(!visible, 'overlapping pickers');
    assert.ok(dialogs.length, `unexpected picker: ${title}`);
    visible=true;
    const answer = await new Promise(resolve=>dialogs.shift()({title,options,resolve}));
    visible=false;
    return answer;
  }}};
const dialog = () => new Promise(resolve=>dialogs.push(resolve));
const events = () => fs.readFileSync('events','utf8').trim().split('\n').map(x=>JSON.parse(x));
const submit = async params => (await intake.execute('call',params,null,null,ctx)).details;
const task = (title,assignment) => {
  const {text} = hooks.input({text:title,source:'interactive'},ctx);
  assert.ok(hooks.before_agent_start({prompt:text},ctx));
  const request = /request ([0-9a-f-]{36})/.exec(text)[1];
  return {request,kind:assignment?'followup':'task',title,brief:`Scope: ${title}`,assignment};
};
const run = args => command(args,ctx);
const restart = async () => {await hooks.session_start({},ctx); await timer()};
await hooks.session_start({},ctx);
const initial = task('Repair');
assert.equal((await submit({...initial,request:randomUUID()})).status,'blocked');
const first = dialog();
const asked = submit({...initial,preset:'third',approved:true});
const owner = await first;
assert.ok(owner.title.includes('Repair') && owner.options[0].includes('Suggested') && owner.options[0].includes('Offline agy'));
assert.ok(!owner.options.some(x=>x.includes('Blocked')) && notices.some(x=>x.includes('quota unknown')));
assert.ok(owner.options[0].includes('Task keyword match') && owner.options[0].includes('daily 75%'));
assert.ok(owner.options.some(x=>x.includes('Last: Offline omp') && x.includes('quota unknown')));
assert.ok(events().some(e=>e.cmd==='queue' && e.request===initial.request));
assert.equal((await submit(initial)).status,'blocked');
assert.equal(await hooks.tool_call({toolName:'write'},ctx),undefined);
assert.equal(await hooks.session_stop({},ctx),undefined);
assert.deepEqual(events()[0].payload,{title:'Repair',brief:'Scope: Repair'});
assert.ok(events()[0].args.includes('owner'));
owner.resolve(undefined);
const deferred = await asked;
assert.equal(deferred.state,'awaiting_selection');
assert.equal(deferred.options,undefined);
assert.ok(events().every(x=>!['select','cancel'].includes(x.cmd)));
for (let i=0;i<64;i++) assert.ok(hooks.input({source:'interactive',text:`Queued ${i}`},ctx));
await restart();
assert.equal((await submit(initial)).status,'blocked');
for (const verb of ['select','cancel','revise','auto','mode'])
  assert.ok((await hooks.tool_call({toolName:'bash',input:{command:`maven-fleet ${verb} --request ${initial.request}`}},ctx)).block);
await command(`pick ${initial.request}`,{...ctx,mode:'rpc'});
await run(`pick ${initial.request} --preset third`);
await command('auto',{...ctx,mode:'rpc'});
await run('auto');
assert.ok(notices.at(-1).includes('no pre-approved'));
fs.writeFileSync('approved','offline');
const declined = dialog(), enableAttempt = run('auto');
const inspect = await declined;
assert.ok(['Pool A','Pool B','needs evidence'].every(x=>inspect.options.includes(x)));
inspect.resolve(false);
await enableAttempt;
assert.ok(!events().some(x=>x.args.includes('--set')));
const confirm = dialog(), enable = run('auto');
(await confirm).resolve(true);
await enable;
assert.ok(notices.at(-1).includes('Auto is on'));
await run('auto');
fs.unlinkSync('approved');
const disableConfirm = dialog(), disable = run('auto off');
(await disableConfirm).resolve(true);
await disable;
assert.ok(notices.at(-1).includes('Auto is off'));
const changes = events().filter(e=>e.args.includes('--set'));
assert.deepEqual(changes.map(e=>e.choices),['enable','disable'].map(preset=>
  [{request:'00000000-0000-0000-0000-000000000000',revision:42,preset}]));
assert.ok(changes.every(e=>!e.request && !e.requests.length));
await run('suggest off');
const reopened = dialog(), refresh = run('');
const later = await reopened;
assert.ok(!later.options.some(x=>x.includes('Suggested')));
later.resolve(undefined);
await refresh;
const clarification = task('Clarification',deferred.assignment_id);
const updated = dialog(), revised = submit(clarification);
const change = await updated;
assert.ok(change.title.includes('Repair'));
change.resolve(change.options.find(x=>x.includes('Offline omp')));
assert.equal((await revised).state,'queued');
const revision = events().find(x=>x.cmd==='revise');
assert.deepEqual(revision.payload,{brief:'Scope: Clarification'});
assert.equal(revision.request,clarification.request);
const choice = events().find(x=>x.cmd==='select');
assert.deepEqual(choice.choices,[{request:initial.request,revision:2**51+2,preset:'first'}]);
assert.equal(choice.args[choice.args.indexOf('--preset')+1],'first');
await run('suggest');
const lost = task('Lost dispatch');
assert.equal((await submit(lost)).state,'awaiting_selection');
await restart();
const reopen = dialog(), picking = run(`pick ${lost.request}`);
const restored = await reopen;
assert.ok(restored.title.includes('Lost dispatch'));
restored.resolve(restored.options.find(x=>x.includes('Offline agy')));
await picking;
await run(`pick ${lost.request}`);
const lostSelect = task('Lost select');
const selecting = dialog(), pending = submit(lostSelect);
const selected = await selecting;
selected.resolve(selected.options[0]);
assert.equal((await pending).state,'queued');
await restart();
assert.equal(events().filter(e=>e.cmd==='dispatch' && e.request===lost.request).length,1);
assert.equal(events().filter(e=>e.cmd==='select' && e.request===lostSelect.request).length,1);
assert.ok(events().some(e=>e.cmd==='queue' && e.request===lostSelect.request));
assert.equal((await submit(task('Auto'))).state,'queued');
const worker = await submit(task('Existing worker'));
assert.deepEqual(await submit(task('Existing',worker.assignment_id)),
  {status:'file_only',next_action:'Inspect the existing case; no relaunch.'});
const linked = task('Linked');
const alias = await submit(linked);
assert.notEqual(alias.request_id,linked.request);
assert.ok(notices.at(-1).includes(alias.request_id));
assert.ok(alias.next_action.includes('not sent'));
const readyAlias = await submit(task('Linked ready'));
assert.ok(readyAlias.followup && readyAlias.next_action.includes('not sent') && notices.at(-1).includes('not sent'));
const changed = task('Changed');
const main = dialog(), detail = dialog(), stale = submit(changed);
const menu = await main;
menu.resolve(menu.options.find(x=>x.startsWith('More') && x.includes('demo')));
const models = await detail;
models.resolve(models.options.find(x=>x.includes('beta') && x.includes('high')));
assert.ok((await stale).stale);
assert.ok(notices.at(-1).includes(`/fleet pick ${changed.request}`));
assert.equal(events().at(-1).choices[0].preset,'alt');
const none = task('Empty');
const empty = dialog(), cancelling = submit(none);
const unavailable = await empty;
assert.ok(notices.includes('Review offline inventory.'));
unavailable.resolve(unavailable.options.find(x=>x.startsWith('Cancel')));
assert.equal((await cancelling).state,'cancelled');
assert.deepEqual(events().at(-1).choices,[{request:none.request,revision:2**51+1,preset:null}]);

const one = dialog(), running = submit(task('First'));
const open = await one;
const two = dialog(), waiting = submit(task('Second'));
await run(''); // a concurrent refresh cannot replace the open question
open.resolve(undefined);
await running;
const second = await two;
assert.ok(second.title.includes('Second'));
second.resolve(undefined);
const original = await waiting;
const list = dialog(), offer = dialog(), choose = run('pick');
const assignments = await list;
assignments.resolve(assignments.options.find(x=>x.includes(original.request_id)));
const current = await offer;
assert.ok(current.title.includes('Second'));
await hooks.session_switch({},ctx);
current.resolve(current.options[0]);
await choose;
await timer();
assert.ok(!events().some(x=>x.cmd==='select' && x.request===original.request_id));
const routedCount = () => events().filter(e=>e.cmd==='dispatch').length;
const question = title => ({...task(title), kind:'question'});
const count = routedCount();
await run('mode off');
assert.equal(hooks.input({source:'interactive',text:'Make a change'},ctx),undefined);
assert.equal(events().filter(e=>e.cmd==='mode').length,1);
await restart();
assert.equal(hooks.input({source:'interactive',text:'Question?'},ctx),undefined);
const modeDialog=dialog(), setting=run('mode');
const modes = await modeDialog;
assert.deepEqual(modes.options.map(s=>s.split(' ')[0]),['Off','Auto','Ask','Always']);
modes.resolve(modes.options.find(x=>x.startsWith('Ask')));
await setting;
await restart();
const q=question('Review?');
assert.equal((await submit({...q,brief:undefined})).status,'blocked');
const prompt=dialog(), deciding=submit(q);
const confirmHere=await prompt;
assert.equal((await submit(q)).status,'blocked');
assert.equal(routedCount(),count);
confirmHere.resolve(confirmHere.options.find(x=>x.includes('leader')));
assert.equal((await deciding).status,'inline');
const esc=dialog(), aborted=submit(task('Do not start'));
(await esc).resolve(undefined);
assert.equal((await aborted).status,'cancelled');
assert.equal(routedCount(),count);
const askWorker=dialog(), assigned=submit(question('Auto'));
const route=await askWorker;
route.resolve(route.options.find(x=>x.includes('worker')));
assert.equal((await assigned).state,'queued');
assert.equal(routedCount(), count+1);
const askManual=dialog(), preset=dialog(), manual=submit(task('Pick for me'));
const manualPrompt=await askManual;
manualPrompt.resolve(manualPrompt.options.find(x=>x.includes('worker')));
const picker=await preset;
assert.ok(picker.options.some(x=>x.includes('Offline omp')));
picker.resolve(undefined);
assert.equal((await manual).state,'awaiting_selection');
const beforeSwitch = question('Answer in this turn?');
await run('mode always');
const earlier=dialog(), earlierResult=submit(beforeSwitch);
const earlierPrompt=await earlier;
earlierPrompt.resolve(earlierPrompt.options[0]);
assert.equal((await earlierResult).status,'inline');
assert.equal((await submit(question('Auto'))).state,'queued');
assert.equal((await submit(task('Auto'))).state,'queued');
for (const kind of ['approval','inline','coordination','clarify'])
  assert.equal((await submit({...task('Owner reply'),kind})).status,'inline');
assert.equal((await submit(task('Existing',worker.assignment_id))).status,'file_only');
assert.equal(hooks.input({source:'interactive',text:'[collective] busy'},ctx),undefined);
await run('mode auto');
assert.equal((await submit(question('Auto'))).status,'inline');
assert.equal((await submit(task('Auto'))).state,'queued');
assert.equal(routedCount(),count+5);
await run('mode ask');
const oldDialog=dialog(), oldTurn=submit(question('Auto'));
const old=await oldDialog;
await restart();
old.resolve(old.options[1]);
assert.equal((await oldTurn).status,'cancelled');
assert.equal(routedCount(),count+5);
for (const e of events()) {
  if (['dispatch','revise'].includes(e.cmd)) assert.ok(e.requests.includes(e.request));
  if (['select','cancel'].includes(e.cmd)) {
    assert.equal(e.choices.length,1);
    assert.equal(e.choices[0].request,e.request);
    assert.ok(!e.requests.includes(e.request));
  } else if (e.cmd==='mode') {
    assert.deepEqual(e.choices,[{request:'00000000-0000-0000-0000-000000000001',
      revision:Number(e.args[e.args.indexOf('--revision')+1]),preset:e.args[e.args.indexOf('--set')+1]}]);
  } else if (!e.args.includes('--set')) assert.deepEqual(e.choices,[]);
}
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
let model = {provider:'fixture', id:'one'}, effort = 'high';
fleet({zod:z, registerTool(t){tool=t}, registerCommand(){}, on(name,fn){hooks[name]=fn},getThinkingLevel:()=>effort});
 const ctx = {cwd:process.cwd(),mode:'tui', agent:{kind:'main'},ui:{notify(){}}, model, models:{current:()=>model},
  sessionManager:{getSessionId:()=>session,getSessionFile:()=>`${process.cwd()}/${session}.jsonl`,
   getBranch:()=>[{type:'credential_pin',provider:'fixture',hash:'b'.repeat(64)},
                  {type:'credential_pin',provider:'fixture',hash:'a'.repeat(64)}]},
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
  'peer_send','ready-to-exit','/exit','verify finished','independently review','SDK after independent close review',
  'Never automate keys or pickers']) assert.ok(note.includes(text),text);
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
publish({...target,harness:'agy'});
const agy = (await stop()).additionalContext;
assert.ok(agy.includes('manual /exit') && agy.includes(target.terminal));
assert.ok(agy.includes('independent native readback') && !agy.includes('SDK'));
assert.ok(!agy.includes('peer_send') && !agy.includes('Verified peer') && !agy.includes('exit helper'));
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

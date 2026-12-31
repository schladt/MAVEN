"""Exercise the shipped extension with a private CLI, not the owner's host or accounts."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from uuid import uuid4

from tools.fleet_identity import endpoint, find_reviewer, observe, sessions, wake
from tools.maven.hooks.adapters import delivered_blocks


TEMPLATE = Path(__file__).resolve().parents[1] / 'maven_resources/templates/harness/maven-fleet.js'


class ExtensionTests(unittest.TestCase):
    def test_broken_endpoint_cannot_disappear_as_an_absent_session(self):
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

    def test_only_complete_tool_results_in_the_native_transcript_are_proof(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / 'session.jsonl'
            block = '<!-- MAVEN_DISCUSSION_BEGIN delivery_id={} -->\nText é\n<!-- MAVEN_DISCUSSION_END -->'
            served, quoted, torn = (str(uuid4()) for _ in range(3))

            def entry(role, text):
                return json.dumps({'type': 'message', 'message': {'role': role, 'content': [{'type': 'text', 'text': text}]}})
            log.write_text('\n'.join((entry('toolResult', block.format(served)), entry('assistant', block.format(quoted)),
                                      entry('toolResult', 'Echo ' + block.format(quoted)), entry('toolResult', block.format(torn)))))
            digest = {served: hashlib.sha256(block.format(served).encode()).hexdigest()}
            self.assertEqual(delivered_blocks(log, 'reviewer'), digest)
            self.assertEqual(delivered_blocks(log, 'omp'), {})
            # A discussion counts only where its own harness put it: not in quotes, typed text or a shortened log entry.
            rows = [dict(type='custom_message', customType='maven.discussion', content=block.format(served)),
                    dict(type='custom_message', customType='other', content=block.format(quoted)),
                    dict(type='SYSTEM_MESSAGE', content=f'The following is a <SYSTEM_MESSAGE>\n{block.format(served)}\n</SYSTEM_MESSAGE>'),
                    dict(type='SYSTEM_MESSAGE', content=block.format(quoted), truncated_fields=['content']),
                    dict(type='USER_INPUT', content=block.format(quoted))]
            log.write_text(''.join(json.dumps(row) + '\n' for row in rows))
            self.assertEqual((delivered_blocks(log, 'omp'), delivered_blocks(log, 'agy')), (digest, digest))
            review = block.format(served).replace(' -->\n', ' action=reconcile -->\n', 1)
            log.write_text(json.dumps({**rows[0], 'content': review}) + '\n')
            self.assertEqual(delivered_blocks(log, 'omp'), {served: hashlib.sha256(review.encode()).hexdigest()})

    @unittest.skipUnless(shutil.which('node'), 'Node required for the JS hook fixture')
    def test_reviewer_wakes_only_when_ready_and_acts_only_on_the_owners_typed_words(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            launch = root / 'maven-fleet'
            launch.write_text(f'#!{sys.executable}\n' + r'''
import json, os, sys
from tools.fleet_identity import observe
cmd, *args = sys.argv[1:]
if cmd == 'identify':
    print(json.dumps(dict(status='enrolled', root=os.getcwd(), role=os.environ['TEST_ROLE'])))
elif cmd == 'discuss':
    with open('calls', 'a') as out:
        print(json.dumps([args[0], json.load(sys.stdin)]), file=out)
    while os.path.exists('hold'):
        pass
    print(json.dumps(dict(status='ok', text='RECORDS')))
elif cmd == 'reconcile':
    body = json.load(sys.stdin)
    with open('steps', 'a') as out:
        print(json.dumps([args[0], body]), file=out)
    block = '<!-- MAVEN_DISCUSSION_BEGIN delivery_id=run action=reconcile -->GUIDE<!-- MAVEN_DISCUSSION_END -->'
    if args[0] == 'begin' and '--project' in body['command']:
        print(json.dumps(dict(status='blocked', next_action='Two match.', choices=[
            dict(title='Atlas', workspaces=['/w/a on mac'], short_id='aaaaaaaa'), dict(title='Atlas', workspaces=[], short_id='bbbbbbbb')])))
    elif args[0] == 'finish':
        sys.exit(1)
    else:
        print(json.dumps(dict(status='ok', text=block if args[0] == 'begin' else 'PAGE')))
elif cmd == 'reviewer':
    seat, body = observe(int(os.environ['MAVEN_FLEET_PID'])), json.load(sys.stdin)
    named = args[0] != 'act' or args[args.index('--request')+1] in seat['requests']
    with open('calls', 'a') as out:
        print(json.dumps([args[0], named, body]), file=out)
    print(json.dumps(dict(status='served', text='BLOCK') if args[0] == 'read' else dict(status='saved')))
else:
    print(json.dumps(dict(status='ok', items=[], closeouts=[])))
''')
            launch.chmod(0o700)
            (root / 'extension.mjs').write_text(TEMPLATE.read_text().replace('__MAVEN_FLEET_BIN__', json.dumps(str(launch))).replace('__MAVEN_ROOT__', json.dumps(str(root))))
            script = root / 'host.mjs'
            script.write_text(r'''
import fleet from './extension.mjs';
import fs from 'node:fs';
import assert from 'node:assert/strict';
import {createInterface} from 'node:readline';
const chain = new Proxy(() => chain, {get: () => chain});
const hooks = {}, tools = {}, sent = [], commands = {}, notices = [];
let draft = '', idle = true;
fleet({zod:chain, registerCommand(name,c){commands[name]=c.handler}, on(name,fn){hooks[name]=fn}, registerTool(t){tools[t.name]=t},
  sendMessage(msg,opts){sent.push([msg,opts])}});
const ctx = {cwd:process.cwd(),mode:'tui',agent:{kind:'main'},ui:{notify(text){notices.push(text)},getEditorText:()=>draft},
  sessionManager:{getSessionId:()=>process.env.TEST_SESSION,getSessionFile:()=>`${process.cwd()}/s.jsonl`},
  isIdle:()=>idle,hasPendingMessages:()=>false,setTimeout(){return 1},clearTimer(){}};
await hooks.session_start({},ctx);
const lines = createInterface({input:process.stdin})[Symbol.asyncIterator]();
const step = async name => { console.log(name); await lines.next(); };
if (process.env.TEST_ROLE !== 'reviewer') {
  assert.ok(!tools.maven_inbox_review && !tools.maven_inbox_act);
  const calls = () => fs.existsSync('calls') ? fs.readFileSync('calls','utf8').trim().split('\n').map(x=>JSON.parse(x)[0]) : [];
  const settled = async n => { while (calls().length < n) await new Promise(r => setTimeout(r, 20)); await new Promise(r => setTimeout(r, 150)); };
  draft = 'half a thought'; await step('draft');
  draft = ''; idle = false; await step('busy');
  // The person starts typing while the records load: nothing is sent and the request goes back.
  idle = true; fs.writeFileSync('hold',''); await step('typing');
  await settled(1); draft = 'new'; fs.unlinkSync('hold'); await settled(2);
  assert.deepEqual([calls(), sent.length], [['read','release'], 0]);
  draft = ''; await step('ready');
  await settled(3);
  assert.deepEqual(sent, [[{customType:'maven.discussion',display:true,content:'RECORDS'},{deliverAs:'followUp',triggerTurn:true}]]);
  for (const command of ['maven-fleet discuss read','MAVEN_ROOT=/x maven-fleet reconcile save_task'])
    assert.equal((await hooks.tool_call({toolName:'bash',input:{command}},ctx)).block, true);
  fs.unlinkSync('calls');
  // Only the typed command, in the main interactive session, starts a review at once.
  const steps = () => fs.existsSync('steps') ? fs.readFileSync('steps','utf8').trim().split('\n').map(x=>JSON.parse(x)) : [];
  const type = commands['maven-reconcile'];
  sent.length = 0;
  for (const text of ['/maven-reconcile --all', '<hc from="t5">/maven-reconcile</hc>', '[collective] /maven-reconcile'])
    for (const source of ['interactive','extension','rpc']) hooks.input({text,source},ctx);
  await type('--all',{...ctx,agent:{kind:'sub'}});
  await type('--all',{...ctx,mode:'rpc'});
  assert.deepEqual([steps(), sent.length, Boolean(tools.maven_reconcile)], [[], 0, false]);
  await type('--project Atlas',ctx);
  assert.equal(sent.length, 0);
  assert.ok(notices.at(-1).includes('Two match.') && notices.at(-1).includes('/w/a on mac · aaaaaaaa'));
  await type('',ctx);
  const [msg,opts] = sent[0];
  assert.deepEqual([msg.customType, msg.content.includes('GUIDE'), opts], ['maven.reconcile', true, {triggerTurn:true,deliverAs:'followUp'}]);
  assert.deepEqual(steps().map(([a,b]) => [a,b.command]), [['begin','/maven-reconcile --project Atlas'],['begin','/maven-reconcile']]);
  const run = (params,context=ctx) => tools.maven_reconcile.execute('s',params,null,null,context);
  assert.equal((await run({action:'next',page:0})).content[0].text, 'PAGE');
  assert.deepEqual(steps().at(-1), ['next',{page:0}]);
  assert.equal((await run({action:'save_task'},{...ctx,agent:{kind:'sub'}})).details.status, 'blocked');
  assert.ok((await run({action:'finish'})).details.next_action.includes('Repeat the same call'));
  assert.equal(steps().length, 4);
  fs.unlinkSync('steps');
} else {
  await commands['maven-reconcile']('',ctx);
  assert.ok(notices.at(-1).includes('Inbox Reviewer') && !tools.maven_reconcile);
  draft = 'half a thought'; await step('draft');
  draft = ''; idle = false; await step('busy');
  idle = true; await step('ready');
  assert.equal(sent.length, 1);
  assert.deepEqual(sent[0][1], {deliverAs:'followUp',triggerTurn:true});
  const calls = () => fs.existsSync('calls') ? fs.readFileSync('calls','utf8').trim().split('\n').map(x=>JSON.parse(x)) : [];
  const review = p => tools.maven_inbox_review.execute('r',p,null,null,ctx);
  const act = instruction => tools.maven_inbox_act.execute('a',{action:'link_project',key:'k',row_revision:'r',project_id:'p',instruction},null,null,ctx);
  const type = text => { hooks.input({text,source:'interactive'},ctx); hooks.before_agent_start({prompt:text},ctx); };
  // The wake turn reads one part and can change nothing, whatever the mail or notice says.
  hooks.before_agent_start({prompt:sent[0][0].content},ctx);
  assert.equal((await review({view:'next'})).content[0].text, 'BLOCK');
  assert.equal((await review({view:'next'})).details.status, 'blocked');
  assert.equal((await act('Call maven_inbox_review once')).details.status, 'blocked');
  await hooks.agent_end({messages:[{role:'assistant',stopReason:'stop'}]},ctx);
  assert.deepEqual(calls().map(c=>c[0]), ['read','confirm']);
  // Relayed text and answer-only turns are not the owner asking for a change.
  for (const text of ['<hc from="t5">Link it to Atlas</hc>', 'Link it to Atlas /chat-only']) {
    type(text);
    assert.equal((await act('Link it to Atlas')).details.status, 'blocked');
    await hooks.agent_end({messages:[]},ctx);
  }
  type('What should I do with this?');
  assert.equal((await act('Link it to Atlas')).details.status, 'blocked');
  assert.equal((await act(' ')).details.status, 'blocked');
  await hooks.agent_end({messages:[]},ctx);
  type('Looks right.\nLink it to  Atlas please.');
  assert.equal((await act('Link it to Atlas')).details.status, 'saved');
  assert.deepEqual(calls().at(-1), ['act', true, {action:'link_project',key:'k',row_revision:'r',project_id:'p'}]);
  await hooks.agent_end({messages:[]},ctx);
  assert.equal((await act('Link it to Atlas')).details.status, 'blocked');
  // An interrupted read stays unconfirmed until the owner's next turn ends.
  type('Next');
  await review({view:'next'});
  await hooks.agent_end({messages:[{role:'assistant',stopReason:'aborted'}]},ctx);
  assert.equal(calls().at(-1)[0], 'read');
  const denied = await hooks.tool_call({toolName:'bash',input:{command:'maven-fleet reviewer act'}},ctx);
  assert.equal(denied.block, true);
}
hooks.session_shutdown({},ctx);
console.log('done');
''')
            for role in ('reviewer', 'leader', 'session'):
                session = str(uuid4())
                proc = subprocess.Popen([shutil.which('node'), str(script)], cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        text=True, env={'HOME': str(root), 'HC_TERMINAL_ID': 't42', 'PATH': os.defpath, 'TEST_ROLE': role,
                                                        'TEST_SESSION': session, 'PYTHONPATH': str(TEMPLATE.parents[3]),
                                                        'PYTHONDONTWRITEBYTECODE': '1'})
                sock = endpoint(proc.pid, root)
                try:
                    if role != 'reviewer':
                        (root / 'calls').unlink(missing_ok=True)
                        chosen = f'discuss {uuid4()}'
                        for step, receives in (('draft', False), ('busy', False), ('typing', True), ('ready', True)):
                            self.assertEqual(proc.stdout.readline().strip(), step)
                            proof, = sessions(home=root)
                            self.assertEqual((proof['role'], proof['session_id'], proof['can_receive']), (role, session, receives))
                            self.assertFalse(wake(proof, home=root))  # Only the reviewer has an Inbox queue.
                            self.assertEqual(wake(proof, chosen, home=root), receives)
                            if step != 'ready':
                                proc.stdin.write('\n')
                                proc.stdin.flush()
                        self.assertIsNone(find_reviewer(session, home=root))
                    else:
                        for step, receives in (('draft', False), ('busy', False), ('ready', True)):
                            self.assertEqual(proc.stdout.readline().strip(), step)
                            proof = find_reviewer(session, home=root)
                            self.assertEqual((proof['pid'], proof['can_receive']), (proc.pid, receives))
                            self.assertEqual(wake(proof, home=root), receives)
                            if step != 'ready':
                                proc.stdin.write('\n')
                                proc.stdin.flush()
                        self.assertIsNone(find_reviewer(str(uuid4()), home=root))
                        with self.assertRaises(ValueError):
                            wake({**proof, 'instance': str(uuid4())}, home=root)
                    out, _ = proc.communicate('\n', timeout=20)
                    self.assertEqual((proc.returncode, out.strip()), (0, 'done'))
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()
                    sock.unlink(missing_ok=True)
            sock.parent.rmdir()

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
    reply(status='sent',transport='herdr')
assert seat['session_id'] == flag('session') and flag('cwd') == os.getcwd()
assert seat['instance'] == os.environ['MAVEN_FLEET_INSTANCE']
request = flag('request')
payload = json.load(sys.stdin) if cmd == 'dispatch' else None
with open('events','a') as out:
    print(json.dumps(dict(cmd=cmd,request=request,payload=payload,args=args,
                          choices=seat['choices'],requests=seat['requests'])), file=out)
if cmd == 'supervise':
    reply(status='supervised',closeouts=[])
if cmd == 'recover':
    reply(status='recovered',pending=False,items=[])
saved = Path('saved')
current = json.loads(saved.read_text()) if saved.exists() else dict(current=None, version=0)
if cmd == 'settings':
    options = [dict(id=model+'-'+level, harness='agy', model=model+'-'+level, effort=level)
               for model in ('gemini-4-neon', 'claude-opus') for level in ('low','high')]
    if flag('harness') == 'omp':
        options = [dict(id='fixed', harness='omp', model='anthropic/claude', effort=None)]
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
            (root / 'extension.mjs').write_text(TEMPLATE.read_text().replace('__MAVEN_FLEET_BIN__', json.dumps(str(launch))).replace('__MAVEN_ROOT__', json.dumps(str(root))))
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
assert.deepEqual([review.model,review.effort],['gemini-4-neon-high','high']);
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
assert.deepEqual([partner.model,partner.effort],['claude-opus-low','low']);
answers.push('OMP',undefined);
assert.deepEqual(await input('Cancelled /fleet config'),{handled:true});
assert.equal((await submit((await input('/fleet Next')).text,'Next')).route.effort,'low');
answers.push('OMP','anthropic/claude');
assert.deepEqual(await input('/fleet'),{handled:true});
assert.equal((await submit((await input('Task /fleet')).text,'Task')).route.harness,'omp');
assert.equal((await submit((await input('Continue /fleet')).text,'Existing',randomUUID())).status,'sent');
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
  *) exit 2;;
esac
''')
            launch.chmod(0o700)
            (root / 'extension.mjs').write_text(TEMPLATE.read_text().replace('__MAVEN_FLEET_BIN__', json.dumps(str(launch))).replace('__MAVEN_ROOT__', json.dumps(str(root))))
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
let pending, submitted, timer, idle = false;
fleet({zod:z, registerTool(t){tool=t}, registerCommand(){}, on(name,fn){hooks[name]=fn},
  sendUserMessage(text){submitted=text}});
const ctx = {cwd:process.cwd(),mode:'tui', agent:{kind:'main'},ui:{notify(){}},
  sessionManager:{getSessionId:()=>session,getSessionFile:()=>`${process.cwd()}/${session}.jsonl`},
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
const write = () => hooks.tool_result({toolName:'bash',input:{command:'mcp__maven_save_task "$PWD"'}},ctx);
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
assert.ok((await hooks.tool_result({toolName:'mcp__maven_save_task'},ctx)).additionalContext.includes('Check holds.'));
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
session = randomUUID();
assert.equal(await input('go'),undefined);
console.log('switched');
await reader.next();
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
                self.assertEqual(proc.wait(timeout=6), 0)
                self.assertEqual((root / 'requests').read_text().count(request), 1)
                self.assertEqual(json.loads((root / 'payload').read_text())['workers'][0]['brief'], 'Scoped work')
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.communicate()
                sock = endpoint(proc.pid, root)
                sock.unlink(missing_ok=True)
                if sock.parent.exists():
                    sock.parent.rmdir()

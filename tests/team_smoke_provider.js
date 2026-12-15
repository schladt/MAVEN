// Test-only deterministic provider. No HTTP transport, API credential, or external model.
import { AssistantMessageEventStream } from '@oh-my-pi/pi-ai';
import fs from 'node:fs';
import path from 'node:path';
import { createHash, randomUUID } from 'node:crypto';

export default function fixture(pi) {
  const t = process.env.HC_TERMINAL_ID;
  // Observe only a submitted input in the disposable probe, not auxiliary
  // provider requests (OMP also calls the model for composer predictions).
  pi.on('input', event => {
    if (fs.existsSync(path.join(process.env.HOME, `capture-${t}`)))
      fs.writeFileSync(path.join(process.env.HOME, `received-${t}`), event.text);
  });
  pi.on('session_start', (_ev, ctx) => {
    const marker = name => path.join(process.env.HOME, `${name}-${ctx.sessionManager.getSessionId()}-${t}`);
    if (!process.env.MAVEN_TEAM_DIRECTORY) {
      // Capability observation only. Never acquire a lease or delete a session.
      import('@oh-my-pi/pi-coding-agent').then(sdk => {
        const ready = typeof sdk.FileSessionStorage?.prototype.deleteSessionWithArtifactsIf === 'function' &&
          typeof sdk.tryAcquireSessionLease === 'function' && typeof sdk.probeSessionLeases === 'function';
        fs.writeFileSync(marker('conditional-sdk'), ready ? 'available' : 'unsupported');
      }, () => fs.writeFileSync(marker('conditional-sdk'), 'unavailable'));
    }
    ctx.setInterval(() => {
      if (!ctx.isIdle() || ctx.hasPendingMessages()) return;
      if (fs.existsSync(marker('open-modal'))) {
        fs.unlinkSync(marker('open-modal'));
        ctx.ui.select(`Fixture modal ${t}`, ['Do not choose this']).then(() => fs.writeFileSync(marker('modal-answered'), 'yes'));
        fs.writeFileSync(marker('modal-open'), 'yes');
      } else if (fs.existsSync(marker('prime'))) {
        fs.unlinkSync(marker('prime'));
        const seed = 'previous first line\nnever submit this fixture text';
        ctx.ui.setEditorText(seed);
        if (ctx.ui.getEditorText() === seed) {
          fs.writeFileSync(marker('primed'), 'yes');
          ctx.ui.notify(`Fixture editor primed ${t}.`, 'info');
        }
      } else if (fs.existsSync(marker('finish'))) {
        fs.unlinkSync(marker('finish'));
        pi.sendUserMessage('Finalize the synthetic fixture deliverable.');
      } else if (fs.existsSync(marker('confirm'))) {
        const request = fs.readFileSync(marker('confirm'), 'utf8');
        fs.unlinkSync(marker('confirm'));
        pi.sendUserMessage(`Confirm synthetic exit request ${request}.`);
      } else if (fs.existsSync(marker('exit'))) {
        ctx.shutdown();
      }
    }, 100);
  });
  pi.registerProvider('maven-fixture', {
    api: 'worker-fixture', baseUrl: 'https://invalid.invalid/', apiKey: 'not-a-credential',
    models: [{id:'worker', name:'Offline worker probe', reasoning:false, input:['text'],
      contextWindow:65536, maxTokens:1000, cost:{input:0,output:0,cacheRead:0,cacheWrite:0}}],
    streamSimple(model, context) {
      const stream = new AssistantMessageEventStream();
      const lastUser = context.messages.findLastIndex(m => m.role === 'user');
      const results = context.messages.slice(lastUser + 1).filter(m => m.role === 'toolResult');
      const prompt = JSON.stringify(context.messages[lastUser]) ?? '';
      const finishing = prompt.includes('Finalize the synthetic fixture');
      const confirming = /Confirm synthetic exit request ([0-9a-f-]{36})\./.exec(prompt);
      const dir = process.env.MAVEN_TEAM_DIRECTORY;
      const shellQuote = s => /^[a-zA-Z0-9_./-]+$/.test(s) ? s : "'" + s.replaceAll("'", "'\\''") + "'";
      let command;
      let id = `startup-${t}-${results.length}`;
      if (!dir) {
        const owner = /\[MAVEN Fleet request ([0-9a-f-]{36})\]/.exec(prompt);
        if (owner && prompt.includes('synthetic routing question') && !results.length)
          command = `maven_fleet_intake ${owner[1]} question --title 'Synthetic question' --brief 'Answer the isolated routing question.'`;
        // This marker is NOT a name receipt: the test checks the actual claim too.
        const prompts = context.messages.filter(m => m.role === 'user');
        if (JSON.stringify(prompts).includes('/callsign positional-fixture'))
          fs.writeFileSync(path.join(process.env.HOME, 'positional-model-turn'), 'model received prompt');
      } else if (confirming) {
        id = `confirm-${t}-${results.length}`;
        if (!results.length)
          command = `maven-fleet ready-to-exit --directory ${shellQuote(dir)} --request-id ${confirming[1]} --nothing-pending`;
        else {
          const m = JSON.parse(fs.readFileSync(path.join(dir, 'manifest.json')));
          fs.writeFileSync(path.join(process.env.HOME, `confirmed-${m.session_id}-${t}`), results[0].content
            .filter(block => block.type === 'text').map(block => block.text).join('\n'));
        }
      } else if (finishing) {
        const m = JSON.parse(fs.readFileSync(path.join(dir, 'manifest.json')));
        const common = {schema:1,project_id:m.project_id,assignment_id:m.assignment_id,session_id:m.session_id};
        const file = 'fixture-result.txt';
        id = `final-${t}-${results.length}`;
        if (!results.length) {
          command = `printf '%s\\n' 'synthetic success' > ${file}`;
        } else {
          const output = {path:file,sha256:createHash('sha256').update(fs.readFileSync(file)).digest('hex')};
          const submit = (verb, doc) => `printf '%s' ${shellQuote(JSON.stringify(doc))} | maven-fleet ${verb} --directory ${shellQuote(dir)}`;
          if (results.length === 1) command = submit('journal',{...common,event_id:randomUUID(),scope:m.assignment_id,
            kind:'action',actor:'worker',operation:'Create the synthetic deliverable',operation_id:results[0].toolCallId,
            status:'confirmed',outputs:[output],proposals:[]});
          if (results.length === 2) {
            const event = JSON.parse(fs.readFileSync(path.join(dir,'journal.jsonl'),'utf8').trim());
            command = submit('report',{...common,verdict:'complete',summary:'Synthetic deliverable written and read back.',
              sources:[],observations:['Read back the output hash.'],inferences:[],open_questions:[],outputs:[output],
              proposals:[],actions:[event.event_id],decisions:[],owner_workflows:[]});
          }
        }
      } else if (!results.length) {
        // Without Collective, /callsign may reach the model as a separate message.
        // Only the actual startup prompt should trigger the worker handshake.
        if (prompt.includes('mcp__maven_context '))
          command = 'mcp__maven_context ' + shellQuote(process.cwd()) + ' --view receipt';
      } else if (results.length === 1) {
        command = 'maven-fleet hello --wait-ready --directory ' + shellQuote(dir);
      } else if (results.length === 2 && !results[1].isError && results[1].content.some(block =>
        block.type === 'text' && /"status"\s*:\s*"ready"/.test(block.text))) {
        fs.writeFileSync(path.join(process.env.HOME, `released-${t}`), 'worker observed leader release');
      }
      const content = command ? [{type:'toolCall',id,name:'bash',arguments:{i:'Checking synthetic assignment',command}}]
        : [{type:'text',text:`Offline fixture ${confirming ? 'confirmation' : finishing ? 'report' : 'turn'} finished ${t}.`}];
      const message = {role:'assistant',api:model.api,provider:model.provider,model:model.id,content,
        stopReason:command ? 'toolUse':'stop', timestamp:Date.now(), usage:{input:1,output:1,totalTokens:2,
        cacheRead:0,cacheWrite:0,cost:{input:0,output:0,total:0,cacheRead:0,cacheWrite:0}}};
      stream.push({type:'start',partial:message});
      if (command) {
        stream.push({type:'toolcall_start',contentIndex:0,partial:message});
        stream.push({type:'toolcall_delta',contentIndex:0,delta:JSON.stringify(content[0].arguments),partial:message});
        stream.push({type:'toolcall_end',contentIndex:0,toolCall:content[0],partial:message});
      } else {
        stream.push({type:'text_start',contentIndex:0,partial:message});
        stream.push({type:'text_delta',contentIndex:0,delta:content[0].text,partial:message});
        stream.push({type:'text_end',contentIndex:0,content:content[0].text,partial:message});
      }
      stream.push({type:'done',reason:message.stopReason,message}); stream.end(); return stream;
    },
  });
}

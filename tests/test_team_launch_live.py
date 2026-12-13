"""Opt-in macOS smoke: MAVEN_TEST_TEAM_HC_OMP=1 python -m unittest discover -s tests -p test_team_launch_live.py

Requires installed hc, herdr-app, omp, sandbox-exec and the reviewed agent-collective 0.5.4 source package.
No installation, real provider, live project, user socket, user registry or credentials.
Only disposable OMP editors on the private core receive keys, including the confirmed resumed worker's exit.
"""
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from team_home_fixture import configure_addresses
from tools import team_launch as launch
from tools.memory.boundary import save_private
from tools.reconcile import local_write
from tools.turn_memory import LocalApplication


@unittest.skipUnless(os.environ.get('MAVEN_TEST_TEAM_HC_OMP') == '1', 'opt-in isolated real hc/omp fixture')
class LiveSmoke(unittest.TestCase):
    def test_genuine_grant_and_role_hello(self):
        hc, app, omp, sandbox = (shutil.which(x) for x in ('hc','herdr-app','omp','sandbox-exec'))
        if sys.platform != 'darwin' or not all((hc, app, omp, sandbox)):
            self.skipTest('isolated lifecycle smoke requires macOS with sandbox-exec, hc, herdr-app and omp on PATH')
        user = Path.home().resolve()
        plugin = Path(os.environ.get('MAVEN_TEST_COLLECTIVE_SOURCE',user/'.omp/plugins/node_modules/agent-collective')).resolve(strict=True)
        self.assertEqual(json.loads((plugin/'package.json').read_text())['version'],'0.5.4')
        source = Path(__file__).resolve().parent.parent
        base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='mv-',dir='/tmp'))).resolve()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(base)
        home, install, project, bindir, tmp = (base / x for x in ('user','install','project','bin','tmp'))
        profile = home/'.omp/agent'
        for path in (home,install,project,bindir,tmp,profile):
            path.mkdir(mode=0o700,parents=True,exist_ok=True)
        # Copy ONLY reviewed extension source from its package, never profile configuration or live data.
        plugin_copy = base/'plugin'
        plugin_copy.mkdir()
        for filename in ('index.ts','store.ts','tui.ts','package.json'):
            shutil.copyfile(plugin/filename, plugin_copy/filename)
        provider = base/'fixture.js'
        shutil.copyfile(source/'tests/team_smoke_provider.js',provider)
        core_client = base/'client'/'hc'
        core_client.parent.mkdir()
        shutil.copy2(hc,core_client)
        env = {'HOME':str(home),'PATH':f'{bindir}:/usr/bin:/bin', 'SHELL':'/bin/sh','TERM':'xterm-256color',
               'TMPDIR':str(tmp), 'HC_SESSION':'maven-fixture-' + uuid4().hex, 'HC_SOCKET':str(base/'hc.sock'),
               'PI_CODING_AGENT_DIR':str(profile), 'MAVEN_HOME':str(install),'OMP_PROFILE':'','PI_PROFILE':'',
               'PI_BASH_NO_LOGIN':'1','PI_NO_TITLE':'1','OMP_MCP_REQUIRE_READY':'1','OTEL_SDK_DISABLED':'true',
               'AWS_EC2_METADATA_DISABLED':'true','PYTHONDONTWRITEBYTECODE':'1'}
        for key in ('CONFIG','DATA','STATE','CACHE','RUNTIME'):
            name = 'XDG_RUNTIME_DIR' if key == 'RUNTIME' else f'XDG_{key}_HOME'
            env[name] = str(base/key.lower())
            Path(env[name]).mkdir(mode=0o700)
        # Pin the worker's local protocol client to this socket, independent of any login environment.
        (bindir/'hc').write_text('#!/bin/sh\n[ "$#" = 1 ] && [ "$1" = connect ] || exit 2\nexec ' +
            shlex.join(['/usr/bin/env','HC_SOCKET='+env['HC_SOCKET'],'HC_SESSION='+env['HC_SESSION'],str(core_client),'connect']) + '\n')
        (bindir/'hc').chmod(0o700)
        (bindir/'herdr-app').symlink_to(app)  # hello resolves this executable; never opens the desktop app.
        # OMP and all its children are denied remote IP networking, real credential directories,
        # and the owner's collective/Herdr state even if a discovery path ignores the new HOME.
        deny = [user/x for x in ('.omp','.pi','.codex','.aws','.claude','.config','.gemini','.copilot',
                    '.agent-collective','.maven','Library/Keychains','Library/Application Support','Library/Caches',
                    '.local/state/herdr-core','.local/share/herdr-core')]
        packages = Path(sysconfig.get_path('purelib')).resolve()
        policy = '(version 1)(allow default)(deny network-outbound (remote ip "*:*"))' + ''.join(
            '(deny file-read* file-write* (subpath '+json.dumps(str(p))+'))' for p in deny) + (
            '(allow file-read* (subpath '+json.dumps(str(packages))+'))')
        # The worker (or ancillary keychain provider) cannot query the real macOS keychain.
        policy += '(deny mach-lookup (global-name "com.apple.securityd"))(deny process-exec (literal "/usr/bin/security"))'
        clean = ['/usr/bin/env','-i',*(f'{k}={v}' for k,v in env.items())]
        lease_only = ('if [ "$1" = session ]; then [ "$2" = lease ] && [ "$3" = --json ] && [ "$4" = -- ] || exit 2\n'
                      'exec ' + shlex.join([*clean,sandbox,'-p',policy,omp]) + ' "$@"\nfi\n')
        script = ('#!/bin/sh\n' + lease_only + 'exec ' + shlex.join(clean) +
                  ' HC_TERMINAL_ID="$HC_TERMINAL_ID" MAVEN_ROLE="$MAVEN_ROLE" MAVEN_TEAM_DIRECTORY="$MAVEN_TEAM_DIRECTORY"' +
                  ' MAVEN_PROPOSAL_DIR="$MAVEN_PROPOSAL_DIR" ' + shlex.join([sandbox,'-p',policy,omp,'--no-extensions',
                  '--trusted-extension',str(plugin_copy/'index.ts'),'--trusted-extension',str(provider),'--model','maven-fixture/worker',
                  '--no-title','--no-pty','--no-lsp','--no-skills','--no-context-files','--no-rules','--offline','--only-mcp','maven']) + ' "$@"\n')
        (bindir/'omp').write_text(script)
        (bindir/'omp').chmod(0o700)
        # sandbox-exec forbids executing setuid /bin/ps. The worker's guarded
        # process observations must still query the real kernel, not a mock.
        # Use the same ps executable, copied without privileges and ad-hoc signed.
        process_tools = base/'process-tools'
        process_tools.mkdir(mode=0o700)
        ps = process_tools/'ps'
        shutil.copyfile('/bin/ps', ps)
        ps.chmod(0o700)
        subprocess.run(['/usr/bin/codesign','--force','--sign','-','--timestamp=none',str(ps)],
                       check=True, capture_output=True)
        def module(mod):
            python = str(Path(sys.executable).resolve())
            bootstrap = (f'import sys,os;os.defpath={str(process_tools)!r}+os.pathsep+os.defpath;'
                         f'sys.path[:0]={[str(source),str(packages)]!r};from {mod} import main;sys.exit(main())')
            return [python,'-c',bootstrap]
        for binary, mod in (('maven-team','tools.team_cli'),('maven-mcp','tools.mcp.server')):
            launcher = bindir/binary
            launcher.write_text('#!/bin/sh\nexec '+shlex.join(module(mod))+' "$@"\n')
            launcher.chmod(0o700)
        from tools.harness import _mcp_change
        launcher = install / 'venv/bin/maven-mcp'
        launcher.parent.mkdir(parents=True)
        shutil.copy2(bindir / 'maven-mcp', launcher)
        with patch.dict(os.environ, env, clear=True):
            config = profile / 'mcp.json'
            config.write_bytes(_mcp_change(install, 'omp', config, None, {}).after)
        (profile/'config.yml').write_text('startup:\n  setupWizard: false\nmcp:\n  shared: false\n  startupTimeoutMs: 0\n')
        self.enterContext(patch.dict(os.environ,env,clear=True))
        # No fallback to an existing/default endpoint even for fixture seeding/cleanup.
        self.assertTrue(all(Path(env[k]).resolve().is_relative_to(base) for k in env if k.startswith('XDG_') or
                            k in ('HC_SOCKET','HOME','MAVEN_HOME','TMPDIR','PI_CODING_AGENT_DIR')))
        self.assertFalse(Path(env['HC_SOCKET']).exists() or (home/'.agent-collective').exists())
        self.assertFalse(any(k in env for k in ('PI_SESSION_FILE','PI_SESSION_ID','HC_TERMINAL_ID','SSH_AUTH_SOCK','AWS_PROFILE')))
        def hc_run(*args, timeout=20, check=True):
            return subprocess.run([hc,*args],capture_output=True,text=True,timeout=timeout,env=env,cwd=project,check=check)
        started = json.loads(hc_run('server','start').stdout)
        self.assertTrue(Path(env['HC_SOCKET']).is_socket() and started['live']==started['finished']==0)
        self.addCleanup(lambda: hc_run('server','stop'))
        listing = json.loads(hc_run('ls','--all').stdout)
        self.assertEqual((listing['terminals'],listing.get('machines',[])),([],[]))
        machine = started['core']['id']
        def read_screen(address):
            return hc_run('read','--lines','0',address,check=False).stdout[-4000:]
        def end_owned(address, labels):
            with launch._core(machine) as rpc:
                try:
                    row=rpc('terminal.get',terminal=address)
                except launch.CoreError as exc:
                    if exc.kind == 'not_found':
                        return
                    raise
                if row['labels'] != labels or row['cwd'] != str(project):
                    self.fail('Refusing cleanup of an unrecognized terminal')
                if row['state']=='live':
                    rpc('terminal.kill',terminal=address)
            hc_run('wait',address,'--timeout','5',check=False)
            with launch._core(machine) as rpc:
                row=rpc('terminal.get',terminal=address)
                self.assertEqual((row['labels'],row['state']),(labels,'finished'))
                rpc('terminal.rm',terminal=address)
        # The positional command probe is never sent to any worker. Only this fixture's
        # empty disposable instance receives it as a startup argument, never as keys.
        probe_id = str(uuid4())
        labels = {'fixture':probe_id}
        with launch._core(machine) as rpc:
            row = rpc('terminal.run',argv=[str(bindir/'omp'),'--session-dir',str(base/'probe-sessions'),
                '--session-id',probe_id,'/callsign positional-fixture'],cwd=str(project),name='fixture-pos',labels=labels,no_notify=True)
        pos = row['address']
        hc_run('wait',pos,'--output','collective callsign: positional-fixture','--timeout','5',check=False)
        recorddir = home/'.agent-collective/default'
        grants = [json.loads(p.read_bytes()) for p in recorddir.glob('[0-9]*.json')]
        observed = [g['callsign'] for g in grants if g.get('sessionId')==probe_id]
        self.assertEqual(len(observed),1,read_screen(pos))
        self.assertTrue(observed==['positional-fixture'] or (home/'positional-model-turn').is_file(),read_screen(pos))
        print('Positional /callsign:', 'granted' if observed==['positional-fixture'] else 'model input only')
        def prime_editor(session, address):
            (home/f'prime-{session}-{address}').touch()
            hc_run('wait',address,'--output',f'Fixture editor primed {address}.','--timeout','5',check=False)
            self.assertTrue((home/f'primed-{session}-{address}').is_file(), 'Disposable multiline editor did not initialize')
        prime_editor(probe_id, pos)
        (home/f'capture-{pos}').touch()
        from tools import team_revival
        notice = f'[agent via herdr from fixture, assignment {probe_id}] consult the assignment files. do not reply.'
        with launch._core(machine) as rpc:
            observed = rpc('terminal.get', terminal=pos)
            self.assertEqual((observed['labels'], observed['address'], observed['cwd']), (labels, pos, str(project)))
            target = {'terminal':pos, 'start':launch._process_start(observed['pid'])}
            self.assertEqual(team_revival._deliver(rpc, target, observed, {'text':notice}, no_dialog=True, expires=None), 'sent')
        hc_run('wait',pos,'--output',f'Offline fixture turn finished {pos}.','--timeout','5',check=False)
        self.assertEqual((home/f'received-{pos}').read_text(), notice)
        (home/f'open-modal-{probe_id}-{pos}').touch()
        hc_run('wait',pos,'--output',f'Fixture modal {pos}','--timeout','5',check=False)
        self.assertTrue((home/f'modal-open-{probe_id}-{pos}').is_file())
        with launch._core(machine) as rpc:
            observed = rpc('terminal.get', terminal=pos)
            self.assertIn(team_revival._deliver(rpc, target, observed, {'text':notice}, no_dialog=False, expires=None),
                          ('not_idle', 'file_only'))
        self.assertFalse((home/f'modal-answered-{probe_id}-{pos}').exists())
        end_owned(pos,labels)
        project_id,assignment = str(uuid4()),str(uuid4())
        save_private(project,'.maven/project.json',dict(schema=2,root=str(project),project_id=project_id,
                     instance_id=str(uuid4()),recovery_epoch=str(uuid4())))
        configure_addresses(install, project, 'demo')
        with LocalApplication().local(project,project_id=project_id) as store:
            local_write(store,store.orient()['token'],'task',dict(title='Synthetic launch',state='open',added_on='2026-12-11'),
                        'Synthetic smoke only',record_id=assignment)
        brief=base/'brief'
        brief.write_text('Inspect the synthetic fixture only after a genuine ready status.')
        args=SimpleNamespace(cwd=str(project),project=project_id,assignment=assignment,machine=machine,nickname='box',
                             slug=None,profile='default',brief_file=brief,placement='workers')
        # Disposable machine's shared layout only; no app, window or screen-local view.
        tab = {'id':'tb1', 'name':'leader', 'root':{'id':'tb1', 'type':'row', 'children':[
            {'id':'p1', 'type':'block', 'content':{'mod':'fixture'}}]}}
        with launch._core(machine) as rpc:
            before = rpc('doc.get', name='herdr-app')
            self.assertIsNone(before['value'])
            rpc('doc.set', name='herdr-app', version=before['version'], value={
                'spaces':[{'id':'sp1', 'folder':str(project), 'name':'Practice', 'tabs':[tab]}]})
        result=launch.spawn(args)
        self.assertEqual(result['status'],'hold',result)
        terminal=result['terminal']
        self.assertIsNotNone(terminal,result)
        def verify_placement(address):
            with launch._core(machine) as rpc:
                tabs = rpc('doc.get', name='herdr-app')['value']['spaces'][0]['tabs']
            self.assertEqual(tabs[0], tab)
            self.assertEqual(len(tabs), 2)
            self.assertEqual(tabs[1]['name'], 'workers')
            self.assertEqual([p['content']['terminal'] for p in tabs[1]['root']['children']], [address])
        verify_placement(terminal)
        self.addCleanup(end_owned,terminal,{'maven_project':project_id,'maven_assignment':assignment,'maven_session':result['session_id']})
        def release_worker(address):
            deadline = time.monotonic() + 15
            while True:
                state = launch.status(SimpleNamespace(directory=result['directory']))
                if state['status'] == 'ready' or time.monotonic() >= deadline:
                    break
                time.sleep(0.15)
            self.assertEqual(state['status'], 'ready', state)
            hc_run('wait',address,'--output',f'Offline fixture turn finished {address}.','--timeout','12',check=False)
            self.assertTrue((home/f'released-{address}').is_file(), read_screen(address))
            return state
        status=release_worker(terminal)
        self.assertEqual(status['status'],'ready',(status,read_screen(terminal)))
        self.assertEqual((status['observed_name'],status['role'],status['cwd'],status['profile']),
                         ('demo-box-worker-1','worker',str(project),'default'))
        print('Actual grant, private transcript, worker MCP role and hello verified:',status['observed_name'])
        from tools import team_close
        directory = Path(result['directory'])
        session = result['session_id']
        def close(**options):
            return team_close.close(SimpleNamespace(**({'directory':str(directory),'resumable':False,'review':None,
                                                        'reason':None,'next_step':None} | options)))
        def stop_session(address):
            # Native extension shutdown at the settled boundary, not keys into a dialog.
            (home/f'exit-{session}-{address}').touch()
            hc_run('wait',address,'--output','never-emitted-exit-sentinel','--timeout','8',check=False)
            with launch._core(machine) as rpc:
                self.assertEqual(rpc('terminal.get',terminal=address)['state'],'finished')
        old_hello = json.loads((directory/'hello.json').read_bytes())
        stop_session(terminal)
        retained = close(resumable=True,reason='Paused synthetic assignment',next_step='Produce fixture deliverable')
        self.assertEqual(retained['status'],'resumable',retained)
        resumed = launch.resume(SimpleNamespace(directory=directory))
        self.assertEqual(resumed['status'],'hold',resumed)
        new_terminal = resumed['terminal']
        self.assertTrue(new_terminal and new_terminal != terminal,resumed)
        verify_placement(new_terminal)
        m = launch.load_case(directory)
        cleanup_labels = launch._labels(m)
        self.addCleanup(end_owned,new_terminal,cleanup_labels)
        ready = release_worker(new_terminal)
        self.assertEqual(ready['status'],'ready',(ready,read_screen(new_terminal)))
        self.assertEqual((ready['session_id'],ready['session_file'],ready['observed_name']),
                         (session,status['session_file'],status['observed_name']))
        m = launch.load_case(directory)
        self.assertEqual(m['prior_launch']['hello'],old_hello)
        self.assertNotEqual(json.loads((directory/'hello.json').read_bytes())['context_call_id'],old_hello['context_call_id'])
        self.assertTrue(m['prior_launch']['retired'])
        self.assertEqual(launch.observe_terminal(launch._predecessor(m)),'absent')
        # Install the same mutable metadata as a visible/located worker, after ready.
        # Only this identified disposable terminal is changed; neither a GUI nor terminal input is needed.
        pane = m['placement_receipt']
        metadata = {'herdr.space':pane['space'], 'herdr.tab':pane['tab'], 'herdr.seen':'1', 'where':'project'}
        with launch._core(machine) as rpc:
            launch._match(rpc('terminal.get',terminal=new_terminal),m)
            rpc('terminal.label',terminal=new_terminal,labels=metadata)
            cleanup_labels.update(metadata)
            self.assertEqual(rpc('terminal.get',terminal=new_terminal)['labels'],cleanup_labels)
        (home/f'finish-{session}-{new_terminal}').touch()
        hc_run('wait',new_terminal,'--output',f'Offline fixture report finished {new_terminal}.','--timeout','12',check=False)
        self.assertTrue((directory/'report.json').is_file(),read_screen(new_terminal))
        # Sole input writer: no user, peers, pending messages or dialogs in this
        # disposable core. Have the native worker attest from its own environment.
        from tools import team_exit
        import argparse
        parser = argparse.ArgumentParser()
        team_exit.register(parser.add_subparsers(dest='command', required=True))
        def supervised(*args):
            parsed = parser.parse_args(['exit', '--directory', str(directory), *args])
            return parsed.run(parsed)
        requested = supervised('--request')
        self.assertEqual(requested['status'], 'exit_requested', requested)
        confirmation = home/f'confirm-{session}-{new_terminal}'
        confirmation.write_text(requested['request_id'])
        hc_run('wait',new_terminal,'--output',f'Offline fixture confirmation finished {new_terminal}.','--timeout','12',check=False)
        readiness = (home/f'confirmed-{session}-{new_terminal}').read_text()
        self.assertIn('"status": "ready_to_exit"', readiness)
        prime_editor(session, new_terminal)
        outcome = supervised('--request-id', requested['request_id'], '--confirm-no-dialog', '--confirm-no-hold')
        self.assertIn(outcome['status'], ('incomplete','finished'), outcome)
        if outcome['status'] == 'incomplete':
            hc_run('wait',new_terminal,'--output','never-emitted-exit-sentinel','--timeout','8',check=False)
        finished = supervised('--verify')
        self.assertEqual(finished['status'], 'finished', finished)
        self.assertEqual(finished['terminal'], new_terminal)
        review = close()
        self.assertIn('evidence_file',review,review)
        evidence = json.loads(Path(review['evidence_file']).read_bytes())
        report = evidence['untrusted_evidence']['worker_testimony']['report']
        self.assertEqual((report['verdict'],(project/'fixture-result.txt').read_text()),('complete','synthetic success\n'))
        template = evidence['review_template']
        # Account for the exact fixture-provider interactions. Never rubber-stamp new tool calls.
        expected = {f'startup-{t}-{i}' for t in (terminal,new_terminal) for i in (0,1)}
        expected |= {f'final-{new_terminal}-{i}' for i in range(3)}
        expected.add(f'confirm-{new_terminal}-0')
        observed = set()
        for key,row in evidence['untrusted_evidence']['transcript'].items():
            disposition = template['entries'][key]
            disposition['disposition'] = 'nonmaterial'
            if row['role'] == 'tool':
                self.assertEqual((row['name'],row['result']['is_error']),('bash',False))
                observed.add(row['operation_id'])
                if row['operation_id'] == f'final-{new_terminal}-0':
                    disposition.update(disposition='reported',events=report['actions'])
        self.assertEqual(observed,expected)
        reviewed = base/'review.json'
        reviewed.write_text(json.dumps(template))
        reviewed.chmod(0o600)
        cleanup = close(review=str(reviewed))
        self.assertEqual(cleanup['status'],'cleanup_pending',cleanup)
        self.assertEqual(cleanup['session_file'],status['session_file'])
        self.assertTrue(Path(cleanup['session_file']).is_file())
        self.assertEqual((project/'fixture-result.txt').read_text(),'synthetic success\n')
        self.assertEqual(launch.observe_terminal(m),'finished')
        print('Native resume, worker handback, typed /exit and exact finished state verified; close review reached native deletion handoff.')

"""Opt-in macOS smoke: MAVEN_TEST_TEAM_HC_OMP=1 python -m unittest discover -s tests -p test_team_launch_live.py

Requires the project's MCP dependencies, hc, herdr-app, omp, sandbox-exec, codesign and
agent-collective 0.5.4 (MAVEN_TEST_COLLECTIVE_SOURCE may point to its reviewed package directory).
No installation, real provider, live project, user socket, user registry or credentials.
Only disposable OMP editors on the private core receive keys, including the confirmed resumed worker's exit.
"""
import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import sysconfig
import tempfile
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
        self._lifecycle(collective=True)

    def test_publication_without_collective(self):
        self._lifecycle(collective=False)

    def test_native_fleet_dialog_defers_without_a_worker(self):
        self._lifecycle(collective=False, dialog=True)

    def test_first_worker_automatic_report_and_review(self):
        self._lifecycle(collective=True, routine=True)

    def _lifecycle(self, *, collective, dialog=False, routine=False):
        hc, app, omp, sandbox = (shutil.which(x) for x in ('hc','herdr-app','omp','sandbox-exec'))
        if sys.platform != 'darwin' or not all((hc, app, omp, sandbox)):
            self.skipTest('isolated lifecycle smoke requires macOS with sandbox-exec, hc, herdr-app and omp on PATH')
        user = Path.home().resolve()
        if collective:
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
        extensions = []
        if collective:
            # Copy ONLY reviewed extension source from its package, never profile configuration or live data.
            plugin_copy = base/'plugin'
            plugin_copy.mkdir()
            for filename in ('index.ts','store.ts','tui.ts','package.json'):
                shutil.copyfile(plugin/filename, plugin_copy/filename)
            extensions.extend(['--trusted-extension',str(plugin_copy/'index.ts')])
        provider = base/'fixture.js'
        shutil.copyfile(source/'tests/team_smoke_provider.js',provider)
        fleet = base/'maven-fleet.js'
        from tools.harness import _fleet_source
        fleet.write_text(_fleet_source(source/'maven_resources/templates/harness/maven-fleet.js', bindir/'maven-fleet'))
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
        # Only the worker loads the real identity extension. Leave the positional probe unmodified.
        worker_extension = ('if [ -n "$MAVEN_TEAM_DIRECTORY" ]; then set -- --trusted-extension ' +
                            shlex.quote(str(fleet)) + ' "$@"; fi\n')
        script = ('#!/bin/sh\n' + lease_only + worker_extension + 'exec ' + shlex.join(clean) +
                  ' HC_TERMINAL_ID="$HC_TERMINAL_ID" MAVEN_ROLE="$MAVEN_ROLE" MAVEN_TEAM_DIRECTORY="$MAVEN_TEAM_DIRECTORY"' +
                  ' MAVEN_PROPOSAL_DIR="$MAVEN_PROPOSAL_DIR" ' + shlex.join([sandbox,'-p',policy,omp,'--no-extensions',
                  *extensions,'--trusted-extension',str(provider),'--model','maven-fixture/worker',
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
        for binary, mod in (('maven-fleet','tools.team_cli'),('maven-mcp','tools.mcp.server')):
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
        from tools import fleet_identity, team_exit
        # The Unix socket directory is keyed by our random disposable HOME, outside the temporary tree.
        # Claim it exclusively and clean it after the private core stops, even on interrupted worker exits.
        socket_dir = fleet_identity.endpoint(os.getpid(), home).parent
        socket_dir.mkdir(mode=0o700)
        self.addCleanup(shutil.rmtree,socket_dir)
        started = json.loads(hc_run('server','start').stdout)
        self.assertTrue(Path(env['HC_SOCKET']).is_socket() and started['live']==started['finished']==0)
        self.addCleanup(lambda: hc_run('server','stop'))
        listing = json.loads(hc_run('ls','--all').stdout)
        self.assertEqual((listing['terminals'],listing.get('machines',[])),([],[]))
        machine = started['core']['id']
        def read_screen(address):
            return hc_run('read','--lines','0',address,check=False).stdout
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
        def prime_editor(session, address):
            (home/f'prime-{session}-{address}').touch()
            hc_run('wait',address,'--output',f'Fixture editor primed {address}.','--timeout','5',check=False)
            self.assertTrue((home/f'primed-{session}-{address}').is_file(), 'Disposable multiline editor did not initialize')
        recorddir = home/'.agent-collective/default'
        if collective:
            # The positional command probe is never sent to any worker. Only this fixture's
            # empty disposable instance receives it as a startup argument, never as keys.
            probe_id = str(uuid4())
            labels = {'fixture':probe_id}
            with launch._core(machine) as rpc:
                row = rpc('terminal.run',argv=[str(bindir/'omp'),'--session-dir',str(base/'probe-sessions'),
                    '--session-id',probe_id,'/callsign positional-fixture'],cwd=str(project),name='fixture-pos',labels=labels,no_notify=True)
            pos = row['address']
            hc_run('wait',pos,'--output','collective callsign: positional-fixture','--timeout','5',check=False)
            grants = [json.loads(p.read_bytes()) for p in recorddir.glob('[0-9]*.json')]
            observed = [g['callsign'] for g in grants if g.get('sessionId')==probe_id]
            self.assertEqual(len(observed),1,read_screen(pos))
            self.assertTrue(observed==['positional-fixture'] or (home/'positional-model-turn').is_file(),read_screen(pos))
            print('Positional /callsign:', 'granted' if observed==['positional-fixture'] else 'model input only')
            prime_editor(probe_id, pos)
            (home/f'capture-{pos}').touch()
            from tools import team_revival
            notice = f'[agent via herdr from fixture, assignment {probe_id}] consult the assignment files. do not reply.'
            with launch._core(machine) as rpc:
                target, observed = team_revival._endpoint(rpc, pos, str(home), 'default', session=probe_id)
                self.assertEqual((observed['labels'], observed['address'], observed['cwd']), (labels, pos, str(project)))
                sender = {'session_id':str(uuid4()), 'omp_environment':{'HOME':str(home)}}
                self.assertIsNone(team_revival._preflight(rpc, sender, target, observed, no_dialog=True, expires=None))
                self.assertEqual(team_revival._deliver(rpc, target, {'text':notice})[0], 'sent')
            hc_run('wait',pos,'--output',f'Offline fixture turn finished {pos}.','--timeout','5',check=False)
            capture = home/f'received-{pos}'
            self.assertEqual(capture.read_text(), notice)
            # Exercise the actual Herdr paste contract after a completed turn.
            # This editor captures input only; native agy proof is tested separately.
            from tools import fleet_routes
            request = str(uuid4())
            source_seat = dict(machine_id=machine, terminal='t1', role='leader', project_id=str(uuid4()),
                               session_id=sender['session_id'], cwd=str(project))
            prompt = fleet_routes._prompt('herdr', source_seat, request, 'Inspect the synthetic result.')
            with launch._core(machine) as rpc:
                row = rpc('terminal.get', terminal=pos)
                editor = {k: row[k] for k in ('pid', 'created_ms', 'cwd')}
                self.assertEqual(fleet_routes._herdr(rpc, editor, pos, prompt), 'sent')
            hc_run('wait',pos,'--output',f'Offline fixture turn finished {pos}.','--timeout','5',check=False)
            self.assertEqual(capture.read_text(), prompt)
            (home/f'open-modal-{probe_id}-{pos}').touch()
            hc_run('wait',pos,'--output',f'Fixture modal {pos}','--timeout','5',check=False)
            self.assertTrue((home/f'modal-open-{probe_id}-{pos}').is_file())
            with launch._core(machine) as rpc:
                observed = rpc('terminal.get', terminal=pos)
                self.assertEqual(fleet_routes._herdr(rpc, editor, pos, prompt), 'blocked')
                self.assertIn(team_revival._preflight(rpc, sender, target, observed, no_dialog=False, expires=None),
                              ('not_idle', 'file_only'))
            self.assertFalse((home/f'modal-answered-{probe_id}-{pos}').exists())
            end_owned(pos,labels)
        project_id,assignment = str(uuid4()),str(uuid4())
        save_private(project,'.maven/project.json',dict(schema=2,root=str(project),project_id=project_id,
                     instance_id=str(uuid4()),recovery_epoch=str(uuid4())))
        configure_addresses(install, project, 'demo')
        if dialog:
            from contextlib import closing
            from tools import address_local, address_registry, fleet_dispatch
            from tools.project import load_project
            from tools.reconcile_records import digest
            leader, request = str(uuid4()), str(uuid4())
            address_registry.enroll_machine(install, machine, 'box')
            address_registry.stored_slug(install, project_id, 'demo')
            address_local.register_leader(install, machine, project_id, leader)
            binding = load_project(project)
            seat = dict(machine_id=machine, project_id=project_id, profile='default', cwd=str(project),
                        generation=0, session_id=leader, nickname='box', binding=digest([
                            str(project), binding['instance_id'], binding['recovery_epoch']]))
            with closing(LocalApplication()) as app, closing(fleet_dispatch._open(install)) as db:
                queue = fleet_dispatch._Fleet(db, app, seat)
                queue.submit(SimpleNamespace(request=request, origin='owner'),
                             dict(title='Synthetic review', brief='Inspect only the disposable fixture.'))
                labels = {'fixture':leader}
                with launch._core(machine) as rpc:
                    row = rpc('terminal.run', argv=[str(bindir/'omp'), '--trusted-extension', str(fleet),
                              '--session-dir',str(base/'leader-sessions'), '--session-id',leader],
                              cwd=str(project), name='fixture-leader', labels=labels, no_notify=True)
                address = row['address']
                self.addCleanup(end_owned, address, labels)
                prime_editor(leader, address)
                from tools.team_revival import editor_keys
                with launch._core(machine) as rpc:
                    rpc('terminal.keys', terminal=address, keys=editor_keys('/fleet-pending'))
                # A native modal emits blocked before its first screen paint.
                # Wait for the rendered choices, not just the status sequence.
                import time
                deadline = time.monotonic() + 6
                screen = read_screen(address)
                while 'Cancel assignment' not in screen and time.monotonic() < deadline:
                    time.sleep(0.1)
                    screen = read_screen(address)
                self.assertIn('Synthetic review', screen, screen)
                self.assertNotIn(request, screen)
                self.assertIn('Cancel assignment', screen, screen)
                with launch._core(machine) as rpc:
                    rpc('terminal.keys', terminal=address, keys=['escape'])
                hc_run('wait',address,'--timeout','4',check=False)
                pending = queue.view('queue', request=request)
                self.assertEqual(pending['status'], 'awaiting_selection')
                self.assertIsNone(pending['session_id'])
                self.assertEqual(len(json.loads(hc_run('ls','--all').stdout)['terminals']), 1)
                print('Native picker: Esc retained the original deferred request.')
                def keys(*sequence):
                    with launch._core(machine) as rpc:
                        rpc('terminal.keys', terminal=address, keys=list(sequence))
                def rendered(text):
                    deadline = time.monotonic() + 8
                    screen = read_screen(address)
                    while text not in screen and time.monotonic() < deadline:
                        time.sleep(0.1)
                        screen = read_screen(address)
                    self.assertIn(text, screen, screen)
                    return screen
                for text in ('/fleet', 'synthetic routing question /fleet config'):
                    keys(*editor_keys(text))
                    menu = rendered('1/3 · Harness')
                    self.assertIn('Antigravity (agy)', menu)
                    self.assertIn('OMP', menu)
                    keys('escape')
                    hc_run('wait', address, '--timeout', '4', check=False)
                from tools import fleet_catalog
                from tools.uninstall.common import save_private as save_capture
                agy = bindir/'agy'
                agy.write_text('#!/bin/sh\nexit 1\n')
                agy.chmod(0o700)
                capture = base/'model-list.json'
                def discover(models, remaining):
                    now = int(time.time())
                    buckets = [dict(id=f'{pool}-{window}', remaining_fraction=remaining, reset_time=now + 600)
                               for pool in ('gemini', '3p') for window in ('5h', 'weekly')]
                    save_capture(capture, dict(scope=fleet_catalog._scope(seat), cli=dict(executable=str(agy)),
                                 harness='agy', account_sha256='a'*64, observed_at=now, models=models,
                                 usage=dict(command=dict(data=dict(groups=[dict(buckets=buckets)])))))
                    fleet_catalog._refresh(install, seat, 'agy', capture)
                discover(''.join(f'gemini-synthetic-{i}\tGemini Synthetic {i}\n' for i in range(20)), 0)
                keys(*editor_keys('/fleet'))
                rendered('1/3 · Harness')
                keys('down', 'enter')
                model_menu = rendered('gemini-synthetic-0')
                self.assertIn('Quota', model_menu)
                self.assertIn('1/20', model_menu)
                self.assertNotIn(request, model_menu)
                keys('escape')
                hc_run('wait',address,'--timeout','4',check=False)
                self.assertEqual(queue._settings(), (None, 0))
                print('Native agy picker showed exhausted models without saving a selection.')
                discover('gemini-4-neon-low\tGemini 4 Neon (Low)\n'
                         'gemini-4-neon-high\tGemini 4 Neon (High)\n'
                         'claude-opus-low\tClaude Opus (Low)\n'
                         'claude-opus-high\tClaude Opus (High)\n', .8)
                keys(*editor_keys('/fleet'))
                rendered('1/3 · Harness')
                keys('down', 'enter')
                model_menu = rendered('Ultra · Gemini 4 Neon')
                partner = 'Ultra partner · Claude Opus'
                self.assertEqual(model_menu.count(partner), 1)
                self.assertEqual(model_menu.count('Ultra · Gemini 4 Neon'), 1)
                if model_menu.index(partner) > model_menu.index('Ultra · Gemini 4 Neon'):
                    keys('down')
                keys('enter')
                levels = rendered('3/3 · Thinking level')
                self.assertIn('High', levels)
                self.assertIn('Low', levels)
                if levels.index('High') > levels.index('Low'):
                    keys('down')
                keys('enter')
                rendered('Saved · Claude Opus · High')
                route, revision = queue._settings()
                self.assertEqual(revision, 1)
                self.assertEqual((route['harness'], route['model'], route['pool'], route['effort'], route['executable']),
                                 ('agy', 'claude-opus-high', 'ultra-partner', 'high', str(agy)))
                self.assertNotIn('version', route)
                self.assertNotIn('build', route)
                print('Native agy picker saved the discovered partner model and selected effort.')
                keys(*editor_keys('synthetic routing question'))
                rendered(f'Offline fixture turn finished {address}.')
                self.assertEqual([i['request_id'] for i in queue.view('queue')['items']], [request])
                print('Native settings: Esc cancelled both dialogs; unmarked question stayed local.')
                # The offline leader never emits a tool call. A marked turn
                # ending before a brief must keep its own recoverable ticket.
                keys(*editor_keys('unsubmitted fixture /fleet'))
                paused = rendered('Delegation paused before submission')
                items = queue.view('queue')['items']
                ticket, = [i for i in items if i['state'] == 'awaiting_brief']
                self.assertNotIn(ticket['request_id'], paused)
                self.assertNotIn('First use maven_fleet_intake', paused)
                self.assertEqual(len(json.loads(hc_run('ls','--all').stdout)['terminals']), 1)
                keys(*editor_keys('/fleet-pending'))
                rendered('Deferred assignments')
                keys('down', 'enter')
                rendered('Resume preparing the brief')
                keys('escape')
                print('Marked intake remained resumable after an incomplete turn; no internal ID or worker launch.')
                print('Isolated native conditional deletion API (not invoked):',
                      (home/f'conditional-sdk-{leader}-{address}').read_text())
            return
        with LocalApplication().local(project,project_id=project_id) as store:
            local_write(store,store.orient()['token'],'task',dict(title='Synthetic launch',state='open',added_on='2026-12-11'),
                        'Synthetic smoke only',record_id=assignment)
        brief=base/'brief'
        brief.write_text('Inspect the synthetic fixture only after a genuine ready status.')
        parser = argparse.ArgumentParser(prog='maven-fleet')
        commands = parser.add_subparsers(dest='command', required=True)
        launch.register(commands)
        team_exit.register(commands)
        def invoke(*argv):
            args = parser.parse_args(argv)
            return args.run(args)
        # Disposable machine's shared layout only; no app, window or screen-local view.
        tab = {'id':'tb1', 'name':'leader', 'root':{'id':'tb1', 'type':'row', 'children':[
            {'id':'p1', 'type':'block', 'content':{'mod':'fixture'}}]}}
        shared = {'id':'tb2', 'name':'workers', 'root':{'id':'tb2', 'type':'row', 'children':[
            {'id':'p2', 'type':'block', 'content':{'mod':'fixture'}}]}}
        with launch._core(machine) as rpc:
            before = rpc('doc.get', name='herdr-app')
            self.assertIsNone(before['value'])
            rpc('doc.set', name='herdr-app', version=before['version'], value={
                'spaces':[{'id':'sp1', 'folder':str(project), 'name':'Practice', 'tabs':[tab,shared]}]})
        def verify_ready(state, m):
            # No status command: spawn/resume themselves must release and wait for this worker's acknowledgement.
            address = state['terminal']
            if state['status'] != 'ready':
                self.fail((state,read_screen(address)))
            self.assertEqual((m['state'], m['terminal']), ('ready', address))
            self.assertIs(m['start_acknowledged'], True)
            self.assertEqual((state['name'],state['role'],state['cwd'],state['profile']),
                             ('demo-box-worker-1','worker',str(project),'default'))
            self.assertEqual(state['observed_name'],state['name'] if collective else None)
            with launch._core(machine) as rpc:
                row = rpc('terminal.get', terminal=address)
                tabs = rpc('doc.get', name='herdr-app')['value']['spaces'][0]['tabs']
            self.assertEqual(tabs[:2], [tab,shared])
            self.assertEqual(len(tabs), 3)
            worker = tabs[2]
            self.assertTrue(worker['name'] and worker['name'] != 'workers')
            self.assertEqual([p['content']['terminal'] for p in worker['root']['children']], [address])
            pane = m['placement_receipt']
            self.assertEqual((pane['mode'],pane['space'],pane['tab'],pane['pane']),
                             ('tab','sp1',worker['id'],worker['root']['children'][0]['id']))
            # Check a real fresh challenge, not just the Collective grant or a transcript left on disk.
            proof = fleet_identity.observe(row['pid'], home=home)
            self.assertIsNotNone(proof)
            self.assertEqual((proof['model']['provider'], proof['model']['id']), ('maven-fixture', 'worker'))
            for key in ('session_id','terminal','profile','role'):
                self.assertEqual(proof[key],state[key])
            self.assertEqual(Path(proof['session_file']).resolve(strict=True),Path(state['session_file']))
            self.assertEqual((proof['pid'],Path(proof['cwd']).resolve()), (row['pid'],project))
            self.assertEqual(m['native_identity']['instance'],proof['instance'])
            self.assertEqual((recorddir/f"{row['pid']}.json").is_file(),collective)
            released = home/f'released-{address}'
            if not released.is_file():
                hc_run('wait',address,'--output','Synthetic deliverable written and read back.' if routine else
                       f'Offline fixture turn finished {address}.','--timeout','12',check=False)
                if not released.is_file():
                    self.fail(read_screen(address))
            return proof['instance']
        if routine:
            (home/'routine').touch()
        status = invoke('spawn','--cwd',str(project),'--project',project_id,'--assignment',assignment,
                        '--machine',machine,'--nickname','box','--profile','default','--brief-file',str(brief))
        terminal = status['terminal']
        self.assertIsNotNone(terminal,status)
        session = status['session_id']
        self.addCleanup(end_owned,terminal,{'maven_project':project_id,'maven_assignment':assignment,'maven_session':session})
        directory = Path(status['directory'])
        instance = verify_ready(status,launch.load_case(directory))
        print('Private transcript, native session, worker MCP role and acknowledged start verified. Collective:',
              status['observed_name'] if collective else 'not loaded')
        from tools import team_close
        def close(**options):
            return team_close.close(SimpleNamespace(**({'directory':str(directory),'resumable':False,'review':None,
                                                        'reason':None,'next_step':None} | options)))
        def stop_session(address):
            # Native extension shutdown at the settled boundary, not keys into a dialog.
            (home/f'exit-{session}-{address}').touch()
            hc_run('wait',address,'--output','never-emitted-exit-sentinel','--timeout','8',check=False)
            with launch._core(machine) as rpc:
                self.assertEqual(rpc('terminal.get',terminal=address)['state'],'finished')
        if routine:
            new_terminal = terminal
            m = launch.load_case(directory)
            hc_run('wait',terminal,'--timeout','12',check=False)
        else:
            old_hello = json.loads((directory/'hello.json').read_bytes())
            stop_session(terminal)
            retained = close(resumable=True,reason='Paused synthetic assignment',next_step='Produce fixture deliverable')
            self.assertEqual(retained['status'],'resumable',retained)
            resumed = invoke('resume','--directory',str(directory))
            new_terminal = resumed['terminal']
            self.assertTrue(new_terminal and new_terminal != terminal,resumed)
            m = launch.load_case(directory)
            cleanup_labels = launch._labels(m)
            self.addCleanup(end_owned,new_terminal,cleanup_labels)
            self.assertNotEqual(verify_ready(resumed,m),instance)
            self.assertEqual((resumed['session_id'],resumed['session_file'],resumed['observed_name']),
                             (session,status['session_file'],status['observed_name']))
            self.assertEqual(m['placement_receipt']['tab'],m['prior_launch']['placement_receipt']['tab'])
            self.assertEqual(m['prior_launch']['hello'],old_hello)
            self.assertNotEqual(json.loads((directory/'hello.json').read_bytes())['context_call_id'],old_hello['context_call_id'])
            self.assertTrue(m['prior_launch']['retired'])
            self.assertEqual(launch.observe_terminal(launch._predecessor(m)),'absent')
            # Only the disposable worker receives visible-layout metadata.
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
        def supervised(*args):
            return invoke('exit', '--directory', str(directory), *args)
        requested = supervised('--request')
        self.assertEqual(requested['status'], 'exit_requested', requested)
        confirmation = home/f'confirm-{session}-{new_terminal}'
        confirmation.write_text(requested['request_id'])
        hc_run('wait',new_terminal,'--output','ready_to_exit' if routine else
               f'Offline fixture confirmation finished {new_terminal}.','--timeout','12',check=False)
        if routine:
            hc_run('wait',new_terminal,'--timeout','12',check=False)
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
        if routine:
            if review['status'] != 'cleanup_pending':
                evidence = json.loads(Path(review['evidence_file']).read_bytes()) if 'evidence_file' in review else {}
                self.fail((review, [(k, v['role'], v.get('name'), str(v.get('text', ''))[:160])
                                    for k, v in evidence.get('untrusted_evidence', {}).get('transcript', {}).items()]))
            self.assertEqual(review['session_file'], status['session_file'])
            self.assertEqual((project/'fixture-result.txt').read_text(), 'synthetic success\n')
            self.assertTrue(Path(status['session_file']).is_file())
            print('First native handback reached reviewed cleanup with no manual journal or review.')
            return
        self.assertIn('evidence_file',review,review)
        evidence = json.loads(Path(review['evidence_file']).read_bytes())
        report = evidence['untrusted_evidence']['worker_testimony']['report']
        self.assertEqual((report['verdict'],(project/'fixture-result.txt').read_text()),('complete','synthetic success\n'))
        template = evidence['review_template']
        # Account for the exact fixture-provider interactions. Never rubber-stamp new tool calls.
        expected = {f'startup-{t}-{i}' for t in (terminal,new_terminal) for i in (0,1)}
        expected |= {f'final-{new_terminal}-{i}' for i in range(2)}
        expected.add(f'confirm-{new_terminal}-0')
        observed = set()
        for key,row in evidence['untrusted_evidence']['transcript'].items():
            disposition = template['entries'][key]
            disposition['disposition'] = 'nonmaterial'
            if row['role'] == 'tool':
                tool = 'write' if row['operation_id'] == f'final-{new_terminal}-0' else 'bash'
                self.assertEqual((row['name'],row['result']['is_error']),(tool,False))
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

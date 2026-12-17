"""Synthetic native callbacks and a private local proof socket. No provider, CLI or Herdr launch."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from tools import fleet_agy as agy, fleet_agy_runtime as wire, team_case as case, team_launch as launch, team_revival
from tools.fleet_agy_runtime_worker import Worker, run


def uid():
    return str(uuid4())


class NativeAgyTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(root), HC_SESSION='fixture', HC_SOCKET=str(root/'hc.sock'),
                                     XDG_RUNTIME_DIR=str(root/'runtime')))
        self.cwd, self.home = root/'synthetic project', root/"Fleet's install"
        binary = root/'bin/agy'
        for p in [binary, self.home/'venv/bin/python']:
            p.parent.mkdir(parents=True)
            p.write_bytes(b'synthetic, never executed')
            p.chmod(0o700)
        self.profile = root
        self.profile.chmod(0o755)  # A normal HOME need not be a private Fleet directory.
        self.config = self.profile/'.gemini/config'
        self.config.mkdir(mode=0o700, parents=True)
        self.cli = self.profile/'.gemini/antigravity-cli'
        self.cli.mkdir(mode=0o700)
        for name, value in agy.configuration(self.home).items():
            case.private_create(self.config, name, value)
        self.path = str(binary.parent)
        self.route = dict(harness='agy', executable=str(binary), profile='test', model='test-model', effort='high',
                          provider='google', account='synthetic', pool='ultra-gemini', id='fixture', proof='a'*64)
        self.m = m = dict(home=str(self.home), cwd=str(self.cwd), profile='test', machine='fake', route=self.route,
                          assignment_id=uid(), session_id=uid(), project_id=uid(), launch_id=uid(), name='tester', state='prepared')
        self.directory = case.assignment_path(self.cwd, m['assignment_id'], m['session_id'])
        self.directory.mkdir(mode=0o700, parents=True)
        agy.prepare(self.directory, m, self.path)
        self.root = uid()
        self.file = agy._transcript(m, self.root)
        self.file.parent.mkdir(mode=0o700, parents=True)
        self.file.write_text('synthetic native transcript\n')
        self.file.chmod(0o600)
        m.update(terminal='t2', terminal_created_at=1234, state='launched')
        self.row = dict(state='live', address='t2', created_ms=1234, name='tester', cwd=m['cwd'], argv=m['launch_argv'],
                        labels=launch._labels(m), pid=os.getpid(), foreground={'pid': os.getpid(), 'cwd': m['cwd']})
        self.identity = {'pid': os.getpid(), 'start': 'fixture', 'instance': uid()}
        proof = dict(identity=self.identity, native=dict(pid=12345, start='child', executable=str(binary)),
                     launch_id=m['launch_id'], terminal_created_at=m['terminal_created_at'],
                     terminal='t2', session_id=m['session_id'], token_sha256=hashlib.sha256(m['agy_token'].encode()).hexdigest())
        self.child = SimpleNamespace(pid=12345, poll=lambda: None, returncode=0)
        self.enterContext(patch('tools.fleet_catalog.agy_status_model', return_value='test-model'))
        self.worker = Worker(self.directory, m, self.child, proof)
        case.private_create(self.directory, agy._record_name(m), proof)
        self.env = dict(agy.environment(self.directory, m, self.path), HC_TERMINAL_ID='t2')
        self.payload = dict(cwd=m['cwd'], conversation_id=self.root, session_id=self.root, transcript_path=str(self.file),
                            product='antigravity', workspace={'current_dir': m['cwd'], 'project_dir': m['cwd']},
                            model={'id': 'test-model', 'display_name': 'Test model', 'effort': 'high'}, agent_state='working',
                            email='SYNTHETIC@example.invalid', plan_tier='Ultra', cycle_mode='auto', sandbox={'enabled': True})
        self.context = dict(cwd=m['cwd'], receipt=dict(status='consulted', team_role='worker',
                            project_id=m['project_id'], root_sha256=hashlib.sha256(m['cwd'].encode()).hexdigest()))
        self.account = self.enterContext(patch.object(agy, '_verify_account'))
        self.enterContext(patch.object(launch, '_process_start', return_value='fixture'))
        self.parent = self.enterContext(patch.object(wire, 'parent', return_value=self.child.pid))
        self.native_process = wire.native_process
        self.native = self.enterContext(patch.object(wire, 'native_process', return_value='child'))

    def callback(self, op, payload=None, **overrides):
        event = dict(role='worker', directory=str(self.directory), home=str(self.profile), installation=str(self.home),
                     terminal='t2', payload=payload)
        self.worker.authorize(op, 12346)
        return self.worker.callback(op, 12346, event | overrides)

    def start(self):
        self.callback('status', self.payload)
        self.callback('mcp')
        self.callback('context', self.context)

    def test_cli_display_path_and_delayed_plan_bind_only_the_private_transcript(self):
        displayed = self.profile/'.gemini/antigravity/brain'/self.file.relative_to(self.cli/'brain')
        self.payload['transcript_path'] = str(displayed)
        self.callback('mcp')
        self.callback('context', self.context)
        pending = self.payload.copy()
        del pending['plan_tier']
        self.callback('status', pending)
        self.account.assert_not_called()
        with self.assertRaises(ValueError):
            agy.worker_context(self.file, self.m)
        self.callback('status', self.payload)
        self.assertEqual(self.worker.observe()['session_file'], str(self.file))
        agy.worker_context(self.file, self.m)  # Receipt received before status can now bind.
        displayed.parent.mkdir(parents=True)
        displayed.touch(mode=0o600)
        with self.assertRaises(ValueError):
            self.callback('status', self.payload)

    def test_status_id_must_match_independent_readback_not_display_or_cli_selector(self):
        self.worker.status_model = 'Synthetic Worker (High)'
        with self.assertRaises(ValueError):
            self.callback('status', self.payload)
        self.payload['model']['id'] = self.worker.status_model
        self.start()
        self.assertEqual(self.worker.observe()['conversation_id'], self.root)

    def test_durable_interactive_only_worker_profile_and_explicit_settings(self):
        intent = case.private_read(self.directory, 'manifest.json')
        argv = intent['launch_argv']
        self.assertEqual(intent['state'], 'launching')
        self.assertEqual(argv[argv.index('--model') + 1], 'test-model')
        self.assertEqual(argv[argv.index('--effort') + 1], 'high')
        self.assertEqual(argv[-2], '--prompt-interactive')
        self.assertTrue(all(flag not in argv for flag in ('--conversation', '--continue', '--print', '--dangerously-skip-permissions')))
        self.assertNotIn(intent['agy_token'], repr(argv))
        settings = json.loads(argv[argv.index('--settings') + 1])
        self.assertEqual(settings['trustedWorkspaces'], [str(self.cwd)])
        self.assertEqual(argv[argv.index('--mode') + 1], 'auto')
        self.assertEqual(settings['toolPermission'], 'proceed-in-sandbox')
        self.assertIs(settings['enableTerminalSandbox'], True)
        self.assertFalse(settings['useG1Credits'])
        self.assertEqual(settings['permissions'], {'allow': ['mcp(maven/maven_context)']})
        self.assertEqual(self.env['MAVEN_ROLE'], 'worker')
        self.assertEqual(self.env['HOME'], str(self.profile))
        self.assertEqual(self.env['MAVEN_AGY_TOKEN'], intent['agy_token'])
        with patch.dict(os.environ, GEMINI_API_KEY='synthetic', MAVEN_ROLE='leader'):
            env = agy.native_environment(self.m)
            self.assertNotIn('GEMINI_API_KEY', env)
            self.assertEqual(env['MAVEN_ROLE'], 'worker')

    def test_only_exact_herdr_root_starts_native_child_without_ambient_credentials(self):
        m = self.m
        m['launch_id'] = uid()
        agy.prepare(self.directory, m, self.path)
        m['state'] = 'launched'
        self.row.update(labels=launch._labels(m), argv=m['launch_argv'])
        args = m['launch_argv'][m['launch_argv'].index('run') + 1:]
        env = dict(agy.environment(self.directory, m, self.path), HC_TERMINAL_ID='t2', GEMINI_API_KEY='synthetic')
        self.enterContext(patch.dict(os.environ, env))
        self.enterContext(patch.object(Path, 'cwd', return_value=self.cwd))
        self.enterContext(patch.object(case, 'bound_case', side_effect=lambda *a, **kw: nullcontext(m)))
        self.enterContext(patch.object(launch, '_core', side_effect=lambda machine: nullcontext(lambda *a, **kw: self.row)))
        self.enterContext(patch('tools.fleet_catalog.verify_worker'))
        self.enterContext(patch('os.isatty', return_value=True))
        self.enterContext(patch('os.tcgetpgrp', return_value=os.getpid()))
        self.enterContext(patch('os.umask'))
        self.enterContext(patch('signal.signal'))
        spawn = self.enterContext(patch('subprocess.Popen'))
        self.row['pid'] = 0
        with self.assertRaises(ValueError):
            run(args)
        spawn.assert_not_called()
        self.row['pid'] = os.getpid()
        lookup = Path(self.route['executable'])
        updated = lookup.rename(self.profile/'updated-agy')
        lookup.symlink_to(updated)
        # A native exit does not imply a successful startup or context lookup.
        spawn.return_value = SimpleNamespace(pid=12345, poll=lambda: 0, returncode=0)
        self.assertEqual(run(args), 0)
        self.assertEqual(spawn.call_args.args[0], args[1:])
        self.assertEqual(spawn.call_args.kwargs['executable'], str(updated))
        self.native.assert_called_once_with(12345, os.getpid(), str(updated))
        child = spawn.call_args.kwargs['env']
        self.assertNotIn('MAVEN_AGY_HERDR_HOME', child)
        self.assertEqual(child['HOME'], str(self.profile))
        self.assertEqual(child['HC_SESSION'], 'fixture')
        self.assertEqual(child['XDG_RUNTIME_DIR'], str(self.profile/'runtime'))
        self.assertNotIn('GEMINI_API_KEY', child)
        with self.assertRaises(ValueError):
            agy.worker_context(self.file, m)

    def test_ordinary_native_session_has_no_fleet_tools(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        args = ['-B', '-m', 'tools.fleet_agy']

        async def tools(role):
            env = {'HOME': str(self.profile), 'MAVEN_ROLE': role}
            params = StdioServerParameters(command=sys.executable, args=[*args, 'mcp'], env=env)
            async with stdio_client(params) as (rx, tx), ClientSession(rx, tx) as client:
                await client.initialize()
                return (await client.list_tools()).tools
        for role in ('leader', 'worker'):
            with self.subTest(role=role):
                self.assertEqual(asyncio.run(tools(role)), [])

    def test_partial_launch_cannot_connect_native_mcp(self):
        for env in ({'MAVEN_AGY_LAUNCH': uid()}, {'MAVEN_AGY_SUPERVISOR': '42'}, {'MAVEN_AGY_TOKEN': 'invalid'},
                    {'MAVEN_TEAM_DIRECTORY': str(self.directory)}, {'MAVEN_MCP_TEAM_DIRECTORY': str(self.directory)}):
            result = subprocess.run([sys.executable, '-B', '-m', 'tools.fleet_agy', 'mcp'],
                                    env={'HOME': str(self.profile), 'MAVEN_ROLE': 'worker', **env}, capture_output=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b'Unverified Fleet worker connection', result.stderr)

    def test_exact_legacy_hooks_are_a_noop_without_conferring_a_receipt(self):
        def old_handler(event):
            command = f'exec {shlex.quote(str(self.home / "venv/bin/python"))} -I -m tools.fleet_agy {event}'
            return {'type': 'command', 'command': command, 'timeout': 15}

        hooks = {'maven-fleet': {
            'SessionStart': [old_handler('SessionStart')],
            'PreInvocation': [old_handler('PreInvocation')],
            'PreToolUse': [{'matcher': '*', 'hooks': [old_handler('PreToolUse')]}],
            'PostToolUse': [{'matcher': '*', 'hooks': [old_handler('PostToolUse')]}],
            'Stop': [old_handler('Stop')],
        }}
        case.private_create(self.config, 'hooks.json', hooks)
        agy.prepare(self.directory, self.m, self.path)
        with patch.dict(os.environ, self.env), patch.object(wire, 'request') as request:
            for event in hooks['maven-fleet']:
                stdin = SimpleNamespace(buffer=io.BytesIO(b'not a native event'))
                with patch.object(sys, 'argv', ['fleet_agy', event]), patch.object(sys, 'stdin', stdin), \
                        patch('builtins.print') as output:
                    agy.main()
                    output.assert_called_once_with('{}')
            request.assert_not_called()
        changed = deepcopy(hooks)
        changed['maven-fleet']['PreInvocation'][0]['timeout'] = 16
        case.private_write(self.config, 'hooks.json', changed)
        with self.assertRaisesRegex(ValueError, 'only the retired Fleet bridge'):
            agy.prepare(self.directory, self.m, self.path)
        self.assertEqual(case.private_read(self.config, 'hooks.json'), changed)

    def test_shared_home_is_pinned_across_launch_history_and_resume(self):
        other = self.profile/'other'
        (other/'.gemini/antigravity-cli').mkdir(parents=True)
        m = dict(self.m, prior_launch={'launch_id': self.m['launch_id']}, launch_id=uid(),
                 conversation_id=self.root, session_file=str(self.file))
        with patch.dict(os.environ, HOME=str(other)):
            with self.assertRaisesRegex(ValueError, 'original native'):
                agy.environment(self.directory, self.m, self.path)
            with self.assertRaisesRegex(ValueError, 'original native'):
                agy.native_environment(self.m)
            with self.assertRaisesRegex(ValueError, 'original native'):
                agy.prepare(self.directory, m, self.path, resume=True)
        with self.assertRaises(ValueError):
            agy.native_environment(dict(self.m, session_dir=str(other)))

    def test_first_use_displays_bridge_without_installing_or_changing_native_directories(self):
        mcp, hooks = self.config/'mcp_config.json', self.config/'hooks.json'
        mcp.write_bytes(b'')
        mcp.chmod(0o644)
        self.config.chmod(0o755)
        settings = self.cli/'settings.json'
        case.private_create(self.cli, settings.name, {'theme': 'personal', 'toolPermission': 'strict'})
        self.cli.chmod(0o755)
        original = settings.read_bytes()
        with self.assertRaisesRegex(ValueError, 'Empty agy configuration'):
            agy.prepare(self.directory, self.m, self.path)
        displayed = subprocess.run([sys.executable, '-B', '-m', 'tools.fleet_agy', 'config'],
                                   env={'HOME': str(self.profile), 'MAVEN_HOME': str(self.home)},
                                   capture_output=True, check=True, timeout=10)
        self.assertEqual(mcp.read_bytes(), b'')
        self.assertEqual(mcp.stat().st_mode & 0o777, 0o644)
        self.assertFalse(hooks.exists())
        # The owner, not discovery or launch, supplies the displayed values.
        bridge = json.loads(displayed.stdout)
        self.assertNotIn('MAVEN_ROLE', displayed.stdout.decode())
        self.assertEqual(bridge.keys(), {'mcp_config.json'})
        mcp.chmod(0o600)
        mcp.write_text(json.dumps(bridge[mcp.name]))
        agy.prepare(self.directory, self.m, self.path)
        self.assertEqual(self.m['agy_environment']['HOME'], str(self.profile))
        self.assertEqual(settings.read_bytes(), original)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o755)
        mcp.chmod(0o644)
        with self.assertRaises(ValueError):
            agy.prepare(self.directory, self.m, self.path)
        mcp.chmod(0o600)
        self.config.chmod(0o775)
        with self.assertRaises(ValueError):
            agy.prepare(self.directory, self.m, self.path)

    def test_personal_settings_are_preserved_and_unsafe_configuration_holds(self):
        settings = self.cli/'settings.json'
        permissions = {'allow': ['mcp(maven/maven_context)'], 'ask': ['mcp(maven/*)'], 'deny': ['command(rm)']}
        case.private_create(self.cli, settings.name, {'theme': 'personal', 'statusLine': {'enabled': False},
                                                      'agentMode': 'auto', 'enableTerminalSandbox': True,
                                                      'toolPermission': 'proceed-in-sandbox',
                                                      'trustedWorkspaces': [str(self.profile)], 'permissions': permissions})
        original = settings.read_bytes()
        agy.prepare(self.directory, self.m, self.path)
        self.assertEqual(settings.read_bytes(), original)
        argv = self.m['launch_argv']
        override = json.loads(argv[argv.index('--settings') + 1])
        self.assertEqual(override['trustedWorkspaces'], [str(self.cwd)])
        self.assertEqual(override['permissions'], permissions)
        # Case JSON sorts keys. The exact command pin must still verify after load.
        staged = case.private_read(self.directory, 'manifest.json')
        self.assertEqual(agy._argv(staged), argv)
        changed = json.loads(original)
        changed['permissions']['deny'].append('mcp(maven/maven_context)')
        case.private_write(self.cli, settings.name, changed)
        with self.assertRaisesRegex(ValueError, 'permissions changed after staging'):
            agy._check_wiring(staged)
        for conflict in ({'permissions': {'allow': ['mcp(maven/*)']}},
                         {'permissions': {'allow': ['mcp(maven/maven_local_write)']}},
                         {'permissions': {'ask': 'mcp(*)'}}, {'modelProvider': 'other'}, {'agentMode': 'plan'},
                         {'toolPermission': 'auto'}, {'toolPermission': 'always-proceed'}):
            case.private_write(self.cli, settings.name, conflict)
            with self.subTest(conflict=conflict), self.assertRaises(ValueError):
                agy.prepare(self.directory, self.m, self.path)
            self.assertEqual(json.loads(settings.read_bytes()), conflict)
        settings.unlink()
        for name in ('mcp_config.json', 'hooks.json'):
            path = self.config / name
            value = case.private_read(self.config, name) if path.exists() else None
            case.private_write(self.config, name, {'other': {}})
            with self.assertRaisesRegex(ValueError, 'Preserve existing'):
                agy.prepare(self.directory, self.m, self.path)
            self.assertEqual(case.private_read(self.config, name), {'other': {}})
            if value is None:
                path.unlink()
            else:
                case.private_write(self.config, name, value)

    def test_insecure_or_redirected_shared_home_is_not_usable(self):
        link = self.profile/'alias'
        link.symlink_to(self.profile)
        with patch.dict(os.environ, HOME=str(link)), self.assertRaises(ValueError):
            agy.prepare(self.directory, self.m, self.path)
        (self.profile/'.gemini').chmod(0o777)
        with self.assertRaises(ValueError):
            agy.prepare(self.directory, self.m, self.path)

    def test_resume_requires_original_full_id_and_rotates_token(self):
        m = deepcopy(self.m)
        old_token = m['agy_token']
        m.update(prior_launch={'launch_id': m['launch_id']}, launch_id=uid(), conversation_id=self.root,
                 terminal=None, state='resumable', session_file=str(self.file), native_identity=self.identity)
        for changed in (self.root[:8], uid()):
            with self.assertRaises(ValueError):
                agy.prepare(self.directory, dict(m, conversation_id=changed), self.path, resume=True)
        agy.prepare(self.directory, m, self.path, resume=True)
        self.assertNotEqual(m['agy_token'], old_token)
        self.assertNotIn('native_identity', m)
        argv = m['launch_argv']
        self.assertEqual(argv[argv.index('--conversation') + 1], self.root)
        self.assertEqual(argv[argv.index('--mode') + 1], 'auto')
        with self.assertRaises(ValueError):
            agy.live(m, self.row)

    def test_redirected_workspace_bridge_is_never_used_or_modified(self):
        target = self.profile/'unrelated'
        target.mkdir()
        (self.cwd/'.agents').symlink_to(target)
        with self.assertRaisesRegex(ValueError, 'workspace'):
            agy.prepare(self.directory, self.m, self.path)
        self.assertEqual(list(target.iterdir()), [])

    def test_conflicting_workspace_mcp_and_billing_override_prevent_launch(self):
        agents = self.cwd/'.agents'
        agents.mkdir()
        (agents/'mcp_config.json').write_text('{}')
        with self.assertRaisesRegex(ValueError, 'workspace'):
            agy.prepare(self.directory, self.m, self.path)
        (agents/'mcp_config.json').unlink()
        case.private_create(self.cli, 'settings.json', {'useG1Credits': True})
        with self.assertRaisesRegex(ValueError, 'subscription'):
            agy.prepare(self.directory, self.m, self.path)

    def test_only_bound_mcp_and_exact_scope_can_attest_startup(self):
        self.file.write_text(json.dumps(self.context))
        self.callback('status', self.payload)
        with self.assertRaises(ValueError):
            self.callback('context', self.context)
        with self.assertRaises(ValueError):
            self.callback('mcp', role='leader')
        self.callback('mcp')
        with self.assertRaises(ValueError):
            self.worker.authorize('context', 12347)
        for data in (self.context | {'cwd': str(self.home)},
                     self.context | {'receipt': self.context['receipt'] | {'project_id': uid()}},
                     self.context | {'receipt': self.context['receipt'] | {'root_sha256': '0'*64}},
                     self.context | {'receipt': self.context['receipt'] | {'team_role': 'leader'}}):
            with self.assertRaises(ValueError):
                self.callback('context', data)
        with self.assertRaises(ValueError):
            agy.worker_context(self.file, self.m)
        self.callback('context', self.context)
        call = agy.worker_context(self.file, self.m)
        with self.assertRaises(ValueError):
            agy.worker_context(self.file, self.m, uid())
        self.callback('context', self.context)
        self.assertEqual(agy.worker_context(self.file, self.m, call), call)
        with self.assertRaises(ValueError):
            agy.worker_context(self.file, dict(self.m, terminal_created_at=9999))
        with self.assertRaises(ValueError):
            agy.worker_context(self.file, dict(self.m, project_id=uid()))
        with self.assertRaises(FileNotFoundError):
            agy.worker_context(self.file, dict(self.m, launch_id=uid()))
        self.file.rename(self.file.with_suffix('.previous'))
        self.file.touch(mode=0o600)
        with self.assertRaises(ValueError):
            agy.worker_context(self.file, self.m)

    def test_mcp_receipt_mode_binds_server_readback_but_full_context_does_not(self):
        from tools.mcp import server

        self.callback('status', self.payload)
        self.callback('mcp')
        active = {'project_id': self.m['project_id'], 'root': self.m['cwd']}
        endpoint = server.create_server(SimpleNamespace(home=self.home),
                                        context_observer=lambda cwd, receipt:
                                        self.callback('context', {'cwd': cwd, 'receipt': receipt}))
        with patch.dict(os.environ, MAVEN_ROLE='worker'), \
                patch.object(server, 'consult', side_effect=lambda *_: {'status': 'consulted', 'active': active}):
            full = asyncio.run(endpoint.call_tool('maven_context', {'cwd': self.m['cwd']}))
            self.assertEqual(full.structured_content['active'], active)
            with self.assertRaises(ValueError):
                agy.worker_context(self.file, self.m)
            receipt = asyncio.run(endpoint.call_tool('maven_context', {'cwd': self.m['cwd'], 'view': 'receipt'}))
        self.assertEqual(receipt.structured_content, self.context['receipt'])
        agy.worker_context(self.file, self.m)

    def test_challenge_binds_terminal_account_and_native_caller(self):
        self.start()
        expected = hashlib.sha256(b'synthetic@example.invalid').hexdigest()
        self.account.assert_called_once_with(self.m, expected, 'Ultra')
        with patch.dict(os.environ, self.env), patch.object(team_revival, '_caller_pid') as caller, \
                wire.listener(self.m['launch_id']) as server, ThreadPoolExecutor(1) as pool:
            future = pool.submit(wire.serve_one, server, self.worker)
            result = agy.live(self.m, self.row, caller=True)
            future.result()
            self.assertEqual((result['conversation_id'], result['session_file']), (self.root, str(self.file)))
            self.assertIsNone(result['observed_name'])
            caller.assert_called_with(self.child.pid)
            caller.return_value = False
            future = pool.submit(wire.serve_one, server, self.worker)
            with self.assertRaises(ValueError):
                agy.live(self.m, self.row, caller=True)
            future.result()
        with self.assertRaises(ValueError):
            agy.live(self.m, self.row)  # persisted proof alone never suffices
        self.assertNotIn('example.invalid', repr(self.worker.proof))

    def test_herdr_may_report_same_verified_native_foreground_not_another_process(self):
        self.start()
        with patch.object(wire, 'request', return_value=self.worker.observe()):
            self.assertEqual(agy.live(self.m, self.row)['foreground_pid'], os.getpid())
            self.row['foreground']['pid'] = self.child.pid
            live = agy.live(self.m, self.row)
            self.assertEqual((live['foreground_pid'], live['pid']), (self.child.pid, os.getpid()))
            self.row['foreground']['pid'] = 999
            with self.assertRaises(ValueError):
                agy.live(self.m, self.row)
            self.row['foreground']['pid'] = self.child.pid
            self.native.return_value = 'replacement'
            with self.assertRaises(ValueError):
                agy.live(self.m, self.row)

    def test_linux_pts_and_darwin_tty_share_the_same_foreground_proof(self):
        for tty in ('pts/5', 'ttys004'):
            with self.subTest(tty=tty), patch.object(wire, 'executable', return_value='/native/agy'), \
                    patch.object(subprocess, 'run') as ps:
                ps.side_effect = [SimpleNamespace(returncode=0, stdout=f'111 {tty} 111 111 Tue Dec 15 10:00:00 2026'),
                                  SimpleNamespace(returncode=0, stdout=f'{tty} 111 111')]
                self.assertEqual(self.native_process(112, 111, '/native/agy'), 'Tue Dec 15 10:00:00 2026')

    def test_native_status_accepts_only_a_verified_alias_of_the_assigned_root(self):
        alias = self.profile/'project-alias'
        alias.symlink_to(self.cwd)
        self.payload.update(cwd=str(alias), workspace={'current_dir': str(alias), 'project_dir': str(alias)})
        self.start()
        self.assertEqual(self.worker.observe()['cwd'], str(self.cwd))
        alias.unlink()
        alias.symlink_to(self.profile)
        with self.assertRaises(ValueError):
            self.callback('status', self.payload)

    def test_native_process_must_be_in_original_foreground_group_and_tty(self):
        child = '111 ttys004 111 111 stamp'
        with patch.object(wire, '_fields') as fields, patch.object(wire, 'executable', return_value='/native/agy'):
            fields.side_effect = [child, 'ttys004 111 111']
            self.assertEqual(self.native_process(112, 111, '/native/agy'), 'stamp')
            for changed in ('ttys005 111 111', 'ttys004 222 222', 'ttys004 111 222'):
                fields.side_effect = [child, changed]
                with self.assertRaises(ValueError):
                    self.native_process(112, 111, '/native/agy')

    def test_linux_deleted_marker_does_not_authorize_a_lookalike_executable(self):
        with patch.object(wire.sys, 'platform', 'linux'), patch.object(os, 'readlink', return_value='/native/agy (deleted)'), \
                patch.object(os, 'stat') as info:
            info.return_value.st_nlink = 0
            self.assertEqual(wire.executable(112), '/native/agy')
            info.return_value.st_nlink = 1
            self.assertEqual(wire.executable(112), '/native/agy (deleted)')

    def test_mcp_may_have_original_native_bridge_but_status_must_not(self):
        self.parent.side_effect = {12346: 789, 789: self.child.pid}.__getitem__
        with patch.object(wire, 'executable', return_value='/some/other/language_server') as exe:
            with self.assertRaises(ValueError):
                self.callback('mcp')
            exe.return_value = self.m['worker_agy']
            self.callback('mcp')
            lookup = Path(self.route['executable'])
            updated = lookup.rename(self.profile/'updated-agy')
            lookup.symlink_to(updated)
            self.worker.authorize('context', 12346)
            with patch.object(wire, 'executable', return_value=str(updated)), self.assertRaises(ValueError):
                self.worker.authorize('mcp', 12346)
            with self.assertRaises(ValueError):
                self.callback('status', self.payload)  # never via a bridge
            with patch.object(launch, '_process_start', return_value='replacement'):
                with self.assertRaises(ValueError):
                    self.worker.authorize('context', 12346)
            self.parent.side_effect = {12346: 790, 790: self.child.pid}.__getitem__
            with self.assertRaises(ValueError):
                self.worker.authorize('context', 12346)


    def test_native_idle_requires_no_pending_activity_or_permission_prompt(self):
        self.start()
        idle = dict(self.payload, agent_state='idle')
        self.callback('status', idle)
        self.assertEqual(self.worker.observe()['status'], 'idle')
        for change, expected in (
                (dict(tool_confirmation_pending=True), 'blocked'), (dict(pending_input_count=1), 'working'),
                (dict(task_count=1), 'working'), (dict(subagents=[{'status': 'running'}]), 'working'),
                (dict(agent_state='error'), 'error')):
            self.callback('status', idle | change)
            with self.subTest(change=change):
                self.assertEqual(self.worker.observe()['status'], expected)
                self.assertEqual(self.worker.observe()['active_child'], 'subagents' in change)
        self.callback('status', idle)
        self.assertEqual(self.worker.observe()['status'], 'idle')

    def test_dead_mcp_and_replaced_transcript_do_not_prove_liveness(self):
        self.start()
        self.worker.observe()
        self.parent.return_value = 999
        with self.assertRaises(ValueError):
            self.worker.observe()
        self.parent.return_value = self.child.pid
        self.file.rename(self.file.with_suffix('.previous'))
        self.file.touch(mode=0o600)
        with self.assertRaisesRegex(ValueError, 'replaced'):
            self.worker.observe()
        self.assertTrue(case.private_read(self.directory, agy._record_name(self.m))['invalid'])

    def refused_callback(self, op, data):
        envelope = dict(payload=data, terminal='t2', role='worker', directory=str(self.directory), home=str(self.profile),
                        installation=str(self.home))
        with wire.listener(self.m['launch_id']) as server, ThreadPoolExecutor(1) as pool:
            future = pool.submit(wire.serve_one, server, self.worker)
            with self.assertRaises(ValueError):
                wire.request(os.getpid(), self.m['launch_id'], self.m['agy_token'], op, envelope)
            future.result()

    def test_only_authorized_callback_failure_can_invalidate_a_launch(self):
        data = dict(self.payload, workspace={'current_dir': str(self.profile), 'project_dir': self.m['cwd']})
        with patch.object(wire, 'parent', return_value=999):
            self.refused_callback('status', data)
        self.assertNotIn('invalid', case.private_read(self.directory, agy._record_name(self.m)))
        self.refused_callback('status', data)
        proof = case.private_read(self.directory, agy._record_name(self.m))
        self.assertIs(proof['invalid'], True)
        self.assertIn('status', proof['reason'])
        self.assertIn('workspace current_dir', proof['reason'])
        self.assertNotIn(str(self.profile), proof['reason'])

    def test_callback_conflict_is_sticky_even_if_original_conversation_returns(self):
        self.start()
        fork = uid()
        data = dict(self.payload, conversation_id=fork, session_id=fork, transcript_path=str(agy._transcript(self.m, fork)))
        self.refused_callback('status', data)
        with self.assertRaises(ValueError):
            self.callback('status', self.payload)
        proof = case.private_read(self.directory, agy._record_name(self.m))
        self.assertIs(proof['invalid'], True)
        self.assertIn('status', proof['reason'])
        self.assertIn('root conversation', proof['reason'])
        for secret in (self.payload['email'], self.m['agy_token'], fork, self.root, str(self.profile)):
            self.assertNotIn(secret, proof['reason'])

    def test_incomplete_initial_status_is_bounded_and_cannot_refresh_identity(self):
        self.callback('mcp')
        self.callback('context', self.context)
        pending_mode = dict(self.payload, agent_state='idle')
        del pending_mode['cycle_mode']
        self.callback('status', pending_mode)
        with self.assertRaises(ValueError):
            agy.worker_context(self.file, self.m)
        self.account.assert_not_called()
        partial = dict(self.payload, transcript_path='')
        self.callback('status', partial)
        with self.assertRaises(ValueError):
            agy.worker_context(self.file, self.m)
        self.account.assert_not_called()
        self.callback('status', self.payload)
        agy.worker_context(self.file, self.m)
        with self.assertRaises(ValueError):
            self.callback('status', pending_mode)
        with self.assertRaises(ValueError):
            self.callback('status', partial)

    def test_expired_startup_hold_fails_closed_without_leaking_native_account(self):
        self.callback('mcp')
        initial = dict(self.payload, plan_tier='')
        self.callback('status', initial)
        self.worker.startup_deadline = 0
        self.refused_callback('status', initial)
        proof = case.private_read(self.directory, agy._record_name(self.m))
        self.assertIs(proof['invalid'], True)
        self.assertIn('startup deadline', proof['reason'])
        self.assertNotIn(initial['email'], proof['reason'])
        self.account.assert_not_called()
        with self.assertRaises(ValueError):
            self.callback('status', self.payload)

    def test_native_identity_mode_and_workspace_drift_refused(self):
        self.start()
        for change in ({'email': 'other@example.invalid'}, {'plan_tier': 'Pro'}, {'cycle_mode': ''}, {'cycle_mode': 'plan'},
                       {'model': {'id': 'test-model', 'effort': 'low'}}, {'model': {'id': 'other', 'effort': 'high'}},
                       {'session_id': uid()}, {'product': 'other'}, {'sandbox': {'enabled': False}},
                       {'cwd': str(self.profile)}, {'transcript_path': str(self.profile)}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.callback('status', self.payload | change)

    def test_upgrade_keeps_original_live_peer_and_probes_current_native_binary_for_resume(self):
        lookup = Path(self.route['executable'])
        original = lookup.rename(self.profile/'previous-agy')
        lookup.symlink_to(original)
        self.worker.proof['native']['executable'] = str(original)
        case.private_write(self.directory, agy._record_name(self.m), self.worker.proof)
        self.start()
        updated = self.profile/'updated-agy'
        updated.write_bytes(b'new installation')
        updated.chmod(0o700)
        lookup.unlink()
        lookup.symlink_to(updated)
        original.unlink()
        self.callback('status', dict(self.payload, agent_state='idle'))
        with patch.object(wire, 'request', return_value=self.worker.observe()):
            self.assertEqual(agy.live(self.m, self.row)['conversation_id'], self.root)
        self.native.assert_called_with(self.child.pid, os.getpid(), str(original))
        stopped = dict(self.m, conversation_id=self.root, session_file=str(self.file), worker_agy=str(original))
        header = 'Saved conversations: 1\nID SIZE MODIFIED STATUS TITLE\n'
        row = f'{self.root} 1 KB 2026-12-15 10:00 idle Fixture\n'
        with patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, (header+row).encode(), b'')) as probe:
            agy.verify_resumable(stopped)
            self.assertEqual(probe.call_args.args[0], [str(updated), 'conversations', 'list', '--limit', '0'])
            self.assertEqual(probe.call_args.kwargs['env']['HOME'], str(self.profile))
            for lines in (header+row.replace('idle', 'active'), header+row+row, header+row.replace(self.root, uid()),
                          header.replace(': 1', ': 2')+row+row):
                probe.return_value.stdout = lines.encode()
                with self.subTest(lines=lines), self.assertRaises(ValueError):
                    agy.verify_resumable(stopped)
            for mode in (0o600, 0o722, 0o4700):
                updated.chmod(mode)
                probe.reset_mock()
                with self.subTest(mode=mode), self.assertRaises(ValueError):
                    agy.verify_resumable(stopped)
                probe.assert_not_called()

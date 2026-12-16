"""Synthetic native callbacks and a private local proof socket. No provider, CLI or Herdr launch."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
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
        self.hook = dict(cwd=m['cwd'], workspacePaths=[m['cwd']], conversationId=self.root, rootConversationId=self.root,
                         transcriptPath=str(self.file), lastUserInput=agy._prompt(m))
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

    def event(self, name, **fields):
        return self.callback(name, {**self.hook, 'hookEventName': name, **fields})

    def start(self):
        self.event('SessionStart')
        self.callback('status', self.payload)
        self.callback('mcp')
        self.event('PreInvocation')

    def stop(self):
        self.event('Stop', fullyIdle=True)
        self.callback('status', dict(self.payload, agent_state='idle'))
        self.worker.finish()

    def test_cli_display_path_and_delayed_plan_bind_only_the_private_transcript(self):
        displayed = self.profile/'.gemini/antigravity/brain'/self.file.relative_to(self.cli/'brain')
        self.hook['transcriptPath'] = self.payload['transcript_path'] = str(displayed)
        self.event('SessionStart')
        self.callback('mcp')
        pending = self.payload.copy()
        del pending['plan_tier']
        self.callback('status', pending)
        self.assertEqual(self.event('PreInvocation'), {'waiting': True})
        self.account.assert_not_called()
        self.callback('status', self.payload)
        self.assertEqual(self.event('PreInvocation'), {})
        self.assertEqual(self.worker.observe()['session_file'], str(self.file))
        with self.assertRaises(ValueError):
            self.event('PreInvocation', transcriptPath=str(displayed).replace(self.root, uid()))
        displayed.parent.mkdir(parents=True)
        displayed.touch(mode=0o600)
        with self.assertRaises(ValueError):
            self.callback('status', self.payload)

    def test_native_full_hook_log_and_early_invocation_bind_only_the_public_transcript(self):
        full = self.file.with_name('transcript_full.jsonl')
        self.hook['transcriptPath'] = str(full)
        self.payload['transcript_path'] = str(self.profile/'.gemini/antigravity/brain'/self.file.relative_to(self.cli/'brain'))
        self.event('SessionStart')
        self.assertTrue(self.event('PreInvocation')['waiting'])
        full.write_bytes(b'private native data without a complete line')
        full.chmod(0o600)
        self.callback('mcp')
        self.callback('status', dict(self.payload, agent_state='initializing'))
        self.assertTrue(self.event('PreInvocation')['waiting'])
        self.assertFalse(self.worker.invoked)
        self.callback('status', self.payload)
        self.assertEqual(self.event('PreInvocation'), {})
        self.assertEqual(self.worker.observe()['session_file'], str(self.file))
        self.stop()
        self.assertEqual(agy.verify_record(self.m)['session_file'], str(self.file))
        history = case.private_read(self.directory, 'agy-history.json')
        self.assertEqual(history['files'][self.root]['ino'], self.file.stat().st_ino)

    def test_full_transcript_hint_is_hook_only_private_and_exact(self):
        full = self.file.with_name('transcript_full.jsonl')
        with self.assertRaises(ValueError):
            self.callback('status', dict(self.payload, transcript_path=str(full)))
        with self.assertRaises(ValueError):
            self.event('SessionStart', transcriptPath=str(full).replace(self.root, uid()))
        full.symlink_to(self.file)
        with self.assertRaises(ValueError):
            self.event('SessionStart', transcriptPath=str(full))
        full.unlink()
        full.touch()
        full.chmod(0o644)
        with self.assertRaises(ValueError):
            self.event('SessionStart', transcriptPath=str(full))

    def test_scratch_or_empty_workspace_is_not_the_trusted_project(self):
        scratch = self.cli/'brain'/self.root/'scratch'
        scratch.mkdir()
        for cwd in (scratch, self.cwd):
            with self.subTest(cwd=cwd), self.assertRaises(ValueError):
                self.event('SessionStart', cwd=str(cwd), workspacePaths=[])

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
        # Native CLI success, even with a Herdr completion, isn't Fleet success.
        spawn.return_value = SimpleNamespace(pid=12345, poll=lambda: 0, returncode=0)
        self.assertEqual(run(args), 1)
        self.assertEqual(spawn.call_args.args[0], args[1:])
        self.assertEqual(spawn.call_args.kwargs['executable'], str(updated))
        self.native.assert_called_once_with(12345, os.getpid(), str(updated))
        child = spawn.call_args.kwargs['env']
        self.assertNotIn('MAVEN_AGY_HERDR_HOME', child)
        self.assertEqual(child['HOME'], str(self.profile))
        self.assertEqual(child['HC_SESSION'], 'fixture')
        self.assertEqual(child['XDG_RUNTIME_DIR'], str(self.profile/'runtime'))
        self.assertNotIn('GEMINI_API_KEY', child)
        self.assertTrue(case.private_read(self.directory, agy._record_name(m))['invalid'])

    def test_ordinary_native_session_has_no_fleet_tools_or_hook_decisions(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        env = {'HOME': str(self.profile), 'MAVEN_ROLE': 'leader'}
        args = ['-B', '-m', 'tools.fleet_agy']
        for event in agy.EVENTS:
            result = subprocess.run([sys.executable, *args, event], input=b'{}', env=env,
                                    capture_output=True, check=True, timeout=10)
            self.assertEqual(json.loads(result.stdout), {})

        async def tools():
            params = StdioServerParameters(command=sys.executable, args=[*args, 'mcp'], env=env)
            async with stdio_client(params) as (rx, tx), ClientSession(rx, tx) as client:
                await client.initialize()
                return (await client.list_tools()).tools
        self.assertEqual(asyncio.run(tools()), [])

    def test_partial_launch_never_gets_personal_hook_behavior(self):
        for env in ({'MAVEN_ROLE': 'worker'}, {'MAVEN_AGY_LAUNCH': uid()}, {'MAVEN_TEAM_DIRECTORY': str(self.directory)}):
            for op, key, expected in (('PreInvocation', 'terminationBehavior', 'terminate'),
                                      ('PreToolUse', 'decision', 'deny')):
                result = subprocess.run([sys.executable, '-B', '-m', 'tools.fleet_agy', op], input=b'{}',
                                        env={'HOME': str(self.profile), **env}, capture_output=True, check=True, timeout=10)
                self.assertEqual(json.loads(result.stdout)[key], expected)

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
        hooks.unlink()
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
        for path in (mcp, hooks):
            path.touch(mode=0o600)
            path.chmod(0o600)
            path.write_text(json.dumps(bridge[path.name]))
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
        case.private_create(self.cli, settings.name, {'theme': 'personal', 'statusLine': {'enabled': False},
                                                      'agentMode': 'auto', 'enableTerminalSandbox': True,
                                                      'toolPermission': 'proceed-in-sandbox',
                                                      'trustedWorkspaces': [str(self.profile)]})
        original = settings.read_bytes()
        agy.prepare(self.directory, self.m, self.path)
        self.assertEqual(settings.read_bytes(), original)
        argv = self.m['launch_argv']
        self.assertEqual(json.loads(argv[argv.index('--settings') + 1])['trustedWorkspaces'], [str(self.cwd)])
        for conflict in ({'permissions': {'allow': ['*']}}, {'modelProvider': 'other'}, {'agentMode': 'plan'},
                         {'toolPermission': 'auto'}, {'toolPermission': 'always-proceed'}):
            case.private_write(self.cli, settings.name, conflict)
            with self.subTest(conflict=conflict), self.assertRaises(ValueError):
                agy.prepare(self.directory, self.m, self.path)
            self.assertEqual(json.loads(settings.read_bytes()), conflict)
        settings.unlink()
        for name in ('mcp_config.json', 'hooks.json'):
            value = case.private_read(self.config, name)
            case.private_write(self.config, name, {'other': {}})
            with self.assertRaisesRegex(ValueError, 'Preserve existing'):
                agy.prepare(self.directory, self.m, self.path)
            self.assertEqual(case.private_read(self.config, name), {'other': {}})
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

    def test_startup_requires_mcp_identity_and_bootstrap_not_another_prompt(self):
        self.event('SessionStart')
        self.assertTrue(self.event('PreInvocation')['waiting'])
        self.callback('status', self.payload)
        self.assertTrue(self.event('PreInvocation')['waiting'])
        with self.assertRaises(ValueError):
            self.callback('mcp', role='leader')
        self.callback('mcp')
        with self.assertRaises(ValueError):
            self.event('PreInvocation', lastUserInput='unrelated message')
        self.assertFalse(self.worker.invoked)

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

    def test_native_hook_accepts_only_a_verified_alias_of_the_assigned_root(self):
        alias = self.profile/'project-alias'
        alias.symlink_to(self.cwd)
        self.hook.update(cwd=str(alias), workspacePaths=[str(alias)])
        self.start()
        self.assertEqual(self.worker.observe()['cwd'], str(self.cwd))
        alias.unlink()
        alias.symlink_to(self.profile)
        with self.assertRaises(ValueError):
            self.event('Stop', fullyIdle=True)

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

    def test_only_one_native_bridge_can_parent_hooks_and_mcp(self):
        self.parent.side_effect = {12346: 789, 789: self.child.pid}.__getitem__
        with patch.object(wire, 'executable', return_value='/some/other/language_server') as exe:
            with self.assertRaises(ValueError):
                self.callback('mcp')
            exe.return_value = self.m['worker_agy']
            self.callback('mcp')
            lookup = Path(self.route['executable'])
            updated = lookup.rename(self.profile/'updated-agy')
            lookup.symlink_to(updated)
            self.event('SessionStart')
            with patch.object(wire, 'executable', return_value=str(updated)), self.assertRaises(ValueError):
                self.worker.authorize('mcp', 12346)
            with self.assertRaises(ValueError):
                self.callback('status', self.payload)  # never via a bridge
            with patch.object(launch, '_process_start', return_value='replacement'):
                with self.assertRaises(ValueError):
                    self.worker.authorize('mcp', 12346)
            self.parent.side_effect = {12346: 790, 790: self.child.pid}.__getitem__
            with self.assertRaises(ValueError):
                self.worker.authorize('PreInvocation', 12346)

    def test_transient_hold_denies_tool_without_extending_or_invalidating_proof(self):
        self.start()
        self.worker.observed -= agy.MAX_AGE + 1
        expired = self.worker.observed
        call = {'id': 'old', 'name': 'run_command', 'args': {'CommandLine': 'fixture'}}
        self.assertEqual(self.event('PreToolUse', toolCall=call, stepIdx=1)['decision'], 'deny')
        self.assertEqual(self.worker.observed, expired)
        self.callback('status', dict(self.payload, tool_confirmation_pending=True))
        self.assertEqual(self.event('PreToolUse', toolCall=dict(call, id='blocked'), stepIdx=2)['decision'], 'deny')
        self.callback('status', self.payload)
        self.assertEqual(self.event('PreToolUse', toolCall=call, stepIdx=3)['decision'], 'deny')
        with self.assertRaises(ValueError):
            self.event('PostToolUse', toolCall=call, stepIdx=1, result='unexpected')
        self.assertEqual(self.event('PreToolUse', toolCall=dict(call, id='new'), stepIdx=4), {})
        self.assertEqual(self.worker.observe()['status'], 'working')
        history = case.private_bytes(self.directory, 'agy-history.jsonl', 65536)
        self.assertIn(b'\"id\":\"new\"', history)
        self.assertNotIn(b'\"id\":\"old\"', history)

    def test_fresh_empty_status_can_only_support_stopped_uninvoked_review(self):
        self.callback('status', dict(self.payload, conversation_id='', session_id='', transcript_path='', agent_state='idle'))
        self.worker.finish()
        self.assertEqual(agy.verify_uninvoked(self.m), {'conversation_id': None, 'session_file': None})
        with self.assertRaises(ValueError):
            agy.verify_record(self.m)
        with self.assertRaises(ValueError):
            agy.verify_uninvoked(dict(self.m, terminal_created_at=9999))
        case.private_create(self.directory, 'agy-history.json', {})
        with self.assertRaises(ValueError):
            agy.verify_uninvoked(self.m)

    def test_uninvoked_session_requires_matching_checkpoint(self):
        self.event('SessionStart')
        self.callback('status', dict(self.payload, agent_state='idle'))
        self.worker.finish()
        self.assertEqual(agy.verify_uninvoked(self.m)['conversation_id'], self.root)
        case.private_write(self.directory, 'agy-history.json', {'root': self.root, 'files': {self.root: None}})
        with self.assertRaises(ValueError):
            agy.verify_uninvoked(self.m)

    def test_unsettled_stop_cannot_be_handed_back_as_uninvoked(self):
        self.event('SessionStart')
        self.callback('status', dict(self.payload, agent_state='idle'))
        self.event('Stop', fullyIdle=False)
        self.worker.finish()
        self.assertIsNone(agy.verify_uninvoked(self.m))
        self.assertTrue(self.worker.proof['invalid'])

    def test_stale_session_cannot_be_handed_back_as_uninvoked(self):
        self.callback('status', dict(self.payload, conversation_id='', session_id='', transcript_path='', agent_state='idle'))
        self.worker.observed -= agy.MAX_AGE + 1
        self.worker.finish()
        self.assertIsNone(agy.verify_uninvoked(self.m))
        self.assertTrue(self.worker.proof['invalid'])

    def test_mcp_seen_without_invocation_is_not_a_pre_mcp_stop(self):
        self.callback('status', dict(self.payload, conversation_id='', session_id='', transcript_path='', agent_state='idle'))
        self.callback('mcp')
        self.worker.finish()
        self.assertIsNone(agy.verify_uninvoked(self.m))
        self.assertTrue(self.worker.proof['invalid'])

    def test_long_idle_live_challenge_does_not_refresh_action_authority(self):
        self.start()
        self.event('Stop', fullyIdle=True)
        self.callback('status', dict(self.payload, agent_state='idle'))
        self.worker.observed -= 86400
        before = self.worker.observed
        self.m.update(state='ready', conversation_id=self.root, session_file=str(self.file),
                      native_identity=self.identity, start_acknowledged=True)
        with wire.listener(self.m['launch_id']) as server, ThreadPoolExecutor(1) as pool:
            def live(state='done', **kwargs):
                future = pool.submit(wire.serve_one, server, self.worker)
                try:
                    return agy.live(self.m, dict(self.row, status={'state': state}), **kwargs)
                finally:
                    future.result()

            for state in ('idle', 'done'):
                result = live(state)
                self.assertEqual((result['status'], result['turn'], result['conversation_id']), ('idle', 1, self.root))
            for state in ('blocked', 'working', 'error'):
                with self.subTest(state=state), self.assertRaises(ValueError):
                    live(state)
            with patch.dict(self.m, start_acknowledged=False), self.assertRaises(ValueError):
                live()
            with patch.dict(os.environ, self.env), patch.object(team_revival, '_caller_pid', return_value=True), \
                    self.assertRaises(ValueError):
                live(caller=True)
            with patch.object(launch, '_process_start', side_effect=['fixture', 'dead']), self.assertRaises(ValueError):
                live()
            self.assertEqual(self.worker.observed, before)
            self.assertEqual(self.event('PreInvocation'), {'waiting': True})
            call = {'id': 'late', 'name': 'read_file', 'args': {'Path': 'fixture'}}
            self.assertEqual(self.event('PreToolUse', toolCall=call, stepIdx=1)['decision'], 'deny')
            self.callback('status', self.payload)
            self.assertEqual(self.event('PreInvocation'), {})
            self.assertEqual(live('working')['status'], 'working')

    def test_idle_requires_unchanged_root_stop_and_no_pending_activity(self):
        self.start()
        idle = dict(self.payload, agent_state='idle')
        self.callback('status', idle)
        self.worker.observed -= agy.MAX_AGE + 1
        with self.assertRaises(ValueError):
            self.worker.observe()
        self.event('Stop', fullyIdle=True)
        self.assertEqual(self.worker.observe()['status'], 'idle')
        for change in (dict(tool_confirmation_pending=True), dict(pending_input_count=1), dict(task_count=1),
                       dict(subagents=[{'status': 'running'}]), dict(agent_state='error')):
            self.callback('status', idle | change)
            self.worker.observed -= agy.MAX_AGE + 1
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.worker.observe()
        self.callback('status', idle)
        self.worker.observed -= agy.MAX_AGE + 1
        with self.file.open('a') as stream:
            stream.write('new activity without a hook\n')
        with self.assertRaises(ValueError):
            self.worker.observe()

    def test_stale_status_dead_mcp_and_replaced_transcript_do_not_prove_liveness(self):
        self.start()
        self.worker.observe()
        self.worker.observed -= agy.MAX_AGE + 1
        with self.assertRaises(ValueError):
            self.worker.observe()
        self.callback('status', self.payload)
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
        data = dict(self.hook, hookEventName='SessionStart', workspacePaths=[str(self.profile)])
        with patch.object(wire, 'parent', return_value=999):
            self.refused_callback('SessionStart', data)
        self.assertNotIn('invalid', case.private_read(self.directory, agy._record_name(self.m)))
        self.refused_callback('SessionStart', data)
        proof = case.private_read(self.directory, agy._record_name(self.m))
        self.assertIs(proof['invalid'], True)
        self.assertIn('SessionStart', proof['reason'])
        self.assertIn('workspace paths', proof['reason'])
        self.assertNotIn(str(self.profile), proof['reason'])
        self.assertNotIn(self.hook['lastUserInput'], proof['reason'])

    def test_callback_conflict_is_sticky_even_if_original_conversation_returns(self):
        self.start()
        fork = uid()
        data = dict(self.payload, conversation_id=fork, session_id=fork, transcript_path=str(agy._transcript(self.m, fork)))
        self.refused_callback('status', data)
        with self.assertRaises(ValueError):
            self.callback('status', self.payload)
        self.worker.finish()
        proof = case.private_read(self.directory, agy._record_name(self.m))
        self.assertIs(proof['invalid'], True)
        self.assertIn('status', proof['reason'])
        self.assertIn('root conversation', proof['reason'])
        for secret in (self.payload['email'], self.m['agy_token'], fork, self.root, str(self.profile)):
            self.assertNotIn(secret, proof['reason'])

    def test_incomplete_initial_status_is_bounded_and_cannot_refresh_identity(self):
        self.event('SessionStart')
        self.callback('mcp')
        pending_mode = dict(self.payload, agent_state='idle')
        del pending_mode['cycle_mode']
        self.callback('status', pending_mode)
        self.assertTrue(self.event('PreInvocation')['waiting'])
        self.account.assert_not_called()
        partial = dict(self.payload, transcript_path='')
        self.callback('status', partial)
        self.assertTrue(self.event('PreInvocation')['waiting'])
        self.account.assert_not_called()
        self.assertEqual(self.worker.observed, 0)
        self.callback('status', self.payload)
        self.event('PreInvocation')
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
        with self.assertRaises(ValueError):
            self.event('PreInvocation', rootConversationId=uid())

    def relay(self, intent='intent'):
        from tools import fleet_routes
        (self.home / 'runtime').mkdir(mode=0o700)
        self.start()
        self.event('Stop', fullyIdle=True)
        self.callback('status', dict(self.payload, agent_state='idle'))
        request = uid()
        sender = dict(machine_id='fake', project_id=uid(), session_id=uid(), terminal='t1', role='leader', cwd=self.m['cwd'])
        target = dict(machine_id='fake', project_id=self.m['project_id'], session_id=self.m['session_id'],
                      terminal='t2', conversation_id=self.root, created_ms=1234, cwd=self.m['cwd'], **self.identity,
                      activity=dict(foreground_pid=os.getpid(), status='idle', turn=self.worker.turn))
        def rpc(op, **params):
            if op == 'terminal.get':
                return dict(self.row, status={'state':'idle'})
            self.assertEqual(op, 'terminal.send')
            self.event('PreInvocation', lastUserInput=params['text'])
            raise TimeoutError('lost Herdr reply after native input')
        with patch.dict(os.environ, MAVEN_HOME=str(self.home)):
            result = fleet_routes._agy_send(rpc, sender, target, self.directory, request, intent, 'Check the result.')
        self.assertEqual(result['status'], 'received')
        return request

    def test_only_exact_next_root_invocation_acknowledges_a_herdr_message(self):
        self.relay()
        self.assertEqual(self.worker.observe()['status'], 'working')

    def test_stopped_launch_correlates_only_one_received_followup_without_storing_prompt(self):
        request = self.relay('a' * 64)
        self.stop()
        proof = case.private_read(self.directory, agy._record_name(self.m))
        self.assertEqual(proof['routine_handback'], {'request_id':request, 'intent':'a' * 64, 'settled_turn':2})
        self.assertNotIn('Check the result.', json.dumps(proof))

    def test_intervening_or_missing_native_input_prevents_routine_handback(self):
        self.relay('a' * 64)
        self.event('PreInvocation', lastUserInput='Additional owner request')
        self.event('PreInvocation', lastUserInput=None)
        self.stop()
        proof = case.private_read(self.directory, agy._record_name(self.m))
        self.assertNotIn('routine_handback', proof)
        self.assertNotIn('Additional owner request', json.dumps(proof))

    def test_ready_turn_settles_only_after_stop_and_native_idle(self):
        self.start()
        self.assertEqual(self.worker.observe()['turn'], 0)
        self.callback('status', dict(self.payload, tool_confirmation_pending=True))
        self.assertEqual(self.worker.observe()['status'], 'blocked')
        self.callback('status', dict(self.payload, agent_state='idle'))
        self.assertEqual(self.worker.observe()['status'], 'working')
        self.event('Stop', fullyIdle=True)
        self.assertEqual(self.worker.observe()['turn'], 1)
        self.assertEqual(self.worker.observe()['status'], 'idle')
        self.callback('status', dict(self.payload, agent_state='idle', pending_input_count=1))
        self.assertEqual(self.worker.observe()['status'], 'working')

    def test_upgrade_keeps_original_peer_for_followup_and_uses_current_target_for_history_and_resume(self):
        from tools import fleet_agy_history as history
        lookup = Path(self.route['executable'])
        original = lookup.rename(self.profile/'previous-agy')
        lookup.symlink_to(original)
        self.worker.proof['native']['executable'] = str(original)
        case.private_write(self.directory, agy._record_name(self.m), self.worker.proof)
        self.start()
        self.event('Stop', fullyIdle=True)
        updated = self.profile/'updated-agy'
        updated.write_bytes(b'new installation')
        updated.chmod(0o700)
        lookup.unlink()
        lookup.symlink_to(updated)
        original.unlink()
        self.callback('status', dict(self.payload, version='new-release', agent_state='idle'))
        with patch.object(wire, 'request', return_value=self.worker.observe()):
            self.assertEqual(agy.live(self.m, self.row)['conversation_id'], self.root)
        self.native.assert_called_with(self.child.pid, os.getpid(), str(original))
        self.assertEqual(self.event('PreInvocation', lastUserInput='Follow up.'), {})
        self.native.assert_called_with(self.child.pid, os.getpid(), str(original))
        self.stop()
        retained = agy.verify_record(self.m)
        # A retained pre-upgrade manifest may name a resolved target which no longer exists.
        m = dict(self.m, **retained, worker_agy=str(original), prior_launch={'launch_id': self.m['launch_id']}, launch_id=uid())
        result = subprocess.CompletedProcess([], 0, b'Saved conversations: 0\n', b'')
        with patch.object(subprocess, 'run', return_value=result) as probe:
            self.assertEqual(history._inventory(dict(self.m, worker_agy=str(original))), {})
            self.assertEqual(probe.call_args.args[0][0], str(updated))
            self.assertEqual(probe.call_args.kwargs['env']['HOME'], str(self.profile))
        agy.prepare(self.directory, m, self.path, resume=True)
        argv = m['launch_argv']
        self.assertEqual(argv[argv.index('run') + 2], str(lookup))
        self.assertEqual(argv[argv.index('--conversation') + 1], self.root)

    def test_replacement_must_still_be_an_owner_controlled_executable(self):
        from tools import fleet_agy_history as history
        self.start()
        lookup = Path(self.route['executable'])
        replacement = self.profile/'replacement'
        replacement.write_bytes(b'atomic upgrade')
        replacement.chmod(0o700)
        replacement.replace(lookup)
        self.assertEqual(self.event('PreInvocation'), {})
        for mode in (0o600, 0o722, 0o4700):
            lookup.chmod(mode)
            with self.subTest(mode=mode), patch.object(subprocess, 'run') as probe:
                with self.assertRaises(ValueError):
                    history._inventory(self.m)
                probe.assert_not_called()
                with self.assertRaises(ValueError):
                    self.event('PreInvocation')

    def test_stopped_proof_rejects_checkpoint_rollback(self):
        self.start()
        earlier = case.private_read(self.directory, 'agy-history.json')
        self.stop()
        self.assertEqual(agy.verify_record(self.m)['session_file'], str(self.file))
        with self.assertRaises(ValueError):
            agy.verify_record(dict(self.m, terminal_created_at=9999))
        case.private_write(self.directory, 'agy-history.json', earlier)
        with self.assertRaisesRegex(ValueError, 'checkpoint'):
            agy.verify_record(self.m)

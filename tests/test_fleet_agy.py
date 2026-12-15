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
        self.enterContext(patch.dict(os.environ, HOME=str(root), HC_SESSION='fixture', HC_SOCKET=str(root/'hc.sock')))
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
                          provider='google', account='synthetic', version='1.5.22', pool='normal', id='fixture', proof='a'*64)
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
        proof = dict(identity=self.identity, native=dict(pid=12345, start='child'), launch_id=m['launch_id'],
                     terminal_created_at=m['terminal_created_at'],
                     terminal='t2', session_id=m['session_id'], token_sha256=hashlib.sha256(m['agy_token'].encode()).hexdigest(),
                     binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest())
        self.child = SimpleNamespace(pid=12345, poll=lambda: None, returncode=0)
        self.enterContext(patch('tools.fleet_catalog.agy_status_model', return_value='test-model'))
        self.worker = Worker(self.directory, m, self.child, proof)
        case.private_create(self.directory, agy._record_name(m), proof)
        self.env = dict(agy.environment(self.directory, m, self.path), HC_TERMINAL_ID='t2')
        self.payload = dict(cwd=m['cwd'], conversation_id=self.root, session_id=self.root, transcript_path=str(self.file),
                            product='antigravity', version='v1.5.22', workspace={'current_dir': m['cwd'], 'project_dir': m['cwd']},
                            model={'id': 'test-model', 'display_name': 'Test model', 'effort': 'high'}, agent_state='working',
                            email='SYNTHETIC@example.invalid', plan_tier='Ultra', sandbox={'enabled': False})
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
        self.assertEqual(settings['toolPermission'], 'strict')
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
        spawn.return_value = SimpleNamespace(pid=12345, poll=lambda: 1, returncode=1)
        self.assertEqual(run(args), 1)
        self.assertEqual(spawn.call_args.args[0], args[1:])
        child = spawn.call_args.kwargs['env']
        self.assertNotIn('MAVEN_AGY_HERDR_HOME', child)
        self.assertEqual(child['HOME'], str(self.profile))
        self.assertEqual(child['HC_SESSION'], 'fixture')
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
        case.private_create(self.cli, settings.name, {'theme': 'personal', 'statusLine': {'enabled': False}})
        original = settings.read_bytes()
        agy.prepare(self.directory, self.m, self.path)
        self.assertEqual(settings.read_bytes(), original)
        for conflict in ({'permissions': {'allow': ['*']}}, {'modelProvider': 'other'}, {'agentMode': 'auto'},
                         {'toolPermission': 'auto'}, {'enableTerminalSandbox': True}):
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
        with self.assertRaises(ValueError):
            agy.live(m, self.row)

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

    def test_native_process_must_be_in_original_foreground_group_and_tty(self):
        child = '111 ttys004 111 111 stamp'
        with patch.object(wire, '_fields') as fields, patch.object(wire, 'executable', return_value='/native/agy'):
            fields.side_effect = [child, 'ttys004 111 111']
            self.assertEqual(self.native_process(112, 111, '/native/agy'), 'stamp')
            for changed in ('ttys005 111 111', 'ttys004 222 222', 'ttys004 111 222'):
                fields.side_effect = [child, changed]
                with self.assertRaises(ValueError):
                    self.native_process(112, 111, '/native/agy')

    def test_only_one_pinned_native_bridge_can_parent_hooks_and_mcp(self):
        self.parent.side_effect = {12346: 789, 789: self.child.pid}.__getitem__
        with patch.object(wire, 'executable', return_value='/some/other/language_server') as exe:
            with self.assertRaises(ValueError):
                self.callback('mcp')
            exe.return_value = self.m['worker_agy']
            self.callback('mcp')
            self.event('SessionStart')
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

    def test_callback_conflict_is_sticky_even_if_original_conversation_returns(self):
        self.start()
        fork = uid()
        data = dict(self.payload, conversation_id=fork, session_id=fork, transcript_path=str(agy._transcript(self.m, fork)))
        envelope = dict(payload=data, terminal='t2', role='worker', directory=str(self.directory), home=str(self.profile),
                        installation=str(self.home))
        with wire.listener(self.m['launch_id']) as server, ThreadPoolExecutor(1) as pool:
            future = pool.submit(wire.serve_one, server, self.worker)
            with self.assertRaises(ValueError):
                wire.request(os.getpid(), self.m['launch_id'], self.m['agy_token'], 'status', envelope)
            future.result()
        with self.assertRaises(ValueError):
            self.callback('status', self.payload)
        self.assertTrue(case.private_read(self.directory, agy._record_name(self.m))['invalid'])

    def test_native_identity_mode_and_workspace_drift_refused(self):
        self.start()
        for change in ({'email': 'other@example.invalid'}, {'plan_tier': 'Pro'}, {'cycle_mode': 'auto'},
                       {'model': {'id': 'test-model', 'effort': 'low'}}, {'model': {'id': 'other', 'effort': 'high'}},
                       {'session_id': uid()}, {'version': '1.5.21'}, {'sandbox': {'enabled': True}},
                       {'cwd': str(self.profile)}, {'transcript_path': str(self.profile)}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.callback('status', self.payload | change)
        with self.assertRaises(ValueError):
            self.event('PreInvocation', rootConversationId=uid())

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

    def test_stopped_proof_rejects_checkpoint_rollback_and_binary_replacement(self):
        self.start()
        earlier = case.private_read(self.directory, 'agy-history.json')
        self.stop()
        self.assertEqual(agy.verify_record(self.m)['session_file'], str(self.file))
        case.private_write(self.directory, 'agy-history.json', earlier)
        with self.assertRaisesRegex(ValueError, 'checkpoint'):
            agy.verify_record(self.m)
        Path(self.m['worker_agy']).write_text('changed')
        with self.assertRaises(ValueError):
            agy.native_environment(self.m)

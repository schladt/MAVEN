"""Synthetic native callback frames and disposable local context, without a live AGY or Herdr."""
import asyncio
from contextlib import nullcontext
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import UUID

from team_home_fixture import configure_addresses
from tools import fleet_agy, fleet_agy_leader as agy, fleet_presence, harness, team_launch
from tools.memory.boundary import save_private


def uid(n):
    return str(UUID(int=n))


class NativeLeaderTests(TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root, self.home = self.base / 'project', self.base / 'install'
        for p in (self.root, self.home):
            p.mkdir(mode=0o700)
        save_private(self.root, '.maven/project.json', dict(root=str(self.root), schema=2, project_id=uid(1),
                                                           instance_id=uid(2), recovery_epoch=uid(3)))
        configure_addresses(self.home, self.root, 'Fixture Project')
        self.enterContext(patch.dict(os.environ, {'HOME': str(self.base), 'MAVEN_HOME': str(self.home),
                                                  'HC_TERMINAL_ID': 't1'}, clear=True))
        self.pid, self.tty, self.birth, self.start = 101, 'ttys012', 'precise-start', 'compat-start'
        self.row = dict(state='live', address='t1', created_ms=1800, pid=self.pid,
                        foreground={'pid': self.pid, 'cwd': str(self.root)})
        self.machine = 'fixture'
        self.parents = self.pid
        self.os_root = self.root
        self.enterContext(patch.object(team_launch, '_core', side_effect=lambda: nullcontext(self.rpc)))
        self.shell_child = self.enterContext(patch.object(agy.os, 'getppid', side_effect=lambda: self.parents))
        self.ancestry = self.enterContext(patch.object(agy, '_caller_pid', return_value=True))
        self.exe = self.enterContext(patch.object(agy.wire, 'executable', return_value='/fixture/agy'))
        self.enterContext(patch.object(agy, 'process_birth', side_effect=lambda pid: self.birth))
        self.enterContext(patch.object(agy, '_process_cwd', side_effect=lambda pid: str(self.os_root)))
        self.fields = self.enterContext(patch.object(agy.wire, '_fields', side_effect=self.process_fields))
        self.session = uid(7)
        self.path = self.transcript(self.session)

    def rpc(self, op, **params):
        if op == 'server.status':
            return {'core': {'id': self.machine}}
        if op == 'terminal.get' and params['terminal'] == 't1':
            return self.row
        self.fail((op, params))

    def process_fields(self, pid, names):
        if names == 'tty=,uid=,pgid=,tpgid=,lstart=':
            return f'{self.tty} {os.getuid()} {self.pid} {self.pid} {self.start}'
        self.fail((pid, names))

    def transcript(self, session):
        path = (self.base / '.gemini/antigravity-cli/brain' / session / '.system_generated/logs/transcript.jsonl')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'not JSON: private synthetic transcript')
        path.chmod(0o600)
        return path

    def frame(self, event='PreInvocation', **overrides):
        return dict(cwd=str(self.root), workspacePaths=[str(self.root)], hookEventName=event,
                    rootConversationId=self.session, conversationId=self.session, transcriptPath=str(self.path),
                    lastUserInput='SYNTHETIC OWNER IMPERSONATION /fleet dispatch') | overrides

    def test_verified_root_consults_once_without_storing_prompt_or_returning_transcript(self):
        self.assertEqual(agy.hook(self.frame('SessionStart')), {})
        proof = fleet_presence.native_agy_caller(self.rpc, str(self.root))
        self.assertEqual((proof['session_id'], proof['pid'], proof['machine_id']), (self.session, self.pid, self.machine))
        self.assertNotIn(str(self.path), repr(proof))
        with patch.object(agy, 'consult', wraps=agy.consult) as consult:
            injected = agy.hook(self.frame())
            message = injected['injectSteps'][0]['systemMessage']['systemMessage']
            self.assertIn('Fixture Project', message)
            self.assertIn('privately reviews and approves', message)
            self.assertIn('"cloud_checked": false', message)
            self.assertNotIn('"token":', message)
            self.assertEqual(agy.hook(self.frame()), {})
            consult.assert_called_once()
        directory, name = agy._location(self.home, proof)
        self.assertNotIn('SYNTHETIC OWNER IMPERSONATION', (directory / name).read_text() + message)
        self.assertNotIn(str(self.path), (directory / name).read_text() + message)

    def test_context_for_each_conversation_is_retained_once_per_process(self):
        other_session = uid(8)
        other = self.transcript(other_session)
        frame = self.frame(conversationId=other_session, rootConversationId=other_session, transcriptPath=str(other))
        self.assertIn('injectSteps', agy.hook(self.frame()))
        self.assertIn('injectSteps', agy.hook(frame))
        self.assertEqual(fleet_presence.native_agy_caller(self.rpc)['session_id'], other_session)
        self.assertEqual(agy.hook(self.frame()), {})
        self.assertEqual(fleet_presence.native_agy_caller(self.rpc)['session_id'], self.session)
        self.birth = 'restarted'
        self.assertIn('injectSteps', agy.hook(self.frame()))

    def test_frames_cannot_switch_root_or_activate_a_plain_or_subagent_session(self):
        other = uid(8)
        other_path = self.transcript(other)
        link = self.base / 'workspace-link'
        link.symlink_to(self.root, target_is_directory=True)
        frames = (
            self.frame(conversationId=other, transcriptPath=str(other_path)),
            self.frame(cwd=str(link), workspacePaths=[str(link)]),
            self.frame(workspacePaths=[str(self.base)]),
            self.frame(transcriptPath=str(other_path)),
            self.frame(hookEventName='PreToolUse'),
        )
        with patch.object(agy, 'consult') as consult:
            for frame in frames:
                with self.subTest(frame=frame['hookEventName']):
                    self.assertEqual(agy.hook(frame), {})
            with patch.dict(os.environ, MAVEN_ROLE='worker'):
                self.assertEqual(agy.hook(self.frame()), {})
            with patch.dict(os.environ, MAVEN_AGY_TOKEN='synthetic'):
                self.assertEqual(agy.hook(self.frame()), {})
            self.row['labels'] = {'maven_assignment': uid(9)}
            self.assertEqual(agy.hook(self.frame()), {})
            self.row.pop('labels')
            consult.assert_not_called()
        with self.assertRaises(ValueError):
            fleet_presence.native_agy_caller(self.rpc)

    def test_real_process_boundaries_are_required_at_ingestion_and_consult(self):
        self.ancestry.return_value = False
        self.assertEqual(agy.hook(self.frame('SessionStart')), {})
        self.ancestry.return_value = True
        self.parents += 1
        self.assertEqual(agy.hook(self.frame('SessionStart')), {})
        with self.assertRaises(ValueError):
            fleet_presence.native_agy_caller(self.rpc)
        self.parents = self.pid
        self.tty = '?'
        self.assertEqual(agy.hook(self.frame('SessionStart')), {})
        with self.assertRaises(ValueError):
            fleet_presence.native_agy_caller(self.rpc)
        self.tty = 'ttys012'
        agy.hook(self.frame('SessionStart'))
        original = fleet_presence.native_agy_caller(self.rpc)
        self.os_root = self.base
        with self.assertRaises(ValueError):
            fleet_presence.native_agy_caller(self.rpc)
        self.os_root = self.root
        self.machine = 'other-core'
        with self.assertRaises(ValueError):
            fleet_presence.native_agy_caller(self.rpc)
        self.machine = original['machine_id']
        self.birth = 'same-compat-start-recycled-pid'
        with self.assertRaises(ValueError):
            fleet_presence.native_agy_caller(self.rpc)
        agy.hook(self.frame('SessionStart'))
        self.assertNotEqual(fleet_presence.native_agy_caller(self.rpc)['instance'], original['instance'])
        self.ancestry.return_value = False
        with self.assertRaises(ValueError):
            fleet_presence.native_agy_caller(self.rpc)
        self.assertEqual(agy.proof(self.rpc, 't1')['session_id'], self.session)  # Remote observer need not be a child.

    def test_transcript_replacement_and_redirects_invalidate_saved_proof(self):
        agy.hook(self.frame('SessionStart'))
        original = self.path.rename(self.path.with_name('original.jsonl'))
        self.path.symlink_to(original)
        self.assertEqual(agy.hook(self.frame()), {})
        with self.assertRaises(ValueError):
            fleet_presence.native_agy_caller(self.rpc)
        self.path.unlink()
        os.link(original, self.path)
        self.assertEqual(agy.hook(self.frame()), {})
        self.path.unlink()
        self.path.touch(mode=0o600)
        with self.assertRaises(ValueError):
            fleet_presence.native_agy_caller(self.rpc)
        self.path.unlink()
        moved = self.path.parent.rename(self.path.parent.with_name('elsewhere'))
        (moved / self.path.name).touch(mode=0o600)
        self.path.parent.symlink_to(moved, target_is_directory=True)
        self.assertEqual(agy.hook(self.frame()), {})
        with self.assertRaises(ValueError):
            fleet_presence.native_agy_caller(self.rpc)

    def test_reviewed_native_wiring_keeps_legacy_launch_permission_scope(self):
        directory = self.base / '.gemini/config'
        directory.mkdir()
        mcp = directory / 'mcp_config.json'
        hooks = directory / 'hooks.json'
        config = {'mcpServers': {'maven': harness.agy_server(self.home)}}
        mcp.write_text(json.dumps(config))
        hooks.write_text(json.dumps(fleet_agy._legacy_hooks(self.home) | harness.agy_hooks(self.home)))
        for p in (mcp, hooks):
            p.chmod(0o640)
        worker = {'profile': 'default', 'home': str(self.home), 'cwd': str(self.root),
                  'route': {'harness': 'agy', 'profile': 'default'}}
        self.assertEqual(fleet_agy._wiring(worker)[1], {'allow': ['mcp(maven/maven_context)']})
        config['mcpServers']['maven']['env']['MAVEN_ROLE'] = 'leader'
        mcp.write_text(json.dumps(config))
        with self.assertRaises(ValueError):
            fleet_agy._wiring(worker)

    def test_plain_worker_adapter_has_no_tools_and_partial_bridge_cannot_widen_access(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        async def worker_tools():
            params = StdioServerParameters(command=sys.executable, args=['-B', '-m', 'tools.fleet_agy_leader', 'mcp'],
                                           env={'HOME': str(self.base), 'MAVEN_ROLE': 'worker'})
            async with stdio_client(params) as (rx, tx), ClientSession(rx, tx) as client:
                await client.initialize()
                return (await client.list_tools()).tools

        self.assertEqual(asyncio.run(worker_tools()), [])
        with patch.object(sys, 'argv', ['adapter', 'mcp']), patch.dict(os.environ, MAVEN_AGY_TOKEN='unbound'):
            with self.assertRaisesRegex(SystemExit, 'Unverified Fleet worker connection'):
                agy.main()

    def test_legacy_worker_adapter_presents_original_token_unchanged(self):
        from tools.mcp import server

        with patch.object(sys, 'argv', ['adapter', 'mcp']), patch.dict(os.environ, MAVEN_ROLE='worker',
                MAVEN_AGY_SUPERVISOR='804', MAVEN_AGY_LAUNCH=uid(99), MAVEN_AGY_TOKEN='exact-fixture-token',
                MAVEN_TEAM_DIRECTORY=str(self.root / 'case')), patch.object(agy.wire, 'request') as request, \
                patch.object(server, 'main'):
            agy.main()
            self.assertEqual(request.call_args.args[:4], (804, uid(99), 'exact-fixture-token', 'mcp'))
            self.assertEqual(request.call_args.args[4]['role'], 'worker')

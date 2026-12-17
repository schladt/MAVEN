"""Synthetic Herdr terminals and native installations; no live harnesses or providers."""
from contextlib import contextmanager
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from team_home_fixture import configure_addresses
from tools import fleet_agy, fleet_plain, team_case as case, team_launch as launch
from tools.memory.boundary import save_private
from tools.reconcile import local_write
from tools.turn_memory import LocalApplication


def uid():
    return str(uuid4())


class PlainWorkerTests(TestCase):
    def setUp(self):
        self.profile_home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.cwd = self.profile_home / 'my workspace'
        self.home = self.profile_home / 'maven'
        self.cwd.mkdir(mode=0o700)
        self.home.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, HOME=str(self.profile_home), MAVEN_HOME=str(self.home),
                                     MAVEN_ROLE='leader', PI_CONFIG_DIR='.omp', PI_CODING_AGENT_DIR=''))
        for key in ('MAVEN_TEAM_DIRECTORY', 'MAVEN_MCP_TEAM_DIRECTORY', 'MAVEN_SYNC_ROOTS'):
            os.environ.pop(key, None)
        self.project = uid()
        save_private(self.cwd, '.maven/project.json', dict(schema=2, root=str(self.cwd), project_id=self.project,
                                                         instance_id=uid(), recovery_epoch=uid()))
        configure_addresses(self.home, self.cwd, 'test')
        self.binary = self.profile_home / 'cli'
        self.binary.write_bytes(b'fixture executable, never started')
        self.binary.chmod(0o700)
        self.cli_dir = self.profile_home / '.gemini/antigravity-cli'
        self.cli_dir.mkdir(mode=0o700, parents=True)
        self.brief = 'Private synthetic assignment: produce 4167 + 3 in result.txt.'
        self.brief_path = self.profile_home / 'input.txt'
        case.private_write_bytes(self.profile_home, self.brief_path.name, self.brief.encode())
        self.enterContext(patch.object(launch, '_core', self.core))
        self.enterContext(patch.object(launch, '_launch_leader'))
        self.enterContext(patch.object(launch.team_placement, 'plan', return_value=None))
        self.start_time = self.enterContext(patch.object(launch, '_process_start', return_value='test process generation'))
        self.enterContext(patch.object(fleet_plain, 'process_executable', return_value=str(self.binary)))
        self.row = None
        self.runs = []
        self.lose_receipt = False

    @contextmanager
    def core(self, expected):
        self.assertEqual(expected, 'local-core')
        yield self.call

    def call(self, method, **params):
        if method == 'terminal.run':
            self.runs.append(params)
            self.row = dict(state='live', address='t2', created_ms=1234, pid=2468, turn=0,
                            foreground={'pid': 2468, 'cwd': params['cwd']},
                            **{k: params[k] for k in ('name', 'argv', 'labels', 'cwd')})
            if self.lose_receipt:
                raise launch.CoreError('lost_transport')
            return self.row
        if method == 'terminal.get':
            if self.row is not None and self.row['address'] == params['terminal']:
                return self.row
            raise launch.CoreError('not_found')
        if method == 'terminal.list':
            return {'terminals': [self.row] if self.row and self.row['labels'] == params['labels'] else []}
        raise AssertionError(f'Unexpected core request: {method}')

    def args(self, harness='omp', permissions='safe'):
        app = LocalApplication()
        try:
            with app.local(self.cwd, project_id=self.project, exclusive=True) as store:
                token = store.context_view(active=False, nexus=False)['token']
                task = local_write(store, token, 'task', dict(title='Synthetic assignment', state='open', added_on='2026-12-16'),
                                   'Disposable fixture')
        finally:
            app.close()
        route = dict(id='worker', harness=harness, profile='work', executable=str(self.binary), effort='high',
                     model='openai-codex/fixture' if harness == 'omp' else 'gemini-fixture')
        return SimpleNamespace(cwd=str(self.cwd), project=self.project, assignment=task['id'],
                               machine='local-core', nickname='mac', profile='work', brief_file=self.brief_path,
                               managed=True, plain_worker=True, worker_permissions=permissions, wait_seconds=0, route=route)

    def test_lost_launch_receipt_recovers_original_without_replaying_or_inventing_start(self):
        args = self.args()
        self.lose_receipt = True
        result = launch.spawn(args)
        directory = Path(result['directory'])
        self.assertEqual((result['status'], result['terminal'], result['terminal_turn']), ('hold', 't2', 0))
        self.assertFalse(result['start_acknowledged'])
        self.assertEqual(len(self.runs), 1)
        self.assertNotIn(self.brief, repr(self.runs[0]))
        self.assertEqual(self.runs[0]['cwd'], str(self.cwd))
        self.assertEqual(self.runs[0]['env']['MAVEN_ROLE'], 'worker')
        argv = self.runs[0]['argv']
        self.assertIn('@' + str(directory / 'brief.md'), argv)
        self.assertIn('--no-tools', argv)
        self.assertNotIn('--approval-mode', argv)  # Native OMP policy is the owner's choice.
        self.assertNotIn('hello', ' '.join(argv))
        self.assertEqual(case.private_bytes(directory, 'brief.md', 65536).decode(), self.brief)
        self.row.update(status={'state': 'blocked', 'kind': 'permission'}, turn=0)
        trust = launch.status(SimpleNamespace(directory=directory))
        self.assertEqual((trust['status'], trust['terminal_status'], trust['start_acknowledged']), ('hold', 'blocked', False))
        self.row.update(status={'state': 'done'}, turn=1)
        ready = launch.spawn(args)
        self.assertEqual((ready['status'], ready['terminal_turn'], ready['start_acknowledged']), ('ready', 1, True))
        self.assertEqual(ready['native_identity'], dict(pid=2468, start='test process generation', instance=ready['launch_id']))
        self.assertEqual(len(self.runs), 1)
        self.start_time.return_value = 'not the original process'
        self.assertEqual(launch.status(SimpleNamespace(directory=directory))['status'], 'hold')
        self.row.update(created_ms=2345)
        with self.assertRaisesRegex(ValueError, 'terminal identity changed'):
            launch.observe_terminal_row(case.load_case(directory))

    def test_early_native_exit_reports_exact_outcome_without_a_start(self):
        started = launch.spawn(self.args('agy'))
        directory = Path(started['directory'])
        self.row.update(state='finished', status=None, turn=0, finished_ms=9876, exit_code=7, signal=None)
        result = launch.status(SimpleNamespace(directory=directory))
        self.assertEqual((result['status'], result['terminal_state'], result['finished_ms'], result['exit_code']),
                         ('finished', 'finished', 9876, 7))
        self.assertFalse(result['start_acknowledged'])
        self.assertEqual(case.load_case(directory)['state'], 'launched')
        self.assertEqual(len(self.runs), 1)

    def test_agy_permissions_are_session_only_without_widening_native_rules(self):
        settings = {'agentMode': 'auto', 'enableTerminalSandbox': True, 'useG1Credits': True,
                    'permissions': {'ask': ['run_command(git *)'], 'deny': ['run_command(rm *)']}}
        case.private_write(self.cli_dir, 'settings.json', settings)
        for permissions, expected in [('safe', ('', 'request-review', True)),
                                      ('auto', ('auto', 'proceed-in-sandbox', True)),
                                      ('yolo', ('auto', 'always-proceed', False))]:
            with self.subTest(permissions=permissions):
                result = launch.spawn(self.args('agy', permissions))
                launch_args = self.runs[-1]['argv']
                overlay = Path(launch_args[launch_args.index('--settings') + 1])
                self.assertEqual(overlay.parent, Path(result['directory']))
                session = case.private_read(overlay.parent, overlay.name)
                self.assertEqual(tuple(session[k] for k in ('agentMode', 'toolPermission', 'enableTerminalSandbox')), expected)
                self.assertIs(session['useG1Credits'], False)
                self.assertIs(session['allowNonWorkspaceAccess'], permissions == 'yolo')
                self.assertEqual(session['artifactReviewPolicy'], 'always-proceed' if permissions == 'yolo' else 'asks-for-review')
                if permissions == 'safe':
                    self.assertNotIn('--mode', launch_args)
                else:
                    self.assertEqual(launch_args[launch_args.index('--mode') + 1], 'auto')
                self.assertTrue({'permissions', 'trustedWorkspaces', 'modelProvider'}.isdisjoint(session))
                self.assertNotIn('--dangerously-skip-permissions', launch_args)
                self.assertNotIn('--sandbox', launch_args)
                self.assertNotIn(self.brief, repr(launch_args))
                self.assertIn(str((overlay.parent / 'brief.md').relative_to(self.cwd)), launch_args[-1])
        self.assertEqual(case.private_read(self.cli_dir, 'settings.json'), settings)

    def test_agy_preserves_dormant_historical_bridge_and_unrelated_native_config(self):
        config = self.profile_home / '.gemini/config'
        config.mkdir(mode=0o700)
        legacy = fleet_agy.configuration(self.home)['mcp_config.json']
        legacy['mcpServers']['unrelated'] = {'command': '/test/native-server'}
        case.private_write(config, 'mcp_config.json', legacy)
        hooks = fleet_agy._legacy_hooks(self.home) | {'unrelated': {'SessionStart': []}}
        case.private_write(config, 'hooks.json', hooks)
        result = launch.spawn(self.args('agy'))
        self.assertEqual(result['state'], 'launched')
        self.assertEqual(len(self.runs), 1)
        self.assertNotIn('MAVEN_AGY_TOKEN', self.runs[0]['env'])
        self.assertNotIn('tools.fleet_agy', ' '.join(self.runs[0]['argv']))
        self.assertEqual(case.private_read(config, 'mcp_config.json'), legacy)
        self.assertEqual(case.private_read(config, 'hooks.json'), hooks)

    def test_agy_holds_for_modified_fleet_hooks_without_rewriting_them(self):
        config = self.profile_home / '.gemini/config'
        config.mkdir(mode=0o700)
        hooks = fleet_agy._legacy_hooks(self.home)
        hooks['maven-fleet']['Stop'][0]['command'] = '/test/custom-stop'
        case.private_write(config, 'hooks.json', hooks)
        result = launch.spawn(self.args('agy'))
        self.assertEqual((result['status'], result['state']), ('hold', 'prepared'))
        self.assertIn('active MAVEN Fleet hook', result['reason'])
        self.assertEqual(case.private_read(config, 'hooks.json'), hooks)
        self.assertFalse(self.runs)

    def test_agy_holds_for_a_different_maven_bridge_without_altering_it(self):
        config = self.profile_home / '.gemini/config'
        config.mkdir(mode=0o700)
        legacy = {'mcpServers': {'maven': {'command': '/test/legacy-bridge'}}}
        case.private_write(config, 'mcp_config.json', legacy)
        result = launch.spawn(self.args('agy'))
        self.assertEqual((result['status'], result['state']), ('hold', 'prepared'))
        self.assertIn('different MAVEN MCP server', result['reason'])
        self.assertEqual(case.private_read(config, 'mcp_config.json'), legacy)
        self.assertEqual(self.runs, [])

    def test_plain_permissions_cannot_be_rewritten_after_task_claim(self):
        result = launch.spawn(self.args())
        directory = Path(result['directory'])
        m = case.load_case(directory)
        case.save_case(directory, dict(m, worker_permissions='yolo'))
        with self.assertRaisesRegex(case.TeamInputError, 'no longer claims'):
            case.load_case(directory)

"""Rollout observer: no interaction with live user terminals or installed services."""
from contextlib import contextmanager, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools.maven import rollout_sessions as observer


PROJECT = 'ad33aa6d-83dc-4751-a8ea-036c3111cef2'
SESSION = '3b48e3c2-0b17-4516-9114-3912de6e16d8'


class SessionInventoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / 'owner profile'
        self.launcher = self.root / 'releases/second/venv/bin/maven'
        self.launcher.parent.mkdir(parents=True)
        self.launcher.write_text('import sys\nprint("ready", flush=True)\nsys.stdin.readline()\n')
        self.args = dict(device_id='local', maven_bin=self.launcher, root=self.root)

    def server(self, launcher=None, root=None, darwin=False):
        argv = ['/usr/bin/python3', str(launcher or self.launcher), '--root', str(root or self.root),
                'mcp', '--project', PROJECT]
        info = dict(uid=os.getuid(), cmdline=' '.join(argv))
        if not darwin:
            info['argv'] = argv
        return info

    def inspect(self, processes, servers=None, terminals=(), previous=None):
        commands = {pid: dict(uid=os.getuid(), cmdline='omp') for pid, (_, _, name) in processes.items() if name == 'omp'}
        commands.update(servers or {})
        with patch.object(observer, '_processes', return_value=processes), \
             patch.object(observer, '_terminals', return_value=iter(terminals)), \
             patch.object(observer, '_default_inspect_process', side_effect=commands.get):
            return observer.inspect_sessions(**self.args, previous=previous)

    def test_foreground_workspace_survives_renumber_but_not_replacement(self):
        row = dict(foreground=dict(pid=10, cwd=str(self.root)))
        original = Path.stat

        def renumber(path, **kwargs):
            info = original(path, **kwargs)
            return os.stat_result((info.st_mode, info.st_ino, info.st_dev + 1, *info[3:]))

        with patch.object(observer.fleet_agy_leader, '_process_cwd', return_value=str(self.root)):
            before = observer._workspace(row)
            with patch.object(Path, 'stat', renumber):
                self.assertEqual(observer._workspace(row), before)
            self.root.rename(self.root.with_name('old'))
            self.root.mkdir()
            self.assertNotEqual(observer._workspace(row), before)

    def test_nearest_harness_non_herdr_mixed_and_shared_servers(self):
        table = {10: (1, 'a', 'omp'), 11: (10, 'b', 'helper'), 12: (11, 'c', 'agy'),
                 13: (12, 'd', 'Python'), 14: (12, 'e', 'maven'), 15: (1, 'f', 'python3.12')}
        current = self.root / 'current'
        current.symlink_to(self.root / 'releases/second')
        report = self.inspect(table, {13: self.server(darwin=True), 14: self.server(current / 'venv/bin/maven'),
                                      15: self.server(root='/other')})
        omp, agy, shared = report['sessions']
        self.assertEqual(omp['mcp_status'], 'not_observed')
        self.assertEqual(agy['mcp_status'], 'mixed')
        self.assertEqual([(s['pid'], s['status']) for s in agy['mcp']], [(13, 'path_match'), (14, 'path_mismatch')])
        self.assertEqual(agy['mcp'][0]['project_id'], PROJECT)
        self.assertEqual(shared['activity'], 'unattributed')
        self.assertEqual(shared['mcp_status'], 'different_profile')
        self.assertFalse(report['complete'])
        with self.assertRaises(ValueError):
            observer.inspect_sessions(**{**self.args, 'maven_bin': current / 'venv/bin/maven'})

    def test_busy_locked_idle_and_unknown_terminals_only_get_manual_actions(self):
        for state in ('working', 'blocked', 'locked', 'idle', 'done', 'unknown'):
            with self.subTest(state=state):
                terminal = dict(terminal='t3', pid=10, activity=state, harness='omp', created_ms=1)
                report = self.inspect({10: (1, 'a', 'omp'), 11: (10, 'b', 'maven')}, {11: self.server()}, [terminal])
                row, = report['sessions']
                self.assertEqual((row['activity'], row['mcp_status']), (state, 'path_match'))
                self.assertEqual(row['status'], 'manual_reload_required')
                self.assertEqual(row['loaded_components'], 'unverified')
                self.assertFalse(report['complete'])
                for action in ('/reload tree', '/restart', '/mcp reconnect maven'):
                    self.assertIn(action, ' '.join(row['actions']))

    def test_pid_reuse_dead_original_and_new_session(self):
        old = self.inspect({10: (1, 'before', 'agy')}, terminals=[dict(terminal='t4', pid=10, harness='agy',
                           created_ms=30, session_id=SESSION, activity='idle')])
        new = self.inspect({10: (1, 'after', 'agy')}, previous=old)
        live, dead = new['sessions']
        self.assertEqual(dead['activity'], 'dead_or_replaced')
        self.assertIn('agy --conversation ' + SESSION, ' '.join(dead['actions']))
        self.assertNotIn(SESSION, ' '.join(live['actions']))
        self.assertIn('/skills reload', live['actions'])
        self.assertIn('/mcp → enabled maven server → Restart', live['actions'])
        self.assertFalse(self.inspect({}, previous=old)['complete'])
        with self.assertRaisesRegex(ValueError, 'another device'):
            self.inspect({}, previous={**old, 'device_id': 'other'})

    def test_worker_daemon_owns_shared_servers_without_claiming_its_clients(self):
        # A shared host can itself be descended from a TUI. Never walk through it.
        table = {10: (1, 'a', 'omp'), 11: (10, 'b', 'omp'), 12: (11, 'c', 'omp'),
                 13: (11, 'd', 'Python'), 14: (11, 'e', 'helper'), 15: (14, 'f', 'maven'),
                 16: (1, 'g', 'omp'), 17: (1, 'h', 'omp')}
        commands = {10: dict(uid=os.getuid(), cmdline='/opt/foo bar/omp --prompt see /bin/omp __omp_worker_daemon'),
                    11: dict(uid=os.getuid(), cmdline='/usr/bin/omp __omp_worker_daemon --foreground'),
                    12: dict(uid=os.getuid(), argv=['omp', '__omp_worker_js_eval_process']),
                    13: self.server(), 15: self.server('/old/venv/bin/maven'),
                    16: dict(uid=os.getuid(), argv=['omp', '--prompt', '__omp_worker_js_eval_process']),
                    17: dict(uid=os.getuid(), cmdline='omp __omp_worker_other')}
        previous = dict(device_id='local', sessions=[dict(pid=11, started='b', harness='omp')])
        report = self.inspect(table, commands, previous=previous)
        first, second, host = report['sessions']
        self.assertEqual([first['pid'], second['pid']], [10, 16])
        for client in (first, second):
            self.assertEqual(client['mcp_status'], 'shared_unverified')
            self.assertEqual(client['shared_mcp_candidates'], [11])
            self.assertEqual(client['mcp'], [])
        self.assertEqual((host['pid'], host['started'], host['harness']), (11, 'b', 'mcp'))
        self.assertEqual(host['activity'], 'shared_omp_host')
        self.assertEqual([(m['pid'], m['status']) for m in host['mcp']], [(13, 'path_match'), (15, 'path_mismatch')])
        self.assertNotIn('/restart', ' '.join(host['actions']))
        self.assertNotIn('/reload', ' '.join(host['actions']))
        self.assertNotIn('--prompt', json.dumps(report))

    def test_browser_relay_native_hosts_are_not_sessions_or_prompt_filters(self):
        commands = {
            20: dict(uid=os.getuid(), argv=['/bin/omp', 'browser-relay', 'native-host', 'chrome-extension://example']),
            21: dict(uid=os.getuid(), cmdline='/Applications/Some App/omp browser-relay native-host'),
            22: dict(uid=os.getuid(), argv=['omp', '--prompt', 'browser-relay', 'native-host']),
            23: dict(uid=os.getuid(), cmdline='omp --prompt explain browser-relay native-host'),
            24: dict(uid=os.getuid(), cmdline='omp browser-relay native-hosting'),
        }
        table = {pid: (1, 'start', 'omp') for pid in commands}
        report = self.inspect(table, commands)
        self.assertEqual([row['pid'] for row in report['sessions']], [22, 23, 24])
        self.assertFalse(report['issues'])

    def test_unobserved_workers_never_prove_absence_or_own_mcp(self):
        table = {20: (1, 'a', 'omp'), 21: (20, 'b', 'Python')}
        report = self.inspect(table, {20: None, 21: self.server()})
        self.assertIn('20', report['issues'][0])
        self.assertEqual(report['sessions'][0]['activity'], 'unattributed')
        self.assertFalse(report['complete'])
        daemon = dict(uid=os.getuid(), argv=['/bin/omp', '__omp_worker_daemon'])
        self.assertTrue(self.inspect({20: table[20]}, {20: daemon})['complete'])

    def test_antigravity_child_matches_only_within_live_terminal_tree(self):
        start, later = 'Wed Dec 23 23:55:39 2026', 'Thu Dec 24 00:01:01 2026'
        table = {10: (1, start, 'zsh'), 11: (10, start, 'agy'), 12: (11, later, 'sh'),
                 13: (12, later, 'tool'), 14: (11, later, 'maven')}
        terminal = dict(address='t8', pid=10, state='live', created_ms=2, status=dict(app='antigravity', state='working'),
                        foreground=dict(pid=13, name='tool'))
        @contextmanager
        def core(expected):
            yield lambda method: {'terminals': [terminal]}
        with patch.object(observer.subprocess, 'check_output', return_value=b'{"core":{"id":"local-core"}}'), \
             patch.object(observer.team_launch, '_core', core), \
             patch.object(observer.fleet_agy_leader, 'proof', side_effect=ValueError), \
             patch.object(observer, '_default_inspect_process', return_value=self.server()), \
             patch.object(observer, '_processes', return_value=table):
            row, = observer.inspect_sessions(**self.args)['sessions']
            self.assertEqual((row['terminal'], row['harness'], row['pid'], row['activity']), ('t8', 'agy', 11, 'working'))
            self.assertEqual(row['mcp_status'], 'path_match')
            for broken in ({12: (99, later, 'sh')}, {12: (13, later, 'sh')},
                           {11: (10, later, 'agy'), 12: (11, start, 'sh')}, {10: (1, start, 'agy')}):
                with self.subTest(broken=broken), patch.dict(table, broken):
                    report = observer.inspect_sessions(**self.args)
                    held = report['sessions'][0]
                    self.assertEqual((held['terminal'], held['harness'], held['identity']), ('t8', 'agy', 'unverified'))
                    self.assertIsNone(held['pid'])
                    self.assertEqual(held['mcp_status'], 'not_observed')
                    self.assertFalse(report['complete'])

    def test_local_terminal_list_and_optional_proof_never_issue_input(self):
        rows = [dict(address='t5', state='live', created_ms=12, pid=2, foreground=dict(pid=10, name='omp'),
                     status=dict(app='omp', state='idle'), argv=['personal text']),
                dict(address='t6', state='live', created_ms=13, pid=11, status=dict(app='agy', state='idle', kind='permission')),
                dict(address='t7', state='finished'), dict(address='remote/t5', state='live')]

        @contextmanager
        def core(expected):
            self.assertEqual(expected, 'local-core')
            def call(method):
                self.assertEqual(method, 'terminal.list')
                return {'terminals': rows}
            yield call

        with patch.object(observer.subprocess, 'check_output', return_value=b'{"core":{"id":"local-core"}}'), \
             patch.object(observer.team_launch, '_core', core), \
             patch.object(observer, '_default_inspect_process', return_value=dict(uid=os.getuid(), cmdline='omp')), \
             patch.object(observer.fleet_identity, 'observe', return_value=dict(terminal='t5', pid=10, session_id=SESSION, can_receive=False)), \
             patch.object(observer.fleet_agy_leader, 'proof', side_effect=ValueError), \
             patch.object(observer, '_processes', return_value={10: (2, 'a', 'omp'), 11: (1, 'b', 'agy')}):
            report = observer.inspect_sessions(**self.args)
        omp, agy = report['sessions']
        self.assertEqual((omp['pid'], omp['activity'], omp['session_id']), (10, 'not_ready', SESSION))
        self.assertEqual(agy['activity'], 'blocked')
        self.assertNotIn('personal text', json.dumps(report))

    def test_no_false_success_on_inventory_failures_or_hidden_commands(self):
        with patch.object(observer, '_terminals', side_effect=FileNotFoundError), \
             patch.object(observer, '_processes', side_effect=ValueError):
            report = observer.inspect_sessions(**self.args)
        self.assertFalse(report['complete'])
        self.assertEqual(len(report['issues']), 2)
        self.assertTrue(self.inspect({})['complete'])
        table = {40: (1, 'a', 'maven'), 41: (1, 'b', 'Python')}
        info = self.server()
        info['argv'].extend(['--secret', 'private-value'])
        info['cmdline'] = ' '.join(info['argv'])
        report = self.inspect(table, {40: info})
        self.assertEqual(report['sessions'][0]['mcp_status'], 'unverified')
        self.assertNotIn('private-value', json.dumps(report))
        self.assertIn('41', report['issues'][0])

    def test_cli_observes_disposable_process_with_spaces_without_interrupting_it(self):
        # Select only our two PIDs, never the developer's other processes.
        argv = [sys.executable, *self.server()['argv'][1:]]
        output = io.StringIO()
        check_output = subprocess.check_output
        with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
            try:
                self.assertEqual(child.stdout.readline().strip(), 'ready')
                def selected(command, **kwargs):
                    option = command.index('-U')
                    command[option:option + 2] = ['-p', f'{os.getpid()},{child.pid}']
                    return check_output(command, **kwargs)
                with patch.object(observer, '_terminals', return_value=[]), \
                     patch.object(observer.subprocess, 'check_output', selected), redirect_stdout(output), \
                     patch.object(sys, 'argv', ['observer', '--device-id', 'local', '--root', str(self.root),
                                                '--maven-bin', str(self.launcher)]):
                    self.assertEqual(observer.main(), 1)
                row, = json.loads(output.getvalue())['sessions']
                self.assertEqual((row['pid'], row['mcp_status']), (child.pid, 'path_match'))
                self.assertEqual(row['mcp'][0]['launcher'], str(self.launcher))
                self.assertIsNone(child.poll())
            finally:
                child.stdin.close()


if __name__ == '__main__':
    unittest.main()

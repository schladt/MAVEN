import json
import os
import tempfile
import unittest
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from tools.maven import rollout_refresh as refresh


BAND = ' π > Offline model > folder ▶───────'
FOOTER = '? for shortcuts   model · high'
AGY = ['─'*60, '>', '─'*48 + ' ctx 83% ' + '─'*3, FOOTER]
OMP = ['', BAND, '╰─']
PANEL = ['MCP Servers', '', 'Plugins (~/.gemini/config/plugins)', '>  ✓ maven  Tools: maven_tasks, +7 more',
         '', 'Keyboard: ↑/↓ Navigate  enter Actions  esc Exit', '', FOOTER]
ACTIONS = PANEL[:4] + ['    [Restart]   Disable', 'Keyboard: ↑/↓ Navigate  ←/→ Action  enter Select  esc Cancel', FOOTER]


class NativeRefresh(unittest.TestCase):
    methods = {'terminal.read', 'terminal.keys', 'terminal.get'}

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.project = str(uuid4())
        self.launcher = self.root / 'bin/maven'
        self.screens, self.rows, self.keys = {}, {}, []
        self.inventory = dict(device_id='fixture', sessions=[], issues=[], complete=False)
        self.inspect = self.enterContext(patch.object(refresh.inventory, 'inspect_sessions', side_effect=lambda **kw: deepcopy(self.inventory)))
        self.enterContext(patch.object(refresh.team_launch, '_core', side_effect=lambda core: nullcontext(self.rpc)))
        self.enterContext(patch.object(refresh.fleet_identity, 'observe', return_value=None))
        self.enterContext(patch.object(refresh.fleet_agy_leader, 'proof', return_value=None))
        self.enterContext(patch.object(refresh.inventory, '_foreground', return_value=dict(birth='start', workspace='ws')))
        self.enterContext(patch.object(refresh.time, 'monotonic', side_effect=iter(range(0, 1000, 8))))
        self.on_key = lambda t, k: None

    def add(self, app, state='done', stale=False):
        pid = 101 + len(self.rows)
        t = f't{pid}'
        status = 'path_mismatch' if stale else 'path_match'
        self.rows[t] = dict(address=t, created_ms=12, state='live', screen='exact', reported=True, turn=1, cols=60,
                            foreground=dict(pid=pid, name=app), status=dict(app='antigravity' if app == 'agy' else app, state=state))
        self.screens[t] = list(AGY if app == 'agy' else OMP)
        server = dict(pid=pid+100, project_id=self.project, launcher='/old/maven' if stale else str(self.launcher), status=status)
        row = dict(terminal=t, core='core', pid=pid, birth='start', started='now', turn=1, workspace='ws', harness=app,
                   session_id=None, created_ms=12, activity=state, mcp=[server], mcp_status=status, actions=[], status='manual_reload_required')
        self.inventory['sessions'].append(row)
        return row

    def rpc(self, method, *, terminal, keys=None, lines=None):
        if method == 'terminal.get':
            return deepcopy(self.rows[terminal])
        if method == 'terminal.read':
            self.assertEqual(lines, 0)
            return dict(how='screen', complete=True, text='\n'.join(self.screens[terminal]))
        self.assertEqual(method, 'terminal.keys')
        key = ''.join(' ' if k == 'space' else k for k in keys)
        self.keys.append((terminal, key))
        screen = self.screens[terminal]
        if key == '/reload':
            screen = ['', BAND, '╰─ /reload', '❯ ↻  reload    Reload: context', '  reload tree']
        elif key.startswith('/'):
            screen = list(AGY)
            screen[1] += ' ' + key
        elif key == 'esc':
            screen = AGY
        elif screen == ACTIONS:
            screen = PANEL
            row = self.inventory['sessions'][0]
            row['mcp'][0].update(launcher=str(self.launcher), pid=400, status='path_match')
            row['mcp_status'] = 'path_match'
        elif screen == PANEL:
            screen = ACTIONS
        elif '> /mcp' in screen:
            screen = PANEL
        elif '> /skills reload' in screen:
            screen = ['> /skills reload', '  ⎿  Reloaded 29 skills: 10 added, 1 updated, 4 removed.', '    + maven-core', ''] + AGY
        else:
            screen = [' Applied the held context changes. Updated.',
                      ' Extension hooks and tools are unchanged; restart omp to apply their changes.'] + OMP
        self.screens[terminal] = list(screen)
        self.on_key(terminal, key)
        return {'turn': 1}

    rpc.methods = methods

    def run_refresh(self, previous=None, **kw):
        return refresh.refresh_sessions(device_id='fixture', maven_bin=self.launcher, root=self.root,
                                        previous=previous or deepcopy(self.inventory), **kw)

    def test_local_coordinator_last_recheck_without_input_and_pid_reuse(self):
        omp = self.add('omp', 'idle')
        agy = self.add('agy')
        report = self.run_refresh(coordinator=omp['terminal'])
        self.assertEqual(self.keys, [(agy['terminal'], '/skills reload'), (agy['terminal'], 'enter'),
                                     (omp['terminal'], '/reload'), (omp['terminal'], 'enter')])
        self.assertTrue(report['complete'], report)
        self.assertTrue(refresh.verified(deepcopy(self.inventory), report)['complete'])
        omp['birth'] = 'replacement'
        self.assertFalse(refresh.verified(deepcopy(self.inventory), report)['complete'])
        self.assertEqual(len(self.keys), 4)

    def test_never_type_into_draft_busy_job_modal_or_changed_session(self):
        for state in ('busy', 'blocked', 'dead_or_replaced'):
            self.add('omp', state)
        for screen in (OMP[:-1]+['╰─ private draft'], OMP+['  continuation'], ['  ⟳ Job    25s']+OMP[1:],
                       AGY[:1]+['> private draft']+AGY[2:], AGY[:2]+['continued']+AGY[2:], PANEL):
            self.screens[self.add('omp' if BAND in screen else 'agy')['terminal']] = screen
        row = self.add('omp')
        old = deepcopy(self.inventory)
        row['turn'] += 1
        report = self.run_refresh(old)
        self.assertFalse(report['complete'])
        self.assertEqual(self.keys, [])
        self.assertNotIn('private draft', json.dumps(report))

    def test_typed_command_changed_before_enter(self):
        row = self.add('omp')
        self.on_key = lambda t, k: self.screens[t].__setitem__(2, '╰─ /reload tree')
        self.assertFalse(self.run_refresh()['complete'])
        self.assertEqual(self.keys, [(row['terminal'], '/reload')])

    def test_turn_changed_before_enter(self):
        self.add('agy')
        self.on_key = lambda t, k: self.rows[t].update(turn=2)
        self.assertFalse(self.run_refresh()['complete'])
        self.assertEqual(len(self.keys), 1)

    def test_no_native_receipt_no_success(self):
        self.add('omp')
        self.on_key = lambda t, k: self.screens.update({t: OMP}) if k == 'enter' else None
        self.assertFalse(self.run_refresh()['complete'])
        self.assertEqual(len(self.keys), 2)

    def test_shared_mcp_and_changed_hooks_are_not_restarted(self):
        row = self.add('omp')
        row.update(mcp=[], mcp_status='shared_unverified')
        report = self.run_refresh(changed_hooks=['omp'])
        self.assertFalse(report['complete'])
        self.assertEqual(report['sessions'][0]['loaded_components']['hooks_tools'], 'restart_required')
        self.assertEqual([k for _, k in self.keys], ['/reload', 'enter'])

    def stale_agy(self, disabled=False, other=False):
        self.add('agy', stale=True)
        args = ['--root', str(self.root), 'mcp', '--project', self.project]
        config = self.root / '.agents/mcp_config.json'
        config.parent.mkdir()
        config.write_text(json.dumps(dict(mcpServers={'maven': dict(command=str(self.launcher), args=args, disabled=disabled)})))
        self.enterContext(patch.object(refresh.fleet_agy_leader, '_process_cwd', return_value=str(self.root)))
        processes = {101: (1, 'now', 'agy'), 201: (101, 'then', 'maven')}
        if other:
            processes[303] = (1, 'now', 'agy')
        self.enterContext(patch.object(refresh.inventory, '_processes', return_value=processes))
        self.enterContext(patch.object(refresh.inventory, '_default_inspect_process',
                                      return_value=dict(uid=os.getuid(), cmdline='maven mcp', argv=['/old/maven', *args])))

    def test_agy_restart_needs_replaced_child_and_same_project(self):
        self.stale_agy()
        report = self.run_refresh()
        self.assertTrue(report['complete'], report)
        self.assertEqual([k for _, k in self.keys], ['/skills reload', 'enter', '/mcp', 'enter', 'enter', 'enter', 'esc'])
        server = self.inventory['sessions'][0]['mcp'][0]
        server['pid'] = 201
        self.assertFalse(refresh.verified(deepcopy(self.inventory), report)['complete'])
        server.update(pid=401, project_id=str(uuid4()))
        self.assertFalse(refresh.verified(deepcopy(self.inventory), report)['complete'])

    def test_disabled_stays_disabled(self):
        self.stale_agy(disabled=True)
        self.assertFalse(self.run_refresh()['complete'])
        self.assertEqual([k for _, k in self.keys], ['/skills reload', 'enter'])

    def test_other_client_no_restart(self):
        self.stale_agy(other=True)
        self.assertFalse(self.run_refresh()['complete'])
        self.assertEqual(len(self.keys), 2)

    def test_never_choose_disable(self):
        self.stale_agy()
        def shift(t, key):
            if self.screens[t] == ACTIONS:
                self.screens[t][4] = '    Restart   [Disable]'
        self.on_key = shift
        self.assertFalse(self.run_refresh()['complete'])
        self.assertEqual([k for _, k in self.keys], ['/skills reload', 'enter', '/mcp', 'enter', 'enter'])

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
TITLE = ' '*36 + '\U0001f511 WORK: Example project'
PEER = '⇄ sample-mac-l…'
STATUS = 'auto · Gemini Neon · high · ▄ 50%(4d)'
AGY_WIDE = ['─'*153, '>', '─'*142 + ' ctx 83% ──', FOOTER]
MCP_MENU = ['> /mcp  Manage MCP servers', '', '  ↑/↓ Navigate · enter Select · tab Complete',
            'esc to cancel' + STATUS.rjust(140)]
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
        elif screen[:-1] == ACTIONS[:-1]:
            screen = PANEL
            row = self.inventory['sessions'][0]
            row['mcp'][0].update(launcher=str(self.launcher), pid=400, status='path_match')
            row['mcp_status'] = 'path_match'
        elif screen[:-1] == PANEL[:-1]:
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

    def test_suggested_text_is_empty_only_with_cursor_and_muted_paint_or_native_proof(self):
        row = self.add('omp')
        t = row['terminal']
        suggestion = 'tell me what changed'
        title = ' ' * 12 + '\U0001f5a5\ufe0f OMP: Current project'
        peer = '⇄ first… second… +10'
        self.screens[t] = ['', title, BAND, '╰─ ' + suggestion, peer]
        self.rows[t].update(pid=row['pid'])
        muted = '\x1b[38;2;141;148;163m'
        reset = '\x1b[0m'
        band = BAND.replace('π', muted + '\x1b[48;2;15;18;22mπ' + reset)

        def paint(color=muted, cursor='4;4', text=suggestion):
            return ('\x1b[H' + '\r\n'.join(['', title, band, '╰─ ' + reset + color + text + reset, peer])
                    + '\x1b[' + cursor + 'H' + reset).encode()

        def call(method, **args):
            if method == 'terminal.list':
                return {'terminals': [self.rows[t]]}
            return self.rpc(method, **args)
        call.methods = self.methods | {'terminal.attach'}
        self.enterContext(patch.object(refresh.team_launch, '_core', return_value=nullcontext(call)))
        self.enterContext(patch.object(refresh.inventory.subprocess, 'check_output', return_value=b'{"core":{"id":"core"}}'))
        self.enterContext(patch.object(refresh.inventory, '_terminal_pid', return_value=row['pid']))

        def eligible():
            observed, = refresh.inventory._terminals({}, {})
            self.assertNotIn(suggestion, json.dumps(observed))
            return observed['restart_eligible']

        for frame, expected in ((paint(), True), (paint(cursor='4;5'), False), (paint(cursor='3;4'), False),
                                (paint(color=''), False), (paint(color='\x1b[38;2;255;255;255m'), False),
                                (paint(text='different'), False), (paint()[:-5], False)):
            with self.subTest(frame=frame), patch.object(refresh, '_suggestion',
                    side_effect=lambda _, lines, tail: refresh._painted_suggestion(frame, lines, tail)):
                self.assertEqual(eligible(), expected)
        proof = dict(pid=row['pid'], role='leader', terminal=t, session_id=str(uuid4()), instance=str(uuid4()),
                     can_exit=True, can_receive=True)
        with patch.object(refresh.fleet_identity, 'observe', return_value=proof), \
                patch.object(refresh, '_suggestion', side_effect=AssertionError('must use native buffer')):
            self.assertTrue(eligible())
            proof['can_receive'] = False
            self.assertFalse(eligible())
        self.assertEqual(self.keys, [])

    def test_suggestion_changed_during_observation_never_receives_input(self):
        row = self.add('omp')
        t = row['terminal']
        self.screens[t][-1] = '╰─ proposed prompt'
        def changed(*_):
            self.screens[t][-1] = '╰─ actual draft'
            return True
        with patch.object(type(self).rpc, 'methods', self.methods | {'terminal.attach'}), \
                patch.object(refresh, '_suggestion', side_effect=changed):
            self.assertFalse(self.run_refresh()['complete'])
        self.assertEqual(self.keys, [])

    def test_omp_suggestion_before_and_after_reload_keeps_command_confirmation(self):
        row = self.add('omp')
        t = row['terminal']
        self.screens[t][-1] = '╰─ suggested next step'
        def update(t, key):
            if key == 'enter':
                self.screens[t][-1] = '╰─ another suggestion'
        self.on_key = update
        with patch.object(type(self).rpc, 'methods', self.methods | {'terminal.attach'}), \
                patch.object(refresh, '_suggestion', return_value=True) as evidence:
            report = self.run_refresh(changed_hooks=['omp'])
        self.assertEqual(self.keys, [(t, '/reload'), (t, 'enter')])
        self.assertEqual(evidence.call_count, 2)
        self.assertTrue(report['sessions'][0]['refresh']['acknowledged'])
        self.assertFalse(report['complete'])

    def test_decorated_omp_reload_and_ack(self):
        t = self.add('omp')['terminal']
        def decorate(t, key):
            screen = self.screens[t]
            screen.insert(screen.index(BAND), TITLE)
            screen.append(PEER)
        decorate(t, '')
        self.on_key = decorate
        report = self.run_refresh()
        self.assertTrue(report['complete'], report)
        self.assertEqual(self.keys, [(t, '/reload'), (t, 'enter')])

    def test_decorations_do_not_hide_drafts_jobs_or_old_receipts(self):
        for screen in (['', TITLE, BAND, '╰─ draft', PEER], ['', TITLE, BAND, '╰─', '  second line', PEER],
                       ['', TITLE, BAND, '╰─', '⇄ peer… pending'], ['  ⟳ Job    25s', TITLE, BAND, '╰─', PEER],
                       ['', '   pending approval', BAND, '╰─', PEER]):
            self.screens[self.add('omp')['terminal']] = screen
        self.assertFalse(self.run_refresh()['complete'])
        self.assertEqual(self.keys, [])
        t = self.add('omp')['terminal']
        self.screens[t] = [' Applied the held context changes. Updated.',
                           ' Extension hooks and tools are unchanged; restart omp to apply their changes.',
                           '', TITLE, BAND, '╰─', PEER]
        result = self.run_refresh()
        self.assertEqual(self.keys, [(t, '/reload'), (t, 'enter')])
        self.assertFalse(result['sessions'][-1]['refresh']['acknowledged'])

    def test_agy_status_and_selected_completion_are_command_only(self):
        idle = AGY_WIDE[:-1] + [STATUS.rjust(153)]
        self.assertFalse(refresh._editor(idle, 'agy', 153, ''))
        for draft in ('> draft', '> /skills reload', '> /mcp'):
            self.assertFalse(refresh._editor([AGY_WIDE[0], draft, *AGY_WIDE[2:]], 'agy', 153, ''))
        menu = [AGY_WIDE[0], '> /mcp', AGY_WIDE[2], *MCP_MENU]
        self.assertFalse(refresh._editor(menu, 'agy', 153, ''))
        for i, text in [(1, '> /mcp extra'), (3, '> /mcp  Disable server'), (4, '  other'),
                        (5, '  enter Confirm'), (6, 'esc to cancel    unknown')]:
            wrong = menu.copy()
            wrong[i] = text
            self.assertFalse(refresh._editor(wrong, 'agy', 153, '/mcp'))
        self.assertFalse(refresh._panel(ACTIONS[:-1] + ['    pending approval'], True))

    def test_agy_wide_native_commands_panel_and_restart(self):
        self.stale_agy()
        t, = self.rows
        self.rows[t]['cols'] = 153
        self.screens[t] = AGY_WIDE.copy()
        def wide(t, key):
            screen = self.screens[t]
            if key in ('/skills reload', '/mcp'):
                suffix = MCP_MENU if key == '/mcp' else [STATUS.rjust(153)]
                self.screens[t] = [AGY_WIDE[0], '> '+key, AGY_WIDE[2], *suffix]
            elif screen in (PANEL, ACTIONS):
                screen[-1] = STATUS.rjust(153)
            else:
                screen[-4:] = AGY_WIDE
        self.on_key = wide
        report = self.run_refresh()
        self.assertTrue(report['complete'], report)
        self.assertEqual([k for _, k in self.keys], ['/skills reload', 'enter', '/mcp', 'enter', 'enter', 'enter', 'esc'])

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

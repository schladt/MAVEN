"""Synthetic machine layout and core receipts only; no real window, project, or terminals."""
from copy import deepcopy
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from tools import team_placement as layout
from tools.team_launch import CoreError


class PlacementTests(TestCase):
    def setUp(self):
        self.cwd = str(Path(self.enterContext(TemporaryDirectory())).resolve())
        self.enterContext(patch.dict(os.environ, clear=True))
        self.leader = {'id':'leader-pane', 'type':'block', 'content':{'terminal':'t1'}, 'title':'Keep this title',
                       'size':{'weight':2}}
        tab = {'id':'tab-A', 'name':'leader', 'custom':'preserve',
               'root':{'id':'tab-A', 'type':'row', 'children':[deepcopy(self.leader)]}}
        self.doc = {'spaces':[{'id':'A', 'name':'project space', 'folder':self.cwd, 'tabs':[tab]},
                              {'id':'B', 'name':'project space', 'folder':'/other', 'tabs':[]}]}
        self.version = 1
        self.row = dict(address='t1', state='live', created_ms=102, cwd=self.cwd, pid=os.getpid())
        self.terminals = [self.row]
        self.seat = dict(project_id='project', label='Project A', session_id='leader', generation=1,
                         terminal='t1', created_ms=102)
        self.writes = 0

    def rpc(self, method, **params):
        if method == 'doc.get':
            return {'version':self.version, 'value':deepcopy(self.doc)}
        if method == 'terminal.get':
            self.assertEqual(params['terminal'], 't1')
            return self.row
        if method == 'terminal.list':
            return {'terminals':self.terminals}
        self.assertEqual(method, 'doc.set')
        self.assertEqual(params['name'], 'herdr-app')
        if self.version != params['version']:
            raise CoreError('conflict')
        self.doc = deepcopy(params['value'])
        self.version += 1
        self.writes += 1
        return {'version':self.version}

    def task(self):
        return dict(cwd=self.cwd, name='project-mac-worker-1', terminal='t2', placement=layout.plan(self.rpc, self.seat))

    def lose_reply(self, method, **params):
        result = self.rpc(method, **params)
        if method == 'doc.set':
            raise CoreError('timeout')
        return result

    def test_project_session_gets_one_unfocused_tab_and_reuses_its_pane(self):
        self.doc['focus'] = 'leader-pane'
        before = deepcopy(self.doc['spaces'][0]['tabs'][0])
        layout.place_session(self.rpc, self.cwd, 't5', 'Inbox Reviewer')
        layout.place_session(self.rpc, self.cwd, 't5', 'Inbox Reviewer')
        self.assertEqual((self.writes, self.doc['focus']), (1, 'leader-pane'))
        original, tab = self.doc['spaces'][0]['tabs']
        self.assertEqual((original, tab['name']), (before, 'Inbox Reviewer'))
        pane, = tab['root']['children']
        layout.place_session(self.rpc, self.cwd, 't6', 'Inbox Reviewer', 't5')
        moved, = self.doc['spaces'][0]['tabs'][1]['root']['children']
        self.assertEqual((moved['id'], moved['content']), (pane['id'], {'terminal': 't6'}))

    def test_project_space_follows_launch_folders_not_settings_names_or_stale_panes(self):
        def tab(key, terminal):
            return dict(id=key, name='', root=dict(id=key, type='row', children=[
                dict(id=key + '-pane', type='block', content={'terminal': terminal})]))

        def where(terminal):
            (space, _, _), = layout._locations(self.doc['spaces'], terminal)
            return space

        # A's folder setting says this project, but its terminal was started in another one and later moved here.
        self.row.update(cwd='/other', foreground={'cwd': self.cwd})
        mixed, wrong = self.doc['spaces'][1], self.doc['spaces'][0]
        mixed['tabs'] = [tab('leader', 't2'), tab('second', 't3')]
        wrong['tabs'] += [tab('old', 't4'), tab('child', 't8')]
        self.terminals += [dict(address='t2', cwd='/other'), dict(address='t3', cwd=self.cwd),
                           dict(address='t4', cwd=self.cwd, labels={'maven_reviewer': 'x'}),
                           dict(address='t8', cwd=self.cwd, parent='t1')]
        layout.place_session(self.rpc, self.cwd, 't5', 'Inbox Reviewer', 't4')
        self.assertEqual(where('t5')['id'], 'B')
        self.assertEqual(where('t4')['id'], 'A')
        # Without a terminal started here, a contradicted setting is not enough: the project gets its own space.
        self.terminals = [t for t in self.terminals if t['address'] != 't3']
        layout.place_session(self.rpc, self.cwd, 't6', 'Discuss')
        layout.place_session(self.rpc, self.cwd, 't7', 'Discuss')
        self.assertEqual((where('t6')['folder'], len(self.doc['spaces'])), (self.cwd, 3))
        self.assertEqual(where('t7'), where('t6'))

    @patch.object(layout, '_rename_app', return_value=False)
    def test_fleet_four_workers_share_grid_by_seat_across_conflict_and_lost_reply(self, _rename):
        os.environ['HC_TERMINAL_ID'] = 't1'
        self.doc['focus'] = 'leader-pane'
        space = self.doc['spaces'][0]
        owner = dict(id='other', name='Project A - workers', root=dict(id='other', type='row', children=[]))
        space['tabs'].append(deepcopy(owner))
        seat = dict(project_id='project', label='Project A', session_id='leader', generation=1,
                    terminal='t1', created_ms=102)

        def worker(i, leader):
            m = dict(cwd=self.cwd, plain_worker=True, name=f'project-mac-worker-{i}', terminal=f't{i+1}')
            m['placement'] = layout.plan(self.rpc, leader)
            return m

        workers = [worker(i, seat) for i in range(1, 5)]
        receipts = {}

        def contend(method, **params):
            if method == 'doc.set' and not receipts:
                receipts[0] = layout.place(self.rpc, workers[0])
            return self.rpc(method, **params)

        receipts[1] = layout.place(contend, workers[1])
        receipts[2] = layout.place(self.rpc, workers[2])
        with self.assertRaises(CoreError):
            layout.place(self.lose_reply, workers[3])
        receipts[3] = layout.place(self.rpc, workers[3])
        leader, unrelated, tab = self.doc['spaces'][0]['tabs']
        self.assertEqual(self.writes, 4)
        self.assertEqual(self.doc['focus'], 'leader-pane')
        self.assertEqual(leader['root']['children'], [self.leader])
        self.assertEqual(unrelated, owner)
        self.assertEqual(tab['name'], 'Project A - workers')
        left, right = tab['root']['children']
        self.assertEqual([left['type'], right['type']], ['column', 'column'])
        for i, m in enumerate(workers):
            pane = (left, right)[i % 2]['children'][i // 2]
            self.assertEqual((pane['title'], pane['content']['terminal']), (m['name'], m['terminal']))
            self.assertEqual((receipts[i]['tab'], receipts[i]['pane']), (tab['id'], pane['id']))
        tab['name'] = 'edited'
        fifth = worker(5, seat)
        self.assertEqual(layout.place(self.rpc, fifth)['tab'], tab['id'])
        self.assertEqual(self.doc['spaces'][0]['tabs'][-1]['name'], 'Project A - workers')
        successor = worker(6, seat | {'generation': 2})
        self.assertNotEqual(layout.place(self.rpc, successor)['tab'], tab['id'])

    @patch.object(layout, '_rename_app', return_value=False)
    def test_ambiguous_or_repurposed_task_slot_never_appends_or_replaces_a_pane(self, _rename):
        m = self.task()
        layout.place(self.rpc, m)
        original = self.doc
        for change in ('duplicate tab', 'duplicate pane', 'duplicate terminal', 'moved tab',
                       'new pane id', 'reused pane', 'new tab id'):
            with self.subTest(change=change):
                self.doc = deepcopy(original)
                space, other = self.doc['spaces']
                leader, tab = space['tabs']
                pane, = tab['root']['children']
                if change == 'duplicate tab':
                    space['tabs'].append(deepcopy(tab))
                elif change == 'duplicate pane':
                    leader['root']['children'][0]['id'] = pane['id']
                elif change == 'duplicate terminal':
                    leader['root']['children'][0]['content'] = pane['content']
                elif change == 'moved tab':
                    other['tabs'].append(space['tabs'].pop())
                elif change == 'new pane id':
                    pane['id'] = 'owner-pane'
                elif change == 'reused pane':
                    pane['content'] = {'terminal': 'owner'}
                else:
                    tab['id'] = tab['root']['id'] = 'owner-tab'
                with self.assertRaises(layout.PlacementError):
                    layout.place(self.rpc, m)
                self.assertEqual(self.writes, 1)

    def test_plain_worker_recovery_reapplies_name_to_exact_reserved_slot(self):
        m = self.task() | {'plain_worker': True}
        with patch.object(layout, '_rename_app', return_value=False):
            with self.assertRaises(CoreError):
                layout.place(self.lose_reply, m)
            worker = self.doc['spaces'][0]['tabs'][1]
            pane, = worker['root']['children']
            self.assertEqual((worker['name'], pane['title']), ('Project A - workers', m['name']))
            self.doc['focus'] = 'leader-pane'
            worker['name'] = 'renamed tab'
            pane['title'] = 'renamed pane'
            self.version += 1
            receipt = layout.place(self.rpc, m)
            worker = self.doc['spaces'][0]['tabs'][1]
            pane, = worker['root']['children']
            self.assertEqual((worker['name'], pane['title']), ('Project A - workers', m['name']))
            self.assertEqual((receipt['tab'], receipt['pane']), (worker['id'], pane['id']))
            self.assertEqual(self.doc['focus'], 'leader-pane')
            self.assertEqual(self.doc['spaces'][0]['tabs'][0]['root']['children'][0], self.leader)

    def test_registration_renames_only_an_existing_exact_pane_and_dedicated_tab(self):
        name = 'project-mac-leader'
        local = {'id': 'A', 'machine': None, 'tabs': [{'id': 'tab-A', 'name': 'old',
                 'terminals': [{'pane': 'leader-pane', 'terminal': 't1', 'name': 'old'}]}]}
        calls = []

        def app(args, **_):
            if args[1:] == ['ls']:
                return SimpleNamespace(returncode=0, stdout=json.dumps({'spaces': [local]}))
            calls.append((args[2], json.loads(args[3])))
            return SimpleNamespace(returncode=0, stdout='')

        with patch.object(layout.subprocess, 'run', side_effect=app):
            self.assertFalse(layout.name_leader(self.rpc, 't1', 101, name))
            self.assertEqual(calls, [])
            self.assertTrue(layout.name_leader(self.rpc, 't1', 102, name))
            self.assertEqual(calls, [('pane.rename', {'pane': 'leader-pane', 'name': name}),
                                     ('tab.rename', {'id': 'tab-A', 'name': name})])
            calls.clear()
            local['tabs'][0]['terminals'][0]['terminal'] = 't9'
            self.assertTrue(layout.name_leader(self.rpc, 't1', 102, name))
            self.assertEqual(calls, [])
            tab, = self.doc['spaces'][0]['tabs']
            pane, = tab['root']['children']
            self.assertEqual((pane['content']['terminal'], pane['title'], tab['name']), ('t1', name, name))

    def test_missing_or_ambiguous_leader_pane_never_mutates_layout(self):
        self.doc['spaces'][1]['tabs'] = deepcopy(self.doc['spaces'][0]['tabs'])
        with self.assertRaises(layout.PlacementError):
            self.task()
        for space in self.doc['spaces']:
            space['tabs'].clear()
        with self.assertRaises(layout.PlacementError):
            self.task()
        self.doc = None
        with self.assertRaisesRegex(layout.PlacementError, 'no shared project layout'):
            self.task()
        self.assertEqual(self.writes, 0)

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
        self.manifest = {'cwd':self.cwd, 'terminal':'t2'}
        self.writes = 0

    def rpc(self, method, **params):
        if method == 'doc.get':
            return {'version':self.version, 'value':deepcopy(self.doc)}
        if method == 'terminal.get':
            self.assertEqual(params['terminal'], 't1')
            return self.row
        self.assertEqual(method, 'doc.set')
        self.assertEqual(params['name'], 'herdr-app')
        if self.version != params['version']:
            raise CoreError('conflict')
        self.doc = deepcopy(params['value'])
        self.version += 1
        self.writes += 1
        return {'version':self.version}

    def task(self, name='project-mac-w1', terminal='t2'):
        m = dict(cwd=self.cwd, name=name, terminal=None)
        m['placement'] = layout.plan(self.rpc, m, 'tab')
        m['terminal'] = terminal
        return m

    def lose_reply(self, method, **params):
        result = self.rpc(method, **params)
        if method == 'doc.set':
            raise CoreError('timeout')
        return result

    def test_concurrent_tasks_get_separate_named_tabs_in_leader_space_without_changing_focus(self):
        os.environ['HC_TERMINAL_ID'] = 't1'
        self.doc['spaces'][1]['folder'] = self.cwd
        self.doc['focus'] = 'leader-pane'
        before = deepcopy(self.doc)
        first, second = self.task(), self.task('project-mac-w2', 't3')
        self.assertEqual(self.writes, 0)
        receipts = {}

        def contend(method, **params):
            if method == 'doc.set' and not receipts:
                receipts['t3'] = layout.place(self.rpc, second)
            return self.rpc(method, **params)

        receipts['t2'] = layout.place(contend, first)
        leader, other, worker = self.doc['spaces'][0]['tabs']
        self.assertEqual(leader, before['spaces'][0]['tabs'][0])
        self.assertEqual(self.doc['spaces'][1], before['spaces'][1])
        self.assertEqual(self.doc['focus'], 'leader-pane')
        self.assertNotEqual(worker['id'], other['id'])
        for m, tab in ((first, worker), (second, other)):
            pane, = tab['root']['children']
            self.assertEqual((tab['name'], pane['content']), (m['name'], {'terminal': m['terminal']}))
            self.assertEqual((tab['id'], pane['id']), (m['placement']['tab'], m['placement']['pane']))
            self.assertEqual(receipts[m['terminal']], dict(mode='tab', space='A', tab=tab['id'], pane=pane['id']))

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
            m['placement'] = layout.plan(self.rpc, m, 'workers', leader)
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

    def test_lost_response_recovers_renamed_tab_by_id_not_display_name(self):
        m = self.task()
        persisted = deepcopy(m)
        with self.assertRaises(CoreError):
            layout.place(self.lose_reply, m)
        leader, tab = self.doc['spaces'][0]['tabs']
        leader['name'] = m['name']
        tab['name'] = 'owner renamed this'
        tab['root']['children'][0]['title'] = 'edited pane'
        self.version += 1
        before = deepcopy(self.doc)
        receipt = layout.place(self.rpc, persisted)
        self.assertEqual((receipt['tab'], receipt['pane']), (tab['id'], tab['root']['children'][0]['id']))
        self.assertEqual(self.writes, 1)
        self.assertEqual(self.doc, before)

    def test_ambiguous_or_repurposed_task_slot_never_appends_or_replaces_a_pane(self):
        m = self.task()
        layout.place(self.rpc, m)
        original = self.doc
        for change in ('duplicate tab', 'duplicate pane', 'duplicate terminal', 'moved tab',
                       'new pane id', 'reused pane', 'removed pane', 'new tab id'):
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
                elif change == 'removed pane':
                    tab['root']['children'].clear()
                else:
                    tab['id'] = tab['root']['id'] = 'owner-tab'
                with self.assertRaises(layout.PlacementError):
                    layout.place(self.rpc, m)
                self.assertEqual(self.writes, 1)

    def test_resume_replaces_only_exact_predecessor_and_recovers_lost_reply(self):
        m = self.task()
        receipt = m['placement_receipt'] = layout.place(self.rpc, m)
        tab = self.doc['spaces'][0]['tabs'][1]
        tab['name'] = 'keep this name'
        tab['root']['children'][0]['size'] = {'weight': 3}
        tab['root']['children'].append(dict(id='notes', type='block', content={'mod': 'notes'}))
        expected = deepcopy(self.doc)
        expected['spaces'][0]['tabs'][1]['root']['children'][0]['content']['terminal'] = 't3'
        target = layout.plan(self.rpc, m, 'tab')
        resumed = dict(placement=target, name=m['name'], terminal='t3', prior_launch=m)
        for key in ('mode', 'space', 'tab', 'pane'):
            wrong = m | {'placement_receipt': receipt | {key: 'other'}}
            with self.subTest(key=key), self.assertRaisesRegex(layout.PlacementError, 'predecessor'):
                layout.place(self.rpc, resumed | {'prior_launch': wrong})
        with self.assertRaises(CoreError):
            layout.place(self.lose_reply, resumed)
        self.assertEqual(layout.place(self.rpc, resumed), receipt)
        self.assertEqual(self.doc, expected)
        self.assertEqual(self.writes, 2)

    def test_resume_restores_the_reserved_ids_when_herdr_closed_exited_tab(self):
        m = self.task()
        receipt = m['placement_receipt'] = layout.place(self.rpc, m)
        self.doc['spaces'][0]['tabs'].pop()
        self.version += 1
        target = layout.plan(self.rpc, m, 'tab')
        resumed = dict(placement=target, name=m['name'], terminal='t3', prior_launch=m)
        self.assertEqual(layout.place(self.rpc, resumed), receipt)
        leader, worker = self.doc['spaces'][0]['tabs']
        self.assertEqual(worker['name'], m['name'])
        self.assertEqual(worker['root']['children'][0]['content'], {'terminal': 't3'})

    def test_resume_rechecks_predecessor_after_conflicting_user_edit(self):
        m = self.task()
        m['placement_receipt'] = layout.place(self.rpc, m)
        target = layout.plan(self.rpc, m, 'tab')
        resumed = dict(placement=target, name=m['name'], terminal='t3', prior_launch=m)

        def contend(method, **params):
            if method == 'doc.set':
                self.doc['spaces'][0]['tabs'][1]['root']['children'][0]['content'] = {'terminal': 'owner'}
                self.version += 1
            return self.rpc(method, **params)

        with self.assertRaisesRegex(layout.PlacementError, 'predecessor'):
            layout.place(contend, resumed)
        with self.assertRaisesRegex(layout.PlacementError, 'predecessor'):
            layout.plan(self.rpc, m, 'tab')
        self.assertEqual(self.writes, 1)

    def test_workers_share_one_tab_without_modifying_leader_or_unrelated_space(self):
        before = deepcopy(self.doc)
        self.manifest['placement'] = layout.plan(self.rpc, self.manifest, 'workers')
        first = layout.place(self.rpc, self.manifest)
        second = layout.place(self.rpc, self.manifest | {'terminal':'t3'})
        s, other = self.doc['spaces']
        self.assertEqual(other, before['spaces'][1])
        self.assertEqual(s['tabs'][0], before['spaces'][0]['tabs'][0])
        self.assertEqual([t['name'] for t in s['tabs']], ['leader','workers'])
        self.assertEqual(first['tab'], second['tab'])
        panes = s['tabs'][1]['root']['children']
        self.assertEqual([(p['content']['terminal'], p['id']) for p in panes], [('t2',first['pane']), ('t3',second['pane'])])
        self.assertEqual(layout.place(self.rpc, self.manifest), first)  # ack lost, same pane; no CAS replay
        self.assertEqual(self.writes, 2)

    def test_watcher_is_below_exact_leader_not_active_tab_or_other_same_folder(self):
        os.environ['HC_TERMINAL_ID'] = 't1'
        self.doc['spaces'][1]['folder'] = self.cwd
        self.manifest['placement'] = layout.plan(self.rpc, self.manifest, 'below-leader')
        receipt = layout.place(self.rpc, self.manifest)
        column, = self.doc['spaces'][0]['tabs'][0]['root']['children']
        self.assertEqual((column['type'], column['size']), ('column', self.leader['size']))
        leader, watcher = column['children']
        self.assertEqual(leader | {'size':column['size']}, self.leader)
        self.assertEqual((watcher['content'], watcher['id']), ({'terminal':'t2'}, receipt['pane']))
        self.assertEqual(layout.place(self.rpc, self.manifest), receipt)
        resumed = self.manifest | {'terminal':'t3', 'prior_launch':{'terminal':'t2', 'placement_receipt':receipt}}
        self.assertEqual(layout.place(self.rpc, resumed), receipt)
        self.assertEqual([n.get('content') for n in self.doc['spaces'][0]['tabs'][0]['root']['children'][0]['children']],
                         [{'terminal':'t1'}, {'terminal':'t3'}])
        self.row['created_ms'] += 1
        with self.assertRaisesRegex(layout.PlacementError, 'exact live leader'):
            layout.place(self.rpc, self.manifest | {'terminal':'t4'})

    def test_contended_write_preserves_intervening_worker_and_unrelated_changes(self):
        self.manifest['placement'] = layout.plan(self.rpc, self.manifest, 'workers')
        race = True
        def contend(method, **params):
            nonlocal race
            if race and method == 'doc.set':
                race = False
                self.doc['spaces'][1]['name'] = 'owner renamed it'
                layout.place(self.rpc, self.manifest | {'terminal':'t3'})
            return self.rpc(method, **params)
        result = layout.place(contend, self.manifest)
        s, other = self.doc['spaces']
        self.assertEqual(other['name'], 'owner renamed it')
        self.assertEqual([t['name'] for t in s['tabs']], ['leader', 'workers'])
        workers = s['tabs'][1]
        self.assertEqual(result['tab'], workers['id'])
        self.assertEqual([n['content']['terminal'] for n in workers['root']['children']], ['t3', 't2'])

    def test_plain_worker_recovery_reapplies_name_to_exact_reserved_slot(self):
        m = self.task() | {'plain_worker': True}
        with patch.object(layout, '_rename_app', return_value=False):
            with self.assertRaises(CoreError):
                layout.place(self.lose_reply, m)
            worker = self.doc['spaces'][0]['tabs'][1]
            pane, = worker['root']['children']
            self.assertEqual((worker['name'], pane['title']), (m['name'], m['name']))
            self.doc['focus'] = 'leader-pane'
            worker['name'] = 'renamed tab'
            pane['title'] = 'renamed pane'
            self.version += 1
            receipt = layout.place(self.rpc, m)
            worker = self.doc['spaces'][0]['tabs'][1]
            pane, = worker['root']['children']
            self.assertEqual((worker['name'], pane['title']), (m['name'], m['name']))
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

    def test_ambiguous_missing_or_unsupported_layout_never_mutates_any_space(self):
        self.doc['spaces'][1]['folder'] = self.cwd
        for mode in ('workers', 'tab'):
            with self.subTest(mode=mode), self.assertRaisesRegex(layout.PlacementError, 'exactly one'):
                layout.plan(self.rpc, self.manifest, mode)
        with self.assertRaisesRegex(layout.PlacementError, 'own Herdr pane'):
            layout.plan(self.rpc, self.manifest, 'below-leader')
        os.environ['HC_TERMINAL_ID'] = 't1'
        with patch('tools.team_revival._caller_pid', return_value=False), self.assertRaisesRegex(layout.PlacementError, 'actual leader'):
            layout.plan(self.rpc, self.manifest, 'below-leader')
        self.doc['spaces'][0]['tabs'][0]['root']['type'] = 'unknown'
        with self.assertRaisesRegex(layout.PlacementError, 'Unrecognized'):
            layout.plan(self.rpc, self.manifest, 'workers')
        self.doc = None
        with self.assertRaisesRegex(layout.PlacementError, 'no shared project layout'):
            layout.plan(self.rpc, self.manifest, 'workers')
        self.assertEqual(self.writes, 0)

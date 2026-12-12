"""Synthetic machine layout and core receipts only; no real window, project, or terminals."""
from copy import deepcopy
import os
from pathlib import Path
from tempfile import TemporaryDirectory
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

    def test_ambiguous_missing_or_unsupported_layout_never_mutates_any_space(self):
        self.doc['spaces'][1]['folder'] = self.cwd
        with self.assertRaisesRegex(layout.PlacementError, 'exactly one'):
            layout.plan(self.rpc, self.manifest, 'workers')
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

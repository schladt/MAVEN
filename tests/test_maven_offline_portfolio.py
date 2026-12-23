"""Offline portfolio conversion against PostgreSQL ::text-shaped disposable SQLite."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import UUID

from tools.maven import offline_portfolio as offline, portfolio_export, workspace_export
from tools.portfolio_workspace import workspace_id
from tools.reconcile_local import LocalStore
from tools.reconcile_records import canonical, digest, summarize


def uid(i):
    return str(UUID(int=i))


def task(i, title='Initial'):
    return dict(record=dict(id=uid(i), kind='task', data=dict(title=title, state='open'),
                            written_at='2026-01-01T00:00:00Z'), history=[])


class OfflinePortfolio(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.path = self.root / 'maven.sqlite3'
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.selection = dict(instance_id=uid(1), recovery_epoch=uid(2), project_id=uid(3))
        self.enterContext(patch.dict(os.environ, MAVEN_ROLE='leader', MAVEN_HOME=str(self.root)))
        for module in (offline, workspace_export):
            self.enterContext(patch.object(module, 'load_nexus', return_value=self.selection))
            self.enterContext(patch.object(module, 'instance_home', return_value=self.root))
            self.enterContext(patch.object(module, 'machine', return_value='first'))
        self.enterContext(patch.object(portfolio_export, 'configured_client', side_effect=AssertionError('cloud')))
        self.enterContext(patch.object(portfolio_export.fleet_routes, 'verified_route', side_effect=AssertionError('network')))
        tables = dict(service_state='instance_id recovery_epoch data_scope',
                      records='id kind revision data_scope visibility_state archived_at',
                      memory_items='id project_id data tags', record_versions='record_id revision',
                      record_sources='record_id revision source_id', project_lifecycle='project_id generation archived',
                      portfolio_projects='project_id version state description', handoff_queue='state',
                      portfolio_workspaces='workspace_id project_id machine_id path attached_at detached_at last_sync last_reconcile status pending',
                      redaction_markers='kind id project_id', narrow_absent_ids='kind id project',
                      reconcile_projects='project_id version record_count', reconcile_records='project_id id wire item')
        for table, columns in tables.items():
            self.db.execute(f'CREATE TABLE {table} (' + ','.join(c + ' TEXT' for c in columns.split()) + ')')
        self.insert('service_state', uid(1), uid(2), 'owner_memory')
        self.project(3, nexus=True)
        self.project(4, nexus=True)
        self.project(5)
        self.insert('project_lifecycle', uid(4), '7', 'true')
        self.insert('portfolio_projects', uid(5), '8', 'paused', 'Paused project')
        self.cloud(4, task(30, 'Archived'))
        self.cloud(5, task(31))

    def insert(self, table, *args):
        self.db.execute(f'INSERT INTO {table} VALUES (' + ','.join('?' for _ in args) + ')', args)

    def project(self, i, nexus=False):
        pid = uid(i)
        self.insert('records', pid, 'entity', '2', 'owner', 'visible', None)
        self.insert('memory_items', pid, None, json.dumps(dict(entity_type='project', name=f'Project {i}')),
                    json.dumps(['maven-home'] if nexus else []))
        self.insert('record_versions', pid, '2')
        self.insert('record_sources', pid, '2', uid(i+10))
        self.insert('records', uid(i+10), 'source', '1', 'owner', 'visible', None)

    def cloud(self, project, row):
        self.insert('reconcile_projects', uid(project), uid(project+100), '1')
        self.insert('reconcile_records', uid(project), row['record']['id'], canonical(row), json.dumps(summarize(row)))

    def workspace(self, machine, detached=None):
        path = self.root / machine
        wid = workspace_id(uid(5), machine, str(path))
        self.insert('portfolio_workspaces', wid, uid(5), machine, str(path), '2026-01-01 00:00:00+00',
                    detached, None, '2026-01-02 00:00:00+00', 'ready', '2')
        return wid

    def test_archive_legacy_identity_tokens_and_real_local_descendant(self):
        wid = self.workspace('first')
        self.workspace('detached', '2026-01-10 03:00:00+00')
        root = self.root / 'first'
        (root / '.maven').mkdir(parents=True, mode=0o700)
        store = LocalStore(root, uid(5))
        tip = task(31, 'Later')
        tip['record']['written_at'] = '2026-02-01T00:00:00Z'
        tip['history'] = [dict(reason='Updated', record=task(31)['record'])]
        store.apply([tip, task(32)], store.inventory()['token'], strict_current=False)
        before = self.path.read_bytes(), store.path.read_bytes()
        binding = dict(self.selection, project_id=uid(5), schema=2)
        with patch.object(workspace_export, 'load_project', return_value=binding):
            doc = offline.capture(self.root)
        self.assertEqual(before, (self.path.read_bytes(), store.path.read_bytes()))
        self.assertEqual(doc['binding'], self.selection)
        self.assertTrue(doc['include_archive'])
        self.assertEqual(doc['capture'], 'legacy_portfolio')
        self.assertEqual([(p['label'], p['state']) for p in doc['projects']],
                         [('Nexus', 'active'), ('Nexus', 'archived'), ('Project 5', 'paused')])
        self.assertEqual(doc['projects'][2]['revision'], hashlib.sha256(f'portfolio:{uid(5)}:{uid(2)}:2:0:8'.encode()).hexdigest())
        self.assertEqual(doc['projects'][2]['workspaces'][0]['pending'], 2)
        self.assertEqual(doc['boundaries'][1]['sources'], {'cloud': digest([task(30, 'Archived')])})
        self.assertEqual(doc['boundaries'][2]['sources'], {'cloud': hashlib.sha256(
            f'{uid(5)}:{uid(2)}:2:{uid(105)}'.encode()).hexdigest(), wid: store.inventory()['token']})
        self.assertIn(dict(tip, project_id=uid(5), origin=wid), doc['envelopes'])
        self.assertEqual(doc['counts'], dict(observations=4, distinct=3, deduplicated=0, local_only=1, descendant=1))

    def test_scoped_controls_and_remote_fork_preserve_both_histories(self):
        wid = self.workspace('second')
        self.insert('redaction_markers', 'project_record', uid(31), uid(4))
        self.insert('redaction_markers', 'source', uid(62), uid(0))
        self.insert('redaction_markers', 'project', uid(63), uid(0))
        self.insert('redaction_markers', 'project_record', uid(64), uid(63))
        self.insert('narrow_absent_ids', 'project_record', uid(65), uid(5))
        fork = task(31, 'Independent edit')
        fork['record']['written_at'] = '2026-03-01T00:00:00Z'
        result = dict(machine='second', workspace=wid, project=uid(5), rows=[fork], token='a' * 64)
        with patch.object(portfolio_export, '_workspace', return_value=result) as read:
            doc = offline.capture(self.root)
        self.assertEqual(read.call_args.args, ('first', self.selection, uid(5), doc['projects'][2]['workspaces'][0],
                                                [('source', uid(62), None)]))
        self.assertIn(('project_record', uid(65), uid(5)), doc['boundaries'][2]['markers'])
        self.assertIn(('project', uid(63), None), doc['boundaries'][0]['markers'])
        self.assertIn(('project_record', uid(64), uid(63)), doc['boundaries'][0]['markers'])
        self.assertEqual(doc['counts']['divergent'], 1)
        self.assertEqual([e['origin'] for e in doc['envelopes'] if e['record']['id'] == uid(31)], ['cloud', wid])

    def test_restricted_citation_never_exposes_hidden_project(self):
        self.project(6)
        self.db.execute("UPDATE records SET visibility_state='blocked' WHERE id=?", (uid(16),))
        doc = offline.capture(self.root)
        self.assertNotIn(uid(6), [p['id'] for p in doc['projects']])
        self.assertIn(('project', uid(6), None), doc['boundaries'][0]['markers'])
        self.assertIn(('source', uid(16), None), doc['boundaries'][0]['markers'])

    def test_stale_local_record_cannot_bypass_scoped_absence(self):
        wid = self.workspace('second')
        self.insert('narrow_absent_ids', 'project_record', uid(70), uid(5))
        result = dict(machine='second', workspace=wid, project=uid(5), rows=[task(70)], token='b' * 64)
        with patch.object(portfolio_export, '_workspace', return_value=result), self.assertRaisesRegex(ValueError, 'excluded'):
            offline.capture(self.root)

    def test_terminal_tombstone_survives(self):
        self.insert('redaction_markers', 'record', uid(31), uid(0))
        with self.assertRaisesRegex(ValueError, 'excluded'):
            offline.capture(self.root)
        tomb = dict(history=[], record=dict(id=uid(31), erased=True, written_at='1970-01-01T00:00:00Z'))
        self.db.execute('UPDATE reconcile_records SET item=?,wire=? WHERE id=?',
                        (json.dumps(summarize(tomb)), canonical(tomb), uid(31)))
        doc = offline.capture(self.root)
        self.assertEqual(doc['counts']['erased'], 1)
        self.assertIn(dict(tomb, origin='cloud', project_id=uid(5)), doc['envelopes'])

    def test_unsettled_wrong_epoch_and_incomplete_evidence_fail_closed(self):
        for sql, message in [("INSERT INTO handoff_queue VALUES ('claimed')", 'handoffs'),
                             ("INSERT INTO handoff_queue VALUES ('pending')", 'handoffs'),
                             ("UPDATE service_state SET recovery_epoch='wrong'", 'binding'),
                             ("DELETE FROM project_lifecycle", 'ambiguous'),
                             ("DELETE FROM record_versions", 'lineage'),
                             ("DELETE FROM reconcile_records", 'Incomplete'),
                             ("DELETE FROM reconcile_projects", 'Missing'),
                             ("UPDATE reconcile_records SET item='{}',wire='{}'", 'record'),
                             ("UPDATE reconcile_records SET wire=wire||' '", 'wire')]:
            with self.subTest(sql=sql), TemporaryDirectory(dir=self.root) as tmp:
                directory = Path(tmp)
                with closing(sqlite3.connect(directory / 'maven.sqlite3', isolation_level=None)) as broken:
                    self.db.backup(broken)
                    broken.execute(sql)
                with self.assertRaisesRegex(ValueError, message):
                    offline.capture(directory)

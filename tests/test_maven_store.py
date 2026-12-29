from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools.maven.store import Store


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = self.base / 'profile'
        self.s = self.enterContext(closing(Store(self.root)))

    def save(self, text, request, prior=None):
        return self.s.put('p', 'task', 't', {'title': text}, expected=prior, request_id=request)

    def test_atomic_replay_and_search_after_restart(self):
        initial = self.save('Café budget', 'one')
        self.assertEqual(self.s.search('cafe'), [initial])
        updated = self.save('Revised milestones', 'two', initial['revision'])
        self.assertEqual(self.s.sequence(), 2)
        self.s.close()
        with closing(Store(self.root)) as s:
            self.assertEqual(s.device_id, self.s.device_id)
            self.assertEqual(s.put('p', 'task', 't', initial['data'], expected=None, request_id='one'), initial)
            self.assertEqual(s.get('p', 'task', 't'), updated)
            self.assertEqual(s.search('cafe'), [])
            self.assertEqual(s.search('milestones', 'other'), [])
            s.rebuild_search()
            self.assertEqual(s.search('revised milestones'), [updated])
            self.assertEqual(s.sequence(), 2)
            self.assertEqual(len(s.history('p', 'task', 't')), 2)
            with self.assertRaisesRegex(ValueError, 'Request ID'):
                s.put('p', 'task', 'other', initial['data'], expected=None, request_id='one')
            with self.assertRaisesRegex(ValueError, 'Stale'):
                s.put('p', 'task', 't', initial['data'], expected=initial['revision'], request_id='stale')

    def test_reopen_search_and_changes_do_not_wait_for_an_active_writer(self):
        committed = self.save('committed', 'first')
        connect = sqlite3.connect

        def no_wait(*args, **kwargs):
            return connect(*args, **{**kwargs, 'timeout': 0})

        with self.s.transaction():
            pending = self.save('pending', 'second', committed['revision'])
            with patch.object(sqlite3, 'connect', no_wait), closing(Store(self.root)) as reader:
                self.assertEqual(reader.search('committed'), [committed])
                self.assertFalse(reader.search('pending'))
                self.assertEqual(reader.changes_since(0)['sequence'], 1)
                self.assertFalse(reader.db.in_transaction)
        with closing(Store(self.root)) as reader:
            self.assertEqual(reader.search('pending'), [pending])

    def test_sidecar_unlinked_during_open_is_rechecked_before_connecting(self):
        from types import SimpleNamespace
        real = Path.lstat
        journal = self.root / 'maven.sqlite3-journal'

        def racing_stat(path):
            if path == journal and not seen:
                seen.append(path)
                return SimpleNamespace(st_nlink=0)
            return real(path)

        with patch.object(Path, 'lstat', racing_stat):
            seen = []
            with closing(Store(self.root)) as reader:
                self.assertEqual(reader.device_id, self.s.device_id)
            seen = []
            journal.symlink_to(self.root / 'maven.sqlite3')
            try:
                with self.assertRaisesRegex(ValueError, 'Unsafe profile'):
                    Store(self.root)
            finally:
                journal.unlink()

    def test_peer_exit_preserves_running_service_wal_and_new_writes(self):
        saved = self.save('before peer', 'before')
        wal = self.root / 'maven.sqlite3-wal'
        original = wal.stat()
        with closing(Store(self.root)) as request:
            self.assertEqual(request.sequence(), 1)
        # A separate short-lived process must not see itself as the last
        # reader and unlink the live service's WAL when it exits.
        subprocess.run([sys.executable, '-I', '-c', """
import sqlite3, sys
db = sqlite3.connect(sys.argv[1])
assert db.execute('SELECT count(*) FROM hm_revisions').fetchone() == (1,)
db.close()
""", str(self.root / 'maven.sqlite3')], check=True, timeout=10)
        self.assertTrue(os.path.samestat(original, wal.stat()))
        latest = self.save('after peer', 'after', saved['revision'])
        with closing(Store(self.root)) as reader:
            self.assertEqual(reader.get('p', 'task', 't'), latest)

    def test_reopen_repairs_missing_extensions_and_fts_but_refuses_unknown_shapes(self):
        committed = self.save('indexed', 'r1')
        self.s.db.execute('DROP TABLE hm_routes')
        self.s.db.execute('DROP INDEX hm_seen')
        self.s.db.execute('DROP TABLE hm_search')
        with closing(Store(self.root)) as reopened:
            self.assertEqual(reopened.device_id, self.s.device_id)
            self.assertEqual(reopened.search('indexed'), [committed])
            self.assertEqual(reopened.db.execute('SELECT count(*) FROM hm_routes').fetchone()[0], 0)
            self.assertIn('hm_seen', [r['name'] for r in reopened.db.execute('PRAGMA index_list(hm_received)')])
        self.s.db.execute('UPDATE hm_profile SET version=99')
        with self.assertRaisesRegex(ValueError, 'Unsupported profile'):
            Store(self.root)
        self.s.db.execute('UPDATE hm_profile SET version=2')
        self.s.db.execute('ALTER TABLE hm_routes DROP COLUMN error')
        with self.assertRaisesRegex(ValueError, 'migration required'):
            Store(self.root)

    def test_nested_transaction_visibility_and_rollback(self):
        with closing(Store(self.root)) as reader:
            with self.s.transaction():
                first = self.save('First', 'r1')
                with self.assertRaisesRegex(ValueError, 'rollback'):
                    with self.s.transaction():
                        self.save('Second', 'r2', first['revision'])
                        raise ValueError('rollback')
                self.assertEqual(reader.list(), [])
                self.assertEqual(self.s.list(), [first])
            self.assertEqual(reader.search('First'), [first])
            with self.assertRaises(RuntimeError), self.s.transaction():
                self.save('second', 'r2', first['revision'])
                raise RuntimeError
            self.assertEqual(reader.sequence(), 1)
            self.assertEqual(reader.search('second'), [])
            self.assertEqual(self.save('second', 'r2', first['revision']), reader.get('p', 'task', 't'))
            first_page = reader.changes_since(0, limit=1)
            item, = first_page['items']
            self.assertEqual((item['project_id'], item['kind'], item['id'], item['sequence']), ('p', 'task', 't', 1))
            self.assertTrue(item['recorded_at'])
            self.assertTrue(first_page['more'])
            self.assertEqual(reader.changes_since(first_page['sequence'])['sequence'], 2)

    def test_rejects_credential_shaped_fields_and_non_json_before_index(self):
        for payload in ({'nested': [{'access-token': 'not-a-credential'}]}, {'size': float('nan')},
                        {'value': (1, 2)}, {1: 'wrong key'}, {'_scope': {'sources': 'x'}}):
            with self.subTest(keys=list(payload)), self.assertRaises(ValueError):
                self.s.put('p', 'task', 't', payload, expected=None, request_id='bad')
        self.assertEqual(self.s.sequence(), 0)
        self.assertEqual(self.s.export_records(), [])

    def test_rejects_unsafe_profile_and_database_aliases(self):
        other = self.base / 'alias'
        other.symlink_to(self.root)
        with self.assertRaises(ValueError):
            Store(other)
        other.unlink()
        other.mkdir(mode=0o700)
        (other / 'maven.sqlite3').symlink_to(self.root / 'maven.sqlite3')
        with self.assertRaises(ValueError):
            Store(other)
        with patch.dict(os.environ, MAVEN_SYNC_ROOTS=str(self.base)), self.assertRaises(ValueError):
            Store(self.root)
        other.chmod(0o755)
        with self.assertRaises(ValueError):
            Store(other)

    def test_restore_retains_history_but_erasure_invalidates_subscriptions_and_replay(self):
        first = self.save('redactedphrase', 'r1')
        self.save('privatephrase', 'r2', first['revision'])
        history = self.s.export_records()
        with closing(Store(self.base / 'clean')) as clean:
            clean.restore_records(history[::-1])
            self.assertNotEqual(clean.device_id, self.s.device_id)
            self.assertEqual(clean.list(), self.s.list())
            self.assertEqual(len(clean.history('p', 'task', 't')), 2)
            self.s.erase('p', 'task', 't')
            with self.assertRaisesRegex(ValueError, 'Request ID'):
                self.s.put('other', 'task', 'other', {}, expected=None, request_id='r1')
            with self.assertRaisesRegex(ValueError, 'withdrawn'):
                self.save('redactedphrase', 'r1')
            clean.apply_controls(self.s.controls())
            clean.restore_records(history)
            self.assertEqual(clean.search('privatephrase'), [])
            self.assertEqual(clean.history('p', 'task', 't'), [])
            self.assertEqual(clean.export_records(), [])
            self.assertTrue(clean.changes_since(0)['reset'])
            self.assertEqual(clean.changes_since(0)['items'], [])
            with self.assertRaises(ValueError):
                clean.put('p', 'task', 't', first['data'], expected=None, request_id='new')

    def test_arrival_is_not_authorship_and_erasure_removes_times(self):
        from tools.maven import clocks, portfolio
        self.s.put('p', 'task', 't', {'title': 'original', 'state': 'open'}, expected=None, request_id='a')
        self.s.put('p', 'task', 'import', {'title': 'source', 'state': 'open', 'created_at': '2025-01-01T01:00:00Z'},
                   expected=None, request_id='b')
        exported = self.s.export_records()
        with closing(Store(self.base / 'other')) as other:
            other.restore_records(exported)
            self.assertEqual(other.export_records(), exported)
            rows = {row['id']: row for row in portfolio.task_view(other)}
            self.assertTrue(rows['t']['recorded_at'])
            self.assertEqual(rows['t']['created_at'], clocks.iso(exported[0]['authored'][0]))
            self.assertEqual(rows['t']['updated_at'], clocks.iso(exported[0]['authored'][1]))
            self.assertEqual(rows['import']['created_at'], '2025-01-01T01:00:00+00:00')
            other.erase('p', 'task', 't')
            self.assertFalse(other.db.execute('SELECT 1 FROM hm_revisions WHERE revision=?',
                                              (rows['t']['revision'],)).fetchone())

    def test_mixed_contributors_intersect_destination_and_device_permissions(self):
        self.s.put('p', 'mail', 'm', {'source_id': 'restricted', 'text': 'original'}, expected=None, request_id='p')
        self.s.put('q', 'note', 'n', {'text': 'mixed', '_scope': {'records': [
            dict(project_id='p', kind='mail', id='m')]}}, expected=None, request_id='q')
        self.s.put('r', 'turn', 'd', {'text': 'derived', '_scope': {'records': [
            dict(project_id='q', kind='note', id='n')]}}, expected=None, request_id='r')
        self.s.restrict('source', 'restricted', devices=['offline'], destinations=['backup', 'model'])
        self.assertFalse(self.s.permitted('q', 'note', 'n', peer_id='offline'))
        self.assertFalse(self.s.permitted('r', 'turn', 'd', destination='model'))
        self.assertTrue(self.s.permitted('q', 'note', 'n', peer_id='allowed', destination='direct'))
        self.assertEqual(self.s.export_records(), [])
        self.assertEqual(len(self.s.export_records('export')), 3)
        self.s.erase('p', 'mail', 'm')
        self.assertEqual(self.s.list(), [])
        self.assertEqual(self.s.search('derived'), [])

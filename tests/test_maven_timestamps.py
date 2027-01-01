"""Disposable prior-profile upgrade, observation import and SQL writer contracts."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from uuid import uuid4

from tools.maven import clocks, peer_revision as rev, portfolio, service, timestamps
from tools.maven.store import Store, _schema


def outdate(path):
    """Put back the triggers earlier releases stored, which some Linux builds of SQLite cannot compile."""
    with closing(sqlite3.connect(path)) as db, db:
        changed = 0
        for name, table, sql in db.execute("""SELECT name,tbl_name,sql FROM sqlite_schema WHERE type='trigger'
                AND (name='maven_insert_'||tbl_name OR name='maven_update_'||tbl_name)""").fetchall():
            old = sql.replace(f'{clocks.quote(table)}._rowid_=', '_rowid_=').replace(f'{clocks.quote(table)}."', '"')
            if old != sql:
                db.execute(f'DROP TRIGGER {clocks.quote(name)}')
                db.execute(old)
                changed += 1
    return changed


class TimestampTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir='/tmp'))).resolve()
        self.path = self.root / 'maven.sqlite3'
        self.device = str(uuid4())

    def prior(self):
        self.path.touch(mode=0o600)
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute('PRAGMA journal_mode=WAL')
            for statement in _schema()[0]:
                db.execute(statement)
            db.execute('INSERT INTO hm_profile VALUES(1,?,1)', (self.device,))
            db.execute('CREATE TABLE hm_revision_time(revision TEXT PRIMARY KEY,created_at TEXT,updated_at TEXT,recorded_at TEXT)')
            db.execute('CREATE TABLE hm_change_time(sequence INTEGER PRIMARY KEY,recorded_at TEXT)')
            db.execute('CREATE TABLE retired(id TEXT PRIMARY KEY,created_at TEXT,updated_at TEXT)')
            db.execute("INSERT INTO retired VALUES('old','2020-01-01T00:00:00.123456Z',NULL)")
            db.execute("INSERT INTO retired VALUES('unknown',NULL,NULL)")
            db.execute('CREATE TABLE portfolio_import_runs(imported_at TEXT,verified INTEGER)')
            db.execute("INSERT INTO portfolio_import_runs VALUES('2020-01-01T00:00:00.123456Z',1)")
            db.execute('CREATE TABLE recovery_backups(created_at TEXT,last_verified_at TEXT,last_drill_at TEXT)')
            db.execute("INSERT INTO recovery_backups VALUES('2020-01-01T00:00:00Z','2020-01-01T00:00:00.110001Z','2020-01-01T00:00:00.220002Z')")
            for key in ['timed', 'untimed', 'conflict', 'conflict']:
                rid = str(uuid4())
                item = rev.make('p', 'task', key, dict(title='History', state='open'), [], self.device, rid)
                db.execute('''INSERT INTO hm_revisions(revision,doc,project_id,kind,id,origin,request_id,body,ready,tip,visible)
                            VALUES(?,?,?,?,?,?,?,?,1,1,1)''', (item['revision'],rev.key_of(item),'p','task',key,
                                                             self.device,rid,rev.canonical(item)))
                db.execute('INSERT INTO hm_requests VALUES(?,?)', (rev.digest([self.device,rid]),item['revision']))
                db.execute('INSERT OR IGNORE INTO hm_labels VALUES(?,?)', (rev.key_of(item), rev.key_of(item)))
                seq = db.execute('INSERT INTO hm_log(doc) VALUES(?)', (rev.key_of(item),)).lastrowid
                if key == 'timed':
                    db.execute('INSERT INTO hm_revision_time VALUES(?,?,?,?)', (item['revision'], '2019-12-01T10:00:00Z',
                               '2020-01-01T00:00:00.000007Z', '2020-01-02T01:00:00.987654Z'))
                    db.execute("INSERT INTO hm_change_time VALUES(?,'2020-01-02T01:00:00.112233Z')", (seq,))
                setattr(self, key, item)

    def cli(self, *args, lines=(), code=0):
        run = subprocess.run([sys.executable, '-B', '-m', 'tools.maven.cli', '--root', str(self.root), 'timestamps', *args],
                             input=''.join(json.dumps(row)+'\n' for row in lines), capture_output=True, text=True, timeout=8)
        self.assertEqual(run.returncode, code, run.stderr + run.stdout[:400])
        self.assertNotIn('private-content', run.stdout + run.stderr)
        return json.loads(run.stdout)

    def test_offline_upgrade_rollback_and_receipt_bounds(self):
        self.prior()
        with self.assertRaisesRegex(ValueError, 'timestamps'):
            Store(self.root)
        obs = dict(project_id='p', kind='task', record_id='untimed', revision=self.untimed['revision'],
                   started_at='2020-01-01T23:59:59Z', finished_at='2020-01-02T00:00:00.123456Z')
        lines = [obs, dict(obs, record_id='timed', revision=self.timed['revision']),
                 dict(obs, record_id='conflict', revision=self.conflict['revision']), dict(obs, project_id='elsewhere'),
                 dict(obs, revision='0'*64), dict(obs, record_id='unrelated'), dict(obs, kind='knowledge')]
        obsolete = dict(obs, task_id='untimed')
        del obsolete['record_id'], obsolete['kind']
        for invalid in (obsolete, dict(obs,kind='turn')):
            self.cli('--apply','--observations',lines=[invalid],code=2)
        self.assertEqual(self.cli()['schema'], 1)
        self.assertEqual(self.cli('--observations', lines=lines)['matched'], 1)
        self.cli('--apply','--observations', lines=[obs,dict(obs,body='private-content')],code=2)
        self.assertFalse(list(self.root.glob('before-timestamps-*')))
        with service.listener(self.root):
            self.cli('--apply', code=2)
            self.cli(code=2)
        with closing(sqlite3.connect(self.path)) as active:
            active.execute('BEGIN')
            active.execute('SELECT * FROM hm_profile').fetchone()
            self.cli('--apply', code=2)
        result = self.cli('--apply')
        self.assertEqual((result['schema'], result['missing']), (2, []))
        snapshot = result['snapshot']
        self.assertEqual(self.cli('--observations', lines=lines)['matched'], 1)
        applied = self.cli('--apply','--observations', lines=lines)
        self.assertEqual((applied['matched'], applied['skipped']), (1, 6))
        self.assertIsNone(self.cli('--apply','--observations',lines=lines)['snapshot'])
        with closing(Store(self.root)) as s:
            self.assertEqual(s.device_id, self.device)
            self.assertEqual(s.db.execute('SELECT created_at_us FROM portfolio_import_runs').fetchone()[0], 1577836800123456)
            self.assertEqual(s.db.execute('SELECT updated_at_us FROM recovery_backups').fetchone()[0], 1577836800220002)
            self.assertEqual(s.db.execute('SELECT created_at_us FROM hm_requests WHERE revision=?',
                                          (self.timed['revision'],)).fetchone()[0], 1577926800987654)
            self.assertEqual(s.history('p','task','untimed'), [self.untimed])
            self.assertFalse({'hm_change_time','hm_revision_time'} & set(clocks.tables(s.db)))
            self.assertEqual(s.db.execute("SELECT created_at_us FROM retired WHERE id='old'").fetchone()[0], 1577836800123456)
            self.assertEqual(tuple(s.db.execute("SELECT created_at_us,updated_at_us FROM retired WHERE id='unknown'").fetchone()), (None,None))
            rows = {r['id']: r for r in portfolio.task_view(s)}
            self.assertEqual(rows['timed']['created_at'], '2019-12-01T10:00:00+00:00')
            self.assertEqual(s.db.execute("SELECT author_updated_at_us FROM hm_revisions WHERE id='timed'").fetchone()[0],
                             1577836800000007)
            s.db.execute('UPDATE retired SET id=id')
            created, updated = s.db.execute("SELECT created_at_us,updated_at_us FROM retired WHERE id='unknown'").fetchone()
            self.assertIsNone(created)
            self.assertIsInstance(updated, int)
            self.assertTrue(rows['timed']['recorded_at'].endswith('.987654+00:00'))
            self.assertTrue(s.changes_since(0)['items'][0]['recorded_at'].endswith('.112233+00:00'))
            self.assertIsNone(rows['untimed']['updated_at'])
            self.assertTrue(rows['untimed']['saved_by'].endswith('.123456+00:00'))
            self.assertEqual(rows['untimed']['saved_by'], rows['untimed']['created_by_time'])
            self.assertNotIn('saved_by',rows['timed'])
            self.assertEqual(s.put('p','task','untimed',self.untimed['data'], expected=None,
                                   request_id=self.untimed['request_id'])['revision'], self.untimed['revision'])
            s.erase('p','task','untimed')
            self.assertFalse(s.db.execute('SELECT 1 FROM hm_revisions WHERE saved_by_us IS NOT NULL').fetchone())
        restored = self.cli('--apply','--restore',snapshot)
        self.assertEqual(restored['status'], 'restored')
        self.assertEqual(self.cli()['schema'], 1)
        self.assertNotEqual(restored['snapshot'],snapshot)
        self.assertEqual(self.cli('--apply')['schema'],2)

    def test_import_evidence_scoped_to_exact_revision_and_device_on_both_schemas(self):
        self.prior()
        stamp = '2020-01-01T00:00:00.123456Z'
        us = 1577836800123456
        later = '2020-01-02T01:00:00.987654Z'
        written = '2019-12-31T21:00:00.000013-03:00'
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('CREATE TABLE maven_intents(intent TEXT PRIMARY KEY,signature TEXT,revision TEXT)')
            db.execute('''CREATE TABLE portfolio_import_records(rehearsal_id TEXT,legacy_key TEXT,dest_project_id TEXT,
                dest_kind TEXT,dest_record_id TEXT,record_digest TEXT,imported_at TEXT)''')
            db.execute('''CREATE TABLE local_cutover_records(legacy_key TEXT,project_id TEXT,dest_kind TEXT,
                record_id TEXT,previous_maven_revision TEXT,new_maven_revision TEXT,applied_at TEXT)''')
            for table, date in [('vault_import_runs', stamp), ('ops_import_runs', later)]:
                db.execute(f'CREATE TABLE {table}(rehearsal_id TEXT PRIMARY KEY,imported_at TEXT)')
                db.execute(f"INSERT INTO {table} VALUES('run',?)", (date,))

            def seed(kind, key, request, data, parent=None, origin=None):
                item = rev.make('p', kind, key, data, [parent] if parent else [], origin or self.device, request)
                if parent:
                    db.execute('UPDATE hm_revisions SET tip=0,visible=0 WHERE revision=?', (parent,))
                db.execute('''INSERT INTO hm_revisions(revision,doc,project_id,kind,id,origin,request_id,body,ready,tip,visible)
                    VALUES(?,?,?,?,?,?,?,?,1,1,1)''', (item['revision'],rev.key_of(item),'p',kind,key,
                                                       item['origin'],request,rev.canonical(item)))
                db.execute('INSERT INTO hm_requests VALUES(?,?)', (rev.digest([item['origin'],request]),item['revision']))
                db.execute('INSERT INTO maven_intents VALUES(?,?,?)', (request,'test',item['revision']))
                return item['revision']

            for key in ('note', 'bad-digest', 'other-peer', 'wrong-prefix'):
                data = dict(title=key, legacy_provenance={'written_at':written},
                            _legacy=dict(rehearsal_id='run', legacy_digest='digest'))
                seed('knowledge', key, ('not-' if key == 'wrong-prefix' else '')+'pi-run-'+key, data,
                     origin='peer' if key == 'other-peer' else None)
                db.execute("INSERT INTO portfolio_import_records VALUES('run',?,'p','knowledge',?,?,?)",
                           (key,key,'other' if key == 'bad-digest' else 'digest',stamp))
            first = seed('workstream','stream','initial', dict(created_at=stamp,updated_at=stamp))
            next_rev = seed('workstream','stream','later', dict(created_at=stamp,updated_at=later), first)
            seed('workstream','stream','copied', dict(created_at=stamp,updated_at=later), next_rev)
            seed('workstream','stream','inverted',dict(created_at=stamp,updated_at=written), next_rev)
            db.execute("INSERT INTO local_cutover_records VALUES('k','p','workstream','stream',?,?,?)", (first,next_rev,later))
            seed('turn','turn','capture',dict(created_at=stamp))
            seed('vault_message','provider','vault_import:run:mail',dict(collected_at=stamp,created_at=stamp,updated_at=stamp))
            seed('cal_event','event','opsimp:run:hashed',dict(observed_at=later))
            seed('vault_message_version','v','archive',dict(archived_at=later,received_at=stamp,collected_at=stamp))
            seed('vault_receipt','r','receipt',dict(recorded_at=later))
            seed('vault_checkpoint','checkpoint','cursor',dict(created_at=stamp,updated_at=later))
            seed('vault_gap','gap','coverage',dict(created_at=stamp,updated_at=later))
            seed('vault_source','source','source',dict(created_at=stamp,updated_at=later))
            seed('vault_attachment_segment','index','segment',dict(updated_at=later))
            seed('vault_original_meta','mime','meta',dict(updated_at=later))
            seed('cal_mirror','mirror','mirror',dict(last_synced_at=later))
            seed('cal_source','s','attempt',dict(last_attempt_at=later))
            seed('cal_activity','a','activity',dict(timestamp=later))
            seed('vault_message_version','no-archive','missing',dict(received_at=later,collected_at=later))
            seed('inbox_row','bad','opsimp:run-other:a',dict(rehearsal_id='run'))
            seed('ops_record','peer','opsimp:run:b',dict(rehearsal_id='run'),origin='peer')
            before = db.execute('SELECT revision,body FROM hm_revisions ORDER BY seq').fetchall()
        plan = self.cli()['evidence']
        self.assertEqual((plan['local_insert'],plan['import'],plan['legacy_write']), (2,4,4))
        self.assertEqual(plan['event_kinds'],dict(vault_message=1,vault_message_version=1,vault_receipt=1,
            vault_checkpoint=1,vault_gap=1,vault_attachment_segment=1,vault_original_meta=1,vault_source=1,
            cal_source=1,cal_event=1,cal_activity=1,cal_mirror=1))
        self.assertEqual(self.cli('--apply')['evidence'], plan)
        with closing(Store(self.root)) as s:
            def fields(req):
                return s.db.execute('''SELECT author_created_at_us,author_updated_at_us,source_written_at_us,
                    created_at_us,updated_at_us,imported_at_us,import_basis FROM hm_revisions WHERE request_id=?''',
                    (req,)).fetchone()
            self.assertEqual(tuple(fields('pi-run-note')), (None,None,1577836800000013,us,None,us,'portfolio'))
            for req in ('pi-run-bad-digest','pi-run-other-peer','not-pi-run-wrong-prefix','opsimp:run-other:a','opsimp:run:b'):
                self.assertIsNone(fields(req)['imported_at_us'])
            self.assertEqual(tuple(fields('capture')), (us,None,None,None,None,None,None))
            self.assertEqual(fields('later')['author_updated_at_us'], clocks.micros(later))
            self.assertEqual(fields('later')['import_basis'], 'cutover')
            self.assertIsNone(fields('copied')['author_updated_at_us'])
            self.assertIsNone(fields('inverted')['author_updated_at_us'])
            events = dict(s.db.execute('SELECT request_id,event_at_us FROM hm_revisions WHERE event_at_us IS NOT NULL'))
            expected = ('archive','receipt','attempt','activity','opsimp:run:hashed','cursor','coverage',
                        'source','segment','meta','mirror')
            self.assertEqual(events, {req:clocks.micros(later) for req in expected} | {'vault_import:run:mail':us})
            for request in events:
                row = fields(request)
                self.assertIsNone(row['author_updated_at_us'])
                self.assertIsNone(row['author_created_at_us'])
                self.assertIsNone(row['created_at_us'])
            s.db.execute("UPDATE hm_revisions SET author_updated_at_us=? WHERE request_id='inverted'", (clocks.micros(written),))
            s.db.execute("UPDATE hm_revisions SET author_created_at_us=?,author_updated_at_us=? WHERE request_id='cursor'",
                         (us,clocks.micros(later)))
            self.assertEqual(tuple(fields('vault_import:run:mail')), (None,None,None,None,None,us,'vault_import'))
            self.assertEqual(fields('opsimp:run:hashed')['imported_at_us'], clocks.micros(later))
            for table in ('maven_intents','hm_requests'):
                self.assertEqual(s.db.execute(f'SELECT created_at_us FROM {table} WHERE revision=?',
                                              (next_rev,)).fetchone()[0], clocks.micros(later))
            note = portfolio.handle(s, 'knowledge.get', dict(project_id='p', id='note'))['record']
            self.assertEqual(note['legacy_written_at'], written)
            self.assertEqual(note['import_basis'], 'portfolio')
            self.assertIsNone(note['updated_at'])
            # Newly available exact receipt on an already-upgraded database.
            s.db.execute('''INSERT INTO local_cutover_records(legacy_key,project_id,dest_kind,record_id,new_maven_revision,applied_at)
                VALUES('later','p','workstream','stream',?,?)''', (first,stamp))
        observation = dict(project_id='p',kind='knowledge',record_id='note',revision=note['revision'],
                           started_at=stamp,finished_at=later)
        lines = [observation, dict(observation,kind='task'), dict(observation,project_id='other'),
                 dict(observation,record_id='other')]
        preview = self.cli('--observations',lines=lines)
        self.assertEqual((preview['matched'],preview['skipped']), (1,3))
        self.assertEqual(preview['evidence']['local_insert'], 1)
        self.assertEqual(self.cli('--apply','--observations',lines=lines)['matched'], 1)
        self.assertIsNone(self.cli('--apply','--observations',lines=lines)['snapshot'])
        with closing(Store(self.root)) as s:
            row = portfolio.handle(s, 'knowledge.get', dict(project_id='p',id='note'))['record']
            self.assertEqual(row['saved_by'],clocks.iso(clocks.micros(later)))
            self.assertIsNone(row['updated_at'])
            self.assertIsNone(s.db.execute("SELECT author_updated_at_us FROM hm_revisions WHERE request_id='inverted'").fetchone()[0])
            self.assertEqual(tuple(s.db.execute('''SELECT author_created_at_us,author_updated_at_us,event_at_us
                FROM hm_revisions WHERE request_id='cursor' ''').fetchone()),(None,None,clocks.micros(later)))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT revision,body FROM hm_revisions ORDER BY seq').fetchall(), before)
            self.assertEqual(db.execute('SELECT created_at_us,updated_at_us FROM hm_revisions WHERE revision=?',
                                        (first,)).fetchone(), (us,None))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute('UPDATE hm_revisions SET created_at_us=NULL WHERE revision=?', (first,))

    def test_restored_domain_events_and_invalid_workstream_clock(self):
        earlier, later = '2020-01-01T10:00:00Z','2020-01-02T10:00:00Z'
        root = rev.make('p','workstream','w',dict(created_at=later,updated_at=later),[],'peer','root')
        child = rev.make('p','workstream','w',dict(created_at=later,updated_at=earlier),[root['revision']],'peer','edit')
        version = rev.make('p','vault_message_version','v',dict(archived_at=later,received_at=earlier),[],'peer','archive')
        with closing(Store(self.root)) as s:
            s.restore_records([child,root,version])
            row = s.db.execute('SELECT author_created_at_us,author_updated_at_us FROM hm_revisions WHERE revision=?',
                               (child['revision'],)).fetchone()
            self.assertEqual(tuple(row),(clocks.micros(later),None))
            change = s.changes_since(0)['items'][-1]
            self.assertEqual(change['event_basis'],'archived_at')
            self.assertEqual(change['event_at'],clocks.iso(clocks.micros(later)))
            self.assertIsNone(change['updated_at'])
            self.assertEqual(s.history('p','vault_message_version','v'), [version])

    def test_snapshot_copy_and_integrity_failures_preserve_prior_snapshots(self):
        self.prior()
        name = 'before-timestamps-' + 'a'*32 + '.sqlite3'
        missing = self.cli('--apply','--restore',name,code=2)
        self.assertIn('snapshot not found',missing['next_action'])
        existing = self.root / name
        existing.write_bytes(b'untouched')

        class Broken:
            def backup(self, copy):
                copy.execute('CREATE TABLE partial(k TEXT)')
                raise sqlite3.OperationalError('simulated copy error')

        class Invalid:
            def backup(self, copy):
                copy.execute('CREATE TABLE partial(k INTEGER CHECK(k=0))')
                copy.execute('PRAGMA ignore_check_constraints=ON')
                copy.execute('INSERT INTO partial VALUES(1)')
                copy.execute('PRAGMA ignore_check_constraints=OFF')

        for source, error in ((Broken(),sqlite3.OperationalError), (Invalid(),ValueError)):
            with self.assertRaises(error):
                timestamps._snapshot(source,self.path)
            self.assertEqual(list(self.root.glob('before-timestamps-*')), [existing])
            self.assertEqual(existing.read_bytes(),b'untouched')
        self.assertEqual(self.cli()['schema'],1)

    def test_read_only_reopen_then_nested_rollback_preserves_microseconds(self):
        with closing(Store(self.root)) as s:
            s.put('p','task','t',{'title':'seed'},expected=None,request_id='first')
        with closing(Store(self.root)) as s:
            self.assertEqual(s.list()[0]['id'],'t')
            self.assertEqual(s.changes_since(0)['sequence'],1)
            self.assertFalse(s.db.execute("SELECT 1 FROM sqlite_temp_schema WHERE type='trigger'").fetchone())
            fixed = clocks.now_us() // 1000 * 1000 + 123
            s.db.create_function('maven_now_us',0,lambda: fixed)
            with self.assertRaisesRegex(ValueError,'cancel'),s.transaction(write=False):
                s.put('p','task','u',{},expected=None,request_id='second')
                raise ValueError('cancel')
            s.put('p','task','u',{},expected=None,request_id='second')
            self.assertEqual(s.db.execute("SELECT created_at_us FROM hm_revisions WHERE id='u'").fetchone()[0],fixed)
        with closing(Store(self.root)) as s:
            s.db.create_function('maven_now_us',0,lambda: fixed+7001)
            s.db.execute("INSERT INTO hm_log(doc) VALUES('separate')")
            self.assertEqual(s.db.execute("SELECT created_at_us FROM hm_log WHERE doc='separate'").fetchone()[0],fixed+7001)

    def test_opening_a_profile_replaces_outdated_triggers_and_nothing_else(self):
        def state(db):
            return ([tuple(r) for r in db.execute('SELECT revision,body,created_at_us,updated_at_us FROM hm_revisions')],
                    [tuple(r) for r in db.execute('SELECT * FROM extra')],
                    [tuple(r) for r in db.execute("SELECT name,sql FROM sqlite_schema WHERE name='mine'")])
        with closing(Store(self.root)) as s:
            s.put('p', 'task', 't', {'title': 'Kept'}, expected=None, request_id='first')
            s.db.execute('CREATE TABLE extra(a TEXT,stamp INTEGER,note TEXT,PRIMARY KEY(a,stamp)) WITHOUT ROWID')
            s.db.execute("INSERT INTO extra(a,stamp) VALUES('key',1)")
            s.db.execute("CREATE TRIGGER mine AFTER DELETE ON extra BEGIN INSERT INTO extra(a,stamp) VALUES(OLD.a,OLD.stamp+1); END")
            before, count = state(s.db), len(clocks.tables(s.db))
        self.assertEqual(outdate(self.path), 2 * count)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(len(clocks.missing(db)), count)
        with closing(Store(self.root)) as s:
            self.assertEqual((clocks.missing(s.db), state(s.db)), ([], before))
            version = s.db.execute('PRAGMA schema_version').fetchone()[0]
        with closing(Store(self.root)) as s:
            self.assertEqual(s.db.execute('PRAGMA schema_version').fetchone()[0], version)
            s.put('p', 'task', 'u', {}, expected=None, request_id='second')
            s.db.execute('DELETE FROM extra')
            self.assertEqual(s.db.execute('SELECT count(*) FROM hm_revisions WHERE created_at_us>0').fetchone()[0], 2)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("UPDATE extra SET note='raw'")
            stamp, created, updated = db.execute('SELECT stamp,created_at_us,updated_at_us FROM extra').fetchone()
            self.assertEqual(stamp, 2)
            self.assertGreater(updated, created)

    def test_auxiliary_databases_and_offline_maintenance_replace_outdated_triggers(self):
        path = self.root / 'other.sqlite3'
        with closing(clocks.connect(path)) as db, db:
            db.execute('CREATE TABLE live(pid INTEGER UNIQUE)')
            db.execute('INSERT INTO live(pid) VALUES(1)')
        self.assertEqual(outdate(path), 2)
        with closing(clocks.connect(path)) as db, db:
            self.assertEqual(clocks.missing(db), [])
            db.execute('INSERT INTO live(pid) VALUES(2)')
            self.assertEqual(db.execute('SELECT count(*) FROM live WHERE created_at_us=updated_at_us').fetchone()[0], 2)
        self.prior()
        self.cli('--apply')
        self.assertGreater(outdate(self.path), 2)
        result = self.cli('--apply', '--observations', lines=[dict(
            project_id='p', kind='task', record_id='untimed', revision=self.untimed['revision'],
            started_at='2020-01-01T23:59:59Z', finished_at='2020-01-02T00:00:00.123456Z')])
        self.assertEqual((result['status'], result['matched'], result['missing']), ('applied', 1, []))

    def test_failed_migration_is_atomic(self):
        self.prior()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('CREATE TABLE incompatible(created_at_us TEXT)')
        with self.assertRaisesRegex(ValueError, 'Incompatible'):
            timestamps.maintain(self.root, apply=True)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT version FROM hm_profile').fetchone(), (1,))
            self.assertIn('hm_revision_time', clocks.tables(db))
            self.assertNotIn('updated_at_us', [r[1] for r in db.execute('PRAGMA table_info(hm_profile)')])

    def test_late_tables_microseconds_recursion_raw_and_composite(self):
        with closing(Store(self.root)) as s:
            db = s.db
            db.execute('PRAGMA recursive_triggers=ON')
            db.execute('CREATE TABLE extra(a TEXT,b INTEGER,value TEXT,PRIMARY KEY(a,b)) WITHOUT ROWID')
            db.execute('CREATE VIRTUAL TABLE more_fts USING fts5(words)')
            self.assertNotIn('more_fts', clocks.tables(db))
            self.assertFalse(clocks.missing(db))
            now = clocks.now_us() // 1000 * 1000 + 321
            db.create_function('maven_now_us', 0, lambda: now)
            db.execute("INSERT INTO extra(a,b,value) VALUES('key',1,'initial')")
            sql = 'SELECT created_at_us,updated_at_us FROM extra'
            self.assertEqual(tuple(db.execute(sql).fetchone()), (now,now))
            db.execute("INSERT INTO extra(a,b,value) VALUES('key',1,'next') ON CONFLICT(a,b) DO UPDATE SET value=excluded.value")
            self.assertEqual(tuple(db.execute(sql).fetchone()), (now,now+1))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute('UPDATE extra SET created_at_us=NULL')
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute('UPDATE extra SET updated_at_us=42')
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute('PRAGMA trusted_schema=OFF')
            db.execute('PRAGMA recursive_triggers=ON')
            db.execute("UPDATE extra SET value='raw'")
            created, changed = db.execute(sql).fetchone()
            self.assertEqual(created,now)
            self.assertGreater(changed,now+1)
            db.execute("INSERT INTO extra(a,b) VALUES('key',2)")
            self.assertEqual(db.execute('SELECT count(*) FROM extra WHERE created_at_us=updated_at_us').fetchone()[0],1)
            db.execute('DELETE FROM extra')
            self.assertEqual(db.execute('SELECT count(*) FROM extra').fetchone()[0],0)

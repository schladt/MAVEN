"""Disposable socket PostgreSQL behind a strict in-process Data API test transport."""
from copy import deepcopy
import json
import os
import subprocess
import unittest
from unittest.mock import patch

from botocore.exceptions import ClientError

from tests import test_maven_aws_fence as pg, test_maven_aws_fence_preflight as fixtures
from tools.maven import aws_fence_data_api as api, aws_fence_preflight as meta, fence


class Transactions:
    """One local socket per transaction, no implicit statements or retry."""
    def __init__(self):
        self.proc = None
        self.ends = []
        self.fail = None
        self.fail_after_commit = None

    def close(self):
        if self.proc is not None:
            self.proc.kill()
            self._close()

    def _close(self):
        proc, self.proc = self.proc, None
        proc.stdin.close()
        proc.wait(timeout=5)
        proc.stdout.close()
        proc.stderr.close()

    def _sql(self, sql):
        self.proc.stdin.write(sql + ';\n\\echo __end__\n')
        self.proc.stdin.flush()
        rows = []
        while True:
            line = self.proc.stdout.readline()
            if not line:
                self.failed = True
                raise ClientError({'Error': {'Code': 'DatabaseErrorException', 'Message': self.proc.stderr.read()}}, 'ExecuteStatement')
            if line.rstrip() == '__end__':
                return rows
            rows.append(line.rstrip().split('|'))

    def begin_transaction(self, *, database, resourceArn, secretArn):
        if self.proc is not None or database not in ('maven', 'companion_db'):
            raise AssertionError('Only one explicit transaction at a time')
        self.base = dict(resourceArn=resourceArn, secretArn=secretArn)
        if resourceArn != fixtures.CONFIG['cluster_arn'] or secretArn != fixtures.CONFIG['admin_secret_arn']:
            raise AssertionError('Incorrect role or physical target')
        self.db = database
        self.tx = os.urandom(16).hex()
        self.failed = False
        self.commands = []
        self.connect(database, 'maven_admin')
        self._sql('BEGIN')
        return {'transactionId': self.tx}

    def connect(self, database, role, *, tcp=False):
        db = pg.PostgresTests
        host = f'127.0.0.1 sslmode=verify-full sslrootcert={db.root}/server.crt' if tcp else str(db.root)
        self.proc = subprocess.Popen(['psql', '-XAtqw', '-v', 'ON_ERROR_STOP=1', '-d',
            f'host={host} port={db.port} dbname={database} user={role}'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def execute_statement(self, *, database, transactionId, sql, includeResultMetadata, continueAfterTimeout, **base):
        if (self.failed or (database, transactionId, base) != (self.db, self.tx, self.base)
                or includeResultMetadata or continueAfterTimeout or sql.startswith(('BEGIN', 'COMMIT'))):
            raise AssertionError('Nontransactional, wrong or repeated statement')
        self.commands.append(sql)
        if self.fail and self.fail(self.db, sql):
            raise ClientError({'Error': {'Code': 'DatabaseErrorException', 'Message': 'private diagnostics'}}, 'ExecuteStatement')
        rows = self._sql(sql)
        result = []
        for row in rows:
            if sql == api._SESSION:
                result.append([{'longValue': int(row[0])}, *({'stringValue': value} for value in row[1:])])
            elif sql.startswith(api._POOL_COUNT):
                result.append([{'longValue': int(row[0])}])
            else:
                result.append([{'booleanValue': v == 't'} if v in ('t', 'f') else {'stringValue': v} for v in row])
        return {'records': result, 'ResponseMetadata': {'HTTPStatusCode': 200}}

    def _finish(self, action, transactionId, **base):
        if transactionId != self.tx or base != self.base:
            raise AssertionError('Mismatched transaction')
        self.ends.append((self.db, action))
        if not self.failed:
            self._sql(action)
        self._close()
        if action == 'COMMIT' and self.db == self.fail_after_commit:
            raise ClientError({'Error': {'Code': 'InternalServerErrorException', 'Message': 'private diagnostics'}}, action)
        return {'ResponseMetadata': {'HTTPStatusCode': 200}}

    def commit_transaction(self, **kwargs):
        return self._finish('COMMIT', **kwargs)

    def rollback_transaction(self, **kwargs):
        return self._finish('ROLLBACK', **kwargs)

    def commits(self):
        return [db for db, end in self.ends if end == 'COMMIT']


@unittest.skipIf(getattr(pg.PostgresTests, '__unittest_skip__', False), 'Requires disposable PostgreSQL')
class PairedTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.addClassCleanup(pg.PostgresTests.doClassCleanups)
        pg.PostgresTests.setUpClass()
        pg.PostgresTests.sql('''CREATE ROLE maven_admin LOGIN INHERIT;
            CREATE ROLE maven_app LOGIN NOINHERIT;
            GRANT maven_app,app_user TO maven_admin;
            GRANT pg_read_all_stats TO maven_admin;
            CREATE DATABASE maven OWNER maven_admin;
            CREATE DATABASE companion_db OWNER maven_admin;''', database='postgres')

    def setUp(self):
        for database in ('maven', 'companion_db'):
            fixtures.install_writer(database)
        pg.PostgresTests.sql('''SET ROLE maven_admin; DROP SCHEMA IF EXISTS maven CASCADE;
            CREATE SCHEMA maven; CREATE TABLE maven.instruction_receipts(request_key uuid);
            CREATE TABLE maven.payload(id integer); INSERT INTO maven.payload VALUES(1);
            CREATE FUNCTION maven.submit() RETURNS void LANGUAGE sql SECURITY DEFINER AS
            $$INSERT INTO maven.payload VALUES(2)$$;
            GRANT USAGE ON SCHEMA maven TO maven_app;
            GRANT SELECT ON maven.instruction_receipts TO maven_app;''', database='maven')
        pg.PostgresTests.sql('''SET ROLE maven_admin; DROP SCHEMA IF EXISTS app CASCADE;
            CREATE SCHEMA app; CREATE TABLE app.receipts(id integer); INSERT INTO app.receipts VALUES(1);
            GRANT USAGE ON SCHEMA app TO app_user;
            GRANT SELECT, INSERT, DELETE ON app.receipts TO app_user;''', database='companion_db')
        env = fixtures.PreflightTest()
        self.addCleanup(env.doCleanups)
        env.setUp()
        env.memory.cluster['Port'] = pg.PostgresTests.port
        self.data = Transactions()
        self.addCleanup(self.data.close)
        original = env.memory.client
        env.memory.client = lambda name, **kw: self.data if name == 'rds-data' else original(name, **kw)
        self.state = env.root/'journal'
        self.catalog_scope = env.prepare()
        self.kw = dict(env.sessions, approval_key=env.key)
        proof = meta.catalog(self.catalog_scope, **self.kw)
        self.scope = deepcopy(self.catalog_scope)
        self.scope['scope_id'] = 'paired'
        for t in self.scope['targets']:
            t.update(kind='aurora_statement_fence', catalog_sha256=proof['targets'][t['target_id']]['catalog_sha256'])
        self.scope['owner_approval'] = fence.build_approval(self.scope, approved_by='owner', approval_key=env.key)
        self.env = env

    def run_op(self, fn):
        return fn(self.scope, self.state, **self.kw)

    def protected(self, first=True, second=True):
        pg.PostgresTests.sql('BEGIN; SELECT maven.submit(); ROLLBACK;', 'maven_app', 'maven', rejected=first)
        pg.PostgresTests.sql('BEGIN; INSERT INTO app.receipts VALUES(2); ROLLBACK;', 'app_user', 'companion_db', rejected=second)
        self.assertEqual(pg.PostgresTests.sql('SELECT * FROM app.receipts;', 'app_user', 'companion_db'), '1')
        self.assertEqual(pg.PostgresTests.sql('SELECT count(*) FROM maven.payload;', database='maven'), '1')

    def connection(self, role, *, tcp=False):
        client = Transactions()
        self.addCleanup(client.close)
        client.connect('maven', role, tcp=tcp)
        client._sql('SELECT 1')
        return client

    def test_warm_runtime_connections_observe_trigger_and_inverse_without_reconnect(self):
        client = self.connection('maven_app')
        other = self.connection('maven_app')
        before = client._sql('SELECT pg_backend_pid()')
        client._sql('BEGIN; SELECT maven.submit(); ROLLBACK')
        self.run_op(api.preflight)
        installed = self.run_op(api.freeze)
        proof = self.run_op(api.verify)
        self.assertEqual((proof['writer_sessions'], proof['idle_pooled_sessions']), (0, 2))
        self.assertEqual(proof['transport'], 'rds_data_local_socket')
        self.assertEqual(proof['writer_sha256'], fixtures.WRITER_DIGEST)
        self.assertEqual(proof['object_plane'], 'separate_hold_required')
        client._sql(f"""DO $$ BEGIN PERFORM maven.submit(); RAISE EXCEPTION 'missed guard';
            EXCEPTION WHEN SQLSTATE 'MV001' THEN IF SQLERRM <> '{installed["freeze_id"]}' THEN RAISE; END IF;
            END $$""")
        self.assertEqual(client._sql('SELECT pg_backend_pid()'), before)
        self.assertEqual(other._sql('SELECT count(*) FROM maven.instruction_receipts'), [['0']])
        self.run_op(api.thaw)
        client._sql('SELECT maven.submit()')
        self.assertEqual(pg.PostgresTests.sql('SELECT count(*) FROM maven.payload;', database='maven'), '2')

    def test_only_matching_idle_socket_sessions_are_eligible(self):
        self.run_op(api.preflight)
        for role, tcp, begin in [('maven_app', False, True), ('app_user', False, False),
                                 ('maven_admin', False, False), ('maven_app', True, False)]:
            with self.subTest(role=role, tcp=tcp, transaction=begin):
                client = self.connection(role, tcp=tcp)
                if begin:
                    client._sql('BEGIN')
                with self.assertRaises(fence.FenceError):
                    self.run_op(api.freeze)
                client._close()
        self.assertEqual(self.data.commits(), [])

    def test_prepared_writer_holds_before_any_ddl(self):
        self.run_op(api.preflight)
        pg.PostgresTests.sql("BEGIN; INSERT INTO app.receipts VALUES(3); PREPARE TRANSACTION 'pending';",
                             'app_user', 'companion_db')
        try:
            with self.assertRaises(fence.FenceError):
                self.run_op(api.freeze)
            self.assertEqual(self.data.commits(), [])
        finally:
            pg.PostgresTests.sql("ROLLBACK PREPARED 'pending';", 'app_user', 'companion_db')

    def test_wrong_or_unavailable_writer_blocks_both_lanes(self):
        self.run_op(api.preflight)
        with patch.dict(os.environ, PGOPTIONS='-c allow_system_table_mods=on'):
            for statement in ("""CREATE OR REPLACE FUNCTION pg_catalog.aurora_db_instance_identifier()
                                  RETURNS text LANGUAGE sql AS $$SELECT 'other'::text$$;""",
                              'DROP FUNCTION pg_catalog.aurora_db_instance_identifier();'):
                pg.PostgresTests.sql(statement, database='companion_db')
                with self.assertRaises(fence.FenceError):
                    self.run_op(api.freeze)
        self.assertEqual(self.data.commits(), [])

    def test_paired_install_independent_live_proof_and_reverse(self):
        self.protected(False, False)
        self.assertEqual(self.run_op(api.preflight)['status'], 'ready')
        self.assertEqual(self.data.commits(), [])
        installed = self.run_op(api.freeze)
        self.protected()
        proof = self.run_op(api.verify)
        self.assertEqual((proof['status'], proof['table_count'], proof['writer_sessions']), ('verified', 3, 0))
        self.assertEqual(proof['frozen_at'], installed['frozen_at'])
        self.assertEqual(proof['object_plane'], 'separate_hold_required')
        self.assertNotIn('arn:', json.dumps(proof))
        self.assertEqual(self.run_op(api.thaw)['status'], 'thawed')
        self.protected(False, False)
        self.assertEqual(self.data.commits(), ['maven', 'companion_db', 'companion_db', 'maven'])
        for op in (api.freeze, api.verify, api.preflight):
            with self.assertRaises(fence.FenceError):
                self.run_op(op)

    def test_lost_commit_and_lost_inverse_never_repeat(self):
        self.run_op(api.preflight)
        self.data.fail_after_commit = 'maven'
        with self.assertRaises(fence.FenceError):
            self.run_op(api.freeze)
        self.protected(True, False)
        with self.assertRaises(fence.FenceError):
            self.run_op(api.verify)
        self.run_op(api.freeze)
        self.protected()
        self.data.fail_after_commit = 'companion_db'
        with self.assertRaises(fence.FenceError):
            self.run_op(api.thaw)
        self.protected(True, False)
        self.run_op(api.thaw)
        self.protected(False, False)
        self.assertEqual(self.data.commits(), ['maven', 'companion_db', 'companion_db', 'maven'])

    def test_secondary_rollback_failure_preserves_denial_and_normal_rollback_must_confirm(self):
        denied = ClientError({'Error': {'Code': 'AccessDeniedException'}}, 'ExecuteStatement')
        rollback = self.data.rollback_transaction

        def unconfirmed(**kwargs):
            rollback(**kwargs)
            return {'ResponseMetadata': {'HTTPStatusCode': 503}}

        self.run_op(api.preflight)
        receipt = self.run_op(api.freeze)
        target = meta._bound_target(self.scope['targets'][0], dict(port=pg.PostgresTests.port,
                                                                  writer_sha256=fixtures.WRITER_DIGEST))
        observed = meta._observe(self.data, fixtures.CONFIG, target)[0]
        steps = api._plan(target, observed, receipt['freeze_id'])['verify']
        with patch.object(self.data, 'rollback_transaction', unconfirmed):
            with patch.object(self.data, 'execute_statement', side_effect=denied), self.assertRaises(ClientError) as err:
                api._transaction(self.data, fixtures.CONFIG, target, steps, commit=True)
            self.assertIs(err.exception, denied)
            with self.assertRaises(ValueError):
                api._transaction(self.data, fixtures.CONFIG, target, steps, commit=False)
        self.assertEqual(self.data.ends[-2:], [('maven', 'ROLLBACK'), ('maven', 'ROLLBACK')])
        self.assertEqual(self.data.commits(), ['maven', 'companion_db'])

    def test_late_probe_failure_rolls_back_second_lane_and_first_can_be_thawed(self):
        self.run_op(api.preflight)
        self.data.fail = lambda db, sql: db == 'companion_db' and sql.startswith('DO $test$')
        with self.assertRaises(fence.FenceError) as caught:
            self.run_op(api.freeze)
        self.assertNotIn('private diagnostics', str(caught.exception))
        self.assertEqual(self.data.ends[-1], ('companion_db', 'ROLLBACK'))
        self.protected(True, False)
        self.data.fail = None
        with self.assertRaises(fence.FenceError):
            self.run_op(api.freeze)
        self.run_op(api.thaw)
        self.protected(False, False)
        self.assertEqual(self.data.commits(), ['maven', 'maven'])

    def test_wrong_kind_changed_schema_and_forged_receipt(self):
        with self.assertRaises(fence.FenceError):
            api.preflight(self.catalog_scope, self.state, **self.kw)
        self.run_op(api.preflight)
        pg.PostgresTests.sql('SET ROLE maven_admin; CREATE TABLE app.extra(id int);', database='companion_db')
        with self.assertRaises(fence.FenceError):
            self.run_op(api.freeze)
        pg.PostgresTests.sql('DROP TABLE app.extra;', database='companion_db')
        receipt, = self.state.glob('*.json')
        altered = json.loads(receipt.read_text())
        altered['freeze_id'] = 'foreign'
        receipt.write_text(json.dumps(fence._seal_receipt(altered)))
        with self.assertRaises(fence.FenceError):
            self.run_op(api.freeze)
        self.assertEqual(self.data.commits(), [])

    def test_no_freeze_when_socket_or_drain_unprovable(self):
        self.run_op(api.preflight)
        client = Transactions()
        self.addCleanup(client.close)
        client.begin_transaction(database='companion_db', resourceArn=fixtures.CONFIG['cluster_arn'],
                                 secretArn=fixtures.CONFIG['admin_secret_arn'])
        with self.assertRaises(fence.FenceError):
            self.run_op(api.freeze)
        client.close()
        original = self.data.execute_statement

        def unproven(**kwargs):
            response = original(**kwargs)
            if kwargs['sql'].startswith('SELECT ('):
                # An unverifiable socket or writer produces a NULL catalog.
                response['records'][0][0] = {'isNull': True}
            return response

        with patch.object(self.data, 'execute_statement', unproven), self.assertRaises(fence.FenceError):
            self.run_op(api.freeze)
        self.assertEqual(self.data.commits(), [])
        self.protected(False, False)

    def test_no_partial_thaw_after_trigger_or_physical_drift(self):
        self.run_op(api.preflight)
        self.run_op(api.freeze)
        with patch.dict(self.env.memory.cluster, DbClusterResourceId='cluster-CHANGED1234'):
            with self.assertRaises(fence.FenceError):
                self.run_op(api.verify)
        pg.PostgresTests.sql('ALTER TABLE maven.payload DISABLE TRIGGER hm_cutover_block;', database='maven')
        for action in (api.verify, api.thaw):
            with self.assertRaises(fence.FenceError):
                self.run_op(action)
        self.protected(False, True)
        self.assertEqual(self.data.commits(), ['maven', 'companion_db'])

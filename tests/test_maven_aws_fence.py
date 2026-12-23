"""No installed profiles, credentials, remote hosts, or deployed databases."""
from datetime import datetime, timedelta, timezone
import ipaddress
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tools.maven import aws_fence as aws, fence


KEY = os.urandom(32)


def approved(**overrides):
    target = dict(kind='postgres_statement_fence', target_id='db1', host='127.0.0.1', port=5432,
                  service='disposable', database='example', schema='app', dba='test_owner', role='app_user',
                  probe_table='receipts', probe_column='id')
    target.update(overrides)
    scope = dict(schema_version=1, scope_id='cutover', operator='operator', targets=[target])
    scope['owner_approval'] = fence.build_approval(scope, approved_by='owner', approval_key=KEY)
    return scope


class ScopeTests(unittest.TestCase):
    def test_refuses_before_connecting(self):
        altered = approved()
        altered['targets'][0]['role'] = 'other'
        unsigned = approved()
        del unsigned['owner_approval']['approval_mac']
        with patch.object(subprocess, 'run', side_effect=AssertionError('must not connect')):
            for candidate in (unsigned, altered, approved(host='server port=1'), approved(port=True),
                              approved(service='service/extra'), approved(schema='app; commit'),
                              approved(role='test_owner'), approved(probe_column='id"'), approved(extra='unused')):
                with self.subTest(scope=candidate), self.assertRaises(fence.FenceError):
                    aws.preflight(candidate, 'unused', approval_key=KEY)
            for key in (None, b'', os.urandom(32)):
                with self.assertRaises(fence.FenceError):
                    aws.freeze(approved(), 'unused', approval_key=key)


def certificate(root):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    key = rsa.generate_private_key(65537, 2048)
    subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, 'isolated.invalid')])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now-timedelta(minutes=1))
            .not_valid_after(now+timedelta(minutes=15))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]), False)
            .sign(key, hashes.SHA256()))
    (root/'server.crt').write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (root/'server.key').write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                    serialization.NoEncryption()))
    (root/'server.key').chmod(0o600)


@unittest.skipUnless(all(shutil.which(tool) for tool in ('psql', 'initdb', 'pg_ctl')) and os.geteuid(),
                     'Requires nonroot disposable PostgreSQL with TLS')
class PostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = root = Path(temp.name).resolve()
        certificate(root)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            cls.port = sock.getsockname()[1]
        service = root/'services'
        service.write_text(f'[disposable]\nsslrootcert={root}/server.crt\nsslmode=disable\nhost=invalid.invalid\n')
        env = dict(HOME=str(root), PGSERVICEFILE=str(service), PATH=os.environ['PATH'], LC_ALL='C')
        clean = patch.dict(os.environ, env, clear=True)
        clean.start()
        cls.addClassCleanup(clean.stop)
        data = str(root/'cluster')
        subprocess.run(['initdb', '-N', '-D', data, '-U', 'test_owner', '-A', 'trust', '--no-locale', '-E', 'UTF8'],
                       check=True, stdout=subprocess.DEVNULL)
        options = (f'-p {cls.port} -k {root} -h 127.0.0.1 -F -c ssl=on -c ssl_cert_file={root}/server.crt '
                   f'-c ssl_key_file={root}/server.key -c max_prepared_transactions=2')
        ctl = ['pg_ctl', '-D', data, '-w']
        subprocess.run([*ctl, '-l', str(root/'server.log'), '-o', options, 'start'], check=True, stdout=subprocess.DEVNULL)
        cls.addClassCleanup(subprocess.run, [*ctl, '-m', 'immediate', 'stop'], check=True, stdout=subprocess.DEVNULL)
        cls.base = ['psql', '-XAtqw', '-v', 'ON_ERROR_STOP=1', '-h', str(root), '-p', str(cls.port)]
        cls.sql('CREATE DATABASE example;', database='postgres')
        cls.sql('CREATE ROLE app_user LOGIN NOINHERIT;')

    @classmethod
    def sql(cls, text, role='test_owner', database='example', rejected=False):
        result = subprocess.run([*cls.base, '-U', role, '-d', database], input=text, text=True, capture_output=True,
                                timeout=5)
        if rejected:
            if result.returncode == 0 or 'hm_' not in result.stderr:
                raise AssertionError(f'expected live trigger rejection: {result}')
        elif result.returncode:
            raise AssertionError(result.stderr)
        return result.stdout.strip()

    def setUp(self):
        self.state = self.root/self._testMethodName
        self.scope = approved(port=self.port)
        self.sql('''DROP SCHEMA IF EXISTS app CASCADE;
            CREATE SCHEMA app; REVOKE ALL ON SCHEMA app FROM PUBLIC;
            CREATE TABLE app.receipts(id integer primary key);
            CREATE TABLE app.payload(id integer primary key, value text);
            INSERT INTO app.receipts VALUES(5); INSERT INTO app.payload VALUES(5, 'kept');
            CREATE VIEW app.names AS SELECT value FROM app.payload;
            CREATE FUNCTION app.submit() RETURNS void LANGUAGE sql SECURITY DEFINER AS
                $$INSERT INTO app.receipts VALUES(6)$$;
            GRANT USAGE ON SCHEMA app TO app_user;
            GRANT SELECT ON app.receipts,app.names TO app_user;
            GRANT SELECT, INSERT, DELETE, UPDATE(value) ON app.payload TO app_user;
            GRANT EXECUTE ON FUNCTION app.submit() TO app_user;''')

    def op(self, fn):
        return fn(self.scope, self.state, approval_key=KEY)

    def freeze(self):
        self.op(aws.preflight)
        return self.op(aws.freeze)

    def test_actual_login_read_block_all_dml_and_definer_then_inverse(self):
        self.assertEqual(self.sql('SELECT * FROM app.names;', 'app_user'), 'kept')
        self.sql('BEGIN; SELECT app.submit(); ROLLBACK;', 'app_user')
        frozen = self.freeze()
        self.assertEqual(frozen['status'], 'frozen')
        result = self.op(aws.verify)
        self.assertEqual((result['status'], result['table_count'], result['writer_sessions']), ('verified', 2, 0))
        self.assertEqual(result['freeze_id'], frozen['freeze_id'])
        self.assertEqual(self.sql('SELECT * FROM app.names;', 'app_user'), 'kept')
        for command in ('INSERT INTO app.payload VALUES(1)', "UPDATE app.payload SET value='lost'",
                        'DELETE FROM app.payload', 'SELECT app.submit()'):
            self.sql(command+';', 'app_user', rejected=True)
        self.sql('SET session_replication_role=replica; TRUNCATE app.receipts;', rejected=True)
        self.assertEqual(self.sql('SELECT * FROM app.receipts;'), '5')
        self.assertEqual(self.op(aws.thaw)['status'], 'thawed')
        self.sql('SELECT app.submit();', 'app_user')
        self.assertEqual(self.sql('SELECT * FROM app.receipts ORDER BY id;'), '5\n6')
        self.assertEqual(self.sql('SELECT count(*) FROM pg_trigger WHERE tgname=\'hm_cutover_block\';'), '0')
        with self.assertRaises(fence.FenceError):
            self.op(aws.verify)
        with self.assertRaises(fence.FenceError):
            self.op(aws.freeze)

    def test_session_and_prepared_transaction_block_gate_without_kill(self):
        self.freeze()
        with subprocess.Popen([*self.base, '-U', 'app_user', '-d', 'example'], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True) as other:
            try:
                other.stdin.write('SELECT 1;\n')
                other.stdin.flush()
                self.assertEqual(other.stdout.readline().strip(), '1')
                with self.assertRaisesRegex(fence.FenceError, 'Drain'):
                    self.op(aws.verify)
                other.stdin.write('SELECT 2;\n')
                other.stdin.flush()
                self.assertEqual(other.stdout.readline().strip(), '2')
            finally:
                other.stdin.close()
        self.sql("BEGIN; SELECT 1; PREPARE TRANSACTION 'test_busy';")
        try:
            with self.assertRaisesRegex(fence.FenceError, 'Drain'):
                self.op(aws.verify)
        finally:
            self.sql("ROLLBACK PREPARED 'test_busy';")
        self.assertEqual(self.op(aws.verify)['status'], 'verified')

    def test_missing_proof_drift_and_no_partial_thaw(self):
        with self.assertRaises(fence.FenceError):
            self.op(aws.freeze)
        self.freeze()
        self.sql('ALTER TABLE app.payload DISABLE TRIGGER hm_cutover_block;')
        for fn in (aws.verify, aws.thaw):
            with self.assertRaises(fence.FenceError):
                self.op(fn)
        self.sql('SELECT app.submit();', 'app_user', rejected=True)
        self.sql('ALTER TABLE app.payload ENABLE ALWAYS TRIGGER hm_cutover_block; CREATE TABLE app.additional(id int);')
        with self.assertRaisesRegex(fence.FenceError, 'changed'):
            self.op(aws.verify)

    def test_receipt_tampering_scope_replacement_and_command_drift(self):
        self.freeze()
        with self.assertRaises(fence.FenceError):
            aws.verify(approved(port=self.port, database='different'), self.state, approval_key=KEY)
        with patch.object(aws, '_NAME', 'different_guard'), self.assertRaises(fence.FenceError):
            self.op(aws.verify)
        path, = self.state.glob('postgres-*.json')
        forged = json.loads(path.read_text())
        forged['catalog']['server'] = '192.0.2.10'
        path.write_text(json.dumps(fence._seal_receipt(forged)))
        with self.assertRaisesRegex(fence.FenceError, 'receipt'):
            self.op(aws.verify)

    def test_no_adoption_or_stale_install(self):
        self.op(aws.preflight)
        self.sql('CREATE TABLE app.new_data(id int);')
        with self.assertRaises(fence.FenceError):
            self.op(aws.freeze)
        self.assertEqual(self.sql('SELECT count(*) FROM pg_trigger WHERE tgname=\'hm_cutover_block\';'), '0')
        self.sql('CREATE FUNCTION app.hm_cutover_block() RETURNS int LANGUAGE sql AS $$SELECT 42$$;')
        with self.assertRaises(fence.FenceError):
            aws.preflight(self.scope, self.state/'other', approval_key=KEY)

    def test_commit_reply_lost_recovery_is_observe_only(self):
        self.op(aws.preflight)
        original = aws._run
        def lost(t, client, sql):
            result = original(t, client, sql)
            if sql.endswith('COMMIT;'):
                raise fence.FenceError('lost')
            return result
        with patch.object(aws, '_run', lost), self.assertRaisesRegex(fence.FenceError, 'lost'):
            self.op(aws.freeze)
        self.sql('SELECT app.submit();', 'app_user', rejected=True)
        with self.assertRaises(fence.FenceError):
            self.op(aws.verify)
        self.assertEqual(self.op(aws.freeze)['status'], 'frozen')
        with patch.object(aws, '_run', lost), self.assertRaisesRegex(fence.FenceError, 'lost'):
            self.op(aws.thaw)
        self.assertEqual(self.op(aws.thaw)['status'], 'thawed')

    def test_failed_transport_not_proof_and_no_diagnostics(self):
        self.freeze()
        with patch.dict(os.environ, PGSERVICEFILE=str(self.root/'private-service-name')):
            with self.assertRaises(fence.FenceError) as error:
                self.op(aws.verify)
        self.assertNotIn('private-service-name', str(error.exception))

    def test_wrong_probe_role_and_unsupported_relation(self):
        self.scope = approved(port=self.port, probe_table='payload', probe_column='not_a_column')
        with self.assertRaises(fence.FenceError):
            self.op(aws.preflight)
        self.scope = approved(port=self.port)
        self.sql('CREATE SEQUENCE app.unsupported;')
        with self.assertRaises(fence.FenceError):
            self.op(aws.preflight)

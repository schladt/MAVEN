"""Strict metadata allowlist. No AWS login, secrets, database, client config or deployment."""
from copy import deepcopy
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from botocore.exceptions import ClientError

from tests.test_memory_client import CONFIG
from tests import test_maven_aws_fence as pg
from tools.maven import aws_fence_preflight as check
from tools.memory.deployment import OUTPUT_CONFIG


ACCOUNT = '123456789012'
FUNCTION = f'arn:aws:lambda:us-east-1:{ACCOUNT}:function:companion-Backend-Example'


WRITER = 'isolated-writer'
WRITER_DIGEST = check.fence._sha256_bytes(WRITER.encode())


def install_writer(database):
    # Only the disposable stock PostgreSQL cluster lacks this Aurora built-in.
    with patch.dict(os.environ, PGOPTIONS='-c allow_system_table_mods=on'):
        pg.PostgresTests.sql(f"""CREATE OR REPLACE FUNCTION pg_catalog.aurora_db_instance_identifier()
                             RETURNS text LANGUAGE sql AS $$SELECT '{WRITER}'::text$$;""", database=database)


class Metadata:
    def __init__(self, services):
        self.services = services

    def client(self, name, **kwargs):
        if (name not in self.services or kwargs['region_name'] != 'us-east-1' or not kwargs['config'].ignore_configured_endpoint_urls
                or not kwargs['use_ssl'] or kwargs['verify'] is not True):
            raise AssertionError('Unexpected service, role, endpoint or region')
        return self

    def close(self):
        pass

    def get_caller_identity(self):
        return dict(Arn=self.actor, Account=ACCOUNT)

    def describe_stacks(self, *, StackName):
        if StackName not in self.stacks:
            raise AssertionError('Unbound stack')
        if not self.stacks[StackName]:
            raise ClientError({'Error': {'Code': 'AccessDenied', 'Message': 'private diagnostics'}}, 'DescribeStacks')
        return {'Stacks': [self.stacks[StackName]]}

    def describe_stack_resource(self, *, StackName, LogicalResourceId):
        if StackName != self.stacks['companion']['StackId'] or LogicalResourceId != 'RawMailBucket':
            raise AssertionError('Unbound companion bucket')
        return dict(StackResourceDetail=dict(StackId=StackName, LogicalResourceId=LogicalResourceId,
                    ResourceType='AWS::S3::Bucket', ResourceStatus='CREATE_COMPLETE',
                    PhysicalResourceId=getattr(self, 'bucket', 'synthetic-raw-objects')))

    def describe_db_clusters(self, *, DBClusterIdentifier):
        if DBClusterIdentifier != CONFIG['cluster_arn']:
            raise AssertionError('Not the installed cluster')
        return {'DBClusters': [self.cluster]}

    def describe_security_groups(self, *, GroupIds):
        if GroupIds != ['sg-123abc']:
            raise AssertionError('Unbound security group')
        return self.response


class DataAPI(Metadata):
    """Only the read-only catalog protocol exists in this synthetic transport."""

    def __init__(self):
        super().__init__({'sts', 'rds', 'ec2', 'rds-data'})
        self.opened = []
        self.rolled_back = []
        self.failure = None

    def begin_transaction(self, *, database, resourceArn, secretArn):
        if (resourceArn, secretArn) != (CONFIG['cluster_arn'], CONFIG['admin_secret_arn']):
            raise AssertionError('Wrong authority')
        self.opened.append(database)
        self.commands = []
        return {'transactionId': database}

    def execute_statement(self, *, database, resourceArn, secretArn, transactionId, sql, **options):
        if (transactionId != database or self.opened[-1] != database or ';' in sql
                or not sql.startswith(('SET ', 'SELECT ')) or options.get('continueAfterTimeout') is not False
                or not self.commands and sql != 'SET TRANSACTION READ ONLY'):
            raise AssertionError('Unexpected SQL route')
        self.commands.append(sql)
        if sql.startswith('SELECT ('):
            observed = json.dumps({'tables': [['receipts', 1]], 'server': WRITER_DIGEST, 'port': 5432})
            return {'records': [[{'stringValue': observed}, {'booleanValue': self.failure != 'busy'},
                                 {'booleanValue': True}, {'booleanValue': True}]]}
        if sql.startswith('SELECT current_user'):
            return {'records': [[{'booleanValue': self.failure != 'acl'}]]}
        if sql.startswith('SELECT ') and not sql.endswith(' LIMIT 0'):
            raise AssertionError('Application records forbidden')
        if self.failure == 'timeout' and sql.startswith('SET LOCAL ROLE'):
            raise ClientError({'Error': {'Code': 'StatementTimeoutException', 'Message': 'private diagnostics'}},
                              'ExecuteStatement')
        return {'records': []}

    def rollback_transaction(self, *, resourceArn, secretArn, transactionId):
        self.rolled_back.append(transactionId)
        return {'ResponseMetadata': {'HTTPStatusCode': 503 if self.failure == 'rollback' else 200}}


def stack(name, outputs):
    return dict(StackId=f'arn:aws:cloudformation:us-east-1:{ACCOUNT}:stack/{name}/immutable', StackName=name,
                StackStatus='UPDATE_COMPLETE', Outputs=[dict(OutputKey=k, OutputValue=str(v)) for k, v in outputs.items()])


class PreflightTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        directory = self.root/'runtime'/'companion'
        directory.mkdir(parents=True, mode=0o700)
        self.selector = directory/'session.env'
        self.selector.write_text(f'export COMPANION_FUNCTION="{FUNCTION}"\nAWS_LOGIN_CACHE_DIRECTORY={self.root}\n'
                                 f'AWS_CONFIG_FILE={directory}/aws-config\nAWS_PROFILE=synthetic\n')
        self.selector.chmod(0o600)
        self.values = {f'MAVEN_MEMORY_{k.upper()}': str(v) for k, v in CONFIG.items()}
        self.values.update(MAVEN_STACK_NAME='primary', MAVEN_ACCOUNT_ID=ACCOUNT, MAVEN_AWS_REGION='us-east-1',
                           MAVEN_AWS_LOGIN_CACHE=str(self.root), MAVEN_AWS_EXPECTED_PRINCIPAL=f'arn:aws:iam::{ACCOUNT}:user/example')
        self.daily = Metadata({'cloudformation'})
        self.memory = DataAPI()
        self.memory.actor = f'arn:aws:sts::{ACCOUNT}:assumed-role/memory-admin/example'
        self.daily.stacks = {'primary': stack('primary', {k: CONFIG[v] for k, v in OUTPUT_CONFIG.items()}),
                             'companion': stack('companion', dict(FunctionArn=FUNCTION, ReadFunctionArn=FUNCTION+':read'))}
        params = dict(ClusterArn=CONFIG['cluster_arn'], DatabaseName='companion_db',
                      SecretArn=f'arn:aws:secretsmanager:us-east-1:{ACCOUNT}:secret:distinct-runtime')
        self.daily.stacks['companion']['Parameters'] = [dict(ParameterKey=k, ParameterValue=v) for k, v in params.items()]
        self.memory.cluster = dict(DBClusterArn=CONFIG['cluster_arn'], DbClusterResourceId='cluster-ABCD0123456789',
                                   Engine='aurora-postgresql', Status='available', MasterUsername='maven_admin',
                                   DatabaseName='maven', Port=5432, HttpEndpointEnabled=True, IAMDatabaseAuthenticationEnabled=False,
                                   DBClusterMembers=[dict(IsClusterWriter=True, DBInstanceIdentifier=WRITER)],
                                   VpcSecurityGroups=[dict(Status='active', VpcSecurityGroupId='sg-123abc')])
        self.memory.response = {'SecurityGroups': [dict(GroupId='sg-123abc', OwnerId=ACCOUNT, IpPermissions=[])]}
        self.enterContext(patch.dict(os.environ, {'PGSERVICEFILE': str(self.root/'service'),
                                                'PGSYSCONFDIR': str(self.root), 'PATH': os.environ['PATH']}, clear=True))
        self.enterContext(patch.object(check, 'instance_home', return_value=self.root))
        self.enterContext(patch.object(check.environment, 'load_environment', return_value=self.values))
        self.enterContext(patch.object(check.environment, 'selected_aws_session', return_value=self.daily))
        self.assume = self.enterContext(patch.object(check, 'selected_session', return_value=self.memory))

    def inspect(self, **changes):
        args = dict(companion_stack='companion', companion_database='companion_db', memory_role=True)
        report = check.inspect(**{**args, **changes})
        for forbidden in (ACCOUNT, 'private diagnostics', 'distinct-runtime', 'arn:', str(self.root), 'ABCD0123456789'):
            self.assertNotIn(forbidden, json.dumps(report))
        return report

    def prepare(self):
        self.values.update(MAVEN_DEPLOY_MODE='role', MAVEN_DEPLOY_ROLE_ARN=f'arn:aws:iam::{ACCOUNT}:role/deployment')
        self.daily.services.add('sts')
        self.daily.actor = f'arn:aws:sts::{ACCOUNT}:assumed-role/deployment/synthetic'
        self.sessions = dict(stack_session=self.daily, memory_session=self.memory, companion_stack='companion',
                             companion_database='companion_db')
        self.key = os.urandom(32)
        pin = check.inspect_deployment(**self.sessions)['deployment_sha256']
        common = dict(kind='aurora_catalog', deployment_sha256=pin, dba='maven_admin')
        primary = dict(common, target_id='one', database='maven', schema='maven', role='maven_app',
                       probe_table='instruction_receipts', probe_column='request_key')
        companion = dict(common, target_id='two', database='companion_db', schema='app', role='app_user',
                         probe_table='receipts', probe_column='id')
        scope = dict(schema_version=1, operator='reviewer', scope_id='catalog', targets=[primary, companion])
        scope['owner_approval'] = check.fence.build_approval(scope, approved_by='owner', approval_key=self.key)
        return scope

    def test_configured_home_expansion_still_requires_exact_installed_cache(self):
        with patch.dict(os.environ, HOME=str(self.root.parent)):
            self.values['MAVEN_AWS_LOGIN_CACHE'] = '~/' + self.root.name
            self.assertEqual(self.inspect()['companion'], 'matched_same_cluster')
            (self.root / 'other').mkdir()
            self.values['MAVEN_AWS_LOGIN_CACHE'] += '/other'
            self.assertEqual(self.inspect()['companion'], 'binding_unverified')

    def test_catalog_statement_failure_survives_missing_transaction_on_rollback(self):
        scope = self.prepare()
        denied = ClientError({'Error': {'Code': 'AccessDeniedException'}}, 'ExecuteStatement')
        gone = ClientError({'Error': {'Code': 'TransactionNotFoundException'}}, 'RollbackTransaction')
        for rollback in (dict(return_value={'ResponseMetadata': {'HTTPStatusCode': 503}}), dict(side_effect=gone)):
            with patch.object(self.memory, 'execute_statement', side_effect=denied), \
                    patch.object(self.memory, 'rollback_transaction', **rollback) as attempted, \
                    self.assertRaisesRegex(check.fence.FenceError, 'not_authorized'):
                check.catalog(scope, approval_key=self.key, **self.sessions)
            attempted.assert_called_once()

    def test_exact_pair_rollback_only_no_output_locators_or_elevation(self):
        scope = self.prepare()
        report = check.catalog(scope, approval_key=self.key, **self.sessions)
        self.assertEqual(report['status'], 'catalog_matched_only')
        self.assertEqual(set(report['targets']), {'one', 'two'})
        self.assertEqual(report['raw_bucket_sha256'], check.fence._sha256_bytes(b'synthetic-raw-objects'))
        self.assertEqual(report['writer_sha256'], WRITER_DIGEST)
        self.assertNotIn(WRITER, json.dumps(report))
        self.assertNotIn('synthetic-raw-objects', json.dumps(report))
        self.assertEqual(self.memory.opened, ['maven', 'companion_db'])
        self.assertEqual(self.memory.rolled_back, self.memory.opened)
        self.assume.assert_not_called()
        for text in (ACCOUNT, 'private-address', 'arn:', 'receipts', 'companion_db', 'private diagnostics'):
            self.assertNotIn(text, json.dumps(report))

    def test_wrong_identity_replaced_cluster_partial_scope_and_unsafe_sql_never_begin(self):
        scope = self.prepare()
        for change in ({'probe_table': 'receipts;commit'}, {'database': 'postgres'}, {'role': 'maven_admin'},
                       {'deployment_sha256': 'a' * 64}, {'extra': 'sql'}):
            altered = deepcopy(scope)
            altered['targets'][1].update(change)
            altered['owner_approval'] = check.fence.build_approval(altered, approved_by='owner', approval_key=self.key)
            with self.subTest(change=change), self.assertRaises(check.fence.FenceError):
                check.catalog(altered, approval_key=self.key, **self.sessions)
        with self.assertRaises(check.fence.FenceError):
            check.catalog(scope, approval_key=os.urandom(32), **self.sessions)
        with patch.object(self.daily, 'actor', self.memory.actor), self.assertRaises(check.fence.FenceError):
            check.catalog(scope, approval_key=self.key, **self.sessions)
        with patch.object(self.daily, 'bucket', 'replacement-bucket', create=True), self.assertRaises(check.fence.FenceError):
            check.catalog(scope, approval_key=self.key, **self.sessions)
        with patch.dict(self.memory.cluster['DBClusterMembers'][0], DBInstanceIdentifier='replacement'), \
                self.assertRaises(check.fence.FenceError):
            check.catalog(scope, approval_key=self.key, **self.sessions)
        with patch.dict(self.memory.cluster, DbClusterResourceId='cluster-different1234'), self.assertRaises(check.fence.FenceError):
            check.catalog(scope, approval_key=self.key, **self.sessions)
        scope['targets'].pop()
        scope['owner_approval'] = check.fence.build_approval(scope, approved_by='owner', approval_key=self.key)
        with self.assertRaises(check.fence.FenceError):
            check.catalog(scope, approval_key=self.key, **self.sessions)
        self.assertEqual(self.memory.opened, [])

    def test_failed_checks_rollback_and_hold_both_lanes(self):
        scope = self.prepare()
        for failure in ('busy', 'acl', 'timeout', 'rollback'):
            self.memory.failure = failure
            with self.subTest(failure=failure), self.assertRaises(check.fence.FenceError) as error:
                check.catalog(scope, approval_key=self.key, **self.sessions)
            self.assertNotIn('private diagnostics', str(error.exception))
            self.assertEqual(self.memory.rolled_back, self.memory.opened)
            self.assertNotIn('companion_db', self.memory.opened)

    @unittest.skipIf(getattr(pg.PostgresTests, '__unittest_skip__', False), 'Requires disposable PostgreSQL')
    def test_socket_catalog_requires_local_backend_and_libpq_still_requires_tls(self):
        # Use the same isolated database harness as the statement fence. This
        # tests PostgreSQL semantics independently from the Data API wire shape.
        self.addCleanup(pg.PostgresTests.doClassCleanups)
        pg.PostgresTests.setUpClass()
        db = pg.PostgresTests()
        db.setUp()
        target, = db.scope['targets']
        install_writer(target['database'])
        commands = check._catalog_sql(dict(target, writer_sha256=WRITER_DIGEST))
        query = 'BEGIN;' + ';'.join(commands) + ';ROLLBACK;'
        self.assertTrue(pg.aws._run(target, pg.aws._client(), query).startswith('|'))
        self.assertEqual(db.sql(pg.aws._catalog(target)), '')
        first, second = db.sql(query).splitlines()
        catalog, drained, unused, readonly = first.split('|')
        self.assertEqual((drained, unused, readonly, second), ('t', 't', 't', 't'))
        self.assertEqual({name for name, _ in json.loads(catalog)['tables']}, {'payload', 'receipts'})
        self.assertEqual(json.loads(catalog)['server'], WRITER_DIGEST)

    def test_existing_libpq_signed_command_vector(self):
        # Existing authenticated journals must still verify against the exact
        # pre-socket libpq command bytes, including transaction boundaries.
        target, = pg.approved()['targets']
        catalog = dict(tables=[['receipts', 1]], server='127.0.0.1/32', port=5432)
        commands = pg.aws._commands(target, catalog, 'hm_0123456789abcdef0123456789abcdef')
        self.assertEqual(check._digest(commands), '776bac4154d589886b545642cc34889de12e04af1364ada7956450fdb38f5403')

    def test_both_stacks_match_but_never_authorizes_cutover(self):
        report = self.inspect()
        self.assertEqual(report['status'], 'metadata_matched_only')
        self.assertEqual(report['cluster']['direct_postgres'], 'blocked')
        self.assertEqual(report['database_authority'], 'not_probed')
        self.assertEqual(report['external_writers'], 'not_fenced')
        self.assertEqual(report['local']['service_registry'], 'absent')
        self.memory.cluster['DbClusterResourceId'] = 'cluster-REPLACED1234'
        self.assertNotEqual(self.inspect()['cluster']['physical_sha256'], report['cluster']['physical_sha256'])

    def test_no_implicit_role_and_no_redirect_to_different_target(self):
        self.daily.services.update({'rds', 'ec2'})
        self.daily.cluster, self.daily.response = self.memory.cluster, self.memory.response
        self.assertEqual(self.inspect(memory_role=False)['status'], 'metadata_matched_only')
        self.assume.assert_not_called()
        self.assertEqual(self.inspect(companion_stack='../alternate')['status'], 'held')
        self.values['MAVEN_ACCOUNT_ID'] = '000000000000'
        self.assertEqual(self.inspect()['status'], 'held')
        self.assume.assert_not_called()

    def test_missing_cf_access_cannot_prove_second_lane(self):
        self.daily.stacks = dict.fromkeys(self.daily.stacks)
        report = self.inspect()
        self.assertEqual(report['status'], 'held')
        self.assertEqual((report['primary'], report['companion']), ('not_authorized', 'not_authorized'))
        self.assertEqual(report['cluster']['status'], 'isolated_data_api')

    def test_companion_requires_private_selector_and_exact_function_cluster_and_separate_role(self):
        good = self.daily.stacks['companion']
        for field, index, value in [('Outputs', 0, FUNCTION+'Other'), ('Outputs', 1, FUNCTION),
                                    ('Parameters', 0, CONFIG['cluster_arn']+'replacement'),
                                    ('Parameters', 1, 'maven'), ('Parameters', 2, CONFIG['app_secret_arn'])]:
            with self.subTest(field=field, index=index):
                edited = self.daily.stacks['companion'] = deepcopy(good)
                edited[field][index][field[:-1]+'Value'] = value
                self.assertEqual(self.inspect()['companion'], 'binding_unverified')
        self.daily.stacks['companion'] = good
        self.selector.chmod(0o644)
        self.assertEqual(self.inspect()['status'], 'held')
        self.selector.rename(self.root/'other')
        self.selector.symlink_to(self.root/'other')
        self.assertEqual(self.inspect()['status'], 'held')

    def test_stale_stack_role_and_network_drift_hold(self):
        primary = self.daily.stacks['primary']
        with patch.dict(primary, StackStatus='UPDATE_IN_PROGRESS'):
            self.assertEqual(self.inspect()['status'], 'held')
        with patch.dict(primary, Outputs=primary['Outputs'][:-1]):
            self.assertEqual(self.inspect()['status'], 'held')
        with patch.object(self.memory, 'actor', f'arn:aws:sts::{ACCOUNT}:assumed-role/other/example'):
            self.assertEqual(self.inspect()['cluster']['status'], 'not_checked')
        for changes in (dict(HttpEndpointEnabled=False), dict(IAMDatabaseAuthenticationEnabled=True),
                        dict(DBClusterArn=CONFIG['cluster_arn']+'2'), dict(DBClusterMembers=[]),
                        dict(Status='modifying'), dict(VpcSecurityGroups=[])):
            with self.subTest(changes=changes), patch.dict(self.memory.cluster, changes):
                self.assertEqual(self.inspect()['status'], 'held')
        for changes in (dict(NextToken='more'), dict(SecurityGroups=[]),
                        dict(SecurityGroups=[dict(GroupId='sg-123abc', OwnerId=ACCOUNT, IpPermissions=[{}])])):
            with patch.dict(self.memory.response, changes):
                self.assertEqual(self.inspect()['status'], 'held')

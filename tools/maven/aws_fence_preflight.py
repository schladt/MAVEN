"""Read-only Aurora route inventory, never freeze authority.

Use only the installed account, primary deployment and a named companion with
an installed owner function selector. The optional memory role is for scoped
RDS/EC2 metadata only. No automatic elevation to the deployment role, endpoint
probing, Lambda invocation, secret retrieval, or Data API execution by the CLI.
The separate catalog() API needs an approved pair of targets and two already
authorized sessions. It uses only rollback-only read transactions.
"""
from contextlib import closing, contextmanager
import argparse
import json
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from tools.memory import bootstrap, environment, redaction_ledger
from tools.memory.client import MemoryClientError, aws_error, selected_session
from tools.memory.validation import MemoryError as InvalidMetadata, authorized_actor
from tools.project import instance_home
from . import aws_fence, fence


_SDK = Config(ignore_configured_endpoint_urls=True, connect_timeout=3, read_timeout=8,
              retries={'total_max_attempts': 1})
_STACK = r'[A-Za-z][A-Za-z0-9-]{0,127}'
_ERRORS = (BotoCoreError, ClientError, MemoryClientError, InvalidMetadata, OSError, KeyError,
           IndexError, ValueError, TypeError, AttributeError)


def _check(ok):
    if not ok:
        raise ValueError('Deployment identity or boundary not verified.')


def _reason(error):
    code = aws_error(error).code
    if code in ('not_authorized', 'selected_login_unavailable_or_expired', 'transport_unavailable',
                'unexpected_login_identity', 'selected_login_profile_missing', 'selected_profile_requires_login'):
        return code
    if isinstance(error, (BotoCoreError, ClientError)):
        return 'metadata_unavailable'
    return 'binding_unverified'


def _libpq():
    """Presence only. Service files can hold passwords; never parse them."""
    registry = Path(os.environ.get('PGSERVICEFILE') or Path.home()/'.pg_service.conf')
    system = os.environ.get('PGSYSCONFDIR')
    if not system and shutil.which('pg_config'):
        try:
            system = subprocess.run(['pg_config', '--sysconfdir'], capture_output=True, timeout=3,
                                    text=True, check=True).stdout.strip()
        except (OSError, subprocess.SubprocessError, UnicodeError):
            system = None
    present = registry.is_file() or bool(system and (Path(system)/'pg_service.conf').is_file())
    return {'psql': bool(shutil.which('psql')), 'service_registry': 'present_unverified' if present else (
        'absent' if system else 'unknown')}


def _selector(stack, account, region, login_cache):
    # Only the installer-owned, nonsecret selector contract; never source shell text.
    root = instance_home()
    directory = root / 'runtime' / stack
    for part in (root, root / 'runtime', directory):
        info = part.lstat()
        _check(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o022)
    path = directory / 'session.env'
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        info = os.fstat(stream.fileno())
        _check(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077)
        raw = stream.read(16385)
    _check(len(raw) <= 16384)
    key = stack.upper().replace('-', '_') + '_FUNCTION'
    keys = {key, 'AWS_CONFIG_FILE', 'AWS_PROFILE', 'AWS_LOGIN_CACHE_DIRECTORY'}
    data = {}
    for line in raw.decode().splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        name, sep, value = line.removeprefix('export ').partition('=')
        _check(sep and name in keys and name not in data and value and value.isprintable())
        if value[0] in "'\"":
            _check(len(value) > 2 and value[-1] == value[0])
            value = value[1:-1]
        data[name] = value
    _check(data.keys() == keys and data['AWS_LOGIN_CACHE_DIRECTORY'] == str(Path(login_cache).expanduser())
           and data['AWS_CONFIG_FILE'] == str(directory/'aws-config')
           and re.fullmatch(r'[A-Za-z0-9_.@+-]{1,128}', data['AWS_PROFILE'])
           and re.fullmatch(rf'arn:aws:lambda:{region}:{account}:function:[A-Za-z0-9_-]{{1,64}}', data[key])
           and data[key].split(':')[-1].startswith(stack + '-'))
    return data[key]


def _stack(cf, name, account, region):
    response = cf.describe_stacks(StackName=name)
    _check(not response.get('NextToken') and len(response['Stacks']) == 1)
    stack, = response['Stacks']
    _check(stack['StackName'] == name and stack['StackId'].startswith(f'arn:aws:cloudformation:{region}:{account}:stack/{name}/')
           and stack['StackStatus'] in ('CREATE_COMPLETE', 'UPDATE_COMPLETE')
           and stack.get('DriftInformation', {}).get('StackDriftStatus') != 'DRIFTED')
    _check(stack['StackId'].split('/')[-1])
    return stack


def _companion(stack, config, function, database):
    outputs = {row['OutputKey']: row['OutputValue'] for row in stack['Outputs']}
    params = {row['ParameterKey']: row['ParameterValue'] for row in stack['Parameters']}
    _check(len(outputs) == len(stack['Outputs']) and len(params) == len(stack['Parameters'])
           and outputs['FunctionArn'] == function and outputs['ReadFunctionArn'] == function + ':read'
           and params['DatabaseName'] == database and database != config['database']
           and params['SecretArn'] not in (config['app_secret_arn'], config['admin_secret_arn'])
           and re.fullmatch(r'arn:aws:secretsmanager:' + ':'.join(function.split(':')[3:5]) + r':secret:[\w/+=.@-]+',
                            params['SecretArn'], re.ASCII))
    _check(params['ClusterArn'] == config['cluster_arn'])


def _client(session, config, name):
    return closing(session.client(name, region_name=config['region'], config=_SDK, use_ssl=True,
                                  verify=environment.transport_ca_bundle()))


def _cluster(session, config):
    with _client(session, config, 'rds') as rds:
        row, physical = redaction_ledger.describe_cluster(rds, config)
    _check(row['Engine'] == 'aurora-postgresql' and row['Status'] == 'available'
           and row['DatabaseName'] == config['database'] and row['MasterUsername'] == 'maven_admin'
           and len([m for m in row['DBClusterMembers'] if m['IsClusterWriter'] is True]) == 1
           and row['HttpEndpointEnabled'] is True and row['IAMDatabaseAuthenticationEnabled'] is False)
    writer, = (m['DBInstanceIdentifier'] for m in row['DBClusterMembers'] if m['IsClusterWriter'] is True)
    _check(re.fullmatch(r'[a-z][a-z0-9-]{0,62}', writer))
    attached = row['VpcSecurityGroups']
    ids = {g['VpcSecurityGroupId'] for g in attached}
    _check(ids and len(ids) == len(attached) and all(g['Status'] == 'active' for g in attached)
           and all(re.fullmatch(r'sg-[0-9a-f]+', value) for value in ids))
    with _client(session, config, 'ec2') as ec2:
        result = ec2.describe_security_groups(GroupIds=sorted(ids))
    groups = result['SecurityGroups']
    _check(not result.get('NextToken') and len(groups) == len(ids) and {g['GroupId'] for g in groups} == ids
           and all(g['OwnerId'] == config['cluster_arn'].split(':')[4] and g['IpPermissions'] == [] for g in groups))
    _check(type(row['Port']) is int and 0 < row['Port'] <= 65535)
    return {'status': 'isolated_data_api', 'physical_sha256': physical, 'ingress_rules': 0,
            'writer_sha256': fence._sha256_bytes(writer.encode()), 'transport': 'rds_data_local_socket',
            'direct_postgres': 'blocked', 'iam_database_auth': False, 'port': row['Port']}


def _selection(companion_stack, companion_database):
    values = environment.load_environment()
    config = environment.memory_config(values)
    account, region, name = values['MAVEN_ACCOUNT_ID'], config['region'], values['MAVEN_STACK_NAME']
    _check(re.fullmatch(_STACK, name) and re.fullmatch(_STACK, companion_stack)
           and companion_stack != name and re.fullmatch(r'[a-z][a-z0-9_]{0,62}', companion_database)
           and companion_database not in (config['database'], 'postgres', 'template0', 'template1')
           and config['cluster_arn'].split(':')[4] == account == values['MAVEN_AWS_EXPECTED_PRINCIPAL'].split(':')[4]
           and region == values['MAVEN_AWS_REGION'] and Path(values['MAVEN_AWS_LOGIN_CACHE']).expanduser().is_dir())
    return values, config, account, region, name


def _actor(session, config, account, role=None, principal=None):
    with _client(session, config, 'sts') as sts:
        identity = sts.get_caller_identity()
    _check(identity['Account'] == account)
    if role:
        authorized_actor({'requestContext': {'authorizer': {'iam': {'userArn': identity['Arn']}}}}, role)
    else:
        _check(principal and identity['Arn'] == principal)


def inspect(*, companion_stack, companion_database, memory_role=False):
    """Return only bounded status codes and physical identity digest, never locators."""
    report = {'status': 'held', 'database_authority': 'not_probed', 'external_writers': 'not_fenced',
              'primary': 'not_checked', 'companion': 'not_checked', 'cluster': {'status': 'not_checked'}}
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        report['local'] = _libpq()
        _check(type(memory_role) is bool)
        values, config, account, region, name = _selection(companion_stack, companion_database)
        session = environment.selected_aws_session(values, region=region)
        report['identity'] = 'verified'
        with _client(session, config, 'cloudformation') as cf:
            try:
                _check(bootstrap._outputs(_stack(cf, name, account, region)) == config)
                report['primary'] = 'matched'
            except _ERRORS as exc:
                report['primary'] = _reason(exc)
            try:
                function = _selector(companion_stack, account, region, values['MAVEN_AWS_LOGIN_CACHE'])
                report['companion_selector'] = 'matched'
                _companion(_stack(cf, companion_stack, account, region), config, function, companion_database)
                report['companion'] = 'matched_same_cluster'
            except _ERRORS as exc:
                report['companion'] = _reason(exc)
        if memory_role:
            session = selected_session(config, admin=True, environment=values)
            _actor(session, config, account, role=config['admin_role_arn'])
        report['cluster'] = _cluster(session, config)
        if report['primary'] == 'matched' and report['companion'] == 'matched_same_cluster':
            report['status'] = 'metadata_matched_only'
    except _ERRORS as exc:
        report['blocker'] = _reason(exc)
    finally:
        logging.disable(previous)
    return report


def _digest(value):
    return fence._sha256_bytes(fence._canonical_bytes(value))


def _deployment(stack_session, memory_session, companion_stack, companion_database):
    values, config, account, region, name = _selection(companion_stack, companion_database)
    mode = environment.deployment_mode(values)
    if mode == 'role':
        _actor(stack_session, config, account, role=environment._role_binding(values)[0])
    else:
        _check(mode == 'profile')
        _actor(stack_session, config, account, principal=values['MAVEN_DEPLOY_EXPECTED_PRINCIPAL'])
    _actor(memory_session, config, account, role=config['admin_role_arn'])
    function = _selector(companion_stack, account, region, values['MAVEN_AWS_LOGIN_CACHE'])
    with _client(stack_session, config, 'cloudformation') as cf:
        primary = _stack(cf, name, account, region)
        _check(bootstrap._outputs(primary) == config)
        companion = _stack(cf, companion_stack, account, region)
        _companion(companion, config, function, companion_database)
        resource = cf.describe_stack_resource(StackName=companion['StackId'],
                                              LogicalResourceId='RawMailBucket')['StackResourceDetail']
        bucket = resource['PhysicalResourceId']
        _check(resource['StackId'] == companion['StackId'] and resource['LogicalResourceId'] == 'RawMailBucket'
               and resource['ResourceType'] == 'AWS::S3::Bucket'
               and resource['ResourceStatus'] in ('CREATE_COMPLETE', 'UPDATE_COMPLETE')
               and re.fullmatch(r'[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]', bucket)
               and bucket not in (config['journal_bucket'], config.get('skill_bucket')))
    cluster = _cluster(memory_session, config)
    cluster['raw_bucket_sha256'] = fence._sha256_bytes(bucket.encode())
    # Never return stack parameters, resource locators, or credentials. A restored
    # cluster reusing the same ARN, or a replaced stack, needs a new review.
    pin = _digest([config, cluster, primary['StackId'], companion['StackId'], function,
                   companion_database, sorted((p['ParameterKey'], p['ParameterValue'])
                                              for p in companion['Parameters'])])
    return config, dict(cluster, deployment_sha256=pin)


def inspect_deployment(stack_session, memory_session, *, companion_stack, companion_database):
    """CP2 operator metadata check using existing, identity-checked sessions only."""
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        return _deployment(stack_session, memory_session, companion_stack, companion_database)[1]
    except _ERRORS as exc:
        raise fence.FenceError('Deployment metadata not proved: ' + _reason(exc)) from None
    finally:
        logging.disable(previous)


# The signed AWS endpoint identifies the cluster; the PostgreSQL side of the
# Data API is a local socket, not a TLS client connected to the listener port.
_WRITER = "encode(sha256(convert_to(pg_catalog.aurora_db_instance_identifier()::text,'UTF8')),'hex')"
_PORT = "current_setting('port')::int"


def _bound_target(target, proof):
    return dict(target, port=proof['port'], writer_sha256=proof['writer_sha256'])


def _socket_catalog(t):
    _check(re.fullmatch('[0-9a-f]{64}', t['writer_sha256']))
    socket = f"""{_WRITER}='{t['writer_sha256']}'
        AND inet_server_addr() IS NULL AND inet_server_port() IS NULL
        AND inet_client_addr() IS NULL AND inet_client_port() IS NULL
        AND EXISTS (SELECT FROM pg_stat_activity a JOIN pg_stat_ssl s USING(pid)
                    WHERE a.pid=pg_backend_pid() AND a.backend_type='client backend'
                    AND a.client_addr IS NULL AND a.client_port=-1 AND s.ssl IS FALSE)"""
    return aws_fence._catalog(t, server=_WRITER, port=_PORT, transport=socket)


def _drained(t):
    # Missing stats or an unclassifiable backend cannot prove an idle pool.
    return f"""NOT EXISTS (SELECT FROM pg_stat_activity a
        WHERE a.datname=current_database() AND a.pid<>pg_backend_pid() AND
        (a.backend_type='client backend' AND a.client_addr IS NULL AND a.client_port=-1
         AND a.state='idle' AND a.xact_start IS NULL AND a.backend_xid IS NULL AND a.backend_xmin IS NULL
         AND EXISTS (SELECT FROM pg_roles r WHERE r.rolname='{t['role']}'
                     AND a.usename=r.rolname AND a.usesysid=r.oid)) IS NOT TRUE)
        AND NOT EXISTS (SELECT FROM pg_prepared_xacts WHERE database=current_database())"""


def _catalog_sql(t):
    # One statement per Data API call. No interpolated names except identifiers
    # validated before dispatch. A successful query with zero rows proves ACLs
    # without reading a single application record.
    return ('SET TRANSACTION READ ONLY', 'SET LOCAL search_path = pg_catalog, pg_temp',
            "SET LOCAL lock_timeout = '2s'", "SET LOCAL statement_timeout = '5s'",
            f"SELECT ({_socket_catalog(t)})::text, ({_drained(t)}), ({aws_fence._unused(t)}), "
            "current_setting('transaction_read_only') = 'on'",
            f'''SET LOCAL ROLE "{t['role']}"''',
            f'''SELECT "{t['probe_column']}"::text FROM "{t['schema']}"."{t['probe_table']}" LIMIT 0''',
            f"SELECT current_user='{t['role']}' AND session_user='{t['dba']}' AND current_setting('transaction_read_only')='on'")


def _rollback(data, base, tx):
    response = data.rollback_transaction(**base, transactionId=tx)
    _check(response['ResponseMetadata']['HTTPStatusCode'] == 200)


@contextmanager
def _rollback_on_error(data, base, tx):
    try:
        yield
    except BaseException as original:
        # Data API can already have aborted the transaction after a statement
        # failure. A second error must not replace the actionable first one.
        try:
            _rollback(data, base, tx)
        except _ERRORS:
            original.add_note('Secondary rollback not confirmed. Keep the cutover on hold.')
        raise


def _observe(data, config, t):
    base = dict(resourceArn=config['cluster_arn'], secretArn=config['admin_secret_arn'])
    target = dict(base, database=t['database'])
    commands = _catalog_sql(t)
    tx = data.begin_transaction(**target)['transactionId']
    _check(isinstance(tx, str) and tx)
    with _rollback_on_error(data, base, tx):
        def execute(sql):
            response = data.execute_statement(**target, transactionId=tx, sql=sql, continueAfterTimeout=False,
                                              includeResultMetadata=False)
            _check(not response.get('numberOfRecordsUpdated'))
            return response.get('records', [])

        for command in commands[:4]:
            _check(not execute(command))
        row, = execute(commands[4])
        _check(len(row) == 4 and row[1].get('booleanValue') is True and row[3].get('booleanValue') is True
               and type(row[2].get('booleanValue')) is bool)
        observed = json.loads(row[0]['stringValue'])
        _check(observed['tables'] and observed['server'] == t['writer_sha256'] and observed['port'] == t['port']
               and all(re.fullmatch(aws_fence._IDENTIFIER, name) for name, _ in observed['tables']))
        _check(not execute(commands[5]) and not execute(commands[6]))
        (confirmed,), = execute(commands[7])
        _check(confirmed.get('booleanValue') is True)
    _rollback(data, base, tx)
    return observed, row[2]['booleanValue']


def _read_catalog(data, config, t):
    observed, unused = _observe(data, config, t)
    _check(unused)
    return observed


def _probe(data, config, t):
    observed = _read_catalog(data, config, t)
    return dict(table_count=len(observed['tables']), catalog_sha256=_digest(observed),
                commands_sha256=_digest(_catalog_sql(t)), writer_sessions=0, restricted_read=True)


def _approved_pair(scope, approval_key, companion_database, kind):
    _check(isinstance(approval_key, bytes) and approval_key)
    approval = fence.verify_owner_approval(scope, approval_key=approval_key)
    targets = fence._scope_body(scope)['targets']
    _check(len(targets) == 2 and {t['database'] for t in targets} == {'maven', companion_database})
    fields = aws_fence._NAMES | {'kind', 'target_id', 'deployment_sha256'}
    if kind == 'aurora_statement_fence':
        fields.add('catalog_sha256')
    for t in targets:
        _check(t.keys() == fields and t['kind'] == kind and t['dba'] == 'maven_admin'
               and all(re.fullmatch(aws_fence._IDENTIFIER, t[k]) for k in aws_fence._NAMES)
               and not t['schema'].startswith('pg_') and t['schema'] not in ('public', 'information_schema')
               and t['role'] != t['dba'])
        if t['database'] == 'maven':
            _check((t['role'], t['schema'], t['probe_table'], t['probe_column']) ==
                   ('maven_app', 'maven', 'instruction_receipts', 'request_key'))
        else:
            _check(t['role'] != 'maven_app' and t['schema'] != 'maven')
    return approval, targets


def catalog(scope, *, approval_key, stack_session, memory_session, companion_stack, companion_database):
    """Only two signed aurora_catalog targets. No DDL, write probe, receipt or freeze."""
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        approval, targets = _approved_pair(scope, approval_key, companion_database, 'aurora_catalog')
        config, proof = _deployment(stack_session, memory_session, companion_stack, companion_database)
        _check(all(t['deployment_sha256'] == proof['deployment_sha256'] for t in targets))
        with _client(memory_session, config, 'rds-data') as data:
            results = {t['target_id']: _probe(data, config, _bound_target(t, proof)) for t in targets}
        _check(_deployment(stack_session, memory_session, companion_stack, companion_database)[1] == proof)
        return dict(status='catalog_matched_only', scope_digest=approval['scope_digest'],
                    writer_sha256=proof['writer_sha256'], transport=proof['transport'],
                    deployment_sha256=proof['deployment_sha256'], physical_sha256=proof['physical_sha256'],
                    raw_bucket_sha256=proof['raw_bucket_sha256'], targets=results)
    except _ERRORS as exc:
        raise fence.FenceError('Read-only catalog not proved; hold both databases: ' + _reason(exc)) from None
    finally:
        logging.disable(previous)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--companion-stack', required=True)
    parser.add_argument('--companion-database', required=True)
    parser.add_argument('--memory-role', action='store_true', help='Use the pinned memory admin role for RDS/EC2 Describe only.')
    report = inspect(**vars(parser.parse_args()))
    print(json.dumps(report, sort_keys=True))
    return 0 if report['status'] == 'metadata_matched_only' else 2


if __name__ == '__main__':
    raise SystemExit(main())

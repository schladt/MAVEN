"""Exercise the actual MCP boundary without credentials or a cloud service."""
from hashlib import sha256
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools.memory.boundary import save_private
from tools.mcp.server import MavenApplication, create_server
from test_secrets_store import CatalogCloud, EPOCH, HOME_ID, INSTANCE_ID, Session, SecretStore, VALUES, SOURCE


class Cloud(CatalogCloud):
    def close(self):
        pass


def serve_worker_fixture():
    """Run the real MCP entry point with disposable AWS and memory transports."""
    from tools.mcp.server import main
    from tools.memory.adapter_contracts import CONSUME_ROUTE, POLICY_ROUTE, validate_adapter_request
    from test_secret_adapters import definition, invocation, policy, ready

    session = Session()
    store_id = SecretStore(VALUES, session).store_id
    digest = sha256(b'MCP-SYNTHETIC-PRIVATE-VALUE').hexdigest()
    consumer = definition('import hashlib,json,sys; print(json.dumps({"ok": '
                          f'hashlib.sha256(sys.stdin.buffer.read()).hexdigest() == "{digest}"}}))')

    class GrantedCloud(Cloud):
        def __init__(self):
            super().__init__()
            self.spent = set()

        def invoke(self, route, body):
            if route == POLICY_ROUTE:
                return ready({**policy(consumer), 'home_id': HOME_ID})
            if route != CONSUME_ROUTE:
                return super().invoke(route, body)
            validate_adapter_request(route, body)
            attempt = body['invocation']['invocation_id']
            record = self.records['owner.api']
            allowed = invocation(home_id=HOME_ID, invocation_id=attempt, store_id=store_id, secret_name='owner.api',
                                 secret_ref=record['data']['secret_ref'], catalog_record_id=record['record_id'],
                                 catalog_revision=record['revision'])
            if body['grant'] != 'secret-grant-fixture' or body['grant_revision'] != 1 or body['invocation'] != allowed:
                return {'status': 'not_authorized'}
            if attempt in self.spent:
                return {'status': 'claim_conflict'}
            self.spent.add(attempt)
            return ready({'consumed': True, 'invocation_id': attempt, 'invocation_digest': body['invocation_digest']})

    with patch('tools.memory.environment.configured_client', return_value=GrantedCloud()), \
            patch('tools.aws.secret_store.selected_aws_session', return_value=session):
        main()


class SecretMCPTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.home = Path(self.directory.name).resolve() / 'home'
        self.home.mkdir(mode=0o700)
        self.workspace = Path(self.directory.name) / 'ordinary-folder'
        self.workspace.mkdir()
        self.project = self.home.parent.resolve() / 'enabled'
        self.project.mkdir()
        save_private(self.project, '.maven/project.json', {
            'schema': 2, 'root': str(self.project), 'project_id': HOME_ID,
            'instance_id': INSTANCE_ID, 'recovery_epoch': EPOCH})
        self.input = self.home / 'private-input'
        self.input.write_bytes(b'MCP-SYNTHETIC-PRIVATE-VALUE')
        self.input.chmod(0o600)
        self.cloud = Cloud()
        self.session = Session()
        self.store = SecretStore(VALUES, self.session)
        for target, value in (
            ('tools.secret_catalog.ensure_store', VALUES),
            ('tools.secret_catalog.load_home', {'project_id': HOME_ID, 'instance_id': INSTANCE_ID, 'recovery_epoch': EPOCH}),
            ('tools.secret_catalog.SecretStore', self.store),
            ('tools.mcp.secrets.ensure_store', VALUES),
            ('tools.mcp.secrets.SecretStore', self.store),
        ):
            replacement = patch(target, return_value=value)
            replacement.start()
            self.addCleanup(replacement.stop)
        self.app = MavenApplication(home=self.home)
        self.app._unbound_client = self.cloud
        self.addCleanup(self.app.close)
        self.server = create_server(self.app)

    async def call(self, tool, **arguments):
        arguments.setdefault('cwd', str(self.project))
        result = await self.server.call_tool(tool, arguments)
        self.assertIsInstance(result.structured_content, dict)
        self.assertNotIn('MCP-SYNTHETIC-PRIVATE-VALUE', result.model_dump_json())
        return result, result.structured_content

    async def test_explicit_project_command_catalogs_only_the_selected_home_secret(self):
        result, stored = await self.call('maven_secrets', action='store_and_catalog', name='owner.api',
                                       source_path=str(self.input), source=SOURCE)
        self.assertFalse(result.is_error, stored)
        self.assertEqual(stored['state'], 'completed')
        _, record = await self.call('maven_secrets', action='lookup', name='owner.api')
        self.assertEqual(record['record']['data']['key'], 'secret:owner.api')
        self.assertEqual({item['kind'] for item in self.cloud.records.values()}, {'setting'})
        self.assertEqual({item['project_id'] for item in self.cloud.records.values()}, {HOME_ID})
        self.assertFalse((self.workspace / '.maven').exists())
        _, listed = await self.call('maven_secrets', action='list', domain='owner')
        self.assertEqual([item['name'] for item in listed['items']], ['owner.api'])

    async def test_unenabled_workspace_refuses_store_lookup_and_adapters(self):
        for folder in (self.workspace, self.home):
            for tool, arguments in (
                ('maven_secrets', {'action': 'list'}),
                ('maven_secrets', {'action': 'lookup', 'name': 'owner.api'}),
                ('maven_secrets', {'action': 'store_and_catalog', 'name': 'owner.api',
                                   'source_path': str(self.input), 'source': SOURCE}),
                ('maven_secret_adapter', {'action': 'policy', 'parameters': {'slug': 'secret-adapter-demo'}}),
            ):
                with self.subTest(folder=folder, tool=tool, action=arguments['action']):
                    result, _ = await self.call(tool, cwd=str(folder), **arguments)
                    self.assertTrue(result.is_error)
        self.assertFalse(self.session.parameters.versions)
        self.assertFalse(self.cloud.records)

    async def test_adapter_draft_distinguishes_rejection_from_unknown_outcome(self):
        from tools.memory.client import MemoryClientError
        from test_secret_adapters import definition
        parameters = {'slug': 'secret-adapter-fixture', 'title': 'Fixture adapter',
                      'document': definition(), 'owner_source': SOURCE}
        original = None
        for code, status in (('database_statement_rejected', 'failed'), ('outcome_unknown', 'outcome_unknown')):
            with self.subTest(code=code), patch.object(self.cloud, 'invoke', side_effect=MemoryClientError(code)) as invoke:
                response, result = await self.call('maven_secret_adapter', action='draft', parameters=parameters)
                self.assertEqual(response.is_error, status == 'failed', result)
                self.assertEqual(result['status'], status)
                if status == 'failed':
                    self.assertEqual(result['error'], code)
                original = original or result['request']
                self.assertEqual(result['request'], original)
                self.assertEqual(result['request_key'], original['request_key'])
                invoke.assert_called_once()
        self.assertFalse(self.cloud.records)
        self.assertFalse(self.session.parameters.versions)

    async def test_consumed_and_unauthorized_grants_have_specific_safe_mcp_errors(self):
        from tools.memory.client import MemoryClientError
        from tools.memory.adapter_contracts import POLICY_ROUTE, CONSUME_ROUTE
        from test_secret_adapters import invocation, policy, ready
        request = {**invocation(), 'home_id': HOME_ID, 'store_id': self.store.store_id,
                   'secret_ref': {'provider': 'ssm', 'name': '/synthetic/secrets/owner.api:1'}}
        for code, expected in (('claim_conflict', 'invocation_consumed'),
                               ('not_authorized', 'adapter_not_authorized')):
            with self.subTest(code=code):
                def invoke(route, body):
                    if route == POLICY_ROUTE:
                        return ready({**policy(), 'home_id': HOME_ID})
                    self.assertEqual(route, CONSUME_ROUTE)
                    raise MemoryClientError(code, detail='MCP-SYNTHETIC-PRIVATE-VALUE')
                with patch.object(self.cloud, 'invoke', side_effect=invoke), \
                        patch.object(self.store, 'read_secret') as read_secret, \
                        patch('tools.secret_adapters.run_adapter') as run:
                    _, result = await self.call('maven_secret_adapter', action='execute', parameters={
                        'invocation': request, 'grant': 'secret-grant-fixture', 'grant_revision': 1})
                self.assertEqual((result['status'], result['error']), ('blocked', expected))
                self.assertIn('next_action', result)
                read_secret.assert_not_called()
                run.assert_not_called()

    async def test_worker_stdio_can_use_a_secret_only_under_its_normal_consumer_grant(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from tools.home import save_home
        from tools.secret_setup import BINDING_RECEIPT, binding_marker
        from tools.setup_common import atomic_private
        from test_mcp import server_args

        save_home(self.home, root=self.project, project_id=HOME_ID, instance_id=INSTANCE_ID,
                  label='Fixture Home', consent=SOURCE)
        atomic_private(self.home / '.env', ''.join(f'{key}={value}\n' for key, value in VALUES.items()))
        receipt = self.home / BINDING_RECEIPT
        receipt.parent.mkdir(mode=0o700, exist_ok=True)
        atomic_private(receipt, sha256(binding_marker(VALUES)[1].encode()).hexdigest() + '\n')
        args = server_args(self.home, entrypoint='from test_secret_mcp import serve_worker_fixture; serve_worker_fixture()')
        params = StdioServerParameters(command=sys.executable, args=args, cwd=self.workspace,
                                       env={'MAVEN_ROLE': 'worker', 'HOME': str(self.home.parent), 'MAVEN_HOME': str(self.home)})
        async with stdio_client(params) as (rx, tx), ClientSession(rx, tx) as client:
            await client.initialize()

            async def call(tool, *, ok=True, **arguments):
                response = await client.call_tool(tool, {'cwd': str(self.project), **arguments})
                self.assertNotIn('MCP-SYNTHETIC-PRIVATE-VALUE', response.model_dump_json())
                self.assertEqual(response.is_error, not ok, response.content)
                return response.structured_content

            self.assertEqual((await call('maven_context'))['team_role'], 'worker')
            stored = await call('maven_secrets', action='store_and_catalog', name='owner.api',
                                source_path=str(self.input), source=SOURCE)
            self.assertEqual(stored['state'], 'completed')
            lookup = await call('maven_secrets', action='lookup', name='owner.api')
            self.assertEqual(lookup['record']['data']['secret_ref'], {'provider': 'ssm', 'name': '/synthetic/secrets/owner.api:1'})
            prepared = await call('maven_secret_adapter', action='prepare', parameters={
                'adapter': 'secret-adapter-fixture', 'secret_name': 'owner.api', 'parameters': {},
                'purpose': 'offline regression', 'operation': 'check', 'destination': 'fixture.invalid'})
            execution = {'invocation': prepared['invocation'], 'grant': 'secret-grant-fixture', 'grant_revision': 1}
            denied = await call('maven_secret_adapter', action='execute', ok=False,
                                parameters={**execution, 'grant_revision': 2})
            self.assertEqual(denied['error'], 'adapter_not_authorized')
            result = await call('maven_secret_adapter', action='execute', parameters=execution)
            self.assertEqual(result, {'status': 'completed', 'results': {'ok': True}})
            replay = await call('maven_secret_adapter', action='execute', parameters=execution, ok=False)
            self.assertEqual(replay['error'], 'invocation_consumed')

    async def test_pending_catalog_is_not_reported_as_saved_and_can_retry(self):
        self.cloud.fail_before = 'temporarily_unavailable'
        _, pending = await self.call('maven_secrets', action='store_and_catalog', name='owner.api',
                                     source_path=str(self.input), source=SOURCE)
        self.assertEqual((pending['storage'], pending['catalog']), ('stored', 'pending'))
        _, completed = await self.call('maven_secrets', action='retry_catalog', operation_id=pending['operation_id'])
        self.assertEqual(completed['state'], 'completed')
        self.assertEqual(len(self.session.parameters.versions['/synthetic/secrets/owner.api']), 1)

    async def test_reference_corrections_are_returned_before_spending_a_grant(self):
        from test_secret_adapters import invocation
        for reference, error in (
                ({'provider': 'ssm', 'name': '/synthetic/secrets/owner.api'}, 'secret_reference_migration_required'),
                ({'provider': 'secretsmanager', 'name': 'legacy/secret'}, 'unsupported_secret_provider')):
            request = {**invocation(), 'home_id': HOME_ID, 'store_id': self.store.store_id, 'secret_ref': reference}
            with self.subTest(error=error), patch.object(self.cloud, 'invoke') as invoke, \
                    patch.object(self.store, 'read_secret') as read:
                _, result = await self.call('maven_secret_adapter', action='execute', parameters={
                    'invocation': request, 'grant': 'secret-grant-fixture', 'grant_revision': 1})
            self.assertEqual((result['status'], result['error']), ('blocked', error))
            self.assertIn('catalog', result['next_action'])
            invoke.assert_not_called()
            read.assert_not_called()

    async def test_conflict_resolution_uses_reviewed_revision_without_reupload(self):
        await self.call('maven_secrets', action='store_and_catalog', name='owner.api',
                        source_path=str(self.input), source=SOURCE)
        self.cloud.fail_before = 'temporarily_unavailable'
        _, pending = await self.call('maven_secrets', action='store_and_catalog', name='owner.api',
                                     source_path=str(self.input), source=SOURCE, replace=True)
        self.cloud.records['owner.api']['revision'] += 1
        _, conflict = await self.call('maven_secrets', action='retry_catalog', operation_id=pending['operation_id'])
        self.assertEqual(conflict['state'], 'catalog_conflict')
        with patch.object(self.store, 'put') as put:
            _, result = await self.call('maven_secrets', action='resolve_catalog', operation_id=pending['operation_id'],
                expected_revision=conflict['conflict']['expected_revision'], source=SOURCE)
        self.assertEqual(result['state'], 'completed')
        self.assertEqual(result['storage_receipt'], pending['storage_receipt'])
        put.assert_not_called()


if __name__ == '__main__':
    unittest.main()

"""Exercise the installed-protocol surface with actual stdio subprocesses and no cloud config."""
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path
import json
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from tools.memory.boundary import save_private


def server_args(home, *, entrypoint='from tools.mcp.server import main; main()'):
    # Isolate imports from the user's installation, including outside a venv.
    launch = 'import sys,json; sys.path[:]=json.loads(sys.argv.pop(1)); ' + entrypoint
    return ['-I', '-c', launch, json.dumps([str(Path(p).resolve()) for p in sys.path]), '--home', str(home)]


class OfflineStdioTests(unittest.IsolatedAsyncioTestCase):
    def test_switching_nested_project_never_selects_parent_during_rename(self):
        from tools.project import ProjectError
        from tools.project_switch import barrier_path
        from tools.reconcile import select_project
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            home, nested = root / 'installation', root / 'nested'
            home.mkdir()
            nested.mkdir()
            save_private(root, '.maven/project.json', {'schema': 2, 'root': str(root),
                         'project_id': str(uuid4()), 'recovery_epoch': str(uuid4()), 'instance_id': str(uuid4())})
            save_private(home, barrier_path(home, nested).relative_to(home), {'reviewed': True})
            with self.assertRaisesRegex(ProjectError, 'switch in progress'):
                select_project(nested, home)

    async def test_unexpected_tool_failure_returns_a_private_read_only_way_forward(self):
        from unittest.mock import patch
        from tools.mcp.server import create_server
        with patch('tools.mcp.server.consult', side_effect=RuntimeError('private argument')):
            result = await create_server().call_tool('maven_context', {'cwd': '/'})
        self.assertTrue(result.is_error)
        visible = json.loads(result.content[0].text)
        self.assertNotIn('private argument', result.content[0].text)
        self.assertIn('without making changes', visible['next_action'])
        self.assertEqual(visible, result.structured_content)

    async def test_missing_preserved_archive_offers_recovery_without_submitting_a_write(self):
        from unittest.mock import Mock
        from tools.mcp.server import MavenApplication, create_server
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            home, root = base / 'installation', base / 'enabled'
            for folder in (home, root):
                folder.mkdir(mode=0o700)
            identity = {'instance_id': str(uuid4()), 'recovery_epoch': str(uuid4())}
            project, operation = str(uuid4()), str(uuid4())
            binding = {**identity, 'root': str(root), 'project_id': project, 'schema': 2}
            save_private(root, '.maven/project.json', binding)
            archive = base / ('.maven-preserved-' + operation)
            candidate = {'instance_id': identity['instance_id'], 'old_project': binding, 'root': str(root),
                         'operation_id': operation, 'preservation_path': str(archive)}
            save_private(home, f'runtime/project-switches/{operation}.json',
                         {'phase': 'completed', 'intent': {'candidate': candidate}})
            app = MavenApplication(home=home)
            client = Mock(config=identity)
            client.invoke.return_value = {'status': 'ready', 'data': {
                'total': 0, 'token': 'a'*64, 'targets': [], 'more': False}}
            app._unbound_client = client
            result = await create_server(app).call_tool('maven_reconcile', {
                'cwd': str(root), 'project_id': project, 'action': 'inspect'})
            self.assertTrue(result.is_error)
            self.assertIn(archive.name, result.structured_content['error'])
            recovery = result.structured_content['next_action']
            self.assertIn('original preserved directory', recovery)
            self.assertIn('another installation', recovery)
            self.assertEqual(json.loads(result.content[0].text)['next_action'], recovery)
            self.assertEqual([c.args[0] for c in client.invoke.call_args_list], ['/v1/reconcile/markers'])
            self.assertFalse(archive.exists())

    async def test_legacy_reconcile_apply_requires_review_without_executing_choices(self):
        from unittest.mock import Mock
        from tools.mcp.server import MavenApplication, create_server
        from tools.reconcile_local import LocalStore
        from tools.reconcile_records import make_change

        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            home, root, remote = base / 'installation', base / 'local', base / 'cloud'
            for folder in (home, root, remote):
                folder.mkdir(mode=0o700)
            identity = {'instance_id': str(uuid4()), 'recovery_epoch': str(uuid4())}
            project, key = str(uuid4()), str(uuid4())
            save_private(root, '.maven/project.json', {**identity, 'schema': 2, 'root': str(root), 'project_id': project})
            local, cloud = LocalStore(root, project), LocalStore(remote, project)
            record = make_change(None, 'entity', {'type': 'fixture', 'name': 'Example'}, 'Fixture', record_id=key)
            local.apply([record], local.inventory()['token'])
            before = local.inventory(), cloud.inventory()
            app = MavenApplication(home=home)
            app._unbound_client = Mock(config=identity)
            with patch('tools.memory.reconcile_cloud.CloudStore', return_value=cloud):
                result = await create_server(app).call_tool('maven_reconcile', {
                    'cwd': str(root), 'project_id': project, 'action': 'apply',
                    'local_token': before[0]['token'], 'cloud_token': before[1]['token'],
                    'choices': [{'id': key, 'take': 'local', 'reason': 'Use the local correction'}]})
            self.assertTrue(result.is_error)
            error = result.structured_content
            self.assertEqual((error['status'], error['error']), ('blocked', 'review_required'))
            self.assertEqual(json.loads(result.content[0].text), error)
            self.assertIn('complete whole-project review', error['detail'])
            for step in ('action="review"', 'no tokens', 'review_cursor', 'local_token', 'cloud_token',
                         'apply explicit choices', 'review_receipt'):
                self.assertIn(step, error['next_action'])
            self.assertEqual((local.inventory(), cloud.inventory()), before)

    async def test_mcp_reconcile_stepped_apply_cursor_completes_and_verifies(self):
        from unittest.mock import Mock
        from tools.mcp.server import MavenApplication, create_server
        from tools.reconcile_local import LocalStore
        from tools.reconcile_records import make_change

        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            home, root, remote = base / 'installation', base / 'local', base / 'cloud'
            for folder in (home, root, remote):
                folder.mkdir(mode=0o700)
            identity = {'instance_id': str(uuid4()), 'recovery_epoch': str(uuid4())}
            project = str(uuid4())
            save_private(root, '.maven/project.json', {**identity, 'schema': 2, 'root': str(root), 'project_id': project})
            local, cloud = LocalStore(root, project), LocalStore(remote, project)
            records = [make_change(None, 'entity', {'type': 'fixture', 'name': f'Item {i}'}, 'Fixture', record_id=str(uuid4()))
                       for i in range(60)]
            for start in range(0, len(records), 50):
                local.apply(records[start:start + 50], local.inventory()['token'])
            cloud.marker_pages = lambda _p=None: iter([[]])
            app = MavenApplication(home=home)
            app._unbound_client = Mock(config=identity)
            server = create_server(app)
            with patch('tools.memory.reconcile_cloud.CloudStore', return_value=cloud), \
                    patch('tools.reconcile_batch._APPLY_BUDGET_SECONDS', 0.0):
                rev = await server.call_tool('maven_reconcile', {
                    'cwd': str(root), 'project_id': project, 'action': 'review', 'limit': 200})
                self.assertFalse(rev.is_error)
                r = rev.structured_content
                self.assertIn('review_receipt', r)
                choices = [{'id': e['record']['id'], 'take': 'local', 'reason': 'Reviewed'} for e in records]
                step1 = await server.call_tool('maven_reconcile', {
                    'cwd': str(root), 'project_id': project, 'action': 'apply',
                    'local_token': r['local_token'], 'cloud_token': r['cloud_token'],
                    'review_receipt': r['review_receipt'], 'choices': choices})
                self.assertFalse(step1.is_error)
                s1 = step1.structured_content
                self.assertEqual((s1['status'], s1['completed_batches'], s1['remaining_batches']),
                                 ('apply_in_progress', 1, 1))
                step2 = await server.call_tool('maven_reconcile', {
                    'cwd': str(root), 'project_id': project, 'action': 'apply',
                    'local_token': s1['local_token'], 'cloud_token': s1['cloud_token'],
                    'apply_cursor': s1['apply_cursor']})
                self.assertFalse(step2.is_error)
                s2 = step2.structured_content
                self.assertEqual((s2['status'], s2['verified'], s2['batches']), ('synced', True, 2))
                self.assertEqual(len(cloud.inventory()['items']), 60)

    async def test_omp_worker_can_capture_but_only_a_leader_can_reconcile(self):
        from tools.harness import _mcp_change
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            root, home, ordinary = base / 'enabled', base / 'instance', base / 'ordinary'
            for path in (root, home, ordinary):
                path.mkdir(mode=0o700)
            project = str(uuid4())
            save_private(root, '.maven/project.json', {'schema': 2, 'root': str(root), 'project_id': project,
                         'recovery_epoch': str(uuid4()), 'instance_id': str(uuid4())})
            with patch.object(Path, 'home', return_value=base):
                server = _mcp_change(home, 'omp', base / 'mcp.json', None, {}).receipt['value']
            selected = {'cwd': str(root), 'project_id': project}

            @asynccontextmanager
            async def connect(role=None):
                # Expand OMP's per-process selectors; run the candidate with the real stdio SDK.
                args = [a.replace('${MAVEN_ROLE:-leader}', role or 'leader')
                        .replace('${MAVEN_TEAM_DIRECTORY:-}', '').replace('${HC_TERMINAL_ID:-}', '')
                        for a in server['args']]
                self.assertEqual(args.pop(), str(home / 'venv/bin/maven-mcp'))
                params = StdioServerParameters(command=server['command'], args=[*args, sys.executable, *server_args(home)],
                                              env=server['env'], cwd=ordinary)
                async with stdio_client(params) as (rx, tx), ClientSession(rx, tx) as client:
                    await client.initialize()
                    yield client

            async def call(client, name, args, *, ok=True):
                result = await client.call_tool(name, args)
                self.assertEqual(not result.is_error, ok, (name, result.content))
                return result.structured_content

            # Unset role in the same profile remains a leader; seed a real conditional write.
            async with connect() as leader:
                context = await call(leader, 'maven_context', {'cwd': str(root)})
                self.assertNotIn('team_role', context)
                leader_receipt = await call(leader, 'maven_context', {'cwd': str(root), 'view': 'receipt'})
                self.assertEqual(leader_receipt['team_role'], 'leader')
                write = {**selected, 'expected_token': context['active']['token'], 'kind': 'brief',
                         'data': {'purpose': 'Leader-authored fixture'}, 'reason': 'Synthetic project'}
                saved = await call(leader, 'maven_local_write', write)
            write.update(expected_token=saved['token'], data={'purpose': 'Worker-authored fixture'})

            async with connect('worker') as worker:
                context = await call(worker, 'maven_context', {'cwd': str(root)})
                self.assertEqual(context['team_role'], 'worker')
                self.assertEqual(context['active']['token'], saved['token'])
                child = root / 'nested'
                child.mkdir()
                receipt = await call(worker, 'maven_context', {'cwd': str(child), 'view': 'receipt'})
                self.assertEqual(receipt, {**{k: context[k] for k in ('status', 'error', 'next_action')},
                                           'team_role': 'worker', 'project_id': project,
                                           'root_sha256': sha256(str(root).encode()).hexdigest()})
                unavailable = await call(worker, 'maven_context', {'cwd': str(ordinary), 'view': 'receipt'})
                self.assertEqual(unavailable['status'], 'unavailable')
                self.assertNotIn('root_sha256', unavailable)
                orient = await call(worker, 'maven_orient', {'cwd': str(root)})
                self.assertEqual(orient['brief']['data']['purpose'], 'Leader-authored fixture')
                inventory = await call(worker, 'maven_local_read', {**selected, 'kind': 'brief'})
                self.assertIn(saved['id'], [i['id'] for i in inventory['items']])
                pending = await call(worker, 'maven_workspace', {'cwd': str(root), 'action': 'intake-pending'})
                self.assertEqual(pending['pending']['files'], 0)

                captured = await call(worker, 'maven_local_write', write)
                self.assertEqual(captured['id'], saved['id'])
                stale = await call(worker, 'maven_local_write', write, ok=False)
                self.assertEqual(stale['error'], 'view_conflict')
                for action in ('review', 'inspect', 'read', 'apply', 'verify'):
                    with self.subTest(action=action):
                        blocked = await call(worker, 'maven_reconcile',
                                             {**selected, 'action': action, 'interactive_login': True}, ok=False)
                        self.assertEqual((blocked['status'], blocked['error']), ('blocked', 'worker_reconcile_restricted'))
                        self.assertIn('leader', blocked['next_action'])

            async with connect() as leader:
                context = await call(leader, 'maven_context', {'cwd': str(root)})
                self.assertEqual(context['active']['token'], captured['token'])
                self.assertEqual(context['active']['brief']['data']['purpose'], 'Worker-authored fixture')

    async def test_worker_and_leader_can_create_and_correct_disjoint_ids_from_one_view(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            root, home = base / 'enabled', base / 'instance'
            root.mkdir(mode=0o700)
            home.mkdir(mode=0o700)
            project, first, second = (str(uuid4()) for _ in range(3))
            save_private(root, '.maven/project.json', {'schema': 2, 'root': str(root), 'project_id': project,
                         'recovery_epoch': str(uuid4()), 'instance_id': str(uuid4())})
            selected = {'cwd': str(root), 'project_id': project}

            @asynccontextmanager
            async def connect(role):
                params = StdioServerParameters(command=sys.executable, args=server_args(home), env={'MAVEN_ROLE': role})
                async with stdio_client(params) as (rx, tx), ClientSession(rx, tx) as client:
                    await client.initialize()
                    yield client

            async def call(client, tool, args, *, conflict=False):
                result = await client.call_tool(tool, args)
                self.assertEqual(result.is_error, conflict, result.content)
                if conflict:
                    self.assertEqual(result.structured_content['error'], 'view_conflict')
                return result.structured_content

            async def observe(client, key):
                context = await call(client, 'maven_context', {'cwd': str(root)})
                args = {**selected, 'expected_token': context['active']['token']}
                read = await call(client, 'maven_local_read', {**args, 'ids': [key], 'for_write': True})
                return read['records'][0], {**args, 'id': key, 'write_guard': read['write_guard'],
                                           'kind': 'risk', 'reason': 'Independent finding'}

            async with connect('worker') as worker, connect('leader') as leader:
                missing, a = await observe(worker, first)
                self.assertEqual(missing, {'id': first, 'absent': True})
                _, b = await observe(leader, second)
                _, collision = await observe(leader, first)
                one = {'title': 'Missing logs', 'state': 'open'}
                two = {'title': 'Missing alerts', 'state': 'open'}
                await call(leader, 'maven_local_write', {**b, 'data': two})
                await call(worker, 'maven_local_write', {**a, 'data': one})
                await call(leader, 'maven_local_write', {**collision, 'data': two}, conflict=True)

                current, a = await observe(worker, first)
                self.assertEqual(current['record']['data'], one)
                self.assertNotIn('history', current)
                _, b = await observe(leader, second)
                _, collision = await observe(leader, first)
                await call(worker, 'maven_local_write', {**a, 'data': {**one, 'state': 'closed'}})
                saved = await call(leader, 'maven_local_write', {**b, 'data': {**two, 'state': 'mitigated'}})
                await call(leader, 'maven_local_write', {**collision, 'data': one}, conflict=True)
                read = await call(worker, 'maven_local_read', {**selected, 'ids': [first, second],
                                  'expected_token': saved['token'], 'include_history': True, 'for_write': True})
                self.assertEqual([item['record']['data']['state'] for item in read['records']], ['closed', 'mitigated'])
                self.assertEqual([item['history'][0]['record']['data'] for item in read['records']], [one, two])

    async def test_independent_harnesses_see_durable_local_knowledge_without_login_or_exit_steps(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            root, home, ordinary = base / 'enabled', base / 'installation', base / 'ordinary'
            for path in (root, home, ordinary):
                path.mkdir(mode=0o700)
            child = root / 'nested'
            child.mkdir()
            project = str(uuid4())
            save_private(root, '.maven/project.json', {'schema': 2, 'root': str(root), 'project_id': project,
                         'recovery_epoch': str(uuid4()), 'instance_id': str(uuid4())})
            params = StdioServerParameters(command=sys.executable, args=server_args(home))
            async def call(client, name, args, *, ok=True):
                result = await client.call_tool(name, args)
                self.assertEqual(not result.is_error, ok, result.content)
                return result.structured_content
            selected = {'cwd': str(child), 'project_id': project}
            async with stdio_client(params) as (rx, tx), ClientSession(rx, tx) as client:
                await client.initialize()
                self.assertEqual((await call(client, 'maven_orient', {'cwd': str(ordinary)}))['status'], 'not_enabled')
                self.assertFalse((ordinary / '.maven').exists())
                context = await call(client, 'maven_context', {'cwd': str(child)})
                self.assertEqual(context['status'], 'partial')  # No configured Nexus.
                self.assertIsNone(context['nexus'])
                self.assertIn('Nexus workspace', context['next_action'])
                invalid = await call(client, 'maven_reconcile', {'action': 'PRIVATE-INVALID-VALUE'}, ok=False)
                self.assertIn('argument', invalid['next_action'])
                self.assertNotIn('PRIVATE-INVALID-VALUE', json.dumps(invalid))
                self.assertNotIn('turn_key', context)
                state = context['active']
                write = await call(client, 'maven_local_write', {**selected, 'expected_token': state['token'],
                    'kind': 'brief', 'data': {'purpose': 'Measure verified offline progress.'}, 'reason': 'Owner scope'})
                self.assertEqual(write['id'], state['brief_id'])
                await call(client, 'maven_local_write', {**selected, 'expected_token': state['token'], 'kind': 'brief',
                    'data': {'purpose': 'Stale concurrent change'}, 'reason': 'Concurrent edit'}, ok=False)
            # A fresh transport knows nothing about its predecessor. No wrap-up or cloud credentials.
            async with stdio_client(params) as (rx, tx), ClientSession(rx, tx) as client:
                await client.initialize()
                context = await call(client, 'maven_context', {'cwd': str(root)})
                state = context['active']
                self.assertEqual(state['brief']['data']['purpose'], 'Measure verified offline progress.')
                self.assertFalse(context['cloud_checked'])
                other = {**selected, 'project_id': str(uuid4()), 'expected_token': state['token']}
                await call(client, 'maven_local_write', {**other, 'kind': 'brief', 'data': {'purpose': 'wrong scope'},
                           'reason': 'Wrong selected project'}, ok=False)
                await call(client, 'maven_reconcile', {**selected, 'action': 'verify'}, ok=False)
                change = await call(client, 'maven_local_write', {**selected, 'expected_token': state['token'],
                    'kind': 'outcome', 'data': {'title': 'Adjusted fixture files', 'occurred_on': '2026-11-27',
                    'observed': 'The generated files matched the expected result.'}, 'reason': 'Verified'})
                self.assertTrue(change['changed'])
                bad = await call(client, 'maven_local_write', {**selected, 'expected_token': change['token'],
                    'kind': 'setting', 'data': {'category': 'preference', 'summary': 'Unscoped'}, 'reason': 'Bad'},
                    ok=False)
                self.assertIn('preference', bad['error'])
                self.assertNotIn('changed', bad)
                oversized = await call(client, 'maven_local_write', {**selected, 'expected_token': change['token'],
                    'kind': 'reference', 'data': {'name': 'Test', 'read_when': 'At review', 'state': 'active',
                    'as_of': '2026-11-27', 'body': 'x' * 7001}, 'reason': 'Check rejection'}, ok=False)
                for detail in ('body', '7000', '7001'):
                    self.assertIn(detail, oversized['error'])
                self.assertNotIn('x' * 16, json.dumps(oversized))
                again = (await call(client, 'maven_context', {'cwd': str(child)}))['active']
                self.assertEqual(again['token'], change['token'])
                self.assertEqual(again['brief'], state['brief'])
                inventory = await call(client, 'maven_local_read', {**selected, 'kind': 'outcome'})
                self.assertEqual([i['id'] for i in inventory['items']], [change['id']])
                corrected = await call(client, 'maven_local_write', {**selected, 'expected_token': change['token'],
                    'id': change['id'], 'kind': 'outcome', 'data': {'title': 'Fixture reproduced',
                    'occurred_on': '2026-11-27', 'observed': 'A second run matched.'}, 'reason': 'Repeat run'})
                self.assertTrue(corrected['changed'])
                inventory = await call(client, 'maven_local_read', {**selected, 'kind': 'outcome'})
                exact = {**selected, 'expected_token': inventory['token'], 'ids': [change['id']]}
                current, = (await call(client, 'maven_local_read', exact))['records']
                self.assertNotIn('history', current)
                self.assertEqual(current['record']['data']['observed'], 'A second run matched.')
                full, = (await call(client, 'maven_local_read', {**exact, 'include_history': True}))['records']
                self.assertEqual(full['history'][0]['record']['data']['title'], 'Adjusted fixture files')
                self.assertFalse((home / 'runtime' / 'turns').exists())
                self.assertNotIn('maven_turn', [tool.name for tool in (await client.list_tools()).tools])

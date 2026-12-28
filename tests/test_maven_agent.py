"""Focused disposable tests for tools.maven.agent stdio MCP and per-project scope enforcement."""
from __future__ import annotations

from contextlib import asynccontextmanager, closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import unittest
from uuid import uuid4

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tests.maven_nexus import activate_nexus
from tools.maven import agent, continuity, secret_consumers, secrets, service
from tools.memory.skills import prepare_bundle
from tools.maven.runtime import Runtime
from tools.maven.store import Store


def _bind_workspace(rt: Runtime, project_id: str, ws_id: str, ws_dir: Path) -> None:
    args = {
        'project_id': project_id,
        'id': ws_id,
        'request_id': f'ws-{ws_id}',
        'data': {'device_id': rt.device, 'path': str(ws_dir.resolve())},
    }
    preview = rt.dispatch('workspace.preview', args)['preview']
    rt.dispatch('workspace.save', {**args, 'preview': preview}, channel='owner')


def _service_access(store, vault):
    secrets._get_local_config(store)
    for key, value in {'os_backend': secrets._service_backend(), 'unattended_enabled': True,
                       'default_mode': '1password', '1password_access': dict(mode='service', vault_id=vault)}.items():
        secrets._set_local_config_key(store, key, value, secrets._now_iso())


class TestMavenAgentStdioMCP(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.svc_dir = Path(tempfile.mkdtemp(prefix='mv-mcp-')).resolve()
        os.chmod(self.svc_dir, 0o700)
        self.work_base = Path(tempfile.mkdtemp(prefix='mv-ws-')).resolve()
        os.chmod(self.work_base, 0o700)
        self.ws_a = self.work_base / 'project-alpha'
        self.ws_b = self.work_base / 'project-beta'
        self.ws_unbound = self.work_base / 'unbound-dir'
        for d in (self.ws_a, self.ws_b, self.ws_unbound):
            d.mkdir(mode=0o700)

        self.rt = Runtime(self.svc_dir)
        self.ready = threading.Event()
        self.srv_thread = threading.Thread(
            target=service.serve,
            args=(self.rt,),
            kwargs={'ready': lambda _: self.ready.set()},
            daemon=True,
        )
        self.srv_thread.start()
        self.assertTrue(self.ready.wait(timeout=5))

        self.pid_a = str(uuid4())
        self.pid_b = str(uuid4())
        self.pid_folderless = str(uuid4())
        for pid, title in (
            (self.pid_a, 'Synthetic Alpha'),
            (self.pid_b, 'Synthetic Beta'),
            (self.pid_folderless, 'Synthetic Folderless'),
        ):
            service.request(self.svc_dir, 'project.save', {
                'project_id': pid,
                'id': pid,
                'data': {'title': title, 'state': 'active'},
                'request_id': f'p-{pid[:8]}',
            })
        _bind_workspace(self.rt, self.pid_a, 'ws-a', self.ws_a)
        _bind_workspace(self.rt, self.pid_b, 'ws-b', self.ws_b)

        # Seed distinct turns into Alpha and Beta for continuity/recall linkage checks.
        with closing(Store(self.svc_dir)) as st:
            continuity.handle(st, 'turn.append', {
                'project_id': self.pid_a,
                'harness': 'omp',
                'harness_session_id': 's-alpha',
                'role': 'owner',
                'content': 'Alpha milestone: keep sqlite WAL enabled locally.',
                'created_at': '2026-12-22T01:00:00Z',
            })
            continuity.handle(st, 'turn.append', {
                'project_id': self.pid_b,
                'harness': 'agy',
                'harness_session_id': 's-beta',
                'role': 'owner',
                'content': 'Beta secret marker: isolate beta metrics only.',
                'created_at': '2026-12-22T02:00:00Z',
            })

    def tearDown(self) -> None:
        self.rt.stop.set()
        self.srv_thread.join(timeout=3)
        shutil.rmtree(self.svc_dir, ignore_errors=True)
        shutil.rmtree(self.work_base, ignore_errors=True)

    @asynccontextmanager
    async def _connect_mcp(self, project_id: str, *, cwd: Path, extra_env: dict[str, str] | None = None):
        repo_root = str(Path(__file__).resolve().parents[1])
        env = {k: v for k, v in os.environ.items() if k not in ('MAVEN_PROJECT_ID', 'MAVEN_ROOT')}
        inherited = [p for p in env.get('PYTHONPATH', '').split(os.pathsep) if p]
        if repo_root not in inherited:
            inherited.insert(0, repo_root)
        env['PYTHONPATH'] = os.pathsep.join(inherited)
        if extra_env:
            env.update(extra_env)
        params = StdioServerParameters(
            command=sys.executable,
            args=['-B', '-m', 'tools.maven.cli', '--root', str(self.svc_dir), 'mcp', '--project', project_id],
            env=env,
            cwd=str(cwd),
        )
        async with stdio_client(params) as (rx, tx), ClientSession(rx, tx) as client:
            await client.initialize()
            yield client

    async def _call(self, client: ClientSession, name: str, args: dict | None = None) -> dict:
        res = await client.call_tool(name, args or {})
        self.assertFalse(res.is_error, (name, res.content))
        self.assertIsNotNone(res.structured_content, (name, 'expected MCP structuredContent'))
        self.assertEqual(res.structured_content, json.loads(res.content[0].text))
        return res.structured_content

    async def test_stdio_mcp_end_to_end_tasks_propose_continuity_and_single_project_recall(self) -> None:
        with closing(Store(self.svc_dir)) as store:
            row = store.get(self.pid_a, 'workspace', 'ws-a')
            store.put(self.pid_a, 'workspace', 'ws-a', dict(row['data'], device=self.ws_a.stat().st_dev + 1),
                      expected=row['revision'], request_id='historical-alpha')
        async with self._connect_mcp(self.pid_a, cwd=self.ws_a) as client:
            tool_names = {t.name for t in (await client.list_tools()).tools}
            self.assertTrue({
                'maven_project_scope',
                'maven_tasks',
                'maven_search',
                'maven_save_task',
                'maven_propose',
                'maven_receipt',
                'maven_continuity_status',
                'maven_recall',
            } <= tool_names)

            scope = await self._call(client, 'maven_project_scope')
            self.assertEqual(scope['project_id'], self.pid_a)
            self.assertEqual(scope['scope'], 'project_only')
            self.assertTrue(scope['workspace_bound'])
            self.assertEqual(await self._call(client, 'maven_secret_consumers'), {'consumers': []})
            denied = await client.call_tool('maven_use_secret', {'consumer': 'unapproved'})
            self.assertTrue(denied.is_error)
            self.assertIn('Consumer failure: approval', denied.content[0].text)

            saved = await self._call(client, 'maven_save_task', {
                'id': 'task-a1',
                'data': {'title': 'Verify local MCP task flow'},
                'request_id': 'req-task-a1',
            })
            self.assertEqual(saved['id'], 'task-a1')

            receipt = await self._call(client, 'maven_receipt', {'request_id': 'req-task-a1'})
            self.assertEqual(receipt['status'], 'saved_here')

            prop1 = await self._call(client, 'maven_propose', {
                'id': 'know-a1',
                'title': 'Local MCP design',
                'body': 'Initial proposal body.',
                'request_id': 'req-prop-1',
            })
            prop2 = await self._call(client, 'maven_propose', {
                'id': 'know-a1',
                'title': 'Local MCP design v2',
                'body': 'Updated proposal body.',
                'request_id': 'req-prop-2',
                'expected': prop1['revision'],
            })
            self.assertNotEqual(prop1['revision'], prop2['revision'])

            search = await self._call(client, 'maven_search', {'query': 'Updated proposal'})
            self.assertEqual([i['id'] for i in search['items']], ['know-a1'])

            st = await self._call(client, 'maven_continuity_status')
            self.assertEqual(st['project_id'], self.pid_a)
            self.assertEqual(st['captured_turn_count'], 1)

            recalled = await self._call(client, 'maven_recall', {
                'command': '/recall WAL',
                'harness': 'omp',
                'harness_session_id': 'mcp-s1',
                'current_tokens': 1000,
            })
            self.assertEqual(recalled['source_project_id'], self.pid_a)
            self.assertIn('keep sqlite WAL enabled locally', recalled['rendered_context'])
            self.assertNotIn('Beta secret marker', recalled['rendered_context'])
            self.assertFalse(recalled['confirmed_loaded'])

            # Attempting cross-project recall via --project inside MCP MUST fail!
            cross = await client.call_tool('maven_recall', {
                'command': f'/recall --project {self.pid_b}',
                'harness': 'omp',
                'harness_session_id': 'mcp-s1',
            })
            self.assertTrue(cross.is_error)

    async def test_register_reference_only_from_current_workspace_without_replacing_skill_links(self):
        home = self.work_base / 'home'
        release = home / '.maven/local-releases/sample'
        source = release / 'skill'
        source.mkdir(parents=True)
        files = []
        for path, body in [('adapter.py', b'pass'), ('mss.json', b'{"module":"adapter.py","fields":{"token":"read"}}')]:
            (source / path).write_bytes(body)
            files.append(dict(path=path, size_bytes=len(body), sha256=hashlib.sha256(body).hexdigest()))
        bundle = prepare_bundle(source, dict(format_version=1, slug='sample', version='1', files=files), release / 'bundle.zip')
        bundle.pop('output')
        bundle['load_policy'] = 'on-demand'
        slot = release / bundle['sha256']
        slot.mkdir()
        (slot / 'bundle.json').write_text(json.dumps(bundle))
        (release / 'bundle.zip').rename(slot / 'bundle.zip')
        source.rename(slot / 'skill')
        link = home / '.maven/skills/sample'
        link.parent.mkdir()
        link.symlink_to(slot / 'skill')
        vault = 'a' * 26
        refs = {'token': f'op://{vault}/{"b"*26}/password'}
        args = dict(kind='skill', skill='sample', profile='work', inputs=refs)
        tool = 'maven_register_secret'
        async with self._connect_mcp(self.pid_a, cwd=self.ws_a, extra_env={'HOME': str(home)}) as client:
            self.assertIn(tool, {t.name for t in (await client.list_tools()).tools})
            with closing(Store(self.svc_dir)) as store:
                self.assertTrue((await client.call_tool(tool, args)).is_error)
                _service_access(store, 'c' * 26)
                for override in (dict(inputs={'token': 'raw-value'}), dict(inputs={'token': f'op://{vault}/Work/password'}),
                                 dict(inputs={'token': f'op://{"c"*25}/{"b"*26}/password'}), dict(kind='desktop'),
                                 dict(project_id=self.pid_b), dict(project_id=None), dict(name='wrong-kind'),
                                 dict(service_account_token='raw-value'),
                                 dict(token_source='prompt'), dict(command='raw-value'), dict(inputs={}),
                                 dict(kind='service', name='test', vault_id=vault)):
                    failure = await client.call_tool(tool, {**args, **override})
                    self.assertTrue(failure.is_error)
                    self.assertNotIn('raw-value', repr(failure.content))
                    self.assertNotIn('op://', repr(failure.content))
                self.assertIsNone(secret_consumers._grant(store, 'desktop', 'sample:work'))
                program = dict(kind='program', name='other', program='/untrusted/program.py', vault_id=vault,
                               inputs=refs, skill=None, profile=None)
                rejected = await client.call_tool(tool, program)
                self.assertTrue(rejected.is_error)
                self.assertIn('Registration held: program', rejected.content[0].text)
                self.assertNotIn(program['program'], rejected.content[0].text)
                for payload in (dict(args, name=None, vault_id=None, program=None), args):
                    self.assertEqual(await self._call(client, tool, payload), {'status': 'linked'})
                changed = dict(args, inputs={'token': f'op://{vault}/{"d"*26}/password'})
                self.assertTrue((await client.call_tool(tool, changed)).is_error)
                saved = secret_consumers._grant(store, 'desktop', 'sample:work')
                self.assertEqual(saved['inputs']['token']['reference'], refs['token'])
                self.assertNotIn('op://', json.dumps(store.export_records()))
                binding = store.get(self.pid_a, 'workspace', 'ws-a')
                store.put(self.pid_a, 'workspace', 'ws-a', dict(binding['data'], detached=True),
                          expected=binding['revision'], request_id='detach-registration')
                self.assertTrue((await client.call_tool(tool, dict(args, profile='other'))).is_error)
                self.assertIsNone(secret_consumers._grant(store, 'desktop', 'sample:other'))

        workspace = self.work_base / 'control'
        nexus, _ = activate_nexus(self.svc_dir, workspace)
        async with self._connect_mcp(nexus, cwd=workspace, extra_env={'HOME':str(home)}) as client:
            self.assertEqual(await self._call(client, tool, args), {'status': 'linked'})
            self.assertEqual(await self._call(client, 'maven_secret_consumers'), {'consumers': []})

    async def test_nexus_recall_sessions_survive_symlink_launch_without_sharing_default_history(self) -> None:
        workspace = self.work_base / 'control'
        nexus, _ = activate_nexus(self.svc_dir, workspace)
        alias = self.work_base / 'alias'
        alias.symlink_to(workspace, target_is_directory=True)
        args = {'project_id': self.pid_b, 'command': '/recall metrics'}
        explicit = dict(args, harness_session_id='continued')
        for index, cwd in enumerate((alias, workspace)):
            async with self._connect_mcp(nexus, cwd=cwd) as client:
                self.assertEqual((await self._call(client, 'maven_project_scope'))['scope'], 'nexus')
                first = await self._call(client, 'maven_recall', args)
                self.assertIn('isolate beta metrics', first['rendered_context'])
                self.assertEqual((await self._call(client, 'maven_recall', args))['recalled_count'], 0)
                shared = await self._call(client, 'maven_recall', explicit)
                self.assertEqual(shared['recalled_count'], 1 if index == 0 else 0)

    async def test_nexus_portfolio_reads_and_loss_of_binding(self) -> None:
        workspace = self.work_base / 'control'
        nexus, binding = activate_nexus(self.svc_dir, workspace)
        with closing(Store(self.svc_dir)) as st:
            old = st.put(self.pid_b, 'knowledge', 'terms', {'title': 'Pricing', 'body': 'prior terms'},
                         expected=None, request_id='prior')
            st.put(self.pid_b, 'knowledge', 'terms', {'title': 'Pricing', 'body': 'private renewal terms',
                   'classification': 'sensitive'}, expected=old['revision'], request_id='now')
            st.put(self.pid_folderless, 'task', 'renew', {'title': 'Review renewal', 'state': 'open'},
                   expected=None, request_id='renew')
            st.put(self.pid_a, 'knowledge', 'closed', {'title': 'Renewal', 'body': 'withdrawn'},
                   expected=None, request_id='closed')
            st.restrict('project', self.pid_a, destinations=['model'])
            _service_access(st, 'a'*26)
            secrets.handle(st, 'secret.1password.register', dict(project_id=self.pid_b, secret_id='billing',
                reference=f'op://{"a"*26}/{"b"*26}/password', authorized_consumers=['billing-check']))

        async with self._connect_mcp(nexus, cwd=workspace) as client:
            scope = await self._call(client, 'maven_project_scope')
            self.assertEqual(scope['scope'], 'nexus')
            self.assertEqual({r['project_id'] for r in scope['projects']}, {nexus, self.pid_b, self.pid_folderless})
            first = await self._call(client, 'maven_search', {'query': 'renewal', 'limit': 1})
            second = await self._call(client, 'maven_search', {'query': 'renewal', 'offset': first['next_offset']})
            self.assertEqual({r['id'] for r in first['items'] + second['items']}, {'terms', 'renew'})
            target = {'project_id': self.pid_b}
            hits = await self._call(client, 'maven_search', dict(target, query='renewal'))
            self.assertEqual([r['data']['body'] for r in hits['items']], ['private renewal terms'])
            history = await self._call(client, 'maven_records', dict(target, kind='knowledge', record_id='terms', history=True))
            self.assertEqual([r['data']['body'] for r in history['items']], ['prior terms', 'private renewal terms'])
            tasks = await self._call(client, 'maven_tasks', {'project_id': self.pid_folderless})
            self.assertEqual([r['id'] for r in tasks['items']], ['renew'])
            self.assertEqual((await self._call(client, 'maven_tasks'))['items'], [])
            turns = await self._call(client, 'maven_records', dict(target, kind='turn'))
            self.assertIn('isolate beta metrics', turns['items'][0]['data']['content'])
            recall = await self._call(client, 'maven_recall', dict(target, command='/recall metrics'))
            self.assertEqual(recall['source_project_id'], self.pid_b)
            self.assertIn('isolate beta metrics', recall['rendered_context'])
            self.assertEqual((await self._call(client, 'maven_continuity_status', target))['project_id'], self.pid_b)
            inventory = await self._call(client, 'maven_secret_inventory', target)
            self.assertEqual(inventory['items'][0]['secret_id'], 'billing')
            self.assertEqual(inventory['items'][0]['access_mode'], 'service_account_unattended')
            self.assertNotIn('op://', json.dumps(inventory))
            self.assertTrue((await client.call_tool('maven_records', dict(target, kind='secret_entry'))).is_error)
            self.assertTrue((await client.call_tool('maven_tasks', {'project_id': self.pid_a})).is_error)
            self.assertEqual(await self._call(client, 'maven_secret_consumers', target), {'consumers': []})
            with closing(Store(self.svc_dir)) as st:
                st.put(nexus, 'workspace', binding['id'], dict(binding['data'], detached=True),
                       expected=binding['revision'], request_id='detach')
            for tool, args in [('maven_project_scope', {}), ('maven_search', {'query': 'renewal'}),
                               ('maven_tasks', target), ('maven_recall', target), ('maven_secret_consumers', target)]:
                self.assertTrue((await client.call_tool(tool, args)).is_error, tool)

    async def test_per_project_isolation_and_folderless_project_support(self) -> None:
        # Project B in ws_b sees ONLY Beta records and turns.
        async with self._connect_mcp(self.pid_b, cwd=self.ws_b) as client_b:
            scope_b = await self._call(client_b, 'maven_project_scope')
            self.assertEqual(scope_b['project_id'], self.pid_b)
            self.assertTrue(scope_b['workspace_bound'])
            for tool in ('maven_tasks', 'maven_recall', 'maven_secret_consumers', 'maven_continuity_status'):
                self.assertTrue((await client_b.call_tool(tool, {'project_id': self.pid_a})).is_error, tool)
            self.assertTrue((await client_b.call_tool('maven_search', {'query': 'WAL', 'project_id': self.pid_a})).is_error)
            self.assertNotIn('maven_records', {t.name for t in (await client_b.list_tools()).tools})
            recalled_b = await self._call(client_b, 'maven_recall', {
                'command': '/recall',
                'current_tokens': 1000,
            })
            self.assertIn('Beta secret marker', recalled_b['rendered_context'])
            self.assertNotIn('keep sqlite WAL enabled', recalled_b['rendered_context'])

        # Folderless project works from an unbound directory.
        async with self._connect_mcp(self.pid_folderless, cwd=self.ws_unbound) as client_fl:
            scope_fl = await self._call(client_fl, 'maven_project_scope')
            self.assertEqual(scope_fl['project_id'], self.pid_folderless)
            self.assertFalse(scope_fl['workspace_bound'])
            self.assertTrue((await client_fl.call_tool('maven_secret_consumers', {})).is_error)
            self.assertTrue((await client_fl.call_tool('maven_register_secret', {
                'kind': 'desktop', 'skill': 'sample', 'profile': 'work', 'inputs': {'token': 'op://test/item/password'}
            })).is_error)

    def test_cross_project_workspace_and_env_mismatch_refused_at_startup(self) -> None:
        with self.assertRaisesRegex(ValueError, 'Nexus authority'):
            self.rt.dispatch('project.save', dict(project_id=str(uuid4()), request_id='spoof',
                                                   data={'title': 'Nexus', 'is_nexus': True}))
        orig_cwd = os.getcwd()
        try:
            # Launching Project A's MCP server while cwd is inside Project B's bound workspace MUST fail!
            os.chdir(self.ws_b)
            with self.assertRaisesRegex(ValueError, 'bound to a different project'):
                agent.server(self.svc_dir, self.pid_a)

            # Launching Project A's MCP server with conflicting MAVEN_PROJECT_ID MUST fail!
            os.chdir(self.ws_a)
            old_env = os.environ.get('MAVEN_PROJECT_ID')
            os.environ['MAVEN_PROJECT_ID'] = self.pid_b
            try:
                with self.assertRaisesRegex(ValueError, 'MAVEN_PROJECT_ID conflicts'):
                    agent.server(self.svc_dir, self.pid_a)
            finally:
                if old_env is None:
                    os.environ.pop('MAVEN_PROJECT_ID', None)
                else:
                    os.environ['MAVEN_PROJECT_ID'] = old_env

            # Launching for a model-restricted project fails fast.
            with closing(Store(self.svc_dir)) as st:
                st.restrict('project', self.pid_folderless, destinations=['model'])
            os.chdir(self.ws_unbound)
            with self.assertRaisesRegex(ValueError, 'Project unavailable'):
                agent.server(self.svc_dir, self.pid_folderless)
        finally:
            os.chdir(orig_cwd)


if __name__ == '__main__':
    unittest.main()

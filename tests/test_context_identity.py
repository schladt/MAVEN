"""Only disposable stores, explicit registrations and local MCP transports; no live team tools."""
from contextlib import asynccontextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from tools import team_case
from tools.address_local import assign_role, handover
from tools.address_registry import enroll_machine, stored_slug
from tools.harness import _mcp_change
from tools.home import save_home
from tools.mcp import server
from tools.memory.boundary import save_private
from tools.reconcile import local_write
from tools.turn_memory import LocalApplication


def uid():
    return str(uuid4())


class ContextIdentityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = self.base / 'project'
        self.home = self.base / 'installation'
        self.root.mkdir(mode=0o700)
        self.home.mkdir(mode=0o700)
        self.cohort = {'instance_id': uid(), 'recovery_epoch': uid()}
        self.project = uid()
        self.bind(self.root, self.project)
        self.enterContext(patch.dict(os.environ, {'PATH': '', 'HOME': str(self.base), 'MAVEN_HOME': str(self.home),
                                                  'MAVEN_ROLE': 'leader'}, clear=True))
        self.server = server.create_server(LocalApplication(home=self.home))

    def bind(self, root, project):
        save_private(root, '.maven/project.json', {'schema': 2, 'root': str(root), 'project_id': project, **self.cohort})

    async def context(self, *, cwd=None, **args):
        result = await self.server.call_tool('maven_context', {'cwd': str(cwd or self.root), **args})
        self.assertFalse(result.is_error, result.content)
        return result.structured_content

    async def test_unmanaged_and_malformed_hints_do_not_create_addressing_state(self):
        baseline = await self.context()
        self.assertEqual(baseline['active']['project_id'], self.project)
        self.assertNotIn('expected_identity', baseline)
        self.assertEqual(await self.context(session_id='not an id'), baseline)
        self.assertEqual(await self.context(session_id=uid()), baseline)
        outside = self.base / 'missing'
        self.assertEqual((await self.context(cwd=outside, session_id=uid()))['status'], 'unavailable')
        self.assertFalse(outside.exists())
        self.assertFalse((self.home / 'runtime/addressing.sqlite3').exists())
        self.assertFalse((self.root / '.maven/team').exists())

    async def test_registered_identity_uses_current_enrollment_and_stored_home_names_only(self):
        session, other = uid(), uid()
        assign_role(self.home, 'fixture-machine', self.project, session, occupied=[])
        assign_role(self.home, 'fixture-machine', self.project, other, occupied=[])
        self.assertNotIn('expected_identity', await self.context())  # no implicit leader, even if unique
        leader = (await self.context(session_id=session))['expected_identity']
        self.assertEqual(leader, {'role': 'leader', 'project_id': self.project, 'session_id': session,
                                  'machine_id': 'fixture-machine'})
        nexus, nexus_id = self.base / 'nexus', uid()
        nexus.mkdir(mode=0o700)
        self.bind(nexus, nexus_id)
        save_home(self.home, root=nexus, project_id=nexus_id, **self.cohort, label='Practice',
                  consent={'origin': 'owner', 'excerpt': 'Use fixture Home.'})
        stored_slug(self.home, self.project, 'Demo')
        enroll_machine(self.home, 'fixture-machine', 'wrk')
        named = (await self.context(session_id=session))['expected_identity']
        self.assertEqual(named, {**leader, 'project_slug': 'demo', 'machine_nickname': 'wrk',
                                 'expected_address': 'demo-wrk-leader'})
        with patch.dict(os.environ, MAVEN_ROLE='worker'):
            worker = (await self.context(session_id=other))['expected_identity']
            self.assertEqual((worker['role'], worker['expected_address']), ('worker', 'demo-wrk-worker-1'))
            self.assertNotIn('expected_identity', await self.context(session_id=session))
        handover(self.home, 'fixture-machine', self.project, session, other)
        self.assertNotIn('expected_identity', await self.context(session_id=session))
        self.assertEqual((await self.context(session_id=other))['expected_identity']['expected_address'], 'demo-wrk-leader')
        self.assertNotIn('expected_identity', await self.context(cwd=nexus, session_id=other))
        # Conflicting cross-machine evidence never selects the first row.
        assign_role(self.home, 'another-machine', self.project, other, occupied=[])
        self.assertNotIn('expected_identity', await self.context(session_id=other))

    def prepare(self, terminal):
        task = uid()
        with LocalApplication(home=self.home).local(self.root) as store:
            local_write(store, store.orient()['token'], 'task', {'title': 'Practice', 'state': 'in_progress',
                        'added_on': '2026-12-11'}, 'Synthetic assignment', record_id=task)
        from team_home_fixture import configure_addresses
        configure_addresses(self.home, self.root, 'demo')
        directory, m = team_case.init_case(self.root, self.project, task, 'fixture-machine', 'wrk',
                                            'default', occupied=[], brief='Synthetic scope.')
        m.update(terminal=terminal, state='launched')
        team_case.save_case(directory, m)
        return directory, m

    async def test_worker_never_borrows_another_terminal_or_discloses_manifest_paths(self):
        a, first = self.prepare('t1')
        b, second = self.prepare('t2')
        with patch.dict(os.environ, MAVEN_ROLE='worker', MAVEN_TEAM_DIRECTORY=str(a), HC_TERMINAL_ID='t1'):
            self.assertNotIn('expected_identity', await self.context())  # legacy shared server, inherited environment
        with patch.dict(os.environ, MAVEN_ROLE='worker', MAVEN_MCP_TEAM_DIRECTORY=str(a), MAVEN_MCP_TERMINAL_ID='t1'):
            result = await self.context()
            self.assertEqual(result['expected_identity'], {'session_id': first['session_id'], 'project_id': self.project,
                             'role': 'worker', 'assignment_id': first['assignment_id'], 'machine_id': 'fixture-machine',
                             'worker_number': 1, 'expected_address': first['name'], 'project_slug': 'demo',
                             'machine_nickname': 'wrk'})
            self.assertNotIn('expected_identity', await self.context(session_id=second['session_id']))
            with patch.dict(os.environ, MAVEN_MCP_TEAM_DIRECTORY=str(b)):
                borrowed = await self.context()
                self.assertEqual(borrowed['team_role'], 'worker')
                self.assertNotIn('expected_identity', borrowed)
            for changes in ({'cwd': '/private/untrusted'}, {'binding': {'recovery_epoch': uid()}},
                            {'name': second['name']}, {'project_id': uid()}, {'state': 'closed'}):
                with self.subTest(changes=changes):
                    team_case.save_case(a, {**first, **changes})
                    rejected = await self.context()
                    self.assertEqual(rejected['active'], result['active'])
                    self.assertNotIn('expected_identity', rejected)
                    self.assertNotIn('/private/untrusted', json.dumps(rejected))
            (a / 'manifest.json').write_bytes(b'{invalid')
            self.assertNotIn('expected_identity', await self.context())
            (a / 'manifest.json').unlink()
            self.assertNotIn('expected_identity', await self.context())

    async def test_real_stdio_preserves_loaded_record_and_isolates_managed_argv(self):
        a, first = self.prepare('t1')
        b, second = self.prepare('t2')
        # Only the server entry module is copied. Its actual origin is this disposable
        # site-packages, not the ambient checkout; all other imports use the normal SDK.
        site = self.base / 'site-packages'
        package = site / 'tools/mcp'
        package.mkdir(parents=True)
        shutil.copyfile(server.__file__, package / 'server.py')
        info = site / 'maven_cloud_memory-0.1.0.dist-info'
        info.mkdir()
        (info / 'METADATA').write_text('Metadata-Version: 2.1\nName: maven-cloud-memory\nVersion: 0.1.0\n')
        record = info / 'RECORD'
        record.write_bytes(b'original fixture record\r\n')
        old = sha256(record.read_bytes()).hexdigest()
        launch = _mcp_change(self.home, 'omp', self.base / 'mcp.json', None, {}).receipt['value']

        def args(directory, terminal):
            values = {'MAVEN_ROLE': 'worker', 'MAVEN_TEAM_DIRECTORY': str(directory), 'HC_TERMINAL_ID': terminal}
            result = []
            for arg in launch['args'][:-1]:
                for key, value in values.items():
                    arg = arg.replace('${' + key + (':-leader}' if key == 'MAVEN_ROLE' else ':-}'), value)
                result.append(arg)
            return result

        self.assertNotEqual(args(a, 't1'), args(b, 't2'))  # OMP's launch key must differ.

        @asynccontextmanager
        async def connect(directory, terminal):
            bootstrap = ('import sys,json;sys.path[:]=json.loads(sys.argv.pop(1));import tools.mcp;'
                         'tools.mcp.__path__.insert(0,sys.argv.pop(1));from tools.mcp.server import main;main()')
            params = StdioServerParameters(command=launch['command'], args=[*args(directory, terminal), sys.executable,
                '-I', '-c', bootstrap, json.dumps([str(Path(p).resolve()) for p in sys.path]), str(package),
                '--home', str(self.home)], env={**launch['env'], 'PATH': ''})
            async with stdio_client(params) as (rx, tx), ClientSession(rx, tx) as client:
                await client.initialize()
                yield client

        async def call(client):
            result = await client.call_tool('maven_context', {'cwd': str(self.root)})
            self.assertFalse(result.is_error, result.content)
            return result.structured_content

        async with connect(a, 't1') as before:
            original = await call(before)
            self.assertEqual(original['expected_identity']['session_id'], first['session_id'])
            self.assertEqual(original['serving_build'], {'source': 'wheel-record', 'version': '0.1.0', 'sha256': old})
            record.write_bytes(b'replacement fixture record\r\n')
            async with connect(b, 't2') as after:
                current = await call(after)
                self.assertEqual(current['serving_build']['sha256'], sha256(record.read_bytes()).hexdigest())
                self.assertEqual(current['expected_identity']['session_id'], second['session_id'])
                self.assertEqual(await call(before), original)

    def test_owned_launchers_drop_the_invocation_selector_but_unowned_configuration_is_preserved(self):
        config = self.base / 'mcp.json'
        role = 'MAVEN_ROLE=${MAVEN_ROLE:-leader}'
        pin = 'MAVEN_DELEGATED_INVOCATION=${MAVEN_DELEGATED_INVOCATION:-}'
        selectors = ['MAVEN_MCP_TEAM_DIRECTORY=${MAVEN_TEAM_DIRECTORY:-}', 'MAVEN_MCP_TERMINAL_ID=${HC_TERMINAL_ID:-}']
        entrypoint = str(self.home / 'venv/bin/maven-mcp')
        key = (str(config), 'json-entry', 'maven')
        for old_selectors in ([], selectors):
            with self.subTest(selectors=old_selectors):
                old = {'type': 'stdio', 'env': {'HOME': str(self.base), 'MAVEN_HOME': str(self.home)},
                       'command': '/usr/bin/env', 'args': [role, pin, *old_selectors, entrypoint]}
                config.write_text(json.dumps({'mcpServers': {'maven': old, 'other': {'command': 'elsewhere'}}}))
                change = _mcp_change(self.home, 'omp', config, None, {key: {'value': old, 'owned': True}})
                updated = json.loads(change.after)['mcpServers']
                self.assertEqual(updated['other'], {'command': 'elsewhere'})
                self.assertEqual(updated['maven']['args'], [role, *selectors, entrypoint])
                with self.assertRaises(ValueError):
                    _mcp_change(self.home, 'omp', config, None, {key: {'value': old, 'owned': False}})

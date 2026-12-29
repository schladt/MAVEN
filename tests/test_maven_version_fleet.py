"""Disposable service, enrolled Herdr pair and native Versions view."""
import asyncio
import base64
from contextlib import closing, nullcontext
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from tests.maven_keys import MemoryKeys
from tests.test_maven_peer_transport import _pair
from tests.test_maven_ui import _LiveServiceHarness, _auth_client, _rpc, ws_connect
from tools.maven import peer_hc, peer_identity, service, sync, ui, version_fleet as fleet
from tools.maven.store import Store


def host(device, name):
    return dict(device_id=device, name=name, version='0.2', private_version='0.3', build_id='release-A',
                installed_version='0.4', installed_private_version='0.5', installed_build='release-B',
                mode='release', sessions=[], projects=[], skills=[], issues=[])


class VersionFleet(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(dir='/tmp'))).resolve()

    def test_only_live_pinned_peer_reports_no_recursion_or_stale_results(self):
        a, b = [self.enterContext(closing(Store(self.root / n, key_store=MemoryKeys()))) for n in ('a', 'b')]
        _pair(a, b)
        self.enterContext(patch('tools.maven.version_inventory.local_report', return_value=host(a.device_id, 'local')))
        local, remote = 'a' * 32, 'b' * 32
        self.enterContext(patch.object(fleet, '_hosts', return_value={(local, remote): 'lab-host'}))
        machine = dict(id=remote, name='box', state='connected')
        def output(report):
            return base64.b64encode(json.dumps(report).encode()).decode()  # As Herdr returns it.
        reply = dict(code=0, truncated=False, timed_out=False, stdout=output(host(b.device_id, 'lab-host')))
        calls = []

        def call(method, **params):
            if method == 'machine.list':
                return dict(machines=[machine])
            self.assertEqual(method, 'machine.exec')
            self.assertEqual(params['on'], 'box')
            self.assertEqual(params['argv'], ['/opt/fixture/bin/python', '-IB', '-m', 'tools.maven.cli',
                                               '--root', str(b.root), 'call', 'ui.versions.local'])
            calls.append(method)
            return reply

        self.enterContext(patch.object(peer_hc, 'channel', side_effect=lambda *_: nullcontext(call)))
        self.assertEqual(fleet.report(a, {})['machines'][1]['state'], 'no_route')
        sync.handle(a, 'peer.herdr.configure', dict(peer_id=b.device_id, local_core=local, remote_core=remote,
                    receiver=False, route='box', remote_root=str(b.root), remote_python='/opt/fixture/bin/python'))
        self.assertEqual(fleet.report(a, {}, local_only=True)['device_id'], a.device_id)
        self.assertFalse(calls)
        self.assertEqual(fleet.report(a, {})['machines'][1]['build_id'], 'release-A')
        machine['id'] = 'c' * 32
        offline = fleet.report(a, {})['machines'][1]
        self.assertEqual((offline['state'], offline['name']), ('offline', 'lab-host'))
        self.assertNotIn('build_id', offline)
        self.assertEqual(len(calls), 1)
        machine['id'] = remote
        reply['truncated'] = True
        self.assertEqual(fleet.report(a, {})['machines'][1]['state'], 'unavailable')
        reply.update(truncated=False, stdout=output(host(a.device_id, 'wrong-device')))
        self.assertEqual(fleet.report(a, {})['machines'][1]['state'], 'unavailable')
        peer_identity.revoke(a, b.device_id)
        self.assertEqual([m['device_id'] for m in fleet.report(a, {})['machines']], [a.device_id])

    def test_websocket_global_only_and_fixed_read(self):
        project = str(uuid4())
        with _LiveServiceHarness(self.root) as harness:
            local = host(harness.rt.device, 'workstation')
            self.enterContext(patch('tools.maven.version_inventory.local_report', return_value=local))
            service.request(self.root, 'project.save', dict(project_id=project, id=project,
                            data=dict(title='Scoped', state='active'), expected=None, request_id=str(uuid4())))
            self.assertEqual(service.request(self.root, 'ui.versions.local', {}), local)

            async def read(ticket_args, op='ui.versions', args=None):
                ticket = service.request(self.root, 'ui.ticket', ticket_args)
                async with ws_connect(ticket['url']) as ws:
                    await _auth_client(ws, ticket)
                    return await _rpc(ws, dict(type='req', id='versions', op=op, args=args or {}))

            reply = asyncio.run(read({}))
            self.assertEqual(reply['result']['machines'][0]['name'], 'workstation')
            self.assertFalse(asyncio.run(read(dict(scope='ui.project', project_id=project)))['ok'])
            self.assertFalse(asyncio.run(read({}, 'ui.versions.local'))['ok'])
            self.assertFalse(asyncio.run(read({}, args={'route': 'another-host'}))['ok'])

    @unittest.skipUnless(shutil.which('herdr-app'), 'native Herdr required')
    def test_native_versions_shows_partial_evidence_and_offline_without_leaking_archives(self):
        live = host('a', 'workstation')
        live['skills'] = [dict(name='maven-core', version='0.4', status='current'),
                          dict(name='nexus-dashboard', version='1.2.3', status='current')]
        live['projects'] = [dict(harness='omp', project_id='p', version='0.4', status='current',
                                 build_id='release-B', skills=[dict(name='team-notes', status='installed', digest='124abcdef0')])]
        live['sessions'] = [dict(terminal='t8', harness='omp', activity='idle', project_id='p', status='current',
                                 build_id='release-A', skills=[dict(name='nexus-dashboard', status='stale', version='1.2.2')],
                                 mcp=[dict(status='stale', pid=321, version='0.2', build_id='release-A', project_id='p')]),
                            dict(terminal='t9', harness='agy', activity='idle', status='unverified', skills=[], mcp=[]),
                            dict(terminal='hidden', harness='agy', project_id='old', status='stale', skills=[], mcp=[])]
        report = dict(machines=[live, dict(name='lab-box', device_id='b', state='offline')], checked_at='2026-12-25T12:30:00+00:00')
        live['state'] = 'online'
        mod = self.root / 'mods/maven-nexus'
        shutil.copytree(ui._templates_dir() / 'mods/maven-nexus', mod)
        with (mod / 'versions.js').open('a', encoding='utf-8') as f:
            f.write('\nexport {details};\n')
        (mod / 'main.js').write_text('''
import { View } from "gpui-kit";
import { v_flex } from "gpui-base";
import { theme } from "herdr";
import { densityMetrics } from "./views.js";
import { renderVersionsView, details } from "./versions.js";
export default class Report extends View {
  render() {
    const t = theme(), m = densityMetrics("comfortable");
    const ctx = {client:{sessionId:1, isConnected:()=>true},
      snapshot:{projects:[{id:"p", data:{title:"Current project"}}]}, archivedIds:new Set(["old"]),
      versions:{session:1, report:''' + json.dumps(report) + '''}};
    const host = ctx.versions.report.machines[0];
    const detail = section => details(ctx,t,m,{record:{host,section,item:host[section][0],checked:"now"}});
    return v_flex().child(renderVersionsView(ctx,t,m))
      .child(detail("sessions")).child(detail("projects")).child(detail("skills"));
  }
}
''', encoding='utf-8')
        result = subprocess.run(['herdr-app', 'check', str(mod), '--print-spec'], capture_output=True,
                                text=True, timeout=15, env={**os.environ, 'HERDR_APP_HOME': str(self.root)})
        self.assertEqual(result.returncode, 0, result.stderr)
        for label in ('lab-box', 'offline', 'workstation', 'Current project', 't8', 't9', '1 need attention',
                      '1 unverified', 'MAVEN 0.4', 'Private 0.5', 'release-A', 'release-B', 'MCP PID 321',
                      'maven-core', 'team-notes', 'nexus-dashboard', 'Session: 1.2.2', 'Installed: 1.2.3'):
            self.assertIn(label, result.stdout)
        self.assertNotIn('hidden · AGY', result.stdout)

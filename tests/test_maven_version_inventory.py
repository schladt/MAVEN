"""Disposable slots, workspaces, launchers and process observations only."""
from contextlib import closing, nullcontext
from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from tests.maven_keys import MemoryKeys
from tests.test_maven_nexus_scope import _project
from tools.maven import harness_install, peer_hc, rollout_sessions, version_inventory, version_observations
from tools.maven.hooks import adapters
from tools.maven.store import Store


class VersionInventory(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, 'home', return_value=self.home))
        self.enterContext(patch.object(version_inventory.socket, 'gethostname', return_value='fixture'))
        self.store = self.enterContext(closing(Store(self.home / 'profile', key_store=MemoryKeys())))
        self.project = str(uuid4())
        self.work = self.home / 'private-directory'
        self.work.mkdir()
        _project(self.store, self.project, self.work)
        self.slot = self.home / 'releases/pair-current'
        self.binary = self.slot / 'venv/bin/maven'
        self.binary.parent.mkdir(parents=True)
        self.binary.touch()
        (self.home / 'current').symlink_to(self.slot)
        self.enterContext(patch.object(sys, 'prefix', str(self.slot / 'venv')))
        self.status = dict(instance='private-instance', build_id=self.slot.name, version='0.2.0', mode='release')
        self.rows = []
        self.facts = {}
        self.enterContext(patch.object(version_observations, 'lookup', side_effect=lambda root, pid: self.facts.get(pid)))
        self.enterContext(patch.object(version_inventory.fleet_agy_leader, '_process_cwd', return_value=str(self.work)))
        self.bodies = harness_install.skill_bodies()
        for paths in adapters.HARNESS_ADAPTER_PATHS.values():
            for leaf, body in self.bodies.items():
                self.write(self.home / paths['skills'] / leaf, body)

    def write(self, path, raw):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw if isinstance(raw, bytes) else json.dumps(raw).encode())

    def config(self, app, binary, **extra):
        entry = adapters.render_mcp_server(binary, self.store.root, self.project, harness=app)
        self.write(self.work / adapters.HARNESS_PROJECT_PATHS[app]['mcp'],
                   dict(mcpServers=dict(maven={**entry, **extra})))

    def report(self, *, use_observer=False):
        before = self.store.db.total_changes
        with (nullcontext() if use_observer else
              patch.object(rollout_sessions, 'inspect_sessions', return_value=dict(sessions=self.rows, issues=[]))):
            report = version_inventory.local_report(self.store, self.status)
        self.assertEqual(before, self.store.db.total_changes)
        for forbidden in (str(self.home), 'private-instance', 'private-session', 'private-command'):
            self.assertNotIn(forbidden, json.dumps(report))
        return report

    def test_summary_never_requests_session_tokens_or_terminal_proof(self):
        table = {10: (1, 'a', 'omp'), 11: (1, 'b', 'agy')}
        terminal = dict(address='t7', state='live', created_ms=1, pid=10, foreground=dict(pid=10, name='omp'),
                        status=dict(app='omp', state='working'), argv=['private-command'])
        def call(method):
            self.assertEqual(method, 'terminal.list')
            return dict(terminals=[terminal])

        with (
            patch.object(rollout_sessions, '_processes', return_value=table),
            patch.object(rollout_sessions, '_omp_worker', return_value=None),
            patch.object(rollout_sessions.subprocess, 'check_output', return_value=b'{"core":{"id":"fixture"}}'),
            patch.object(peer_hc, 'channel', return_value=nullcontext(call)),
            patch.object(rollout_sessions.fleet_identity, 'observe', side_effect=AssertionError('Unneeded proof')),
        ):
            omp, agy = self.report(use_observer=True)['sessions']
        self.assertEqual((omp['terminal'], omp['activity'], omp['status']), ('t7', 'working', 'unverified'))
        self.assertEqual((agy['terminal'], agy['project_id']), (None, self.project))

    def test_selector_can_move_before_daemon_restarts(self):
        slot = self.home / 'releases/pair-next'
        self.write(slot / 'venv/bin/maven', b'')
        self.write(slot / 'stage-receipt.json', dict(public_wheel=dict(version='0.3.0'),
                                                      private_wheel=dict(version='0.4.0')))
        for leaf, data in self.bodies.items():
            self.write(slot / 'venv/lib/python3.12/site-packages/maven_resources/templates/skills' / leaf, data)
        (self.home / 'current').unlink()
        (self.home / 'current').symlink_to(slot)
        self.config('omp', self.binary)
        self.config('agy', slot / 'venv/bin/maven')
        report = self.report()
        self.assertEqual((report['version'], report['installed_version'], report['installed_private_version']),
                         ('0.2.0', '0.3.0', '0.4.0'))
        self.assertEqual([r['status'] for r in report['projects']], ['stale', 'current'])

    def test_missing_disabled_and_old_launcher_are_distinct_without_running_them(self):
        self.config('agy', self.binary, disabled=True)
        omp, agy = self.report()['projects']
        self.assertEqual((omp['status'], agy['status']), ('missing', 'disabled'))
        self.assertEqual(agy['build_id'], 'pair-current')
        old = self.home / 'releases/prior/venv/bin/maven'
        self.write(old, b'')
        self.write(old.parents[2] / 'stage-receipt.json', dict(public_wheel=dict(version='0.2.0')))
        self.config('omp', old)
        self.config('agy', self.binary, args=['--root', str(self.home), 'mcp', '--project', self.project])
        omp, agy = self.report()['projects']
        self.assertEqual((omp['status'], omp['build_id'], omp['version']), ('stale', 'prior', '0.2.0'))
        self.assertEqual(agy['status'], 'drift')
        self.work.rename(self.home / 'old-workspace')
        self.work.mkdir()
        self.assertFalse(self.report()['projects'])

    def test_external_native_symlink_and_project_only_skill_stay_distinct(self):
        native = self.home / 'native/external'
        self.write(native / 'SKILL.md', b'Native instructions')
        (self.home / '.agents/skills/herdr-app').symlink_to(native)
        self.write(self.work / '.omp/skills/team-notes/SKILL.md', b'Workspace instructions')
        self.facts[10] = dict(harness='omp', skills=[dict(name='team-notes', status='observed',
                              digest=sha256(b'Workspace instructions').hexdigest())])
        self.rows.append(dict(pid=10, harness='omp', activity='idle', mcp=[]))
        report = self.report()
        installed = {s['name']: s for s in report['skills']}
        self.assertEqual(installed['herdr-app']['digest'], sha256(b'Native instructions').hexdigest())
        self.assertNotIn('team-notes', installed)
        omp, agy = report['projects']
        self.assertEqual([s['name'] for s in omp['skills']], ['team-notes'])
        self.assertFalse(agy['skills'])
        self.assertEqual(report['sessions'][0]['skills'][0]['status'], 'current')

    def test_instructions_only_release_and_workspace_shadow_have_distinct_digests(self):
        name = 'maven-example'
        body = b'Example instructions, no executable'
        pin, digest = 'a' * 64, sha256(body).hexdigest()
        target = self.home / '.maven/local-releases' / name / pin / 'skill'
        self.write(target / 'SKILL.md', body)
        self.write(target / 'manifest.json', dict(slug=name, version='1.2.3', files=[dict(path='SKILL.md', sha256=digest)]))
        link = self.home / '.maven/skills' / name
        link.parent.mkdir()
        link.symlink_to(target)
        for paths in adapters.HARNESS_ADAPTER_PATHS.values():
            (self.home / paths['skills'] / name).symlink_to(link)
        self.write(self.slot / 'rollout.json', dict(bundles=[dict(slug=name, sha256=pin)]))
        self.write(self.work / '.omp/skills/maven-core/SKILL.md', b'workspace override')
        report = self.report()
        installed = {s['name']: s for s in report['skills']}
        self.assertEqual(installed[name], dict(name=name, digest=digest, version='1.2.3', status='current'))
        omp, agy = report['projects']
        self.assertFalse(agy['skills'])
        changed, = omp['skills']
        self.assertEqual((changed['name'], changed['status'], changed['version']), ('maven-core', 'drift', None))
        self.assertNotEqual(changed['digest'], installed['maven-core']['digest'])
        self.write(target / 'SKILL.md', b'unexpected change')
        self.assertEqual(next(s for s in self.report()['skills'] if s['name'] == name)['status'], 'drift')
        link.unlink()
        self.assertEqual(next(s for s in self.report()['skills'] if s['name'] == name)['status'], 'missing')

    def test_same_path_and_version_do_not_hide_fast_updates_or_restarted_daemon(self):
        self.write(self.slot / 'fast-dev.json', dict(build_id='fast-dev-222'))
        self.config('omp', self.binary)
        self.rows.append(dict(pid=10, harness='omp', terminal='t1', session_id='private-session', activity='idle',
                              mcp=[dict(pid=11, project_id=self.project, launcher='private-command', status='path_match')]))
        self.facts[10] = dict(harness='omp', project_id=self.project, build_id='fast-dev-222', skills=[])
        self.facts[11] = dict(harness='mcp', project_id=self.project, instance='private-instance',
                              version='0.2.0', build_id='fast-dev-111')
        report = self.report()
        self.assertEqual((report['build_id'], report['installed_build']), ('pair-current', 'fast-dev-222'))
        self.assertEqual(report['projects'][0]['build_id'], 'fast-dev-222')
        session, = report['sessions']
        self.assertEqual(session['status'], 'stale')
        self.assertEqual((session['mcp'][0]['build_id'], session['mcp'][0]['status']), ('fast-dev-111', 'stale'))
        self.facts[11].update(build_id='fast-dev-222', instance='previous-instance')
        self.assertEqual(self.report()['sessions'][0]['mcp'][0]['status'], 'stale')
        self.facts[11]['instance'] = 'private-instance'
        self.assertEqual(self.report()['sessions'][0]['mcp'][0]['status'], 'current')
        self.facts.clear()
        session, = self.report()['sessions']
        self.assertEqual((session['status'], session['mcp'][0]['status']), ('unverified', 'unverified'))
        self.assertIsNone(session['mcp'][0]['build_id'])
        self.assertEqual(session['skills'], [])

    def test_shared_server_does_not_prove_client_load_and_non_herdr_cwd_is_resolved(self):
        self.rows.extend([dict(pid=20, harness='omp', activity='unknown', mcp=[], shared_mcp_candidates=[21]),
                          dict(pid=21, harness='mcp', activity='shared_omp_host',
                               mcp=[dict(pid=22, project_id=self.project, status='path_match')])])
        self.facts[22] = dict(harness='mcp', instance='private-instance', build_id='pair-current', project_id=self.project)
        digest = sha256(self.bodies['maven-core/SKILL.md']).hexdigest()
        skill = dict(name='maven-core', version='0.2.0', status='registered', digest=digest)
        self.facts[20] = dict(harness='omp', build_id='pair-current', skills=[skill])
        client, host = self.report()['sessions']
        self.assertEqual((client['project_id'], client['status'], client['terminal']), (self.project, 'unverified', None))
        self.assertFalse(client['mcp'])
        self.assertEqual(client['skills'][0]['status'], 'registered')
        self.assertEqual(host['mcp'][0]['status'], 'current')
        skill.update(status='observed', digest='b' * 64)
        client = self.report()['sessions'][0]
        self.assertEqual((client['status'], client['skills'][0]['status']), ('stale', 'stale'))

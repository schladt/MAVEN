"""Disposable tests for offline harness preview, direct installation and rollback."""
from __future__ import annotations

from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from tools.harness import skill_bodies
from tools.maven import cli
from tools.maven import harness_install as hi
from tools.maven.hooks import adapters
from tools.maven.runtime import Runtime
from tools.uninstall.common import read_private, save_private
from tools.uninstall.local import MANIFEST, record_installation


def _seed_legacy_profile(profile_home: Path, legacy_home: Path) -> dict[str, Path]:
    """Seed realistic v0.1 OMP & AGY configs (double writers + retained Fleet + owner entries)."""
    paths: dict[str, Path] = {}

    # OMP global mcp.json (legacy maven-mcp double writer + unrelated owner server)
    omp_mcp = profile_home / '.omp/agent/mcp.json'
    omp_mcp.parent.mkdir(parents=True, exist_ok=True)
    omp_mcp.write_text(json.dumps({
        'ownerSetting': True,
        'mcpServers': {
            'other-tool': {'type': 'stdio', 'command': '/usr/local/bin/other', 'args': []},
            'maven': {
                'type': 'stdio',
                'command': '/usr/bin/env',
                'args': [
                    'MAVEN_ROLE=${MAVEN_ROLE:-leader}',
                    'MAVEN_MCP_TEAM_DIRECTORY=${MAVEN_TEAM_DIRECTORY:-}',
                    'MAVEN_MCP_TERMINAL_ID=${HC_TERMINAL_ID:-}',
                    str(legacy_home / 'venv/bin/maven-mcp'),
                ],
                'env': {'MAVEN_HOME': str(legacy_home), 'HOME': str(profile_home)},
            },
        },
    }, indent=2) + '\n', encoding='utf-8')
    omp_mcp.chmod(0o640)
    paths['omp_mcp'] = omp_mcp

    # OMP Fleet extension (MUST BE RETAINED!)
    omp_fleet = profile_home / '.omp/agent/extensions/maven-fleet.js'
    omp_fleet.parent.mkdir(parents=True, exist_ok=True)
    omp_fleet.write_text('// Installed by MAVEN Fleet\nconst BIN = "/fixture/maven-fleet";\n', encoding='utf-8')
    omp_fleet.chmod(0o600)
    paths['omp_fleet'] = omp_fleet

    # OMP retired legacy turn hook (removed at activate)
    omp_turn = profile_home / '.omp/agent/extensions/maven-turn.js'
    omp_turn.write_text('// Legacy turn hook using tools.turn_hook\n', encoding='utf-8')
    omp_turn.chmod(0o600)
    paths['omp_turn'] = omp_turn
    record_installation(legacy_home, profile_home, [], [], integrations=[{
        'path': str(omp_turn), 'key': 'maven-turn', 'format': 'file', 'value': omp_turn.read_text(),
        'harness': 'omp', 'target': 'adapter', 'owned': True,
    }])

    # OMP AGENTS.md (owner rules + legacy MAVEN BEGIN..END double-writer block)
    omp_agents = profile_home / '.omp/agent/AGENTS.md'
    omp_agents.write_text(
        'Owner custom OMP guidance.\n\n'
        '<!-- MAVEN BEGIN -->\n'
        '## MAVEN project memory\n'
        'Follow the installed `maven` skill’s **Every turn** policy.\n'
        '<!-- MAVEN END -->\n',
        encoding='utf-8',
    )
    omp_agents.chmod(0o600)
    paths['omp_agents'] = omp_agents

    # AGY global mcp_config.json (legacy tools.fleet_agy_leader mcp double writer + unrelated owner server)
    agy_mcp = profile_home / '.gemini/config/mcp_config.json'
    agy_mcp.parent.mkdir(parents=True, exist_ok=True)
    agy_mcp.write_text(json.dumps({
        'mcpServers': {
            'owner-mcp': {'command': '/owner/bin/tool', 'args': ['serve']},
            'maven': {
                'command': str(legacy_home / 'venv/bin/python'),
                'args': ['-I', '-m', 'tools.fleet_agy_leader', 'mcp'],
                'tools': {'maven_context': {'eager': True}},
                'env': {'MAVEN_HOME': str(legacy_home)},
            },
        },
    }, indent=2) + '\n', encoding='utf-8')
    agy_mcp.chmod(0o640)
    paths['agy_mcp'] = agy_mcp

    # AGY global hooks.json (retained maven-leader Fleet hook + legacy maven-fleet + owner custom hook)
    agy_hooks = profile_home / '.gemini/config/hooks.json'
    agy_hooks.write_text(json.dumps({
        'maven-leader': {
            'SessionStart': [{'type': 'command', 'command': f'exec {legacy_home}/venv/bin/python -I -m tools.fleet_agy_leader hook', 'timeout': 15}],
            'PreInvocation': [{'type': 'command', 'command': f'exec {legacy_home}/venv/bin/python -I -m tools.fleet_agy_leader hook', 'timeout': 15}],
        },
        'maven-fleet': {
            'SessionStart': [{'type': 'command', 'command': f'exec {legacy_home}/venv/bin/python -I -m tools.fleet_agy SessionStart', 'timeout': 15}],
        },
        'owner-lint': {
            'Stop': [{'type': 'command', 'command': '/owner/bin/lint', 'timeout': 10}],
        },
    }, indent=2) + '\n', encoding='utf-8')
    agy_hooks.chmod(0o640)
    paths['agy_hooks'] = agy_hooks

    # AGY AGENTS.md (owner rules + legacy MAVEN BEGIN..END block)
    agy_agents = profile_home / '.gemini/AGENTS.md'
    agy_agents.write_text(
        'Owner AGY standing note.\n'
        '<!-- MAVEN BEGIN -->\n'
        '## MAVEN project memory\n'
        'Follow the installed `maven` skill’s **Every turn** policy.\n'
        '<!-- MAVEN END -->\n',
        encoding='utf-8',
    )
    agy_agents.chmod(0o600)
    paths['agy_agents'] = agy_agents

    return paths


class TestHarnessInstall(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix='mv-hi-')).resolve()
        os.chmod(self.tmp, 0o700)
        self.runtime_root = self.tmp / 'profile-v02'
        self.runtime_root.mkdir(mode=0o700)
        self.profile_home = self.tmp / 'user-home'
        self.profile_home.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, HOME=str(self.tmp)))
        os.environ.pop('MAVEN_HOME', None)
        self.legacy_home = self.tmp / 'legacy-maven'
        self.legacy_home.mkdir(mode=0o700)
        self.ws_a = self.tmp / 'workspace-alpha'
        self.ws_b = self.tmp / 'workspace-beta'
        self.ws_a.mkdir(mode=0o700)
        self.ws_b.mkdir(mode=0o700)
        self.pid_a = str(uuid4())
        self.pid_b = str(uuid4())
        self.maven_bin = self.tmp / 'bin/maven'
        self.maven_bin.parent.mkdir(mode=0o700)
        self.maven_bin.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
        self.maven_bin.chmod(0o755)
        self.legacy = _seed_legacy_profile(self.profile_home, self.legacy_home)
        self.options = dict(runtime_root=self.runtime_root, maven_bin=self.maven_bin, profile_home=self.profile_home)
        self.skill_options = dict(self.options, project_workspaces=[(self.pid_a, self.ws_a)],
                                  per_project_hooks=True, phase='activate')

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_cli_stage_and_install_publish_the_same_complete_skills_and_aliases(self) -> None:
        stage = self.tmp / 'stage'
        cli._stage(self.runtime_root, self.pid_a, stage, self.maven_bin)
        self.assertFalse((self.profile_home / '.agents/skills').exists())
        with self.assertRaises(ValueError):
            cli._stage(self.runtime_root, self.pid_a, stage, self.maven_bin)

        rb = self.tmp / 'skills.json'
        hi.apply_install(**self.options, project_workspaces=[(self.pid_a, self.ws_a)],
                         per_project_hooks=True, rollback_path=rb)
        bodies = skill_bodies()
        for home in (stage / 'harness', self.profile_home):
            for root in (home / '.omp/agent/skills', home / '.agents/skills'):
                self.assertEqual({p.parent.name for p in root.glob('*/SKILL.md')},
                                 {'maven-core', 'maven-recall', 'maven-review', 'maven-approver'})
                for name, body in bodies.items():
                    self.assertEqual((root / name).read_bytes(), body)
                self.assertTrue((root / 'maven-core/references/project.md').is_file())
        for root in (stage / 'harness/.gemini/config/skills', self.profile_home / '.gemini/config/skills',
                     self.ws_a / '.agents/skills'):
            for alias in ('recall', 'review', 'approver'):
                body = (root / alias / 'SKILL.md').read_text()
                self.assertTrue(body.startswith(f'---\nname: {alias}\n'))
                self.assertEqual(body.replace(f'name: {alias}', f'name: maven-{alias}', 1).encode(),
                                 bodies[f'maven-{alias}/SKILL.md'])
        bundle = json.loads(rb.read_text())
        hi.apply_rollback(bundle)
        self.assertFalse((self.profile_home / '.omp/agent/skills/maven-core/references/project.md').exists())
        self.assertFalse((self.ws_a / '.agents/skills/review/SKILL.md').exists())
        self.assertFalse((self.profile_home / '.gemini/config/skills/recall/SKILL.md').exists())

    def _skill_plan(self):
        return hi.plan_install(**self.skill_options)

    def _apply_skills(self, label):
        rollback = self.tmp / f'{label}.json'
        hi.apply_install(**self.skill_options, rollback_path=rollback)
        again = self._skill_plan()
        self.assertEqual(again['conflicts'], [])
        self.assertFalse(any(a['enabled'] for a in again['actions']))
        return json.loads(rollback.read_text())

    def test_ownership_survives_unchanged_files_aliases_and_arbitrary_release_rollback(self):
        # The initial profile already contains exact matches, not new file writes.
        # None of these synthetic versions can be identified by historical release pins.
        first = {name: body + b'\nFirst release.\n' for name, body in skill_bodies().items()}
        second = dict(first)
        second['maven-core/SKILL.md'] += b'\nSecond release.\n'
        third = {name: body + b'\nThird release.\n' for name, body in second.items()}

        def expected(bodies):
            files = {self.profile_home / root / name: body
                     for root in ('.omp/agent/skills', '.agents/skills') for name, body in bodies.items()}
            for root in (self.profile_home / '.gemini/config/skills', self.ws_a / '.agents/skills'):
                for alias in ('recall', 'approver', 'review'):
                    body = bodies[f'maven-{alias}/SKILL.md']
                    files[root / alias / 'SKILL.md'] = body.replace(b'name: maven-', b'name: ', 1)
            return files

        for path, content in expected(first).items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        for label, bodies in [('first', first), ('second', second), ('third', third)]:
            with patch.object(hi, 'skill_bodies', return_value=bodies):
                saved = self._apply_skills(label)
            for path, content in expected(bodies).items():
                self.assertEqual(path.read_bytes(), content, path)
        hi.apply_rollback(saved)
        for path, content in expected(second).items():
            self.assertEqual(path.read_bytes(), content, path)
        with patch.object(hi, 'skill_bodies', return_value=second):
            restored = self._skill_plan()
            self.assertFalse(restored['conflicts'])
            self.assertFalse(any(a['enabled'] for a in restored['actions']))
        with patch.object(hi, 'skill_bodies', return_value=third):
            self._apply_skills('third-again')

    def test_owner_edits_block_entire_upgrade_with_observed_hashes(self):
        self._apply_skills('original')
        receipt = self.runtime_root / 'harness-skills.json'
        baseline = receipt.read_bytes()
        changed = {
            self.profile_home / '.omp/agent/skills/maven-core/references/update.md': b'Owner upgrade notes\n',
            self.profile_home / '.agents/skills/maven-review/SKILL.md': b'Owner review procedure\n',
            self.profile_home / '.gemini/config/skills/recall/SKILL.md': b'Owner recall alias\n',
            self.ws_a / '.agents/skills/approver/SKILL.md': b'Owner workspace alias\n',
        }
        for path, content in changed.items():
            path.write_bytes(content)
        future = {name: body + b'\nNext version.\n' for name, body in skill_bodies().items()}
        with patch.object(hi, 'skill_bodies', return_value=future):
            plan = self._skill_plan()
            conflicts = {Path(action['path']): action for action in plan['conflicts']}
            for path, content in changed.items():
                self.assertIn(path, conflicts)
                observed = hashlib.sha256(content).hexdigest()
                self.assertEqual(conflicts[path]['before_sha256'], observed)
                self.assertIn(observed, conflicts[path]['conflict'])
                self.assertFalse(conflicts[path]['enabled'])
            rollback = self.tmp / 'partial.json'
            with self.assertRaisesRegex(ValueError, observed):
                hi.apply_install(**self.skill_options, rollback_path=rollback)
            self.assertFalse(rollback.exists())
            for path, content in changed.items():
                self.assertEqual(path.read_bytes(), content)
            self.assertEqual(receipt.read_bytes(), baseline)
            self.assertEqual((self.profile_home / '.agents/skills/maven-core/SKILL.md').read_bytes(),
                             skill_bodies()['maven-core/SKILL.md'])

    def test_migrate_managed_hooks_only_and_preserve_disabled_and_owner_handlers(self):
        old_python = self.tmp / 'old/bin/python'
        command = [str(old_python), '-B', '-m', 'tools.maven.hooks.agy_hook_runner']
        workspace = self.ws_a / adapters.HARNESS_PROJECT_PATHS['agy']['hooks']
        workspace.parent.mkdir(parents=True, exist_ok=True)
        profile = self.legacy['agy_hooks']
        owner = [{'matcher': 'owner-read', 'hooks': [{'command': '/owner/bin/audit'}]}]
        originals = {}
        for path, options in ((workspace, dict(project_id=self.pid_a)), (profile, dict(workspace_scoped=True))):
            doc = json.loads(path.read_text()) if path.exists() else {}
            spec = adapters.render_agy_hooks(command, root_path=self.runtime_root, **options)['maven']
            doc['maven'] = dict(spec, PreToolUse=spec['PostToolUse'], enabled=False)
            doc['owner'] = {'PreToolUse': owner}
            path.write_text(json.dumps(doc))
            originals[path] = path.read_bytes()
        ext = self.profile_home / adapters.HARNESS_ADAPTER_PATHS['omp']['extension']
        ext.write_text(adapters.render_omp_extension('/old/bin/maven', self.runtime_root, target_kind='workspace'))
        args = dict(runtime_root=self.runtime_root, maven_bin=self.maven_bin, profile_home=self.profile_home,
                    project_workspaces=[(self.pid_a, self.ws_a)], per_project_hooks=True)
        plan = hi.plan_install(**args)
        self.assertFalse(plan['conflicts'])
        rollback = self.tmp / 'previous.json'
        hi.apply_install(**args, rollback_path=rollback)
        self.assertEqual(ext.read_text(), adapters.render_omp_extension(self.maven_bin, self.runtime_root, target_kind='workspace'))
        for path in originals:
            doc = json.loads(path.read_text())
            self.assertNotIn('PreToolUse', doc['maven'])
            self.assertIs(doc['maven']['enabled'], False)
            self.assertEqual(doc['owner']['PreToolUse'], owner)
            self.assertIn(sys.executable, doc['maven']['Stop'][0]['command'])
        again = hi.plan_install(**args)
        self.assertFalse(again['conflicts'])
        self.assertFalse(any(a['enabled'] for a in again['actions']))
        saved = json.loads(rollback.read_text())
        hi.apply_rollback(saved)
        for path, content in originals.items():
            self.assertEqual(path.read_bytes(), content)

        for path in originals:
            doc = json.loads(path.read_text())
            doc['maven']['PreToolUse'] = owner
            path.write_text(json.dumps(doc))
        ext.write_text(ext.read_text() + '\n// local customization\n')
        protected = {p: p.read_bytes() for p in (*originals, ext)}
        conflict = hi.plan_install(**args)
        self.assertEqual({Path(a['path']) for a in conflict['conflicts']}, set(protected))
        for action in conflict['conflicts']:
            actual = hashlib.sha256(protected[Path(action['path'])]).hexdigest()
            self.assertEqual(action['before_sha256'], actual)
            self.assertIn(actual, action['conflict'])
        with self.assertRaisesRegex(ValueError, 'conflicts'):
            hi.apply_install(**args, rollback_path=self.tmp / 'protected.json')
        self.assertEqual({p: p.read_bytes() for p in protected}, protected)

    def test_extension_upgrade_requires_exact_recorded_bytes(self):
        ext = self.profile_home / adapters.HARNESS_ADAPTER_PATHS['omp']['extension']
        hi.apply_install(**self.options, harnesses=['omp'], rollback_path=self.tmp / 'initial.json')
        original = ext.read_text()
        upgraded = original + '\n// new release\n'
        with patch.object(adapters, 'render_omp_extension', return_value=upgraded):
            result = hi.apply_install(**self.options, harnesses=['omp'], rollback_path=self.tmp / 'updated.json')
            self.assertEqual(result['changed_hooks'], ['omp'])
            self.assertEqual(ext.read_text(), upgraded)
        ext.write_text(upgraded + '// owner change\n')
        with self.assertRaisesRegex(ValueError, hashlib.sha256(ext.read_bytes()).hexdigest()):
            hi.apply_install(**self.options, rollback_path=self.tmp / 'blocked.json')
        self.assertEqual(ext.read_text(), upgraded + '// owner change\n')

    def test_edited_aliases_and_legacy_bundles_survive_activation(self) -> None:
        edited = {
            self.profile_home / '.gemini/config/skills/recall/SKILL.md': b'---\nname: recall\n---\nMy hook\n',
            self.ws_a / '.agents/skills/approver/SKILL.md': b'---\nname: approver\n---\nMy policy\n',
            self.profile_home / '.agents/skills/maven-review/SKILL.md': b'My review\n',
            self.profile_home / '.omp/agent/skills/maven-core/references/project.md': b'My notes\n',
        }
        for path, body in edited.items():
            path.parent.mkdir(parents=True)
            path.write_bytes(body)
        legacy = self.profile_home / '.gemini/skills/maven'
        shutil.copytree(self.profile_home / '.omp/agent/skills/maven-core', legacy)
        (legacy / 'SKILL.md').write_text('---\nname: maven\n---\nCustom\n')
        conflicts = {Path(a['path']) for a in self._skill_plan()['conflicts']}
        self.assertTrue(set(edited) <= conflicts)
        self.assertIn(legacy / 'SKILL.md', conflicts)
        with self.assertRaisesRegex(ValueError, 'conflicts'):
            hi.apply_install(**self.skill_options, rollback_path=self.tmp / 'activation.json')
        for path, body in edited.items():
            self.assertEqual(path.read_bytes(), body)
        self.assertFalse((self.profile_home / '.omp/agent/skills/maven-core/SKILL.md').exists())
        self.assertEqual((legacy / 'references/project.md').read_bytes(), b'My notes\n')
        self.assertTrue((legacy / 'SKILL.md').is_file())

    def _old_bundle(self, root='.omp/agent/skills'):
        directory = self.profile_home / root / 'maven'
        (directory / 'references').mkdir(parents=True)
        old = {directory / 'SKILL.md': b'---\nname: maven\n---\nEarlier release\n'}
        for name in ('addressing', 'project', 'reconcile', 'secrets', 'team', 'update'):
            old[directory / f'references/{name}.md'] = f'previous {name}\n'.encode()
        for path, data in old.items():
            path.write_bytes(data)
            path.chmod(0o640)
        return old

    def _record(self, home, files, refs=None):
        with patch.object(Path, 'home', return_value=self.profile_home):
            record_installation(home, self.tmp, files, files if refs is None else refs)

    def _activation(self):
        return hi.plan_install(runtime_root=self.runtime_root, maven_bin=self.maven_bin,
                               profile_home=self.profile_home, phase='activate')

    def test_legacy_skills_retire_only_under_exact_receipt_and_roll_back(self):
        old = self._old_bundle() | self._old_bundle('.gemini/skills')
        self._record(self.legacy_home, old)
        receipt = self.legacy_home / MANIFEST
        original = receipt.read_bytes()
        plan = self._activation()
        self.assertEqual(plan['conflicts'], [])
        rb = self.tmp / 'restore.json'
        hi.apply_install(**self.options, phase='activate', rollback_path=rb)
        self.assertFalse(any(path.exists() for path in old))
        for name in ('recall', 'approver', 'review'):
            self.assertIn(f'name: {name}\n', (self.profile_home / '.gemini/config/skills' /
                                             name / 'SKILL.md').read_text())
        bundle = json.loads(rb.read_text())
        hi.apply_rollback(bundle)
        self.assertEqual(receipt.read_bytes(), original)
        for path, data in old.items():
            self.assertEqual(path.read_bytes(), data)
            self.assertEqual(path.stat().st_mode & 0o777, 0o640)

    def test_receiptless_legacy_bundle_is_preserved(self):
        old = self._old_bundle()
        rollback = self.tmp / 'old.json'
        first = next(iter(old))
        with self.assertRaisesRegex(ValueError, hashlib.sha256(old[first]).hexdigest()):
            hi.apply_install(**self.options, phase='activate', rollback_path=rollback)
        self.assertFalse(rollback.exists())
        self.assertEqual({p: p.read_bytes() for p in old}, old)

    def test_partial_or_untrusted_ownership_preserves_legacy_skill(self):
        old = self._old_bundle()
        home = self.profile_home / '.maven'
        home.mkdir(mode=0o700)
        self._record(home, old)
        receipt = home / MANIFEST
        manifest = read_private(receipt)
        first = str(next(iter(old)))
        for label, changes in (
            ('reference only', {'owned': {}}),
            ('missing ref', {'skill_references': [str(p) for p in old if str(p) != first]}),
            ('partial', {'owned': {first: manifest['owned'][first]}, 'skill_references': [first]}),
            ('inactive', {'active': False}),
            ('wrong home', {'home': str(self.tmp)}),
            ('malformed', {'owned': None}),
        ):
            with self.subTest(label=label):
                save_private(receipt, manifest | changes)
                self.assertIn(first, [a['path'] for a in self._activation()['conflicts']])
        save_private(receipt, manifest)
        receipt.chmod(0o644)
        self.assertIn(first, [a['path'] for a in self._activation()['conflicts']])
        receipt.chmod(0o600)
        path = next(iter(old))
        replacement = self.tmp / 'identical'
        replacement.write_bytes(old[path])
        replacement.chmod(0o640)
        replacement.replace(path)
        self.assertIn(first, [a['path'] for a in self._activation()['conflicts']])

    def test_registered_user_installation_protects_custom_profile_and_missing_receipt(self):
        old = self._old_bundle()
        record_installation(self.legacy_home, self.tmp, old, old)
        self.assertFalse(self._activation()['conflicts'])
        receipt = self.legacy_home / MANIFEST
        receipt.unlink()
        self.assertIn(str(next(iter(old))), [a['path'] for a in self._activation()['conflicts']])

    def test_shared_claim_after_preview_blocks_install(self):
        old = self._old_bundle()
        self._record(self.legacy_home, old)
        self.assertFalse(self._activation()['conflicts'])
        other = self.tmp / 'other'
        other.mkdir(mode=0o700)
        self._record(other, [], [next(iter(old))])
        rb = self.tmp / 'rollback.json'
        with self.assertRaisesRegex(ValueError, 'shared'):
            hi.apply_install(**self.options, phase='activate', rollback_path=rb)
        self.assertFalse(rb.exists())
        self.assertEqual({p: p.read_bytes() for p in old}, old)

    def test_ownership_rechecked_after_rollback_snapshot_before_unlink(self):
        old = self._old_bundle()
        self._record(self.legacy_home, old)
        original_write = hi._atomic_write_bytes
        rb = self.tmp / 'snapshot.json'

        def write(path, data, **kw):
            result = original_write(path, data, **kw)
            if path == rb:
                next(iter(old)).chmod(0o600)
            return result

        before = {p: p.read_bytes() for p in self.legacy.values()}
        with patch.object(hi, '_atomic_write_bytes', write):
            with self.assertRaisesRegex(ValueError, 'differs from installer ownership'):
                hi.apply_install(**self.options, phase='activate', rollback_path=rb)
        self.assertTrue(all(path.read_bytes() == body for path, body in old.items()))
        hi.apply_rollback(json.loads(rb.read_bytes()))
        self.assertEqual({p: p.read_bytes() for p in before}, before)

    def test_activation_never_deletes_a_customized_retired_extension(self):
        extension = self.legacy['omp_turn']
        owner = extension.read_bytes() + b'// owner MAVEN_HOME customization\n'
        extension.write_bytes(owner)
        with self.assertRaisesRegex(ValueError, hashlib.sha256(owner).hexdigest()):
            hi.apply_install(**self.options, phase='activate', rollback_path=self.tmp / 'blocked.json')
        self.assertEqual(extension.read_bytes(), owner)

    def test_updating_launchers_does_not_enable_disabled_workspace_servers(self):
        for app, rel, flag, value in [('omp', '.omp/mcp.json', 'enabled', False),
                                      ('agy', '.agents/mcp_config.json', 'disabled', True)]:
            config = self.ws_a / rel
            config.parent.mkdir(exist_ok=True)
            server = adapters.render_mcp_server(self.maven_bin, self.runtime_root, self.pid_a, harness=app)
            prior = dict(server, command='/old/bin/maven', env={'OWNER': 'custom'}, **{flag: value})
            config.write_text(json.dumps({'mcpServers': {'maven': prior}}))
            actions = []
            hi._plan_workspace_mcp(actions=actions, harness=app, project_id=self.pid_a, action_id='test',
                                   path=config, server_entry=server)
            updated = json.loads(actions[0]['after_content'])['mcpServers']['maven']
            self.assertEqual(updated['command'], str(self.maven_bin))
            self.assertIs(updated[flag], value)
            self.assertEqual(updated['env'], prior['env'])

    def test_stage_preserves_legacy_and_fleet_while_scoping_per_project_mcp(self) -> None:
        # Planning is strictly read-only.
        fleet_before = self.legacy['omp_fleet'].read_bytes()
        agy_hooks_before = self.legacy['agy_hooks'].read_bytes()
        omp_mcp_before = self.legacy['omp_mcp'].read_bytes()

        options = dict(self.options, project_workspaces=[(self.pid_a, self.ws_a), (self.pid_b, self.ws_b)],
                       phase='stage')
        plan = hi.plan_install(**options)
        # Zero disk mutation during plan_install.
        self.assertFalse((self.ws_a / '.omp/mcp.json').exists())
        self.assertFalse((self.ws_a / '.agents/mcp_config.json').exists())
        self.assertFalse((self.profile_home / '.omp/agent/extensions/maven-continuity.js').exists())
        self.assertEqual(self.legacy['agy_hooks'].read_bytes(), agy_hooks_before)

        # All legacy double writers are detected and DEFERRED during stage.
        self.assertTrue(len(plan['legacy_double_writers']) >= 5)
        self.assertTrue(all(lw['disposition'] == 'deferred_until_activation' for lw in plan['legacy_double_writers']))
        self.assertEqual(plan['conflicts'], [])
        self.assertTrue(all(f['disposition'] == 'preserved' and f['present'] for f in plan['retained_fleet']))

        rb_stage = self.tmp / 'rollback-stage.json'
        res = hi.apply_install(**options, rollback_path=rb_stage)
        self.assertEqual(res['changed_hooks'], ['agy', 'omp'])
        again = hi.apply_install(**options, rollback_path=self.tmp / 'again.json')
        self.assertEqual(again['changed_hooks'], [])
        self.assertEqual(again['applied_paths'], [])
        self.assertEqual(res['status'], 'applied')
        self.assertTrue(rb_stage.is_file())
        self.assertEqual(rb_stage.stat().st_mode & 0o777, 0o600)

        # Per-project MCP files have exact `maven --root ABS mcp --project UUID` for each project!
        for ws, pid in ((self.ws_a, self.pid_a), (self.ws_b, self.pid_b)):
            omp_ws = json.loads((ws / '.omp/mcp.json').read_text(encoding='utf-8'))
            self.assertEqual(omp_ws['mcpServers']['maven'], {
                'type': 'stdio',
                'command': str(self.maven_bin),
                'args': ['--root', str(self.runtime_root), 'mcp', '--project', pid],
            })
            agy_ws = json.loads((ws / '.agents/mcp_config.json').read_text(encoding='utf-8'))
            self.assertEqual(agy_ws['mcpServers']['maven'], {
                'command': str(self.maven_bin),
                'args': ['--root', str(self.runtime_root), 'mcp', '--project', pid],
            })

        # Global OMP continuity extension uses workspace mode (NEVER pins a single project UUID!).
        omp_ext = (self.profile_home / '.omp/agent/extensions/maven-continuity.js').read_text(encoding='utf-8')
        self.assertIn('const TARGET_KIND = "workspace";', omp_ext)
        self.assertIn('const BOUND_PROJECT_ID = null;', omp_ext)
        self.assertNotIn(self.pid_a, omp_ext)
        self.assertNotIn(self.pid_b, omp_ext)

        # Global AGY hooks.json adds "maven" (--workspace-scoped), preserves "maven-leader" (Fleet),
        # preserves "owner-lint", and leaves legacy "maven-fleet" intact during stage.
        agy_hooks_after = json.loads(self.legacy['agy_hooks'].read_text(encoding='utf-8'))
        self.assertEqual(adapters.validate_agy_hooks_doc(agy_hooks_after), [])
        self.assertIn('maven', agy_hooks_after)
        self.assertIn('--workspace-scoped', agy_hooks_after['maven']['SessionStart'][0]['command'])
        self.assertNotIn(self.pid_a, json.dumps(agy_hooks_after))
        self.assertEqual(agy_hooks_after['maven-leader'], json.loads(agy_hooks_before)['maven-leader'])
        self.assertEqual(agy_hooks_after['owner-lint'], json.loads(agy_hooks_before)['owner-lint'])
        self.assertIn('maven-fleet', agy_hooks_after)
        self.assertTrue((self.profile_home / '.gemini/config/skills/recall/SKILL.md').is_file())

        # Fleet & legacy writers remained untouched during stage.
        self.assertEqual(self.legacy['omp_fleet'].read_bytes(), fleet_before)
        self.assertEqual(self.legacy['omp_mcp'].read_bytes(), omp_mcp_before)
        self.assertTrue(self.legacy['omp_turn'].exists())

    def test_controlled_activation_removes_legacy_double_writers_retains_fleet_and_rolls_back(self) -> None:
        # Capture exact pre-activation snapshots of every legacy file.
        orig_bytes = {k: p.read_bytes() for k, p in self.legacy.items()}
        orig_modes = {k: p.stat().st_mode & 0o777 for k, p in self.legacy.items()}

        options = dict(self.options, project_workspaces=[(self.pid_a, self.ws_a), (self.pid_b, self.ws_b)],
                       phase='activate')
        plan = hi.plan_install(**options)
        self.assertEqual(plan['conflicts'], [])
        self.assertTrue(all(lw['disposition'] == 'scheduled_for_removal' for lw in plan['legacy_double_writers']))

        rb_path = self.tmp / 'rollback-activate.json'
        applied = hi.apply_install(**options, rollback_path=rb_path)
        self.assertEqual(applied['status'], 'applied')

        # 1. Legacy double writers removed cleanly while preserving unrelated owner config!
        omp_mcp_doc = json.loads(self.legacy['omp_mcp'].read_text(encoding='utf-8'))
        self.assertNotIn('maven', omp_mcp_doc.get('mcpServers', {}))
        self.assertIn('other-tool', omp_mcp_doc['mcpServers'])
        self.assertTrue(omp_mcp_doc['ownerSetting'])
        self.assertEqual(self.legacy['omp_mcp'].stat().st_mode & 0o777, orig_modes['omp_mcp'])

        agy_mcp_doc = json.loads(self.legacy['agy_mcp'].read_text(encoding='utf-8'))
        self.assertNotIn('maven', agy_mcp_doc.get('mcpServers', {}))
        self.assertIn('owner-mcp', agy_mcp_doc['mcpServers'])
        self.assertEqual(self.legacy['agy_mcp'].stat().st_mode & 0o777, orig_modes['agy_mcp'])

        self.assertFalse(self.legacy['omp_turn'].exists())
        self.assertEqual(self.legacy['omp_agents'].read_text(encoding='utf-8').strip(), 'Owner custom OMP guidance.')
        self.assertEqual(self.legacy['agy_agents'].read_text(encoding='utf-8').strip(), 'Owner AGY standing note.')

        agy_hooks_doc = json.loads(self.legacy['agy_hooks'].read_text(encoding='utf-8'))
        self.assertNotIn('maven-fleet', agy_hooks_doc)
        self.assertIn('maven', agy_hooks_doc)
        self.assertIn('owner-lint', agy_hooks_doc)

        # 2. Fleet access strictly RETAINED for BOTH OMP and AGY!
        self.assertEqual(self.legacy['omp_fleet'].read_bytes(), orig_bytes['omp_fleet'])
        self.assertEqual(agy_hooks_doc['maven-leader'], json.loads(orig_bytes['agy_hooks'])['maven-leader'])

        # 3. Offline status reports clean=True, zero scope violations, zero remaining legacy writers!
        st = hi.inspect_status(
            runtime_root=self.runtime_root,
            profile_home=self.profile_home,
            project_workspaces=[(self.pid_a, self.ws_a), (self.pid_b, self.ws_b)],
        )
        self.assertTrue(st['clean'])
        self.assertEqual(st['scope_violations'], [])
        self.assertEqual(st['legacy_double_writers'], [])
        self.assertEqual(len(st['workspaces']), 2)
        for ws_rep in st['workspaces']:
            self.assertEqual(ws_rep['harnesses']['omp']['state'], 'linked')
            self.assertEqual(ws_rep['harnesses']['agy']['state'], 'linked')

        # 4. Rollback restores EVERY modified/deleted file byte-for-byte with original modes
        # and removes newly created files cleanly!
        bundle = json.loads(rb_path.read_text(encoding='utf-8'))
        rb_prev = hi.plan_rollback(bundle)
        self.assertEqual(rb_prev['status'], 'ready')
        rb_res = hi.apply_rollback(bundle)
        self.assertEqual(rb_res['status'], 'rolled_back')

        for k, p in self.legacy.items():
            self.assertEqual(p.read_bytes(), orig_bytes[k], k)
            self.assertEqual(p.stat().st_mode & 0o777, orig_modes[k], k)
        self.assertFalse((self.profile_home / '.omp/agent/extensions/maven-continuity.js').exists())
        self.assertFalse((self.ws_a / '.omp/mcp.json').exists())
        self.assertFalse((self.ws_b / '.agents/mcp_config.json').exists())

    def test_apply_recomputes_actions_and_preserves_settings_added_since_preview(self):
        options = dict(self.options, project_workspaces=[(self.pid_a, self.ws_a)], hook_timeout=25)
        plan = hi.plan_install(**options)
        self.assertFalse(plan['conflicts'])
        config = self.ws_a / '.omp/mcp.json'
        config.parent.mkdir()
        before = b'{"mcpServers":{"owner":{"command":"/owner/new"}}}\n'
        config.write_bytes(before)
        rb = self.tmp / 'fresh.json'
        hi.apply_install(**options, rollback_path=rb)
        servers = json.loads(config.read_bytes())['mcpServers']
        self.assertEqual(servers['owner'], {'command': '/owner/new'})
        self.assertEqual(servers['maven']['args'][-1], self.pid_a)
        hooks = json.loads(self.legacy['agy_hooks'].read_text())
        self.assertEqual(hooks['maven']['SessionStart'][0]['timeout'], 25)
        hi.apply_rollback(json.loads(rb.read_text()))
        self.assertEqual(config.read_bytes(), before)

    def test_rollback_cannot_clobber_an_existing_file_or_an_install_target(self):
        existing = self.tmp / 'existing.json'
        existing.write_text('owner data')
        target = self.profile_home / '.omp/agent/extensions/maven-continuity.js'
        for path in (existing, target, self.runtime_root / 'harness-skills.json'):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, 'rollback bundle path'):
                hi.apply_install(**self.options, rollback_path=path)
        self.assertEqual(existing.read_text(), 'owner data')
        self.assertFalse(target.exists())

    def test_omp_fleet_and_agy_coexistence_preserves_fleet_inode_and_prints_clear_cli_help(self) -> None:
        fleet_st_before = self.legacy['omp_fleet'].stat()
        fleet_bytes_before = self.legacy['omp_fleet'].read_bytes()
        leader_before = json.loads(self.legacy['agy_hooks'].read_text(encoding='utf-8'))['maven-leader']

        hi.apply_install(**self.skill_options, rollback_path=self.tmp / 'rb-coexist.json')

        # Native OMP maven-fleet.js keeps exact same inode, mode, and bytes alongside maven-continuity.js!
        fleet_st_after = self.legacy['omp_fleet'].stat()
        self.assertEqual((fleet_st_after.st_dev, fleet_st_after.st_ino), (fleet_st_before.st_dev, fleet_st_before.st_ino))
        self.assertEqual(self.legacy['omp_fleet'].read_bytes(), fleet_bytes_before)
        self.assertTrue((self.profile_home / '.omp/agent/extensions/maven-continuity.js').is_file())

        # AGY hooks.json coexists with maven-leader + maven + owner-lint.
        hooks_after = json.loads(self.legacy['agy_hooks'].read_text(encoding='utf-8'))
        self.assertEqual(hooks_after['maven-leader'], leader_before)
        self.assertIn('maven', hooks_after)
        self.assertIn('owner-lint', hooks_after)

        # CLI --help includes clear coexistence and workflow instructions.
        help_buf = io.StringIO()
        with redirect_stdout(help_buf):
            with self.assertRaises(SystemExit) as cm:
                hi.main(['--help'])
        self.assertEqual(cm.exception.code, 0)
        help_text = help_buf.getvalue()
        self.assertIn('maven --root ABS mcp --project UUID', help_text)
        self.assertIn('maven-fleet.js', help_text)
        self.assertIn('maven-leader', help_text)
        self.assertIn('--rollback-path', help_text)

    def test_preview_does_not_initialize_a_missing_store(self):
        with redirect_stdout(io.StringIO()):
            rc = hi.main(['plan', '--root', str(self.runtime_root), '--profile-home', str(self.profile_home),
                          '--maven-bin', str(self.maven_bin), '--from-store'])
        self.assertEqual(rc, 2)
        self.assertEqual(list(self.runtime_root.iterdir()), [])

    def test_post_apply_drift_symlink_conflict_and_from_store_cli(self) -> None:
        # Seed a real local v0.2 Store with two bound workspaces (no AWS!).
        rt = Runtime(self.runtime_root)
        for pid, ws_id, ws_dir in ((self.pid_a, 'ws-a', self.ws_a), (self.pid_b, 'ws-b', self.ws_b)):
            rt.dispatch('project.save', {
                'project_id': pid,
                'id': pid,
                'data': {'title': f'Project {ws_id}', 'state': 'active'},
                'request_id': f'p-{ws_id}',
            })
            args = {
                'project_id': pid,
                'id': ws_id,
                'request_id': f'b-{ws_id}',
                'data': {'device_id': rt.device, 'path': str(ws_dir.resolve())},
            }
            prev = rt.dispatch('workspace.preview', args)['preview']
            rt.dispatch('workspace.save', {**args, 'preview': prev}, channel='owner')

        # Symlink target at workspace .omp/mcp.json -> recorded as conflict, never followed!
        decoy = self.tmp / 'decoy.json'
        decoy.write_text('{"decoy": true}\n', encoding='utf-8')
        (self.ws_b / '.omp').mkdir(mode=0o700)
        (self.ws_b / '.omp/mcp.json').symlink_to(decoy)

        rb_file = self.tmp / 'cli-rb.json'

        def run_cli(argv: list[str]) -> tuple[int, dict]:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = hi.main(argv)
            return rc, json.loads(buf.getvalue())

        options = ['--root', str(self.runtime_root), '--maven-bin', str(self.maven_bin),
                   '--python-bin', sys.executable, '--profile-home', str(self.profile_home),
                   '--from-store', '--phase', 'activate']
        rc, planned = run_cli(['plan', *options])
        self.assertEqual(rc, 0, planned)
        self.assertEqual([a['path'] for a in planned['conflicts']], [str(self.ws_b / '.omp/mcp.json')])
        self.assertFalse(any('after_content' in a for a in planned['actions']))
        self.assertFalse((self.ws_a / '.omp/mcp.json').exists())

        apply = ['apply', *options, '--rollback-path', str(rb_file)]
        rc_fail, err_out = run_cli(apply)
        self.assertEqual(rc_fail, 2)
        self.assertIn('Symlink', err_out['error'])
        self.assertFalse(rb_file.exists())
        self.assertFalse((self.ws_a / '.omp/mcp.json').exists())
        self.assertEqual(decoy.read_text(), '{"decoy": true}\n')

        (self.ws_b / '.omp/mcp.json').unlink()
        rc_apply, apply_out = run_cli(apply)
        self.assertEqual(rc_apply, 0, apply_out)
        self.assertEqual(apply_out['changed_hooks'], ['agy', 'omp'])
        rc_st, st_out = run_cli(['status', '--root', str(self.runtime_root),
                                 '--profile-home', str(self.profile_home), '--from-store'])
        self.assertEqual(rc_st, 0)
        self.assertTrue(st_out['clean'])
        self.assertEqual(len(st_out['workspaces']), 2)

        rollback = ['rollback', '--rollback-path', str(rb_file)]
        config = self.ws_a / '.omp/mcp.json'
        installed = config.read_bytes()
        config.write_text('{"owner": "edit"}\n')
        self.assertEqual(run_cli([*rollback, '--preview'])[1]['drifted_paths'], [str(config)])
        rc_rb_deny, deny_out = run_cli(rollback)
        self.assertEqual(rc_rb_deny, 2)
        self.assertIn('changed after apply', deny_out['error'])
        self.assertEqual(config.read_text(), '{"owner": "edit"}\n')
        config.write_bytes(installed)
        self.assertEqual(run_cli([*rollback, '--preview'])[1]['status'], 'ready')
        self.assertTrue(config.is_file())
        self.assertEqual(run_cli(rollback)[1]['status'], 'rolled_back')
        self.assertFalse(config.exists())


if __name__ == '__main__':
    unittest.main()

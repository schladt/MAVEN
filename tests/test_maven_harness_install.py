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

from tools.maven.harness_install import skill_bodies
from tools.maven import cli
from tools.maven import harness_install as hi
from tools.maven.hooks import adapters
from tools.maven.runtime import Runtime


class TestHarnessInstall(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix='mv-hi-')).resolve()
        os.chmod(self.tmp, 0o700)
        self.runtime_root = self.tmp / 'profile-v02'
        self.runtime_root.mkdir(mode=0o700)
        self.profile_home = self.tmp / 'user-home'
        self.profile_home.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, HOME=str(self.tmp)))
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
        self.agy_hooks = self.profile_home / adapters.HARNESS_ADAPTER_PATHS['agy']['hooks']
        self.agy_hooks.parent.mkdir(parents=True)
        self.fleet = self.profile_home / adapters.HARNESS_ADAPTER_PATHS['omp']['fleet_extension']
        self.fleet.parent.mkdir(parents=True)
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
        staged = stage / 'harness' / self.fleet.relative_to(self.profile_home)
        self.assertEqual(staged.read_bytes(), self.fleet.read_bytes())
        self.assertIn(json.dumps(str(self.maven_bin.with_name('maven-fleet'))), self.fleet.read_text())
        self.assertIn(json.dumps(str(self.runtime_root)), self.fleet.read_text())
        for home in (stage / 'harness', self.profile_home):
            for root in (home / '.omp/agent/skills', home / '.agents/skills'):
                self.assertEqual({p.parent.name for p in root.glob('*/SKILL.md')},
                                 {'maven-core', 'maven-recall', 'maven-review', 'maven-approver', 'maven-reconcile'})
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

    def test_retire_only_owned_cloud_launchers_and_guides_with_rollback(self):
        home = self.profile_home / '.maven'
        runtime = home / 'venv'
        login = runtime / 'bin/maven-login'
        unrelated = runtime / 'bin/aws'
        old = self.profile_home / '.omp/agent/skills/maven-setup/SKILL.md'
        custom = self.profile_home / '.agents/skills/maven-setup/SKILL.md'
        evidence = home / 'runtime/backup.zip'
        for path in (login, unrelated, old, custom, evidence):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'original')
            path.chmod(0o700 if path == login else 0o600)

        def entry(path):
            return dict(type='file', mode=path.stat().st_mode & 0o777, uid=os.getuid(), ino=path.stat().st_ino,
                        size=path.stat().st_size, sha256=hashlib.sha256(path.read_bytes()).hexdigest())

        receipt = dict(schema=1, active=True, home=str(home), skill_references=[str(old)],
                       owned={str(old): {'': entry(old)}, str(runtime): {'bin/maven-login': entry(login),
                                                                      'bin/aws': entry(unrelated)}})
        manifest = home / 'installation.json'
        manifest.write_text(json.dumps(receipt))
        manifest.chmod(0o600)
        old.write_bytes(b'owner edits')
        with self.assertRaisesRegex(ValueError, 'preserved'):
            hi.apply_install(**self.skill_options, rollback_path=self.tmp / 'held')
        self.assertEqual(old.read_bytes(), b'owner edits')
        self.assertTrue(login.exists())
        old.write_bytes(b'original')
        rollback = self.tmp / 'undo'
        hi.apply_install(**self.skill_options, rollback_path=rollback)
        for path in (old, login):
            self.assertFalse(path.exists())
        for path in (unrelated, custom, evidence):
            self.assertEqual(path.read_bytes(), b'original')
        hi.apply_rollback(json.loads(rollback.read_bytes()))
        self.assertEqual(old.read_bytes(), b'original')
        self.assertEqual(login.read_bytes(), b'original')
        self.assertEqual(login.stat().st_mode & 0o777, 0o700)

    def test_new_reconcile_skill_replaces_its_recorded_obsolete_namesake_and_is_never_retired(self):
        home = self.profile_home / '.maven'
        home.mkdir()
        used, unused, edited = (self.profile_home / root / 'maven-reconcile/SKILL.md'
                                for root in ('.omp/agent/skills', '.claude/skills', '.agents/skills'))

        def record(*paths):
            for path in paths:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b'obsolete')
                path.chmod(0o600)
            receipt = {str(p): {'': dict(type='file', mode=0o600, uid=os.getuid(), ino=p.stat().st_ino, size=8,
                                         sha256=hashlib.sha256(b'obsolete').hexdigest())} for p in paths}
            manifest = home / 'installation.json'
            manifest.write_text(json.dumps(dict(schema=1, active=True, home=str(home), skill_references=[str(p) for p in paths],
                                                owned=receipt)))
            manifest.chmod(0o600)

        record(used, unused, edited)
        edited.write_bytes(b'owner edits')
        with self.assertRaisesRegex(ValueError, 'preserved'):
            hi.apply_install(**self.skill_options, rollback_path=self.tmp / 'held')
        self.assertEqual((used.read_bytes(), edited.read_bytes()), (b'obsolete', b'owner edits'))
        record(used, unused, edited)
        current = skill_bodies()['maven-reconcile/SKILL.md']
        saved = self._apply_skills('replace')  # Planning again proposes no retirement.
        self.assertEqual((used.read_bytes(), edited.read_bytes(), unused.exists()), (current, current, False))
        hi.apply_rollback(saved)
        for path in (used, unused, edited):
            self.assertEqual(path.read_bytes(), b'obsolete')

    def test_retirement_keeps_only_the_current_release_forwarder(self):
        home = self.profile_home / '.maven'
        old = home / 'venv/bin/maven-secrets'
        old.parent.mkdir(parents=True)
        manifest = home / 'installation.json'
        manifest.write_text(json.dumps(dict(schema=1, active=True, home=str(home),
            owned={str(home / 'venv'): {'bin/maven-secrets': {'type': 'file'}}})))
        manifest.chmod(0o600)
        prefix = self.tmp / 'managed'
        slot = prefix / 'releases/first'
        launcher = slot / 'venv/bin/maven-secrets'
        launcher.parent.mkdir(parents=True)
        launcher.write_bytes(b'current')
        launcher.chmod(0o700)
        current = prefix / 'current'
        current.symlink_to(slot)
        target = current / 'venv/bin/maven-secrets'
        old.symlink_to(target)
        options = dict(self.skill_options, maven_bin=prefix / 'releases/second/venv/bin/maven')
        hi.apply_install(**options, rollback_path=self.tmp / 'undo')
        self.assertEqual(old.readlink(), target)
        self.assertEqual(launcher.read_bytes(), b'current')
        old.unlink()
        old.symlink_to(self.maven_bin)
        with self.assertRaisesRegex(ValueError, 'Symlink'):
            hi.plan_install(**options)
        self.assertEqual(old.readlink(), self.maven_bin)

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

    def test_refresh_managed_hooks_only_and_preserve_disabled_and_owner_handlers(self):
        old_python = self.tmp / 'old/bin/python'
        command = [str(old_python), '-B', '-m', 'tools.maven.hooks.agy_hook_runner']
        workspace = self.ws_a / adapters.HARNESS_PROJECT_PATHS['agy']['hooks']
        workspace.parent.mkdir(parents=True, exist_ok=True)
        profile = self.agy_hooks
        owner = [{'matcher': 'owner-read', 'hooks': [{'command': '/owner/bin/audit'}]}]
        originals = {}
        for path, options in ((workspace, dict(project_id=self.pid_a)), (profile, dict(workspace_scoped=True))):
            doc = json.loads(path.read_text()) if path.exists() else {}
            spec = adapters.render_agy_hooks(command, root_path=self.runtime_root, **options)['maven']
            doc['maven'] = dict(spec, enabled=False)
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

    def test_unmanaged_fleet_extension_blocks_apply_and_managed_upgrade_rolls_back(self):
        self.fleet.write_text('// personal extension\n')
        rollback = self.tmp / 'upgrade.json'
        with self.assertRaisesRegex(ValueError, 'maven-fleet.js'):
            hi.apply_install(**self.options, rollback_path=rollback)
        self.assertFalse(rollback.exists())
        self.assertEqual(self.fleet.read_text(), '// personal extension\n')
        self.fleet.unlink()
        self._apply_skills('initial')
        original = self.fleet.read_bytes()
        with patch.object(hi, 'render_fleet_extension', return_value='// new Fleet release\n'):
            installed = hi.apply_install(**self.skill_options, rollback_path=rollback)
        self.assertEqual(installed['changed_hooks'], ['omp'])
        self.assertEqual(self.fleet.read_text(), '// new Fleet release\n')
        hi.apply_rollback(json.loads(rollback.read_text()))
        self.assertEqual(self.fleet.read_bytes(), original)
        self.fleet.write_bytes(original + b'// my edits\n')
        with self.assertRaisesRegex(ValueError, 'maven-fleet.js'):
            hi.apply_install(**self.options, rollback_path=self.tmp / 'edited.json')

    def test_concurrent_edit_after_snapshot_is_preserved_on_partial_rollback(self):
        rollback = self.tmp / 'interrupted.json'
        snapshot = hi._save_rollback

        def save(path, bundle, *, create):
            snapshot(path, bundle, create=create)
            if create:
                self.fleet.write_text('// concurrent user change\n')

        with patch.object(hi, '_save_rollback', side_effect=save), self.assertRaisesRegex(ValueError, 'changed during'):
            hi.apply_install(**self.options, rollback_path=rollback)
        continuity = self.profile_home / adapters.HARNESS_ADAPTER_PATHS['omp']['extension']
        self.assertTrue(continuity.exists())
        hi.apply_rollback(json.loads(rollback.read_bytes()))
        self.assertFalse(continuity.exists())
        self.assertEqual(self.fleet.read_text(), '// concurrent user change\n')
        self.assertFalse((self.runtime_root / 'harness-skills.json').exists())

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

    def test_conflicting_global_and_workspace_mcp_entries_are_not_replaced(self):
        paths = []
        for harness in ('omp', 'agy'):
            paths.append(self.profile_home / adapters.HARNESS_ADAPTER_PATHS[harness]['mcp'])
            paths.append(self.ws_a / adapters.HARNESS_PROJECT_PATHS[harness]['mcp'])
        custom = '{"mcpServers":{"maven":{"command":"/owner/custom"}}}\n'
        for path in paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(custom)
        self.assertEqual({Path(a['path']) for a in self._skill_plan()['conflicts']}, set(paths))
        with self.assertRaisesRegex(ValueError, 'conflicts'):
            hi.apply_install(**self.skill_options, rollback_path=self.tmp / 'protected.json')
        for path in paths:
            self.assertEqual(path.read_text(), custom)
        self.assertFalse(hi.inspect_status(runtime_root=self.runtime_root, profile_home=self.profile_home)['clean'])

    def test_rules_and_unrelated_settings_survive_update_and_rollback(self):
        rules = self.profile_home / '.gemini/AGENTS.md'
        owner = b'Owner rules.  \n'
        rules.write_bytes(owner)
        original = b'{"audit":{"Stop":[{"command":"/owner/audit"}]}}\n'
        self.agy_hooks.write_bytes(original)
        self.agy_hooks.chmod(0o640)
        options = dict(self.skill_options, include_managed_rules=True)
        rollback = self.tmp / 'rules.json'
        hi.apply_install(**options, rollback_path=rollback)
        self.assertEqual(json.loads(self.agy_hooks.read_bytes())['audit'], json.loads(original)['audit'])
        self.assertEqual(self.agy_hooks.stat().st_mode & 0o777, 0o640)
        installed = rules.read_bytes()
        self.assertTrue(installed.startswith(owner))
        rules.write_bytes(installed.replace(b'\n<!-- MAVEN_MANAGED_RULES_END', b' edited\n<!-- MAVEN_MANAGED_RULES_END'))
        self.assertEqual([a['path'] for a in hi.plan_install(**options)['conflicts']], [str(rules)])
        rules.write_bytes(installed)
        hi.apply_rollback(json.loads(rollback.read_text()))
        self.assertEqual(rules.read_bytes(), owner)
        self.assertEqual(self.agy_hooks.read_bytes(), original)
        self.assertFalse(self.fleet.exists())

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
        hooks = json.loads(self.agy_hooks.read_text())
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

    def test_plain_worker_has_no_mcp_or_hook_activity(self):
        from tools.maven.hooks import agy_hook_runner
        with patch.dict(os.environ, MAVEN_ROLE='worker'):
            self.assertEqual(cli.main(['--root', str(self.runtime_root), 'mcp', '--project', self.pid_a]), 0)
            for event in ('SessionStart', 'PreInvocation', 'PostInvocation', 'Stop'):
                result = agy_hook_runner.process_hook_event(
                    lambda op, args: self.fail(op), {'hookEventName': event, 'conversationId': 'worker'},
                    project_id=None, runtime_root=self.runtime_root, target_kind='workspace')
                self.assertEqual(result, {'decision': 'allow'} if event == 'Stop' else {})
        self.assertEqual(list(self.runtime_root.iterdir()), [])

    def test_preview_does_not_initialize_a_missing_store(self):
        with redirect_stdout(io.StringIO()):
            rc = hi.main(['plan', '--root', str(self.runtime_root), '--profile-home', str(self.profile_home),
                          '--maven-bin', str(self.maven_bin), '--from-store'])
        self.assertEqual(rc, 2)
        self.assertEqual(list(self.runtime_root.iterdir()), [])

    def test_post_apply_drift_symlink_conflict_and_from_store_cli(self) -> None:
        # Seed a disposable local store with two bound workspaces.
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

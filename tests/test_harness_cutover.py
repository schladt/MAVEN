"""Local harness bootstrap and receipt-scoped retirement of historical native hooks."""
import json
import os
import shlex
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from fleet_install_fixture import install_fleet_launcher
from tools.harness import (
    AGY_HOOKS, AGY_HOOK_KEY, FLEET_PATH, HARNESS_PATHS, LIFECYCLE_PATHS, SKILL_ENTRIES, SKILL_FILES, TURN_PATHS,
    apply_integration, apply_reviewed_integration, integration_plan, validate_default_profiles,
)
from tools.uninstall.common import read_private
from tools.uninstall.local import MANIFEST, record_installation


class HarnessIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.user = Path(self.directory.name).resolve()
        self.home = self.user / "instance with spaces ' and ; characters"
        self.home.mkdir(mode=0o700)
        self.fleet = install_fleet_launcher(self.home)
        self.enterContext(patch.dict(os.environ, HOME=str(self.user), MAVEN_HOME=str(self.home),
                                     PATH=str(self.user)))
        self.source = Path(__file__).resolve().parents[1]
        self.home_patch = patch.object(Path, 'home', return_value=self.user)
        self.home_patch.start()
        self.addCleanup(self.home_patch.stop)

    def apply(self, harnesses, **options):
        changes = integration_plan(self.home, harnesses, user_home=self.user, **options)
        for change in changes:
            apply_reviewed_integration(self.home, self.source, change)
        return changes

    def legacy(self, harness, *, modified=False):
        """Seed an old installation receipt, independent of today's configuration planner."""
        path = self.user / LIFECYCLE_PATHS[harness]
        path.parent.mkdir(parents=True, exist_ok=True)
        if harness == 'omp':
            value = '// old shutdown extension'
            path.write_text(value + ('\n// owner edit' if modified else ''))
            fmt = 'file'
        else:
            start, end = ('sessionStart', 'sessionEnd') if harness == 'copilot' else ('SessionStart', 'SessionEnd')
            value = {start: [{'command': 'old startup'}], end: [{'command': 'old shutdown'}]}
            document = {'version': 1, 'theme': 'owner',
                        'hooks': {start: [*value[start], {'command': 'keep'}], end: value[end]}}
            if modified:
                document['hooks'][end] = [{'command': 'owner replacement'}]
            path.write_text(json.dumps(document))
            fmt = 'json-hooks'
        path.chmod(0o600)
        record_installation(self.home, self.source, [], [], integrations=[{
            'path': str(path), 'format': fmt, 'key': 'maven-lifecycle', 'harness': harness,
            'target': 'lifecycle', 'value': value, 'created': harness == 'omp'}])
        return path

    def previous_turn(self, harness, *, base=None, profile=None, target=None):
        """A historical registration and its receipt; no retired program/template is needed."""
        base = base or self.user
        profile = profile or tuple(base / p for p in HARNESS_PATHS[harness][:2])
        target = target or base / TURN_PATHS[harness]
        target.parent.mkdir(parents=True, exist_ok=True)
        receipt = {'path': str(target), 'key': 'maven-turn', 'harness': harness,
                   'target': 'adapter', 'profile': list(map(str, profile)), 'created': not target.exists()}
        if harness == 'omp':
            body = '// previously installed extension for ' + json.dumps(str(self.home)) + '\n'
            target.write_text(body)
            receipt.update(format='file', value=body)
        else:
            events = {
                'claude': ('UserPromptSubmit', 'PostToolUse', 'Stop'),
                'codex': ('UserPromptSubmit', 'PostToolUse', 'Stop'),
                'gemini': ('BeforeAgent', 'AfterTool', 'AfterAgent'),
                'copilot': ('userPromptSubmitted', 'postToolUse', 'agentStop', 'preToolUse'),
            }[harness]
            document = json.loads(target.read_text()) if target.exists() else {}
            receipt.update(format='json-hooks', created_container='hooks' not in document,
                           created_version=harness == 'copilot' and 'version' not in document)
            if harness == 'copilot':
                document.setdefault('version', 1)
            hooks = document.setdefault('hooks', {})
            receipt['created_events'] = [event for event in events if event not in hooks]
            value = {}
            for event, phase in zip(events, ('begin', 'observe', 'end', 'guard')):
                cmd = shlex.join([str(self.home / 'venv/bin/python'), '-I', '-m', 'tools.turn_hook',
                                  harness, phase, '--home', str(self.home)])
                entry = ({'type': 'command', 'bash': cmd} if harness == 'copilot' else
                         {'hooks': [{'type': 'command', 'command': cmd}]})
                value[event] = [entry]
                hooks.setdefault(event, []).append(entry)
            target.write_text(json.dumps(document))
            receipt['value'] = value
        target.chmod(0o600)
        record_installation(self.home, self.source, [], [], integrations=[receipt])
        return target, receipt

    def test_omp_role_launch_upgrade_preserves_ownership_and_unrelated_servers(self):
        from tools.harness import remove_integration
        config = self.user / HARNESS_PATHS['omp'][0]
        config.parent.mkdir(parents=True)
        legacy = {'type': 'stdio', 'command': str(self.home / 'venv/bin/maven-mcp'), 'args': [],
                  'env': {'MAVEN_HOME': str(self.home), 'HOME': str(self.user)}}
        other = {'mcpServers': {'other': {'command': '/owner/executable'}}}
        document = {'mcpServers': {**other['mcpServers'], 'maven': legacy}}
        config.write_text(json.dumps(document))
        config.chmod(0o600)
        receipt = {'path': str(config), 'key': 'maven', 'format': 'json-entry', 'value': legacy,
                   'harness': 'omp', 'target': 'config', 'created': False, 'created_container': False}
        record_installation(self.home, self.source, [], [], integrations=[receipt])
        # An edit to our old entry must block migration, even with a matching old receipt.
        document['mcpServers']['maven'] = {**legacy, 'args': ['--owner-option']}
        config.write_text(json.dumps(document))
        conflict = integration_plan(self.home, ['omp'], user_home=self.user)[0]
        self.assertIn('conflict', conflict.receipt)
        self.assertEqual(json.loads(config.read_text()), document)
        document['mcpServers']['maven'] = legacy
        config.write_text(json.dumps(document))
        change = self.apply(['omp'])[0]
        migrated = json.loads(config.read_text())['mcpServers']['maven']
        self.assertNotEqual(migrated, legacy)
        current = next(i for i in read_private(self.home / MANIFEST)['integrations'] if i['path'] == str(config))
        self.assertEqual(current['value'], migrated)
        remove_integration(change.receipt)
        self.assertEqual(json.loads(config.read_text()), other)

    def test_trust_change_refreshes_only_exact_owned_servers_and_keeps_worker_selectors(self):
        import tomllib
        first, second = self.user / 'old-ca.pem', self.user / 'new-ca.pem'
        with patch.dict(os.environ, MAVEN_ROLE='worker', MAVEN_TEAM_DIRECTORY='/fixture/assignment',
                        HC_TERMINAL_ID='t123'):
            self.apply(HARNESS_PATHS, ca_bundle=first)
        codex = self.user / HARNESS_PATHS['codex'][0]
        codex.write_text(codex.read_text() + 'startup_timeout_sec = 40\n')
        before = codex.read_bytes()
        changes = self.apply(HARNESS_PATHS, ca_bundle=second)
        self.assertEqual([c.path for c in changes if c.receipt.get('conflict')], [codex])
        self.assertEqual(codex.read_bytes(), before)
        self.assertEqual(tomllib.loads(codex.read_text())['mcp_servers']['maven']['env']['AWS_CA_BUNDLE'], str(first))
        for name in ('omp', 'claude', 'gemini', 'copilot', 'agy'):
            server = json.loads((self.user / HARNESS_PATHS[name][0]).read_text())['mcpServers']['maven']
            self.assertEqual(server['env']['AWS_CA_BUNDLE'], str(second))
            if name == 'omp':
                self.assertEqual(server['args'][:-1], [
                    'MAVEN_ROLE=${MAVEN_ROLE:-leader}', 'MAVEN_MCP_TEAM_DIRECTORY=${MAVEN_TEAM_DIRECTORY:-}',
                    'MAVEN_MCP_TERMINAL_ID=${HC_TERMINAL_ID:-}'])
                self.assertNotIn('/fixture/assignment', json.dumps(server))
                self.assertNotIn('t123', json.dumps(server))

    def test_staged_install_and_machine_removal_for_all_harnesses(self):
        from tools.uninstall import local
        stage = self.user / 'inactive'
        changes = integration_plan(self.home, HARNESS_PATHS, user_home=stage)
        self.assertFalse(stage.exists(), 'planning may not create files or directories')
        for change in changes:
            self.assertNotIn('conflict', change.receipt)
            apply_reviewed_integration(self.home, self.source, change)
        for name, (_, context, _) in HARNESS_PATHS.items():
            with self.subTest(harness=name):
                self.assertIn('Every turn', (stage / context).read_text())
                if name == 'agy':
                    document = json.loads((stage / AGY_HOOKS).read_text())
                    handler = document[AGY_HOOK_KEY]
                    self.assertEqual(set(handler), {'SessionStart', 'PreInvocation'})
                    for registrations in handler.values():
                        entry, = registrations
                        self.assertEqual(shlex.split(entry['command']), [
                            'exec', str(self.home / 'venv/bin/python'), '-I', '-m', 'tools.fleet_agy_leader', 'hook'])
                        self.assertEqual(entry['timeout'], 15)
                else:
                    target = stage / TURN_PATHS[name]
                    if name == 'gemini':
                        self.assertNotIn('hooks', json.loads(target.read_text()))
                    else:
                        self.assertFalse(target.exists())
        extension, = [c for c in changes if c.receipt['target'] == 'extension']
        self.assertEqual(extension.path, stage / FLEET_PATH)
        self.assertIn(json.dumps(str(self.fleet)), extension.path.read_text())
        self.assertNotIn('__MAVEN_FLEET_BIN__', extension.path.read_text())
        again = integration_plan(self.home, HARNESS_PATHS, user_home=stage)
        self.assertTrue(all(c.before == c.after and not c.receipt.get('conflict') for c in again))
        plan = local.plan_machine(self.home, offline=True)
        for action in plan['actions']:
            if action['kind'] in ('local_barrier', 'local_integration'):
                local.execute(action, {}, lambda: None)
        for c in changes:
            self.assertFalse(c.path.exists(), c.path)
        self.assertFalse(any((self.user / path[0]).exists() for path in HARNESS_PATHS.values()))

    def test_legacy_agy_bridge_upgrade_is_exact_and_restores_unowned_predecessor(self):
        from tools.fleet_agy import _legacy_hooks, configuration
        from tools.harness import installed_targets, recorded_integration_plan, remove_integration

        config = self.user / HARNESS_PATHS['agy'][0]
        hooks = self.user / AGY_HOOKS
        config.parent.mkdir(parents=True)
        old = configuration(self.home)['mcp_config.json']['mcpServers']['maven']
        document = {'mcpServers': {'maven': {**old, 'args': [*old['args'], '--owner-edit']},
                                   'other': {'command': '/owner/tool'}}, 'owner': 'keep'}
        config.write_text(json.dumps(document))
        settings = {**_legacy_hooks(self.home), 'owner-custom': {'Stop': [{'command': '/owner/hook'}]}}
        hooks.write_text(json.dumps(settings))
        config.chmod(0o640)
        hooks.chmod(0o640)
        before = config.read_bytes(), hooks.read_bytes()
        changes = self.apply(['agy'])
        self.assertEqual({c.path for c in changes if c.receipt.get('conflict')}, {config, hooks})
        self.assertEqual((config.read_bytes(), hooks.read_bytes()), before)

        document['mcpServers']['maven'] = old
        config.write_text(json.dumps(document))
        self.apply(['agy'])
        new = json.loads(config.read_text())['mcpServers']['maven']
        self.assertEqual(new['args'], ['-I', '-m', 'tools.fleet_agy_leader', 'mcp'])
        self.assertEqual(new['tools'], old['tools'])
        self.assertEqual(new['env'], {'MAVEN_HOME': str(self.home)})
        updated_hooks = json.loads(hooks.read_text())
        self.assertIn(AGY_HOOK_KEY, updated_hooks)
        self.assertEqual({key: updated_hooks[key] for key in settings}, settings)
        self.assertEqual(config.stat().st_mode & 0o777, 0o640)
        self.assertEqual(hooks.stat().st_mode & 0o777, 0o640)

        targets = installed_targets(self.home)
        for change in recorded_integration_plan(self.home, targets, ca_bundle=self.user / 'ca.pem'):
            apply_reviewed_integration(self.home, self.source, change)
        for receipt in read_private(self.home / MANIFEST)['integrations']:
            remove_integration(receipt)
        self.assertEqual(json.loads(config.read_text()), document)
        self.assertEqual(json.loads(hooks.read_text()), settings)

    def test_agy_recorded_hook_refresh_and_uninstall_preserve_drift(self):
        from tools.harness import installed_targets, recorded_integration_plan
        from tools.uninstall.local import plan_machine
        from tools.update import local_report

        stage = self.user / 'stage'
        config = stage / HARNESS_PATHS['agy'][0]
        context = stage / HARNESS_PATHS['agy'][1]
        custom = (self.user / 'custom/server.json', self.user / 'custom/context.md')
        custom_hook = self.user / 'custom/native/hooks.json'
        self.apply(['agy'], paths={'agy': custom}, agy_hooks_path=custom_hook)
        for change in integration_plan(self.home, ['agy'], user_home=stage):
            apply_reviewed_integration(self.home, self.source, change)
        staged_hook = stage / AGY_HOOKS
        target = json.loads(custom_hook.read_text())
        target[AGY_HOOK_KEY]['enabled'] = False
        custom_hook.write_text(json.dumps(target))
        staged_hook.unlink()
        shadow = stage / '.gemini/config/skills/maven-recall/SKILL.md'
        shadow.parent.mkdir(parents=True)
        shadow.write_text('different recall')
        targets = installed_targets(self.home)
        self.assertEqual(targets['unresolved'], [])
        self.assertEqual(targets['adapters'][('agy', config, context)], staged_hook)
        self.assertEqual(targets['adapters'][('agy', *custom)], custom_hook)
        with patch('tools.update._git', return_value={}):
            report = local_report(self.home, self.source)
        self.assertIn(str(staged_hook), report['integration_changes'])
        self.assertIn(str(shadow), report['skills']['stale'])
        self.assertNotIn(str(shadow), report['skills']['retire'])
        self.assertIn(str(stage / '.agents/skills'), next(
            item['recognized_skill_roots'] for item in report['agy_profiles'] if item['config'] == str(config)))
        self.assertEqual([item['target'] for item in report['preserved']
                          if item.get('component') == 'native-hook'], [str(custom_hook)])
        for change in recorded_integration_plan(self.home, targets):
            apply_reviewed_integration(self.home, self.source, change)
        self.assertIn(AGY_HOOK_KEY, json.loads(staged_hook.read_text()))
        self.assertEqual(json.loads(custom_hook.read_text()), target)
        self.assertEqual(shadow.read_text(), 'different recall')
        self.assertFalse((self.user / AGY_HOOKS).exists())
        removal = plan_machine(self.home, offline=True)
        self.assertTrue(any(entry['path'] == str(custom_hook) for entry in removal['retained']))
        self.assertFalse(any(action['target'] == str(custom_hook) for action in removal['actions']))

    def test_guided_agy_review_preserves_private_skill_and_unowned_identical_hook(self):
        from tools.harness import agy_hooks
        from tools.tui.harness import configure_harnesses
        from tools.uninstall.local import plan_machine

        (self.home / 'venv/bin/maven-mcp').touch(mode=0o755)
        config, context, public = (self.user / name for name in HARNESS_PATHS['agy'])
        private = self.user / '.gemini/config/skills/private/SKILL.md'
        private.parent.mkdir(parents=True)
        private.write_text('private skill body')
        hooks = self.user / AGY_HOOKS
        hooks.write_text(json.dumps(agy_hooks(self.home)))
        ui = Mock()
        ui.form.return_value = {'agy': True}
        ui.review.return_value = True
        result = configure_harnesses(ui, self.home)
        self.assertEqual(result['status'], 'written', result)
        self.assertEqual(result['selected'], ['agy'])
        self.assertTrue(config.is_file())
        self.assertTrue(context.is_file())
        self.assertEqual(set(public.rglob('SKILL.md')), {public / leaf for leaf in SKILL_ENTRIES})
        self.assertEqual(private.read_text(), 'private skill body')
        details = ui.review.call_args.kwargs['details']
        self.assertIn(str(private.parents[1]), details)
        self.assertNotIn('private skill body', details)
        removal = plan_machine(self.home, offline=True)
        self.assertFalse(any(action['target'] == str(hooks) for action in removal['actions']))

    def test_fleet_refresh_uses_checkout_bytes_and_preserves_an_owner_edit_on_removal(self):
        from tools.harness import installed_targets, recorded_integration_plan
        from tools.uninstall.local import plan_machine
        from tools.update import local_report

        old = self.user / 'old.js'
        old.write_text('const BIN = __MAVEN_FLEET_BIN__;\n')
        self.apply(['omp'], fleet_template=old)
        target = self.user / FLEET_PATH
        self.assertEqual(target.read_text(), 'const BIN = ' + json.dumps(str(self.fleet)) + ';\n')
        targets = installed_targets(self.home)
        self.assertEqual(targets['unresolved'], [])
        with patch('tools.update._git', return_value={}):
            report = local_report(self.home, self.source)
        self.assertIn(str(target), report['integration_changes'])
        change, = [c for c in recorded_integration_plan(self.home, targets) if c.path == target]
        apply_reviewed_integration(self.home, self.source, change)
        self.assertNotEqual(target.read_bytes(), change.before)
        self.assertEqual(target.read_bytes(), change.after)
        edited = change.after + b'// local customization\n'
        target.write_bytes(edited)
        attempts = self.apply(['omp'])
        self.assertEqual([c.path for c in attempts if c.receipt.get('conflict')], [target])
        removal = plan_machine(self.home, offline=True)
        self.assertTrue(any(r['path'] == str(target) and 'maven-fleet' in r['reason'] for r in removal['retained']))
        self.assertFalse(any(a['target'] == str(target) for a in removal['actions']))
        self.assertEqual(target.read_bytes(), edited)

    def test_new_fleet_extension_never_adopts_existing_code_or_a_review_race(self):
        target = self.user / FLEET_PATH
        target.parent.mkdir(parents=True)
        target.write_text('owner code')
        changes = self.apply(['omp'])
        self.assertEqual([c.path for c in changes if c.receipt.get('conflict')], [target])
        self.assertEqual(target.read_text(), 'owner code')
        target.unlink()
        change, = [c for c in integration_plan(self.home, ['omp']) if c.path == target]
        target.write_text('owner won the race')
        with self.assertRaisesRegex(ValueError, 'changed since review'):
            apply_reviewed_integration(self.home, self.source, change)
        self.assertFalse(any(r['path'] == str(target) for r in read_private(self.home / MANIFEST)['integrations']))
        self.assertEqual(target.read_text(), 'owner won the race')

    def test_fleet_publication_requires_the_selected_installed_wheel_launcher(self):
        change, = [c for c in integration_plan(self.home, ['omp']) if c.path == self.user / FLEET_PATH]
        original = self.fleet.read_bytes()
        self.fleet.write_bytes(b'owner replacement')
        with self.assertRaisesRegex(ValueError, 'installed wheel'):
            apply_reviewed_integration(self.home, self.source, change)
        self.assertFalse(change.path.exists())
        self.assertFalse((self.home / MANIFEST).exists())
        other = self.fleet.with_name('other')
        self.fleet.rename(other)
        other.write_bytes(original)
        self.fleet.symlink_to(other)
        with self.assertRaisesRegex(ValueError, 'Symlink launcher'):
            apply_reviewed_integration(self.home, self.source, change)
        self.assertFalse(change.path.exists())

    def test_nonstandard_omp_profile_never_guesses_an_extension_site(self):
        config = self.user / 'isolated/mcp.json'
        self.apply(['omp'], paths={'omp': (config, config.with_name('AGENTS.md'))})
        self.assertFalse((config.parent / 'extensions').exists())
        self.assertFalse((self.user / '.omp').exists())

    def test_modified_subscription_is_preserved_while_other_exact_entries_retire(self):
        path = self.user / TURN_PATHS['claude']
        path.parent.mkdir()
        original = {'theme': 'owner', 'hooks': {'UserPromptSubmit': [], 'Stop': [
            {'hooks': [{'type': 'command', 'command': 'my-check'}]}]}}
        path.write_text(json.dumps(original))
        self.previous_turn('claude')
        correct = path.read_bytes()
        document = json.loads(correct)
        document['hooks']['Stop'][-1]['hooks'][0]['command'] = 'owner-edit'
        changed = json.dumps(document).encode()
        path.write_bytes(changed)
        attempt = self.apply(['claude'])
        self.assertEqual([c.path for c in attempt if c.receipt.get('conflict')], [path])
        after = json.loads(path.read_text())
        self.assertEqual(after['hooks'], {**original['hooks'], 'Stop': document['hooks']['Stop']})
        self.assertEqual(after['theme'], original['theme'])
        remaining, = [r for r in read_private(self.home / MANIFEST)['integrations'] if r['key'] == 'maven-turn']
        self.assertEqual(set(remaining['value']), {'Stop'})
        after['hooks']['Stop'][-1] = json.loads(correct)['hooks']['Stop'][-1]
        path.write_text(json.dumps(after))
        self.apply(['claude'])
        self.assertEqual(json.loads(path.read_text()), original)

    def test_duplicate_and_unowned_registrations_are_not_adopted(self):
        from tools.uninstall.common import save_private
        extension, unowned = self.previous_turn('omp')
        path, receipt = self.previous_turn('copilot')
        manifest = read_private(self.home / MANIFEST)
        next(item for item in manifest['integrations'] if item['path'] == str(extension))['owned'] = False
        save_private(self.home / MANIFEST, manifest)
        document = json.loads(path.read_text())
        event = 'agentStop'
        document['hooks'][event] += receipt['value'][event]
        document['editor'] = 'owner'
        path.write_text(json.dumps(document))
        changes = self.apply(['omp', 'copilot'])
        self.assertEqual({c.path for c in changes if c.receipt.get('conflict')}, {extension, path})
        self.assertEqual(extension.read_text(), unowned['value'])
        self.assertEqual(json.loads(path.read_text()), {'editor': 'owner', 'version': 1,
                                                       'hooks': {event: document['hooks'][event]}})

    def test_saved_launcher_accepts_only_a_matching_recorded_legacy_destination(self):
        from contextlib import redirect_stderr, redirect_stdout
        import io
        import install
        config, context = self.user / 'separate/mcp.json', self.user / 'separate/AGENTS.md'
        path, receipt = self.previous_turn('omp', profile=(config, context),
                                           target=self.user / 'separate/extensions/maven-turn.js')
        arguments = ['--local-only', '--home', str(self.home), '--harness', 'omp',
                     '--harness-config', f'omp={config}', '--harness-context', f'omp={context}',
                     '--skill-dir', str(self.user / 'separate/skills'), '--harness-adapter']
        with patch.object(install, '_prerequisites'), redirect_stdout(io.StringIO()) as out, \
                redirect_stderr(io.StringIO()) as err:
            self.assertEqual(install.main([*arguments, f'omp={path.with_name("other.js")}']), 1)
            self.assertIn('must match', err.getvalue())
            self.assertNotIn('--approve-harness-review', out.getvalue())
            self.assertEqual(install.main([*arguments, f'omp={path}']), 1)
            self.assertIn(f'{path} | maven-turn | SHA256', out.getvalue())
        self.assertEqual(path.read_text(), receipt['value'])
        self.assertFalse(config.exists())

    def test_headless_existing_install_review_then_cutover_without_recreating_runtime(self):
        import hashlib
        import io
        from contextlib import redirect_stdout
        import install

        # Isolate subprocess/package installation; the real planner, locks,
        # manifest, selective mutations and review digest run end to end.
        runtime = self.home / 'venv'
        (runtime / 'bin').mkdir(parents=True, exist_ok=True)
        (runtime / 'pyvenv.cfg').write_text('home = fixture\n')
        (runtime / 'bin/python').touch()
        launcher = runtime / 'bin/maven-mcp'
        launcher.touch(mode=0o755)
        settings = self.home / '.env'
        settings.write_text('OWNER=unchanged\n')
        settings.chmod(0o600)
        inactive = self.user / 'inactive'
        roots = [inactive / p[2] for p in HARNESS_PATHS.values()]
        record_installation(self.home, self.source, [runtime], [], skill_roots=roots)
        hooks = {}
        for name in TURN_PATHS:
            target, receipt = self.previous_turn(name, base=inactive)
            hooks[target] = receipt['value']
        for change in integration_plan(self.home, ['agy'], user_home=inactive, guidance='old guidance'):
            apply_reviewed_integration(self.home, self.source, change)
        manifest = (self.home / MANIFEST).read_bytes()
        runtime_ino = runtime.stat().st_ino
        options = ['--local-only', '--home', str(self.home), '--refresh-integrations']
        with patch.object(install, '_prerequisites') as prerequisites, \
                patch('venv.EnvBuilder.create', side_effect=AssertionError('healthy environment replaced')), \
                patch.object(install.subprocess, 'run', return_value=Mock(returncode=0, stdout=b'')), \
                patch.object(install, '_install_command') as pip, patch('tools.update.record_package_inputs'), \
                redirect_stdout(io.StringIO()) as output:
            self.assertEqual(install.main(options), 1)
            review = output.getvalue()
            pip.assert_not_called()
            self.assertEqual((self.home / MANIFEST).read_bytes(), manifest)
            for target, value in hooks.items():
                raw = value.encode() if isinstance(value, str) else json.dumps(
                    value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()
                self.assertIn(f'{target} | maven-turn | SHA256 {hashlib.sha256(raw).hexdigest()}', review)
            self.assertIn(str(inactive / FLEET_PATH), review)
            self.assertIn(json.dumps(str(self.fleet)), review)
            self.assertNotIn('previously installed extension', review)
            self.assertNotIn('tools.turn_hook', review)
            token = review.split('--approve-harness-review ')[-1].split()[0]
            self.assertEqual(install.main([*options, '--approve-harness-review', token]), 0)
            prerequisites.assert_called_with(require_aws=False)
            pip.assert_called_once()
        self.assertEqual(runtime.stat().st_ino, runtime_ino)
        self.assertTrue((inactive / FLEET_PATH).is_file())
        self.assertFalse((self.user / FLEET_PATH).exists())
        self.assertEqual(settings.read_text(), 'OWNER=unchanged\n')
        for name, (config, context, skills) in HARNESS_PATHS.items():
            self.assertTrue((inactive / config).exists())
            self.assertTrue((inactive / context).exists())
            self.assertEqual(set((inactive / skills).rglob('SKILL.md')),
                             {inactive / skills / leaf for leaf in SKILL_ENTRIES})
            self.assertFalse((self.user / config).exists())
            if name == 'gemini':
                self.assertNotIn('hooks', json.loads((inactive / config).read_text()))
            elif name == 'agy':
                self.assertIn(AGY_HOOK_KEY, json.loads((inactive / AGY_HOOKS).read_text()))
            else:
                self.assertFalse((inactive / TURN_PATHS[name]).exists())

    def test_native_drift_inventory_is_independent_of_pointer_and_skill_drift(self):
        from tools.harness import skill_plan
        from tools.update import apply_owned_skills, local_report
        custom = self.user / 'inactive custom profile'
        config, pointer = custom / 'mcp.json', custom / 'AGENTS.md'
        extension, skills = custom / 'extensions/maven-turn.js', custom / 'skills'
        plan = skill_plan([skills], self.home)
        apply_owned_skills(self.home, self.source, plan, [p for p, _, _ in plan])
        self.apply(['omp'], paths={'omp': (config, pointer)})
        self.previous_turn('omp', profile=(config, pointer), target=extension)
        self.apply(['claude'], guidance='old guidance')
        drift = {extension: 'owner extension', pointer: 'owner pointer', skills / SKILL_FILES[0]: 'owner skill'}
        for path, value in drift.items():
            path.write_text(value)
        with patch('tools.update._git', return_value={}):
            report = local_report(self.home, self.source)
        self.assertEqual(set(item['target'] for item in report['preserved']), {str(p) for p in drift})
        self.assertIn(str(self.user / HARNESS_PATHS['claude'][1]), report['integration_changes'])
        self.assertEqual({(i['component'], i['status']) for i in report['integration_inventory']
                          if i['harness'] == 'omp'}, {('retired-hook', 'conflict'), ('config', 'current'),
                                                     ('context', 'conflict')})
        self.assertEqual({p: p.read_text() for p in drift}, drift)
        self.assertFalse((self.user / '.omp').exists())

    def test_foreign_hooks_and_disabled_policies_are_never_adopted_or_changed(self):
        codex = self.user / HARNESS_PATHS['codex'][0]
        codex.parent.mkdir()
        codex.write_text('[features]\nhooks = false\n')
        for name in ('claude', 'gemini', 'copilot'):
            path = self.user / TURN_PATHS[name]
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({'claude': {'disableAllHooks': True}, 'gemini': {
                'hooksConfig': {'enabled': False}}, 'copilot': {'version': 1, 'hooks': {}}}[name]))
        other = self.user / '.omp/agent/extensions/copied.js'
        other.parent.mkdir(parents=True)
        other.write_text('run("tools.turn_hook")')
        changes = self.apply(HARNESS_PATHS)
        self.assertFalse(any(c.receipt.get('conflict') for c in changes))
        self.assertEqual(other.read_text(), 'run("tools.turn_hook")')
        self.assertFalse((self.user / TURN_PATHS['omp']).exists())
        self.assertFalse((self.user / TURN_PATHS['codex']).exists())
        self.assertTrue(json.loads((self.user / TURN_PATHS['claude']).read_text())['disableAllHooks'])
        self.assertNotIn('hooks', json.loads((self.user / TURN_PATHS['gemini']).read_text()))

    def test_uninstall_removes_intact_mcp_but_preserves_modified_native_group(self):
        from tools.uninstall import local
        self.apply(['gemini'])
        self.previous_turn('gemini')
        path = self.user / TURN_PATHS['gemini']
        document = json.loads(path.read_text())
        document['hooks']['AfterAgent'][0]['hooks'][0]['command'] = 'owner-custom'
        path.write_text(json.dumps(document))
        plan = local.plan_machine(self.home, offline=True)
        self.assertTrue(any(item['path'] == str(path) and 'maven-turn' in item['reason']
                            for item in plan['retained']))
        local.execute(next(a for a in plan['actions'] if a['kind'] == 'local_barrier'), {}, lambda: None)
        action = next(a for a in plan['actions'] if a['kind'] == 'local_integration' and a['target'] == str(path))
        local.execute(action, {}, lambda: None)
        self.assertEqual(json.loads(path.read_text()), {'hooks': document['hooks']})

    def test_cutover_removes_exact_owned_hooks_and_keeps_owner_entries(self):
        # Several clients host lifecycle, turn, MCP and/or status line in one file.
        for name in TURN_PATHS:
            self.legacy(name)
            self.previous_turn(name)
        changes = self.apply(HARNESS_PATHS, statusline=True)
        self.assertFalse(any(change.receipt.get('conflict') for change in changes))
        self.assertEqual(sum(bool(c.receipt.get('retired')) for c in changes), len(TURN_PATHS) + len(LIFECYCLE_PATHS))
        manifest = read_private(self.home / MANIFEST)
        self.assertFalse(any(r['key'] in ('maven-turn', 'maven-lifecycle') for r in manifest['integrations']))
        for name in ('omp', 'copilot'):
            self.assertFalse((self.user / TURN_PATHS[name]).exists())
        for name, relative in LIFECYCLE_PATHS.items():
            path = self.user / relative
            if name == 'omp':
                self.assertFalse(path.exists())
                continue
            document = json.loads(path.read_text())
            start = 'sessionStart' if name == 'copilot' else 'SessionStart'
            self.assertEqual(document['hooks'][start], [{'command': 'keep'}])
            self.assertNotIn('sessionEnd' if name == 'copilot' else 'SessionEnd', document['hooks'])
            self.assertEqual(document['theme'], 'owner')
            if name == 'claude':
                self.assertIn('statusLine', document)
            if name == 'gemini':
                self.assertIn('maven', document['mcpServers'])
        self.assertNotIn('maven-lifecycle', [r['key'] for r in read_private(self.home / MANIFEST)['integrations']])
        self.assertTrue(all(change.before == change.after for change in self.apply(HARNESS_PATHS, statusline=True)))

    def test_modified_or_shared_hooks_survive_upgrade(self):
        modified = self.legacy('omp', modified=True)
        shared = self.legacy('codex')
        before = [modified.read_bytes(), shared.read_bytes()]
        with patch('tools.uninstall.local._integration_references', return_value=({str(shared)}, False)):
            changes = self.apply(['omp', 'codex'])
        self.assertEqual({c.path for c in changes if c.receipt.get('conflict')}, {modified, shared})
        self.assertEqual(before, [modified.read_bytes(), shared.read_bytes()])

    def test_retirement_rechecks_bytes_after_review(self):
        path = self.legacy('omp')
        plan = integration_plan(self.home, ['omp'], user_home=self.user)
        retirement = next(c for c in plan if c.receipt.get('retired'))
        path.write_text('owner changed this after review')
        with self.assertRaisesRegex(ValueError, 'changed since review'):
            apply_reviewed_integration(self.home, self.source, retirement)
        self.assertEqual(path.read_text(), 'owner changed this after review')

    def test_staging_does_not_retire_live_hook(self):
        path = self.legacy('omp')
        changes = integration_plan(self.home, ['omp'], user_home=self.user / 'inactive')
        self.assertFalse(any(c.path == path for c in changes))
        for change in changes:
            apply_reviewed_integration(self.home, self.source, change)
        # The live hook receipt still belongs to the old live profile, including
        # on a later update which recovered the staged destinations from receipts.
        from tools.harness import installed_targets
        recorded = installed_targets(self.home)
        changes = integration_plan(self.home, ['omp'], paths=recorded['paths'])
        self.assertFalse(any(c.path == path for c in changes))
        self.assertTrue(path.exists())

    def test_no_owner_memory_or_session_lifecycle_entrypoints(self):
        import tomllib
        package = tomllib.loads((self.source / 'pyproject.toml').read_text())
        scripts = set(package['project']['scripts'])
        self.assertFalse(scripts & {'maven-memory', 'maven-session-hook', 'maven-workspace', 'maven-start-work',
                                    'maven-checkpoint', 'maven-stop-work', 'maven-workflow'})
        self.assertTrue({'maven-setup', 'maven-mcp', 'maven-secrets', 'maven-uninstall'} <= scripts)

    def test_owned_guidance_refresh_preserves_profile_trust_and_retires_maintenance_skill(self):
        from tools.harness import retired_skill_plan, retire_skills, skill_plan
        from tools.update import apply_owned_skills
        self.apply(['claude'], ca_bundle=self.user / 'owner-ca.pem', guidance='Previous startup')
        context = self.user / HARNESS_PATHS['claude'][1]
        context.write_text('Owner context\n' + context.read_text())
        config = (self.user / HARNESS_PATHS['claude'][0]).read_bytes()
        self.apply(['claude'])
        self.assertEqual((self.user / HARNESS_PATHS['claude'][0]).read_bytes(), config)
        self.assertTrue(context.read_text().startswith('Owner context\n'))
        self.assertIn('Every turn', context.read_text())
        self.assertNotIn('Previous startup', context.read_text())
        root = self.user / HARNESS_PATHS['claude'][2]
        old = root / 'maven-maintenance/SKILL.md'
        old.parent.mkdir(parents=True)
        old.write_text('obsolete owned skill')
        old.chmod(0o600)
        record_installation(self.home, self.source, [old], [old])
        # A historical receipt from before a volume renumber still identifies this legacy leaf.
        from tools.uninstall.common import save_private
        manifest = read_private(self.home / MANIFEST)
        manifest['owned'][str(old)]['']['dev'] += 1
        save_private(self.home / MANIFEST, manifest)
        retiring = retired_skill_plan(self.home, [root])
        writes = skill_plan([root], self.home)
        apply_owned_skills(self.home, self.source, writes[:-1], [path for path, _, _ in writes[:-1]])
        with self.assertRaises(ValueError):
            retire_skills(self.home, retiring)
        self.assertTrue(old.exists())
        target = writes[-1][0]
        apply_owned_skills(self.home, self.source, writes[-1:], [target])
        with patch('tools.uninstall.local._shared_skills', return_value=({str(target)}, False)):
            with self.assertRaises(ValueError):
                retire_skills(self.home, retiring)
        self.assertTrue(old.exists())
        retire_skills(self.home, retiring)
        self.assertFalse(old.exists())
        receipt = read_private(self.home / MANIFEST)
        self.assertNotIn(str(old), receipt['owned'])
        self.assertNotIn(str(old), receipt['skill_references'])

    def test_recorded_refresh_includes_every_custom_profile_without_touching_defaults(self):
        from tools.harness import installed_targets, recorded_integration_plan
        custom = self.user / 'inactive profile'
        for profile in ('first', 'second'):
            config, context = custom / profile / 'config.toml', custom / profile / 'guidance.md'
            self.apply(['codex'], paths={'codex': (config, context)}, guidance='old guidance')
            self.previous_turn('codex', profile=(config, context), target=config.parent / 'hooks.json')
        targets = installed_targets(self.home)
        self.assertEqual(targets['unresolved'], [])
        changes = recorded_integration_plan(self.home, targets, guidance='new guidance')
        self.assertEqual({c.path for c in changes if c.receipt.get('retired')},
                         {custom / p / 'hooks.json' for p in ('first', 'second')})
        for change in changes:
            apply_reviewed_integration(self.home, self.source, change)
        for profile in ('first', 'second'):
            self.assertIn('new guidance', (custom / profile / 'guidance.md').read_text())
            self.assertFalse((custom / profile / 'hooks.json').exists())
        self.assertFalse((self.user / '.codex').exists())

    def test_tui_does_not_refresh_skills_of_unselected_multiple_profiles_or_inherit_aws_only_trust(self):
        from tools.tui.harness import configure_harnesses
        launcher = self.home / 'venv/bin/maven-mcp'
        launcher.touch(mode=0o755)
        skills = self.user / 'custom-skills'
        record_installation(self.home, self.source, [], [], skill_roots=[skills])
        for name in ('first', 'second'):
            profile = self.user / name
            self.apply(['omp'], paths={'omp': (profile / 'mcp.json', profile / 'AGENTS.md')})
        ui = Mock()
        ui.form.return_value = {name: name == 'claude' for name in HARNESS_PATHS}
        ui.review.return_value = True
        with patch.dict(os.environ, {'AWS_CA_BUNDLE': '/fixture/aws-only.pem'}, clear=True):
            result = configure_harnesses(ui, self.home)
        self.assertEqual(result['status'], 'written', result)
        self.assertFalse(skills.exists())
        self.assertTrue((self.user / HARNESS_PATHS['claude'][2] / 'maven-core/SKILL.md').is_file())
        config = json.loads((self.user / HARNESS_PATHS['claude'][0]).read_text())
        self.assertNotIn('AWS_CA_BUNDLE', config['mcpServers']['maven']['env'])

    def test_custom_profile_requires_explicit_configuration(self):
        for harness, variable in (('omp', 'OMP_PROFILE'), ('claude', 'CLAUDE_CONFIG_DIR'),
                                  ('codex', 'CODEX_HOME'), ('copilot', 'COPILOT_HOME'), ('gemini', 'GEMINI_CLI_HOME')):
            with self.subTest(harness=harness), patch.dict(os.environ, {variable: 'custom'}), self.assertRaises(ValueError):
                validate_default_profiles([harness])

    def test_conflicting_harness_does_not_suppress_other_selected_harness(self):
        path = self.user / HARNESS_PATHS['claude'][0]
        original = json.dumps({'mcpServers': {'maven': {'command': 'owner-command'}}})
        path.write_text(original)
        path.chmod(0o600)
        changes = integration_plan(self.home, ['claude', 'omp'], user_home=self.user)
        self.assertTrue(any(change.receipt.get('conflict') for change in changes))
        for change in changes:
            apply_integration(change)
        self.assertEqual(path.read_text(), original)
        self.assertTrue((self.user / HARNESS_PATHS['omp'][0]).exists())

    def test_recorded_custom_destinations_are_exact_and_legacy_unknowns_never_default(self):
        from tools.harness import installed_targets
        from tools.uninstall.common import save_private
        config, context = self.user / 'custom/mcp.json', self.user / 'custom/policy.txt'
        changes = integration_plan(self.home, ['claude'], paths={'claude': (config, context)})
        for change in changes:
            record_installation(self.home, self.source, [], [], integrations=[change.receipt])
            apply_integration(change)
        recorded = installed_targets(self.home)
        self.assertEqual(recorded['paths'], {'claude': (config, context)})
        self.assertEqual(recorded['unresolved'], [])
        manifest = read_private(self.home / MANIFEST)
        for item in manifest['integrations']:
            item.pop('harness', None)
            item.pop('target', None)
        save_private(self.home / MANIFEST, manifest)
        recorded = installed_targets(self.home)
        self.assertEqual(recorded['paths'], {})
        self.assertEqual(set(recorded['unresolved']), {str(config), str(context)})
        self.assertFalse((self.user / '.claude.json').exists())

    def test_owned_legacy_status_command_migrates_without_adopting_owner_changes(self):
        from tools.harness import _statusline_change
        target = self.user / '.claude/settings.json'
        target.parent.mkdir()
        old = {'type': 'command', 'command': str(self.home / 'venv/bin/maven-statusline')}
        target.write_text(json.dumps({'statusLine': old, 'theme': 'owner'}))
        target.chmod(0o600)
        record_installation(self.home, self.source, [], [], integrations=[{
            'path': str(target), 'format': 'json-setting', 'key': 'statusLine',
            'value': old, 'created': False}])
        with patch('tools.uninstall.local._integration_references', return_value=(set(), False)):
            change = _statusline_change(self.home, target)
        self.assertIn('MAVEN_HOME=', change.receipt['value']['command'])
        apply_integration(change)
        self.assertEqual(json.loads(target.read_text())['theme'], 'owner')
        target.write_text(json.dumps({'statusLine': {'command': 'owner-command'}}))
        self.assertTrue(_statusline_change(self.home, target).receipt.get('conflict'))

    def test_tui_upgrades_legacy_layouts_and_second_review_is_noop(self):
        from maven_resources import resource_path
        from tools.tui.harness import configure_harnesses
        launcher = self.home / 'venv/bin/maven-mcp'
        launcher.parent.mkdir(parents=True, exist_ok=True)
        launcher.write_text('#!/fixture/python\n')
        launcher.chmod(0o755)
        roots = {self.user / value[2] for value in HARNESS_PATHS.values()} | {self.user / 'custom skills'}
        previous = []
        for root in roots:
            for name in ('maven', 'maven-reconcile', 'maven-update', 'maven-secrets', 'maven-maintenance'):
                target = root / name / 'SKILL.md'
                target.parent.mkdir(parents=True)
                target.write_text('installer-owned ' + name)
                target.chmod(0o600)
                previous.append(target)
            references = root / 'maven/references'
            references.mkdir()
            for name in ('project', 'reconcile', 'secrets', 'update', 'addressing', 'team'):
                target = references / f'{name}.md'
                target.write_text('previous procedure')
                target.chmod(0o600)
                previous.append(target)
            (root / 'maven-update/owner-note').write_text('not installer-owned')
        record_installation(self.home, self.source, previous, previous)
        ui = Mock()
        ui.form.return_value = dict.fromkeys(HARNESS_PATHS, True)
        ui.review.return_value = True
        with patch.dict(os.environ, {}, clear=True):
            result = configure_harnesses(ui, self.home)
            self.assertEqual(result['status'], 'written', result)
            for root in roots:
                self.assertEqual(set(root.rglob('SKILL.md')), {root / leaf for leaf in SKILL_ENTRIES})
                self.assertFalse((root / 'maven').exists())
                for leaf in SKILL_FILES:
                    self.assertEqual((root / leaf).read_bytes(), resource_path('templates/skills/' + leaf).read_bytes())
                self.assertEqual((root / 'maven-update/owner-note').read_text(), 'not installer-owned')
            receipt = read_private(self.home / MANIFEST)
            self.assertTrue(set(map(str, previous)).isdisjoint(receipt['owned']))
            self.assertTrue(set(map(str, previous)).isdisjoint(receipt['skill_references']))
            self.assertEqual(configure_harnesses(ui, self.home)['status'], 'unchanged')
            ui.review.assert_called_once()

    def test_edited_legacy_reference_blocks_only_its_root_and_is_rechecked_before_cutover(self):
        from tools.harness import skill_cutover_plan
        from tools.update import install_skill_bundle
        root, other = self.user / 'skills', self.user / 'other'
        router, ref = root / 'maven/SKILL.md', root / 'maven/references/project.md'
        ref.parent.mkdir(parents=True)
        router.write_text('previous skill')
        ref.write_text('previous procedure')
        record_installation(self.home, self.source, [router, ref], [router, ref])
        writes, retired, ready = skill_cutover_plan(self.home, [root], conflicts=[])
        self.assertEqual({path for path, _ in retired}, {router, ref})
        ref.write_text('owner edit')
        with self.assertRaisesRegex(ValueError, 'preserved'):
            install_skill_bundle(self.home, self.source, ready, writes, retired)
        conflicts = []
        writes, retired, ready = skill_cutover_plan(self.home, [root, other], conflicts=conflicts)
        self.assertEqual([item['target'] for item in conflicts], [str(ref)])
        self.assertEqual(ready, [other])
        self.assertEqual({path for path, _, _ in writes}, {other / leaf for leaf in SKILL_FILES})
        self.assertEqual(retired, [])
        self.assertFalse((root / 'maven-core').exists())
        self.assertEqual(router.read_text(), 'previous skill')
        self.assertEqual(ref.read_text(), 'owner edit')

    def test_nonempty_new_skill_folder_is_not_adopted(self):
        from tools.harness import skill_plan
        root = self.user / 'custom skills'
        notes = root / 'maven-review/notes'
        notes.parent.mkdir(parents=True)
        notes.write_text('owner notes')
        conflicts = []
        self.assertEqual(skill_plan([root], self.home, conflicts=conflicts), [])
        self.assertEqual([c['target'] for c in conflicts], [str(notes.parent / 'SKILL.md')])
        self.assertEqual(notes.read_text(), 'owner notes')

    def test_skill_conflict_names_the_file_and_preserves_its_bytes(self):
        from tools.harness import skill_plan
        root = self.user / 'custom skills'
        target = root / 'maven-core/SKILL.md'
        target.parent.mkdir(parents=True)
        target.write_text('owner skill')
        target.chmod(0o600)
        with self.assertRaises(ValueError):
            skill_plan([root], self.home)
        conflicts = []
        plan = skill_plan([root], self.home, conflicts=conflicts)
        self.assertEqual([item['target'] for item in conflicts], [str(target)])
        self.assertEqual(plan, [])
        self.assertEqual(target.read_text(), 'owner skill')

    def test_tui_reviews_and_reconciles_pending_skill_receipt_even_when_bytes_match(self):
        import base64
        from tools.tui.harness import configure_harnesses
        from tools.uninstall.common import save_private
        launcher = self.home / 'venv/bin/maven-mcp'
        launcher.parent.mkdir(parents=True, exist_ok=True)
        launcher.write_text('#!/fixture/python\n')
        launcher.chmod(0o755)
        ui = Mock()
        ui.form.return_value = {name: name == 'omp' for name in HARNESS_PATHS}
        ui.review.return_value = True
        with patch.dict(os.environ, {}, clear=True):
            configure_harnesses(ui, self.home)
        target = self.user / HARNESS_PATHS['omp'][2] / 'maven-core/SKILL.md'
        pending = self.home / 'runtime/skill-installations/original.json'
        save_private(pending, {'schema': 1, 'home': str(self.home), 'source': str(self.source),
                              'target': str(target), 'body': base64.b64encode(target.read_bytes()).decode(),
                              'expected': None, 'completed': False, 'skill_reference': True})
        with patch.dict(os.environ, {}, clear=True):
            result = configure_harnesses(ui, self.home)
        self.assertEqual(ui.review.call_count, 2)
        self.assertIn('Resume exact journaled local file installation', ui.review.call_args.args[1])
        self.assertTrue(read_private(pending)['completed'])
        self.assertIn({'target': str(target), 'status': 'reconciled'}, result['targets'])



class LegacyWorkerUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.base / 'install'
        self.home.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, HOME=str(self.base), MAVEN_HOME=str(self.home)))
        launcher = self.home / 'venv/bin/maven-team'
        launcher.parent.mkdir(parents=True)
        launcher.touch(mode=0o755)
        self.project = str(uuid4())

    def _worker(self, state):
        from tools.address_local import worker_number, worker_state
        assignment, session = str(uuid4()), str(uuid4())
        number = worker_number(self.home, 'machine', self.project, assignment, session=session, occupied=[])
        worker_state(self.home, 'machine', self.project, assignment, session, state)
        return dict(machine='machine', project_id=self.project, assignment_id=assignment,
                    session_id=session, number=number, state=state)

    def test_software_only_upgrade_names_every_managed_case_before_mutating_runtime(self):
        from contextlib import redirect_stderr, redirect_stdout
        import install
        import io
        from tools.address_local import worker_number

        active = self._worker('active')
        held = self._worker('incomplete')
        closed = self._worker('closed')
        interactive = str(uuid4())
        worker_number(self.home, 'machine', self.project, interactive, occupied=[])
        registry = self.home / 'runtime/addressing.sqlite3'
        original = registry.read_bytes()
        with patch.object(install, '_prerequisites'), patch.object(install, '_team_cli_notice', return_value=''), \
                patch.object(install, '_install_command') as pip, redirect_stdout(io.StringIO()), \
                redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(install.main(['--local-only', '--home', str(self.home)]), 1)
        for worker in (active, held):
            self.assertIn(f".maven/team/{worker['assignment_id']}/{worker['session_id']}", errors.getvalue())
        self.assertNotIn(interactive, errors.getvalue())
        self.assertNotIn(closed['session_id'], errors.getvalue())
        self.assertIn('--legacy-case', errors.getvalue())
        self.assertEqual(original, registry.read_bytes())
        self.assertFalse((self.home / 'runtime/runtime-installations').exists())
        pip.assert_not_called()

    def test_retained_case_requires_clear_joint_native_leases_and_original_identity(self):
        from tools.fleet_cutover import legacy_case_review
        from tools.uninstall.common import save_private

        worker = self._worker('resumable')
        session = worker['session_id']
        directory = self.base / '.maven/team' / worker['assignment_id'] / session
        directory.parent.mkdir(parents=True, mode=0o700)
        directory.mkdir(mode=0o700)
        sessions = directory / 'sessions'
        sessions.mkdir(mode=0o700)
        root = sessions / f'root_{session}.jsonl'
        child = root.with_suffix('') / 'child.jsonl'
        child.parent.mkdir(mode=0o700)
        child_id = str(uuid4())
        save_private(root, dict(type='session', id=session, version=3, cwd=str(self.base)))
        save_private(child, dict(type='session', id=child_id, version=3, forkTrigger='task', parentSession=str(root)))
        manifest = dict(worker, schema=1, home=str(self.home), cwd=str(self.base), worker_omp='/verified/omp',
                        omp_environment={}, session_file=str(root), session_dir=str(sessions))
        save_private(directory / 'manifest.json', manifest)
        original = (directory / 'manifest.json').read_bytes()
        with patch('tools.team_launch.shutil.which', return_value=manifest['worker_omp']), \
                patch('tools.team_launch.observe_terminal', return_value='finished') as terminal, \
                patch('tools.team_launch.subprocess.run') as native:
            for held, unknown in (([child_id], []), ([], [session])):
                native.return_value = Mock(returncode=0, stdout=json.dumps(dict(held=held, unknown=unknown)))
                with self.assertRaisesRegex(ValueError, 'not verified'), legacy_case_review(self.home, [directory]):
                    self.fail('A held or unknown lease must stop replacement')
            native.return_value = Mock(returncode=0, stdout='{"held":[],"unknown":[]}')
            with legacy_case_review(self.home, [directory]) as review:
                self.assertIn(str(directory), review[0])
                self.assertEqual(set(native.call_args.args[0][-2:]), {session, child_id})
            terminal.return_value = 'live'
            with self.assertRaisesRegex(ValueError, 'not verified'), legacy_case_review(self.home, [directory]):
                self.fail('A live terminal must stop replacement')
            terminal.return_value = 'finished'
            self.assertEqual((directory / 'manifest.json').read_bytes(), original)
            save_private(directory / 'manifest.json', {**manifest, 'project_id': str(uuid4())})
            with self.assertRaisesRegex(ValueError, 'not verified'), legacy_case_review(self.home, [directory]):
                self.fail('A different project must never satisfy a retained worker registration')


if __name__ == '__main__':
    unittest.main()

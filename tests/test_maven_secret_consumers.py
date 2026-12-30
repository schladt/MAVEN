"""Local 1Password consumers on disposable profiles, never a real provider or login."""
from contextlib import chdir, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from tests.maven_nexus import activate_nexus
from tools.maven import nexus_scope, portfolio, secret_cli as cli, secret_consumers as consumers, secrets, skill_secrets
from tools.maven.runtime import Runtime
from tools.maven.store import Store


class Ring(dict):
    def put(self, key, value):
        self[key] = value


class LocalConsumers(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.ws, self.root = base / 'workspace', base / 'profile'
        self.ws.mkdir(mode=0o700)
        self.root.mkdir(mode=0o700)
        self.enterContext(chdir(self.ws))
        self.enterContext(patch.dict(os.environ, MAVEN_PROJECT_ID='', OP_SESSION_test='forbidden'))
        rt = Runtime(self.root)
        self.project, self.old = str(uuid4()), str(uuid4())
        rt.dispatch('project.save', dict(project_id=self.project, id=self.project, request_id='project', data={'title': 'Checks'}))
        self.store = Store(self.root)
        self.addCleanup(self.store.close)
        binding = portfolio._binding(self.store, self.project, dict(device_id=rt.device, path=str(self.ws)))
        self.store.put(self.project, 'workspace', 'here', dict(binding, detached=False), expected=None, request_id='binding')
        self.request = self.enterContext(patch.object(consumers.service, 'request', return_value=rt.status()))
        self.ring = Ring()
        self.enterContext(patch.object(cli, '_keyring', side_effect=lambda device: {rt.device:self.ring}[device]))
        self.enterContext(patch.object(cli.getpass, 'getpass', return_value='ops_synthetic_bootstrap'))
        secrets.register_os_backend(self.root, self.ring)
        self.addCleanup(secrets.unregister_os_backend, self.root)
        self.verify_real = cli._verify_vault
        self.verify = self.enterContext(patch.object(cli, '_verify_vault'))
        self.driver = self.enterContext(patch.object(secrets, '_default_1password_driver', return_value={'value_bytes':b'synthetic-value'}))
        self.vault = 'a' * 26
        self.slot = '1password:service_account_token:' + self.vault
        self.provision = ['access', 'provision', '--vault-id', self.vault]
        self.command(*self.provision)
        self.verify.reset_mock()
        self.request.reset_mock()
        self.script = base / 'check.py'
        self.script.write_text('import json,os,sys\nvals=json.load(sys.stdin)\nprint(vals)\nprint(vals,file=sys.stderr)\n'
                               'sys.exit(0 if vals=={"key":"synthetic-value"} and not any(k.startswith("OP_") for k in os.environ) else 1)')
        self.script.chmod(0o600)
        self.ref = f'op://{self.vault}/{"b"*26}/password'
        self.setup = ['setup', 'read', '--program', str(self.script), '--vault-id', self.vault,
                      '--input', f'key={self.ref}']

    def command(self, *args, code=0):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors), patch('sys.stdin', io.StringIO()):
            scope = [] if args[0] in ('access', 'link', 'unlink') else ['--project', self.project]
            actual = cli.main(['--root', str(self.root), *scope, *args])
        self.assertEqual(errors.getvalue(), '')
        self.assertEqual(actual, code, output.getvalue())
        return json.loads(output.getvalue())

    def install(self, *, code=0):
        return self.command(*self.setup, code=code)

    def test_policy_changes_cover_existing_programs_and_new_setup(self):
        self.install()
        self.driver.reset_mock()
        self.command('access', 'disabled')
        self.assertEqual(self.command('use', 'read', code=2)['failure'], 'approval')
        self.assertEqual(self.command(*self.setup[:1], 'other', *self.setup[2:], code=2)['failure'], 'access')
        self.driver.assert_not_called()
        self.command('access', 'service')
        self.assertEqual(self.command('use', 'read'), {'success': True})
        self.command(*self.provision[:3], 'c'*26)
        self.driver.reset_mock()
        self.assertEqual(self.command('use', 'read'), {'success': True})
        self.assertEqual(self.driver.call_args.args[0]['reference'], self.ref)

    def test_uses_the_installed_service_directory_without_a_project_selector(self):
        output = io.StringIO()
        with patch.dict(os.environ, {'MAVEN_ROOT': ''}), patch.object(
                consumers.daemon, '_inspect_unit', return_value=dict(exists=True, managed=True, root=str(self.root))
        ), redirect_stdout(output):
            self.assertEqual(cli.main(['access', 'show']), 0)
        self.assertEqual(json.loads(output.getvalue()), {'mode': 'service', 'vault_id': self.vault})

    def test_local_registration_roundtrip_and_no_agent_secret_output(self):
        self.assertEqual(self.install(), {'status': 'configured', 'consumers': ['read']})
        self.assertEqual(self.ring[self.slot], b'ops_synthetic_bootstrap')
        self.assertEqual(self.command('list'), {'consumers': ['read']})
        self.assertEqual(self.command('use', 'read'), {'success': True})
        self.assertEqual(self.driver.call_args.args[0]['service_account_token'], 'ops_synthetic_bootstrap')
        exported = json.dumps(self.store.export_records())
        ipc = str(self.request.call_args_list)
        self.assertNotIn(self.ref, ipc)
        for forbidden in ('ops_synthetic_bootstrap', 'synthetic-value', str(self.script)):
            self.assertNotIn(forbidden, exported)
            self.assertNotIn(forbidden, ipc)
        self.assertRaisesRegex(consumers.ConsumerError, '^approval$', consumers.run, self.root, self.project, 'other')

    def test_nexus_uses_target_grant_and_rechecks_its_own_binding_after_provider_io(self):
        workspace = self.ws.parent / 'control'
        nexus, binding = activate_nexus(self.root, workspace)
        self.install()
        with chdir(workspace), patch.dict(os.environ, MAVEN_PROJECT_ID=nexus):
            self.assertEqual(consumers.run(self.root, nexus), {'consumers': []})
            self.assertEqual(consumers.run(self.root, nexus, target=self.project), {'consumers': ['read']})
            self.assertEqual(consumers.run(self.root, nexus, 'read', target=self.project), {'success': True})

            def detach(_):
                self.store.put(nexus, 'workspace', binding['id'], dict(binding['data'], detached=True),
                               expected=binding['revision'], request_id='detach')
                return {'value_bytes': b'synthetic-value'}

            self.driver.side_effect = detach
            with patch.object(subprocess, 'run') as child, self.assertRaises(ValueError):
                consumers.run(self.root, nexus, 'read', target=self.project)
            child.assert_not_called()

    def register_program(self, **changes):
        args = dict(kind='program', program='read', name='second', vault_id=self.vault,
                    inputs={'key': f'op://{self.vault}/{"c"*26}/password'})
        return cli.register(self.store, self.project, 'instance', **{**args, **changes})

    def test_agent_registration_uses_existing_program_pin_without_execution_or_policy_change(self):
        self.install()
        self.driver.reset_mock()
        before = secrets._get_local_config(self.store)
        with patch.object(subprocess, 'run') as child, patch.object(cli.getpass, 'getpass') as prompt:
            for wrong in (dict(program=str(self.script)), dict(program='missing'), dict(vault_id='c'*26),
                          dict(inputs={'other':self.ref}), dict(inputs={'key':'raw-value'})):
                with self.assertRaises(consumers.ConsumerError):
                    self.register_program(**wrong)
            self.driver.assert_not_called()
            self.assertEqual(self.register_program(), {'status':'configured'})
            child.assert_not_called()
            prompt.assert_not_called()
        self.assertEqual(secrets._get_local_config(self.store), before)
        self.assertEqual(self.command('use', 'second'), {'success': True})
        self.assertEqual(self.driver.call_args.args[0]['item'], 'c'*26)
        self.assertNotIn('synthetic-value', json.dumps(self.store.export_records()))

    def test_cli_and_mcp_program_use_nondefault_vault_without_changing_pin_or_slot(self):
        other = 'd'*26
        ref = f'op://{other}/{"e"*26}/password'
        self.ring['1password:service_account_token:' + other] = b'ops_unrelated'
        self.command('setup', 'read', '--program', str(self.script), '--vault-id', other, '--input', 'key=' + ref)
        with patch.object(subprocess, 'run') as child:
            self.assertEqual(self.register_program(vault_id=other, inputs={'key': ref}), {'status': 'configured'})
            with self.assertRaisesRegex(consumers.ConsumerError, 'program'):
                self.register_program(name='third', inputs={'key': self.ref})
            child.assert_not_called()
        self.assertEqual(self.command('use', 'second'), {'success': True})
        self.assertEqual(self.driver.call_count, 3)
        for call in self.driver.call_args_list:
            self.assertEqual(call.args[0]['reference'], ref)
            self.assertEqual(call.args[0]['service_account_token'], 'ops_synthetic_bootstrap')
        self.driver.reset_mock()
        self.driver.side_effect = ValueError('private diagnostic')
        with patch.object(subprocess, 'run') as child:
            failure = self.command('use', 'second', code=2)
            self.assertEqual(failure['failure'], 'provider')
            self.assertNotIn('private diagnostic', str(failure))
            child.assert_not_called()
        self.assertEqual(self.driver.call_count, 1)
        self.assertEqual(self.driver.call_args.args[0]['reference'], ref)
        self.assertEqual(self.command('access', 'show')['vault_id'], self.vault)

    def test_account_change_during_resolution_blocks_program_launch(self):
        self.install()
        def switch_account(_):
            self.command(*self.provision[:3], 'd'*26)
            return {'value_bytes': b'synthetic-value'}
        self.driver.side_effect = switch_account
        with patch.object(subprocess, 'run') as child:
            self.assertEqual(self.command('use', 'read', code=2)['failure'], 'reauthorization')
            child.assert_not_called()

    def test_agent_registration_rejects_drift_and_lost_pin(self):
        self.install()
        original = self.script.read_bytes()
        self.script.write_text('raise SystemExit(0)')
        self.driver.reset_mock()
        with self.assertRaisesRegex(consumers.ConsumerError, 'program_changed'):
            self.register_program()
        self.driver.assert_not_called()
        self.script.write_bytes(original)

        def remove(_):
            cli._remove(self.store, self.project, 'read')
            return {'value_bytes':b'synthetic-value'}

        self.driver.side_effect = remove
        with self.assertRaises(consumers.ConsumerError):
            self.register_program()
        self.assertIsNone(consumers._grant(self.store, self.project, 'second'))

    def test_one_local_link_for_enrolled_workspace_and_selected_nexus_only(self):
        self.enterContext(patch.object(skill_secrets, '_installed', return_value=(self.script, {'key':'read'})))
        result = cli.register(self.store, self.project, 'instance', 'skill', {'key': self.ref},
                              skill='sample', profile='mail')
        self.assertEqual(result, {'status': 'linked'})
        self.driver.assert_not_called()
        skill_secrets.check_binding(self.store, 'sample', 'mail', service=False)
        with self.assertRaisesRegex(skill_secrets.SkillError, 'workspace'):
            skill_secrets.check_binding(self.store, 'sample', 'mail')
        nexus_scope.configure(self.store, self.project)
        skill_secrets.check_binding(self.store, 'sample', 'mail')
        self.assertEqual(self.command('list'), {'consumers': []})
        self.assertRaises(consumers.ConsumerError, consumers.run, self.root, self.project, 'mail')
        self.command('access', 'disabled')
        for service in (True, False):
            with self.assertRaisesRegex(skill_secrets.SkillError, 'disabled'):
                skill_secrets.check_binding(self.store, 'sample', 'mail', service=service)
        self.command('access', 'service')
        self.command('unlink', 'sample', 'mail')
        with self.assertRaisesRegex(skill_secrets.SkillError, 'MSS link missing'):
            skill_secrets.check_binding(self.store, 'sample', 'mail')
        self.driver.assert_not_called()

    def test_link_check_survives_a_busy_database_and_reports_the_real_cause(self):
        self.enterContext(patch.object(skill_secrets, '_installed', return_value=(self.script, {'key': 'read'})))
        skill_secrets.link(self.store, 'sample', 'mail', ['key=' + self.ref], project=self.project)
        nexus_scope.configure(self.store, self.project)

        def problem():
            with self.assertRaises(skill_secrets.SkillError) as failed:
                skill_secrets.check_binding(self.store, 'sample', 'mail')
            return str(failed.exception)

        # A running sync holds the write lock. Reading the settings must not need it.
        self.store.db.execute('PRAGMA busy_timeout=50')
        writer = sqlite3.connect(self.root / 'maven.sqlite3', isolation_level=None)
        self.addCleanup(writer.close)
        writer.execute('BEGIN IMMEDIATE')
        skill_secrets.check_binding(self.store, 'sample', 'mail')
        writer.execute('ROLLBACK')

        with patch.object(secrets, '_get_local_config', side_effect=sqlite3.OperationalError('private detail')):
            self.assertEqual(problem(), 'Local 1Password check did not finish. Try again in a moment.')
        skill_secrets.check_binding(self.store, 'sample', 'mail')

        self.command('access', 'disabled')
        self.assertIn('1Password access is disabled', problem())
        self.command('access', 'service')
        grant = consumers._grant(self.store, 'desktop', 'sample:mail')
        for change, message in ((dict(item='c' * 26), 'does not match'), (dict(reference='op://Private/Mail/password'), 'exact vault and item')):
            grant['inputs']['key'].update(change)
            self.store.db.execute('UPDATE maven_secret_consumers SET grant_json=?', (json.dumps(grant),))
            text = problem()
            self.assertTrue(text.startswith('MSS link ') and message in text, text)
            self.assertNotIn('Private', text)

    def test_mixed_vault_link_read_rotation_denial_and_disable_use_one_account(self):
        home = self.ws.parent
        folder = home / '.maven/skills/sample'
        folder.mkdir(parents=True)
        module = folder / 'adapter.py'
        module.touch()
        self.enterContext(patch.dict(os.environ, HOME=str(home), MAVEN_ROOT=str(self.root)))
        self.enterContext(patch.object(skill_secrets, '_installed', return_value=(module, {'client':'read', 'key':'rotate'})))
        target, item = 'c'*26, 'b'*26
        key_ref = f'op://{target}/{item}/password'
        self.ring['1password:service_account_token:' + target] = b'ops_unrelated'
        args = ['link', 'sample', 'work', '--input', 'client=' + self.ref, '--input', 'key=' + key_ref]
        self.assertEqual(self.command(*args)['status'], 'linked')
        self.driver.assert_not_called()
        binding = skill_secrets.open_skill('sample', 'work', module)
        self.assertEqual(binding.read('client'), 'synthetic-value')
        self.assertEqual(self.driver.call_args.args[0]['reference'], self.ref)
        self.assertEqual(binding.read('key'), 'synthetic-value')
        self.assertEqual(self.driver.call_args.args[0]['reference'], key_ref)
        self.assertEqual(self.driver.call_args.args[0]['service_account_token'], 'ops_synthetic_bootstrap')
        doc = dict(id=item, vault=dict(id=target), category='PASSWORD',
                   fields=[dict(id='password', type='CONCEALED', value='synthetic-value')])
        with patch('shutil.which', return_value='/fixture/op'), patch.object(subprocess, 'run') as op:
            op.return_value = subprocess.CompletedProcess([], 0, json.dumps(doc).encode())
            self.driver.return_value = {'value_bytes': b'updated'}
            binding.replace('key', 'synthetic-value', 'updated')
            self.assertEqual(self.driver.call_args.args[0]['reference'], key_ref)
            self.assertEqual(op.call_count, 2)
            for call, verb in zip(op.call_args_list, ('get', 'edit')):
                self.assertEqual(call.args[0][1:6], ['item', verb, item, '--vault', target])
                self.assertEqual(call.kwargs['env']['OP_SERVICE_ACCOUNT_TOKEN'], 'ops_synthetic_bootstrap')
                self.assertNotIn('updated', str(call.args))
            self.assertEqual(json.loads(op.call_args.kwargs['input'])['fields'][0]['value'], 'updated')
            op.reset_mock()
            op.side_effect = subprocess.CalledProcessError(1, ['private diagnostic'])
            with self.assertRaises(skill_secrets.SkillError) as denied:
                binding.replace('key', 'updated', 'new')
            self.assertNotIn('private diagnostic', str(denied.exception))
            self.assertEqual(op.call_count, 1)
            self.command('access', 'disabled')
            self.driver.reset_mock()
            with self.assertRaisesRegex(skill_secrets.SkillError, 'disabled'):
                binding.read('key')
            with self.assertRaisesRegex(skill_secrets.SkillError, 'disabled'):
                binding.replace('key', 'updated', 'new')
            self.assertEqual(op.call_count, 1)
            self.driver.assert_not_called()

    def test_writable_items_cannot_be_shared_or_used_by_programs_in_either_order(self):
        self.enterContext(patch.object(skill_secrets, '_installed', return_value=(self.script, {'key': 'rotate'})))
        def link(profile):
            return skill_secrets.link(self.store, 'sample', profile, ['key=' + self.ref])
        link('first')
        failure = self.command('link', 'sample', 'second', '--input', 'key=' + self.ref, code=2)
        self.assertEqual(failure['failure'], 'in_use')
        self.assertIn('dedicated Password item', failure['next_action'])
        with self.assertRaisesRegex(consumers.ConsumerError, '^in_use$'):
            cli.register(self.store, self.project, 'instance', 'skill', {'key': self.ref},
                         skill='sample', profile='second')
        self.assertEqual(self.install(code=2)['failure'], 'in_use')
        self.assertEqual(self.command('list'), {'consumers': []})
        self.command('unlink', 'sample', 'first')
        self.install()
        with self.assertRaisesRegex(consumers.ConsumerError, 'in_use'):
            link('second')
        self.assertEqual(skill_secrets.linked_inputs(self.store, 'sample', 'second'), {})

    def test_picker_rechecks_source_and_access_after_validation(self):
        self.enterContext(patch.object(skill_secrets, '_installed', return_value=(self.script, {'key': 'read'})))
        calls = []
        def recheck():
            self.assertTrue(self.store.db.in_transaction)
            raise ValueError('source changed')
        with self.assertRaisesRegex(ValueError, 'source changed'):
            skill_secrets.link(self.store, 'sample', 'work', ['key=' + self.ref], project=self.project,
                               validate_input=lambda k, v: calls.append((k, v)), recheck=recheck)
        self.assertEqual(calls, [('key', 'synthetic-value')])
        self.assertEqual(skill_secrets.linked_inputs(self.store, 'sample', 'work'), {})
        with self.assertRaisesRegex(secrets.AccessError, 'disabled'):
            skill_secrets.link(self.store, 'sample', 'work', ['key=' + self.ref], project=self.project,
                               validate_input=lambda *_: self.command('access', 'disabled'))
        self.assertEqual(skill_secrets.linked_inputs(self.store, 'sample', 'work'), {})

    def test_program_and_workspace_substitution(self):
        self.install()
        self.driver.reset_mock()
        self.script.write_text('raise SystemExit(0)')
        with self.assertRaisesRegex(consumers.ConsumerError, '^program$'):
            consumers.run(self.root, self.project, 'read')
        with chdir(self.ws.parent), patch.dict(os.environ, MAVEN_PROJECT_ID=self.project), self.assertRaisesRegex(ValueError, 'workspace'):
            consumers.run(self.root, self.project, 'read')
        self.driver.assert_not_called()

    def test_roll_back_missing_reference_and_refuse_overwrite(self):
        self.driver.side_effect = [{'value_bytes': b'synthetic-value'}, ValueError('private diagnostic')]
        result = self.command(*self.setup, '--input', f'second={self.ref}', code=2)
        self.assertEqual(result['failure'], 'provider')
        self.assertNotIn('private diagnostic', str(result))
        self.assertEqual(self.ring, {self.slot: b'ops_synthetic_bootstrap'})
        self.assertEqual(self.store.list(self.project, secrets.KIND_ENTRY), [])
        self.assertEqual(self.command('list'), {'consumers': []})
        self.ring[self.slot] = b'ops_existing'
        self.assertEqual(self.command(*self.provision, code=2)['failure'], 'token_conflict')
        self.assertEqual(self.ring[self.slot], b'ops_existing')

    def test_provision_validates_before_switch_and_never_uses_recovery_or_inactive_slot(self):
        primary = '1password:service_account_token'
        other = 'd'*26
        self.ring[primary] = b'ops_recovery'
        with patch.object(self.ring, 'get', wraps=self.ring.get) as get, \
                patch.object(cli.getpass, 'getpass', return_value='ops_second'):
            self.verify.side_effect = ValueError('private')
            self.assertEqual(self.command(*self.provision[:3], other, code=2)['failure'], 'vault')
            self.assertEqual(self.command('access', 'show')['vault_id'], self.vault)
            get.assert_not_called()
            self.verify.side_effect = None
            self.command(*self.provision[:3], other)
            self.assertEqual(self.command('access', 'show')['vault_id'], other)
            self.assertEqual(self.install()['status'], 'configured')
            self.assertEqual(self.driver.call_args.args[0]['service_account_token'], 'ops_second')
            self.assertEqual(self.driver.call_args.args[0]['reference'], self.ref)
            self.assertEqual({c.args[0] for c in get.call_args_list}, {primary + ':' + other})
        self.assertEqual(self.ring, {primary: b'ops_recovery', self.slot: b'ops_synthetic_bootstrap',
                                     primary + ':' + other: b'ops_second'})
        self.assertNotIn('ops_second', str(self.request.call_args_list))
        self.assertNotIn('ops_second', json.dumps(self.store.export_records()))

    def test_provision_from_full_reuses_exact_links_without_opening_recovery_slot(self):
        primary = '1password:service_account_token'
        recovery = 'e'*26
        self.ring.clear()
        self.ring[primary] = b'ops_recovery'
        with patch.object(secrets, '_service_backend', return_value='macos_keychain'), \
                patch.object(self.ring, 'get', wraps=self.ring.get) as get:
            cfg = {'os_backend': 'macos_keychain', '1password_allowed_vaults': [recovery],
                   '1password_primary_vault': recovery, 'unattended_enabled': True,
                   '1password_access': {'mode': 'full', 'vaults': []}}
            with self.store.transaction():
                for key, value in cfg.items():
                    secrets._set_local_config_key(self.store, key, value, secrets._now_iso())
                self.store.db.execute(consumers._SCHEMA)
                for profile, item in [('work', 'b'*26), ('other', 'c'*26)]:
                    grant = dict(skill='sample', profile=profile, module='adapter.py', fields={'key': 'rotate'},
                                 inputs={'key': secrets._parse_1password_ref(f'op://{self.vault}/{item}/password')})
                    self.store.db.execute('INSERT INTO maven_secret_consumers(device,project,name,grant_json) VALUES(?,?,?,?)',
                                          (self.store.device_id, 'desktop', 'sample:' + profile, json.dumps(grant)))
            nexus_scope.configure(self.store, self.project)
            self.assertEqual(self.command('access', 'show')['mode'], 'unconfigured')
            with self.assertRaisesRegex(skill_secrets.SkillError, 'unconfigured'):
                skill_secrets.check_binding(self.store, 'sample', 'work')
            self.command('access', 'service', code=2)
            get.assert_not_called()
            self.assertEqual(self.command(*self.provision), dict(mode='service', vault_id=self.vault))
            for profile, item in [('work', 'b'*26), ('other', 'c'*26)]:
                for service in (False, True):
                    skill_secrets.check_binding(self.store, 'sample', profile, service=service)
                self.assertEqual(skill_secrets.linked_inputs(self.store, 'sample', profile)['key']['item'], item)
            self.assertEqual(self.command('list'), {'consumers': []})
            self.assertEqual({c.args[0] for c in get.call_args_list}, {self.slot})
            self.assertEqual(self.ring, {primary: b'ops_recovery', self.slot: b'ops_synthetic_bootstrap'})
            self.driver.assert_not_called()

    def test_no_tty_or_keyring_failure_does_not_activate_another_vault(self):
        provision = [*self.provision[:3], 'd'*26]
        with patch.object(cli.getpass, 'getpass', side_effect=cli.getpass.GetPassWarning('cannot hide')):
            self.command(*provision, code=2)
        self.verify.assert_not_called()
        with patch.object(self.ring, 'put', return_value=None):
            self.assertEqual(self.command(*provision, code=2)['failure'], 'token_readback')
        self.assertEqual(self.command('access', 'show')['vault_id'], self.vault)
        with patch.dict(self.ring, clear=True), patch.object(cli.getpass, 'getpass') as prompt:
            self.assertEqual(self.install(code=2)['failure'], 'token')
            prompt.assert_not_called()
        self.driver.assert_not_called()

    def test_device_vault_and_invalid_input_refusals(self):
        for args in (['--input', f'key={self.ref}'], ['--input', 'other=plaintext'],
                     ['--input', f'other=op://{self.vault}/not-an-id/password']):
            with self.subTest(args=args):
                result = self.command(*self.setup, *args, code=2)
                self.assertEqual(result['failure'], 'inputs')
                self.assertNotIn(args[-1], str(result))
        for vault in ('Shared', 'c' * 26):
            self.assertEqual(self.command(*self.setup, '--vault-id', vault, code=2)['failure'], 'inputs')
        self.request.return_value = dict(device_id=self.old)
        self.assertEqual(self.install(code=2)['failure'], 'workspace')
        self.verify.assert_not_called()
        self.driver.assert_not_called()

    def test_extra_arguments_are_rejected_without_echo(self):
        for args in (['setup', 'missing.json'], [*self.setup, '--token', 'ops_forbidden'],
                     [*self.setup, '--token-source', 'prompt'], ['access', 'full'], ['access', 'restricted']):
            errors = io.StringIO()
            with redirect_stderr(errors), self.assertRaises(SystemExit) as failure:
                cli.main(['--root', str(self.root), '--project', self.project, *args])
            self.assertEqual(failure.exception.code, 2)
            self.assertNotIn(args[-1], errors.getvalue())
        self.request.assert_not_called()

    def test_revocation_during_resolution_blocks_child(self):
        self.install()
        entry = consumers._grant(self.store,self.project,'read')['inputs']['key']
        def revoke(_):
            secrets.handle(self.store, 'secret.revoke', dict(project_id=self.project, secret_id=entry['id']))
            return {'value_bytes': b'synthetic-value'}
        self.driver.side_effect = revoke
        with patch.object(subprocess,'run') as child, self.assertRaisesRegex(consumers.ConsumerError, '^reauthorization$'):
            consumers.run(self.root,self.project,'read')
        child.assert_not_called()

    def test_consumer_failures_expose_only_fixed_categories(self):
        self.script.write_text('import sys\nprint(sys.stdin.read())\nprint("private diagnostic", file=sys.stderr)\nsys.exit(7)')
        self.install()
        args = ['--root', str(self.root), '--project', self.project, 'use', 'read']
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(cli.main(args), 1)
        self.assertEqual(json.loads(output.getvalue()), {'success': False, 'failure': 'nonzero_exit'})
        with patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired('private command', 60)):
            with self.assertRaisesRegex(consumers.ConsumerError, '^execution_timeout$'):
                consumers.run(self.root, self.project, 'read')
        self.driver.side_effect = ValueError('private diagnostic')
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(cli.main(args), 2)
        self.assertEqual(json.loads(output.getvalue())['failure'], 'provider')
        self.assertNotIn('private diagnostic', output.getvalue())

    def test_re_registration_rejects_newer_revoked_revision(self):
        self.install()
        sid = consumers._grant(self.store, self.project, 'read')['inputs']['key']['id']
        self.assertEqual(self.command('remove', 'read'), {'status': 'removed'})
        self.assertTrue(self.store.get(self.project, secrets.KIND_ENTRY, sid)['data']['revoked'])
        self.assertEqual(self.ring[self.slot], b'ops_synthetic_bootstrap')
        newer = {}

        def revoke(_):
            newer.update(secrets.handle(self.store, 'secret.revoke', dict(project_id=self.project, secret_id=sid,
                                                                          reason='second revocation')))
            return {'value_bytes': b'synthetic-value'}

        self.driver.side_effect = revoke
        self.assertEqual(self.command(*self.setup, code=2)['failure'], 'binding_changed')
        self.assertIsNone(consumers._grant(self.store, self.project, 'read'))
        self.assertEqual(self.store.get(self.project, secrets.KIND_ENTRY, sid)['revision'], newer['revision'])
        self.driver.side_effect = None
        self.assertEqual(self.command(*self.setup)['consumers'], ['read'])

    def test_setup_rechecks_program_and_token_after_provider_io(self):
        def replace(_):
            self.script.write_text('raise SystemExit(1)')
            return {'value_bytes': b'synthetic-value'}

        self.driver.side_effect = replace
        self.assertEqual(self.install(code=2)['failure'], 'binding_changed')
        self.assertEqual(self.ring, {self.slot: b'ops_synthetic_bootstrap'})

        def rotate(_):
            self.ring[self.slot] = b'ops_replacement'
            return {'value_bytes': b'synthetic-value'}

        self.driver.side_effect = rotate
        self.assertEqual(self.install(code=2)['failure'], 'binding_changed')
        self.assertEqual(self.ring[self.slot], b'ops_replacement')
        self.assertEqual(self.store.list(self.project, secrets.KIND_ENTRY), [])

    def test_provision_selects_by_id_even_when_the_account_can_see_three_vaults(self):
        visible = [dict(id=c * 26, name='Shared') for c in 'abc']
        selected = visible[1]['id']

        def provider(argv, **kwargs):
            if argv[1:3] == ['vault', 'list']:
                data = visible
            else:
                self.assertEqual(argv[1:3], ['vault', 'get'])
                data = next(v for v in visible if v['id'] == argv[3])
            return subprocess.CompletedProcess(argv, 0, json.dumps(data).encode())

        self.verify.side_effect = self.verify_real
        with patch('shutil.which', return_value='/fixture/op'), patch.object(subprocess, 'run', side_effect=provider):
            self.command(*self.provision[:3], selected)
        self.assertEqual(self.command('access', 'show'), dict(mode='service', vault_id=selected))
        self.assertEqual(self.install()['status'], 'configured')
        self.assertEqual(self.driver.call_args.args[0]['reference'], self.ref)

    def test_wrong_or_inaccessible_vault_preserves_existing_selection_and_token(self):
        self.verify.side_effect = self.verify_real
        with patch('shutil.which', return_value='/fixture/op'), patch.object(subprocess, 'run') as command:
            for reply in (subprocess.CompletedProcess([], 0, json.dumps(dict(id=self.vault)).encode()),
                          subprocess.CalledProcessError(1, ['op'])):
                command.side_effect = [reply]
                self.assertEqual(self.command(*self.provision[:3], 'd'*26, code=2)['failure'], 'vault')
                self.assertEqual(self.command('access', 'show')['vault_id'], self.vault)
                self.assertEqual(self.ring, {self.slot: b'ops_synthetic_bootstrap'})

    def test_only_provision_prompts_and_remove_preserves_changed_reference(self):
        with patch.object(cli.getpass, 'getpass') as prompt:
            result = self.command(*self.setup, '--input', f'other={self.ref}')
            prompt.assert_not_called()
        self.assertEqual(result, {'status': 'configured', 'consumers': ['read']})
        self.assertEqual(self.command(*self.setup, code=2)['failure'], 'already_configured')
        inputs = consumers._grant(self.store, self.project, 'read')['inputs']
        other = inputs['other']['id']
        newer = secrets.handle(self.store, 'secret.revoke', dict(project_id=self.project, secret_id=other))
        self.command('remove', 'read')
        self.assertEqual(self.store.get(self.project, secrets.KIND_ENTRY, other)['revision'], newer['revision'])
        self.assertTrue(self.store.get(self.project, secrets.KIND_ENTRY, inputs['key']['id'])['data']['revoked'])
        self.assertEqual(self.command('list'), {'consumers': []})
        self.assertEqual(self.ring[self.slot], b'ops_synthetic_bootstrap')

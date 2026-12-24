"""Local 1Password consumers on disposable profiles, never a real provider or login."""
from contextlib import chdir, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from tests.maven_nexus import activate_nexus
from tools.maven import secret_cli as cli, secret_consumers as consumers, secrets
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
        args = dict(project_id=self.project, id='here', request_id='binding', data=dict(device_id=rt.device, path=str(self.ws)))
        args['preview'] = rt.dispatch('workspace.preview', args)['preview']
        rt.dispatch('workspace.save', args, channel='owner')
        self.store = Store(self.root)
        self.addCleanup(self.store.close)
        self.enterContext(patch.object(consumers.service, 'request', return_value=rt.status()))
        self.enterContext(patch.object(cli.peer_setup, '_console', return_value='test-foreground'))
        self.ring = Ring()
        self.previous = Ring({consumers._TOKEN: b'ops_synthetic_bootstrap'})
        self.enterContext(patch.object(cli, '_keyring', side_effect=lambda device: {rt.device:self.ring, self.old:self.previous}[device]))
        secrets.register_os_backend(self.root, self.ring)
        self.addCleanup(secrets.unregister_os_backend, self.root)
        self.verify_real = cli._verify_vault
        self.verify = self.enterContext(patch.object(cli, '_verify_vault'))
        self.driver = self.enterContext(patch.object(secrets, '_default_1password_driver', return_value={'value_bytes':b'synthetic-value'}))
        self.vault = 'a' * 26
        self.script = base / 'check.py'
        self.script.write_text('import json,os,sys\nvals=json.load(sys.stdin)\nprint(vals)\nprint(vals,file=sys.stderr)\n'
                               'sys.exit(0 if vals=={"key":"synthetic-value"} and not any(k.startswith("OP_") for k in os.environ) else 1)')
        self.script.chmod(0o600)
        self.plan = dict(device_id=rt.device, token_source=self.old, vault_id=self.vault,
                         consumers=[dict(name='read', program=str(self.script), inputs={'key':f'op://{self.vault}/{"b"*26}/password'})])

    def install(self):
        review = cli._plan(self.store, self.project, self.plan)
        return cli._install(self.store, self.project, self.plan, review, 'test-foreground')

    def test_prior_registration_roundtrip_and_no_agent_secret_output(self):
        self.install()
        self.assertEqual(self.ring[consumers._TOKEN], self.previous[consumers._TOKEN])
        self.assertEqual(consumers.run(self.root, self.project), {'consumers':['read']})
        output = io.StringIO()
        with redirect_stdout(output):
            code = cli.main(['--root',str(self.root),'--project',self.project,'use','read'])
        self.assertEqual((code, json.loads(output.getvalue())), (0, {'success':True}))
        self.assertEqual(self.driver.call_args.args[0]['service_account_token'], 'ops_synthetic_bootstrap')
        exported = json.dumps(self.store.export_records())
        for forbidden in ('ops_synthetic_bootstrap', 'synthetic-value', str(self.script)):
            self.assertNotIn(forbidden, exported)
        self.assertRaisesRegex(ValueError, 'dedicated local vault|outcome unknown', consumers.run, self.root, self.project, 'other')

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

    def test_program_and_workspace_substitution(self):
        self.install()
        self.driver.reset_mock()
        self.script.write_text('raise SystemExit(0)')
        with self.assertRaises(ValueError):
            consumers.run(self.root, self.project, 'read')
        with chdir(self.ws.parent), patch.dict(os.environ, MAVEN_PROJECT_ID=self.project), self.assertRaisesRegex(ValueError, 'workspace'):
            consumers.run(self.root, self.project, 'read')
        self.driver.assert_not_called()

    def test_roll_back_missing_reference_and_refuse_overwrite(self):
        self.driver.side_effect = ValueError('provider refused')
        with self.assertRaises(ValueError):
            self.install()
        self.assertFalse(self.ring)
        self.assertEqual(consumers.run(self.root, self.project), {'consumers':[]})
        self.ring[consumers._TOKEN] = b'ops_existing'
        with self.assertRaisesRegex(ValueError, 'Nothing replaced'):
            self.install()
        self.assertEqual(self.ring[consumers._TOKEN], b'ops_existing')

    def test_device_vault_and_builtin_refusals(self):
        for field, value in [('device_id',self.old), ('vault_id','Shared'), ('vault_id','c'*26)]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                cli._plan(self.store, self.project, dict(self.plan, **{field:value}))
        self.verify.assert_not_called()
        self.driver.assert_not_called()

    def test_revocation_during_resolution_blocks_child(self):
        self.install()
        entry = consumers._grant(self.store,self.project,'read')['inputs']['key']
        def revoke(_):
            secrets.handle(self.store, 'secret.revoke', dict(project_id=self.project, secret_id=entry['id']))
            return {'value_bytes': b'synthetic-value'}
        self.driver.side_effect = revoke
        with patch.object(subprocess,'run') as child, self.assertRaises(ValueError):
            consumers.run(self.root,self.project,'read')
        child.assert_not_called()

    def test_stale_owner_review(self):
        review = cli._plan(self.store,self.project,self.plan)
        self.script.write_text('raise SystemExit(1)')
        with self.assertRaisesRegex(ValueError,'Stale'):
            cli._install(self.store,self.project,self.plan,review,'test-foreground')
        self.assertFalse(self.ring)
        self.assertEqual(self.store.list(self.project,'secret_entry'), [])

    def test_provider_scope_rejects_builtins_and_multiple_vaults(self):
        # Exercise the real vault-list parser with no access to an op session.
        vault = dict(id=self.vault, name='Automation')
        with patch.object(secrets, '_op_cli', return_value=('/usr/bin/op', {})), patch.object(subprocess, 'run') as command:
            for rows in ([vault, dict(vault,id='c'*26)], [dict(vault,name='Personal')], [dict(vault,id='c'*26)]):
                command.return_value = subprocess.CompletedProcess([],0,json.dumps(rows).encode())
                with self.assertRaisesRegex(ValueError, 'dedicated'):
                    self.verify_real(b'ops_synthetic', self.vault)

    def test_noninteractive_setup_stops_before_service_or_token(self):
        cmd = [os.sys.executable, '-B', '-m', 'tools.maven.secret_cli', '--root', str(self.root),
               '--project', self.project, 'setup', 'missing.json']
        result = subprocess.run(cmd, cwd=Path(__file__).resolve().parents[1], capture_output=True, stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)['status'], 'held')
        self.verify.assert_not_called()

"""Worker CLI authority comes from the process, before owner I/O or provider calls."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import UUID

import install
from tools import address_cli, git_workflow, handoff_cli, login, project, secret_catalog, setup, taxonomy_conversion
from tools.aws import secrets
from tools.memory import cli as memory
from tools.reconcile_local import LocalStore
from tools.tui import administration
from tools.uninstall import cli as uninstall


PROJECT, ITEM = (str(UUID(int=i)) for i in (1, 2))
SLUG = ['slug', '--project', PROJECT, '--label', 'Atlas']
DEST = ['--project', PROJECT, '--id', ITEM]


class TeamCLITests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = self.root / 'unconfigured-home'
        self.enterContext(patch.dict(os.environ, MAVEN_ROLE='worker', MAVEN_HOME=str(self.home),
                                    HOME=str(self.root), AWS_EC2_METADATA_DISABLED='true'))

    def test_worker_denials_precede_owner_files_clients_and_recovery(self):
        # Each tripwire is the first meaningful effect on that path. Paths in argv
        # are also synthetic, so no failure can start work in an owner's project.
        cases = [
            (address_cli, 'instance_home', [SLUG + ['--save'], SLUG + ['--rename', 'atlas2']]),
            (handoff_cli, 'default_environment', [
                ['enqueue', *DEST, '--payload', str(self.root / 'missing')],
                ['cancel', *DEST, '--digest', 'x'], ['reject', *DEST, '--digest', 'x'],
                ['reroute', *DEST, '--digest', 'x', '--to', ITEM]]),
            (project, 'default_environment', [['init', '--root', str(self.root), '--project-id', PROJECT],
                                              ['setup', '--root', str(self.root)]]),
            (project, 'instance_home', [['acknowledge-deleted-archive', '--archive', str(self.root / 'archive')]]),
            (setup, '_present', [[], ['--mode', 'update'], ['--repair-secrets']]),
            (install, '_configure_ca', [['--local-only']]),
            (administration, 'AdminOperations', [['--action', 'enable'], ['--operation', ITEM]]),
            (uninstall, 'build_plan', [['plan', '--machine', '--offline']]),
            (uninstall, '_interactive', [[]]),
            (uninstall, 'apply', [[action, '--plan', str(self.root / 'plan'), '--confirm', 'x']
                                  for action in ('apply', 'resume')]),
            (git_workflow, 'publication', [
                ['inspect', '--root', str(self.root), '--message', 'example'],
                ['recover', '--root', str(self.root), '--candidate', 'x'],
                ['recover', '--root', str(self.root), '--approval-excerpt', ''],
                ['apply', '--root', str(self.root), '--candidate', 'x', '--approval-origin', 'o', '--approval-excerpt', 'e'],
                ['cancel', '--root', str(self.root), '--candidate', 'x']]),
            (secrets, 'load_settings', [['put', 'example', '--stdin'], ['get', 'example'],
                                       ['use-stdin', 'example', '--', 'unused']]),
            (secrets, 'file_action', [['file', 'get', 'example', str(self.root / 'output')]]),
            (secret_catalog, 'SecretCatalog', [['store-and-catalog', 'example', '--stdin'], ['retry-catalog', ITEM]]),
            (taxonomy_conversion, 'LocalApplication', [['--workspace', str(self.root), '--project', PROJECT, 'scan']]),
            (memory, '_connection', [['bootstrap', '--confirm-instance', ITEM], ['lookup', '--request-key', ITEM, '--approval']]),
            (memory, 'read_json', [['instruction', 'draft', str(self.root / 'input')]]),
        ]
        for module, effect, invocations in cases:
            for argv in invocations:
                with self.subTest(module=module.__name__, argv=argv):
                    with patch.object(module, effect) as forbidden:
                        self.assert_refused(module.main, argv)
                        forbidden.assert_not_called()
        with patch.object(login.socket, 'socket') as connect:
            self.assert_refused(login.main, ['--env', str(self.home / '.env'), '--notify', str(self.root / 'channel')])
            connect.assert_not_called()
        with patch.object(LocalStore, 'open_copy') as open_copy:
            self.assert_refused(taxonomy_conversion.main, ['--database', str(self.root / 'db'), '--project', PROJECT,
                                                          'apply', str(self.root / 'mapping'), '--dry-run'])
            open_copy.assert_not_called()
        self.assertFalse(self.home.exists())

    def assert_refused(self, main, argv):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(main(argv), 2)
        response = json.loads(err.getvalue())
        self.assertEqual(response['error'], 'worker_read_only')
        self.assertIn('leader', response['next_action'])
        self.assertEqual(out.getvalue(), '')

    def test_worker_preview_and_help_do_not_open_home(self):
        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(address_cli.main(SLUG), 0)
        self.assertEqual(json.loads(out.getvalue()), {'slug': 'atlas', 'stored': False})
        with redirect_stdout(StringIO()), self.assertRaises(SystemExit) as help_exit:
            install.main(['--help'])
        self.assertEqual(help_exit.exception.code, 0)
        self.assertFalse(self.home.exists())

    def test_handoff_reads_use_selected_destination_without_enqueuing(self):
        client = Mock(config={'instance_id': ITEM, 'recovery_epoch': ITEM})
        store = Mock(project_id=PROJECT)
        home = {**client.config, 'project_id': PROJECT}
        with patch.object(handoff_cli, 'configured_client', return_value=client), \
                patch.object(handoff_cli, 'load_home', return_value=home), patch.object(handoff_cli, 'CloudStore', return_value=store):
            for argv, reply, expected in [
                (['directory'], {'projects': [{'project_id': PROJECT}], 'directory_token': 't', 'next_after_id': None},
                 {'default_project_id': PROJECT, 'projects': [{'project_id': PROJECT}]}),
                (['status', *DEST], {'state': 'pending'}, {'state': 'pending'}),
                (['pending', '--project', PROJECT], {'next_after_id': None, 'items': []}, {'project_id': PROJECT, 'items': []}),
            ]:
                with self.subTest(action=argv[0]):
                    store.handoff.return_value = reply
                    out = StringIO()
                    with redirect_stdout(out):
                        self.assertEqual(handoff_cli.main(argv), 0)
                    self.assertEqual(json.loads(out.getvalue()), expected)
                    self.assertEqual(store.handoff.call_args.args, (argv[0],))

    def test_git_recovery_without_approval_observes_retained_receipt(self):
        observation = {'status': 'observed', 'publication': {'status': 'unverified'}}
        with patch.object(git_workflow, 'publication', return_value=observation) as publication:
            for action in ('status', 'recover'):
                out = StringIO()
                with redirect_stdout(out):
                    self.assertEqual(git_workflow.main([action, '--root', str(self.root)]), 0)
                self.assertEqual(json.loads(out.getvalue()), observation)
                self.assertIsNone(publication.call_args.kwargs['approval'])

    def test_existing_database_taxonomy_scan_preserves_copy(self):
        store = LocalStore(self.root, PROJECT)
        token = store.inventory()['token']
        before = store.path.read_bytes()
        for action in ('scan', 'check'):
            out = StringIO()
            with redirect_stdout(out):
                self.assertEqual(taxonomy_conversion.main(['--database', str(store.path), '--project', PROJECT, action]), 0)
            self.assertEqual(json.loads(out.getvalue())['token'], token)
        self.assertEqual(store.path.read_bytes(), before)
        self.assertFalse(self.home.exists())

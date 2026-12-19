"""Ordinary worker CLI reads preserve selection, approval and preview semantics."""
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import UUID

import install
from tools import address_cli, git_workflow, handoff_cli, taxonomy_conversion
from tools.reconcile_local import LocalStore


PROJECT, ITEM = (str(UUID(int=i)) for i in (1, 2))
SLUG = ['slug', '--project', PROJECT, '--label', 'Atlas']
DEST = ['--project', PROJECT, '--id', ITEM]


class TeamCLITests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = self.root / 'unconfigured-home'
        self.enterContext(patch.dict(os.environ, MAVEN_ROLE='worker', MAVEN_HOME=str(self.home),
                                    HOME=str(self.root), AWS_EC2_METADATA_DISABLED='true'))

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
                patch.object(handoff_cli, 'load_nexus', return_value=home), patch.object(handoff_cli, 'CloudStore', return_value=store):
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

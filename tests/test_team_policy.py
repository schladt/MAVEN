"""Worker scope does not depend on a requested tool action or a delegated secret ID."""
from contextlib import redirect_stderr
from io import StringIO
import json
import os
import unittest
from unittest.mock import patch

from tools.reconcile import apply_review, inspect_views, read_details
from tools.reconcile_batch import apply_project, review_project
from tools.team_policy import WorkerRestricted, guard_cli


class TeamPolicyTests(unittest.TestCase):
    def test_reconcile_rejects_worker_before_opening_either_store(self):
        with patch.dict(os.environ, MAVEN_ROLE='worker'):
            for operation, args in ((inspect_views, (None, None)), (read_details, (None, None, [], 'l', 'c')),
                                    (apply_review, (None, None, [{}], 'l', 'c')),
                                    (review_project, (None, None)), (apply_project, (None, None, [], None, None, None))):
                with self.subTest(operation=operation.__name__), self.assertRaises(WorkerRestricted) as blocked:
                    operation(*args)
                self.assertEqual(blocked.exception.response()['error'], 'worker_reconcile_restricted')

    def test_shared_private_cli_hook_allows_custody_but_not_database_sync(self):
        with patch.dict(os.environ, MAVEN_ROLE='worker'), redirect_stderr(StringIO()) as err:
            for op in ('maven-ir acquire', 'maven-ir archive', 'maven-ir dispose', 'memory.lookup', 'memory.skill'):
                self.assertTrue(guard_cli(op))
            self.assertEqual(err.getvalue(), '')
            self.assertFalse(guard_cli('memory.reconcile'))
            self.assertIn('leader', json.loads(err.getvalue())['next_action'])
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            self.assertTrue(guard_cli('memory.reconcile'))

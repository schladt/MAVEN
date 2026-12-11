"""Owner review from a machine that has no local copy of the destination."""
from argparse import Namespace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock
from uuid import UUID

from tools.handoff_cli import request
from tools.memory.client import MemoryClientError


HOME, REMOTE, REVIEW = (str(UUID(int=n)) for n in (1, 2, 3))


class HandoffReviewTests(TestCase):
    def test_remote_project_with_no_projection_is_an_explicit_destination(self):
        first = {'project_id': HOME, 'label': 'Home', 'rules': []}
        remote = {'project_id': REMOTE, 'label': 'Remote', 'rules': None}
        store = Mock(project_id=HOME)
        token = 'a' * 64
        store.handoff.side_effect = [
            {'projects': [first], 'next_after_id': HOME, 'directory_token': token},
            {'projects': [remote], 'next_after_id': None, 'directory_token': token}]
        view = request(store, Namespace(op='directory'), HOME)
        self.assertEqual(view, {'projects': [first, remote], 'default_project_id': HOME})
        store.handoff.assert_called_with('directory', after_id=HOME, expected_directory_token=token, include_stale=True)

    def test_old_service_does_not_lose_the_directory_or_retry_every_page(self):
        token = 'b' * 64
        store = Mock(project_id=HOME)
        store.handoff.side_effect = [
            MemoryClientError('invalid_request'),
            {'projects': [{'project_id': HOME, 'rules': []}], 'next_after_id': HOME, 'directory_token': token},
            {'projects': [{'project_id': REMOTE, 'rules': None}], 'next_after_id': None, 'directory_token': token}]
        view = request(store, Namespace(op='directory'), HOME)
        self.assertEqual([p['rules'] for p in view['projects']], [[], None])
        self.assertEqual([c.kwargs for c in store.handoff.call_args_list],
                         [{'include_stale': True}, {}, {'after_id': HOME, 'expected_directory_token': token}])

    def test_mixed_snapshot_is_not_an_empty_directory_or_a_home_fallback(self):
        store = Mock(project_id=HOME)
        store.handoff.side_effect = [
            {'projects': [{'project_id': HOME}], 'next_after_id': HOME, 'directory_token': 'a' * 64},
            {'projects': [], 'next_after_id': None, 'directory_token': 'b' * 64}]
        with self.assertRaisesRegex(MemoryClientError, 'snapshot_incomplete'):
            request(store, Namespace(op='directory'), HOME)
        store.handoff.side_effect = None
        store.handoff.return_value = {'projects': [{'project_id': REMOTE}], 'next_after_id': None, 'directory_token': 'b' * 64}
        with self.assertRaisesRegex(MemoryClientError, 'nexus_project_unavailable'):
            request(store, Namespace(op='directory'), HOME)

    def test_uncertain_submission_can_reuse_target_ids_without_local_folder(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / 'item.json'
            path.write_text(json.dumps({'actions': [{'op': 'create', 'kind': 'task', 'data': {
                'title': 'Follow up', 'added_on': '2026-12-01', 'state': 'open'}}]}))
            path.chmod(0o600)
            args = Namespace(op='enqueue', id=REVIEW, payload=path)
            store = Mock(project_id=REMOTE)
            request(store, args, None)
            first = store.handoff.call_args.kwargs
            request(store, args, None)
            self.assertEqual(store.handoff.call_args.kwargs, first)
            self.assertEqual(UUID(first['payload']['actions'][0]['id']).version, 5)
            store.project_id = HOME
            request(store, args, None)
            self.assertNotEqual(store.handoff.call_args.kwargs['payload']['actions'][0]['id'],
                                first['payload']['actions'][0]['id'])

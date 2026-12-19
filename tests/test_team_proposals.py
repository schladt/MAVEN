"""Private proposals and conditional local capture in disposable, offline fixtures."""
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from tools import team_proposals as proposals
from tools.nexus import save_nexus
from tools.memory.boundary import save_private
from tools.reconcile_local import LocalStore
from tools.reconcile_records import brief_id, canonical, digest, make_change, profile_id
from tools.turn_memory import LocalApplication, capture, consult


def uid():
    return str(uuid4())


class ProposalFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.assignment = self.root / uid()
        self.inbox = self.assignment / uid()
        self.assignment.mkdir(mode=0o700)
        self.inbox.mkdir(mode=0o700)
        self.install = self.root / 'synthetic-install'
        self.enter_env = patch.dict(os.environ, MAVEN_HOME=str(self.install), MAVEN_ROLE='leader',
                                    MAVEN_PROPOSAL_DIR=str(self.inbox))
        self.enter_env.start()
        self.addCleanup(self.enter_env.stop)
        self.project_id = uid()
        self.token = '1' * 64 + '.' + uid()

    def bind(self, name, project_id):
        root = self.root / name
        root.mkdir(mode=0o700)
        save_private(root, '.maven/project.json', {'schema': 2, 'root': str(root), 'project_id': project_id, **self.ident})
        return LocalStore(root, project_id)

    def enable_project(self):
        self.install.mkdir(mode=0o700)
        self.ident = {'instance_id': uid(), 'recovery_epoch': uid()}
        self.project = self.bind('project', self.project_id)
        self.app = LocalApplication(home=self.install)
        self.addCleanup(self.app.close)
        self.token = consult(self.app, self.project.root)['active']['token']

    def document(self, **options):
        return {'schema': 1, 'project_id': self.project_id, 'assignment_id': self.assignment.name,
                'session_id': self.inbox.name, 'proposal_id': uid(), 'record_id': uid(),
                'expected_token': self.token, 'use_nexus': False, 'kind': 'risk',
                'data': {'title': 'Private synthetic observation', 'state': 'open'},
                'reason': 'Fixture capture', **options}

    def prepare(self, doc):
        return proposals.prepare(json.dumps(doc).encode(), self.root / 'project')

    def path(self, doc):
        return self.inbox / (doc['proposal_id'] + '.json')


class PrivateDocumentTests(ProposalFixture):
    def test_current_eleven_kind_grammar_and_deterministic_slots(self):
        self.enable_project()
        cases = {
            'profile': {'body': 'Owner-stated background'}, 'brief': {'purpose': 'Project summary'},
            'preference': {'title': 'Output', 'summary': 'Print counts', 'scope': 'project'},
            'skill': {'name': 'Inspect', 'when_to_use': 'Before review', 'path': 'inspect/SKILL.md'},
            'reference': {'name': 'Guide', 'read_when': 'Before release', 'state': 'active',
                          'as_of': '2026-12-11', 'body': 'Reviewed information'},
            'task': {'title': 'Review', 'state': 'open', 'added_on': '2026-12-11'},
            'decision': {'title': 'Choose', 'state': 'proposed', 'rationale': 'Measured difference'},
            'risk': {'title': 'Review needed', 'state': 'open'},
            'plan': {'task_id': uid(), 'state': 'approved', 'steps': ['Review output'], 'completion_check': 'Check it'},
            'entity': {'type': 'instrument', 'name': 'Meter'},
            'outcome': {'title': 'Observed', 'occurred_on': '2026-12-11', 'observed': 'One item changed'},
        }
        ids = {'brief': brief_id(self.project_id), 'profile': profile_id(self.project_id)}
        for kind, data in cases.items():
            with self.subTest(kind=kind):
                doc = self.document(kind=kind, data=data, record_id=ids.get(kind, uid()))
                self.prepare(doc)
                self.assertEqual(json.loads(self.path(doc).read_bytes()), {**doc, 'schema': 2, 'expected_target': 'absent'})

    def test_rejects_legacy_loose_reserved_authority_and_credential_inputs_before_writing(self):
        cases = [dict(kind='note', data={'text': 'legacy'}), dict(kind='task', data={'title': 'x', 'state': 'open'}),
                 dict(kind='entity', data={'name': 'Meter'}), dict(kind='decision', data={'title': 'x', 'state': 'accepted'}),
                 dict(kind='profile', data={'body': 'Wrong slot'}), dict(kind='brief', data={'title': 'Wrong slot'}),
                 dict(record_id=profile_id(self.project_id)), dict(record_id=brief_id(self.project_id)),
                 dict(kind='reference', data={'name': 'Wrong grammar', 'body': 'No state/date/trigger'}),
                 dict(kind='plan', data={'steps': ['No task or state']}), dict(assignment_id=uid()),
                 dict(session_id='../escape'), dict(proposal_id='../target'), dict(schema=True), dict(role='leader'),
                 dict(erase=True), dict(operation='admin'), dict(owner_approved=True), dict(use_nexus=0),
                 dict(schema=2, expected_target='absent'), dict(schema=2, expected_target=None),
                 dict(data={'title': 'Secret field', 'state': 'open', 'credentials': 'do not persist'}),
                 dict(reason='Bearer ' + 'x' * 22), dict(expected_token='unscoped'),
                 dict(data={'title': 'x' * proposals.MAX_BYTES, 'state': 'open'})]
        for index, opts in enumerate(cases):
            with self.subTest(case=index), self.assertRaises(ValueError):
                self.prepare(self.document(**opts))
        raw = json.dumps(self.document()).encode().replace(b'"schema": 1', b'"schema": 1,"schema": 1')
        with self.assertRaises(ValueError):
            proposals.prepare(raw, self.root / 'project')
        self.assertFalse(list(self.inbox.iterdir()))
        self.assertFalse(self.install.exists())

    def test_prepare_is_private_idempotent_and_never_replaces_existing_content(self):
        self.enable_project()
        doc = self.document()
        with patch.dict(os.environ, MAVEN_ROLE='worker'):
            first = self.prepare(doc)
            path = self.path(doc)
            raw = path.read_bytes()
            self.assertEqual(first['sha256'], hashlib.sha256(raw).hexdigest())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(self.prepare(doc), first)
            self.assertEqual(proposals.validate(doc['proposal_id'])['sha256'], first['sha256'])
            self.assertNotIn(doc['data']['title'], json.dumps(first))
            with self.assertRaises(ValueError):
                self.prepare({**doc, 'reason': 'Different'})
            self.assertEqual(path.read_bytes(), raw)
            self.assertFalse(self.project.inventory()['items'])

    def test_private_io_rejects_unsafe_parents_and_special_files(self):
        self.enable_project()
        doc = self.document()
        self.assignment.chmod(0o755)
        with self.assertRaises(ValueError):
            self.prepare(doc)
        self.assignment.chmod(0o700)
        alias_parent = self.root / 'alias'
        alias_parent.symlink_to(self.root, target_is_directory=True)
        with patch.dict(os.environ, MAVEN_PROPOSAL_DIR=str(alias_parent / self.assignment.name / self.inbox.name)), \
                self.assertRaises(OSError):
            self.prepare(doc)
        outside = self.root / 'other-file'
        outside.write_bytes(b'do not touch')
        outside.chmod(0o600)
        path = self.path(doc)
        path.symlink_to(outside)
        with self.assertRaises(OSError):
            self.prepare(doc)
        path.unlink()
        os.link(outside, path)
        with self.assertRaises(ValueError):
            proposals.validate(doc['proposal_id'])
        path.unlink()
        os.mkfifo(path, 0o600)
        with self.assertRaises(ValueError):
            self.prepare(doc)
        path.unlink()
        self.prepare(doc)
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            proposals.validate(doc['proposal_id'])
        self.assertEqual(outside.read_bytes(), b'do not touch')


class LeaderApplyTests(ProposalFixture):
    def setUp(self):
        super().setUp()
        self.enable_project()
        self.nexus = self.bind('nexus', uid())
        save_nexus(self.install, root=self.nexus.root, project_id=self.nexus.project_id, **self.ident,
                  consent={'origin': 'owner', 'excerpt': 'Use test Home.'})

    def legacy(self, doc):
        raw = (canonical(doc) + '\n').encode()
        self.path(doc).write_bytes(raw)
        self.path(doc).chmod(0o600)
        return hashlib.sha256(raw).hexdigest()

    def bound_doc(self, *, nexus=False, **options):
        view = consult(self.app, self.project.root)['nexus' if nexus else 'active']
        return self.document(expected_token=view['token'], use_nexus=nexus, project_id=view['project_id'], **options)

    def settle(self, doc, pin, **kwargs):
        return proposals.settle(doc['proposal_id'], pin, kwargs.pop('cwd', self.project.root), **kwargs)['status']

    def current(self, doc):
        return self.project.lookup(doc['record_id'], self.project.inventory()['token'])

    def edit(self, doc, title):
        token = consult(self.app, self.project.root)['active']['token']
        capture(self.app, self.project.root, project_id=self.project_id, use_nexus=False, expected_token=token,
                record_id=doc['record_id'], kind='risk', data={'title': title, 'state': 'open'}, reason='Leader edit')

    @patch.dict(os.environ, MAVEN_ROLE='worker')
    def test_exact_pin_local_readback_no_bodies_and_no_implicit_rebase(self):
        doc = self.bound_doc()
        pin = self.prepare(doc)['sha256']
        self.assertEqual(self.settle(doc, pin, inspect_only=True), 'unknown')
        self.assertIsNone(self.current(doc))
        self.assertEqual(self.settle(doc, 'a'*64), 'conflict')
        self.assertIsNone(self.current(doc))
        out = io.StringIO()
        with redirect_stdout(out):
            code = proposals.main(['apply', '--id', doc['proposal_id'], '--sha256', pin, '--cwd', str(self.project.root)])
        self.assertEqual(code, 0)
        result = json.loads(out.getvalue())
        self.assertEqual((result['status'], result['cloud_checked']), ('applied', False))
        for private in (doc['reason'], doc['data']['title'], doc['expected_token']):
            self.assertNotIn(private, out.getvalue())
        self.assertEqual(self.current(doc)['record']['data'], doc['data'])
        next_doc = self.bound_doc(record_id=doc['record_id'], data={'title': 'Proposed edit', 'state': 'mitigated'})
        next_pin = self.prepare(next_doc)['sha256']
        self.edit(doc, 'Concurrent leader correction')
        self.assertEqual(self.settle(next_doc, next_pin), 'conflict')
        self.assertEqual(self.current(doc)['record']['data']['title'], 'Concurrent leader correction')

    def test_target_observation_requires_original_view_and_never_repins_on_retry(self):
        doc = self.bound_doc()
        self.edit(doc, 'Changed since context was read')
        with self.assertRaisesRegex(proposals.InvalidProposal, 'before the target could be pinned'):
            self.prepare(doc)
        self.assertFalse(self.path(doc).exists())
        reviewed = self.bound_doc(record_id=doc['record_id'])
        prepared = self.prepare(reviewed)
        self.assertEqual(json.loads(self.path(reviewed).read_bytes())['expected_target'], digest(self.current(doc)))
        self.edit(doc, 'Changed again after preparation')
        self.assertEqual(self.prepare(reviewed), prepared)
        self.assertEqual(self.settle(reviewed, prepared['sha256']), 'conflict')

    def test_unrelated_writes_between_prepare_and_apply_allow_creates_and_edits(self):
        old = self.bound_doc()
        self.edit(old, 'Original wording')
        edit = self.bound_doc(record_id=old['record_id'])
        create = self.bound_doc()
        cpin, epin = self.prepare(create)['sha256'], self.prepare(edit)['sha256']
        self.edit(self.bound_doc(), 'Unrelated task finding')
        for doc, pin in ((create, cpin), (edit, epin)):
            self.assertEqual(self.settle(doc, pin), 'applied')
            self.assertEqual(self.current(doc)['record']['data'], doc['data'])
        self.assertEqual(self.current(edit)['history'][0]['record']['data']['title'], 'Original wording')

    def test_sqlite_write_boundary_distinguishes_unrelated_and_target_races(self):
        original = LocalStore.apply
        for race in ('unrelated', 'create_collision', 'edit_collision', 'legacy_collision', 'erasure'):
            with self.subTest(race=race):
                target = uid()
                if race == 'edit_collision':
                    self.edit({'record_id': target}, 'Original')
                doc = self.bound_doc(record_id=target)
                legacy = race == 'legacy_collision'
                pin = self.legacy(doc) if legacy else self.prepare(doc)['sha256']

                def interleave(store, *args, **kwargs):
                    # An independent SQLite writer wins after the bound receipt/base read, before the commit.
                    if race == 'erasure':
                        self.project.install_redactions([target])
                    else:
                        key = uid() if race == 'unrelated' else target
                        token = self.project.inventory()['token']
                        entry = make_change(self.project.lookup(key, token), 'risk',
                                            {'title': 'Concurrent winner', 'state': 'open'}, 'Leader correction',
                                            record_id=key)
                        original(self.project, [entry], token)
                    return original(store, *args, **kwargs)

                with patch.object(LocalStore, 'apply', interleave):
                    result = self.settle(doc, pin, if_absent=legacy)
                if race == 'unrelated':
                    self.assertEqual(result, 'applied')
                    self.assertEqual(self.current(doc)['record']['data'], doc['data'])
                else:
                    self.assertEqual(result, 'conflict')
                    current = self.current(doc)['record']
                    if race == 'erasure':
                        self.assertTrue(current['erased'])
                    else:
                        self.assertEqual(current['data']['title'], 'Concurrent winner')
                    self.assertEqual(self.settle(doc, pin, inspect_only=True), 'unknown')

    def test_plan_create_loses_its_dependency_at_commit_and_leaves_no_receipt(self):
        task = uid()
        capture(self.app, self.project.root, project_id=self.project_id, record_id=task, kind='task',
                data={'title': 'Review', 'state': 'open', 'added_on': '2026-12-01'}, reason='New task',
                use_nexus=False, expected_token=consult(self.app, self.project.root)['active']['token'])
        plan = self.bound_doc(kind='plan', data={'task_id': task, 'state': 'approved', 'steps': ['Review'],
                                                 'completion_check': 'Check results'})
        original = LocalStore.apply
        pin = self.prepare(plan)['sha256']

        def remove_dependency(store, *args, **kwargs):
            self.project.install_redactions([task])
            return original(store, *args, **kwargs)

        with patch.object(LocalStore, 'apply', remove_dependency):
            self.assertEqual(self.settle(plan, pin), 'conflict')
        self.assertIsNone(self.current(plan))
        self.assertEqual(self.settle(plan, pin, inspect_only=True), 'unknown')

    def test_retained_legacy_nexus_proposal_drains_at_original_token_and_digest(self):
        doc = self.bound_doc(nexus=True, kind='preference',
                             data={'scope': 'nexus', 'title': 'Known scope', 'summary': 'Keep agreed routing'})
        doc['use_home'] = doc.pop('use_nexus')
        pin = self.legacy(doc)
        raw = self.path(doc).read_bytes()
        from tools.nexus import load_nexus, migrate_nexus
        pointer = self.install / 'nexus.json'
        pointer.rename(self.install / 'home.json')
        selected = load_nexus(self.install)
        migrate_nexus(self.install, expected=selected)
        self.assertEqual(self.settle(doc, pin), 'applied')
        self.assertEqual(self.settle(doc, pin), 'already_applied')
        self.assertEqual(self.path(doc).read_bytes(), raw)
        saved = self.nexus.lookup(doc['record_id'], self.nexus.inventory()['token'])
        self.assertEqual(saved['record']['data'], doc['data'])

    def test_original_v1_bytes_recover_as_reviewed_create_without_inventing_historical_absence(self):
        doc = self.bound_doc()
        pin = self.legacy(doc)
        raw = self.path(doc).read_bytes()
        self.edit(self.bound_doc(), 'Unrelated leader update')
        result = proposals.settle(doc['proposal_id'], pin, self.project.root)
        self.assertEqual(result['status'], 'conflict')
        self.assertIn('--if-absent', result['next_action'])
        self.assertIsNone(self.current(doc))
        self.assertEqual(self.prepare(doc)['sha256'], pin)
        self.assertEqual(self.settle(doc, '0'*64, if_absent=True), 'conflict')
        self.assertEqual(self.settle(doc, pin, if_absent=True, cwd=self.nexus.root), 'conflict')
        with redirect_stdout(io.StringIO()):
            self.assertEqual(proposals.main(['apply', '--id', doc['proposal_id'], '--cwd', str(self.project.root),
                                             '--sha256', pin, '--if-absent']), 0)
        self.assertEqual(self.settle(doc, pin), 'already_applied')
        self.assertEqual(self.settle(doc, pin, inspect_only=True), 'already_applied')
        self.assertEqual(self.settle(doc, pin, if_absent=True), 'already_applied')
        self.assertEqual(self.path(doc).read_bytes(), raw)
        self.assertEqual(self.current(doc)['history'], [])

    def test_legacy_edit_and_tombstone_are_not_create_only_recovery_candidates(self):
        target = uid()
        self.edit({'record_id': target}, 'Original')
        doc = self.bound_doc(record_id=target)
        pin = self.legacy(doc)
        self.assertEqual(self.settle(doc, pin, if_absent=True), 'conflict')  # Even at the original token.
        self.edit(self.bound_doc(), 'Unrelated')
        result = proposals.settle(doc['proposal_id'], pin, self.project.root)
        self.assertEqual(result['status'], 'conflict')
        self.assertIn('outside the old report', result['next_action'])
        self.assertEqual(self.settle(doc, pin, if_absent=True), 'conflict')
        self.assertEqual(self.current(doc)['record']['data']['title'], 'Original')
        # A different, explicitly reviewed v1 edit can still apply at its original token.
        current = self.bound_doc(record_id=target)
        current_pin = self.legacy(current)
        self.assertEqual(self.settle(current, current_pin), 'applied')
        self.project.install_redactions([target])
        self.assertEqual(self.settle(current, current_pin, if_absent=True), 'conflict')
        self.assertTrue(self.current(current)['record']['erased'])
        with self.assertRaisesRegex(proposals.InvalidProposal, 'erased'):
            self.prepare(self.bound_doc(record_id=target))

    def test_committed_before_lost_response_recovers_by_readback_not_replay(self):
        doc = self.bound_doc()
        pin = self.prepare(doc)['sha256']
        original = LocalStore.apply

        def lost_reply(store, *args, **kwargs):
            original(store, *args, **kwargs)
            raise OSError('interrupted after SQLite commit')

        with patch.object(LocalStore, 'apply', lost_reply):
            self.assertEqual(self.settle(doc, pin), 'unknown')
        self.assertEqual(self.settle(doc, pin, inspect_only=True), 'already_applied')
        token = self.project.inventory()['token']
        self.assertEqual(self.settle(doc, pin), 'already_applied')
        self.assertEqual(self.project.inventory()['token'], token)
        self.assertEqual(self.current(doc)['history'], [])
        self.edit(doc, 'Newer leader wording')
        self.assertEqual(self.settle(doc, pin), 'conflict')
        self.assertEqual(self.current(doc)['record']['data']['title'], 'Newer leader wording')
        # An intervening edit followed by a separate restoration is still a different exact version.
        self.edit(doc, doc['data']['title'])
        self.assertEqual(self.settle(doc, pin, inspect_only=True), 'conflict')

    def test_changed_proposal_bytes_and_same_id_reuse_do_not_authorize_another_record(self):
        doc = self.bound_doc()
        pin = self.prepare(doc)['sha256']
        self.assertEqual(self.settle(doc, pin), 'applied')
        replaced = self.bound_doc(proposal_id=doc['proposal_id'])
        self.path(doc).write_text(json.dumps(replaced))
        new_pin = proposals.validate(doc['proposal_id'])['sha256']
        self.assertNotEqual(pin, new_pin)
        self.assertEqual(self.settle(doc, pin), 'conflict')
        self.assertEqual(self.settle(doc, new_pin), 'conflict')
        self.assertIsNone(self.current(replaced))
        self.assertEqual(self.current(doc)['record']['data'], doc['data'])

    def test_copied_store_or_other_workspace_never_inherits_apply_authority(self):
        import shutil
        doc = self.bound_doc()
        pin = self.prepare(doc)['sha256']
        other = self.bind('other', uid())
        self.assertEqual(self.settle(doc, pin, cwd=other.root), 'conflict')
        clone = self.bind('copied-project', self.project_id)
        clone.path.parent.mkdir(mode=0o700)
        shutil.copy2(self.project.path, clone.path)
        self.assertEqual(self.settle(doc, pin, cwd=clone.root), 'conflict')
        self.assertFalse(clone.inventory()['items'])
        self.assertFalse(other.inventory()['items'])

    def test_normal_profile_and_home_capture_restrictions_and_transactional_plan_dependency(self):
        with self.assertRaises(ValueError):
            self.prepare(self.bound_doc(nexus=True))  # Ordinary capture belongs to the active destination.
        invalid = [self.bound_doc(kind='profile', data={'body': 'Not Home'}, record_id=profile_id(self.project_id)),
                   self.bound_doc(kind='plan', data={'task_id': uid(), 'steps': ['Inspect'], 'state': 'approved',
                                                     'completion_check': 'Task must exist'})]
        for doc in invalid:
            pin = self.prepare(doc)['sha256']
            self.assertEqual(self.settle(doc, pin), 'conflict')
            self.assertEqual(self.settle(doc, pin, inspect_only=True), 'unknown')
        self.assertFalse(self.project.inventory()['items'])
        self.assertFalse(self.nexus.inventory()['items'])
        profile = self.bound_doc(nexus=True, kind='profile', data={'body': 'Explicit owner-stated fact'},
                                 record_id=profile_id(self.nexus.project_id))
        pin = self.prepare(profile)['sha256']
        self.assertEqual(self.settle(profile, pin), 'applied')
        self.assertEqual(self.nexus.lookup(profile['record_id'], self.nexus.inventory()['token'])['record']['data'],
                         profile['data'])
        self.assertFalse(self.project.inventory()['items'])

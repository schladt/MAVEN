"""Address claims and reviewed branch merges; all bindings and replicas are disposable."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from tools.address_cli import main as address
from tools.address_registry import MACHINES, SLUG_MAP, enroll_machine, registry_id, stored_slug
from tools.home import save_home
from tools.memory.boundary import save_private
from tools.reconcile import apply_review, local_write, select_project
from tools.reconcile_local import LocalStore


def uid():
    return str(uuid4())


def bind_home(folder, home_id, cohort):
    """Return (installation root for stored_slug, offline store for synthetic reviews)."""
    installation, nexus = folder / 'installation', folder / 'nexus'
    installation.mkdir(parents=True, mode=0o700)
    nexus.mkdir(mode=0o700)
    save_private(nexus, '.maven/project.json', {'schema': 2, 'root': str(nexus), 'project_id': home_id, **cohort})
    save_home(installation, root=nexus, project_id=home_id, **cohort, label='Fixture Home',
              consent={'origin': 'owner', 'excerpt': 'Use fixture Home.'})
    store = LocalStore(nexus, home_id)
    store.selection = select_project(installation, installation, use_home=True)
    return installation, store


class RegistryTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home_id = uid()
        self.cohort = dict(instance_id=uid(), recovery_epoch=uid())
        self.home, self.left = bind_home(self.root / 'left', self.home_id, self.cohort)

    def test_missing_binding_never_uses_another_home(self):
        unconfigured = self.root / 'unconfigured'
        unconfigured.mkdir()
        with self.assertRaisesRegex(ValueError, 'Home is not configured'):
            stored_slug(unconfigured, uid(), 'Alpha')
        self.assertFalse(self.left.inventory(entity_type=SLUG_MAP)['items'])

    def fork(self):
        return bind_home(self.root / 'right', self.home_id, self.cohort)

    @staticmethod
    def write(store, data, key=None):
        return local_write(store, store.inventory()['token'], 'entity', data, 'Owner fixture change', record_id=key)

    def review(self, right, key, take, data=None):
        choice = {'id': key, 'take': take, 'reason': 'Resolve fixture branches'}
        if data is not None:
            choice.update(kind='entity', data=data)
        return apply_review(self.left, right, [choice], self.left.inventory()['token'], right.inventory()['token'])

    def test_persistent_collision_rename_and_unrelated_data(self):
        p, q = uid(), uid()
        other = self.write(self.left, {'type': 'project', 'name': 'Unrelated'})['id']
        self.assertEqual(stored_slug(self.home, p, 'Nexus'), 'nexus')
        token = self.left.inventory()['token']
        self.assertEqual(stored_slug(self.home, p, 'Changed project label'), 'nexus')
        self.assertEqual(self.left.inventory()['token'], token)
        colliding = stored_slug(self.home, q, 'Nexus')
        self.assertNotEqual(colliding, 'nexus')
        with self.assertRaisesRegex(ValueError, 'belongs to another'):
            stored_slug(self.home, p, 'Ignored', rename=colliding)
        stored_slug(self.home, p, 'Ignored', rename='alpha')
        self.assertEqual(stored_slug(self.home, p, 'Nexus'), 'alpha')
        self.assertEqual(stored_slug(self.home, q, 'Anything'), colliding)
        self.assertEqual(self.left.lookup(other, self.left.inventory()['token'])['record']['data']['name'], 'Unrelated')

    def test_cli_worker_cannot_enroll_and_leader_changes_require_the_exact_holder(self):
        def run(*args):
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                code = address(args)
                return code, json.loads(out.getvalue() or err.getvalue())

        with patch.dict(os.environ, MAVEN_HOME=str(self.home), MAVEN_ROLE='worker'):
            code, error = run('enroll', '--machine', 'fixture', '--nickname', 'lab')
            self.assertEqual((code, error['error']), (2, 'worker_read_only'))
            self.assertFalse(self.left.inventory(entity_type=MACHINES)['items'])
        with patch.dict(os.environ, MAVEN_HOME=str(self.home), MAVEN_ROLE='leader'):
            old, new = uid(), uid()
            seat = ('--machine', 'fixture', '--project', self.home_id, '--cwd', self.left.selection['root'])
            self.assertTrue(run('enroll', '--machine', 'fixture', '--nickname', 'lab')[1]['changed'])
            self.assertEqual(run('register-leader', *seat, '--session', old)[1]['status'], 'registered')
            self.assertEqual(run('register-leader', *seat, '--session', new)[1]['leader_session_id'], old)
            self.assertEqual(run('handover', *seat, '--session', uid(), '--to', new)[0], 2)
            self.assertEqual(run('handover', *seat, '--session', old, '--to', new)[1]['session_id'], new)
            routes = self.root / 'routes.json'
            routes.write_text('{"fixture":"self","remote-core":"LAB"}')
            expected = {'routes': {'fixture': 'self', 'remote-core': 'LAB'}}
            self.assertEqual(run('routes', '--observer', 'fixture', '--file', str(routes)), (0, expected))
            self.assertEqual(run('routes', '--observer', 'fixture'), (0, expected))

    def test_enrollment_is_local_idempotent_and_preserves_other_mappings(self):
        result = enroll_machine(self.home, 'fixture-box', 'box')
        self.assertTrue(result['changed'])
        self.assertFalse(enroll_machine(self.home, 'fixture-box', 'box')['changed'])
        self.assertTrue(enroll_machine(self.home, 'fixture-lab', 'lab')['changed'])
        for key, nickname in [('fixture-new', 'box'), ('fixture-box', 'new')]:
            with self.assertRaises(ValueError):
                enroll_machine(self.home, key, nickname)
        latest = self.left.inventory()
        rows = self.left.read([result['id']], latest['token'], include_history=False)
        self.assertEqual(rows[0]['record']['data']['machines'],
                         {'fixture-box': {'nickname': 'box'}, 'fixture-lab': {'nickname': 'lab'}})

    def test_invalid_directory_does_not_replace_a_good_one(self):
        m = {'type': MACHINES, 'name': 'Machines', 'machines': {'dev-1': {'nickname': 'abc', 'hints': {'label': 'Lab'}}}}
        key = self.write(self.left, m)['id']
        before = self.left.inventory()['token']
        for entry in ({'dev 2': {'nickname': 'def'}}, {'dev-2': {'nickname': 'ABC'}},
                      {'dev-2': {'nickname': 'abc'}}, {'dev-2': {'nickname': 'def', 'hints': {'label': 12}}}):
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                self.write(self.left, {**m, 'machines': m['machines'] | entry}, key)
        with self.assertRaisesRegex(ValueError, 'already exists'):
            self.write(self.left, m)
        with self.assertRaisesRegex(ValueError, 'reserved'):
            self.write(self.left, m, uid())
        self.assertEqual(self.left.lookup(key, before)['record']['data'], m)

    def test_directory_merge_rejects_duplicate_nickname_before_changing_either_store(self):
        _, right = self.fork()
        m = {'type': MACHINES, 'name': 'Machines', 'machines': {'dev-1': {'nickname': 'abc'}}}
        key = self.write(self.left, m)['id']
        r = {'dev-2': {'nickname': 'abc'}}
        self.write(right, {**m, 'machines': r})
        before = right.inventory()['token']
        with self.assertRaisesRegex(ValueError, 'unique'):
            self.review(right, key, 'merge', {**m, 'machines': m['machines'] | r})
        self.assertEqual(right.lookup(key, before)['record']['data']['machines'], r)
        self.write(right, {**m, 'machines': {'dev-2': {'nickname': 'def'}}}, key)
        merged = {**m, 'machines': m['machines'] | {'dev-2': {'nickname': 'def'}}}
        self.review(right, key, 'merge', merged)
        self.assertEqual(self.left.lookup(key, self.left.inventory()['token'])['record']['data'], merged)

    def test_slug_merge_cannot_discard_or_remap_offline_claim(self):
        other_home, right = self.fork()
        p, q = uid(), uid()
        stored_slug(self.home, p, 'Alpha')
        stored_slug(other_home, q, 'Beta')
        key = registry_id(self.home_id, SLUG_MAP)
        data = {'type': SLUG_MAP, 'name': 'Project slugs', 'projects': {p: 'alpha', q: 'beta'}}
        before = right.inventory()['token']
        for take, changes in [('local', None), ('cloud', None), ('merge', {p: 'alpha', q: 'gamma'}),
                              ('merge', {p: 'alpha', q: 'alpha'})]:
            with self.subTest(take=take, changes=changes), self.assertRaises(ValueError):
                self.review(right, key, take, {**data, 'projects': changes} if changes else None)
        self.assertEqual(right.lookup(key, before)['record']['data']['projects'], {q: 'beta'})
        self.review(right, key, 'merge', data)
        self.assertEqual(stored_slug(other_home, p, 'Other'), 'alpha')
        self.assertEqual(stored_slug(self.home, q, 'Other'), 'beta')
        stored_slug(self.home, q, 'Other', rename='gamma')
        self.review(right, key, 'local')
        self.assertEqual(stored_slug(other_home, q, 'Other'), 'gamma')

    def test_conflicting_values_for_same_project_require_explicit_resolution(self):
        other_home, right = self.fork()
        project = uid()
        stored_slug(self.home, project, 'Alpha')
        stored_slug(other_home, project, 'Beta')
        key = registry_id(self.home_id, SLUG_MAP)
        with self.assertRaisesRegex(ValueError, 'conflicting'):
            self.review(right, key, 'local')
        self.assertEqual(stored_slug(other_home, project, 'Ignored'), 'beta')
        stored_slug(other_home, project, 'Ignored', rename='alpha')
        self.review(right, key, 'local')
        self.assertEqual(stored_slug(other_home, project, 'Ignored'), 'alpha')

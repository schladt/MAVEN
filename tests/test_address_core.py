"""Synthetic address arithmetic and machine-local assignment lifecycle; no sessions are launched."""
from concurrent.futures import ProcessPoolExecutor
from contextlib import redirect_stdout
import io
import json
import multiprocessing
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import UUID

from tools.address_cli import main
from tools.address_local import assign_role, handover, read_routes, register_leader, save_routes, worker_number, worker_state
from tools.address_names import canonical_name, grant_matches, occupied_workers, project_slug, validate_callsign


def uid(n):
    return str(UUID(int=n))


def _claim(inputs):
    root, n, register = inputs
    op = assign_role if register else worker_number
    return op(root, 'synthetic-machine', uid(1), uid(n), occupied=set())


class AddressNames(unittest.TestCase):
    def test_official_examples_and_collisions(self):
        for label, expected in [('maven-code', 'mcode'), ('pairsoft', 'prsft'), ('ecobee-genie-2026', 'eg2026'),
                                ('Nexus', 'nexus'), ('STG', 'stg'), ('US LTN', 'us-ltn'),
                                ('Long-Multisegmented', 'lmltsgm'), ('aeiouaeiou', 'a')]:
            self.assertEqual(project_slug(label, uid(1)), expected)
        allocated = set()
        for n in range(1, 46):
            candidate = project_slug('Nexus', uid(1 + 36 * n), allocated)
            self.assertNotIn(candidate, allocated)
            self.assertEqual(project_slug('Nexus', uid(1 + 36 * n), allocated), candidate)
            self.assertRegex(candidate, r'^[a-z0-9-]{1,7}$')
            allocated.add(candidate)
        self.assertRegex(project_slug('!?!', uid(52)), r'^[a-z0-9]{1,7}$')

    def test_limit_and_exact_grant(self):
        self.assertEqual(canonical_name('prsft', 'gen', 42), 'prsft-gen-worker-42')
        full = canonical_name('abcdefg', 'abcde', 999)
        self.assertEqual(len(full), 24)
        self.assertTrue(grant_matches(full, full))
        for actual in [full[:-1], full + '-002', None]:
            self.assertFalse(grant_matches(full, actual))
        with self.assertRaises(ValueError):
            validate_callsign(full + 'x')
        for args in [('mavencode','mac',3), ('foo','ab',None), ('foo','ABC',None), ('foo','mac',1000), ('foo','mac',True)]:
            with self.assertRaises(ValueError):
                canonical_name(*args)

    def test_cli_is_local_and_preview_is_read_only(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, MAVEN_HOME=tmp):
            for argv, expected in [(['slug','--project',uid(4),'--label','pairsoft'], {'slug':'prsft','stored':False}),
                                   (['name','--slug','mcode','--machine','mac','--worker','42','--granted','mcode-mac-worker-42-002'],
                                    {'name':'mcode-mac-worker-42','canonical':False})]:
                out = io.StringIO()
                with redirect_stdout(out):
                    self.assertEqual(main(argv), 0)
                self.assertEqual(json.loads(out.getvalue()), expected)
            self.assertEqual(list(Path(tmp).iterdir()), [])


class LocalAssignments(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.key = (self.home, 'synthetic-machine', uid(1))

    def test_two_process_allocations_and_retry(self):
        ctx = multiprocessing.get_context('spawn')
        with ProcessPoolExecutor(2, mp_context=ctx) as pool:
            nums = list(pool.map(_claim, [(self.home, n, False) for n in (11, 12)]))
            self.assertEqual(set(nums), {1,2})
            self.assertEqual(list(pool.map(_claim, [(self.home, n, False) for n in (12,11)])), nums[::-1])

    def test_one_local_leader_resume_and_explicit_handover(self):
        with ProcessPoolExecutor(2, mp_context=multiprocessing.get_context('spawn')) as pool:
            pair = list(pool.map(_claim, [(self.home, n, True) for n in (31,32)]))
        self.assertCountEqual([r['role'] for r in pair], ['leader','worker'])
        current, second = sorted(zip((uid(31),uid(32)), pair), key=lambda v:v[1]['role'])
        self.assertEqual(assign_role(*self.key,current[0],occupied=[]), current[1])
        with self.assertRaisesRegex(ValueError,'leader changed'):
            handover(*self.key,uid(999),second[0])
        handover(*self.key,current[0],second[0])
        self.assertEqual(assign_role(*self.key,second[0],occupied=[])['role'], 'leader')
        self.assertEqual(assign_role(*self.key,current[0],occupied=[])['role'], 'worker')

    def test_interactive_registration_never_displaces_or_reserves_a_worker(self):
        self.assertEqual(register_leader(*self.key, uid(1))['status'], 'registered')
        self.assertEqual(register_leader(*self.key, uid(1))['session_id'], uid(1))
        second = register_leader(*self.key, uid(2))
        self.assertEqual((second['status'], second['leader_session_id']), ('occupied', uid(1)))
        self.assertEqual(worker_number(*self.key, uid(3), occupied=[]), 1)
        handover(*self.key, uid(1), uid(2))
        self.assertEqual(register_leader(*self.key, uid(1))['leader_session_id'], uid(2))

    def test_closed_only_reuse_and_reservations(self):
        taken = occupied_workers('nexus','mac', ['nexus-mac-worker-1','nexus-gen-worker-3','nexus-mac-worker-3-002'])
        self.assertEqual(taken, {1})
        for n, state in [(2,'resumable'), (3,'incomplete'), (4,'active')]:
            self.assertEqual(worker_number(*self.key, uid(n), session=uid(100+n), occupied=taken), n)
            worker_state(*self.key,uid(n),uid(100+n),state)
        self.assertEqual(worker_number(*self.key,uid(3),session=uid(103),occupied=taken),3)
        with self.assertRaises(ValueError):
            worker_state(*self.key,uid(2),uid(999),'closed')
        worker_state(*self.key,uid(2),uid(102),'closed')
        self.assertEqual(worker_number(*self.key,uid(5),occupied={1,2}),5)
        self.assertEqual(worker_number(*self.key,uid(6),occupied={1}),2)
        with self.assertRaisesRegex(ValueError,'closed'):
            worker_number(*self.key,uid(2),session=uid(102),occupied=[])
        with self.assertRaisesRegex(ValueError,'closed'):
            worker_state(*self.key,uid(2),uid(102),'active')
        worker_state(*self.key,uid(2),uid(102),'closed')  # stale repeat cannot release the new holder
        self.assertEqual(worker_number(*self.key,uid(7),occupied={1}),6)

    def test_exhaustion_never_wraps_across_unclosed_assignments(self):
        self.assertEqual(worker_number(*self.key,uid(22),occupied=range(1,999)),999)
        with self.assertRaisesRegex(ValueError,'all 999'):
            worker_number(*self.key,uid(23),occupied=range(1,999))
        self.assertEqual(worker_number(*self.key,uid(23),occupied=range(2,999)),1)
        self.assertEqual(worker_number(self.home,'other-machine',uid(1),uid(22),occupied=[]),1)

    def test_observer_route_persistence_rejects_a_duplicate_alias_without_overwrite(self):
        initial = {'box-a': 'self', 'box-b': 'GEN'}
        save_routes(self.home, 'box-a', initial)
        save_routes(self.home, 'box-b', {'box-b':'self'})
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            save_routes(self.home, 'box-a', {**initial, 'box-c':'gen'})
        self.assertEqual(read_routes(self.home, 'box-a'), initial)
        self.assertEqual(read_routes(self.home, 'box-b'), {'box-b':'self'})

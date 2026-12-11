"""Pure synthetic address observations; never contact a collective or Herdr."""
from copy import deepcopy
import unittest
from uuid import UUID

from tools.address_resolve import resolve


def uid(n):
    return str(UUID(int=n))


def fixture():
    hello = dict(project_id=uid(1), session_id=uid(2), observed_at=96)
    return dict(
        now=100, ttl=5, observer=dict(machine_id='box-a', profile='work'),
        target=dict(machine_id='box-a', profile='work', project_id=uid(1), session_id=uid(2),
                    canonical_name='demo-a', cwd='/demo'),
        routes={'box-a': 'self', 'box-b': 'lab'},
        collective=[dict(machine_id='box-a', profile='work', callsign='demo-a', cwd='/demo',
                         observed_at=99, hello=dict(hello), online=True)],
        terminals=[dict(machine_id='box-a', terminal_id='t3p', name=None, observed_at=99,
                        hello=dict(hello), online=True)])


class AddressResolveTests(unittest.TestCase):
    def assert_route(self, s, transport, address):
        result = resolve(s)
        self.assertEqual((result['status'], result['transport'], result['address'],
                          result['destination_project_id'], result['freshness']),
                         ('resolved', transport, address, uid(1), 'fresh'))
        self.assertTrue(result['reason'])

    def assert_closed(self, s, status, freshness='unknown'):
        result = resolve(s)
        self.assertEqual((result['status'], result['address'], result['transport'],
                          result['destination_project_id'], result['freshness']),
                         (status, None, None, uid(1), freshness))
        self.assertTrue(result['reason'])

    def test_collective_preferred_without_mutating_snapshot(self):
        s = fixture()
        before = deepcopy(s)
        self.assert_route(s, 'collective', 'demo-a')
        self.assertEqual(s, before)

    def test_ineligible_collective_falls_back(self):
        for change in (dict(profile='other'), dict(online=False), dict(machine_id='box-b'),
                       dict(hello=dict(project_id=uid(99), session_id=uid(2), observed_at=97))):
            with self.subTest(change=change):
                s = fixture()
                s['collective'][0].update(change)
                self.assert_route(s, 'herdr', 't3p')
        s = fixture()
        s['observer']['profile'] = 'other'
        self.assert_route(s, 'herdr', 't3p')

    def test_remote_machine_requires_its_own_route(self):
        s = fixture()
        for obj in (s['target'], s['terminals'][0], s['collective'][0]):
            obj['machine_id'] = 'box-b'
        self.assert_route(s, 'herdr', 'lab/t3p')
        del s['routes']['box-b']
        self.assert_closed(s, 'no-route')

    def test_ambiguous_collective_can_only_fall_back(self):
        for bound in (True, False):
            with self.subTest(bound=bound):
                s = fixture()
                if not bound:
                    del s['collective'][0]['hello']
                s['collective'].append(dict(s['collective'][0], callsign='Raven'))
                self.assert_route(s, 'herdr', 't3p')
                self.assertIn('ambiguous', resolve(s)['reason'])
                s['terminals'].clear()
                self.assert_closed(s, 'ambiguous', 'fresh')

    def test_one_cwd_match_is_not_proof(self):
        s = fixture()
        s['terminals'].clear()
        del s['collective'][0]['hello']
        self.assert_closed(s, 'unknown')

    def test_distinct_sessions_can_share_name_and_cwd(self):
        s = fixture()
        wrong = dict(project_id=uid(1), session_id=uid(8), observed_at=96)
        s['collective'][0]['hello'] = wrong
        good = s['terminals'][0]
        s['terminals'].append(dict(good, terminal_id='t3q', hello=wrong))
        self.assert_route(s, 'herdr', 't3p')
        del s['terminals'][0]
        self.assert_closed(s, 'unknown')

    def test_multiple_verified_terminals_are_not_guessed(self):
        s = fixture()
        s['collective'].clear()
        s['terminals'].append(dict(s['terminals'][0], terminal_id='t4'))
        self.assert_closed(s, 'ambiguous', 'fresh')

    def test_collective_name_must_match_even_with_verified_session(self):
        s = fixture()
        for name in ('demo-', 'demo-a-002', 'Demo-A', 'old-name'):
            with self.subTest(name=name):
                s['collective'][0]['callsign'] = name
                self.assert_route(s, 'herdr', 't3p')
                self.assertIn('callsign', resolve(s)['reason'])
        del s['terminals'][0]['name']
        self.assert_route(s, 'herdr', 't3p')
        s['terminals'].clear()
        self.assert_closed(s, 'unknown')
        s['target']['alias'] = 'old-name'
        self.assert_route(s, 'collective', 'old-name')

    def test_invalid_requested_callsign_is_rejected(self):
        for name in ('a' * 25, 'demo/a', '-demo'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                s = fixture()
                s['target']['canonical_name'] = name
                resolve(s)

    def test_old_hello_is_not_refreshed_by_listing(self):
        s = fixture()
        s['collective'].clear()
        hello = s['terminals'][0]['hello']
        hello['observed_at'] = 95
        self.assert_route(s, 'herdr', 't3p')
        hello['observed_at'] = 94
        self.assert_closed(s, 'stale', 'stale')

    def test_newest_terminal_state_wins_even_if_older_proof_not_expired(self):
        s = fixture()
        s['collective'].clear()
        old = s['terminals'][0]
        for latest, status, freshness in (
            (dict(old, observed_at=100, online=False), 'offline', 'fresh'),
            (dict(old, observed_at=100, hello=dict(old['hello'], session_id=uid(6))), 'unknown', 'unknown'),
            (dict(machine_id='box-a', terminal_id='t3p', observed_at=100, online=False), 'unknown', 'unknown'),
            (dict(old, online=False), 'ambiguous', 'fresh'),
        ):
            for rows in ([old, latest], [latest, old]):
                with self.subTest(rows=rows):
                    s['terminals'] = rows
                    self.assert_closed(s, status, freshness)

    def test_routes_have_a_single_local_meaning(self):
        for routes in ({}, {'box-a': 'lab'}, {'box-a': 'self', 'box-b': 'SELF'},
                       {'box-a': 'self', 'box-b': 'lab', 'box-c': 'Lab'},
                       {'box-a': 'self', 'box-b': 'lab/t1'}, {'box a': 'self'}):
            with self.subTest(routes=routes), self.assertRaises(ValueError):
                resolve(dict(fixture(), routes=routes))

    def test_invalid_clock_or_identity_is_not_routable(self):
        for field, value in (('ttl', -1), ('now', float('nan')), ('now', True), ('now', 95)):
            with self.subTest(field=field), self.assertRaises(ValueError):
                resolve(dict(fixture(), **{field: value}))
        s = fixture()
        s['target']['session_id'] = 'not-a-uuid'
        with self.assertRaises(ValueError):
            resolve(s)
        s = fixture()
        s['terminals'][0]['hello']['observed_at'] = 100
        with self.assertRaises(ValueError):
            resolve(s)

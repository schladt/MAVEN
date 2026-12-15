"""Disposable native CLI captures and private verifier readbacks. Never use a provider."""
import argparse
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from tools import fleet_catalog as catalog, fleet_dispatch
from tools.uninstall.common import save_private


NOW = 1800000000
PIN = sha256(b'offline identity').hexdigest()


def limit(name, fraction=.8, **scope):
    return dict(scope=dict(windowId=name, **scope), amount=dict(remainingFraction=fraction),
                window=dict(resetsAt=(NOW + 1800) * 1000))


def trial(pool):
    other = 'ultra-partner' if pool == 'ultra-gemini' else 'ultra-gemini'
    def sample(at, left):
        return {'at': at, 'credits': 100, 'pilot': {'monthly': {'remaining': .4, 'reset': NOW + 500}},
                pool: {k: dict(remaining=left, reset=NOW + 100) for k in ('5h', 'weekly')},
                other: {k: dict(remaining=1) for k in ('5h', 'weekly')}}
    return dict(before=sample(NOW - 100, .75), after=sample(NOW - 50, .7), api=False, exclusive=True)


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.seat = dict(machine_id='machine', project_id=str(uuid4()), profile='default', cwd=str(self.home))
        self.enterContext(patch.object(fleet_dispatch, '_leader', return_value=self.seat))
        self.enterContext(patch.object(catalog, 'instance_home', return_value=self.home))
        self.enterContext(patch.object(catalog, 'worker_path', return_value=str(self.home)))
        self.clock = self.enterContext(patch.object(catalog.time, 'time', return_value=NOW))
        self.parser = argparse.ArgumentParser()
        catalog.register(self.parser.add_subparsers(dest='command'))
        for name in ('omp', 'agy'):
            path = self.home / name
            path.write_text('#!/bin/sh\nexit 1\n')
            path.chmod(0o700)
        self.preset = dict(id='review', account='personal', receipt=str(self.home / 'readback'), keywords=['review'])
        self.enrollment = dict(scope=self.seat, presets=[self.preset])
        self.limits = [limit('5h'), limit('7d'), limit('7d', .5, tier='fable')]
        self.capture = dict(scope=self.seat, cli=catalog._cli('omp'), harness='omp', observed_at=NOW,
                            models={'models': [dict(provider='anthropic', id='fable', thinking=['high', 'low']),
                                               dict(provider='apple', id='local', thinking=None)]},
                            usage={'reports': [dict(provider='anthropic', metadata=dict(account_sha256=PIN),
                                                    limits=self.limits, fetchedAt=NOW * 1000)]})
        self.receipt = dict(route=dict(scope=self.seat, cli=self.capture['cli'], harness='omp', version='19.6.0',
                                       model='anthropic/fable', provider='anthropic', pool='direct', effort='high'),
                            account_sha256=PIN, plan_tier='Pro', permission='allowed', billing='subscription-only',
                            expires_at=NOW + 600, lifecycle=dict(session_id=str(uuid4()), evidence_sha256='a' * 64,
                                                                 review_sha256='b' * 64, verdict='complete'))

    def cli(self, action, *args):
        parsed = self.parser.parse_args(['catalog', action, '--cwd', str(self.home), '--session', 'test', *args])
        return parsed.run(parsed)

    def refresh(self):
        path = self.home / 'capture'
        save_private(path, self.capture)
        return self.cli('refresh', '--harness', self.capture['harness'], '--input-file', str(path))

    def enroll(self):
        save_private(self.preset['receipt'], self.receipt)
        save_private(self.home / 'enroll', self.enrollment)
        return self.cli('import', '--input-file', str(self.home / 'enroll'))['pins']

    def choices(self, title='Independent review', *, allow_auto=None):
        return catalog.choices(self.home, self.seat, title, '', allow_auto=allow_auto)

    def worker(self, route):
        return dict(machine='machine', home=str(self.home), project_id=self.seat['project_id'],
                    profile='default', cwd=str(self.home), route=route)

    def agy(self):
        self.capture.update(harness='agy', cli=catalog._cli('agy'), account_sha256=PIN,
                            models='neon\tNeon\nclaude\tPartner\n', usage={'command': {'data': {'groups': [
                                {'buckets': [dict(id='gemini-' + k, remaining_fraction=.8, reset_time=NOW + 300)
                                             for k in ('5h', 'weekly')]},
                                {'buckets': [dict(id='3p-' + k, remaining_fraction=1) for k in ('5h', 'weekly')]}]}}})
        self.receipt['route'].update(harness='agy', cli=self.capture['cli'], version='1.5.31', model='neon',
                                     provider='google', pool='ultra-gemini')
        self.receipt.update(plan_tier='Ultra', metering=trial('ultra-gemini'), useG1Credits=False)

    def test_explicit_cli_refresh_uses_completion_time_and_discards_metadata(self):
        exe = self.home / 'omp'
        exe.write_text('''#!/bin/sh
case "$*" in
  "models ls --json --no-extensions") /bin/cat models ;;
  "usage --json --no-extensions") /bin/cat usage ;;
  *) exit 2 ;;
esac
''')
        self.capture['usage']['reports'][0]['metadata'] = {'orgId': 'synthetic-unit', 'accountId': 'opaque-fixture'}
        for key in ('models', 'usage'):
            save_private(self.home / key, self.capture[key])
        self.clock.side_effect = [NOW]
        self.cli('refresh', '--harness', 'omp')
        self.clock.side_effect = None
        result = self.cli('show')
        inventory = result['inventory']['omp']
        self.assertEqual(inventory['models']['apple/local'], [None])
        self.assertEqual(inventory['usage']['anthropic'][0]['at'], NOW)
        self.assertNotIn('account_sha256', json.dumps(result))
        saved = next((self.home / 'runtime').rglob('omp.json')).read_text()
        self.assertNotIn('synthetic-unit', saved)
        self.assertIn(sha256(b'anthropic\0opaque-fixture\0\0synthetic-unit\0').hexdigest(), saved)
        self.assertEqual(result['options'], [])

    def test_qualified_manual_suggest_and_recheck(self):
        self.refresh()
        self.enroll()
        self.assertIsNone(self.choices('')['suggest'])
        offer = self.choices()
        self.assertEqual((offer['mode'], offer['auto'], offer['suggest']), ('manual', None, 'review'))
        route = offer['options'][0]['route']
        self.assertEqual((route['model'], route['effort']), ('anthropic/fable', 'high'))
        catalog.validate(self.home, self.seat, route)
        catalog.verify_omp_identity(self.home, self.worker(route), PIN)
        for account in (None, 'b' * 64):
            with self.assertRaises(ValueError):
                catalog.verify_omp_identity(self.home, self.worker(route), account)
        for key, value in [('effort', 'low'), ('profile', 'other'), ('executable', '/different'), ('pool', 'partner')]:
            with self.assertRaises(ValueError):
                catalog.validate(self.home, self.seat, {**route, key: value})
        self.enrollment['suggest'] = False
        self.receipt['route']['effort'] = 'max'
        self.enroll()
        self.assertFalse(self.choices()['options'][0]['eligible'])
        with self.assertRaises(ValueError):
            catalog.validate(self.home, self.seat, route)
        catalog.verify_worker(self.home, self.worker(route))
        (self.home / 'omp').write_text('changed binary')
        with self.assertRaises(ValueError):
            catalog.verify_worker(self.home, self.worker(route))

    def test_org_or_project_alone_is_not_a_serving_account(self):
        self.enroll()
        for metadata in ({'orgId': 'fixture'}, {'projectId': 'fixture'}, {'email': 'masked*'}, {'email': 'fixture@example.invalid'}):
            self.capture['usage']['reports'][0]['metadata'] = metadata
            self.refresh()
            self.assertFalse(self.choices()['options'][0]['eligible'])

    def test_reordered_approval_and_replaced_discovery_do_not_mutate_the_original_worker(self):
        self.refresh()
        self.preset['minimum'] = .1
        self.enrollment['presets'].append({**self.preset, 'id': 'other'})
        self.enrollment['auto'] = self.enroll()
        self.enroll()
        pin = catalog.auto_policy(self.home, self.seat)['pin']
        route = self.choices(allow_auto=pin)['options'][0]['route']
        self.enrollment['presets'].reverse()
        self.enroll()
        self.assertEqual(self.choices(allow_auto=pin)['mode'], 'manual')
        self.capture['usage']['reports'] = []
        self.refresh()
        with self.assertRaises(ValueError):
            catalog.validate(self.home, self.seat, route)
        catalog.verify_omp_identity(self.home, self.worker(route), PIN)
        with self.assertRaises(ValueError):
            catalog.verify_omp_identity(self.home, self.worker(route), 'f' * 64)

    def test_suggest_and_auto_match_literal_keywords_not_substrings(self):
        self.refresh()
        self.preset.update(minimum=.1, keywords=['go', 'ui', 'C++', 'node.js'])
        self.enrollment['presets'].insert(0, {**self.preset, 'id': 'default', 'keywords': []})
        self.enrollment['auto'] = self.enroll()
        self.enroll()
        pin = catalog.auto_policy(self.home, self.seat)['pin']
        for title, expected in [('Good build for nodeXjs', 'default'), ('Go: review', 'review'),
                                ('Improve the UI', 'review'), ('C++ migration', 'review'),
                                ('Test Node.js', 'review')]:
            with self.subTest(title=title):
                self.assertEqual(self.choices(title)['suggest'], expected)
                self.assertEqual(self.choices(title, allow_auto=pin)['auto'], expected)

    def test_quota_sublimits_and_account_collision(self):
        self.enroll()
        self.limits[-1]['amount']['remainingFraction'] = 0
        self.refresh()
        self.assertFalse(self.choices()['options'][0]['eligible'])
        self.limits.pop()
        self.refresh()
        item = self.choices()['options'][0]
        self.assertTrue(item['eligible'])
        self.assertIn('7d:fable unknown', item['reason'])
        self.capture['usage']['reports'].append(deepcopy(self.capture['usage']['reports'][0]))
        self.refresh()
        self.assertIn('ambiguous', self.choices()['options'][0]['reason'])

    def test_auto_fit_floor_freshness_and_live_handback(self):
        self.refresh()
        self.preset['minimum'] = .2
        self.enrollment['presets'].insert(0, {**self.preset, 'id': 'other', 'keywords': ['translate']})
        self.enrollment['auto'] = self.enroll()
        self.enroll()
        policy = catalog.auto_policy(self.home, self.seat)
        self.assertEqual([x['id'] for x in policy['options']], ['other', 'review'])
        self.assertEqual(self.choices()['mode'], 'manual')
        self.assertIsNone(self.choices(allow_auto='a' * 64)['auto'])
        offer = self.choices(allow_auto=policy['pin'])
        self.assertEqual((offer['mode'], offer['auto']), ('auto', 'review'))
        route = offer['options'][1]['route']
        catalog.validate(self.home, self.seat, route)
        for bad in (limit('7d', .01, tier='fable'), limit('7d', None, tier='fable'),
                    {**limit('7d', tier='fable'), 'window': {'resetsAt': NOW}}):
            self.limits[-1] = bad
            self.refresh()
            self.assertEqual(self.choices(allow_auto=policy['pin'])['mode'], 'manual')
            with self.assertRaises(ValueError):
                catalog.validate(self.home, self.seat, route)
        self.limits[-1] = limit('7d', tier='fable')
        self.refresh()
        self.clock.return_value = NOW + 301
        self.assertIsNone(self.choices(allow_auto=policy['pin'])['auto'])
        self.enrollment['presets'] = []
        self.enroll()
        self.clock.return_value = NOW + 90000
        catalog.verify_omp_identity(self.home, self.worker(route), PIN)

    def test_first_manual_route_needs_no_fabricated_lifecycle_and_cannot_auto(self):
        self.refresh()
        del self.receipt['lifecycle'], self.receipt['account_sha256']
        self.preset['minimum'] = .1
        self.enrollment['auto'] = self.enroll()
        self.enroll()
        policy = catalog.auto_policy(self.home, self.seat)
        self.assertFalse(policy['options'][0]['eligible'])
        offer = self.choices(allow_auto=policy['pin'])
        self.assertEqual(offer['mode'], 'manual')
        self.assertTrue(offer['options'][0]['eligible'])
        self.receipt['billing'] = 'unknown'
        with self.assertRaises(ValueError):
            self.enroll()

    def test_native_trial_can_launch_manually_but_not_automatically(self):
        self.agy()
        lifecycle = self.receipt.pop('lifecycle')
        self.receipt['status_model'] = 'Neon High'
        self.preset['minimum'] = .1
        self.refresh()
        self.enrollment['auto'] = self.enroll()
        self.enroll()
        policy = catalog.auto_policy(self.home, self.seat)
        self.assertFalse(policy['options'][0]['eligible'])
        offer = self.choices(allow_auto=policy['pin'])
        self.assertEqual((offer['mode'], offer['auto']), ('manual', None))
        option = offer['options'][0]
        self.assertTrue(option['eligible'])
        route = option['route']
        catalog.validate(self.home, self.seat, route)
        worker = self.worker(route)
        self.assertEqual(catalog.agy_status_model(self.home, worker), 'Neon High')
        catalog.verify_agy_identity(self.home, worker, PIN, 'Ultra')
        with self.assertRaises(ValueError):
            catalog.verify_agy_identity(self.home, worker, '0' * 64, 'Ultra')
        with self.assertRaises(ValueError):
            catalog.validate(self.home, self.seat, dict(route, proof=catalog.digest(['auto', route['proof']])))
        self.receipt['lifecycle'] = lifecycle
        self.enrollment['auto'] = self.enroll()
        self.enroll()
        pin = catalog.auto_policy(self.home, self.seat)['pin']
        self.assertEqual(self.choices(allow_auto=pin)['auto'], 'review')
        # Promotion must not invalidate the running manual worker.
        catalog.verify_agy_identity(self.home, worker, PIN, 'Ultra')

    def test_native_trial_refuses_unverified_first_launch_before_replacing_policy(self):
        self.agy()
        del self.receipt['lifecycle']
        with self.assertRaises(ValueError):
            self.enroll()
        self.refresh()
        self.enroll()
        original = self.receipt
        for change in (dict(account_sha256=None), dict(account_sha256='0' * 64), dict(permission='unknown'),
                       dict(billing='payg'), dict(useG1Credits=True), dict(metering=None),
                       dict(metering={**original['metering'], 'exclusive': False}), dict(expires_at=NOW)):
            with self.subTest(field=next(iter(change))):
                self.receipt = {**original, **change}
                with self.assertRaises(ValueError):
                    self.enroll()
                self.assertTrue(self.choices()['options'][0]['eligible'])
        self.receipt = original
        route = self.choices()['options'][0]['route']
        self.clock.return_value = NOW + 301
        with self.assertRaises(ValueError):
            self.enroll()
        with self.assertRaises(ValueError):
            catalog.validate(self.home, self.seat, route)
        self.capture.update(observed_at=NOW + 301, account_sha256='0' * 64)
        self.refresh()
        self.assertFalse(self.choices()['options'][0]['eligible'])
        with self.assertRaises(ValueError):
            self.enroll()

    def test_native_bootstrap_needs_both_live_windows_even_without_a_floor(self):
        self.agy()
        del self.receipt['lifecycle']
        windows = self.capture['usage']['command']['data']['groups'][0]['buckets']
        for value in (0, None):
            windows[0]['remaining_fraction'] = value
            self.refresh()
            with self.assertRaises(ValueError):
                self.enroll()
        windows.pop(0)
        self.refresh()
        with self.assertRaises(ValueError):
            self.enroll()

    def test_native_refresh_never_inherits_api_environment(self):
        self.agy()
        root = self.home / 'personal'
        (root / '.gemini/antigravity-cli').mkdir(parents=True, mode=0o700)
        exe = self.home / 'agy'
        exe.write_text('''#!/bin/sh
[ "$HOME" = "$PWD/personal" ] && [ -z "$GOOGLE_CLOUD_PROJECT$GEMINI_API_KEY$MAVEN_ROLE" ] || exit 1
case "$*" in
  "login --status") echo "fixture@example.invalid" ;;
  "models") /bin/cat models ;;
  "usage --json") /bin/cat usage ;;
  *) exit 2 ;;
esac
''')
        (self.home / 'models').write_text(self.capture['models'])
        save_private(self.home / 'usage', self.capture['usage'])
        with patch.dict(os.environ, HOME=str(root), GOOGLE_CLOUD_PROJECT='other', GEMINI_API_KEY='fake', MAVEN_ROLE='leader'):
            self.cli('refresh', '--harness', 'agy')
        result = self.cli('show')['inventory']['agy']
        self.assertEqual(result['usage']['ultra-gemini'][0]['meters']['5h']['remaining'], .8)
        self.assertIsNone(result['usage']['ultra-partner'][0]['meters']['weekly']['reset'])
        self.assertNotIn('example.invalid', next((self.home / 'runtime').rglob('agy.json')).read_text())

    def test_partner_is_separate_from_pilot_and_direct(self):
        self.agy()
        self.capture['usage']['command']['data']['groups'][0]['buckets'][0]['remaining_fraction'] = 0
        self.receipt['route'].update(model='claude', pool='ultra-partner')
        self.receipt['metering'] = trial('ultra-partner')
        self.refresh()
        self.enroll()
        option = self.choices()['options'][0]
        self.assertTrue(option['eligible'])
        self.assertIn('5h unknown', option['reason'])
        self.receipt['route']['pool'] = 'pilot'
        self.enroll()
        self.assertFalse(self.choices()['options'][0]['eligible'])

    def test_pilot_monthly_not_native_or_other_account(self):
        self.receipt['route'].update(provider='google-ai-ultra', model='google-ai-ultra/neon', pool='pilot')
        self.capture['models']['models'].append(dict(provider='google-ai-ultra', id='neon', thinking=['high']))
        self.capture['usage']['reports'].append(dict(provider='google-ai-ultra', metadata=dict(account_sha256=PIN),
                                                    limits=[limit('monthly', .41)]))
        self.refresh()
        self.enroll()
        option = self.choices()['options'][0]
        self.assertIn('monthly 41%', option['reason'])
        self.assertNotIn('5h', option['reason'])
        self.receipt['route']['pool'] = 'ultra-gemini'
        self.enroll()
        self.assertFalse(self.choices()['options'][0]['eligible'])

    def test_native_meter_alignment_and_identity(self):
        self.agy()
        self.receipt['status_model'] = 'Neon High'
        self.refresh()
        self.enroll()
        route = self.choices()['options'][0]['route']
        self.assertEqual(catalog.agy_status_model(self.home, self.worker(route)), 'Neon High')
        self.assertEqual(route['pool'], 'ultra-gemini')
        catalog.verify_agy_identity(self.home, self.worker(route), PIN, 'Ultra')
        for pin, tier in [(PIN, 'Pro'), ('a' * 64, 'Ultra')]:
            with self.assertRaises(ValueError):
                catalog.verify_agy_identity(self.home, self.worker(route), pin, tier)
        for bad in ('credits', 'concurrent', 'rounded', 'reset', 'partner', 'pilot', 'wrong-model', 'overage', 'api'):
            with self.subTest(bad):
                self.agy()
                run = self.receipt['metering']
                after = run['after']
                if bad == 'credits':
                    after['credits'] -= 1
                elif bad == 'concurrent':
                    run['exclusive'] = False
                elif bad == 'rounded':
                    after['ultra-gemini']['5h']['remaining'] = .75
                elif bad == 'reset':
                    after['ultra-gemini']['weekly']['reset'] += 10
                elif bad == 'partner':
                    after['ultra-partner']['weekly']['remaining'] = .7
                elif bad == 'pilot':
                    after['pilot']['monthly']['remaining'] = .2
                elif bad == 'wrong-model':
                    self.receipt['route']['model'] = 'claude'
                elif bad == 'overage':
                    self.receipt['useG1Credits'] = True
                else:
                    run['api'] = True
                self.enroll()
                self.assertFalse(self.choices()['options'][0]['eligible'])

    def test_reject_wrong_scope_unreviewed_and_ambiguous_alias(self):
        self.receipt['lifecycle']['verdict'] = 'blocked'
        with self.assertRaises(ValueError):
            self.enroll()
        self.receipt['lifecycle']['verdict'] = 'complete'
        other = self.home / 'second'
        save_private(other, dict(self.receipt, account_sha256='c' * 64))
        self.enrollment['presets'].append(dict(self.preset, id='second', receipt=str(other)))
        with self.assertRaises(ValueError):
            self.enroll()
        self.capture['scope'] = dict(self.seat, machine_id='elsewhere')
        with self.assertRaises(ValueError):
            self.refresh()

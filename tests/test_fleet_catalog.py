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
        self.preset = dict(id='review', account='personal', receipt=str(self.home / 'readback'))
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

    def choices(self, title='Independent review'):
        return catalog.choices(self.home, self.seat, title, '')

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
        self.assertEqual([o['route']['effort'] for o in result['options'] if o['eligible']], ['high', 'low'])
        local = next(o for o in result['options'] if o['model'] == 'apple/local')
        self.assertFalse(local['eligible'])
        self.assertIn('on-device', local['reason'])

    def test_qualified_manual_recheck(self):
        self.refresh()
        self.enroll()
        offer = self.choices()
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
            self.assertFalse(any(o['eligible'] for o in self.choices()['options']))

    def test_legacy_worker_and_imported_preferences_do_not_select_new_work(self):
        self.refresh()
        self.preset.update(minimum=.1, keywords=['review'])
        self.enrollment['presets'].insert(0, {**self.preset, 'id': 'other', 'keywords': ['translate']})
        self.enrollment['auto'] = self.enroll()
        self.enroll()
        offer = self.choices('translate')
        self.assertEqual(offer, self.choices('review'))
        self.assertFalse({'suggest', 'auto', 'mode'} & offer.keys())
        route = offer['options'][0]['route']
        directory = catalog._directory(self.home, self.seat)
        legacy = dict(route, proof=catalog.digest(['auto', route['proof']]))
        save_private(directory / (legacy['proof'] + '.json'), catalog.read_private(directory / (route['proof'] + '.json')))
        with self.assertRaises(ValueError):
            catalog.validate(self.home, self.seat, legacy)
        self.enrollment['presets'] = []
        self.enroll()
        self.capture['usage']['reports'] = []
        self.refresh()
        self.clock.return_value = NOW + 90000
        catalog.verify_omp_identity(self.home, self.worker(legacy), PIN)
        with self.assertRaises(ValueError):
            catalog.verify_omp_identity(self.home, self.worker(legacy), 'f' * 64)

    def test_all_subscription_variants_are_manual_and_only_selection_freezes(self):
        for provider, model, levels in [('openai-codex', 'first', ['low', 'high', 'xhigh']),
                                        ('openai-codex', 'second', None), ('google-ai-ultra', 'pilot', ['high']),
                                        ('other', 'unknown', ['low'])]:
            self.capture['models']['models'].append(dict(provider=provider, id=model, thinking=levels))
        for provider in ('openai-codex', 'google-ai-ultra', 'other'):
            self.capture['usage']['reports'].append(dict(provider=provider, metadata=dict(account_sha256=PIN), limits=[]))
        self.refresh()
        directory = catalog._directory(self.home, self.seat)
        offer = catalog.manual_choices(self.home, self.seat, 'omp')
        self.assertEqual(offer, catalog.choices(self.home, self.seat))
        routes = [o['route'] for o in offer['options'] if o['eligible']]
        other = next(o for o in offer['options'] if o['provider'] == 'other')
        self.assertFalse(other['eligible'])
        self.assertIsNone(other['pool'])
        self.assertIn('provider', other['reason'])
        self.assertEqual({(r['model'], r['effort']) for r in routes}, {
            ('anthropic/fable', 'low'), ('anthropic/fable', 'high'), ('google-ai-ultra/pilot', 'high'),
            ('openai-codex/first', 'low'), ('openai-codex/first', 'high'), ('openai-codex/first', 'xhigh'),
            ('openai-codex/second', None)})
        self.assertEqual({x.name for x in directory.iterdir()}, {'omp.json'})
        route = next(r for r in routes if r['provider'] == 'google-ai-ultra')
        self.assertEqual(route['pool'], 'pilot')
        self.assertNotIn(PIN, json.dumps(offer))
        self.assertIn('monthly unknown', next(o['reason'] for o in offer['options'] if o['route'] == route))
        catalog.validate(self.home, self.seat, route)
        self.assertEqual({x.name for x in directory.iterdir()}, {'omp.json', route['proof'] + '.json'})
        self.capture['usage']['reports'][2]['metadata']['account_sha256'] = 'c' * 64
        self.refresh()
        with self.assertRaises(ValueError):
            catalog.validate(self.home, self.seat, route)
        catalog.verify_omp_identity(self.home, self.worker(route), PIN)
        with self.assertRaises(ValueError):
            catalog.verify_omp_identity(self.home, self.worker(route), 'c' * 64)

    def test_discovery_only_on_manual_request_and_failure_isolated_per_harness(self):
        def acquire(home, seat, harness, cli):
            if harness == 'agy':
                raise ValueError('private details')
            return catalog._omp(self.capture['models'], self.capture['usage'], NOW), int(self.clock.return_value)

        with patch.object(catalog, '_acquire', side_effect=acquire) as probe:
            self.assertEqual(self.cli('show')['options'], [])
            probe.assert_not_called()
            offer = catalog.manual_choices(self.home, self.seat, 'omp')
            self.assertEqual([c.args[2] for c in probe.call_args_list], ['omp'])
            route = offer['options'][0]['route']
            catalog.validate(self.home, self.seat, route)
            self.receipt['route'].update(harness='agy', model='gemini-4-neon-high', provider='google',
                                         pool='ultra-gemini', cli=catalog._cli('agy'), version='1.5.31')
            self.receipt.update(plan_tier='Ultra', metering=trial('ultra-gemini'), useG1Credits=False)
            self.enroll()
            fresh = catalog.manual_choices(self.home, self.seat)
            self.assertEqual([c.args[2] for c in probe.call_args_list], ['omp', 'agy'])
            self.assertNotIn('private details', json.dumps(fresh))
            self.assertIn('agy', fresh['unavailable'])
            self.assertEqual(offer['options'], [o for o in fresh['options'] if o['harness'] == 'omp'])
            self.assertEqual(fresh['pin'], self.choices()['pin'])
            self.clock.return_value = NOW + 90000
            stale = self.choices()['options'][0]
            self.assertTrue(stale['refresh'])
            self.assertFalse(stale['eligible'])
            with self.assertRaises(ValueError):
                catalog.validate(self.home, self.seat, route)
            refreshed = catalog.manual_choices(self.home, self.seat, 'omp')
            self.assertEqual([c.args[2] for c in probe.call_args_list], ['omp', 'agy', 'omp'])
            self.assertEqual(route, refreshed['options'][0]['route'])
            self.assertIn('5h unknown', refreshed['options'][0]['reason'])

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
        self.assertFalse(any(o['eligible'] for o in self.choices()['options']))

    def test_quota_floor_blocks_even_when_discovery_offers_other_levels(self):
        self.refresh()
        self.preset['minimum'] = .2
        self.enroll()
        route = self.choices()['options'][0]['route']
        catalog.validate(self.home, self.seat, route)
        for bad in (limit('7d', .01, tier='fable'), limit('7d', None, tier='fable'),
                    {**limit('7d', tier='fable'), 'window': {'resetsAt': NOW}}):
            self.limits[-1] = bad
            self.refresh()
            self.assertEqual([x['route']['effort'] for x in self.choices()['options'] if x['eligible']], ['low'])
            with self.assertRaises(ValueError):
                catalog.validate(self.home, self.seat, route)
        self.limits[-1] = limit('7d', tier='fable')
        self.refresh()
        self.clock.return_value = NOW + 301
        self.assertFalse(self.choices()['options'][0]['eligible'])
        self.enrollment['presets'] = []
        self.enroll()
        self.clock.return_value = NOW + 90000
        catalog.verify_omp_identity(self.home, self.worker(route), PIN)

    def test_first_manual_route_needs_no_fabricated_lifecycle(self):
        self.refresh()
        del self.receipt['lifecycle'], self.receipt['account_sha256']
        self.preset['minimum'] = .1
        self.enroll()
        self.assertTrue(self.choices()['options'][0]['eligible'])
        self.receipt['billing'] = 'unknown'
        with self.assertRaises(ValueError):
            self.enroll()

    def test_native_trial_can_launch_manually(self):
        self.agy()
        lifecycle = self.receipt.pop('lifecycle')
        self.receipt['status_model'] = 'Neon High'
        self.preset['minimum'] = .1
        self.refresh()
        self.enroll()
        option = self.choices()['options'][0]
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
        self.enroll()
        catalog.verify_agy_identity(self.home, worker, PIN, 'Ultra')

    def test_native_siblings_require_matching_variant_label_account_and_proven_pool(self):
        self.agy()
        del self.receipt['lifecycle']
        self.receipt['route']['model'] = 'gemini-4-neon-high'
        self.receipt['status_model'] = 'Gemini 4 Neon (High)'
        self.capture['models'] = ('gemini-4-neon-high\tGemini 4 Neon (High)\n'
                                  'gemini-4-neon-low\tGemini 4 Neon (Low)\n'
                                  'gemini-4-neon-medium\tGemini 4 Neon (High)\n'
                                  'gemini-4-flash-low\tGemini 4 Flash (Low)\n'
                                  'claude-high\tClaude (High)\n')
        self.refresh()
        self.assertFalse(any(o['eligible'] for o in self.choices()['options']))
        self.enroll()
        options = self.choices()['options']
        self.assertEqual([o['route']['model'] for o in options if o['eligible']],
                         ['gemini-4-neon-high', 'gemini-4-neon-low'])
        self.assertIn('label', next(o['reason'] for o in options if o['model'] == 'gemini-4-neon-medium'))
        route = options[1]['route']
        self.assertEqual((route['pool'], route['effort']), ('ultra-gemini', 'low'))
        catalog.validate(self.home, self.seat, route)
        worker = self.worker(route)
        self.assertEqual(catalog.agy_status_model(self.home, worker), 'Gemini 4 Neon (Low)')
        self.capture['account_sha256'] = 'c' * 64
        self.refresh()
        self.assertFalse(any(o['eligible'] for o in self.choices()['options']))
        with self.assertRaises(ValueError):
            catalog.validate(self.home, self.seat, route)
        catalog.verify_agy_identity(self.home, worker, PIN, 'Ultra')

    def test_twenty_native_variants_live_offline_and_upgrade(self):
        self.agy()
        families = {'gemini-neon': 'Gemini Neon', 'gemini-flash': 'Gemini Flash', 'claude': 'Claude',
                    'gpt': 'GPT', 'other': 'Other'}
        models = {f'{stem}-{effort}': f'{label} ({effort.title()})'
                  for stem, label in families.items() for effort in ('low', 'medium', 'high', 'max')}
        self.capture['models'] = 'ID\tDisplay Name\n' + ''.join(
            f'{key}  {value}\r\n' if key.startswith('claude-') else f'{key}\t{value}\n'
            for key, value in models.items())
        self.assertEqual(self.refresh()['models'], 20)
        self.assertEqual(len(self.cli('show')['options']), 20)
        self.receipt['route']['model'] = 'gemini-neon-high'
        self.receipt['status_model'] = models['gemini-neon-high']
        self.enroll()
        rows = self.choices()['options']
        self.assertEqual({o['model'] for o in rows if o['eligible']},
                         {model for model in models if model.startswith('gemini-neon-')})
        for row in rows:
            if not row['eligible']:
                self.assertEqual(row['route'], {})
                self.assertIsNone(row['pool'])
                self.assertIsNone(row['account'])
                self.assertIn('trial', row['reason'])
        partner = self.capture['usage']['command']['data']['groups'][1]['buckets']
        for bucket in partner:
            bucket['reset_time'] = NOW + 300
        self.refresh()
        second = self.home / 'partner-readback'
        save_private(second, dict(self.receipt, route=dict(self.receipt['route'], model='claude-high',
                                                          pool='ultra-partner'), status_model=models['claude-high'],
                                  metering=trial('ultra-partner')))
        self.enrollment['presets'].append(dict(self.preset, id='partner', receipt=str(second)))
        self.enroll()
        offer = catalog.manual_choices(self.home, self.seat, 'agy')
        self.assertEqual(offer['options'], self.cli('show')['options'])
        rows = offer['options']
        self.assertEqual(len({o['id'] for o in rows}), 20)
        self.assertEqual({o['model'] for o in rows}, models.keys())
        routes = {o['model']: o['route'] for o in rows if o['eligible']}
        self.assertEqual(set(routes), {m for m in models if m.startswith(('gemini-neon-', 'claude-'))})
        for model, route in routes.items():
            self.assertEqual(route['pool'], 'ultra-partner' if model.startswith('claude-') else 'ultra-gemini')
            catalog.validate(self.home, self.seat, route)
            self.assertEqual(catalog.agy_status_model(self.home, self.worker(route)), models[model])
        (self.home / 'agy').write_text('upgraded CLI')
        with patch.object(catalog, '_acquire', return_value=(
                catalog._agy(self.capture['models'], self.capture['usage'], NOW, PIN), NOW)) as probe:
            upgraded = catalog.manual_choices(self.home, self.seat, 'agy')
            probe.assert_called_once()
        self.assertEqual(len(upgraded['options']), 20)
        self.assertFalse(any(o['eligible'] for o in upgraded['options']))
        self.assertIn('build', next(o['reason'] for o in upgraded['options'] if o['model'] == 'claude-low'))
        with self.assertRaises(ValueError):
            catalog.validate(self.home, self.seat, routes['claude-low'])

    def test_failed_live_refresh_keeps_only_disabled_inventory(self):
        self.agy()
        self.refresh()
        self.enroll()
        route = self.choices()['options'][0]['route']
        self.clock.return_value = NOW + 301
        with patch.object(catalog, '_acquire', side_effect=ValueError('private failure')):
            result = catalog.manual_choices(self.home, self.seat, 'agy')
        self.assertEqual(result['options'], self.choices()['options'])
        self.assertEqual({o['model'] for o in result['options']}, {'neon', 'claude'})
        self.assertTrue(all(not o['eligible'] and o['refresh'] for o in result['options']))
        self.assertNotIn('private failure', json.dumps(result))
        with self.assertRaises(ValueError):
            catalog.validate(self.home, self.seat, route)

    def test_unsupported_and_ambiguous_omp_rows_do_not_hide_available_models(self):
        self.capture['models']['models'].extend([
            dict(provider='anthropic', id='duplicate', thinking=['low']),
            dict(provider='anthropic', id='duplicate', thinking=['high']),
            dict(provider='openai-codex', id='unsigned', thinking=None),
            dict(provider='anthropic', id='unknown', thinking={}),
        ])
        self.refresh()
        self.preset['id'] = 'omp-' + catalog.digest(['anthropic/fable', 'low'])
        self.enroll()
        rows = self.choices()['options']
        self.assertEqual(len(rows), len({o['id'] for o in rows}))
        self.assertEqual({o['effort'] for o in rows if o['eligible']}, {'low', 'high'})
        disabled = {o['model']: o['reason'] for o in rows if not o['eligible']}
        self.assertIn('Sign in', disabled['openai-codex/unsigned'])
        for model in ('duplicate', 'unknown'):
            self.assertIn('thinking', disabled['anthropic/' + model])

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

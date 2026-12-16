"""Disposable native CLI captures and user preferences. Never use a provider."""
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
        self.preset = dict(harness='omp', model='anthropic/fable', effort='high', preferred=True)
        self.enrollment = dict(scope=self.seat, presets=[self.preset])
        self.limits = [limit('5h'), limit('7d'), limit('7d', .5, tier='fable')]
        self.capture = dict(scope=self.seat, cli=catalog._cli('omp'), harness='omp', observed_at=NOW,
                            models={'models': [dict(provider='anthropic', id='fable', thinking=['high', 'low'])]},
                            usage={'reports': [dict(provider='anthropic', metadata=dict(account_sha256=PIN),
                                                    limits=self.limits, fetchedAt=NOW * 1000)]})

    def cli(self, action, *args):
        parsed = self.parser.parse_args(['catalog', action, '--cwd', str(self.home), '--session', 'test', *args])
        return parsed.run(parsed)

    def refresh(self):
        path = self.home / 'capture'
        save_private(path, self.capture)
        return self.cli('refresh', '--harness', self.capture['harness'], '--input-file', str(path))

    def enroll(self):
        save_private(self.home / 'enroll', self.enrollment)
        return self.cli('import', '--input-file', str(self.home / 'enroll'))['preferences']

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
        self.preset.update(harness='agy', model='neon', effort=None)

    def test_explicit_cli_refresh_uses_completion_time_and_discards_metadata(self):
        self.capture['models']['models'].append(dict(provider='apple', id='on-device', thinking=None))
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
        self.assertEqual(inventory['models']['apple/on-device'], [None])
        self.assertEqual(inventory['usage']['anthropic'][0]['at'], NOW)
        self.assertNotIn('account_sha256', json.dumps(result))
        saved = next((self.home / 'runtime').rglob('omp.json')).read_text()
        self.assertNotIn('synthetic-unit', saved)
        self.assertIn(sha256(b'anthropic\0opaque-fixture\0\0synthetic-unit\0').hexdigest(), saved)
        self.assertEqual([o['route']['effort'] for o in result['options'] if o['eligible']], ['high', 'low', None])
        local = next(o['route'] for o in result['options'] if o['model'] == 'apple/on-device')
        self.assertEqual(local['pool'], 'on-device')
        catalog.validate(self.home, self.seat, local)
        catalog.verify_omp_identity(self.home, self.worker(local), None)
        with self.assertRaises(ValueError):
            catalog.verify_omp_identity(self.home, self.worker(local), PIN)

    def test_discovered_manual_recheck(self):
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
        self.capture['models']['models'][0]['thinking'] = ['max']
        self.refresh()
        self.assertEqual([o['effort'] for o in self.choices()['options']], ['max'])
        with self.assertRaises(ValueError):
            catalog.validate(self.home, self.seat, route)
        catalog.verify_worker(self.home, self.worker(route))
        (self.home / 'omp').write_text('changed binary')
        catalog.verify_omp_identity(self.home, self.worker(route), PIN)
        with self.assertRaises(ValueError):
            catalog.verify_omp_identity(self.home, self.worker(route), '0' * 64)

    def test_org_or_project_alone_is_not_a_serving_account(self):
        self.enroll()
        for metadata in ({'orgId': 'fixture'}, {'projectId': 'fixture'}, {'email': 'masked*'}, {'email': 'fixture@example.invalid'}):
            self.capture['usage']['reports'][0]['metadata'] = metadata
            self.refresh()
            self.assertFalse(any(o['eligible'] for o in self.choices()['options']))

    def test_legacy_worker_and_imported_preferences_do_not_select_new_work(self):
        self.refresh()
        self.preset.update(minimum=.1, effort='low')
        self.enroll()
        offer = self.choices('translate')
        self.assertEqual(offer, self.choices('review'))
        self.assertFalse({'suggest', 'auto', 'mode'} & offer.keys())
        route = offer['options'][0]['route']
        directory = catalog._directory(self.home, self.seat)
        self.assertEqual(route['effort'], 'low')
        catalog.validate(self.home, self.seat, route)
        previous = catalog.read_private(directory / (route['proof'] + '.json'))
        previous['qualification']['lifecycle_sha256'] = 'd' * 64
        legacy = dict(route, proof=catalog.digest(['auto', catalog.digest(previous)]))
        save_private(directory / (legacy['proof'] + '.json'), previous)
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

    def test_preferences_never_create_or_duplicate_models_or_weaken_limits(self):
        self.refresh()
        self.preset.update(minimum=.1)
        self.enrollment['presets'].extend([
            dict(harness='omp', model='anthropic/fable', minimum=.6),
            dict(harness='omp', model='anthropic/absent', preferred=True),
        ])
        self.enroll()
        options = self.choices()['options']
        self.assertEqual([(o['model'], o['effort'], o['eligible']) for o in options],
                         [('anthropic/fable', 'high', False), ('anthropic/fable', 'low', False)])
        self.enrollment['presets'] = [dict(self.preset, windows=['7d:unreported'])]
        self.enroll()
        self.assertEqual([o['effort'] for o in self.choices()['options'] if o['eligible']], ['low'])
        self.enrollment['presets'] = []
        self.enroll()
        self.assertEqual({o['effort'] for o in self.choices()['options'] if o['eligible']}, {'high', 'low'})

    def test_native_subscriptions_use_the_discovered_account_and_label(self):
        self.agy()
        self.capture['models'] = ('gemini-4-neon-high\tGemini 4 Neon (High)\n'
                                  'gemini-4-neon-low\tGemini 4 Neon (Low)\n'
                                  'gemini-4-neon-medium\tGemini 4 Neon (High)\n'
                                  'gemini-4-flash-low\tGemini 4 Flash (Low)\n'
                                  'claude-high\tClaude (High)\n'
                                  'gemini-fixed\tFixed\n'
                                  'duplicate\tFirst\nduplicate\tSecond\n')
        self.refresh()
        options = self.choices()['options']
        routes = {o['model']: o['route'] for o in options if o['eligible']}
        self.assertEqual(set(routes), {'gemini-4-neon-high', 'gemini-4-neon-low', 'gemini-4-flash-low',
                                       'claude-high', 'gemini-fixed'})
        self.assertIsNone(routes['gemini-fixed']['effort'])
        self.assertEqual(routes['claude-high']['pool'], 'ultra-partner')
        self.assertNotIn(PIN, json.dumps(options))
        route = routes['gemini-4-neon-low']
        self.assertEqual((route['pool'], route['effort']), ('ultra-gemini', 'low'))
        catalog.validate(self.home, self.seat, route)
        worker = self.worker(route)
        self.assertEqual(catalog.agy_status_model(self.home, worker), 'Gemini 4 Neon (Low)')
        catalog.verify_agy_identity(self.home, worker, PIN, 'Ultra')
        for account, tier in [('0' * 64, 'Ultra'), (PIN, 'Pro')]:
            with self.assertRaises(ValueError):
                catalog.verify_agy_identity(self.home, worker, account, tier)
        for account in ('c' * 64, None):
            self.capture['account_sha256'] = account
            self.refresh()
            with self.assertRaises(ValueError):
                catalog.validate(self.home, self.seat, route)
        self.assertFalse(any(o['eligible'] for o in self.choices()['options']))
        catalog.verify_agy_identity(self.home, worker, PIN, 'Google AI Ultra')

    def test_twenty_native_variants_survive_executable_replacement(self):
        self.agy()
        families = {'gemini-neon': 'Gemini Neon', 'gemini-flash': 'Gemini Flash', 'claude': 'Claude',
                    'gpt': 'GPT', 'other': 'Other'}
        models = {f'{stem}-{effort}': f'{label} ({effort.title()})'
                  for stem, label in families.items() for effort in ('low', 'medium', 'high', 'max')}
        self.capture['models'] = 'ID\tDisplay Name\n' + ''.join(
            f'{key}  {value}\r\n' if key.startswith('claude-') else f'{key}\t{value}\n'
            for key, value in models.items())
        self.refresh()
        rows = self.cli('show')['options']
        routes = {o['model']: o['route'] for o in rows if o['eligible']}
        self.assertEqual(set(routes), set(models))
        self.assertEqual(len({r['id'] for r in routes.values()}), 20)
        self.assertIn('unknown', next(o['reason'] for o in rows if o['model'] == 'other-low'))
        (self.home / 'agy').unlink()
        (self.home / 'agy').write_text('updated CLI')
        (self.home / 'agy').chmod(0o700)
        self.refresh()
        for model, route in routes.items():
            catalog.validate(self.home, self.seat, route)
            self.assertEqual(catalog.agy_status_model(self.home, self.worker(route)), models[model])
        self.capture['models'] = 'gemini-new\tGemini New\n'
        self.refresh()
        with self.assertRaises(ValueError):
            catalog.validate(self.home, self.seat, routes['gemini-neon-high'])
        self.assertEqual([o['model'] for o in self.choices()['options'] if o['eligible']], ['gemini-new'])

    def test_old_saved_selection_keeps_account_not_build_or_trial_expiry(self):
        self.agy()
        self.refresh()
        directory = catalog._directory(self.home, self.seat)
        preset = dict(id='neon-high', harness='agy', model='neon', provider='google', pool='ultra-gemini',
                      account='personal', effort=None, version='1.5.31')
        cli = dict(self.capture['cli'], build='previous')
        q = dict(route=dict(preset, cli=cli, scope=self.seat), account_sha256=PIN, plan_tier='Google AI Ultra',
                 expires_at=NOW - 1, permission='allowed', billing='subscription-only', lifecycle_sha256=None,
                 status_model='Neon', metering={}, useG1Credits=False)
        record = dict(preset, qualification=q)
        saved = dict(preset, proof=catalog.digest(record), profile='default', executable=cli['executable'])
        save_private(directory / 'policy.json', dict(scope=self.seat, presets=[record]))
        save_private(directory / (saved['proof'] + '.json'), record)
        current = catalog.validate(self.home, self.seat, saved, refresh=True)
        self.assertEqual(current['model'], saved['model'])
        self.assertIn(current, [o['route'] for o in self.choices()['options'] if o['eligible']])
        for selection in (saved, current):
            catalog.verify_agy_identity(self.home, self.worker(selection), PIN, 'Ultra')
        self.capture['account_sha256'] = '1' * 64
        self.refresh()
        with self.assertRaises(ValueError):
            catalog.validate(self.home, self.seat, saved)

    def test_old_omp_subscription_rebinds_only_to_the_same_account(self):
        self.refresh()
        route = self.choices()['options'][0]['route']
        saved = dict(route, version='build-previous')
        preset = {k: v for k, v in saved.items() if k not in ('executable', 'proof', 'profile')}
        bound = dict(preset, scope=self.seat, cli=dict(self.capture['cli'], build='previous'))
        record = dict(preset, qualification=dict(route=bound, account_sha256=PIN))
        saved['proof'] = catalog.digest(record)
        directory = catalog._directory(self.home, self.seat)
        save_private(directory / (saved['proof'] + '.json'), record)
        (self.home / 'omp').write_text('upgraded')
        self.refresh()
        self.assertEqual(catalog.validate(self.home, self.seat, saved), route)
        self.capture['usage']['reports'][0]['metadata']['account_sha256'] = 'c' * 64
        self.refresh()
        with self.assertRaises(ValueError):
            catalog.validate(self.home, self.seat, saved)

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
        self.enroll()
        rows = self.choices()['options']
        self.assertEqual(len(rows), len({o['id'] for o in rows}))
        self.assertEqual({o['effort'] for o in rows if o['eligible']}, {'low', 'high'})
        disabled = {o['model']: o['reason'] for o in rows if not o['eligible']}
        self.assertIn('Sign in', disabled['openai-codex/unsigned'])
        for model in ('duplicate', 'unknown'):
            self.assertIn('thinking', disabled['anthropic/' + model])

    def test_native_optional_limits_do_not_enable_overage_or_switch_accounts(self):
        self.agy()
        self.preset['minimum'] = .1
        self.refresh()
        self.enroll()
        route = self.choices()['options'][0]['route']
        for change in (dict(account_sha256=None), dict(account_sha256='0' * 64), dict(permission='unknown'),
                       dict(billing='payg'), dict(plan_tier='API')):
            with self.subTest(field=next(iter(change))), patch.dict(self.preset, change):
                with self.assertRaises(ValueError):
                    self.enroll()
        self.clock.return_value = NOW + 301
        with self.assertRaises(ValueError):
            catalog.validate(self.home, self.seat, route)
        self.capture.update(account_sha256='0' * 64)
        self.clock.return_value = NOW
        self.refresh()
        self.assertTrue(self.choices()['options'][0]['eligible'])
        with self.assertRaises(ValueError):
            catalog.validate(self.home, self.seat, route)

    def test_native_exhaustion_blocks_only_known_target_not_unknown_usage(self):
        self.agy()
        windows = self.capture['usage']['command']['data']['groups'][0]['buckets']
        windows[0]['remaining_fraction'] = 0
        self.refresh()
        self.assertEqual([o['model'] for o in self.choices()['options'] if o['eligible']], ['claude'])
        windows.pop(0)
        self.refresh()
        self.assertEqual({o['model'] for o in self.choices()['options'] if o['eligible']}, {'neon', 'claude'})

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
        self.preset['model'] = 'claude'
        self.refresh()
        self.enroll()
        option = self.choices()['options'][0]
        self.assertTrue(option['eligible'])
        self.assertIn('5h unknown', option['reason'])
        self.assertEqual(option['pool'], 'ultra-partner')
        self.preset['pool'] = 'pilot'
        with self.assertRaises(ValueError):
            self.enroll()

    def test_pilot_monthly_not_native_or_other_account(self):
        self.preset.update(model='google-ai-ultra/neon')
        self.capture['models']['models'].append(dict(provider='google-ai-ultra', id='neon', thinking=['high']))
        self.capture['usage']['reports'].append(dict(provider='google-ai-ultra', metadata=dict(account_sha256=PIN),
                                                    limits=[limit('monthly', .41)]))
        self.refresh()
        self.enroll()
        option = self.choices()['options'][0]
        self.assertIn('monthly 41%', option['reason'])
        self.assertNotIn('5h', option['reason'])
        self.assertEqual(option['pool'], 'pilot')

    def test_reject_wrong_scope_and_invalid_preferences(self):
        for change in (dict(receipt='/private/invented'), dict(account='alias'), dict(minimum=2),
                       dict(minimum=True), dict(windows='5h'), dict(preferred='yes')):
            with patch.dict(self.preset, change), self.assertRaises(ValueError):
                self.enroll()
        self.enrollment['scope'] = dict(self.seat, machine_id='elsewhere')
        with self.assertRaises(ValueError):
            self.enroll()
        self.capture['scope'] = dict(self.seat, machine_id='elsewhere')
        with self.assertRaises(ValueError):
            self.refresh()

"""Private Fleet route discovery. Only an explicit refresh runs native commands."""
from datetime import datetime
from hashlib import sha256
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import time

from .memory import validation
from .project import instance_home
from .team_case import TeamInputError
from .team_launch import worker_path
from .uninstall.common import digest, read_private, save_private


_ROUTE = {'id', 'version', 'harness', 'provider', 'account', 'pool', 'model', 'effort'}
_AGY_GROUPS = {'gemini': 'ultra-gemini', '3p': 'ultra-partner'}
_REQUIRED = {'anthropic': {'5h', '7d'}, 'openai-codex': {'7d'}, 'google-ai-ultra': {'monthly'}}
_METER_AGE = 300
_DISCOVERY_AGE = 86400


def _require(ok, reason):
    if not ok:
        raise TeamInputError(reason)


def _token(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.+-]{0,127}', value) is not None


def _pin(value):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value) is not None


def _scope(seat):
    return {k: seat[k] for k in ('machine_id', 'project_id', 'profile', 'cwd')}


def _directory(home, seat):
    return Path(home) / 'runtime' / 'fleet-catalog' / digest(_scope(seat))


def _cli(harness):
    path = shutil.which(harness, path=worker_path())
    if not path:
        return None
    target = Path(path).resolve(strict=True)
    info = target.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.getuid()) or info.st_mode & 0o6022:
        return None
    # Bind the exact installation without rehashing a large binary on every queue observation.
    return {'executable': path, 'build': digest([str(target), info.st_dev, info.st_ino, info.st_size,
                                               info.st_mtime_ns, info.st_ctime_ns])}


def _reset(value):
    if type(value) in (int, float) and 0 < value < 10**14:
        return int(value / 1000 if value >= 10**11 else value)
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value)
            if stamp.tzinfo:
                return int(stamp.timestamp())
        except (ValueError, OverflowError, OSError):
            pass
    return None


def _meter(remaining, resets, status=None):
    if status == 'exhausted':
        remaining = 0
    elif type(remaining) not in (int, float) or not 0 <= remaining <= 1 or status == 'unknown':
        remaining = None
    return {'remaining': remaining, 'reset': _reset(resets)}


def _put(meters, key, meter):
    # Never choose between two conflicting readings or collapse different sublimits.
    meters[key] = meter if key not in meters else _meter(None, None)


def _identity(metadata):
    email = metadata.get('email')
    if isinstance(email, str) and re.fullmatch(r'[^\s*@]+@[^\s*@]+', email.strip()):
        return sha256(email.strip().casefold().encode()).hexdigest()
    pin = metadata.get('account_sha256')  # Already sanitized offline capture.
    return pin if _pin(pin) else None


def _omp_pin(provider, metadata):
    """Use the native credential_pin identity tuple verbatim; never persist its components."""
    values = [metadata.get(k) or '' for k in ('accountId', 'email', 'orgId', 'projectId')]
    if not values[0] and not (values[1] and (values[2] or values[3])):
        # A display email alone cannot distinguish subscriptions or tenants.
        pin = metadata.get('account_sha256')
        return pin if not any(values) and _pin(pin) else None
    if not all(isinstance(x, str) and '*' not in x and chr(0) not in x for x in values):
        return None
    return sha256(chr(0).join([provider, *values]).encode()).hexdigest()


def _omp(models, usage, observed):
    catalog, accounts = {}, {}
    for row in models['models']:
        provider, name = row['provider'], row['id']
        if not _token(provider) or not re.fullmatch(r'[\w./:+-]{1,240}', name, re.ASCII):
            continue
        model = provider + '/' + name
        levels = row.get('thinking', [])
        if levels is None:
            levels = [None]
        _require(isinstance(levels, list) and all(x is None or _token(x) for x in levels), 'Check omp thinking levels.')
        catalog[model] = levels if model not in catalog else []
    for row in usage.get('reports', []):
        provider = row['provider']
        if not _token(provider):
            continue
        meters = {}
        for limit in row['limits']:
            scope, window = limit.get('scope', {}), limit.get('window') or {}
            name = scope.get('windowId') or window.get('id')
            tier = scope.get('tier')
            if not _token(name) or (tier is not None and not _token(tier)):
                meters['unknown'] = _meter(None, None)
                continue
            key = name if tier is None else f'{name}:{tier}'
            _put(meters, key, _meter(limit['amount'].get('remainingFraction'), window.get('resetsAt'), limit.get('status')))
        fetched = _reset(row.get('fetchedAt', observed))
        accounts.setdefault(provider, []).append({'account_sha256': _omp_pin(provider, row.get('metadata') or {}),
                                                  'at': fetched if fetched and fetched <= observed else 0,
                                                  'meters': meters})
    for row in usage.get('accountsWithoutUsage', []):
        if _token(row.get('provider')):
            accounts.setdefault(row['provider'], []).append({'account_sha256': _omp_pin(row['provider'], row),
                                                              'at': 0, 'meters': {}})
    return catalog, accounts


def _agy(models, usage, observed, identity):
    catalog = {}
    for line in models.splitlines():
        variant, tab, _ = line.partition('\t')
        if tab and _token(variant.strip()):
            catalog[variant.strip()] = []  # The listing does not establish per-variant effort support.
    pools = {pool: {} for pool in _AGY_GROUPS.values()}
    for group in usage.get('command', {}).get('data', {}).get('groups', []):
        for bucket in group['buckets']:
            prefix, _, window = bucket['id'].partition('-')
            if prefix in _AGY_GROUPS and _token(window):
                _put(pools[_AGY_GROUPS[prefix]], window,
                     _meter(bucket.get('remaining_fraction'), bucket.get('reset_time')))
    return catalog, {pool: [{'account_sha256': identity, 'at': observed, 'meters': meters}]
                     for pool, meters in pools.items()}


def _acquire(home, seat, harness, cli):
    if harness == 'omp':
        env = {**os.environ, 'PATH': worker_path()}
        env['OMP_PROFILE'] = env['PI_PROFILE'] = '' if seat['profile'] == 'default' else seat['profile']
    else:
        from .fleet_agy import native_home
        _require(_token(seat['profile']), 'Select a valid Fleet seat.')
        # Share only the native sign-in, not ambient API credentials or the leader role.
        env = {'HOME': str(native_home()), 'PATH': worker_path(), 'LC_ALL': 'C'}

    def run(*args):
        result = subprocess.run([cli['executable'], *args], env=env, cwd=home, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=30, check=True)
        _require(len(result.stdout) <= 16 * 1024 * 1024, 'Native catalog output exceeded the local limit.')
        return result.stdout.decode('utf-8')

    if harness == 'omp':
        models = validation.decode_json(run('models', 'ls', '--json', '--no-extensions'))
        usage = validation.decode_json(run('usage', '--json', '--no-extensions'))
        observed = int(time.time())
        return _omp(models, usage, observed), observed
    # Never start a login. An unavailable or ambiguous account stays unattributed.
    def current():
        emails = set(re.findall(r'[\w.+-]+@[\w.-]+\.[A-Za-z]+', run('login', '--status')))
        return _identity({'email': emails.pop()}) if len(emails) == 1 else None

    identity = current()
    models = run('models')
    usage = validation.decode_json(run('usage', '--json'))
    _require(identity == current(), 'The agy account changed during refresh.')
    observed = int(time.time())
    return _agy(models, usage, observed, identity), observed


def _refresh(home, seat, harness, source):
    cli = _cli(harness)
    _require(cli, 'The requested native CLI is unavailable on the worker path.')
    dest = _directory(home, seat) / (harness + '.json')
    try:
        if source:
            data = read_private(source)
            _require(data['scope'] == _scope(seat) and data['cli'] == cli and data['harness'] == harness,
                     'Select a capture for this exact project, host, profile and CLI.')
            at = data['observed_at']
            _require(type(at) is int and 0 < at <= time.time(), 'Check the capture timestamp.')
            if harness == 'omp':
                models, accounts = _omp(data['models'], data['usage'], at)
            else:
                models, accounts = _agy(data['models'], data['usage'], at, _identity(data))
        else:
            (models, accounts), at = _acquire(home, seat, harness, cli)
        _require(models and cli == _cli(harness), 'Check the native catalog and CLI installation.')
        save_private(dest, {'at': at, 'cli': cli, 'models': models, 'accounts': accounts})
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError, validation.MemoryError):
        if not source:
            # A failed live probe may mean the profile changed. Do not keep offering its old routes.
            save_private(dest, {})
        raise TeamInputError('Refresh failed. Check the selected CLI, profile and capture format; no raw output saved.') from None
    return {'status': 'refreshed', 'harness': harness, 'models': len(models), 'observed_at': at}


def _enroll(data, seat, directory):
    """Import the verifier's private readback, not an owner-authored eligibility flag."""
    try:
        validation.fields(data, {'scope', 'presets'}, {'suggest', 'auto'})
        presets = []
        for item in data['presets']:
            validation.fields(item, {'id', 'account', 'receipt'}, {'keywords', 'windows', 'minimum'})
            receipt = read_private(item['receipt'])
            validation.fields(receipt, {'route', 'plan_tier', 'permission', 'billing', 'expires_at'},
                              {'account_sha256', 'lifecycle', 'metering', 'useG1Credits', 'status_model'})
            observed = receipt['route']
            validation.fields(observed, (_ROUTE - {'id', 'account'}) | {'scope', 'cli'})
            _require(observed['scope'] == _scope(seat), 'Use the readback for this host, profile and project.')
            route = dict(observed, id=item['id'], account=item['account'])
            q = {k: v for k, v in receipt.items() if k != 'lifecycle'}
            q['route'] = route
            if 'lifecycle' in receipt:
                evidence = receipt['lifecycle']
                validation.fields(evidence, {'session_id', 'evidence_sha256', 'review_sha256', 'verdict'})
                validation.uuid_string(evidence['session_id'])
                _require(evidence['verdict'] == 'complete' and _pin(evidence['evidence_sha256'])
                         and _pin(evidence['review_sha256']) and _pin(q['account_sha256']),
                         'Use the verified private lifecycle readback for this scope.')
                q['lifecycle_sha256'] = digest(evidence)
            elif route['harness'] == 'agy':
                # The trial identifies the account. Never adopt a different current login.
                _require(_pin(q.get('account_sha256')), 'Supply the account digest observed during the native trial.')
                q['lifecycle_sha256'] = None
            else:
                # A first manual omp subscription can bind its account from discovery.
                _require(route['harness'] == 'omp' and receipt['billing'] == 'subscription-only'
                         and route['provider'] in _REQUIRED, 'This route requires independent lifecycle evidence.')
                snapshot = read_private(directory / 'omp.json')
                accounts = snapshot['accounts'].get(route['provider'], [])
                _require(len(accounts) == 1 and _pin(accounts[0]['account_sha256'])
                         and 0 <= time.time() - snapshot['at'] <= _METER_AGE
                         and q.get('account_sha256', accounts[0]['account_sha256']) == accounts[0]['account_sha256'],
                         'Refresh the dedicated account and verify the observed subscription before enrollment.')
                q.update(account_sha256=accounts[0]['account_sha256'], lifecycle_sha256=None)
            presets.append({**{k: route[k] for k in _ROUTE}, 'qualification': q,
                            **{k: item[k] for k in ('keywords', 'windows', 'minimum') if k in item}})
        policy = _policy({**data, 'presets': presets}, seat)
        discovery = None
        for preset in presets:
            if preset['harness'] != 'agy' or preset['qualification']['lifecycle_sha256'] is not None:
                continue
            if discovery is None:
                path = directory / 'agy.json'
                discovery = (read_private(path) if path.exists() else {}, _cli('agy'), time.time())
            result = _assess(preset, seat, *discovery)
            if isinstance(result, str):
                raise TeamInputError(result)
        return policy
    except (validation.MemoryError, TypeError, KeyError, AttributeError):
        raise TeamInputError('Check the private enrollment file and independent qualification receipts.') from None


def _policy(data, seat):
    try:
        validation.reject_secrets(data)
        validation.fields(data, {'scope', 'presets'}, {'suggest', 'auto'})
        _require(data['scope'] == _scope(seat) and type(data.get('suggest', True)) is bool,
                 'Use this project, host and profile and a boolean suggest setting.')
        ids, aliases = set(), {}
        _require(isinstance(data['presets'], list), 'Supply an ordered list of presets.')
        for p in data['presets']:
            validation.fields(p, _ROUTE | {'qualification'}, {'keywords', 'minimum', 'windows'})
            _require(all(_token(p[k]) for k in _ROUTE - {'model', 'effort'}) and p['id'] not in ids
                     and p['harness'] in ('omp', 'agy') and (p['effort'] is None or _token(p['effort']))
                     and re.fullmatch(r'[\w./:+-]{1,376}', p['model'], re.ASCII), 'Check preset IDs and native route fields.')
            ids.add(p['id'])
            for key in ('windows', 'keywords'):
                values = p.get(key, [])
                _require(isinstance(values, list) and all(isinstance(x, str) and re.fullmatch(r'[\w.:+-]{1,100}', x, re.ASCII)
                                                          for x in values), 'Check preset windows and task keywords.')
            floor = p.get('minimum', 0)
            _require(type(floor) in (int, float) and 0 <= floor <= 1, 'Supply a quota floor between zero and one.')
            q = p['qualification']
            validation.fields(q, {'route', 'account_sha256', 'plan_tier', 'lifecycle_sha256', 'permission', 'billing',
                                  'expires_at'}, {'metering', 'useG1Credits', 'status_model'})
            validation.fields(q['route'], _ROUTE | {'scope', 'cli'})
            validation.fields(q['route']['cli'], {'executable', 'build'})
            _require((_pin(q['lifecycle_sha256']) or q['lifecycle_sha256'] is None)
                     and _pin(q['account_sha256']) and type(q['expires_at']) is int
                     and isinstance(q['plan_tier'], str) and q['plan_tier'].strip()
                     and q['plan_tier'].casefold() not in ('unknown', 'api', 'payg'),
                     'Use an independent, dated qualification receipt.')
            if 'status_model' in q:
                _require(p['harness'] == 'agy' and isinstance(q['status_model'], str)
                         and q['status_model'].isprintable() and 0 < len(q['status_model']) <= 240,
                         'Use the exact observed native status model.')
            alias = (p['harness'], p['provider'], p['account'])
            _require(aliases.setdefault(alias, q['account_sha256']) == q['account_sha256'],
                     'One account alias cannot represent multiple accounts on the same provider.')
            if 'metering' in q:
                run = q['metering']
                validation.fields(run, {'before', 'after', 'exclusive', 'api'})
                for side in ('before', 'after'):
                    validation.fields(run[side], {'at', 'credits', 'pilot', *_AGY_GROUPS.values()})
                    for group in ('pilot', *_AGY_GROUPS.values()):
                        validation.fields(run[side][group], {'monthly'} if group == 'pilot' else {'5h', 'weekly'})
                        for meter in run[side][group].values():
                            validation.fields(meter, {'remaining'}, {'reset'})
        auto = data.get('auto', {})
        _require(isinstance(auto, dict) and all(_token(k) and _pin(v) for k, v in auto.items()),
                 'Bind Auto to explicit preset IDs and exact preset pins.')
    except (validation.MemoryError, TypeError, KeyError, AttributeError):
        raise TeamInputError('Check the private Fleet policy schema. Use only non-secret aliases.') from None
    return data


def _controlled(q, pool):
    """Both target windows must move, with every other meter and paid balance unchanged."""
    try:
        run = q['metering']
        if run['exclusive'] is not True or q['useG1Credits'] is not False or run['api'] is not False:
            return False
        before, after = run['before'], run['after']
        if not (type(before['at']) is int and type(after['at']) is int
                and 0 < before['at'] < after['at'] <= time.time() and before['credits'] == after['credits']
                and type(before['credits']) in (int, float) and type(after['credits']) in (int, float)
                and before['credits'] >= 0):
            return False
        for group in (*_AGY_GROUPS.values(), 'pilot'):
            for key in (('monthly',) if group == 'pilot' else ('5h', 'weekly')):
                a, b = before[group][key], after[group][key]
                if (group != pool and a.get('reset') is None and b.get('reset') is None
                        and type(a['remaining']) in (float, int) and type(b['remaining']) in (float, int)
                        and a['remaining'] == b['remaining'] == 1):
                    continue
                if not (a['reset'] == b['reset'] > after['at'] and type(a['remaining']) in (float, int)
                        and type(b['remaining']) in (float, int) and 0 <= b['remaining'] <= a['remaining'] <= 1
                        and (b['remaining'] < a['remaining']) == (group == pool)):
                    return False
        return True
    except (KeyError, TypeError):
        return False


def _limits(p, account, now):
    agy = p['harness'] == 'agy'
    required = set(p.get('windows', [])) | ({'5h', 'weekly'} if agy else _REQUIRED.get(p['provider'], set()))
    if p['provider'] == 'anthropic' and 'fable' in p['model'].casefold():
        required.add('7d:fable')
    meters = account['meters']
    keys = required | {key for key in meters if ':' not in key}
    fresh = 0 <= now - account['at'] <= _METER_AGE
    known, blocked, display = bool(required), False, []
    for key in sorted(keys):
        value = meters.get(key, {})
        remaining, reset = value.get('remaining'), value.get('reset')
        if fresh and remaining == 0 and reset is None:
            blocked = True
        if not fresh or remaining is None or reset is None or reset <= now:
            known = False
            display.append(f'{key} unknown')
        else:
            blocked |= remaining <= 0 or remaining < p.get('minimum', 0)
            display.append(f'{key} {remaining * 100:g}% left until {reset}')
    return known, blocked, ', '.join(display) or 'quota unknown'


def _assess(p, seat, snapshot, cli, now):
    q = p['qualification']
    model = p['model']
    agy = p['harness'] == 'agy'
    identity = {k: p[k] for k in _ROUTE}
    if not cli or not snapshot or snapshot['cli'] != cli or not 0 <= now - snapshot['at'] <= _DISCOVERY_AGE:
        return 'Refresh native discovery on this host and profile.'
    levels = snapshot['models'].get(model)
    if levels is None or (not agy and (not model.startswith(p['provider'] + '/') or p['effort'] not in levels)):
        return 'Exact model or effort unavailable.'
    if not q or q['route'] != {**identity, 'scope': _scope(seat), 'cli': cli} or q['expires_at'] <= now:
        return 'Missing, expired or changed route qualification.'
    if q['permission'] != 'allowed' or q['billing'] not in ('subscription-only', 'on-device'):
        return 'Permission or no-overage billing unverified.'
    if agy:
        family = model.casefold()
        if (('claude' in family or 'gpt' in family) and p['pool'] != 'ultra-partner'
                or ('gemini' in family or 'neon' in family) and p['pool'] != 'ultra-gemini'
                or p['effort'] not in (None, 'low', 'medium', 'high', 'xhigh', 'max')
                or not re.fullmatch(r'v?[0-9]+[.][0-9]+[.][0-9]+', p['version'])
                or tuple(map(int, p['version'].lstrip('v').split('.'))) < (1, 5, 22)):
            return 'Unsupported native CLI, effort or model group.'
    if agy and (p['provider'] != 'google' or p['pool'] not in _AGY_GROUPS.values()
                or q['billing'] != 'subscription-only' or q['plan_tier'].casefold() not in ('ultra', 'google ai ultra')
                or not _controlled(q, p['pool'])):
        return 'Native Ultra isolation or controlled metering unverified.'
    if not agy and (p['pool'] in _AGY_GROUPS.values() or (p['provider'] == 'google-ai-ultra') != (p['pool'] == 'pilot')):
        return 'Native and pilot subscription pools cannot be interchanged.'
    accounts = snapshot['accounts'].get(p['pool'] if agy else p['provider'], [])
    if q['billing'] == 'on-device':
        if p['provider'] != 'apple' or accounts:
            return 'On-device execution unverified.'
        account = {'at': 0, 'meters': {}}
    elif len(accounts) != 1 or accounts[0]['account_sha256'] != q['account_sha256']:
        return ('Verify the signed-in personal agy account and refresh discovery.' if agy else
                'Account missing, changed or ambiguous; use a dedicated profile.')
    else:
        account = accounts[0]
    known, blocked, detail = _limits(p, account, now)
    if agy and q['lifecycle_sha256'] is None and not known:
        return 'Refresh native agy discovery: a first manual worker needs fresh target quota windows.'
    if blocked or (not known and p.get('minimum')):
        return 'Quota constraint not met: ' + detail
    route = {**identity, 'executable': cli['executable'], 'profile': seat['profile'], 'proof': digest(p)}
    return route, known, detail


def _resolve(home, seat, title='', brief='', *, selected=None, allow_auto=None, preview=False):
    directory = _directory(home, seat)
    policy = directory / 'policy.json'
    data = _policy(read_private(policy), seat) if policy.exists() else {'presets': []}
    result = {'mode': 'manual', 'options': [], 'suggest': None, 'auto': None}
    if preview:
        result['pin'] = digest(data)
    enabled = allow_auto is not None and allow_auto == digest(data)
    sources, now = {}, time.time()
    text = (title + '\n' + brief).casefold()
    best = automatic = None
    for p in data['presets']:
        key, harness = p['id'], p['harness']
        if selected is not None and key != selected['id']:
            continue
        if preview and key not in data.get('auto', {}):
            continue
        if harness not in sources:
            path = directory / (harness + '.json')
            sources[harness] = (read_private(path) if path.exists() else {}, _cli(harness))
        assessed = _assess(p, seat, *sources[harness], now)
        eligible = not isinstance(assessed, str)
        route, known, reason = assessed if eligible else ({}, False, assessed)
        label = ' / '.join([harness, p['provider'], p['account'], p['pool'], p['model'], p['effort'] or 'fixed'])
        option = {'id': key, 'label': label, 'eligible': eligible, 'reason': reason, 'route': route}
        result['options'].append(option)
        if not eligible:
            continue
        auto = (data.get('auto', {}).get(key) == route['proof'] and known and p.get('minimum', 0) > 0
                and _pin(p['qualification']['lifecycle_sha256']))
        if preview and not auto:
            option.update(eligible=False, reason='Auto needs matching policy, lifecycle, positive floor and fresh limits.')
        if selected is not None:
            if selected == route or (auto and selected == {**route, 'proof': digest(['auto', route['proof']])}):
                return p['qualification']
            break
        # A substring such as “ui” in “build” must not select a different subscription.
        match = any(re.search(r'(?<!\w)' + re.escape(word.casefold()) + r'(?!\w)', text)
                    for word in p.get('keywords', ()))
        rank = (match, known)
        if enabled and auto and (automatic is None or rank > automatic[0]):
            automatic = rank, option
        if data.get('suggest', True) and text.strip() and (best is None or rank > best[0]):
            best = rank, option
    if selected is not None:
        raise TeamInputError('The original route, approval, account, CLI or quota changed. Hold this assignment.')
    if automatic:
        (match, _), option = automatic
        result.update(mode='auto', auto=option['id'])
        route = option['route']
        route['proof'] = digest(['auto', route['proof']])
        option['reason'] = ('Auto: task keyword match. ' if match else 'Auto: first approved preference. ') + option['reason']
    elif best:
        (match, _), option = best
        result['suggest'] = option['id']
        option['reason'] = ('Task keyword match. ' if match else 'First suitable saved preference. ') + option['reason']
    return result


def choices(home, seat, title, brief, *, allow_auto: str | None = None):
    return _resolve(home, seat, title, brief, allow_auto=allow_auto)


def auto_policy(home, seat):
    return _resolve(home, seat, preview=True)


def validate(home, seat, route):
    _require(isinstance(route, dict) and _token(route.get('id')), 'Select a complete worker route.')
    _resolve(home, seat, selected=route)


def _worker(home, m):
    _require(str(home) == str(m['home']), 'Worker installation changed.')
    seat = dict(machine_id=m['machine'], project_id=m['project_id'], profile=m['profile'], cwd=m['cwd'])
    # Already launched: edits to favorites or expiring quota must not strand a live handback.
    route = m['route']
    _require(_pin(route.get('proof')), 'Missing frozen route proof.')
    directory = _directory(home, seat)
    p = read_private(directory / (route['proof'] + '.json'))
    q = p['qualification']
    cli = _cli(p['harness'])
    proof = digest(p)
    _require(cli and (route['proof'] == proof or
                      (_pin(q['lifecycle_sha256']) and route['proof'] == digest(['auto', proof])))
             and q['route'] == {**{k: route[k] for k in _ROUTE}, 'scope': _scope(seat), 'cli': cli}
             and route['profile'] == seat['profile'] and route['executable'] == cli['executable'],
             'The worker profile, preset, installation or native CLI changed.')
    # The live native pin, not a later discovery snapshot, identifies the serving account.
    return q


def verify_worker(home, m):
    _worker(home, m)


def verify_omp_identity(home, m, account_sha256):
    q = _worker(home, m)
    expected = None if q['billing'] == 'on-device' else q['account_sha256']
    _require(m['route']['harness'] == 'omp' and account_sha256 == expected,
             'The active omp credential pin does not match the qualified worker account.')


def agy_status_model(home, m):
    q = _worker(home, m)
    _require(m['route']['harness'] == 'agy', 'Expected a native interactive worker.')
    return q.get('status_model', m['route']['model'])


def verify_agy_identity(home, m, account_sha256, plan_tier):
    q = _worker(home, m)
    _require(m['route']['harness'] == 'agy' and account_sha256 == q['account_sha256'] and plan_tier == q['plan_tier'],
             'The observed native account or plan differs from the qualified Ultra profile.')


def _command(args):
    from .fleet_dispatch import _leader
    seat, home = _leader(args), instance_home()
    directory = _directory(home, seat)
    if args.action == 'refresh':
        return _refresh(home, seat, args.harness, args.input_file)
    if args.action == 'import':
        data = _enroll(read_private(args.input_file), seat, directory)
        pins = {}
        for p in data['presets']:
            proof = pins[p['id']] = digest(p)
            save_private(directory / (proof + '.json'), p)
            if _pin(p['qualification']['lifecycle_sha256']) and data.get('auto', {}).get(p['id']) == proof:
                save_private(directory / (digest(['auto', proof]) + '.json'), p)
        save_private(directory / 'policy.json', data)
        return {'status': 'imported', 'pins': pins}
    inventory = {}
    for harness in ('omp', 'agy'):
        path = directory / (harness + '.json')
        snapshot = read_private(path) if path.exists() else {}
        inventory[harness] = {'cli': _cli(harness), 'observed_at': snapshot.get('at'), 'models': snapshot.get('models', {}),
                              'usage': {key: [{k: v for k, v in a.items() if k != 'account_sha256'} for a in rows]
                                        for key, rows in snapshot.get('accounts', {}).items()}}
    return {'status': 'catalog', 'scope': _scope(seat), 'inventory': inventory, **choices(home, seat, '', '')}


def register(subparsers):
    parser = subparsers.add_parser('catalog', help='Inspect, refresh or import private Fleet routes.')
    actions = parser.add_subparsers(dest='action', required=True)
    for action in ('show', 'refresh', 'import'):
        command = actions.add_parser(action)
        command.add_argument('--cwd', required=True)
        command.add_argument('--session', required=True)
        if action == 'refresh':
            command.add_argument('--harness', choices=('omp', 'agy'), required=True)
        if action != 'show':
            command.add_argument('--input-file', type=Path, required=action == 'import')
        command.set_defaults(run=_command)

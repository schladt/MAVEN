"""Private Fleet worker catalog. Only explicit refresh and manual selection run native commands."""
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


_ROUTE = {'id', 'harness', 'provider', 'account', 'pool', 'model', 'effort'}
_AGY_GROUPS = {'gemini': 'ultra-gemini', '3p': 'ultra-partner'}
_REQUIRED = {'anthropic': {'5h', '7d'}, 'openai-codex': {'7d'}, 'google-ai-ultra': {'monthly'}}
_POOLS = {'anthropic': 'direct', 'openai-codex': 'weekly', 'google-ai-ultra': 'pilot'}
_EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')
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
    return {'executable': path}


def plain_route(harness, model, effort, executable, profile):
    """An exact native launch selection, not a credential or quota assertion."""
    return dict(id=harness + '-' + digest([model, effort]), harness=harness, model=model,
                effort=effort, executable=executable, profile=profile)


def plain_choices(home, seat, harness):
    """Only enumerate the selected native CLI's models; never probe usage or sign in."""
    cli = _cli(harness)
    if not cli:
        return dict(options=[], reason='The selected native CLI is not installed on the worker path.')
    env = {**os.environ, 'PATH': worker_path()}
    if harness == 'omp':
        env['OMP_PROFILE'] = env['PI_PROFILE'] = '' if seat['profile'] == 'default' else seat['profile']
        argv = ['models', 'ls', '--json', '--no-extensions']
    else:
        from .fleet_agy import native_home
        env = {'HOME': str(native_home()), 'PATH': worker_path(), 'LC_ALL': 'C'}
        argv = ['models']
    try:
        result = subprocess.run([cli['executable'], *argv], env=env, cwd=home, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=15, check=True)
        _require(len(result.stdout) <= 16 * 1024 * 1024, 'The native model list is too large.')
        text = result.stdout.decode('utf-8')
        if harness == 'omp':
            models, _ = _omp(validation.decode_json(text), {}, 0)
            rows = [(model, levels, None) for model, levels in models.items()]
        else:
            models, _ = _agy(text, {}, 0, None)
            rows = [(model, [_native_effort(model)] if _native_label(model, label, _native_effort(model)) else [],
                     label) for model, label in models.items()]
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, validation.MemoryError):
        return dict(options=[], reason='Cannot read the native model list. Check the CLI and its profile.')
    options = []
    for model, levels, label in rows:
        for effort in dict.fromkeys(levels or (None,)):
            route = plain_route(harness, model, effort, cli['executable'], seat['profile'])
            options.append({**{k: route[k] for k in ('id', 'harness', 'model', 'effort')},
                            'label': label or model, 'eligible': bool(levels),
                            'reason': None if levels else 'Native model or thinking level is ambiguous.',
                            'route': route})
    return dict(options=options, reason=None if options else 'The native CLI did not advertise any models.')


def validate_plain(home, seat, route, *, discover=False):
    harness = route.get('harness')
    _require(harness in ('omp', 'agy'), 'Choose a supported native worker.')
    cli = _cli(harness)
    _require(cli and cli['executable'] == route.get('executable') and route.get('profile') == seat['profile'],
             'The selected native executable or profile changed. Review the saved worker; no fallback.')
    if discover:
        _require(any(x['eligible'] and x['route'] == route for x in plain_choices(home, seat, harness)['options']),
                 'The selected model or thinking level is unavailable on this CLI. Review the saved worker.')
    return route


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
    if not all(isinstance(x, str) and '*' not in x and chr(0) not in x and (not x or x.strip()) for x in values):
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
        if not isinstance(levels, list) or not all(x is None or _token(x) for x in levels):
            levels = []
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
        fields = re.split(r'\t+| {2,}', line.strip(' \r'), maxsplit=1)
        if len(fields) != 2:
            continue
        variant, display = (field.strip() for field in fields)
        if _token(variant) and not (variant.lower() in ('id', 'model') and display.lower() in ('name', 'display name')):
            # Never resolve duplicates by order or infer a status model from an ambiguous label.
            catalog[variant] = display if (variant not in catalog and display.isprintable()
                                           and len(display) <= 240) else ''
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
        emails = set(re.findall(r'(?<![\w.*+-])[\w.+-]+@[\w.-]+\.[A-Za-z]+(?![\w.*-])', run('login', '--status')))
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
            _require(data['scope'] == _scope(seat) and data['cli']['executable'] == cli['executable']
                     and data['harness'] == harness,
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
            previous = read_private(dest) if dest.exists() else {}
            save_private(dest, {**previous, 'at': 0, 'accounts': {}} if previous.get('models') else {})
        raise TeamInputError('Refresh failed. Check the selected CLI, profile and capture format; no raw output saved.') from None
    return {'status': 'refreshed', 'harness': harness, 'models': len(models), 'observed_at': at}


def _preferences(data, seat, *, stored=False):
    """Settings can rank or constrain a discovered option, never create one."""
    try:
        validation.fields(data, {'presets'}, {'scope', 'auto', 'suggest'} if stored else {'scope'})
        if not stored:
            validation.reject_secrets(data)
        _require(data.get('scope', _scope(seat)) == _scope(seat), 'Use preferences for this project, machine and profile.')
        _require(isinstance(data['presets'], list), 'Supply a list of preferences.')
        result = {}
        for item in data['presets']:
            fields = {'harness', 'model', 'effort', 'preferred', 'minimum', 'windows'}
            if stored and 'qualification' in item:
                # Older policy files also held account and billing claims. Keep
                # only user limits; stale claims must not reserve a model.
                item = {k: item[k] for k in fields if k in item}
                if not (item.get('minimum') or item.get('windows')):
                    continue
            validation.fields(item, {'harness', 'model'}, fields - {'harness', 'model'})
            harness, model = item['harness'], item['model']
            _require(harness in ('omp', 'agy') and re.fullmatch(r'[\w./:+-]{1,376}', model, re.ASCII)
                     and (item.get('effort') is None or _token(item['effort'])), 'Check harness, model and thinking level.')
            minimum, windows = item.get('minimum', 0), item.get('windows', [])
            _require(type(minimum) in (int, float) and 0 <= minimum <= 1, 'Supply a quota floor between zero and one.')
            _require(isinstance(windows, list) and all(isinstance(w, str) and re.fullmatch(r'[\w.:+-]{1,100}', w, re.ASCII)
                                                       for w in windows), 'Check quota windows.')
            _require(type(item.get('preferred', False)) is bool and (item.get('preferred') or minimum or windows),
                     'Specify preferred, a minimum remaining fraction, or additional quota windows.')
            key = (harness, model, item.get('effort'))
            rule = result.setdefault(key, dict(preferred=False, minimum=0, windows=set()))
            rule['preferred'] |= item.get('preferred', False)
            rule['minimum'] = max(rule['minimum'], minimum)
            rule['windows'].update(windows)
        return result
    except (validation.MemoryError, TypeError, KeyError, AttributeError):
        raise TeamInputError('Use only harness, model, optional effort, preferred, minimum and windows.') from None


def _limits(p, account, now, minimum, windows):
    agy = p['harness'] == 'agy'
    required = windows | ({'5h', 'weekly'} if agy else _REQUIRED.get(p['provider'], set()))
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
            blocked |= remaining <= 0 or remaining < minimum
            display.append(f'{key} {remaining * 100:g}% left until {reset}')
    return known, blocked, ', '.join(display) or 'quota unknown'


def _fresh(snapshot, cli, now, age):
    return bool(cli and snapshot and snapshot['cli']['executable'] == cli['executable']
                and 0 <= now - snapshot['at'] <= age)


def _offer(p, seat, cli, account, now, preferences):
    minimum, windows = 0, set()
    if preferences:
        for effort in (None, p['effort']):
            rule = preferences.get((p['harness'], p['model'], effort))
            if rule:
                minimum = max(minimum, rule['minimum'])
                windows.update(rule['windows'])
    if account is None:
        if minimum or windows:
            return 'On-device execution has no quota windows.'
        detail = 'On-device'
    else:
        known, blocked, detail = _limits(p, account, now, minimum, windows)
        if blocked or not known and (minimum or windows):
            return 'Quota constraint not met: ' + detail
    route = {**{k: p[k] for k in _ROUTE}, 'executable': cli['executable'], 'profile': seat['profile'], 'proof': digest(p)}
    return route, detail


def _subscriptions(seat, snapshot, cli, now, selected, preferences):
    fresh = _fresh(snapshot, cli, now, _DISCOVERY_AGE)
    for model, levels in snapshot.get('models', {}).items():
        if selected and selected.get('model') != model:
            continue
        provider = model.partition('/')[0]
        accounts = snapshot['accounts'].get(provider, [])
        local = model == 'apple/on-device'
        for effort in dict.fromkeys(levels) if levels else (None,):
            if selected and selected.get('effort') != effort:
                continue
            route = dict(id='omp-' + digest([model, effort]), harness='omp', provider=provider,
                         model=model, effort=effort, account='local' if local else 'signed-in',
                         pool='on-device' if local else _POOLS.get(provider))
            if not fresh:
                yield route, 'Refresh native discovery on this host and profile.'
            elif not levels:
                yield route, 'Missing or ambiguous thinking levels. Refresh omp discovery.'
            elif local and accounts:
                yield route, 'Unexpected account for an on-device model.'
            elif not local and provider not in _POOLS:
                yield route, 'No supported subscription for this provider.'
            elif not local and not accounts:
                yield route, 'Sign in to one subscription account for this provider and refresh omp discovery.'
            elif not local and (len(accounts) != 1 or not _pin(accounts[0]['account_sha256'])):
                yield route, 'Account missing, changed or ambiguous; use a dedicated profile.'
            else:
                q = dict(route={**route, 'scope': _scope(seat), 'cli': cli},
                         account_sha256=None if local else accounts[0]['account_sha256'])
                p = dict(route, qualification=q)
                yield p, _offer(p, seat, cli, None if local else accounts[0], now, preferences)


def _native_effort(model):
    suffix = model.rpartition('-')[2]
    return suffix if suffix in _EFFORTS else None


def _native_label(model, label, effort):
    return (isinstance(label, str) and bool(label) and effort == _native_effort(model)
            and (not effort or label.casefold().endswith(f' ({effort})')))


def _native_pool(model):
    # These are quota hints, not a billing assertion. Only the native CLI
    # chooses the subscription bucket; Fleet never switches to API tokens.
    family = model.casefold().partition('-')[0]
    if family in ('gemini', 'neon'):
        return 'ultra-gemini'
    if family in ('claude', 'gpt'):
        return 'ultra-partner'
    return 'native'


def _native_choices(seat, snapshot, cli, now, selected, preferences):
    # agy exposes one sign-in across all meters. A new family without an
    # identifiable meter has unknown usage, not an invented billing pool.
    accounts = snapshot.get('accounts', {})
    identities = {a['account_sha256'] for rows in accounts.values() for a in rows}
    identity = identities.pop() if len(identities) == 1 else None
    fresh = _fresh(snapshot, cli, now, _DISCOVERY_AGE)
    for model, label in snapshot.get('models', {}).items():
        if selected and selected['model'] != model:
            continue
        pool = _native_pool(model)
        route = dict(id='agy-' + digest(model), harness='agy', model=model,
                     provider='google', account='personal', pool=pool, effort=_native_effort(model))
        if not fresh:
            yield route, 'Refresh native discovery on this host and profile.'
        elif not _native_label(model, label, route['effort']):
            yield route, 'Missing or ambiguous native model label or thinking level.'
        elif not _pin(identity):
            yield route, 'Sign in to one personal agy account and refresh discovery.'
        else:
            q = dict(route={**route, 'scope': _scope(seat), 'cli': cli},
                     account_sha256=identity, status_model=label)
            p = dict(route, qualification=q)
            account = accounts[pool][0] if accounts.get(pool) else {'at': 0, 'meters': {}}
            yield p, _offer(p, seat, cli, account, now, preferences)


def _freeze(directory, proof, p):
    path = directory / (proof + '.json')
    if not path.exists():
        save_private(path, p)


def _resolve(home, seat, *, refresh=(), selected=None):
    directory = _directory(home, seat)
    policy = directory / 'policy.json'
    preferences = _preferences(read_private(policy), seat, stored=True) if policy.exists() else {}
    options, unavailable = [], {}
    for harness in ('omp', 'agy'):
        if selected and selected.get('harness') != harness:
            continue
        path = directory / (harness + '.json')
        try:
            cli = _cli(harness)
            snapshot = read_private(path) if path.exists() else {}
            if cli and harness in refresh and not _fresh(snapshot, cli, time.time(), _METER_AGE):
                try:
                    _refresh(home, seat, harness, None)
                except TeamInputError:
                    unavailable[harness] = 'Discovery failed. Check the native CLI, profile and sign-in.'
                snapshot, cli = read_private(path), _cli(harness)
        except (OSError, ValueError):
            unavailable[harness] = 'Discovery failed. Check the native CLI, profile and sign-in.'
            snapshot, cli = {}, None
        now = time.time()
        stale = not _fresh(snapshot, cli, now, _METER_AGE)
        discover = _native_choices if harness == 'agy' else _subscriptions
        start = len(options)
        for p, assessed in discover(seat, snapshot, cli, now, selected, preferences):
            eligible = not isinstance(assessed, str)
            route, reason = assessed if eligible else ({}, assessed)
            if selected:
                if eligible and (route == selected or _same_selection(directory, seat, selected, route, p)):
                    _freeze(directory, route['proof'], p)
                    return route
                continue
            label = ' / '.join(x for x in (harness, p['provider'], p['account'], p['pool'], p['model'],
                                           p['effort'] or ('fixed' if eligible else None)) if x)
            option = {k: p[k] for k in ('id', 'model', 'provider', 'harness', 'pool', 'account', 'effort')}
            option.update(label=label, eligible=eligible, reason=reason, route=route)
            if stale or reason.startswith('Refresh native'):
                option['refresh'] = True
            options.append(option)
        if not cli:
            unavailable.setdefault(harness, 'Native CLI unavailable on the worker PATH.')
        elif not snapshot:
            unavailable.setdefault(harness, 'Refresh native discovery on this host and profile.')
        elif len(options) == start:
            unavailable[harness] = ('Sign in to one supported subscription account.' if harness == 'omp'
                                    else 'Check native agy sign-in and model discovery.')
        elif not any(options[i]['eligible'] for i in range(start, len(options))):
            unavailable.setdefault(harness, options[start]['reason'])
    if selected:
        raise TeamInputError('Saved worker unavailable. Check sign-in, model and quota with /fleet.')
    if preferences:
        def preferred(option):
            key = (option['harness'], option['model'])
            return any(preferences.get(key + (level,), {}).get('preferred')
                       for level in (None, option['effort']))
        options.sort(key=preferred, reverse=True)
    return {'options': options, 'pin': digest(options), 'unavailable': unavailable}


def choices(home, seat, title='', brief=''):
    """Offline. Task text never influences which workers are available."""
    return _resolve(home, seat)


def manual_choices(home, seat, harness=None):
    """Explicit configuration or marked dispatch only. Never probe an unrelated CLI."""
    _require(harness in (None, 'omp', 'agy'), 'Choose omp or agy.')
    return _resolve(home, seat, refresh=('omp', 'agy') if harness is None else (harness,))


def validate(home, seat, route, *, refresh=False):
    _require(isinstance(route, dict) and _ROUTE <= route.keys() and _token(route.get('id'))
             and route.get('profile') == seat['profile'] and route.get('executable') and _pin(route.get('proof')),
             'Select a complete worker route.')
    return _resolve(home, seat, selected=route, refresh=(route['harness'],) if refresh else ())


def _same_selection(directory, seat, old, route, p):
    # Old preset IDs, account aliases and CLI build hashes are not identities.
    # Check the actual frozen account and scope before using a native route.
    if any(old[k] != route[k] for k in ('model', 'effort', 'pool', 'provider', 'harness', 'executable')):
        return False
    previous = _frozen(directory, seat, old)
    return previous['account_sha256'] == p['qualification']['account_sha256']


def _worker(home, m):
    _require(str(home) == str(m['home']), 'Worker installation changed.')
    seat = dict(machine_id=m['machine'], project_id=m['project_id'], profile=m['profile'], cwd=m['cwd'])
    # Already launched: edits to favorites or expiring quota must not strand a live handback.
    return _frozen(_directory(home, seat), seat, m['route'], running=True)


def _frozen(directory, seat, route, *, running=False):
    _require(_pin(route.get('proof')), 'Missing frozen route proof.')
    p = read_private(directory / (route['proof'] + '.json'))
    q = p['qualification']
    proof = digest(p)
    bound = q['route']
    _require((route['proof'] == proof or
              (running and _pin(q.get('lifecycle_sha256')) and route['proof'] == digest(['auto', proof])))
             and all(bound[k] == route[k] for k in _ROUTE)
             and bound['scope'] == _scope(seat) and route['profile'] == seat['profile']
             and route['executable'] == bound['cli']['executable'],
             'The worker profile, preset, installation or native CLI changed.')
    # The live native pin, not a later discovery snapshot, identifies the serving account.
    return q


def verify_worker(home, m):
    _worker(home, m)


def verify_omp_identity(home, m, account_sha256):
    q = _worker(home, m)
    expected = None if q.get('billing') == 'on-device' else q['account_sha256']
    _require(m['route']['harness'] == 'omp' and account_sha256 == expected,
             'The active omp credential pin does not match the selected worker account.')


def agy_status_model(home, m):
    q = _worker(home, m)
    _require(m['route']['harness'] == 'agy', 'Expected a native interactive worker.')
    return q.get('status_model', m['route']['model'])


def verify_agy_identity(home, m, account_sha256, plan_tier):
    q = _worker(home, m)
    _require(m['route']['harness'] == 'agy' and account_sha256 == q['account_sha256']
             and isinstance(plan_tier, str) and plan_tier.casefold() in ('ultra', 'google ai ultra'),
             'The observed native account or plan differs from the selected Ultra profile.')


def _command(args):
    from .fleet_dispatch import _leader
    seat, home = _leader(args), instance_home()
    directory = _directory(home, seat)
    if args.action == 'refresh':
        return _refresh(home, seat, args.harness, args.input_file)
    if args.action == 'import':
        data = read_private(args.input_file)
        preferences = _preferences(data, seat)
        save_private(directory / 'policy.json', {'scope': _scope(seat), 'presets': data['presets']})
        return {'status': 'imported', 'preferences': len(preferences)}
    inventory = {}
    for harness in ('omp', 'agy'):
        path = directory / (harness + '.json')
        snapshot = read_private(path) if path.exists() else {}
        inventory[harness] = {'cli': _cli(harness), 'observed_at': snapshot.get('at'), 'models': snapshot.get('models', {}),
                              'usage': {key: [{k: v for k, v in a.items() if k != 'account_sha256'} for a in rows]
                                        for key, rows in snapshot.get('accounts', {}).items()}}
    return {'status': 'catalog', 'scope': _scope(seat), 'inventory': inventory, **choices(home, seat)}


def register(subparsers):
    parser = subparsers.add_parser('catalog', help='Inspect or refresh native discovery, or import preferences and limits.')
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

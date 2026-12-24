"""Enumerate only models advertised by the selected native CLI."""
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess

from .maven.peer_revision import digest
from .team_case import TeamInputError
from .team_launch import worker_path


_EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')


def _require(ok, reason):
    if not ok:
        raise TeamInputError(reason)


def _token(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.+-]{0,127}', value) is not None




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
            models = _omp(json.loads(text))
            rows = [(model, levels, None) for model, levels in models.items()]
        else:
            models = _agy(text)
            rows = [(model, [_native_effort(model)] if _native_label(model, label, _native_effort(model)) else [],
                     label) for model, label in models.items()]
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, AttributeError):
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


def _omp(models):
    catalog = {}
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
    return catalog


def _agy(models):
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
    return catalog

def _native_effort(model):
    suffix = model.rpartition('-')[2]
    return suffix if suffix in _EFFORTS else None


def _native_label(model, label, effort):
    return (isinstance(label, str) and bool(label) and effort == _native_effort(model)
            and (not effort or label.casefold().endswith(f' ({effort})')))



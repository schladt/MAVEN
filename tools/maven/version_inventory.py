"""Join selected files and workspace configuration with live, process-bound evidence."""
from __future__ import annotations

from functools import cache
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import stat
import sys

from maven_resources import resource_path
from tools import fleet_agy_leader
from tools.memory.skills import HASH, MAX_MANIFEST, SLUG, VERSION
from . import harness_install, rollout_sessions
from .hooks import adapters


_PUBLIC = frozenset(p.parent.name for p in resource_path('templates/skills').glob('*/SKILL.md'))
_READ_ERRORS = (OSError, ValueError, RecursionError)


def _managed(name):
    return isinstance(name, str) and name.startswith(('maven-', 'nexus-')) and SLUG.fullmatch(name)


def managed_skill_names() -> set[str]:
    """Canonical entry points only; not other harness skills or AGY dispatch aliases."""
    names = set(_PUBLIC)
    try:
        names.update(n for n in os.listdir(Path.home() / '.maven/skills') if _managed(n))
    except OSError:
        pass  # Public-only installation or an unavailable private root.
    return names


def profile_dirs(home, app):
    if app == 'agy':
        return harness_install.agy_skill_roots(home)
    return [home / '.omp/agent/skills', home / '.agents/skills']


def workspace_dirs(workspace, app):
    if app == 'agy':
        return [workspace / '.agents/skills']
    return [workspace / '.omp/skills', workspace / '.agents/skills']


def discovered(roots):
    """One level of native discovery. Never crawl a project for potential skill files."""
    found = {}
    for root in roots:
        try:
            for entry in root.iterdir():
                if SLUG.fullmatch(entry.name) and (entry / 'SKILL.md').is_file():
                    found.setdefault(entry.name, root)
        except OSError:
            continue
    return found


def _read(path):
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_MANIFEST:
        raise ValueError('Not a bounded local file')
    return path.read_bytes()


def _document(path):
    try:
        doc = json.loads(_read(path))
    except FileNotFoundError:
        return {}
    if not isinstance(doc, dict):
        raise ValueError('Expected an object')
    return doc


def _version(value):
    return value if isinstance(value, str) and value != 'source' and VERSION.fullmatch(value) else None


def _project(value):
    return value if isinstance(value, str) and harness_install._UUID_RE.fullmatch(value) else None


def skill_version(path: Path, digest: str) -> str | None:
    """Never label observed bytes with a different version from a replaced manifest."""
    try:
        manifest = _document(path.with_name('manifest.json'))
    except _READ_ERRORS:
        return None
    files = manifest.get('files')
    name = path.parents[2].name if path.parent.name == 'skill' else path.parent.name
    if (manifest.get('slug') == name and isinstance(files, list)
            and any(isinstance(f, dict) and f.get('path') == 'SKILL.md' and f.get('sha256') == digest for f in files)):
        return _version(manifest.get('version'))
    return None


def _release(binary):
    """A fast rollout replaces files in place; the slot name alone is not its build."""
    slot = binary.parents[2]
    try:
        staged = _document(slot / 'stage-receipt.json')
        fast = _document(slot / 'fast-dev.json')
        build = _version(slot.name)
        if fast or (slot / 'fast-dev.json').exists():
            build = fast.get('build_id')
            if not isinstance(build, str) or not re.fullmatch('fast-dev-[0-9]+', build):
                build = None
            pins = fast.get('bundles', {})
        else:
            bundles = _document(slot / 'rollout.json').get('bundles', [])
            pins = {b['slug']: b.get('sha256') for b in bundles if isinstance(b, dict) and _managed(b.get('slug'))}
        public, private = staged.get('public_wheel', {}), staged.get('private_wheel', {})
        return (build, _version(public.get('version')), _version(private.get('version')),
                pins if isinstance(pins, dict) else {})
    except (*_READ_ERRORS, TypeError, AttributeError):
        return None, None, None, {}


def _installation(status):
    venv = Path(sys.prefix).resolve()
    version, private = _version(status.get('version')), _version(status.get('private_version'))
    templates = resource_path('templates/skills')
    if venv.name != 'venv' or venv.parent.parent.name != 'releases':
        return (venv / 'bin/maven').resolve(), None, version, private, {}, templates
    prefix = venv.parent.parent.parent
    try:
        slot = (prefix / 'current').resolve(strict=True)
    except (OSError, RuntimeError):
        slot = None
    if not slot or slot.parent != prefix / 'releases':
        return (venv / 'bin/maven').resolve(), None, None, None, {}, templates
    binary = slot / 'venv/bin/maven'
    build, public, paired, pins = _release(binary)
    if slot == venv.parent:
        public, paired = public or version, paired or private
    else:
        # The selector switched but the daemon hasn't restarted yet.
        templates = next((slot / 'venv/lib').glob('python*/site-packages/maven_resources/templates/skills'), None)
    return binary.resolve(), build, public, paired, pins, templates


def _skill(name, version, digest, state):
    return dict(name=name, version=version, digest=digest, status=state)


def _skills(home, version, pins, templates):
    """Return package/active bundle defaults and per-harness discovery exceptions."""
    private = home / '.maven/skills'
    names = managed_skill_names() | {n for n in pins if _managed(n)}

    @cache
    def sample(path, private_skill):
        digest = hashlib.sha256(_read(path)).hexdigest()
        return digest, skill_version(path, digest) if private_skill else version

    def inspect(directory, name, expected=None):
        path = directory / name / 'SKILL.md'
        try:
            target = path.resolve(strict=True)
            digest, actual = sample(target, name not in _PUBLIC)
        except FileNotFoundError:
            return _skill(name, None, None, 'missing')
        except (*_READ_ERRORS, RuntimeError):
            return _skill(name, None, None, 'unverified')
        if expected is not None:
            if digest == expected['digest'] and actual == expected['version']:
                return expected
            return _skill(name, actual if name not in _PUBLIC else None, digest, 'drift')
        if name in _PUBLIC:
            return _skill(name, version, digest, 'current')
        state = 'current' if actual else 'drift' if path.with_name('manifest.json').is_file() else 'unverified'
        if name in pins and (not isinstance(pins[name], str) or not HASH.fullmatch(pins[name]) or
                target != home / '.maven/local-releases' / name / pins[name] / 'skill/SKILL.md'):
            state = 'drift'
        return _skill(name, actual, digest, state)

    defaults = {name: inspect(templates if name in _PUBLIC else private, name)
                if templates or name not in _PUBLIC else _skill(name, None, None, 'unverified')
                for name in sorted(names)}
    profiles = {}
    for app, paths in adapters.HARNESS_ADAPTER_PATHS.items():
        root = home / paths['skills']
        profiles[app] = {n: inspect(root, n, s) for n, s in defaults.items()}
        if app == 'agy':
            for extra in harness_install.agy_skill_roots(home):
                if extra != root and extra.is_dir():
                    for name in defaults:
                        if (extra / name).exists():
                            shadow = inspect(extra, name, defaults[name])
                            if shadow != defaults[name]:
                                profiles[app][name] = shadow

    # Native skills do not have a MAVEN release to compare against. Report the actual
    # file (including symlinked Herdr skills), not a missing or drifted MAVEN bundle.
    def native(root, name):
        skill = inspect(root, name)
        if skill['digest']:
            skill['status'] = 'installed'
        return skill

    for app, profile in profiles.items():
        for name, root in discovered(profile_dirs(home, app)).items():
            if name not in names:
                profile[name] = native(root, name)
                defaults.setdefault(name, profile[name])

    def differences(workspace, app):
        local = [r for r in workspace_dirs(workspace, app) if r.is_dir()]
        changed = {}
        for name, default in defaults.items():
            root = next((r for r in local if os.path.lexists(r / name)), None)
            if name in names:
                skill = inspect(root, name, default) if root else profiles[app][name]
            elif root:
                skill = native(root, name)
            else:
                skill = profiles[app].get(name) or _skill(name, None, None, 'not_configured')
            if skill != default:
                changed[name] = skill
        for name, root in discovered(local).items():
            if name not in defaults:
                changed[name] = native(root, name)
        return changed

    return defaults, differences


def _config(path, root, project, binary, build, version, release):
    try:
        servers = _document(path).get('mcpServers', {})
    except _READ_ERRORS:
        return 'unverified', None, None
    if not isinstance(servers, dict):
        return 'drift', None, None
    if 'maven' not in servers:
        return 'missing', None, None
    entry = servers['maven']
    disabled = isinstance(entry, dict) and (entry.get('disabled') is True or entry.get('enabled') is False)
    if (harness_install._is_v02_mcp(entry) != (True, project) or entry['args'][1] != str(root)
            or entry.get('type', 'stdio') != 'stdio'):
        return 'disabled' if disabled else 'drift', None, None
    launcher = Path(entry['command'])
    if not launcher.is_absolute() or '\x00' in entry['command']:
        return 'disabled' if disabled else 'drift', None, None
    try:
        if not launcher.is_file():
            return 'disabled' if disabled else 'missing', None, None
        launcher = launcher.resolve(strict=True)
    except (OSError, RuntimeError):
        return 'unverified', None, None
    if launcher == binary:
        state = 'current' if build else 'unverified'
    elif (len(binary.parts) >= 6 and len(launcher.parts) >= 6 and launcher.parts[-3:] == ('venv', 'bin', 'maven')
          and launcher.parents[3] == binary.parents[3] and launcher.parents[3].name == 'releases'):
        build, version, _, _ = release(launcher)
        state = 'stale'
    else:
        state, build, version = 'drift', None, None
    return 'disabled' if disabled else state, build, version


def _freshness(observed, status):
    installed = status['installed_build']
    if any(observed.get(k) and expected and observed[k] != expected for k, expected in (
            ('instance', status.get('instance')), ('build_id', installed), ('version', status.get('installed_version')))):
        return 'stale'
    if installed and observed.get('build_id') == installed:
        return 'current'
    return 'unverified'


def _sessions(store, status, binary, bindings, defaults, exceptions, issues):
    from .version_observations import lookup

    snapshot = rollout_sessions.inspect_sessions(device_id=store.device_id, maven_bin=binary,
                                                 root=store.root, summary=True)
    issues.extend(snapshot['issues'])

    def server(row, project):
        evidence = lookup(store.root, row['pid']) or {}
        if evidence.get('harness') != 'mcp' or row['status'] == 'different_profile':
            evidence = {}
        actual = _project(evidence.get('project_id')) or _project(row.get('project_id'))
        state = _freshness(evidence, status)
        if project and actual and project != actual:
            state = 'stale'
        elif state == 'current' and not (evidence.get('instance') and status.get('instance')):
            state = 'unverified'
        return dict(pid=row['pid'], project_id=actual, version=_version(evidence.get('version')),
                    build_id=_version(evidence.get('build_id')), status=state)

    for row in snapshot['sessions']:
        pid, app = row['pid'], row['harness']
        evidence = lookup(store.root, pid) if pid and app != 'mcp' else None
        if not evidence or evidence.get('harness') != app or (
                evidence.get('terminal') and row.get('terminal') and evidence['terminal'] != row['terminal']):
            evidence = {}
        workspace = None
        if pid and app != 'mcp':
            try:
                cwd = Path(fleet_agy_leader._process_cwd(pid))
                workspace = next((d for d in (cwd, *cwd.parents) if d in bindings), None)
            except (OSError, ValueError):
                pass
        project = bindings.get(workspace) if workspace else _project(evidence.get('project_id'))
        mcp = [server(s, project) for s in row['mcp']]
        if workspace is None and not project and app != 'mcp' and len(mcp) == 1:
            project = mcp[0]['project_id']
        state = _freshness(evidence, status)
        if state == 'current' and (not mcp or any(s['status'] != 'current' for s in mcp)):
            state = 'unverified'
        if any(s['status'] == 'stale' for s in mcp) or (
                project and evidence.get('project_id') and evidence['project_id'] != project):
            state = 'stale'
        skills = []
        for observed in evidence.get('skills', []):
            name, digest = observed['name'], observed.get('digest')
            expected = exceptions.get((workspace, app), {}).get(name) or defaults.get(name)
            if not expected:
                continue
            version = _version(observed.get('version'))
            if not isinstance(digest, str) or not HASH.fullmatch(digest):
                digest = None
            if not digest or not expected['digest']:
                match = 'unverified'
            elif (digest != expected['digest'] or expected['status'] == 'drift'
                  or version and expected['version'] and version != expected['version']):
                match = state = 'stale'
            else:
                match = 'registered' if observed['status'] == 'registered' else 'current'
                version = version or expected['version']
            skills.append(_skill(name, version, digest, match))
        terminal = row.get('terminal') or evidence.get('terminal')
        if not isinstance(terminal, str) or not re.fullmatch('t[0-9a-z]{1,16}', terminal):
            terminal = None
        yield dict(terminal=terminal, pid=pid, harness=app,
                   activity=row['activity'], project_id=project, status=state, build_id=_version(evidence.get('build_id')),
                   skills=skills, mcp=mcp)


def local_report(store, status):
    """Installed ≠ configured ≠ observed. Never export paths, native IDs or command lines."""
    binary, build, version, private, pins, templates = _installation(status)
    defaults, differences = _skills(Path.home(), version, pins, templates)
    bindings, projects, exceptions, issues = {}, [], {}, []
    roots = adapters.workspace_roots(store.iter_list(kind='workspace'), store.device_id)
    release = cache(_release)
    for path, active in roots.items():
        workspace = Path(path)
        project = bindings[workspace] = adapters.workspace_at(workspace, active)
        if not project:
            if active:
                issues.append('Local workspace binding unavailable.')
            continue
        for app, locations in adapters.HARNESS_PROJECT_PATHS.items():
            state, configured, package = _config(workspace / locations['mcp'], store.root, project,
                                                 binary, build, version, release)
            delta = exceptions[workspace, app] = differences(workspace, app)
            projects.append(dict(project_id=project, harness=app, status=state, build_id=configured,
                                 version=package, skills=list(delta.values())))
    selected = dict(installed_build=build, installed_version=version, installed_private_version=private)
    sessions = list(_sessions(store, {**status, **selected}, binary, bindings, defaults, exceptions, issues))
    return dict(device_id=store.device_id, name=socket.gethostname(), version=_version(status.get('version')),
                private_version=_version(status.get('private_version')), build_id=_version(status.get('build_id')),
                mode=status.get('mode'), **selected, skills=list(defaults.values()), projects=projects,
                sessions=sessions, issues=issues)

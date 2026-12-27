"""In-process use of device-local skill grants. No wire operation returns these values."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess

from tools.memory import skills
from tools.memory.errors import MemoryClientError
from . import secret_consumers as consumers, secrets
from .hooks.adapters import resolve_workspace_project
from .private_files import read_private


class SkillError(ValueError):
    """Safe corrective instruction for the caller, not a provider diagnostic."""


@contextmanager
def _safe(message):
    try:
        yield
    except SkillError:
        raise
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, subprocess.SubprocessError, MemoryClientError):
        raise SkillError(message) from None


def _installed(skill):
    """Check the active package, not a caller-selected script or a source checkout."""
    if not skills.SLUG.fullmatch(skill):
        raise ValueError('Invalid skill name')
    base = Path.home() / '.maven'
    link = base / 'skills' / skill
    root = link.resolve(strict=True)
    folder = root.parent
    if (not link.is_symlink() or not skills.HASH.fullmatch(folder.name)
            or root != base / 'local-releases' / skill / folder.name / 'skill'):
        raise ValueError('Unmanaged skill')
    descriptor = json.loads((folder / 'bundle.json').read_bytes())
    if descriptor['sha256'] != folder.name:
        raise ValueError('Release changed')
    manifest = skills._verified((folder / 'bundle.zip').read_bytes(), descriptor, skill)
    for item in manifest['files']:
        path = root / item['path']
        if path.resolve(strict=True) != path or hashlib.sha256(path.read_bytes()).hexdigest() != item['sha256']:
            raise ValueError('Installed file changed')
    if not any(item['path'] == 'mss.json' for item in manifest['files']):
        raise ValueError('Skill has no credential contract')
    spec = json.loads((root / 'mss.json').read_bytes())
    if (not re.fullmatch(r'\w+\.py', spec['module']) or not any(item['path'] == spec['module'] for item in manifest['files'])
            or not isinstance(spec['fields'], dict) or not spec['fields']
            or any(mode not in ('read', 'rotate') for mode in spec['fields'].values())):
        raise ValueError('Invalid credential contract')
    return root / spec['module'], spec['fields']


def _grants(store, project, skill, profile, service):
    if not consumers._has_grants_table(store):
        return []
    matches = []
    for name, raw in store.db.execute('SELECT name,grant_json FROM maven_secret_consumers WHERE device=? AND project=?',
                                      (store.device_id, project)):
        grant = json.loads(raw)
        if (grant.get('skill'), grant.get('profile'), 'service_workspace' in grant) == (skill, profile, service):
            matches.append((name, grant))
    return matches


def setup_target(store, options):
    if (not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,47}', options.profile or '')
            or _grants(store, options.project, options.skill, options.profile, options.service)):
        raise ValueError('Missing profile or duplicate skill grant')
    module, fields = _installed(options.skill)
    target = dict(skill=options.skill, profile=options.profile, module=module.name, fields=fields)
    if options.service:
        target['service_workspace'] = str(Path.cwd())
        consumers._scope(store, options.project, service_workspace=target['service_workspace'])
    return target


def _binding(store, skill, profile, service):
    if service:
        with _safe('MSS service workspace missing. Select Nexus on this device before setting up --service.'):
            from .portfolio import uid
            project = uid(read_private(store.root / 'nexus-project')['project_id'])
    else:
        project = resolve_workspace_project(Path.cwd(), store.list(kind='workspace'), store.device_id)
        if not project:
            raise SkillError('MSS workspace unavailable. Run from the enrolled project on this device.')
    matches = _grants(store, project, skill, profile, service)
    if len(matches) != 1:
        if not skills.SLUG.fullmatch(skill) or not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,47}', profile):
            raise SkillError('MSS needs an exact managed skill and profile.')
        extra = ' --service' if service else ''
        raise SkillError(f'MSS binding missing or ambiguous. Owner: run maven-secrets --project {project} '
                         f'setup NAME --skill {skill} --profile {profile}{extra} with the documented vault and inputs.')
    name, grant = matches[0]
    consumers._check(store, project, name, grant, project, service_workspace=grant.get('service_workspace'))
    return project, name, grant


_DENIED = 'MSS grant unavailable. Check the enrolled workspace, device service account, and current references; run maven-secrets list for this project.'


def check_binding(store, skill, profile, *, service=True):
    """Readiness only; no provider or key-store access."""
    with _safe(_DENIED):
        _binding(store, skill, profile, service)


def open_skill(skill, profile, module_file):
    if os.environ.get('MAVEN_ROLE') == 'worker':
        raise SkillError('A plain worker cannot use MSS. Return the need to the project leader.')
    with _safe('MSS skill unavailable or modified. Verify the installed release and use its MAVEN interpreter.'):
        module, fields = _installed(skill)
        if Path(module_file).resolve(strict=True) != module:
            raise ValueError('Wrong release')
    root = Path(os.environ.get('MAVEN_ROOT') or Path.home() / '.local/share/maven/profile')
    service = os.environ.get('MAVEN_SKILL_SERVICE') == '1'
    with _safe(_DENIED), consumers._profile(root) as store, store.transaction(write=False):
        if service and Path.cwd() != store.root and Path.cwd().parent != store.root:
            raise SkillError('MSS service scope requires the authorized local collector.')
        project, name, grant = _binding(store, skill, profile, service)
        if grant['module'] != module.name or grant['fields'] != fields:
            raise SkillError('MSS input contract changed. Owner: review the installed skill and replace its grant.')
        return _Binding(store.root, store.device_id, project, name, grant, module)


class _Binding:
    def __init__(self, root, device, project, name, grant, module):
        self.root, self.device, self.project, self.name, self.grant, self.module = root, device, project, name, grant, module

    def _check(self, store):
        with _safe(_DENIED), store.transaction(write=False):
            if (Path.home() / '.maven/skills' / self.grant['skill']).resolve(strict=True) != self.module.parent:
                raise ValueError('Skill replaced')
            consumers._check(store, self.project, self.name, self.grant, self.project,
                             service_workspace=self.grant.get('service_workspace'))

    def read(self, field):
        with _safe(_DENIED), consumers._profile(self.root, device=self.device) as store:
            self._check(store)
            sid = self.grant['inputs'][field]['id']
            with _safe('MSS credential unavailable. Check this device’s service token, op CLI and read access to the bound item.'):
                raw, meta = secrets.resolve_secret_bytes(store, dict(project_id=self.project, secret_id=sid,
                    consumer_id=self.name, purpose='managed_skill', unattended=True))
                if not raw or len(raw) > secrets.MAX_SECRET_BYTES or meta['mode'] != '1password':
                    raise ValueError('Invalid credential')
                value = raw.decode('utf-8')
            self._check(store)
            return value

    def replace(self, field, previous, value):
        """Only a pre-bound Password item's password may rotate. Never put values in argv."""
        with _safe(_DENIED), consumers._profile(self.root, device=self.device) as store:
            self._check(store)
            if self.grant['fields'][field] != 'rotate' or not 0 < len(value.encode()) <= secrets.MAX_SECRET_BYTES:
                raise SkillError('MSS input is not authorized for rotation or exceeds the storage limit.')
            sid = self.grant['inputs'][field]['id']
            ref = store.get(self.project, secrets.KIND_ENTRY, sid)['data']
            vault, item = ref['vault'], ref['item']
            with _safe('MSS rotation unavailable. Check the dedicated Password item and service-account permissions.'):
                token = secrets._get_os_store(store).get(secrets.service_key(secrets._get_local_config(store), vault))
                op, env = secrets._op_cli(token.decode('ascii') if token else '')
                opts = dict(env=env, timeout=20, stderr=subprocess.DEVNULL, check=True)
                result = subprocess.run([op, 'item', 'get', item, '--vault', vault, '--format=json'],
                                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, **opts)
                doc = json.loads(result.stdout)
                if (doc['id'] != item or doc['vault']['id'] != vault or doc['category'] != 'PASSWORD'
                        or doc.get('files') or ref['field'] != 'password'):
                    raise ValueError('Expected a dedicated Password item')
                password, = [f for f in doc['fields'] if f['id'] == 'password' and f['type'] == 'CONCEALED']
                if password['value'] != previous:
                    raise SkillError('MSS credential changed during refresh. Reload the profile; nothing overwritten.')
                password['value'] = value
            self._check(store)
            with _safe('MSS rotation unconfirmed. Inspect the bound item and write permission before retrying.'):
                subprocess.run([op, 'item', 'edit', item, '--vault', vault], input=json.dumps(doc).encode(),
                               stdout=subprocess.DEVNULL, **opts)
                try:
                    verified = self.read(field) == value
                except SkillError:
                    verified = False
                if not verified:
                    raise ValueError('Readback failed')

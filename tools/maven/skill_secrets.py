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


_DENIED = 'MSS unavailable. Check the workspace, 1Password access and connector account on this machine.'
_LOCAL = 'Local 1Password check did not finish. Try again in a moment.'


@contextmanager
def _safe(message, local=None):
    """Reads that change nothing pass `local`, so a failed local read is not reported as a bad link or access."""
    try:
        yield
    except SkillError:
        raise
    except secrets.AccessError as exc:
        raise SkillError(str(exc)) from None
    except sqlite3.Error:
        raise SkillError(local or message) from None
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, MemoryClientError):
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


# Existing device-local profile rows are reference metadata, not an authentication route.
_LINKS = 'desktop'


def _selector(skill, profile):
    if not skills.SLUG.fullmatch(skill) or not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,47}', profile or ''):
        raise SkillError('Select an installed skill slug and a named sign-in profile for that skill.')
    return f'{skill}:{profile}'


def _permitted(store, refs):
    default = secrets._require_access(secrets._get_local_config(store))
    with _safe('MSS link requires exact vault and item IDs.'):
        for ref in refs.values():
            if secrets._parse_1password_ref(ref['reference']) != ref:
                raise SkillError('MSS link does not match its recorded vault, item and field.')
    return default


def linked_inputs(store, skill, profile):
    """Local picker metadata only. Preserve each explicitly linked vault and item."""
    grant = consumers._grant(store, _LINKS, _selector(skill, profile))
    if not grant:
        return {}
    with _safe(_DENIED, _LOCAL):
        _permitted(store, grant['inputs'])
    return grant['inputs']


def _check_items(store, refs, fields=None, name=None):
    """Writable Password items belong to one profile, never to another profile or program."""
    if not consumers._has_grants_table(store):
        return
    items = {(ref['vault'], ref['item']): (fields or {}).get(key) == 'rotate' for key, ref in refs.items()}
    writable = any(items.values())
    rows = store.db.execute('SELECT project, name, grant_json FROM maven_secret_consumers WHERE device=?',
                            (store.device_id,))
    for project, other, raw in rows:
        if project == _LINKS:
            if other == name:
                continue
            grant = json.loads(raw)
            for key, ref in grant['inputs'].items():
                target = (ref['vault'], ref['item'])
                if target in items and (items[target] or grant['fields'][key] == 'rotate'):
                    raise consumers.ConsumerError('in_use')
        elif writable:
            grant = json.loads(raw)
            if 'program' not in grant:
                continue
            for entry in grant['inputs'].values():
                row = store.get(project, secrets.KIND_ENTRY, entry['id'])
                if row and row['revision'] == entry['revision'] and not row['data']['revoked']:
                    if items.get((row['data']['vault'], row['data']['item'])):
                        raise consumers.ConsumerError('in_use')


def _direct_project(store):
    project = resolve_workspace_project(Path.cwd(), store.list(kind='workspace'), store.device_id)
    if not project:
        raise SkillError('MSS workspace unavailable. Run from the enrolled project on this device.')
    return project


def link(store, skill, profile, inputs, *, project=None, validate_input=None, recheck=None):
    """Link once for enrolled workspaces and local Nexus collection. Never replace a different link."""
    name = _selector(skill, profile)
    with _safe('Check the installed skill and use exact vault and item IDs in each op:// reference.'):
        module, fields = _installed(skill)
        refs = {}
        for pair in inputs:
            field, _, value = pair.partition('=')
            ref = secrets._parse_1password_ref(value)
            if field not in fields or field in refs:
                raise SkillError('Use each documented input exactly once.')
            if fields[field] == 'rotate' and ref['field'] != 'password':
                raise SkillError('For rotating fields use op://VAULT_ID/ITEM_ID/password with a dedicated Password item.')
            refs[field] = ref
    if refs.keys() != fields.keys():
        raise SkillError('Required 1Password fields: ' + ', '.join(sorted(fields)))
    if len({(r['vault'], r['item']) for r in refs.values()}) != len(refs):
        raise SkillError('Use separate items for each credential.')
    project = project or _direct_project(store)
    grant = dict(skill=skill, profile=profile, module=module.name, fields=fields, inputs=refs)
    if validate_input:
        consumers._scope(store, project)
        default = _permitted(store, refs)
        with consumers._stage('token'):
            token = secrets._service_token(store, default)
        for field, ref in refs.items():
            with consumers._stage('provider'):
                value = consumers._read_input(ref, token)
            validate_input(field, value)
    with store.transaction():
        if recheck:
            recheck()
        consumers._scope(store, project)
        current = _permitted(store, refs)
        if validate_input and (current != default or secrets._service_token(store, current) != token):
            raise consumers.ConsumerError('binding_changed')
        prior = consumers._grant(store, _LINKS, name)
        if prior and prior != grant:
            raise SkillError('This account already has a different link. Review it before unlinking.')
        _check_items(store, refs, fields, name)
        if not prior:
            store.db.execute(consumers._SCHEMA)
            store.db.execute('INSERT INTO maven_secret_consumers(device,project,name,grant_json) VALUES(?,?,?,?)',
                             (store.device_id, _LINKS, name, json.dumps(grant)))
    return dict(status='linked', skill=skill, profile=profile)


def unlink(store, skill, profile):
    name = _selector(skill, profile)
    if consumers._has_grants_table(store):
        with store.transaction():
            consumers._scope(store, _direct_project(store))
            store.db.execute('DELETE FROM maven_secret_consumers WHERE device=? AND project=? AND name=?',
                             (store.device_id, _LINKS, name))
    return dict(status='unlinked', skill=skill, profile=profile)


def _binding(store, skill, profile, service):
    name = _selector(skill, profile)
    workspace = None
    if service:
        with _safe('MSS service workspace missing. Select Nexus on this device.', _LOCAL):
            project = read_private(store.root / 'nexus-project')['project_id']
            workspace, = (row['data']['path'] for row in store.list(project, 'workspace')
                          if row['data']['device_id'] == store.device_id and not row['data']['detached'])
            consumers._scope(store, project, service_workspace=workspace)
    else:
        project = _direct_project(store)
        consumers._scope(store, project)
    grant = consumers._grant(store, _LINKS, name)
    if not grant:
        secrets._require_access(secrets._get_local_config(store))
        raise SkillError(f'MSS link missing. Run maven-secrets link {skill} {profile} with the documented inputs.')
    return project, workspace, name, grant, _permitted(store, grant['inputs'])


def check_binding(store, skill, profile, *, service=True):
    """Readiness only; no provider or key-store access."""
    with _safe(_DENIED, _LOCAL):
        _binding(store, skill, profile, service)


def open_skill(skill, profile, module_file):
    if os.environ.get('MAVEN_ROLE') == 'worker':
        raise SkillError('A plain worker cannot use MSS. Return the need to the project leader.')
    with _safe('MSS skill unavailable or modified. Verify the installed release and use its MAVEN interpreter.'):
        module, fields = _installed(skill)
        if Path(module_file).resolve(strict=True) != module:
            raise ValueError('Wrong release')
    service = os.environ.get('MAVEN_SKILL_SERVICE') == '1'
    with _safe(_DENIED, _LOCAL), consumers._installation() as store, store.transaction(write=False):
        if service and Path.cwd() != store.root and Path.cwd().parent != store.root:
            raise SkillError('MSS service scope requires the authorized local collector.')
        project, workspace, name, grant, default = _binding(store, skill, profile, service)
        if grant['module'] != module.name or grant['fields'] != fields:
            raise SkillError('MSS input contract changed. Review the installed skill and replace its link.')
        return _Binding(store.root, store.device_id, project, workspace, name, grant, module, default)


class _Binding:
    def __init__(self, root, device, project, workspace, name, grant, module, default):
        self.default = default
        self.root, self.device, self.project = root, device, project
        self.workspace, self.name, self.grant, self.module = workspace, name, grant, module

    def _check(self, store):
        with _safe(_DENIED), store.transaction(write=False):
            if (Path.home() / '.maven/skills' / self.grant['skill']).resolve(strict=True) != self.module.parent:
                raise ValueError('Skill replaced')
            consumers._scope(store, self.project, service_workspace=self.workspace)
            if consumers._grant(store, _LINKS, self.name) != self.grant:
                raise SkillError('MSS link changed. Restart the operation with the current profile.')
            if secrets._require_access(secrets._get_local_config(store)) != self.default:
                raise SkillError('MSS service account changed. Restart the operation.')

    def read(self, field):
        with _safe(_DENIED), consumers._installation(self.root, device=self.device) as store:
            self._check(store)
            ref = self.grant['inputs'][field]
            with _safe('MSS credential unavailable. Check this device’s service token and bound item.'):
                value = consumers._read_input(ref, secrets._service_token(store, ref['vault']))
            self._check(store)
            return value

    def replace(self, field, previous, value):
        """Only a pre-bound Password item's password may rotate. Never put values in argv."""
        with _safe(_DENIED), consumers._installation(self.root, device=self.device) as store:
            self._check(store)
            if self.grant['fields'][field] != 'rotate' or not 0 < len(value.encode()) <= secrets.MAX_SECRET_BYTES:
                raise SkillError('MSS input is not authorized for rotation or exceeds the storage limit.')
            ref = self.grant['inputs'][field]
            vault, item = ref['vault'], ref['item']
            with _safe('MSS rotation unavailable. Check the dedicated Password item and edit permission.'):
                _check_items(store, {field: ref}, self.grant['fields'], self.name)
                op, env = secrets._op_cli(secrets._service_token(store, vault).decode('ascii'))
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

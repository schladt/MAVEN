"""Named, device-local consumer bindings. Never pass values through runtime IPC or MCP."""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys

from . import daemon, portfolio, recovery, secrets, service
from .hooks.adapters import resolve_workspace_project
from .store import Store


# These approvals are device-local, unlike the versioned reference metadata.
_SCHEMA = '''CREATE TABLE IF NOT EXISTS maven_secret_consumers(
    device TEXT NOT NULL, project TEXT NOT NULL, name TEXT NOT NULL, grant_json TEXT NOT NULL,
    PRIMARY KEY(device, project, name))'''
_NAME = re.compile(r'[a-zA-Z][a-zA-Z0-9_.-]{0,47}')
_TOKEN = '1password:service_account_token'


class ConsumerError(ValueError):
    """Only a fixed failure category may cross the CLI or MCP boundary."""


@contextmanager
def _stage(category):
    try:
        yield
    except ConsumerError:
        # A narrower stage already reduced this failure to a fixed category.
        raise
    except subprocess.TimeoutExpired:
        raise ConsumerError(category + '_timeout') from None
    except (OSError, ValueError, TypeError, SyntaxError, KeyError, sqlite3.Error, subprocess.SubprocessError):
        # Provider errors, bad UTF-8, parser diagnostics and child exceptions can contain private data.
        raise ConsumerError(category) from None


def _backend():
    if sys.platform == 'darwin':
        return 'macos_keychain'
    if sys.platform.startswith('linux'):
        return 'linux_secret_service'
    raise ValueError('Use an enrolled Mac or Linux workstation.')


def _installation_root():
    """Use the same per-user data directory as the managed service."""
    if root := os.environ.get('MAVEN_ROOT'):
        return Path(root)
    home = Path.home()
    unit = daemon._inspect_unit(daemon._unit_context(
        platform_name=None, name=None, home=home, uid=None, user=None, env=None))
    if unit['exists']:
        if not unit['managed']:
            raise ValueError('Cannot identify the managed MAVEN service.')
        return Path(unit['root'])
    return home / '.local/share/maven/profile'


@contextmanager
def _installation(root=None, *, instance=None, device=None):
    with _stage('workspace'):
        root = root or _installation_root()
        status = service.request(root, 'system.status', {}, instance=instance)
        if device is not None and status['device_id'] != device:
            raise ValueError('MAVEN device changed. Reconnect this project.')
        path, _ = daemon._validate_root(root, expected_device=status['device_id'], uid=os.geteuid(), platform_name=sys.platform)
        store = Store(path)
    with closing(store):
        with _stage('workspace'):
            if store.device_id != status['device_id']:
                raise ValueError('Local device identity changed.')
        yield store


def _scope(store, project, source=None, *, service_workspace=None):
    portfolio.uid(project)
    rec = store.get(project, 'project', project)
    if (not rec or rec['data'].get('state') != 'active' or store.revoked(store.device_id)
            or not store.permitted(project, 'project', project, destination='model')
            or recovery.held(store, capability='jobs') or recovery.held(store, capability='network')):
        raise ValueError('This project or device is not active for approved consumers.')
    if service_workspace is not None:
        from .nexus_scope import _workspace
        from .private_files import read_private
        if (read_private(store.root / 'nexus-project') != dict(device_id=store.device_id, project_id=project)
                or not _workspace(store, project, Path(service_workspace))):
            raise ValueError('Restore the authorized Nexus service workspace.')
        return
    if source is not None and source != project:
        from .nexus_memory import authorized
        if not authorized(store, source, store.device_id):
            raise ValueError('Cross-project consumers require the enrolled Nexus workspace.')
        return
    if (os.environ.get('MAVEN_PROJECT_ID') not in (None, '', project)
            or resolve_workspace_project(Path.cwd(), store.list(kind='workspace'), store.device_id) != project):
        raise ValueError('Run from the exact enrolled project workspace on this device.')


def _program(filename):
    path = Path(filename)
    if not path.is_absolute() or path.suffix != '.py' or path.resolve(strict=True) != path:
        raise ValueError('Select a physical absolute Python consumer path.')
    with path.open('rb') as f:
        st = os.fstat(f.fileno())
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077
                or st.st_nlink != 1 or not 0 < st.st_size <= 256 * 1024):
            raise ValueError('Use an owner-private, single-link consumer of at most 256 KiB.')
        source = f.read(256 * 1024 + 1)
    compile(source.decode('utf-8'), '<approved consumer>', 'exec')
    return source, hashlib.sha256(source).hexdigest()


def _has_grants_table(store):
    return store.db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='maven_secret_consumers'").fetchone()


def _grant(store, project, name):
    if not _has_grants_table(store):
        return None
    row = store.db.execute('SELECT grant_json FROM maven_secret_consumers WHERE device=? AND project=? AND name=?',
                           (store.device_id, project, name)).fetchone()
    return json.loads(row[0]) if row else None


def _check(store, project, name, grant, source, *, service_workspace=None):
    _scope(store, project, source, service_workspace=service_workspace)
    if not grant or grant != _grant(store, project, name):
        raise ValueError('No current local approval for this consumer.')
    cfg = secrets._get_local_config(store)
    secrets._require_access(cfg, grant['vault_id'])
    if (cfg['os_backend'] != _backend() or cfg['os_store_locked'] or not cfg['unattended_enabled']
            or grant['vault_id'] not in cfg['1password_allowed_vaults']):
        raise ValueError('The local service-account binding is missing or changed.')
    for entry in grant['inputs'].values():
        record = store.get(project, secrets.KIND_ENTRY, entry['id'])
        if not record or record['revision'] != entry['revision']:
            raise ValueError('A bound credential reference changed or was revoked.')
        data = record['data']
        if (data['mode'] != '1password' or data['access_mode'] != 'service_account_unattended'
                or data['vault'] != grant['vault_id'] or data['created_by_device'] != store.device_id
                or data['authorized_consumers'] != [name] or data['requires_approval'] or data['revoked']
                or data['rotation_required'] or not store.permitted(project, secrets.KIND_ENTRY, entry['id'])):
            raise ValueError('Credential not approved on this device.')


# Execute the exact pinned bytes, never reopen the script after validating its digest.
# Use the same buffered stream for the script and the adapter's subsequent JSON input.
_BOOT = 'import sys,json;exec(compile(json.loads(sys.stdin.readline()),"<approved consumer>","exec"),{"__name__":"__main__"})'


def _execute(store, project, name, source):
    with _stage('approval'):
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise ValueError('Select a named consumer.')
        grant = _grant(store, project, name)
        if grant and 'skill' in grant:
            raise ValueError('Use the installed skill, not a generic program.')
        _check(store, project, name, grant, source)
    with _stage('program'):
        program, pin = _program(grant['program'])
        if pin != grant['sha256']:
            raise ValueError('Consumer changed. Remove and set up the binding again.')
    with _stage('provider'):
        values = {}
        for field, entry in grant['inputs'].items():
            raw, meta = secrets.resolve_secret_bytes(store, dict(project_id=project, secret_id=entry['id'],
                consumer_id=name, purpose='approved_project_consumer', unattended=True))
            if not raw or len(raw) > secrets.MAX_SECRET_BYTES or meta['mode'] != '1password':
                raise ValueError('Credential is unavailable.')
            values[field] = raw.decode('utf-8')
        payload = (json.dumps(program.decode('utf-8')) + '\n' + json.dumps(values) + '\n').encode('ascii')
    # A withdrawal, workspace change or replacement during provider I/O invalidates this run.
    with _stage('reauthorization'), store.transaction():
        _check(store, project, name, grant, source)
        secrets._audit(store, event_type='consumer.run', project_id=project, secret_id=None,
                       consumer_id=name, status='authorized')
    with _stage('execution'):
        result = subprocess.run([sys.executable, '-ISB', '-c', _BOOT], input=payload, cwd='/',
                                env={'PATH': '/usr/bin:/bin'}, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=60, start_new_session=True)
    ok = result.returncode == 0
    with _stage('outcome_unknown'), store.transaction():
        secrets._audit(store, event_type='consumer.run', project_id=project, secret_id=None,
                       consumer_id=name, status='success' if ok else 'failed')
    return {'success': True} if ok else {'success': False, 'failure': 'nonzero_exit'}


def run(root, project, name=None, *, instance=None, device=None, target=None):
    """No caller-selected arguments, references, grant flags, files or output channel."""
    with _installation(root, instance=instance, device=device) as store:
        source = project
        if target is not None:
            project = target
        with _stage('workspace'), store.transaction(write=False):
            _scope(store, project, source)
            if name is None:
                if not _has_grants_table(store):
                    return {'consumers': []}
                rows = store.db.execute('SELECT name FROM maven_secret_consumers WHERE device=? AND project=? ORDER BY name',
                                        (store.device_id, project))
                return {'consumers': [row[0] for row in rows]}
        return _execute(store, project, name, source)

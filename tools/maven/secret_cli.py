"""Local maven-secrets. Review metadata on a foreground terminal, never receive values from agents."""
from __future__ import annotations

import argparse
from contextlib import closing
import getpass
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import warnings

from . import cli, daemon, peer_setup, portfolio, secret_consumers as consumers, secrets, service
from .store import Store


_ID = re.compile(r'[a-z2-7]{26}')


def _plan(store, project, plan):
    if (not isinstance(plan, dict) or plan.keys() != {'device_id', 'vault_id', 'token_source', 'consumers'}
            or plan['device_id'] != store.device_id or not _ID.fullmatch(plan['vault_id'])
            or not isinstance(plan['consumers'], list) or not 1 <= len(plan['consumers']) <= 32):
        raise ValueError('Review the exact live device, vault ID and 1–32 consumer definitions.')
    source = plan['token_source']
    if source not in ('prompt', 'current'):
        portfolio.uid(source)
    cfg = secrets._get_local_config(store)
    if (cfg['os_store_locked'] or cfg['1password_allowed_vaults'] not in ([], [plan['vault_id']])
            or cfg['os_backend'] not in ('isolated_file', 'os_auto', consumers._backend())):
        raise ValueError('Existing device policy conflicts with this setup.')
    if cfg['os_backend'] == 'isolated_file' and (cfg['unattended_enabled'] or store.db.execute(
            'SELECT 1 FROM maven_local_secrets LIMIT 1').fetchone() or (store.root / 'local_os_store').exists()):
        raise ValueError('Review existing isolated credentials before changing the backend.')
    approved = {}
    for item in plan['consumers']:
        if (not isinstance(item, dict) or item.keys() != {'name', 'program', 'inputs'}
                or not consumers._NAME.fullmatch(item['name']) or item['name'] in approved
                or not isinstance(item['inputs'], dict) or not 1 <= len(item['inputs']) <= 16):
            raise ValueError('Invalid or repeated consumer definition.')
        name = item['name']
        if consumers._grant(store, project, name):
            raise ValueError('Remove the existing grant before replacing it.')
        _, pin = consumers._program(item['program'])
        bindings = {}
        for field, reference in item['inputs'].items():
            ref = secrets._parse_1password_ref(reference)
            if (not consumers._NAME.fullmatch(field) or ref['vault'] != plan['vault_id']
                    or not _ID.fullmatch(ref['item'])):
                raise ValueError('Use exact IDs within the selected automation vault.')
            sid = f'{store.device_id}:{name}:{field}'
            old = store.get(project, secrets.KIND_ENTRY, sid)
            if old and (not old['data'].get('revoked') or old['data'].get('created_by_device') != store.device_id):
                raise ValueError('A different credential registration already owns this ID.')
            bindings[field] = dict(id=sid, reference=reference, previous=old['revision'] if old else None)
        approved[name] = dict(program=item['program'], sha256=pin, inputs=bindings, vault_id=plan['vault_id'])
    return dict(project_id=project, device_id=store.device_id, backend=consumers._backend(), old_backend=cfg['os_backend'],
                vault_id=plan['vault_id'], token_source=source, consumers=approved)


def _keyring(device):
    return (secrets.MacOSKeychainOSStore(device) if consumers._backend() == 'macos_keychain'
            else secrets.LinuxSecretServiceOSStore(device))


def _token(source, current):
    if source == 'prompt':
        with warnings.catch_warnings():
            warnings.simplefilter('error', getpass.GetPassWarning)
            value = getpass.getpass('Device service-account token (hidden): ').strip().encode()
    elif source == 'current':
        value = current
    else:
        value = _keyring(source).get(consumers._TOKEN)
    if not value or not value.startswith(b'ops_') or not value.isascii() or any(c <= 32 for c in value):
        raise ValueError('A valid local service-account credential is required.')
    if current is not None and current != value:
        raise ValueError('Another token already exists. Nothing replaced.')
    return value


def _verify_vault(token, vault_id):
    op, env = secrets._op_cli(token.decode('ascii'))
    result = subprocess.run([op, 'vault', 'list', '--format', 'json'], env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20)
    vaults = json.loads(result.stdout) if not result.returncode else None
    if (not isinstance(vaults, list) or len(vaults) != 1 or vaults[0].get('id') != vault_id
            or not vaults[0].get('name') or vaults[0]['name'].strip().casefold() in secrets.FORBIDDEN_1P_SERVICE_VAULTS):
        raise ValueError('Expected one dedicated automation vault matching the reviewed ID.')


def _install(store, project, plan, review, terminal):
    target = _keyring(store.device_id)
    existing = target.get(consumers._TOKEN)
    token = _token(review['token_source'], existing)
    _verify_vault(token, review['vault_id'])
    # Provider reads precede any persistent changes. Resolution is not proof the external API accepts the credential.
    for grant in review['consumers'].values():
        for binding in grant['inputs'].values():
            result = secrets._default_1password_driver(dict(secrets._parse_1password_ref(binding['reference']),
                access_mode='service_account_unattended', service_account_token=token.decode('ascii')))
            if not 0 < len(result['value_bytes']) <= secrets.MAX_SECRET_BYTES:
                raise ValueError('Invalid credential size.')
            result['value_bytes'].decode('utf-8')
    with store.transaction():
        consumers._scope(store, project)
        if (_plan(store, project, plan) != review or peer_setup._console() != terminal
                or target.get(consumers._TOKEN) != existing):
            raise ValueError('Stale owner review.')
        secrets.handle(store, 'secret.config.set', dict(default_mode='1password', os_backend=review['backend'],
            unattended_enabled=True, **{'1password_allowed_vaults': [review['vault_id']]}))
        store.db.execute(consumers._SCHEMA)
        for name, grant in review['consumers'].items():
            entries = {}
            for field, item in grant['inputs'].items():
                saved = secrets.handle(store, 'secret.1password.register', dict(project_id=project, secret_id=item['id'],
                    reference=item['reference'], access_mode='service_account_unattended', authorized_consumers=[name],
                    requires_approval=False))
                entries[field] = dict(id=item['id'], revision=saved['revision'])
            store.db.execute('INSERT INTO maven_secret_consumers VALUES(?,?,?,?)',
                             (store.device_id, project, name, json.dumps(dict(grant, inputs=entries))))
        # Last non-transactional action: no overwrite of a different key, no deletion of the prior device binding.
        # A failed SQLite commit can leave only an identical OS token; retry can adopt it after fresh review.
        if existing is None:
            secrets.handle(store, 'secret.1password.set_service_token', {'value': token.decode('ascii')})
        if target.get(consumers._TOKEN) != token:
            raise ValueError('Service account readback failed.')
    return {'status': 'configured', 'consumers': sorted(review['consumers'])}


def _owner(options):
    terminal = peer_setup._console()
    project = portfolio.uid(options.project)
    status = service.request(options.root, 'system.status', {})
    root, device = daemon._validate_root(options.root, expected_device=status['device_id'],
                                         uid=os.geteuid(), platform_name=sys.platform)
    with closing(Store(root)) as store:
        if store.device_id != device:
            raise ValueError('Device changed.')
        consumers._scope(store, project)
        if options.action == 'setup':
            plan = json.loads(options.plan.read_text(encoding='utf-8'))
            review = _plan(store, project, plan)
            intent = ('Enable unattended 1Password with this single vault on this device. Trust these exact Python '
                      'programs to receive the selected fields on every invocation. Only reference metadata replicates. '
                      'Programs are not sandboxed. No old token is removed.')
        else:
            grant = consumers._grant(store, project, options.name)
            if not grant:
                raise ValueError('No such grant on this device.')
            review = dict(project_id=project, device_id=device, name=options.name, grant=grant)
            intent = 'Remove this local grant and revoke its unchanged references; leave the OS token and provider intact.'
        if (peer_setup._console() != terminal or cli._reviewer()('consumer.' + options.action, {'scope': intent}, review) is not True
                or peer_setup._console() != terminal):
            raise ValueError('Review declined, expired or lost foreground.')
        if options.action == 'setup':
            return _install(store, project, plan, review, terminal)
        with store.transaction():
            if consumers._grant(store, project, options.name) != grant:
                raise ValueError('Grant changed during review.')
            for entry in grant['inputs'].values():
                rec = store.get(project, secrets.KIND_ENTRY, entry['id'])
                if rec and rec['revision'] == entry['revision']:
                    secrets.handle(store, 'secret.revoke', dict(project_id=project, secret_id=entry['id']))
            store.db.execute('DELETE FROM maven_secret_consumers WHERE device=? AND project=? AND name=?',
                             (device, project, options.name))
        return {'status': 'removed'}


def main(argv=None):
    parser = argparse.ArgumentParser(description='Use a reviewed local 1Password consumer. No plaintext get or AWS fallback.')
    parser.add_argument('--root', required=True, type=Path)
    parser.add_argument('--project', required=True)
    actions = parser.add_subparsers(dest='action', required=True)
    actions.add_parser('list')
    actions.add_parser('use').add_argument('name')
    actions.add_parser('setup').add_argument('plan', type=Path)
    actions.add_parser('remove').add_argument('name')
    options = parser.parse_args(argv)
    try:
        if options.action in ('setup', 'remove'):
            result = _owner(options)
        else:
            result = consumers.run(options.root, options.project, getattr(options, 'name', None))
    except consumers.ConsumerError as exc:
        print(json.dumps({'status': 'held', 'failure': str(exc), 'next_action': 'Inspect before retrying.'}))
        return 2
    except (ValueError, TypeError, KeyError, OSError, EOFError, SyntaxError, sqlite3.Error, subprocess.SubprocessError,
            getpass.GetPassWarning, KeyboardInterrupt):
        print(json.dumps({'status': 'held', 'next_action': 'Check workspace, device, owner terminal, approved program and dedicated local vault. Inspect before retrying.'}))
        return 2
    print(json.dumps(result))
    return 0 if result.get('success', True) else 1


if __name__ == '__main__':
    sys.exit(main())

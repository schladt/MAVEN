"""Bind local Python consumers to 1Password references. Values never travel over MAVEN IPC."""
from __future__ import annotations

import argparse
import getpass
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import warnings

from . import secret_consumers as consumers, secrets, skill_secrets


_ID = re.compile(r'[a-z2-7]{26}')


def _inputs(options):
    if not consumers._NAME.fullmatch(options.name) or not _ID.fullmatch(options.vault_id) or len(options.input) > 16:
        raise ValueError('Use a consumer name, exact vault ID and 1–16 inputs.')
    refs = {}
    for item in options.input:
        field, _, reference = item.partition('=')
        ref = secrets._parse_1password_ref(reference)
        if not consumers._NAME.fullmatch(field) or field in refs or ref['vault'] != options.vault_id:
            raise ValueError('Use distinct input names and exact IDs within the selected automation vault.')
        refs[field] = ref
    return refs


def _binding_state(store, options, ids):
    """Only facts that can change while resolving the provider references."""
    consumers._scope(store, options.project)
    if consumers._grant(store, options.project, options.name):
        raise consumers.ConsumerError('already_configured')
    cfg = secrets._get_local_config(store)
    with consumers._stage('access'):
        secrets._require_access(cfg, options.vault_id)
    revisions = {}
    for sid in ids.values():
        old = store.get(options.project, secrets.KIND_ENTRY, sid)
        if old:
            if not old['data'].get('revoked') or old['data'].get('created_by_device') != store.device_id:
                raise consumers.ConsumerError('reference_conflict')
            revisions[sid] = old['revision']
    with consumers._stage('program'):
        _, pin = consumers._program(options.program)
    return pin, revisions


def _keyring(device):
    return (secrets.MacOSKeychainOSStore(device) if secrets._service_backend() == 'macos_keychain'
            else secrets.LinuxSecretServiceOSStore(device))


def _provision(store, vault_id):
    if not vault_id or not _ID.fullmatch(vault_id):
        raise consumers.ConsumerError('vault')
    cfg = secrets._get_local_config(store)
    backend = secrets._service_backend()
    if (store.revoked(store.device_id) or cfg['os_store_locked']
            or cfg['os_backend'] not in ('isolated_file', 'os_auto', backend)):
        raise consumers.ConsumerError('device_policy')
    if cfg['os_backend'] == 'isolated_file' and (cfg['unattended_enabled'] or store.db.execute(
            'SELECT 1 FROM maven_local_secrets LIMIT 1').fetchone() or (store.root / 'local_os_store').exists()):
        raise consumers.ConsumerError('isolated_credentials')
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', getpass.GetPassWarning)
            token = getpass.getpass('1Password service-account token (hidden): ').strip().encode()
    except (getpass.GetPassWarning, EOFError, KeyboardInterrupt):
        raise consumers.ConsumerError('private_input') from None
    with consumers._stage('vault'):
        _verify_vault(token, vault_id)
    access = dict(mode='service', vault_id=vault_id)
    with store.transaction():
        if store.revoked(store.device_id) or secrets._get_local_config(store) != cfg:
            raise consumers.ConsumerError('binding_changed')
        now = secrets._now_iso()
        changes = {'os_backend': backend, 'default_mode': '1password', 'unattended_enabled': True,
                   '1password_access': access}
        for key, value in changes.items():
            secrets._set_local_config_key(store, key, value, now)
        # Never use the unsuffixed recovery slot, even on a new device. A failed
        # database commit can leave only the same verified token for a retry.
        slot = secrets.service_key(changes, vault_id)
        with consumers._stage('token'):
            target = _keyring(store.device_id)
            current = target.get(slot)
            if current is None:
                target.put(slot, token)
                if target.get(slot) != token:
                    raise consumers.ConsumerError('token_readback')
            elif current != token:
                raise consumers.ConsumerError('token_conflict')
    return access


def _verify_vault(token, vault_id):
    op, env = secrets._op_cli(token.decode('ascii'))
    result = subprocess.run([op, 'vault', 'list', '--format', 'json'], env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20)
    vaults = json.loads(result.stdout) if not result.returncode else None
    if (not isinstance(vaults, list) or len(vaults) != 1 or not isinstance(vaults[0], dict)
            or vaults[0].get('id') != vault_id or not isinstance(vaults[0].get('name'), str)
            or not vaults[0]['name'].strip() or vaults[0]['name'].strip().casefold() in secrets.FORBIDDEN_1P_SERVICE_VAULTS):
        raise ValueError('Expected one dedicated automation vault matching the selected ID.')


def _install(store, options, *, recheck=None, instance=None, program_pin=None):
    with consumers._stage('inputs'):
        refs = _inputs(options)
    ids = {field: f'{store.device_id}:{options.name}:{field}' for field in refs}
    pin, revisions = _binding_state(store, options, ids)
    if program_pin is not None and pin != program_pin:
        raise consumers.ConsumerError('program_changed')
    with consumers._stage('token'):
        token = secrets._service_token(store, options.vault_id)
    with consumers._stage('provider'):
        for ref in refs.values():
            consumers._read_input(ref, token)
    if instance is not None:
        # Provider I/O may outlive a restart. Check before taking the SQLite write lock.
        with consumers._stage('workspace'):
            consumers.service.request(store.root, 'system.status', {}, instance=instance)
    with store.transaction():
        if recheck:
            recheck()
        if (_binding_state(store, options, ids) != (pin, revisions)
                or secrets._service_token(store, options.vault_id) != token):
            raise consumers.ConsumerError('binding_changed')
        skill_secrets._check_items(store, refs)
        entries = {}
        for field, sid in ids.items():
            saved = secrets.handle(store, 'secret.1password.register', dict(project_id=options.project, secret_id=sid,
                reference=refs[field]['reference'], access_mode='service_account_unattended',
                authorized_consumers=[options.name], requires_approval=False))
            entries[field] = dict(id=sid, revision=saved['revision'])
        grant = dict(program=options.program, sha256=pin, inputs=entries, vault_id=options.vault_id)
        store.db.execute(consumers._SCHEMA)
        store.db.execute('INSERT INTO maven_secret_consumers VALUES(?,?,?,?)',
                         (store.device_id, options.project, options.name, json.dumps(grant)))
    return {'status': 'configured', 'consumers': [options.name]}


def register(store, project, instance, kind, inputs, *, skill=None, profile=None, name=None,
             vault_id=None, program=None):
    """MCP registration only. Use existing device access and return no caller or provider data."""
    with consumers._stage('inputs'):
        if not inputs or len(inputs) > 16 or any(not consumers._NAME.fullmatch(key) for key in inputs):
            raise ValueError('Invalid input names')
        pairs = [f'{key}={value}' for key, value in inputs.items()]
    with consumers._stage('registration'):
        if kind == 'skill':
            with consumers._stage('skill'):
                skill_secrets.link(store, skill, profile, pairs, project=project)
            return {'status': 'linked'}
        if kind == 'program':
            with consumers._stage('program'):
                if not consumers._NAME.fullmatch(program):
                    raise ValueError('Use an existing local consumer name.')
                grant = consumers._grant(store, project, program)
                if (not grant or 'program' not in grant or grant['vault_id'] != vault_id
                        or grant['inputs'].keys() != inputs.keys()):
                    raise ValueError('Use the same program, vault and fields.')

                def check_pin():
                    consumers._check(store, project, program, grant, project)

                check_pin()
                options = argparse.Namespace(project=project, name=name, program=grant['program'],
                                             vault_id=vault_id, input=pairs)
            _install(store, options, instance=instance, program_pin=grant['sha256'], recheck=check_pin)
        else:
            raise consumers.ConsumerError('inputs')
    return {'status': 'configured'}


def _remove(store, project, name):
    with store.transaction():
        consumers._scope(store, project)
        grant = consumers._grant(store, project, name)
        if not grant:
            raise consumers.ConsumerError('not_configured')
        for entry in grant['inputs'].values():
            rec = store.get(project, secrets.KIND_ENTRY, entry['id'])
            if rec and rec['revision'] == entry['revision']:
                secrets.handle(store, 'secret.revoke', dict(project_id=project, secret_id=entry['id']))
        store.db.execute('DELETE FROM maven_secret_consumers WHERE device=? AND project=? AND name=?',
                         (store.device_id, project, name))
    return {'status': 'removed'}


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse normally echoes unknown options and rejected values.
        super().error('Invalid arguments. See --help. Never pass tokens or plaintext values.')


def _manage(store, options):
    if options.action == 'access':
        if options.mode == 'provision':
            return _provision(store, options.vault_id)
        if options.mode == 'show':
            return secrets.handle(store, 'secret.access.get')
        with consumers._stage('access'):
            return secrets.handle(store, 'secret.access.set', dict(mode=options.mode))
    if options.action == 'unlink':
        return skill_secrets.unlink(store, options.skill, options.profile)
    if options.action == 'remove':
        return _remove(store, options.project, options.name)
    if options.action == 'link':
        return skill_secrets.link(store, options.skill, options.profile, options.input)
    return _install(store, options)


def main(argv=None):
    parser = _Parser(prog='maven-secrets', description='Manage named local 1Password consumers. No plaintext get.')
    parser.add_argument('--root', type=Path, help='Data directory if not using the installed user service')
    parser.add_argument('--project', metavar='UUID', help='Project for a fixed program')
    actions = parser.add_subparsers(dest='action', required=True)
    access = actions.add_parser('access', help='Manage this device’s single 1Password service vault')
    modes = access.add_subparsers(dest='mode', required=True)
    modes.add_parser('show', help='Show local access without opening the key store')
    modes.add_parser('disabled', help='Block new reads, setup and rotation; cached sessions continue')
    modes.add_parser('service', help='Resume the provisioned service vault')
    provision = modes.add_parser('provision', allow_abbrev=False, help='Enter the service token privately on this device')
    provision.add_argument('--vault-id', required=True, help='Exact ID of the only vault visible to the service account')
    for action in ('link', 'unlink'):
        cmd = actions.add_parser(action, allow_abbrev=False, help=f'{action.capitalize()} a skill account across projects')
        cmd.add_argument('skill', metavar='SLUG')
        cmd.add_argument('profile', metavar='ACCOUNT', help='Named sign-in profile of this connector')
        if action == 'link':
            cmd.add_argument('--input', action='append', required=True, metavar='FIELD=op://VAULT_ID/ITEM_ID/FIELD')
    actions.add_parser('list', help='List names approved on this device')
    actions.add_parser('use', help='Run the pinned program with its bound inputs').add_argument('name')
    setup = actions.add_parser('setup', allow_abbrev=False, help='Bind a pinned program to the active service vault',
                               description='Enable unattended access for this program. It is not sandboxed.')
    setup.add_argument('name')
    setup.add_argument('--program', required=True, metavar='ABS.py', help='Absolute, owner-private Python file')
    setup.add_argument('--vault-id', required=True, help='Exact 26-character automation vault ID')
    setup.add_argument('--input', action='append', required=True, metavar='FIELD=op://VAULT_ID/ITEM_ID/FIELD',
                       help='Repeat for 1–16 distinct inputs; references only')
    actions.add_parser('remove', help='Remove the binding and revoke unchanged references only').add_argument('name')
    options = parser.parse_args(argv)
    if options.action in ('setup', 'remove', 'list', 'use') and not options.project:
        parser.error('Supply --project UUID for project consumers.')
    if options.action in ('link', 'unlink', 'access') and options.project:
        parser.error('Device-wide operation; omit --project.')
    try:
        if os.environ.get('MAVEN_ROLE') == 'worker' or os.environ.get('MAVEN_SKILL_SERVICE'):
            raise consumers.ConsumerError('workspace')
        if options.action in ('list', 'use'):
            result = consumers.run(options.root, options.project, getattr(options, 'name', None))
        else:
            with consumers._installation(options.root) as store:
                result = _manage(store, options)
    except (skill_secrets.SkillError, secrets.AccessError) as exc:
        print(json.dumps({'status': 'held', 'next_action': str(exc)}))
        return 2
    except consumers.ConsumerError as exc:
        next_action = {
            'access': 'Check maven-secrets access show. Provision one service vault or resume it with access service.',
            'inputs': 'Use distinct inputs with exact vault and item IDs. See maven-secrets setup --help.',
            'already_configured': 'Use list to inspect bindings. To replace one, remove NAME first.',
            'in_use': 'Use a dedicated Password item for each writable connector field.',
            'isolated_credentials': 'Existing isolated credentials prevent a backend switch. No credentials were moved.',
            'device_policy': 'Check the local OS store and the single dedicated automation vault for this device.',
            'provider': 'Check the service account can read the exact item and field in the dedicated vault.',
            'provider_timeout': '1Password did not respond. Check connectivity and access before retrying.',
            'not_configured': 'Use list to see bindings on this device.',
            'private_input': 'Hidden entry cancelled or unavailable. Nothing saved. Run access provision --vault-id ID in a private terminal.',
            'token': 'Check the OS store and maven-secrets access show. Use access provision --vault-id ID for private setup.',
            'token_conflict': 'This vault already has a different OS credential. Nothing replaced.',
            'token_readback': 'OS credential write unconfirmed. Check the OS store before retrying.',
            'vault': 'Check that the service account sees only the selected dedicated automation vault.',
            'binding_changed': 'Check the program, references and OS credential. No binding was installed.',
            'workspace': 'Check the local MAVEN service. Project commands also require the enrolled workspace and UUID.',
        }.get(str(exc), 'Inspect the binding and any external effects before retrying.')
        print(json.dumps({'status': 'held', 'failure': str(exc), 'next_action': next_action}))
        return 2
    except (ValueError, TypeError, KeyError, OSError, EOFError, SyntaxError, sqlite3.Error, subprocess.SubprocessError,
            getpass.GetPassWarning, KeyboardInterrupt):
        print(json.dumps({'status': 'held', 'next_action': 'Check workspace, device and local binding before retrying.'}))
        return 2
    print(json.dumps(result))
    return 0 if result.get('success', True) else 1


if __name__ == '__main__':
    sys.exit(main())

"""Bind local Python consumers to 1Password references. Values never travel over MAVEN IPC."""
from __future__ import annotations

import argparse
import getpass
import json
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
    if options.token_source not in ('prompt', 'current') or bool(options.skill) != options.service or (
            options.program and options.profile):
        raise ValueError('Select a fixed program or a service skill.')
    refs = {}
    for item in options.input:
        field, _, reference = item.partition('=')
        ref = secrets._parse_1password_ref(reference)
        if (not consumers._NAME.fullmatch(field) or field in refs or ref['vault'] != options.vault_id
                or not _ID.fullmatch(ref['item'])):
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
    if (cfg['os_store_locked']
            or cfg['os_backend'] not in ('isolated_file', 'os_auto', consumers._backend())):
        raise consumers.ConsumerError('device_policy')
    if cfg['os_backend'] == 'isolated_file' and (cfg['unattended_enabled'] or store.db.execute(
            'SELECT 1 FROM maven_local_secrets LIMIT 1').fetchone() or (store.root / 'local_os_store').exists()):
        raise consumers.ConsumerError('isolated_credentials')
    revisions = {}
    for sid in ids.values():
        old = store.get(options.project, secrets.KIND_ENTRY, sid)
        if old:
            if not old['data'].get('revoked') or old['data'].get('created_by_device') != store.device_id:
                raise consumers.ConsumerError('reference_conflict')
            revisions[sid] = old['revision']
    if options.skill:
        with consumers._stage('skill'), skill_secrets._safe('Invalid service skill.'):
            target = skill_secrets.setup_target(store, options)
    else:
        with consumers._stage('program'):
            _, pin = consumers._program(options.program)
        target = dict(program=options.program, sha256=pin)
    return target, cfg, revisions


def _keyring(device):
    return (secrets.MacOSKeychainOSStore(device) if consumers._backend() == 'macos_keychain'
            else secrets.LinuxSecretServiceOSStore(device))


def _token(source, current):
    if source == 'prompt':
        with warnings.catch_warnings():
            warnings.simplefilter('error', getpass.GetPassWarning)
            value = getpass.getpass('Device service-account token (hidden): ').strip().encode()
    else:
        value = current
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
    if (not isinstance(vaults, list) or len(vaults) != 1 or not isinstance(vaults[0], dict)
            or vaults[0].get('id') != vault_id or not isinstance(vaults[0].get('name'), str)
            or not vaults[0]['name'].strip() or vaults[0]['name'].strip().casefold() in secrets.FORBIDDEN_1P_SERVICE_VAULTS):
        raise ValueError('Expected one dedicated automation vault matching the selected ID.')


def _install(store, options, *, validate_input=None, recheck=None, instance=None, program_pin=None):
    with consumers._stage('inputs'):
        refs = _inputs(options)
    ids = {field: f'{store.device_id}:{options.name}:{field}' for field in refs}
    binding, cfg, revisions = _binding_state(store, options, ids)
    if instance is not None:
        if (options.vault_id not in cfg['1password_allowed_vaults'] or not cfg['unattended_enabled']
                or cfg['os_backend'] != consumers._backend()):
            raise consumers.ConsumerError('device_policy')
        if program_pin is not None and binding['sha256'] != program_pin:
            raise consumers.ConsumerError('program_changed')
    slot = secrets.service_key(cfg, options.vault_id)
    if options.skill and (set(refs) != set(binding['fields']) or
                          any(ref['field'] != 'password' for ref in refs.values()) or
                          len({ref['item'] for ref in refs.values()}) != len(refs)):
        raise consumers.ConsumerError('skill_inputs')
    with consumers._stage('token'):
        target = _keyring(store.device_id)
        existing = target.get(slot)
        token = _token(options.token_source, existing)
    with consumers._stage('vault'):
        _verify_vault(token, options.vault_id)
    # Resolve every reference before writing any registration or OS credential.
    with consumers._stage('provider'):
        for field, ref in refs.items():
            result = secrets._default_1password_driver(dict(ref, access_mode='service_account_unattended',
                                                            service_account_token=token.decode('ascii')))
            if not 0 < len(result['value_bytes']) <= secrets.MAX_SECRET_BYTES:
                raise ValueError('Invalid credential size.')
            value = result['value_bytes'].decode('utf-8')
            if validate_input:
                validate_input(field, value)
    if instance is not None:
        # Provider I/O may outlive a restart. Check before taking the SQLite write lock.
        with consumers._stage('workspace'):
            consumers.service.request(store.root, 'system.status', {}, instance=instance)
    with store.transaction():
        if recheck:
            recheck()
        if (_binding_state(store, options, ids) != (binding, cfg, revisions)
                or target.get(slot) != existing):
            raise consumers.ConsumerError('binding_changed')
        if instance is None:
            vaults = cfg['1password_allowed_vaults']
            if not cfg.get('1password_primary_vault'):
                if len(vaults) > 1:
                    raise consumers.ConsumerError('device_policy')
                secrets._set_local_config_key(store, '1password_primary_vault',
                                              vaults[0] if vaults else options.vault_id, secrets._now_iso())
            secrets.handle(store, 'secret.config.set', dict(default_mode='1password', os_backend=consumers._backend(),
                unattended_enabled=True, **{'1password_allowed_vaults': [*vaults, options.vault_id]}))
        entries = {}
        for field, sid in ids.items():
            saved = secrets.handle(store, 'secret.1password.register', dict(project_id=options.project, secret_id=sid,
                reference=refs[field]['reference'], access_mode='service_account_unattended',
                authorized_consumers=[options.name], requires_approval=False))
            entries[field] = dict(id=sid, revision=saved['revision'])
        grant = dict(binding, inputs=entries, vault_id=options.vault_id)
        store.db.execute(consumers._SCHEMA)
        store.db.execute('INSERT INTO maven_secret_consumers VALUES(?,?,?,?)',
                         (store.device_id, options.project, options.name, json.dumps(grant)))
        # Write last: a failed commit can leave the identical OS token, never a partial grant.
        if existing is None:
            target.put(slot, token)
        if target.get(slot) != token:
            raise consumers.ConsumerError('token_readback')
    return {'status': 'configured', 'consumers': [options.name]}


def register(store, project, instance, kind, inputs, *, skill=None, profile=None, name=None,
             vault_id=None, program=None):
    """MCP registration only. Use existing device access and return no caller or provider data."""
    with consumers._stage('inputs'):
        if not inputs or len(inputs) > 16 or any(not consumers._NAME.fullmatch(key) for key in inputs):
            raise ValueError('Invalid input names')
        pairs = [f'{key}={value}' for key, value in inputs.items()]
    with consumers._stage('registration'):
        if kind == 'desktop':
            with consumers._stage('desktop'), skill_secrets._safe('Invalid managed skill or references.'):
                skill_secrets.link(store, skill, profile, pairs, project=project)
            return {'status': 'linked'}
        options = argparse.Namespace(project=project, name=name, skill=skill, profile=profile,
                                     program=None, service=kind == 'service', token_source='current',
                                     vault_id=vault_id, input=pairs)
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
                options.program = grant['program']
            _install(store, options, instance=instance, program_pin=grant['sha256'], recheck=check_pin)
        elif kind == 'service':
            _install(store, options, instance=instance)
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


def _choose_access(store, mode=None, vaults=None):
    if mode is None:
        if not sys.stdin.isatty():
            raise consumers.ConsumerError('access')
        print('1Password for your MAVEN installation on this machine: full (all desktop vaults), '
              'restricted (vault IDs), or disabled (no new access; cached sessions continue)?', file=sys.stderr)
        mode = input().strip().lower()
        if mode == 'restricted' and not vaults:
            print('Allowed vault IDs, separated by spaces or commas:', file=sys.stderr)
            vaults = input().replace(',', ' ').split()
    if mode == 'show' and not vaults:
        return secrets.handle(store, 'secret.access.get')
    with consumers._stage('access'):
        return secrets.handle(store, 'secret.access.set', dict(mode=mode, vaults=vaults or []))


def _manage(store, options):
    if options.action == 'access':
        return _choose_access(store, options.mode, options.vault)
    if options.action == 'unlink':
        return skill_secrets.unlink(store, options.skill, options.profile)
    if options.action == 'remove':
        return _remove(store, options.project, options.name)
    if secrets.handle(store, 'secret.access.get')['mode'] == 'unconfigured':
        _choose_access(store)
    if options.action == 'link':
        with skill_secrets._safe('Check the installed skill and use only op:// vault, item and field references.'):
            return skill_secrets.link(store, options.skill, options.profile, options.input)
    return _install(store, options)


def main(argv=None):
    parser = _Parser(prog='maven-secrets', description='Manage named local 1Password consumers. No plaintext get.')
    parser.add_argument('--root', type=Path, help='Data directory if not using the installed user service')
    parser.add_argument('--project', metavar='UUID', help='Project for a fixed program or unattended service')
    actions = parser.add_subparsers(dest='action', required=True)
    access = actions.add_parser('access', help='Choose or show 1Password access for this user on this machine',
                                description='Applies to all your projects here. Full permits all desktop vaults; '
                                            'unattended work always needs its own service account. Disabled blocks new '
                                            '1Password reads, setup and rotation for both. Cached sessions and work in '
                                            'progress continue; OAuth grants are not revoked.')
    access.add_argument('mode', nargs='?', choices=('show', 'full', 'restricted', 'disabled'))
    access.add_argument('--vault', action='append', metavar='ID', help='Repeat for each allowed vault in restricted mode')
    for action in ('link', 'unlink'):
        cmd = actions.add_parser(action, allow_abbrev=False, help=f'{action.capitalize()} a skill account across projects')
        cmd.add_argument('skill', metavar='SLUG')
        cmd.add_argument('profile', metavar='ACCOUNT', help='Named sign-in profile of this connector')
        if action == 'link':
            cmd.add_argument('--input', action='append', required=True, metavar='FIELD=op://VAULT/ITEM/FIELD')
    actions.add_parser('list', help='List names approved on this device')
    actions.add_parser('use', help='Run the pinned program with its bound inputs').add_argument('name')
    setup = actions.add_parser('setup', allow_abbrev=False, help='Bind an unattended program or --service skill',
                               description='Enable unattended access for this program. It is not sandboxed.')
    setup.add_argument('name')
    target = setup.add_mutually_exclusive_group(required=True)
    target.add_argument('--program', metavar='ABS.py', help='Absolute, owner-private Python file')
    target.add_argument('--skill', metavar='SLUG', help='Installed managed skill, never an executable path')
    setup.add_argument('--profile', metavar='ACCOUNT', help='Named sign-in profile of this connector')
    setup.add_argument('--service', action='store_true', help='Separate unattended service grant from the selected Nexus workspace')
    setup.add_argument('--vault-id', required=True, help='Exact 26-character automation vault ID')
    setup.add_argument('--input', action='append', required=True, metavar='FIELD=op://VAULT_ID/ITEM_ID/FIELD',
                       help='Repeat for 1–16 distinct inputs; references only')
    setup.add_argument('--token-source', default='current', metavar='current|prompt',
                       help='Use this device’s current service token or enter it privately')
    actions.add_parser('remove', help='Remove the binding and revoke unchanged references only').add_argument('name')
    options = parser.parse_args(argv)
    if options.action in ('setup', 'remove', 'list', 'use') and not options.project:
        parser.error('Supply --project UUID for project consumers.')
    if options.action in ('link', 'unlink') and options.project:
        parser.error('Desktop links apply across projects on this device.')
    try:
        if options.action in ('list', 'use'):
            result = consumers.run(options.root, options.project, getattr(options, 'name', None))
        else:
            with consumers._installation(options.root) as store:
                result = _manage(store, options)
    except skill_secrets.SkillError as exc:
        print(json.dumps({'status': 'held', 'next_action': str(exc)}))
        return 2
    except consumers.ConsumerError as exc:
        next_action = {
            'access': 'Choose 1Password access in Nexus Settings or run maven-secrets access full, disabled, or restricted --vault ID (repeat --vault as needed).',
            'inputs': 'Use link SLUG ACCOUNT for desktop access. For service accounts use --project UUID setup --help.',
            'already_configured': 'Use list to inspect bindings. To replace one, remove NAME first.',
            'skill': 'Check installed skill integrity, profile and existing grants. --service requires the selected Nexus workspace.',
            'skill_inputs': 'Use the exact documented skill fields with a separate op://VAULT_ID/ITEM_ID/password per field.',
            'device_policy': 'Check the local OS store and the single dedicated automation vault for this device.',
            'provider': 'Check the service account can read the exact item and field in the dedicated vault.',
            'provider_timeout': '1Password did not respond. Check connectivity and access before retrying.',
            'not_configured': 'Use list to see bindings on this device.',
            'token': 'Check the OS credential or use --token-source prompt for hidden entry. No token was replaced.',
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

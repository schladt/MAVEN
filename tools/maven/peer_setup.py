"""Configure one local Herdr route for an already enrolled pair."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys

from . import daemon, peer_herdr, peer_identity
from .store import Store


def _release(args):
    command = peer_herdr.receiver_python(args['remote_python'])
    path = Path(command)
    parts = path.parts[:-4] if path.parts[-4:] == ('current', 'venv', 'bin', 'python') else path.parts
    if (not path.is_absolute() or str(path) != command or '..' in path.parts
            or any(part.casefold() in ('current', 'latest', 'active') for part in parts)):
        raise ValueError('Use the installed receiver at <prefix>/current/venv/bin/python.')
    if not args['receiver']:
        return None  # Only the destination can attest its own filesystem.
    prefix = peer_herdr._receiver_venv(path, installed=True)
    # A venv's final python symlink to a system binary is normal. Never replace
    # the venv path in the signed command with the system interpreter path.
    _, binary = daemon._validate_interpreter_binary(str(path), uid=os.geteuid(), source_path=path)
    files = [prefix, path.parent, Path(binary), Path(peer_herdr.__file__).resolve(strict=True)]
    stamps = []
    for item in files:
        info = item.stat()
        if info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o022:
            raise ValueError('Unsafe ownership or permissions in the staged receiver release.')
        stamps.append((str(item), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))
    return stamps


def _route(store, local_id, args, replace):
    peer = args['peer_id']
    if (store.device_id != local_id or peer == local_id or store.revoked(local_id)
            or [p['device_id'] for p in peer_identity.peers(store) if not p['revoked']] != [peer]):
        raise ValueError('Select the exact existing local device and its sole enrolled, unrevoked peer.')
    if store.db.execute('SELECT 1 FROM hm_routes WHERE peer=?', (peer,)).fetchone():
        raise ValueError('Existing TCP route: no automatic change of carrier.')
    review, prior = peer_herdr._review(store, args)
    if prior is None:
        if replace is not None:
            raise ValueError('No matching installed route.')
        return review, prior, None
    old, config = peer_herdr._authorized(store, peer, bool(prior['receiver']), prior['configuration'])
    if replace is not None and replace != config:
        raise ValueError('The installed route changed.')
    if dict(old, remote_python=peer_herdr.receiver_python(old['remote_python'])) == review:
        return review, prior, config
    if replace is None:
        raise ValueError(f'Route already installed. For intentional receiver rotation use --replace-configuration {config}.')
    if dict(old, remote_python=review['remote_python'], wake=review['wake']) != review:
        raise ValueError('Only the installed receiver executable and signed wake upgrade can change here.')
    return review, prior, None


def _run(options):
    root, local_id = daemon._validate_root(options.root, expected_device=options.local_id,
                                          uid=os.geteuid(), platform_name=sys.platform)
    args = dict(peer_id=options.peer_id, local_core=options.local_core, remote_core=options.remote_core,
                route=options.route, receiver=options.role == 'receiver', remote_root=options.receiver_root,
                remote_python=options.receiver_python, interval=options.interval)
    release = _release(args)
    database = root / 'maven.sqlite3'
    pinned = database.stat()
    with closing(Store(root)) as store:
        review, prior, installed = _route(store, local_id, args, options.replace_configuration)
        if installed:
            return dict(state='already_configured', configuration=installed)
        if release != _release(args) or not os.path.samestat(pinned, database.lstat()):
            raise ValueError('Receiver release or local profile changed.')
        result = peer_herdr._configure(store, review, prior, sole_peer=True)
        return dict(state='configured', **result)


def _parser():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ('root', 'local-id', 'peer-id', 'local-core', 'remote-core', 'route', 'receiver-root'):
        parser.add_argument('--' + name, required=True)
    parser.add_argument('--receiver-python', required=True, help='Installed <prefix>/current/venv/bin/python')
    parser.add_argument('--role', required=True, choices=('initiator', 'receiver'))
    parser.add_argument('--interval', type=int, default=60, help='Authenticated heartbeat seconds (10–300)')
    parser.add_argument('--replace-configuration', help='Exact existing route UUID for changing the receiver installation')
    return parser


def main():
    options = _parser().parse_args()
    try:
        if not sys.flags.isolated or not sys.dont_write_bytecode:
            raise ValueError('Use the installed python -IB -m tools.maven.peer_setup command.')
        receipt = _run(options)
    except KeyboardInterrupt:
        sys.exit('Peer setup interrupted. Rerun the same command to check its receipt.')
    except (OSError, sqlite3.Error, daemon.DaemonError):
        sys.exit('Cannot confirm the profile or route. Verify locally and retry.')
    except ValueError as exc:
        sys.exit('Peer setup refused: ' + ascii(str(exc)))
    print(json.dumps(receipt, sort_keys=True))


if __name__ == '__main__':
    main()

"""Review one local Herdr route for an already enrolled pair, without a daemon console."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import termios

from . import cli, daemon, peer_herdr, peer_identity
from .store import Store


def _console():
    """Require the operator's single controlling foreground terminal, not redirected streams."""
    streams = (sys.stdin, sys.stdout, sys.stderr)
    if (streams != (sys.__stdin__, sys.__stdout__, sys.__stderr__) or os.getuid() != os.geteuid()
            or any(s is None or s.fileno() != n or not os.isatty(n) for n, s in enumerate(streams))):
        raise ValueError('Use a dedicated foreground owner terminal without redirection.')
    devices = [os.fstat(n) for n in range(3)]
    if (len({s.st_rdev for s in devices}) != 1 or devices[0].st_uid != os.geteuid()
            or any(os.tcgetpgrp(n) != os.getpgrp() for n in range(3))
            or not termios.tcgetattr(0)[3] & termios.ICANON):
        raise ValueError('Use one owner-controlled foreground terminal in normal line mode.')
    return devices[0].st_dev, devices[0].st_ino, devices[0].st_rdev, os.getpgrp()


def _release(args):
    path = Path(args['remote_python'])
    if (not path.is_absolute() or str(path) != args['remote_python'] or '..' in path.parts
            or any(part.casefold() in ('current', 'latest', 'active') for part in path.parts)):
        raise ValueError('Pin the physical staged receiver interpreter, not a moving release alias.')
    if not args['receiver']:
        return None  # Only the destination can attest its own filesystem.
    prefix = path.parent.parent
    if (str(path) != sys.executable or path.parent.resolve(strict=True) != path.parent
            or prefix != Path(sys.prefix) or not (prefix / 'pyvenv.cfg').is_file()
            or not Path(peer_herdr.__file__).resolve(strict=True).is_relative_to(prefix)):
        raise ValueError('Run the installed receiver module with its exact physical release virtualenv.')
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
    proposed = peer_herdr.setup(store, 'peer.herdr.preview', args)
    row = store.db.execute('SELECT configuration,receiver FROM hm_herdr WHERE peer=?', (peer,)).fetchone()
    if row is None:
        if replace is not None:
            raise ValueError('No matching installed route. Restart review.')
        return proposed, None
    old, config = peer_herdr._authorized(store, peer, bool(row['receiver']), row['configuration'])
    if replace is not None and replace != config:
        raise ValueError('The installed route changed. Restart review.')
    if old == proposed['review']:
        return proposed, config
    if replace is None:
        raise ValueError(f'Route already installed. For intentional receiver rotation use --replace-configuration {config}.')
    # A path change must not also retarget the device, profile, role, machine,
    # heartbeat, protocol or release authority. Older routes can opt into wakes.
    new = proposed['review']
    if dict(old, remote_python=new['remote_python'], wake=new['wake']) != new:
        raise ValueError('Only the installed receiver executable and signed wake upgrade can be reapproved here.')
    proposed['replaces'] = {'configuration': config, 'review': old}
    return proposed, None


def _guard(store, peer, review):
    # Temporary connection-local guard: setup signs outside its write transaction.
    # Compare the old authorization at INSERT, not mutable liveness/receipt fields.
    db = store.db
    prior = review.get('replaces')
    if prior:
        old = prior['review']
        db.execute('CREATE TEMP TABLE expected_route(peer,configuration,review,signature,receiver)')
        row = db.execute('SELECT peer,configuration,review,signature,receiver FROM hm_herdr WHERE peer=?', (peer,)).fetchone()
        if (not row or row['configuration'] != prior['configuration'] or json.loads(row['review']) != old
                or row['receiver'] != old['receiver']):
            raise ValueError('Prior authorization changed. Restart review.')
        peer_identity.verify(store, store.device_id, peer_herdr._approval(old, row['configuration']), row['signature'])
        db.execute('INSERT INTO expected_route VALUES(?,?,?,?,?)', tuple(row))
        condition = '''NOT EXISTS(SELECT 1 FROM hm_herdr JOIN expected_route
                       USING(peer,configuration,review,signature,receiver) WHERE peer=NEW.peer)'''
    else:
        condition = 'EXISTS(SELECT 1 FROM hm_herdr WHERE peer=NEW.peer)'
    db.execute('CREATE TEMP TABLE expected_pair(device, peer)')
    db.execute('INSERT INTO expected_pair VALUES(?,?)', (store.device_id, peer))
    db.execute(f'''CREATE TEMP TRIGGER unchanged_route BEFORE INSERT ON main.hm_herdr
                   WHEN {condition}
                   OR NOT EXISTS(SELECT 1 FROM hm_profile JOIN expected_pair USING(device)
                                 WHERE singleton=1 AND peer=NEW.peer)
                   OR (SELECT count(*) FROM hm_identities WHERE NOT revoked)<>2
                   BEGIN SELECT RAISE(ABORT,'Stale route review'); END''')


def _run(options):
    terminal = _console()
    root, local_id = daemon._validate_root(options.root, expected_device=options.local_id,
                                          uid=os.geteuid(), platform_name=sys.platform)
    args = dict(peer_id=options.peer_id, local_core=options.local_core, remote_core=options.remote_core,
                route=options.route, receiver=options.role == 'receiver', remote_root=options.receiver_root,
                remote_python=options.receiver_python, interval=options.interval)
    release = _release(args)
    database = root / 'maven.sqlite3'
    pinned = database.stat()
    with closing(Store(root)) as store:
        preview, installed = _route(store, local_id, args, options.replace_configuration)
        if installed:
            return dict(state='already_configured', configuration=installed, preview=preview['preview'])
        _guard(store, options.peer_id, preview)
        if _console() != terminal:
            raise ValueError('Console changed before review.')
        # Never accept an approval field, challenge response or handler from a
        # caller. The native reviewer flushes typeahead and enforces a 60s limit.
        approved = cli._reviewer()('peer.herdr.configure', {
            'scope': 'Automatic two-way eligible records and withdrawals; signed opaque wake notifications. '
                     'No files, provider access, device enrollment or other actions.',
            'protocol': 'Herdr direct records v1, sealed signed requests and bound replies',
            'receiver_release_on_this_device': release,
        }, preview)
        if approved is not True or _console() != terminal:
            raise ValueError('Review declined, expired or lost foreground. No authorization issued.')
        if release != _release(args) or not os.path.samestat(pinned, database.lstat()):
            raise ValueError('Receiver release or local profile changed. Restart review.')
        result = peer_herdr.setup(store, 'peer.herdr.configure', dict(args, preview=preview['preview'], approved=True))
        return dict(state='configured', **result)


def _parser():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ('root', 'local-id', 'peer-id', 'local-core', 'remote-core', 'route', 'receiver-python', 'receiver-root'):
        parser.add_argument('--' + name, required=True)
    parser.add_argument('--role', required=True, choices=('initiator', 'receiver'))
    parser.add_argument('--interval', type=int, default=60, help='Authenticated heartbeat seconds (10–300)')
    parser.add_argument('--replace-configuration', help='Exact existing route UUID for deliberate release rotation')
    return parser


def main():
    options = _parser().parse_args()
    try:
        if not sys.flags.isolated or not sys.dont_write_bytecode:
            raise ValueError('Use the installed python -IB -m tools.maven.peer_setup command.')
        receipt = _run(options)
    except (KeyboardInterrupt, EOFError):
        sys.exit('Peer setup interrupted. Rerun the same command to check its receipt.')
    except (OSError, sqlite3.Error, termios.error):
        sys.exit('Cannot confirm the console, profile or unchanged authorization. Verify locally and retry.')
    except ValueError as exc:
        sys.exit('Peer setup refused: ' + ascii(str(exc)))
    print(json.dumps(receipt, sort_keys=True))


if __name__ == '__main__':
    main()

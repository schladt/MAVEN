"""Immutable sealed records in an explicitly selected, untrusted pickup folder."""
from contextlib import ExitStack, contextmanager
from hashlib import sha256
import os
from pathlib import Path
import stat
from uuid import uuid4

from . import peer_identity, peer_stream
from .peer_revision import digest
from .peer_transport import MAX_BATCH, decode_batch, encode_batch


_MAX_SEALED = MAX_BATCH + 256
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@contextmanager
def _folder(directory, sender, recipient, *, create=False):
    # Only the owner supplies the root. Neither device IDs nor wire fields are paths.
    if not isinstance(directory, Path) or not directory.is_absolute() or '..' in directory.parts:
        raise ValueError('Choose an existing absolute pickup folder')
    route = 'hm-' + digest([sender, recipient])
    try:
        with ExitStack() as stack:
            root = os.open(directory, _DIRECTORY)
            stack.callback(os.close, root)
            if create:
                try:
                    os.mkdir(route, 0o700, dir_fd=root)
                except FileExistsError:
                    pass
                else:
                    os.fsync(root)
            try:
                folder = os.open(route, _DIRECTORY, dir_fd=root)
            except FileNotFoundError:
                if create:
                    raise
                folder = None
            else:
                stack.callback(os.close, folder)
            yield folder, directory / route
    except OSError as exc:
        raise ValueError('Cannot access or durably write the selected pickup folder') from exc


def _require_capacity(folder, size):
    space = os.fstatvfs(folder)
    if space.f_bavail * space.f_frsize < size + space.f_frsize:
        raise ValueError('Insufficient space for encrypted pickup')


def _install(folder, blob):
    _require_capacity(folder, len(blob))
    name = sha256(blob).hexdigest() + '.hm'
    stage = '.' + uuid4().hex + '.partial'
    fd = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=folder)
    try:
        with os.fdopen(fd, 'wb') as output:
            output.write(blob)
            output.flush()
            os.fsync(output.fileno())
        # Atomic and no-clobber, even when a synchronizer creates the name first.
        os.link(stage, name, src_dir_fd=folder, dst_dir_fd=folder, follow_symlinks=False)
    finally:
        os.unlink(stage, dir_fd=folder)
    os.fsync(folder)
    return name


def publish(store, peer_id, directory: Path) -> dict:
    """Publish one batch. Only an authenticated return receipt proves delivery."""
    if store.db.in_transaction:
        raise ValueError('Cannot access pickup folders inside a local transaction')
    peer_stream.require_exchange(store)
    peer_identity.trusted(store, peer_id)
    with _folder(directory, store.device_id, peer_id, create=True) as (folder, route):
        batch = peer_stream.outbound(store, peer_id, delayed=True)
        blob = peer_identity.seal(store, peer_id, encode_batch(batch))
        peer_stream.authorize(store, peer_id, batch)
        name = _install(folder, blob)
    peer_stream.published(store, peer_id, batch)
    return {'published': True, 'path': str(route / name), 'generation': batch['generation'],
            'sequence': batch['sequence'], 'more': batch['more'],
            'coverage': peer_stream.status(store, peer_id)}


def _open_batch(store, peer_id, folder, name):
    # Never follow a replacement symlink or wait on a FIFO in a shared folder.
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    with os.fdopen(fd, 'rb') as source:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= _MAX_SEALED:
            raise ValueError('Invalid pickup object or size')
        blob = source.read(info.st_size + 1)
        if len(blob) != info.st_size:
            raise ValueError('Incomplete or changing pickup object')
    raw = peer_identity.unseal(store, peer_id, blob)
    return decode_batch(raw), sha256(raw).digest()


def _catalog(store, peer_id, folder):
    # Authenticate all candidates before disclosing any older content. Retain only
    # positions and digests, not the entire decrypted history, while sorting.
    positions = {}
    with os.scandir(folder) as entries:
        for entry in entries:
            if not entry.is_file(follow_symlinks=False):
                raise ValueError('Expected regular pickup files only')
            batch, identity = _open_batch(store, peer_id, folder, entry.name)
            position = batch.get('generation'), batch.get('sequence')
            if (batch.get('stream') != 'delayed' or batch.get('sender') != peer_id
                    or batch.get('recipient') != store.device_id
                    or not all(type(n) is int for n in position)):
                raise ValueError('Invalid pickup route or position')
            if position in positions and positions[position][1] != identity:
                raise ValueError('Conflicting pickup batches at the same position')
            positions[position] = entry.name, identity
    return positions


def pickup(store, peer_id, directory: Path) -> dict:
    """Apply newest cumulative controls first. Never acknowledge based on a listing."""
    if store.db.in_transaction:
        raise ValueError('Cannot access pickup folders inside a local transaction')
    peer_stream.require_exchange(store)
    peer_identity.trusted(store, peer_id)
    accepted = 0
    with _folder(directory, peer_id, store.device_id) as (folder, _):
        positions = {} if folder is None else _catalog(store, peer_id, folder)
        for position in sorted(positions, reverse=True):
            name, expected = positions[position]
            batch, identity = _open_batch(store, peer_id, folder, name)
            if identity != expected:
                raise ValueError('Pickup changed during import')
            result = peer_stream.ingest(store, peer_id, batch, delayed=True)
            accepted += result['accepted']
    coverage = peer_stream.status(store, peer_id)
    return {'batches': len(positions), 'accepted': accepted, 'held': coverage['held'],
            'coverage': coverage}

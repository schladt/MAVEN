"""Content-addressed storage shared by inventory and the authenticated peer transport."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import stat
import tempfile


def path(store, digest):
    if not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest):
        raise ValueError('Choose a complete SHA-256 object identity.')
    directory = store.root / 'objects'
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError('Object directory must be private to this profile.')
    obj = directory / digest
    if obj.is_symlink():
        raise ValueError('Refusing an indirect object.')
    return obj


def authorize(store, peer_id, project_id, kind, record_id, digest, size, *, receiving=False):
    if kind != 'inventory.asset' or type(size) is not int or size < 0:
        raise ValueError('Require a selected inventory object and verified size.')
    record = store.get(project_id, kind, record_id)
    data = record['data'] if record else {}
    from .inventory import _check_asset_authorization
    _check_asset_authorization(store, project_id, record_id, store.device_id if receiving else peer_id)
    selected = (data.get('status') == 'active' and data.get('policy', {}).get('transfer') == 'selected'
                and any(loc.get('digest') == digest and loc.get('size') == size
                        and not loc.get('is_git') and not loc.get('provider_managed_sync')
                        for loc in data.get('locations', [])))
    if not selected or not store.permitted(project_id, kind, record_id, peer_id=peer_id, destination='export'):
        raise ValueError('Recheck object metadata, transfer selection and sharing scope.')
    obj = path(store, digest)
    if not receiving and (not obj.is_file() or obj.stat().st_size != size or
                          not store.bound_object(project_id, kind, record_id, digest, obj.lstat())):
        raise ValueError('No verified copy available here. Choose a peer with the original.')


def _verify(obj, digest, size):
    info = obj.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_size != size or info.st_nlink != 1
            or info.st_uid != os.geteuid() or info.st_mode & 0o077):
        raise ValueError('Incomplete or unsafe object. Inspect the staged copy.')
    with os.fdopen(os.open(obj, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), 'rb') as stream:
        if hashlib.file_digest(stream, 'sha256').hexdigest() != digest:
            raise ValueError('Digest mismatch. Quarantine the staged object.')
        _unchanged(info, os.fstat(stream.fileno()))
    return info


def _unchanged(before, after):
    if not os.path.samestat(before, after) or before.st_ctime_ns != after.st_ctime_ns:
        raise ValueError('Object changed during verification')


def publish(store, staged: Path, digest: str, size: int, *, guard):
    """Hash outside the writer. Recheck selection and binding at the visibility boundary."""
    dest = path(store, digest)
    if staged.parent != store.root / 'partial' or staged.parent.is_symlink():
        raise ValueError('Publish only a private staged file under this profile.')
    with os.fdopen(os.open(staged, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        fd = stream.fileno()
        stage_info = _verify(staged, digest, size)
        existing = _verify(dest, digest, size) if dest.exists() else None
        os.fsync(fd)
        with store.transaction():
            project_id, kind, record_id = guard()
            _unchanged(stage_info, os.fstat(fd))
            _unchanged(stage_info, staged.lstat())
            if existing is None:
                os.fchmod(fd, 0o400)
                os.link(staged, dest, follow_symlinks=False)
            else:
                _unchanged(existing, dest.lstat())
            staged.unlink()
            store.db.execute('DELETE FROM hm_copies WHERE name=? AND peer IS NOT NULL', (staged.name,))
            store.track_object(project_id, kind, record_id, digest)
            directory = os.open(dest.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    return dest


def handle(store, op, args):
    if op != 'object.pin':
        raise ValueError('Use object.pin on a reviewed local inventory item.')
    pid, key = args['project_id'], args['id']
    expected = args['expected']
    ref = (pid, 'inventory.asset', key)

    def guard():
        from .peer_stream import require_exchange
        require_exchange(store)
        current = store.get(*ref)
        if not current or current['revision'] != expected or current['data'].get('status') != 'active':
            raise ValueError('Refresh the selected inventory revision.')
        if not store.permitted(*ref, destination='export') or current['data'].get('policy', {}).get('excluded'):
            raise ValueError('Local copy not permitted for this inventory selection.')
        project = store.get(pid, 'inventory.policy', f'project:{pid}')
        if project and project['data'].get('excluded'):
            raise ValueError('Project excluded from inventory copies.')
        return ref

    with store.transaction():
        row = store.get(*guard())
    source = Path(args['path'])
    data = next((loc for loc in row['data']['locations'] if loc.get('path') == str(source)
                 and loc.get('machine_id') == store.device_id), None)
    if not data or not data.get('digest') or data.get('is_git') or data.get('provider_managed_sync'):
        raise ValueError('Select a verified inventory copy on this machine.')
    if (not source.is_absolute() or source.resolve(strict=True) != source or not source.is_file()
            or source.is_relative_to(store.root) or source.stat().st_nlink != 1):
        raise ValueError('Select a canonical regular file.')
    partial = store.root / 'partial'
    partial.mkdir(mode=0o700, exist_ok=True)
    if partial.is_symlink() or partial.stat().st_mode & 0o077:
        raise ValueError('Use private local staging.')
    if source.stat().st_size != data['size']:
        raise ValueError('File size changed. Recheck the asset first.')
    with tempfile.NamedTemporaryFile(dir=partial, delete=False) as target:
        staged = Path(target.name)
        try:
            with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as src:
                if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
                    raise ValueError('Select a regular local file')
                for block in iter(lambda: src.read(1024 * 1024), b''):
                    target.write(block)
            target.close()
            publish(store, staged, data['digest'], data['size'], guard=guard)
        finally:
            staged.unlink(missing_ok=True)
    return {'sha256': data['digest'], 'size': data['size'], 'available': True}

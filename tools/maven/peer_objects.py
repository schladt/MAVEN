"""Owner-selected, resumable object ranges over the pinned private peer channel."""
from contextlib import contextmanager
import fcntl
from hashlib import file_digest, sha256
import os
import stat
import struct
from typing import NamedTuple

from . import objects, peer_identity, peer_revision, peer_stream, peer_transport


_CHUNK = 1024 * 1024
_MAX_RANGES = 64
_REQUEST = struct.Struct('!32sQB32s')  # selection, resume offset, range count, prefix digest
_SPAN = struct.Struct('!32sQQ')
_RANGE = struct.Struct('!Q32s')
_QUERY, _OFFER, _CHECK, _DATA = b'HM\x01Q', b'HM\x01O', b'HM\x01H', b'HM\x01D'


class _Selection(NamedTuple):
    project_id: str
    kind: str
    record_id: str
    digest: str
    size: int

    def authorize(self, store, peer_id, *, receiving):
        peer_stream.require_exchange(store)
        peer_identity.trusted(store, peer_id)
        if not store.permitted(self.project_id, self.kind, self.record_id,
                               peer_id=peer_id, destination='direct'):
            raise ValueError('Direct transfer is not permitted for this record and peer')
        objects.authorize(store, peer_id, *self, receiving=receiving)

    def binding(self):
        return bytes.fromhex(peer_revision.digest(self))


def _fields(wire, end, kind, layout):
    data = peer_transport.receive_frame(wire, end, kind, layout.size)
    if len(data) != layout.size:
        raise ValueError('Incomplete object range metadata')
    return layout.unpack(data)


def _verified_start(source, item, offset, prefix):
    # Prove the original before disclosing bytes. Check the resume prefix in the
    # same pass: a damaged or interrupted stage is never trusted by length alone.
    h = sha256()
    left = offset
    while left:
        block = source.read(min(left, _CHUNK))
        if not block:
            raise ValueError('Original truncated during verification')
        h.update(block)
        left -= len(block)
    start = offset if h.digest() == prefix else 0
    if file_digest(source, lambda: h).hexdigest() != item.digest:
        raise ValueError('Original does not match the selected digest')
    return start


def _serve(store, peer_id, item, wire, end):
    binding, offset, limit, prefix = _fields(wire, end, _QUERY, _REQUEST)
    if binding != item.binding() or offset > item.size or not 1 <= limit <= _MAX_RANGES:
        raise ValueError('Requested range does not match the selected object')
    item.authorize(store, peer_id, receiving=False)
    path = objects.path(store, item.digest)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as source:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size != item.size:
            raise ValueError('Expected a complete regular original')
        start = _verified_start(source, item, offset, prefix)
        stop = min(item.size, start + limit * _CHUNK)
        source.seek(start)
        item.authorize(store, peer_id, receiving=False)
        peer_transport.send_frame(wire, end, _OFFER, _SPAN.pack(binding, start, stop))
        for pos in range(start, stop, _CHUNK):
            count = min(_CHUNK, stop - pos)
            block = source.read(count)
            if len(block) != count or os.fstat(fd).st_ctime_ns != info.st_ctime_ns:
                raise ValueError('Original changed during transfer')
            check = _RANGE.pack(pos, sha256(block).digest())
            item.authorize(store, peer_id, receiving=False)
            peer_transport.send_frame(wire, end, _CHECK, check)
            peer_transport.send_frame(wire, end, _DATA, block)
    # sendall is not a receipt and cannot establish that the peer installed a copy.
    return dict(digest=item.digest, size=item.size, offset=start, sent_bytes=stop - start,
                next_offset=stop, more=stop < item.size)


@contextmanager
def _stage(store, peer_id, item):
    directory = store.root / 'partial'
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError('Use a private local staging directory')
    path = directory / (peer_revision.digest([peer_id, item]) + '.part')
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, 'r+b') as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
                or info.st_mode & 0o077 or info.st_size > item.size):
            raise ValueError('Unsafe or oversized partial object')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError('This object is already being transferred') from exc
        with store.transaction():
            item.authorize(store, peer_id, receiving=True)
            store._bind_copy(peer_revision.key(*item[:3]), path.name, peer_id, info)
        space = os.fstatvfs(fd)
        if space.f_bavail * space.f_frsize < item.size - info.st_size:
            raise ValueError('Insufficient space for the selected object')
        yield path, stream, info.st_size


def _request(store, peer_id, item, wire, end, offset, prefix, limit):
    binding = item.binding()
    request = _REQUEST.pack(binding, offset, limit, prefix)
    item.authorize(store, peer_id, receiving=True)
    peer_transport.send_frame(wire, end, _QUERY, request)
    offered, start, stop = _fields(wire, end, _OFFER, _SPAN)
    if (offered != binding or start not in (0, offset)
            or stop != min(item.size, start + limit * _CHUNK)):
        raise ValueError('Unexpected object range offer')
    return start, stop


def _pull(store, peer_id, item, wire, end, limit):
    def guard():
        item.authorize(store, peer_id, receiving=True)
        return item[:3]

    dest = objects.path(store, item.digest)
    if dest.exists():
        verified = objects._verify(dest, item.digest, item.size)
        prefix = bytes.fromhex(item.digest)
        start, stop = _request(store, peer_id, item, wire, end, item.size, prefix, limit)
        if start != item.size:
            raise ValueError('Peer did not confirm the complete local copy')
        with store.transaction():
            guard()
            objects._unchanged(verified, dest.lstat())
            store.track_object(*item[:3], item.digest)
    else:
        with _stage(store, peer_id, item) as (path, stream, offset):
            prefix = file_digest(stream, 'sha256').digest()
            start, stop = _request(store, peer_id, item, wire, end, offset, prefix, limit)
            stream.seek(start)
            if start != offset:
                stream.truncate()
            for pos in range(start, stop, _CHUNK):
                count = min(_CHUNK, stop - pos)
                declared, checksum = _fields(wire, end, _CHECK, _RANGE)
                block = peer_transport.receive_frame(wire, end, _DATA, count)
                if declared != pos or len(block) != count or sha256(block).digest() != checksum:
                    raise ValueError('Object range integrity check failed')
                item.authorize(store, peer_id, receiving=True)
                stream.write(block)
                stream.flush()
                os.fsync(stream.fileno())
            if stop == item.size:
                objects.publish(store, path, item.digest, item.size, guard=guard)
    return dict(digest=item.digest, size=item.size, offset=start, received_bytes=stop - start,
                next_offset=stop, more=stop < item.size, published=stop == item.size)


def handle(store, op, args):
    """Both owners select the exact inventory identity. No remote path or operation."""
    required = {'peer_id', 'host', 'port', 'project_id', 'kind', 'id', 'digest', 'size'}
    pull = op == 'peer.object.pull'
    optional = {'timeout', 'range_limit'} if pull else {'timeout'}
    if (not pull and op != 'peer.object.serve' or not isinstance(args, dict)
            or not required <= args.keys() or args.keys() - required - optional):
        raise ValueError('Select an exact inventory object and private peer route')
    limit = args.get('range_limit', _MAX_RANGES)
    if (type(limit) is not int or not 1 <= limit <= _MAX_RANGES
            or type(args['size']) is not int or not 0 <= args['size'] < 2**63):
        raise ValueError('Invalid transfer size or range limit')
    peer_id = peer_revision.identifier(args['peer_id'])
    item = _Selection(peer_revision.identifier(args['project_id']), peer_revision.identifier(args['kind']),
                      peer_revision.identifier(args['id']), peer_revision.revision_id(args['digest']), args['size'])
    item.authorize(store, peer_id, receiving=pull)
    with peer_transport.connection(store, peer_id, args['host'], args['port'], server=not pull,
                                   timeout=args.get('timeout', 10)) as (wire, end):
        if pull:
            return _pull(store, peer_id, item, wire, end, limit)
        return _serve(store, peer_id, item, wire, end)

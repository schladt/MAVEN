"""One bidirectional record exchange over a pinned, private TCP connection."""
from contextlib import ExitStack, contextmanager
from ipaddress import ip_address, ip_network
import json
import socket
import struct
from time import monotonic

from . import peer_identity, peer_stream
from .peer_revision import canonical


MAX_BATCH = 4 * 1024 * 1024
_MAX_ROUNDS = 128
_HEADER = struct.Struct('!4sI')
_RECORDS = b'HM\x01R'  # protocol, version, message type
_PRIVATE = tuple(map(ip_network, ('127.0.0.0/8', '10.0.0.0/8', '172.16.0.0/12',
                                  '192.168.0.0/16', '::1/128', 'fc00::/7')))


class IdleListener(ValueError):
    """No connection arrived. A timeout after accept is a real exchange failure."""


def _address(host):
    # is_private also admits unspecified, documentation and other special addresses.
    if isinstance(host, str) and '%' not in host:
        address = ip_address(host)
        if any(address in network for network in _PRIVATE):
            return address
    raise ValueError('A private or loopback IP literal is required')


def encode_batch(batch):
    raw = canonical(batch).encode('utf-8')
    if len(raw) > MAX_BATCH:
        raise ValueError('Peer batch too large')
    return raw


def decode_batch(raw):
    try:
        batch = json.loads(raw.decode('utf-8'))
        # A single wire spelling also rejects duplicate keys and non-finite numbers.
        if isinstance(batch, dict) and encode_batch(batch) == raw:
            return batch
    except RecursionError as exc:
        raise ValueError('Excessively nested peer batch') from exc
    raise ValueError('Invalid peer batch encoding')


def _deadline(sock, end):
    remaining = end - monotonic()
    if remaining <= 0:
        raise TimeoutError('Peer exchange deadline exceeded')
    sock.settimeout(remaining)


def _read(sock, size, end):
    data = bytearray(size)
    remaining = memoryview(data)
    while remaining:
        _deadline(sock, end)
        count = sock.recv_into(remaining)
        if not count:
            raise ValueError('Peer closed an incomplete frame')
        remaining = remaining[count:]
    return data


def receive_frame(sock, end, expected, limit):
    kind, size = _HEADER.unpack(_read(sock, _HEADER.size, end))
    if kind != expected or not 0 < size <= min(limit, MAX_BATCH):
        raise ValueError('Unsupported peer frame type, version or length')
    return _read(sock, size, end)


def send_frame(sock, end, kind, raw):
    if not 0 < len(raw) <= MAX_BATCH:
        raise ValueError('Invalid peer frame size')
    _deadline(sock, end)
    sock.sendall(_HEADER.pack(kind, len(raw)))
    _deadline(sock, end)
    sock.sendall(raw)


def _receive(sock, end):
    return decode_batch(receive_frame(sock, end, _RECORDS, MAX_BATCH))


def _send(sock, end, store, peer_id):
    batch = peer_stream.outbound(store, peer_id)
    raw = encode_batch(batch)
    peer_stream.authorize(store, peer_id, batch)
    send_frame(sock, end, _RECORDS, raw)
    return bool(batch['events'] or batch['more'])


def _transfer(sock, end, store, peer_id, server):
    accepted = 0
    for rounds in range(1, _MAX_ROUNDS + 1):
        if not server:
            sent = _send(sock, end, store, peer_id)
        batch = _receive(sock, end)
        result = peer_stream.ingest(store, peer_id, batch)
        accepted += result['accepted']
        if server:
            sent = _send(sock, end, store, peer_id)
        # An empty round in both directions carries the last durable receipts.
        more = bool(sent or batch['events'] or batch['more'])
        if not more:
            break
    coverage = peer_stream.status(store, peer_id)
    return {'rounds': rounds, 'more': more, 'accepted': accepted, 'held': coverage['held'],
            'coverage': coverage}


@contextmanager
def connection(store, peer_id, host, port, *, server, timeout):
    """Connect or accept once. A single deadline covers handshake and all turns."""
    address = _address(host)
    if type(port) is not int or not 1 <= port <= 65535 or type(server) is not bool:
        raise ValueError('Invalid peer port or server mode')
    if type(timeout) not in (int, float) or not 0 < timeout <= 300:
        raise ValueError('Peer timeout must be positive and at most 300 seconds')
    if store.db.in_transaction:
        raise ValueError('Cannot exchange inside a local transaction')
    peer_stream.require_exchange(store)
    context = peer_identity.tls(store, peer_id, server=server)
    family = socket.AF_INET if address.version == 4 else socket.AF_INET6
    route = (str(address), port)
    end = monotonic() + timeout
    try:
        with ExitStack() as stack:
            sock = stack.enter_context(socket.socket(family, socket.SOCK_STREAM))
            _deadline(sock, end)
            if server:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind(route)
                sock.listen(1)
                try:
                    connection, remote = sock.accept()
                except TimeoutError as exc:
                    raise IdleListener('Peer listener timed out waiting for a connection') from exc
                sock.close()
                sock = stack.enter_context(connection)
                _address(remote[0])
            else:
                sock.connect(route)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            _deadline(sock, end)
            wire = stack.enter_context(context.wrap_socket(sock, server_side=server))
            peer_identity.check_socket(store, peer_id, wire)
            yield wire, end
    except TimeoutError as exc:
        raise ValueError('Peer exchange timed out') from exc
    except OSError as exc:
        raise ValueError('Peer connection or mutual TLS failed') from exc


def exchange(store, peer_id, host, port, *, server=False, timeout=10) -> dict:
    with connection(store, peer_id, host, port, server=server, timeout=timeout) as (wire, end):
        return _transfer(wire, end, store, peer_id, server)

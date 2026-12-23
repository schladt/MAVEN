"""Best-effort change hints. Only signed direct receipts advance replication."""
from contextlib import ExitStack
import secrets
import time

from . import peer_hc, peer_identity as identity
from .peer_revision import canonical


def _name(link):
    return 'mvn-' + link[:24]


def _message(link, version, nonce):
    return canonical(['herdr-wake-v1', link, version, nonce]).encode()


def publish(store, route, link, check, stop):
    # A random, endpoint-bound signal only. Neither the profile sequence nor
    # record/peer identifiers belong in a shared Herdr document.
    with peer_hc.channel(route['local_core'], stop) as call:
        name = _name(link)
        version = call('doc.get', name=name)['version']
        if type(version) is not int or version < 0:
            raise ValueError('Invalid Herdr document version')
        nonce = secrets.token_hex(16)
        token = nonce + identity.sign(store, _message(link, version + 1, nonce))
        check()
        if call('doc.set', name=name, value=token, version=version)['version'] != version + 1:
            raise ValueError('Herdr wake publication not confirmed')


class Watch:
    """Reuse one local hc process across idle polls. Never own a machine connection."""
    def __init__(self):
        self.channels = ExitStack()
        self.call = None
        self.connected = None
        self.previous = 0
        self.next_poll = 0

    def close(self):
        self.channels.close()
        self.call = None

    def poll(self, store, route, link, stop):
        now = time.monotonic()
        if now < self.next_poll:
            return False
        self.next_poll = now + 1.8
        try:
            if self.call is None:
                self.call = self.channels.enter_context(peer_hc.channel(route['local_core'], stop))
            peer_hc.connected(self.call, route['route'], route['remote_core'])
        except peer_hc.Disconnected:
            self.connected = False
            return False
        except (OSError, ValueError, RecursionError):
            self.close()
            self.connected = False
            self.next_poll = now + 4
            return False
        reconnect = self.connected is False
        self.connected = True
        try:
            doc = self.call('doc.get', name=_name(link), on=route['route'])
            token, version = doc.get('value'), doc.get('version')
            if (isinstance(token, str) and len(token) == 120
                    and type(version) is int and version > self.previous):
                identity.verify(store, route['peer_id'], _message(link, version, token[:32]), token[32:])
                self.previous = version
                return True
        except (OSError, ValueError, RecursionError):
            # A bad hint cannot authorize work or prevent a normal heartbeat.
            # A lost connection will be detected by the next machine.list.
            pass
        return reconnect

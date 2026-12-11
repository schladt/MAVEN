"""Resolve one caller-supplied snapshot. No discovery, delivery or registry access.

Times are seconds on one clock. A hello must come from the very endpoint and
incarnation in its enclosing observation; never attach a cached hello to a
subsequent listing by matching its name, callsign, cwd or terminal ID.
"""
import math
import re
from typing import NotRequired, TypedDict
from uuid import UUID

from tools.address_names import machine_id, validate_callsign


class Observer(TypedDict):
    machine_id: str
    profile: str


class Target(Observer):
    project_id: str
    session_id: str
    canonical_name: str
    alias: NotRequired[str]
    cwd: NotRequired[str]


class Hello(TypedDict):
    project_id: str
    session_id: str
    observed_at: float


class Observation(TypedDict):
    machine_id: str
    observed_at: float
    online: bool
    hello: NotRequired[Hello]


class Terminal(Observation):
    terminal_id: str
    name: NotRequired[str | None]  # Display metadata only, never an identity.


class Peer(Observation):
    profile: str
    callsign: str
    cwd: str


class Snapshot(TypedDict):
    observer: Observer
    target: Target
    routes: dict[str, str]
    collective: list[Peer]
    terminals: list[Terminal]
    now: float
    ttl: float


_ADDRESS = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]*')
_TERMINAL = re.compile(r't[0-9a-z]+')


def _mapping(value, field):
    if not isinstance(value, dict):
        raise ValueError(f'{field} must be an object')
    return value


def _text(obj, key):
    value = obj.get(key)
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise ValueError(f'{key} must be nonempty printable text')
    return value


def _uuid(obj, key):
    text = _text(obj, key)
    if str(UUID(text)) != text:
        raise ValueError(f'{key} must be a canonical UUID')
    return text


def _time(obj, key, latest=None):
    value = obj.get(key)
    if type(value) not in (float, int) or value < 0 or (type(value) is float and not math.isfinite(value)):
        raise ValueError(f'{key} must be a finite nonnegative number')
    if latest is not None and value > latest:
        raise ValueError(f'{key} exceeds its observation time')
    return value


def validate_routes(snapshot_routes: dict, observer_id: str) -> dict:
    """Validate the entire observer-local map; return it unchanged."""
    machine_id(observer_id)
    routes = _mapping(snapshot_routes, 'routes')
    aliases = set()
    for stable, alias in routes.items():
        machine_id(stable)
        if not isinstance(alias, str) or not _ADDRESS.fullmatch(alias):
            raise ValueError('invalid configured machine alias')
        if alias.casefold() == 'self' and not (alias == 'self' and stable == observer_id):
            raise ValueError('self is reserved for the observer')
        if alias.casefold() in aliases:
            raise ValueError('duplicate configured machine alias')
        aliases.add(alias.casefold())
    if routes.get(observer_id) != 'self':
        raise ValueError('routes must identify the observer as self')
    return routes


def _latest(snapshot, kind, target, now):
    """Index the newest records for each address, before filtering on identity."""
    rows = snapshot.get(kind)
    if not isinstance(rows, list):
        raise ValueError(f'{kind} must be an array')
    latest = {}
    for row in rows:
        _mapping(row, kind)
        stable = machine_id(_text(row, 'machine_id'))
        seen = _time(row, 'observed_at', now)
        if type(row.get('online')) is not bool:
            raise ValueError('online must be a boolean')
        if 'hello' in row:
            hello = _mapping(row['hello'], 'hello')
            _uuid(hello, 'project_id')
            _uuid(hello, 'session_id')
            _time(hello, 'observed_at', seen)
        if kind == 'collective':
            key = _text(row, 'callsign')
            _text(row, 'cwd')
            profile = _text(row, 'profile')
            if profile != target['profile']:
                continue
        else:
            key = _text(row, 'terminal_id')
            if not _TERMINAL.fullmatch(key):
                raise ValueError('invalid terminal ID')
        if stable != target['machine_id']:
            continue
        current = latest.get(key)
        if current is None or seen > current[0]['observed_at']:
            latest[key] = [row]
        elif seen == current[0]['observed_at'] and row not in current:
            current.append(row)
    return latest


def resolve(snapshot: Snapshot) -> dict:
    """Prefer a proven local collective peer, else a proven Herdr address.

    A cwd can explain ambiguity, never establish identity. Invalid input raises
    ValueError; well-formed but insufficient evidence returns a null address.
    """
    _mapping(snapshot, 'snapshot')
    now, ttl = _time(snapshot, 'now'), _time(snapshot, 'ttl')
    observer = _mapping(snapshot.get('observer'), 'observer')
    target = _mapping(snapshot.get('target'), 'target')
    for endpoint in (observer, target):
        machine_id(_text(endpoint, 'machine_id'))
        _text(endpoint, 'profile')
    project, session = _uuid(target, 'project_id'), _uuid(target, 'session_id')
    names = {validate_callsign(target.get('canonical_name'))}
    if 'alias' in target:
        names.add(validate_callsign(target['alias']))
    cwd = _text(target, 'cwd') if 'cwd' in target else None
    routes = validate_routes(snapshot.get('routes'), observer['machine_id'])
    route = routes.get(target['machine_id'])
    peers = _latest(snapshot, 'collective', target, now)
    terminals = _latest(snapshot, 'terminals', target, now)
    local = all(observer[k] == target[k] for k in ('machine_id', 'profile'))

    def result(status, reason, freshness='unknown', transport=None, address=None):
        return dict(status=status, transport=transport, address=address,
                    destination_project_id=project, freshness=freshness, reason=reason)

    # A uniquely verified fallback may resolve collective ambiguity. Never use
    # ambiguous evidence as an address, even when a participant shares a cwd.
    failures = {}
    collective_reason = ('No exact current collective identity was verified.' if local
                         else 'Collective requires the same machine and profile.')
    for transport, groups in (('collective', peers), ('herdr', terminals)):
        if transport == 'collective' and not local:
            continue
        if transport == 'herdr' and route is None:
            failures['no-route'] = result('no-route', 'No configured Herdr route for the target machine.')
            continue
        verified = []
        unbound_cwd = set()
        conflict = False
        for address, group in groups.items():
            for row in group:
                hello = row.get('hello')
                if not hello:
                    if (transport == 'collective' and cwd == row['cwd'] and row['online']
                            and now - row['observed_at'] <= ttl):
                        unbound_cwd.add(address)
                    continue
                if (hello['project_id'], hello['session_id']) != (project, session):
                    continue
                if now - hello['observed_at'] > ttl:
                    failures['stale'] = result('stale', f'{transport} identity evidence expired.', 'stale')
                elif len(group) != 1:
                    conflict = True
                elif not row['online']:
                    failures['offline'] = result('offline', f'{transport} endpoint is offline.', 'fresh')
                else:
                    verified.append(address)
        if conflict or len(verified) > 1 or (not verified and len(unbound_cwd) > 1):
            failures['ambiguous'] = result('ambiguous', f'Conflicting or non-unique {transport} evidence.', 'fresh')
            if transport == 'collective':
                collective_reason = 'Collective identity is ambiguous.'
        elif verified:
            address = verified[0]
            if transport == 'collective' and address not in names:
                collective_reason = 'Observed collective callsign does not match the requested name or explicit alias.'
                continue
            if transport == 'herdr' and route != 'self':
                address = f'{route}/{address}'
            reason = 'Exact session and callsign verified by collective.' if transport == 'collective' else (
                f'{collective_reason} Exact session verified by Herdr terminal ID.')
            return result('resolved', reason, 'fresh', transport, address)
        elif transport == 'collective' and failures:
            collective_reason = failures.get('offline', failures.get('stale'))['reason']
    for status in ('ambiguous', 'offline', 'stale', 'no-route'):
        if status in failures:
            return failures[status]
    return result('unknown', f'{collective_reason} No verified Herdr terminal.')

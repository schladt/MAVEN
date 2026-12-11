"""Human addresses are labels, not session identities or grants."""
import re
from uuid import UUID


_SLUG = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)*')
_CALLSIGN = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,23}')
_DIGITS = '0123456789abcdefghijklmnopqrstuvwxyz'
_NO_VOWELS = str.maketrans('', '', 'aeiou')


def machine_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', value):
        raise ValueError('expected a stable machine ID, not a path or address')
    return value


def occupied_workers(slug, nick, claims):
    """Numbers blocked by a supplied snapshot of live AND reserved collective names."""
    prefix = f'{validate_slug(slug)}-{machine_nickname(nick)}-worker-'
    result = set()
    for name in claims:
        if not isinstance(name, str):
            raise ValueError('expected a snapshot of claimed and reserved callsign strings')
        if name.startswith(prefix) and re.fullmatch('[1-9][0-9]{0,2}', name[len(prefix):]):
            result.add(int(name[len(prefix):]))
    return result


def validate_slug(value):
    if not isinstance(value, str) or len(value) > 7 or not _SLUG.fullmatch(value):
        raise ValueError('use a lowercase project slug of 1–7 letters/digits with internal hyphens')
    return value


def machine_nickname(value):
    if not isinstance(value, str) or not re.fullmatch('[a-z0-9]{3,5}', value):
        raise ValueError('use a unique 3–5 character lowercase machine nickname')
    return value


def project_slug(label, project_id, occupied=()):
    """First allocation only. Callers retain the returned address across label changes."""
    identity = UUID(project_id).int
    if not isinstance(label, str):
        raise ValueError('project label must be text')
    base = re.sub('[^a-z0-9]+', '-', label.lower(), flags=re.ASCII).strip('-')
    if len(base) > 7:
        *parts, last = base.split('-')
        prefix = ''.join(part[0] for part in parts)
        base = prefix + last
        if len(base) > 7:
            base = (prefix + last[:1] + last[1:].translate(_NO_VOWELS))[:7]
    taken = set(occupied)
    if base and base not in taken:
        return base
    # Probe distinct seven-character suffixes even when two UUIDs share their
    # low base-36 digits. Never hand out an already-persisted abbreviation.
    for offset in range(len(taken) + 1):
        n = (identity + offset) % (36 ** 7)
        digits = ''
        for _ in range(7):
            n, digit = divmod(n, 36)
            digits = _DIGITS[digit] + digits
        for width in range(1, 8):
            prefix = base[:max(0, min(len(base), 7) - width)].rstrip('-')
            candidate = prefix + digits[-width:]
            if candidate not in taken:
                return candidate
    raise ValueError('project address namespace exhausted; select a different unassigned slug')


def validate_callsign(value):
    if not isinstance(value, str) or not _CALLSIGN.fullmatch(value):
        raise ValueError('requested callsign must fit unchanged in 1–24 ASCII word, dot or hyphen characters and start with a word character')
    return value


def canonical_name(slug, nick, worker=None):
    if worker is not None and (type(worker) is not int or not 1 <= worker <= 999):
        raise ValueError('worker number must be 1–999; never wrap or truncate an assignment')
    role = 'leader' if worker is None else f'worker-{worker}'
    return validate_callsign(f'{validate_slug(slug)}-{machine_nickname(nick)}-{role}')


def grant_matches(requested, granted):
    return validate_callsign(requested) == granted

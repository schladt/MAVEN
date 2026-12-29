"""Canonical revision objects. Transport position, receiver and clocks never enter a merge ID."""
from __future__ import annotations

import hashlib
import json
import re

from tools.memory.validation import MemoryError as CredentialError, reject_secrets


MAX_REVISION = 1024 * 1024
MAX_PARENTS = 128
KEYS = ('project_id', 'kind', 'id')
BODY = {*KEYS, 'parents', 'data', 'origin', 'request_id', 'rule'}
MERGE = 'fields-v1'
EDIT = 'edit-v1'
_ABSENT = object()
# Provider observations are whole records, not independent user-editable fields.
_OBSERVATION_FIELDS = {
    'vault_message': {'collected_at', 'vault_revision'},
    'cal_event': {'observed_at'},
    'cal_source': {'collector_device', 'last_attempt_at', 'last_success_at'},
    'vault_checkpoint': {'updated_at', 'device_id'},
}


def canonical(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError('Expected finite JSON data') from exc


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def identifier(value):
    if not isinstance(value, str) or not value.strip() or '\0' in value or len(value.encode()) > 4096:
        raise ValueError('Expected a nonempty bounded identifier')
    return value


def revision_id(value):
    if not isinstance(value, str) or not re.fullmatch('[a-f0-9]{64}', value):
        raise ValueError('Expected a canonical revision digest')
    return value


def key(project_id, kind, record_id):
    return digest(['record', identifier(project_id), identifier(kind), identifier(record_id)])


def key_of(item):
    return key(*(item[k] for k in KEYS))


def public(item):
    return {k: item[k] for k in (*KEYS, 'revision', 'data')}


def make(project_id, kind, record_id, data, parents, origin=None, request_id=None, *, authored=None):
    body = dict(project_id=project_id, kind=kind, id=record_id, data=data, parents=sorted(parents),
                origin=origin, request_id=request_id, rule=EDIT if origin is not None else MERGE)
    if authored is not None:
        body['authored'] = authored
    return dict(body, revision=digest(body))


def _json_types(value):
    if isinstance(value, dict):
        for name, child in value.items():
            if not isinstance(name, str):
                raise ValueError('JSON object keys must be strings')
            _json_types(child)
    elif isinstance(value, list):
        for child in value:
            _json_types(child)
    elif type(value) not in (type(None), str, bool, int, float):
        raise ValueError('Expected JSON values')


def check_digest(item):
    # Untimed historical revisions retain their original signed bytes. Merges
    # have no author clock, and must reduce identically on every receiver.
    if not isinstance(item, dict):
        raise ValueError('Invalid record revision')
    fields = BODY
    if 'authored' in item:
        dates = item['authored']
        if (item.get('rule') != EDIT or not isinstance(dates, list) or len(dates) != 2 or
                any(d is not None and (type(d) is not int or not -62135596800000000 <= d < 253402300800000000)
                    for d in dates)):
            raise ValueError('Invalid revision dates')
        fields = BODY | {'authored'}
    if (item.keys() != fields | {'revision'} or not isinstance(item['data'], dict)
            or item['revision'] != digest({k: item[k] for k in fields})):
        raise ValueError('Revision integrity check failed')


def validate(item):
    check_digest(item)
    key_of(item)
    parents = item['parents']
    if not isinstance(parents, list) or len(parents) > MAX_PARENTS or parents != sorted({revision_id(p) for p in parents}):
        raise ValueError('Invalid revision parents')
    if item['rule'] == EDIT:
        identifier(item['origin'])
        identifier(item['request_id'])
    elif item['rule'] != MERGE or len(parents) < 2 or item['origin'] is not None or item['request_id'] is not None:
        raise ValueError('Unsupported revision rule or author; check peer versions')
    if len(canonical(item).encode()) > MAX_REVISION:
        raise ValueError('Segment this record before storing it')
    try:
        _json_types(item['data'])
        reject_secrets(item)
    except (CredentialError, RecursionError) as exc:
        raise ValueError('Refusing credential-shaped or deeply nested data') from exc


def _observation(kind, data):
    ignored = _OBSERVATION_FIELDS[kind]
    if kind == 'vault_checkpoint' and data.get('collection_model') != 'shared':
        return canonical(data)
    content = {k: v for k, v in data.items() if k not in ignored}
    if kind == 'vault_message' and isinstance(data.get('location'), dict):
        content['location'] = {k: v for k, v in data['location'].items() if k != 'observed_at'}
    return canonical(content)


def merge(graph, tips, *, proof=None):
    """Reduce live tips, or verify an immutable fields-v1 ancestor without selecting it."""
    if not 2 <= len(tips) <= MAX_PARENTS:
        return None
    reach = {}
    for tip in tips:
        seen, todo = set(), [tip]
        while todo:
            rev = todo.pop()
            if rev in seen:
                continue
            if rev not in graph:
                return None
            seen.add(rev)
            todo.extend(graph[rev]['parents'])
        reach[tip] = seen
    if any(other in reach[tip] for tip in tips for other in tips if other != tip):
        return None
    # A partial legacy import is evidence, not proof of a merge base.
    if any(isinstance(node['data'].get('_legacy'), dict) and
           node['data']['_legacy'].get('speculative_merge_prohibited') for node in graph.values()):
        return None
    first = graph[tips[0]]
    kind = first['kind']
    if kind in _OBSERVATION_FIELDS:
        # Select one complete observation by stable revision, not by device or clock.
        chosen = min(tips)
        data = graph[chosen]['data']
        content = _observation(kind, data)
        if all(_observation(kind, graph[t]['data']) == content for t in tips if t != chosen):
            observation = make(*(first[k] for k in KEYS), data, tips)
            if proof is None or proof == observation['revision']:
                return observation
        if proof is None:
            return None
    # A persisted field merge may be the parent of a signed edit. Verify its
    # exact derivation below even where current policy now holds the live tips.
    if kind in ('decision', 'instruction', 'skill', 'rule', 'grant', 'effect_grant', 'effect', 'collector_route') or (
            proof is None and kind in ('effect_operation', 'job_workflow', 'job_run')):
        if len({canonical(graph[t]['data']) for t in tips}) > 1:
            return None
    common = set.intersection(*reach.values())
    bases = common.difference(p for rev in common for p in graph[rev]['parents'])
    if len(bases) != 1:
        # Independent identical creations (e.g. the same native observation) lose no intent.
        if common or any(graph[t]['parents'] for t in tips) or len({canonical(graph[t]['data']) for t in tips}) != 1:
            return None
        result = graph[tips[0]]['data']
    else:
        base = bases.pop()
        result = graph[base]['data'].copy()
        writes = {}
        for tip, ancestry in reach.items():
            # A revert is a real write even if the final value equals the common base.
            touched = set()
            for rev in ancestry - common:
                node = graph[rev]
                if node['rule'] == MERGE:
                    continue
                for parent in node['parents']:
                    before, after = graph[parent]['data'], node['data']
                    for field in before.keys() | after.keys():
                        if field not in before or field not in after or canonical(before[field]) != canonical(after[field]):
                            touched.add(field)
            for field in touched:
                value = graph[tip]['data'].get(field, _ABSENT)
                encoded = None if value is _ABSENT else canonical(value)
                if field in writes and writes[field] != encoded:
                    return None
                writes[field] = encoded
                if value is _ABSENT:
                    result.pop(field, None)
                else:
                    result[field] = value
    return make(*(first[k] for k in KEYS), result, tips)

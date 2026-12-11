"""Bounded wire contract for owner-approved project handoffs. No provider access."""
from datetime import date, datetime
import re
from uuid import UUID, uuid5

from tools.reconcile_records import TaxonomyError, brief_id, profile_id, validate_current_data
from .validation import MemoryError, canonical, fields, invalid, reject_secrets, text, uuid_string

RULE_KINDS = frozenset('email_domain person organization meeting_title keyword slack_conversation signal_group thread'.split())
_MAX_PAYLOAD = 32 * 1024
_MAX_RULES = 48 * 1024


def _line(value, maximum, key):
    text(value, maximum, name=key)
    if not value.isprintable():
        invalid('handoff values must be single-line text')


def _list(value, maximum, key, *, empty=False):
    if not isinstance(value, list) or len(value) > maximum or not value and not empty:
        invalid(f'invalid {key} array size')


def _date(value, *, day_only=False):
    if isinstance(value, str) and len(value) <= 40:
        try:
            if re.fullmatch(r'\d{4}-\d\d-\d\d', value):
                date.fromisoformat(value)
                return
            if not day_only and 'T' in value and datetime.fromisoformat(value).utcoffset() is not None:
                return
        except ValueError:
            pass
    invalid('expected calendar day or time with UTC offset')


def _locator(value):
    _line(value['source'], 320, 'source')
    _line(value['id'], 512, 'id')
    if value['thread_id'] not in (None, ''):
        _line(value['thread_id'], 512, 'thread_id')
    _date(value['date'])


def _sources(sources):
    _list(sources, 16, 'sources')
    keys = set()
    for item in sources:
        fields(item, ('source', 'id', 'thread_id', 'date', 'note'), name='evidence')
        _locator(item)
        _line(item['note'], 400, 'note')
        key = item['source'], item['id']
        if key in keys:
            invalid('duplicate evidence identity')
        keys.add(key)


def validate_payload(payload):
    fields(payload, ('actions',), name='payload')
    _list(payload['actions'], 16, 'actions')
    reject_secrets(payload)
    ids = set()
    for action in payload['actions']:
        op = action.get('op') if isinstance(action, dict) else None
        if op in ('append_sources', 'complete_task'):
            required = ('op', 'id', 'sources')
            if op == 'complete_task':
                required += ('expected_state', 'completed_on')
            fields(action, required, ('results',) if op == 'complete_task' else (), name='action')
            if op == 'complete_task':
                if action['expected_state'] not in ('open', 'in_progress', 'blocked'):
                    invalid('completion requires the observed unfinished task state')
                _date(action['completed_on'], day_only=True)
                if 'results' in action:
                    _line(action['results'], 512, 'results')
            _sources(action['sources'])
        elif op == 'create':
            fields(action, ('op', 'id', 'kind', 'data'), name='action')
            kind, data = action['kind'], action['data']
            if kind == 'task':
                fields(data, ('title', 'added_on', 'state'),
                       ('sources', 'description', 'rationale', 'notes', 'owner', 'priority', 'due_date',
                        'planned_for', 'completed_on', 'results'), name='task')
                _line(data['title'], 240, 'title')
                for key in ('owner', 'priority'):
                    if key in data:
                        _line(data[key], 120, key)
                for key in ('due_date', 'planned_for', 'completed_on'):
                    if key in data:
                        _date(data[key], day_only=True)
                for key in ('description', 'rationale', 'notes', 'results'):
                    if key in data:
                        _line(data[key], 512, key)
                if 'sources' in data:
                    _sources(data['sources'])
            elif kind == 'entity':
                fields(data, ('name', 'type', 'channel', 'source', 'id', 'thread_id', 'date', 'participants', 'why', 'related'),
                       ('conversation', 'until'), name='comms-pointer')
                if data['type'] != 'comms-pointer':
                    invalid('handoffs only create tasks or comms-pointers')
                _locator(data)
                for key, limit in (('name', 240), ('channel', 80), ('why', 400), ('conversation', 512)):
                    if key in data:
                        _line(data[key], limit, key)
                if 'until' in data:
                    _date(data['until'])
                _list(data['participants'], 32, 'participants', empty=True)
                for value in data['participants']:
                    _line(value, 240, 'participant')
                _list(data['related'], 32, 'related', empty=True)
                for value in data['related']:
                    uuid_string(value, name='related')
            else:
                invalid('handoffs only create tasks or comms-pointers')
            try:
                validate_current_data(kind, data)
            except TaxonomyError as exc:
                invalid(str(exc))
        else:
            invalid('unknown handoff action')
        key = uuid_string(action['id'], name='target')
        if key in ids:
            invalid('duplicate action target')
        ids.add(key)
    if len(canonical(payload).encode()) > _MAX_PAYLOAD:
        invalid('handoff payload exceeds 32 KiB')


def validate_rules(rules):
    _list(rules, 256, 'rules', empty=True)
    seen = set()
    for rule in rules:
        fields(rule, ('kind', 'value', 'mode', 'record_id'), name='rule')
        kind = rule['kind']
        if not isinstance(kind, str) or kind not in RULE_KINDS or rule['mode'] not in ('include', 'exclude'):
            invalid('invalid rule kind or mode')
        qualified = kind in ('thread', 'slack_conversation', 'signal_group')
        _line(rule['value'], 833 if qualified else 512, 'selector')
        if qualified:
            source, _, key = rule['value'].partition('/')
            if not source.strip() or not key.strip():
                invalid('conversation rules require a qualified identity')
        uid = uuid_string(rule['record_id'], name='record_id')
        key = kind, rule['value'], rule['mode'], uid
        if key in seen:
            invalid('duplicate routing rule')
        seen.add(key)
    if len(canonical(rules).encode()) > _MAX_RULES:
        invalid('routing projection exceeds 48 KiB')


def create_id(project_id, handoff_id, index, kind, data):
    key = (['comms-pointer', data['source'], data['thread_id'] or data['id']] if kind == 'entity'
           else ['handoff-task', handoff_id, index])
    return str(uuid5(UUID(project_id), canonical(key)))


def rerouted(payload, project_id, handoff_id):
    """Retain approved wording, rebind new target identities and internal links only."""
    actions = payload['actions']
    if any(a['op'] != 'create' for a in actions):
        raise MemoryError('dependency_conflict', 409)
    new_ids = {a['id']: create_id(project_id, handoff_id, n, a['kind'], a['data']) for n, a in enumerate(actions)}
    mapped = []
    for action in actions:
        data = action['data']
        if action['kind'] == 'entity':
            if any(key not in new_ids for key in data['related']):
                raise MemoryError('dependency_conflict', 409)
            data = {**data, 'related': [new_ids[key] for key in data['related']]}
        mapped.append({**action, 'id': new_ids[action['id']], 'data': data})
    result = {'actions': mapped}
    validate_payload(result)
    return result


def validate_request(request):
    base = {'instance_id', 'recovery_epoch', 'project_id', 'op'}
    op = request.get('op') if isinstance(request, dict) else None
    required, optional = (), ()
    if op in ('pending', 'directory'):
        optional = ('after_id', 'expected_directory_token', 'include_stale') if op == 'directory' else ('after_id',)
    elif op == 'publish':
        required = ('expected_token', 'rules')
    elif op == 'enqueue':
        required = ('id', 'payload')
    elif op == 'ack':
        required = ('id', 'digest', 'expected_token')
    elif op in ('claim', 'cancel', 'reject'):
        required = ('id', 'digest')
    elif op == 'reroute':
        required = ('id', 'digest', 'destination_project_id')
    elif op == 'status':
        required = ('id',)
    else:
        invalid('unknown handoff operation')
    fields(request, base.union(required), optional)
    if 'include_stale' in request and request['include_stale'] is not True:
        invalid('include_stale must be true when supplied')
    for key in ('instance_id', 'recovery_epoch', 'project_id', 'id', 'after_id', 'destination_project_id'):
        if key in request:
            uuid_string(request[key], name=key)
    if request.get('destination_project_id') == request['project_id']:
        invalid('rerouting needs a different project')
    for key in ('digest', 'expected_token', 'expected_directory_token'):
        if key in request and (not isinstance(request[key], str) or not re.fullmatch('[0-9a-f]{64}', request[key])):
            invalid(f'invalid {key}')
    if 'payload' in request:
        validate_payload(request['payload'])
        reserved = {brief_id(request['project_id']), profile_id(request['project_id'])}
        if any(a['id'] in reserved for a in request['payload']['actions']):
            invalid('handoff cannot target a project brief or profile')
    if 'rules' in request:
        validate_rules(request['rules'])

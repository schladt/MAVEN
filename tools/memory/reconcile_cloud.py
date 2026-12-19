"""Session-free facade over the selected instance's signed IAM service (never the database)."""
from datetime import datetime
from tools.reconcile_records import KINDS, MAX_BATCH, V2_KINDS, digest, record_uuid, redaction_target, validate_project_envelope
from .client import MemoryClientError
from .reconcile_transport import INVENTORY_LIMIT, TAXONOMY_VERSION, TOKEN
from .validation import HANDOFF_READ_OPS, MemoryError, PORTFOLIO_READ_OPS, handoff_mutation, portfolio_mutation, validate


_INVENTORY_KINDS = KINDS | V2_KINDS


def _request(client, action, body):
    route = '/v1/reconcile/' + action
    request = {**body, 'instance_id': client.config['instance_id'], 'recovery_epoch': client.config['recovery_epoch']}
    uncertain = action == 'apply' or handoff_mutation(route, request) or portfolio_mutation(route, request)
    try:
        validate(route, request)
    except MemoryError as exc:
        raise MemoryClientError(exc.status, detail=exc.metadata.get('detail')) from None
    try:
        response = client.invoke(route, request)
    except MemoryClientError as exc:
        if exc.code in {'service_response_unavailable', 'invalid_service_response'}:
            raise MemoryClientError('outcome_unknown' if uncertain else 'snapshot_incomplete') from None
        raise
    if not isinstance(response, dict) or response.get('status') != 'ready' or not isinstance(response.get('data'), dict):
        raise MemoryClientError('outcome_unknown' if uncertain else 'snapshot_incomplete')
    return response['data']


def status(client):
    result = _request(client, 'status', {})
    if result != {'instance_id': client.config['instance_id'], 'recovery_epoch': client.config['recovery_epoch'],
                  'capability': 'project_reconcile_v1'}:
        raise MemoryClientError('context_stale')
    return result


def portfolio(client, nexus_id, op, **kwargs):
    """Call the owner's durable portfolio registry authenticated through Nexus."""
    from .portfolio import validate_response
    if {'nexus_id', 'instance_id', 'recovery_epoch', 'op'} & kwargs.keys():
        raise MemoryClientError('invalid_request')
    try:
        nid = record_uuid(nexus_id)
    except ValueError:
        raise MemoryClientError('invalid_request', detail='nexus_id must be a lowercase canonical UUID') from None
    data = _request(client, 'portfolio', {'nexus_id': nid, 'op': op, **kwargs})
    try:
        if validate_response(op, kwargs, data):
            return data
    except (MemoryError, TypeError, ValueError):
        pass
    raise MemoryClientError('snapshot_incomplete' if op in PORTFOLIO_READ_OPS else 'outcome_unknown')


def _token(value):
    return isinstance(value, str) and TOKEN.fullmatch(value) is not None


def _item(entry):
    required = {'id', 'written_at', 'digest', 'kind', 'summary'}
    if not isinstance(entry, dict) or not required <= entry.keys():
        return False
    try:
        record_uuid(entry['id'])
    except ValueError:
        return False
    if (not _token(entry['digest']) or not isinstance(entry['written_at'], str) or len(entry['written_at']) > 40
            or not isinstance(entry['kind'], str) or not isinstance(entry['summary'], str) or len(entry['summary']) > 240):
        return False
    if entry['kind'] == 'erased':
        return entry.keys() == required | {'erased'} and entry['erased'] is True and entry['summary'] == 'Erased'
    if entry['kind'] == 'skill':
        return (entry.keys() == required | {'name', 'when_to_use'}
                and isinstance(entry['name'], str) and len(entry['name']) <= 120
                and isinstance(entry['when_to_use'], str) and len(entry['when_to_use']) <= 400)
    return (entry['kind'] in _INVENTORY_KINDS and entry.keys() <= required | {'state'}
            and isinstance(entry.get('state', ''), str) and len(entry.get('state', '')) <= 80)


def _handoff_result(op, args, project, data):
    from .handoff import validate_payload, validate_rules

    def receipt(row, states, *, staged=False):
        keys = {'id', 'created_at', 'project_id', 'state', 'digest'}
        if (not isinstance(row, dict) or row.keys() != (keys | {'payload'} if staged else keys)
                or row['project_id'] != args.get('destination_project_id', project)
                or row['state'] not in states or record_uuid(row['id']) != args.get('id', row['id'])):
            return False
        if not isinstance(row['created_at'], str) or len(row['created_at']) > 40 or datetime.fromisoformat(row['created_at']).utcoffset() is None:
            return False
        if row['state'] == 'erased':
            return row['digest'] is None
        if not _token(row['digest']) or op != 'reroute' and row['digest'] != args.get('digest', row['digest']):
            return False
        if staged:
            validate_payload(row['payload'])
            return row['digest'] == digest(row['payload'])
        return op != 'enqueue' or row['digest'] == digest(args['payload'])

    if op == 'publish':
        return data == {'token': args['expected_token']}
    if op not in ('pending', 'directory'):
        states = ('pending', 'claimed', 'rejected', 'cancelled', 'rerouted', 'delivered', 'erased')
        expected = {'claim': ('claimed',), 'ack': ('delivered',), 'cancel': ('cancelled',), 'reject': ('rejected',)}
        return receipt(data, expected.get(op, states))
    if op == 'pending':
        if data.keys() != {'items', 'next_after_id', 'routing_token'} or data['routing_token'] is not None and not _token(data['routing_token']):
            return False
        rows, key = data['items'], 'id'
    else:
        if (data.keys() != {'projects', 'next_after_id', 'directory_token'} or not _token(data['directory_token'])
                or data['directory_token'] != args.get('expected_directory_token', data['directory_token'])):
            return False
        rows, key = data['projects'], 'project_id'
    if not isinstance(rows, list) or len(rows) > 4:
        return False
    previous = args.get('after_id', '')
    for row in rows:
        if op == 'pending':
            if not receipt(row, ('pending', 'claimed'), staged=True):
                return False
        else:
            keys = {'project_id', 'label', 'rules'}
            if args.get('include_stale'):
                keys.add('rules_status')
            if not isinstance(row, dict) or row.keys() != keys or not isinstance(row['label'], str) or len(row['label']) > 240:
                return False
            if args.get('include_stale') and row['rules_status'] not in (
                    ('unavailable',) if row['rules'] is None else ('current', 'stale')):
                return False
            if row['rules'] is not None:
                validate_rules(row['rules'])
        if record_uuid(row[key]) <= previous:
            return False
        previous = row[key]
    return data['next_after_id'] is None or bool(rows) and data['next_after_id'] == previous


class CloudStore:
    def __init__(self, client, project_id):
        self.client = client
        self.project_id = record_uuid(project_id)

    def _call(self, action, **args):
        return _request(self.client, action, {'project_id': self.project_id, **args})

    def handoff(self, op, **kwargs):
        """Call the owner's bounded queue/directory using this project's binding."""
        if {'project_id', 'instance_id', 'recovery_epoch'} & kwargs.keys():
            raise MemoryClientError('invalid_request')
        data = self._call('handoff', op=op, **kwargs)
        try:
            if _handoff_result(op, kwargs, self.project_id, data):
                return data
        except (MemoryError, TypeError, ValueError):
            pass
        raise MemoryClientError('snapshot_incomplete' if op in HANDOFF_READ_OPS else 'outcome_unknown')

    def marker_pages(self, project_id=None):
        """Read the complete permanent set, even for projects barred from normal reads."""
        project_id = self.project_id if project_id is None else record_uuid(project_id)
        cursor = token = total = None
        seen = 0
        while True:
            request = {'after_kind': cursor[0], 'after_id': cursor[1], 'expected_token': token} if cursor else {}
            page = self._call('markers', project_id=project_id, **request)
            if set(page) != {'total', 'token', 'targets', 'more'}:
                raise MemoryClientError('snapshot_incomplete')
            if token is None:
                token, total = page['token'], page['total']
            entries = page['targets']
            if (not _token(token) or page['token'] != token or type(page['total']) is not int
                    or page['total'] != total or not isinstance(entries, list) or len(entries) > 64
                    or type(page['more']) is not bool):
                raise MemoryClientError('snapshot_incomplete')
            for entry in entries:
                try:
                    redaction_target(entry, project_id=project_id)
                except (TypeError, ValueError):
                    raise MemoryClientError('snapshot_incomplete') from None
                key = entry['kind'], entry['id']
                if cursor is not None and key <= cursor:
                    raise MemoryClientError('snapshot_incomplete')
                cursor = key
            seen += len(entries)
            if seen > total or page['more'] != (seen < total) or page['more'] and len(entries) != 64:
                raise MemoryClientError('snapshot_incomplete')
            yield entries
            if not page['more']:
                return

    def retired_bundles(self, hashes):
        result = self._call('markers', bundle_hashes=hashes)
        retired = result.get('retired')
        if (set(result) != {'retired'} or not isinstance(retired, list)
                or any(type(i) is not int or not 0 <= i < len(hashes) for i in retired)
                or retired != sorted(set(retired))):
            raise MemoryClientError('snapshot_incomplete')
        return set(retired)

    def inventory(self, *, page_limit=INVENTORY_LIMIT):
        return self.inventory_at(None, page_limit=page_limit)

    def inventory_at(self, expected_token, *, page_limit=INVENTORY_LIMIT):
        """Pin even the first transport page when the caller already has a reviewed token."""
        if page_limit is not None and (type(page_limit) is not int or not 1 <= page_limit <= INVENTORY_LIMIT):
            raise MemoryClientError('invalid_request')
        items = []
        cursor = total = None
        token = expected_token
        use_limit = page_limit
        while True:
            request = {'expected_token': token} if token is not None else {}
            if cursor is not None:
                request['after_id'] = cursor
            if use_limit is not None:
                request['limit'] = use_limit
            try:
                response = self._call('inventory', **request)
            except MemoryClientError as exc:
                if (use_limit is not None and exc.code == 'invalid_request'
                        and isinstance(exc.detail, str) and 'does not accept limit' in exc.detail):
                    # Safe read-only fallback for a pre-deploy Lambda that predates optional `limit`.
                    use_limit = None
                    continue
                raise
            if not {'token', 'items', 'next_after_id', 'total'} <= response.keys():
                raise MemoryClientError('snapshot_incomplete')
            if cursor is None:
                total = response['total']
                if token is None:
                    token = response['token']
            page = response['items']
            max_page = use_limit if use_limit is not None else 32
            if (not _token(token) or response['token'] != token or type(total) is not int or total < 0
                    or type(response['total']) is not int or response['total'] != total
                    or not isinstance(page, list) or len(page) > max_page or not all(_item(entry) for entry in page)):
                raise MemoryClientError('snapshot_incomplete')
            for item in page:
                if cursor is not None and item['id'] <= cursor:
                    raise MemoryClientError('snapshot_incomplete')
                cursor = item['id']
            items.extend(page)
            if response['next_after_id'] is None:
                if len(items) != total:
                    raise MemoryClientError('snapshot_incomplete')
                return {'token': token, 'items': items}
            if not page or len(items) >= total or response['next_after_id'] != cursor:
                raise MemoryClientError('snapshot_incomplete')

    def read(self, ids, expected_token):
        # Read a contiguous prefix per page (byte bounded); partial lists are never returned.
        if not isinstance(ids, list) or len(ids) > MAX_BATCH:
            raise MemoryClientError('invalid_request')
        records = []
        while True:
            remaining = ids[len(records):]
            page = self._call('read', ids=remaining, expected_token=expected_token)
            data = page.get('records')
            if (page.get('token') != expected_token or not isinstance(data, list) or len(data) > len(remaining)
                    or (remaining and not data) or type(page.get('remaining')) is not int
                    or page['remaining'] != len(remaining)-len(data)):
                raise MemoryClientError('snapshot_incomplete')
            for rid, entry in zip(remaining, data):
                try:
                    validate_project_envelope(entry, self.project_id)
                except (ValueError, TypeError):
                    raise MemoryClientError('snapshot_incomplete') from None
                if entry['record']['id'] != rid:
                    raise MemoryClientError('snapshot_incomplete')
            records.extend(data)
            if not page['remaining']:
                return records

    def apply(self, changes, expected_token):
        response = self._call('apply', changes=changes, expected_token=expected_token, taxonomy_version=TAXONOMY_VERSION)
        changed, token = response.get('changed'), response.get('token')
        ids = {env['record']['id'] for env in changes}
        if not isinstance(changed, list) or any(not isinstance(rid, str) for rid in changed):
            raise MemoryClientError('outcome_unknown')
        changed_ids = set(changed)
        if (len(changed_ids) != len(changed) or not changed_ids <= ids or not _token(token)
                or bool(changed) != (token != expected_token)):
            raise MemoryClientError('outcome_unknown')
        return {'token': token, 'changed': changed}

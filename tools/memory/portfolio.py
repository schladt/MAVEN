"""Bounded wire contract for Nexus portfolio registry operations. No provider access."""
from __future__ import annotations

from datetime import datetime
import re

from .validation import fields, invalid, reject_secrets, text, uuid_string

PORTFOLIO_READ_OPS = ('list',)
PORTFOLIO_WRITE_OPS = ('create', 'lifecycle', 'attach', 'detach', 'report')
PORTFOLIO_OPS = PORTFOLIO_READ_OPS + PORTFOLIO_WRITE_OPS
PROJECT_STATES = ('active', 'paused', 'archived')
NEXUS_TAG = 'maven-home'
NEXUS_LABEL = 'Nexus'
LIST_LIMIT = 200
REVISION_RE = re.compile(r'[0-9a-f]{64}\Z')
STATUS_RE = re.compile(r'[a-z][a-z0-9_-]{0,63}\Z')


def _line(value, maximum, key):
    text(value, maximum, name=key)
    if not value.isprintable():
        invalid(f'{key} must be single-line printable text')


def _revision(value, key='revision'):
    if not isinstance(value, str) or not REVISION_RE.fullmatch(value):
        invalid(f'{key} must be a 64-character lowercase hex revision token')


def _timestamp(value, key):
    if value is None:
        return
    if not isinstance(value, str) or len(value) > 40 or 'T' not in value:
        invalid(f'{key} must be an ISO-8601 timestamp with UTC offset or null')
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        invalid(f'{key} must be an ISO-8601 timestamp with UTC offset or null')
    if parsed.utcoffset() is None:
        invalid(f'{key} must include a timezone offset')


def normalize_workspace_path(path: str) -> str:
    """Validate and normalize an absolute workspace path for cross-project exclusivity."""
    if not isinstance(path, str) or not path or len(path) > 1024 or '\x00' in path:
        invalid('path must be a non-empty absolute path of at most 1024 characters')
    if path != path.strip() or not path.isprintable():
        invalid('path must be single-line printable text without surrounding whitespace')
    if not path.startswith('/'):
        invalid('path must be an absolute path')
    normalized = path.rstrip('/')
    if not normalized:
        invalid('path cannot be the filesystem root')
    parts = normalized.split('/')[1:]
    if any(part in ('', '.', '..') for part in parts):
        invalid('path must be normalized without empty, . or .. segments')
    return normalized


def validate_request(request):
    """Validate a /v1/reconcile/portfolio request before touching the database."""
    if not isinstance(request, dict):
        invalid('request must be an object')
    op = request.get('op')
    base = {'instance_id', 'recovery_epoch', 'nexus_id', 'op'}
    required: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()
    if op == 'list':
        optional = ('after_id', 'expected_list_token', 'limit')
    elif op == 'create':
        required = ('project_id', 'label')
        optional = ('description',)
    elif op == 'lifecycle':
        required = ('project_id', 'state', 'revision')
    elif op == 'attach':
        required = ('project_id', 'workspace_id', 'machine_id', 'path')
        optional = ('revision',)
    elif op == 'detach':
        required = ('project_id', 'workspace_id', 'revision')
    elif op == 'report':
        required = ('project_id', 'workspace_id')
        optional = ('last_sync', 'last_reconcile', 'status', 'pending')
    else:
        invalid('unknown portfolio registry operation')
    fields(request, base.union(required), optional)
    reject_secrets(request)
    for key in ('instance_id', 'recovery_epoch', 'nexus_id', 'project_id', 'workspace_id', 'after_id'):
        if key in request:
            uuid_string(request[key], name=key)
    if op == 'list':
        if 'after_id' in request and 'expected_list_token' not in request:
            invalid('list continuation requires expected_list_token')
        if 'expected_list_token' in request:
            _revision(request['expected_list_token'], 'expected_list_token')
        if 'limit' in request:
            limit = request['limit']
            if type(limit) is not int or not 1 <= limit <= LIST_LIMIT:
                invalid(f'limit must be an integer from 1 to {LIST_LIMIT}')
    elif op == 'create':
        _line(request['label'], 240, 'label')
        if request['label'].strip().casefold() == NEXUS_LABEL.casefold() and request['project_id'] != request['nexus_id']:
            invalid('Nexus is a reserved project label')
        if 'description' in request:
            text(request['description'], 2000, empty=True, name='description')
    elif op == 'lifecycle':
        if request['state'] not in PROJECT_STATES:
            invalid('state must be one of active, paused, archived')
        _revision(request['revision'])
        if request['project_id'] == request['nexus_id'] and request['state'] != 'active':
            invalid('Nexus project cannot be paused or archived')
    elif op == 'attach':
        _line(request['machine_id'], 160, 'machine_id')
        if request['machine_id'] != request['machine_id'].strip():
            invalid('machine_id must not have surrounding whitespace')
        normalize_workspace_path(request['path'])
        if 'revision' in request:
            _revision(request['revision'])
    elif op == 'detach':
        _revision(request['revision'])
    elif op == 'report':
        if 'last_sync' in request:
            _timestamp(request['last_sync'], 'last_sync')
        if 'last_reconcile' in request:
            _timestamp(request['last_reconcile'], 'last_reconcile')
        if 'status' in request and request['status'] is not None:
            if not isinstance(request['status'], str) or not STATUS_RE.fullmatch(request['status']):
                invalid('status must be a lowercase status identifier or null')
        if 'pending' in request and request['pending'] is not None:
            pending = request['pending']
            if type(pending) is not int or not 0 <= pending <= 2147483647:
                invalid('pending must be a non-negative integer or null')
    return request


def _valid_timestamp(value) -> bool:
    if value is None:
        return True
    if not isinstance(value, str) or len(value) > 40 or 'T' not in value:
        return False
    try:
        return datetime.fromisoformat(value).utcoffset() is not None
    except ValueError:
        return False


def validate_workspace(entry) -> bool:
    keys = {'id', 'machine_id', 'path', 'attached_at', 'last_sync', 'last_reconcile', 'status', 'pending'}
    if not isinstance(entry, dict) or entry.keys() != keys:
        return False
    try:
        uuid_string(entry['id'], name='id')
        normalize_workspace_path(entry['path'])
    except Exception:
        return False
    if (not isinstance(entry['machine_id'], str) or not 1 <= len(entry['machine_id']) <= 160
            or entry['machine_id'] != entry['machine_id'].strip() or not entry['machine_id'].isprintable()):
        return False
    if not _valid_timestamp(entry['attached_at']) or entry['attached_at'] is None:
        return False
    if not _valid_timestamp(entry['last_sync']) or not _valid_timestamp(entry['last_reconcile']):
        return False
    if entry['status'] is not None and (not isinstance(entry['status'], str) or not STATUS_RE.fullmatch(entry['status'])):
        return False
    if entry['pending'] is not None and (type(entry['pending']) is not int or not 0 <= entry['pending'] <= 2147483647):
        return False
    return True


def validate_project(entry) -> bool:
    keys = {'id', 'label', 'description', 'state', 'revision', 'is_nexus', 'workspaces'}
    if not isinstance(entry, dict) or entry.keys() != keys:
        return False
    try:
        uuid_string(entry['id'], name='id')
    except Exception:
        return False
    if (not isinstance(entry['label'], str) or not 1 <= len(entry['label']) <= 240
            or not entry['label'].strip() or not entry['label'].isprintable()):
        return False
    if not isinstance(entry['description'], str) or len(entry['description']) > 2000 or '\x00' in entry['description']:
        return False
    if entry['state'] not in PROJECT_STATES:
        return False
    if not isinstance(entry['revision'], str) or not REVISION_RE.fullmatch(entry['revision']):
        return False
    if type(entry['is_nexus']) is not bool:
        return False
    if entry['is_nexus'] and entry['label'] != NEXUS_LABEL:
        return False
    workspaces = entry['workspaces']
    if not isinstance(workspaces, list):
        return False
    seen = set()
    for ws in workspaces:
        if not validate_workspace(ws) or ws['id'] in seen:
            return False
        seen.add(ws['id'])
    return True


def validate_response(op: str, args: dict, data: dict) -> bool:
    """Verify exact bounded response shapes from /v1/reconcile/portfolio."""
    if not isinstance(data, dict):
        return False
    if op == 'list':
        if data.keys() != {'projects', 'list_token', 'next_after_id'}:
            return False
        if not isinstance(data['list_token'], str) or not REVISION_RE.fullmatch(data['list_token']):
            return False
        if 'expected_list_token' in args and data['list_token'] != args['expected_list_token']:
            return False
        projects = data['projects']
        max_rows = args.get('limit', LIST_LIMIT)
        if not isinstance(projects, list) or len(projects) > max_rows:
            return False
        previous = args.get('after_id', '')
        for project in projects:
            if not validate_project(project) or project['id'] <= previous:
                return False
            previous = project['id']
        next_after = data['next_after_id']
        if next_after is not None and (not projects or next_after != previous):
            return False
        return True
    if data.keys() != {'project'} or not validate_project(data['project']):
        return False
    project = data['project']
    if project['id'] != args.get('project_id'):
        return False
    if op == 'lifecycle' and project['state'] != args.get('state'):
        return False
    if op == 'attach':
        ws_id = args.get('workspace_id')
        matched = [ws for ws in project['workspaces'] if ws['id'] == ws_id]
        if len(matched) != 1 or matched[0]['machine_id'] != args.get('machine_id'):
            return False
        try:
            if normalize_workspace_path(matched[0]['path']) != normalize_workspace_path(args['path']):
                return False
        except Exception:
            return False
    if op == 'detach' and any(ws['id'] == args.get('workspace_id') for ws in project['workspaces']):
        return False
    if op == 'report' and not any(ws['id'] == args.get('workspace_id') for ws in project['workspaces']):
        return False
    return True

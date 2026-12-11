"""Review and submit owner-approved project handoffs without opening the destination folder."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from uuid import UUID

from tools.home import load_home
from tools.memory.client import MemoryClientError
from tools.memory.environment import configured_client
from tools.memory.reconcile_cloud import CloudStore
from tools.project import ProjectError, default_environment
from tools.team_policy import guard_cli
from tools.uninstall.common import UninstallError, read_private


def _uuid(text):
    try:
        return str(UUID(text))
    except ValueError:
        raise argparse.ArgumentTypeError('expected a project or item UUID') from None


def _pages(store, op, field):
    rows = []
    directory_token = None
    after = None
    include_stale = op == 'directory'
    while True:
        args = {'after_id': after} if after else {}
        if directory_token is not None:
            args['expected_directory_token'] = directory_token
        if include_stale:
            args['include_stale'] = True
        try:
            page = store.handoff(op, **args)
        except MemoryClientError as exc:
            # Older services reject the optional field. Negotiate only on the
            # first read; never switch snapshots midway or retry a mutation.
            if not include_stale or after is not None or exc.code != 'invalid_request':
                raise
            include_stale = False
            continue
        if op == 'directory':
            observed = page.get('directory_token')
            if not observed or directory_token is not None and observed != directory_token:
                raise MemoryClientError('snapshot_incomplete')
            directory_token = observed
        batch = page[field]
        key = 'project_id' if op == 'directory' else 'id'
        for row in batch:
            if after is not None and row[key] <= after:
                raise MemoryClientError('snapshot_incomplete')
            rows.append(row)
            after = row[key]
        cursor = page['next_after_id']
        if cursor is None:
            return rows
        if not batch or cursor != after:
            raise MemoryClientError('snapshot_incomplete')


def request(store, args, default):
    if args.op == 'directory':
        projects = _pages(store, 'directory', 'projects')
        if not any(row['project_id'] == default for row in projects):
            raise MemoryClientError('nexus_project_unavailable')
        return {'default_project_id': default, 'projects': projects}
    if args.op == 'pending':
        return {'project_id': store.project_id, 'items': _pages(store, 'pending', 'items')}
    body = {'id': args.id}
    if args.op == 'enqueue':
        from tools.memory.handoff import create_id
        payload = body['payload'] = read_private(args.payload)
        if not isinstance(payload, dict) or not isinstance(payload.get('actions'), list):
            raise MemoryClientError('invalid_request')
        for index, action in enumerate(payload['actions']):
            if isinstance(action, dict) and action.get('op') == 'create' and 'id' not in action:
                if action.get('kind') not in ('task', 'entity') or not isinstance(action.get('data'), dict):
                    raise MemoryClientError('invalid_request')
                if action['kind'] == 'entity' and not {'source', 'id', 'thread_id'} <= action['data'].keys():
                    raise MemoryClientError('invalid_request', detail='A comms-pointer requires source, id and thread_id.')
                action['id'] = create_id(store.project_id, args.id, index, action['kind'], action['data'])
    elif args.op != 'status':
        body['digest'] = args.digest
        if args.op == 'reroute':
            body['destination_project_id'] = args.to
    return store.handoff(args.op, **body)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    ops = parser.add_subparsers(dest='op', required=True)
    ops.add_parser('directory', help='list active cloud projects and their derived rules')
    for name in ('enqueue', 'pending', 'status', 'cancel', 'reject', 'reroute'):
        cmd = ops.add_parser(name)
        cmd.add_argument('--project', type=_uuid, required=True, help='destination UUID, not a local path')
        if name != 'pending':
            cmd.add_argument('--id', type=_uuid, required=True, help='stable approved handoff UUID')
        if name == 'enqueue':
            cmd.add_argument('--payload', required=True, type=Path, help='0600 JSON file containing the approved actions')
        if name in ('cancel', 'reject', 'reroute'):
            cmd.add_argument('--digest', required=True, help='digest returned on submission or status')
        if name == 'reroute':
            cmd.add_argument('--to', required=True, type=_uuid)
    args = parser.parse_args(argv)
    if args.op not in ('directory', 'pending', 'status') and not guard_cli('handoff.' + args.op):
        return 2
    client = None
    try:
        env = default_environment()
        default = None
        if args.op == 'directory':
            home = load_home(env.parent)
            if not home or 'invalid' in home:
                raise MemoryClientError('nexus_project_unavailable')
            default = home['project_id']
        client = configured_client(env)
        if default and (home['instance_id'], home['recovery_epoch']) != (client.config['instance_id'], client.config['recovery_epoch']):
            raise MemoryClientError('context_stale')
        result = request(CloudStore(client, getattr(args, 'project', default)), args, default)
    except (MemoryClientError, OSError, UninstallError, ProjectError) as exc:
        code = getattr(exc, 'code', 'invalid_binding' if isinstance(exc, ProjectError) else 'private_input_unavailable')
        if code == 'nexus_project_unavailable':
            recovery = 'Check the configured Home binding and the visibility of that project in this MAVEN instance.'
        elif code in ('invalid_request', 'private_input_unavailable'):
            recovery = 'Check the action fields and use a single-link owner-only 0600 JSON input file. ' + (getattr(exc, 'detail', None) or '')
        elif args.op in ('enqueue', 'reroute', 'reject', 'cancel'):
            recovery = 'Inspect status by original destination and handoff ID before retrying. Use the original approved payload; do not invent a new item ID.'
        else:
            recovery = 'Check MAVEN sign-in, instance binding and handoff service version, then repeat this read.'
        print(json.dumps({'status': 'blocked', 'error': code, 'next_action': recovery}), file=sys.stderr)
        return 2
    finally:
        if client is not None:
            client.close()
    print(json.dumps(result, separators=(',', ':'), ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

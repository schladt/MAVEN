"""Compute addresses locally; resolve only from caller-supplied observations. Never send."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

from tools.address_names import canonical_name, grant_matches, project_slug
from tools.project import instance_home
from tools.team_policy import guard_cli


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    ops = parser.add_subparsers(dest='op', required=True)
    slug = ops.add_parser('slug', help='preview an abbreviation, or explicitly persist it in configured Home')
    slug.add_argument('--project', required=True, help='canonical project UUID')
    slug.add_argument('--label', required=True)
    action = slug.add_mutually_exclusive_group()
    action.add_argument('--save', action='store_true', help='get or allocate the stable address')
    action.add_argument('--rename', metavar='SLUG', help='explicitly change a stored address')
    name = ops.add_parser('name', help='compute and optionally verify a complete callsign')
    name.add_argument('--slug', required=True)
    name.add_argument('--machine', required=True, help='machine nickname')
    name.add_argument('--worker', type=int, help='worker number 1–999 (omit for leader)')
    name.add_argument('--granted', help='check the observed callsign, not just the expected one')
    resolve = ops.add_parser('resolve', help='resolve a prepared JSON snapshot, without contacting any session')
    resolve.add_argument('--snapshot', default='-', metavar='FILE', help='JSON file or - for stdin')
    args = parser.parse_args(argv)
    try:
        if args.op == 'slug':
            persist = args.save or args.rename is not None
            if persist:
                if not guard_cli('address.rename' if args.rename is not None else 'address.save'):
                    return 2
                from tools.address_registry import stored_slug
                value = stored_slug(instance_home(), args.project, args.label, rename=args.rename)
            else:
                value = project_slug(args.label, args.project)
            result = {'slug': value, 'stored': persist}
        elif args.op == 'name':
            expected = canonical_name(args.slug, args.machine, args.worker)
            result = {'name': expected}
            if args.granted is not None:
                result['canonical'] = grant_matches(expected, args.granted)
        else:
            from tools.address_resolve import resolve as lookup
            if args.snapshot == '-':
                snapshot = json.load(sys.stdin)
            else:
                with Path(args.snapshot).open(encoding='utf-8') as f:
                    snapshot = json.load(f)
            result = lookup(snapshot)
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(json.dumps({'status': 'blocked', 'reason': str(exc), 'next_action':
                          'Correct the supplied address, Home binding or observation snapshot, then retry.'}), file=sys.stderr)
        return 2
    print(json.dumps(result, separators=(',', ':')))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

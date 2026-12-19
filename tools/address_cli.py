"""Compute addresses locally and register an exact live Herdr leader. Never send."""
import argparse
import json
from pathlib import Path
import sys

from tools.address_names import canonical_name, grant_matches, project_slug
from tools.fleet_presence import UNAVAILABLE
from tools.project import instance_home


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    ops = parser.add_subparsers(dest='op', required=True)
    slug = ops.add_parser('slug', help='preview an abbreviation, or explicitly persist it in configured Nexus')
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
    enroll = ops.add_parser('enroll', help='save an explicitly confirmed machine ID and nickname in local Nexus')
    enroll.add_argument('--machine', required=True, help='stable Herdr core ID, not hostname')
    enroll.add_argument('--nickname', required=True)
    routes = ops.add_parser('routes', help='read observer-local routes, or explicitly replace them from a JSON object')
    routes.add_argument('--observer', required=True, help='stable ID of the observing core')
    routes.add_argument('--file', type=Path, help='complete confirmed ID-to-route map, including observer: self')
    for op, help_text in [('register-leader', 'claim the local seat from the exact leader’s own Herdr terminal'),
                          ('handover', 'transfer the exact local seat from the verified successor’s Herdr terminal')]:
        seat = ops.add_parser(op, help=help_text)
        seat.add_argument('--cwd', required=True)
        seat.add_argument('--project', required=True, help='bound project UUID')
        seat.add_argument('--machine', required=True, help='stable local core ID')
        seat.add_argument('--session', required=True, help='exact current native session UUID')
        if op == 'handover':
            seat.add_argument('--to', required=True, help='verified successor session UUID')
    resolve = ops.add_parser('resolve', help='resolve a prepared JSON snapshot, without contacting any session')
    resolve.add_argument('--snapshot', default='-', metavar='FILE', help='JSON file or - for stdin')
    args = parser.parse_args(argv)
    try:
        if args.op == 'slug':
            persist = args.save or args.rename is not None
            if persist:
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
        elif args.op == 'enroll':
            from tools.address_registry import enroll_machine
            result = enroll_machine(instance_home(), args.machine, args.nickname)
        elif args.op == 'routes':
            from tools.address_local import read_routes, save_routes
            home = instance_home()
            if args.file is not None:
                with args.file.open(encoding='utf-8') as f:
                    save_routes(home, args.observer, json.load(f))
            result = {'routes': read_routes(home, args.observer)}
        elif args.op in ('register-leader', 'handover'):
            from tools import address_local, fleet_presence as presence, team_launch, team_placement
            from tools.address_registry import stored_slug
            home = instance_home()
            successor = args.to if args.op == 'handover' else args.session
            with team_launch._core(args.machine) as call:
                proof, label = presence.registration_proof(call, args.machine, args.cwd, args.project, successor)
                machines, _ = presence.registry()
                if args.machine not in machines:
                    raise ValueError('Enroll this Herdr core before registering a Fleet leader.')
                seat = (home, args.machine, args.project, args.session)
                if args.op == 'handover':
                    result = address_local.handover(*seat, successor, proof=proof)
                else:
                    result = address_local.register_leader(*seat, proof=proof)
                if result.get('role') == 'leader':
                    named = False
                    try:
                        name = canonical_name(stored_slug(home, args.project, label), machines[args.machine]['nickname'])
                        result['name'] = name
                        entry = presence.endpoint(call, args.machine, proof['terminal'], caller=True)
                        named = bool(entry and entry['session_id'] == successor and
                                     team_placement.name_leader(call, proof['terminal'], proof['created_ms'], name))
                    except UNAVAILABLE:
                        pass  # The committed seat is authoritative even if its display could not be named.
                    result['pane_named'] = named
                    if not named:
                        result['next_action'] = 'To name the pane, open the registered leader in the project space and rerun register-leader.'
        else:
            from tools.address_resolve import resolve as lookup
            if args.snapshot == '-':
                snapshot = json.load(sys.stdin)
            else:
                with Path(args.snapshot).open(encoding='utf-8') as f:
                    snapshot = json.load(f)
            result = lookup(snapshot)
    except UNAVAILABLE as exc:
        print(json.dumps({'status': 'blocked', 'reason': str(exc), 'next_action':
                          'Correct the supplied address, Nexus binding or observation snapshot, then retry.'}), file=sys.stderr)
        return 2
    print(json.dumps(result, separators=(',', ':')))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

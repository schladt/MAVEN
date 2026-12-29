"""Machine Center. Observations are not capabilities. Only reviewed local lab files change.

The optional, host-injected store.machine_adapter supplies passive observe(), an
atomic restart_if_stopped(generation) supervisor and/or open_observer(pin). No
callable, command, path, telemetry or claim of authority is accepted over IPC.
"""
from collections import Counter
from datetime import datetime
from hashlib import sha256
import json
import os
import re
import stat
import time
from uuid import uuid4

from . import peer_identity, peer_routes, peer_stream, recovery, workforce
from .peer_revision import canonical, digest, key_of, revision_id


READ = frozenset('machine.' + name for name in (
    'status', 'list', 'health', 'diagnose', 'remove.preview', 'policy', 'rollout.preview', 'rollout.status'))
_COMPONENTS = ('maven', 'omp', 'agy', 'herdr')
_TTL = 300
_MAX = 4 * 1024 * 1024
_RESERVE = 64 * 1024 * 1024


def _fields(args, required=(), optional=()):
    if not isinstance(args, dict) or not set(required) <= args.keys() or args.keys() - set(required) - set(optional):
        raise ValueError('Check the fields for this machine operation.')


def _number(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def _flag(value):
    return value if type(value) is bool else None


def _version(value):
    return value if isinstance(value, str) and re.fullmatch(r'[0-9]{1,6}(?:\.[0-9]{1,6}){0,3}', value) else None


def _time(value):
    if isinstance(value, str):
        try:
            return int(datetime.fromisoformat(value).timestamp())
        except (ValueError, OSError, OverflowError):
            return None
    if isinstance(value, float) and 0 <= value < 2**63:
        return int(value)
    return _number(value)


def _fresh(value):
    return value is not None and 0 <= time.time() - value <= _TTL


def _table(store, name):
    return store.db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (name,)).fetchone()


def _get(store, key):
    if _table(store, 'hm_machine_local'):
        row = store.db.execute('SELECT value FROM hm_machine_local WHERE key=?', (key,)).fetchone()
        if row:
            return json.loads(row[0])
    return None


def _save(store, key, value):
    store.db.execute('CREATE TABLE IF NOT EXISTS hm_machine_local(key TEXT PRIMARY KEY,value TEXT NOT NULL)')
    store.db.execute('INSERT INTO hm_machine_local(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, canonical(value)))
    return value


def _members(store):
    return {store.device_id: {'device_id': store.device_id, 'revoked': store.revoked(store.device_id)},
            **{p['device_id']: p for p in peer_identity.peers(store)}}


def _member(store, device, *, active=False):
    member = _members(store).get(device) if isinstance(device, str) else None
    if not member or (active and member['revoked']):
        raise ValueError('Select the exact enrolled, non-revoked device ID, not a display name.')
    return member


def _component(value):
    if value not in _COMPONENTS:
        raise ValueError('Choose a supported component.')
    return value


def _observe(store):
    observe = getattr(getattr(store, 'machine_adapter', None), 'observe', None)
    if not observe:
        return {}
    try:
        data = observe()
    except (OSError, TimeoutError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _work(store, device):
    counts = Counter()
    for row in store.list(kind='assignment'):
        data = row['data']
        if data.get('device') == device and data.get('state') in workforce.ACTIVE:
            counts[row['project_id'], 'worker'] += 1
    for row in store.list(kind='job_run'):
        data = row['data']
        local = data.get('device_id') == device or any(
            step.get('assigned_peer') == device for step in (data.get('steps') or {}).values())
        if local and data.get('status') in ('running', 'uncertain', 'blocked', 'failed'):
            counts[row['project_id'], 'automation_' + data['status']] += 1
    if device == store.device_id and _table(store, 'inventory_transfers'):
        for pid, count in store.db.execute("SELECT project_id,count(*) FROM inventory_transfers WHERE state='in_progress' GROUP BY project_id"):
            counts[pid, 'transfer'] += count
    return [{'project': digest(pid), 'kind': kind, 'count': n} for (pid, kind), n in sorted(counts.items())]


def _protection(store, device):
    unique = unavailable = gaps = 0
    for row in store.list(kind='inventory.asset'):
        data = row['data']
        if data.get('status') != 'active':
            continue
        copies = {loc.get('machine_id') for loc in data.get('locations', []) if loc.get('available') is True and loc.get('digest')}
        unique += copies == {device}
        unavailable += not copies
        if device == store.device_id and data.get('policy', {}).get('transfer') == 'selected':
            names = {loc.get('digest') for loc in data.get('locations', [])}
            pins = store.db.execute('SELECT name FROM hm_copies WHERE doc=? AND peer IS NULL', (key_of(row),))
            gaps += not any(pin[0] in names and (store.root / 'objects' / revision_id(pin[0])).is_file() for pin in pins)
    backup = drill = overdue = None
    if device == store.device_id:
        if _table(store, 'recovery_backups'):
            backup = _time(store.db.execute('SELECT max(last_verified_at) FROM recovery_backups WHERE independent_copy=1 AND objects_missing=0').fetchone()[0])
        if _table(store, 'recovery_drills'):
            drill = _time(store.db.execute('SELECT max(ran_at) FROM recovery_drills WHERE certified_all_devices=1 AND partial_coverage=0').fetchone()[0])
        if _table(store, 'recovery_drill_schedule'):
            interval = store.db.execute('SELECT min(cadence_hours) FROM recovery_drill_schedule WHERE enabled=1').fetchone()[0]
            if interval:
                overdue = not drill or time.time() - drill > interval * 3600
    return dict(known_unique_originals=unique, originals_unconfirmed=unavailable,
                selected_without_pin=gaps if device == store.device_id else None,
                independent_backup_verified=backup, tested_restore=drill, drill_overdue=overdue, coverage='known_records_only')


def _components(sample, observed):
    result = {}
    for component in _COMPONENTS:
        name = 'hc' if component == 'herdr' else component
        details = observed.get('components', {}).get(component, {})
        installed = sample['installed'].get('maven-cloud-memory') if component == 'maven' else details.get('installed')
        result[component] = dict(discoverable=bool(installed) if component == 'maven' else sample['native'][name]['discoverable'],
                                 installed=_version(installed), running=_version(details.get('running')),
                                 configured=_flag(details.get('configured')), authenticated=_flag(details.get('authenticated')),
                                 verified_at=_time(details.get('verified_at')))
    return result


def _sources(store, facts):
    members = {k for k, v in _members(store).items() if not v['revoked']}
    result = []
    for entry in facts.get('sources', [])[:256]:
        family = entry.get('provider')
        if family not in ('mail', 'calendar', 'teams', 'signal', 'slack', 'gmail', 'outlook'):
            continue
        authorized = sorted(members.intersection(entry.get('authorized', ())))
        preferred = entry.get('preferred')
        remedy = None
        if store.device_id not in authorized:
            remedy = 'check_on_authorized_device'
        elif entry.get('authenticated') is False:
            remedy = 'owner_sign_in_on_this_device'
        result.append(dict(source=digest([family, entry['id']]), provider=family, authorized=authorized,
                           preferred=preferred if preferred in authorized else None, remedy=remedy,
                           fallback=[d for d in entry.get('fallback', []) if d in authorized],
                           authenticated=_flag(entry.get('authenticated')), configured=_flag(entry.get('configured')),
                           last_attempt=_time(entry.get('last_attempt')), last_success=_time(entry.get('last_success'))))
    return result


def _memory():
    try:
        pages, size = os.sysconf('SC_PHYS_PAGES'), os.sysconf('SC_PAGE_SIZE')
        return pages * size if min(pages, size) > 0 else None
    except (OSError, ValueError, AttributeError):
        return None


def _published(store, device):
    # A relay or a third peer must not be able to assert another machine's sample.
    row = store.get('nexus', 'machine_sample', device)
    if not row or not store.db.execute('SELECT 1 FROM hm_revisions WHERE revision=? AND origin=? AND signature IS NOT NULL',
                                       (row['revision'], device)).fetchone():
        return {}
    data = row['data']
    return _summary(data)


def _summary(data):
    # Strict projection on both sides. Never copy source identifiers, terminals, paths or free text.
    out = {k: _number(data.get(k)) for k in ('observed', 'free_bytes', 'memory_bytes', 'cpu_count', 'active', 'schema')}
    out.update({k: _flag(data.get(k)) for k in ('runtime', 'herdr', 'pressure', 'sessions_idle')})
    out['os'] = data.get('os') if data.get('os') in ('Darwin', 'Linux', 'Windows') else None
    out['arch'] = data.get('arch') if data.get('arch') in ('arm64', 'aarch64', 'x86_64', 'AMD64') else None
    if not isinstance(data.get('artifacts', {}), dict):
        return {}
    out['artifacts'] = {k: v for k, v in data.get('artifacts', {}).items()
                        if k in _COMPONENTS and isinstance(v, str) and re.fullmatch('[0-9a-f]{64}', v)}
    return out


def _local(store, facts):
    sample = workforce._status(store)
    work = _work(store, store.device_id)
    idle = _flag(facts.get('sessions_idle'))
    pressure = sample['free_bytes'] < _RESERVE or facts.get('pressure') is True
    for pid in facts.get('leader_projects', [])[:128]:
        work.append(dict(project=digest(pid), kind='leader', count=1))
    artifacts = {}
    for component in _COMPONENTS:
        state = _get(store, 'artifact:' + component)
        if state and _installed(store, state) == 'verified':
            artifacts[component] = state['current']['sha256']
    models = [dict(harness=m['harness'], model=digest(m['id']), entitled=_flag(m.get('entitled')),
                   quota_remaining=_number(m.get('quota_remaining')), verified_at=_time(m.get('verified_at')))
              for m in facts.get('models', [])[:128] if m.get('harness') in ('omp', 'agy')]
    return dict(_summary(sample), runtime=_flag(facts.get('runtime')), herdr=_flag(facts.get('herdr')),
                pressure=pressure, memory_bytes=_memory(), database_bytes=sample['database_bytes'], sessions_idle=idle,
                active=sum(w['count'] for w in work if w['kind'] not in ('automation_failed', 'automation_blocked')),
                components=_components(sample, facts), models=models, sources=_sources(store, facts), workloads=work,
                leaders=_number(facts.get('leaders')), skills=len(store.list(kind='skill')), artifacts=artifacts)


def _health(store, device):
    member = _member(store, device)
    local = device == store.device_id
    route = None if local else peer_routes.status(store, device)
    if local:
        snapshot = _local(store, _observe(store))
        verified = snapshot['observed']
        link = 'local'
    else:
        snapshot = {} if member['revoked'] else _published(store, device)
        direct = store.db.execute("SELECT max(observed) FROM hm_batches WHERE peer=? AND stream='direct'", (device,)).fetchone()[0]
        verified = max(filter(None, (_time(route.get('last_verified')), _time(direct))), default=None)
        if member['revoked']:
            link = 'revoked'
        elif route.get('failures'):
            link = 'unreachable'
        else:
            link = 'verified' if _fresh(verified) else 'unknown'
    with store.transaction(write=False):
        coverage = None if local else peer_stream.status(store, device)
        protection = _protection(store, device)
        conflicts = store.db.execute('SELECT count(*) FROM (SELECT doc FROM hm_revisions WHERE visible GROUP BY doc HAVING count(*)>1)').fetchone()[0]
    findings = []
    if link not in ('local', 'verified'):
        findings.append('peer_' + link)
    if not _fresh(snapshot.get('observed')):
        findings.append('stale_or_missing_sample')
    for k in ('runtime', 'herdr'):
        if snapshot.get(k) is False:
            findings.append(k + '_unavailable')
    for k in ('pressure', 'active'):
        if snapshot.get(k):
            findings.append(k)
    if protection['selected_without_pin']:
        findings.append('missing_pins')
    if protection['drill_overdue']:
        findings.append('recovery_drill_overdue')
    if local and not protection['tested_restore']:
        findings.append('restore_unproven')
    if local and recovery.held(store):
        findings.append('recovery_hold')
    for source in snapshot.get('sources', []):
        if source['remedy']:
            findings.append(source['remedy'])
        elif (source['last_attempt'] or 0) > (source['last_success'] or 0):
            findings.append('refresh_unconfirmed')
    state = ('offline' if link == 'unreachable' else 'unknown' if link in ('revoked', 'unknown') else
             'degraded' if findings or snapshot.get('runtime') is not True else 'online')
    return dict(device_id=device, alias=_get(store, 'alias:' + device), local=local, state=state, link=link,
                last_verified=verified, sample=snapshot, findings=dict(Counter(findings)), protection=protection,
                conflicts_known_locally=conflicts, replication=coverage, copies_unverified=not local)


def _policy(store, args, apply):
    _fields(args, ('device_id', 'component', 'automatic', 'preview') if apply else (),
            ('device_id', 'component', 'automatic'))
    device = args.get('device_id', store.device_id)
    _member(store, device, active=True)
    component = _component(args.get('component', 'maven'))
    key = f'policy:{device}:{component}'
    current = _get(store, key) or False
    proposed = args.get('automatic', current)
    if type(proposed) is not bool:
        raise ValueError('Choose an explicit automatic update preference.')
    plan = dict(device_id=device, component=component, automatic=current, proposed=proposed,
                affected=[device], checks='passive', restart='supervisor_only',
                updates='reviewed_disposable_only', migration='separate_review', provider_access=False)
    if apply:
        if args['preview'] != digest(plan):
            raise ValueError('Review the current affected device and policy first.')
        _save(store, key, proposed)
        return _policy(store, {'device_id': device, 'component': component}, False)
    return dict(plan, preview=digest(plan))


def _restart(store):
    adapter = getattr(store, 'machine_adapter', None)
    restart = getattr(adapter, 'restart_if_stopped', None)
    facts = _observe(store)
    generation = _number(facts.get('generation'))
    if not restart or generation is None or facts.get('runtime') is not False or facts.get('safe_restart') is not True:
        raise ValueError('No exclusive stopped-service proof with pending work preserved. Inspect the local supervisor.')
    now = int(time.time())
    with store.transaction():
        history = [t for t in (_get(store, 'restart') or []) if now - t < 3600]
        if len(history) >= 3:
            raise ValueError('Repeated service failure. Inspect the supervisor before retrying.')
        if history and now < history[-1] + 15 * 2 ** (len(history) - 1):
            raise ValueError('Service restart cooling down; recheck health first.')
        _save(store, 'restart', history + [now])
    # The supervisor must compare generation and acquire the service singleton atomically.
    started = restart(generation) is True
    after = _observe(store)
    return dict(verified=started and after.get('runtime') is True and _number(after.get('generation')) not in (None, generation),
                attempts=len(history) + 1, device_id=store.device_id)


def _terminal(store, args):
    _fields(args, ('device_id', 'terminal', 'session_id', 'created_at'))
    adapter = getattr(store, 'machine_adapter', None)
    observe = getattr(adapter, 'open_observer', None)
    if (not observe or recovery.held(store, capability='network')
            or args['device_id'] != store.device_id or not _number(args['created_at'])
            or not all(isinstance(args[k], str) and re.fullmatch(r'[A-Za-z0-9_-]{1,128}', args[k])
                       for k in ('terminal', 'session_id'))):
        raise ValueError('Select the verified local terminal, birth time and session; observation only.')
    if observe(dict(args)) is not True:
        raise ValueError('Terminal identity changed or read-only attachment unavailable. Refresh the selection.')
    return {'device_id': store.device_id, 'mode': 'observation'}


# Reviewed disposable fixtures only. The caller never supplies a filesystem path or command.
def _directory(store, create=False):
    folder = store.root / 'machine-lab'
    binding = _get(store, 'lab')
    if create and not binding:
        folder.mkdir(mode=0o700)
        st = folder.lstat()
        binding = _save(store, 'lab', [st.st_dev, st.st_ino])
    if not binding:
        raise ValueError('Prepare an explicit disposable artifact directory on this device first.')
    st = folder.lstat()
    if (not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077
            or binding != [st.st_dev, st.st_ino]):
        raise ValueError('Managed lab directory changed. Preserve it and inspect ownership.')
    return folder


def _read(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        st = os.fstat(stream.fileno())
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1
                or st.st_mode & 0o177 or not 0 < st.st_size <= _MAX):
            raise ValueError('Select an owner-private non-executable disposable artifact, at most 4 MiB.')
        data = stream.read(_MAX + 1)
        if len(data) != st.st_size:
            raise ValueError('Artifact changed during inspection.')
        return data


def _package(store, release):
    data = _read(_directory(store) / (revision_id(release['sha256']) + '.pkg'))
    if sha256(data).hexdigest() != release['sha256'] or len(data) != release['size']:
        raise ValueError('Staged content does not match the reviewed package.')
    return data


def _installed(store, state):
    try:
        folder = _directory(store)
        target = folder / (_component(state['component']) + '.artifact')
        if not os.path.lexists(target):
            return 'missing'
        data = _read(target)
        return 'verified' if sha256(data).hexdigest() == state['current']['sha256'] else 'drift'
    except (ValueError, OSError):
        return 'drift'


def _release(args):
    if not _version(args['version']) or not 0 < (_number(args['size']) or 0) <= _MAX:
        raise ValueError('Review version and bounded package size.')
    return dict(version=args['version'], sha256=revision_id(args['sha256']), size=args['size'])


def _install(store, component, release, previous, *, repair=False):
    data = _package(store, release)
    folder = _directory(store)
    dest = folder / (component + '.artifact')
    stage = folder / (uuid4().hex + '.partial')
    fd = os.open(stage, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, 'wb') as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        with store.transaction():
            _directory(store)
            if _get(store, 'artifact:' + component) != previous or recovery.held(store):
                raise ValueError('Artifact revision or recovery authority changed.')
            if previous is None or repair:
                os.link(stage, dest, follow_symlinks=False)
                stage.unlink()
            else:
                if _installed(store, previous) != 'verified':
                    raise ValueError('Local drift; preserve the managed file and review.')
                os.replace(stage, dest)
            state = dict(component=component, current=release, previous=previous['current'] if previous else None)
            if repair:
                state = previous
            if _installed(store, state) != 'verified':
                raise ValueError('Installed bytes unverified. Inspect before retrying.')
            fd = os.open(folder, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            return _save(store, 'artifact:' + component, state)
    finally:
        stage.unlink(missing_ok=True)


def _artifact(store, op, args):
    if args.get('disposable') is not True:
        raise ValueError('Only explicitly disposable owned artifacts are supported.')
    if op == 'machine.artifact.prepare':
        _fields(args, ('disposable',))
        with store.transaction():
            _directory(store, create=True)
        return dict(directory='machine-lab', package='<sha256>.pkg', maximum_bytes=_MAX)
    component = _component(args.get('component'))
    state = _get(store, 'artifact:' + component)
    if op == 'machine.artifact.create':
        _fields(args, ('component', 'version', 'size', 'sha256', 'disposable'))
        if state or os.path.lexists(_directory(store) / (component + '.artifact')):
            raise ValueError('Already present. Review a versioned upgrade instead.')
        return _install(store, component, _release(args), None)
    _fields(args, ('component', 'expected', 'disposable'))
    if not state or state['current']['sha256'] != args['expected']:
        raise ValueError('Inspect the original artifact before retrying.')
    if op == 'machine.artifact.repair' and _installed(store, state) == 'missing':
        return _install(store, component, state['current'], state, repair=True)
    if op == 'machine.artifact.rollback' and state['previous']:
        return _install(store, component, state['previous'], state)
    raise ValueError('Repair only a missing managed artifact, or select a verified rollback. Preserve drift.')


def _plan(store, args):
    _fields(args, ('component', 'version', 'targets', 'disposable'), ('migration', 'destructive'))
    if (args['disposable'] is not True or not isinstance(args['targets'], list) or not 1 <= len(args['targets']) <= 32
            or any(args.get(k, False) is not False for k in ('migration', 'destructive'))):
        raise ValueError('Select only reversible disposable targets. Migration or destructive repair requires separate review.')
    targets = []
    seen = set()
    for item in args['targets']:
        _fields(item, ('device_id', 'os', 'arch', 'sha256', 'size', 'expected'))
        member = _member(store, item['device_id'], active=True)
        if (item['device_id'] in seen or item['os'] not in ('Darwin', 'Linux')
                or item['arch'] not in ('arm64', 'aarch64', 'x86_64', 'AMD64')):
            raise ValueError('Select each exact device and platform once.')
        seen.add(item['device_id'])
        release = _release(dict(item, version=args['version']))
        if revision_id(item['expected']) == release['sha256']:
            raise ValueError('Select a changed package.')
        targets.append(dict(item, fingerprint=member.get('fingerprint'), release=release))
    return dict(component=_component(args['component']), targets=targets, disposable=True,
                initiator=store.device_id, interruption='none; inert files only', rollback='verified previous package')


def _readiness(store, plan):
    component = plan['component']
    result = []
    for target in plan['targets']:
        device = target['device_id']
        member = _member(store, device)
        view = _health(store, device)
        sample = view['sample']
        current = sample.get('artifacts', {}).get(component)
        blockers = []
        if member['revoked'] or member.get('fingerprint') != target['fingerprint']:
            blockers.append('identity_changed')
        if view['link'] not in ('local', 'verified') or not _fresh(sample.get('observed')):
            blockers.append('await_verified_device')
        if any(sample.get(k) != target[k] for k in ('os', 'arch')) or sample.get('schema') != 1:
            blockers.append('platform_or_schema_unverified')
        if (sample.get('active') != 0 or sample.get('sessions_idle') is not True or sample.get('leaders')
                or _work(store, device) and not view['local']):
            blockers.append('work_or_session_unconfirmed')
        if sample.get('pressure') is not False or (sample.get('free_bytes') or 0) < _RESERVE + target['size']:
            blockers.append('capacity_unverified')
        if sample.get('runtime') is not True or sample.get('herdr') is not True:
            blockers.append('integration_unverified')
        if current not in (target['expected'], target['sha256']):
            blockers.append('drift_or_missing')
        if device == store.device_id:
            try:
                _package(store, target['release'])
                state = _get(store, 'artifact:' + component)
                if not state:
                    raise ValueError('Missing managed artifact.')
                _package(store, state['current'])
            except (ValueError, OSError):
                blockers.append('package_or_rollback_unverified')
            if recovery.held(store) or store.cleanup_pending():
                blockers.append('recovery_or_cleanup_hold')
        elif not view['replication']['matched_at']:
            blockers.append('replication_unverified')
        if result and result[-1]['state'] != 'verified':
            blockers.append('previous_target_unverified')
        state = 'deferred' if blockers else 'verified' if current == target['sha256'] else 'ready'
        result.append(dict(device_id=device, state=state, blockers=blockers, observed=current, local=view['local']))
    return result


def _rollout(store, op, args):
    if op in ('machine.rollout.preview', 'machine.rollout.stage'):
        _fields(args, ('plan',) if op.endswith('preview') else ('plan', 'preview'))
        plan = _plan(store, args['plan'])
        key = digest(plan)
        if op.endswith('preview'):
            return dict(plan=plan, preview=key, checks=_readiness(store, plan))
        if key != args['preview']:
            raise ValueError('Release, device or scope changed. Review again.')
        with store.transaction():
            saved = _get(store, 'rollout:' + key)
            if not saved:
                _save(store, 'rollout:' + key, dict(plan=plan, phase='staged'))
    else:
        _fields(args, ('plan_id',))
        key = revision_id(args['plan_id'])
    slot = 'rollout:' + key
    with store.transaction(write=op.endswith('cancel')):
        saved = _get(store, slot)
        if not saved:
            raise ValueError('Unknown local plan. Inspect the reviewed plan on its initiating device.')
        if op.endswith('cancel'):
            if saved['phase'] != 'staged':
                raise ValueError('Already attempted; inspect the original result before cancellation.')
            saved = _save(store, slot, dict(saved, phase='cancelled'))
    plan = saved['plan']
    checks = _readiness(store, plan)
    local = next((i for i, check in enumerate(checks) if check['local']), None)
    automatic = (op.endswith('stage') and local is not None and checks[local]['state'] == 'ready'
                 and _get(store, f"policy:{store.device_id}:{plan['component']}") is True)
    if (op.endswith('apply') or automatic) and saved['phase'] == 'staged':
        if local is None or checks[local]['state'] != 'ready':
            raise ValueError('Local target not ready; inspect the staged checks. No remote installation.')
        target = plan['targets'][local]
        component = plan['component']
        with store.transaction():
            state = _get(store, 'artifact:' + component)
            if (not state or state['current']['sha256'] != target['expected'] or _get(store, slot) != saved
                    or any(_member(store, t['device_id'])['revoked'] for t in plan['targets'])):
                raise ValueError('Plan or device changed. Inspect the original result.')
            saved = _save(store, slot, dict(saved, phase='inspect_before_retry'))
        _install(store, component, target['release'], state)
        checks = _readiness(store, plan)
        phase = 'installed' if checks[local]['state'] == 'verified' else 'verification_failed'
        if phase != 'installed':
            after = _get(store, 'artifact:' + component)
            if after['current'] == target['release'] and _installed(store, after) == 'verified':
                _install(store, component, state['current'], after)
                phase = 'rolled_back'
                checks = _readiness(store, plan)
        saved = _save(store, slot, dict(saved, phase=phase))
    return dict(plan_id=key, phase=saved['phase'], checks=checks,
                complete=saved['phase'] == 'installed' and all(c['state']=='verified' for c in checks))


def handle(store, op, args):
    """The runtime authorizes all operations outside READ via its independent owner channel."""
    if not isinstance(args, dict):
        raise ValueError('Expected machine operation arguments.')
    if op not in READ and recovery.held(store):
        raise ValueError('Review recovery authority before machine changes.')
    device = args.get('device_id', store.device_id)
    if op == 'machine.status':
        _fields(args, optional=('project_id',))
        return workforce._status(store)
    if op == 'machine.list':
        _fields(args)
        from .version_fleet import machine_names
        names = machine_names(store)
        return {'items': [dict(member, local=d == store.device_id, alias=_get(store, 'alias:' + d),
                               machine_name=names.get(d) or _get(store, 'alias:' + d) or 'Device ' + d[:8])
                          for d, member in _members(store).items()]}
    if op == 'machine.rename':
        _fields(args, ('device_id', 'alias'))
        _member(store, device, active=True)
        if not isinstance(args['alias'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,32}', args['alias']):
            raise ValueError('Use a short non-sensitive device label.')
        return dict(device_id=device, alias=_save(store, 'alias:' + device, args['alias']))
    if op in ('machine.health', 'machine.diagnose', 'machine.remove.preview'):
        _fields(args, (), ('device_id',))
        view = _health(store, device)
        if op == 'machine.remove.preview':
            if view['local']:
                raise ValueError('Review this device from another enrolled peer.')
            return dict(device_id=device, known_work=_work(store, device), protection=view['protection'],
                        replication=view['replication'], offline_copies='unverified', remote_only_changes='unknown',
                        review=['credentials', 'source_coverage', 'independent_backup'], action='peer.revoke', remote_wipe=False)
        if op == 'machine.diagnose':
            view.update(checks=['peer.reconcile', 'inventory.health', 'recovery.protection.check'],
                        possible_causes=['network_or_route_failure'] if view['link']=='unreachable' else [],
                        remedy='Review the affected source on its authorized device; no implicit sign-in or collection.')
        return view
    if op == 'machine.publish':
        _fields(args, ('request_id', 'expected'))
        if recovery.held(store, capability='network') or not store.permitted(
                'nexus', 'machine_sample', store.device_id, destination='export'):
            raise ValueError('Machine sample disclosure excluded.')
        return store.put('nexus', 'machine_sample', store.device_id, _summary(_local(store, _observe(store))),
                         expected=args['expected'], request_id=args['request_id'])
    if op in ('machine.policy', 'machine.policy.set'):
        with store.transaction(write=op.endswith('.set')):
            return _policy(store, args, op.endswith('.set'))
    if op == 'machine.restart':
        _fields(args)
        return _restart(store)
    if op == 'machine.terminal.observe':
        return _terminal(store, args)
    if op in ('machine.artifact.prepare', 'machine.artifact.create', 'machine.artifact.rollback', 'machine.artifact.repair'):
        return _artifact(store, op, args)
    if op in ('machine.rollout.preview', 'machine.rollout.stage', 'machine.rollout.apply', 'machine.rollout.cancel', 'machine.rollout.status'):
        return _rollout(store, op, args)
    raise ValueError('Unsupported machine operation. Admission and revocation use the reviewed peer controls.')

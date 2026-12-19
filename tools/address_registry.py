"""Client-side Nexus address registries (ordinary entity records, not a cloud schema).

`project-slug-map.projects` maps canonical project UUID strings to unique slugs.
`machine-directory.machines` maps opaque machine IDs to {nickname, hints?};
optional hints are a string-to-string display dictionary, never identity or routes.
Each type has one deterministic record ID per Nexus. Local authors and reconcile
validate current values, not historical snapshots. A divergent reconciliation
must preserve both parent maps; an ordinary descendant edit is not a fork.
Erasure/redaction remains terminal and takes precedence over registry validation.
"""
from __future__ import annotations

from pathlib import Path
from uuid import UUID, uuid5

from tools.address_names import machine_id, machine_nickname, project_slug, validate_slug
from tools.reconcile_records import record_uuid

SLUG_MAP = 'project-slug-map'
MACHINES = 'machine-directory'


def registry_type(kind, data):
    if kind == 'entity' and isinstance(data, dict) and data.get('type') in (SLUG_MAP, MACHINES):
        return data['type']
    return None


def registry_id(home_project_id, entity_type):
    return str(uuid5(UUID(record_uuid(home_project_id)), 'maven-address:' + entity_type))


def validate_directory(machines):
    """Validate the `machines` mapping; hints carry optional display strings only."""
    if not isinstance(machines, dict):
        raise ValueError('machine-directory.machines must be an object')
    nicknames = set()
    for key, entry in machines.items():
        machine_id(key)
        if not isinstance(entry, dict) or entry.keys() - {'nickname', 'hints'}:
            raise ValueError('machine entry requires nickname and optional display hints')
        nick = machine_nickname(entry.get('nickname'))
        if nick in nicknames:
            raise ValueError('machine nicknames must be canonical and unique')
        nicknames.add(nick)
        hints = entry.get('hints', {})
        if not isinstance(hints, dict) or any(not isinstance(k, str) or not k.strip() or
                                               not isinstance(v, str) or not v.strip() for k, v in hints.items()):
            raise ValueError('machine hints must map nonempty display keys to nonempty strings')


def _mapping(data):
    if data['type'] == MACHINES:
        machines = data.get('machines')
        validate_directory(machines)
        return machines
    projects = data.get('projects')
    if not isinstance(projects, dict):
        raise ValueError('project-slug-map.projects must be an object')
    occupied = set()
    for key, slug in projects.items():
        record_uuid(key)
        validate_slug(slug)
        if slug in occupied:
            raise ValueError('duplicate project slug; explicitly rename a conflicting claim before merging')
        occupied.add(slug)
    return projects


def validate_registry_record(record, project_id):
    data = record.get('data')
    typ = registry_type(record.get('kind'), data)
    if typ:
        if record['id'] != registry_id(project_id, typ):
            raise ValueError('address registry requires its reserved Nexus record ID')
        _mapping(data)
    return typ


def validate_registry_change(record, previous, typ, *, preserve=False):
    if record.get('erased'):
        return
    old_type = registry_type(previous.get('kind'), previous.get('data'))
    if old_type != typ:
        raise ValueError('cannot replace an address registry with an unrelated record or vice versa')
    if not typ:
        return
    field = 'projects' if typ == SLUG_MAP else 'machines'
    merged, old = record['data'][field], _mapping(previous['data'])
    if typ == SLUG_MAP and not old.keys() <= merged.keys():
        raise ValueError('project slug update would discard previously issued claims')
    if preserve and any(key not in merged or merged[key] != value for key, value in old.items()):
        raise ValueError('conflicting address registry branches: preserve current assignments; resolve conflicts explicitly before reconciling')


def _registry(store, typ, field, name):
    key = registry_id(store.project_id, typ)
    view = store.inventory(entity_type=typ)
    if any(item['id'] != key for item in view['items']):
        raise ValueError('competing address registries; resolve them before modifying Nexus')
    records = store.read([key], view['token'], include_history=False) if view['items'] else []
    data = records[0]['record']['data'] if records else {'type': typ, 'name': name, field: {}}
    return key, view['token'], data, _mapping(data)


def enroll_machine(home, stable_id, nickname):
    """Add one owner-confirmed mapping, without changing routes, discovering machines or reconciling."""
    from tools.reconcile import local_write
    from tools.turn_memory import LocalApplication

    machine_id(stable_id)
    machine_nickname(nickname)
    app = LocalApplication(home=home)
    try:
        with app.local(home, use_nexus=True) as store:
            key, token, data, machines = _registry(store, MACHINES, 'machines', 'Machine directory')
            existing = machines.get(stable_id)
            if existing is not None:
                if existing['nickname'] != nickname:
                    raise ValueError('machine already has a different nickname; explicitly review the Nexus directory edit')
                return {'id': key, 'machine_id': stable_id, 'nickname': nickname, 'changed': False}
            machines[stable_id] = {'nickname': nickname}
            validate_directory(machines)
            result = local_write(store, token, 'entity', data, 'Enroll confirmed machine nickname', record_id=key)
            return {'id': key, 'machine_id': stable_id, 'nickname': nickname, 'changed': result['changed']}
    finally:
        app.close()


def stored_slug(home: Path, project_id: str, label: str, *, rename: str | None = None) -> str:
    """Lookup or claim a slug in the explicitly bound local Nexus; rename is a literal slug."""
    from tools.reconcile import local_write
    from tools.reconcile_local import StaleView
    from tools.turn_memory import LocalApplication

    record_uuid(project_id)
    if not isinstance(home, Path) or not home.is_absolute():
        raise ValueError('supply an explicit absolute MAVEN installation root Path')
    if rename is not None:
        validate_slug(rename)
    app = LocalApplication(home=home)
    try:
        with app.local(home, use_nexus=True) as store:
            key, token, data, projects = _registry(store, SLUG_MAP, 'projects', 'Project slugs')
            current = projects.get(project_id)
            if current is not None and (rename is None or rename == current):
                return current
            if rename is not None:
                if current is None:
                    raise ValueError('project has no stored slug to rename; claim it first')
                if rename in projects.values():
                    raise ValueError('requested slug already belongs to another project')
                slug = rename
            else:
                slug = project_slug(label, project_id, projects.values())
            projects[project_id] = slug  # Private decoded snapshot; persisted only under the matching CAS.
            reason = 'Explicit project slug rename' if rename else 'Claim project slug'
            local_write(store, token, 'entity', data, reason, record_id=key)
            return slug
    except StaleView as exc:
        raise StaleView('Nexus address registry changed; retry the slug command against the current Nexus') from exc
    finally:
        app.close()

"""Machine nicknames and project addresses local to this observer's profile."""
from contextlib import closing

from . import address_local
from .address_names import machine_id, machine_nickname, project_slug, validate_slug
from .maven.portfolio import uid


def registry(home):
    with closing(address_local.connect(home, read_only=True)) as db:
        db.execute('BEGIN')
        machines = {key: {'nickname': nick} for key, nick in db.execute('SELECT id,nickname FROM machines')}
        return machines, dict(db.execute('SELECT project,slug FROM slugs'))


def enroll_machine(home, stable_id, nickname):
    machine_id(stable_id)
    machine_nickname(nickname)
    with address_local._transaction(home) as db:
        old = db.execute('SELECT id,nickname FROM machines WHERE id=? OR nickname=?', (stable_id, nickname)).fetchone()
        if old and tuple(old) != (stable_id, nickname):
            raise ValueError('Machine or nickname is already assigned. Review the local address directory.')
        if not old:
            db.execute('INSERT INTO machines(id,nickname) VALUES (?,?)', (stable_id, nickname))
    return {'machine_id': stable_id, 'nickname': nickname, 'changed': not old}


def stored_slug(home, project_id, label, *, rename=None):
    uid(project_id)
    with address_local._transaction(home) as db:
        projects = dict(db.execute('SELECT project,slug FROM slugs'))
        current = projects.get(project_id)
        if current and (rename is None or rename == current):
            return current
        if rename is not None:
            validate_slug(rename)
            if not current:
                raise ValueError('Claim a project slug before renaming it.')
            if rename in projects.values():
                raise ValueError('Requested slug already belongs to another project.')
            db.execute('UPDATE slugs SET slug=? WHERE project=?', (rename, project_id))
            return rename
        slug = project_slug(label, project_id, projects.values())
        db.execute('INSERT INTO slugs(project,slug) VALUES (?,?)', (project_id, slug))
        return slug

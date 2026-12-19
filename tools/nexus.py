"""The reserved Nexus workspace binding for one MAVEN installation."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import os
import uuid

from tools.setup_common import SetupPending, private_directory, save_json
from tools.uninstall.common import read_private

NEXUS_FILE = 'nexus.json'
LEGACY_NEXUS_FILE = 'home.json'
NEXUS_LABEL = 'Nexus'
# The deployed cloud context contract still recognizes this tag.
NEXUS_TAG = 'maven-home'


class NexusError(ValueError):
    """An invalid Nexus selection; no alternate project can stand in for it."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _checkout(home: Path) -> Path | None:
    from tools.uninstall.local import MANIFEST
    manifest = home / MANIFEST
    if not manifest.exists():
        return None
    try:
        source = read_private(manifest).get('source')
    except (SetupPending, OSError, ValueError) as error:
        raise NexusError('Installation ownership metadata is unreadable; inspect it before choosing a Nexus workspace') from error
    return Path(source).resolve() if source else None


def _inside(path: Path, parent: Path | None) -> bool:
    return parent is not None and (path == parent or parent in path.parents)


def validate_root(home: Path, root: Path) -> Path:
    """Nexus is a workspace outside the installation prefix and checkout."""
    home = Path(home).absolute()
    root = Path(root).expanduser()
    if not root.is_absolute():
        raise NexusError('Nexus workspace must be an absolute path')
    root = root.resolve()
    if not root.is_dir():
        raise NexusError('Nexus workspace does not exist')
    if root in (Path('/'), Path.home().resolve()):
        raise NexusError('Nexus workspace cannot be / or the OS home directory itself')
    if _inside(root, home.resolve()) or _inside(root, _checkout(home)):
        raise NexusError('Nexus workspace cannot be inside the MAVEN installation or its source checkout')
    return root


def nexus_path(home: Path) -> Path | None:
    """Locate the one pointer, refusing ambiguous state without following links."""
    home = Path(home).absolute()
    found = []
    for name in (NEXUS_FILE, LEGACY_NEXUS_FILE):
        path = home / name
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        found.append(path)
    if len(found) > 1:
        raise NexusError('Two Nexus binding files exist; preserve both and resolve the conflict before proceeding.')
    if found and found[0].is_symlink():
        raise NexusError('Nexus binding must not be a symlink')
    return found[0] if found else None


def raw_nexus(home: Path) -> dict | None:
    path = nexus_path(home)
    return read_private(path) if path is not None else None


def load_nexus(home: Path) -> dict | None:
    """Validate an existing local binding; never migrate or repair during reads."""
    from tools.project import ProjectError
    try:
        value = raw_nexus(home)
        if value is not None:
            _validate_selection(Path(home), value)
    except (NexusError, ProjectError, SetupPending) as error:
        return {'invalid': str(error)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {'invalid': 'Nexus binding is unreadable or malformed'}
    return value


def migrate_nexus(home: Path, *, expected: dict) -> dict:
    """Rename a reviewed pointer in place without editing its bytes or workspace."""
    path = nexus_path(home)
    current = load_nexus(home)
    if not current or 'invalid' in current or current != expected:
        raise NexusError('The reviewed Nexus binding changed. Preserve it and review the current binding.')
    destination = Path(home).absolute() / NEXUS_FILE
    if path != destination:
        # The administration setup lock serializes participating commits.
        path.rename(destination)
        _sync(destination.parent)
    return current


def _sync(directory):
    fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _validate_selection(home: Path, value: dict) -> None:
    from tools.project import load_project
    if value.get('schema') != 1 or not isinstance(value.get('label'), str) or not value['label'].strip():
        raise NexusError('Nexus binding has an unsupported schema')
    root = validate_root(home, Path(value['root']))
    if str(root) != value['root']:
        raise NexusError('Nexus workspace must be its resolved absolute path')
    project = load_project(root)
    if project['project_id'] != value.get('project_id'):
        raise NexusError('Nexus workspace belongs to a different MAVEN project')
    if project['schema'] != 2 or project['instance_id'] != value.get('instance_id'):
        raise NexusError('Nexus belongs to a different MAVEN instance')
    if project['recovery_epoch'] != value.get('recovery_epoch'):
        raise NexusError('Nexus belongs to a different MAVEN recovery epoch')
    consent = value.get('consent')
    if (not isinstance(consent, dict) or not str(consent.get('origin', '')).strip()
            or not isinstance(consent.get('excerpt'), str) or not consent['excerpt'].strip()):
        raise NexusError('Nexus binding lacks the recorded owner consent')


def save_nexus(home: Path, *, root: Path, project_id: str, instance_id: str,
               consent: dict, enabled_at: str | None = None, recovery_epoch: str | None = None) -> dict:
    from tools.project import load_project
    home = Path(home).absolute()
    root = validate_root(home, root)
    record = {'schema': 1, 'root': str(root), 'project_id': str(uuid.UUID(project_id)),
              'recovery_epoch': recovery_epoch if recovery_epoch is not None else load_project(root).get('recovery_epoch'),
              'instance_id': instance_id, 'label': NEXUS_LABEL, 'enabled_at': enabled_at or _now(),
              'consent': {'origin': consent['origin'], 'excerpt': consent['excerpt']}}
    _validate_selection(home, record)
    current = raw_nexus(home)
    if current is not None:
        _validate_selection(home, current)
        if any(current[k] != record[k] for k in ('project_id', 'root', 'instance_id', 'recovery_epoch')):
            raise NexusError('Nexus already has a different binding on this installation')
        return current
    private_directory(home)
    save_json(home / NEXUS_FILE, record)
    return record


def remove_nexus(home: Path) -> bool:
    path = nexus_path(home)
    if path is None:
        return False
    path.unlink()
    _sync(path.parent)
    return True



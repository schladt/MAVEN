"""Best-effort local observations. Never part of a grant, continuity record or peer stream."""
from contextlib import closing
from hashlib import sha256
from importlib import metadata
import json
import os
from pathlib import Path
import re
import sqlite3

from . import clocks
import stat
import sys

from tools import fleet_agy_leader, fleet_agy_runtime


_FILE = 'version-observations.sqlite3'
_LIMIT = 256
_ERRORS = (OSError, ValueError, TypeError, KeyError, IndexError, RuntimeError, ImportError, sqlite3.Error)


def software():
    """Take the process's own snapshot; a connected daemon can be on a different build."""
    from .runtime import _running_build
    try:
        build = _running_build()
        build_id = build['build_id'] if build['mode'] != 'source' else None
    except _ERRORS:
        build_id = None
    try:
        version = metadata.version('maven-cloud-memory')
    except (metadata.PackageNotFoundError, OSError, ValueError):
        version = None
    return dict(build_id=build_id, version=version)


def _database(root, write=False):
    path = root / _FILE
    if write and not path.exists():
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            pass
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
        raise ValueError('Not a private observation cache')
    return (clocks.connect if write else sqlite3.connect)(path.as_uri() + ('?mode=rw' if write else '?mode=ro'), uri=True,
                           timeout=0.05 if write else 0)


def lookup(root: Path, pid: int) -> dict | None:
    """A recycled PID, reboot, missing or busy cache supplies no proof."""
    try:
        with closing(_database(root)) as db:
            row = db.execute('SELECT birth, evidence FROM live WHERE pid=?', (pid,)).fetchone()
        if row and row[0] == fleet_agy_leader.process_birth(pid):
            return json.loads(row[1])
    except _ERRORS:
        pass
    return None


def _record(root, pid, harness, project, software, *, instance=None, session='', skills=(), reset=False):
    birth = fleet_agy_leader.process_birth(pid)
    if not birth:
        return
    terminal = os.environ.get('HC_TERMINAL_ID', '')
    if harness == 'mcp' or not re.fullmatch(r't[0-9a-z]{1,16}', terminal):
        terminal = None  # In particular a shared OMP worker does not identify its clients.
    with closing(_database(root, write=True)) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS live(pid INTEGER UNIQUE, birth TEXT, session TEXT, evidence TEXT)')
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT evidence FROM live WHERE pid=? AND birth=? AND session=?',
                         (pid, birth, session)).fetchone()
        old = json.loads(row[0]) if row else None
        by_name = {}
        if not reset and old and old['harness'] == harness:
            if project is None:
                project = old['project_id']
            if project == old['project_id']:
                by_name = {s['name']: s for s in old['skills']}
        by_name.update((s['name'], s) for s in skills)
        entry = dict(harness=harness, project_id=project, build_id=software['build_id'], version=software['version'],
                     instance=instance, terminal=terminal, skills=list(by_name.values())[-64:])
        if entry != old:
            db.execute('INSERT INTO live(pid,birth,session,evidence) VALUES(?,?,?,?) ON CONFLICT(pid) DO UPDATE SET birth=excluded.birth,session=excluded.session,evidence=excluded.evidence', (pid, birth, session, json.dumps(entry)))
            db.execute('DELETE FROM live WHERE rowid IN (SELECT rowid FROM live ORDER BY rowid DESC LIMIT -1 OFFSET ?)',
                       (_LIMIT,))


def observe_mcp(root, project, instance, build):
    try:
        _record(root, os.getpid(), 'mcp', project, build, instance=instance, reset=True)
    except _ERRORS:
        pass  # Telemetry must never change a stdio launch or its access checks.


def _entries(app):
    # Match native discovery entries by their physical file, including external symlinks.
    from .version_inventory import discovered, profile_dirs, workspace_dirs
    roots = workspace_dirs(Path.cwd(), app) + profile_dirs(Path.home(), app)
    if app == 'omp' and os.environ.get('PI_CODING_AGENT_DIR'):
        roots.insert(0, Path(os.environ['PI_CODING_AGENT_DIR']) / 'skills')
    roots.append(Path.home() / '.maven/skills')
    entries = {}
    for root in roots:
        for name in discovered([root]):
            try:
                entries[(root / name / 'SKILL.md').resolve(strict=True)] = name
            except (OSError, RuntimeError):
                continue
    return entries


def _skill(path, names, *, registered=False, delivered=()):
    """Only sample an actual native registration or a successful, complete SKILL.md read."""
    from .version_inventory import skill_version
    try:
        target = path.resolve(strict=True)
        name = names.get(target)
        if not name:
            return None
        info = target.stat()
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 256 * 1024:
            return None
        with target.open('rb') as source:
            raw = source.read(info.st_size + 1)
        if len(raw) != info.st_size:
            return None
        digest = sha256(raw).hexdigest()
        if not registered and digest not in delivered:
            return None  # Failed, partial, transformed or racing reads aren't a version observation.
        return dict(name=name, version=skill_version(target, digest), digest=digest,
                    status='registered' if registered else 'observed')
    except _ERRORS:
        return None


def _agy_read(frame):
    call = frame.get('toolCall')
    if not isinstance(call, dict) or call.get('name') not in ('read_file', 'view_file') or frame.get('error'):
        return None
    args = call.get('args')
    if not isinstance(args, dict) or any(k in args for k in ('StartLine', 'EndLine', 'ByteOffset')):
        return None
    raw = args.get('Path') or args.get('AbsolutePath')
    result = frame.get('result')
    if not isinstance(raw, str) or not raw.endswith('/SKILL.md') or not isinstance(result, str) or len(result) > 300000:
        return None
    # AGY may include a file header and one-based line numbers. Require a full byte match.
    text = re.sub(r'(?m)^\d+: ', '', result) if '\n1: ---' in result or result.startswith('1: ---') else result
    start = text.find('---\n')
    if start < 0:
        return None
    body = text[start:].encode()
    return _skill(Path(raw), _entries('agy'), delivered=(sha256(body).hexdigest(), sha256(body + b'\n').hexdigest()))


def observe_agy(root, frame, project=None, *, reset=False):
    """AGY starts a fresh exec hook, not a persistent plugin, for each native event."""
    try:
        conversation = frame.get('conversationId')
        if not isinstance(conversation, str) or not conversation or frame.get('rootConversationId') != conversation:
            return
        skills = []
        if frame.get('hookEventName') == 'PostToolUse':
            read = _agy_read(frame)
            if not read:
                return
            skills.append(read)
        pid = os.getppid()
        if Path(fleet_agy_runtime.executable(pid)).name != 'agy':
            return
        _record(root, pid, 'agy', project, software(), session=sha256(conversation.encode()).hexdigest(),
                skills=skills, reset=reset)
    except _ERRORS:
        pass


def _omp(root, event):
    pid = os.getppid()
    if Path(fleet_agy_runtime.executable(pid)).name != 'omp':
        return
    skills = []
    names = _entries('omp') if event['skills'] else {}
    for row in event['skills'][:64]:
        skill = _skill(Path(row['filePath']), names, registered=event['reset'], delivered=row.get('delivered', ()))
        if skill and skill['name'] == row['name']:
            skills.append(skill)
    _record(root, pid, 'omp', event['project_id'], event['software'], session=event['session'],
            reset=event['reset'], skills=skills)


if __name__ == '__main__':
    # Only the profile root is in argv. Skill paths and native proof hashes are local stdin only.
    try:
        _omp(Path(sys.argv[1]), json.loads(sys.stdin.buffer.read(128 * 1024)))
    except _ERRORS:
        pass

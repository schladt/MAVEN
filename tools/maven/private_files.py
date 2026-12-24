"""Owner-private JSON for local device settings."""
import os
from pathlib import Path
import stat
import tempfile

from tools.memory.validation import MemoryError, decode_json
from .peer_revision import canonical


def checked_path(path, *, exists=True):
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    # Inspect the lexical path before normalization: '..' must not conceal a link.
    for part in reversed((candidate, *candidate.parents)):
        if part.is_symlink():
            raise ValueError('symlink in private path: ' + str(part))
    candidate = Path(os.path.abspath(candidate))
    if candidate == Path(candidate.anchor):
        raise ValueError('filesystem root is not a private path')
    if exists and not candidate.exists():
        raise ValueError('required path is unavailable: ' + str(candidate))
    return candidate


def private_directory(path):
    path = checked_path(path, exists=False)
    if not path.exists():
        parent = path.parent
        if not parent.exists():
            private_directory(parent)
        path.mkdir(mode=0o700, exist_ok=True)
        descriptor = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077):
        raise ValueError('owner-private directory required: ' + str(path))
    return path


def _private_file(info, path):
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
        raise ValueError('owner-private, single-link regular file required: ' + str(path))


def read_private(path):
    path = checked_path(path)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, 'rb') as stream:
        _private_file(os.fstat(stream.fileno()), path)
        raw = stream.read(32 * 1024 * 1024 + 1)
    if len(raw) > 32 * 1024 * 1024:
        raise ValueError('private JSON exceeds size limit')
    try:
        return decode_json(raw)
    except MemoryError:
        raise ValueError('private JSON is malformed: ' + str(path)) from None


def save_private(path, value):
    payload = canonical(value).encode() + b'\n'
    if len(payload) > 32 * 1024 * 1024:
        raise ValueError('private JSON exceeds size limit; no truncated receipt was written')
    path = checked_path(path, exists=False)
    parent = private_directory(path.parent)
    if path.exists():
        _private_file(path.lstat(), path)
    descriptor, temporary = tempfile.mkstemp(prefix='.' + path.name + '.', dir=parent)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        # Recheck immediately before replacement; never follow a changed target.
        checked_path(path, exists=False)
        if path.exists():
            _private_file(path.lstat(), path)
        os.replace(temporary, path)
        directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)

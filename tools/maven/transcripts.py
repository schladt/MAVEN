"""Bounded reading of native OMP and AGY transcripts. Nothing here writes, and no whole file is held in memory."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
import re
import stat
from typing import Any, NamedTuple

from .hooks import adapters

READ_BYTES = 1 << 20         # One slice.
MAX_RECORD = 16 << 20        # One buffered record. Larger ones become a gap with their position.
CHUNK = 1 << 16
FINGERPRINT = 4096
_TITLE_SLOT = 256            # OMP rewrites the session title in place at the start of the file.

# Text a routing layer puts in front of a message it types or relays into a session.
ROUTED = re.compile(r'\s*(?:\[Wait interrupted by message\]\s*)?(?:<hc\b|\[collective\]|\[agent via (?:herdr|collective)\b|'
                    r'<irc\b|\[MAVEN[- ](?:Team|Fleet|Discuss|Reconcile)\b)', re.I)
_UUID = re.compile(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}')
# Journal entries that carry no conversation. They still link their neighbours.
_OMP_LINKS = frozenset({'model_usage', 'thinking_level_change', 'model_change', 'service_tier_change', 'branch_summary',
                        'reset_boundary', 'custom', 'custom_message', 'label', 'title_change', 'ttsr_injection',
                        'credential_pin', 'session_init', 'mode_change'})
_OMP_QUIET_ROLES = frozenset({'developer', 'custom', 'hookMessage', 'bashExecution', 'pythonExecution', 'fileMention'})
_WRITES = re.compile(r'edit|write|replace|create', re.I)
_PATH_KEYS = ('path', 'file_path', 'TargetFile', 'AbsolutePath', 'Path')


class Slice(NamedTuple):
    records: list[tuple[int, int, bytes]]  # start, end, one complete line
    next: int
    scan_at: int | None = None             # Still looking for the end of an oversized record at `next`.
    oversized: tuple[int, int] | None = None


@contextmanager
def opened(path, harness):
    """A read-only descriptor for one validated native transcript, checked again after opening."""
    fd = os.open(adapters.validate_transcript_path(path, harness), os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
            raise ValueError('Transcript file failed ownership or regular-file verification')
        yield fd, info
    finally:
        os.close(fd)


def read_slice(fd, offset, scan_at=None) -> Slice:
    """Complete records from a record boundary. An unterminated last line waits for more bytes."""
    if scan_at is not None:
        return _pass_oversized(fd, offset, scan_at)
    data = bytearray()
    while True:
        block = os.pread(fd, READ_BYTES, offset + len(data))
        data += block
        if b'\n' in block or not block:
            break
        if len(data) > MAX_RECORD:
            return Slice([], offset, scan_at=offset + len(data))
    records, start = [], 0
    while (end := data.find(b'\n', start)) >= 0:
        records.append((offset + start, offset + end + 1, bytes(data[start:end])))
        start = end + 1
    return Slice(records, offset + start)


def _pass_oversized(fd, offset, scan_at):
    # Only the position is kept. A partial header never decides that a record is disposable.
    for at in range(scan_at, scan_at + READ_BYTES, CHUNK):
        block = os.pread(fd, CHUNK, at)
        if (found := block.find(b'\n')) >= 0:
            end = at + found + 1
            return Slice([], end, oversized=(offset, end))
        if len(block) < CHUNK:
            return Slice([], offset, scan_at=at + len(block))
    return Slice([], offset, scan_at=scan_at + READ_BYTES)


def last_boundary(fd, size):
    """The end of the last complete record."""
    end = size
    while end > 0:
        start = max(0, end - CHUNK)
        if (found := os.pread(fd, end - start, start).rfind(b'\n')) >= 0:
            return start + found + 1
        end = start
    return 0


def typed(path):
    """Whether the last thing in an Antigravity transcript is a person's message. None if that cannot be read.

    Its hooks repeat the last typed text on turns nobody typed, such as a finished background command.
    """
    try:
        with opened(path, 'agy') as (fd, info):
            tail = os.pread(fd, READ_BYTES, max(0, info.st_size - READ_BYTES))
        last = json.loads(tail.rstrip(b'\n').rpartition(b'\n')[2])
        return last['type'] == 'USER_INPUT' and last['source'] == 'USER_EXPLICIT'
    except (OSError, ValueError, KeyError, TypeError):
        return None


def fingerprint(fd, offset, harness):
    """Identify the bytes that end at a boundary. OMP's mutable title slot is never part of it."""
    start = max(_TITLE_SLOT if harness == 'omp' else 0, offset - FINGERPRINT)
    return hashlib.sha256(os.pread(fd, max(0, offset - start), start)).hexdigest()


def identity(fd, path, harness):
    """The native session this file belongs to, and the session it was copied from, if any."""
    if harness == 'agy':
        return {'id': os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(path)))), 'parent': None,
                'delegated': False}
    for raw in os.pread(fd, CHUNK, 0).split(b'\n')[:2]:  # OMP writes its title line before the header.
        try:
            header = json.loads(raw)
        except ValueError:
            break
        if isinstance(header, dict) and header.get('type') == 'session' and isinstance(header.get('id'), str):
            # The parent is recorded as a session ID or as its file path.
            parent = _UUID.findall(str(header.get('parentSession') or ''))
            return {'id': header['id'], 'parent': parent[-1] if parent else None,
                    'delegated': header.get('forkTrigger') == 'task'}
    raise ValueError('The transcript does not start with a native session header')


def _text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return '\n'.join(b['text'] for b in content if isinstance(b, dict) and b.get('type') == 'text'
                         and isinstance(b.get('text'), str) and b['text'])
    return ''


def _tool(name, args):
    """A tool's name and, for one that writes, the file it names. Never its arguments or output."""
    name, args = str(name or 'tool')[:64], args if isinstance(args, dict) else {}
    path = next((args[k] for k in _PATH_KEYS if isinstance(args.get(k), str)), None) if _WRITES.search(name) else None
    if path is None and _WRITES.search(name) and isinstance(args.get('input'), str):
        found = re.search(r'^@@:open (.+)$', args['input'], re.M)
        path = found[1] if found else None
    return {'name': name, 'path': path[:400] if path else None}


def _gap(reason, native=None):
    return {'kind': 'gap', 'reason': reason, 'native': native}


def parse(harness, raw, session) -> dict[str, Any] | None:
    """One native record as a turn, compaction, tool result, plain link or gap. None for file furniture."""
    try:
        entry = json.loads(raw)
    except (ValueError, RecursionError):
        return _gap('unreadable') if raw.strip() else None
    if not isinstance(entry, dict):
        return _gap('unreadable')
    return _omp(entry, session) if harness == 'omp' else _agy(entry)


def _omp(entry, session):
    kind = entry.get('type')
    if kind in ('session', 'title'):
        return None
    native = entry.get('id')
    if not isinstance(native, str) or not native:
        return _gap('unsupported')
    event = {'kind': 'link', 'native': native, 'parent': entry.get('parentId'), 'at': entry.get('timestamp')}
    if kind == 'compaction':
        return {**event, 'kind': 'compaction', 'summary': _text(entry.get('summary')), 'kept': entry.get('firstKeptEntryId'),
                'tokens_before': entry.get('tokensBefore'), 'tokens_after': entry.get('tokensAfter')}
    if kind in _OMP_LINKS:
        return event
    message = entry.get('message')
    if kind != 'message' or not isinstance(message, dict):
        return _gap('unsupported', native)
    role = message.get('role')
    if role == 'toolResult':
        return {**event, 'kind': 'result', 'tool': str(message.get('toolName') or 'tool')[:64], 'failed': message.get('isError') is True}
    if role in _OMP_QUIET_ROLES:
        return event
    text = _text(message.get('content'))
    if role == 'assistant':
        blocks = message.get('content') if isinstance(message.get('content'), list) else []
        return {**event, 'kind': 'turn', 'speaker': 'worker' if session['delegated'] else 'assistant', 'text': text,
                'model': message.get('model'), 'partial': False,
                'tools': [_tool(b.get('name'), b.get('arguments')) for b in blocks
                          if isinstance(b, dict) and b.get('type') == 'toolCall']}
    if role != 'user':
        return _gap('unsupported', native)
    # OMP records who submitted a message. A relayed one is typed in as the user, so its routing text decides.
    if session['delegated'] or message.get('attribution') == 'agent':
        speaker = 'delegated'
    elif ROUTED.match(text):
        speaker = 'peer'
    else:
        speaker = 'human' if message.get('attribution') == 'user' else 'unknown'
    return {**event, 'kind': 'turn', 'speaker': speaker, 'text': text, 'model': None, 'partial': False, 'tools': []}


def _agy(entry):
    step, kind = entry.get('step_index'), entry.get('type')
    if type(step) is not int or not isinstance(kind, str):
        return _gap('unsupported')
    native, cut = str(step), entry.get('truncated_fields') or []
    event = {'kind': 'link', 'native': native, 'parent': None, 'at': entry.get('created_at')}
    text = entry.get('content') if isinstance(entry.get('content'), str) else ''
    if kind == 'CHECKPOINT':
        return {**event, 'kind': 'compaction', 'summary': '' if 'content' in cut else text, 'kept': None,
                'tokens_before': None, 'tokens_after': None}
    if kind == 'SYSTEM_MESSAGE':
        return event
    if kind == 'GENERIC':
        return {**event, 'kind': 'result', 'tool': 'tool', 'failed': entry.get('status') == 'ERROR'}
    turn = {**event, 'kind': 'turn', 'text': text, 'partial': 'content' in cut, 'tools': []}
    if kind == 'PLANNER_RESPONSE':
        calls = entry.get('tool_calls') if isinstance(entry.get('tool_calls'), list) else []
        return {**turn, 'speaker': 'assistant', 'model': entry.get('model'),
                'tools': [_tool(c.get('name'), c.get('args')) for c in calls if isinstance(c, dict)]}
    if kind != 'USER_INPUT':
        return _gap('unsupported', native)
    if text.startswith('<USER_REQUEST>'):
        # Host settings and metadata follow the request. They are not the person's words.
        before, end, rest = text.removeprefix('<USER_REQUEST>').rpartition('</USER_REQUEST>')
        if not end and not turn['partial']:
            return _gap('unreadable', native)
        text = before if end else rest
    speaker = 'peer' if ROUTED.match(text) else 'human' if entry.get('source') == 'USER_EXPLICIT' else 'unknown'
    return {**turn, 'speaker': speaker, 'text': text.strip(), 'model': None}

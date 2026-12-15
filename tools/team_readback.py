"""Narrow exceptions to *additional* protected readback, not evidence of authority or execution."""
from pathlib import PurePosixPath
import re
import shlex

from tools.memory.validation import MemoryError as InvalidJSON, decode_json
from tools.team_work import IDS, _AWAITING_LEADER_ACTION, _BUSY_RECOVERY, _LIVE_RECOVERY, _RECEIPT_RECOVERY


# Retain the exact diagnostics issued by the old executable. Do not accept a
# historical command with a new diagnostic or vice versa.
_OLD_WAIT = ('Hello is saved. Ask the leader to check maven-team status for this directory; '
             'rerun hello --wait-ready in this worker. Do not start on a timeout.')
_OLD_RECEIPT = ('In the assigned worker connection call maven_context with the exact project cwd and view="receipt" '
                '(bash: mcp__maven_context <shell-quoted-project-root> --view receipt, with no pipe or wrapper), '
                'then rerun maven-team hello in that terminal.')
_OLD_LIVE = ('Cannot verify the live terminal, collective grant and native session. Have the leader inspect '
             'maven-team status for this case; do not publish from another process or terminal.')
_OLD_BUSY = ('The bounded wait for the installation or project lock expired before publication. '
             'This invocation published nothing. Let the current operation finish, then submit '
             'the same command and unchanged evidence in the original worker; do not replay the work.')


def result_shape(blocks):
    """Classify visible native toolResult blocks without retaining attachment bytes."""
    image = False
    for block in blocks:
        if block.get('type') == 'text' and isinstance(block.get('text'), str):
            continue
        data = block.get('data')
        if (image or block.get('type') != 'image' or block.get('mimeType') not in
                ('image/png', 'image/jpeg', 'image/gif', 'image/webp') or not isinstance(data, str) or not data
                or data.isspace()):
            return None
        image = True
    if image:
        return 'image'
    return 'text' if len(blocks) == 1 else None


def _hello_args(args, directory, program, *, bound_result, wait_only=False):
    # Compare source text to literal invocations. shlex.split loses whether a shell
    # would expand a quoted argument, and cannot prove absence of substitutions.
    if (args.keys() - {'i', 'command', 'timeout', 'pty', 'async', 'name', 'ready', 'notify'} or
            any(args.get(k) is not None for k in ('name', 'ready', 'notify')) or
            any(args.get(k) not in (None, False) for k in ('async', 'pty'))):
        return False
    path = str(directory)
    if not path.isprintable():
        return False
    words = {shlex.quote(path)}
    # Only trust the launcher variable when this CLI diagnostic independently
    # identifies the selected case. Persistent bash variables are mutable.
    if bound_result:
        words.add('"$MAVEN_TEAM_DIRECTORY"')
    if "'" not in path:
        words.add("'" + path + "'")
    if not any(c in path for c in ('$', '`', '"', '\\', '!')):
        words.add('"' + path + '"')
    for word in words:
        command = program + ' hello --directory ' + word
        if args.get('command') in (command + ' --wait-ready', program + ' hello --wait-ready --directory ' + word):
            return True
        if not wait_only and args.get('command') == command:
            return True
    return False


_TOOK = re.compile(r'\[took [0-9]+(?:\.[0-9]+)?s\]')
_EXIT_TWO = ('[exit code 2]', 'Command exited with code 2')


def _routine_hello(text, args, directory, saved_hello, *, agy):
    if agy:
        if (args.keys() - {'CommandLine', 'WaitMsBeforeAsync', 'IsDaemon', 'BypassSandbox',
                            'NotificationTimeoutSeconds', 'toolSummary'} or args.get('IsDaemon') or args.get('BypassSandbox')):
            return False
        args = {'command': args.get('CommandLine')}
    command = args.get('command')
    if len(text) > 8192 or not isinstance(command, str):
        return False
    program = command.partition(' ')[0]
    if program not in ('maven-fleet', 'maven-team'):
        return False
    legacy = program == 'maven-team'
    if agy:
        prefix = 'Command exited with code 2.\n\nCommand output:\n'
        if legacy or not text.startswith(prefix):
            return False
        text = text[len(prefix):]
    else:
        # Outside the object accept only the shell's exit-2 line and optional elapsed time.
        end = text.rfind('}') + 1
        suffix = text[end:]
        if not suffix.startswith(('\n', '\r\n')):
            return False
        footer = [line for line in suffix.splitlines() if line]
        if len(footer) == 2 and _TOOK.fullmatch(footer[0]):
            footer.pop(0)
        elif len(footer) == 2 and _TOOK.fullmatch(footer[1]):
            footer.pop()
        if len(footer) != 1 or footer[0] not in _EXIT_TWO:
            return False
        text = text[:end]
    try:
        error = decode_json(text)
    except InvalidJSON:
        return False
    if not isinstance(error, dict):
        return False
    if error.get('status') == 'awaiting_leader':
        # Exit 2 here is AFTER publication. Match the independently validated
        # hello rather than treating the wait timeout as no effect or release.
        return (saved_hello is not None and error.keys() == {'status', *IDS, 'resolved_clis', 'next_action'}
                and all(k in saved_hello and error[k] == saved_hello[k] for k in (*IDS, 'resolved_clis'))
                and error['next_action'] == (_OLD_WAIT if legacy else _AWAITING_LEADER_ACTION)
                and _hello_args(args, directory, program, bound_result=True, wait_only=True))
    if error.get('status') != 'blocked':
        return False
    code = error.get('error')
    if set(error) == {'status', 'error', 'next_action'}:
        known = (code == 'worker_case_busy' and error['next_action'] == (_OLD_BUSY if legacy else _BUSY_RECOVERY) or
                 code == 'worker_evidence_unavailable' and error['next_action'] in (
                     _OLD_RECEIPT if legacy else _RECEIPT_RECOVERY, _OLD_LIVE if legacy else _LIVE_RECOVERY,
                     'Check launch status. Only a verified ready worker can publish evidence.'))
        return known and _hello_args(args, directory, program, bound_result=False)
    # These typed observations are issued *before* any hello or journal
    # publication. Identity conflicts and grant mismatches are not routine noise.
    return (code in ('collective_presence_missing', 'collective_claim_inactive') and
            error.keys() == {'status', 'error', 'project_id', 'assignment_id', 'session_id', 'reason', 'next_action',
                             'expected_name', 'observed_name', 'terminal', 'profile'} and
            error['assignment_id'] == directory.parent.name and error['session_id'] == directory.name and
            error['observed_name'] is None and all(isinstance(error[k], str) and error[k].strip()
                    for k in ('project_id', 'reason', 'next_action', 'expected_name', 'terminal', 'profile')) and
            _hello_args(args, directory, program, bound_result=True))


def routine_nonmaterial(item, row, directory, *, saved_hello=None):
    """Whether an otherwise nonmaterial leader-reviewed row has its own sufficient observation.

    The CLI refused before publication, saved a corroborated hello and timed out waiting
    for release, or read returned one local image. This does not attest release, zero bookkeeping,
    the meaning of an image, or any action, output, or authority inferred from either.
    """
    if item.get('role') != 'tool' or row != {'disposition': 'nonmaterial', 'events': [], 'decisions': []}:
        return False
    result, args = item.get('result'), item.get('arguments')
    if not isinstance(result, dict) or not isinstance(args, dict):
        return False
    if item.get('name') == 'read':
        path = args.get('path')
        return (result.get('is_error') is False and result.get('readback_shape') == 'image' and
                item.get('attachment') is True and args.keys() <= {'i', 'path', 'rev'} and args.get('rev') is None and
                isinstance(path, str) and path.isprintable() and not path.startswith('//') and
                not any(c in path for c in (':', '?', '#')) and
                PurePosixPath(path).suffix.lower() in ('.png', '.jpg', '.jpeg', '.gif', '.webp'))
    if (item.get('name') not in ('bash', 'run_command') or result.get('is_error') is not True or result.get('readback_shape') != 'text'
            or item.get('attachment')):
        return False
    texts = result.get('text')
    return (isinstance(texts, list) and len(texts) == 1 and isinstance(texts[0], str) and
            _routine_hello(texts[0], args, directory, saved_hello, agy=item['name'] == 'run_command'))

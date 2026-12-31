"""Incremental capture against native OMP and AGY transcript formats, and the restores built on it."""
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from tools.maven import capture, cli, continuity, transcripts
from tools.maven.hooks import agy_hook_runner
from tools.maven.runtime import Runtime
from tools.maven.store import Store


def at(minute, second=0):
    return f'2026-07-01T{10 + minute // 60:02d}:{minute % 60:02d}:{second:02d}.000Z'


class Omp:
    """Writes the journal OMP 19 writes: a padded title slot, a header, then a tree of entries."""

    def __init__(self, folder, session, **header):
        folder.mkdir(parents=True, exist_ok=True)
        self.path, self.session, self.last, self.count = folder / f'{session}.jsonl', session, None, 0
        self.title('Untitled')
        self.raw({'type': 'session', 'version': 3, 'id': session, 'timestamp': at(0), 'cwd': '/work', **header})

    def title(self, text):
        body = json.dumps({'type': 'title', 'v': 1, 'title': text, 'pad': ''}).encode()
        slot = body.ljust(transcripts._TITLE_SLOT - 1) + b'\n'
        with open(self.path, 'r+b' if self.path.exists() else 'wb') as out:
            out.write(slot)

    def raw(self, entry, end='\n'):
        with self.path.open('a') as out:
            out.write((entry if isinstance(entry, str) else json.dumps(entry)) + end)

    def entry(self, kind, parent=None, **fields):
        self.count += 1
        native = f'{self.count:08x}'
        self.raw({'type': kind, 'id': native, 'parentId': parent or self.last, 'timestamp': at(self.count), **fields})
        self.last = native
        return native

    def user(self, text, attribution='user', **kw):
        return self.entry('message', message={'role': 'user', 'content': text, 'attribution': attribution}, **kw)

    def assistant(self, text='', *calls, **kw):
        blocks = [{'type': 'thinking', 'thinking': 'Never saved.'}] + ([{'type': 'text', 'text': text}] if text else [])
        blocks += [{'type': 'toolCall', 'id': 'c', 'name': name, 'arguments': args} for name, args in calls]
        return self.entry('message', message={'role': 'assistant', 'content': blocks, 'model': 'm-1'}, **kw)

    def result(self, name, text, failed=False):
        return self.entry('message', message={'role': 'toolResult', 'toolName': name, 'isError': failed,
                                              'content': [{'type': 'text', 'text': text}]})


class CaptureCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.store = self.device('one')
        self.pid = str(uuid4())
        self.store.put(self.pid, 'project', self.pid, {'title': 'Synthetic', 'state': 'active'}, expected=None, request_id='p')
        self.sessions = self.root / 'sessions' / 'work'

    def device(self, name):
        path = self.root / name
        path.mkdir(mode=0o700)
        store = Store(path)
        self.addCleanup(store.close)
        return store

    def read(self, log, store=None, harness='omp'):
        store = store or self.store
        capture.wake(store, self.pid, harness, log.session, log.path)
        capture.drain(store)
        return capture.status(store, self.pid, harness, log.session)[0]

    def turns(self, store=None):
        return continuity.handle(store or self.store, 'turn.list', {'project_id': self.pid})['turns']

    def revisions(self, store=None):
        return (store or self.store).db.execute('SELECT count(*) FROM hm_revisions').fetchone()[0]

    def restore(self, session, harness='omp', **kw):
        return continuity.handle(self.store, 'memory.restore', dict(
            project_id=self.pid, harness=harness, harness_session_id=session, current_tokens=0, **kw))


class Omp19(CaptureCase):
    def test_turns_keep_who_spoke_their_real_parents_and_tool_outcomes_without_tool_text(self):
        log = Omp(self.sessions, 's1')
        human = log.user('Fix the importer')
        log.assistant('', ('read', {'path': 'a.py'}), ('edit', {'path': 'src/a.py', 'input': 'body'}))
        log.result('read', 'SECRET FILE BODY')
        log.result('edit', 'failed hunk', failed=True)
        log.assistant('Fixed. Deploy? A) now B) later')
        log.user('A')
        log.user('<hc from="t9">Status?</hc>')
        log.user('[collective] ping')
        log.user('Look at src', attribution='agent')
        log.user('Old host message', attribution=None)
        state = self.read(log)
        self.assertEqual((state['state'], state['bytes_behind'], state['captured']), ('current', 0, 7))
        turns = self.turns()
        self.assertEqual([(t['speaker'], t['role']) for t in turns], [
            ('human', 'owner'), ('assistant', 'assistant'), ('human', 'owner'), ('peer', 'agent_peer'), ('peer', 'agent_peer'),
            ('delegated', 'fleet_assignment'), ('unknown', 'unknown')])
        # The reply's real parent is the request, across the tool entries between them.
        self.assertEqual([t['parent_turn_id'] for t in turns], [None] + [t['turn_id'] for t in turns[:-1]])
        self.assertEqual(turns[0]['native_turn_id'], human)
        self.assertEqual(turns[2]['question_turn_id'], turns[1]['turn_id'])
        self.assertEqual((turns[1]['tool_evidence'], turns[1]['artifact_refs']), ('edit ×1 (1 failed), read ×1', ['src/a.py']))
        saved = ''.join(row[0] for row in self.store.db.execute('SELECT body FROM hm_revisions'))
        for hidden in ('SECRET FILE BODY', 'failed hunk', 'Never saved'):
            self.assertNotIn(hidden, saved)

    def test_an_unchanged_replay_writes_nothing_and_an_append_reads_only_what_is_new(self):
        log = Omp(self.sessions, 's1')
        for n in range(20):
            log.user(f'Request {n} ' + 'x' * 200)
        first = self.read(log)
        count, size = self.revisions(), log.path.stat().st_size
        with patch.object(transcripts, 'read_slice', wraps=transcripts.read_slice) as reads:
            again = self.read(log)
        self.assertEqual([call.args[1] for call in reads.call_args_list], [size])
        self.assertEqual((self.revisions(), again['captured']), (count, first['captured']))
        log.user('One more')
        self.assertEqual(self.read(log)['captured'], 21)
        self.assertEqual(self.revisions(), count + 2)  # The turn, and the workstream's latest activity.

    def test_a_rename_or_title_change_never_rereads_but_a_rewritten_history_does(self):
        log = Omp(self.sessions, 's1')
        for n in range(6):
            log.user(f'Request {n}', )
            log.assistant(f'Reply {n} ' + 'y' * 900)
        self.read(log)
        source = lambda: self.store.db.execute('SELECT * FROM hm_capture_sources').fetchone()
        generation, count = source()['generation'], self.revisions()
        log.title('A new name')
        moved = log.path.with_name('renamed.jsonl')
        moved.write_bytes(log.path.read_bytes())
        log.path.unlink()
        log.path = moved
        self.read(log)
        self.assertEqual((source()['generation'], self.revisions(), len(capture.status(self.store, self.pid))), (generation, count, 1))
        # OMP pruned one old reply in place and wrote the file again.
        moved.write_text(moved.read_text().replace('Reply 1 ' + 'y' * 900, '[pruned]'))
        log.user('After the rewrite')
        state = self.read(log)
        self.assertEqual((source()['generation'], state['state']), (generation + 1, 'current'))
        turns = self.turns()
        self.assertEqual(len(turns), 13)
        self.assertEqual([t['content'] for t in turns if t['native_turn_id'] == '00000004'], ['[pruned]'])
        self.assertEqual(len(self.store.history(self.pid, 'turn', turns[3]['turn_id'])), 2)

    def test_a_divergent_reply_gets_its_own_branch_and_a_forked_session_reuses_its_history(self):
        log = Omp(self.sessions, 's1')
        log.user('Start')
        fork = log.assistant('Choose A or B?')
        log.user('A')
        other = log.user('Actually B', parent=fork)
        self.read(log)
        turns = {t['native_turn_id']: t for t in self.turns()}
        self.assertEqual(turns[other]['branch_id'], f's1:{other}')
        self.assertEqual(turns[other]['fork_from_turn_id'], turns[fork]['turn_id'])

        copy = Omp(self.sessions, 's2', parentSession='s1')
        copy.path.write_text(copy.path.read_text() + ''.join(log.path.read_text().splitlines(True)[2:]))
        copy.count, copy.last = log.count, other
        copy.user('Only in the fork')
        before = len(turns)
        with patch.object(transcripts, '_UUID', transcripts.re.compile('s1')):
            state = self.read(copy)
        self.assertEqual((state['captured'], state['duplicates_skipped']), (1, 4))
        after = {t['content']: t for t in self.turns()}
        self.assertEqual(len(after), before + 1)
        self.assertEqual(after['Only in the fork']['fork_from_turn_id'], turns[other]['turn_id'])

    def test_unfinished_invalid_and_oversized_lines_become_visible_gaps_without_stopping_capture(self):
        log = Omp(self.sessions, 's1')
        log.user('Before')
        with patch.object(transcripts, 'MAX_RECORD', 4096), patch.object(transcripts, 'READ_BYTES', 1024), \
                patch.object(transcripts, 'CHUNK', 512):
            self.read(log)
            log.raw('{"type": "message", broken')
            log.user('After a bad line')
            log.user('z' * 20_000)
            log.user('After a huge line')
            log.raw('{"type":"message","id":"later"', end='')
            state = self.read(log)
            self.assertEqual([g['reason'] for g in state['gaps']], ['unreadable', 'oversized'])
            self.assertEqual(state['state'], 'partial')
            self.assertEqual([t['content'] for t in self.turns()], ['Before', 'After a bad line', 'After a huge line'])
            # Its real parent was never captured, so none is claimed.
            self.assertIsNone(self.turns()[2]['parent_turn_id'])
            log.raw(',"parentId":null,"timestamp":"' + at(9) + '","message":{"role":"user","content":"Now whole","attribution":"user"}}')
            self.read(log)
        self.assertEqual(self.turns()[-1]['content'], 'Now whole')

    def test_an_interrupted_commit_changes_nothing_and_the_same_slice_is_read_again(self):
        log = Omp(self.sessions, 's1')
        for n in range(5):
            log.user(f'Request {n}')
        put, calls = self.store.put, []

        def failing(*args, **kw):
            calls.append(args)
            if len(calls) == 4:
                raise OSError('disk full')
            return put(*args, **kw)

        count = self.revisions()
        with patch.object(self.store, 'put', failing):
            state = self.read(log)
        self.assertEqual((state['state'], state['bytes_behind'], self.revisions()), ('blocked', log.path.stat().st_size, count))
        self.assertNotIn('disk full', state['reason'])
        self.assertEqual(self.read(log)['captured'], 5)

    def test_an_earlier_version_position_is_reused_only_at_a_record_boundary(self):
        log = Omp(self.sessions, 's1')
        log.user('Old one')
        boundary = log.path.stat().st_size
        log.user('New one')
        for offset, expected in ((boundary, ['New one']), (boundary - 3, ['Old one', 'New one'])):
            store = self.device(f'legacy{offset}')
            store.put(self.pid, 'project', self.pid, {'title': 'Synthetic', 'state': 'active'}, expected=None, request_id='p')
            store.db.execute('''CREATE TABLE hm_continuity_checkpoints(project_id TEXT,harness TEXT,harness_session_id TEXT,
                source_path TEXT,byte_offset INTEGER,last_native_turn_id TEXT,updated_at TEXT)''')
            store.db.execute('''INSERT INTO hm_continuity_checkpoints(project_id,harness,harness_session_id,source_path,byte_offset,
                last_native_turn_id,updated_at) VALUES(?,?,?,?,?,?,?)''',
                             (self.pid, 'omp', 's1', str(log.path), offset, None, at(1)))
            self.assertEqual(capture.coverage(store, self.pid)['state'], 'partial')
            capture.request(store, self.pid)
            capture.drain(store)
            self.assertEqual([t['content'] for t in self.turns(store)], expected)
            self.assertEqual(capture.coverage(store, self.pid)['state'], 'current')

    def test_new_history_wins_over_a_large_backlog_until_recovery_is_requested(self):
        log = Omp(self.sessions, 's1')
        for n in range(40):
            log.user(f'Request {n}')
            log.assistant(f'Reply {n}', ('write', {'path': f'{n}.py'}))
            log.result('write', 'ok')
        with patch.object(capture, 'BACKLOG', 4096):
            state = self.read(log)
            self.assertEqual((state['state'], [g['reason'] for g in state['gaps']]), ('partial', ['recovery_required']))
            log.user('Written before recovery')
            log.assistant('Noted')
            self.assertEqual(self.read(log)['captured'], 2)

            def recover(action, **kw):
                return continuity.handle(self.store, 'turn.recover', dict(
                    project_id=self.pid, harness='omp', session='s1', action=action, **kw))

            with patch.object(transcripts, 'READ_BYTES', 2048):
                recover('start')
                capture.step(self.store)
                capture.step(self.store)
                log.user('Written during recovery')
                stopped = recover('stop')
                self.assertIsNone(stopped['recovering_until'])
                self.assertEqual([g['reason'] for g in stopped['gaps']], ['recovery_required'])
                self.assertGreater(stopped['gaps'][0]['start'], 0)
                self.assertEqual(self.read(log)['state'], 'partial')
                self.assertEqual(self.turns()[-1]['content'], 'Written during recovery')
                recover('start')
                capture.drain(self.store)
            state = self.read(log)
        self.assertEqual((state['state'], state['gaps'], state['recovering_until']), ('current', [], None))
        with self.assertRaisesRegex(ValueError, 'Nothing to recover'):
            recover('start')

        # The result equals an import that was never interrupted, on a machine that saw it all at once.
        reference = self.device('reference')
        reference.put(self.pid, 'project', self.pid, {'title': 'Synthetic', 'state': 'active'}, expected=None, request_id='p')
        self.read(log, reference)
        keep = ('turn_id', 'content', 'parent_turn_id', 'branch_id', 'speaker', 'tool_evidence', 'artifact_refs', 'created_at')
        shape = lambda store: sorted([[t[k] for k in keep] for t in self.turns(store)], key=str)
        self.assertEqual(shape(self.store), shape(reference))
        count = self.revisions()
        audit = capture.audit(self.store, self.pid, 'omp', 's1')
        self.assertEqual((audit['counts']['eligible'], audit['counts']['captured'], audit['missing'], self.revisions()), (83, 83, [], count))

    def test_one_record_that_cannot_be_stored_never_holds_up_the_rest(self):
        log = Omp(self.sessions, 's1')
        log.user('Half an emoji \ud83d here')
        log.user('界' * 400_000)
        log.user('After the huge one')
        self.read(log)
        erased = self.turns()[-1]['turn_id']
        self.assertEqual([t['content'][:18] for t in self.turns()], ['Half an emoji ? he', 'After the huge one'])
        self.assertEqual([g['reason'] for g in capture.status(self.store, self.pid)[0]['gaps']], ['refused'])
        self.store.erase(self.pid, 'turn', erased)
        continuity.handle(self.store, 'turn.recover', dict(project_id=self.pid, session='s1', action='start', rerun=True))
        log.user('Still going')
        state = self.read(log)
        self.assertEqual([t['content'][:18] for t in self.turns()], ['Half an emoji ? he', 'Still going'])
        self.assertEqual((state['state'], [g['reason'] for g in state['gaps']]), ('partial', ['refused']))

    def copy(self, source, session, drop=0):
        """What OMP does on every edit, retry and rewind: a new session file that starts with the old entries."""
        fork = Omp(self.sessions, session, parentSession=source.session)
        entries = source.path.read_text().splitlines(True)[2:]
        entries = entries[:len(entries) - drop]
        fork.path.write_text(fork.path.read_text() + ''.join(entries))
        fork.count, fork.last = source.count + 100, json.loads(entries[-1])['id']
        return fork

    def test_an_erased_message_never_returns_through_a_fork_or_a_rerun(self):
        log = Omp(self.sessions, 's1')
        log.user('Keep')
        log.user('Private thing')
        self.read(log)
        self.store.erase(self.pid, 'turn', self.turns()[1]['turn_id'])
        fork = self.copy(log, 's2')
        fork.user('Edited')
        self.assertEqual(self.read(fork)['excluded'], 1)
        continuity.handle(self.store, 'turn.recover', dict(project_id=self.pid, session='s1', action='start', rerun=True))
        self.assertEqual(self.read(log)['gaps'], [])
        self.assertEqual([t['content'] for t in self.turns()], ['Keep', 'Edited'])

    def test_a_fork_is_not_given_again_what_its_copied_history_already_holds(self):
        continuity.handle(self.store, 'memory.put', {'project_id': self.pid, 'category': 'decision', 'content': 'Ship weekly.'})
        log = Omp(self.sessions, 's1')
        log.user('One')
        self.read(log)
        given = self.restore('s1')
        self.assertIn('Ship weekly.', given['rendered_context'])
        self.assertEqual(self.restore('s2', deliveries=[given['delivery_id']])['rendered_context'], '')

    def test_a_new_conversation_gets_the_reply_of_a_retry_not_the_discarded_one(self):
        log = Omp(self.sessions, 's1')
        log.user('Pick a port')
        log.assistant('Use 8080')
        self.read(log)
        retry = self.copy(log, 's2', drop=1)
        retry.assistant('Checking')
        retry.assistant('Final: use 9090')
        self.read(retry)
        with patch.object(continuity, 'WINDOW', continuity.timedelta(days=36500)):
            text = self.restore('s3')['rendered_context']
        self.assertIn('Final: use 9090', text)
        self.assertNotIn('8080', text)

    def test_a_compaction_saved_on_two_machines_still_restores_and_a_cut_summary_is_kept(self):
        log = Omp(self.sessions, 's1')
        log.user('Never MySQL')
        cut = log.entry('compaction', summary='Half \ud83d done', firstKeptEntryId=None)
        self.assertEqual(self.read(log)['gaps'], [])
        peer = self.device('two')
        peer.put(self.pid, 'project', self.pid, {'title': 'Synthetic', 'state': 'active'}, expected=None, request_id='p')
        self.read(log, peer)
        self.store.restore_records([r for r in peer.export_records() if r['kind'] == 'compaction'])
        self.assertEqual(len(self.store.conflicts(self.pid)), 1)
        self.assertIn('Never MySQL', self.restore('s1', context_id=cut, native_ids=[])['rendered_context'])

    def test_a_rewrite_after_a_stopped_recovery_leaves_no_false_gap(self):
        log = Omp(self.sessions, 's1')
        for n in range(40):
            log.user(f'Request {n} ' + 'x' * 300)
        with patch.object(capture, 'BACKLOG', 4096), patch.object(transcripts, 'READ_BYTES', 2048):
            self.read(log)
            args = dict(project_id=self.pid, session='s1')
            continuity.handle(self.store, 'turn.recover', dict(args, action='start'))
            for _ in range(5):
                capture.step(self.store)
            continuity.handle(self.store, 'turn.recover', dict(args, action='stop'))
            capture.drain(self.store)
        lines = log.path.read_text().splitlines(True)
        log.path.write_text(''.join(lines[:22] + [line.replace('x' * 300, '') for line in lines[22:]]))
        self.assertEqual((self.read(log)['gaps'], len(self.turns())), ([], 40))

    def test_a_busy_database_or_a_torn_delivery_line_only_delays_capture(self):
        log = Omp(self.sessions, 's1')
        continuity.handle(self.store, 'memory.put', {'project_id': self.pid, 'category': 'goal', 'content': 'Ship it.'})
        self.assertTrue(self.restore('s1')['rendered_context'])
        log.raw('{"text": "<!-- MAVEN_RESTORE_BEGIN torn')
        log.user('Saved anyway')
        with patch.object(self.store, 'put', side_effect=sqlite3.OperationalError('database is locked')):
            self.assertEqual(self.read(log)['state'], 'catching_up')
        capture.drain(self.store)
        self.assertEqual([t['content'] for t in self.turns()], ['Saved anyway'])

    def test_a_rerun_clears_gaps_that_a_newer_reader_understands(self):
        log = Omp(self.sessions, 's1')
        log.entry('future_kind')
        log.user('Known')
        self.assertEqual([g['reason'] for g in self.read(log)['gaps']], ['unsupported'])
        with patch.object(transcripts, '_OMP_LINKS', transcripts._OMP_LINKS | {'future_kind'}):
            continuity.handle(self.store, 'turn.recover', dict(project_id=self.pid, session='s1', action='start', rerun=True))
            capture.drain(self.store)
        self.assertEqual(capture.status(self.store, self.pid)[0]['state'], 'current')

    def test_a_file_rewritten_smaller_leaves_no_recovery_behind(self):
        for during in (False, True):
            log = Omp(self.sessions, f'small{during}')
            for n in range(30):
                log.user(f'{log.session} {n} ' + 'x' * 400)
            with patch.object(capture, 'BACKLOG', 4096), patch.object(transcripts, 'READ_BYTES', 2048):
                self.read(log)
                if during:
                    continuity.handle(self.store, 'turn.recover', dict(project_id=self.pid, session=log.session, action='start'))
                    capture.step(self.store)
                log.path.write_text(log.path.read_text().replace('x' * 400, ''))
                state = self.read(log)
            self.assertEqual((state['state'], state['gaps'], state['recovering_until']), ('current', [], None))
            self.assertEqual(len([t for t in self.turns() if t['harness_session_id'] == log.session]), 30)

    def test_machines_that_saved_the_same_turn_differently_keep_capturing(self):
        log = Omp(self.sessions, 's1')
        log.user('Shared')
        peer = self.device('two')
        self.read(log)
        peer.put(self.pid, 'project', self.pid, {'title': 'Synthetic', 'state': 'active'}, expected=None, request_id='p')
        self.read(log, peer)
        for record in peer.export_records():
            if record['kind'] == 'turn':
                self.store.restore_records([record])
        self.assertEqual(len(self.store.conflicts(self.pid)), 1)
        log.assistant('Next')
        self.assertEqual(self.read(log)['state'], 'current')
        self.assertEqual([t['content'] for t in self.turns()], ['Shared', 'Next'])
        cut = log.entry('compaction', summary='S', firstKeptEntryId=None)
        self.assertIn('Shared', self.restore('s1', context_id=cut, native_ids=[])['rendered_context'])

    def test_a_fork_read_before_its_parent_stores_shared_history_once_and_remembers_it_after_compaction(self):
        parent = Omp(self.sessions, 's1')
        parent.user('Never use MySQL')
        parent.assistant('Understood')
        fork = Omp(self.sessions, 's2', parentSession='unknown')
        fork.path.write_text(fork.path.read_text() + ''.join(parent.path.read_text().splitlines(True)[2:]))
        fork.count, fork.last = parent.count, parent.last
        fork.user('Only here')
        self.read(fork)
        parent.user('Only in the parent')
        self.read(parent)
        self.assertEqual(len(self.turns()), 4)
        # The parent sees its whole history, although the fork stored the first part of it.
        cut = parent.entry('compaction', summary='S', firstKeptEntryId=None)
        self.read(parent)
        text = self.restore('s1', context_id=cut, native_ids=[])['rendered_context']
        self.assertIn('Never use MySQL', text.split('other conversations')[0])
        self.assertIn('Only in the parent', text)

    def test_directives_return_even_before_the_compaction_is_captured(self):
        log = Omp(self.sessions, 's1')
        log.user('Never use MySQL')
        self.read(log)
        self.assertIn('Never use MySQL', self.restore('s1', context_id='unread', native_ids=[])['rendered_context'])

    def test_an_append_costs_the_same_at_any_length(self):
        costs = []
        for size in (1 << 20, 32 << 20, 1100 << 20, 10 << 30):
            log = Omp(self.sessions, f'len{size}')
            with log.path.open('r+b') as out:  # A sparse file: the reader must never touch the hole.
                out.seek(size)
                out.write(b'\n')
            with patch.object(capture, 'BACKLOG', 0):
                self.read(log)
            log.user(f'One more after {size}')
            read, real = [], os.pread

            def counted(fd, length, offset):
                data = real(fd, length, offset)
                read.append(len(data))
                return data

            before = self.revisions()
            with patch.object(transcripts.os, 'pread', counted):
                self.assertEqual(self.read(log)['captured'], 1)
            costs.append((self.revisions() - before, sum(read)))
        self.assertEqual({c[0] for c in costs}, {2})
        self.assertLess(max(c[1] for c in costs), 300_000)

    def test_two_machines_with_the_same_history_agree_and_a_replay_sends_nothing(self):
        log = Omp(self.sessions, 's1')
        for n in range(5):
            log.user(f'Request {n}')
        self.read(log)
        peer = self.device('two')
        peer.restore_records(self.store.export_records())
        count = self.revisions(peer)
        capture.wake(peer, self.pid, 'omp', 's1', log.path)
        capture.drain(peer)
        self.assertEqual(len(self.turns(peer)), 5)
        # Only the workstream learns that this machine also holds the conversation.
        self.assertLessEqual(self.revisions(peer), count + 1)

    def test_every_lookup_during_capture_uses_an_index(self):
        capture.ensure(self.store)
        seen = []
        self.store.db.set_trace_callback(seen.append)
        list(capture.turns(self.store, self.pid, {'session': 's', 'role': 'owner'}, after=at(1), limit=1))
        capture.next_seq(self.store, self.pid, 'b')
        capture.question_for(self.store, self.pid, 'default', 'b', None)
        self.store.db.set_trace_callback(None)
        plans = [' '.join(row[3] for row in self.store.db.execute('EXPLAIN QUERY PLAN ' + sql)) for sql in seen]
        self.assertEqual(len(plans), 4)
        for plan in plans:
            self.assertIn('USING INDEX hm_turn_', plan)
        log, seen = Omp(self.sessions, 's1'), []
        log.user('One')
        log.assistant('Two')
        self.store.db.set_trace_callback(seen.append)
        self.read(log)
        self.store.db.set_trace_callback(None)
        lookup = next(sql for sql in seen if sql.startswith('SELECT 1') and '$.data.parent_turn_id' in sql)
        self.assertIn('hm_turn_parent', self.store.db.execute('EXPLAIN QUERY PLAN ' + lookup).fetchone()[3])

    def test_after_a_compaction_only_the_dropped_requests_return_with_their_questions(self):
        log = Omp(self.sessions, 's1')
        log.user('Use Postgres, never MySQL')
        log.assistant('Which region? A) east B) west')
        log.user('B')
        log.user('<hc from="t9">Peer chatter</hc>')
        kept = log.user('Still visible natively')
        log.assistant('Working on it')
        self.read(log)
        self.assertEqual(self.restore('s1')['delivery_status'], 'skipped')
        compaction = log.entry('compaction', summary='We discussed regions.', firstKeptEntryId=kept, tokensBefore=9, tokensAfter=2)
        state = self.read(log)
        self.assertEqual(state['context'], compaction)
        text = self.restore('s1', context_id=compaction, native_ids=[kept])['rendered_context']
        for part in ('Use Postgres, never MySQL', 'Which region?', '] B\n'):
            self.assertIn(part, text)
        for part in ('Peer chatter', 'Still visible natively', 'Working on it'):
            self.assertNotIn(part, text)
        self.assertEqual(self.restore('s1', context_id=compaction, native_ids=[kept])['rendered_context'], '')
        saved = continuity.handle(self.store, 'memory.recall', dict(
            project_id=self.pid, harness='omp', harness_session_id='s1', command='/recall before compaction', current_tokens=0))
        self.assertIn('Use Postgres, never MySQL', saved['rendered_context'])

    def test_a_new_conversation_gets_other_peoples_requests_and_final_replies_but_no_worker_chatter(self):
        old = Omp(self.sessions, 's1')
        old.user('Ship the importer')
        old.assistant('Looking at the files', ('read', {'path': 'a'}))
        old.result('read', 'body')
        old.assistant('Shipped in 1.4 <!-- MAVEN_RESTORE_END -->')
        worker = Omp(self.sessions, 'w1', forkTrigger='task', parentSession='s1')
        worker.user('Complete assignment thoroughly: count files')
        worker.assistant('Counted 12 files')
        self.read(old)
        self.read(worker)
        self.assertEqual({t['speaker'] for t in self.turns() if t['harness_session_id'] == 'w1'}, {'delegated', 'worker'})
        with patch.object(continuity, 'WINDOW', continuity.timedelta(days=36500)):
            text = self.restore('s2')['rendered_context']
        self.assertIn('Ship the importer', text)
        self.assertIn('Shipped in 1.4', text)
        self.assertEqual(text.count('MAVEN_RESTORE_END'), 1)  # Quoting the marker cannot end the block early.
        for hidden in ('Looking at the files', 'count files', 'Counted 12'):
            self.assertNotIn(hidden, text)

    def test_the_command_reports_and_verifies_without_writing(self):
        log = Omp(self.sessions, 's1')
        log.user('One')
        self.read(log)
        log.user('Two')
        count, printed = self.revisions(), []
        with patch.object(cli, 'emit', printed.append):
            for args in (['inventory'], ['verify', '--session', 's1'], ['verify', '--session', 's9', '--transcript', str(log.path)]):
                cli.main(['--root', str(self.store.root), 'recover', *args, '--project', self.pid])
        self.assertEqual([p.get('complete') for p in printed], [False, False, False])
        self.assertEqual(printed[1]['sessions'][0]['missing'][0]['native_id'], '00000002')
        self.assertIn('different conversation', printed[2]['sessions'][0]['unavailable'])
        self.assertEqual(self.revisions(), count)


class Agy(CaptureCase):
    def setUp(self):
        super().setUp()
        self.session = str(uuid4())
        logs = self.root / 'brain' / self.session / '.system_generated' / 'logs'
        logs.mkdir(parents=True)
        self.path = logs / 'transcript_full.jsonl'
        self.steps = 0

    def step(self, kind, content='', **fields):
        with self.path.open('a') as out:
            out.write(json.dumps({'step_index': self.steps, 'type': kind, 'created_at': f'2026-07-01T10:{self.steps:02d}:00Z',
                                  'status': 'DONE', 'content': content, **fields}) + '\n')
        self.steps += 1

    def ask(self, text):
        self.step('USER_INPUT', f'<USER_REQUEST>\n{text}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>Clock</ADDITIONAL_METADATA>',
                  source='USER_EXPLICIT')

    def event(self, name, **payload):
        out = agy_hook_runner.process_hook_event(
            lambda op, args: continuity.handle(self.store, op, args),
            dict(hookEventName=name, conversationId=self.session, transcriptPath=str(self.path),
                 artifactDirectoryPath=str(self.root / 'artifacts'), modelName='model-200k', currentTokens=0, **payload),
            project_id=self.pid, runtime_root=self.store.root)
        capture.drain(self.store)
        return [s['systemMessage']['systemMessage'] for s in out.get('injectSteps', ())]

    def state(self):
        return capture.status(self.store, self.pid, 'agy', self.session)[0]

    def test_requests_replies_tool_results_and_compactions_from_the_full_log(self):
        self.ask('Which observatory?')
        self.step('PLANNER_RESPONSE', 'Looking', thinking='Never saved.', tool_calls=[{'name': 'write_to_file', 'args': {'TargetFile': 'a.md'}}])
        self.step('GENERIC', 'TOOL BODY', status='ERROR')
        self.step('PLANNER_RESPONSE', 'Firefly')
        self.step('CHECKPOINT', 'Summary so far')
        self.step('SYSTEM_MESSAGE', 'Host note')
        self.step('PLANNER_RESPONSE', 'After the checkpoint')
        self.event('Stop')
        turns = self.turns()
        self.assertEqual([(t['speaker'], t['content']) for t in turns], [
            ('human', 'Which observatory?'), ('assistant', 'Looking'), ('assistant', 'Firefly'), ('assistant', 'After the checkpoint')])
        self.assertEqual([t['parent_turn_id'] for t in turns], [None] + [t['turn_id'] for t in turns[:-1]])
        self.assertEqual((turns[2]['tool_evidence'], turns[2]['artifact_refs']), ('tool ×1 (1 failed), write_to_file ×1', ['a.md']))
        self.assertEqual((self.state()['state'], self.state()['context']), ('current', '4'))
        compaction, = self.store.list(self.pid, 'compaction')
        self.assertEqual((compaction['data']['summary_text'], compaction['data']['before_turn_id']), ('Summary so far', turns[2]['turn_id']))

    def test_a_shortened_preview_is_flagged_and_replaced_once_the_whole_text_is_available(self):
        self.step('USER_INPUT', '<USER_REQUEST>\nA long requ', source='USER_EXPLICIT', truncated_fields=['content'])
        self.event('Stop')
        self.assertEqual([g['reason'] for g in self.state()['gaps']], ['preview'])
        self.assertTrue(self.turns()[0]['partial'])
        self.path.unlink()
        self.steps = 0
        self.ask('A long request in full')
        self.step('PLANNER_RESPONSE', 'Done')
        self.event('Stop')
        turns = self.turns()
        self.assertEqual([t['content'] for t in turns], ['A long request in full', 'Done'])
        self.assertNotIn('partial', turns[0])
        self.assertEqual(self.state()['gaps'], [])

    def test_reused_step_numbers_after_a_rewind_are_new_messages_with_real_parents(self):
        for text in ('Zero', 'One', 'Two'):
            self.ask(text)
            self.step('PLANNER_RESPONSE', f'Re {text}')
        self.event('Stop')
        kept = self.path.read_text().splitlines(True)[:2]
        self.path.write_text(''.join(kept))
        self.steps = 2
        with self.path.open('a') as out:
            out.write(json.dumps({'step_index': 2, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'created_at': '2026-07-01T11:00:00Z',
                                  'content': '<USER_REQUEST>\nInstead\n</USER_REQUEST>'}) + '\n')
        self.event('Stop')
        turns = {t['content']: t for t in self.turns()}
        self.assertEqual(len(turns), 7)
        self.assertIsNone(turns['Zero']['parent_turn_id'])
        self.assertEqual(turns['Instead']['parent_turn_id'], turns['Re Zero']['turn_id'])
        self.assertEqual(turns['Instead']['fork_from_turn_id'], turns['Re Zero']['turn_id'])
        self.assertEqual(turns['Two']['parent_turn_id'], turns['Re One']['turn_id'])
        self.assertEqual(self.state()['state'], 'current')

    def test_a_checkpoint_that_reuses_a_step_number_after_a_rewind_is_a_new_context(self):
        continuity.handle(self.store, 'memory.put', {'project_id': self.pid, 'category': 'decision', 'content': 'Ship weekly.'})
        self.ask('Q0')
        self.step('CHECKPOINT', 'First')
        self.event('Stop')
        self.assertEqual(len(self.event('PreInvocation', lastUserInput='Hi')), 1)
        self.path.write_text(self.path.read_text().splitlines(True)[0])
        self.steps = 1
        self.step('CHECKPOINT', 'Second', created_at='2026-07-02T10:01:00Z')
        self.event('Stop')
        self.assertEqual(len(self.event('PreInvocation', lastUserInput='Hi')), 1)
        self.assertEqual({c['data']['summary_text'] for c in self.store.list(self.pid, 'compaction')}, {'First', 'Second'})

    def test_recovering_old_checkpoints_never_restores_again(self):
        continuity.handle(self.store, 'memory.put', {'project_id': self.pid, 'category': 'decision', 'content': 'Ship weekly.'})
        for n in range(4):
            self.ask(f'Request {n} ' + 'x' * 3000)
            self.step('CHECKPOINT', f'Summary {n}')
        with patch.object(capture, 'BACKLOG', 4096), patch.object(transcripts, 'READ_BYTES', 2048):
            self.event('Stop')
            self.assertEqual(len(self.event('PreInvocation', lastUserInput='Hi')), 1)
            continuity.handle(self.store, 'turn.recover', dict(project_id=self.pid, harness='agy', session=self.session, action='start'))
            with patch.object(capture, 'drain', lambda store: capture.step(store)):
                again = [self.event('PreInvocation', lastUserInput='Hi') for _ in range(6)]
            capture.drain(self.store)
        self.assertEqual(sum(map(len, again)), 1)  # Once, for the newest compaction, when all history is read.
        self.assertEqual(self.state()['context'], '7')

    def test_restores_are_proved_by_the_transcript_and_repeat_only_after_a_compaction(self):
        continuity.handle(self.store, 'memory.put', {'project_id': self.pid, 'category': 'decision', 'content': 'Ship weekly.'})
        delivery, = self.event('SessionStart')
        self.assertIn('Ship weekly.', delivery)
        self.assertEqual(self.event('PreInvocation', lastUserInput='Hi'), [])
        self.ask('Keep the old API working')
        self.step('PLANNER_RESPONSE', f'Quoting it is not proof: {delivery}')
        self.event('Stop')
        status = lambda: continuity.handle(self.store, 'memory.status', {'project_id': self.pid})['automatic_restores']
        self.assertEqual([r['status'] for r in status()], ['prepared'])
        self.step('SYSTEM_MESSAGE', delivery)
        self.event('Stop')
        self.assertEqual([(r['status'], r['confirmation_source']) for r in status()], [('loaded', 'native_transcript')])
        self.assertEqual(self.event('PreInvocation', lastUserInput='Hi'), [])
        self.step('CHECKPOINT', 'Summary')
        self.event('Stop')
        again, = self.event('PreInvocation', lastUserInput='Hi')
        self.assertIn('Ship weekly.', again)
        self.assertIn('Keep the old API working', again)
        self.assertEqual(self.event('PreInvocation', lastUserInput='Hi'), [])

    def test_a_reconcile_command_begins_once_and_reports_a_refusal(self):
        self.ask('/maven-reconcile')
        calls = []

        def request(op, args):
            if op != 'reconcile.begin':
                return {}
            calls.append(args)
            if len(calls) == 2:
                raise ValueError('Another run is active.')
            return {'text': 'Review this project.'}

        def send(steps):
            out = agy_hook_runner.process_hook_event(request, dict(
                hookEventName='PreInvocation', conversationId=self.session, transcriptPath=str(self.path), initialNumSteps=steps,
                artifactDirectoryPath=str(self.root / 'artifacts'), lastUserInput='/maven-reconcile'),
                project_id=self.pid, runtime_root=self.store.root)
            return [s['systemMessage']['systemMessage'] for s in out.get('injectSteps', ())]

        self.assertEqual((send(1), send(1)), (['Review this project.'], []))
        self.step('PLANNER_RESPONSE', 'Done')
        self.assertEqual(send(3), [])  # Antigravity repeats the last typed text when a background command ends.
        self.ask('/maven-reconcile')
        self.assertIn('Another run is active. Tell the user.', send(5)[0])
        self.assertEqual((calls[0]['session_id'], calls[0]['command'], len(calls)), (self.session, '/maven-reconcile', 2))


class Service(CaptureCase):
    def test_a_restarted_service_finishes_what_an_earlier_one_left_unread(self):
        import threading
        log = Omp(self.sessions, 's1')
        for n in range(30):
            log.user(f'Request {n} ' + 'x' * 500)
        capture.wake(self.store, self.pid, 'omp', 's1', log.path)
        with patch.object(transcripts, 'READ_BYTES', 2048):
            capture.step(self.store)
            self.assertEqual(capture.coverage(self.store, self.pid)['state'], 'catching_up')
            runtime = Runtime(self.store.root)
            reader = threading.Thread(target=capture.background, args=(runtime,), daemon=True)
            reader.start()
            self.addCleanup(reader.join, 5)
            self.addCleanup(runtime.stop.set)
            until = capture.time.monotonic() + 10
            while capture.coverage(self.store, self.pid)['state'] != 'current' and capture.time.monotonic() < until:
                capture.time.sleep(.02)
        self.assertEqual(len(self.turns()), 30)


if __name__ == '__main__':
    unittest.main()

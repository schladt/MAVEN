"""Focused tests for tools.maven.continuity and tools.maven.hooks (G3, KM-11..18)."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import time
import unittest

from uuid import uuid4

from tools.maven import continuity, service
from tools.maven.hooks import adapters, agy_hook_runner
from tools.maven.runtime import Runtime
from tools.maven.store import Store


def _make_store(tmp_root: Path, name: str = 'profile') -> Store:
    p = tmp_root / name
    p.mkdir(parents=True, exist_ok=True)
    os.chmod(p, 0o700)
    return Store(p)


def _create_folderless_project(root: Path, title: str = 'Synthetic Folderless Project') -> str:
    pid = str(uuid4())
    service.request(root, 'project.save', {
        'project_id': pid,
        'id': pid,
        'data': {'title': title, 'state': 'active'},
        'request_id': f'proj-{pid[:8]}',
    })
    return pid


def _omp_log(session: str, *messages: str) -> str:
    """A native OMP transcript of typed messages."""
    at = datetime.now(timezone.utc).isoformat()
    rows = [{'type': 'title', 'v': 1, 'title': 'Synthetic', 'pad': ''}, {'type': 'session', 'version': 3, 'id': session, 'timestamp': at}]
    rows += [{'type': 'message', 'id': f'm{n}', 'parentId': f'm{n - 1}' if n else None, 'timestamp': at,
              'message': {'role': 'user', 'attribution': 'user', 'content': text}} for n, text in enumerate(messages)]
    return ''.join(json.dumps(row) + '\n' for row in rows)


def _captured(root: Path, project: str, session: str) -> dict:
    """Wait for the service's background reader."""
    until = time.monotonic() + 10
    while time.monotonic() < until:
        found = service.request(root, 'memory.status', {'project_id': project, 'harness_session_id': session})['capture']
        if found and found[0]['state'] == 'current':
            return found[0]
        time.sleep(.05)
    raise AssertionError(f'Not captured: {found}')


class TestContinuityFilteringAndLineage(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = _make_store(self.root)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_pre_store_filtering_redacts_secrets_and_noise_without_leaking(self) -> None:
        secret_key = 'sk-proj-AbCdEf1234567890XyZ987654'
        aws_key = 'ASIAIOSFODNN7EXAMPLE'
        jwt_tok = 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c'
        uncertain = '9f8e7d6c5b4a392817263544aabbccdd'
        raw = (
            '\x1b[32mStarting deploy\x1b[0m\n'
            '<thinking>hidden chain of thought</thinking>\n'
            '<!-- MAVEN_RESTORE_BEGIN delivery_id=del-old -->\nold restore\n<!-- MAVEN_RESTORE_END -->\n'
            f'Use key {secret_key} and aws {aws_key}\n'
            f'Header: Bearer abcdef1234567890~token and jwt {jwt_tok}\n'
            f'DB: postgres://admin:SuperSecret99@db.local/app\n'
            f'session cookie value {uncertain}\n'
            '-----BEGIN PRIVATE KEY-----\nMIIBVQIBADANBgkqhkiG9w0BAQEF\n-----END PRIVATE KEY-----\n'
            'Keep this decision: migrate queue to local sqlite.'
        )
        res = continuity.handle(self.store, 'turn.append', {
            'project_id': 'proj-1',
            'role': 'owner',
            'harness': 'omp',
            'harness_session_id': 'omp-s1',
            'content': raw,
        })
        self.assertTrue(res['eligible'])
        stored = res['turn']['content']
        for leaked in (secret_key, aws_key, jwt_tok, 'SuperSecret99', uncertain, 'MIIBVQIBADAN', 'hidden chain', 'old restore'):
            self.assertNotIn(leaked, stored)
        self.assertNotIn('\x1b[32m', stored)
        self.assertIn('Keep this decision: migrate queue to local sqlite.', stored)
        self.assertIn('[WITHHELD:uncertain_sensitive]', stored)
        self.assertGreaterEqual(res['withheld_count'], 1)
        self.assertIn('hidden_reasoning', res['excluded_categories'])
        self.assertIn('injected_system_instructions', res['excluded_categories'])
        self.assertIn('terminal_rendering_noise', res['excluded_categories'])

        # Ensure exported records and search index never contain redacted material.
        exported = json.dumps(self.store.export_records())
        for leaked in (secret_key, aws_key, jwt_tok, 'SuperSecret99', uncertain):
            self.assertNotIn(leaked, exported)
        hits = self.store.search('migrate queue', project_id='proj-1')
        self.assertEqual(len(hits), 1)

    def test_crlf_text_survives_while_progress_lines_keep_their_last_segment(self) -> None:
        for raw, expected, noise in (
            ('First line\r\n\r\nSecond line\r\n', 'First line\n\nSecond line', False),
            ('Twice converted\r\r\nNext\r\r\n', 'Twice converted\nNext', False),
            ('Fetch 10%\rFetch 50%\rFetch 100%', 'Fetch 100%', True),
            ('Intro\r\nFetch 10%\rFetch 100%\r\nDone\nLast', 'Intro\nFetch 100%\nDone\nLast', True),
        ):
            with self.subTest(raw=raw):
                res = continuity.filter_content(raw)
                self.assertEqual(res['filtered_text'], expected)
                self.assertEqual('terminal_rendering_noise' in res['excluded_categories'], noise)

        secret = ('Before\npassword = SuperSecret99\n-----BEGIN PRIVATE KEY-----\n'
                  'MIIBVQIBADANBgkqhkiG9w0BAQEF\n-----END PRIVATE KEY-----\nAfter\n')
        crlf = continuity.filter_content(secret.replace('\n', '\r\n'))
        self.assertEqual(crlf, continuity.filter_content(secret))
        self.assertTrue(crlf['filtered_text'].startswith('Before\n') and crlf['filtered_text'].endswith('\nAfter'))
        for leaked in ('SuperSecret99', 'MIIBVQIBADAN'):
            self.assertNotIn(leaked, crlf['filtered_text'])

    def test_worker_journal_and_raw_dump_filtering(self) -> None:
        wj = continuity.handle(self.store, 'turn.append', {
            'project_id': 'proj-1',
            'role': 'worker_journal',
            'content': 'Internal worker scratch log line 1',
        })
        self.assertFalse(wj['eligible'])
        self.assertIsNone(wj['turn'])
        self.assertIn('worker_journal', wj['excluded_categories'])

        dump = continuity.handle(self.store, 'turn.append', {
            'project_id': 'proj-1',
            'role': 'tool',
            'content': 'x' * 5000,
            'artifact_refs': ['reports/output.txt'],
        })
        self.assertTrue(dump['eligible'])
        self.assertIn('[OMITTED:raw_output_dump]', dump['turn']['content'])
        self.assertEqual(dump['turn']['artifact_refs'], ['reports/output.txt'])

    def test_cross_harness_qa_pairing_and_branch_lineage(self) -> None:
        # OMP asks a numbered/lettered question in workstream ws-main.
        q = continuity.handle(self.store, 'turn.append', {
            'project_id': 'proj-1',
            'workstream_id': 'ws-main',
            'branch_id': 'omp-b1',
            'harness': 'omp',
            'harness_session_id': 'omp-s1',
            'native_turn_id': 'n1',
            'role': 'assistant',
            'content': 'Choose deployment strategy:\nA) Blue/Green\nB) Rolling\nC) Canary with staged verification',
            'created_at': '2026-12-22T01:00:00Z',
        })
        # Duplicate native turn ID is deduplicated without creating a second record (KM-12.6).
        dup = continuity.handle(self.store, 'turn.append', {
            'project_id': 'proj-1',
            'workstream_id': 'ws-main',
            'branch_id': 'omp-b1',
            'harness': 'omp',
            'harness_session_id': 'omp-s1',
            'native_turn_id': 'n1',
            'role': 'assistant',
            'content': 'Choose deployment strategy:\nA) Blue/Green\nB) Rolling\nC) Canary with staged verification',
        })
        self.assertTrue(dup['duplicate'])
        self.assertEqual(dup['turn']['turn_id'], q['turn']['turn_id'])

        # Owner switches to AGY and answers "C — next" (KM-A16).
        ans = continuity.handle(self.store, 'turn.append', {
            'project_id': 'proj-1',
            'workstream_id': 'ws-main',
            'branch_id': 'agy-b1',
            'harness': 'agy',
            'harness_session_id': 'agy-s1',
            'native_turn_id': 'a1',
            'role': 'owner',
            'content': 'C — next',
            'created_at': '2026-12-22T01:05:00Z',
        })
        self.assertEqual(ans['turn']['question_turn_id'], q['turn']['turn_id'])

        # Fork a parallel branch and record a Fleet worker handback in a separate branch.
        fork = continuity.handle(self.store, 'turn.append', {
            'project_id': 'proj-1',
            'workstream_id': 'ws-main',
            'branch_id': 'fork-exp',
            'parent_turn_id': q['turn']['turn_id'],
            'fork_from_turn_id': q['turn']['turn_id'],
            'harness': 'omp',
            'harness_session_id': 'omp-s2',
            'role': 'owner',
            'content': 'Explore alternative rollback script',
            'created_at': '2026-12-22T01:06:00Z',
        })
        fleet = continuity.handle(self.store, 'turn.append', {
            'project_id': 'proj-1',
            'workstream_id': 'ws-bg',
            'branch_id': 'worker-1',
            'assignment_id': 'asg-42',
            'harness': 'omp',
            'harness_session_id': 'omp-w1',
            'role': 'fleet_handback',
            'content': 'Verified schema migration checksums on staging fixture.',
            'created_at': '2026-12-22T01:07:00Z',
        })

        lineage = continuity.handle(self.store, 'turn.lineage', {
            'project_id': 'proj-1',
            'turn_id': fork['turn']['turn_id'],
        })
        self.assertEqual(lineage['ancestry'], [q['turn']['turn_id'], fork['turn']['turn_id']])
        self.assertEqual(len(lineage['forks']), 1)
        self.assertEqual(lineage['qa_pairs'], [{'question_turn_id': q['turn']['turn_id'], 'answer_turn_id': ans['turn']['turn_id']}])
        self.assertIn('asg-42', lineage['assignments'])
        self.assertIn('omp-b1', lineage['branches'])
        self.assertIn('agy-b1', lineage['branches'])
        self.assertEqual(fleet['turn']['assignment_id'], 'asg-42')

        # Background fleet activity in ws-bg must NOT override owner's selected workstream ws-main (KM-13.9).
        ws = continuity.handle(self.store, 'turn.workstreams', {'project_id': 'proj-1'})
        self.assertEqual(ws['selected_workstream_id'], 'ws-main')

    def test_working_memory_convergence_owner_precedence_and_fleet_handback(self) -> None:
        # Owner decision vs agent proposal on same topic -> owner wins (KM-13.6).
        owner_dec = continuity.handle(self.store, 'memory.put', {
            'project_id': 'proj-1',
            'category': 'decision',
            'topic': 'storage',
            'content': 'Keep single local SQLite database until load evidence requires split.',
            'authority': 'owner',
            'evidence_type': 'verified_outcome',
        })
        agent_prop = continuity.handle(self.store, 'memory.put', {
            'project_id': 'proj-1',
            'category': 'proposal',
            'topic': 'storage',
            'content': 'Split into three microservices immediately.',
            'authority': 'agent',
            'evidence_type': 'agent_assertion',
        })
        # Agent cannot directly overwrite an owner decision.
        with self.assertRaises(ValueError):
            continuity.handle(self.store, 'memory.put', {
                'project_id': 'proj-1',
                'memory_id': owner_dec['item']['memory_id'],
                'category': 'decision',
                'topic': 'storage',
                'content': 'Agent overwrite attempt',
                'authority': 'agent',
            })

        # Outstanding work linked to Fleet assignment completed by verified handback (KM-13.4, KM-A17).
        work = continuity.handle(self.store, 'memory.put', {
            'project_id': 'proj-1',
            'category': 'outstanding_work',
            'content': 'Run baseline timing check',
            'assignment_id': 'asg-9',
            'authority': 'owner',
        })
        continuity.handle(self.store, 'turn.append', {
            'project_id': 'proj-1',
            'role': 'fleet_handback',
            'assignment_id': 'asg-9',
            'content': 'Baseline check finished with p95 14ms.',
        })

        conv = continuity.handle(self.store, 'memory.converge', {'project_id': 'proj-1'})
        self.assertEqual(conv['status'], 'converged')
        self.assertIn(work['item']['memory_id'], conv['completed_work_ids'])
        self.assertEqual(len(conv['owner_precedence_applied']), 1)
        self.assertEqual(conv['owner_precedence_applied'][0]['superseded_id'], agent_prop['item']['memory_id'])

        # Superseded proposal remains historically available when requested (KM-13.5).
        hist = continuity.handle(self.store, 'memory.list', {'project_id': 'proj-1', 'include_superseded': True})
        sup_item = next(i for i in hist['items'] if i['memory_id'] == agent_prop['item']['memory_id'])
        self.assertEqual(sup_item['status'], 'superseded')
        self.assertEqual(sup_item['superseded_by'], owner_dec['item']['memory_id'])


class TestBudgetsRecallCompactionAndDelivery(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = _make_store(self.root)
        # Seed several historical turns and working memory items.
        continuity.handle(self.store, 'memory.put', {
            'project_id': 'proj-1',
            'category': 'decision',
            'content': 'Use staged canary releases with verification.',
            'authority': 'owner',
        })
        for idx in range(1, 12):
            continuity.handle(self.store, 'turn.append', {
                'project_id': 'proj-1',
                'workstream_id': 'default',
                'harness': 'omp',
                'harness_session_id': 'omp-old',
                'native_turn_id': f'old-{idx}',
                'role': 'owner' if idx % 2 else 'assistant',
                'content': f'Historical turn {idx} about architecture topic alpha ' + ('detail ' * 40),
                'historical_instruction': (idx == 2),
                'superseded': (idx == 3),
                'created_at': f'2026-12-21T10:{idx:02d}:00Z',
            })

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_5_25_15_scaling_and_80_pct_preservation_and_unknown_occupancy(self) -> None:
        # 128K vs 1M scaling without fixed cap (KM-A22).
        r_128 = continuity.handle(self.store, 'memory.restore', {
            'project_id': 'proj-1',
            'harness': 'agy',
            'harness_session_id': 'agy-128',
            'model_window': 128_000,
            'current_tokens': 0,
        })
        self.assertEqual(r_128['budgets']['tier1_cap_tokens'], 6_400)
        self.assertEqual(r_128['budgets']['tier2_cap_tokens'], 32_000)
        self.assertEqual(r_128['budgets']['tier3_cap_tokens'], 19_200)
        self.assertEqual(r_128['delivery_status'], 'prepared')
        self.assertFalse(r_128['confirmed_loaded'])

        r_1m = continuity.handle(self.store, 'memory.restore', {
            'project_id': 'proj-1',
            'harness': 'agy',
            'harness_session_id': 'agy-1m',
            'model_window': 1_000_000,
            'current_tokens': 0,
        })
        self.assertEqual(r_1m['budgets']['tier1_cap_tokens'], 50_000)
        self.assertEqual(r_1m['budgets']['tier2_cap_tokens'], 250_000)
        self.assertEqual(r_1m['budgets']['tier3_cap_tokens'], 150_000)

        # At 80% native utilization: preserve native context, avoid injection (KM-A15).
        r_80 = continuity.handle(self.store, 'memory.restore', {
            'project_id': 'proj-1',
            'harness': 'omp',
            'harness_session_id': 'omp-80',
            'model_window': 200_000,
            'current_utilization_pct': 80,
        })
        self.assertEqual(r_80['delivery_status'], 'no_room')
        self.assertEqual(r_80['rendered_context'], '')
        self.assertEqual(r_80['consumption']['total_tokens'], 0)

        # Unknown occupancy keeps the whole restore small, and says so.
        r_unk = continuity.handle(self.store, 'memory.restore', {
            'project_id': 'proj-1',
            'harness': 'agy',
            'harness_session_id': 'agy-unk',
            'model_window': 200_000,
        })
        self.assertEqual(r_unk['occupancy_status'], 'unknown')
        self.assertLessEqual(r_unk['consumption']['total_tokens'], 4000)
        self.assertTrue(any(o.get('reason') == 'unknown_occupancy' for o in r_unk['omissions']))

    def test_small_window_counts_whole_delivery_and_does_not_consume_skipped_items(self) -> None:
        args = {'project_id': 'proj-1', 'harness': 'omp', 'model_window': 8192, 'pending_tokens': 100}
        for op in ('memory.restore', 'memory.recall'):
            with self.subTest(op=op):
                session = dict(args, harness_session_id=op)
                # Enough for a short body, not for its markers, headings and mandatory safety labels.
                narrow = continuity.handle(self.store, op, dict(session, current_tokens=6000))
                self.assertEqual(narrow['rendered_context'], '')
                self.assertEqual(narrow['consumption']['total_tokens'], 0)
                self.assertTrue(narrow['omissions'])
                result = continuity.handle(self.store, op, dict(session, current_tokens=5700))
                text = result['rendered_context']
                self.assertIn('MAVEN_RESTORE_END', text)
                self.assertIn('Historical turn', text)
                cost = (len(text) + 3) // 4
                self.assertEqual(result['consumption']['total_tokens'], cost)
                self.assertLessEqual(5700 + 100 + cost, 6144)
                receipt = continuity.handle(self.store, 'memory.status', {
                    'project_id': 'proj-1', 'delivery_id': result['delivery_id'],
                })['latest_delivery']
                self.assertEqual(receipt['delivered_tokens'], cost)
                if op == 'memory.recall':
                    self.assertIn('HISTORICAL REFERENCE ONLY', text)
                    self.assertEqual(result['consumption']['resulting_tokens'], 5800 + cost)

    def test_unknown_occupancy_caps_restore_and_all_recall_modes(self) -> None:
        args = {'project_id': 'proj-1', 'harness': 'omp', 'model_window': 8192}
        continuity.handle(self.store, 'memory.put', {
            'project_id': 'proj-1', 'category': 'goal', 'content': 'Long item ' + '界' * 500,
        })
        restored = continuity.handle(self.store, 'memory.restore', dict(args, harness_session_id='unknown'))
        self.assertIsNone(restored['current_tokens'])
        self.assertIn('staged canary', restored['rendered_context'])
        self.assertNotIn('Long item', restored['rendered_context'])
        self.assertLessEqual(restored['consumption']['total_tokens'], 8192 // 20)
        for cmd in ('/recall', '/recall 20k', '/recall 100%', '/recall full'):
            with self.subTest(command=cmd):
                request = dict(args, harness_session_id=cmd, command=cmd)
                recalled = continuity.handle(self.store, 'memory.recall', request)
                self.assertIn('Historical turn', recalled['rendered_context'])
                self.assertEqual(recalled['occupancy_status'], 'unknown')
                self.assertIsNone(recalled['consumption']['resulting_tokens'])
                self.assertLessEqual(recalled['budgets']['allowed_additional_tokens'], 8192 // 10)
                self.assertLessEqual(recalled['consumption']['total_tokens'], 8192 // 10)
                self.assertIn('unknown', recalled['reserve_explanation'])
                # Previous delivery must not be treated as fresh free space on the next request.
                limited = continuity.handle(self.store, 'memory.recall', dict(request, harness_limit_tokens=4500))
                self.assertEqual(limited['rendered_context'], '')

    def test_native_ceiling_and_system_floor_apply_even_to_explicit_recall(self) -> None:
        args = {'project_id': 'proj-1', 'harness': 'omp', 'model_window': 8192,
                'harness_session_id': 'hard-ceiling', 'current_tokens': 0, 'native_floor_tokens': 11746}
        for op in ('memory.restore', 'memory.recall'):
            blocked = continuity.handle(self.store, op, dict(args, command='/recall full'))
            self.assertEqual(blocked['rendered_context'], '')
            self.assertEqual(blocked['budgets']['allowed_additional_tokens'], 0)
        for cmd in ('/recall', '/recall 10k', '/recall 95%', '/recall full'):
            result = continuity.handle(self.store, 'memory.recall', dict(
                args, command=cmd, current_tokens=3800, native_floor_tokens=3600, pending_tokens=200,
                harness_limit_tokens=4500, harness_session_id=cmd,
            ))
            self.assertIn('Historical turn', result['rendered_context'])
            self.assertLessEqual(result['consumption']['resulting_tokens'], 4500)
            self.assertEqual(result['budgets']['allowed_additional_tokens'], 500)

    def test_recall_exact_30_pct_and_25_pct_reserve_math(self) -> None:
        # Verify all rows of Requirements v1.1 200K table plus 65% Architecture example.
        expected_table = [
            (20, 60_000, False),
            (35, 60_000, False),
            (45, 60_000, False),
            (60, 30_000, True),
            (65, 20_000, True),
            (70, 10_000, True),
            (80, 0, True),
        ]
        for pct, expected_allowed, expected_limited in expected_table:
            res = continuity.handle(self.store, 'memory.recall', {
                'project_id': 'proj-1',
                'harness': 'omp',
                'harness_session_id': f'omp-rec-{pct}',
                'model_window': 200_000,
                'current_utilization_pct': pct,
                'command': '/recall',
            })
            self.assertEqual(res['budgets']['allowed_additional_tokens'], expected_allowed, f'Failed at {pct}%')
            self.assertEqual(res['reserve_limited'], expected_limited, f'Failed limited flag at {pct}%')
            self.assertFalse(res['persisted_to_working_memory'])
            self.assertFalse(res['preferences_modified'])
            if expected_limited:
                self.assertIn('reserve', (res['reserve_explanation'] or '').lower())

        # Explicit /recall 90% overrides default 25% reserve at 80% utilization (KM-A21).
        r_90 = continuity.handle(self.store, 'memory.recall', {
            'project_id': 'proj-1',
            'harness': 'omp',
            'harness_session_id': 'omp-rec-90',
            'model_window': 200_000,
            'current_utilization_pct': 80,
            'command': '/recall 90%',
        })
        self.assertEqual(r_90['budgets']['allowed_additional_tokens'], 20_000)
        self.assertGreater(r_90['recalled_count'], 0)
        # Historical instruction turns are marked non-authoritative (KM-A25).
        self.assertTrue(all(t['is_current_authority'] is False for t in r_90['turns']))
        self.assertIn('HISTORICAL REFERENCE ONLY', r_90['rendered_context'])

        # Progressive expansion does not duplicate previously loaded turns (KM-15.4).
        r_prog = continuity.handle(self.store, 'memory.recall', {
            'project_id': 'proj-1',
            'harness': 'omp',
            'harness_session_id': 'omp-rec-90',
            'model_window': 200_000,
            'current_utilization_pct': 40,
            'command': '/recall topic alpha',
        })
        first_ids = {t['turn_id'] for t in r_90['turns']}
        second_ids = {t['turn_id'] for t in r_prog['turns']}
        self.assertEqual(first_ids & second_ids, set())

        # /recall status returns visibility without loading turns.
        st = continuity.handle(self.store, 'memory.recall', {
            'project_id': 'proj-1',
            'harness': 'omp',
            'harness_session_id': 'omp-rec-90',
            'model_window': 200_000,
            'command': '/recall status',
        })
        self.assertEqual(st['mode'], 'status')
        self.assertIn('states', st['status'])

    def test_recall_and_restore_deduplicate_by_source_but_charge_one_receiver_window(self) -> None:
        for project in ('home', 'other'):
            continuity.handle(self.store, 'turn.append', {
                'project_id': project, 'turn_id': 'same-id', 'harness': 'omp', 'harness_session_id': 'old',
                'role': 'owner', 'content': f'{project} milestone', 'workstream_id': 'default',
            })
        session = dict(project_id='home', harness='omp', harness_session_id='receiver', model_window=20000)
        other = dict(session, target_project_id='other')
        foreign = continuity.handle(self.store, 'memory.recall', other)
        self.assertIn('other milestone', foreign['rendered_context'])
        local = continuity.handle(self.store, 'memory.restore', dict(session, current_tokens=100))
        self.assertIn('home milestone', local['rendered_context'])
        charged = foreign['consumption']['total_tokens'] + local['consumption']['total_tokens']
        for request in (session, other):
            repeated = continuity.handle(self.store, 'memory.recall', request)
            self.assertEqual(repeated['recalled_count'], 0)
            self.assertEqual(repeated['budgets']['budgeted_occupancy_tokens'], 10000 + charged)

        second = dict(session, harness_session_id='second-receiver')
        self.assertIn('home milestone', continuity.handle(self.store, 'memory.recall', second)['rendered_context'])
        remote = continuity.handle(self.store, 'memory.recall', dict(second, target_project_id='other'))
        self.assertIn('other milestone', remote['rendered_context'])

    def test_nothing_missing_restores_nothing(self) -> None:
        args = {'project_id': 'proj-1', 'harness': 'omp', 'harness_session_id': 'fresh', 'model_window': 200_000,
                'current_tokens': 0, 'offline': True}
        first = continuity.handle(self.store, 'memory.restore', args)
        self.assertIn('Historical turn 11', first['rendered_context'])
        self.assertNotIn('Historical turn 3 ', first['rendered_context'])  # Superseded.
        again = continuity.handle(self.store, 'memory.restore', args)
        self.assertEqual((again['rendered_context'], again['delivery_status'], again['reason']), ('', 'skipped', 'nothing_missing'))
        # A compaction dropped what was restored earlier, so the memory is needed once more.
        compacted = continuity.handle(self.store, 'memory.restore', dict(args, context_id='c1'))
        self.assertIn('staged canary', compacted['rendered_context'])

        status = continuity.handle(self.store, 'memory.status', dict(args, include_content=True))
        self.assertTrue(status['states']['offline'])
        self.assertTrue(status['states']['stale'])
        receipt = status['automatic_restores'][0]
        self.assertEqual((receipt['content_policy'], receipt['content_digest']), ('proof_digest_only', first['content_digest']))
        self.assertNotIn('rendered_context', receipt)


class TestNativeHookAdaptersInSyntheticProfiles(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = _make_store(self.root)
        self.profile = self.root / 'synthetic_profile'
        self.profile.mkdir()

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_render_and_validate_omp_and_agy_adapters_and_capabilities(self) -> None:
        # Validate shipped agy_hooks.json template.
        shipped = json.loads((adapters.hooks_dir() / 'agy_hooks.json').read_text(encoding='utf-8'))
        self.assertEqual(adapters.validate_agy_hooks_doc(shipped), [])

        pid = str(uuid4())
        # Render into isolated synthetic profile (never live home!) with explicit root and UUID.
        omp_ext = self.profile / adapters.HARNESS_ADAPTER_PATHS['omp']['extension']
        omp_ext.parent.mkdir(parents=True, exist_ok=True)
        rendered_omp = adapters.render_omp_extension('/usr/local/bin/maven', self.store.root, pid)
        self.assertIn("'--root'", rendered_omp)
        self.assertTrue(adapters.valid_omp_command_dispatch(rendered_omp))
        self.assertFalse(adapters.valid_omp_command_dispatch(rendered_omp + '\npi.sendUserMessage(history);'))
        self.assertNotIn('MAVEN_CMD', rendered_omp)
        omp_ext.write_text(rendered_omp, encoding='utf-8')

        # Reject non-UUID project_id or whitespace in executable path.
        with self.assertRaises(ValueError):
            adapters.render_omp_extension('/usr/local/bin/maven', self.store.root, 'not-a-uuid')
        with self.assertRaises(ValueError):
            adapters.render_omp_extension('python3 -m tools.maven.cli', self.store.root, pid)

        agy_hooks = self.profile / adapters.HARNESS_ADAPTER_PATHS['agy']['hooks']
        agy_hooks.parent.mkdir(parents=True, exist_ok=True)
        rendered_hooks = adapters.render_agy_hooks(
            ['python3', '-B', '-m', 'tools.maven.hooks.agy_hook_runner'],
            root_path=self.store.root,
            project_id=pid,
        )
        self.assertEqual(adapters.validate_agy_hooks_doc(rendered_hooks), [])
        agy_hooks.write_text(json.dumps(rendered_hooks, indent=2), encoding='utf-8')

        caps = continuity.handle(self.store, 'memory.capabilities', {'profile_root': str(self.profile)})
        for h in ('omp', 'agy'):
            info = caps['capabilities'][h]
            self.assertTrue(info['profile']['adapter_present'])
            self.assertTrue(info['profile']['adapter_valid'])
            # Synthetic adapter checks MUST NOT claim native build proof.
            self.assertFalse(info['native_build_verified'])
            self.assertEqual(info['verification_state'], 'unverified_native_build')

    def test_omp_extension_budgets_native_breakdown_and_pending_prompt_without_a_server(self) -> None:
        import subprocess
        import sys

        pid = str(uuid4())
        Runtime(self.store.root).dispatch('project.save', {
            'project_id': pid, 'id': pid, 'data': {'title': 'Synthetic budget test', 'state': 'active'},
            'request_id': f'proj-{pid[:8]}',
        })
        continuity.handle(self.store, 'turn.append', {
            'project_id': pid, 'role': 'owner', 'content': 'Choose staged delivery.',
        })
        # Run the real local dispatcher in a child process, without starting a socket or a native app.
        runner = self.profile / 'dispatch'
        runner.write_text(
            f'#!{sys.executable} -B\n'
            'import json, sys\nfrom pathlib import Path\nfrom tools.maven.runtime import Runtime\n'
            'print(json.dumps(Runtime(Path(sys.argv[2])).dispatch(sys.argv[4], json.load(sys.stdin))))\n',
            encoding='utf-8',
        )
        runner.chmod(0o700)
        extension = self.profile / 'continuity.mjs'
        extension.write_text(adapters.render_omp_extension(runner, self.store.root, pid), encoding='utf-8')
        driver = '''
import ext from './continuity.mjs';
const handlers = new Map(), commands = new Map();
ext({
  on: (name, fn) => handlers.set(name, fn),
  registerCommand: (name, spec) => commands.set(name, spec),
  getActiveTools: () => ['read'],
  getAllTools: () => [{name: 'read', description: 'a'.repeat(6000)}, {name: 'off', description: 'b'.repeat(40000)}],
});
const before = handlers.get('before_agent_start');
const session = id => ({sessionManager: {getSessionId: () => id}, model: {contextWindow: 8192}});
const full = await before({}, {...session('full'), getContextUsage: () => ({tokens: 0}),
  getContextBreakdown: async () => ({contextWindow: 8192, usedTokens: 11746, freeTokens: 0})});
const unknown = await before({systemPrompt: 'x'.repeat(15000)}, {...session('unknown'),
  getContextBreakdown: async () => { throw new Error('no metrics'); }});
const usable = await before({prompt: 'What did we decide?'}, {...session('usable'),
  getContextUsage: () => ({contextWindow: 8192, tokens: 2300})});
const recall = session('recall');
recall.getContextBreakdown = async () => ({usedTokens: 4900, thresholdTokens: 5200, freeTokens: 300});
await commands.get('recall').handler('full', recall);
const blocked = await before({prompt: 'x'.repeat(1200)}, recall);
await commands.get('recall').handler('full', recall);
const allowed = await before({prompt: 'Why?'}, recall);
console.log(JSON.stringify({full, unknown, usable, blocked, allowed}));
'''
        env = {k: v for k, v in os.environ.items() if k not in ('MAVEN_PROJECT_ID', 'MAVEN_ROOT')}
        env['PYTHONPATH'] = os.pathsep.join([str(Path(__file__).resolve().parents[1]), env.get('PYTHONPATH', '')])
        result = subprocess.run(['node', '--input-type=module'], input=driver, cwd=self.profile, env=env,
                                text=True, capture_output=True, check=True)
        output = json.loads(result.stdout)
        for key in ('full', 'unknown', 'blocked'):
            self.assertNotIn(key, output)
        for key in ('usable', 'allowed'):
            self.assertIn('Choose staged delivery.', output[key]['message']['content'])
            self.assertEqual((output[key]['message']['customType'], output[key]['message']['attribution']), ('maven.restore', 'agent'))
        for sid, expected in (('full', 11746), ('unknown', None), ('usable', 2300)):
            receipt = continuity.handle(self.store, 'memory.status', {
                'project_id': pid, 'harness_session_id': sid,
            })['latest_delivery']
            self.assertEqual(receipt['model_window'], 8192)
            self.assertEqual(receipt['current_tokens'], expected)

    def test_live_service_agy_and_omp_hooks_strict_uuid_and_delivery_evidence(self) -> None:
        import subprocess
        import sys
        import threading

        # Start an actual local MAVEN Unix-socket service on a short isolated temp path,
        # auditing every op actually dispatched over the service API!
        svc_dir = Path(tempfile.mkdtemp(prefix='hv-'))
        os.chmod(svc_dir, 0o700)
        rt = Runtime(svc_dir)
        audited_ops: list[str] = []
        orig_dispatch = rt.dispatch

        def _audit_dispatch(op: str, args: dict, *, channel: str = 'local') -> dict:
            audited_ops.append(op)
            return orig_dispatch(op, args, channel=channel)

        rt.dispatch = _audit_dispatch  # type: ignore[method-assign]
        ready = threading.Event()
        srv_thread = threading.Thread(
            target=service.serve, args=(rt,), kwargs={'ready': lambda _: ready.set()}, daemon=True
        )
        srv_thread.start()
        self.assertTrue(ready.wait(timeout=5))
        try:
            # Pre-create a synthetic folderless project via service.request.
            pid = _create_folderless_project(svc_dir, 'Synthetic Continuity Project')

            # Seed one turn via service-permitted turn.capture under native sessions/ path.
            omp_sessions = self.profile / '.omp' / 'agent' / 'sessions'
            omp_sessions.mkdir(parents=True, exist_ok=True)
            seed_log = omp_sessions / 'seed-omp.jsonl'
            seed_log.write_text(_omp_log('omp-seed', 'Remember decision X for project.'), encoding='utf-8')
            service.request(svc_dir, 'turn.capture', {
                'project_id': pid,
                'harness': 'omp',
                'harness_session_id': 'omp-seed',
                'transcript_path': str(seed_log),
            })
            _captured(svc_dir, pid, 'omp-seed')

            # 1. AGY hook runner subprocess talks strictly via service.request(root, op, args).
            art_dir = self.profile / 'sub_art'
            art_dir.mkdir(exist_ok=True)
            agy_logs = self.profile / '.gemini' / 'antigravity-cli' / 'brain' / 'conv-svc-1' / '.system_generated' / 'logs'
            agy_logs.mkdir(parents=True, exist_ok=True)
            agy_log = agy_logs / 'transcript.jsonl'
            start_payload = {
                'hookEventName': 'SessionStart',
                'conversationId': 'conv-svc-1',
                'workspacePaths': ['/tmp/not-a-project-id'],
                'transcriptPath': str(agy_log),
                'artifactDirectoryPath': str(art_dir),
                'modelName': 'model-200k',
                'cwd': '/tmp/not-a-project-id',
            }

            # Without explicit canonical UUID, AGY runner MUST fail open (never infer from cwd/default).
            no_id = subprocess.run(
                [sys.executable, '-B', '-m', 'tools.maven.hooks.agy_hook_runner', '--root', str(svc_dir)],
                input=json.dumps(start_payload),
                text=True,
                capture_output=True,
                env={k: v for k, v in os.environ.items() if k not in ('MAVEN_PROJECT_ID', 'MAVEN_ROOT')},
                check=True,
            )
            self.assertEqual(json.loads(no_id.stdout), {})

            # With explicit --root and canonical --project-id UUID, AGY runner calls service.request.
            audited_ops.clear()
            p1 = subprocess.run(
                [sys.executable, '-B', '-m', 'tools.maven.hooks.agy_hook_runner', '--root', str(svc_dir), '--project-id', pid],
                input=json.dumps(start_payload),
                text=True,
                capture_output=True,
                env={k: v for k, v in os.environ.items() if k not in ('MAVEN_PROJECT_ID', 'MAVEN_ROOT')},
                check=True,
            )
            out1 = json.loads(p1.stdout)
            self.assertIn('injectSteps', out1)
            self.assertIn('memory.restore', audited_ops)
            did = out1['injectSteps'][0]['systemMessage']['metadata']['maven_delivery_id']

            # Verify AGY hook state file stores ONLY proof markers, never rendered bodies.
            state_text = (art_dir / 'scratch' / '.maven_agy_hook_state.json').read_text(encoding='utf-8')
            self.assertNotIn('Remember decision X', state_text)

            # Without a transcript there is no proof, so the delivery is never 'loaded'.
            p2 = subprocess.run(
                [sys.executable, '-B', '-m', 'tools.maven.hooks.agy_hook_runner', '--root', str(svc_dir), '--project-id', pid],
                input=json.dumps({**start_payload, 'hookEventName': 'PostInvocation'}),
                text=True,
                capture_output=True,
                env={k: v for k, v in os.environ.items() if k not in ('MAVEN_PROJECT_ID', 'MAVEN_ROOT')},
                check=True,
            )
            self.assertEqual(json.loads(p2.stdout), {})
            st_agy = service.request(svc_dir, 'memory.status', {
                'project_id': pid,
                'harness': 'agy',
                'harness_session_id': 'conv-svc-1',
                'delivery_id': did,
            })
            self.assertEqual(st_agy['latest_delivery']['status'], 'partial')

            # 2. Rendered OMP extension executed in Node against real `maven --root PATH call OP`.
            audited_ops.clear()
            maven_wrapper = self.profile / 'maven'
            maven_wrapper.write_text(
                f'#!/bin/sh\nexec "{sys.executable}" -B -m tools.maven.cli "$@"\n',
                encoding='utf-8',
            )
            os.chmod(maven_wrapper, 0o700)
            omp_ext_file = self.profile / 'omp_ext_live.mjs'
            omp_ext_file.write_text(adapters.render_omp_extension(maven_wrapper, svc_dir, pid), encoding='utf-8')
            omp_transcript = omp_sessions / 'omp-live.jsonl'
            node_driver = self.profile / 'drive_omp.mjs'
            node_driver.write_text(
                f'''
import fs from 'node:fs';
import ext from {json.dumps(str(omp_ext_file))};

const handlers = new Map();
const commands = new Map();
let userMessageCalled = false;
const pi = {{
  on(name, fn) {{ handlers.set(name, fn); }},
  registerCommand(name, spec) {{ commands.set(name, spec); }},
  sendUserMessage() {{ userMessageCalled = true; throw new Error('sendUserMessage forbidden for recall'); }},
}};
ext(pi);
const ctx = {{
  cwd: '/tmp/unrelated',
  model: {{ contextWindow: 200000 }},
  sessionManager: {{
    getSessionId: () => 'omp-node-1',
    getSessionFile: () => {json.dumps(str(omp_transcript))},
    getContextUsage: () => ({{ usedTokens: 1000 }}),
  }},
  ui: {{ notify() {{}} }},
}};
await handlers.get('session_start')({{}}, ctx);
const injected = await handlers.get('before_agent_start')({{}}, ctx);
// Write the transcript WITHOUT the delivery first -> never loaded.
fs.writeFileSync({json.dumps(str(omp_transcript))}, {json.dumps(_omp_log('omp-node-1', 'hello'))});
await handlers.get('agent_end')({{}}, ctx);

// Now write the restore into the transcript, as OMP does -> the service confirms it.
fs.appendFileSync({json.dumps(str(omp_transcript))}, JSON.stringify({{id:'sys1',type:'custom_message',...injected.message}}) + '\\n');
await handlers.get('agent_end')({{}}, ctx);

// Trigger /recall: must NOT call sendUserMessage; stages for next before_agent_start. It adds nothing already here.
await commands.get('recall').handler('decision X', ctx);
const recallInjected = await handlers.get('before_agent_start')({{}}, ctx);
console.log(JSON.stringify({{ injected: !!injected?.message, recallInjected: !!recallInjected?.message, userMessageCalled }}));
''',
                encoding='utf-8',
            )
            node_env = {k: v for k, v in os.environ.items() if k not in ('MAVEN_PROJECT_ID', 'MAVEN_ROOT')}
            p_node = subprocess.run(['node', str(node_driver)], capture_output=True, text=True, env=node_env, check=True)
            node_res = json.loads(p_node.stdout.strip())
            self.assertTrue(node_res['injected'])
            self.assertFalse(node_res['recallInjected'])
            self.assertFalse(node_res['userMessageCalled'])
            # Audit: OMP extension actually invoked the local Unix-socket service API!
            self.assertIn('memory.restore', audited_ops)
            self.assertIn('memory.recall', audited_ops)
            self.assertIn('turn.capture', audited_ops)

            _captured(svc_dir, pid, 'omp-node-1')
            st_omp = service.request(svc_dir, 'memory.status', {
                'project_id': pid,
                'harness': 'omp',
                'harness_session_id': 'omp-node-1',
            })
            self.assertEqual([r['status'] for r in st_omp['automatic_restores']], ['loaded'])
            self.assertEqual(st_omp['explicit_recalls'][0]['delivered_tokens'], 0)
        finally:
            rt.stop.set()
            srv_thread.join(timeout=3)
            import shutil
            shutil.rmtree(svc_dir, ignore_errors=True)

    def test_projection_epoch_invalidation_and_proof_only_storage(self) -> None:
        from tools.maven.peer_revision import digest as rev_digest

        pid = str(uuid4())
        t1 = continuity.handle(self.store, 'turn.append', {
            'project_id': pid,
            'role': 'owner',
            'content': 'Sensitive planning note before policy change.',
            'source_id': 'src-keep',
        })
        m1 = continuity.handle(self.store, 'memory.put', {
            'project_id': pid,
            'category': 'decision',
            'content': 'Keep proof markers only in local delivery table.',
            'authority': 'owner',
        })

        epoch0 = self.store.projection_epoch()
        r0 = continuity.handle(self.store, 'memory.restore', {
            'project_id': pid,
            'harness': 'omp',
            'harness_session_id': 'omp-ep',
            'model_window': 200_000,
            'current_tokens': 0,
        })
        self.assertEqual(r0['projection_epoch'], epoch0)
        self.assertEqual(r0['exchange_turn_ids'], [t1['turn']['turn_id']])
        self.assertEqual(r0['working_memory_ids'], [m1['item']['memory_id']])

        # Confirm SQLite NEVER stored rendered_context body text — only proof markers & content_digest!
        raw_row = self.store.db.execute(
            'SELECT rendered_context, content_digest, projection_epoch FROM hm_continuity_deliveries WHERE delivery_id = ?',
            (r0['delivery_id'],),
        ).fetchone()
        self.assertEqual(raw_row['rendered_context'], '')
        self.assertEqual(raw_row['content_digest'], r0['content_digest'])
        self.assertEqual(raw_row['projection_epoch'], epoch0)

        # Advance projection_epoch via a device revocation control!
        rev_tag = rev_digest(['device', 'revoked-peer-device'])
        self.store.apply_controls([{'origin': self.store.device_id, 'tag': rev_tag, 'deny': ['*'], 'revocation': True}])
        epoch1 = self.store.projection_epoch()
        self.assertGreater(epoch1, epoch0)

        # Transcript proof of an older-epoch delivery is rejected and scrubs included IDs!
        continuity.settle_delivery(self.store, r0['delivery_id'], loaded=True)

        # memory.status sweeps stale rows: status invalidated, included IDs scrubbed, proof digest retained!
        st = continuity.handle(self.store, 'memory.status', {
            'project_id': pid,
            'harness': 'omp',
            'harness_session_id': 'omp-ep',
        })
        self.assertEqual(st['projection_epoch'], epoch1)
        self.assertTrue(st['states']['stale_policy'])
        self.assertTrue(st['states']['invalidated'])
        old_del = st['automatic_restores'][0]
        self.assertEqual(old_del['included_turn_ids'], [])
        self.assertEqual(old_del['included_memory_ids'], [])
        self.assertEqual(old_del['content_digest'], r0['content_digest'])

        # Subsequent restore at epoch1 does NOT skip turns from the invalidated epoch0 row!
        r1 = continuity.handle(self.store, 'memory.restore', {
            'project_id': pid,
            'harness': 'omp',
            'harness_session_id': 'omp-ep',
            'model_window': 200_000,
            'current_tokens': 0,
        })
        self.assertEqual(r1['projection_epoch'], epoch1)
        self.assertEqual(r1['exchange_turn_ids'], [t1['turn']['turn_id']])

    def test_post_build_fresh_policy_check_rejects_mid_build_epoch_change(self) -> None:
        pid = str(uuid4())
        continuity.handle(self.store, 'turn.append', {
            'project_id': pid,
            'role': 'owner',
            'content': 'Turn subject to mid-build epoch race.',
        })
        continuity.handle(self.store, 'memory.put', {
            'project_id': pid,
            'category': 'decision',
            'content': 'Decision subject to mid-build epoch race.',
            'authority': 'owner',
        })

        # Simulate projection_epoch advancing between initial check and post-build check.
        orig_epoch = self.store.projection_epoch
        state = {'n': 0, 'trip_at': 4}

        def _racy_epoch() -> int:
            state['n'] += 1
            base = orig_epoch()
            return base if state['n'] < state['trip_at'] else base + 1

        self.store.projection_epoch = _racy_epoch  # type: ignore[method-assign]
        try:
            state.update(n=0, trip_at=4)
            with self.assertRaises(ValueError):
                continuity.handle(self.store, 'memory.restore', {
                    'project_id': pid,
                    'harness': 'omp',
                    'harness_session_id': 'omp-race',
                    'model_window': 200_000,
                    'current_tokens': 0,
                })
            # Ensure no delivery receipt was persisted when post-build check failed.
            rows = self.store.db.execute(
                "SELECT * FROM hm_continuity_deliveries WHERE harness_session_id = 'omp-race'"
            ).fetchall()
            self.assertEqual(rows, [])

            state.update(n=0, trip_at=4)
            with self.assertRaises(ValueError):
                continuity.handle(self.store, 'memory.recall', {
                    'project_id': pid,
                    'harness': 'omp',
                    'harness_session_id': 'omp-race2',
                    'model_window': 200_000,
                    'current_tokens': 0,
                })

        finally:
            self.store.projection_epoch = orig_epoch  # type: ignore[method-assign]

    def test_transcript_path_denies_symlinks_and_arbitrary_paths(self) -> None:
        pid = str(uuid4())
        # Create valid target file and bad/symlink/hardlink/arbitrary paths.
        omp_sessions = self.profile / '.omp' / 'agent' / 'sessions'
        omp_sessions.mkdir(parents=True, exist_ok=True)
        real_omp = omp_sessions / 'real.jsonl'
        real_omp.write_text(json.dumps({'id': '1', 'type': 'message', 'message': {'role': 'user', 'content': 'hi'}}) + '\n', encoding='utf-8')

        # 1. Symlinked OMP transcript file.
        sym_omp = omp_sessions / 'symlink.jsonl'
        sym_omp.symlink_to(real_omp)
        # 2. Symlinked ancestor directory.
        sym_dir = self.profile / 'sym_sessions_parent'
        sym_dir.symlink_to(self.profile / '.omp' / 'agent')
        sym_parent_file = sym_dir / 'sessions' / 'real.jsonl'
        # 3. Arbitrary non-transcript paths (not under sessions/, wrong extension, /etc/hosts).
        arb_txt = omp_sessions / 'notes.txt'
        arb_txt.write_text('not a transcript\n', encoding='utf-8')
        arb_jsonl = self.profile / 'random.jsonl'
        arb_jsonl.write_text('{}\n', encoding='utf-8')
        # 4. Hardlinked file (nlink == 2).
        hard_omp = omp_sessions / 'hardlink.jsonl'
        os.link(real_omp, hard_omp)

        for bad_omp in (str(sym_omp), str(sym_parent_file), str(arb_txt), str(arb_jsonl), str(hard_omp), '/etc/hosts', 'relative/sessions/a.jsonl', str(omp_sessions)):
            with self.assertRaises(ValueError, msg=f'Should reject OMP path: {bad_omp}'):
                continuity.handle(self.store, 'turn.capture', {
                    'project_id': pid,
                    'harness': 'omp',
                    'harness_session_id': 's-bad',
                    'transcript_path': bad_omp,
                })

        # AGY bad paths: symlinked transcript, wrong filename, missing .system_generated/logs trail.
        agy_logs = self.profile / '.gemini' / 'antigravity-cli' / 'brain' / 'c1' / '.system_generated' / 'logs'
        agy_logs.mkdir(parents=True, exist_ok=True)
        real_agy = agy_logs / 'transcript.jsonl'
        real_agy.write_text(json.dumps({'stepIdx': 1, 'type': 'userMessage', 'userMessage': 'hi'}) + '\n', encoding='utf-8')
        wrong_name = agy_logs / 'other.jsonl'
        wrong_name.write_text('{}\n', encoding='utf-8')
        sym_agy_dir = self.profile / 'evil_agy' / '.system_generated' / 'logs'
        sym_agy_dir.mkdir(parents=True, exist_ok=True)
        sym_agy = sym_agy_dir / 'transcript.jsonl'
        sym_agy.symlink_to(real_agy)

        sym_full = sym_agy_dir / 'transcript_full.jsonl'
        sym_full.symlink_to(real_agy)
        for bad_agy in (str(sym_agy), str(sym_full), str(wrong_name), str(arb_jsonl), '/etc/passwd'):
            with self.assertRaises(ValueError, msg=f'Should reject AGY path: {bad_agy}'):
                continuity.handle(self.store, 'turn.capture', {
                    'project_id': pid,
                    'harness': 'agy',
                    'harness_session_id': 'a-bad',
                    'transcript_path': bad_agy,
                })

        # AGY hook runner denies a symlinked transcriptPath, so it can never confirm a delivery.
        continuity.handle(self.store, 'memory.put', {'project_id': pid, 'category': 'goal', 'content': 'Ship it.'})
        art_dir = self.profile / 'sym_art'
        art_dir.mkdir()
        requester = lambda op, args: continuity.handle(self.store, op, args)
        start = agy_hook_runner.process_hook_event(
            requester,
            {
                'hookEventName': 'SessionStart',
                'conversationId': 'conv-sym',
                'transcriptPath': str(sym_agy),
                'artifactDirectoryPath': str(art_dir),
                'modelName': 'model-200k',
            },
            project_id=pid,
            runtime_root=self.store.root,
        )
        did = start['injectSteps'][0]['systemMessage']['metadata']['maven_delivery_id']
        agy_hook_runner.process_hook_event(
            requester,
            {
                'hookEventName': 'PostInvocation',
                'conversationId': 'conv-sym',
                'transcriptPath': str(sym_agy),
                'artifactDirectoryPath': str(art_dir),
                'modelName': 'model-200k',
            },
            project_id=pid,
            runtime_root=self.store.root,
        )
        st = continuity.handle(self.store, 'memory.status', {
            'project_id': pid,
            'harness': 'agy',
            'harness_session_id': 'conv-sym',
            'delivery_id': did,
        })
        self.assertEqual(st['latest_delivery']['status'], 'partial')
        self.assertEqual(st['capture'], [])

    def test_model_policy_enforcement_mixed_scope_and_stale_policy_rejection(self) -> None:
        pid = str(uuid4())
        # Create allowed turn + restricted-source turn + derived memory item with mixed _scope.
        t_ok = continuity.handle(self.store, 'turn.append', {
            'project_id': pid,
            'role': 'owner',
            'content': 'Publicly discussable architecture goal.',
            'source_id': 'src-open',
        })
        t_secret_src = continuity.handle(self.store, 'turn.append', {
            'project_id': pid,
            'role': 'owner',
            'content': 'Confidential client detail from restricted mailbox.',
            'source_id': 'src-restricted',
        })
        # Working memory derived from BOTH open and restricted turns carries mixed _scope!
        continuity.handle(self.store, 'memory.put', {
            'project_id': pid,
            'category': 'decision',
            'content': 'Combined summary referencing confidential source.',
            'source_turn_ids': [t_ok['turn']['turn_id'], t_secret_src['turn']['turn_id']],
            'authority': 'owner',
        })

        # Restrict src-restricted from destination='model'.
        self.store.restrict('source', 'src-restricted', destinations=['model'])

        # Restore withholds BOTH the restricted turn AND the mixed-_scope derived working memory item!
        r1 = continuity.handle(self.store, 'memory.restore', {
            'project_id': pid,
            'harness': 'omp',
            'harness_session_id': 'omp-pol',
            'model_window': 200_000,
            'current_tokens': 0,
        })
        self.assertEqual(r1['exchange_turn_ids'], [t_ok['turn']['turn_id']])
        self.assertEqual(r1['working_memory_ids'], [])
        self.assertNotIn('Confidential client detail', r1['rendered_context'])
        self.assertNotIn('Combined summary', r1['rendered_context'])

        # Recall also withholds restricted turns and rejects stale policy digest.
        old_digest = r1['policy_digest']
        self.store.restrict('source', 'src-another', destinations=['model'])
        with self.assertRaises(ValueError):
            continuity.handle(self.store, 'memory.recall', {
                'project_id': pid,
                'harness': 'omp',
                'harness_session_id': 'omp-pol',
                'model_window': 200_000,
                'current_tokens': 0,
                'expected_policy_digest': old_digest,
            })

        # Proof of a delivery prepared under a stale policy is rejected and flagged stale!
        continuity.settle_delivery(self.store, r1['delivery_id'], loaded=True)
        st = continuity.handle(self.store, 'memory.status', {
            'project_id': pid,
            'harness': 'omp',
            'harness_session_id': 'omp-pol',
            'delivery_id': r1['delivery_id'],
        })
        self.assertTrue(st['states']['stale_policy'])

        # Denying the project itself for destination='model' blocks restore, recall, and capture.
        self.store.restrict('project', pid, destinations=['model'])
        for op, payload in (
            ('memory.restore', {'project_id': pid, 'harness': 'omp', 'harness_session_id': 's', 'model_window': 200_000}),
            ('memory.recall', {'project_id': pid, 'harness': 'omp', 'harness_session_id': 's', 'model_window': 200_000}),
            ('turn.capture', {'project_id': pid, 'harness': 'omp', 'harness_session_id': 's', 'transcript_path': '/x/sessions/s.jsonl'}),
        ):
            with self.assertRaises(ValueError):
                continuity.handle(self.store, op, payload)

    def test_peer_replication_keeps_local_receipts_separate(self) -> None:
        # Seed a turn on peer A and replicate ONLY via Store records to peer B.
        continuity.handle(self.store, 'turn.append', {
            'project_id': 'proj-rep',
            'workstream_id': 'ws-1',
            'harness': 'omp',
            'harness_session_id': 'omp-a',
            'native_turn_id': 'r1',
            'role': 'owner',
            'content': 'Confirm peer replication preserves sanitized turns.',
        })
        continuity.handle(self.store, 'memory.put', {
            'project_id': 'proj-rep',
            'workstream_id': 'ws-1',
            'category': 'decision',
            'content': 'Replicate domain records via Store.put only.',
            'authority': 'owner',
        })
        continuity.handle(self.store, 'memory.restore', {
            'project_id': 'proj-rep',
            'harness': 'omp',
            'harness_session_id': 'omp-a',
            'model_window': 200_000,
            'current_tokens': 0,
        })

        peer_b = _make_store(self.root, 'peer_b')
        try:
            peer_b.restore_records(self.store.export_records())
            turns_b = continuity.handle(peer_b, 'turn.list', {'project_id': 'proj-rep'})
            self.assertEqual(turns_b['total'], 1)
            mem_b = continuity.handle(peer_b, 'memory.list', {'project_id': 'proj-rep'})
            self.assertEqual(mem_b['total'], 1)
            st_b = continuity.handle(peer_b, 'memory.status', {'project_id': 'proj-rep'})
            self.assertEqual(st_b['automatic_restores'], [])
            json.dumps(st_b, allow_nan=False)
        finally:
            peer_b.close()

    def test_workspace_scoped_omp_and_agy_hooks_resolve_per_project_without_global_pin(self) -> None:
        import shutil
        import subprocess
        import sys
        import threading

        svc_dir = Path(tempfile.mkdtemp(prefix='hv-ws-'))
        os.chmod(svc_dir, 0o700)
        work_base = Path(tempfile.mkdtemp(prefix='hv-dirs-')).resolve()
        os.chmod(work_base, 0o700)
        ws_a = work_base / 'alpha-proj'
        ws_b = work_base / 'beta-proj'
        ws_unbound = work_base / 'unbound-proj'
        ws_a_nested = ws_a / 'src' / 'pkg'
        for d in (ws_a_nested, ws_b, ws_unbound):
            d.mkdir(parents=True, mode=0o700)

        rt = Runtime(svc_dir)
        ready = threading.Event()
        srv_thread = threading.Thread(
            target=service.serve, args=(rt,), kwargs={'ready': lambda _: ready.set()}, daemon=True
        )
        srv_thread.start()
        self.assertTrue(ready.wait(timeout=5))
        try:
            pid_a = _create_folderless_project(svc_dir, 'Workspace Alpha')
            pid_b = _create_folderless_project(svc_dir, 'Workspace Beta')

            for pid, wid, wdir in ((pid_a, 'ws-a', ws_a), (pid_b, 'ws-b', ws_b)):
                args = {
                    'project_id': pid,
                    'id': wid,
                    'request_id': f'bind-{wid}',
                    'data': {'device_id': rt.device, 'path': str(wdir.resolve())},
                }
                prev = rt.dispatch('workspace.preview', args)['preview']
                rt.dispatch('workspace.save', {**args, 'preview': prev}, channel='owner')

            # Alpha predates disk renumbering. Beta uses the current stamp.
            with closing(Store(svc_dir)) as store:
                row = store.get(pid_a, 'workspace', 'ws-a')
                store.put(pid_a, 'workspace', 'ws-a', dict(row['data'], device=ws_a.stat().st_dev + 1),
                          expected=row['revision'], request_id='historical-alpha')

            # Seed distinct turns into Alpha and Beta.
            omp_sessions = self.profile / '.omp' / 'agent' / 'sessions'
            omp_sessions.mkdir(parents=True, exist_ok=True)
            log_a = omp_sessions / 'seed-a.jsonl'
            log_b = omp_sessions / 'seed-b.jsonl'
            log_a.write_text(_omp_log('sa', 'ALPHA_ONLY_FACT'), encoding='utf-8')
            log_b.write_text(_omp_log('sb', 'BETA_ONLY_FACT'), encoding='utf-8')
            service.request(svc_dir, 'turn.capture', {'project_id': pid_a, 'harness': 'omp', 'harness_session_id': 'sa', 'transcript_path': str(log_a)})
            service.request(svc_dir, 'turn.capture', {'project_id': pid_b, 'harness': 'omp', 'harness_session_id': 'sb', 'transcript_path': str(log_b)})
            _captured(svc_dir, pid_a, 'sa')
            _captured(svc_dir, pid_b, 'sb')

            clean_env = {k: v for k, v in os.environ.items() if k not in ('MAVEN_PROJECT_ID', 'MAVEN_ROOT')}
            repo_root = str(Path(__file__).resolve().parents[1])
            inherited = [p for p in clean_env.get('PYTHONPATH', '').split(os.pathsep) if p]
            if repo_root not in inherited:
                inherited.insert(0, repo_root)
            clean_env['PYTHONPATH'] = os.pathsep.join(inherited)

            # 1. Single global AGY --workspace-scoped hook resolves Alpha (nested), Beta, and no-ops on unbound!
            art_dir = self.profile / 'ws_agy_art'
            art_dir.mkdir(exist_ok=True)
            def run_agy(conv_id: str, cwd: Path, extra_env: dict[str, str] | None = None) -> dict:
                env = dict(clean_env)
                if extra_env:
                    env.update(extra_env)
                p = subprocess.run(
                    [sys.executable, '-B', '-m', 'tools.maven.hooks.agy_hook_runner', '--root', str(svc_dir), '--workspace-scoped'],
                    input=json.dumps({
                        'hookEventName': 'SessionStart',
                        'conversationId': conv_id,
                        'cwd': str(cwd),
                        'workspacePaths': [str(cwd)],
                        'artifactDirectoryPath': str(art_dir),
                        'modelName': 'model-200k',
                        'currentTokens': 0,
                    }),
                    text=True,
                    capture_output=True,
                    env=env,
                    check=True,
                )
                return json.loads(p.stdout)

            out_a = run_agy('conv-a', ws_a_nested)
            self.assertIn('ALPHA_ONLY_FACT', out_a['injectSteps'][0]['systemMessage']['systemMessage'])
            self.assertNotIn('BETA_ONLY_FACT', out_a['injectSteps'][0]['systemMessage']['systemMessage'])

            out_b = run_agy('conv-b', ws_b)
            self.assertIn('BETA_ONLY_FACT', out_b['injectSteps'][0]['systemMessage']['systemMessage'])
            self.assertNotIn('ALPHA_ONLY_FACT', out_b['injectSteps'][0]['systemMessage']['systemMessage'])

            # Unbound directory fails closed (no-op, never guesses or pins a default).
            self.assertEqual(run_agy('conv-u', ws_unbound), {})

            # Conflicting MAVEN_PROJECT_ID inside ws_a fails closed (never leaks Project B into Alpha!).
            self.assertEqual(run_agy('conv-mismatch', ws_a, extra_env={'MAVEN_PROJECT_ID': pid_b}), {})

            # 2. Single global OMP workspace-scoped extension resolves Alpha, Beta, and no-ops on unbound!
            maven_wrapper = self.profile / 'maven-ws'
            maven_wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" -B -m tools.maven.cli "$@"\n', encoding='utf-8')
            os.chmod(maven_wrapper, 0o700)
            omp_ext = self.profile / 'omp_ws_ext.mjs'
            omp_ext.write_text(adapters.render_omp_extension(maven_wrapper, svc_dir, None, target_kind='workspace'), encoding='utf-8')
            driver = self.profile / 'drive_omp_ws.mjs'
            driver.write_text(
                f'''
import ext from {json.dumps(str(omp_ext))};
const handlers = new Map();
ext({{ on(n, fn) {{ handlers.set(n, fn); }}, registerCommand() {{}} }});
async function probe(sid, cwd) {{
  const ctx = {{
    cwd,
    model: {{ contextWindow: 200000 }},
    sessionManager: {{ getSessionId: () => sid, getSessionFile: () => null, getContextUsage: () => ({{ usedTokens: 0 }}) }},
    ui: {{ notify() {{}} }},
  }};
  return await handlers.get('before_agent_start')({{ prompt: 'hi' }}, ctx);
}}
const a = await probe('omp-ws-a', {json.dumps(str(ws_a_nested))});
const b = await probe('omp-ws-b', {json.dumps(str(ws_b))});
const u = await probe('omp-ws-u', {json.dumps(str(ws_unbound))});
console.log(JSON.stringify({{ a: a?.message.content || '', b: b?.message.content || '', u: u?.message.content || '' }}));
''',
                encoding='utf-8',
            )
            p_omp = subprocess.run(['node', str(driver)], capture_output=True, text=True, env=clean_env, check=True)
            omp_res = json.loads(p_omp.stdout.strip())
            self.assertIn('ALPHA_ONLY_FACT', omp_res['a'])
            self.assertNotIn('BETA_ONLY_FACT', omp_res['a'])
            self.assertIn('BETA_ONLY_FACT', omp_res['b'])
            self.assertNotIn('ALPHA_ONLY_FACT', omp_res['b'])
            self.assertEqual(omp_res['u'], '')
        finally:
            rt.stop.set()
            srv_thread.join(timeout=3)
            shutil.rmtree(svc_dir, ignore_errors=True)
            shutil.rmtree(work_base, ignore_errors=True)

    def test_unknown_operation_and_bad_args_rejected(self) -> None:
        with self.assertRaises(ValueError):
            continuity.handle(self.store, 'turn.nonexistent', {})
        with self.assertRaises(ValueError):
            continuity.handle(self.store, 'memory.restore', 'not-a-dict')  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            continuity.handle(self.store, 'memory.config', {'action': 'set', 'tier1_pct': 60, 'tier2_pct': 50})


if __name__ == '__main__':
    unittest.main()

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from uuid import uuid4

from tools.reconcile_local import LocalStore, StaleView
from tools.reconcile_records import brief_id, make_change, summarize, tombstone


def note(text, key=None, *, prior=None, reason="observed"):
    return make_change(prior, "entity", {"type": "observation", "name": text}, reason, record_id=key or str(uuid4()))


class LocalStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = str(uuid4())
        self.store = LocalStore(self.root, self.project)

    def test_plan_and_task_validate_as_one_transaction_but_erasure_is_never_blocked(self):
        task_id, plan_id = str(uuid4()), str(uuid4())
        plan = make_change(None, 'plan', {'task_id': task_id, 'state': 'approved', 'steps': ['Check the log'],
                                         'completion_check': 'The log shows completion'}, 'fixture', record_id=plan_id)
        task = make_change(None, 'task', {'title': 'Review the run', 'added_on': '2026-11-27', 'state': 'open'},
                           'fixture', record_id=task_id)
        def apply(*entries):
            return self.store.apply(list(entries), self.store.inventory()['token'], strict_current=True)
        replacement = make_change(task, 'entity', {'type': 'run', 'name': 'First run'}, 'reclassify', record_id=task_id)
        for invalid in ([plan], [replacement, plan]):
            with self.assertRaisesRegex(ValueError, 'task_id'):
                apply(*invalid)
            self.assertFalse(self.store.inventory()['items'])
        before = apply(plan, task)['token']
        with self.assertRaisesRegex(ValueError, 'task_id'):
            apply(replacement)
        self.assertEqual(self.store.lookup(task_id, before), task)
        after = apply(tombstone(task, record_id=task_id))['token']
        self.assertTrue(self.store.lookup(task_id, after)['record']['erased'])
        self.assertEqual(self.store.lookup(plan_id, after), plan)

    def test_scoped_inventory_filters_only_matching_current_records(self):
        task_id, other_task = str(uuid4()), str(uuid4())
        entries = []
        def add(kind, data, key=None):
            key = key or str(uuid4())
            entries.append(make_change(None, kind, data, 'fixture', record_id=key))
            return key
        for key in (task_id, other_task):
            add('task', {'title': 'Inspect', 'state': 'open', 'added_on': '2026-11-27'}, key)
        plans = [add('plan', {'task_id': key, 'steps': ['Check log'], 'state': 'proposed',
                              'completion_check': 'Log present'}) for key in (task_id, other_task)]
        devices = [add('entity', {'name': 'Alpha', 'type': t}) for t in ('workstation', 'project')]
        cards = [add('reference', {'state': s, 'name': 'Environment', 'read_when': 'On setup',
                                   'as_of': '2026-11-27', 'body': 'A scope.'}) for s in ('active', 'retired')]
        self.store.apply(entries, self.store.orient()['token'], strict_current=True)
        for kwargs, expected in [({'kind': 'task'}, [task_id, other_task]), ({'task_id': task_id}, plans[:1]),
                                 ({'entity_type': 'project'}, devices[1:]), ({'state': 'retired'}, cards[1:]),
                                 ({'kind': 'plan', 'task_id': str(uuid4())}, [])]:
            with self.subTest(kwargs=kwargs):
                self.assertCountEqual([item['id'] for item in self.store.inventory(**kwargs)['items']], expected)
        with self.assertRaisesRegex(ValueError, 'requires kind plan'):
            self.store.inventory(kind='entity', task_id=task_id)

    def test_offline_orientation_discovers_skills_not_procedures_or_link_content(self):
        first = self.store.orient()
        self.assertEqual(first, {"source": "local", "project_id": self.project, "token": first["token"],
                                 "brief_id": brief_id(self.project), "brief": None, "skills": []})
        path = self.root / "ops" / "SKILL.md"
        path.parent.mkdir()
        path.write_text("linked procedure text is never imported")
        link = make_change(None, "skill", {"name": "Ship", "when_to_use": "After approval", "path": "ops/SKILL.md"},
                           "described procedure", record_id=str(uuid4()))
        owned = make_change(None, "skill", {"name": "Check", "when_to_use": "After deploy", "steps": ["probe endpoint"],
                                           "verification": "Read response"}, "described check", record_id=str(uuid4()))
        brief = make_change(None, "brief", {"purpose": "Analytics", "current": "Built, not deployed",
                            "proposals": ["Database change"], "read_first": [{"link": "README.md", "answers": "Setup",
                            "status": "current"}], "approval_boundaries": "Deployment requires owner approval"},
                            "orient agents", record_id=first["brief_id"])
        saved = self.store.apply([owned, brief, link], first["token"])
        fresh = LocalStore(self.root, self.project)
        view = fresh.orient()
        self.assertEqual(view["token"], saved["token"])
        self.assertEqual(view["brief"], brief["record"])
        self.assertCountEqual(view["skills"], [{"id": v["record"]["id"], "name": v["record"]["data"]["name"],
                              "when_to_use": v["record"]["data"]["when_to_use"]} for v in [owned, link]])
        self.assertNotIn("probe endpoint", json.dumps(view))
        self.assertIn("probe endpoint", json.dumps(fresh.read([owned["record"]["id"]], saved["token"])))
        self.assertNotIn(b"linked procedure text", fresh.path.read_bytes())
        self.assertEqual(path.read_text(), "linked procedure text is never imported")
        self.assertEqual(fresh.path.stat().st_mode & 0o077, 0)
        self.assertEqual(fresh.path.parent.stat().st_mode & 0o077, 0)

    def test_offline_edits_and_selective_retry_do_not_hide_unresolved_records(self):
        key = str(uuid4())
        old = note("Old governing decision evidence", key)
        second = LocalStore(self.root, self.project)
        observed = self.store.apply([old], self.store.inventory()["token"])["token"]
        actual_work = note("Owner clarified evidence", key, prior=old, reason="owner clarification")
        new_risk = make_change(None, "risk", {"title": "Legal withdrew approval", "state": "open"}, "notification",
                               record_id=str(uuid4()))
        saved = second.apply([actual_work, new_risk], observed)
        unrelated = note("Verified unrelated work")
        with self.assertRaises(StaleView):
            self.store.apply([unrelated], observed)
        with self.assertRaises(StaleView):
            self.store.read([key], observed)
        self.assertCountEqual(self.store.inventory()["items"], list(map(summarize, [actual_work, new_risk])))
        after = self.store.apply([unrelated], saved["token"])
        self.assertEqual(after["changed"], [unrelated["record"]["id"]])
        self.assertEqual(second.read([key, new_risk["record"]["id"]], after["token"]), [actual_work, new_risk])
        for bad in [[key, key], [str(uuid4()), key]]:
            with self.assertRaises(ValueError):
                second.read(bad, after["token"])
        # Losing the response does not generate another timestamp, token or history entry.
        retry = self.store.apply([actual_work, unrelated], second.inventory()["token"])
        self.assertEqual(retry, {"token": after["token"], "changed": []})
        self.assertEqual(self.store.apply([], after["token"]), retry)

    def test_lookup_guards_both_present_and_missing_records(self):
        token = self.store.orient()["token"]
        first = note("keep")
        key = first["record"]["id"]
        absent = str(uuid4())
        self.assertIsNone(self.store.lookup(key, token))
        current = self.store.apply([first], token)["token"]
        self.assertEqual(self.store.lookup(key, current), first)
        self.assertIsNone(self.store.lookup(absent, current))
        for record_id in [key, absent]:
            with self.assertRaises(StaleView):
                self.store.lookup(record_id, token)
        with self.assertRaises(StaleView):
            self.store.read([], token)
        self.assertEqual(self.store.read([], current), [])

    def test_interleaved_new_ids_cannot_both_publish_against_one_project_view(self):
        token = self.store.inventory()["token"]
        barrier = Barrier(2)
        def writer(text):
            peer = LocalStore(self.root, self.project)
            addition = note(text)
            barrier.wait()
            try:
                return peer.apply([addition], token)
            except StaleView:
                return None
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(writer, ["local writer one", "local writer two"]))
        self.assertEqual(results.count(None), 1)
        self.assertEqual(len(self.store.inventory()["items"]), 1)

    def test_record_writers_race_after_composing_changes_from_the_same_snapshot(self):
        first, second = str(uuid4()), str(uuid4())
        for keys, winners in [([first, second], 2), ([first, first], 1)]:
            token = self.store.inventory()['token']
            barrier = Barrier(2)

            def writer(pair):
                index, key = pair
                peer = LocalStore(self.root, self.project)
                _, versions = peer.read_for_write([key], token)
                prior = peer.capture_base(key, versions)
                change = note(f'Writer {index} round {winners}', key, prior=prior)
                barrier.wait(timeout=5)
                try:
                    return peer.apply([change], token, expected_versions=versions)['token']
                except StaleView:
                    return None

            with ThreadPoolExecutor(2) as pool:
                results = list(pool.map(writer, enumerate(keys)))
            self.assertEqual(results.count(None), 2 - winners)
            self.assertIn(self.store.inventory()['token'], results)
            with self.assertRaises(StaleView):
                self.store.apply([note('Old project snapshot')], token)
        current = self.store.inventory()['token']
        self.assertEqual(self.store.lookup(first, current)['history'][0]['record']['data']['name'], 'Writer 0 round 2')
        self.assertEqual(self.store.lookup(second, current)['record']['data']['name'], 'Writer 1 round 2')

    def test_guarded_plan_requires_the_observed_task_at_commit_even_when_it_remains_a_task(self):
        task_id, plan_id = str(uuid4()), str(uuid4())
        task = make_change(None, 'task', {'state': 'open', 'title': 'Review', 'added_on': '2026-12-14'},
                           'New task', record_id=task_id)
        plan = make_change(None, 'plan', {'state': 'approved', 'steps': ['Review'], 'completion_check': 'Checked',
                                         'task_id': task_id}, 'Approved plan', record_id=plan_id)
        token = self.store.apply([task], self.store.inventory()['token'])['token']
        _, incomplete = self.store.read_for_write([plan_id], token)
        with self.assertRaisesRegex(ValueError, 'plan.task_id'):
            self.store.apply([plan], token, expected_versions=incomplete)
        _, versions = self.store.read_for_write([plan_id, task_id], token)
        self.assertIsNone(self.store.capture_base(plan_id, versions))
        paused = make_change(task, 'task', {**task['record']['data'], 'state': 'blocked'}, 'Paused', record_id=task_id)
        current = self.store.apply([paused], token)['token']
        with self.assertRaises(StaleView):
            self.store.apply([plan], token, expected_versions=versions)
        self.assertIsNone(self.store.lookup(plan_id, current))
        _, fresh = self.store.read_for_write([plan_id, task_id], current)
        self.store.apply([note('Unrelated record')], current)
        saved = self.store.apply([plan], current, expected_versions=fresh)['token']
        self.assertEqual(self.store.lookup(plan_id, saved), plan)

    def test_record_guard_is_never_a_batch_or_proposal_guard_and_cannot_write_over_redaction(self):
        first, second = note('First'), note('Second')
        keys = [entry['record']['id'] for entry in (first, second)]
        token = self.store.inventory()['token']
        _, versions = self.store.read_for_write(keys, token)
        receipt = (str(uuid4()), 'a' * 64, [keys[0]])
        with self.assertRaises(ValueError):
            self.store.apply([first, second], token, expected_versions=versions)
        with self.assertRaises(ValueError):
            self.store.apply([first], token, handoff=receipt, expected_versions=versions)
        self.assertIsNone(self.store.handoff_digest(receipt[0], token))
        self.store.install_redactions([keys[0]])
        with self.assertRaises(StaleView):
            self.store.apply([first], token, expected_versions=versions)
        self.assertTrue(self.store.lookup(keys[0], self.store.inventory()['token'])['record']['erased'])

    def test_erasure_physically_purges_managed_content_and_atomically_fences_stale_imports(self):
        original = note("managed wording to scrub A" * 500)
        key = original["record"]["id"]
        correction = note("managed wording to scrub B" * 500, key, prior=original, reason="managed reason to scrub")
        token = self.store.apply([correction], self.store.inventory()["token"])["token"]
        self.assertIn(b"managed wording to scrub A", self.store.path.read_bytes())
        marker = tombstone(correction, record_id=key)
        token = self.store.apply([marker], token)["token"]
        returned = LocalStore(self.root, self.project)
        self.assertEqual(returned.read([key], token), [marker])
        self.assertEqual(marker, tombstone(marker, record_id=key))
        self.assertEqual(set(marker["record"]), {"id", "written_at", "erased"})
        self.assertEqual(marker["history"], [])
        self.assertEqual(returned.inventory()["items"][0]["kind"], "erased")
        for file in self.store.path.parent.iterdir():
            self.assertNotIn(b"managed wording to scrub", file.read_bytes())
            self.assertNotIn(b"managed reason to scrub", file.read_bytes())
        # Even a newer offline live version loses. The entire failed batch rolls back.
        late = note("offline correction", key, prior=correction, reason="offline edit")
        late["record"]["written_at"] = "2099-01-01T00:00:00Z"
        with self.assertRaisesRegex(ValueError, "erased"):
            returned.apply([note("rolled back"), late], token)
        self.assertEqual(returned.inventory(), {"token": token, "items": [summarize(marker)]})
        with self.assertRaisesRegex(ValueError, "erased"):
            make_change(marker, "note", {"text": "no"}, "attempted resurrection", record_id=key)

    def test_correction_preserves_prior_wording_without_touching_other_records(self):
        old, unrelated = note("old"), note("separate")
        key = old["record"]["id"]
        merged = note("wrong merge", key, prior=old, reason="merged evidence")
        token = self.store.apply([merged, unrelated], self.store.inventory()["token"])["token"]
        with self.assertRaisesRegex(ValueError, "history"):
            self.store.apply([old], token)
        undone = note(old["record"]["data"]["name"], key, prior=merged, reason="owner corrected mistaken merge")
        after = self.store.apply([undone], token)
        self.assertEqual(after["changed"], [key])
        self.assertEqual(self.store.read([unrelated["record"]["id"], key], after["token"]), [unrelated, undone])
        self.assertNotEqual(undone["record"]["written_at"], old["record"]["written_at"])

    def test_other_project_and_legacy_runtime_do_not_supply_memory(self):
        runtime = self.root / ".maven" / "runtime"
        runtime.mkdir(parents=True)
        receipt = runtime / "sessions.json"
        receipt.write_text("not project memory")
        token = self.store.inventory()["token"]
        self.store.apply([note("only first project")], token)
        switched = LocalStore(self.root, str(uuid4()))
        self.assertEqual(switched.inventory()["items"], [])
        self.assertNotEqual(switched.inventory()["token"], token)
        self.assertEqual(receipt.read_text(), "not project memory")
        self.store.path.replace(switched.path)
        with self.assertRaisesRegex(ValueError, "another project"):
            switched.orient()

    def test_existing_only_copy_never_creates_a_missing_store_or_initializes_an_empty_one(self):
        path = self.root / "standalone.sqlite3"
        store = LocalStore.open_copy(path, self.project)
        with self.assertRaises(FileNotFoundError):
            store.orient()
        self.assertFalse(path.exists())
        path.touch(mode=0o600)
        with self.assertRaisesRegex(ValueError, 'unsupported local memory schema'):
            store.orient()
        self.assertEqual(path.stat().st_size, 0)

    def test_default_store_write_rejects_legacy_currents(self):
        old = make_change(None, 'note', {'text': 'unconverted'}, 'fixture', record_id=str(uuid4()))
        token = self.store.orient()['token']
        with self.assertRaisesRegex(ValueError, 'kind must be one of'):
            self.store.apply([old], token)
        self.assertEqual(self.store.inventory(), {'items': [], 'token': token})

    def test_rejects_symlinked_private_paths_and_unsafe_permissions(self):
        outside = self.root / "outside"
        outside.mkdir()
        hidden = self.root / ".maven"
        hidden.symlink_to(outside, target_is_directory=True)
        with self.assertRaises((OSError, ValueError)):
            self.store.orient()
        self.assertEqual(list(outside.iterdir()), [])
        hidden.unlink()
        self.store.orient()
        sidecar = self.store.path.with_name(self.store.path.name + "-journal")
        target = outside / "unrelated"
        target.write_text("untouched")
        sidecar.symlink_to(target)
        with self.assertRaises((OSError, ValueError)):
            self.store.orient()
        sidecar.unlink()
        self.store.path.unlink()
        self.store.path.symlink_to(target)
        with self.assertRaises((OSError, ValueError)):
            self.store.orient()
        self.assertEqual(target.read_text(), "untouched")
        self.store.path.unlink()
        self.store.path.touch(mode=0o600)
        os.chmod(self.store.path, 0o644)
        with self.assertRaisesRegex(ValueError, "unsafe"):
            self.store.inventory()

    def test_ungraceful_process_exit_does_not_require_session_recovery(self):
        script = """\
import os, sys
from pathlib import Path
from tools.reconcile_local import LocalStore
from tools.reconcile_records import make_change
store = LocalStore(Path(sys.argv[1]), sys.argv[2])
value = make_change(None, 'entity', {'type':'observation','name':'saved before exit'}, 'observed', record_id=sys.argv[3])
store.apply([value], store.inventory()['token'])
os._exit(0)
"""
        key = str(uuid4())
        subprocess.run([sys.executable, "-c", script, str(self.root), self.project, key], check=True)
        inventory = self.store.inventory()
        self.assertEqual(inventory["items"][0]["summary"], "saved before exit")
        self.assertEqual(self.store.read([key], inventory["token"])[0]["history"], [])

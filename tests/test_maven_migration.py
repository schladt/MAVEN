"""Focused unit tests for tools.maven.migration (G9, synthetic import, freeze, rollback)."""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from tools.maven import migration, portfolio
from tools.maven.store import Store


class MigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hm_migration_test_")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "candidate_node")
        self.supp_key = "synthetic-supplement-encryption-key-01"

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _sample_sources(self) -> list[dict]:
        obj_bytes = b"synthetic migrated artifact bytes v1"
        obj_sha = hashlib.sha256(obj_bytes).hexdigest()
        return [
            {
                "source_id": "legacy-portfolio-1",
                "source_type": "portfolio",
                "schema_version": "legacy-v1",
                "export_boundary": "seq-100",
                "controls": [
                    {
                        "control_id": "ctrl-erase-1",
                        "control_type": "erasure",
                        "target": {"project_id": "proj-1", "kind": "task", "record_id": "t-erased"},
                    }
                ],
                "records": [
                    {"project_id": "proj-1", "kind": "project", "id": "proj-1", "data": {"name": "Alpha", "project_mode": "cloud_only"}},
                    {"project_id": "proj-1", "kind": "task", "id": "t-open", "data": {"title": "T1", "state": "open", "priority": "P2"}},
                    {"project_id": "proj-1", "kind": "task", "id": "t-prog", "data": {"title": "T2", "state": "in_progress"}},
                    {"project_id": "proj-1", "kind": "task", "id": "t-blk", "data": {"title": "T3", "state": "blocked"}},
                    {"project_id": "proj-1", "kind": "task", "id": "t-done", "data": {"title": "T4", "state": "completed"}},
                    {"project_id": "proj-1", "kind": "task", "id": "t-canc", "data": {"title": "T5", "state": "cancelled"}},
                    {"project_id": "proj-1", "kind": "task", "id": "t-erased", "data": {"title": "Gone", "state": "open"}},
                    {"project_id": "proj-1", "kind": "task", "id": "t-ambig", "data": {"title": "Weird", "state": "limbo_state"}},
                    {"project_id": "proj-1", "kind": "execution_grant", "id": "g-old", "data": {"grant_id": "g-old", "active": True, "executable": True}},
                    {"project_id": "proj-1", "kind": "mail_action", "id": "act-unc", "data": {"status": "uncertain", "uncertain": True, "target_folder": "Archive"}},
                ],
                "objects": [
                    {
                        "object_id": "doc-1",
                        "content_b64": base64.b64encode(obj_bytes).decode("ascii"),
                        "sha256": obj_sha,
                        "size": len(obj_bytes),
                    }
                ],
            }
        ]

    def test_isolated_import_state_bijection_idempotency_and_compare(self) -> None:
        sources = self._sample_sources()
        man = migration.handle(
            self.store,
            "migration.manifest.create",
            {"rehearsal_id": "reh-1", "sources": sources, "expected_scopes": ["portfolio"]},
        )
        json.dumps(man)
        self.assertEqual(man["stop_conditions"], [])

        imp = migration.handle(
            self.store,
            "migration.import.run",
            {"rehearsal_id": "reh-1", "manifest_id": man["manifest_id"], "segment_id": "seg-1", "candidate_isolated": True},
        )
        self.assertFalse(imp["effects_enabled"])
        self.assertEqual(imp["erased_filtered_count"], 1)
        self.assertEqual(imp["held_count"], 1)  # t-ambig held!
        self.assertEqual(imp["grants_inert_count"], 1)
        self.assertEqual(imp["uncertain_held_count"], 1)
        self.assertEqual(imp["objects_verified"], 1)

        # Verify exact 5-state portfolio key + display label bijection & normalized fields.
        self.assertEqual(self.store.get("proj-1", "task", "t-open")["data"]["state"], "open")
        self.assertEqual(self.store.get("proj-1", "task", "t-open")["data"]["display_state"], "Not started")
        self.assertEqual(self.store.get("proj-1", "task", "t-open")["data"]["priority"], 2)
        self.assertEqual(self.store.get("proj-1", "task", "t-prog")["data"]["state"], "in_progress")
        self.assertEqual(self.store.get("proj-1", "task", "t-prog")["data"]["display_state"], "In progress")
        self.assertEqual(self.store.get("proj-1", "task", "t-blk")["data"]["state"], "blocked")
        self.assertEqual(self.store.get("proj-1", "task", "t-blk")["data"]["display_state"], "Blocked")
        self.assertEqual(self.store.get("proj-1", "task", "t-done")["data"]["state"], "completed")
        self.assertEqual(self.store.get("proj-1", "task", "t-done")["data"]["display_state"], "Completed")
        self.assertEqual(self.store.get("proj-1", "task", "t-canc")["data"]["state"], "cancelled")
        self.assertEqual(self.store.get("proj-1", "task", "t-canc")["data"]["display_state"], "Dropped")
        self.assertEqual(self.store.get("proj-1", "project", "proj-1")["data"]["title"], "Alpha")
        self.assertEqual(self.store.get("proj-1", "project", "proj-1")["data"]["project_mode"], "knowledge_only")
        self.assertIsNone(self.store.get("proj-1", "task", "t-erased"))
        self.assertIsNone(self.store.get("proj-1", "task", "t-ambig"))

        # Verify portfolio.task_view works directly over imported tasks without crashing!
        tv = portfolio.task_view(self.store, "proj-1")
        self.assertEqual(len(tv), 5)
        self.assertEqual({r["id"]: r["label"] for r in tv}["t-open"], "Not started")
        self.assertEqual({r["id"]: r["label"] for r in tv}["t-canc"], "Dropped")

        grant = self.store.get("proj-1", "execution_grant", "g-old")
        self.assertFalse(grant["data"]["active"])
        self.assertFalse(grant["data"]["executable"])

        unc = self.store.get("proj-1", "mail_action", "act-unc")
        self.assertEqual(unc["data"]["status"], "held")
        self.assertFalse(unc["data"]["auto_resubmit"])

        # Re-running same verified segment is idempotent (no duplicates).
        imp_retry = migration.handle(
            self.store,
            "migration.import.run",
            {"rehearsal_id": "reh-1", "manifest_id": man["manifest_id"], "segment_id": "seg-1"},
        )
        self.assertEqual(imp_retry["imported_count"], 0)
        self.assertEqual(imp_retry["skipped_idempotent_count"], imp["imported_count"])

        # Conflicting bytes for previously accepted legacy ID raises ValueError!
        mutated_sources = json.loads(json.dumps(sources))
        mutated_sources[0]["records"][1]["data"]["title"] = "Tampered Title"
        with self.assertRaises(ValueError):
            migration.handle(
                self.store,
                "migration.import.run",
                {"rehearsal_id": "reh-1", "manifest_id": man["manifest_id"], "segment_id": "seg-2", "sources": mutated_sources},
            )

        # Independent reader comparison passes!
        cmp_res = migration.handle(
            self.store,
            "migration.compare",
            {"rehearsal_id": "reh-1", "manifest_id": man["manifest_id"]},
        )
        self.assertTrue(cmp_res["passed"])
        self.assertTrue(cmp_res["identity_verified"])
        self.assertTrue(cmp_res["digest_verified"])
        self.assertTrue(cmp_res["object_digests_verified"])
        self.assertTrue(cmp_res["state_roundtrip_verified"])
        self.assertTrue(cmp_res["controls_verified"])
        self.assertEqual(len(cmp_res["unresolved_conflicts"]), 1)
        # Unresolved conflict (t-ambig hold) means NOT cutover-ready!
        self.assertFalse(cmp_res["cutover_ready"])

    def test_conversion_preserves_whitespace_and_compare_reads_actual_text(self) -> None:
        sources = self._sample_sources()
        title = "  Configuration example "
        body = "    preserve indentation  \r\n    second line\n"
        sources[0]["records"].append({
            "project_id": "proj-1", "kind": "knowledge", "id": "example",
            "data": {"name": title, "text": body},
        })
        manifest = migration.handle(self.store, "migration.manifest.create", {
            "rehearsal_id": "text", "sources": sources,
        })
        args = {"rehearsal_id": "text", "manifest_id": manifest["manifest_id"]}
        migration.handle(self.store, "migration.import.run", args)
        note = self.store.get("proj-1", "knowledge", "example")
        self.assertEqual(note["data"]["title"], title)
        self.assertEqual(note["data"]["body"], body)
        self.assertTrue(migration.handle(self.store, "migration.compare", args)["passed"])

        self.store.put("proj-1", "knowledge", "example", {**note["data"], "body": body.strip()},
                       expected=note["revision"], request_id="changed")
        result = migration.handle(self.store, "migration.compare", args)
        self.assertFalse(result["digest_verified"])
        self.assertFalse(result["passed"])

    def test_freeze_checks_and_authority_decisions(self) -> None:
        # Unfenced local SQLite writer without local_write_block MUST fail!
        bad_freeze = migration.handle(
            self.store,
            "migration.freeze.check",
            {
                "rehearsal_id": "reh-f1",
                "writers": [
                    {"writer_id": "cli-mac", "writer_type": "local_sqlite", "stopped": True, "fenced": True, "local_write_block": False},
                    {"writer_id": "cloud-job", "writer_type": "collector", "stopped": True, "fenced": False},
                    {
                        "writer_id": "apply-1",
                        "writer_type": "apply_worker",
                        "stopped": True,
                        "fenced": True,
                        "in_flight_ops": [{"op_id": "op-running", "status": "in_flight"}],
                    },
                ],
                "offline_launchers": [{"launcher_id": "cron-old", "fenced": False}],
            },
        )
        self.assertFalse(bad_freeze["freeze_passed"])
        self.assertGreaterEqual(len(bad_freeze["blockers"]), 4)

        # Cannot record authority with failed freeze token!
        with self.assertRaises(ValueError):
            migration.handle(
                self.store,
                "migration.authority.record",
                {
                    "rehearsal_id": "reh-f1",
                    "freeze_token": bad_freeze["freeze_token"],
                    "manifest_digest": "a" * 64,
                    "device_ids": ["dev-1", "dev-2"],
                    "target_authority": "maven",
                    "owner_confirmed": True,
                },
            )

        # Clean freeze with settled + held uncertain ops passes!
        good_freeze = migration.handle(
            self.store,
            "migration.freeze.check",
            {
                "rehearsal_id": "reh-f1",
                "writers": [
                    {"writer_id": "cli-mac", "writer_type": "local_sqlite", "stopped": True, "fenced": True, "local_write_block": True, "legacy_binary": True, "binary_fenced": True},
                    {
                        "writer_id": "apply-1",
                        "writer_type": "apply_worker",
                        "stopped": True,
                        "fenced": True,
                        "in_flight_ops": [
                            {"op_id": "op-ok", "status": "settled"},
                            {"op_id": "op-lost-reply", "status": "uncertain"},
                        ],
                    },
                ],
            },
        )
        self.assertTrue(good_freeze["freeze_passed"])
        self.assertEqual(len(good_freeze["held_uncertain_ops"]), 1)

        # Pending authority decision means neither path writes.
        pending = migration.handle(
            self.store,
            "migration.authority.record",
            {
                "rehearsal_id": "reh-f1",
                "freeze_token": good_freeze["freeze_token"],
                "manifest_digest": "a" * 64,
                "device_ids": ["dev-1", "dev-2"],
                "target_authority": "maven",
                "status": "pending",
                "owner_confirmed": True,
            },
        )
        self.assertEqual(pending["permitted_writer"], "neither")

    def test_rollback_export_encrypted_supplement_and_apply(self) -> None:
        sources = self._sample_sources()
        man = migration.handle(self.store, "migration.manifest.create", {"rehearsal_id": "reh-rb", "sources": sources})
        migration.handle(self.store, "migration.import.run", {"rehearsal_id": "reh-rb", "manifest_id": man["manifest_id"]})

        # Simulate post-cutover edits: task priority changed + MAVEN-only turns added + post-cutover erasure!
        t_open = self.store.get("proj-1", "task", "t-open")
        updated_data = dict(t_open["data"])
        updated_data["priority"] = 1
        self.store.put("proj-1", "task", "t-open", updated_data, expected=t_open["revision"], request_id="post-edit-1")

        self.store.put("proj-1", "maven.turn", "turn-1", {"speaker": "owner", "text": "Keep P1"}, expected=None, request_id="post-turn-1")
        self.store.put("proj-1", "maven.turn", "turn-erased", {"speaker": "owner", "text": "Remove this"}, expected=None, request_id="post-turn-2")

        freeze = migration.handle(
            self.store,
            "migration.freeze.check",
            {
                "rehearsal_id": "reh-rb",
                "writers": [{"writer_id": "all", "writer_type": "local_sqlite", "stopped": True, "fenced": True, "local_write_block": True}],
            },
        )
        self.assertTrue(freeze["freeze_passed"])

        supp_path = self.tmp / "rollback_supplement.enc.json"
        rb = migration.handle(
            self.store,
            "migration.rollback.export",
            {
                "rehearsal_id": "reh-rb",
                "freeze_token": freeze["freeze_token"],
                "supplement_path": str(supp_path),
                "supplement_key": self.supp_key,
                "post_cutover_controls": [
                    {"control_type": "erasure", "target": {"project_id": "proj-1", "kind": "maven.turn", "record_id": "turn-erased"}},
                    {"control_type": "erasure", "target": {"project_id": "proj-1", "kind": "task", "record_id": "t-blk"}},
                ],
                "external_actions": [{"op_id": "mail-move-7", "provider_item_id": "msg-7", "status": "held_uncertain"}],
            },
        )
        self.assertTrue(rb["safe_to_reopen_legacy"])
        self.assertEqual(rb["supplement_record_count"], 1)  # turn-1 only; turn-erased excluded!
        self.assertEqual(rb["erased_excluded_count"], 2)
        self.assertEqual(rb["held_external_actions"][0]["resend_allowed"], False)
        self.assertNotIn(self.supp_key, supp_path.read_text(encoding="utf-8"))

        # Check exact reverse 5-state mapping + preserved priority=1 edit in legacy_delta.
        by_id = {e["id"]: e for e in rb["legacy_delta"]}
        self.assertEqual(by_id["t-open"]["data"]["state"], "open")
        self.assertEqual(by_id["t-open"]["data"]["priority"], 1)
        self.assertNotIn("display_state", by_id["t-open"]["data"])
        self.assertEqual(by_id["t-canc"]["data"]["state"], "cancelled")
        self.assertNotIn("t-blk", by_id)  # post-cutover erasure honored!

        # Verify encrypted lossless supplement.
        ver = migration.handle(
            self.store,
            "migration.rollback.verify_supplement",
            {"supplement_path": str(supp_path), "supplement_key": self.supp_key, "expected_erased_ids": ["turn-erased", "t-blk"]},
        )
        self.assertTrue(ver["verified"])
        self.assertEqual(ver["record_count"], 1)
        self.assertEqual(ver["records"][0]["id"], "turn-1")

        # Tamper supplement -> rejected!
        orig_supp = supp_path.read_text(encoding="utf-8")
        pkg = json.loads(orig_supp)
        pkg["header"]["record_count"] = 99
        supp_path.write_text(json.dumps(pkg), encoding="utf-8")
        with self.assertRaises(ValueError):
            migration.handle(self.store, "migration.rollback.verify_supplement", {"supplement_path": str(supp_path), "supplement_key": self.supp_key})
        supp_path.write_text(orig_supp, encoding="utf-8")

        # Apply rollback to isolated legacy copy.
        legacy_copy = self.tmp / "isolated_legacy_copy.json"
        applied = migration.handle(
            self.store,
            "migration.rollback.apply",
            {"rollback_id": rb["rollback_id"], "legacy_target_path": str(legacy_copy), "owner_confirmed": True},
        )
        self.assertTrue(applied["independent_verification_passed"])
        self.assertEqual(applied["external_actions_resent"], 0)
        self.assertTrue(applied["candidate_store_preserved"])
        written = json.loads(legacy_copy.read_text(encoding="utf-8"))
        self.assertEqual(written["records"]["proj-1|task|t-open"]["data"]["priority"], 1)

        # Record requiring MAVEN-only state sets safe_to_reopen_legacy=False and blocks apply!
        self.store.put(
            "proj-1",
            "task",
            "t-hm-dep",
            {"title": "Depends on HM", "state": "in_progress", "priority": 2, "requires_maven_state": True},
            expected=None,
            request_id="hm-dep-1",
        )
        rb_blocked = migration.handle(
            self.store,
            "migration.rollback.export",
            {
                "rehearsal_id": "reh-rb",
                "freeze_token": freeze["freeze_token"],
                "supplement_path": str(self.tmp / "blocked_supp.enc.json"),
                "supplement_key": self.supp_key,
            },
        )
        self.assertFalse(rb_blocked["safe_to_reopen_legacy"])
        self.assertGreater(len(rb_blocked["hold_reasons"]), 0)
        with self.assertRaises(ValueError):
            migration.handle(
                self.store,
                "migration.rollback.apply",
                {"rollback_id": rb_blocked["rollback_id"], "legacy_target_path": str(self.tmp / "blocked_leg.json"), "owner_confirmed": True},
            )

    def test_synthetic_guard_secret_rejection_and_g9_benchmark(self) -> None:
        with self.assertRaises(ValueError):
            migration.handle(self.store, "migration.manifest.create", {"rehearsal_id": "r", "production": True, "sources": []})
        with self.assertRaises(ValueError):
            migration.handle(
                self.store,
                "migration.manifest.create",
                {
                    "rehearsal_id": "r",
                    "sources": [
                        {
                            "source_id": "s1",
                            "source_type": "portfolio",
                            "schema_version": "1",
                            "export_boundary": "b1",
                            "records": [{"project_id": "p", "kind": "task", "id": "t", "data": {"api_key": "live-key"}}],
                        }
                    ],
                },
            )

        bench = migration.handle(self.store, "migration.benchmark.measure", {"samples": 15})
        self.assertEqual(bench["samples"], 15)
        self.assertEqual(bench["errors"], 0)
        self.assertTrue(bench["local_only"])
        self.assertEqual(bench["provider_wait_ms"], 0.0)
        self.assertIn("provisional_threshold_p95_ms", bench["task_write_ms"])

    def test_named_priority_conversion_preserves_original_and_holds_unknown(self) -> None:
        sources = [
            {
                "source_id": "prio-src",
                "source_type": "portfolio",
                "schema_version": "legacy-v1",
                "export_boundary": "seq-prio",
                "records": [
                    {"project_id": "proj-p", "kind": "project", "id": "proj-p", "data": {"title": "Priority Project"}},
                    {"project_id": "proj-p", "kind": "task", "id": "t-urg", "data": {"title": "Urgent", "state": "open", "priority": "urgent"}},
                    {"project_id": "proj-p", "kind": "task", "id": "t-high", "data": {"title": "High", "state": "open", "priority": "HIGH"}},
                    {"project_id": "proj-p", "kind": "task", "id": "t-med", "data": {"title": "Medium", "state": "open", "priority": "medium"}},
                    {"project_id": "proj-p", "kind": "task", "id": "t-low", "data": {"title": "Low", "state": "open", "priority": "Low"}},
                    {"project_id": "proj-p", "kind": "task", "id": "t-unk-str", "data": {"title": "Unknown Str", "state": "open", "priority": "critical"}},
                    {"project_id": "proj-p", "kind": "task", "id": "t-unk-int", "data": {"title": "Unknown Int", "state": "open", "priority": 5}},
                    {"project_id": "proj-p", "kind": "task", "id": "t-unk-bool", "data": {"title": "Unknown Bool", "state": "open", "priority": True}},
                ],
            }
        ]
        man = migration.handle(
            self.store,
            "migration.manifest.create",
            {"rehearsal_id": "reh-prio", "sources": sources, "expected_scopes": ["portfolio"]},
        )
        imp = migration.handle(
            self.store,
            "migration.import.run",
            {"rehearsal_id": "reh-prio", "manifest_id": man["manifest_id"], "candidate_isolated": True},
        )
        self.assertEqual(imp["held_count"], 3)

        expected = [
            ("t-urg", 1, "urgent"),
            ("t-high", 2, "HIGH"),
            ("t-med", 3, "medium"),
            ("t-low", 4, "Low"),
        ]
        for tid, prio_int, orig_str in expected:
            rec = self.store.get("proj-p", "task", tid)
            self.assertIsNotNone(rec)
            self.assertEqual(rec["data"]["priority"], prio_int)
            self.assertEqual(rec["data"]["legacy_priority"], orig_str)
            self.assertEqual(rec["data"]["_legacy"]["legacy_priority"], orig_str)

        for held_tid in ("t-unk-str", "t-unk-int", "t-unk-bool"):
            self.assertIsNone(self.store.get("proj-p", "task", held_tid))

        tv = portfolio.task_view(self.store, "proj-p")
        self.assertEqual([r["id"] for r in tv], ["t-urg", "t-high", "t-med", "t-low"])

        cmp_res = migration.handle(
            self.store,
            "migration.compare",
            {"rehearsal_id": "reh-prio", "manifest_id": man["manifest_id"]},
        )
        self.assertTrue(cmp_res["passed"])
        self.assertEqual(len(cmp_res["unresolved_conflicts"]), 3)
        self.assertFalse(cmp_res["cutover_ready"])

    def test_rollback_includes_native_store_erase_without_recovery_control_or_live_copy(self) -> None:
        from tools.maven import peer_revision

        # Import one live task with ZERO _recovery/recovery.control records.
        sources = [
            {
                "source_id": "s-native",
                "source_type": "portfolio",
                "schema_version": "legacy-v1",
                "export_boundary": "seq-1",
                "records": [
                    {"project_id": "proj-n", "kind": "project", "id": "proj-n", "data": {"title": "Native Erase"}},
                    {"project_id": "proj-n", "kind": "task", "id": "t-keep", "data": {"title": "Keep", "state": "open"}},
                ],
            }
        ]
        man = migration.handle(self.store, "migration.manifest.create", {"rehearsal_id": "reh-ne", "sources": sources})
        migration.handle(self.store, "migration.import.run", {"rehearsal_id": "reh-ne", "manifest_id": man["manifest_id"]})
        self.assertEqual(self.store.list(project_id="_recovery", kind="recovery.control"), [])

        # Call Store.erase directly for a task that has NO live copy in Store and NO recovery.control!
        self.store.erase("proj-n", "task", "t-never-live-erased")

        freeze = migration.handle(
            self.store,
            "migration.freeze.check",
            {"rehearsal_id": "reh-ne", "writers": [{"writer_id": "w", "writer_type": "local_sqlite", "stopped": True, "fenced": True, "local_write_block": True}]},
        )
        supp_path = self.tmp / "mig_native_erase_supp.enc.json"
        rb = migration.handle(
            self.store,
            "migration.rollback.export",
            {
                "rehearsal_id": "reh-ne",
                "freeze_token": freeze["freeze_token"],
                "supplement_path": str(supp_path),
                "supplement_key": self.supp_key,
            },
        )
        self.assertTrue(rb["safe_to_reopen_legacy"])
        self.assertEqual(rb["erased_record_ids"], [])  # No arbitrary ID inference!
        expected_tag = peer_revision.key("proj-n", "task", "t-never-live-erased")
        self.assertIn({"tag": expected_tag, "target": "*"}, rb["native_denials"])

        legacy_copy = self.tmp / "mig_native_erase_legacy.json"
        legacy_copy.write_text(
            json.dumps({
                "records": {
                    "proj-n|task|t-never-live-erased": {"project_id": "proj-n", "kind": "task", "id": "t-never-live-erased", "data": {"title": "Stale"}},
                },
                "held_external_actions": [],
                "erased_keys": [],
            }),
            encoding="utf-8",
        )
        applied = migration.handle(
            self.store,
            "migration.rollback.apply",
            {
                "rollback_id": rb["rollback_id"],
                "legacy_target_path": str(legacy_copy),
                "owner_confirmed": True,
            },
        )
        self.assertTrue(applied["independent_verification_passed"])
        self.assertEqual(applied["erased_removed_count"], 1)
        written_obj = json.loads(legacy_copy.read_text(encoding="utf-8"))
        self.assertNotIn("proj-n|task|t-never-live-erased", written_obj["records"])
        self.assertIn({"tag": expected_tag, "target": "*"}, written_obj["native_denials"])
        self.assertEqual(written_obj["erasure_digest"], rb["erasure_digest"])

    def test_rollback_classifies_vault_ops_as_maven_only_skips_restricted_and_credentials(self) -> None:
        self.store.put("proj-v", "project", "proj-v", {"title": "Portfolio", "state": "active"}, expected=None, request_id="p1")
        self.store.put("nexus:vault", "vault_message", "vm-1", {"source_id": "s1", "body_text": "Rotate your password in 1Password."}, expected=None, request_id="v1")
        self.store.put("nexus:vault", "vault_message", "vm-cred", {"source_id": "s1", "session_cookie": "RAW-COOKIE-SENTINEL"}, expected=None, request_id="v2")
        self.store.put("nexus:vault", "vault_message", "vm-rest", {"source_id": "s-rest", "body_text": "Restricted body"}, expected=None, request_id="v3")
        self.store.put("nexus", "cal_event", "ce-1", {"source_id": "c1", "title": "Standup"}, expected=None, request_id="c1")
        self.store.put("nexus:inbox", "inbox_review", "ir-1", {"status": "held"}, expected=None, request_id="i1")
        self.store.put("nexus:operations", "ops_preference", "op-1", {"key": "tz", "value": "UTC"}, expected=None, request_id="o1")
        self.store.restrict("source", "s-rest", destinations=("export",))

        freeze = migration.handle(
            self.store,
            "migration.freeze.check",
            {"rehearsal_id": "reh-rb3", "writers": [{"writer_id": "w", "writer_type": "local_sqlite", "stopped": True, "fenced": True, "local_write_block": True}]},
        )
        supp_path = self.tmp / "mig_rb3_supp.enc.json"
        rb = migration.handle(
            self.store,
            "migration.rollback.export",
            {
                "rehearsal_id": "reh-rb3",
                "freeze_token": freeze["freeze_token"],
                "supplement_path": str(supp_path),
                "supplement_key": self.supp_key,
            },
        )
        self.assertTrue(rb["safe_to_reopen_legacy"])
        self.assertEqual([(e["project_id"], e["kind"], e["id"]) for e in rb["legacy_delta"]], [("proj-v", "project", "proj-v")])
        self.assertEqual(rb["restricted_excluded_count"], 1)
        self.assertEqual(rb["credentials_excluded_count"], 1)

        ver = migration.handle(
            self.store,
            "migration.rollback.verify_supplement",
            {"supplement_path": str(supp_path), "supplement_key": self.supp_key},
        )
        self.assertTrue(ver["verified"])
        self.assertEqual(
            {(r["project_id"], r["kind"], r["id"]) for r in ver["records"]},
            {
                ("nexus:vault", "vault_message", "vm-1"),
                ("nexus", "cal_event", "ce-1"),
                ("nexus:inbox", "inbox_review", "ir-1"),
                ("nexus:operations", "ops_preference", "op-1"),
            },
        )
        self.assertNotIn("RAW-COOKIE-SENTINEL", json.dumps(ver))
        self.assertNotIn("Restricted body", json.dumps(ver))


if __name__ == "__main__":
    unittest.main()

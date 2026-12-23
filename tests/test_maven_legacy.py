"""Focused unit tests for tools.maven.legacy (read-only legacy conversion & rehearsal).

Seeds disposable synthetic legacy stores using actual legacy MAVEN modules in this
checkout (tools.reconcile_local.LocalStore, tools.reconcile_records,
tools.reconcile_redaction.Replica, tools.portfolio_records move format).
Never accesses live projects, credentials, keychains, or cloud services.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4

from tools import portfolio_records as legacy_pr
from tools import reconcile_records as legacy_rr
from tools.reconcile_local import LocalStore
from tools.reconcile_redaction import Replica

from tools.maven import legacy, migration, portfolio
from tools.maven.store import Store


def _seed_legacy_project_dir(
    root: Path,
    *,
    project_id: str,
    instance_id: str,
    recovery_epoch: str,
    title: str,
) -> tuple[LocalStore, dict[str, str]]:
    """Seed a real disposable legacy LocalStore + .maven/project.json + project-name.json."""
    root.mkdir(parents=True, exist_ok=True)
    maven_dir = root / ".maven"
    maven_dir.mkdir(mode=0o700, exist_ok=True)
    proj_cfg = {
        "schema": 2,
        "project_id": project_id,
        "instance_id": instance_id,
        "recovery_epoch": recovery_epoch,
        "root": str(root.resolve()),
        "git_enabled": True,
        "remote": "origin",
        "accepted_url": "https://example.invalid/org/repo.git",
        "branch": "main",
        "checks": [],
    }
    proj_path = maven_dir / "project.json"
    proj_path.write_text(json.dumps(proj_cfg, sort_keys=True), encoding="utf-8")
    os.chmod(proj_path, 0o600)

    name_path = maven_dir / "project-name.json"
    name_path.write_text(
        json.dumps({
            "project_id": project_id,
            "instance_id": instance_id,
            "recovery_epoch": recovery_epoch,
            "name": title,
        }),
        encoding="utf-8",
    )
    os.chmod(name_path, 0o600)

    ls = LocalStore(root, project_id)
    ids: dict[str, str] = {}

    # 1. Task with two versions (history preserved) and legacy string priority "P2".
    t_open_id = str(uuid4())
    ids["task_open"] = t_open_id
    inv = ls.inventory()
    env1 = legacy_rr.make_change(
        None,
        "task",
        {"title": "Draft architecture", "state": "open", "added_on": "2026-05-01", "priority": "P2"},
        "Initial task creation",
        record_id=t_open_id,
    )
    ls.apply([env1], inv["token"])
    inv = ls.inventory()
    env2 = legacy_rr.make_change(
        env1,
        "task",
        {"title": "Draft architecture v2", "state": "in_progress", "added_on": "2026-05-01", "priority": "P1"},
        "Promoted to P1 and started",
        record_id=t_open_id,
    )
    ls.apply([env2], inv["token"])

    # 2. Decision knowledge record.
    dec_id = str(uuid4())
    ids["decision"] = dec_id
    inv = ls.inventory()
    dec_env = legacy_rr.make_change(
        None,
        "decision",
        {"title": "Use local SQLite WAL", "state": "accepted", "rationale": "Single-writer durability without hosted database"},
        "Architecture decision",
        record_id=dec_id,
    )
    ls.apply([dec_env], inv["token"])

    # 3. Reference knowledge record.
    ref_id = str(uuid4())
    ids["reference"] = ref_id
    inv = ls.inventory()
    ref_env = legacy_rr.make_change(
        None,
        "reference",
        {
            "name": "Sync Protocol Notes",
            "read_when": "When debugging peer convergence",
            "state": "active",
            "as_of": "2026-05-15",
            "body": "Deterministic field merges converge across equal peers using parent ancestry.",
        },
        "Added sync reference",
        record_id=ref_id,
    )
    ls.apply([ref_env], inv["token"])

    # 4. Record that will be erased via tombstone in LocalStore.
    tomb_id = str(uuid4())
    ids["tombstoned"] = tomb_id
    inv = ls.inventory()
    tomb_live = legacy_rr.make_change(
        None,
        "task",
        {"title": "Should vanish via tombstone", "state": "open", "added_on": "2026-05-02"},
        "Temp task",
        record_id=tomb_id,
    )
    ls.apply([tomb_live], inv["token"])
    ls.install_redactions([tomb_id])

    # 5. Record that will be erased via external Replica redaction DB (not tombstoned locally!).
    redacted_id = str(uuid4())
    ids["redacted_by_replica"] = redacted_id
    inv = ls.inventory()
    red_env = legacy_rr.make_change(
        None,
        "decision",
        {"title": "Redacted Confidential Item", "state": "accepted", "rationale": "Must never appear after redaction control"},
        "Will be redacted by Replica marker",
        record_id=redacted_id,
    )
    ls.apply([red_env], inv["token"])

    return ls, ids


class TestLegacyConversionAndRehearsal(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hm_legacy_test_")
        self.tmp = Path(self._tmp.name)
        self.candidate = Store(self.tmp / "candidate_maven")
        self.instance_id = str(uuid4())
        self.recovery_epoch = str(uuid4())
        self.proj_a = str(uuid4())
        self.proj_b = str(uuid4())

    def tearDown(self) -> None:
        self.candidate.close()
        self._tmp.cleanup()

    def test_faithful_readonly_local_store_redactions_moved_tasks_and_portfolio_views(self) -> None:
        proj_dir = self.tmp / "legacy_proj_a"
        ls, ids = _seed_legacy_project_dir(
            proj_dir,
            project_id=self.proj_a,
            instance_id=self.instance_id,
            recovery_epoch=self.recovery_epoch,
            title="Alpha Legacy Project",
        )
        # Snapshot raw bytes of legacy SQLite file before reading to verify 100% read-only access!
        db_sha_before = hashlib.sha256(ls.path.read_bytes()).hexdigest()

        # Seed a real legacy Replica redaction DB marking ids['redacted_by_replica'] and a proposal grant!
        home_dir = (self.tmp / "legacy_home").resolve()
        home_dir.mkdir(mode=0o700)
        replica = Replica(home_dir, self.instance_id)
        revoked_proposal_id = str(uuid4())
        with replica.locked():
            replica.remember([
                {"kind": "project_record", "project_id": self.proj_a, "id": ids["redacted_by_replica"]},
                {"kind": "proposal", "id": revoked_proposal_id},
            ])

        # Seed a legacy portfolio registry export with cloud-only Project B + moved task envelopes!
        src_moved_id = str(uuid4())
        dst_moved_id = legacy_pr.moved_task_id(self.proj_b, self.proj_a, src_moved_id)
        old_grant_id = str(uuid4())

        registry_export = {
            "projects": [
                {
                    "id": self.proj_b,
                    "label": "Beta Cloud Project",
                    "description": "Folderless cloud project",
                    "state": "active",
                    "revision": "a" * 64,
                    "is_nexus": False,
                    "workspaces": [],
                }
            ]
        }
        cloud_export_a = {
            "project_id": self.proj_a,
            "envelopes": [
                {
                    "record": {
                        "id": src_moved_id,
                        "written_at": "2026-05-20T10:00:00Z",
                        "kind": "task",
                        "data": {
                            "title": "Relocated Task",
                            "state": "cancelled",
                            "added_on": "2026-05-10",
                            "priority": "P2",
                            "reassigned_to": {"project_id": self.proj_b, "id": dst_moved_id},
                        },
                    },
                    "history": [],
                },
                {
                    "record": {
                        "id": old_grant_id,
                        "written_at": "2026-05-12T10:00:00Z",
                        "kind": "execution_grant",
                        "data": {"grant_id": old_grant_id, "active": True, "executable": True, "scope": "mail"},
                    },
                    "history": [],
                },
            ],
        }
        cloud_export_b = {
            "project_id": self.proj_b,
            "envelopes": [
                {
                    "record": {
                        "id": dst_moved_id,
                        "written_at": "2026-05-20T10:00:01Z",
                        "kind": "task",
                        "data": {
                            "title": "Relocated Task",
                            "state": "open",
                            "added_on": "2026-05-10",
                            "priority": "P2",
                            "reassigned_from": {
                                "project_id": self.proj_a,
                                "id": src_moved_id,
                                "revision": "b" * 64,
                            },
                        },
                    },
                    "history": [],
                }
            ],
        }

        legacy_sources = [
            {"kind": "local_project_dir", "path": str(proj_dir)},
            {"kind": "redaction_replica_db", "path": str(replica.path)},
            {"kind": "portfolio_registry_export", "data": registry_export},
            {"kind": "cloud_export", "source_id": "cloud-a", "data": cloud_export_a},
            {"kind": "cloud_export", "source_id": "cloud-b", "data": cloud_export_b},
        ]

        # Run end-to-end isolated rehearsal via legacy.rehearse!
        reh = legacy.handle(
            self.candidate,
            "legacy.rehearse",
            {
                "rehearsal_id": "reh-legacy-1",
                "legacy_sources": legacy_sources,
                "verify_search_query": "SQLite WAL",
            },
        )
        json.dumps(reh)
        self.assertTrue(reh["cutover_ready"])
        self.assertTrue(reh["imported"])
        self.assertTrue(reh["compare"]["passed"])
        self.assertTrue(reh["compare"]["cutover_ready"])
        self.assertEqual(reh["unsupported_gaps"], [])

        # Legacy SQLite DB was NEVER modified (strictly read-only)!
        db_sha_after = hashlib.sha256(ls.path.read_bytes()).hexdigest()
        self.assertEqual(db_sha_before, db_sha_after)

        # Verify projects normalized with portfolio 'title' and folderless cloud_only -> knowledge_only.
        pa = self.candidate.get(self.proj_a, "project", self.proj_a)
        pb = self.candidate.get(self.proj_b, "project", self.proj_b)
        self.assertEqual(pa["data"]["title"], "Alpha Legacy Project")
        self.assertEqual(pb["data"]["title"], "Beta Cloud Project")
        self.assertEqual(pb["data"]["project_mode"], "knowledge_only")
        self.assertTrue(pb["data"]["folderless"])

        # Verify workspace is strictly pending (zero active unverified 'workspace' records!).
        self.assertEqual(self.candidate.list(kind="workspace"), [])
        pending_ws = self.candidate.list(kind="workspace_pending")
        self.assertEqual(len(pending_ws), 1)
        self.assertFalse(pending_ws[0]["data"]["active"])
        self.assertEqual(pending_ws[0]["data"]["status"], "pending_rebind")

        # Verify historical grant kept strictly inert!
        grant_rec = self.candidate.get(self.proj_a, "execution_grant", old_grant_id)
        self.assertFalse(grant_rec["data"]["active"])
        self.assertFalse(grant_rec["data"]["executable"])
        self.assertTrue(grant_rec["data"]["imported_as_history"])

        # Verify redaction controls erased BOTH tombstoned AND Replica-redacted records BEFORE data!
        self.assertIsNone(self.candidate.get(self.proj_a, "task", ids["tombstoned"]))
        self.assertIsNone(self.candidate.get(self.proj_a, "knowledge", ids["redacted_by_replica"]))
        # Store itself now rejects writing the redacted record!
        with self.assertRaises(ValueError):
            self.candidate.put(
                self.proj_a,
                "knowledge",
                ids["redacted_by_replica"],
                {"title": "Leak", "body": "Should fail"},
                expected=None,
                request_id="try-resurrect-redacted",
            )

        # Verify portfolio.task_view works natively: hides moved stub, shows active tasks with integer priority + labels!
        tv = portfolio.task_view(self.candidate)
        tv_ids = [r["id"] for r in tv]
        self.assertIn(ids["task_open"], tv_ids)
        self.assertIn(dst_moved_id, tv_ids)
        self.assertNotIn(src_moved_id, tv_ids)  # moved source stub hidden!
        # Sorted by integer priority (P1=1 before P2=2)
        self.assertEqual(tv[0]["id"], ids["task_open"])
        self.assertEqual(tv[0]["data"]["priority"], 1)
        self.assertEqual(tv[0]["label"], "In progress")
        # Full version history preserved!
        self.assertEqual(len(tv[0]["data"]["legacy_history"]), 1)
        self.assertEqual(tv[0]["data"]["legacy_history"][0]["reason"], "Promoted to P1 and started")
        # Moved task preserves origin provenance!
        moved_dest = self.candidate.get(self.proj_b, "task", dst_moved_id)
        self.assertEqual(moved_dest["data"]["origin"]["project_id"], self.proj_a)
        self.assertEqual(moved_dest["data"]["origin"]["id"], src_moved_id)

        # Verify portfolio knowledge.search finds converted legacy decision & reference and NOT redacted item!
        hits_wal = portfolio.handle(self.candidate, "knowledge.search", {"query": "SQLite WAL"})["items"]
        self.assertEqual([h["id"] for h in hits_wal], [ids["decision"]])
        hits_sync = portfolio.handle(self.candidate, "knowledge.search", {"query": "Deterministic field merges"})["items"]
        self.assertEqual([h["id"] for h in hits_sync], [ids["reference"]])
        hits_redacted = portfolio.handle(self.candidate, "knowledge.search", {"query": "Redacted Confidential"})["items"]
        self.assertEqual(hits_redacted, [])

        # Rollback preserves MAVEN new-only records (turn, briefing, workspace_pending) in supplement & excludes erased!
        self.candidate.put(self.proj_a, "turn", "hm-turn-1", {"speaker": "owner", "text": "New MAVEN turn"}, expected=None, request_id="t1")
        self.candidate.put(self.proj_a, "briefing", "hm-brief-1", {"open_task_count": 2}, expected=None, request_id="b1")
        freeze = migration.handle(
            self.candidate,
            "migration.freeze.check",
            {"rehearsal_id": "reh-legacy-1", "writers": [{"writer_id": "local", "writer_type": "local_sqlite", "stopped": True, "fenced": True, "local_write_block": True}]},
        )
        supp_path = self.tmp / "legacy_rollback_supp.enc.json"
        supp_key = "synthetic-legacy-rollback-key-2026"
        rb = migration.handle(
            self.candidate,
            "migration.rollback.export",
            {
                "rehearsal_id": "reh-legacy-1",
                "freeze_token": freeze["freeze_token"],
                "supplement_path": str(supp_path),
                "supplement_key": supp_key,
                "post_cutover_controls": [
                    {"control_type": "erasure", "target": {"project_id": self.proj_a, "kind": "knowledge", "record_id": ids["reference"]}},
                ],
            },
        )
        self.assertTrue(rb["safe_to_reopen_legacy"])
        delta_ids = {r["id"] for r in rb["legacy_delta"]}
        self.assertIn(ids["task_open"], delta_ids)
        self.assertIn(ids["decision"], delta_ids)
        self.assertNotIn(ids["reference"], delta_ids)  # post-cutover erased excluded!
        self.assertNotIn(ids["redacted_by_replica"], delta_ids)
        self.assertNotIn(ids["tombstoned"], delta_ids)
        self.assertNotIn(old_grant_id, delta_ids)  # grants excluded!

        ver = migration.handle(
            self.candidate,
            "migration.rollback.verify_supplement",
            {
                "supplement_path": str(supp_path),
                "supplement_key": supp_key,
                "expected_erased_ids": [ids["reference"], ids["redacted_by_replica"], ids["tombstoned"]],
            },
        )
        self.assertTrue(ver["verified"])
        supp_kinds = {r["kind"] for r in ver["records"]}
        self.assertTrue({"turn", "briefing", "workspace_pending"}.issubset(supp_kinds))

    def test_fail_closed_retired_store_unsupported_kind_and_no_competing_authority(self) -> None:
        # 1. Retired LocalStore (PRAGMA user_version=2) fails closed & is never cutover-ready!
        retired_dir = self.tmp / "retired_proj"
        ls, _ = _seed_legacy_project_dir(
            retired_dir,
            project_id=self.proj_a,
            instance_id=self.instance_id,
            recovery_epoch=self.recovery_epoch,
            title="Retired Project",
        )
        ls.install_redactions([], retired=True)

        reh_ret = legacy.handle(
            self.candidate,
            "legacy.rehearse",
            {"rehearsal_id": "reh-retired", "legacy_sources": [{"kind": "local_project_dir", "path": str(retired_dir)}]},
        )
        self.assertFalse(reh_ret["cutover_ready"])
        self.assertFalse(reh_ret["imported"])
        self.assertTrue(any("user_version=2" in sc for sc in reh_ret["stop_conditions"]))

        # Recording committed MAVEN authority against a rehearsal with stop conditions MUST fail!
        freeze = migration.handle(
            self.candidate,
            "migration.freeze.check",
            {"rehearsal_id": "reh-retired", "writers": [{"writer_id": "w1", "writer_type": "local_sqlite", "stopped": True, "fenced": True, "local_write_block": True}]},
        )
        with self.assertRaisesRegex(ValueError, "not cutover-ready"):
            migration.handle(
                self.candidate,
                "migration.authority.record",
                {
                    "rehearsal_id": "reh-retired",
                    "freeze_token": freeze["freeze_token"],
                    "manifest_digest": reh_ret["manifest"]["manifest_digest"],
                    "device_ids": [self.candidate.device_id],
                    "target_authority": "maven",
                    "status": "committed",
                    "owner_confirmed": True,
                },
            )

        # 2. Unsupported legacy record kind fails closed!
        bad_cloud = {
            "project_id": self.proj_b,
            "envelopes": [
                {
                    "record": {
                        "id": str(uuid4()),
                        "written_at": "2026-05-20T00:00:00Z",
                        "kind": "proprietary_binary_blob_v99",
                        "data": {"foo": "bar"},
                    },
                    "history": [],
                }
            ],
        }
        insp = legacy.handle(
            self.candidate,
            "legacy.inspect",
            {"rehearsal_id": "reh-bad-kind", "legacy_sources": [{"kind": "cloud_export", "data": bad_cloud}]},
        )
        self.assertFalse(insp["cutover_ready"])
        self.assertEqual(len(insp["unsupported_gaps"]), 1)

        # 3. Live credential path / secret field rejected immediately!
        with self.assertRaises(ValueError):
            legacy.handle(
                self.candidate,
                "legacy.inspect",
                {"legacy_sources": [{"kind": "local_project_dir", "path": "/Users/example/.ssh/fake"}]},
            )
        with self.assertRaises(ValueError):
            legacy.handle(
                self.candidate,
                "legacy.convert",
                {
                    "rehearsal_id": "reh-sec",
                    "legacy_sources": [{
                        "kind": "cloud_export",
                        "data": {
                            "project_id": self.proj_b,
                            "envelopes": [{
                                "record": {
                                    "id": str(uuid4()),
                                    "written_at": "2026-05-20T00:00:00Z",
                                    "kind": "note",
                                    "data": {"title": "Leak", "api_key": "sk-synthetic-forbidden"},
                                },
                                "history": [],
                            }],
                        },
                    }],
                },
            )

    def test_project_level_redaction_secret_ref_and_standalone_sqlite_convert_pipeline(self) -> None:
        proj_c = str(uuid4())
        proj_d = str(uuid4())
        dir_c = self.tmp / "proj_c"
        ls_c, ids_c = _seed_legacy_project_dir(
            dir_c,
            project_id=proj_c,
            instance_id=self.instance_id,
            recovery_epoch=self.recovery_epoch,
            title="Project C To Erase",
        )
        dir_d = self.tmp / "proj_d"
        ls_d, ids_d = _seed_legacy_project_dir(
            dir_d,
            project_id=proj_d,
            instance_id=self.instance_id,
            recovery_epoch=self.recovery_epoch,
            title="Project D Standalone",
        )
        # Seed a project-level redaction marker for proj_c in a Replica DB
        home_dir = (self.tmp / "home_proj_red").resolve()
        home_dir.mkdir(mode=0o700)
        rep = Replica(home_dir, self.instance_id)
        with rep.locked():
            rep.remember([{"kind": "project", "id": proj_c}])

        # Seed a legacy secret catalog reference (metadata only, no plaintext)
        sec_ref_id = str(uuid4())
        sec_export = {
            "project_id": proj_d,
            "envelopes": [{
                "record": {
                    "id": sec_ref_id,
                    "written_at": "2026-05-18T10:00:00Z",
                    "kind": "setting",
                    "data": {
                        "key": "secret:mail-token",
                        "scope": "project",
                        "value": {"provider": "ssm", "store_id": "synthetic-store", "version": 1},
                        "secret_ref": {"provider": "ssm", "name": "/maven/test/mail-token"},
                    },
                },
                "history": [],
            }],
        }

        conv = legacy.handle(
            self.candidate,
            "legacy.convert",
            {
                "rehearsal_id": "reh-pipe",
                "legacy_sources": [
                    {"kind": "local_sqlite_copy", "path": str(ls_c.path), "project_id": proj_c, "title": "Project C"},
                    {"kind": "local_sqlite_copy", "path": str(ls_d.path), "project_id": proj_d, "title": "Project D"},
                    {"kind": "redaction_replica_db", "path": str(rep.path)},
                    {"kind": "cloud_export", "source_id": "cloud-sec", "data": sec_export},
                ],
            },
        )
        self.assertTrue(conv["cutover_ready"])
        self.assertEqual(conv["summary"]["secret_references"], 1)

        man = migration.handle(
            self.candidate,
            "migration.manifest.create",
            {"rehearsal_id": "reh-pipe", "sources": conv["sources"], "expected_scopes": conv["expected_scopes"]},
        )
        imp = migration.handle(
            self.candidate,
            "migration.import.run",
            {"rehearsal_id": "reh-pipe", "manifest_id": man["manifest_id"], "candidate_isolated": True},
        )
        cmp_res = migration.handle(
            self.candidate,
            "migration.compare",
            {"rehearsal_id": "reh-pipe", "manifest_id": man["manifest_id"]},
        )
        self.assertTrue(cmp_res["passed"])
        self.assertTrue(cmp_res["cutover_ready"])
        self.assertGreater(imp["erased_filtered_count"], 0)

        # Entire proj_c was erased BEFORE data import!
        self.assertEqual(self.candidate.list(project_id=proj_c), [])
        # proj_d imported cleanly, and secret reference is strictly inactive metadata!
        self.assertIsNotNone(self.candidate.get(proj_d, "task", ids_d["task_open"]))
        sec_rec = self.candidate.get(proj_d, "secret_reference_legacy", sec_ref_id)
        self.assertFalse(sec_rec["data"]["active"])
        self.assertTrue(sec_rec["data"]["rebind_required"])

    def test_named_priority_conversion_and_unknown_priority_hold_via_legacy_rehearse(self) -> None:
        pid = str(uuid4())
        t_ids = {name: str(uuid4()) for name in ("urgent", "high", "medium", "low", "unknown")}
        envelopes = [
            {
                "record": {
                    "id": t_ids["urgent"],
                    "written_at": "2026-06-01T10:00:00Z",
                    "kind": "task",
                    "data": {"title": "Task Urgent", "state": "open", "added_on": "2026-06-01", "priority": "urgent"},
                },
                "history": [],
            },
            {
                "record": {
                    "id": t_ids["high"],
                    "written_at": "2026-06-01T10:00:01Z",
                    "kind": "task",
                    "data": {"title": "Task High", "state": "open", "added_on": "2026-06-01", "priority": "high"},
                },
                "history": [],
            },
            {
                "record": {
                    "id": t_ids["medium"],
                    "written_at": "2026-06-01T10:00:02Z",
                    "kind": "task",
                    "data": {"title": "Task Medium", "state": "open", "added_on": "2026-06-01", "priority": "medium"},
                },
                "history": [],
            },
            {
                "record": {
                    "id": t_ids["low"],
                    "written_at": "2026-06-01T10:00:03Z",
                    "kind": "task",
                    "data": {"title": "Task Low", "state": "open", "added_on": "2026-06-01", "priority": "low"},
                },
                "history": [],
            },
            {
                "record": {
                    "id": t_ids["unknown"],
                    "written_at": "2026-06-01T10:00:04Z",
                    "kind": "task",
                    "data": {"title": "Task Unknown Prio", "state": "open", "added_on": "2026-06-01", "priority": "asap"},
                },
                "history": [],
            },
        ]
        sources = [
            {
                "kind": "portfolio_registry_export",
                "data": {"projects": [{"id": pid, "label": "Named Priority Project", "state": "active", "workspaces": []}]},
            },
            {"kind": "cloud_export", "source_id": "cloud-prio", "data": {"project_id": pid, "envelopes": envelopes}},
        ]

        # Synthetic guard on legacy RPC remains enforced.
        with self.assertRaises(ValueError):
            legacy.handle(self.candidate, "legacy.rehearse", {"rehearsal_id": "prod-attempt", "production": True, "legacy_sources": sources})

        reh = legacy.handle(
            self.candidate,
            "legacy.rehearse",
            {"rehearsal_id": "reh-named-prio", "legacy_sources": sources},
        )
        self.assertTrue(reh["imported"])
        self.assertTrue(reh["compare"]["passed"])
        self.assertEqual(reh["import_result"]["held_count"], 1)
        self.assertFalse(reh["cutover_ready"])

        for name, expected_int in (("urgent", 1), ("high", 2), ("medium", 3), ("low", 4)):
            rec = self.candidate.get(pid, "task", t_ids[name])
            self.assertIsNotNone(rec)
            self.assertEqual(rec["data"]["priority"], expected_int)
            self.assertEqual(rec["data"]["legacy_priority"], name)
            self.assertEqual(rec["data"]["_legacy"]["legacy_priority"], name)

        self.assertIsNone(self.candidate.get(pid, "task", t_ids["unknown"]))
        tv = portfolio.task_view(self.candidate, pid)
        self.assertEqual([r["id"] for r in tv], [t_ids["urgent"], t_ids["high"], t_ids["medium"], t_ids["low"]])

    def test_rollback_roundtrip_legacy_taxonomy_deleted_controls_and_active_archived_projects(self) -> None:
        proj_active_1 = str(uuid4())
        proj_active_2 = str(uuid4())
        proj_archived = str(uuid4())
        proj_deleted = str(uuid4())
        ws_1 = str(uuid4())

        # Track exact original legacy payloads for every unmodified record (no hardcoding to one example).
        unmodified_expected: dict[tuple[str, str, str], dict] = {}

        def _env(rid: str, kind: str, data: dict, ts: str) -> dict:
            return {"record": {"id": rid, "written_at": ts, "kind": kind, "data": data}, "history": []}

        # Active Project 1: all 5 task states, plans across states, preferences, decision, reference, risk, outcome, + deleted records.
        t_open_id = str(uuid4())
        t_prog_id = str(uuid4())
        t_blk_id = str(uuid4())
        t_done_id = str(uuid4())
        t_canc_id = str(uuid4())
        t_mod_id = str(uuid4())

        t_open_data = {"title": "Open Task", "state": "open", "added_on": "2026-06-01", "priority": "urgent"}
        t_prog_data = {"title": "In Progress Task", "state": "in_progress", "added_on": "2026-06-01", "priority": "high"}
        t_blk_data = {"title": "Blocked Task", "state": "blocked", "added_on": "2026-06-01", "priority": "medium"}
        t_done_data = {"title": "Completed Task", "state": "completed", "added_on": "2026-06-01", "priority": "low"}
        t_canc_data = {"title": "Cancelled Task No Prio", "state": "cancelled", "added_on": "2026-06-01"}
        t_mod_data = {"title": "Edited Post-Cutover", "state": "open", "added_on": "2026-06-02", "priority": "P2"}

        for rid, d in (
            (t_open_id, t_open_data),
            (t_prog_id, t_prog_data),
            (t_blk_id, t_blk_data),
            (t_done_id, t_done_data),
            (t_canc_id, t_canc_data),
        ):
            unmodified_expected[(proj_active_1, "task", rid)] = d

        plan_approved_id = str(uuid4())
        plan_proposed_id = str(uuid4())
        plan_done_id = str(uuid4())
        plan_superseded_id = str(uuid4())
        plan_mod_id = str(uuid4())
        plan_post_erased_id = str(uuid4())

        plan_approved_data = {
            "task_id": t_open_id,
            "steps": ["Inspect exporter", "Verify rollback counts", "Verify full data"],
            "state": "approved",
            "completion_check": "All rollback checks pass",
        }
        plan_proposed_data = {
            "task_id": t_prog_id,
            "steps": ["Draft runbook"],
            "state": "proposed",
            "completion_check": "Reviewed by owner",
        }
        plan_done_data = {
            "task_id": t_done_id,
            "steps": ["Archive legacy fixture"],
            "state": "done",
            "completion_check": "Digest recorded",
        }
        plan_superseded_data = {
            "task_id": t_blk_id,
            "steps": ["Old migration step"],
            "state": "superseded",
            "completion_check": "Replaced by v2",
        }
        plan_mod_data = {
            "task_id": t_prog_id,
            "steps": ["Complete after cutover"],
            "state": "approved",
            "completion_check": "Done post-cutover",
        }
        plan_post_erased_data = {
            "task_id": t_open_id,
            "steps": ["Erase post-cutover via knowledge kind"],
            "state": "proposed",
            "completion_check": "Removed",
        }
        for rid, d in (
            (plan_approved_id, plan_approved_data),
            (plan_proposed_id, plan_proposed_data),
            (plan_done_id, plan_done_data),
            (plan_superseded_id, plan_superseded_data),
        ):
            unmodified_expected[(proj_active_1, "plan", rid)] = d

        pref_proj_id = str(uuid4())
        pref_post_erased_id = str(uuid4())
        pref_proj_data = {
            "title": "Concise status updates",
            "summary": "Lead with test evidence and counts",
            "scope": "project",
        }
        pref_post_erased_data = {
            "title": "Erased preference",
            "summary": "Should be deleted by legacy-kind control",
            "scope": "project",
        }
        unmodified_expected[(proj_active_1, "preference", pref_proj_id)] = pref_proj_data

        dec_id = str(uuid4())
        ref_retired_id = str(uuid4())
        risk_mitigated_id = str(uuid4())
        outcome_id = str(uuid4())
        tomb_id = str(uuid4())
        replica_redacted_id = str(uuid4())

        dec_data = {"title": "Keep rollback lossless", "state": "superseded", "rationale": "Superseded by v2 spec"}
        ref_retired_data = {
            "name": "Legacy Topology",
            "read_when": "Comparing pre-cutover schema",
            "state": "retired",
            "as_of": "2026-06-01",
            "body": "Original reference body text.",
        }
        risk_mitigated_data = {
            "title": "Clock skew risk",
            "state": "mitigated",
            "description": "Mitigated by digest ancestry proofs",
        }
        outcome_data = {
            "title": "Rehearsal baseline",
            "occurred_on": "2026-06-15",
            "observed": "Zero defects observed",
        }
        unmodified_expected[(proj_active_1, "decision", dec_id)] = dec_data
        unmodified_expected[(proj_active_1, "reference", ref_retired_id)] = ref_retired_data
        unmodified_expected[(proj_active_1, "risk", risk_mitigated_id)] = risk_mitigated_data
        unmodified_expected[(proj_active_1, "outcome", outcome_id)] = outcome_data

        # Active Project 2 (folderless): preference + note.
        pref_nexus_id = str(uuid4())
        pref_nexus_data = {"title": "Global review style", "summary": "Always run isolated tests", "scope": "nexus"}
        note_a2_id = str(uuid4())
        note_a2_data = {"title": "Folderless Note", "body": "Knowledge-only active project note"}
        unmodified_expected[(proj_active_2, "preference", pref_nexus_id)] = pref_nexus_data
        unmodified_expected[(proj_active_2, "note", note_a2_id)] = note_a2_data

        # Archived Project: task + decision + plan + preference (must all survive rollback under archived project!).
        arch_task_id = str(uuid4())
        arch_dec_id = str(uuid4())
        arch_plan_id = str(uuid4())
        arch_pref_id = str(uuid4())
        arch_task_data = {"title": "Archived Final Task", "state": "completed", "added_on": "2026-03-10", "priority": "low"}
        arch_dec_data = {"title": "Archive Decision", "state": "accepted", "rationale": "Project completed cleanly"}
        arch_plan_data = {"task_id": arch_task_id, "steps": ["Close out"], "state": "done", "completion_check": "Archived"}
        arch_pref_data = {"title": "Archived Pref", "summary": "Retain read-only history", "scope": "project"}
        unmodified_expected[(proj_archived, "task", arch_task_id)] = arch_task_data
        unmodified_expected[(proj_archived, "decision", arch_dec_id)] = arch_dec_data
        unmodified_expected[(proj_archived, "plan", arch_plan_id)] = arch_plan_data
        unmodified_expected[(proj_archived, "preference", arch_pref_id)] = arch_pref_data

        # Deleted Project: task that must be completely excluded by Replica project redaction!
        del_task_id = str(uuid4())

        home_dir = (self.tmp / "home_taxonomy_rb").resolve()
        home_dir.mkdir(mode=0o700)
        rep = Replica(home_dir, self.instance_id)
        with rep.locked():
            rep.remember([
                {"kind": "project", "id": proj_deleted},
                {"kind": "project_record", "project_id": proj_active_1, "id": replica_redacted_id},
            ])

        registry_export = {
            "projects": [
                {
                    "id": proj_active_1,
                    "label": "Active Workspace One",
                    "description": "Primary active project",
                    "state": "active",
                    "revision": "a" * 64,
                    "is_nexus": False,
                    "workspaces": [{"id": ws_1, "machine_id": "mac-1", "path": "/work/active-one"}],
                },
                {
                    "id": proj_active_2,
                    "label": "Active Cloud Two",
                    "description": "Folderless active project",
                    "state": "active",
                    "revision": "b" * 64,
                    "is_nexus": False,
                    "workspaces": [],
                },
                {
                    "id": proj_archived,
                    "label": "Archived Legacy Project",
                    "description": "Completed and archived",
                    "state": "archived",
                    "revision": "c" * 64,
                    "is_nexus": False,
                    "workspaces": [],
                },
                {
                    "id": proj_deleted,
                    "label": "Deleted Project",
                    "description": "Erased by Replica control",
                    "state": "active",
                    "revision": "d" * 64,
                    "is_nexus": False,
                    "workspaces": [],
                },
            ]
        }

        sources = [
            {"kind": "redaction_replica_db", "path": str(rep.path)},
            {"kind": "portfolio_registry_export", "data": registry_export},
            {
                "kind": "cloud_export",
                "source_id": "cloud-active-1",
                "data": {
                    "project_id": proj_active_1,
                    "envelopes": [
                        _env(t_open_id, "task", t_open_data, "2026-06-01T10:00:00Z"),
                        _env(t_prog_id, "task", t_prog_data, "2026-06-01T10:00:01Z"),
                        _env(t_blk_id, "task", t_blk_data, "2026-06-01T10:00:02Z"),
                        _env(t_done_id, "task", t_done_data, "2026-06-01T10:00:03Z"),
                        _env(t_canc_id, "task", t_canc_data, "2026-06-01T10:00:04Z"),
                        _env(t_mod_id, "task", t_mod_data, "2026-06-01T10:00:05Z"),
                        _env(plan_approved_id, "plan", plan_approved_data, "2026-06-01T10:00:06Z"),
                        _env(plan_proposed_id, "plan", plan_proposed_data, "2026-06-01T10:00:07Z"),
                        _env(plan_done_id, "plan", plan_done_data, "2026-06-01T10:00:08Z"),
                        _env(plan_superseded_id, "plan", plan_superseded_data, "2026-06-01T10:00:09Z"),
                        _env(plan_mod_id, "plan", plan_mod_data, "2026-06-01T10:00:10Z"),
                        _env(plan_post_erased_id, "plan", plan_post_erased_data, "2026-06-01T10:00:11Z"),
                        _env(pref_proj_id, "preference", pref_proj_data, "2026-06-01T10:00:12Z"),
                        _env(pref_post_erased_id, "preference", pref_post_erased_data, "2026-06-01T10:00:13Z"),
                        _env(dec_id, "decision", dec_data, "2026-06-01T10:00:14Z"),
                        _env(ref_retired_id, "reference", ref_retired_data, "2026-06-01T10:00:15Z"),
                        _env(risk_mitigated_id, "risk", risk_mitigated_data, "2026-06-01T10:00:16Z"),
                        _env(outcome_id, "outcome", outcome_data, "2026-06-01T10:00:17Z"),
                        {"record": {"id": tomb_id, "written_at": "2026-06-01T10:00:18Z", "erased": True}, "history": []},
                        _env(replica_redacted_id, "decision", {"title": "Secret Redacted", "state": "accepted", "rationale": "Gone"}, "2026-06-01T10:00:19Z"),
                    ],
                },
            },
            {
                "kind": "cloud_export",
                "source_id": "cloud-active-2",
                "data": {
                    "project_id": proj_active_2,
                    "envelopes": [
                        _env(pref_nexus_id, "preference", pref_nexus_data, "2026-06-02T10:00:00Z"),
                        _env(note_a2_id, "note", note_a2_data, "2026-06-02T10:00:01Z"),
                    ],
                },
            },
            {
                "kind": "cloud_export",
                "source_id": "cloud-archived",
                "data": {
                    "project_id": proj_archived,
                    "envelopes": [
                        _env(arch_task_id, "task", arch_task_data, "2026-03-10T10:00:00Z"),
                        _env(arch_dec_id, "decision", arch_dec_data, "2026-03-10T10:00:01Z"),
                        _env(arch_plan_id, "plan", arch_plan_data, "2026-03-10T10:00:02Z"),
                        _env(arch_pref_id, "preference", arch_pref_data, "2026-03-10T10:00:03Z"),
                    ],
                },
            },
            {
                "kind": "cloud_export",
                "source_id": "cloud-deleted",
                "data": {
                    "project_id": proj_deleted,
                    "envelopes": [
                        _env(del_task_id, "task", {"title": "Deleted Project Task", "state": "open", "added_on": "2026-06-01"}, "2026-06-01T00:00:00Z"),
                    ],
                },
            },
        ]

        reh = legacy.handle(
            self.candidate,
            "legacy.rehearse",
            {"rehearsal_id": "reh-taxonomy-rb", "legacy_sources": sources},
        )
        self.assertTrue(reh["cutover_ready"])
        self.assertTrue(reh["compare"]["passed"])

        # Post-cutover edits: modify one task priority + mark one plan historical (-> done) + add MAVEN turn.
        cur_t = self.candidate.get(proj_active_1, "task", t_mod_id)
        self.candidate.put(
            proj_active_1,
            "task",
            t_mod_id,
            {**cur_t["data"], "priority": 1},
            expected=cur_t["revision"],
            request_id="edit-task-prio",
        )
        cur_p = self.candidate.get(proj_active_1, "knowledge", plan_mod_id)
        self.candidate.put(
            proj_active_1,
            "knowledge",
            plan_mod_id,
            {**cur_p["data"], "status": "historical"},
            expected=cur_p["revision"],
            request_id="edit-plan-done",
        )
        self.candidate.put(
            proj_active_1,
            "turn",
            "hm-turn-taxonomy",
            {"speaker": "owner", "text": "MAVEN-only turn"},
            expected=None,
            request_id="hm-turn-tax",
        )

        freeze = migration.handle(
            self.candidate,
            "migration.freeze.check",
            {"rehearsal_id": "reh-taxonomy-rb", "writers": [{"writer_id": "local", "writer_type": "local_sqlite", "stopped": True, "fenced": True, "local_write_block": True}]},
        )
        post_controls = [
            {"control_type": "erasure", "target": {"project_id": proj_active_1, "kind": "knowledge", "record_id": plan_post_erased_id}},
            {"control_type": "erasure", "target": {"project_id": proj_active_1, "kind": "preference", "record_id": pref_post_erased_id}},
        ]
        supp_path = self.tmp / "taxonomy_rb_supp.enc.json"
        supp_key = "synthetic-taxonomy-rb-key-2026"
        rb = migration.handle(
            self.candidate,
            "migration.rollback.export",
            {
                "rehearsal_id": "reh-taxonomy-rb",
                "freeze_token": freeze["freeze_token"],
                "supplement_path": str(supp_path),
                "supplement_key": supp_key,
                "post_cutover_controls": post_controls,
            },
        )
        self.assertTrue(rb["safe_to_reopen_legacy"])

        ver_supp = migration.handle(
            self.candidate,
            "migration.rollback.verify_supplement",
            {
                "supplement_path": str(supp_path),
                "supplement_key": supp_key,
                "expected_erased_ids": [plan_post_erased_id, pref_post_erased_id, tomb_id, replica_redacted_id, del_task_id, proj_deleted],
            },
        )
        self.assertTrue(ver_supp["verified"])
        self.assertEqual({r["kind"] for r in ver_supp["records"]}, {"turn", "workspace_pending"})

        # Pre-seed isolated legacy copy with stale erased records across both legacy & MAVEN kinds.
        legacy_copy = self.tmp / "isolated_taxonomy_legacy.json"
        legacy_copy.write_text(
            json.dumps({
                "records": {
                    f"{proj_active_1}|plan|{plan_post_erased_id}": {"project_id": proj_active_1, "kind": "plan", "id": plan_post_erased_id, "data": plan_post_erased_data},
                    f"{proj_active_1}|preference|{pref_post_erased_id}": {"project_id": proj_active_1, "kind": "preference", "id": pref_post_erased_id, "data": pref_post_erased_data},
                    f"{proj_active_1}|decision|{replica_redacted_id}": {"project_id": proj_active_1, "kind": "decision", "id": replica_redacted_id, "data": {"title": "Stale Redacted"}},
                    f"{proj_deleted}|task|{del_task_id}": {"project_id": proj_deleted, "kind": "task", "id": del_task_id, "data": {"title": "Stale Deleted Proj"}},
                    f"{proj_deleted}|project|{proj_deleted}": {"project_id": proj_deleted, "kind": "project", "id": proj_deleted, "data": {"title": "Deleted Project"}},
                },
                "held_external_actions": [],
                "erased_keys": [],
            }),
            encoding="utf-8",
        )

        applied = migration.handle(
            self.candidate,
            "migration.rollback.apply",
            {
                "rollback_id": rb["rollback_id"],
                "legacy_target_path": str(legacy_copy),
                "owner_confirmed": True,
                "post_cutover_controls": post_controls,
            },
        )
        self.assertTrue(applied["independent_verification_passed"])
        self.assertEqual(applied["verification_defects"], [])
        self.assertEqual(applied["erased_removed_count"], 5)
        self.assertEqual(applied["counts_by_kind"], applied["expected_counts_by_kind"])
        self.assertEqual(applied["counts_by_project"], applied["expected_counts_by_project"])

        # Exact expected counts across all active + archived projects and legacy kinds!
        self.assertEqual(
            applied["counts_by_kind"],
            {
                "decision": 2,
                "note": 1,
                "outcome": 1,
                "plan": 6,
                "preference": 3,
                "project": 3,
                "reference": 1,
                "risk": 1,
                "task": 7,
            },
        )
        self.assertEqual(
            applied["counts_by_project"],
            {proj_active_1: 17, proj_active_2: 3, proj_archived: 5},
        )
        self.assertNotIn(proj_deleted, applied["counts_by_project"])

        written = json.loads(legacy_copy.read_text(encoding="utf-8"))["records"]
        # Verify active and archived project states roundtripped faithfully.
        self.assertEqual(written[f"{proj_active_1}|project|{proj_active_1}"]["data"]["state"], "active")
        self.assertEqual(written[f"{proj_active_2}|project|{proj_active_2}"]["data"]["state"], "active")
        self.assertEqual(written[f"{proj_archived}|project|{proj_archived}"]["data"]["state"], "archived")

        # Verify FULL DATA equality for EVERY unmodified record across tasks, plans, preferences, and knowledge!
        for (pid, lkind, rid), expected_data in unmodified_expected.items():
            key = f"{pid}|{lkind}|{rid}"
            self.assertIn(key, written, f"missing unmodified record {key}")
            self.assertEqual(written[key]["kind"], lkind)
            self.assertEqual(written[key]["data"], expected_data, f"full data mismatch for {key}")

        # Verify post-cutover edits preserved cleanly.
        self.assertEqual(written[f"{proj_active_1}|task|{t_mod_id}"]["data"]["priority"], 1)
        self.assertEqual(written[f"{proj_active_1}|plan|{plan_mod_id}"]["data"]["state"], "done")

        # Tampering with a written record causes independent rollback verification to fail with full data mismatch!
        tampered_obj = json.loads(legacy_copy.read_text(encoding="utf-8"))
        tampered_obj["records"][f"{proj_active_1}|plan|{plan_approved_id}"]["data"]["steps"].append("tampered")
        legacy_copy.write_text(json.dumps(tampered_obj), encoding="utf-8")
        recheck = migration._verify_applied_rollback(
            self.candidate,
            legacy_copy,
            rb["legacy_delta"],
            [],
            set(),
        )
        self.assertFalse(recheck["independent_verification_passed"])
        self.assertTrue(any("full data mismatch" in d["defect"] for d in recheck["verification_defects"]))


if __name__ == "__main__":
    unittest.main()

"""Isolated unit tests for tools.maven.portfolio_import (production offline import & rollback).

Uses synthetic in-memory official portfolio project dicts and standard reconciliation
envelopes built with tools.reconcile_records. Never accesses live profiles, credentials,
network providers, or production paths.
"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4

from tools import portfolio_records as legacy_pr
from tools import reconcile_records as rr
from tools.maven import legacy, migration, portfolio, portfolio_import, recovery
from tools.maven.store import Store


def _env(project_id: str, origin: str, std_envelope: dict) -> dict:
    return {
        "project_id": project_id,
        "origin": origin,
        "record": std_envelope["record"],
        "history": std_envelope["history"],
    }


def _project_dict(
    project_id: str,
    *,
    label: str = "Alpha",
    description: str = "",
    state: str = "active",
    is_nexus: bool = False,
    workspaces: list[dict] | None = None,
) -> dict:
    return {
        "id": project_id,
        "label": label,
        "description": description,
        "state": state,
        "revision": "a" * 64,
        "is_nexus": is_nexus,
        "workspaces": workspaces or [],
    }


def _workspace_dict(ws_id: str, *, machine_id: str = "mac-1", path: str = "/work/alpha") -> dict:
    return {
        "id": ws_id,
        "machine_id": machine_id,
        "path": path,
        "attached_at": "2026-06-01T00:00:00+00:00",
        "last_sync": "2026-06-10T00:00:00+00:00",
        "last_reconcile": "2026-06-10T00:00:00+00:00",
        "status": "ok",
        "pending": 0,
    }


class PortfolioImportTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hm_portfolio_import_test_")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "prod_store")
        self.supp_key = "offline-rollback-supplement-test-key-2026"
        self.proj_a = str(uuid4())
        self.proj_b = str(uuid4())
        self.ws_1 = str(uuid4())
        self.ws_2 = str(uuid4())

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_full_reconciliation_dedup_local_only_tombstone_descendants_holds_and_priorities(self) -> None:
        projects = [
            _project_dict(
                self.proj_a,
                label="Alpha Workspace Project",
                description="Primary workspace project",
                state="active",
                is_nexus=True,
                workspaces=[_workspace_dict(self.ws_1, machine_id="mac-1", path="/work/alpha")],
            ),
            _project_dict(
                self.proj_b,
                label="Beta Folderless Project",
                description="Cloud-only project",
                state="active",
                workspaces=[],
            ),
        ]

        # 1. Exact duplicate across cloud + ws_1 + ws_2 with complete history (deduplicated!).
        dup_id = str(uuid4())
        dup_v1 = rr.make_change(
            None,
            "task",
            {"title": "Duplicate Task v1", "state": "open", "added_on": "2026-06-01", "priority": "low"},
            "Initial",
            record_id=dup_id,
        )
        dup_v2 = rr.make_change(
            dup_v1,
            "task",
            {"title": "Duplicate Task v2", "state": "in_progress", "added_on": "2026-06-01", "priority": "urgent"},
            "Escalated to urgent",
            record_id=dup_id,
        )

        # 2. Local-only record (present ONLY in ws_1, absent from cloud -> preserved!).
        local_only_id = str(uuid4())
        local_only_env = rr.make_change(
            None,
            "decision",
            {"title": "Local Offline Decision", "state": "accepted", "rationale": "Created while disconnected"},
            "Offline decision",
            record_id=local_only_id,
        )

        # 3. Tombstone wins even when live copy has a LATER written_at timestamp!
        tomb_id = str(uuid4())
        tomb_early = {
            "record": {"id": tomb_id, "written_at": "2026-05-01T00:00:00Z", "erased": True},
            "history": [],
        }
        tomb_later_live = {
            "record": {
                "id": tomb_id,
                "written_at": "2026-06-20T23:59:59Z",
                "kind": "task",
                "data": {"title": "Must Not Resurrect", "state": "open", "added_on": "2026-06-20", "priority": "high"},
            },
            "history": [],
        }

        # 4. Proved descendant with clock skew (v2 written_at EARLIER than v1, yet v1 in v2.history -> v2 wins!).
        desc_id = str(uuid4())
        desc_v1 = {
            "record": {
                "id": desc_id,
                "written_at": "2026-06-15T12:00:00Z",
                "kind": "task",
                "data": {"title": "Descendant v1", "state": "open", "added_on": "2026-06-10", "priority": "medium"},
            },
            "history": [],
        }
        desc_v2 = {
            "record": {
                "id": desc_id,
                "written_at": "2026-06-14T08:00:00Z",  # Earlier clock, but proves ancestry!
                "kind": "task",
                "data": {"title": "Descendant v2", "state": "blocked", "added_on": "2026-06-10", "priority": "high"},
            },
            "history": [{"record": desc_v1["record"], "reason": "Offline clock-skewed descendant"}],
        }

        # 5. Explicitly merged diamond via combine_history (v3 proves ancestry from v1, v2a, v2b -> v3 wins!).
        merge_id = str(uuid4())
        m_v1 = rr.make_change(
            None,
            "task",
            {"title": "Merged Task Base", "state": "open", "added_on": "2026-06-01", "priority": "low"},
            "Base",
            record_id=merge_id,
        )
        m_v2a = rr.make_change(
            m_v1,
            "task",
            {"title": "Merged Task A", "state": "in_progress", "added_on": "2026-06-01", "priority": "medium"},
            "Branch A",
            record_id=merge_id,
        )
        m_v2b = rr.make_change(
            m_v1,
            "task",
            {"title": "Merged Task B", "state": "open", "added_on": "2026-06-01", "priority": "high"},
            "Branch B",
            record_id=merge_id,
        )
        m_v3_rec = {
            "id": merge_id,
            "written_at": "2026-06-18T10:00:00Z",
            "kind": "task",
            "data": {"title": "Merged Task Resolved", "state": "in_progress", "added_on": "2026-06-01", "priority": "low"},
        }
        m_v3 = rr.combine_history(m_v3_rec, [m_v2a, m_v2b], "Reconciled A and B")

        # 6. Ambiguous divergent fork (ws_2 has MUCH later timestamp, NO last-write-wins -> held privately!).
        fork_id = str(uuid4())
        f_v1 = {
            "record": {
                "id": fork_id,
                "written_at": "2026-06-01T10:00:00Z",
                "kind": "task",
                "data": {"title": "Fork Base", "state": "open", "added_on": "2026-06-01", "priority": "medium"},
            },
            "history": [],
        }
        f_v2a = {
            "record": {
                "id": fork_id,
                "written_at": "2026-06-02T10:00:00Z",
                "kind": "task",
                "data": {"title": "Fork Branch A Secretive", "state": "in_progress", "added_on": "2026-06-01", "priority": "high"},
            },
            "history": [{"record": f_v1["record"], "reason": "Edit A"}],
        }
        f_v2b = {
            "record": {
                "id": fork_id,
                "written_at": "2026-06-25T23:00:00Z",  # Later timestamp MUST NOT win!
                "kind": "task",
                "data": {"title": "Fork Branch B Secretive", "state": "completed", "added_on": "2026-06-01", "priority": "urgent"},
            },
            "history": [{"record": f_v1["record"], "reason": "Edit B"}],
        }

        # 7. Disjoint unproved histories (later timestamp without ancestry -> held privately!).
        disjoint_id = str(uuid4())
        d_a = {
            "record": {
                "id": disjoint_id,
                "written_at": "2026-06-01T00:00:00Z",
                "kind": "note",
                "data": {"title": "Disjoint Alpha", "body": "Origin cloud body"},
            },
            "history": [],
        }
        d_b = {
            "record": {
                "id": disjoint_id,
                "written_at": "2026-06-28T00:00:00Z",
                "kind": "note",
                "data": {"title": "Disjoint Beta", "body": "Origin workspace body without ancestry"},
            },
            "history": [],
        }

        # 8. Task with unknown priority ("critical") -> held privately!
        unk_prio_id = str(uuid4())
        unk_prio_env = rr.make_change(
            None,
            "task",
            {"title": "Unknown Priority Hold", "state": "open", "added_on": "2026-06-01", "priority": "critical"},
            "Unknown priority",
            record_id=unk_prio_id,
        )

        # 9. Cross-project moved task pair (A -> B) with named priority "medium".
        moved_src_id = str(uuid4())
        moved_dst_id = legacy_pr.moved_task_id(self.proj_b, self.proj_a, moved_src_id)
        moved_src_env = rr.make_change(
            None,
            "task",
            {
                "title": "Relocated Portfolio Task",
                "state": "cancelled",
                "added_on": "2026-06-02",
                "priority": "medium",
                "reassigned_to": {"project_id": self.proj_b, "id": moved_dst_id},
            },
            "Moved to Beta",
            record_id=moved_src_id,
        )
        moved_dst_env = rr.make_change(
            None,
            "task",
            {
                "title": "Relocated Portfolio Task",
                "state": "open",
                "added_on": "2026-06-02",
                "priority": "medium",
                "reassigned_from": {"project_id": self.proj_a, "id": moved_src_id, "revision": "b" * 64},
            },
            "Received from Alpha",
            record_id=moved_dst_id,
        )

        envelopes = [
            _env(self.proj_a, "cloud", dup_v2),
            _env(self.proj_a, self.ws_1, dup_v2),
            _env(self.proj_a, self.ws_2, dup_v2),
            _env(self.proj_a, self.ws_1, local_only_env),
            _env(self.proj_a, self.ws_1, tomb_early),
            _env(self.proj_a, "cloud", tomb_later_live),
            _env(self.proj_a, "cloud", desc_v1),
            _env(self.proj_a, self.ws_1, desc_v2),
            _env(self.proj_a, "cloud", m_v1),
            _env(self.proj_a, self.ws_1, m_v2a),
            _env(self.proj_a, self.ws_2, m_v2b),
            _env(self.proj_a, str(uuid4()), m_v3),
            _env(self.proj_a, "cloud", f_v1),
            _env(self.proj_a, self.ws_1, f_v2a),
            _env(self.proj_a, self.ws_2, f_v2b),
            _env(self.proj_a, "cloud", d_a),
            _env(self.proj_a, self.ws_1, d_b),
            _env(self.proj_b, "cloud", unk_prio_env),
            _env(self.proj_a, "cloud", moved_src_env),
            _env(self.proj_b, "cloud", moved_dst_env),
        ]

        res = portfolio_import.import_portfolio(
            self.store,
            projects=projects,
            envelopes=envelopes,
            rehearsal_id="prod-import-1",
        )
        json.dumps(res)

        # Aggregate counts & independent verification.
        self.assertIs(type(res["held"]), int)
        self.assertEqual(res["held"], 3)  # fork_id, disjoint_id, unk_prio_id
        self.assertEqual(res["projects"], 2)
        self.assertEqual(res["workspaces_pending"], 1)
        self.assertEqual(res["imported"], 6)  # dup, local_only, desc, merge, moved_src, moved_dst
        self.assertEqual(res["deduplicated"], 2)  # 3 copies of dup_v2 collapsed -> 2 duplicates removed
        self.assertEqual(res["local_only"], 1)  # local_only_env
        self.assertEqual(res["proved_descendants"], 2)  # desc_v2 and m_v3
        self.assertEqual(res["tombstones"], 1)
        self.assertEqual(res["tombstones_superseded_live"], 1)
        self.assertTrue(res["verified"])
        self.assertTrue(res["verification"]["passed"])
        self.assertFalse(res["cutover_ready"])  # 3 holds remain!

        # Production candidate is held by activation gate until operator release,
        # and is NOT poisoned with rehearsal tables (migration_manifests / maven_rehearsal).
        self.assertTrue(res["recovery_held"])
        self.assertTrue(recovery.held(self.store))
        tables = {
            r[0]
            for r in self.store.db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        self.assertNotIn("migration_manifests", tables)
        self.assertNotIn("maven_rehearsal", tables)

        # Projects & pending workspace checks.
        pa = self.store.get(self.proj_a, "project", self.proj_a)
        pb = self.store.get(self.proj_b, "project", self.proj_b)
        self.assertEqual(pa["data"]["title"], "Alpha Workspace Project")
        self.assertTrue(pa["data"]["is_nexus"])
        self.assertEqual(pb["data"]["project_mode"], "knowledge_only")
        self.assertTrue(pb["data"]["folderless"])
        self.assertEqual(self.store.list(kind="workspace"), [])
        self.assertEqual(len(self.store.list(kind="workspace_pending")), 1)

        # Named priority conversion + original preservation + complete history.
        dup_rec = self.store.get(self.proj_a, "task", dup_id)
        self.assertEqual(dup_rec["data"]["priority"], 1)
        self.assertEqual(dup_rec["data"]["legacy_priority"], "urgent")
        self.assertEqual(dup_rec["data"]["_legacy"]["legacy_priority"], "urgent")
        self.assertEqual(len(dup_rec["data"]["legacy_history"]), 1)

        desc_rec = self.store.get(self.proj_a, "task", desc_id)
        self.assertEqual(desc_rec["data"]["title"], "Descendant v2")
        self.assertEqual(desc_rec["data"]["priority"], 2)
        self.assertEqual(desc_rec["data"]["legacy_priority"], "high")
        self.assertEqual(desc_rec["data"]["display_state"], "Blocked")

        merge_rec = self.store.get(self.proj_a, "task", merge_id)
        self.assertEqual(merge_rec["data"]["title"], "Merged Task Resolved")
        self.assertEqual(merge_rec["data"]["priority"], 4)
        self.assertEqual(merge_rec["data"]["legacy_priority"], "low")
        self.assertEqual(len(merge_rec["data"]["legacy_history"]), 4)

        moved_dst = self.store.get(self.proj_b, "task", moved_dst_id)
        self.assertEqual(moved_dst["data"]["priority"], 3)
        self.assertEqual(moved_dst["data"]["legacy_priority"], "medium")

        # Local-only knowledge searchable.
        hits = portfolio.handle(self.store, "knowledge.search", {"query": "Offline Decision"})["items"]
        self.assertEqual([h["id"] for h in hits], [local_only_id])

        # Portfolio task_view hides moved stub and orders urgent(1) < high(2) < medium(3) < low(4).
        tv = portfolio.task_view(self.store)
        self.assertEqual([r["id"] for r in tv], [dup_id, desc_id, moved_dst_id, merge_id])

        # Tombstone won and store rejects resurrection!
        self.assertIsNone(self.store.get(self.proj_a, "task", tomb_id))
        with self.assertRaises(ValueError):
            self.store.put(
                self.proj_a,
                "task",
                tomb_id,
                {"title": "Resurrect Attempt", "state": "open", "priority": 2},
                expected=None,
                request_id="resurrect-tomb",
            )

        # Held records are strictly private: absent from store, search, task_view, and export_records!
        for held_pid, held_rid in (
            (self.proj_a, fork_id),
            (self.proj_a, disjoint_id),
            (self.proj_b, unk_prio_id),
        ):
            self.assertIsNone(self.store.get(held_pid, "task", held_rid))
            self.assertIsNone(self.store.get(held_pid, "knowledge", held_rid))
        self.assertEqual(self.store.search("Secretive"), [])
        self.assertEqual(self.store.search("Disjoint"), [])
        self.assertEqual(self.store.search("Unknown Priority Hold"), [])
        exported_ids = {r["id"] for r in self.store.export_records()}
        self.assertNotIn(fork_id, exported_ids)
        self.assertNotIn(disjoint_id, exported_ids)
        self.assertNotIn(unk_prio_id, exported_ids)

        # Private holds retain ALL branches & origins locally for owner review.
        holds = portfolio_import.list_holds(self.store, rehearsal_id="prod-import-1")
        self.assertEqual(len(holds), 3)
        holds_by_rid = {h["record_id"]: h for h in holds}
        self.assertEqual(len(holds_by_rid[fork_id]["payload"]["branches"]), 3)
        self.assertEqual(len(holds_by_rid[disjoint_id]["payload"]["branches"]), 2)
        self.assertEqual(holds_by_rid[unk_prio_id]["kind"], "task_priority_unknown")

        # Idempotent re-run with exact same rehearsal_id & inputs produces zero duplicates.
        res_retry = portfolio_import.import_portfolio(
            self.store,
            projects=projects,
            envelopes=envelopes,
            rehearsal_id="prod-import-1",
        )
        self.assertEqual(res_retry["imported"], 0)
        self.assertEqual(res_retry["projects"], 0)
        self.assertEqual(res_retry["held"], 3)
        self.assertEqual(len(portfolio_import.list_holds(self.store, rehearsal_id="prod-import-1")), 3)
        self.assertTrue(res_retry["verified"])

        # Re-running with conflicting bytes for previously accepted record fails closed!
        mutated = json.loads(json.dumps(envelopes))
        mutated[3]["record"]["data"]["title"] = "Tampered Offline Decision"
        with self.assertRaisesRegex(ValueError, "conflicting bytes"):
            portfolio_import.import_portfolio(
                self.store,
                projects=projects,
                envelopes=mutated,
                rehearsal_id="prod-import-1",
            )

        # Independent verify_portfolio catches post-import tampering!
        cur_dup = self.store.get(self.proj_a, "task", dup_id)
        self.store.put(
            self.proj_a,
            "task",
            dup_id,
            {**cur_dup["data"], "title": "Corrupted Title"},
            expected=cur_dup["revision"],
            request_id="tamper-verify",
        )
        ver_after_tamper = portfolio_import.verify_portfolio(
            self.store,
            projects=projects,
            envelopes=envelopes,
            rehearsal_id="prod-import-1",
        )
        self.assertFalse(ver_after_tamper["passed"])
        self.assertTrue(any("title mismatch" in d["defect"] for d in ver_after_tamper["defects"]))

    def test_incomparable_histories_same_current_and_same_origin_conflict_held(self) -> None:
        projects = [_project_dict(self.proj_a, label="History Edge Cases")]

        # Case A: Same current record, strict superset history -> superset wins!
        sup_id = str(uuid4())
        v0 = {
            "id": sup_id,
            "written_at": "2026-06-01T00:00:00Z",
            "kind": "note",
            "data": {"title": "Note", "body": "v0"},
        }
        v1 = {
            "id": sup_id,
            "written_at": "2026-06-02T00:00:00Z",
            "kind": "note",
            "data": {"title": "Note", "body": "v1"},
        }
        v2 = {
            "id": sup_id,
            "written_at": "2026-06-03T00:00:00Z",
            "kind": "note",
            "data": {"title": "Note", "body": "v2"},
        }
        env_partial = {"record": v2, "history": [{"record": v1, "reason": "v1->v2"}]}
        env_complete = {
            "record": v2,
            "history": [{"record": v0, "reason": "v0->v1"}, {"record": v1, "reason": "v1->v2"}],
        }

        # Case B: Same current record, incomparable histories -> held privately!
        inc_id = str(uuid4())
        inc_cur = {
            "id": inc_id,
            "written_at": "2026-06-05T00:00:00Z",
            "kind": "note",
            "data": {"title": "Same Cur", "body": "final"},
        }
        inc_h1 = {
            "id": inc_id,
            "written_at": "2026-06-01T00:00:00Z",
            "kind": "note",
            "data": {"title": "Same Cur", "body": "hist A"},
        }
        inc_h2 = {
            "id": inc_id,
            "written_at": "2026-06-02T00:00:00Z",
            "kind": "note",
            "data": {"title": "Same Cur", "body": "hist B"},
        }
        inc_env_a = {"record": inc_cur, "history": [{"record": inc_h1, "reason": "path A"}]}
        inc_env_b = {"record": inc_cur, "history": [{"record": inc_h2, "reason": "path B"}]}

        # Case C: Same origin ("cloud") presents two conflicting envelopes -> held privately!
        same_orig_id = str(uuid4())
        so_1 = rr.make_change(None, "note", {"title": "SO", "body": "snap 1"}, "s1", record_id=same_orig_id)
        so_2 = rr.make_change(so_1, "note", {"title": "SO", "body": "snap 2"}, "s2", record_id=same_orig_id)

        res = portfolio_import.import_portfolio(
            self.store,
            projects=projects,
            envelopes=[
                _env(self.proj_a, "cloud", env_partial),
                _env(self.proj_a, self.ws_1, env_complete),
                _env(self.proj_a, "cloud", inc_env_a),
                _env(self.proj_a, self.ws_1, inc_env_b),
                _env(self.proj_a, "cloud", so_1),
                _env(self.proj_a, "cloud", so_2),
            ],
            rehearsal_id="reh-hist-edges",
        )
        self.assertTrue(res["verified"])
        self.assertEqual(res["imported"], 1)
        self.assertEqual(res["proved_descendants"], 1)
        self.assertEqual(res["held"], 2)

        sup_rec = self.store.get(self.proj_a, "knowledge", sup_id)
        self.assertIsNotNone(sup_rec)
        self.assertEqual(len(sup_rec["data"]["legacy_history"]), 2)
        self.assertIsNone(self.store.get(self.proj_a, "knowledge", inc_id))
        self.assertIsNone(self.store.get(self.proj_a, "knowledge", same_orig_id))

    def test_never_trust_caller_claims_and_synthetic_guards_intact(self) -> None:
        projects = [_project_dict(self.proj_a, label="Strict Validation")]
        good_id = str(uuid4())
        good_env = rr.make_change(None, "task", {"title": "Good", "state": "open", "added_on": "2026-06-01"}, "ok", record_id=good_id)

        # 1. Extra forged key in envelope rejected without mutating store.
        with self.assertRaisesRegex(ValueError, "exact keys"):
            portfolio_import.import_portfolio(
                self.store,
                projects=projects,
                envelopes=[{**_env(self.proj_a, "cloud", good_env), "winner": True}],
                rehearsal_id="bad-extra",
            )
        self.assertEqual(self.store.list(), [])

        # 2. Invalid origin (neither "cloud" nor canonical UUID) rejected.
        with self.assertRaises(ValueError):
            portfolio_import.import_portfolio(
                self.store,
                projects=projects,
                envelopes=[_env(self.proj_a, "local-laptop", good_env)],
                rehearsal_id="bad-origin",
            )
        self.assertEqual(self.store.list(), [])

        # 3. Envelope for unknown project_id not in official projects list rejected.
        with self.assertRaisesRegex(ValueError, "not present in official projects list"):
            portfolio_import.import_portfolio(
                self.store,
                projects=projects,
                envelopes=[_env(str(uuid4()), "cloud", good_env)],
                rehearsal_id="bad-proj",
            )
        self.assertEqual(self.store.list(), [])

        # 4. Secret material rejected before anything is written or held.
        secret_env = {
            "project_id": self.proj_a,
            "origin": "cloud",
            "record": {
                "id": str(uuid4()),
                "written_at": "2026-06-01T00:00:00Z",
                "kind": "note",
                "data": {"title": "Leak", "api_key": "sk-forbidden-value"},
            },
            "history": [],
        }
        with self.assertRaises(ValueError):
            portfolio_import.import_portfolio(
                self.store,
                projects=projects,
                envelopes=[secret_env],
                rehearsal_id="bad-secret",
            )
        self.assertEqual(self.store.list(), [])
        self.assertEqual(portfolio_import.list_holds(self.store), [])

        # 5. Malformed reconciliation envelope (history from another record ID) rejected.
        bad_hist = {
            "project_id": self.proj_a,
            "origin": "cloud",
            "record": good_env["record"],
            "history": [{
                "record": {
                    "id": str(uuid4()),  # Mismatched ID!
                    "written_at": "2026-05-01T00:00:00Z",
                    "kind": "task",
                    "data": {"title": "Other", "state": "open", "added_on": "2026-05-01"},
                },
                "reason": "forged",
            }],
        }
        with self.assertRaises(ValueError):
            portfolio_import.import_portfolio(
                self.store,
                projects=projects,
                envelopes=[bad_hist],
                rehearsal_id="bad-hist",
            )
        self.assertEqual(self.store.list(), [])

        # 6. Synthetic RPC guards in migration.py and legacy.py remain intact!
        with self.assertRaises(ValueError):
            migration.handle(self.store, "migration.manifest.create", {"rehearsal_id": "x", "production": True, "sources": []})
        with self.assertRaises(ValueError):
            legacy.handle(self.store, "legacy.inspect", {"environment": "production", "legacy_sources": []})
        self.assertFalse(hasattr(portfolio_import, "handle"))

    def test_offline_rollback_export_verify_and_apply_preserves_edits_and_erasure(self) -> None:
        projects = [
            _project_dict(
                self.proj_a,
                label="Rollback Project",
                workspaces=[_workspace_dict(self.ws_1, machine_id="mac-1", path="/work/rb")],
            ),
        ]
        t_id = str(uuid4())
        t_erased_post_id = str(uuid4())
        t_tomb_id = str(uuid4())

        envelopes = [
            _env(
                self.proj_a,
                "cloud",
                rr.make_change(
                    None,
                    "task",
                    {"title": "Priority Edited Post-Cutover", "state": "open", "added_on": "2026-06-01", "priority": "medium"},
                    "init",
                    record_id=t_id,
                ),
            ),
            _env(
                self.proj_a,
                "cloud",
                rr.make_change(
                    None,
                    "task",
                    {"title": "Erased Post-Cutover", "state": "open", "added_on": "2026-06-01", "priority": "low"},
                    "init",
                    record_id=t_erased_post_id,
                ),
            ),
            _env(
                self.proj_a,
                self.ws_1,
                {"record": {"id": t_tomb_id, "written_at": "2026-06-01T00:00:00Z", "erased": True}, "history": []},
            ),
        ]

        imp = portfolio_import.import_portfolio(
            self.store,
            projects=projects,
            envelopes=envelopes,
            rehearsal_id="prod-rb-1",
        )
        self.assertTrue(imp["verified"])
        self.assertTrue(imp["cutover_ready"])
        self.assertEqual(imp["held"], 0)
        self.assertTrue(recovery.held(self.store))

        # Post-cutover work: upgrade task priority to 1 + add MAVEN-only turn!
        cur = self.store.get(self.proj_a, "task", t_id)
        self.store.put(
            self.proj_a,
            "task",
            t_id,
            {**cur["data"], "priority": 1},
            expected=cur["revision"],
            request_id="post-cutover-prio",
        )
        self.store.put(
            self.proj_a,
            "turn",
            "hm-turn-1",
            {"speaker": "owner", "text": "Post-cutover MAVEN turn"},
            expected=None,
            request_id="post-turn-1",
        )
        self.store.put(
            self.proj_a,
            "turn",
            "hm-turn-erased",
            {"speaker": "owner", "text": "Erased MAVEN turn"},
            expected=None,
            request_id="post-turn-2",
        )

        supp_path = self.tmp / "prod_rollback_supp.enc.json"
        rb = portfolio_import.export_rollback(
            self.store,
            rehearsal_id="prod-rb-1",
            supplement_path=supp_path,
            supplement_key=self.supp_key,
            post_cutover_controls=[
                {"control_type": "erasure", "target": {"project_id": self.proj_a, "kind": "task", "record_id": t_erased_post_id}},
                {"control_type": "erasure", "target": {"project_id": self.proj_a, "kind": "turn", "record_id": "hm-turn-erased"}},
            ],
            external_actions=[{"op_id": "mail-move-42", "provider_item_id": "msg-42", "status": "held_uncertain"}],
        )
        self.assertTrue(rb["safe_to_reopen_legacy"])
        self.assertEqual(rb["recovery_held"], recovery.held(self.store))
        self.assertFalse(rb["key_embedded"])
        self.assertNotIn(self.supp_key, supp_path.read_text(encoding="utf-8"))

        delta_by_id = {e["id"]: e for e in rb["legacy_delta"]}
        self.assertEqual(delta_by_id[t_id]["data"]["priority"], 1)
        self.assertEqual(delta_by_id[t_id]["data"]["state"], "open")
        self.assertNotIn("display_state", delta_by_id[t_id]["data"])
        self.assertNotIn(t_erased_post_id, delta_by_id)
        self.assertNotIn(t_tomb_id, delta_by_id)

        ver = portfolio_import.verify_rollback_supplement(
            supp_path,
            supplement_key=self.supp_key,
            expected_erased_ids=[t_erased_post_id, t_tomb_id, "hm-turn-erased"],
        )
        self.assertTrue(ver["verified"])
        supp_ids = {r["id"] for r in ver["records"]}
        self.assertIn("hm-turn-1", supp_ids)
        self.assertIn(self.ws_1, supp_ids)
        self.assertNotIn("hm-turn-erased", supp_ids)

        # Pre-seed isolated legacy target with stale erased/tombstoned records to prove removal!
        legacy_copy = self.tmp / "isolated_legacy_copy.json"
        legacy_copy.write_text(
            json.dumps({
                "records": {
                    f"{self.proj_a}|task|{t_tomb_id}": {"project_id": self.proj_a, "kind": "task", "id": t_tomb_id, "data": {"title": "Stale Tomb"}},
                    f"{self.proj_a}|task|{t_erased_post_id}": {"project_id": self.proj_a, "kind": "task", "id": t_erased_post_id, "data": {"title": "Stale Post"}},
                },
                "held_external_actions": [],
                "erased_keys": [],
            }),
            encoding="utf-8",
        )

        # Requires explicit owner_confirmed=True.
        with self.assertRaises(ValueError):
            portfolio_import.apply_rollback(
                self.store,
                rollback_id=rb["rollback_id"],
                legacy_target_path=legacy_copy,
                owner_confirmed=False,
            )

        applied = portfolio_import.apply_rollback(
            self.store,
            rollback_id=rb["rollback_id"],
            legacy_target_path=legacy_copy,
            owner_confirmed=True,
            post_cutover_controls=[
                {"control_type": "erasure", "target": {"project_id": self.proj_a, "kind": "task", "record_id": t_erased_post_id}},
            ],
        )
        self.assertTrue(applied["independent_verification_passed"])
        self.assertEqual(applied["erased_removed_count"], 2)
        self.assertEqual(applied["external_actions_resent"], 0)
        self.assertTrue(applied["candidate_store_preserved"])
        written = json.loads(legacy_copy.read_text(encoding="utf-8"))
        self.assertIn(f"{self.proj_a}|task|{t_id}", written["records"])
        self.assertEqual(written["records"][f"{self.proj_a}|task|{t_id}"]["data"]["priority"], 1)
        self.assertNotIn(f"{self.proj_a}|task|{t_tomb_id}", written["records"])
        self.assertNotIn(f"{self.proj_a}|task|{t_erased_post_id}", written["records"])
        self.assertTrue(recovery.held(self.store))

        # Tampered supplement header is rejected by verify_rollback_supplement.
        orig_text = supp_path.read_text(encoding="utf-8")
        tampered = json.loads(orig_text)
        tampered["header"]["record_count"] = 999
        supp_path.write_text(json.dumps(tampered), encoding="utf-8")
        with self.assertRaises(ValueError):
            portfolio_import.verify_rollback_supplement(supp_path, supplement_key=self.supp_key)
        supp_path.write_text(orig_text, encoding="utf-8")

        # Task depending on MAVEN-only state sets safe_to_reopen_legacy=False and blocks apply_rollback.
        self.store.put(
            self.proj_a,
            "task",
            str(uuid4()),
            {"title": "HM Dependent", "state": "open", "priority": 2, "requires_maven_state": True},
            expected=None,
            request_id="hm-dep-rb",
        )
        rb_blocked = portfolio_import.export_rollback(
            self.store,
            rehearsal_id="prod-rb-1",
            supplement_path=self.tmp / "blocked_supp.enc.json",
            supplement_key=self.supp_key,
        )
        self.assertFalse(rb_blocked["safe_to_reopen_legacy"])
        self.assertGreater(len(rb_blocked["hold_reasons"]), 0)
        with self.assertRaisesRegex(ValueError, "rollback blocked"):
            portfolio_import.apply_rollback(
                self.store,
                rollback_id=rb_blocked["rollback_id"],
                legacy_target_path=self.tmp / "blocked_legacy.json",
                owner_confirmed=True,
            )

    def test_reordered_complete_history_dedup_workspace_conflict_and_held_project(self) -> None:
        proj_bad = str(uuid4())
        ws_shared_1 = str(uuid4())
        ws_shared_2 = str(uuid4())
        projects = [
            _project_dict(
                self.proj_a,
                label="Proj A",
                workspaces=[_workspace_dict(ws_shared_1, machine_id="mac-1", path="/work/shared")],
            ),
            _project_dict(
                self.proj_b,
                label="Proj B",
                workspaces=[_workspace_dict(ws_shared_2, machine_id="mac-1", path="/work/shared")],  # conflicting path!
            ),
            _project_dict(proj_bad, label="Bad State Proj", state="unsupported_lifecycle"),
        ]

        rec_id = str(uuid4())
        h1 = {
            "record": {"id": rec_id, "written_at": "2026-06-01T00:00:00Z", "kind": "note", "data": {"title": "N", "body": "v1"}},
            "reason": "first",
        }
        h2 = {
            "record": {"id": rec_id, "written_at": "2026-06-02T00:00:00Z", "kind": "note", "data": {"title": "N", "body": "v2"}},
            "reason": "second",
        }
        cur = {"id": rec_id, "written_at": "2026-06-03T00:00:00Z", "kind": "note", "data": {"title": "N", "body": "v3"}}
        env_order_1 = {"record": cur, "history": [h1, h2]}
        env_order_2 = {"record": cur, "history": [h2, h1]}  # same complete history, different list order!

        orphan_task_id = str(uuid4())
        orphan_task_env = rr.make_change(
            None,
            "task",
            {"title": "Task In Held Project", "state": "open", "added_on": "2026-06-01", "priority": "high"},
            "init",
            record_id=orphan_task_id,
        )

        res = portfolio_import.import_portfolio(
            self.store,
            projects=projects,
            envelopes=[
                _env(self.proj_a, "cloud", env_order_1),
                _env(self.proj_a, ws_shared_1, env_order_2),
                _env(proj_bad, "cloud", orphan_task_env),
            ],
            rehearsal_id="reh-ws-and-order",
        )
        self.assertTrue(res["verified"])
        self.assertEqual(res["imported"], 1)
        self.assertEqual(res["deduplicated"], 1)
        self.assertEqual(res["workspaces_pending"], 1)  # only ws_shared_1; ws_shared_2 held!
        self.assertEqual(res["held"], 3)  # ws_shared_2 conflict + proj_bad state + orphan_task_id
        self.assertIsNone(self.store.get(self.proj_b, "workspace_pending", ws_shared_2))
        self.assertIsNone(self.store.get(proj_bad, "project", proj_bad))
        self.assertIsNone(self.store.get(proj_bad, "task", orphan_task_id))

    def test_rollback_roundtrip_taxonomy_deleted_controls_and_active_archived_projects(self) -> None:
        proj_active_1 = str(uuid4())
        proj_active_2 = str(uuid4())
        proj_archived = str(uuid4())
        ws_a1 = str(uuid4())

        projects = [
            _project_dict(
                proj_active_1,
                label="Prod Active One",
                description="Active workspace project",
                state="active",
                workspaces=[_workspace_dict(ws_a1, machine_id="mac-1", path="/work/prod-a1")],
            ),
            _project_dict(
                proj_active_2,
                label="Prod Active Two",
                description="Active folderless project",
                state="active",
                workspaces=[],
            ),
            _project_dict(
                proj_archived,
                label="Prod Archived Project",
                description="Archived project preserved in rollback",
                state="archived",
                workspaces=[],
            ),
        ]

        unmodified_expected: dict[tuple[str, str, str], dict] = {}
        envelopes: list[dict] = []

        def _add(pid: str, origin: str, kind: str, data: dict, *, rid: str | None = None, track_unmodified: bool = True) -> str:
            rec_id = rid or str(uuid4())
            std = rr.make_change(None, kind, data, f"seed {kind}", record_id=rec_id)
            envelopes.append(_env(pid, origin, std))
            if track_unmodified:
                unmodified_expected[(pid, kind, rec_id)] = data
            return rec_id

        # Active Project 1: all 5 task states + named/defaulted priorities, plans across all 4 states,
        # preferences, decision, active+retired references, mitigated risk, outcome, brief, profile!
        t_open_id = _add(proj_active_1, "cloud", "task", {"title": "T Open", "state": "open", "added_on": "2026-06-01", "priority": "urgent"})
        t_prog_id = _add(proj_active_1, ws_a1, "task", {"title": "T Prog", "state": "in_progress", "added_on": "2026-06-01", "priority": "high"})
        _add(proj_active_1, "cloud", "task", {"title": "T Blocked", "state": "blocked", "added_on": "2026-06-01", "priority": "medium"})
        t_done_id = _add(proj_active_1, "cloud", "task", {"title": "T Done", "state": "completed", "added_on": "2026-06-01", "priority": "low"})
        _add(proj_active_1, ws_a1, "task", {"title": "T Cancelled", "state": "cancelled", "added_on": "2026-06-01"})
        t_mod_id = _add(
            proj_active_1,
            "cloud",
            "task",
            {"title": "T Modified", "state": "open", "added_on": "2026-06-01", "priority": "low"},
            track_unmodified=False,
        )

        _add(
            proj_active_1,
            "cloud",
            "plan",
            {"task_id": t_open_id, "steps": ["Step 1", "Step 2"], "state": "approved", "completion_check": "Verified"},
        )
        _add(
            proj_active_1,
            ws_a1,
            "plan",
            {"task_id": t_prog_id, "steps": ["Draft"], "state": "proposed", "completion_check": "Reviewed"},
        )
        _add(
            proj_active_1,
            "cloud",
            "plan",
            {"task_id": t_done_id, "steps": ["Shipped"], "state": "done", "completion_check": "Closed"},
        )
        _add(
            proj_active_1,
            "cloud",
            "plan",
            {"task_id": t_open_id, "steps": ["Old"], "state": "superseded", "completion_check": "Replaced"},
        )
        plan_erased_legacy_kind_id = _add(
            proj_active_1,
            "cloud",
            "plan",
            {"task_id": t_open_id, "steps": ["Delete via legacy kind"], "state": "proposed", "completion_check": "Deleted"},
            track_unmodified=False,
        )

        _add(proj_active_1, "cloud", "preference", {"title": "Review Depth", "summary": "Verify full data", "scope": "project"})
        pref_erased_hm_kind_id = _add(
            proj_active_1,
            ws_a1,
            "preference",
            {"title": "Erase via knowledge kind", "summary": "Deleted post-cutover", "scope": "project"},
            track_unmodified=False,
        )

        _add(proj_active_1, "cloud", "decision", {"title": "Use local WAL", "state": "accepted", "rationale": "Durability"})
        _add(
            proj_active_1,
            "cloud",
            "reference",
            {"name": "Active Ref", "read_when": "Always", "state": "active", "as_of": "2026-06-01", "body": "Active body"},
        )
        ref_for_invalid_status_id = _add(
            proj_active_1,
            "cloud",
            "reference",
            {"name": "Retired Ref", "read_when": "Archive", "state": "retired", "as_of": "2026-05-01", "body": "Retired body"},
        )
        _add(proj_active_1, ws_a1, "risk", {"title": "Divergent Edits", "state": "mitigated", "description": "Held privately"})
        _add(proj_active_1, "cloud", "outcome", {"title": "Dry Run", "occurred_on": "2026-06-10", "observed": "Passed"})
        _add(
            proj_active_1,
            "cloud",
            "brief",
            {"overview": "Active 1 orientation"},
            rid=rr.brief_id(proj_active_1),
        )
        _add(
            proj_active_1,
            "cloud",
            "profile",
            {"body": "Owner profile body"},
            rid=rr.profile_id(proj_active_1),
        )

        # Tombstone beating a live copy in Active Project 1!
        tomb_id = str(uuid4())
        envelopes.append(
            _env(
                proj_active_1,
                "cloud",
                rr.make_change(None, "preference", {"title": "Stale Live", "summary": "Should vanish", "scope": "project"}, "live", record_id=tomb_id),
            )
        )
        envelopes.append(
            _env(
                proj_active_1,
                ws_a1,
                {"record": {"id": tomb_id, "written_at": "2026-05-01T00:00:00Z", "erased": True}, "history": []},
            )
        )

        # Active Project 2: preference + decision (one erased later via project-level or record control? keep active_2 live).
        _add(proj_active_2, "cloud", "preference", {"title": "Global Pref", "summary": "Keep isolated", "scope": "nexus"})
        _add(proj_active_2, "cloud", "decision", {"title": "Proposed Decision", "state": "proposed", "rationale": "Pending"})

        # Archived Project: task + plan + preference + decision (all unmodified must roundtrip cleanly!).
        arch_task_id = _add(proj_archived, "cloud", "task", {"title": "Archived Task", "state": "completed", "added_on": "2026-01-15", "priority": "medium"})
        _add(
            proj_archived,
            "cloud",
            "plan",
            {"task_id": arch_task_id, "steps": ["Finalize archive"], "state": "done", "completion_check": "Complete"},
        )
        _add(proj_archived, "cloud", "preference", {"title": "Archive Pref", "summary": "Read-only archive", "scope": "project"})
        _add(proj_archived, "cloud", "decision", {"title": "Archive Rationale", "state": "superseded", "rationale": "Closed out"})

        imp = portfolio_import.import_portfolio(
            self.store,
            projects=projects,
            envelopes=envelopes,
            rehearsal_id="prod-taxonomy-rb-1",
        )
        self.assertTrue(imp["verified"])
        self.assertTrue(imp["cutover_ready"])
        self.assertEqual(imp["held"], 0)
        self.assertTrue(recovery.held(self.store))

        # Post-cutover edit on one task (priority changed from low/4 -> 1) + add MAVEN-only briefing.
        cur_mod = self.store.get(proj_active_1, "task", t_mod_id)
        self.store.put(
            proj_active_1,
            "task",
            t_mod_id,
            {**cur_mod["data"], "priority": 1},
            expected=cur_mod["revision"],
            request_id="prod-edit-mod-task",
        )
        self.store.put(
            proj_active_1,
            "briefing",
            "hm-brief-tax",
            {"open_task_count": 3},
            expected=None,
            request_id="prod-hm-brief",
        )

        post_controls = [
            {"control_type": "erasure", "target": {"project_id": proj_active_1, "kind": "plan", "record_id": plan_erased_legacy_kind_id}},
            {"control_type": "erasure", "target": {"project_id": proj_active_1, "kind": "knowledge", "record_id": pref_erased_hm_kind_id}},
        ]
        supp_path = self.tmp / "prod_taxonomy_supp.enc.json"
        rb = portfolio_import.export_rollback(
            self.store,
            rehearsal_id="prod-taxonomy-rb-1",
            supplement_path=supp_path,
            supplement_key=self.supp_key,
            post_cutover_controls=post_controls,
        )
        self.assertTrue(rb["safe_to_reopen_legacy"])
        self.assertEqual(rb["recovery_held"], recovery.held(self.store))

        ver_supp = portfolio_import.verify_rollback_supplement(
            supp_path,
            supplement_key=self.supp_key,
            expected_erased_ids=[tomb_id, plan_erased_legacy_kind_id, pref_erased_hm_kind_id],
        )
        self.assertTrue(ver_supp["verified"])
        self.assertEqual({r["kind"] for r in ver_supp["records"]}, {"briefing", "workspace_pending"})

        # Pre-seed isolated legacy copy with stale tombstoned + post-cutover erased records.
        legacy_copy = self.tmp / "prod_taxonomy_legacy.json"
        legacy_copy.write_text(
            json.dumps({
                "records": {
                    f"{proj_active_1}|preference|{tomb_id}": {"project_id": proj_active_1, "kind": "preference", "id": tomb_id, "data": {"title": "Stale Tomb"}},
                    f"{proj_active_1}|plan|{plan_erased_legacy_kind_id}": {"project_id": proj_active_1, "kind": "plan", "id": plan_erased_legacy_kind_id, "data": {"state": "proposed"}},
                    f"{proj_active_1}|preference|{pref_erased_hm_kind_id}": {"project_id": proj_active_1, "kind": "preference", "id": pref_erased_hm_kind_id, "data": {"title": "Stale Pref"}},
                },
                "held_external_actions": [],
                "erased_keys": [],
            }),
            encoding="utf-8",
        )

        applied = portfolio_import.apply_rollback(
            self.store,
            rollback_id=rb["rollback_id"],
            legacy_target_path=legacy_copy,
            owner_confirmed=True,
            post_cutover_controls=post_controls,
        )
        self.assertTrue(applied["independent_verification_passed"])
        self.assertEqual(applied["verification_defects"], [])
        self.assertEqual(applied["erased_removed_count"], 3)
        self.assertEqual(applied["counts_by_kind"], applied["expected_counts_by_kind"])
        self.assertEqual(applied["counts_by_project"], applied["expected_counts_by_project"])
        self.assertEqual(
            applied["counts_by_kind"],
            {
                "brief": 1,
                "decision": 3,
                "outcome": 1,
                "plan": 5,
                "preference": 3,
                "profile": 1,
                "project": 3,
                "reference": 2,
                "risk": 1,
                "task": 7,
            },
        )
        self.assertEqual(
            applied["counts_by_project"],
            {proj_active_1: 19, proj_active_2: 3, proj_archived: 5},
        )

        written = json.loads(legacy_copy.read_text(encoding="utf-8"))["records"]
        self.assertEqual(written[f"{proj_active_1}|project|{proj_active_1}"]["data"]["state"], "active")
        self.assertEqual(written[f"{proj_active_2}|project|{proj_active_2}"]["data"]["state"], "active")
        self.assertEqual(written[f"{proj_archived}|project|{proj_archived}"]["data"]["state"], "archived")

        # Verify FULL DATA equality for EVERY unmodified record across all legacy kinds & projects!
        for (pid, lkind, rid), expected_data in unmodified_expected.items():
            key = f"{pid}|{lkind}|{rid}"
            self.assertIn(key, written, f"missing unmodified record {key}")
            self.assertEqual(written[key]["kind"], lkind)
            self.assertEqual(written[key]["data"], expected_data, f"full data mismatch for {key}")

        # Verify post-cutover edit preserved on modified task.
        self.assertEqual(written[f"{proj_active_1}|task|{t_mod_id}"]["data"]["priority"], 1)
        self.assertTrue(recovery.held(self.store))

        # Changing a reference to unrepresentable MAVEN status 'proposed' fails closed on rollback export!
        cur_ref = self.store.get(proj_active_1, "knowledge", ref_for_invalid_status_id)
        self.store.put(
            proj_active_1,
            "knowledge",
            ref_for_invalid_status_id,
            {**cur_ref["data"], "status": "proposed"},
            expected=cur_ref["revision"],
            request_id="unrepresentable-ref-status",
        )
        rb_bad_status = portfolio_import.export_rollback(
            self.store,
            rehearsal_id="prod-taxonomy-rb-1",
            supplement_path=self.tmp / "bad_status_supp.enc.json",
            supplement_key=self.supp_key,
        )
        self.assertFalse(rb_bad_status["safe_to_reopen_legacy"])
        self.assertTrue(any("no representable legacy state" in r for r in rb_bad_status["hold_reasons"]))

    def test_forbidden_key_only_redacted_hold_suppresses_all_sources_while_credentials_remain_fatal(self) -> None:
        projects = [
            _project_dict(
                self.proj_a,
                label="Secret Hold Project",
                workspaces=[_workspace_dict(self.ws_1, machine_id="mac-1", path="/work/secret-hold")],
            ),
        ]

        # 1. Valid envelope flagged ONLY by migration._check_no_secrets ('backup_key') in ws_1,
        # while cloud has a CLEAN copy of the exact same ID -> ENTIRE ID suppressed across ALL sources!
        flagged_id = str(uuid4())
        clean_cloud_copy = rr.make_change(
            None,
            "note",
            {"title": "Clean Cloud Version", "body": "Must also be suppressed across sources"},
            "cloud clean",
            record_id=flagged_id,
        )
        flagged_ws_copy = rr.make_change(
            None,
            "note",
            {
                "title": "Workspace Copy With Forbidden Key",
                "body": "Doc mentioning backup key field",
                "backup_key": "RAW-FLAGGED-BACKUP-SENTINEL-9991",
            },
            "ws flagged",
            record_id=flagged_id,
        )

        # 2. Valid envelope where forbidden key ('recovery_key') appears ONLY in history -> also suppressed!
        hist_flagged_id = str(uuid4())
        hist_v1 = rr.make_change(
            None,
            "note",
            {"title": "Old Version", "body": "old", "recovery_key": "RAW-HIST-RECOVERY-SENTINEL-8882"},
            "old version",
            record_id=hist_flagged_id,
        )
        hist_v2 = rr.make_change(
            hist_v1,
            "note",
            {"title": "Cleaned Current Version", "body": "current without key"},
            "removed key in v2",
            record_id=hist_flagged_id,
        )

        # 3. Normal clean records in the same project MUST be preserved and imported!
        clean_task_id = str(uuid4())
        clean_task_env = rr.make_change(
            None,
            "task",
            {"title": "Preserved Clean Task", "state": "open", "added_on": "2026-06-01", "priority": "high"},
            "clean task",
            record_id=clean_task_id,
        )
        clean_note_id = str(uuid4())
        clean_note_env = rr.make_change(
            None,
            "note",
            {"title": "Preserved Clean Note", "body": "Other records remain intact"},
            "clean note",
            record_id=clean_note_id,
        )

        envelopes = [
            _env(self.proj_a, "cloud", clean_cloud_copy),
            _env(self.proj_a, self.ws_1, flagged_ws_copy),
            _env(self.proj_a, "cloud", hist_v2),
            _env(self.proj_a, "cloud", clean_task_env),
            _env(self.proj_a, self.ws_1, clean_note_env),
        ]

        res = portfolio_import.import_portfolio(
            self.store,
            projects=projects,
            envelopes=envelopes,
            rehearsal_id="reh-redacted-holds",
        )
        res_json = json.dumps(res)

        # Counted, verified, other records preserved!
        self.assertTrue(res["verified"])
        self.assertTrue(res["verification"]["passed"])
        self.assertEqual(res["imported"], 2)  # clean_task + clean_note
        self.assertEqual(res["held"], 2)  # flagged_id + hist_flagged_id
        self.assertEqual(res["redacted_holds"], 2)
        self.assertFalse(res["cutover_ready"])

        # Preserved records are live in store.
        self.assertIsNotNone(self.store.get(self.proj_a, "task", clean_task_id))
        self.assertIsNotNone(self.store.get(self.proj_a, "knowledge", clean_note_id))

        # Suppressed IDs are completely absent from store, search, and export_records across ALL sources!
        for suppressed_id in (flagged_id, hist_flagged_id):
            self.assertIsNone(self.store.get(self.proj_a, "knowledge", suppressed_id))
            self.assertIsNone(self.store.get(self.proj_a, "task", suppressed_id))
        self.assertEqual(self.store.search("Clean Cloud Version"), [])
        self.assertEqual(self.store.search("Cleaned Current Version"), [])
        exported_ids = {r["id"] for r in self.store.export_records()}
        self.assertNotIn(flagged_id, exported_ids)
        self.assertNotIn(hist_flagged_id, exported_ids)

        # Redacted holds contain digests & forbidden key names ONLY, NEVER raw flagged material!
        holds = portfolio_import.list_holds(self.store, rehearsal_id="reh-redacted-holds")
        self.assertEqual(len(holds), 2)
        by_rid = {h["record_id"]: h for h in holds}

        h_multi = by_rid[flagged_id]
        self.assertEqual(h_multi["kind"], "forbidden_secret_key")
        self.assertTrue(h_multi["payload"]["redacted"])
        self.assertEqual(h_multi["payload"]["forbidden_keys"], ["backup_key"])
        self.assertEqual(h_multi["payload"]["flagged_origins"], [self.ws_1])
        self.assertEqual(sorted(h_multi["payload"]["origins"]), sorted(["cloud", self.ws_1]))
        self.assertNotIn("branches", h_multi["payload"])
        self.assertNotIn("envelope", h_multi["payload"])
        expected_digests = sorted([rr.digest(clean_cloud_copy), rr.digest(flagged_ws_copy)])
        actual_digests = sorted(e["envelope_digest"] for e in h_multi["payload"]["envelopes"])
        self.assertEqual(actual_digests, expected_digests)

        h_hist = by_rid[hist_flagged_id]
        self.assertEqual(h_hist["kind"], "forbidden_secret_key")
        self.assertTrue(h_hist["payload"]["redacted"])
        self.assertEqual(h_hist["payload"]["forbidden_keys"], ["recovery_key"])
        self.assertEqual(
            [e["envelope_digest"] for e in h_hist["payload"]["envelopes"]],
            [rr.digest(hist_v2)],
        )

        # Raw flagged values NEVER appear in return payload, SQLite DB, or WAL sidecar!
        self.assertNotIn("RAW-FLAGGED-BACKUP-SENTINEL-9991", res_json)
        self.assertNotIn("RAW-HIST-RECOVERY-SENTINEL-8882", res_json)
        for suffix in ("", "-wal"):
            db_file = self.store.root / f"maven.sqlite3{suffix}"
            if db_file.exists():
                raw_bytes = db_file.read_bytes()
                self.assertNotIn(b"RAW-FLAGGED-BACKUP-SENTINEL-9991", raw_bytes)
                self.assertNotIn(b"RAW-HIST-RECOVERY-SENTINEL-8882", raw_bytes)

        # Idempotent re-run keeps exact same 2 redacted holds and passes verification.
        res_retry = portfolio_import.import_portfolio(
            self.store,
            projects=projects,
            envelopes=envelopes,
            rehearsal_id="reh-redacted-holds",
        )
        self.assertTrue(res_retry["verified"])
        self.assertEqual(res_retry["imported"], 0)
        self.assertEqual(res_retry["held"], 2)
        self.assertEqual(len(portfolio_import.list_holds(self.store, rehearsal_id="reh-redacted-holds")), 2)

        # Actual credential rejection by reconcile_records (password, api_key, AWS key, Bearer, PEM)
        # AND malformed envelopes containing forbidden keys REMAIN FATAL on a fresh store!
        fresh_store = Store(self.tmp / "fatal_cred_store")
        try:
            fatal_cases = [
                # reconcile_records reject_secrets key
                {"id": str(uuid4()), "written_at": "2026-06-01T00:00:00Z", "kind": "note", "data": {"title": "Bad", "password": "pw"}},
                # reconcile_records _SECRET_FIELDS key
                {"id": str(uuid4()), "written_at": "2026-06-01T00:00:00Z", "kind": "note", "data": {"title": "Bad", "secret": "s"}},
                # reconcile_records credential-shaped string (AWS key)
                {"id": str(uuid4()), "written_at": "2026-06-01T00:00:00Z", "kind": "note", "data": {"title": "Bad", "body": "AKIAIOSFODNN7EXAMPLE"}},
                # PEM private key material
                {"id": str(uuid4()), "written_at": "2026-06-01T00:00:00Z", "kind": "note", "data": {"title": "Bad", "body": "-----BEGIN CUSTOM123 PRIVATE KEY-----"}},
                # Malformed envelope (invalid written_at) even if it also has backup_key
                {"id": str(uuid4()), "written_at": "not-a-timestamp", "kind": "note", "data": {"title": "Bad", "backup_key": "x"}},
            ]
            for idx, bad_rec in enumerate(fatal_cases):
                with self.assertRaises(ValueError, msg=f"fatal case {idx} did not raise"):
                    portfolio_import.import_portfolio(
                        fresh_store,
                        projects=projects,
                        envelopes=[
                            _env(self.proj_a, "cloud", clean_task_env),
                            {"project_id": self.proj_a, "origin": "cloud", "record": bad_rec, "history": []},
                        ],
                        rehearsal_id=f"fatal-{idx}",
                    )
                self.assertEqual(fresh_store.list(), [])
                self.assertEqual(portfolio_import.list_holds(fresh_store), [])
        finally:
            fresh_store.close()

    def test_rollback_includes_native_store_erase_and_importer_tombstone_without_live_copy_or_recovery_control(self) -> None:
        from tools.maven import peer_revision

        projects = [_project_dict(self.proj_a, label="Native Erase Rollback")]
        live_task_id = str(uuid4())
        tomb_only_id = str(uuid4())  # Importer tombstone with NO live copy!
        direct_erased_no_live_task_id = str(uuid4())  # Direct Store.erase with NO live copy and NO recovery.control!
        direct_erased_no_live_plan_id = str(uuid4())  # Direct Store.erase(knowledge) with NO live copy and NO recovery.control!

        imp = portfolio_import.import_portfolio(
            self.store,
            projects=projects,
            envelopes=[
                _env(
                    self.proj_a,
                    "cloud",
                    rr.make_change(
                        None,
                        "task",
                        {"title": "Kept Task", "state": "open", "added_on": "2026-06-01", "priority": "high"},
                        "seed",
                        record_id=live_task_id,
                    ),
                ),
                # Tombstone ONLY (no live copy anywhere!)
                _env(
                    self.proj_a,
                    self.ws_1,
                    {"record": {"id": tomb_only_id, "written_at": "2026-06-01T00:00:00Z", "erased": True}, "history": []},
                ),
            ],
            rehearsal_id="reh-native-erase",
        )
        self.assertTrue(imp["verified"])
        self.assertEqual(imp["tombstones"], 1)
        # Confirm zero _recovery/recovery.control records exist!
        self.assertEqual(self.store.list(project_id="_recovery", kind="recovery.control"), [])

        # Directly call Store.erase for two IDs that NEVER had a live copy in Store and have NO recovery.control!
        self.store.erase(self.proj_a, "task", direct_erased_no_live_task_id)
        self.store.erase(self.proj_a, "knowledge", direct_erased_no_live_plan_id)

        supp_path = self.tmp / "native_erase_supp.enc.json"
        rb = portfolio_import.export_rollback(
            self.store,
            rehearsal_id="reh-native-erase",
            supplement_path=supp_path,
            supplement_key=self.supp_key,
        )
        self.assertTrue(rb["safe_to_reopen_legacy"])

        # Importer-retained mapping includes tomb_only_id in erased_record_ids even without a live copy!
        self.assertIn(tomb_only_id, rb["erased_record_ids"])
        # No arbitrary ID inference for direct Store.erase tags!
        self.assertNotIn(direct_erased_no_live_task_id, rb["erased_record_ids"])
        self.assertNotIn(direct_erased_no_live_plan_id, rb["erased_record_ids"])

        # Native hm_denials include ALL Store.erase tags (both importer tombstones and direct Store.erase)!
        denial_tags = {d["tag"] for d in rb["native_denials"]}
        self.assertIn(peer_revision.key(self.proj_a, "task", tomb_only_id), denial_tags)
        self.assertIn(peer_revision.key(self.proj_a, "task", direct_erased_no_live_task_id), denial_tags)
        self.assertIn(peer_revision.key(self.proj_a, "knowledge", direct_erased_no_live_plan_id), denial_tags)
        self.assertGreaterEqual(rb["native_denial_count"], 7)

        # Pre-seed isolated legacy copy with stale records for ALL THREE erased IDs (no live copy in Store, no recovery.control)!
        legacy_copy = self.tmp / "native_erase_legacy.json"
        legacy_copy.write_text(
            json.dumps({
                "records": {
                    f"{self.proj_a}|task|{tomb_only_id}": {"project_id": self.proj_a, "kind": "task", "id": tomb_only_id, "data": {"title": "Stale Tomb Only"}},
                    f"{self.proj_a}|task|{direct_erased_no_live_task_id}": {"project_id": self.proj_a, "kind": "task", "id": direct_erased_no_live_task_id, "data": {"title": "Stale Direct Task"}},
                    f"{self.proj_a}|plan|{direct_erased_no_live_plan_id}": {"project_id": self.proj_a, "kind": "plan", "id": direct_erased_no_live_plan_id, "data": {"state": "approved"}},
                },
                "held_external_actions": [],
                "erased_keys": [],
            }),
            encoding="utf-8",
        )

        applied = portfolio_import.apply_rollback(
            self.store,
            rollback_id=rb["rollback_id"],
            legacy_target_path=legacy_copy,
            owner_confirmed=True,
        )
        self.assertTrue(applied["independent_verification_passed"])
        self.assertEqual(applied["verification_defects"], [])
        self.assertEqual(applied["erased_removed_count"], 3)
        self.assertEqual(applied["erasure_digest"], rb["erasure_digest"])

        written_obj = json.loads(legacy_copy.read_text(encoding="utf-8"))
        written = written_obj["records"]
        self.assertIn(f"{self.proj_a}|task|{live_task_id}", written)
        self.assertNotIn(f"{self.proj_a}|task|{tomb_only_id}", written)
        self.assertNotIn(f"{self.proj_a}|task|{direct_erased_no_live_task_id}", written)
        self.assertNotIn(f"{self.proj_a}|plan|{direct_erased_no_live_plan_id}", written)
        self.assertEqual(written_obj["native_denials"], rb["native_denials"])
        self.assertEqual(written_obj["erasure_digest"], rb["erasure_digest"])
        self.assertTrue(any(k.endswith(f"|{tomb_only_id}") for k in written_obj["erased_keys"]))

    def test_rb3_rollback_after_vault_and_operations_import_classifies_maven_only_filters_restricted_and_credentials(self) -> None:
        projects = [_project_dict(self.proj_a, label="Combined Portfolio Project")]
        task_id = str(uuid4())
        prose_note_id = str(uuid4())

        # 1. Import portfolio records including an everyday note discussing passwords/keys in prose.
        imp = portfolio_import.import_portfolio(
            self.store,
            projects=projects,
            envelopes=[
                _env(
                    self.proj_a,
                    "cloud",
                    rr.make_change(
                        None,
                        "task",
                        {"title": "Portfolio Task", "state": "open", "added_on": "2026-06-01", "priority": "high"},
                        "seed task",
                        record_id=task_id,
                    ),
                ),
                _env(
                    self.proj_a,
                    "cloud",
                    rr.make_change(
                        None,
                        "note",
                        {
                            "title": "Password and API Key Rotation Runbook",
                            "body": "Remember to rotate your password, api_key, oauth_token, and private key via 1Password quarterly.",
                        },
                        "seed note",
                        record_id=prose_note_id,
                    ),
                ),
            ],
            rehearsal_id="reh-rb3-combined",
        )
        self.assertTrue(imp["verified"])

        # 2. Seed combined Vault + Calendar + Inbox + Operations + Planning typed records into Store.
        self.store.put(
            "nexus:vault",
            "vault_source",
            "src-mail-1",
            {"source_id": "src-mail-1", "provider": "gmail", "account": "user@example.invalid"},
            expected=None,
            request_id="rb3-vsrc",
        )
        self.store.put(
            "nexus:vault",
            "vault_message",
            "vmsg-everyday",
            {
                "source_id": "src-mail-1",
                "subject": "Re: Password reset and OAuth token rotation",
                "body_text": "Hi team, please update your password and api_key in 1Password before Friday.",
            },
            expected=None,
            request_id="rb3-vmsg-ok",
        )
        self.store.put(
            "nexus:vault",
            "vault_message",
            "vmsg-raw-pem",
            {
                "source_id": "src-mail-1",
                "subject": "Forwarded cert",
                "body_text": "-----BEGIN ED25519 PRIVATE KEY-----\nRAW-PEM-SENTINEL-DO-NOT-WRITE\n-----END ED25519 PRIVATE KEY-----",
            },
            expected=None,
            request_id="rb3-vmsg-pem",
        )
        self.store.put(
            "nexus:vault",
            "vault_message",
            "vmsg-raw-oauth",
            {
                "source_id": "src-mail-1",
                "subject": "Webhook metadata",
                "metadata": {"oauth_token": "RAW-OAUTH-SENTINEL-DO-NOT-WRITE"},
            },
            expected=None,
            request_id="rb3-vmsg-oauth",
        )
        self.store.put(
            "nexus:vault",
            "vault_message",
            "vmsg-restricted-export",
            {
                "source_id": "src-restricted-export",
                "subject": "Restricted source email",
                "body_text": "RESTRICTED-EXPORT-SENTINEL-DO-NOT-WRITE",
            },
            expected=None,
            request_id="rb3-vmsg-rest-exp",
        )
        self.store.put(
            "nexus:vault",
            "vault_message",
            "vmsg-restricted-backup",
            {
                "source_id": "src-restricted-backup",
                "subject": "Restricted backup email",
                "body_text": "RESTRICTED-BACKUP-SENTINEL-DO-NOT-WRITE",
            },
            expected=None,
            request_id="rb3-vmsg-rest-bak",
        )
        self.store.put(
            "nexus",
            "cal_source",
            "cal-src-1",
            {"source_id": "cal-src-1", "provider": "google_calendar"},
            expected=None,
            request_id="rb3-csrc",
        )
        self.store.put(
            "nexus",
            "cal_event",
            "cal-ev-1",
            {"source_id": "cal-src-1", "title": "Weekly review", "start": "2026-06-15T14:00:00Z"},
            expected=None,
            request_id="rb3-cev",
        )
        self.store.put(
            "nexus:inbox",
            "inbox_row",
            "inb-row-1",
            {"source_id": "src-mail-1", "status": "open", "subject": "Follow up"},
            expected=None,
            request_id="rb3-irow",
        )
        self.store.put(
            "nexus:operations",
            "ops_source_mapping",
            "ops-map-1",
            {"source_id": "src-mail-1", "legacy_name": "gmail-main"},
            expected=None,
            request_id="rb3-omap",
        )
        self.store.put(
            "nexus",
            "plan_day",
            "2026-06-15",
            {"date": "2026-06-15", "focus_ids": [task_id]},
            expected=None,
            request_id="rb3-pday",
        )

        # Restrict two Vault sources from export and backup respectively.
        self.store.restrict("source", "src-restricted-export", destinations=("export",))
        self.store.restrict("source", "src-restricted-backup", destinations=("backup",))

        supp_path = self.tmp / "rb3_combined_supp.enc.json"
        rb = portfolio_import.export_rollback(
            self.store,
            rehearsal_id="reh-rb3-combined",
            supplement_path=supp_path,
            supplement_key=self.supp_key,
        )
        rb_json = json.dumps(rb)

        # Rollback succeeds cleanly without crashing on everyday prose OR raw credentials in Vault!
        self.assertTrue(rb["safe_to_reopen_legacy"])
        self.assertEqual(rb["restricted_excluded_count"], 2)
        self.assertEqual(rb["credentials_excluded_count"], 2)

        # legacy_delta contains ONLY genuine portfolio records (project, task, everyday prose note) —
        # ZERO nexus:vault / calendar / inbox / operations / planning records!
        delta_keys = {(e["project_id"], e["kind"], e["id"]) for e in rb["legacy_delta"]}
        self.assertEqual(
            delta_keys,
            {
                (self.proj_a, "project", self.proj_a),
                (self.proj_a, "task", task_id),
                (self.proj_a, "note", prose_note_id),
            },
        )

        # Encrypted supplement contains ONLY eligible MAVEN-only records (everyday email + calendar + inbox + ops + plan_day),
        # NEVER restricted records and NEVER raw credentials!
        ver = portfolio_import.verify_rollback_supplement(
            supp_path,
            supplement_key=self.supp_key,
            expected_erased_ids=rb["erased_record_ids"],
        )
        self.assertTrue(ver["verified"])
        self.assertEqual(ver["record_count"], rb["supplement_record_count"])
        supp_keys = {(r["project_id"], r["kind"], r["id"]) for r in ver["records"]}
        self.assertEqual(
            supp_keys,
            {
                ("nexus:vault", "vault_source", "src-mail-1"),
                ("nexus:vault", "vault_message", "vmsg-everyday"),
                ("nexus", "cal_source", "cal-src-1"),
                ("nexus", "cal_event", "cal-ev-1"),
                ("nexus:inbox", "inbox_row", "inb-row-1"),
                ("nexus:operations", "ops_source_mapping", "ops-map-1"),
                ("nexus", "plan_day", "2026-06-15"),
            },
        )
        ver_json = json.dumps(ver)
        for forbidden_sentinel in (
            "RAW-PEM-SENTINEL-DO-NOT-WRITE",
            "RAW-OAUTH-SENTINEL-DO-NOT-WRITE",
            "RESTRICTED-EXPORT-SENTINEL-DO-NOT-WRITE",
            "RESTRICTED-BACKUP-SENTINEL-DO-NOT-WRITE",
        ):
            self.assertNotIn(forbidden_sentinel, rb_json)
            self.assertNotIn(forbidden_sentinel, ver_json)
            self.assertNotIn(forbidden_sentinel, supp_path.read_text(encoding="utf-8"))

        # Genuine lossy edge holds are still retained:
        # 1) A portfolio note with raw credential material is withheld AND flags safe_to_reopen_legacy=False!
        # 2) A MAVEN-only record with requires_maven_state=True flags safe_to_reopen_legacy=False!
        bad_note_id = str(uuid4())
        self.store.put(
            self.proj_a,
            "knowledge",
            bad_note_id,
            {
                "title": "Note With Embedded Key Material",
                "body": "-----BEGIN PKCS8 PRIVATE KEY-----\nRAW-NOTE-KEY-SENTINEL\n-----END PKCS8 PRIVATE KEY-----",
                "status": "accepted",
            },
            expected=None,
            request_id="rb3-bad-note",
        )
        self.store.put(
            "nexus:operations",
            "ops_held_action",
            "ops-lossy-1",
            {"action": "archive", "requires_maven_state": True},
            expected=None,
            request_id="rb3-lossy-ops",
        )
        rb_lossy = portfolio_import.export_rollback(
            self.store,
            rehearsal_id="reh-rb3-combined",
            supplement_path=self.tmp / "rb3_lossy_supp.enc.json",
            supplement_key=self.supp_key,
        )
        self.assertFalse(rb_lossy["safe_to_reopen_legacy"])
        self.assertGreaterEqual(len(rb_lossy["hold_reasons"]), 2)
        self.assertTrue(any(bad_note_id in r for r in rb_lossy["hold_reasons"]))
        self.assertTrue(any("ops-lossy-1" in r for r in rb_lossy["hold_reasons"]))
        self.assertNotIn("RAW-NOTE-KEY-SENTINEL", json.dumps(rb_lossy))


if __name__ == "__main__":
    unittest.main()

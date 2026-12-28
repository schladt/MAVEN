"""Focused unit tests for tools.maven.inventory (FA, interrupted sync, divergence & loop guard)."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from tests.maven_keys import MemoryKeys
from tools.maven import inventory, peer_identity, recovery
from tools.maven.store import Store


class InventoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hm_inventory_test_")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "node_mac")

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_folderless_project_discovery_exclusions_and_owner_annotation_preservation(self) -> None:
        # FA-A01: Knowledge-only (folderless) project view & export.
        view0 = inventory.handle(self.store, "inventory.project.view", {"project_id": "proj-ko"})
        self.assertTrue(view0["folderless"])
        self.assertEqual(view0["coverage"]["status"], "not_inventoried")
        self.assertFalse(view0["credential_values_included"])
        exp0 = inventory.handle(self.store, "inventory.project.export", {"project_id": "proj-ko"})
        json.dumps(exp0)
        self.assertIn("Folderless: Yes", exp0["markdown"])

        # Register local directory with exclusion rules.
        ws_dir = self.tmp / "ws_alpha"
        ws_dir.mkdir()
        (ws_dir / "plan.md").write_text("# Plan v1\n", encoding="utf-8")
        (ws_dir / "ignored_dir").mkdir()
        (ws_dir / "ignored_dir" / "secret.txt").write_text("skip me", encoding="utf-8")
        (ws_dir / ".git").mkdir()
        (ws_dir / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

        loc = inventory.handle(
            self.store,
            "inventory.location.register",
            {
                "project_id": "proj-alpha",
                "location_id": "loc-mac",
                "location_type": "local_dir",
                "path_or_uri": str(ws_dir),
                "exclude_patterns": ["ignored_dir", "ignored_dir/*"],
            },
        )
        self.assertFalse(loc["write_authorized"])

        disc1 = inventory.handle(self.store, "inventory.location.discover", {"project_id": "proj-alpha", "location_id": "loc-mac"})
        self.assertEqual(disc1["discovered_count"], 1)
        self.assertEqual(disc1["coverage"], "complete")
        displayed = inventory.handle(self.store, "inventory.project.view", {"project_id": "proj-alpha"})
        self.assertEqual(displayed["coverage"]["status"], "complete")

        assets = inventory.handle(self.store, "inventory.asset.list", {"project_id": "proj-alpha"})
        self.assertEqual(assets["count"], 1)
        aid = assets["assets"][0]["asset_id"]
        self.assertEqual(displayed["assets"][0]["revision"], assets["assets"][0]["revision"])
        self.assertEqual(assets["assets"][0]["protection_status"], "local_only")
        self.assertFalse(assets["assets"][0]["independently_backed_up"])

        # Owner edits description & annotations; subsequent discovery refresh must preserve them (FA-A13)!
        inventory.handle(
            self.store,
            "inventory.asset.upsert",
            {
                "project_id": "proj-alpha",
                "asset_id": aid,
                "name": "plan.md",
                "description": "Owner curated project plan",
                "owner_annotations": {"review": "approved"},
                "classification": "final",
                "locations": assets["assets"][0]["locations"],
            },
        )
        # Modify file slightly so discovery re-processes it.
        (ws_dir / "plan.md").write_text("# Plan v2\n", encoding="utf-8")
        disc2 = inventory.handle(self.store, "inventory.location.discover", {"project_id": "proj-alpha", "location_id": "loc-mac"})
        self.assertEqual(disc2["discovered_count"], 1)
        current = inventory.handle(self.store, "inventory.asset.get", {"project_id": "proj-alpha", "asset_id": aid})
        self.assertNotEqual(displayed["assets"][0]["revision"], current["revision"])
        self.assertEqual(inventory.handle(self.store, "inventory.project.view", {"project_id": "proj-alpha"})["assets"][0]["revision"],
                         current["revision"])
        refreshed = current["asset"]
        self.assertEqual(refreshed["description"], "Owner curated project plan")
        self.assertEqual(refreshed["owner_annotations"], {"review": "approved"})

        # Removing inventory entry & location NEVER deletes underlying files (FA-A14)!
        rem_a = inventory.handle(self.store, "inventory.asset.remove", {"project_id": "proj-alpha", "asset_id": aid})
        self.assertFalse(rem_a["underlying_files_deleted"])
        rem_l = inventory.handle(self.store, "inventory.location.remove", {"project_id": "proj-alpha", "location_id": "loc-mac"})
        self.assertFalse(rem_l["underlying_files_deleted"])
        self.assertTrue((ws_dir / "plan.md").exists())

        # Inaccessible location preserves existing inventory & reports partial coverage (FA-A36).
        inventory.handle(
            self.store,
            "inventory.location.register",
            {"project_id": "proj-alpha", "location_id": "loc-offline", "location_type": "local_dir", "path_or_uri": str(self.tmp / "unmounted_drive")},
        )
        disc_off = inventory.handle(self.store, "inventory.location.discover", {"project_id": "proj-alpha", "location_id": "loc-offline"})
        self.assertEqual(disc_off["coverage"], "partial")
        self.assertEqual(inventory.handle(self.store, "inventory.project.view", {"project_id": "proj-alpha"})["coverage"]["status"], "partial")
        self.assertEqual(disc_off["inaccessible_locations"], ["loc-offline"])
        self.assertTrue(disc_off["existing_inventory_preserved"])

    def test_interrupted_transfer_resume_and_mid_transfer_revocation(self) -> None:
        src_dir = self.tmp / "peer_a"
        dst_dir = self.tmp / "peer_b"
        src_dir.mkdir()
        dst_dir.mkdir()
        src_file = src_dir / "dataset.bin"
        dst_file = dst_dir / "dataset.bin"
        payload = (b"0123456789ABCDEF" * 400)  # 6400 bytes
        src_file.write_bytes(payload)
        expected_sha = hashlib.sha256(payload).hexdigest()

        inventory.handle(
            self.store,
            "inventory.asset.upsert",
            {
                "project_id": "proj-sync",
                "asset_id": "ast-data",
                "name": "dataset.bin",
                "locations": [{"location_id": "loc-a", "machine_id": "mac", "path": str(src_file), "digest": expected_sha, "size": len(payload)}],
            },
        )
        inventory.handle(
            self.store,
            "inventory.sync.configure",
            {
                "project_id": "proj-sync",
                "rule_id": "rule-1",
                "asset_id": "ast-data",
                "source_location_id": "loc-a",
                "dest_location_id": "loc-b",
                "source_path": str(src_file),
                "dest_path": str(dst_file),
                "direction": "bidirectional",
                "chunk_size": 1024,
                "writer_id": "writer-primary",
            },
        )

        # Single-writer guard rejects a second writer claiming the same destination path!
        with self.assertRaises(ValueError):
            inventory.handle(
                self.store,
                "inventory.sync.configure",
                {
                    "project_id": "proj-sync",
                    "rule_id": "rule-competing",
                    "asset_id": "ast-data",
                    "source_location_id": "loc-a",
                    "dest_location_id": "loc-b",
                    "source_path": str(src_file),
                    "dest_path": str(dst_file),
                    "writer_id": "writer-second",
                },
            )

        # Competing provider-managed / Git-managed sync rejected!
        with self.assertRaises(ValueError):
            inventory.handle(
                self.store,
                "inventory.sync.configure",
                {
                    "project_id": "proj-sync",
                    "asset_id": "ast-data",
                    "source_location_id": "loc-a",
                    "dest_location_id": "loc-git",
                    "source_path": str(src_file),
                    "dest_path": str(self.tmp / "git_copy.bin"),
                    "git_managed": True,
                },
            )

        # Interrupted transfer after 2 chunks: dest_file MUST NOT exist yet!
        part1 = inventory.handle(
            self.store,
            "inventory.sync.run",
            {"project_id": "proj-sync", "rule_id": "rule-1", "max_chunks": 2},
        )
        self.assertEqual(part1["status"], "interrupted")
        self.assertEqual(part1["bytes_received"], 2048)
        self.assertFalse(part1["dest_published"])
        self.assertFalse(dst_file.exists())

        # Premature commit on incomplete staging MUST fail without publishing!
        with self.assertRaises(ValueError):
            inventory.handle(self.store, "inventory.transfer.commit", {"transfer_id": part1["transfer_id"]})
        self.assertFalse(dst_file.exists())

        # Resume and finish remaining chunks!
        done = inventory.handle(
            self.store,
            "inventory.sync.run",
            {"project_id": "proj-sync", "rule_id": "rule-1"},
        )
        self.assertEqual(done["status"], "committed")
        self.assertTrue(done["dest_published"])
        self.assertEqual(done["digest"], expected_sha)
        self.assertEqual(dst_file.read_bytes(), payload)
        # Synchronized copy is NOT an independent backup (FA-A21)!
        self.assertFalse(done["independently_backed_up"])
        ast = inventory.handle(self.store, "inventory.asset.get", {"project_id": "proj-sync", "asset_id": "ast-data"})["asset"]
        self.assertEqual(ast["protection_status"], "synchronized_only")
        self.assertFalse(ast["independently_backed_up"])

        # Mid-transfer permission revocation aborts transfer and NEVER publishes partial copy!
        src_file2 = src_dir / "restricted.bin"
        dst_file2 = dst_dir / "restricted.bin"
        src_file2.write_bytes(b"R" * 4096)
        inventory.handle(
            self.store,
            "inventory.asset.upsert",
            {
                "project_id": "proj-sync",
                "asset_id": "ast-restricted",
                "name": "restricted.bin",
                "policy": {"allowed_devices": [self.store.device_id]},
                "locations": [{"location_id": "loc-a", "machine_id": "mac", "path": str(src_file2)}],
            },
        )
        t_start = inventory.handle(
            self.store,
            "inventory.transfer.start",
            {
                "project_id": "proj-sync",
                "asset_id": "ast-restricted",
                "source_location_id": "loc-a",
                "dest_location_id": "loc-b",
                "source_path": str(src_file2),
                "dest_path": str(dst_file2),
                "chunk_size": 1024,
            },
        )
        inventory.handle(self.store, "inventory.transfer.chunk", {"transfer_id": t_start["transfer_id"], "read_from_source": True})

        # Revoke permission mid-transfer!
        pol_res = inventory.handle(
            self.store,
            "inventory.policy.set",
            {"project_id": "proj-sync", "asset_id": "ast-restricted", "policy": {"allowed_devices": ["other-device-only"]}},
        )
        self.assertIn(t_start["transfer_id"], pol_res["aborted_transfers"])
        self.assertFalse(pol_res["retained_copies_deleted"])
        self.assertFalse(dst_file2.exists())
        st = inventory.handle(self.store, "inventory.transfer.status", {"transfer_id": t_start["transfer_id"]})
        self.assertEqual(st["state"], "revoked_aborted")
        self.assertFalse(st["staged_exists"])
        with self.assertRaises(ValueError):
            inventory.handle(self.store, "inventory.transfer.commit", {"transfer_id": t_start["transfer_id"]})

    def test_loop_guard_divergence_preservation_missing_source_and_conflict_resolution(self) -> None:
        dir_a = self.tmp / "a"
        dir_b = self.tmp / "b"
        dir_a.mkdir()
        dir_b.mkdir()
        fa = dir_a / "notes.md"
        fb = dir_b / "notes.md"
        fa.write_text("v1 common base\n", encoding="utf-8")

        inventory.handle(
            self.store,
            "inventory.asset.upsert",
            {
                "project_id": "proj-loop",
                "asset_id": "ast-notes",
                "name": "notes.md",
                "locations": [{"location_id": "loc-a", "machine_id": "mac", "path": str(fa)}],
            },
        )
        inventory.handle(
            self.store,
            "inventory.sync.configure",
            {
                "project_id": "proj-loop",
                "rule_id": "rule-bidir",
                "asset_id": "ast-notes",
                "source_location_id": "loc-a",
                "dest_location_id": "loc-b",
                "source_path": str(fa),
                "dest_path": str(fb),
                "direction": "bidirectional",
            },
        )

        # Initial sync A -> B establishes common base & sync guard watermark.
        r1 = inventory.handle(self.store, "inventory.sync.run", {"project_id": "proj-loop", "rule_id": "rule-bidir"})
        self.assertEqual(r1["status"], "committed")

        # Echo / loop guard: immediate reverse sync B -> A with verified digest from A is suppressed!
        r_echo = inventory.handle(
            self.store,
            "inventory.sync.run",
            {"project_id": "proj-loop", "rule_id": "rule-bidir", "reverse": True},
        )
        self.assertEqual(r_echo["status"], "suppressed_loop")
        self.assertTrue(r_echo["loop_detected"])

        # Re-running A -> B with unchanged content skips cleanly without retransmitting.
        r_same = inventory.handle(self.store, "inventory.sync.run", {"project_id": "proj-loop", "rule_id": "rule-bidir"})
        self.assertEqual(r_same["status"], "unchanged")
        self.assertEqual(r_same["bytes_transferred"], 0)

        # Concurrent divergent edits on BOTH A and B!
        fa.write_text("v2 edited on A\n", encoding="utf-8")
        fb.write_text("v2 edited on B\n", encoding="utf-8")
        r_div = inventory.handle(self.store, "inventory.sync.run", {"project_id": "proj-loop", "rule_id": "rule-bidir"})
        self.assertEqual(r_div["status"], "conflict_divergent")
        self.assertTrue(r_div["preserved_both"])
        self.assertFalse(r_div["dest_overwritten"])
        # Verify BOTH files remain intact!
        self.assertEqual(fa.read_text(encoding="utf-8"), "v2 edited on A\n")
        self.assertEqual(fb.read_text(encoding="utf-8"), "v2 edited on B\n")

        # Stale conflict resolution rejected if wrong digests supplied; exact digests succeed!
        with self.assertRaises(ValueError):
            inventory.handle(
                self.store,
                "inventory.conflict.resolve",
                {
                    "project_id": "proj-loop",
                    "conflict_id": r_div["conflict_id"],
                    "resolution": "keep_source",
                    "expected_source_digest": "0" * 64,
                    "expected_dest_digest": r_div["dest_digest"],
                },
            )
        resolved = inventory.handle(
            self.store,
            "inventory.conflict.resolve",
            {
                "project_id": "proj-loop",
                "conflict_id": r_div["conflict_id"],
                "resolution": "keep_both_renamed",
                "expected_source_digest": r_div["source_digest"],
                "expected_dest_digest": r_div["dest_digest"],
            },
        )
        self.assertEqual(resolved["status"], "resolved")
        self.assertTrue(Path(resolved["copied_conflict_path"]).exists())

        # Missing source guard: deleting A NEVER deletes B!
        fa.unlink()
        r_missing = inventory.handle(self.store, "inventory.sync.run", {"project_id": "proj-loop", "rule_id": "rule-bidir"})
        self.assertEqual(r_missing["status"], "source_missing_preserved_dest")
        self.assertTrue(r_missing["dest_preserved"])
        self.assertFalse(r_missing["dest_deleted"])
        self.assertTrue(fb.exists())

        # 3-hop cycle suppression (A -> B -> C -> A) and mid-transfer concurrent destination divergence.
        dir_c = self.tmp / "c"
        dir_c.mkdir()
        fc = dir_c / "cycle.md"
        fa2 = dir_a / "cycle.md"
        fb2 = dir_b / "cycle.md"
        fa2.write_text("cycle payload\n", encoding="utf-8")
        r_ab = inventory.handle(
            self.store,
            "inventory.sync.run",
            {"project_id": "proj-loop", "asset_id": "ast-cycle", "source_location_id": "loc-a", "dest_location_id": "loc-b", "source_path": str(fa2), "dest_path": str(fb2)},
        )
        self.assertEqual(r_ab["status"], "committed")
        r_bc = inventory.handle(
            self.store,
            "inventory.sync.run",
            {"project_id": "proj-loop", "asset_id": "ast-cycle", "source_location_id": "loc-b", "dest_location_id": "loc-c", "source_path": str(fb2), "dest_path": str(fc)},
        )
        self.assertEqual(r_bc["status"], "committed")
        r_ca = inventory.handle(
            self.store,
            "inventory.sync.run",
            {"project_id": "proj-loop", "asset_id": "ast-cycle", "source_location_id": "loc-c", "dest_location_id": "loc-a", "source_path": str(fc), "dest_path": str(fa2)},
        )
        self.assertEqual(r_ca["status"], "suppressed_loop")
        self.assertTrue(r_ca["loop_detected"])

        # Mid-transfer concurrent edit of destination aborts commit with conflict_divergent.
        mid_src = dir_a / "mid.bin"
        mid_dst = dir_b / "mid.bin"
        mid_src.write_bytes(b"X" * 2048)
        t_mid = inventory.handle(
            self.store,
            "inventory.transfer.start",
            {"project_id": "proj-loop", "asset_id": "ast-mid", "source_location_id": "loc-a", "dest_location_id": "loc-b", "source_path": str(mid_src), "dest_path": str(mid_dst), "chunk_size": 1024},
        )
        inventory.handle(self.store, "inventory.transfer.chunk", {"transfer_id": t_mid["transfer_id"], "read_from_source": True})
        inventory.handle(self.store, "inventory.transfer.chunk", {"transfer_id": t_mid["transfer_id"], "read_from_source": True})
        mid_dst.write_bytes(b"Y" * 100)  # Concurrent edit while transfer was in flight!
        c_mid = inventory.handle(self.store, "inventory.transfer.commit", {"transfer_id": t_mid["transfer_id"]})
        self.assertEqual(c_mid["status"], "conflict_divergent")
        self.assertFalse(c_mid["dest_published"])
        self.assertEqual(mid_dst.read_bytes(), b"Y" * 100)

    def test_global_view_dedup_health_authoritative_and_secret_rejection(self) -> None:
        with self.assertRaises(ValueError):
            inventory.handle(
                self.store,
                "inventory.asset.upsert",
                {"project_id": "p1", "name": "creds.txt", "owner_annotations": {"password": "do-not-store"}},
            )

        inventory.handle(
            self.store,
            "inventory.asset.upsert",
            {
                "project_id": "p1",
                "asset_id": "shared-1",
                "name": "sow.docx",
                "additional_projects": ["p2"],
                "locations": [
                    {"location_id": "loc-mac", "machine_id": "mac", "path": "/tmp/sow.docx", "digest": "a" * 64, "size": 1000},
                    {"location_id": "loc-sp", "machine_id": "cloud", "provider": "sharepoint", "path": "sp://sow.docx", "digest": "a" * 64, "size": 1000},
                ],
            },
        )
        auth = inventory.handle(
            self.store,
            "inventory.asset.set_authoritative",
            {"project_id": "p1", "asset_id": "shared-1", "location_id": "loc-sp"},
        )
        self.assertEqual(auth["authoritative_location_id"], "loc-sp")
        self.assertFalse(auth["competing_copies_deleted"])

        # Same name, different content flagged without merging (FA-A16).
        same_name = inventory.handle(
            self.store,
            "inventory.asset.upsert",
            {
                "project_id": "p1",
                "asset_id": "other-sow",
                "name": "sow.docx",
                "locations": [{"location_id": "loc-mac-2", "machine_id": "mac", "path": "/tmp/other_sow.docx", "digest": "b" * 64, "size": 500}],
            },
        )
        self.assertIn("shared-1", same_name["same_name_different_content"])

        gv = inventory.handle(self.store, "inventory.global.view", {"machine_id": "mac"})
        self.assertEqual(gv["unique_asset_count"], 2)
        self.assertIn("shared-1", gv["shared_asset_ids"])
        self.assertIn("other-sow", gv["machine_only_unprotected_assets"])
        self.assertNotIn("shared-1", gv["machine_only_unprotected_assets"])

        health = inventory.handle(self.store, "inventory.health", {"project_id": "p1"})
        self.assertGreater(health["total_issues"], 0)

    def test_mid_transfer_withdrawal_device_revocation_and_new_scope(self) -> None:
        src_dir = self.tmp / "w_src"
        dst_dir = self.tmp / "w_dst"
        src_dir.mkdir()
        dst_dir.mkdir()

        # 1) Deterministic mid-transfer withdrawal via Store.erase -> rejects chunk/commit and cleans staged .part.
        f1 = src_dir / "erased.bin"
        d1 = dst_dir / "erased.bin"
        f1.write_bytes(b"E" * 2048)
        inventory.handle(
            self.store,
            "inventory.asset.upsert",
            {"project_id": "proj-w", "asset_id": "ast-erase", "name": "erased.bin", "locations": [{"location_id": "la", "machine_id": "m1", "path": str(f1)}]},
        )
        t1 = inventory.handle(
            self.store,
            "inventory.transfer.start",
            {"project_id": "proj-w", "asset_id": "ast-erase", "source_location_id": "la", "dest_location_id": "lb", "source_path": str(f1), "dest_path": str(d1), "chunk_size": 1024},
        )
        inventory.handle(self.store, "inventory.transfer.chunk", {"transfer_id": t1["transfer_id"], "read_from_source": True})
        epoch_before = self.store.projection_epoch()
        self.store.erase("proj-w", "inventory.asset", "ast-erase")
        self.assertGreater(self.store.projection_epoch(), epoch_before)

        with self.assertRaises(ValueError):
            inventory.handle(self.store, "inventory.transfer.chunk", {"transfer_id": t1["transfer_id"], "read_from_source": True})
        self.assertFalse(d1.exists())
        st1 = inventory.handle(self.store, "inventory.transfer.status", {"transfer_id": t1["transfer_id"]})
        self.assertEqual(st1["state"], "revoked_aborted")
        self.assertFalse(st1["staged_exists"])

        # 2) Deterministic mid-transfer new destination scope denial via Store.restrict -> rejects commit!
        f2 = src_dir / "scoped.bin"
        d2 = dst_dir / "scoped.bin"
        f2.write_bytes(b"S" * 2048)
        inventory.handle(
            self.store,
            "inventory.asset.upsert",
            {"project_id": "proj-scope", "asset_id": "ast-scope", "name": "scoped.bin", "locations": [{"location_id": "la", "machine_id": "m1", "path": str(f2)}]},
        )
        t2 = inventory.handle(
            self.store,
            "inventory.transfer.start",
            {
                "project_id": "proj-scope",
                "asset_id": "ast-scope",
                "source_location_id": "la",
                "dest_location_id": "lb",
                "source_path": str(f2),
                "dest_path": str(d2),
                "destination_scope": "external_share",
                "chunk_size": 1024,
            },
        )
        inventory.handle(self.store, "inventory.transfer.chunk", {"transfer_id": t2["transfer_id"], "read_from_source": True})
        inventory.handle(self.store, "inventory.transfer.chunk", {"transfer_id": t2["transfer_id"], "read_from_source": True})
        # Restrict destination BEFORE commit!
        self.store.restrict("project", "proj-scope", destinations=["external_share"])
        with self.assertRaises(ValueError):
            inventory.handle(self.store, "inventory.transfer.commit", {"transfer_id": t2["transfer_id"]})
        self.assertFalse(d2.exists())
        self.assertFalse(inventory.handle(self.store, "inventory.transfer.status", {"transfer_id": t2["transfer_id"]})["staged_exists"])

        # 3) Deterministic mid-transfer device revocation via peer_identity.revoke + Store.revoked(device_id)!
        with (
            closing(Store(self.tmp / "rev_local", key_store=MemoryKeys())) as local_s,
            closing(Store(self.tmp / "rev_peer", key_store=MemoryKeys())) as peer_s,
        ):
            ident = peer_identity.identity(peer_s)
            peer_identity.admit(local_s, ident, ident["fingerprint"])
            f3 = src_dir / "peer_doc.bin"
            d3 = dst_dir / "peer_doc.bin"
            f3.write_bytes(b"P" * 2048)
            inventory.handle(
                local_s,
                "inventory.asset.upsert",
                {"project_id": "proj-peer", "asset_id": "ast-peer", "name": "peer_doc.bin", "locations": [{"location_id": "la", "machine_id": local_s.device_id, "path": str(f3)}]},
            )
            t3 = inventory.handle(
                local_s,
                "inventory.transfer.start",
                {
                    "project_id": "proj-peer",
                    "asset_id": "ast-peer",
                    "source_location_id": "la",
                    "dest_location_id": "lb",
                    "source_path": str(f3),
                    "dest_path": str(d3),
                    "target_device_id": peer_s.device_id,
                    "chunk_size": 1024,
                },
            )
            inventory.handle(local_s, "inventory.transfer.chunk", {"transfer_id": t3["transfer_id"], "read_from_source": True})
            peer_identity.revoke(local_s, peer_s.device_id)
            self.assertTrue(local_s.revoked(peer_s.device_id))

            # Neither resume nor commit may succeed for a revoked target device!
            with self.assertRaises(ValueError):
                inventory.handle(
                    local_s,
                    "inventory.transfer.start",
                    {
                        "transfer_id": t3["transfer_id"],
                        "project_id": "proj-peer",
                        "asset_id": "ast-peer",
                        "source_location_id": "la",
                        "dest_location_id": "lb",
                        "source_path": str(f3),
                        "dest_path": str(d3),
                        "target_device_id": peer_s.device_id,
                    },
                )
            self.assertFalse(d3.exists())
            self.assertEqual(inventory.handle(local_s, "inventory.transfer.status", {"transfer_id": t3["transfer_id"]})["state"], "revoked_aborted")

    def test_stale_metadata_revision_destination_guard_and_no_deleting_arbitrary_paths(self) -> None:
        src_dir = self.tmp / "s_src"
        dst_dir = self.tmp / "s_dst"
        src_dir.mkdir()
        dst_dir.mkdir()
        f1 = src_dir / "report.bin"
        d1 = dst_dir / "report.bin"
        f1.write_bytes(b"V" * 2048)

        inventory.handle(
            self.store,
            "inventory.location.register",
            {"project_id": "proj-stale", "location_id": "loc-dst", "location_type": "local_dir", "path_or_uri": str(dst_dir)},
        )
        inventory.handle(
            self.store,
            "inventory.asset.upsert",
            {"project_id": "proj-stale", "asset_id": "ast-rep", "name": "report.bin", "description": "v1", "locations": [{"location_id": "loc-src", "machine_id": "m1", "path": str(f1)}]},
        )

        # Stage all chunks, then mutate source asset metadata BEFORE commit -> must NOT promote stale bytes!
        t1 = inventory.handle(
            self.store,
            "inventory.transfer.start",
            {"project_id": "proj-stale", "asset_id": "ast-rep", "source_location_id": "loc-src", "dest_location_id": "loc-dst", "source_path": str(f1), "dest_path": str(d1), "chunk_size": 1024},
        )
        inventory.handle(self.store, "inventory.transfer.chunk", {"transfer_id": t1["transfer_id"], "read_from_source": True})
        inventory.handle(self.store, "inventory.transfer.chunk", {"transfer_id": t1["transfer_id"], "read_from_source": True})
        inventory.handle(
            self.store,
            "inventory.asset.upsert",
            {"project_id": "proj-stale", "asset_id": "ast-rep", "name": "report.bin", "description": "v2 updated", "locations": [{"location_id": "loc-src", "machine_id": "m1", "path": str(f1)}]},
        )
        with self.assertRaises(ValueError):
            inventory.handle(self.store, "inventory.transfer.commit", {"transfer_id": t1["transfer_id"]})
        self.assertFalse(d1.exists())
        self.assertEqual(inventory.handle(self.store, "inventory.transfer.status", {"transfer_id": t1["transfer_id"]})["state"], "stale_aborted")

        # Arbitrary path deletion protection: tampered staging_path pointing outside inventory_staging MUST NOT unlink!
        outside_file = self.tmp / "innocent_external_file.txt"
        outside_file.write_text("do not delete me", encoding="utf-8")
        t2 = inventory.handle(
            self.store,
            "inventory.transfer.start",
            {"project_id": "proj-stale", "asset_id": "ast-rep", "source_location_id": "loc-src", "dest_location_id": "loc-dst", "source_path": str(f1), "dest_path": str(d1), "chunk_size": 1024},
        )
        with self.store.transaction():
            self.store.db.execute(
                "UPDATE inventory_transfers SET staging_path = ? WHERE transfer_id = ?",
                (str(outside_file), t2["transfer_id"]),
            )
        with self.assertRaises(ValueError):
            inventory.handle(self.store, "inventory.transfer.abort", {"transfer_id": t2["transfer_id"]})
        with self.assertRaises(ValueError):
            inventory.handle(self.store, "inventory.transfer.commit", {"transfer_id": t2["transfer_id"]})
        self.assertTrue(outside_file.exists())
        self.assertEqual(outside_file.read_text(encoding="utf-8"), "do not delete me")

        # Symlink planted inside inventory_staging pointing to outside_file MUST NOT unlink outside_file or follow symlink!
        sym = (self.store.root / "inventory_staging" / "evil.part")
        sym.symlink_to(outside_file)
        with self.store.transaction():
            self.store.db.execute(
                "UPDATE inventory_transfers SET staging_path = ? WHERE transfer_id = ?",
                (str(sym), t2["transfer_id"]),
            )
        with self.assertRaises(ValueError):
            inventory.handle(self.store, "inventory.transfer.abort", {"transfer_id": t2["transfer_id"]})
        self.assertTrue(outside_file.exists())
        sym.unlink(missing_ok=True)

    def test_recovery_hold_blocks_transfer_resume_and_commit_in_restored_profile(self) -> None:
        src_dir = self.tmp / "h_src"
        dst_dir = self.tmp / "h_dst"
        src_dir.mkdir()
        dst_dir.mkdir()
        f1 = src_dir / "held.bin"
        d1 = dst_dir / "held.bin"
        f1.write_bytes(b"H" * 2048)

        bkp_key = "synthetic-recovery-hold-key"
        ctrl_key = "synthetic-recovery-ctrl-key"
        ctrl_log = self.tmp / "hold_ctrl.jsonl"

        with closing(Store(self.tmp / "hold_origin")) as origin:
            inventory.handle(
                origin,
                "inventory.asset.upsert",
                {"project_id": "proj-hold", "asset_id": "ast-hold", "name": "held.bin", "locations": [{"location_id": "la", "machine_id": origin.device_id, "path": str(f1)}]},
            )
            c1 = recovery.handle(
                origin,
                "recovery.control.record",
                {"control_type": "device_revocation", "target": {"revoked_device_id": "lost-old-dev"}, "control_log_path": str(ctrl_log), "control_key": ctrl_key},
            )
            bkp = recovery.handle(origin, "recovery.backup.create", {"destination": str(self.tmp / "hold_bkp"), "key": bkp_key})
            cov = {"min_seq": 1, "tip_hash": c1["entry_hash"], "origins": {origin.device_id: 1}}

        with closing(Store(self.tmp / "hold_restored")) as restored:
            res = recovery.handle(
                restored,
                "recovery.restore",
                {
                    "backup_dir": bkp["backup_dir"],
                    "key": bkp_key,
                    "control_log_path": str(ctrl_log),
                    "control_key": ctrl_key,
                    "expected_control_coverage": cov,
                },
            )
            self.assertTrue(recovery.held(restored))

            # Starting or running a transfer under recovery hold MUST be blocked!
            with self.assertRaises(ValueError):
                inventory.handle(
                    restored,
                    "inventory.transfer.start",
                    {"project_id": "proj-hold", "asset_id": "ast-hold", "source_location_id": "la", "dest_location_id": "lb", "source_path": str(f1), "dest_path": str(d1)},
                )

            # Even if staged bytes + an in_progress row exist locally, resuming/chunking/committing MUST be blocked while held!
            inventory._ensure_schema(restored)
            staging_dir = restored.root / "inventory_staging"
            staging_dir.mkdir(parents=True, exist_ok=True)
            part = staging_dir / "xfer-prehold.part"
            part.write_bytes(b"H" * 2048)
            sha = hashlib.sha256(b"H" * 2048).hexdigest()
            ast_rev = restored.get("proj-hold", "inventory.asset", "ast-hold")["revision"]
            with restored.transaction():
                restored.db.execute(
                    """
                    INSERT INTO inventory_transfers (
                        transfer_id, rule_id, project_id, asset_id, source_location_id, dest_location_id,
                        source_path, dest_path, staging_path, expected_sha256, expected_size,
                        base_digest, dest_initial_digest, origin_chain_json, target_device_id,
                        source_device_id, destination_scope, start_projection_epoch,
                        source_asset_revision, source_location_revision, dest_location_revision, rule_revision,
                        bytes_received, next_offset, chunk_size, state, created_at, updated_at
                    ) VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, NULL, 0, ?, NULL, NULL, NULL, 2048, 2048, 1024, 'in_progress', '2026-12-22T00:00:00+00:00', '2026-12-22T00:00:00+00:00')
                    """,
                    ("xfer-prehold", "proj-hold", "ast-hold", "la", "lb", str(f1), str(d1), str(part), sha, 2048, '["la"]', restored.device_id, restored.device_id, ast_rev),
                )

            with self.assertRaises(ValueError):
                inventory.handle(
                    restored,
                    "inventory.transfer.start",
                    {"transfer_id": "xfer-prehold", "project_id": "proj-hold", "asset_id": "ast-hold", "source_location_id": "la", "dest_location_id": "lb", "source_path": str(f1), "dest_path": str(d1)},
                )
            with self.assertRaises(ValueError):
                inventory.handle(restored, "inventory.transfer.commit", {"transfer_id": "xfer-prehold"})
            self.assertFalse(d1.exists())

            # After approved recovery.authority.release, recovery.held(restored) is False and transfer succeeds!
            recovery.handle(
                restored,
                "recovery.authority.release",
                {"owner_confirmed": True, "fenced_external_providers": True, "release_preview_digest": res["release_preview_digest"]},
            )
            self.assertFalse(recovery.held(restored))
            committed = inventory.handle(restored, "inventory.transfer.commit", {"transfer_id": "xfer-prehold"})
            self.assertEqual(committed["status"], "committed")
            self.assertTrue(d1.exists())


if __name__ == "__main__":
    unittest.main()

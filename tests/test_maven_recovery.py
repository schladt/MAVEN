"""Focused unit tests for tools.maven.recovery (Format v3, scrypt KDF, managed hm_copies, real Store & relay)."""
from __future__ import annotations

from contextlib import closing
import gc
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import tracemalloc
import unittest
from unittest import mock

from tests.maven_keys import MemoryKeys
from tools.maven import effects, peer_identity, peer_pickup, recovery
from tools.maven.store import Store


def _pin_profile_object(store: Store, project_id: str, kind: str, record_id: str, raw: bytes) -> tuple[str, int]:
    """Install a private profile-managed object into store.root/objects/<digest> and bind via Store.track_object."""
    digest = hashlib.sha256(raw).hexdigest()
    obj_dir = store.root / "objects"
    obj_dir.mkdir(mode=0o700, exist_ok=True)
    dest = obj_dir / digest
    if not dest.exists():
        tmp = obj_dir / f".stage-{digest[:12]}.tmp"
        tmp.write_bytes(raw)
        os.chmod(tmp, 0o400)
        os.link(tmp, dest, follow_symlinks=False)
        tmp.unlink()
    with store.transaction():
        store.track_object(project_id, kind, record_id, digest)
    return digest, len(raw)


class RecoveryRealStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hm_recovery_v3_")
        self.tmp = Path(self._tmp.name)
        self.backup_key = "correct horse battery staple backup"
        self.control_key = "correct horse battery staple controls"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _pair_stores(self, a: Store, b: Store) -> None:
        for local, remote in ((a, b), (b, a)):
            ident = peer_identity.identity(remote)
            peer_identity.admit(local, ident, ident["fingerprint"])

    def test_exact_revision_preservation_conflicts_erasures_managed_objects_and_held_capabilities(self) -> None:
        relay_dir = self.tmp / "relay"
        relay_dir.mkdir()

        with (
            closing(Store(self.tmp / "node_a", key_store=MemoryKeys())) as node_a,
            closing(Store(self.tmp / "node_b", key_store=MemoryKeys())) as node_b,
        ):
            self._pair_stores(node_a, node_b)

            # Reject arbitrary object_paths and destination_name overrides at recovery boundary.
            with self.assertRaises(ValueError):
                recovery.handle(
                    node_a,
                    "recovery.backup.create",
                    {"destination": str(self.tmp / "bad_bkp"), "key": self.backup_key, "object_paths": {"x": "/etc/hosts"}},
                )
            with self.assertRaises(ValueError):
                recovery.handle(
                    node_a,
                    "recovery.backup.create",
                    {"destination": str(self.tmp / "bad_bkp"), "key": self.backup_key, "destination_name": "other"},
                )

            # 1) Create multi-revision task, conflict base, erasable records, backup-excluded project,
            #    plus pinned inventory.asset and vault_message objects!
            r1 = node_a.put("proj-alpha", "task", "t-normal", {"title": "Spec", "state": "open"}, expected=None, request_id="n-1")
            r2 = node_a.put("proj-alpha", "task", "t-normal", {"title": "Spec v2", "state": "in_progress"}, expected=r1["revision"], request_id="n-2")
            base_c = node_a.put("proj-alpha", "task", "t-conflict", {"title": "Deadline", "due": "2026-12-25"}, expected=None, request_id="c-base")
            node_a.put("proj-alpha", "task", "t-erased-before", {"title": "Before backup"}, expected=None, request_id="eb-1")
            node_a.put("proj-alpha", "task", "t-erased-after", {"title": "After backup"}, expected=None, request_id="ea-1")

            asset_bytes = b"pinned inventory asset payload v3"
            asset_dig = hashlib.sha256(asset_bytes).hexdigest()
            node_a.put(
                "proj-alpha",
                "inventory.asset",
                "ast-pinned",
                {
                    "asset_id": "ast-pinned",
                    "project_id": "proj-alpha",
                    "name": "plan.pdf",
                    "status": "active",
                    "locations": [{"location_id": "loc-a", "digest": asset_dig, "size": len(asset_bytes)}],
                },
                expected=None,
                request_id="ast-1",
            )
            _pin_profile_object(node_a, "proj-alpha", "inventory.asset", "ast-pinned", asset_bytes)

            vault_bytes = b"From: alice@example.com\r\nSubject: Synthetic\r\n\r\nBody"
            vault_dig = hashlib.sha256(vault_bytes).hexdigest()
            node_a.put(
                "vault",
                "vault_message",
                "gmail:msg-1",
                {
                    "source": "gmail",
                    "id": "msg-1",
                    "subject": "Synthetic",
                    "raw": {"sha256": vault_dig, "size": len(vault_bytes)},
                },
                expected=None,
                request_id="vm-1",
            )
            _pin_profile_object(node_a, "vault", "vault_message", "gmail:msg-1", vault_bytes)

            secret_bytes = b"excluded backup project pinned bytes"
            secret_dig = hashlib.sha256(secret_bytes).hexdigest()
            node_a.put(
                "proj-secret",
                "inventory.asset",
                "ast-secret",
                {
                    "asset_id": "ast-secret",
                    "project_id": "proj-secret",
                    "name": "secret.pdf",
                    "status": "active",
                    "locations": [{"location_id": "loc-s", "digest": secret_dig, "size": len(secret_bytes)}],
                },
                expected=None,
                request_id="sec-1",
            )
            _pin_profile_object(node_a, "proj-secret", "inventory.asset", "ast-secret", secret_bytes)

            # Relay conflict across real peer_pickup.
            peer_pickup.publish(node_a, node_b.device_id, relay_dir)
            peer_pickup.pickup(node_b, node_a.device_id, relay_dir)
            head_a = node_a.put("proj-alpha", "task", "t-conflict", {"title": "Deadline", "due": "2026-12-28"}, expected=base_c["revision"], request_id="c-a")
            head_b = node_b.put("proj-alpha", "task", "t-conflict", {"title": "Deadline", "due": "2026-12-30"}, expected=base_c["revision"], request_id="c-b")
            peer_pickup.publish(node_b, node_a.device_id, relay_dir)
            peer_pickup.pickup(node_a, node_b.device_id, relay_dir)

            src_conflict_revs = sorted([head_a["revision"], head_b["revision"]])
            src_history_revs = [r1["revision"], r2["revision"]]

            # 2) Apply real Store.erase & Store.restrict (backup exclusion) BEFORE backup.
            ctrl_log = self.tmp / "independent_controls.jsonl"
            recovery.handle(
                node_a,
                "recovery.control.record",
                {
                    "control_type": "erasure",
                    "target": {"project_id": "proj-alpha", "kind": "task", "record_id": "t-erased-before"},
                    "control_log_path": str(ctrl_log),
                    "control_key": self.control_key,
                },
            )
            recovery.handle(
                node_a,
                "recovery.control.record",
                {
                    "control_type": "scope_restriction",
                    "target": {"scope": "project", "value": "proj-secret", "destinations": ["backup"]},
                    "control_log_path": str(ctrl_log),
                    "control_key": self.control_key,
                },
            )

            # 3) Create v3 encrypted backup (auto-includes pinned inventory.asset + vault_message, excludes proj-secret!).
            bkp = recovery.handle(
                node_a,
                "recovery.backup.create",
                {
                    "destination": str(self.tmp / "backups"),
                    "second_destination": str(self.tmp / "backups_copy2"),
                    "key": self.backup_key,
                    "destination_account": "acct-same",
                    "exchange_account": "acct-same",
                    "retention_days": 30,
                },
            )
            json.dumps(bkp)
            self.assertEqual(bkp["format_version"], 3)
            self.assertEqual(bkp["objects_verified"], 2)  # ast-pinned + gmail:msg-1 ONLY (proj-secret excluded!)
            self.assertEqual(bkp["object_bindings_count"], 2)
            self.assertTrue(bkp["shared_account_warning"])
            self.assertTrue(bkp["independent_copy"])
            self.assertFalse(bkp["key_embedded"])

            backup_dir = Path(bkp["backup_dir"])
            man_text = (backup_dir / "manifest.json").read_text(encoding="utf-8")
            self.assertNotIn(self.backup_key, man_text)
            self.assertNotIn("proj-secret", man_text)
            self.assertNotIn(secret_dig, man_text)
            self.assertFalse((backup_dir / "objects" / f"{secret_dig}.enc").exists())

            # 4) Post-backup independent controls.
            recovery.handle(
                node_a,
                "recovery.control.record",
                {
                    "control_type": "erasure",
                    "target": {"project_id": "proj-alpha", "kind": "task", "record_id": "t-erased-after"},
                    "control_log_path": str(ctrl_log),
                    "control_key": self.control_key,
                },
            )
            c_last = recovery.handle(
                node_a,
                "recovery.control.record",
                {
                    "control_type": "device_revocation",
                    "target": {"revoked_device_id": node_b.device_id, "reason": "lost_hardware"},
                    "control_log_path": str(ctrl_log),
                    "control_key": self.control_key,
                },
            )
            full_cov = {"min_seq": 4, "tip_hash": c_last["entry_hash"], "origins": {node_a.device_id: 4}}

        # 5) Restore onto fresh real Store -> verifies exact revisions, conflicts, pinned objects in root/objects/<digest>, track_object, and held(capability=...).
        clean_root = self.tmp / "clean_profile"
        with closing(Store(clean_root)) as clean:
            self.assertFalse(recovery.held(clean))
            self.assertFalse(recovery.held(clean, capability="jobs"))
            self.assertFalse(recovery.held(clean, capability="network"))
            with self.assertRaises(ValueError):
                recovery.handle(clean, "recovery.restore", {"backup_dir": str(backup_dir), "key": self.backup_key, "restore_objects_dir": "/tmp/elsewhere"})

            res = recovery.handle(
                clean,
                "recovery.restore",
                {
                    "backup_dir": str(backup_dir),
                    "key": self.backup_key,
                    "mode": "total_loss",
                    "control_log_path": str(ctrl_log),
                    "control_key": self.control_key,
                    "expected_control_coverage": full_cov,
                },
            )
            self.assertTrue(recovery.held(clean))
            self.assertTrue(recovery.held(clean, capability="jobs"))
            self.assertTrue(recovery.held(clean, capability="network"))
            with self.assertRaises(ValueError):
                recovery.held(clean, capability="bogus")

            # Exact revision IDs & 2-head conflict preserved!
            self.assertEqual(clean.get("proj-alpha", "task", "t-normal")["revision"], r2["revision"])
            self.assertEqual([item["revision"] for item in clean.history("proj-alpha", "task", "t-normal")], src_history_revs)
            self.assertEqual(sorted(h["revision"] for h in clean.conflicts("proj-alpha")[0]["heads"]), src_conflict_revs)

            # Erased & excluded records/objects absent!
            self.assertIsNone(clean.get("proj-alpha", "task", "t-erased-before"))
            self.assertIsNone(clean.get("proj-alpha", "task", "t-erased-after"))
            self.assertIsNone(clean.get("proj-secret", "inventory.asset", "ast-secret"))
            self.assertFalse((clean.root / "objects" / secret_dig).exists())

            # Verified pinned objects installed to root/objects/<digest> AND bound via Store.track_object!
            self.assertEqual(len(res["restored_objects"]), 2)
            asset_out = clean.root / "objects" / asset_dig
            vault_out = clean.root / "objects" / vault_dig
            self.assertEqual(asset_out.read_bytes(), asset_bytes)
            self.assertEqual(vault_out.read_bytes(), vault_bytes)
            self.assertTrue(clean.bound_object("proj-alpha", "inventory.asset", "ast-pinned", asset_dig, asset_out.lstat()))
            self.assertTrue(clean.bound_object("vault", "vault_message", "gmail:msg-1", vault_dig, vault_out.lstat()))

            # Release with jobs enabled, network still disabled -> verify held(capability=...) independently!
            recovery.handle(
                clean,
                "recovery.authority.release",
                {
                    "owner_confirmed": True,
                    "fenced_external_providers": True,
                    "release_preview_digest": res["release_preview_digest"],
                    "enable_jobs": True,
                    "enable_network_effects": False,
                },
            )
            self.assertFalse(recovery.held(clean))
            self.assertFalse(recovery.held(clean, capability="jobs"))
            self.assertTrue(recovery.held(clean, capability="network"))

    def test_managed_object_dedup_post_backup_erasure_and_quarantine_isolation(self) -> None:
        shared_bytes = b"identical deduplicated payload across inventory and vault"
        shared_dig = hashlib.sha256(shared_bytes).hexdigest()
        sole_erased_bytes = b"bytes belonging solely to a post-backup erased asset"
        sole_erased_dig = hashlib.sha256(sole_erased_bytes).hexdigest()
        ctrl_log = self.tmp / "dedup_ctrl.jsonl"

        with closing(Store(self.tmp / "dedup_origin")) as origin:
            # Both inventory.asset and vault_message pin the EXACT same bytes!
            origin.put(
                "proj-d",
                "inventory.asset",
                "ast-shared",
                {
                    "asset_id": "ast-shared",
                    "project_id": "proj-d",
                    "name": "copy.eml",
                    "status": "active",
                    "locations": [{"location_id": "loc-1", "digest": shared_dig, "size": len(shared_bytes)}],
                },
                expected=None,
                request_id="d-1",
            )
            _pin_profile_object(origin, "proj-d", "inventory.asset", "ast-shared", shared_bytes)

            origin.put(
                "vault",
                "vault_message",
                "gmail:shared-1",
                {
                    "source": "gmail",
                    "id": "shared-1",
                    "raw": {"sha256": shared_dig, "size": len(shared_bytes)},
                },
                expected=None,
                request_id="d-2",
            )
            _pin_profile_object(origin, "vault", "vault_message", "gmail:shared-1", shared_bytes)

            origin.put(
                "proj-d",
                "inventory.asset",
                "ast-erase-post",
                {
                    "asset_id": "ast-erase-post",
                    "project_id": "proj-d",
                    "name": "doomed.bin",
                    "status": "active",
                    "locations": [{"location_id": "loc-1", "digest": sole_erased_dig, "size": len(sole_erased_bytes)}],
                },
                expected=None,
                request_id="d-3",
            )
            _pin_profile_object(origin, "proj-d", "inventory.asset", "ast-erase-post", sole_erased_bytes)

            c1 = recovery.handle(
                origin,
                "recovery.control.record",
                {"control_type": "device_revocation", "target": {"revoked_device_id": "old-dev"}, "control_log_path": str(ctrl_log), "control_key": self.control_key},
            )
            prefix_log = self.tmp / "dedup_prefix.jsonl"
            prefix_log.write_text(ctrl_log.read_text(encoding="utf-8"), encoding="utf-8")

            bkp = recovery.handle(origin, "recovery.backup.create", {"destination": str(self.tmp / "dedup_bkp"), "key": self.backup_key})
            # 3 bindings across 2 unique digests -> deduplicated to 2 encrypted object files!
            self.assertEqual(bkp["objects_verified"], 2)
            self.assertEqual(bkp["object_bindings_count"], 3)
            self.assertEqual(len(list((Path(bkp["backup_dir"]) / "objects").glob("*.enc"))), 2)

            # Post-backup erasure of ast-erase-post AND gmail:shared-1 (ast-shared still survives!).
            recovery.handle(
                origin,
                "recovery.control.record",
                {"control_type": "erasure", "target": {"project_id": "proj-d", "kind": "inventory.asset", "record_id": "ast-erase-post"}, "control_log_path": str(ctrl_log), "control_key": self.control_key},
            )
            c3 = recovery.handle(
                origin,
                "recovery.control.record",
                {"control_type": "erasure", "target": {"project_id": "vault", "kind": "vault_message", "record_id": "gmail:shared-1"}, "control_log_path": str(ctrl_log), "control_key": self.control_key},
            )
            full_cov = {"min_seq": 3, "tip_hash": c3["entry_hash"], "origins": {origin.device_id: 3}}

        # 1) Restore with full controls: shared_dig installed & bound ONLY to ast-shared; sole_erased_dig NEVER written!
        with closing(Store(self.tmp / "dedup_full")) as clean:
            res = recovery.handle(
                clean,
                "recovery.restore",
                {
                    "backup_dir": bkp["backup_dir"],
                    "key": self.backup_key,
                    "control_log_path": str(ctrl_log),
                    "control_key": self.control_key,
                    "expected_control_coverage": full_cov,
                },
            )
            self.assertEqual(len(res["restored_objects"]), 1)
            self.assertEqual(len(res["excluded_objects"]), 2)
            shared_out = clean.root / "objects" / shared_dig
            self.assertTrue(shared_out.exists())
            self.assertTrue(clean.bound_object("proj-d", "inventory.asset", "ast-shared", shared_dig, shared_out.lstat()))
            self.assertFalse(clean.bound_object("vault", "vault_message", "gmail:shared-1", shared_dig, shared_out.lstat()))
            self.assertFalse((clean.root / "objects" / sole_erased_dig).exists())

        # A valid log cannot certify its own freshness, even with the right
        # length for the supplied prefix. Neither restore nor release may guess.
        with closing(Store(self.tmp / "unwitnessed")) as missing:
            args = dict(backup_dir=bkp["backup_dir"], key=self.backup_key,
                        control_log_path=str(prefix_log), control_key=self.control_key)
            check = recovery.handle(missing, "recovery.control.verify", args)
            self.assertTrue(check["valid"])
            self.assertFalse(check["coverage_complete"])
            self.assertTrue(check["prefix_only"])
            result = recovery.handle(missing, "recovery.restore", args)
            self.assertTrue(result["prefix_only"])
            self.assertEqual(result["quarantined_count"], 3)
            self.assertIsNone(missing.get("proj-d", "inventory.asset", "ast-erase-post"))
            self.assertFalse((missing.root / "objects" / sole_erased_dig).exists())
            with self.assertRaisesRegex(ValueError, "independent control coverage"):
                recovery.handle(missing, "recovery.quarantine.release", {
                    **args, "expected_control_coverage": {"min_seq": 1},
                })
            drill = recovery.handle(missing, "recovery.drill.run", args)
            self.assertFalse(drill["certified_all_devices"])
            self.assertEqual(drill["status"], "partial")

        # 2) Restore with prefix-only controls: quarantine MUST NOT expose ANY bytes to root/objects!
        with closing(Store(self.tmp / "dedup_quarantine")) as qstore:
            res_q = recovery.handle(
                qstore,
                "recovery.restore",
                {
                    "backup_dir": bkp["backup_dir"],
                    "key": self.backup_key,
                    "control_log_path": str(prefix_log),
                    "control_key": self.control_key,
                    "expected_control_coverage": full_cov,
                },
            )
            self.assertEqual(res_q["quarantined_count"], 3)
            self.assertEqual(len(res_q["restored_objects"]), 0)
            self.assertFalse((qstore.root / "objects" / shared_dig).exists())
            self.assertFalse((qstore.root / "objects" / sole_erased_dig).exists())

            # Release quarantine with full log + backup key -> installs ONLY surviving ast-shared, purges erased objects!
            qrel = recovery.handle(
                qstore,
                "recovery.quarantine.release",
                {
                    "control_log_path": str(ctrl_log),
                    "control_key": self.control_key,
                    "expected_control_coverage": full_cov,
                    "key": self.backup_key,
                },
            )
            self.assertEqual(len(qrel["released_objects"]), 1)
            self.assertEqual(len(qrel["purged_objects"]), 2)
            shared_q_out = qstore.root / "objects" / shared_dig
            self.assertTrue(shared_q_out.exists())
            self.assertTrue(qstore.bound_object("proj-d", "inventory.asset", "ast-shared", shared_dig, shared_q_out.lstat()))
            self.assertFalse((qstore.root / "objects" / sole_erased_dig).exists())

    def test_incomplete_originals_cannot_certify_all_devices(self) -> None:
        with closing(Store(self.tmp / "incomplete")) as src:
            raw = b"unavailable original"
            digest = hashlib.sha256(raw).hexdigest()
            src.put("vault", "vault_message", "mail", {"raw": {"sha256": digest, "size": len(raw)}},
                    expected=None, request_id="missing")
            log = dict(control_key=self.control_key, control_log_path=str(self.tmp / "controls"))
            tip = recovery.handle(src, "recovery.control.record", {
                **log, "control_type": "device_revocation", "target": {"device_id": "retired"},
            })
            for pinned in (False, True):
                if pinned:
                    _pin_profile_object(src, "vault", "vault_message", "mail", raw)
                    (src.root / "objects" / digest).unlink()
                backup = recovery.handle(src, "recovery.backup.create", {
                    "destination": str(self.tmp / "copies"), "key": self.backup_key,
                })
                args = dict(backup_dir=backup["backup_dir"], key=self.backup_key)
                verified = recovery.handle(src, "recovery.backup.verify", args)
                self.assertEqual(verified["missing_originals_count"], int(pinned))
                drill = recovery.handle(src, "recovery.drill.run", {
                    **args, **log, "expected_control_coverage": {"tip_hash": tip["entry_hash"]},
                })
                self.assertEqual(drill["status"], "partial")
                self.assertFalse(drill["certified_all_devices"])
            self.assertFalse(recovery.handle(src, "recovery.protection.check", {"enforce": False})["protected"])

    def test_scrypt_kdf_wrong_keys_tampered_profile_and_backup_bytes_and_no_legacy_format(self) -> None:
        with closing(Store(self.tmp / "crypto_origin")) as origin:
            raw = b"tamper-sensitive pinned bytes"
            dig = hashlib.sha256(raw).hexdigest()
            origin.put(
                "p1",
                "inventory.asset",
                "ast-1",
                {"asset_id": "ast-1", "project_id": "p1", "name": "a.bin", "status": "active", "locations": [{"location_id": "l1", "digest": dig, "size": len(raw)}]},
                expected=None,
                request_id="c-1",
            )
            _pin_profile_object(origin, "p1", "inventory.asset", "ast-1", raw)

            ctrl_log = self.tmp / "scrypt_ctrl.jsonl"
            recovery.handle(
                origin,
                "recovery.control.record",
                {"control_type": "device_revocation", "target": {"revoked_device_id": "dev-old"}, "control_log_path": str(ctrl_log), "control_key": self.control_key},
            )
            bkp = recovery.handle(origin, "recovery.backup.create", {"destination": str(self.tmp / "scrypt_bkp"), "key": self.backup_key})
            backup_dir = Path(bkp["backup_dir"])

            # Verify scrypt KDF headers with distinct salts/domains on BOTH backup manifest and control log.
            man = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(man["format_version"], 3)
            self.assertEqual(man["kdf"]["alg"], "scrypt")
            self.assertGreaterEqual(man["kdf"]["n"], 16384)
            ctrl_entry = json.loads(ctrl_log.read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual(ctrl_entry["format_version"], 3)
            self.assertEqual(ctrl_entry["kdf"]["alg"], "scrypt")
            self.assertNotEqual(man["kdf"]["salt_b64"], ctrl_entry["kdf"]["salt_b64"])

            # Wrong recovery key & wrong control key rejected!
            with self.assertRaises(ValueError):
                recovery.handle(origin, "recovery.backup.verify", {"backup_dir": str(backup_dir), "key": "wrong passphrase"})
            with self.assertRaises(ValueError):
                recovery.handle(origin, "recovery.control.verify", {"control_log_path": str(ctrl_log), "control_key": "wrong control key"})

            # Tampered encrypted object blob rejected!
            obj_enc_path = backup_dir / "objects" / f"{dig}.enc"
            orig_enc = obj_enc_path.read_text(encoding="utf-8")
            bad_enc = json.loads(orig_enc)
            bad_enc["ciphertext_b64"] = ("A" if bad_enc["ciphertext_b64"][0] != "A" else "B") + bad_enc["ciphertext_b64"][1:]
            obj_enc_path.write_text(json.dumps(bad_enc), encoding="utf-8")
            with self.assertRaises(ValueError):
                recovery.handle(origin, "recovery.backup.verify", {"backup_dir": str(backup_dir), "key": self.backup_key})
            obj_enc_path.write_text(orig_enc, encoding="utf-8")

            # Legacy format_version=2 rejected (no legacy live format compatibility)!
            man_path = backup_dir / "manifest.json"
            orig_man = man_path.read_text(encoding="utf-8")
            legacy_man = json.loads(orig_man)
            legacy_man["format_version"] = 2
            man_path.write_text(json.dumps(legacy_man), encoding="utf-8")
            with self.assertRaises(ValueError):
                recovery.handle(origin, "recovery.backup.verify", {"backup_dir": str(backup_dir), "key": self.backup_key})
            man_path.write_text(orig_man, encoding="utf-8")

            # Tampered pinned bytes on disk in profile -> backup.create MUST reject!
            pinned_file = origin.root / "objects" / dig
            os.chmod(pinned_file, 0o600)
            pinned_file.write_bytes(b"TAMPERED" + raw[8:])
            os.chmod(pinned_file, 0o400)
            with self.assertRaises(ValueError):
                recovery.handle(origin, "recovery.backup.create", {"destination": str(self.tmp / "scrypt_bkp_tampered"), "key": self.backup_key})

    def test_fresh_authority_neutralizes_real_effects_grants_queued_work_and_no_inherited_approvals(self) -> None:
        with closing(Store(self.tmp / "eff_origin")) as origin:
            grant = effects.handle(
                origin,
                "effect.grant.create",
                {
                    "project_id": "proj-ops",
                    "grant_id": "grant-live-1",
                    "action_types": ["mail.send"],
                    "targets": ["mailbox:demo"],
                    "max_uses": 5,
                    "actor_channel": "owner_direct",
                },
            )
            self.assertEqual(grant["recovery_generation"], 1)
            effects.handle(
                origin,
                "effect.propose",
                {
                    "project_id": "proj-ops",
                    "operation_id": "op-queued-1",
                    "action_type": "mail.send",
                    "target": "mailbox:demo",
                    "payload": {"subject": "Synthetic"},
                    "grant_id": "grant-live-1",
                    "assigned_peer": origin.device_id,
                    "recovery_generation": 1,
                },
            )
            wf = effects.handle(
                origin,
                "job.define",
                {
                    "project_id": "proj-ops",
                    "workflow_id": "wf-daily",
                    "name": "Daily Check",
                    "trigger": {"kind": "manual"},
                    "steps": [{"step_id": "s1", "action_type": "task.read", "target": "proj-ops"}],
                },
            )
            effects.handle(
                origin,
                "job.activate",
                {"project_id": "proj-ops", "workflow_id": "wf-daily", "definition_digest": wf["definition_digest"], "actor_channel": "owner_direct", "approval_id": "appr-wf-1"},
            )
            ctrl_log = self.tmp / "eff_controls.jsonl"
            c1 = recovery.handle(
                origin,
                "recovery.control.record",
                {"control_type": "grant_invalidation", "target": {"project_id": "proj-ops", "grant_id": "grant-spent-0"}, "control_log_path": str(ctrl_log), "control_key": self.control_key},
            )
            bkp = recovery.handle(origin, "recovery.backup.create", {"destination": str(self.tmp / "eff_backups"), "key": self.backup_key})
            cov = {"min_seq": 1, "tip_hash": c1["entry_hash"], "origins": {origin.device_id: 1}}

        with closing(Store(self.tmp / "eff_restored")) as restored:
            res = recovery.handle(
                restored,
                "recovery.restore",
                {"backup_dir": bkp["backup_dir"], "key": self.backup_key, "control_log_path": str(ctrl_log), "control_key": self.control_key, "expected_control_coverage": cov},
            )
            self.assertTrue(recovery.held(restored))
            self.assertTrue(recovery.held(restored, capability="jobs"))
            self.assertTrue(recovery.held(restored, capability="network"))
            with self.assertRaises(ValueError):
                effects.handle(restored, "effect.submit", {"project_id": "proj-ops", "operation_id": "op-queued-1"})
            with self.assertRaises(ValueError):
                effects.handle(
                    restored,
                    "effect.propose",
                    {"project_id": "proj-ops", "operation_id": "op-new-2", "action_type": "mail.send", "target": "mailbox:demo", "payload": {"subject": "Try reuse"}, "grant_id": "grant-live-1", "recovery_generation": res["effect_generation"]},
                )

            rel = recovery.handle(
                restored,
                "recovery.authority.release",
                {
                    "owner_confirmed": True,
                    "fenced_external_providers": True,
                    "release_preview_digest": res["release_preview_digest"],
                    "enable_jobs": True,
                    "enable_network_effects": True,
                },
            )
            self.assertFalse(recovery.held(restored))
            self.assertFalse(recovery.held(restored, capability="jobs"))
            self.assertFalse(recovery.held(restored, capability="network"))
            self.assertFalse(rel["pre_loss_grants_revived"])

            # Backup from released store must NOT inherit recovery approval on a third restore!
            bkp2 = recovery.handle(restored, "recovery.backup.create", {"destination": str(self.tmp / "eff_backups_2"), "key": self.backup_key})

        with closing(Store(self.tmp / "eff_third")) as third:
            res3 = recovery.handle(
                third,
                "recovery.restore",
                {"backup_dir": bkp2["backup_dir"], "key": self.backup_key, "control_log_path": str(ctrl_log), "control_key": self.control_key, "expected_control_coverage": cov},
            )
            self.assertTrue(recovery.held(third))
            self.assertTrue(recovery.held(third, capability="jobs"))
            self.assertTrue(recovery.held(third, capability="network"))
            self.assertGreater(res3["effect_generation"], res["effect_generation"])

    def test_real_store_drills_protection_check_retention_and_no_duplicate_undo(self) -> None:
        with closing(Store(self.tmp / "src_node")) as src:
            with self.assertRaises(ValueError):
                recovery.handle(src, "recovery.protection.check", {"require_verified_backup": True})

            raw = b"drill pinned vault raw bytes"
            dig = hashlib.sha256(raw).hexdigest()
            src.put("vault", "vault_message", "gmail:drill-1", {"source": "gmail", "id": "drill-1", "raw": {"sha256": dig, "size": len(raw)}}, expected=None, request_id="dr-1")
            _pin_profile_object(src, "vault", "vault_message", "gmail:drill-1", raw)

            bkp = recovery.handle(src, "recovery.backup.create", {"destination": str(self.tmp / "bkp"), "key": self.backup_key})
            ctrl_log = self.tmp / "ctrl.jsonl"
            c1 = recovery.handle(
                src,
                "recovery.control.record",
                {"control_type": "device_revocation", "target": {"revoked_device_id": "lost-1"}, "control_log_path": str(ctrl_log), "control_key": self.control_key},
            )
            cov = {"min_seq": 1, "tip_hash": c1["entry_hash"], "origins": {src.device_id: 1}}

            drill_ok = recovery.handle(
                src,
                "recovery.drill.run",
                {
                    "backup_dir": bkp["backup_dir"],
                    "key": self.backup_key,
                    "control_log_path": str(ctrl_log),
                    "control_key": self.control_key,
                    "expected_control_coverage": cov,
                    "expected_object_digests": [dig],
                },
            )
            self.assertEqual(drill_ok["status"], "passed")
            self.assertTrue(drill_ok["certified_all_devices"])
            self.assertEqual(drill_ok["objects_verified"], 1)

            drill_partial = recovery.handle(
                src,
                "recovery.drill.run",
                {
                    "backup_dir": bkp["backup_dir"],
                    "key": self.backup_key,
                    "control_log_path": str(ctrl_log),
                    "control_key": self.control_key,
                    "expected_control_coverage": cov,
                    "expected_object_digests": [dig, "0" * 64],
                },
            )
            self.assertEqual(drill_partial["status"], "partial")
            self.assertFalse(drill_partial["certified_all_devices"])

            drill_tail = recovery.handle(
                src,
                "recovery.drill.run",
                {
                    "backup_dir": bkp["backup_dir"],
                    "key": self.backup_key,
                    "control_log_path": str(ctrl_log),
                    "control_key": self.control_key,
                    "expected_control_coverage": cov,
                    "simulate_missing_control_tail": True,
                },
            )
            self.assertEqual(drill_tail["status"], "partial")
            self.assertGreater(drill_tail["quarantined_count"], 0)
            self.assertFalse(drill_tail["certified_all_devices"])

            self.assertTrue(recovery.handle(src, "recovery.protection.check", {"required_free_bytes": 1024})["protected"])
            with self.assertRaises(ValueError):
                recovery.handle(src, "recovery.protection.check", {"required_free_bytes": 10**18})

            recovery.handle(src, "recovery.drill.schedule", {"cadence_hours": 24, "enabled": True})
            self.assertEqual(recovery.handle(src, "recovery.drill.list", {})["count"], 3)
            recovery.handle(src, "recovery.retention.policy", {"backups_days": 14})
            self.assertIn(bkp["backup_id"], recovery.handle(src, "recovery.retention.preview", {"as_of": "2027-06-01T00:00:00+00:00"})["expiring_backups"])

            with self.assertRaises(ValueError):
                recovery.handle(src, "recovery.undo.preview", {})
            with self.assertRaises(ValueError):
                recovery.handle(src, "recovery.activity.record", {})

    def test_genesis_hash_mismatch_same_account_second_copy_and_symlink_rejection(self) -> None:
        with closing(Store(self.tmp / "hardening_origin")) as origin:
            origin.put("proj-h", "task", "t1", {"title": "Hardening"}, expected=None, request_id="h-1")
            ctrl_a = self.tmp / "ctrl_a.jsonl"
            ctrl_b = self.tmp / "ctrl_b.jsonl"
            ca = recovery.handle(
                origin,
                "recovery.control.record",
                {"control_type": "device_revocation", "target": {"revoked_device_id": "d1"}, "control_log_path": str(ctrl_a), "control_key": self.control_key},
            )
            cb = recovery.handle(
                origin,
                "recovery.control.record",
                {"control_type": "device_revocation", "target": {"revoked_device_id": "d2"}, "control_log_path": str(ctrl_b), "control_key": self.control_key},
            )
            ver = recovery.handle(
                origin,
                "recovery.control.verify",
                {"control_log_path": str(ctrl_a), "control_key": self.control_key, "expected_tip_hash": ca["entry_hash"], "expected_genesis_hash": ca["entry_hash"]},
            )
            self.assertEqual(ver["genesis_hash"], ca["entry_hash"])
            self.assertTrue(ver["coverage_complete"])

            # Different genesis hash must raise (log replacement/fork).
            with self.assertRaisesRegex(ValueError, "genesis_hash"):
                recovery.handle(
                    origin,
                    "recovery.control.verify",
                    {"control_log_path": str(ctrl_b), "control_key": self.control_key, "expected_tip_hash": cb["entry_hash"], "expected_genesis_hash": ca["entry_hash"]},
                )

            # Same account on second copy -> shared_account_warning=True and independent_copy=False!
            bkp = recovery.handle(
                origin,
                "recovery.backup.create",
                {
                    "destination": str(self.tmp / "same_acct_1"),
                    "second_destination": str(self.tmp / "same_acct_2"),
                    "key": self.backup_key,
                    "destination_account": "drive-acct-1",
                    "second_destination_account": "drive-acct-1",
                },
            )
            self.assertTrue(bkp["shared_account_warning"])
            self.assertFalse(bkp["independent_copy"])

            # Symlinked control log rejected.
            sym_log = self.tmp / "sym_ctrl.jsonl"
            sym_log.symlink_to(ctrl_a)
            with self.assertRaisesRegex(ValueError, "symlink"):
                recovery._read_and_verify_control_log(sym_log, self.control_key)

            # Symlinked manifest inside backup package rejected.
            bkp_dir = Path(bkp["backup_dir"])
            real_man = bkp_dir / "manifest.real.json"
            (bkp_dir / "manifest.json").rename(real_man)
            (bkp_dir / "manifest.json").symlink_to(real_man)
            with self.assertRaisesRegex(ValueError, "symlink"):
                recovery.handle(origin, "recovery.backup.verify", {"backup_dir": str(bkp_dir), "key": self.backup_key})

    def test_vault_message_version_history_only_raw_eml_preserved_and_erasure_cascaded(self) -> None:
        source = "gmail:ops@example.test"
        hist_eml = b"From: alice@example.test\r\nSubject: History Only v1\r\n\r\nOriginal raw eml bytes\r\n"
        hist_dig = hashlib.sha256(hist_eml).hexdigest()
        post_eml = b"From: bob@example.test\r\nSubject: Post Backup Erased v1\r\n\r\nMust not restore\r\n"
        post_dig = hashlib.sha256(post_eml).hexdigest()
        pre_eml = b"From: carol@example.test\r\nSubject: Pre Backup Erased v1\r\n\r\nMust not backup\r\n"
        pre_dig = hashlib.sha256(pre_eml).hexdigest()
        flagged_eml = b"From: dave@example.test\r\nSubject: Erased Flag v1\r\n\r\nFlagged erased\r\n"
        flagged_dig = hashlib.sha256(flagged_eml).hexdigest()

        def _ver_payload(mid: str, dig: str, size: int, *, erased: bool = False) -> dict:
            msg_rec_id = f"{source}|{mid}"
            return {
                "source": source,
                "source_id": source,
                "id": mid,
                "provider": "gmail",
                "account": "ops@example.test",
                "deleted": False,
                "unavailable": False,
                "erased": erased,
                "historical": True,
                "version": 1,
                "history_count": 1,
                "vault_revision": 1,
                "subject": f"Version 1 of {mid}",
                "body": "historical text",
                "raw": {"sha256": dig, "size": size, "mime_type": "message/rfc822"},
                "_scope": {
                    "sources": [source],
                    "records": [{"project_id": "vault", "kind": "vault_message", "id": msg_rec_id}],
                },
                "archived_at": "2026-12-22T00:00:00Z",
            }

        def _current_without_raw(mid: str) -> dict:
            return {
                "source": source,
                "source_id": source,
                "id": mid,
                "provider": "gmail",
                "account": "ops@example.test",
                "deleted": True,
                "unavailable": False,
                "erased": False,
                "historical": False,
                "version": 2,
                "history_count": 1,
                "vault_revision": 2,
                "subject": f"Deleted current {mid}",
                "body": "",
            }

        ctrl_log = self.tmp / "vault_ver_controls.jsonl"
        with closing(Store(self.tmp / "vault_ver_origin")) as origin:
            # 1) Non-erased history-only raw .eml referenced ONLY by vault_message_version (current has no raw).
            origin.put("vault", "vault_message_version", f"{source}|m-hist|v1", _ver_payload("m-hist", hist_dig, len(hist_eml)), expected=None, request_id="vv-1")
            _pin_profile_object(origin, "vault", "vault_message_version", f"{source}|m-hist|v1", hist_eml)
            origin.put("vault", "vault_message", f"{source}|m-hist", _current_without_raw("m-hist"), expected=None, request_id="vm-1")

            # 2) History-only raw .eml whose parent vault_message is erased AFTER backup.
            origin.put("vault", "vault_message_version", f"{source}|m-post|v1", _ver_payload("m-post", post_dig, len(post_eml)), expected=None, request_id="vv-2")
            _pin_profile_object(origin, "vault", "vault_message_version", f"{source}|m-post|v1", post_eml)
            origin.put("vault", "vault_message", f"{source}|m-post", _current_without_raw("m-post"), expected=None, request_id="vm-2")

            # 3) History-only raw .eml whose parent vault_message is erased BEFORE backup.
            origin.put("vault", "vault_message_version", f"{source}|m-pre|v1", _ver_payload("m-pre", pre_dig, len(pre_eml)), expected=None, request_id="vv-3")
            _pin_profile_object(origin, "vault", "vault_message_version", f"{source}|m-pre|v1", pre_eml)
            origin.put("vault", "vault_message", f"{source}|m-pre", _current_without_raw("m-pre"), expected=None, request_id="vm-3")

            # 4) vault_message_version marked erased=True in data (must NOT be extracted or backed up).
            origin.put("vault", "vault_message_version", f"{source}|m-flag|v1", _ver_payload("m-flag", flagged_dig, len(flagged_eml), erased=True), expected=None, request_id="vv-4")
            _pin_profile_object(origin, "vault", "vault_message_version", f"{source}|m-flag|v1", flagged_eml)

            # Pre-backup erasure of parent vault_message cascades to m-pre|v1 via _scope!
            recovery.handle(
                origin,
                "recovery.control.record",
                {
                    "control_type": "erasure",
                    "target": {"project_id": "vault", "kind": "vault_message", "record_id": f"{source}|m-pre"},
                    "control_log_path": str(ctrl_log),
                    "control_key": self.control_key,
                },
            )
            self.assertIsNone(origin.get("vault", "vault_message_version", f"{source}|m-pre|v1"))

            bkp = recovery.handle(
                origin,
                "recovery.backup.create",
                {"destination": str(self.tmp / "vault_ver_backups"), "key": self.backup_key},
            )
            bkp_dir = Path(bkp["backup_dir"])
            # Exactly hist_eml + post_eml backed up; pre_eml & flagged_eml excluded!
            self.assertEqual(bkp["objects_verified"], 2)
            self.assertEqual(bkp["object_bindings_count"], 2)
            self.assertTrue((bkp_dir / "objects" / f"{hist_dig}.enc").exists())
            self.assertTrue((bkp_dir / "objects" / f"{post_dig}.enc").exists())
            self.assertFalse((bkp_dir / "objects" / f"{pre_dig}.enc").exists())
            self.assertFalse((bkp_dir / "objects" / f"{flagged_dig}.enc").exists())

            # Post-backup erasure of parent vault_message for m-post!
            c_post = recovery.handle(
                origin,
                "recovery.control.record",
                {
                    "control_type": "erasure",
                    "target": {"project_id": "vault", "kind": "vault_message", "record_id": f"{source}|m-post"},
                    "control_log_path": str(ctrl_log),
                    "control_key": self.control_key,
                },
            )
            full_cov = {"min_seq": 2, "tip_hash": c_post["entry_hash"], "origins": {origin.device_id: 2}}

        # Restore onto fresh clean profile: ONLY non-erased history-only .eml restored & bound!
        with closing(Store(self.tmp / "vault_ver_restored")) as clean:
            res = recovery.handle(
                clean,
                "recovery.restore",
                {
                    "backup_dir": str(bkp_dir),
                    "key": self.backup_key,
                    "control_log_path": str(ctrl_log),
                    "control_key": self.control_key,
                    "expected_control_coverage": full_cov,
                },
            )
            self.assertEqual(len(res["restored_objects"]), 1)
            self.assertEqual(res["restored_objects"][0]["kind"], "vault_message_version")
            self.assertEqual(res["restored_objects"][0]["sha256"], hist_dig)
            self.assertEqual([e["sha256"] for e in res["excluded_objects"]], [post_dig])

            hist_out = clean.root / "objects" / hist_dig
            self.assertTrue(hist_out.exists())
            self.assertEqual(hist_out.read_bytes(), hist_eml)
            self.assertTrue(clean.bound_object("vault", "vault_message_version", f"{source}|m-hist|v1", hist_dig, hist_out.lstat()))
            self.assertIsNotNone(clean.get("vault", "vault_message_version", f"{source}|m-hist|v1"))

            # Post-backup and pre-backup erased versions and their history-only raw .eml bytes are absent!
            self.assertIsNone(clean.get("vault", "vault_message", f"{source}|m-post"))
            self.assertIsNone(clean.get("vault", "vault_message_version", f"{source}|m-post|v1"))
            self.assertIsNone(clean.get("vault", "vault_message_version", f"{source}|m-pre|v1"))
            self.assertFalse((clean.root / "objects" / post_dig).exists())
            self.assertFalse((clean.root / "objects" / pre_dig).exists())
            self.assertFalse((clean.root / "objects" / flagged_dig).exists())

    def test_bounded_single_object_memory_across_mixed_vault_backup_verify_restore_and_quarantine(self) -> None:
        num_objects = 20
        obj_size = 512 * 1024  # 512 KiB each -> 10 MiB total raw pinned payload
        total_raw_bytes = num_objects * obj_size
        # Peak Python heap must stay well below total raw payload (bounded to 1 object at a time).
        max_peak_bytes = 5 * 1024 * 1024

        ctrl_log = self.tmp / "mem_controls.jsonl"
        expected_digests: list[tuple[str, str, str, str]] = []  # (pid, kind, rid, digest)

        def _measure(fn):
            gc.collect()
            tracemalloc.reset_peak()
            result = fn()
            _, peak = tracemalloc.get_traced_memory()
            return result, peak

        with closing(Store(self.tmp / "mem_origin")) as origin:
            first_raw_dig = ""
            for i in range(num_objects):
                raw = bytes([(i * 37 + j) % 251 for j in range(1024)]) * (obj_size // 1024)
                dig = hashlib.sha256(raw).hexdigest()
                if i == 0:
                    first_raw_dig = dig
                kind = ("inventory.asset", "vault_message", "vault_message_version")[i % 3]
                if kind == "inventory.asset":
                    rid = f"ast-{i}"
                    origin.put(
                        "proj-mem",
                        kind,
                        rid,
                        {
                            "asset_id": rid,
                            "project_id": "proj-mem",
                            "name": f"blob-{i}.bin",
                            "status": "active",
                            "locations": [{"location_id": "loc-1", "digest": dig, "size": obj_size}],
                        },
                        expected=None,
                        request_id=f"mem-{i}",
                    )
                    _pin_profile_object(origin, "proj-mem", kind, rid, raw)
                    expected_digests.append(("proj-mem", kind, rid, dig))
                else:
                    rid = f"gmail:m-{i}"
                    origin.put(
                        "vault",
                        kind,
                        rid,
                        {"source": "gmail", "id": f"m-{i}", "raw": {"sha256": dig, "size": obj_size}},
                        expected=None,
                        request_id=f"mem-{i}",
                    )
                    _pin_profile_object(origin, "vault", kind, rid, raw)
                    expected_digests.append(("vault", kind, rid, dig))
                del raw

            # Deduplicated second binding pointing to the first object digest.
            origin.put(
                "vault",
                "vault_message",
                "gmail:dup-0",
                {"source": "gmail", "id": "dup-0", "raw": {"sha256": first_raw_dig, "size": obj_size}},
                expected=None,
                request_id="mem-dup-0",
            )
            with origin.transaction():
                origin.track_object("vault", "vault_message", "gmail:dup-0", first_raw_dig)
            expected_digests.append(("vault", "vault_message", "gmail:dup-0", first_raw_dig))

            # Excluded backup project object must NOT be backed up.
            excl_raw = b"excluded" * (obj_size // 8)
            excl_dig = hashlib.sha256(excl_raw).hexdigest()
            origin.put(
                "proj-excl",
                "inventory.asset",
                "ast-excl",
                {
                    "asset_id": "ast-excl",
                    "project_id": "proj-excl",
                    "name": "excl.bin",
                    "status": "active",
                    "locations": [{"location_id": "loc-e", "digest": excl_dig, "size": len(excl_raw)}],
                },
                expected=None,
                request_id="mem-excl",
            )
            _pin_profile_object(origin, "proj-excl", "inventory.asset", "ast-excl", excl_raw)
            del excl_raw

            c1 = recovery.handle(
                origin,
                "recovery.control.record",
                {
                    "control_type": "scope_restriction",
                    "target": {"scope": "project", "value": "proj-excl", "destinations": ["backup"]},
                    "control_log_path": str(ctrl_log),
                    "control_key": self.control_key,
                },
            )
            prefix_log = self.tmp / "mem_controls_prefix.jsonl"
            prefix_log.write_text(ctrl_log.read_text(encoding="utf-8"), encoding="utf-8")

            was_tracing = tracemalloc.is_tracing()
            if not was_tracing:
                tracemalloc.start()
            try:
                bkp, create_peak = _measure(
                    lambda: recovery.handle(
                        origin,
                        "recovery.backup.create",
                        {
                            "destination": str(self.tmp / "mem_bkp_1"),
                            "second_destination": str(self.tmp / "mem_bkp_2"),
                            "key": self.backup_key,
                        },
                    )
                )
                self.assertEqual(bkp["objects_verified"], num_objects)
                self.assertEqual(bkp["object_bindings_count"], num_objects + 1)
                self.assertLess(create_peak, max_peak_bytes, f"backup.create peak {create_peak} >= {max_peak_bytes} (raw={total_raw_bytes})")
                self.assertFalse((Path(bkp["backup_dir"]) / "objects" / f"{excl_dig}.enc").exists())
                self.assertTrue((Path(bkp["second_destination"]) / "manifest.json").exists())

                ver1, verify_peak = _measure(
                    lambda: recovery.handle(origin, "recovery.backup.verify", {"backup_dir": bkp["backup_dir"], "key": self.backup_key})
                )
                self.assertTrue(ver1["verified"])
                self.assertEqual(ver1["objects_verified"], num_objects)
                self.assertLess(verify_peak, max_peak_bytes, f"backup.verify peak {verify_peak} >= {max_peak_bytes}")

                ver2 = recovery.handle(origin, "recovery.backup.verify", {"backup_dir": bkp["second_destination"], "key": self.backup_key})
                self.assertTrue(ver2["verified"])

                loaded, load_peak = _measure(
                    lambda: recovery._load_and_verify_backup(Path(bkp["backup_dir"]), self.backup_key)
                )
                _, _, lazy_objs, _ = loaded
                self.assertEqual(len(lazy_objs), num_objects)
                self.assertIn(first_raw_dig, lazy_objs)
                self.assertEqual(len(lazy_objs[first_raw_dig]), obj_size)
                self.assertLess(load_peak, max_peak_bytes, f"_load_and_verify_backup peak {load_peak} >= {max_peak_bytes}")
                del loaded, lazy_objs

                # Post-backup erasure of one record for quarantine-release purge verification.
                erased_pid, erased_kind, erased_rid, erased_dig = expected_digests[1]
                c2 = recovery.handle(
                    origin,
                    "recovery.control.record",
                    {
                        "control_type": "erasure",
                        "target": {"project_id": erased_pid, "kind": erased_kind, "record_id": erased_rid},
                        "control_log_path": str(ctrl_log),
                        "control_key": self.control_key,
                    },
                )
                full_cov = {"min_seq": 2, "tip_hash": c2["entry_hash"], "origins": {origin.device_id: 2}}

                # Full-coverage restore (bounded memory, deduplicated digest restored once & bound twice, erased absent).
                with closing(Store(self.tmp / "mem_restored_full")) as clean:
                    res, restore_peak = _measure(
                        lambda: recovery.handle(
                            clean,
                            "recovery.restore",
                            {
                                "backup_dir": bkp["backup_dir"],
                                "key": self.backup_key,
                                "control_log_path": str(ctrl_log),
                                "control_key": self.control_key,
                                "expected_control_coverage": full_cov,
                            },
                        )
                    )
                    self.assertLess(restore_peak, max_peak_bytes, f"restore(full) peak {restore_peak} >= {max_peak_bytes}")
                    self.assertEqual(len(res["restored_objects"]), num_objects)
                    self.assertEqual(len(res["excluded_objects"]), 1)
                    self.assertFalse((clean.root / "objects" / erased_dig).exists())
                    for pid, kind, rid, dig in expected_digests:
                        if (pid, kind, rid) == (erased_pid, erased_kind, erased_rid):
                            continue
                        obj_out = clean.root / "objects" / dig
                        self.assertTrue(obj_out.exists())
                        self.assertEqual(obj_out.lstat().st_size, obj_size)
                        self.assertTrue(clean.bound_object(pid, kind, rid, dig, obj_out.lstat()))

                # Quarantined restore + quarantine release (bounded memory for BOTH phases).
                with closing(Store(self.tmp / "mem_restored_quarantine")) as qstore:
                    res_q, q_restore_peak = _measure(
                        lambda: recovery.handle(
                            qstore,
                            "recovery.restore",
                            {
                                "backup_dir": bkp["backup_dir"],
                                "key": self.backup_key,
                                "control_log_path": str(prefix_log),
                                "control_key": self.control_key,
                                "expected_control_coverage": full_cov,
                            },
                        )
                    )
                    self.assertLess(q_restore_peak, max_peak_bytes, f"restore(quarantine) peak {q_restore_peak} >= {max_peak_bytes}")
                    self.assertEqual(len(res_q["restored_objects"]), 0)
                    self.assertEqual(len(res_q["quarantined_objects"]), num_objects + 1)
                    self.assertFalse((qstore.root / "objects").exists())

                    qrel, q_release_peak = _measure(
                        lambda: recovery.handle(
                            qstore,
                            "recovery.quarantine.release",
                            {
                                "control_log_path": str(ctrl_log),
                                "control_key": self.control_key,
                                "expected_control_coverage": full_cov,
                                "key": self.backup_key,
                            },
                        )
                    )
                    self.assertLess(q_release_peak, max_peak_bytes, f"quarantine.release peak {q_release_peak} >= {max_peak_bytes}")
                    self.assertEqual(len(qrel["released_objects"]), num_objects)
                    self.assertEqual(len(qrel["purged_objects"]), 1)
                    self.assertFalse((qstore.root / "objects" / erased_dig).exists())
                    self.assertTrue((qstore.root / "objects" / first_raw_dig).exists())
            finally:
                if not was_tracing:
                    tracemalloc.stop()

    def test_partial_packages_and_mid_backup_mutation_rejected_without_leaving_partial_output(self) -> None:
        raw_a = b"pinned object alpha for partial package testing"
        dig_a = hashlib.sha256(raw_a).hexdigest()
        raw_b = b"pinned object beta for partial package testing"
        dig_b = hashlib.sha256(raw_b).hexdigest()

        # 1) Mid-backup Pass 3 failures MUST NOT publish a partial package or leave staging dirs or DB rows.
        for scenario in ("revision_changed", "scope_restricted", "binding_changed", "second_copy_failed"):
            with closing(Store(self.tmp / f"mid_{scenario}")) as src:
                rec_a = src.put(
                    "proj-m",
                    "inventory.asset",
                    "ast-a",
                    {
                        "asset_id": "ast-a",
                        "project_id": "proj-m",
                        "name": "a.bin",
                        "status": "active",
                        "locations": [{"location_id": "l1", "digest": dig_a, "size": len(raw_a)}],
                    },
                    expected=None,
                    request_id="m-a",
                )
                _pin_profile_object(src, "proj-m", "inventory.asset", "ast-a", raw_a)
                src.put(
                    "vault",
                    "vault_message",
                    "gmail:b",
                    {"source": "gmail", "id": "b", "raw": {"sha256": dig_b, "size": len(raw_b)}},
                    expected=None,
                    request_id="m-b",
                )
                _pin_profile_object(src, "vault", "vault_message", "gmail:b", raw_b)

                dest1 = self.tmp / f"dest1_{scenario}"
                dest2 = self.tmp / f"dest2_{scenario}"
                bkp_id = f"bkp-{scenario}"

                if scenario == "second_copy_failed":
                    with mock.patch.object(recovery, "_copy_staged_backup_tree", side_effect=OSError("simulated disk full")):
                        with self.assertRaises(OSError):
                            recovery.handle(
                                src,
                                "recovery.backup.create",
                                {
                                    "destination": str(dest1),
                                    "second_destination": str(dest2),
                                    "backup_id": bkp_id,
                                    "key": self.backup_key,
                                },
                            )
                else:
                    real_stage = recovery._encrypt_and_stage_profile_object
                    mutated = {"done": False}

                    def _stage_and_mutate(*args, **kwargs):
                        st = real_stage(*args, **kwargs)
                        if not mutated["done"] and kwargs.get("digest") == dig_a:
                            mutated["done"] = True
                            if scenario == "revision_changed":
                                src.put(
                                    "proj-m",
                                    "inventory.asset",
                                    "ast-a",
                                    {
                                        "asset_id": "ast-a",
                                        "project_id": "proj-m",
                                        "name": "a-v2.bin",
                                        "status": "active",
                                        "locations": [{"location_id": "l1", "digest": dig_a, "size": len(raw_a)}],
                                    },
                                    expected=rec_a["revision"],
                                    request_id="m-a-v2",
                                )
                            elif scenario == "scope_restricted":
                                src.restrict("project", "proj-m", destinations=("backup",))
                            elif scenario == "binding_changed":
                                obj_p = src.root / "objects" / dig_a
                                tmp_rep = src.root / "objects" / ".replace.tmp"
                                tmp_rep.write_bytes(raw_a)
                                os.chmod(tmp_rep, 0o400)
                                os.replace(tmp_rep, obj_p)
                                with src.transaction():
                                    src.track_object("proj-m", "inventory.asset", "ast-a", dig_a)
                        return st

                    with mock.patch.object(recovery, "_encrypt_and_stage_profile_object", side_effect=_stage_and_mutate):
                        with self.assertRaises(ValueError):
                            recovery.handle(
                                src,
                                "recovery.backup.create",
                                {
                                    "destination": str(dest1),
                                    "second_destination": str(dest2),
                                    "backup_id": bkp_id,
                                    "key": self.backup_key,
                                },
                            )

                self.assertFalse((dest1 / bkp_id).exists(), f"{scenario} published partial backup_dir")
                self.assertFalse((dest2 / bkp_id).exists(), f"{scenario} published partial second_dir")
                if dest1.exists():
                    self.assertEqual(list(dest1.iterdir()), [], f"{scenario} left staging artifacts in dest1")
                if dest2.exists():
                    self.assertEqual(list(dest2.iterdir()), [], f"{scenario} left staging artifacts in dest2")
                self.assertEqual(recovery.handle(src, "recovery.backup.list", {})["count"], 0)

        # 2) Partial/corrupt packages on disk MUST NEVER verify, MUST NOT partially restore, and MUST fail drills.
        ctrl_log = self.tmp / "partial_ctrl.jsonl"
        with closing(Store(self.tmp / "partial_src")) as src:
            src.put(
                "proj-p",
                "inventory.asset",
                "ast-a",
                {
                    "asset_id": "ast-a",
                    "project_id": "proj-p",
                    "name": "a.bin",
                    "status": "active",
                    "locations": [{"location_id": "l1", "digest": dig_a, "size": len(raw_a)}],
                },
                expected=None,
                request_id="p-a",
            )
            _pin_profile_object(src, "proj-p", "inventory.asset", "ast-a", raw_a)
            src.put(
                "vault",
                "vault_message",
                "gmail:b",
                {"source": "gmail", "id": "b", "raw": {"sha256": dig_b, "size": len(raw_b)}},
                expected=None,
                request_id="p-b",
            )
            _pin_profile_object(src, "vault", "vault_message", "gmail:b", raw_b)
            c1 = recovery.handle(
                src,
                "recovery.control.record",
                {
                    "control_type": "device_revocation",
                    "target": {"revoked_device_id": "old-dev"},
                    "control_log_path": str(ctrl_log),
                    "control_key": self.control_key,
                },
            )
            full_cov = {"min_seq": 1, "tip_hash": c1["entry_hash"], "origins": {src.device_id: 1}}

            bkp = recovery.handle(
                src,
                "recovery.backup.create",
                {"destination": str(self.tmp / "partial_bkp_root"), "key": self.backup_key},
            )
            good_dir = Path(bkp["backup_dir"])

            def _make_partial_copy(name: str, corrupt_fn) -> Path:
                dst = self.tmp / f"pkg_{name}"
                shutil.copytree(good_dir, dst)
                corrupt_fn(dst)
                return dst

            def _corrupt_unreferenced_manifest_obj(d: Path) -> None:
                # Re-sign a backup where snapshot has fewer bindings than manifest objects.
                man = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
                man_core = {k: v for k, v in man.items() if k != "manifest_sha256"}
                mk = recovery._derive_scrypt_key(self.backup_key, man_core["kdf"], domain=recovery._BACKUP_KDF_DOMAIN)
                snap_bytes = recovery._decrypt_blob_with_master(
                    json.loads((d / "snapshot.enc").read_text(encoding="utf-8")),
                    mk,
                    recovery._manifest_aad(man_core),
                    purpose=b"snapshot",
                )
                snap = json.loads(snap_bytes.decode("utf-8"))
                snap["object_bindings"] = [b for b in snap["object_bindings"] if b["sha256"] != dig_b]
                new_snap_bytes = recovery._canonical_bytes(snap)
                man_core["snapshot_sha256"] = recovery._sha256_bytes(new_snap_bytes)
                man_core["object_bindings_count"] = len(snap["object_bindings"])
                new_enc = recovery._encrypt_blob_with_master(
                    new_snap_bytes, mk, recovery._manifest_aad(man_core), purpose=b"snapshot"
                )
                (d / "snapshot.enc").write_text(json.dumps(new_enc), encoding="utf-8")
                man_core["manifest_sha256"] = recovery._sha256_bytes(recovery._canonical_bytes(man_core))
                (d / "manifest.json").write_text(json.dumps(man_core), encoding="utf-8")

            cases = [
                ("missing_manifest", lambda d: (d / "manifest.json").unlink()),
                ("missing_snapshot", lambda d: (d / "snapshot.enc").unlink()),
                ("missing_objects_dir", lambda d: shutil.rmtree(d / "objects")),
                ("missing_one_object", lambda d: (d / "objects" / f"{dig_b}.enc").unlink()),
                ("truncated_object", lambda d: (d / "objects" / f"{dig_b}.enc").write_text('{"alg":', encoding="utf-8")),
                ("extra_object_file", lambda d: (d / "objects" / f"{'f' * 64}.enc").write_text("{}", encoding="utf-8")),
                ("leftover_obj_tmp", lambda d: (d / "objects" / ".partial.tmp").write_text("{}", encoding="utf-8")),
                ("leftover_top_tmp", lambda d: (d / ".manifest.json.abc.tmp").write_text("{}", encoding="utf-8")),
                ("unreferenced_manifest_obj", _corrupt_unreferenced_manifest_obj),
            ]

            for case_name, corrupt_fn in cases:
                bad_dir = _make_partial_copy(case_name, corrupt_fn)
                with self.assertRaises(ValueError, msg=f"verify should reject {case_name}"):
                    recovery.handle(src, "recovery.backup.verify", {"backup_dir": str(bad_dir), "key": self.backup_key})

                # Clean profile restore must reject in pre-flight BEFORE mutating Store or writing any objects!
                with closing(Store(self.tmp / f"clean_{case_name}")) as clean:
                    with self.assertRaises(ValueError, msg=f"restore should reject {case_name}"):
                        recovery.handle(
                            clean,
                            "recovery.restore",
                            {
                                "backup_dir": str(bad_dir),
                                "key": self.backup_key,
                                "control_log_path": str(ctrl_log),
                                "control_key": self.control_key,
                                "expected_control_coverage": full_cov,
                            },
                        )
                    self.assertEqual(clean.db.execute("SELECT COUNT(*) FROM hm_revisions").fetchone()[0], 0)
                    self.assertFalse((clean.root / "objects").exists())
                    self.assertFalse(recovery.held(clean))

                drill = recovery.handle(
                    src,
                    "recovery.drill.run",
                    {
                        "backup_dir": str(bad_dir),
                        "key": self.backup_key,
                        "control_log_path": str(ctrl_log),
                        "control_key": self.control_key,
                        "expected_control_coverage": full_cov,
                    },
                )
                self.assertEqual(drill["status"], "failed", f"drill should fail for {case_name}: {drill}")
                self.assertFalse(drill["certified_all_devices"])

            # Verify that failing verification on the tracked backup itself never marks it verified or protected.
            (good_dir / "objects" / f"{dig_b}.enc").unlink()
            with self.assertRaises(ValueError):
                recovery.handle(src, "recovery.backup.verify", {"backup_dir": str(good_dir), "key": self.backup_key})
            bkp_entry = recovery.handle(src, "recovery.backup.list", {})["backups"][0]
            self.assertEqual(bkp_entry["status"], "written")
            self.assertFalse(bkp_entry["integrity_verified"])
            self.assertFalse(recovery.handle(src, "recovery.protection.check", {"enforce": False})["protected"])


if __name__ == "__main__":
    unittest.main()

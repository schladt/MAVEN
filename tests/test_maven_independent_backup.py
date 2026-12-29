"""Isolated tests for tools.maven.independent_backup (production independent backup,
1Password CLI ref resolution, external control witness pin, rollback protection,
clean-machine restore, and operator module CLI).
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests.maven_keys import MemoryKeys
from tools.maven import effects, independent_backup as ib, peer_identity, peer_pickup, recovery
from tools.maven.store import Store


def _pin_profile_object(store: Store, project_id: str, kind: str, record_id: str, raw: bytes) -> tuple[str, int]:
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


def _write_fake_op_cli(directory: Path, secrets_file: Path, log_file: Path, lock_flag: Path) -> Path:
    """Create a self-contained isolated fake `op` CLI executable for subprocess tests."""
    script = directory / "fake_op"
    script.write_text(
        f"""#!{sys.executable}
import json, os, sys
from pathlib import Path

argv = sys.argv[1:]
log_path = Path({str(log_file)!r})
with log_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{
        "argv": argv,
        "has_sa_token": "OP_SERVICE_ACCOUNT_TOKEN" in os.environ,
        "biometric": os.environ.get("OP_BIOMETRIC_UNLOCK_ENABLED"),
        "has_selector": any(k in os.environ for k in ("OP_ACCOUNT", "OP_SESSION", "OP_CONFIG_DIR", "OP_CONNECT_TOKEN", "OP_CONNECT_HOST")),
        "inherited_path": os.environ.get("PATH") == str(log_path.parent),
        "has_unrelated_env": "UNRELATED_PARENT_SECRET" in os.environ,
    }}) + "\\n")

if Path({str(lock_flag)!r}).exists():
    sys.stderr.write("error: account is locked; biometric unlock required\\n")
    sys.exit(1)

if len(argv) < 3 or argv[0] != "read" or argv[1] != "--no-newline":
    sys.stderr.write("error: unexpected op args\\n")
    sys.exit(2)

ref = argv[2]
mapping = json.loads(Path({str(secrets_file)!r}).read_text(encoding="utf-8"))
if ref not in mapping:
    sys.stderr.write("error: item not found\\n")
    sys.exit(1)
sys.stdout.write(mapping[ref])
""",
        encoding="utf-8",
    )
    os.chmod(script, stat.S_IRWXU)
    return script


class IndependentBackupTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hm_indep_bkp_")
        self.tmp = Path(self._tmp.name).resolve()
        self.backup_ref = f"op://{'a'*26}/{'b'*26}/passphrase"
        self.control_ref = f"op://{'c'*26}/{'d'*26}/passphrase"
        self.witness_ref = f"op://{'a'*26}/{'e'*26}/pin_json"
        self.backup_secret = "distinct-backup-passphrase-94821"
        self.control_secret = "distinct-control-passphrase-73619"
        self.secret_map: dict[str, str] = {
            self.backup_ref: self.backup_secret,
            self.control_ref: self.control_secret,
        }
        self.secrets_file = self.tmp / "fake_op_secrets.json"
        self.op_log_file = self.tmp / "fake_op_invocations.jsonl"
        self.op_lock_flag = self.tmp / "fake_op.locked"
        self._sync_fake_op_secrets()
        self.fake_op = _write_fake_op_cli(self.tmp, self.secrets_file, self.op_log_file, self.op_lock_flag)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _sync_fake_op_secrets(self) -> None:
        self.secrets_file.write_text(json.dumps(self.secret_map), encoding="utf-8")

    def _resolver(self, ref: str) -> str:
        if ref not in self.secret_map:
            raise ValueError(f"1password_ref_not_found: {ref}")
        return self.secret_map[ref]

    def _make_populated_profile(self, name: str = "prod_profile") -> tuple[Path, dict[str, str]]:
        prof_a = self.tmp / name
        prof_b = self.tmp / f"{name}_peer"
        relay = self.tmp / f"{name}_relay"
        relay.mkdir()
        asset_bytes = b"production pinned inventory plan bytes"
        asset_dig = hashlib.sha256(asset_bytes).hexdigest()
        vault_bytes = b"From: ops@example.test\r\nSubject: Synthetic Prod\r\n\r\nPayload"
        vault_dig = hashlib.sha256(vault_bytes).hexdigest()
        doomed_bytes = b"post-backup erased pinned bytes must never resurface"
        doomed_dig = hashlib.sha256(doomed_bytes).hexdigest()

        with (
            closing(Store(prof_a, key_store=MemoryKeys())) as a,
            closing(Store(prof_b, key_store=MemoryKeys())) as b,
        ):
            for local, remote in ((a, b), (b, a)):
                ident = peer_identity.identity(remote)
                peer_identity.admit(local, ident, ident["fingerprint"])

            r1 = a.put("proj-prod", "task", "t-keep", {"title": "Cutover checklist", "state": "open"}, expected=None, request_id="p-1")
            r2 = a.put("proj-prod", "task", "t-keep", {"title": "Cutover checklist v2", "state": "in_progress"}, expected=r1["revision"], request_id="p-2")
            c_base = a.put("proj-prod", "task", "t-conflict", {"title": "Window", "slot": "am"}, expected=None, request_id="c-0")
            a.put("proj-prod", "task", "t-erase-pre", {"title": "Erase before backup"}, expected=None, request_id="e-pre")
            a.put("proj-prod", "task", "t-erase-post", {"title": "Erase after backup"}, expected=None, request_id="e-post")

            a.put(
                "proj-prod",
                "inventory.asset",
                "ast-keep",
                {
                    "asset_id": "ast-keep",
                    "project_id": "proj-prod",
                    "name": "runbook.pdf",
                    "status": "active",
                    "locations": [{"location_id": "loc-1", "digest": asset_dig, "size": len(asset_bytes)}],
                },
                expected=None,
                request_id="ast-k",
            )
            _pin_profile_object(a, "proj-prod", "inventory.asset", "ast-keep", asset_bytes)

            a.put(
                "proj-prod",
                "inventory.asset",
                "ast-doomed",
                {
                    "asset_id": "ast-doomed",
                    "project_id": "proj-prod",
                    "name": "doomed.pdf",
                    "status": "active",
                    "locations": [{"location_id": "loc-d", "digest": doomed_dig, "size": len(doomed_bytes)}],
                },
                expected=None,
                request_id="ast-d",
            )
            _pin_profile_object(a, "proj-prod", "inventory.asset", "ast-doomed", doomed_bytes)

            a.put(
                "vault",
                "vault_message",
                "gmail:msg-keep",
                {"source": "gmail", "id": "msg-keep", "subject": "Synthetic", "raw": {"sha256": vault_dig, "size": len(vault_bytes)}},
                expected=None,
                request_id="vm-k",
            )
            _pin_profile_object(a, "vault", "vault_message", "gmail:msg-keep", vault_bytes)

            # Real 2-head conflict across peer_pickup
            peer_pickup.publish(a, b.device_id, relay)
            peer_pickup.pickup(b, a.device_id, relay)
            ha = a.put("proj-prod", "task", "t-conflict", {"title": "Window", "slot": "pm"}, expected=c_base["revision"], request_id="c-a")
            hb = b.put("proj-prod", "task", "t-conflict", {"title": "Window", "slot": "eve"}, expected=c_base["revision"], request_id="c-b")
            peer_pickup.publish(b, a.device_id, relay)
            peer_pickup.pickup(a, b.device_id, relay)

            # Pre-loss effect grant, queued op, and active workflow (must be neutralized on restore!)
            effects.handle(
                a,
                "effect.grant.create",
                {
                    "project_id": "proj-prod",
                    "grant_id": "grant-pre-loss",
                    "action_types": ["mail.send"],
                    "targets": ["mailbox:ops"],
                    "max_uses": 3,
                    "actor_channel": "owner_direct",
                },
            )
            effects.handle(
                a,
                "effect.propose",
                {
                    "project_id": "proj-prod",
                    "operation_id": "op-pre-loss",
                    "action_type": "mail.send",
                    "target": "mailbox:ops",
                    "payload": {"subject": "Pre-loss queued"},
                    "grant_id": "grant-pre-loss",
                    "assigned_peer": a.device_id,
                    "recovery_generation": 1,
                },
            )
            wf = effects.handle(
                a,
                "job.define",
                {
                    "project_id": "proj-prod",
                    "workflow_id": "wf-pre-loss",
                    "name": "Pre-loss job",
                    "trigger": {"kind": "manual"},
                    "steps": [{"step_id": "s1", "action_type": "task.read", "target": "proj-prod"}],
                },
            )
            effects.handle(
                a,
                "job.activate",
                {
                    "project_id": "proj-prod",
                    "workflow_id": "wf-pre-loss",
                    "definition_digest": wf["definition_digest"],
                    "actor_channel": "owner_direct",
                    "approval_id": "appr-pre-1",
                },
            )
            meta = {
                "device_a": a.device_id,
                "device_b": b.device_id,
                "r1": r1["revision"],
                "r2": r2["revision"],
                "conflict_revs": ",".join(sorted([ha["revision"], hb["revision"]])),
                "asset_dig": asset_dig,
                "vault_dig": vault_dig,
                "doomed_dig": doomed_dig,
            }
        shutil.rmtree(prof_b)
        return prof_a, meta

    def test_1password_ref_validation_and_subprocess_zero_argv_secrets(self) -> None:
        # Reject raw passphrases, shell metacharacters, traversal, and leading dashes.
        for bad in (
            "raw-secret-not-a-ref",
            "op://vault/item",
            "op://vault/item/field;rm -rf /",
            "op://vault/-item/field",
            "op://vault/../item/field",
            "op://vault/item/a/b/c",
            "",
        ):
            with self.assertRaises(ValueError):
                ib.parse_op_ref(bad)

        for bad in (f"op://Vault/{'a'*26}/field", f"op://{'a'*26}/Item/field",
                    f"op://{'a'*26}/{'b'*26}/../field", f"op://{'a'*26}/{'b'*26}/field;cmd"):
            with self.assertRaises(ValueError):
                ib.parse_op_ref(bad)

        service = dict(PATH=str(self.tmp), OP_BIOMETRIC_UNLOCK_ENABLED="true", OP_ACCOUNT="other",
                       OP_SESSION="unrelated", OP_CONFIG_DIR="unrelated", OP_CONNECT_TOKEN="unrelated",
                       OP_CONNECT_HOST="unrelated", UNRELATED_PARENT_SECRET="unrelated")
        with mock.patch.dict(os.environ, service, clear=True), mock.patch("shutil.which", return_value=str(self.fake_op)):
            for invalid in ("", "desktop", "ops_bad value"):
                os.environ["OP_SERVICE_ACCOUNT_TOKEN"] = invalid
                with self.assertRaisesRegex(ValueError, "1password_service_token_missing"):
                    ib._resolve_secret(self.control_ref, label="control")
            self.assertFalse(self.op_log_file.exists())
            os.environ["OP_SERVICE_ACCOUNT_TOKEN"] = "ops_synthetic_test_token_never_on_argv"
            value, _ = ib._resolve_secret(self.control_ref, label="control")
            self.assertEqual(value, self.control_secret)
            call = json.loads(self.op_log_file.read_text())
            self.assertTrue(call["has_sa_token"])
            self.assertEqual(call["biometric"], "false")
            self.assertFalse(call["has_selector"] or call["has_unrelated_env"] or call["inherited_path"])
            self.assertEqual(call["argv"], ["read", "--no-newline", self.control_ref])
            self.op_lock_flag.touch()
            with self.assertRaisesRegex(ValueError, "1password_service_read_failed") as failed:
                ib._resolve_secret(self.control_ref, label="control")
            self.assertNotIn("biometric", str(failed.exception))
            self.assertEqual(len(self.op_log_file.read_text().splitlines()), 2)
            self.op_lock_flag.unlink()
            with self.assertRaisesRegex(ValueError, "1password_service_read_failed"):
                ib._resolve_secret(f"op://{'f'*26}/{'g'*26}/field", label="control")
            self.assertEqual(len(self.op_log_file.read_text().splitlines()), 3)

    def test_misdirected_witness_reference_never_echoes_credential_fields(self) -> None:
        self.secret_map[self.witness_ref] = json.dumps({"format_version": self.backup_secret})
        with self.assertRaisesRegex(ValueError, "Invalid 1Password witness pin") as err:
            ib.load_witness_pin(control_key=self.control_secret, witness_ref=self.witness_ref,
                                key_resolver=self._resolver)
        self.assertNotIn(self.backup_secret, str(err.exception))

    def test_storage_validation_drive_classification_and_same_account_honesty(self) -> None:
        prof, _ = self._make_populated_profile("storage_prof")
        drive_acct = self.tmp / "Library" / "CloudStorage" / "GoogleDrive-owner@example.test" / "My Drive"
        primary_drive = drive_acct / "MAVEN-Backups-Primary"
        same_acct_second = drive_acct / "MAVEN-Backups-SecondFolder"
        separate_external = self.tmp / "Volumes" / "ExternalSSD" / "MAVEN-Backups"
        ctrl_log = drive_acct / "MAVEN-Controls" / "controls.jsonl"
        witness_same_drive = drive_acct / "MAVEN-Witness" / "witness.json"
        witness_separate = self.tmp / "ExternalWitnessMedium" / "witness.json"

        # Reject relative paths, profile nesting, keychain paths, git repo paths, and exchange folders.
        with self.assertRaisesRegex(ValueError, "explicit absolute"):
            ib.validate_independent_storage("relative/backups", profile_root=prof)
        with self.assertRaisesRegex(ValueError, "outside local profile_root"):
            ib.validate_independent_storage(prof / "nested_bkp", profile_root=prof)
        with self.assertRaisesRegex(ValueError, "keychains"):
            ib.validate_independent_storage(self.tmp / "Library" / "Keychains" / "bkp", profile_root=prof)
        with self.assertRaisesRegex(ValueError, "keychains"):
            ib.validate_witness_path(self.tmp / "Library" / "Keychains" / "witness.json", profile_root=prof)
        with self.assertRaisesRegex(ValueError, "keychains"):
            ib.validate_witness_path(self.tmp / ".maven" / "profiles" / "witness.json", profile_root=prof)

        git_dir = self.tmp / "some_repo"
        (git_dir / ".git").mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "Git repository"):
            ib.validate_independent_storage(git_dir / "backups", profile_root=prof)

        exch_dir = self.tmp / "peer_exchange"
        (exch_dir / "hm-abc123").mkdir(parents=True)
        (exch_dir / "hm-abc123" / "batch.hm").write_bytes(b"sealed")
        with self.assertRaisesRegex(ValueError, "exchange"):
            ib.validate_independent_storage(exch_dir, profile_root=prof)

        # Witness on same Drive account triggers warning & fails when require_separate_medium=True.
        _, warns, indep = ib.validate_witness_path(
            witness_same_drive,
            profile_root=prof,
            storage_root=primary_drive,
            control_log_path=ctrl_log,
        )
        self.assertFalse(indep)
        self.assertTrue(any("witness_shares_storage_medium" in w for w in warns))
        with self.assertRaisesRegex(ValueError, "separate"):
            ib.validate_witness_path(
                witness_same_drive,
                profile_root=prof,
                storage_root=primary_drive,
                control_log_path=ctrl_log,
                require_separate_medium=True,
            )

        # Record a control on Drive with witness on separate medium.
        ib.record_control(
            profile_root=prof,
            control_type="erasure",
            target={"project_id": "proj-prod", "kind": "task", "record_id": "t-erase-pre"},
            control_log_path=ctrl_log,
            control_key_ref=self.control_ref,
            witness_path=witness_separate,
            require_separate_witness_medium=True,
            key_resolver=self._resolver,
        )

        # Two folders under the SAME Google Drive login MUST report shared_account_warning=True and
        # independently_controlled_second_copy=False!
        res_same = ib.create_independent_backup(
            profile_root=prof,
            storage_root=primary_drive,
            second_storage_root=same_acct_second,
            control_log_path=ctrl_log,
            backup_key_ref=self.backup_ref,
            control_key_ref=self.control_ref,
            witness_path=witness_separate,
            require_separate_witness_medium=True,
            key_resolver=self._resolver,
        )
        self.assertEqual(res_same["storage"]["primary"]["provider"], "google_drive")
        self.assertTrue(res_same["storage"]["primary"]["cloud_synced"])
        self.assertFalse(res_same["uploads_performed"])
        self.assertTrue(res_same["storage"]["shared_account_warning"])
        self.assertFalse(res_same["storage"]["independently_controlled_second_copy"])
        self.assertFalse(res_same["backup"]["independent_copy"])
        self.assertTrue(res_same["verified_primary"]["verified"])
        self.assertTrue(res_same["verified_second"]["verified"])
        self.assertTrue(res_same["drill"]["certified_all_devices"])

        # Separately controlled external volume as second copy -> independently_controlled_second_copy=True!
        res_sep = ib.create_independent_backup(
            profile_root=prof,
            storage_root=primary_drive,
            second_storage_root=separate_external,
            control_log_path=ctrl_log,
            backup_key_ref=self.backup_ref,
            control_key_ref=self.control_ref,
            witness_path=witness_separate,
            require_separate_witness_medium=True,
            verify_restore_drill=False,
            key_resolver=self._resolver,
        )
        self.assertTrue(res_sep["storage"]["independently_controlled_second_copy"])
        self.assertTrue(res_sep["backup"]["independent_copy"])
        self.assertFalse(res_sep["storage"]["shared_account_warning"])

        # Same secret for backup and control key is rejected!
        self.secret_map[self.control_ref] = self.backup_secret
        try:
            with self.assertRaisesRegex(ValueError, "distinct secrets"):
                ib.create_independent_backup(
                    profile_root=prof,
                    storage_root=primary_drive,
                    control_log_path=ctrl_log,
                    backup_key_ref=self.backup_ref,
                    control_key_ref=self.control_ref,
                    witness_path=witness_separate,
                    key_resolver=self._resolver,
                )
        finally:
            self.secret_map[self.control_ref] = self.control_secret

    def test_end_to_end_clean_machine_restore_held_authority_and_dual_witness(self) -> None:
        prof, meta = self._make_populated_profile("e2e_prof")
        drive_root = self.tmp / "Library" / "CloudStorage" / "GoogleDrive-owner@example.test" / "My Drive" / "MAVEN"
        storage_root = drive_root / "Backups"
        ctrl_log = drive_root / "Controls" / "controls.jsonl"
        witness_file = self.tmp / "SeparateMedium" / "witness.json"

        # 1) Pre-backup erasure recorded to independent control log + external witness pin.
        ib.record_control(
            profile_root=prof,
            control_type="erasure",
            target={"project_id": "proj-prod", "kind": "task", "record_id": "t-erase-pre"},
            control_log_path=ctrl_log,
            control_key_ref=self.control_ref,
            witness_path=witness_file,
            require_separate_witness_medium=True,
            key_resolver=self._resolver,
        )

        # 2) Create independent backup (verified read-back + isolated drill).
        bkp = ib.create_independent_backup(
            profile_root=prof,
            storage_root=storage_root,
            control_log_path=ctrl_log,
            backup_key_ref=self.backup_ref,
            control_key_ref=self.control_ref,
            witness_path=witness_file,
            require_separate_witness_medium=True,
            key_resolver=self._resolver,
        )
        backup_dir = Path(bkp["backup"]["backup_dir"])
        self.assertTrue(bkp["drill"]["certified_all_devices"])

        # 3) Post-backup erasures + device revocation AFTER backup was written.
        ib.record_control(
            profile_root=prof,
            control_type="erasure",
            target={"project_id": "proj-prod", "kind": "task", "record_id": "t-erase-post"},
            control_log_path=ctrl_log,
            control_key_ref=self.control_ref,
            witness_path=witness_file,
            key_resolver=self._resolver,
        )
        ib.record_control(
            profile_root=prof,
            control_type="erasure",
            target={"project_id": "proj-prod", "kind": "inventory.asset", "record_id": "ast-doomed"},
            control_log_path=ctrl_log,
            control_key_ref=self.control_ref,
            witness_path=witness_file,
            key_resolver=self._resolver,
        )
        last_ctrl = ib.record_control(
            profile_root=prof,
            control_type="device_revocation",
            target={"revoked_device_id": meta["device_b"], "reason": "laptop_lost"},
            control_log_path=ctrl_log,
            control_key_ref=self.control_ref,
            witness_path=witness_file,
            key_resolver=self._resolver,
        )
        # Also mirror the authenticated witness pin into 1Password ref!
        self.secret_map[self.witness_ref] = json.dumps(last_ctrl["witness"]["pin"])

        # Confirm ZERO secret values appear anywhere in backup manifest or witness file!
        self.assertNotIn(self.backup_secret, (backup_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertNotIn(self.control_secret, witness_file.read_text(encoding="utf-8"))
        self.assertNotIn(self.backup_secret, witness_file.read_text(encoding="utf-8"))

        # 4) TOTAL LOSS: delete the original source profile completely before clean-machine restore!
        shutil.rmtree(prof)
        self.assertFalse(prof.exists())

        # 5) Clean-machine verification & restore using BOTH witness file and 1Password witness ref!
        ver = ib.verify_independent_backup(
            backup_dir=backup_dir,
            backup_key_ref=self.backup_ref,
            control_log_path=ctrl_log,
            control_key_ref=self.control_ref,
            witness_path=witness_file,
            witness_ref=self.witness_ref,
            key_resolver=self._resolver,
        )
        self.assertTrue(ver["verified"])
        self.assertTrue(ver["coverage_complete"])
        self.assertTrue(ver["backup_matches_latest_witness_pin"])

        clean_target = self.tmp / "clean_machine_profile"
        restored = ib.clean_machine_restore(
            backup_dir=backup_dir,
            target_profile=clean_target,
            backup_key_ref=self.backup_ref,
            control_log_path=ctrl_log,
            control_key_ref=self.control_ref,
            witness_path=witness_file,
            witness_ref=self.witness_ref,
            key_resolver=self._resolver,
        )
        self.assertTrue(restored["held"])
        self.assertTrue(restored["jobs_held"])
        self.assertTrue(restored["network_held"])
        self.assertEqual(restored["witness"]["status"], "matched")
        self.assertTrue(restored["restore"]["coverage_complete"])
        self.assertEqual(restored["restore"]["quarantined_count"], 0)
        self.assertEqual(len(restored["restore"]["restored_objects"]), 2)

        # Verify restored Store contents, bindings, search, and held authority!
        with closing(Store(clean_target)) as clean:
            self.assertTrue(recovery.held(clean))
            self.assertTrue(recovery.held(clean, capability="jobs"))
            self.assertTrue(recovery.held(clean, capability="network"))

            # Exact revision history and 2-head conflict preserved.
            self.assertEqual(
                [h["revision"] for h in clean.history("proj-prod", "task", "t-keep")],
                [meta["r1"], meta["r2"]],
            )
            self.assertEqual(
                ",".join(sorted(h["revision"] for h in clean.conflicts("proj-prod")[0]["heads"])),
                meta["conflict_revs"],
            )

            # Pre- and post-backup erasures enforced (including search index & object store)!
            self.assertIsNone(clean.get("proj-prod", "task", "t-erase-pre"))
            self.assertIsNone(clean.get("proj-prod", "task", "t-erase-post"))
            self.assertIsNone(clean.get("proj-prod", "inventory.asset", "ast-doomed"))
            self.assertFalse((clean.root / "objects" / meta["doomed_dig"]).exists())
            self.assertEqual(clean.search("Erase after backup"), [])
            self.assertTrue(any(r["id"] == "t-keep" for r in clean.search("Cutover checklist")))

            # Surviving pinned objects bound at final target_profile path.
            for dig, proj, kind, rid in (
                (meta["asset_dig"], "proj-prod", "inventory.asset", "ast-keep"),
                (meta["vault_dig"], "vault", "vault_message", "gmail:msg-keep"),
            ):
                p = clean.root / "objects" / dig
                self.assertTrue(p.exists())
                self.assertTrue(clean.bound_object(proj, kind, rid, dig, p.lstat()))

            # Pre-loss queued effects and grants remain neutralized & held!
            with self.assertRaises(ValueError):
                effects.handle(clean, "effect.submit", {"project_id": "proj-prod", "operation_id": "op-pre-loss"})

        # Refuses to overwrite an existing target_profile!
        with self.assertRaisesRegex(ValueError, "already exists"):
            ib.clean_machine_restore(
                backup_dir=backup_dir,
                target_profile=clean_target,
                backup_key_ref=self.backup_ref,
                control_log_path=ctrl_log,
                control_key_ref=self.control_ref,
                witness_path=witness_file,
                key_resolver=self._resolver,
            )

    def test_rollback_protection_safe_failure_and_quarantine_release(self) -> None:
        prof, meta = self._make_populated_profile("rollback_prof")
        storage_root = self.tmp / "Drive" / "Backups"
        ctrl_log = self.tmp / "Drive" / "Controls" / "controls.jsonl"
        witness_file = self.tmp / "ExternalWitness" / "witness.json"

        # Record control 1, take backup 1.
        ib.record_control(
            profile_root=prof,
            control_type="erasure",
            target={"project_id": "proj-prod", "kind": "task", "record_id": "t-erase-pre"},
            control_log_path=ctrl_log,
            control_key_ref=self.control_ref,
            witness_path=witness_file,
            key_resolver=self._resolver,
        )
        bkp1 = ib.create_independent_backup(
            profile_root=prof,
            storage_root=storage_root,
            control_log_path=ctrl_log,
            backup_key_ref=self.backup_ref,
            control_key_ref=self.control_ref,
            witness_path=witness_file,
            verify_restore_drill=False,
            key_resolver=self._resolver,
        )
        bkp1_dir = Path(bkp1["backup"]["backup_dir"])
        # Save prefix log (seq 1 only).
        prefix_log = self.tmp / "Drive" / "Controls" / "controls_rolled_back.jsonl"
        prefix_log.write_text(ctrl_log.read_text(encoding="utf-8"), encoding="utf-8")

        # Record control 2 (post-backup erasure of t-erase-post & ast-doomed) -> witness advances to seq 3!
        ib.record_control(
            profile_root=prof,
            control_type="erasure",
            target={"project_id": "proj-prod", "kind": "task", "record_id": "t-erase-post"},
            control_log_path=ctrl_log,
            control_key_ref=self.control_ref,
            witness_path=witness_file,
            key_resolver=self._resolver,
        )
        ib.record_control(
            profile_root=prof,
            control_type="erasure",
            target={"project_id": "proj-prod", "kind": "inventory.asset", "record_id": "ast-doomed"},
            control_log_path=ctrl_log,
            control_key_ref=self.control_ref,
            witness_path=witness_file,
            key_resolver=self._resolver,
        )
        # Take backup 2 -> witness latest_backup now pins bkp2!
        bkp2 = ib.create_independent_backup(
            profile_root=prof,
            storage_root=storage_root,
            control_log_path=ctrl_log,
            backup_key_ref=self.backup_ref,
            control_key_ref=self.control_ref,
            witness_path=witness_file,
            verify_restore_drill=False,
            key_resolver=self._resolver,
        )
        bkp2_dir = Path(bkp2["backup"]["backup_dir"])

        # (A) Rollback of control log -> verify, witness-update, record_control, backup, and default restore MUST FAIL SAFE!
        with self.assertRaisesRegex(ValueError, "rollback"):
            ib.verify_independent_backup(
                backup_dir=bkp2_dir,
                backup_key_ref=self.backup_ref,
                control_log_path=prefix_log,
                control_key_ref=self.control_ref,
                witness_path=witness_file,
                key_resolver=self._resolver,
            )
        with self.assertRaisesRegex(ValueError, "rollback"):
            ib.update_witness(
                control_log_path=prefix_log,
                control_key_ref=self.control_ref,
                witness_path=witness_file,
                key_resolver=self._resolver,
            )
        with self.assertRaisesRegex(ValueError, "rollback"):
            ib.record_control(
                profile_root=prof,
                control_type="device_revocation",
                target={"revoked_device_id": "dev-x"},
                control_log_path=prefix_log,
                control_key_ref=self.control_ref,
                witness_path=witness_file,
                key_resolver=self._resolver,
            )
        with self.assertRaisesRegex(ValueError, "rollback"):
            ib.create_independent_backup(
                profile_root=prof,
                storage_root=storage_root,
                control_log_path=prefix_log,
                backup_key_ref=self.backup_ref,
                control_key_ref=self.control_ref,
                witness_path=witness_file,
                verify_restore_drill=False,
                key_resolver=self._resolver,
            )

        failed_target = self.tmp / "failed_rollback_target"
        with self.assertRaisesRegex(ValueError, "rollback"):
            ib.clean_machine_restore(
                backup_dir=bkp1_dir,
                target_profile=failed_target,
                backup_key_ref=self.backup_ref,
                control_log_path=prefix_log,
                control_key_ref=self.control_ref,
                witness_path=witness_file,
                key_resolver=self._resolver,
            )
        # Safe failure: ZERO partial profile left behind!
        self.assertFalse(failed_target.exists())

        # (B) Missing control log while witness expects seq 3 -> fails closed, zero partial profile!
        missing_log = self.tmp / "Drive" / "Controls" / "missing.jsonl"
        with self.assertRaisesRegex(ValueError, "missing"):
            ib.clean_machine_restore(
                backup_dir=bkp2_dir,
                target_profile=failed_target,
                backup_key_ref=self.backup_ref,
                control_log_path=missing_log,
                control_key_ref=self.control_ref,
                witness_path=witness_file,
                key_resolver=self._resolver,
            )
        self.assertFalse(failed_target.exists())

        # (C) Replaced/forked control log (different genesis) -> ALWAYS fails closed EVEN WITH allow_quarantine=True!
        forked_log = self.tmp / "Drive" / "Controls" / "forked.jsonl"
        ib.record_control(
            profile_root=prof,
            control_type="device_revocation",
            target={"revoked_device_id": "forged-alt"},
            control_log_path=forked_log,
            control_key_ref=self.control_ref,
            key_resolver=self._resolver,
        )
        with self.assertRaisesRegex(ValueError, "replaced or forked"):
            ib.clean_machine_restore(
                backup_dir=bkp2_dir,
                target_profile=failed_target,
                backup_key_ref=self.backup_ref,
                control_log_path=forked_log,
                control_key_ref=self.control_ref,
                witness_path=witness_file,
                allow_quarantine=True,
                key_resolver=self._resolver,
            )
        self.assertFalse(failed_target.exists())

        # (D) Unwitnessed restore (no witness pin supplied) -> fails closed by default!
        with self.assertRaisesRegex(ValueError, "external control witness"):
            ib.clean_machine_restore(
                backup_dir=bkp2_dir,
                target_profile=failed_target,
                backup_key_ref=self.backup_ref,
                control_log_path=ctrl_log,
                control_key_ref=self.control_ref,
                key_resolver=self._resolver,
            )
        self.assertFalse(failed_target.exists())

        # (E) Backup rollback protection: restoring older bkp1 when witness pins bkp2 fails unless allow_older_backup=True!
        with self.assertRaisesRegex(ValueError, "backup rollback protection"):
            ib.clean_machine_restore(
                backup_dir=bkp1_dir,
                target_profile=failed_target,
                backup_key_ref=self.backup_ref,
                control_log_path=ctrl_log,
                control_key_ref=self.control_ref,
                witness_path=witness_file,
                key_resolver=self._resolver,
            )
        self.assertFalse(failed_target.exists())

        older_ok_target = self.tmp / "older_with_latest_controls"
        older_res = ib.clean_machine_restore(
            backup_dir=bkp1_dir,
            target_profile=older_ok_target,
            backup_key_ref=self.backup_ref,
            control_log_path=ctrl_log,
            control_key_ref=self.control_ref,
            witness_path=witness_file,
            allow_older_backup=True,
            key_resolver=self._resolver,
        )
        self.assertTrue(older_res["held"])
        self.assertFalse(older_res["witness"]["backup_matches_latest_witness_pin"])
        # Even though bkp1 predated the erasures, latest witnessed controls STILL purged them!
        with closing(Store(older_ok_target)) as s_old:
            self.assertIsNone(s_old.get("proj-prod", "task", "t-erase-post"))
            self.assertIsNone(s_old.get("proj-prod", "inventory.asset", "ast-doomed"))
            self.assertFalse((s_old.root / "objects" / meta["doomed_dig"]).exists())

        # (F) Disagreement between external witness file and 1Password witness ref fails closed!
        tampered_or_stale_pin = ib.create_witness_pin(
            recovery._read_and_verify_control_log(prefix_log, self.control_secret),
            self.control_secret,
            updated_by_device="stale-dev",
        )
        self.secret_map[self.witness_ref] = json.dumps(tampered_or_stale_pin)
        with self.assertRaisesRegex(ValueError, "witness disagreement"):
            ib.clean_machine_restore(
                backup_dir=bkp2_dir,
                target_profile=failed_target,
                backup_key_ref=self.backup_ref,
                control_log_path=ctrl_log,
                control_key_ref=self.control_ref,
                witness_path=witness_file,
                witness_ref=self.witness_ref,
                key_resolver=self._resolver,
            )
        self.assertFalse(failed_target.exists())

        # (G) Explicit quarantined restore on rolled-back prefix -> 0 visible docs, 0 decrypted objects,
        #     then release_quarantine once full log arrives purges erased items and keeps held=True!
        q_target = self.tmp / "quarantined_restore_profile"
        q_res = ib.clean_machine_restore(
            backup_dir=bkp1_dir,
            target_profile=q_target,
            backup_key_ref=self.backup_ref,
            control_log_path=prefix_log,
            control_key_ref=self.control_ref,
            witness_path=witness_file,
            allow_quarantine=True,
            allow_older_backup=True,
            key_resolver=self._resolver,
        )
        self.assertTrue(q_res["held"])
        self.assertEqual(q_res["witness"]["status"], "rolled_back_prefix")
        self.assertGreater(q_res["restore"]["quarantined_count"], 0)
        self.assertEqual(len(q_res["restore"]["restored_objects"]), 0)
        self.assertFalse((q_target / "objects" / meta["asset_dig"]).exists())
        self.assertFalse((q_target / "objects" / meta["doomed_dig"]).exists())

        # Release quarantine with rolled-back prefix still fails!
        with self.assertRaisesRegex(ValueError, "cannot release quarantine"):
            ib.release_quarantine(
                profile_root=q_target,
                control_log_path=prefix_log,
                control_key_ref=self.control_ref,
                backup_key_ref=self.backup_ref,
                witness_path=witness_file,
                key_resolver=self._resolver,
            )

        # Release quarantine once full witnessed control log arrives!
        qrel = ib.release_quarantine(
            profile_root=q_target,
            control_log_path=ctrl_log,
            control_key_ref=self.control_ref,
            backup_key_ref=self.backup_ref,
            witness_path=witness_file,
            key_resolver=self._resolver,
        )
        self.assertTrue(qrel["held"])
        self.assertTrue(qrel["jobs_held"])
        self.assertTrue(qrel["network_held"])
        with closing(Store(q_target)) as qs:
            self.assertIsNotNone(qs.get("proj-prod", "task", "t-keep"))
            self.assertIsNone(qs.get("proj-prod", "task", "t-erase-post"))
            self.assertIsNone(qs.get("proj-prod", "inventory.asset", "ast-doomed"))
            self.assertTrue((qs.root / "objects" / meta["asset_dig"]).exists())
            self.assertFalse((qs.root / "objects" / meta["doomed_dig"]).exists())

    def test_rehearsal_profile_guard_and_tampered_witness_rejection(self) -> None:
        rehearsal_prof = self.tmp / "rehearsal_prof"
        with closing(Store(rehearsal_prof)) as s:
            with s.transaction():
                s.db.execute("CREATE TABLE maven_rehearsal (created_at TEXT DEFAULT CURRENT_TIMESTAMP)")
            s.put("p1", "task", "t1", {"title": "Synthetic"}, expected=None, request_id="r-1")

        storage_root = self.tmp / "RehBackups"
        ctrl_log = self.tmp / "RehControls" / "controls.jsonl"
        witness_file = self.tmp / "RehWitness" / "witness.json"

        with self.assertRaisesRegex(ValueError, "rehearsal"):
            ib.record_control(
                profile_root=rehearsal_prof,
                control_type="erasure",
                target={"project_id": "p1", "kind": "task", "record_id": "t1"},
                control_log_path=ctrl_log,
                control_key_ref=self.control_ref,
                witness_path=witness_file,
                key_resolver=self._resolver,
            )
        with self.assertRaisesRegex(ValueError, "rehearsal"):
            ib.create_independent_backup(
                profile_root=rehearsal_prof,
                storage_root=storage_root,
                control_log_path=ctrl_log,
                backup_key_ref=self.backup_ref,
                control_key_ref=self.control_ref,
                witness_path=witness_file,
                key_resolver=self._resolver,
            )

        # Tampered witness pin file rejected.
        prof, _ = self._make_populated_profile("tamper_prof")
        ib.record_control(
            profile_root=prof,
            control_type="device_revocation",
            target={"revoked_device_id": "dev-old"},
            control_log_path=ctrl_log,
            control_key_ref=self.control_ref,
            witness_path=witness_file,
            key_resolver=self._resolver,
        )
        orig_pin = json.loads(witness_file.read_text(encoding="utf-8"))

        bad_struct = dict(orig_pin, tip_seq=0)
        witness_file.write_text(json.dumps(bad_struct), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "corrupt"):
            ib.verify_witness(
                control_log_path=ctrl_log,
                control_key_ref=self.control_ref,
                witness_path=witness_file,
                key_resolver=self._resolver,
            )

        bad_hash = dict(orig_pin, tip_seq=2)
        witness_file.write_text(json.dumps(bad_hash), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "tampered|integrity"):
            ib.verify_witness(
                control_log_path=ctrl_log,
                control_key_ref=self.control_ref,
                witness_path=witness_file,
                key_resolver=self._resolver,
            )

        bad_mac = dict(orig_pin, mac=("0" if orig_pin["mac"][0] != "0" else "1") + orig_pin["mac"][1:])
        witness_file.write_text(json.dumps(bad_mac), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "authentication|tampered"):
            ib.verify_witness(
                control_log_path=ctrl_log,
                control_key_ref=self.control_ref,
                witness_path=witness_file,
                key_resolver=self._resolver,
            )

    def test_operator_module_cli_subprocess_flow(self) -> None:
        prof, meta = self._make_populated_profile("cli_prof")
        storage_root = self.tmp / "CLI_Drive" / "Backups"
        ctrl_log = self.tmp / "CLI_Drive" / "Controls" / "controls.jsonl"
        witness_file = self.tmp / "CLI_Witness" / "witness.json"
        clean_target = self.tmp / "CLI_CleanProfile"

        env = {"HOME": str(self.tmp), "OP_SERVICE_ACCOUNT_TOKEN": "ops_synthetic"}

        def run_cli(*cli_args: str) -> subprocess.CompletedProcess[str]:
            # Replace CLI discovery only in the disposable process, not via a runtime override.
            command = (
                "import sys, unittest.mock as mock; "
                "from tools.maven.independent_backup import main; "
                "mock.patch('shutil.which', return_value=sys.argv.pop(1)).start(); sys.exit(main())"
            )
            return subprocess.run(
                [sys.executable, "-B", "-c", command, str(self.fake_op), *cli_args],
                capture_output=True, text=True, env=env, cwd=Path(__file__).resolve().parents[1], timeout=30,
            )

        p_info = run_cli("info")
        self.assertEqual(p_info.returncode, 0, p_info.stderr)
        rejected = run_cli("info", "--op-account", "untrusted-argument")
        self.assertEqual(rejected.returncode, 2)
        self.assertNotIn("untrusted-argument", rejected.stderr + rejected.stdout)
        info_data = json.loads(p_info.stdout)
        self.assertTrue(info_data["environment"]["cryptography_available"])
        self.assertTrue(info_data["environment"]["op_cli_available"])
        self.assertTrue(len(info_data["limits"]) >= 4)
        self.assertIn("restore", info_data["safe_invocations"])

        # 2) control-record via fake op CLI
        p_ctrl = run_cli(
            "control-record",
            "--profile", str(prof),
            "--control-type", "erasure",
            "--target-json", json.dumps({"project_id": "proj-prod", "kind": "task", "record_id": "t-erase-pre"}),
            "--control-log", str(ctrl_log),
            "--control-key-ref", self.control_ref,
            "--witness-path", str(witness_file),
            "--require-separate-witness-medium",
        )
        self.assertEqual(p_ctrl.returncode, 0, p_ctrl.stdout + p_ctrl.stderr)
        self.assertNotIn(self.control_secret, p_ctrl.stdout + p_ctrl.stderr)

        # 3) backup via fake op CLI
        p_bkp = run_cli(
            "backup",
            "--profile", str(prof),
            "--storage-root", str(storage_root),
            "--control-log", str(ctrl_log),
            "--backup-key-ref", self.backup_ref,
            "--control-key-ref", self.control_ref,
            "--witness-path", str(witness_file),
            "--require-separate-witness-medium",
        )
        self.assertEqual(p_bkp.returncode, 0, p_bkp.stdout + p_bkp.stderr)
        self.assertNotIn(self.backup_secret, p_bkp.stdout + p_bkp.stderr)
        self.assertNotIn(self.control_secret, p_bkp.stdout + p_bkp.stderr)
        bkp_data = json.loads(p_bkp.stdout)
        backup_dir = bkp_data["backup"]["backup_dir"]
        self.assertTrue(bkp_data["drill"]["certified_all_devices"])

        # 4) verify + witness-verify + drill (normal & simulated missing tail)
        p_ver = run_cli(
            "verify",
            "--backup-dir", backup_dir,
            "--control-log", str(ctrl_log),
            "--backup-key-ref", self.backup_ref,
            "--control-key-ref", self.control_ref,
            "--witness-path", str(witness_file),
        )
        self.assertEqual(p_ver.returncode, 0, p_ver.stdout + p_ver.stderr)
        self.assertTrue(json.loads(p_ver.stdout)["coverage_complete"])

        p_drill_tail = run_cli(
            "drill",
            "--backup-dir", backup_dir,
            "--control-log", str(ctrl_log),
            "--backup-key-ref", self.backup_ref,
            "--control-key-ref", self.control_ref,
            "--witness-path", str(witness_file),
            "--simulate-missing-control-tail",
        )
        self.assertEqual(p_drill_tail.returncode, 0, p_drill_tail.stdout + p_drill_tail.stderr)
        drill_tail_data = json.loads(p_drill_tail.stdout)
        self.assertFalse(drill_tail_data["drill"]["certified_all_devices"])
        self.assertEqual(drill_tail_data["drill"]["status"], "partial")
        self.assertGreater(drill_tail_data["drill"]["quarantined_count"], 0)

        # 5) clean-machine restore + authority-status
        p_res = run_cli(
            "restore",
            "--backup-dir", backup_dir,
            "--target-profile", str(clean_target),
            "--control-log", str(ctrl_log),
            "--backup-key-ref", self.backup_ref,
            "--control-key-ref", self.control_ref,
            "--witness-path", str(witness_file),
        )
        self.assertEqual(p_res.returncode, 0, p_res.stdout + p_res.stderr)
        res_data = json.loads(p_res.stdout)
        self.assertTrue(res_data["held"])
        self.assertTrue(res_data["jobs_held"])
        self.assertTrue(res_data["network_held"])
        self.assertNotIn(self.backup_secret, p_res.stdout + p_res.stderr)
        self.assertNotIn(self.control_secret, p_res.stdout + p_res.stderr)

        p_auth = run_cli("authority-status", "--profile", str(clean_target))
        self.assertEqual(p_auth.returncode, 0, p_auth.stdout + p_auth.stderr)
        auth_data = json.loads(p_auth.stdout)
        self.assertTrue(auth_data["held"])
        self.assertTrue(auth_data["jobs_held"])
        self.assertTrue(auth_data["network_held"])

        # 6) Passing a raw secret instead of op:// ref fails cleanly with exit code 2!
        p_bad = run_cli(
            "verify",
            "--backup-dir", backup_dir,
            "--backup-key-ref", "not-an-op-ref",
        )
        self.assertEqual(p_bad.returncode, 2)
        self.assertEqual(json.loads(p_bad.stdout)["status"], "error")
        del env["OP_SERVICE_ACCOUNT_TOKEN"]
        denied = run_cli("verify", "--backup-dir", backup_dir, "--backup-key-ref", self.backup_ref)
        self.assertEqual(denied.returncode, 2)
        self.assertIn("1password_service_token_missing", denied.stdout)

        # Confirm NO secret value ever appeared in ANY recorded fake_op argv!
        op_log_text = self.op_log_file.read_text(encoding="utf-8")
        self.assertNotIn(self.backup_secret, op_log_text)
        self.assertNotIn(self.control_secret, op_log_text)

    def test_vault_original_must_be_pinned_to_every_eligible_document(self) -> None:
        profile = self.tmp / "candidate"
        common = dict(control_log_path=self.tmp / "storage" / "controls" / "log",
                      control_key_ref=self.control_ref, witness_path=self.tmp / "witness" / "pin",
                      key_resolver=self._resolver)
        content = b'{"synthetic":"archive"}'
        digest = hashlib.sha256(content).hexdigest()
        raw = dict(raw={"sha256": digest, "size": len(content)}, credential_withheld=True,
                   projection_status="archived_only", raw_mime_type="application/json")
        with closing(Store(profile)) as candidate:
            candidate.put("vault", "vault_message", "current", raw, expected=None, request_id="cur")
            _pin_profile_object(candidate, "vault", "vault_message", "current", content)
            candidate.put("vault", "vault_message_version", "history", raw, expected=None, request_id="hist")
        ib.bootstrap_control_log(profile_root=profile, **common)
        common["backup_key_ref"] = self.backup_ref
        backup = ib.create_independent_backup(profile_root=profile, storage_root=self.tmp / "storage" / "copies",
                                              verify_restore_drill=False, **common)
        with closing(Store(profile)) as candidate:
            # The bytes already exist by digest, but the historical document lacks its own binding.
            with self.assertRaisesRegex(ValueError, "unpinned Vault"):
                ib.verify_candidate_backup(candidate, backup_dir=backup["backup"]["backup_dir"], **common)
            _pin_profile_object(candidate, "vault", "vault_message_version", "history", content)
            with self.assertRaisesRegex(ValueError, "unpinned Vault"):
                ib.verify_candidate_backup(candidate, backup_dir=backup["backup"]["backup_dir"], **common)

        backup = ib.create_independent_backup(profile_root=profile, storage_root=self.tmp / "storage" / "copies",
                                              verify_restore_drill=False, **common)
        args = dict(common, backup_dir=backup["backup"]["backup_dir"])
        del args["key_resolver"]
        self.enterContext(mock.patch("shutil.which", return_value=str(self.fake_op)))
        with closing(Store(profile)) as candidate, mock.patch.dict(
            os.environ, {"PATH": str(self.tmp), "OP_SERVICE_ACCOUNT_TOKEN": "ops_synthetic"}, clear=True
        ):
            proof = ib.verify_candidate_backup(candidate, **args)
            self.assertEqual((proof["object_bindings_count"], proof["objects_verified"]), (2, 1))
            calls = [json.loads(line) for line in self.op_log_file.read_text().splitlines()]
            self.assertEqual([c["argv"][2] for c in calls], [self.backup_ref, self.control_ref])
            self.assertTrue(all(c["has_sa_token"] and c["biometric"] == "false" for c in calls))
            candidate.put("vault", "vault_message", "new", raw, expected=None, request_id="unpinned")
            with self.assertRaisesRegex(ValueError, "unpinned Vault"):
                ib.verify_candidate_backup(candidate, **args)

    def test_verify_candidate_backup_exact_match_disallowed_objects_and_stale_or_wrong_refusal(self) -> None:
        prof, meta = self._make_populated_profile("cand_prof")
        storage_root = self.tmp / "CandDrive" / "Backups"
        ctrl_log = self.tmp / "CandDrive" / "Controls" / "controls.jsonl"
        witness_file = self.tmp / "CandWitness" / "witness.json"

        # Add disallowed/excluded objects to candidate store (MUST NOT be required in backup!):
        # 1) Pinned object in backup-restricted project 'proj-secret'
        # 2) Pinned object on policy.excluded=True inventory.asset
        # 3) Git-backed location on active inventory.asset
        secret_bytes = b"restricted project bytes excluded from backup"
        secret_dig = hashlib.sha256(secret_bytes).hexdigest()
        excl_bytes = b"policy excluded asset bytes"
        excl_dig = hashlib.sha256(excl_bytes).hexdigest()
        unpinned_later_bytes = b"eligible asset bytes pinned only after backup"
        unpinned_later_dig = hashlib.sha256(unpinned_later_bytes).hexdigest()

        with closing(Store(prof)) as s:
            s.put(
                "proj-secret",
                "inventory.asset",
                "ast-restricted",
                {
                    "asset_id": "ast-restricted",
                    "project_id": "proj-secret",
                    "name": "secret.bin",
                    "status": "active",
                    "locations": [{"location_id": "l-s", "digest": secret_dig, "size": len(secret_bytes)}],
                },
                expected=None,
                request_id="cand-sec-1",
            )
            _pin_profile_object(s, "proj-secret", "inventory.asset", "ast-restricted", secret_bytes)

            s.put(
                "proj-prod",
                "inventory.asset",
                "ast-excluded",
                {
                    "asset_id": "ast-excluded",
                    "project_id": "proj-prod",
                    "name": "excluded.bin",
                    "status": "active",
                    "policy": {"excluded": True},
                    "locations": [{"location_id": "l-e", "digest": excl_dig, "size": len(excl_bytes)}],
                },
                expected=None,
                request_id="cand-excl-1",
            )
            _pin_profile_object(s, "proj-prod", "inventory.asset", "ast-excluded", excl_bytes)

            s.put(
                "proj-prod",
                "inventory.asset",
                "ast-git",
                {
                    "asset_id": "ast-git",
                    "project_id": "proj-prod",
                    "name": "repo.txt",
                    "status": "active",
                    "locations": [{"location_id": "l-g", "digest": "a" * 64, "size": 12, "is_git": True}],
                },
                expected=None,
                request_id="cand-git-1",
            )

            s.put(
                "proj-prod",
                "inventory.asset",
                "ast-pin-later",
                {
                    "asset_id": "ast-pin-later",
                    "project_id": "proj-prod",
                    "name": "later.bin",
                    "status": "active",
                    "locations": [{"location_id": "l-l", "digest": unpinned_later_dig, "size": len(unpinned_later_bytes)}],
                },
                expected=None,
                request_id="cand-later-1",
            )

            # History-only raw .eml referenced ONLY by vault_message_version (current message has no raw).
            hist_eml = b"From: hist@example.test\r\nSubject: History Only Candidate\r\n\r\nRaw eml\r\n"
            hist_dig = hashlib.sha256(hist_eml).hexdigest()
            s.put(
                "vault",
                "vault_message_version",
                "gmail:ops@example.test|m-hist-cand|v1",
                {
                    "source": "gmail:ops@example.test",
                    "source_id": "gmail:ops@example.test",
                    "id": "m-hist-cand",
                    "deleted": False,
                    "unavailable": False,
                    "erased": False,
                    "historical": True,
                    "version": 1,
                    "raw": {"sha256": hist_dig, "size": len(hist_eml), "mime_type": "message/rfc822"},
                    "_scope": {
                        "sources": ["gmail:ops@example.test"],
                        "records": [{"project_id": "vault", "kind": "vault_message", "id": "gmail:ops@example.test|m-hist-cand"}],
                    },
                    "archived_at": "2026-12-22T00:00:00Z",
                },
                expected=None,
                request_id="cand-hist-ver-1",
            )
            _pin_profile_object(s, "vault", "vault_message_version", "gmail:ops@example.test|m-hist-cand|v1", hist_eml)
            s.put(
                "vault",
                "vault_message",
                "gmail:ops@example.test|m-hist-cand",
                {
                    "source": "gmail:ops@example.test",
                    "source_id": "gmail:ops@example.test",
                    "id": "m-hist-cand",
                    "deleted": True,
                    "erased": False,
                    "version": 2,
                },
                expected=None,
                request_id="cand-hist-msg-1",
            )

        # Restrict proj-secret from backup via independent control log + external witness pin.
        ib.record_control(
            profile_root=prof,
            control_type="scope_restriction",
            target={"scope": "project", "value": "proj-secret", "destinations": ["backup"]},
            control_log_path=ctrl_log,
            control_key_ref=self.control_ref,
            witness_path=witness_file,
            key_resolver=self._resolver,
        )

        # Save witness pin BEFORE backup (no latest_backup pin yet).
        witness_no_bkp = self.tmp / "CandWitness" / "witness_no_latest_bkp.json"
        shutil.copy2(witness_file, witness_no_bkp)

        bkp = ib.create_independent_backup(
            profile_root=prof,
            storage_root=storage_root,
            control_log_path=ctrl_log,
            backup_key_ref=self.backup_ref,
            control_key_ref=self.control_ref,
            witness_path=witness_file,
            verify_restore_drill=False,
            key_resolver=self._resolver,
        )
        bkp_dir = Path(bkp["backup"]["backup_dir"])
        self.secret_map[self.witness_ref] = witness_file.read_text(encoding="utf-8")
        self._sync_fake_op_secrets()

        with closing(Store(prof)) as frozen:
            # 1) Happy path: succeeds with disallowed/excluded/git objects present, calls verify_independent_backup,
            #    and returns verified=True, manifest_sha256, backup_id.
            with mock.patch.object(ib, "verify_independent_backup", wraps=ib.verify_independent_backup) as spy:
                ok = ib.verify_candidate_backup(
                    frozen,
                    backup_dir=bkp_dir,
                    backup_key_ref=self.backup_ref,
                    control_log_path=ctrl_log,
                    control_key_ref=self.control_ref,
                    witness_path=witness_file,
                    witness_ref=self.witness_ref,
                    key_resolver=self._resolver,
                )
                self.assertEqual(spy.call_count, 1)
            self.assertTrue(ok["verified"])
            self.assertEqual(ok["backup_id"], bkp["backup"]["backup_id"])
            self.assertEqual(ok["manifest_sha256"], bkp["backup"]["manifest_sha256"])
            self.assertEqual(ok["missing_originals_count"], 0)
            self.assertTrue(ok["coverage_complete"])
            self.assertTrue(ok["backup_matches_latest_witness_pin"])
            self.assertNotIn(self.backup_secret, json.dumps(ok))
            self.assertNotIn(self.control_secret, json.dumps(ok))

            # 2) Refuses missing witness pin.
            with self.assertRaisesRegex(ValueError, "external control witness"):
                ib.verify_candidate_backup(
                    frozen,
                    backup_dir=bkp_dir,
                    backup_key_ref=self.backup_ref,
                    control_log_path=ctrl_log,
                    control_key_ref=self.control_ref,
                    key_resolver=self._resolver,
                )

            # 3) Refuses witness pin that does not pin latest_backup.
            with self.assertRaisesRegex(ValueError, "latest_backup pin"):
                ib.verify_candidate_backup(
                    frozen,
                    backup_dir=bkp_dir,
                    backup_key_ref=self.backup_ref,
                    control_log_path=ctrl_log,
                    control_key_ref=self.control_ref,
                    witness_path=witness_no_bkp,
                    key_resolver=self._resolver,
                )

            # 4) Refuses wrong candidate store.
            with closing(Store(self.tmp / "wrong_candidate")) as wrong_store:
                wrong_store.put("proj-other", "task", "t-other", {"title": "Different"}, expected=None, request_id="w-1")
                with self.assertRaisesRegex(ValueError, "do not match current frozen candidate"):
                    ib.verify_candidate_backup(
                        wrong_store,
                        backup_dir=bkp_dir,
                        backup_key_ref=self.backup_ref,
                        control_log_path=ctrl_log,
                        control_key_ref=self.control_ref,
                        witness_path=witness_file,
                        key_resolver=self._resolver,
                    )

            # 5) Refuses when eligible pinned object is added after backup (stale object bindings).
            _pin_profile_object(frozen, "proj-prod", "inventory.asset", "ast-pin-later", unpinned_later_bytes)
            with self.assertRaisesRegex(ValueError, "object bindings do not match"):
                ib.verify_candidate_backup(
                    frozen,
                    backup_dir=bkp_dir,
                    backup_key_ref=self.backup_ref,
                    control_log_path=ctrl_log,
                    control_key_ref=self.control_ref,
                    witness_path=witness_file,
                    key_resolver=self._resolver,
                )

        # 6) Refuses when a new backup is taken with a missing pinned original (missing_originals_count > 0).
        with closing(Store(prof)) as s_miss:
            (s_miss.root / "objects" / unpinned_later_dig).unlink()
        bkp_missing = ib.create_independent_backup(
            profile_root=prof,
            storage_root=storage_root,
            control_log_path=ctrl_log,
            backup_key_ref=self.backup_ref,
            control_key_ref=self.control_ref,
            witness_path=witness_file,
            verify_restore_drill=False,
            key_resolver=self._resolver,
        )
        with closing(Store(prof)) as s_check:
            with self.assertRaisesRegex(ValueError, "missing pinned original"):
                ib.verify_candidate_backup(
                    s_check,
                    backup_dir=bkp_missing["backup"]["backup_dir"],
                    backup_key_ref=self.backup_ref,
                    control_log_path=ctrl_log,
                    control_key_ref=self.control_ref,
                    witness_path=witness_file,
                    key_resolver=self._resolver,
                )

            # 7) Refuses stale candidate after post-backup revision edit or post-backup control change!
            _pin_profile_object(s_check, "proj-prod", "inventory.asset", "ast-pin-later", unpinned_later_bytes)

        bkp_fresh = ib.create_independent_backup(
            profile_root=prof,
            storage_root=storage_root,
            control_log_path=ctrl_log,
            backup_key_ref=self.backup_ref,
            control_key_ref=self.control_ref,
            witness_path=witness_file,
            verify_restore_drill=False,
            key_resolver=self._resolver,
        )
        # Mutate candidate after backup -> stale revisions rejected!
        with closing(Store(prof)) as s_mut:
            s_mut.put("proj-prod", "task", "t-after-freeze", {"title": "Unfrozen edit"}, expected=None, request_id="mut-1")
            with self.assertRaisesRegex(ValueError, "eligible revisions do not match"):
                ib.verify_candidate_backup(
                    s_mut,
                    backup_dir=bkp_fresh["backup"]["backup_dir"],
                    backup_key_ref=self.backup_ref,
                    control_log_path=ctrl_log,
                    control_key_ref=self.control_ref,
                    witness_path=witness_file,
                    key_resolver=self._resolver,
                )

        # Control change after backup -> stale controls rejected!
        bkp_ctrl = ib.create_independent_backup(
            profile_root=prof,
            storage_root=storage_root,
            control_log_path=ctrl_log,
            backup_key_ref=self.backup_ref,
            control_key_ref=self.control_ref,
            witness_path=witness_file,
            verify_restore_drill=False,
            key_resolver=self._resolver,
        )
        with closing(Store(prof)) as s_ctrl:
            s_ctrl.restrict("project", "proj-unused-extra", destinations=("backup",))
            with self.assertRaisesRegex(ValueError, "controls do not match"):
                ib.verify_candidate_backup(
                    s_ctrl,
                    backup_dir=bkp_ctrl["backup"]["backup_dir"],
                    backup_key_ref=self.backup_ref,
                    control_log_path=ctrl_log,
                    control_key_ref=self.control_ref,
                    witness_path=witness_file,
                    key_resolver=self._resolver,
                )

    def test_bootstrap_control_log_exact_controls_empty_baseline_and_fail_closed(self) -> None:
        # 1) Candidate with real pre-existing Store controls (e.g., imported tombstones/restrictions):
        #    bootstrap_control_log must NOT mutate Store sequence/epoch or create recovery_* tables!
        prof_ctrl = self.tmp / "boot_ctrl_prof"
        with closing(Store(prof_ctrl)) as s:
            s.put("proj-a", "task", "t1", {"title": "Keep"}, expected=None, request_id="bc-1")
            s.put("proj-a", "task", "t2", {"title": "Erase"}, expected=None, request_id="bc-2")
            s.erase("proj-a", "task", "t2")
            s.restrict("project", "proj-secret", destinations=("backup",))
            seq_before = s.sequence()
            epoch_before = s.projection_epoch()
            ctrl_count = len(s.controls())
            self.assertEqual(ctrl_count, 2)

        storage_ctrl = self.tmp / "BootCtrlDrive" / "Backups"
        ctrl_log = self.tmp / "BootCtrlDrive" / "Controls" / "controls.jsonl"
        witness_file = self.tmp / "BootCtrlWitness" / "witness.json"

        boot = ib.bootstrap_control_log(
            profile_root=prof_ctrl,
            control_log_path=ctrl_log,
            control_key_ref=self.control_ref,
            witness_path=witness_file,
            key_resolver=self._resolver,
        )
        self.assertTrue(boot["bootstrapped"])
        self.assertEqual(boot["control_count"], 2)
        self.assertFalse(boot["empty_baseline"])
        self.assertEqual(boot["tip_seq"], 2)
        self.assertNotIn(self.control_secret, json.dumps(boot))

        with closing(Store(prof_ctrl)) as s:
            self.assertEqual(s.sequence(), seq_before)
            self.assertEqual(s.projection_epoch(), epoch_before)
            self.assertIsNone(
                s.db.execute("SELECT 1 FROM sqlite_schema WHERE name='recovery_authority_generations'").fetchone()
            )

        # Refuses overwriting existing control log or witness.
        with self.assertRaisesRegex(ValueError, "already exists"):
            ib.bootstrap_control_log(
                profile_root=prof_ctrl,
                control_log_path=ctrl_log,
                control_key_ref=self.control_ref,
                witness_path=self.tmp / "BootCtrlWitness" / "other.json",
                key_resolver=self._resolver,
            )
        with self.assertRaisesRegex(ValueError, "already exists"):
            ib.bootstrap_control_log(
                profile_root=prof_ctrl,
                control_log_path=self.tmp / "BootCtrlDrive" / "Controls" / "other.jsonl",
                control_key_ref=self.control_ref,
                witness_path=witness_file,
                key_resolver=self._resolver,
            )

        bkp = ib.create_independent_backup(
            profile_root=prof_ctrl,
            storage_root=storage_ctrl,
            control_log_path=ctrl_log,
            backup_key_ref=self.backup_ref,
            control_key_ref=self.control_ref,
            witness_path=witness_file,
            verify_restore_drill=True,
            key_resolver=self._resolver,
        )
        self.assertEqual(bkp["drill"]["status"], "passed")
        bkp_dir = Path(bkp["backup"]["backup_dir"])
        with closing(Store(prof_ctrl)) as s:
            vc = ib.verify_candidate_backup(
                s,
                backup_dir=bkp_dir,
                backup_key_ref=self.backup_ref,
                control_log_path=ctrl_log,
                control_key_ref=self.control_ref,
                witness_path=witness_file,
                key_resolver=self._resolver,
            )
            self.assertTrue(vc["verified"])
            self.assertEqual(vc["control_count"], 2)

        restored_ctrl = ib.clean_machine_restore(
            backup_dir=bkp_dir,
            target_profile=self.tmp / "boot_ctrl_restored",
            backup_key_ref=self.backup_ref,
            control_log_path=ctrl_log,
            control_key_ref=self.control_ref,
            witness_path=witness_file,
            key_resolver=self._resolver,
        )
        self.assertTrue(restored_ctrl["held"])
        self.assertEqual(restored_ctrl["restore"]["quarantined_count"], 0)
        with closing(Store(Path(restored_ctrl["target_profile"]))) as rs:
            self.assertIsNotNone(rs.get("proj-a", "task", "t1"))
            self.assertIsNone(rs.get("proj-a", "task", "t2"))

        # 2) Clean candidate with ZERO controls: explicit empty_baseline=True (NO fake heartbeat controls!).
        prof_zero = self.tmp / "boot_zero_prof"
        with closing(Store(prof_zero)) as s:
            s.put("proj-z", "task", "tz1", {"title": "Clean task"}, expected=None, request_id="bz-1")
            z_seq = s.sequence()
            z_epoch = s.projection_epoch()
            self.assertEqual(s.controls(), [])

        storage_zero = self.tmp / "BootZeroDrive" / "Backups"
        zero_log = self.tmp / "BootZeroDrive" / "Controls" / "controls.jsonl"
        zero_wit = self.tmp / "BootZeroWitness" / "witness.json"

        boot_z = ib.bootstrap_control_log(
            profile_root=prof_zero,
            control_log_path=zero_log,
            control_key_ref=self.control_ref,
            witness_path=zero_wit,
            key_resolver=self._resolver,
        )
        self.assertTrue(boot_z["bootstrapped"])
        self.assertTrue(boot_z["empty_baseline"])
        self.assertEqual(boot_z["control_count"], 0)
        self.assertEqual(boot_z["tip_seq"], 0)
        self.assertIsNone(boot_z["genesis_hash"])
        self.assertEqual(zero_log.stat().st_size, 0)

        with closing(Store(prof_zero)) as s:
            self.assertEqual(s.sequence(), z_seq)
            self.assertEqual(s.projection_epoch(), z_epoch)

        bkp_z = ib.create_independent_backup(
            profile_root=prof_zero,
            storage_root=storage_zero,
            control_log_path=zero_log,
            backup_key_ref=self.backup_ref,
            control_key_ref=self.control_ref,
            witness_path=zero_wit,
            verify_restore_drill=True,
            key_resolver=self._resolver,
        )
        self.assertEqual(bkp_z["drill"]["status"], "passed")
        self.assertTrue(bkp_z["witness"]["summary"]["empty_baseline"])
        bkp_z_dir = Path(bkp_z["backup"]["backup_dir"])

        with closing(Store(prof_zero)) as s:
            vc_z = ib.verify_candidate_backup(
                s,
                backup_dir=bkp_z_dir,
                backup_key_ref=self.backup_ref,
                control_log_path=zero_log,
                control_key_ref=self.control_ref,
                witness_path=zero_wit,
                key_resolver=self._resolver,
            )
            self.assertTrue(vc_z["verified"])
            self.assertEqual(vc_z["control_count"], 0)

        res_z = ib.clean_machine_restore(
            backup_dir=bkp_z_dir,
            target_profile=self.tmp / "boot_zero_restored",
            backup_key_ref=self.backup_ref,
            control_log_path=zero_log,
            control_key_ref=self.control_ref,
            witness_path=zero_wit,
            key_resolver=self._resolver,
        )
        self.assertTrue(res_z["held"])
        self.assertEqual(res_z["restore"]["quarantined_count"], 0)
        self.assertTrue(res_z["witness"]["summary"]["empty_baseline"])

        # 3) Fail-closed checks:
        # (a) Deleting the 0-byte control log fails closed against empty_baseline witness.
        zero_log.unlink()
        with self.assertRaisesRegex(ValueError, "missing"):
            ib.verify_independent_backup(
                backup_dir=bkp_z_dir,
                backup_key_ref=self.backup_ref,
                control_log_path=zero_log,
                control_key_ref=self.control_ref,
                witness_path=zero_wit,
                key_resolver=self._resolver,
            )
        zero_log.write_bytes(b"")
        os.chmod(zero_log, 0o600)

        # (b) An empty_baseline witness CANNOT certify a backup that contains store controls!
        #     Pin bkp_dir (which has 2 controls) into a fresh empty_baseline witness and verify rejection.
        bad_wit = self.tmp / "BootZeroWitness" / "bad_empty_for_ctrl.json"
        ib.update_witness(
            control_log_path=zero_log,
            control_key_ref=self.control_ref,
            witness_path=bad_wit,
            backup_dir=bkp_dir,
            backup_key_ref=self.backup_ref,
            key_resolver=self._resolver,
        )
        # Re-sign bad_wit with empty_baseline=True to simulate misuse against a backup with controls.
        zero_log_ver = recovery._read_and_verify_control_log(zero_log, self.control_secret)
        forged_empty_for_ctrl = ib.create_witness_pin(
            zero_log_ver,
            self.control_secret,
            updated_by_device="op",
            latest_backup={
                "backup_id": bkp["backup"]["backup_id"],
                "manifest_sha256": bkp["backup"]["manifest_sha256"],
                "snapshot_sha256": bkp["backup"]["snapshot_sha256"],
                "created_at": bkp["backup"]["created_at"],
            },
            empty_baseline=True,
        )
        bad_wit.write_text(json.dumps(forged_empty_for_ctrl), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "missing from independent control log"):
            ib.verify_independent_backup(
                backup_dir=bkp_dir,
                backup_key_ref=self.backup_ref,
                control_log_path=zero_log,
                control_key_ref=self.control_ref,
                witness_path=bad_wit,
                key_resolver=self._resolver,
            )
        with self.assertRaisesRegex(ValueError, "missing from independent control log"):
            ib.clean_machine_restore(
                backup_dir=bkp_dir,
                target_profile=self.tmp / "should_not_exist",
                backup_key_ref=self.backup_ref,
                control_log_path=zero_log,
                control_key_ref=self.control_ref,
                witness_path=bad_wit,
                key_resolver=self._resolver,
            )
        self.assertFalse((self.tmp / "should_not_exist").exists())

        # (c) Adding an unlogged local control on prof_zero refuses create_independent_backup against empty_baseline witness!
        with closing(Store(prof_zero)) as s:
            s.erase("proj-z", "task", "tz-unlogged")
        with self.assertRaisesRegex(ValueError, "empty_baseline"):
            ib.create_independent_backup(
                profile_root=prof_zero,
                storage_root=storage_zero,
                control_log_path=zero_log,
                backup_key_ref=self.backup_ref,
                control_key_ref=self.control_ref,
                witness_path=zero_wit,
                verify_restore_drill=False,
                key_resolver=self._resolver,
            )

        # (d) Recording a real control advances empty_baseline=True -> empty_baseline=False, tip_seq=1,
        #     and truncating back to 0 bytes is rejected as rollback!
        ib.record_control(
            profile_root=prof_zero,
            control_type="erasure",
            target={"project_id": "proj-z", "kind": "task", "record_id": "tz1"},
            control_log_path=zero_log,
            control_key_ref=self.control_ref,
            witness_path=zero_wit,
            key_resolver=self._resolver,
        )
        advanced_pin = json.loads(zero_wit.read_text(encoding="utf-8"))
        self.assertEqual(advanced_pin["tip_seq"], 1)
        self.assertNotIn("empty_baseline", advanced_pin)
        zero_log.write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "rollback"):
            ib.verify_independent_backup(
                backup_dir=bkp_z_dir,
                backup_key_ref=self.backup_ref,
                control_log_path=zero_log,
                control_key_ref=self.control_ref,
                witness_path=zero_wit,
                key_resolver=self._resolver,
            )

        # A partial comparison is never evidence of a usable primary.
        partial_prof = self.tmp / "boot_partial_prof"
        with closing(Store(partial_prof)) as s, s.transaction():
            s.db.execute(
                "CREATE TABLE hm_transition(singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
                "run_id TEXT NOT NULL, stage TEXT NOT NULL, manifest TEXT, role TEXT NOT NULL)"
            )
            s.db.execute("INSERT INTO hm_transition(singleton,run_id,stage,manifest,role) VALUES(1,'run-1','held',NULL,'primary')")
        with self.assertRaisesRegex(ValueError, "compared primary"):
            ib.bootstrap_control_log(
                profile_root=partial_prof,
                control_log_path=self.tmp / "BootZeroDrive" / "Controls" / "partial.jsonl",
                control_key_ref=self.control_ref,
                witness_path=self.tmp / "BootZeroWitness" / "partial.json",
                key_resolver=self._resolver,
            )


    def test_replica_bootstrap_requires_active_identity_and_independent_storage(self):
        from tests.test_maven_activation import advance, candidate, exchange
        from tests.test_maven_peer_transport import _pair

        keys = MemoryKeys()
        profile = self.tmp / "replica"
        log = self.tmp / "drive" / "controls.jsonl"
        witness = self.tmp / "witness" / "pin.json"
        log.parent.mkdir(mode=0o700)
        witness.parent.mkdir(mode=0o700)
        args = dict(profile_root=profile, control_log_path=log, witness_path=witness,
                    control_key_ref=self.control_ref, key_resolver=self._resolver)
        with closing(Store(profile, key_store=keys)) as b, closing(Store(self.tmp / "primary", key_store=keys)) as a:
            candidate(a, b, "primary")
            candidate(b, a, "replica")
            advance(a, "local")
            advance(b, "pairing")
            _pair(a, b)
            for node in (a, b):
                advance(node, "network")
            exchange(a, b)
            advance(b, "converged")
            with self.assertRaisesRegex(ValueError, "activation"):
                ib.bootstrap_control_log(**args)
            self.assertFalse(log.exists() or witness.exists())
            exchange(a, b)
            advance(b, "active")
            with self.assertRaises(ValueError):
                ib.bootstrap_control_log(**dict(args, control_log_path=profile / "controls.jsonl"))
            self.assertTrue(ib.bootstrap_control_log(**args)["bootstrapped"])
            self.assertTrue(log.exists() and witness.exists())
            peer_identity.revoke(b, a.device_id)
            with self.assertRaisesRegex(ValueError, "activation"):
                ib.bootstrap_control_log(**dict(args, control_log_path=log.with_suffix(".new"),
                                                witness_path=witness.with_suffix(".new")))

    def test_released_primary_bootstrap_requires_current_backup_authority(self):
        from tests.test_maven_activation import advance, candidate

        profile = self.tmp / "offline-live"
        log = self.tmp / "BootZeroDrive" / "Controls" / "released.jsonl"
        pin = self.tmp / "BootZeroWitness" / "released.json"
        log.parent.mkdir(parents=True, mode=0o700)
        pin.parent.mkdir(mode=0o700)

        def bootstrap():
            return ib.bootstrap_control_log(profile_root=profile, control_log_path=log,
                                            control_key_ref=self.control_ref, witness_path=pin,
                                            key_resolver=self._resolver)

        with closing(Store(profile)) as store, closing(Store(self.tmp / "counterpart")) as peer:
            candidate(store, peer, "primary")
            with self.assertRaises(ValueError):
                bootstrap()
            self.assertFalse(log.exists() or pin.exists())
            advance(store, "local")
            self.assertTrue(bootstrap()["bootstrapped"])
            with self.assertRaisesRegex(ValueError, "already exists"):
                bootstrap()


if __name__ == "__main__":
    unittest.main()

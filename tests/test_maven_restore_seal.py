"""Isolated disposable tests for tools.maven.restore_seal."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import unittest
from unittest import mock

from tools.maven import independent_backup as ib, recovery, restore_seal
from tools.maven.store import Store


def _write_disposable_op_on_path(bin_dir: Path, secrets_file: Path) -> Path:
    """Create a disposable `op` executable inside a temp bin dir (for isolated PATH tests)."""
    op_exe = bin_dir / "op"
    op_exe.write_text(
        f"""#!{sys.executable}
import json, os, sys
from pathlib import Path

argv = sys.argv[1:]
if Path({str(secrets_file)!r}).with_suffix(".service").exists():
    if (len(argv) != 3 or os.environ.get("OP_SERVICE_ACCOUNT_TOKEN") != "ops_disposable"
            or os.environ.get("OP_BIOMETRIC_UNLOCK_ENABLED") != "false" or "OP_ACCOUNT" in os.environ):
        sys.exit(3)
if len(argv) < 3 or argv[0] != "read" or argv[1] != "--no-newline":
    sys.stderr.write("error: unexpected op argv\\n")
    sys.exit(2)
mapping = json.loads(Path({str(secrets_file)!r}).read_text(encoding="utf-8"))
ref = argv[2]
if ref not in mapping:
    sys.stderr.write("error: item not found\\n")
    sys.exit(1)
sys.stdout.write(mapping[ref])
""",
        encoding="utf-8",
    )
    os.chmod(op_exe, stat.S_IRWXU)
    return op_exe


class RestoreSealTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hm_restore_seal_test_")
        self.tmp = Path(self._tmp.name).resolve()
        self.backup_ref = "op://MAVEN-Recovery/BackupKey/passphrase"
        self.control_ref = "op://MAVEN-Recovery/ControlKey/passphrase"
        self.backup_secret = "seal-test-backup-passphrase-11111"
        self.control_secret = "seal-test-control-passphrase-22222"
        self.approval_key = hashlib.sha256(b"disposable-approval-key").digest()
        self.run_id = "transition-run-2026-12-22"
        self.transition_manifest = hashlib.sha256(b"transition-manifest-canonical-v1").hexdigest()

        self.bin_dir = self.tmp / "fake_bin"
        self.bin_dir.mkdir(mode=0o700)
        self.secrets_file = self.tmp / "op_secrets.json"
        self.secrets_file.write_text(
            json.dumps({self.backup_ref: self.backup_secret, self.control_ref: self.control_secret}),
            encoding="utf-8",
        )
        _write_disposable_op_on_path(self.bin_dir, self.secrets_file)

        # Build a disposable source profile, control log, witness pin, and Format v3 backup, then remove source.
        self.source_profile = self.tmp / "src_profile"
        self.storage_root = self.tmp / "Drive" / "Backups"
        self.ctrl_log = self.tmp / "Drive" / "Controls" / "controls.jsonl"
        self.witness_file = self.tmp / "ExternalWitness" / "witness.json"

        with closing(Store(self.source_profile)) as src:
            src.put("proj-seal", "task", "t-1", {"title": "Cutover task"}, expected=None, request_id="s-1")
            src.put("proj-seal", "task", "t-erase", {"title": "To erase"}, expected=None, request_id="s-2")

        resolver = {self.backup_ref: self.backup_secret, self.control_ref: self.control_secret}.__getitem__
        ib.record_control(
            profile_root=self.source_profile,
            control_type="erasure",
            target={"project_id": "proj-seal", "kind": "task", "record_id": "t-erase"},
            control_log_path=self.ctrl_log,
            control_key_ref=self.control_ref,
            witness_path=self.witness_file,
            key_resolver=resolver,
        )
        bkp = ib.create_independent_backup(
            profile_root=self.source_profile,
            storage_root=self.storage_root,
            control_log_path=self.ctrl_log,
            backup_key_ref=self.backup_ref,
            control_key_ref=self.control_ref,
            witness_path=self.witness_file,
            verify_restore_drill=False,
            key_resolver=resolver,
        )
        self.backup_dir = Path(bkp["backup"]["backup_dir"])
        self.backup_sha256 = bkp["backup"]["manifest_sha256"]
        self.backup_id = bkp["backup"]["backup_id"]
        shutil.rmtree(self.source_profile)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _isolated_path_env(self) -> dict[str, str]:
        return {"PATH": f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}"}

    def _run_sealed_drill(self, **extra_args) -> dict:
        with mock.patch.dict(os.environ, self._isolated_path_env()):
            return restore_seal.drill(
                run_id=self.run_id,
                manifest=self.transition_manifest,
                approval_key=self.approval_key,
                backup_dir=self.backup_dir,
                backup_key_ref=self.backup_ref,
                control_log_path=self.ctrl_log,
                control_key_ref=self.control_ref,
                witness_path=self.witness_file,
                **extra_args,
            )

    def test_drill_forbids_hooks_alt_op_quarantine_older_and_user_booleans(self) -> None:
        base = dict(
            run_id=self.run_id,
            manifest=self.transition_manifest,
            approval_key=self.approval_key,
            backup_dir=self.backup_dir,
            backup_key_ref=self.backup_ref,
            control_log_path=self.ctrl_log,
            control_key_ref=self.control_ref,
            witness_path=self.witness_file,
        )
        for bad_kw in (
            {"key_resolver": lambda r: "x"},
            {"op_bin": str(self.bin_dir / "op")},
            {"allow_quarantine": True},
            {"allow_older_backup": True},
            {"runner": lambda: None},
            {"independent_machine": True},
            {"owner_confirmed": True},
        ):
            with self.assertRaisesRegex(ValueError, "disallowed restore_args"):
                restore_seal.drill(**base, **bad_kw)

        # Missing witness is rejected.
        no_witness = dict(base)
        no_witness.pop("witness_path")
        with self.assertRaisesRegex(ValueError, "external control witness"):
            restore_seal.drill(**no_witness)

        # Non-bytes or empty approval_key rejected.
        with self.assertRaisesRegex(ValueError, "bytes"):
            restore_seal.drill(**{**base, "approval_key": "not-bytes"})  # type: ignore[arg-type]
        with self.assertRaisesRegex(ValueError, "bytes"):
            restore_seal.drill(**{**base, "approval_key": b""})

    def test_service_only_drill_requires_an_unambiguous_environment_and_real_key_reads(self) -> None:
        self.secrets_file.with_suffix(".service").touch()
        witness_ref = "op://MAVEN-Recovery/ControlWitness/pin"
        mapping = json.loads(self.secrets_file.read_text())
        mapping[witness_ref] = self.witness_file.read_text()
        self.secrets_file.write_text(json.dumps(mapping))
        with mock.patch.dict(os.environ, {"OP_BIOMETRIC_UNLOCK_ENABLED": "true", "OP_ACCOUNT": "other"}, clear=True):
            for flag in (None, "false", 0, 1, "true", []):
                with self.assertRaisesRegex(ValueError, "boolean"):
                    self._run_sealed_drill(allow_service_account=flag)
            for token in (None, "", "   ", "ops_bad\n"):
                if token is not None:
                    os.environ["OP_SERVICE_ACCOUNT_TOKEN"] = token
                with self.assertRaisesRegex(ValueError, "service_token_missing"):
                    self._run_sealed_drill(allow_service_account=True)
            os.environ["OP_SERVICE_ACCOUNT_TOKEN"] = "ops_disposable"
            for account in ("", "other"):
                with self.assertRaisesRegex(ValueError, "op_account"):
                    self._run_sealed_drill(allow_service_account=True, op_account=account)
            for override in ({"op_bin": "op"}, {"key_resolver": self.secrets_file.read_text}, {"runner": None}):
                with self.assertRaisesRegex(ValueError, "disallowed restore_args"):
                    self._run_sealed_drill(allow_service_account=True, **override)
            receipt = self._run_sealed_drill(allow_service_account=True, witness_ref=witness_ref)
            self.assertEqual(receipt["backup_manifest_sha256"], self.backup_sha256)
            self.assertEqual(receipt["witness"]["status"], "matched")
            self.assertIn("op:" + witness_ref, receipt["witness"]["sources"])
            self.assertTrue(receipt["restore_hold"]["network_held"])
            self.assertNotIn("ops_disposable", json.dumps(receipt))
            os.environ["OP_SERVICE_ACCOUNT_TOKEN"] = "ops_denied"
            with self.assertRaisesRegex(ValueError, "1password_service_read_failed"):
                self._run_sealed_drill(allow_service_account=True)

    def test_drill_and_validate_restore_same_host_distinct_host_ttl_and_tamper(self) -> None:
        # 1) Directly calls clean_machine_restore (with strict kwargs!) and seals compact HMAC receipt.
        with mock.patch.object(ib, "clean_machine_restore", wraps=ib.clean_machine_restore) as spy:
            receipt = self._run_sealed_drill()
            self.assertEqual(spy.call_count, 1)
            _, kwargs = spy.call_args
            self.assertIs(kwargs["allow_quarantine"], False)
            self.assertIs(kwargs["allow_older_backup"], False)
            self.assertIsNone(kwargs["key_resolver"])
            self.assertIsNone(kwargs["op_bin"])
            self.assertIs(kwargs["allow_service_account"], False)

        # Verify receipt structure, bindings, hold, witness, and zero secrets.
        self.assertEqual(receipt["run_id"], self.run_id)
        self.assertEqual(receipt["manifest"], self.transition_manifest)
        self.assertEqual(receipt["backup_id"], self.backup_id)
        self.assertEqual(receipt["backup_manifest_sha256"], self.backup_sha256)
        self.assertTrue(receipt["restore_hold"]["held"])
        self.assertTrue(receipt["restore_hold"]["jobs_held"])
        self.assertTrue(receipt["restore_hold"]["network_held"])
        self.assertEqual(receipt["witness"]["status"], "matched")
        self.assertTrue(receipt["witness"]["independent_of_profile_and_keychain"])
        self.assertTrue(receipt["owner_independence_review_required"])
        self.assertFalse(receipt["independence_proven_by_hostname"])
        receipt_json = json.dumps(receipt)
        self.assertNotIn(self.backup_secret, receipt_json)
        self.assertNotIn(self.control_secret, receipt_json)

        # 2) Same host as validator MUST be rejected!
        with self.assertRaisesRegex(ValueError, "same host"):
            restore_seal.validate_restore(
                receipt,
                run_id=self.run_id,
                manifest=self.transition_manifest,
                approval_key=self.approval_key,
                backup_sha256=self.backup_sha256,
            )

        # Same short host prefix (e.g., foo vs foo.local) MUST also be rejected!
        short_host = receipt["machine"]["hostname"].split(".", 1)[0]
        same_short = {
            "hostname": short_host,
            "fqdn": f"{short_host}.local",
            "host_key": short_host.casefold(),
            "platform": sys.platform,
            "machine": "arm64",
        }
        with mock.patch.object(restore_seal, "_machine_identity", return_value=same_short):
            with self.assertRaisesRegex(ValueError, "same host"):
                restore_seal.validate_restore(
                    receipt,
                    run_id=self.run_id,
                    manifest=self.transition_manifest,
                    approval_key=self.approval_key,
                    backup_sha256=self.backup_sha256,
                )

        # 3) Distinct validator host succeeds AND explicitly notes owner must evaluate independence!
        distinct_validator = {
            "hostname": "operator-validator-host",
            "fqdn": "operator-validator-host.example.test",
            "host_key": "operator-validator-host",
            "platform": "darwin",
            "machine": "arm64",
        }
        with mock.patch.object(restore_seal, "_machine_identity", return_value=distinct_validator):
            validated = restore_seal.validate_restore(
                receipt,
                run_id=self.run_id,
                manifest=self.transition_manifest,
                approval_key=self.approval_key,
                backup_sha256=self.backup_sha256,
            )
            self.assertTrue(validated["valid"])
            self.assertTrue(validated["host_distinct_from_validator"])
            self.assertFalse(validated["independence_proven_by_hostname"])
            self.assertTrue(validated["owner_independence_review_required"])
            self.assertEqual(validated["backup_manifest_sha256"], self.backup_sha256)

            # 4) Wrong approval_key, run_id, manifest, backup_sha256 all rejected!
            with self.assertRaisesRegex(ValueError, "authentication failed"):
                restore_seal.validate_restore(
                    receipt,
                    run_id=self.run_id,
                    manifest=self.transition_manifest,
                    approval_key=b"wrong-approval-key",
                    backup_sha256=self.backup_sha256,
                )
            with self.assertRaisesRegex(ValueError, "run_id"):
                restore_seal.validate_restore(
                    receipt,
                    run_id="different-run",
                    manifest=self.transition_manifest,
                    approval_key=self.approval_key,
                    backup_sha256=self.backup_sha256,
                )
            with self.assertRaisesRegex(ValueError, "manifest"):
                restore_seal.validate_restore(
                    receipt,
                    run_id=self.run_id,
                    manifest="0" * 64,
                    approval_key=self.approval_key,
                    backup_sha256=self.backup_sha256,
                )
            with self.assertRaisesRegex(ValueError, "backup_manifest_sha256"):
                restore_seal.validate_restore(
                    receipt,
                    run_id=self.run_id,
                    manifest=self.transition_manifest,
                    approval_key=self.approval_key,
                    backup_sha256="f" * 64,
                )

            # 5) Tampered field or unexpected extra key rejected!
            tampered = dict(receipt, backup_id="bkp-tampered")
            with self.assertRaisesRegex(ValueError, "integrity|tampered"):
                restore_seal.validate_restore(
                    tampered,
                    run_id=self.run_id,
                    manifest=self.transition_manifest,
                    approval_key=self.approval_key,
                    backup_sha256=self.backup_sha256,
                )
            extra = dict(receipt, caller_asserted_independent=True)
            with self.assertRaisesRegex(ValueError, "unexpected or missing"):
                restore_seal.validate_restore(
                    extra,
                    run_id=self.run_id,
                    manifest=self.transition_manifest,
                    approval_key=self.approval_key,
                    backup_sha256=self.backup_sha256,
                )

            # 6) TTL enforcement: 23h59m accepted, 24h+1s rejected, future timestamp rejected!
            verified_dt = datetime.fromisoformat(receipt["verified_at"])
            with mock.patch.object(restore_seal, "_now_utc", return_value=verified_dt + timedelta(hours=23, minutes=59)):
                ok_near_ttl = restore_seal.validate_restore(
                    receipt,
                    run_id=self.run_id,
                    manifest=self.transition_manifest,
                    approval_key=self.approval_key,
                    backup_sha256=self.backup_sha256,
                )
                self.assertTrue(ok_near_ttl["valid"])

            with mock.patch.object(restore_seal, "_now_utc", return_value=verified_dt + timedelta(hours=24, seconds=1)):
                with self.assertRaisesRegex(ValueError, "expired"):
                    restore_seal.validate_restore(
                        receipt,
                        run_id=self.run_id,
                        manifest=self.transition_manifest,
                        approval_key=self.approval_key,
                        backup_sha256=self.backup_sha256,
                    )

            with mock.patch.object(restore_seal, "_now_utc", return_value=verified_dt - timedelta(minutes=10)):
                with self.assertRaisesRegex(ValueError, "future"):
                    restore_seal.validate_restore(
                        receipt,
                        run_id=self.run_id,
                        manifest=self.transition_manifest,
                        approval_key=self.approval_key,
                        backup_sha256=self.backup_sha256,
                    )

    def test_drill_with_explicit_target_profile_preserves_held_profile(self) -> None:
        explicit_target = self.tmp / "explicit_clean_target"
        receipt = self._run_sealed_drill(target_profile=explicit_target)
        self.assertTrue(explicit_target.exists())
        with closing(Store(explicit_target)) as s:
            self.assertTrue(recovery.held(s))
            self.assertTrue(recovery.held(s, capability="jobs"))
            self.assertTrue(recovery.held(s, capability="network"))
            self.assertIsNotNone(s.get("proj-seal", "task", "t-1"))
            self.assertIsNone(s.get("proj-seal", "task", "t-erase"))
        self.assertEqual(receipt["backup_manifest_sha256"], self.backup_sha256)

    def test_drill_and_validate_restore_with_bootstrapped_empty_baseline(self) -> None:
        zero_prof = self.tmp / "zero_ctrl_src"
        zero_storage = self.tmp / "ZeroDrive" / "Backups"
        zero_log = self.tmp / "ZeroDrive" / "Controls" / "controls.jsonl"
        zero_wit = self.tmp / "ZeroWitness" / "witness.json"
        with closing(Store(zero_prof)) as src:
            src.put("proj-clean", "task", "t-clean", {"title": "Zero control task"}, expected=None, request_id="zc-1")

        resolver = {self.backup_ref: self.backup_secret, self.control_ref: self.control_secret}.__getitem__
        ib.bootstrap_control_log(
            profile_root=zero_prof,
            control_log_path=zero_log,
            control_key_ref=self.control_ref,
            witness_path=zero_wit,
            key_resolver=resolver,
        )
        bkp = ib.create_independent_backup(
            profile_root=zero_prof,
            storage_root=zero_storage,
            control_log_path=zero_log,
            backup_key_ref=self.backup_ref,
            control_key_ref=self.control_ref,
            witness_path=zero_wit,
            verify_restore_drill=False,
            key_resolver=resolver,
        )
        shutil.rmtree(zero_prof)

        with mock.patch.dict(os.environ, self._isolated_path_env()):
            receipt = restore_seal.drill(
                run_id=self.run_id,
                manifest=self.transition_manifest,
                approval_key=self.approval_key,
                backup_dir=bkp["backup"]["backup_dir"],
                backup_key_ref=self.backup_ref,
                control_log_path=zero_log,
                control_key_ref=self.control_ref,
                witness_path=zero_wit,
            )

        self.assertEqual(receipt["witness"]["tip_seq"], 0)
        self.assertIsNone(receipt["witness"]["control_log_id"])
        self.assertEqual(receipt["witness"]["tip_hash"], "0" * 64)
        self.assertTrue(receipt["witness"]["empty_baseline"])

        distinct_validator = {
            "hostname": "operator-validator-host",
            "fqdn": "operator-validator-host.example.test",
            "host_key": "operator-validator-host",
            "platform": "darwin",
            "machine": "arm64",
        }
        with mock.patch.object(restore_seal, "_machine_identity", return_value=distinct_validator):
            validated = restore_seal.validate_restore(
                receipt,
                run_id=self.run_id,
                manifest=self.transition_manifest,
                approval_key=self.approval_key,
                backup_sha256=bkp["backup"]["manifest_sha256"],
            )
            self.assertTrue(validated["valid"])
            self.assertTrue(validated["witness"]["empty_baseline"])

            # Re-signed invalid combinations (tip_seq=0 without empty_baseline, or string "None" control_log_id) fail closed!
            for bad_witness_patch in (
                {"empty_baseline": False},
                {"control_log_id": "None"},
                {"tip_hash": "a" * 64},
                {"tip_seq": 1},
            ):
                core = {k: v for k, v in receipt.items() if k not in ("receipt_sha256", "hmac_sha256")}
                core["witness"] = {**core["witness"], **bad_witness_patch}
                sha, sig = restore_seal._sign_core(core, self.approval_key)
                bad_receipt = {**core, "receipt_sha256": sha, "hmac_sha256": sig}
                with self.assertRaisesRegex(ValueError, "witness"):
                    restore_seal.validate_restore(
                        bad_receipt,
                        run_id=self.run_id,
                        manifest=self.transition_manifest,
                        approval_key=self.approval_key,
                        backup_sha256=bkp["backup"]["manifest_sha256"],
                    )


if __name__ == "__main__":
    unittest.main()

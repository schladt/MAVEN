"""Isolated unit tests for tools.maven.secrets (G6, HM-09..12, P4b)."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

from tools.maven import effects, secrets
from tools.maven.store import Store


def _make_store(tmp_dir: str, name: str) -> Store:
    root = Path(tmp_dir) / name
    root.mkdir(mode=0o700, exist_ok=True)
    return Store(root)


def _replicate(src: Store, dst: Store) -> None:
    """Replicate ONLY Store-replicated records (never local DB or OS credential store)."""
    dst.restore_records(src.export_records())


class TestNativeEncryptedSecrets(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.peer_a = _make_store(self._tmp.name, "peer_a")
        self.peer_b = _make_store(self._tmp.name, "peer_b")
        self.peer_c = _make_store(self._tmp.name, "peer_c")

    def tearDown(self) -> None:
        for s in (self.peer_a, self.peer_b, self.peer_c):
            secrets.unregister_os_backend(s.root)
            secrets.unregister_1password_driver(s.root)
            s.close()
        self._tmp.cleanup()

    def _enroll_all(self) -> None:
        secrets.handle(self.peer_a, "secret.recipient.enroll", {})
        secrets.handle(self.peer_b, "secret.recipient.enroll", {})
        secrets.handle(self.peer_c, "secret.recipient.enroll", {})
        for src in (self.peer_a, self.peer_b, self.peer_c):
            for dst in (self.peer_a, self.peer_b, self.peer_c):
                if src is not dst:
                    _replicate(src, dst)

    def test_portable_vs_local_only_and_zero_plaintext_leak(self) -> None:
        self._enroll_all()
        portable_val = "synthetic-portable-credential-9911"
        local_val = "synthetic-local-only-credential-7722"

        # Store portable secret authorized for Peer A and Peer B (NOT Peer C)
        meta = secrets.handle(self.peer_a, "secret.native.set", {
            "project_id": "proj-1",
            "secret_id": "api-shared",
            "scope": "portable",
            "value": portable_val,
            "authorized_recipients": [self.peer_a.device_id, self.peer_b.device_id],
            "authorized_consumers": ["sync-worker"],
            "requires_approval": False,
        })
        self.assertEqual(meta["mode"], "native")
        self.assertEqual(meta["scope"], "portable")
        self.assertEqual(meta["version"], 1)
        self.assertNotIn(portable_val, json.dumps(meta))

        # Store local-only secret on Peer A
        local_meta = secrets.handle(self.peer_a, "secret.native.set", {
            "project_id": "proj-1",
            "secret_id": "device-oauth",
            "scope": "local_only",
            "value": local_val,
            "authorized_consumers": ["local-collector"],
            "requires_approval": False,
        })
        self.assertEqual(local_meta["scope"], "local_only")

        # Verify OS store file permissions are owner-private (0600 / 0700)
        os_dir = self.peer_a.root / "local_os_store"
        self.assertEqual(stat.S_IMODE(os_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((os_dir / "vault.enc").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((os_dir / "device.key").stat().st_mode), 0o600)

        # Verify ZERO plaintext leaks in replicated export, audit log, or SQLite file bytes!
        exported_text = json.dumps(self.peer_a.export_records())
        self.assertNotIn(portable_val, exported_text)
        self.assertNotIn(local_val, exported_text)
        self.assertNotIn("device-oauth", exported_text)
        db_bytes = (self.peer_a.root / "maven.sqlite3").read_bytes()
        self.assertNotIn(portable_val.encode(), db_bytes)
        self.assertNotIn(local_val.encode(), db_bytes)

        # Replicate to Peer B and Peer C
        _replicate(self.peer_a, self.peer_b)
        _replicate(self.peer_a, self.peer_c)

        # Peer B resolves portable secret (HM-A09)
        res_b = secrets.handle(self.peer_b, "secret.resolve", {
            "project_id": "proj-1",
            "secret_id": "api-shared",
            "consumer_id": "sync-worker",
            "return_value": True,
        })
        self.assertEqual(res_b["value"], portable_val)

        # Unauthorized consumer on Peer B rejected
        with self.assertRaisesRegex(ValueError, "not authorized"):
            secrets.handle(self.peer_b, "secret.resolve", {
                "project_id": "proj-1",
                "secret_id": "api-shared",
                "consumer_id": "untrusted-agent",
            })

        # Unauthorized Peer C cannot resolve portable secret
        with self.assertRaisesRegex(ValueError, "not an authorized recipient"):
            secrets.handle(self.peer_c, "secret.resolve", {
                "project_id": "proj-1",
                "secret_id": "api-shared",
                "consumer_id": "sync-worker",
            })

        # Local-only secret resolves on Peer A but NEVER appears on Peer B (HM-A09)
        res_local = secrets.handle(self.peer_a, "secret.resolve", {
            "project_id": "proj-1",
            "secret_id": "device-oauth",
            "consumer_id": "local-collector",
            "return_value": True,
        })
        self.assertEqual(res_local["value"], local_val)
        with self.assertRaisesRegex(ValueError, "not found"):
            secrets.handle(self.peer_b, "secret.resolve", {
                "project_id": "proj-1",
                "secret_id": "device-oauth",
                "consumer_id": "local-collector",
            })

    def test_revocation_rotation_and_restore_attack_denied(self) -> None:
        self._enroll_all()
        secrets.handle(self.peer_a, "secret.native.set", {
            "project_id": "proj-1",
            "secret_id": "shared-v1",
            "scope": "portable",
            "value": "secret-alpha-1",
            "authorized_recipients": [self.peer_a.device_id, self.peer_b.device_id],
            "authorized_consumers": ["worker-1"],
        })
        _replicate(self.peer_a, self.peer_b)

        # Capture an OLD pre-revocation backup of Peer B's store records (restore-attack fixture!)
        old_peer_b_snapshot = self.peer_b.export_records()
        # Verify Peer B can read before revocation
        self.assertEqual(
            secrets.handle(self.peer_b, "secret.resolve", {
                "project_id": "proj-1", "secret_id": "shared-v1", "consumer_id": "worker-1", "return_value": True,
            })["value"],
            "secret-alpha-1",
        )

        # Revoke Peer B on Peer A -> flags secret for rotation
        rev = secrets.handle(self.peer_a, "secret.recipient.revoke", {
            "device_id": self.peer_b.device_id,
            "reason": "laptop_lost",
        })
        self.assertIn("shared-v1", rev["flagged_for_rotation"])
        flagged = secrets.handle(self.peer_a, "secret.get", {"project_id": "proj-1", "secret_id": "shared-v1"})
        self.assertTrue(flagged["rotation_required"])
        self.assertIn(self.peer_b.device_id, flagged["exposed_revoked_devices"])

        # Replicate revocation to Peer B -> Peer B immediately denied
        _replicate(self.peer_a, self.peer_b)
        with self.assertRaisesRegex(ValueError, "recipient_revoked"):
            secrets.handle(self.peer_b, "secret.resolve", {
                "project_id": "proj-1", "secret_id": "shared-v1", "consumer_id": "worker-1",
            })

        # Simulate restore-of-old-image attack (P4b):
        # Create a restored Peer B holding the old snapshot + Peer B's old OS private key,
        # and verify independent revocation controls DENY access!
        restored_b = _make_store(self._tmp.name, "restored_b")
        try:
            # Copy Peer B's OS private key and identity into restored_b
            restored_b.db.execute("UPDATE hm_profile SET device = ?", (self.peer_b.device_id,))
            restored_b.device_id = self.peer_b.device_id
            old_priv = secrets._get_os_store(self.peer_b).get("device:x25519_private_key")
            secrets._get_os_store(restored_b).put("device:x25519_private_key", old_priv)
            restored_b.restore_records(old_peer_b_snapshot)

            # Import independent revocation controls (without syncing new secrets)
            secrets.handle(restored_b, "secret.controls.import", {
                "revocations": [{"device_id": self.peer_b.device_id, "key_id": "*", "reason": "laptop_lost"}],
            })
            with self.assertRaisesRegex(ValueError, "recipient_revoked"):
                secrets.handle(restored_b, "secret.resolve", {
                    "project_id": "proj-1", "secret_id": "shared-v1", "consumer_id": "worker-1",
                })
        finally:
            restored_b.close()

        # Rotate secret on Peer A -> drops revoked Peer B and clears rotation_required
        rotated = secrets.handle(self.peer_a, "secret.native.rotate", {
            "project_id": "proj-1",
            "secret_id": "shared-v1",
            "value": "secret-alpha-2",
        })
        self.assertEqual(rotated["version"], 2)
        self.assertFalse(rotated["rotation_required"])
        self.assertEqual(rotated["authorized_recipients"], [self.peer_a.device_id])
        self.assertEqual(
            secrets.handle(self.peer_a, "secret.resolve", {
                "project_id": "proj-1", "secret_id": "shared-v1", "consumer_id": "worker-1", "return_value": True,
            })["value"],
            "secret-alpha-2",
        )

    def test_recovery_verification_and_unattended_native_gate(self) -> None:
        self._enroll_all()
        secrets.handle(self.peer_a, "secret.native.set", {
            "project_id": "proj-1",
            "secret_id": "portable-job-key",
            "scope": "portable",
            "value": "job-key-v1",
            "authorized_recipients": [self.peer_a.device_id],
            "authorized_consumers": ["nightly-job"],
        })
        # Also register a 1Password ref and local-only secret to prove recovery excludes them
        secrets.handle(self.peer_a, "secret.1password.register", {
            "project_id": "proj-1",
            "secret_id": "op-ref-1",
            "reference": "op://VaultA/ItemA/password",
            "authorized_consumers": ["nightly-job"],
        })
        secrets.handle(self.peer_a, "secret.native.set", {
            "project_id": "proj-1",
            "secret_id": "local-only-1",
            "scope": "local_only",
            "value": "local-secret-never-backed-up",
            "authorized_consumers": ["nightly-job"],
        })

        # Unattended native mode is blocked before recovery + rotation are verified
        with self.assertRaisesRegex(ValueError, "verified recovery and rotation"):
            secrets.handle(self.peer_a, "secret.config.set", {"unattended_enabled": True})

        # Export independent recovery bundle
        passphrase = "independent-recovery-passphrase-2026"
        exp = secrets.handle(self.peer_a, "secret.native.export_recovery", {
            "recovery_passphrase": passphrase,
        })
        bundle = exp["recovery_bundle"]
        self.assertEqual(bundle["portable_count"], 1)
        self.assertEqual(bundle["excluded_1password_refs"], ["op-ref-1"])
        self.assertTrue(bundle["excluded_local_only"])
        self.assertFalse(bundle["recovery_key_stored_in_bundle"])
        self.assertNotIn("job-key-v1", json.dumps(bundle))
        self.assertNotIn(passphrase, json.dumps(bundle))

        # Wrong passphrase fails
        with self.assertRaisesRegex(ValueError, "recovery_verify_failed"):
            secrets.handle(self.peer_a, "secret.native.verify_recovery", {
                "recovery_bundle": bundle,
                "recovery_passphrase": "wrong-passphrase-12345",
            })

        # Valid recovery verify + rotation verify unlocks unattended native mode!
        ver = secrets.handle(self.peer_a, "secret.native.verify_recovery", {
            "recovery_bundle": bundle,
            "recovery_passphrase": passphrase,
        })
        self.assertTrue(ver["verified"])
        self.assertEqual(ver["secret_ids"], ["portable-job-key"])
        secrets.handle(self.peer_a, "secret.native.rotate", {
            "project_id": "proj-1",
            "secret_id": "portable-job-key",
            "value": "job-key-v2",
        })
        cfg = secrets.handle(self.peer_a, "secret.config.set", {"unattended_enabled": True})
        self.assertTrue(cfg["unattended_enabled"])
        res = secrets.handle(self.peer_a, "secret.resolve", {
            "project_id": "proj-1",
            "secret_id": "portable-job-key",
            "consumer_id": "nightly-job",
            "unattended": True,
            "return_value": True,
        })
        self.assertEqual(res["value"], "job-key-v2")

        # Locked OS store blocks resolution without falling back
        secrets.handle(self.peer_a, "secret.config.set", {"os_store_locked": True})
        with self.assertRaisesRegex(ValueError, "os_store_locked"):
            secrets.handle(self.peer_a, "secret.resolve", {
                "project_id": "proj-1",
                "secret_id": "portable-job-key",
                "consumer_id": "nightly-job",
            })


class TestOnePasswordAndOSStorage(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.peer_a = _make_store(self._tmp.name, "peer_a")
        self.peer_b = _make_store(self._tmp.name, "peer_b")
        for peer in (self.peer_a, self.peer_b):
            secrets.handle(peer, "secret.access.set", {"mode": "full"})

    def tearDown(self) -> None:
        for s in (self.peer_a, self.peer_b):
            secrets.unregister_os_backend(s.root)
            secrets.unregister_1password_driver(s.root)
            s.close()
        self._tmp.cleanup()

    def test_access_is_local_persistent_and_restricted_by_exact_id(self):
        root = Path(self._tmp.name) / "other-user"
        with closing(Store(root)) as other:
            self.assertEqual(secrets.handle(other, "secret.access.get")["mode"], "unconfigured")
            with self.assertRaisesRegex(ValueError, "maven-secrets access"):
                secrets._require_access(secrets._get_local_config(other), "Private")
            selected = ["b"*26, "a"*26]
            secrets.handle(other, "secret.access.set", {"mode": "restricted", "vaults": selected})
            for vaults in ([], ["Private"], ["A"*26], ["a"*25], ["a"*26, "bad"]):
                with self.assertRaises(ValueError):
                    secrets.handle(other, "secret.access.set", {"mode": "restricted", "vaults": vaults})
            self.assertNotIn(selected[0], json.dumps(other.export_records()))
        with closing(Store(root)) as other:
            self.assertEqual(secrets.handle(other, "secret.access.get")["vaults"], sorted(selected))
            cfg = secrets._get_local_config(other)
            for bad in ("Private", "a"*25, "c"*26):
                with self.assertRaises(ValueError):
                    secrets._require_access(cfg, bad)
        self.assertEqual(secrets.handle(self.peer_a, "secret.access.get")["mode"], "full")

    def test_no_desktop_fallback_for_background_or_missing_service_token(self):
        args = dict(reference="op://Private/Work/password", vault="Private", item="Work", unattended=True)
        with mock.patch.object(secrets, "_desktop_cli") as desktop, mock.patch("subprocess.run") as run:
            for mode in ("desktop_interactive", "service_account_unattended"):
                with self.assertRaises(ValueError):
                    secrets._default_1password_driver(dict(args, access_mode=mode))
            desktop.assert_not_called()
            run.assert_not_called()

    def test_1password_service_only_and_approval_binding(self) -> None:
        # Reject shell-injection / malformed references
        for bad_ref in ("http://example.com", "op://Vault/Item;rm -rf /", "op://-flag/Item/field", "op://Vault/..bad/field"):
            with self.assertRaises(ValueError):
                secrets.handle(self.peer_a, "secret.1password.register", {
                    "project_id": "proj-1",
                    "secret_id": "bad",
                    "reference": bad_ref,
                    "authorized_consumers": ["c1"],
                })

        # Reject accidental secret value passed to register
        with self.assertRaisesRegex(ValueError, "references only"):
            secrets.handle(self.peer_a, "secret.1password.register", {
                "project_id": "proj-1",
                "secret_id": "ref-1",
                "reference": "op://TeamVault/MailAPI/token",
                "value": "should-never-be-stored",
                "authorized_consumers": ["c1"],
            })

        with self.assertRaisesRegex(ValueError, 'service_account_unattended'):
            secrets.handle(self.peer_a, "secret.1password.register", {
                "project_id": "proj-1", "secret_id": "mail-api", "reference": "op://TeamVault/MailAPI/credential",
                "access_mode": "desktop_interactive", "authorized_consumers": ["mail-adapter"]})
        reg = secrets.handle(self.peer_a, "secret.1password.register", {
            "project_id": "proj-1",
            "secret_id": "mail-api",
            "reference": "op://TeamVault/MailAPI/credential",
            "access_mode": "service_account_unattended",
            "required_version": "4",
            "authorized_consumers": ["mail-adapter"],
            "requires_approval": True,
        })
        self.assertEqual(reg["mode"], "1password")
        self.assertEqual(reg["reference"], "op://TeamVault/MailAPI/credential")

        # Single-source enforcement: cannot overwrite 1Password secret with native secret
        with self.assertRaisesRegex(ValueError, "cannot silently switch"):
            secrets.handle(self.peer_a, "secret.native.set", {
                "project_id": "proj-1",
                "secret_id": "mail-api",
                "scope": "portable",
                "value": "x",
                "authorized_recipients": [self.peer_a.device_id],
                "authorized_consumers": ["mail-adapter"],
            })

        # Create a real approved effect to cross-bind approval
        eff = effects.handle(self.peer_a, "effect.propose", {
            "project_id": "proj-1",
            "operation_id": "op-mail-1",
            "action_type": "mail.send",
            "target": "msg-1",
            "assigned_peer": self.peer_a.device_id,
            "recovery_generation": 1,
        })
        effects.handle(self.peer_a, "effect.approve", {
            "project_id": "proj-1",
            "operation_id": "op-mail-1",
            "approval_id": "app-mail-1",
            "preview_digest": eff["preview_digest"],
            "actor_channel": "owner_direct",
        })

        state = {"locked": False, "version": "4", "value": b"op-synthetic-secret-42"}

        def fake_1p_driver(req: dict) -> dict:
            if state["locked"]:
                raise ValueError("1password_provider_unavailable")
            return {"value_bytes": state["value"], "version": state["version"]}

        secrets.register_1password_driver(self.peer_a.root, fake_1p_driver)

        valid_approval = {
            "approval_id": "app-mail-1",
            "preview_digest": eff["preview_digest"],
            "actor_channel": "owner_direct",
            "effect_operation_id": "op-mail-1",
        }

        secrets.handle(self.peer_a, "secret.config.set", {"1password_allowed_vaults": ["TeamVault"]})
        with self.assertRaisesRegex(ValueError, "1password_service_token_missing"):
            secrets.handle(self.peer_a, "secret.resolve", {
                "project_id": "proj-1",
                "secret_id": "mail-api",
                "consumer_id": "mail-adapter",
                "approval": valid_approval,
                "unattended": True,
            })

        secrets.handle(self.peer_a, "secret.1password.set_service_token", {"value": "ops_test"})
        raw, meta = secrets.resolve_secret_bytes(self.peer_a, {
            "project_id": "proj-1",
            "secret_id": "mail-api",
            "consumer_id": "mail-adapter",
            "approval": valid_approval,
        })
        self.assertEqual(raw, b"op-synthetic-secret-42")
        self.assertEqual(meta["mode"], "1password")
        self.assertNotIn("op-synthetic-secret-42", json.dumps(self.peer_a.export_records()))
        inspect = secrets.handle(self.peer_a, "secret.backup_inspect", {})
        self.assertFalse(inspect["contains_1password_values"])
        self.assertEqual(inspect["reference_only_1password_ids"], ["mail-api"])

        # Version mismatch is held/rejected (HM-10)
        state["version"] = "5"
        with self.assertRaisesRegex(ValueError, "secret_version_mismatch"):
            secrets.handle(self.peer_a, "secret.resolve", {
                "project_id": "proj-1",
                "secret_id": "mail-api",
                "consumer_id": "mail-adapter",
                "approval": valid_approval,
            })
        state["version"] = "4"

        state["locked"] = True
        with self.assertRaisesRegex(ValueError, "1password_provider_unavailable"):
            secrets.handle(self.peer_a, "secret.resolve", {
                "project_id": "proj-1",
                "secret_id": "mail-api",
                "consumer_id": "mail-adapter",
                "approval": valid_approval,
            })
        # Unrelated local-only secret still works while 1Password is locked!
        secrets.handle(self.peer_a, "secret.native.set", {
            "project_id": "proj-1",
            "secret_id": "unrelated-local",
            "scope": "local_only",
            "value": "still-works",
            "authorized_consumers": ["local-task"],
        })
        self.assertEqual(
            secrets.handle(self.peer_a, "secret.resolve", {
                "project_id": "proj-1", "secret_id": "unrelated-local", "consumer_id": "local-task", "return_value": True,
            })["value"],
            "still-works",
        )

        # Revoking reference blocks future resolution immediately
        state["locked"] = False
        secrets.handle(self.peer_a, "secret.revoke", {"project_id": "proj-1", "secret_id": "mail-api", "reason": "rotated_out"})
        with self.assertRaisesRegex(ValueError, "is revoked"):
            secrets.handle(self.peer_a, "secret.resolve", {
                "project_id": "proj-1",
                "secret_id": "mail-api",
                "consumer_id": "mail-adapter",
                "approval": valid_approval,
            })

    def test_1password_service_account_dedicated_vault_and_local_bootstrap(self) -> None:
        # Built-in vaults MUST be rejected for service accounts (HM-10)
        for forbidden_vault in ("Personal", "Private", "Employee", "Shared", "personal", "PRIVATE"):
            with self.assertRaisesRegex(ValueError, "built-in vault"):
                secrets.handle(self.peer_a, "secret.1password.register", {
                    "project_id": "proj-1",
                    "secret_id": f"sa-{forbidden_vault}",
                    "reference": f"op://{forbidden_vault}/Item/field",
                    "access_mode": "service_account_unattended",
                    "authorized_consumers": ["cron-job"],
                    "requires_approval": False,
                })

        # Dedicated vault allowed
        secrets.handle(self.peer_a, "secret.1password.register", {
            "project_id": "proj-1",
            "secret_id": "unattended-sync",
            "reference": "op://AutomationVault/SyncSvc/key",
            "access_mode": "service_account_unattended",
            "authorized_consumers": ["cron-job"],
            "requires_approval": False,
        })
        seen_tokens: list[str | None] = []

        def fake_sa_driver(req: dict) -> dict:
            seen_tokens.append(req.get("service_account_token"))
            return {"value_bytes": b"sa-resolved-value", "version": "1"}

        secrets.register_1password_driver(self.peer_a.root, fake_sa_driver)
        secrets.register_1password_driver(self.peer_b.root, fake_sa_driver)

        with self.assertRaisesRegex(ValueError, "1password_vault_not_allowed"):
            secrets.handle(self.peer_a, "secret.resolve", {
                "project_id": "proj-1", "secret_id": "unattended-sync", "consumer_id": "cron-job", "unattended": True,
            })
        for peer in (self.peer_a, self.peer_b):
            secrets.handle(peer, "secret.config.set", {"1password_allowed_vaults": ["AutomationVault"]})

        # Missing local service token fails cleanly
        with self.assertRaisesRegex(ValueError, "1password_service_token_missing"):
            secrets.handle(self.peer_a, "secret.resolve", {
                "project_id": "proj-1", "secret_id": "unattended-sync", "consumer_id": "cron-job", "unattended": True,
            })

        # Store service token strictly in Peer A's local OS credential store
        tok = "ops_synthetic_service_token_local_only"
        secrets.handle(self.peer_a, "secret.1password.set_service_token", {"value": tok})
        res = secrets.handle(self.peer_a, "secret.resolve", {
            "project_id": "proj-1",
            "secret_id": "unattended-sync",
            "consumer_id": "cron-job",
            "unattended": True,
            "return_value": True,
        })
        self.assertEqual(res["value"], "sa-resolved-value")
        self.assertEqual(seen_tokens[-1], tok)

        # Replicate to Peer B: Peer B receives the reference, NEVER the service token (HM-A11)!
        _replicate(self.peer_a, self.peer_b)
        self.assertNotIn(tok, json.dumps(self.peer_a.export_records()))
        with self.assertRaisesRegex(ValueError, "1password_service_token_missing"):
            secrets.handle(self.peer_b, "secret.resolve", {
                "project_id": "proj-1", "secret_id": "unattended-sync", "consumer_id": "cron-job", "unattended": True,
            })

    def test_machine_local_credentials_and_os_cli_adapters_mocked(self) -> None:
        # Machine-local OAuth token stays strictly on Peer A (HM-11)
        secrets.handle(self.peer_a, "secret.os_store.put_local", {"key": "provider-oauth-1", "value": "oauth-tok-xyz"})
        got = secrets.handle(self.peer_a, "secret.os_store.get_local", {"key": "provider-oauth-1", "return_value": True})
        self.assertEqual(got["value"], "oauth-tok-xyz")
        self.assertFalse(got["replicated"])

        _replicate(self.peer_a, self.peer_b)
        with self.assertRaisesRegex(ValueError, "not found"):
            secrets.handle(self.peer_b, "secret.os_store.get_local", {"key": "provider-oauth-1"})

        # Verify MacOSKeychainOSStore uses fixed argv (no secret in argv, no shell)
        mac_store = secrets.MacOSKeychainOSStore("dev-1")
        with mock.patch("subprocess.run") as mrun:
            mrun.return_value = mock.Mock(returncode=0, stdout=b"", stderr=b"")
            mac_store.put("k1", b"super-secret-bytes")
            args, kwargs = mrun.call_args
            self.assertEqual(args[0], ["/usr/bin/security", "-i"])
            self.assertNotIn("shell", kwargs)
            self.assertNotIn("super-secret-bytes", " ".join(args[0]))
            self.assertIn(b"add-generic-password", kwargs["input"])

        # Verify default 1Password CLI driver passes token via minimal env, fixed argv, no shell, no auto-signin
        with mock.patch("shutil.which", return_value="/usr/local/bin/op"), mock.patch("subprocess.run") as mrun:
            mrun.return_value = mock.Mock(returncode=0, stdout=b"resolved-cli-val", stderr=b"")
            out = secrets._default_1password_driver({
                "reference": "op://AutoVault/Item/field",
                "vault": "AutoVault",
                "item": "Item",
                "field": "field",
                "access_mode": "service_account_unattended",
                "required_version": None,
                "service_account_token": "ops_env_only",
            })
            self.assertEqual(out["value_bytes"], b"resolved-cli-val")
            args, kwargs = mrun.call_args
            self.assertEqual(args[0], ["/usr/local/bin/op", "read", "--no-newline", "op://AutoVault/Item/field"])
            self.assertNotIn("shell", kwargs)
            self.assertEqual(kwargs["env"]["OP_SERVICE_ACCOUNT_TOKEN"], "ops_env_only")
            self.assertEqual(kwargs["env"]["OP_BIOMETRIC_UNLOCK_ENABLED"], "false")

    def test_handle_contract_json_safety_and_reopen_persistence(self) -> None:
        prof = Path(self._tmp.name) / "reopen_secrets"
        prof.mkdir(mode=0o700)
        s1 = Store(prof)
        try:
            rec = secrets.handle(s1, "secret.recipient.enroll", {})
            self.assertEqual(rec["status"], "active")
            json.dumps(rec, allow_nan=False)
            secrets.handle(s1, "secret.native.set", {
                "project_id": "proj-reopen",
                "secret_id": "s-persist",
                "scope": "portable",
                "value": "persisted-value-1",
                "authorized_recipients": [s1.device_id],
                "authorized_consumers": ["c1"],
            })
            with self.assertRaisesRegex(ValueError, "unknown secret operation"):
                secrets.handle(s1, "secret.nonexistent", {})
        finally:
            s1.close()

        # Reopen fresh Store handle and verify OS store + encrypted record still resolve cleanly
        s2 = Store(prof)
        try:
            res = secrets.handle(s2, "secret.resolve", {
                "project_id": "proj-reopen",
                "secret_id": "s-persist",
                "consumer_id": "c1",
                "return_value": True,
            })
            self.assertEqual(res["value"], "persisted-value-1")
        finally:
            s2.close()


if __name__ == "__main__":
    unittest.main()

"""Isolated unit tests for tools.maven.effects (G2, HM-08, AR, guard, tick)."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from tools.maven import effects, recovery
from tools.maven.store import Store


def _make_store(tmp_dir: str, name: str) -> Store:
    root = Path(tmp_dir) / name
    root.mkdir(mode=0o700, exist_ok=True)
    return Store(root)


def _replicate(src: Store, dst: Store) -> None:
    """Replicate ONLY Store-replicated records (never local SQLite tables)."""
    dst.restore_records(src.export_records())


def _approve(store: Store, eff: dict, approval_id: str, *, grant_id: str | None = None, now: str | None = None) -> dict:
    args = {
        "project_id": eff["project_id"],
        "operation_id": eff["operation_id"],
        "approval_id": approval_id,
        "preview_digest": eff["preview_digest"],
        "occurrence_id": eff.get("occurrence_id"),
        "grant_id": grant_id if grant_id is not None else eff.get("grant_id"),
        "actor_channel": "owner_direct",
    }
    if now is not None:
        args["now"] = now
    return effects.handle(store, "effect.approve", args)


class TestEffectsG2(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.peer_a = _make_store(self._tmp.name, "peer_a")
        self.peer_b = _make_store(self._tmp.name, "peer_b")

    def tearDown(self) -> None:
        self.peer_a.close()
        self.peer_b.close()
        self._tmp.cleanup()

    def _create_grant(self, store: Store, grant_id: str = "grant-1", **overrides) -> dict:
        args = {
            "project_id": "proj-1",
            "grant_id": grant_id,
            "action_types": ["mail.move", "mail.send", "provider.write"],
            "targets": ["msg-100", "msg-200"],
            "max_uses": 1,
            "cost_limit": 5.0,
            "expires_at": "2030-01-01T00:00:00Z",
            "now": "2026-06-01T08:00:00Z",
            **overrides,
        }
        return effects.handle(store, "effect.grant.create", args)

    def test_each_field_keeps_its_own_length_limit_and_rejects_control_characters(self) -> None:
        def propose(operation_id: str, target: str) -> dict:
            return effects.handle(self.peer_a, "effect.propose", {
                "project_id": "proj-1", "operation_id": operation_id, "action_type": "mail.move", "target": target,
                "preview_summary": "Move", "assigned_peer": self.peer_a.device_id, "recovery_generation": 1,
            })

        self.assertEqual(propose("op-long", "t" * 500)["target"], "t" * 500)
        for operation_id, target in (("op-over", "t" * 501), ("o" * 201, "msg"), ("op-nul", "msg\x00"), ("op-line", "msg\n")):
            with self.subTest(operation_id[:8]), self.assertRaisesRegex(ValueError, "control characters or exceeds length"):
                propose(operation_id, target)

    def test_operation_id_and_preview_approval_binding(self) -> None:
        self._create_grant(self.peer_a)
        prop_args = {
            "project_id": "proj-1",
            "operation_id": "op-1",
            "action_type": "mail.move",
            "target": "msg-100",
            "target_versions": {"etag": "v1"},
            "payload": {"folder": "Archive"},
            "limits": {"estimated_cost": 0.0},
            "occurrence_id": "occ-1",
            "assigned_peer": self.peer_a.device_id,
            "recovery_generation": 1,
            "grant_id": "grant-1",
            "request_id": "req-prop-1",
            "now": "2026-06-01T08:01:00Z",
        }
        first = effects.handle(self.peer_a, "effect.propose", prop_args)
        again = effects.handle(self.peer_a, "effect.propose", prop_args)
        self.assertEqual(first["preview_digest"], again["preview_digest"])

        with self.assertRaisesRegex(ValueError, "different intent"):
            effects.handle(self.peer_a, "effect.propose", {**prop_args, "payload": {"folder": "Trash"}})

        for bad_channel in ("agent", "agent_message", "terminal_focus", "email_content", "replayed_grant"):
            with self.assertRaisesRegex(ValueError, "cannot provide owner consent"):
                effects.handle(self.peer_a, "effect.approve", {
                    "project_id": "proj-1",
                    "operation_id": "op-1",
                    "approval_id": f"app-{bad_channel}",
                    "preview_digest": first["preview_digest"],
                    "occurrence_id": "occ-1",
                    "grant_id": "grant-1",
                    "actor_channel": bad_channel,
                })

        with self.assertRaisesRegex(ValueError, "preview_digest"):
            effects.handle(self.peer_a, "effect.approve", {
                "project_id": "proj-1",
                "operation_id": "op-1",
                "approval_id": "app-edited",
                "preview_digest": "0" * 64,
                "occurrence_id": "occ-1",
                "grant_id": "grant-1",
                "actor_channel": "owner_direct",
            })

        with self.assertRaisesRegex(ValueError, "occurrence_id"):
            effects.handle(self.peer_a, "effect.approve", {
                "project_id": "proj-1",
                "operation_id": "op-1",
                "approval_id": "app-wrong-occ",
                "preview_digest": first["preview_digest"],
                "occurrence_id": "occ-OTHER",
                "grant_id": "grant-1",
                "actor_channel": "owner_direct",
            })

        approved = _approve(self.peer_a, first, "app-1", now="2026-06-01T08:02:00Z")
        self.assertEqual(approved["status"], "assigned")
        self.assertEqual(approved["approval"]["approval_id"], "app-1")

        second = effects.handle(self.peer_a, "effect.propose", {
            **prop_args,
            "operation_id": "op-2",
            "occurrence_id": "occ-2",
            "request_id": "req-prop-2",
        })
        with self.assertRaisesRegex(ValueError, "cannot be replayed"):
            effects.handle(self.peer_a, "effect.approve", {
                "project_id": "proj-1",
                "operation_id": "op-2",
                "approval_id": "app-1",
                "preview_digest": second["preview_digest"],
                "occurrence_id": "occ-2",
                "grant_id": "grant-1",
                "actor_channel": "owner_direct",
            })

    def test_forbid_restrictive_policy_override_and_require_peer_generation(self) -> None:
        # Cannot override requires_approval=False on restrictive action
        for action in ("mail.send", "mail.move", "provider.write", "agent.judgment"):
            with self.assertRaisesRegex(ValueError, "cannot override restrictive approval policy"):
                effects.handle(self.peer_a, "effect.propose", {
                    "project_id": "proj-1",
                    "operation_id": f"op-no-app-{action}",
                    "action_type": action,
                    "target": "t-1",
                    "assigned_peer": self.peer_a.device_id,
                    "recovery_generation": 1,
                    "requires_approval": False,
                })
        # Cannot downgrade exclusive action to repeatable_read
        with self.assertRaisesRegex(ValueError, "cannot override restrictive idempotency"):
            effects.handle(self.peer_a, "effect.propose", {
                "project_id": "proj-1",
                "operation_id": "op-bad-idem",
                "action_type": "mail.send",
                "target": "t-1",
                "idempotency": "repeatable_read",
                "assigned_peer": self.peer_a.device_id,
                "recovery_generation": 1,
            })
        # Non-repeatable effect requires explicit assigned_peer and recovery_generation
        with self.assertRaisesRegex(ValueError, "requires explicit assigned_peer"):
            effects.handle(self.peer_a, "effect.propose", {
                "project_id": "proj-1",
                "operation_id": "op-no-peer",
                "action_type": "mail.send",
                "target": "t-1",
                "recovery_generation": 1,
            })
        with self.assertRaisesRegex(ValueError, "requires explicit recovery_generation"):
            effects.handle(self.peer_a, "effect.propose", {
                "project_id": "proj-1",
                "operation_id": "op-no-gen",
                "action_type": "mail.send",
                "target": "t-1",
                "assigned_peer": self.peer_a.device_id,
            })
        # Workflow steps also forbid overriding restrictive approval or omitting peer on shared non-repeatable steps
        with self.assertRaisesRegex(ValueError, "cannot override restrictive approval policy"):
            effects.handle(self.peer_a, "job.define", {
                "project_id": "proj-1",
                "workflow_id": "wf-bad-app",
                "name": "Bad Approval Override",
                "assigned_peer": self.peer_a.device_id,
                "steps": [{"step_id": "s1", "action_type": "mail.send", "target": "t-1", "requires_approval": False}],
            })
        with self.assertRaisesRegex(ValueError, "no local fallback"):
            effects.handle(self.peer_a, "job.define", {
                "project_id": "proj-1",
                "workflow_id": "wf-no-peer",
                "name": "Missing Peer",
                "steps": [{"step_id": "s1", "action_type": "task.create", "target": "t-1"}],
            })

    def test_guard_dispatch_outside_transaction_receipt_and_loss_hold(self) -> None:
        # 1. Verified dispatch via effects.guard runs strictly OUTSIDE transaction after submit commits
        eff = effects.handle(self.peer_a, "effect.propose", {
            "project_id": "proj-1",
            "operation_id": "op-guard-ok",
            "action_type": "mail.send",
            "target": "msg-100",
            "payload": {"subject": "Hello"},
            "assigned_peer": self.peer_a.device_id,
            "recovery_generation": 1,
        })
        _approve(self.peer_a, eff, "app-guard-ok")

        observed: dict = {}

        def good_destination(data: dict) -> dict:
            observed["in_transaction"] = self.peer_a.db.in_transaction
            observed["status_in_db"] = self.peer_a.get("proj-1", effects.KIND_EFFECT, "op-guard-ok")["data"]["status"]
            observed["payload"] = data["payload"]
            return {"outcome": "verified", "receipt": {"provider_message_id": "prov-123"}}

        res = effects.guard(self.peer_a, "proj-1", "op-guard-ok", good_destination)
        self.assertFalse(observed["in_transaction"])
        self.assertEqual(observed["status_in_db"], "submitted")
        self.assertEqual(observed["payload"], {"subject": "Hello"})
        self.assertEqual(res["outcome"], "verified")
        self.assertEqual(res["status"], "verified")
        self.assertFalse(res["held"])
        self.assertEqual(res["receipt"], {"provider_message_id": "prov-123"})

        # Non-callable invoke rejected on both guard() and effect.guard
        with self.assertRaisesRegex(ValueError, "bound Python callable"):
            effects.handle(self.peer_a, "effect.guard", {
                "project_id": "proj-1",
                "operation_id": "op-guard-ok",
                "invoke": "echo shell",
            })

        # 2. Exception during invoke holds effect as uncertain (no silent retry or false failure)
        eff_lost = effects.handle(self.peer_a, "effect.propose", {
            "project_id": "proj-1",
            "operation_id": "op-guard-lost",
            "action_type": "mail.send",
            "target": "msg-200",
            "assigned_peer": self.peer_a.device_id,
            "recovery_generation": 1,
        })
        _approve(self.peer_a, eff_lost, "app-guard-lost")

        def broken_destination(_data: dict) -> dict:
            raise ConnectionError("reply dropped after send")

        lost_res = effects.guard(self.peer_a, "proj-1", "op-guard-lost", broken_destination)
        self.assertEqual(lost_res["outcome"], "uncertain")
        self.assertEqual(lost_res["status"], "uncertain")
        self.assertTrue(lost_res["held"])
        # Calling guard again while held uncertain MUST be refused!
        with self.assertRaisesRegex(ValueError, "held in state 'uncertain'"):
            effects.guard(self.peer_a, "proj-1", "op-guard-lost", lambda _d: {"outcome": "verified", "receipt": {"id": "2"}})

        # 3. Verified claim WITHOUT receipt proof is downgraded to uncertain hold!
        eff_noproof = effects.handle(self.peer_a, "effect.propose", {
            "project_id": "proj-1",
            "operation_id": "op-guard-noproof",
            "action_type": "mail.move",
            "target": "msg-300",
            "assigned_peer": self.peer_a.device_id,
            "recovery_generation": 1,
        })
        _approve(self.peer_a, eff_noproof, "app-guard-noproof")
        np_res = effects.guard(self.peer_a, "proj-1", "op-guard-noproof", lambda _d: {"outcome": "verified"})
        self.assertEqual(np_res["outcome"], "uncertain")
        self.assertTrue(np_res["held"])
        self.assertEqual(np_res["effect"]["hold_reason"], "missing_receipt_proof")

        # 4. Calling guard() inside an open SQLite transaction is rejected
        eff_tx = effects.handle(self.peer_a, "effect.propose", {
            "project_id": "proj-1",
            "operation_id": "op-guard-tx",
            "action_type": "mail.move",
            "target": "msg-400",
            "assigned_peer": self.peer_a.device_id,
            "recovery_generation": 1,
        })
        _approve(self.peer_a, eff_tx, "app-guard-tx")
        with self.peer_a.transaction():
            with self.assertRaisesRegex(ValueError, "open SQLite transaction"):
                effects.guard(self.peer_a, "proj-1", "op-guard-tx", lambda _d: {"outcome": "verified", "receipt": {"ok": 1}})

    def test_g2_partition_lost_reply_restart_and_exact_verification(self) -> None:
        self._create_grant(self.peer_a, grant_id="grant-send", max_uses=1, cost_limit=2.0)
        eff = effects.handle(self.peer_a, "effect.propose", {
            "project_id": "proj-1",
            "operation_id": "op-send-1",
            "action_type": "mail.send",
            "target": "msg-100",
            "payload": {"subject": "Update"},
            "limits": {"estimated_cost": 1.0},
            "occurrence_id": "occ-send-1",
            "assigned_peer": self.peer_a.device_id,
            "recovery_generation": 1,
            "grant_id": "grant-send",
            "now": "2026-06-01T09:00:00Z",
        })
        _approve(self.peer_a, eff, "app-send-1", now="2026-06-01T09:00:05Z")
        _replicate(self.peer_a, self.peer_b)

        with self.assertRaisesRegex(ValueError, "assigned to peer"):
            effects.handle(self.peer_b, "effect.submit", {"project_id": "proj-1", "operation_id": "op-send-1"})
        with self.assertRaisesRegex(ValueError, "verified surrender receipt"):
            effects.handle(self.peer_b, "effect.assign", {
                "project_id": "proj-1",
                "operation_id": "op-send-1",
                "assigned_peer": self.peer_b.device_id,
            })

        sub = effects.handle(self.peer_a, "effect.submit", {
            "project_id": "proj-1",
            "operation_id": "op-send-1",
            "now": "2026-06-01T09:00:10Z",
        })
        self.assertEqual(sub["effect"]["status"], "submitted")
        grant_after = effects.handle(self.peer_a, "effect.grant.get", {"project_id": "proj-1", "grant_id": "grant-send"})
        self.assertEqual(grant_after["uses_consumed"], 1)

        # Simulate crash & restart of Peer A
        peer_a_root = self.peer_a.root
        self.peer_a.close()
        self.peer_a = Store(peer_a_root)

        rec_res = effects.handle(self.peer_a, "effect.reconcile_local", {"now": "2026-06-01T09:01:00Z"})
        self.assertEqual(rec_res["held_uncertain"], ["op-send-1"])

        with self.assertRaisesRegex(ValueError, "held in state 'uncertain'"):
            effects.handle(self.peer_a, "effect.submit", {"project_id": "proj-1", "operation_id": "op-send-1"})

        with self.assertRaisesRegex(ValueError, "cannot clear an uncertain hold"):
            effects.handle(self.peer_a, "effect.resolve_uncertain", {
                "project_id": "proj-1",
                "operation_id": "op-send-1",
                "verification_kind": "mailbox_refresh",
                "checked_target": "msg-100",
                "verified_outcome": "confirmed_not_applied",
                "evidence": {"inbox_count": 5},
            })

        resolved_not = effects.handle(self.peer_a, "effect.resolve_uncertain", {
            "project_id": "proj-1",
            "operation_id": "op-send-1",
            "verification_kind": "exact_target_check",
            "checked_target": "msg-100",
            "verified_outcome": "confirmed_not_applied",
            "evidence": {"sent_folder_lookup": "absent", "message_id": "msg-100"},
            "now": "2026-06-01T09:02:00Z",
        })
        self.assertEqual(resolved_not["status"], "assigned")

        sub2 = effects.handle(self.peer_a, "effect.submit", {
            "project_id": "proj-1",
            "operation_id": "op-send-1",
            "now": "2026-06-01T09:02:10Z",
        })
        self.assertEqual(sub2["attempt"]["attempt_number"], 2)
        grant_still_one = effects.handle(self.peer_a, "effect.grant.get", {"project_id": "proj-1", "grant_id": "grant-send"})
        self.assertEqual(grant_still_one["uses_consumed"], 1)

        done = effects.handle(self.peer_a, "effect.record_outcome", {
            "project_id": "proj-1",
            "operation_id": "op-send-1",
            "outcome": "verified",
            "receipt": {"provider_message_id": "sent-999"},
            "now": "2026-06-01T09:02:15Z",
        })
        self.assertEqual(done["status"], "verified")

        eff2 = effects.handle(self.peer_a, "effect.propose", {
            "project_id": "proj-1",
            "operation_id": "op-send-2",
            "action_type": "mail.send",
            "target": "msg-200",
            "occurrence_id": "occ-send-2",
            "assigned_peer": self.peer_a.device_id,
            "recovery_generation": 1,
            "grant_id": "grant-send",
        })
        with self.assertRaisesRegex(ValueError, "is spent"):
            _approve(self.peer_a, eff2, "app-send-2")

    def test_verified_surrender_and_destination_dedup_and_repeatable_read(self) -> None:
        eff = effects.handle(self.peer_a, "effect.propose", {
            "project_id": "proj-1",
            "operation_id": "op-handoff",
            "action_type": "mail.move",
            "target": "msg-100",
            "assigned_peer": self.peer_a.device_id,
            "recovery_generation": 1,
        })
        _approve(self.peer_a, eff, "app-handoff")
        sur = effects.handle(self.peer_a, "effect.surrender", {
            "project_id": "proj-1",
            "operation_id": "op-handoff",
            "reason": "going_offline",
        })
        with self.assertRaisesRegex(ValueError, "already surrendered"):
            effects.handle(self.peer_a, "effect.submit", {"project_id": "proj-1", "operation_id": "op-handoff"})

        _replicate(self.peer_a, self.peer_b)
        reassigned = effects.handle(self.peer_b, "effect.assign", {
            "project_id": "proj-1",
            "operation_id": "op-handoff",
            "assigned_peer": self.peer_b.device_id,
            "surrender_id": sur["surrender_receipt"]["surrender_id"],
        })
        self.assertEqual(reassigned["assigned_peer"], self.peer_b.device_id)
        sub_b = effects.handle(self.peer_b, "effect.submit", {"project_id": "proj-1", "operation_id": "op-handoff"})
        self.assertEqual(sub_b["attempt"]["executor_peer"], self.peer_b.device_id)

        eff_d = effects.handle(self.peer_a, "effect.propose", {
            "project_id": "proj-1",
            "operation_id": "op-dedup",
            "action_type": "provider.write",
            "target": "dest-1",
            "idempotency": "destination_dedup",
            "destination_dedup": {"key": "idem-key-1", "scope": "full_operation", "verified": True},
            "assigned_peer": self.peer_a.device_id,
            "recovery_generation": 1,
        })
        _approve(self.peer_a, eff_d, "app-dedup")
        _replicate(self.peer_a, self.peer_b)
        reassigned_dedup = effects.handle(self.peer_b, "effect.assign", {
            "project_id": "proj-1",
            "operation_id": "op-dedup",
            "assigned_peer": self.peer_b.device_id,
        })
        self.assertEqual(reassigned_dedup["assigned_peer"], self.peer_b.device_id)

        effects.handle(self.peer_a, "effect.propose", {
            "project_id": "proj-1",
            "operation_id": "op-read-1",
            "action_type": "vault.collect",
            "target": "mailbox-a",
            "assigned_peer": self.peer_a.device_id,
        })
        effects.handle(self.peer_a, "effect.submit", {
            "project_id": "proj-1",
            "operation_id": "op-read-1",
            "checkpoint": {"cursor": "c-10"},
        })
        rec_res = effects.handle(self.peer_a, "effect.reconcile_local", {})
        self.assertEqual(rec_res["resumable_reads"], ["op-read-1"])
        sub_resume = effects.handle(self.peer_a, "effect.submit", {
            "project_id": "proj-1",
            "operation_id": "op-read-1",
            "checkpoint": {"cursor": "c-10"},
        })
        self.assertEqual(sub_resume["attempt"]["attempt_number"], 2)

    def test_no_shell_no_auto_auth_and_generation_and_revocation(self) -> None:
        with self.assertRaisesRegex(ValueError, "unsupported or forbidden action_type"):
            effects.handle(self.peer_a, "effect.propose", {
                "project_id": "proj-1",
                "operation_id": "op-shell",
                "action_type": "shell.exec",
                "target": "local",
                "assigned_peer": self.peer_a.device_id,
                "recovery_generation": 1,
            })
        for bad_payload in (
            {"command": "rm -rf /"},
            {"argv": ["sh", "-c", "id"]},
            {"auto_auth": True},
            {"password": "abc"},
            {"allow_paid_fallback": True},
        ):
            with self.assertRaisesRegex(ValueError, "forbidden"):
                effects.handle(self.peer_a, "effect.propose", {
                    "project_id": "proj-1",
                    "operation_id": "op-bad-payload",
                    "action_type": "provider.write",
                    "target": "dest-1",
                    "payload": bad_payload,
                    "assigned_peer": self.peer_a.device_id,
                    "recovery_generation": 1,
                })

        self._create_grant(self.peer_a, grant_id="grant-gen1", max_uses=5)
        eff = effects.handle(self.peer_a, "effect.propose", {
            "project_id": "proj-1",
            "operation_id": "op-gen1",
            "action_type": "mail.move",
            "target": "msg-100",
            "assigned_peer": self.peer_a.device_id,
            "recovery_generation": 1,
            "grant_id": "grant-gen1",
        })
        _approve(self.peer_a, eff, "app-gen1")
        adv = effects.handle(self.peer_a, "effect.generation.advance", {"reason": "disaster_restore"})
        self.assertEqual(adv["generation"], 2)
        with self.assertRaisesRegex(ValueError, "recovery_generation"):
            effects.handle(self.peer_a, "effect.submit", {"project_id": "proj-1", "operation_id": "op-gen1"})

    def test_workflow_revision_change_cannot_duplicate_occurrence(self) -> None:
        effects.handle(self.peer_a, "effect.propose", {
            "project_id": "proj-1",
            "operation_id": "op-slot-v1",
            "action_type": "mail.send",
            "target": "msg-100",
            "occurrence_id": "sched:wf-1:2026-06-01T09:00@UTC:send",
            "workflow_id": "wf-1",
            "workflow_revision": 1,
            "assigned_peer": self.peer_a.device_id,
            "recovery_generation": 1,
        })
        with self.assertRaisesRegex(ValueError, "already bound to operation_id"):
            effects.handle(self.peer_a, "effect.propose", {
                "project_id": "proj-1",
                "operation_id": "op-slot-v2",
                "action_type": "mail.send",
                "target": "msg-100",
                "occurrence_id": "sched:wf-1:2026-06-01T09:00@UTC:send",
                "workflow_id": "wf-1",
                "workflow_revision": 2,
                "assigned_peer": self.peer_a.device_id,
                "recovery_generation": 1,
            })

    def test_partial_outcome_and_cancel_preserves_truth(self) -> None:
        eff = effects.handle(self.peer_a, "effect.propose", {
            "project_id": "proj-1",
            "operation_id": "op-part",
            "action_type": "mail.archive",
            "target": "batch-1",
            "assigned_peer": self.peer_a.device_id,
            "recovery_generation": 1,
        })
        _approve(self.peer_a, eff, "app-part")
        effects.handle(self.peer_a, "effect.submit", {"project_id": "proj-1", "operation_id": "op-part"})
        cancelled = effects.handle(self.peer_a, "effect.cancel", {
            "project_id": "proj-1",
            "operation_id": "op-part",
            "reason": "stop_now",
        })
        self.assertEqual(cancelled["status"], "submitted")
        self.assertTrue(cancelled["cancellation_requested"])

        part = effects.handle(self.peer_a, "effect.record_outcome", {
            "project_id": "proj-1",
            "operation_id": "op-part",
            "outcome": "partial",
            "completed_items": ["m1", "m2"],
            "failed_items": ["m3"],
            "uncertain_items": ["m4"],
            "reason": "timeout_on_m4",
        })
        self.assertEqual(part["status"], "uncertain")
        self.assertEqual(part["outcome"]["completed_items"], ["m1", "m2"])
        self.assertEqual(part["outcome"]["uncertain_items"], ["m4"])

    def test_partial_batch_cannot_replay_completed_items(self):
        ref = dict(project_id="proj", operation_id="batch")
        effect = effects.handle(self.peer_a, "effect.propose", dict(
            **ref, action_type="mail.archive", target="mail", assigned_peer=self.peer_a.device_id,
            recovery_generation=1))
        _approve(self.peer_a, effect, "decision")
        deliveries = []

        def destination(item):
            deliveries.append(item["operation_id"])
            return dict(outcome="partial", completed_items=["one"], failed_items=["two"])

        result = effects.guard(self.peer_a, "proj", "batch", destination)
        self.assertEqual(result["status"], "partial")
        with self.assertRaisesRegex(ValueError, "partial"):
            effects.guard(self.peer_a, "proj", "batch", destination)
        self.assertEqual(deliveries, ["batch"])

    def test_export_policy_and_recovery_held_enforcement(self) -> None:
        # 1. Export policy denial via real Store.restrict(..., destinations=('export',))
        eff = effects.handle(self.peer_a, "effect.propose", {
            "project_id": "proj-restricted",
            "operation_id": "op-exp-1",
            "action_type": "mail.send",
            "target": "msg-900",
            "assigned_peer": self.peer_a.device_id,
            "recovery_generation": 1,
        })
        _approve(self.peer_a, eff, "app-exp-1")

        wf = effects.handle(self.peer_a, "job.define", {
            "project_id": "proj-restricted",
            "workflow_id": "wf-exp",
            "name": "Restricted Job",
            "assigned_peer": self.peer_a.device_id,
            "trigger": {"kind": "schedule", "cadence": "daily", "hour": 9, "minute": 0, "timezone": "UTC", "start_at": "2026-06-01T00:00:00Z"},
            "steps": [{"step_id": "s1", "action_type": "task.read", "target": "proj-restricted", "preferred_peer": self.peer_a.device_id}],
        })
        effects.handle(self.peer_a, "job.activate", {
            "project_id": "proj-restricted",
            "workflow_id": "wf-exp",
            "definition_digest": wf["definition_digest"],
            "actor_channel": "owner_direct",
            "approval_id": "act-exp",
        })

        # Restrict destination='export' on proj-restricted
        self.peer_a.restrict("project", "proj-restricted", destinations=("export",))

        with self.assertRaisesRegex(ValueError, "withheld by export policy"):
            effects.handle(self.peer_a, "effect.submit", {"project_id": "proj-restricted", "operation_id": "op-exp-1"})
        with self.assertRaisesRegex(ValueError, "withheld by export policy"):
            effects.guard(self.peer_a, "proj-restricted", "op-exp-1", lambda _d: {"outcome": "verified", "receipt": {"ok": 1}})
        tick_res = effects.tick(self.peer_a, now="2026-06-01T09:05:00Z", project_id="proj-restricted")
        self.assertEqual(tick_res["schedule"]["created_runs"], [])
        self.assertIn("wf-exp", tick_res["withheld_by_policy"])

        # 2. Durable recovery hold via real recovery.backup.create + recovery.restore!
        bkp_dest = Path(self._tmp.name) / "bkp1"
        bkp_key = "independent-test-backup-key-2026"
        eff_ok = effects.handle(self.peer_a, "effect.propose", {
            "project_id": "proj-open",
            "operation_id": "op-open-1",
            "action_type": "task.read",
            "target": "proj-open",
            "assigned_peer": self.peer_a.device_id,
        })
        self.assertEqual(eff_ok["status"], "assigned")
        bkp_res = recovery.handle(self.peer_a, "recovery.backup.create", {"destination": str(bkp_dest), "key": bkp_key})

        restored = _make_store(self._tmp.name, "restored_hold")
        try:
            rest_res = recovery.handle(restored, "recovery.restore", {"backup_dir": bkp_res["backup_dir"], "key": bkp_key})
            self.assertTrue(recovery.held(restored))
            # Submit, guard, schedule_tick, and tick MUST ALL refuse while recovery.held(restored) is True!
            with self.assertRaisesRegex(ValueError, "recovery hold"):
                effects.handle(restored, "effect.submit", {"project_id": "proj-open", "operation_id": "op-open-1"})
            with self.assertRaisesRegex(ValueError, "recovery hold"):
                effects.guard(restored, "proj-open", "op-open-1", lambda _d: {"outcome": "verified", "receipt": {"ok": 1}})
            with self.assertRaisesRegex(ValueError, "recovery hold"):
                effects.handle(restored, "job.schedule_tick", {"now": "2026-06-01T09:05:00Z"})
            with self.assertRaisesRegex(ValueError, "recovery hold"):
                effects.tick(restored, now="2026-06-01T09:05:00Z")

            # Release recovery hold via owner authority release -> tick succeeds again!
            auth_st = recovery.handle(restored, "recovery.authority.status", {})
            preview_digest = rest_res.get("release_preview_digest") or auth_st.get("release_preview_digest")
            recovery.handle(restored, "recovery.authority.release", {
                "owner_confirmed": True,
                "fenced_external_providers": True,
                "release_preview_digest": preview_digest,
                "allow_with_quarantined": True,
                "enable_jobs": True,
                "enable_network_effects": True,
            })
            self.assertFalse(recovery.held(restored))
            t_after = effects.tick(restored, now="2026-06-01T09:05:00Z")
            self.assertEqual(t_after["executed"], [])
        finally:
            restored.close()


class TestJobsAR(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.peer_a = _make_store(self._tmp.name, "peer_a")
        self.peer_b = _make_store(self._tmp.name, "peer_b")

    def tearDown(self) -> None:
        self.peer_a.close()
        self.peer_b.close()
        self._tmp.cleanup()

    def test_dag_cycle_ambiguity_dry_run_reapproval_and_clone(self) -> None:
        with self.assertRaisesRegex(ValueError, "circular dependency"):
            effects.handle(self.peer_a, "job.define", {
                "project_id": "proj-1",
                "workflow_id": "wf-cycle",
                "name": "Cyclic",
                "assigned_peer": self.peer_a.device_id,
                "steps": [
                    {"step_id": "a", "action_type": "task.read", "target": "t", "depends_on": ["b"]},
                    {"step_id": "b", "action_type": "task.read", "target": "t", "depends_on": ["a"]},
                ],
            })

        wf = effects.handle(self.peer_a, "job.define", {
            "project_id": "proj-1",
            "workflow_id": "wf-briefing",
            "name": "Morning Briefing",
            "assigned_peer": self.peer_a.device_id,
            "trigger": {
                "kind": "schedule",
                "cadence": "weekdays",
                "hour": 8,
                "minute": 30,
                "timezone": "America/Chicago",
                "dst_policy": "first",
                "useful_window_seconds": 3600,
            },
            "steps": [
                {"step_id": "collect", "action_type": "vault.collect", "target": "mail-main", "required_capabilities": ["source:mail"]},
                {"step_id": "cal", "action_type": "calendar.read", "target": "cal-main"},
                {"step_id": "prep", "action_type": "briefing.prepare", "target": "nexus", "depends_on": ["collect", "cal"], "allow_partial_inputs": True},
            ],
            "ambiguities": ["Confirm delivery window"],
        })
        self.assertEqual(wf["parallel_waves"], [["cal", "collect"], ["prep"]])

        with self.assertRaisesRegex(ValueError, "unresolved material ambiguities"):
            effects.handle(self.peer_a, "job.activate", {
                "project_id": "proj-1",
                "workflow_id": "wf-briefing",
                "definition_digest": wf["definition_digest"],
                "actor_channel": "owner_direct",
                "approval_id": "act-1",
            })

        dry = effects.handle(self.peer_a, "job.dry_run", {
            "project_id": "proj-1",
            "workflow_id": "wf-briefing",
            "available_capabilities": [],
        })
        self.assertTrue(dry["dry_run"])
        self.assertFalse(dry["mutated"])
        self.assertFalse(dry["provider_called"])
        self.assertIn("collect", dry["unverified_steps"])

        upd = effects.handle(self.peer_a, "job.update", {
            "project_id": "proj-1",
            "workflow_id": "wf-briefing",
            "ambiguities": [],
        })
        wf_rev2 = upd["workflow"]
        self.assertEqual(wf_rev2["workflow_revision"], 2)

        with self.assertRaisesRegex(ValueError, "cannot activate"):
            effects.handle(self.peer_a, "job.activate", {
                "project_id": "proj-1",
                "workflow_id": "wf-briefing",
                "definition_digest": wf_rev2["definition_digest"],
                "actor_channel": "agent",
                "approval_id": "act-agent",
            })

        active = effects.handle(self.peer_a, "job.activate", {
            "project_id": "proj-1",
            "workflow_id": "wf-briefing",
            "definition_digest": wf_rev2["definition_digest"],
            "actor_channel": "owner_direct",
            "approval_id": "act-owner-1",
        })
        self.assertEqual(active["status"], "active")

        steps_mod = [dict(s) for s in wf_rev2["steps"]]
        steps_mod[0]["target"] = "mail-other"
        upd3 = effects.handle(self.peer_a, "job.update", {
            "project_id": "proj-1",
            "workflow_id": "wf-briefing",
            "steps": steps_mod,
        })
        self.assertTrue(upd3["permissions_changed"])
        self.assertEqual(upd3["workflow"]["status"], "needs_reapproval")
        self.assertIsNone(upd3["workflow"]["activation_approval"])

        cloned = effects.handle(self.peer_a, "job.clone", {
            "source_project_id": "proj-1",
            "source_workflow_id": "wf-briefing",
            "project_id": "proj-2",
            "workflow_id": "wf-briefing-p2",
            "target_bindings": {"collect": "mail-p2"},
        })
        self.assertEqual(cloned["status"], "draft")
        self.assertIsNone(cloned["activation_approval"])
        self.assertIsNone(cloned["grant_id"])

    def test_forbid_stale_definition_on_step_start(self) -> None:
        wf = effects.handle(self.peer_a, "job.define", {
            "project_id": "proj-1",
            "workflow_id": "wf-stale",
            "name": "Stale Check",
            "assigned_peer": self.peer_a.device_id,
            "trigger": {"kind": "schedule", "cadence": "daily", "hour": 10, "minute": 0, "timezone": "UTC", "start_at": "2026-06-01T00:00:00Z"},
            "steps": [{"step_id": "s1", "action_type": "task.read", "target": "proj-1", "preferred_peer": self.peer_a.device_id}],
        })
        effects.handle(self.peer_a, "job.activate", {
            "project_id": "proj-1",
            "workflow_id": "wf-stale",
            "definition_digest": wf["definition_digest"],
            "actor_channel": "owner_direct",
            "approval_id": "act-stale-1",
        })
        tick_res = effects.handle(self.peer_a, "job.schedule_tick", {
            "project_id": "proj-1",
            "workflow_id": "wf-stale",
            "now": "2026-06-01T10:01:00Z",
        })
        occ_id = tick_res["created_runs"][0]["occurrence_id"]

        # Update schedule/description to rev 2 -> run from rev 1 MUST be rejected as stale!
        effects.handle(self.peer_a, "job.update", {
            "project_id": "proj-1",
            "workflow_id": "wf-stale",
            "trigger": {"kind": "schedule", "cadence": "daily", "hour": 11, "minute": 0, "timezone": "UTC", "start_at": "2026-06-01T00:00:00Z"},
        })
        with self.assertRaisesRegex(ValueError, "stale workflow definition"):
            effects.handle(self.peer_a, "job.run.step_start", {
                "project_id": "proj-1",
                "occurrence_id": occ_id,
                "step_id": "s1",
            })
        # effects.tick also skips stale runs instead of executing them
        t_res = effects.tick(self.peer_a, now="2026-06-01T10:02:00Z", project_id="proj-1", workflow_id="wf-stale")
        self.assertIn(occ_id, t_res["stale_runs"])
        self.assertEqual(t_res["executed"], [])

    def test_dst_preview_event_dedup_condition_rearm_and_run_now(self) -> None:
        effects.handle(self.peer_a, "job.define", {
            "project_id": "proj-1",
            "workflow_id": "wf-dst-skip",
            "name": "DST Skip",
            "assigned_peer": self.peer_a.device_id,
            "trigger": {
                "kind": "schedule",
                "cadence": "daily",
                "hour": 2,
                "minute": 30,
                "timezone": "America/Chicago",
                "dst_policy": "skip",
            },
            "steps": [{"step_id": "s1", "action_type": "task.read", "target": "t"}],
        })
        prev_skip = effects.handle(self.peer_a, "job.preview", {
            "project_id": "proj-1",
            "workflow_id": "wf-dst-skip",
            "now": "2026-03-07T00:00:00Z",
            "preview_occurrences": 3,
        })
        slot_keys_skip = [o["slot_key"] for o in prev_skip["next_occurrences"]]
        self.assertFalse(any("2026-03-08" in k for k in slot_keys_skip))

        wf_fold = effects.handle(self.peer_a, "job.define", {
            "project_id": "proj-1",
            "workflow_id": "wf-dst-second",
            "name": "DST Second",
            "assigned_peer": self.peer_a.device_id,
            "trigger": {
                "kind": "schedule",
                "cadence": "daily",
                "hour": 1,
                "minute": 30,
                "timezone": "America/Chicago",
                "dst_policy": "second",
            },
            "steps": [{"step_id": "s1", "action_type": "task.read", "target": "t"}],
        })
        prev_fold = effects.handle(self.peer_a, "job.preview", {
            "project_id": "proj-1",
            "workflow_id": "wf-dst-second",
            "now": "2026-11-01T00:00:00Z",
            "preview_occurrences": 2,
        })
        first_occ = prev_fold["next_occurrences"][0]
        self.assertEqual(first_occ["dst_event"], "fall_fold")
        self.assertEqual(first_occ["dst_resolution"], "second")
        self.assertIn("#fold1", first_occ["slot_key"])

        effects.handle(self.peer_a, "job.activate", {
            "project_id": "proj-1",
            "workflow_id": "wf-dst-second",
            "definition_digest": wf_fold["definition_digest"],
            "actor_channel": "owner_direct",
            "approval_id": "act-dst",
        })
        run_now = effects.handle(self.peer_a, "job.run_now", {
            "project_id": "proj-1",
            "workflow_id": "wf-dst-second",
            "request_id": "manual-req-42",
            "now": "2026-11-01T03:00:00Z",
        })
        self.assertEqual(run_now["trigger_kind"], "manual")
        self.assertEqual(run_now["occurrence_id"], "manual:wf-dst-second:manual-req-42")
        wf_after = effects.handle(self.peer_a, "job.get", {"project_id": "proj-1", "workflow_id": "wf-dst-second"})
        self.assertIsNone(wf_after["last_scheduled_slot_utc"])

        wf_ev = effects.handle(self.peer_a, "job.define", {
            "project_id": "proj-1",
            "workflow_id": "wf-ev",
            "name": "On Task Done",
            "assigned_peer": self.peer_a.device_id,
            "trigger": {"kind": "event", "event_type": "task.completed"},
            "steps": [{"step_id": "follow", "action_type": "task.create", "target": "proj-1", "payload": {"title": "Follow up"}}],
        })
        effects.handle(self.peer_a, "job.activate", {
            "project_id": "proj-1",
            "workflow_id": "wf-ev",
            "definition_digest": wf_ev["definition_digest"],
            "actor_channel": "owner_direct",
            "approval_id": "act-ev",
        })
        ev1 = effects.handle(self.peer_a, "job.trigger_event", {
            "project_id": "proj-1",
            "workflow_id": "wf-ev",
            "event_id": "evt-99",
            "event_type": "task.completed",
        })
        ev2 = effects.handle(self.peer_a, "job.trigger_event", {
            "project_id": "proj-1",
            "workflow_id": "wf-ev",
            "event_id": "evt-99",
            "event_type": "task.completed",
        })
        self.assertFalse(ev1["deduplicated"])
        self.assertTrue(ev2["deduplicated"])

        wf_cond = effects.handle(self.peer_a, "job.define", {
            "project_id": "proj-1",
            "workflow_id": "wf-cond",
            "name": "Low Disk Check",
            "assigned_peer": self.peer_a.device_id,
            "trigger": {"kind": "condition", "condition_name": "disk_low", "rearm_policy": "on_edge"},
            "steps": [{"step_id": "chk", "action_type": "rule.check", "target": "local"}],
        })
        effects.handle(self.peer_a, "job.activate", {
            "project_id": "proj-1",
            "workflow_id": "wf-cond",
            "definition_digest": wf_cond["definition_digest"],
            "actor_channel": "owner_direct",
            "approval_id": "act-cond",
        })
        c1 = effects.handle(self.peer_a, "job.evaluate_condition", {"project_id": "proj-1", "workflow_id": "wf-cond", "condition_met": True})
        c2 = effects.handle(self.peer_a, "job.evaluate_condition", {"project_id": "proj-1", "workflow_id": "wf-cond", "condition_met": True})
        self.assertTrue(c1["fired"])
        self.assertFalse(c2["fired"])
        effects.handle(self.peer_a, "job.evaluate_condition", {"project_id": "proj-1", "workflow_id": "wf-cond", "condition_met": False})
        c3 = effects.handle(self.peer_a, "job.evaluate_condition", {"project_id": "proj-1", "workflow_id": "wf-cond", "condition_met": True})
        self.assertTrue(c3["fired"])
        self.assertEqual(c3["condition_state"]["epoch"], 2)

    def test_missed_occurrences_partition_single_slot_owner_and_delayed_pause(self) -> None:
        # 1. Five missed syncs combine into one catch-up (AR-A09)
        wf_sync = effects.handle(self.peer_a, "job.define", {
            "project_id": "proj-1",
            "workflow_id": "wf-sync",
            "name": "Hourly Sync",
            "assigned_peer": self.peer_a.device_id,
            "trigger": {
                "kind": "schedule",
                "cadence": "interval",
                "interval_seconds": 3600,
                "start_at": "2026-06-01T01:00:00Z",
                "timezone": "UTC",
            },
            "steps": [{"step_id": "sync", "action_type": "vault.collect", "target": "src-a"}],
            "missed_policy": "combine_catchup",
        })
        effects.handle(self.peer_a, "job.activate", {
            "project_id": "proj-1",
            "workflow_id": "wf-sync",
            "definition_digest": wf_sync["definition_digest"],
            "actor_channel": "owner_direct",
            "approval_id": "act-sync",
        })
        tick = effects.handle(self.peer_a, "job.schedule_tick", {
            "project_id": "proj-1",
            "workflow_id": "wf-sync",
            "now": "2026-06-01T05:00:00Z",
        })
        self.assertEqual(len(tick["created_runs"]), 1)
        self.assertEqual(len(tick["created_runs"][0]["combined_slots"]), 5)

        # 2. Obsolete morning briefing expires after useful_window_seconds
        wf_brief = effects.handle(self.peer_a, "job.define", {
            "project_id": "proj-1",
            "workflow_id": "wf-brief",
            "name": "Briefing",
            "assigned_peer": self.peer_a.device_id,
            "trigger": {
                "kind": "schedule",
                "cadence": "daily",
                "hour": 8,
                "minute": 0,
                "timezone": "UTC",
                "start_at": "2026-06-01T00:00:00Z",
                "useful_window_seconds": 1800,
            },
            "steps": [{"step_id": "b", "action_type": "briefing.prepare", "target": "nexus"}],
            "missed_policy": "expire_after_window",
        })
        effects.handle(self.peer_a, "job.activate", {
            "project_id": "proj-1",
            "workflow_id": "wf-brief",
            "definition_digest": wf_brief["definition_digest"],
            "actor_channel": "owner_direct",
            "approval_id": "act-brief",
        })
        tick_exp = effects.handle(self.peer_a, "job.schedule_tick", {
            "project_id": "proj-1",
            "workflow_id": "wf-brief",
            "now": "2026-06-01T11:00:00Z",
        })
        self.assertEqual(len(tick_exp["created_runs"]), 0)
        self.assertEqual(len(tick_exp["skipped_or_expired"]), 1)
        self.assertEqual(tick_exp["skipped_or_expired"][0]["status"], "expired")

        # 3. Per-device job creates separate occurrences on Peer A and Peer B
        wf_inv = effects.handle(self.peer_a, "job.define", {
            "project_id": "proj-1",
            "workflow_id": "wf-inv",
            "name": "Device Inventory",
            "scope": "per_device",
            "trigger": {
                "kind": "schedule",
                "cadence": "daily",
                "hour": 12,
                "minute": 0,
                "timezone": "UTC",
                "start_at": "2026-06-01T00:00:00Z",
            },
            "steps": [{"step_id": "inv", "action_type": "inventory.refresh", "target": "local"}],
        })
        effects.handle(self.peer_a, "job.activate", {
            "project_id": "proj-1",
            "workflow_id": "wf-inv",
            "definition_digest": wf_inv["definition_digest"],
            "actor_channel": "owner_direct",
            "approval_id": "act-inv",
        })
        _replicate(self.peer_a, self.peer_b)
        ta = effects.handle(self.peer_a, "job.schedule_tick", {"project_id": "proj-1", "workflow_id": "wf-inv", "now": "2026-06-01T12:05:00Z"})
        tb = effects.handle(self.peer_b, "job.schedule_tick", {"project_id": "proj-1", "workflow_id": "wf-inv", "now": "2026-06-01T12:05:00Z"})
        self.assertNotEqual(ta["created_runs"][0]["occurrence_id"], tb["created_runs"][0]["occurrence_id"])

        # 4. Delayed pause control confirmed on returning peer before queued slots (AR-A20)
        paused = effects.handle(self.peer_a, "job.pause", {
            "project_id": "proj-1",
            "workflow_id": "wf-inv",
            "target_peers": [self.peer_a.device_id, self.peer_b.device_id],
            "now": "2026-06-02T00:00:00Z",
        })
        self.assertEqual(paused["pause_state"]["delivery_pending_peers"], [self.peer_b.device_id])
        _replicate(self.peer_a, self.peer_b)
        tb_paused = effects.handle(self.peer_b, "job.schedule_tick", {
            "project_id": "proj-1",
            "workflow_id": "wf-inv",
            "now": "2026-06-03T13:00:00Z",
        })
        self.assertEqual(tb_paused["created_runs"], [])
        self.assertIn("wf-inv", tb_paused["paused_confirmed"])
        _replicate(self.peer_b, self.peer_a)
        wf_inv_a = effects.handle(self.peer_a, "job.get", {"project_id": "proj-1", "workflow_id": "wf-inv"})
        self.assertEqual(wf_inv_a["pause_state"]["delivery_pending_peers"], [])

        # 5. Partitioned peers CANNOT both independently issue the same MAVEN-wide scheduled slot!
        wf_maven = effects.handle(self.peer_a, "job.define", {
            "project_id": "proj-1",
            "workflow_id": "wf-maven-once",
            "name": "Once across devices",
            "scope": "shared",
            "assigned_peer": self.peer_a.device_id,
            "trigger": {
                "kind": "schedule",
                "cadence": "daily",
                "hour": 14,
                "minute": 0,
                "timezone": "UTC",
                "start_at": "2026-06-01T00:00:00Z",
            },
            "steps": [{"step_id": "s1", "action_type": "task.read", "target": "proj-1", "preferred_peer": self.peer_a.device_id}],
        })
        effects.handle(self.peer_a, "job.activate", {
            "project_id": "proj-1",
            "workflow_id": "wf-maven-once",
            "definition_digest": wf_maven["definition_digest"],
            "actor_channel": "owner_direct",
            "approval_id": "act-maven-once",
        })
        _replicate(self.peer_a, self.peer_b)

        # Partition: both peers tick at 14:00 — ONLY Peer A (slot owner) issues the slot; Peer B defers!
        ha = effects.handle(self.peer_a, "job.schedule_tick", {"project_id": "proj-1", "workflow_id": "wf-maven-once", "now": "2026-06-01T14:00:30Z"})
        hb = effects.handle(self.peer_b, "job.schedule_tick", {"project_id": "proj-1", "workflow_id": "wf-maven-once", "now": "2026-06-01T14:00:45Z"})
        self.assertEqual(len(ha["created_runs"]), 1)
        self.assertEqual(len(hb["created_runs"]), 0)
        self.assertEqual(hb["deferred_to_assigned_peer"][0]["assigned_peer"], self.peer_a.device_id)

        _replicate(self.peer_a, self.peer_b)
        _replicate(self.peer_b, self.peer_a)
        self.assertEqual(self.peer_a.conflicts("proj-1"), [])
        self.assertEqual(self.peer_b.conflicts("proj-1"), [])
        self.assertEqual(len(effects.handle(self.peer_b, "job.run.list", {"project_id": "proj-1", "workflow_id": "wf-maven-once"})["runs"]), 1)

    def _local_run(self, name, steps):
        selector = {"project_id": "jobs", "workflow_id": name}
        wf = effects.handle(self.peer_a, "job.define", {
            **selector, "name": name, "assigned_peer": self.peer_a.device_id,
            "trigger": {"kind": "manual"}, "steps": steps,
        })
        effects.handle(self.peer_a, "job.activate", {
            **selector, "definition_digest": wf["definition_digest"],
            "actor_channel": "owner_direct", "approval_id": "activate-" + name,
        })
        effects.handle(self.peer_a, "job.run_now", {**selector, "request_id": "run-" + name})
        return effects.tick(self.peer_a, **selector)["executed"]

    def test_task_update_enforces_portfolio_rules_and_finishes_rejections(self):
        self.peer_a.put("other", "task", "dep", {"title": "Dependency", "state": "open"},
                        expected=None, request_id="dep")
        for name, original, changes, message in (
            ("criteria", {"criteria": [{"title": "Proof", "done": False}]}, {"state": "completed"}, "criteria"),
            ("signoff", {"requires_signoff": True}, {"state": "completed"}, "sign-off"),
            ("blocked", {"blocked_by": [{"project_id": "other", "id": "dep"}]}, {"state": "completed"}, "prerequisites"),
            ("moved", {"moved_to": "other"}, {"title": "Wrong place"}, "moved"),
            ("date", {}, {"due": "not-a-private-date"}, "ISO"),
            ("offset", {}, {"follow_up": "2026-06-01T08:00:00"}, "timezone"),
            ("title", {}, {"title": " "}, "title"),
            ("state", {}, {"state": []}, "state"),
            ("stale", {}, {"expected": "f" * 64, "priority": 1}, "Stale"),
            ("override", {}, {"criteria": [], "state": "completed"}, "owner-only"),
        ):
            with self.subTest(name=name):
                task = self.peer_a.put("source", "task", name, {"title": name, "state": "open", **original},
                                       expected=None, request_id="save-" + name)
                result, = self._local_run(name, [{
                    "step_id": "change", "action_type": "task.update", "target": name,
                    "payload": {"project_id": "source", **changes},
                }])
                self.assertEqual(result["outcome"], "failed_definitive")
                self.assertEqual(result["run_status"], "failed")
                self.assertIn(message, result["reason"])
                self.assertNotIn("not-a-private-date", result["reason"])
                self.assertEqual(self.peer_a.get("source", "task", name), task)
                effect = effects.handle(self.peer_a, "effect.get", {
                    "project_id": "jobs", "operation_id": result["occurrence_id"] + ":change",
                })
                self.assertEqual(effect["status"], "failed")
                self.assertEqual(effect["local_attempt"]["state"], "failed_definitive")

    def test_create_collision_does_not_verify_or_unblock_dependents(self):
        original = self.peer_a.put("jobs", "task", "occupied", {
            "title": "Same text", "priority": 3, "state": "open", "owner": "owner",
        }, expected=None, request_id="original")
        result, = self._local_run("collision", [
            {"step_id": "create", "action_type": "task.create", "target": "jobs",
             "payload": {"title": "Same text", "task_id": "occupied"}},
            {"step_id": "change", "action_type": "task.update", "target": "occupied",
             "depends_on": ["create"], "payload": {"state": "completed"}},
        ])
        self.assertEqual(result["outcome"], "failed_definitive")
        self.assertIn("already in use", result["reason"])
        self.assertIsNone(result["receipt"])
        self.assertEqual(self.peer_a.get("jobs", "task", "occupied"), original)

    def test_cross_project_briefing_withdrawal_and_content_free_read_receipts(self):
        for key, extra in (("private-task", {"source_id": "source-1"}), ("moved-task", {"moved_to": "elsewhere"}),
                           ("closed-task", {"state": "completed"})):
            self.peer_a.put("other", "task", key, {"title": "Sensitive " + key, "state": "open", **extra},
                            expected=None, request_id=key)
        read, brief = self._local_run("summary", [
            {"step_id": "read", "action_type": "task.read", "target": "other",
             "payload": {"project_id": "other", "state": "open"}},
            {"step_id": "brief", "action_type": "briefing.prepare", "target": "jobs", "depends_on": ["read"],
             "payload": {"project_id": "other"}},
        ])
        self.assertEqual(read["receipt"]["task_count"], 1)
        receipt = effects.handle(self.peer_a, "effect.get", {
            "project_id": "jobs", "operation_id": read["occurrence_id"] + ":read",
        })
        self.assertNotIn("private-task", json.dumps([read, receipt, brief]))
        self.assertEqual(brief["outcome"], "verified")
        record, = self.peer_a.list("jobs", "briefing")
        self.assertEqual([row["title"] for row in record["data"]["open_tasks"]], ["Sensitive private-task"])
        self.peer_a.erase("other", "task", "moved-task")
        self.assertEqual(self.peer_a.get("jobs", "briefing", record["id"]), record)
        self.peer_a.restrict("source", "source-1", destinations=["backup"])
        self.assertNotIn("Sensitive private-task", json.dumps(self.peer_a.export_records()))
        self.peer_a.erase("other", "task", "private-task")
        self.assertEqual(self.peer_a.list("jobs", "briefing"), [])
        self.assertNotIn("Sensitive private-task", json.dumps(self.peer_a.list()))

    def test_deterministic_tick_local_actions_and_refusal_of_external_and_unsupported(self) -> None:
        # 1. Approved local workflow: task.create -> task.update -> task.read -> briefing.prepare
        wf_local = effects.handle(self.peer_a, "job.define", {
            "project_id": "proj-local",
            "workflow_id": "wf-local-chain",
            "name": "Local Chain",
            "assigned_peer": self.peer_a.device_id,
            "trigger": {"kind": "schedule", "cadence": "daily", "hour": 7, "minute": 0, "timezone": "UTC", "start_at": "2026-06-01T00:00:00Z"},
            "steps": [
                {
                    "step_id": "create",
                    "action_type": "task.create",
                    "target": "proj-local",
                    "payload": {"task_id": "t-auto-1", "title": "Prepare notes", "priority": 2},
                    "preferred_peer": self.peer_a.device_id,
                },
                {
                    "step_id": "update",
                    "action_type": "task.update",
                    "target": "t-auto-1",
                    "payload": {"task_id": "t-auto-1", "state": "in_progress", "priority": 1},
                    "depends_on": ["create"],
                    "preferred_peer": self.peer_a.device_id,
                },
                {
                    "step_id": "read",
                    "action_type": "task.read",
                    "target": "proj-local",
                    "depends_on": ["update"],
                    "preferred_peer": self.peer_a.device_id,
                },
                {
                    "step_id": "brief",
                    "action_type": "briefing.prepare",
                    "target": "proj-local",
                    "depends_on": ["read"],
                    "preferred_peer": self.peer_a.device_id,
                },
            ],
        })
        effects.handle(self.peer_a, "job.activate", {
            "project_id": "proj-local",
            "workflow_id": "wf-local-chain",
            "definition_digest": wf_local["definition_digest"],
            "actor_channel": "owner_direct",
            "approval_id": "act-local-chain",
        })

        t1 = effects.tick(self.peer_a, now="2026-06-01T07:01:00Z", project_id="proj-local", workflow_id="wf-local-chain")
        self.assertEqual([e["step_id"] for e in t1["executed"]], ["create", "update", "read", "brief"])
        self.assertTrue(all(e["outcome"] == "verified" for e in t1["executed"]))
        # Verify real Store task & briefing records were written!
        task_rec = self.peer_a.get("proj-local", "task", "t-auto-1")
        self.assertEqual(task_rec["data"]["state"], "in_progress")
        self.assertEqual(task_rec["data"]["priority"], 1)
        briefings = self.peer_a.list("proj-local", "briefing")
        self.assertEqual(len(briefings), 1)
        self.assertEqual(briefings[0]["data"]["open_task_count"], 1)

        # 2. backup.verify: fails definitively (no false success) when no verified backup exists; succeeds once verified!
        wf_bkp = effects.handle(self.peer_a, "job.define", {
            "project_id": "proj-local",
            "workflow_id": "wf-bkp-verify",
            "name": "Backup Check",
            "assigned_peer": self.peer_a.device_id,
            "trigger": {"kind": "manual"},
            "steps": [{"step_id": "chk", "action_type": "backup.verify", "target": "local", "preferred_peer": self.peer_a.device_id}],
        })
        effects.handle(self.peer_a, "job.activate", {
            "project_id": "proj-local",
            "workflow_id": "wf-bkp-verify",
            "definition_digest": wf_bkp["definition_digest"],
            "actor_channel": "owner_direct",
            "approval_id": "act-bkp-verify",
        })
        effects.handle(self.peer_a, "job.run_now", {"project_id": "proj-local", "workflow_id": "wf-bkp-verify", "request_id": "bkp-chk-1"})
        t_no_bkp = effects.tick(self.peer_a, now="2026-06-01T07:05:00Z", project_id="proj-local", workflow_id="wf-bkp-verify")
        self.assertEqual(t_no_bkp["executed"][0]["outcome"], "failed_definitive")
        self.assertIn("no verified backup", t_no_bkp["executed"][0]["reason"])

        # Create & verify a real backup -> backup.verify now succeeds with receipt!
        bkp_dest = Path(self._tmp.name) / "bkp_tick"
        bkp_key = "independent-tick-backup-key-2026"
        bkp_res = recovery.handle(self.peer_a, "recovery.backup.create", {"destination": str(bkp_dest), "key": bkp_key})
        recovery.handle(self.peer_a, "recovery.backup.verify", {"backup_dir": bkp_res["backup_dir"], "key": bkp_key})
        effects.handle(self.peer_a, "job.run_now", {"project_id": "proj-local", "workflow_id": "wf-bkp-verify", "request_id": "bkp-chk-2"})
        t_ok_bkp = effects.tick(self.peer_a, now="2026-06-01T07:06:00Z", project_id="proj-local", workflow_id="wf-bkp-verify")
        self.assertEqual(t_ok_bkp["executed"][0]["outcome"], "verified")
        self.assertTrue(t_ok_bkp["executed"][0]["receipt"]["protected"])

        # 3. External actions & unsupported local actions are refused with actionable status (zero false success!)
        wf_ext = effects.handle(self.peer_a, "job.define", {
            "project_id": "proj-local",
            "workflow_id": "wf-refuse",
            "name": "External and Unsupported",
            "assigned_peer": self.peer_a.device_id,
            "trigger": {"kind": "manual"},
            "steps": [
                {"step_id": "ext_mail", "action_type": "mail.send", "target": "msg-1", "preferred_peer": self.peer_a.device_id},
                {"step_id": "unsup_inv", "action_type": "inventory.refresh", "target": "local", "preferred_peer": self.peer_a.device_id},
            ],
        })
        effects.handle(self.peer_a, "job.activate", {
            "project_id": "proj-local",
            "workflow_id": "wf-refuse",
            "definition_digest": wf_ext["definition_digest"],
            "actor_channel": "owner_direct",
            "approval_id": "act-refuse",
        })
        run_ext = effects.handle(self.peer_a, "job.run_now", {"project_id": "proj-local", "workflow_id": "wf-refuse", "request_id": "ref-1"})
        t_ref = effects.tick(self.peer_a, now="2026-06-01T07:07:00Z", project_id="proj-local", workflow_id="wf-refuse")
        self.assertEqual(t_ref["executed"], [])
        self.assertEqual(len(t_ref["requires_guard"]), 1)
        self.assertEqual(t_ref["requires_guard"][0]["reason"], "external_requires_explicit_guard")
        self.assertEqual(len(t_ref["refused"]), 1)
        self.assertEqual(t_ref["refused"][0]["reason"], "unsupported_in_local_tick:inventory.refresh")
        ref_run = effects.handle(self.peer_a, "job.run.get", {"project_id": "proj-local", "occurrence_id": run_ext["occurrence_id"]})
        self.assertEqual(ref_run["status"], "blocked")

    def test_partial_workflow_blockers_retries_and_exception_grouping(self) -> None:
        wf = effects.handle(self.peer_a, "job.define", {
            "project_id": "proj-1",
            "workflow_id": "wf-daily",
            "name": "Daily Briefing",
            "assigned_peer": self.peer_a.device_id,
            "trigger": {"kind": "manual"},
            "retry_policy": {"max_attempts": 2, "backoff_seconds": 30},
            "steps": [
                {"step_id": "s_local", "action_type": "vault.collect", "target": "src-local", "preferred_peer": self.peer_a.device_id},
                {"step_id": "s_remote", "action_type": "vault.collect", "target": "src-remote", "exclusive_peer": self.peer_b.device_id},
                {"step_id": "s_brief", "action_type": "briefing.prepare", "target": "nexus", "depends_on": ["s_local", "s_remote"], "allow_partial_inputs": True, "preferred_peer": self.peer_a.device_id},
                {"step_id": "s_ai", "action_type": "agent.judgment", "target": "nexus", "depends_on": ["s_brief"], "requires_ai": True, "preferred_peer": self.peer_a.device_id},
            ],
        })
        effects.handle(self.peer_a, "job.activate", {
            "project_id": "proj-1",
            "workflow_id": "wf-daily",
            "definition_digest": wf["definition_digest"],
            "actor_channel": "owner_direct",
            "approval_id": "act-daily",
        })
        run = effects.handle(self.peer_a, "job.run_now", {
            "project_id": "proj-1",
            "workflow_id": "wf-daily",
            "request_id": "daily-1",
            "offline_peers": [self.peer_b.device_id],
        })
        occ = run["occurrence_id"]
        self.assertEqual(run["steps"]["s_remote"]["status"], "blocked")

        effects.handle(self.peer_a, "job.run.step_start", {"project_id": "proj-1", "occurrence_id": occ, "step_id": "s_local"})
        effects.handle(self.peer_a, "job.run.step_complete", {"project_id": "proj-1", "occurrence_id": occ, "step_id": "s_local", "outcome": "verified", "output_ref": "out-1"})

        st_brief = effects.handle(self.peer_a, "job.run.step_start", {"project_id": "proj-1", "occurrence_id": occ, "step_id": "s_brief"})
        self.assertIn("s_remote:blocked", st_brief["run"]["omitted_or_stale_data"])
        effects.handle(self.peer_a, "job.run.step_complete", {"project_id": "proj-1", "occurrence_id": occ, "step_id": "s_brief", "outcome": "verified", "output_ref": "brief-1"})

        ai_res = effects.handle(self.peer_a, "job.run.step_start", {
            "project_id": "proj-1",
            "occurrence_id": occ,
            "step_id": "s_ai",
            "ai_quota_exhausted": True,
        })
        self.assertTrue(ai_res["blocked"])
        self.assertEqual(ai_res["step"]["blocker_cause"], "ai_quota_exhausted")

        excs = effects.handle(self.peer_a, "job.exceptions", {"project_id": "proj-1"})
        causes = {e["cause"] for e in excs["exceptions"]}
        self.assertIn("ai_quota_exhausted", causes)
        self.assertIn(f"peer_offline:{self.peer_b.device_id}", causes)

        ret = effects.handle(self.peer_a, "job.run.retry", {"project_id": "proj-1", "occurrence_id": occ})
        self.assertEqual(sorted(ret["skipped_verified_steps"]), ["s_brief", "s_local"])

        wf_retry = effects.handle(self.peer_a, "job.define", {
            "project_id": "proj-1",
            "workflow_id": "wf-retry",
            "name": "Transient Test",
            "assigned_peer": self.peer_a.device_id,
            "trigger": {"kind": "manual"},
            "retry_policy": {"max_attempts": 2, "backoff_seconds": 10},
            "steps": [{"step_id": "fetch", "action_type": "vault.collect", "target": "src-flaky", "preferred_peer": self.peer_a.device_id}],
        })
        effects.handle(self.peer_a, "job.activate", {
            "project_id": "proj-1",
            "workflow_id": "wf-retry",
            "definition_digest": wf_retry["definition_digest"],
            "actor_channel": "owner_direct",
            "approval_id": "act-retry",
        })
        r_run = effects.handle(self.peer_a, "job.run_now", {"project_id": "proj-1", "workflow_id": "wf-retry", "request_id": "r-1"})
        r_occ = r_run["occurrence_id"]
        effects.handle(self.peer_a, "job.run.step_start", {"project_id": "proj-1", "occurrence_id": r_occ, "step_id": "fetch"})
        after1 = effects.handle(self.peer_a, "job.run.step_complete", {"project_id": "proj-1", "occurrence_id": r_occ, "step_id": "fetch", "outcome": "failed_transient", "reason": "http_503"})
        self.assertEqual(after1["steps"]["fetch"]["status"], "failed")
        effects.handle(self.peer_a, "job.run.step_start", {"project_id": "proj-1", "occurrence_id": r_occ, "step_id": "fetch"})
        after2 = effects.handle(self.peer_a, "job.run.step_complete", {"project_id": "proj-1", "occurrence_id": r_occ, "step_id": "fetch", "outcome": "failed_transient", "reason": "http_503"})
        self.assertEqual(after2["steps"]["fetch"]["status"], "suspended")

    def test_handle_contract_json_safety_and_reopen_persistence(self) -> None:
        prof = Path(self._tmp.name) / "reopen_profile"
        prof.mkdir(mode=0o700)
        s1 = Store(prof)
        try:
            gen = effects.handle(s1, "effect.generation.get", {})
            self.assertEqual(gen["generation"], 1)
            wf = effects.handle(s1, "job.define", {
                "project_id": "proj-reopen",
                "workflow_id": "wf-reopen",
                "name": "Reopen Test",
                "assigned_peer": s1.device_id,
                "steps": [{"step_id": "s1", "action_type": "task.read", "target": "proj-reopen"}],
            })
            self.assertEqual(wf["workflow_revision"], 1)
            json.dumps(wf, allow_nan=False)
            with self.assertRaisesRegex(ValueError, "unknown effects/jobs operation"):
                effects.handle(s1, "effect.nonexistent", {})
        finally:
            s1.close()

        s2 = Store(prof)
        try:
            loaded = effects.handle(s2, "job.get", {"project_id": "proj-reopen", "workflow_id": "wf-reopen"})
            self.assertEqual(loaded["workflow_id"], "wf-reopen")
            self.assertEqual(loaded["workflow_revision"], 1)
        finally:
            s2.close()

    def test_m2_restore_jobs_off_stale_generation_preloss_and_revoked_authority(self) -> None:
        from tools.maven.peer_revision import digest

        # 1. Create and activate scheduled, event, condition, and paused jobs on peer_a at generation 1
        wf_sched = effects.handle(self.peer_a, "job.define", {
            "project_id": "proj-m2",
            "workflow_id": "wf-m2-sched",
            "name": "M2 Sched",
            "assigned_peer": self.peer_a.device_id,
            "trigger": {"kind": "schedule", "cadence": "daily", "hour": 8, "minute": 0, "timezone": "UTC", "start_at": "2026-06-01T00:00:00Z"},
            "steps": [{"step_id": "s1", "action_type": "task.read", "target": "proj-m2", "preferred_peer": self.peer_a.device_id}],
        })
        act_sched = effects.handle(self.peer_a, "job.activate", {
            "project_id": "proj-m2",
            "workflow_id": "wf-m2-sched",
            "definition_digest": wf_sched["definition_digest"],
            "actor_channel": "owner_direct",
            "approval_id": "act-m2-sched-1",
        })
        self.assertEqual(act_sched["activation_approval"]["recovery_generation"], 1)

        wf_ev = effects.handle(self.peer_a, "job.define", {
            "project_id": "proj-m2",
            "workflow_id": "wf-m2-ev",
            "name": "M2 Event",
            "assigned_peer": self.peer_a.device_id,
            "trigger": {"kind": "event", "event_type": "task.done"},
            "steps": [{"step_id": "s1", "action_type": "task.read", "target": "proj-m2", "preferred_peer": self.peer_a.device_id}],
        })
        effects.handle(self.peer_a, "job.activate", {
            "project_id": "proj-m2",
            "workflow_id": "wf-m2-ev",
            "definition_digest": wf_ev["definition_digest"],
            "actor_channel": "owner_direct",
            "approval_id": "act-m2-ev-1",
        })

        wf_cond = effects.handle(self.peer_a, "job.define", {
            "project_id": "proj-m2",
            "workflow_id": "wf-m2-cond",
            "name": "M2 Cond",
            "assigned_peer": self.peer_a.device_id,
            "trigger": {"kind": "condition", "condition_name": "flag_up"},
            "steps": [{"step_id": "s1", "action_type": "task.read", "target": "proj-m2", "preferred_peer": self.peer_a.device_id}],
        })
        effects.handle(self.peer_a, "job.activate", {
            "project_id": "proj-m2",
            "workflow_id": "wf-m2-cond",
            "definition_digest": wf_cond["definition_digest"],
            "actor_channel": "owner_direct",
            "approval_id": "act-m2-cond-1",
        })

        wf_paused = effects.handle(self.peer_a, "job.define", {
            "project_id": "proj-m2",
            "workflow_id": "wf-m2-paused",
            "name": "M2 Paused",
            "assigned_peer": self.peer_a.device_id,
            "trigger": {"kind": "schedule", "cadence": "daily", "hour": 8, "minute": 0, "timezone": "UTC", "start_at": "2026-06-01T00:00:00Z"},
            "steps": [{"step_id": "s1", "action_type": "task.read", "target": "proj-m2", "preferred_peer": self.peer_a.device_id}],
        })
        effects.handle(self.peer_a, "job.activate", {
            "project_id": "proj-m2",
            "workflow_id": "wf-m2-paused",
            "definition_digest": wf_paused["definition_digest"],
            "actor_channel": "owner_direct",
            "approval_id": "act-m2-paused-1",
        })
        effects.handle(self.peer_a, "job.pause", {"project_id": "proj-m2", "workflow_id": "wf-m2-paused"})

        # Simulate a legacy pre-loss activated workflow whose activation_approval lacks recovery_generation
        wf_preloss = effects.handle(self.peer_a, "job.define", {
            "project_id": "proj-m2",
            "workflow_id": "wf-m2-preloss",
            "name": "Pre-loss Legacy",
            "scope": "per_device",
            "trigger": {"kind": "schedule", "cadence": "daily", "hour": 8, "minute": 0, "timezone": "UTC", "start_at": "2026-06-01T00:00:00Z"},
            "steps": [{"step_id": "s1", "action_type": "task.read", "target": "proj-m2"}],
        })
        effects.handle(self.peer_a, "job.activate", {
            "project_id": "proj-m2",
            "workflow_id": "wf-m2-preloss",
            "definition_digest": wf_preloss["definition_digest"],
            "actor_channel": "owner_direct",
            "approval_id": "act-preloss",
        })
        preloss_rec = self.peer_a.get("proj-m2", effects.KIND_WORKFLOW, "wf-m2-preloss")
        preloss_data = dict(preloss_rec["data"])
        preloss_app = dict(preloss_data["activation_approval"])
        preloss_app.pop("recovery_generation", None)
        preloss_data["activation_approval"] = preloss_app
        self.peer_a.put("proj-m2", effects.KIND_WORKFLOW, "wf-m2-preloss", preloss_data, expected=preloss_rec["revision"], request_id="legacy-strip-gen")

        # Backup with an independent control log so restored approved jobs are unquarantined & visible
        ctrl_path = Path(self._tmp.name) / "ctrl_m2.log"
        ctrl_key = "independent-m2-ctrl-key-2026"
        checkpoint = recovery.handle(self.peer_a, "recovery.control.record", {
            "control_type": "grant_invalidation",
            "target": {"grant_id": "unused-preloss-grant"},
            "control_log_path": str(ctrl_path),
            "control_key": ctrl_key,
        })
        bkp_dest = Path(self._tmp.name) / "bkp_m2"
        bkp_key = "independent-m2-backup-key-2026"
        bkp = recovery.handle(self.peer_a, "recovery.backup.create", {"destination": str(bkp_dest), "key": bkp_key})

        restored_jobs_off = _make_store(self._tmp.name, "restored_jobs_off")
        try:
            rest = recovery.handle(restored_jobs_off, "recovery.restore", {
                "backup_dir": bkp["backup_dir"],
                "key": bkp_key,
                "control_log_path": str(ctrl_path),
                "control_key": ctrl_key,
                "expected_control_coverage": {"tip_hash": checkpoint["entry_hash"]},
            })
            # Owner releases authority with jobs OFF and network ON!
            recovery.handle(restored_jobs_off, "recovery.authority.release", {
                "owner_confirmed": True,
                "fenced_external_providers": True,
                "release_preview_digest": rest["release_preview_digest"],
                "enable_jobs": False,
                "enable_network_effects": True,
            })
            self.assertTrue(recovery.held(restored_jobs_off, capability="jobs"))
            self.assertFalse(recovery.held(restored_jobs_off, capability="network"))

            # ALL job execution/scheduling entrypoints MUST remain held!
            with self.assertRaisesRegex(ValueError, "capability 'jobs'"):
                effects.handle(restored_jobs_off, "job.schedule_tick", {"now": "2026-06-01T08:05:00Z"})
            with self.assertRaisesRegex(ValueError, "capability 'jobs'"):
                effects.tick(restored_jobs_off, now="2026-06-01T08:05:00Z")
            with self.assertRaisesRegex(ValueError, "capability 'jobs'"):
                effects.handle(restored_jobs_off, "job.run_now", {"project_id": "proj-m2", "workflow_id": "wf-m2-sched", "request_id": "rn-1"})
            with self.assertRaisesRegex(ValueError, "capability 'jobs'"):
                effects.handle(restored_jobs_off, "job.trigger_event", {"project_id": "proj-m2", "workflow_id": "wf-m2-ev", "event_id": "e1", "event_type": "task.done"})
            with self.assertRaisesRegex(ValueError, "capability 'jobs'"):
                effects.handle(restored_jobs_off, "job.evaluate_condition", {"project_id": "proj-m2", "workflow_id": "wf-m2-cond", "condition_met": True})
            with self.assertRaisesRegex(ValueError, "capability 'jobs'"):
                effects.handle(restored_jobs_off, "job.resume", {"project_id": "proj-m2", "workflow_id": "wf-m2-paused", "confirm_catchup": True})
        finally:
            restored_jobs_off.close()

        # 2. Restore with jobs ON and network OFF -> verify network external submit/guard held AND stale generations held!
        restored_net_off = _make_store(self._tmp.name, "restored_net_off")
        try:
            rest2 = recovery.handle(restored_net_off, "recovery.restore", {
                "backup_dir": bkp["backup_dir"],
                "key": bkp_key,
                "control_log_path": str(ctrl_path),
                "control_key": ctrl_key,
                "expected_control_coverage": {"tip_hash": checkpoint["entry_hash"]},
            })
            recovery.handle(restored_net_off, "recovery.authority.release", {
                "owner_confirmed": True,
                "fenced_external_providers": True,
                "release_preview_digest": rest2["release_preview_digest"],
                "enable_jobs": True,
                "enable_network_effects": False,
            })
            self.assertFalse(recovery.held(restored_net_off, capability="jobs"))
            self.assertTrue(recovery.held(restored_net_off, capability="network"))

            # External submit / guard MUST be blocked by capability='network'
            cur_gen = effects.handle(restored_net_off, "effect.generation.get", {})["generation"]
            self.assertGreaterEqual(cur_gen, 2)
            eff_ext = effects.handle(restored_net_off, "effect.propose", {
                "project_id": "proj-m2",
                "operation_id": "op-ext-netoff",
                "action_type": "mail.send",
                "target": "msg-1",
                "assigned_peer": restored_net_off.device_id,
                "recovery_generation": cur_gen,
            })
            _approve(restored_net_off, eff_ext, "app-ext-netoff")
            with self.assertRaisesRegex(ValueError, "capability 'network'"):
                effects.handle(restored_net_off, "effect.submit", {"project_id": "proj-m2", "operation_id": "op-ext-netoff"})
            with self.assertRaisesRegex(ValueError, "capability 'network'"):
                effects.guard(restored_net_off, "proj-m2", "op-ext-netoff", lambda _d: {"outcome": "verified", "receipt": {"ok": 1}})

            # Pre-loss job lacking recovery_generation AND all gen-1 jobs are IMMEDIATELY held after restore+reenable!
            t_preloss = effects.handle(restored_net_off, "job.schedule_tick", {
                "project_id": "proj-m2",
                "workflow_id": "wf-m2-preloss",
                "now": "2026-06-01T08:05:00Z",
            })
            self.assertEqual(t_preloss["created_runs"], [])
            self.assertEqual(t_preloss["held_stale_approval"][0]["workflow_id"], "wf-m2-preloss")
            with self.assertRaisesRegex(ValueError, "stale_activation_generation"):
                effects.handle(restored_net_off, "job.run_now", {"project_id": "proj-m2", "workflow_id": "wf-m2-preloss", "request_id": "rn-preloss"})

            for op, args in (
                ("job.run_now", {"project_id": "proj-m2", "workflow_id": "wf-m2-sched", "request_id": "rn-stale"}),
                ("job.trigger_event", {"project_id": "proj-m2", "workflow_id": "wf-m2-ev", "event_id": "e-stale", "event_type": "task.done"}),
                ("job.evaluate_condition", {"project_id": "proj-m2", "workflow_id": "wf-m2-cond", "condition_met": True}),
                ("job.resume", {"project_id": "proj-m2", "workflow_id": "wf-m2-paused", "confirm_catchup": True}),
            ):
                with self.assertRaisesRegex(ValueError, "stale_activation_generation"):
                    effects.handle(restored_net_off, op, args)

            # Fresh activation under current generation unblocks pre-loss per_device job and tick executes it!
            wf_pl = effects.handle(restored_net_off, "job.get", {"project_id": "proj-m2", "workflow_id": "wf-m2-preloss"})
            react = effects.handle(restored_net_off, "job.activate", {
                "project_id": "proj-m2",
                "workflow_id": "wf-m2-preloss",
                "definition_digest": wf_pl["definition_digest"],
                "actor_channel": "owner_direct",
                "approval_id": "act-preloss-fresh",
            })
            self.assertEqual(react["activation_approval"]["recovery_generation"], cur_gen)
            t_ok = effects.tick(restored_net_off, now="2026-06-01T08:06:00Z", project_id="proj-m2", workflow_id="wf-m2-preloss")
            self.assertEqual(len(t_ok["executed"]), 1)
            self.assertEqual(t_ok["executed"][0]["outcome"], "verified")

            # Advancing generation again holds that freshly activated job until another fresh activation!
            effects.handle(restored_net_off, "effect.generation.advance", {"reason": "post_restore_rekey"})
            with self.assertRaisesRegex(ValueError, "stale_activation_generation"):
                effects.handle(restored_net_off, "job.run_now", {"project_id": "proj-m2", "workflow_id": "wf-m2-preloss", "request_id": "rn-after-adv"})
        finally:
            restored_net_off.close()

        # 3. Revoked grant/approval authority enforced at assignment, validation, spend, and submit (incl. preapproved)!
        effects.handle(self.peer_a, "effect.grant.create", {
            "project_id": "proj-rev",
            "grant_id": "grant-by-a",
            "action_types": ["mail.send", "task.read"],
            "targets": ["msg-1", "proj-rev"],
            "max_uses": 5,
        })
        eff_preapp = effects.handle(self.peer_a, "effect.propose", {
            "project_id": "proj-rev",
            "operation_id": "op-preapp-b",
            "action_type": "mail.send",
            "target": "msg-1",
            "assigned_peer": self.peer_b.device_id,
            "recovery_generation": 1,
            "grant_id": "grant-by-a",
        })
        _approve(self.peer_a, eff_preapp, "app-by-a")

        wf_by_a = effects.handle(self.peer_a, "job.define", {
            "project_id": "proj-rev",
            "workflow_id": "wf-by-a",
            "name": "Activated By A",
            "assigned_peer": self.peer_b.device_id,
            "trigger": {"kind": "schedule", "cadence": "daily", "hour": 9, "minute": 0, "timezone": "UTC", "start_at": "2026-06-01T00:00:00Z"},
            "steps": [{"step_id": "s1", "action_type": "task.read", "target": "proj-rev", "preferred_peer": self.peer_b.device_id}],
        })
        effects.handle(self.peer_a, "job.activate", {
            "project_id": "proj-rev",
            "workflow_id": "wf-by-a",
            "definition_digest": wf_by_a["definition_digest"],
            "actor_channel": "owner_direct",
            "approval_id": "act-wf-by-a",
            "grant_id": "grant-by-a",
        })
        _replicate(self.peer_a, self.peer_b)

        # Revoke peer_a on peer_b via real Store revocation control
        self.peer_b.apply_controls([{
            "origin": self.peer_b.device_id,
            "tag": digest(["device", self.peer_a.device_id]),
            "deny": ["*"],
            "revocation": True,
        }])
        self.assertTrue(self.peer_b.revoked(self.peer_a.device_id))

        # Preapproved effect submit & guard on peer_b MUST fail because approver & grant author peer_a is revoked!
        with self.assertRaisesRegex(ValueError, "revoked"):
            effects.handle(self.peer_b, "effect.submit", {"project_id": "proj-rev", "operation_id": "op-preapp-b"})
        with self.assertRaisesRegex(ValueError, "revoked"):
            effects.guard(self.peer_b, "proj-rev", "op-preapp-b", lambda _d: {"outcome": "verified", "receipt": {"ok": 1}})

        # Replicated grant-by-a is fenced by Store on revocation (not usable at assignment or validation)
        with self.assertRaisesRegex(ValueError, "not found|revoked"):
            effects.handle(self.peer_b, "effect.propose", {
                "project_id": "proj-rev",
                "operation_id": "op-new-b",
                "action_type": "mail.send",
                "target": "msg-1",
                "assigned_peer": self.peer_b.device_id,
                "recovery_generation": 1,
                "grant_id": "grant-by-a",
            })

        # Also verify effects.py's own store.revoked(created_by_device) check at validation and spend (defense in depth!)
        visible_grant_data = {
            "grant_id": "grant-visible-rev",
            "project_id": "proj-rev",
            "action_types": ["mail.send"],
            "targets": ["msg-1"],
            "max_uses": 3,
            "cost_limit": None,
            "expires_at": None,
            "workflow_id": None,
            "recovery_generation": 1,
            "actor_channel": "owner_direct",
            "intent_digest": "0" * 64,
            "uses_consumed": 0,
            "consumed_operations": {},
            "revoked": False,
            "revoked_at": None,
            "revoked_reason": None,
            "created_at": "2026-06-01T00:00:00Z",
            "created_by_device": self.peer_a.device_id,
        }
        with self.assertRaisesRegex(ValueError, "authority revoked"):
            effects._check_grant_authority(self.peer_b, visible_grant_data)

        eff_nogrant = effects.handle(self.peer_b, "effect.propose", {
            "project_id": "proj-rev",
            "operation_id": "op-nogrant-b",
            "action_type": "mail.send",
            "target": "msg-1",
            "assigned_peer": self.peer_b.device_id,
            "recovery_generation": 1,
        })
        # Spend (_reserve_grant_use) MUST fail via store.revoked(created_by_device)!
        with self.assertRaisesRegex(ValueError, "authority revoked"):
            effects._reserve_grant_use(
                self.peer_b,
                "proj-rev",
                {"data": visible_grant_data, "revision": "0" * 64},
                eff_nogrant,
                now="2026-06-01T09:00:00Z",
                request_id="spend-rev",
            )
        # Approve referencing fenced grant-by-a fails!
        with self.assertRaisesRegex(ValueError, "not found|revoked"):
            _approve(self.peer_b, eff_nogrant, "app-b-with-revoked-grant", grant_id="grant-by-a")

        # Workflow activated by / bound to revoked peer_a is held on schedule_tick and refused on run_now!
        t_rev = effects.handle(self.peer_b, "job.schedule_tick", {"project_id": "proj-rev", "workflow_id": "wf-by-a", "now": "2026-06-01T09:05:00Z"})
        self.assertEqual(t_rev["created_runs"], [])
        self.assertEqual(t_rev["held_stale_approval"][0]["workflow_id"], "wf-by-a")
        with self.assertRaisesRegex(ValueError, "revoked"):
            effects.handle(self.peer_b, "job.run_now", {"project_id": "proj-rev", "workflow_id": "wf-by-a", "request_id": "rn-rev"})


if __name__ == "__main__":
    unittest.main()

"""Focused disposable tests for tools.maven.herdr_install (safe Herdr overlay stage/install/upgrade/restore/uninstall)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import unittest
from uuid import uuid4

from tools.maven import herdr_install


class HerdrInstallTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="mh-herdr-inst-", dir="/tmp")
        self.base = Path(self._tmp.name).resolve()
        os.chmod(self.base, 0o700)

        self.profile_root = self.base / "profile"
        self.profile_root.mkdir(mode=0o700)

        self.herdr_home = self.base / "herdr-home"
        self.herdr_home.mkdir(mode=0o700)

        # Populate realistic pre-existing Herdr shipped & user files that MUST NEVER be touched.
        (self.herdr_home / "layouts").mkdir(mode=0o700)
        (self.herdr_home / "mods" / "sheet-tabs").mkdir(parents=True, mode=0o700)
        (self.herdr_home / "themes").mkdir(mode=0o700)
        self.user_settings = self.herdr_home / "settings.json"
        self.user_settings.write_text('{"zoom": 1, "font_ligatures": false}\n', encoding="utf-8")
        self.shipped_layout = self.herdr_home / "layouts" / "main.json"
        self.shipped_layout.write_text('{"id": "root", "title": "Herdr"}\n', encoding="utf-8")
        self.shipped_mod = self.herdr_home / "mods" / "sheet-tabs" / "main.js"
        self.shipped_mod.write_text("// shipped Herdr mod\n", encoding="utf-8")

        self.helper_bin = self.base / "bin" / "maven"
        self.helper_bin.parent.mkdir(mode=0o700)
        self.helper_bin.write_text(
            f"#!/bin/sh\nexec {sys.executable!r} -B -m tools.maven.cli \"$@\"\n",
            encoding="utf-8",
        )
        os.chmod(self.helper_bin, 0o700)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _assert_shipped_and_user_untouched(self) -> None:
        self.assertEqual(self.user_settings.read_text(encoding="utf-8"), '{"zoom": 1, "font_ligatures": false}\n')
        self.assertEqual(self.shipped_layout.read_text(encoding="utf-8"), '{"id": "root", "title": "Herdr"}\n')
        self.assertEqual(self.shipped_mod.read_text(encoding="utf-8"), "// shipped Herdr mod\n")

    def test_stage_install_verify_permissions_and_drift_protection(self) -> None:
        # 1. Stage via cli._stage directly into a fresh destination outside profile_root
        proj_a = str(uuid4())
        stage_dir = self.base / "staged-review"
        staged = herdr_install.stage_overlay(self.profile_root, stage_dir, self.helper_bin, project=proj_a)
        self.assertEqual(staged["status"], "staged_only")
        self.assertEqual(staged["binding"]["runtime_root"], str(self.profile_root))
        self.assertEqual(staged["binding"]["helper_bin"], str(self.helper_bin))
        self.assertEqual(staged["binding"]["project_id"], proj_a)
        self.assertIn("layouts/maven-nexus.json", staged["files"])
        self.assertIn("themes/maven-nexus.json", staged["files"])
        self.assertIn("mods/maven-nexus/main.js", staged["files"])
        self.assertIn("mods/maven-companion/main.js", staged["files"])

        # 2. Status starts uninstalled
        st0 = herdr_install.status(self.herdr_home)
        self.assertEqual(st0["state"], "uninstalled")
        self.assertFalse(st0["installed"])

        # 3. Dry run does not write anything
        dry = herdr_install.install_overlay(
            self.profile_root, self.helper_bin, self.herdr_home, dry_run=True
        )
        self.assertEqual(dry["status"], "dry_run")
        self.assertEqual(herdr_install.status(self.herdr_home)["state"], "uninstalled")

        # 4. Real install into isolated temp herdr_home (with real herdr-app check when installed)
        herdr_bin = shutil.which("herdr-app")
        inst = herdr_install.install_overlay(
            self.profile_root,
            self.helper_bin,
            self.herdr_home,
            verify=herdr_bin is not None,
            herdr_bin=herdr_bin,
        )
        self.assertEqual(inst["status"], "installed")
        self.assertEqual(inst["binding"]["runtime_root"], str(self.profile_root))
        self.assertEqual(inst["binding"]["helper_bin"], str(self.helper_bin))
        self.assertIsNotNone(inst["backup_id"])
        if herdr_bin is not None:
            self.assertTrue(inst["verified"])
            self.assertTrue(inst["verify_result"]["herdr_app_checked"])

        # Verify private permissions on all managed files (0600) and managed dirs (0700)
        for rel in ("layouts/maven-nexus.json", "themes/maven-nexus.json", "mods/maven-nexus/main.js", "mods/maven-companion/main.js"):
            mode = stat.S_IMODE((self.herdr_home / rel).lstat().st_mode)
            self.assertEqual(mode, 0o600, f"{rel} should have 0600 permissions, got {oct(mode)}")
        for drel in ("mods/maven-nexus", "mods/maven-companion", ".maven-overlay", ".maven-overlay/backups"):
            mode = stat.S_IMODE((self.herdr_home / drel).lstat().st_mode)
            self.assertEqual(mode, 0o700, f"{drel} should have 0700 permissions, got {oct(mode)}")

        self._assert_shipped_and_user_untouched()
        st1 = herdr_install.status(self.herdr_home)
        self.assertEqual(st1["state"], "intact")
        self.assertTrue(st1["installed"])

        # 5. Second install without force refuses cleanly
        with self.assertRaises(ValueError):
            herdr_install.install_overlay(self.profile_root, self.helper_bin, self.herdr_home)

        # 6. Upgrade with identical inputs is a clean up_to_date no-op
        up0 = herdr_install.upgrade_overlay(self.profile_root, self.helper_bin, self.herdr_home)
        self.assertEqual(up0["status"], "up_to_date")

        # 7. Local edit triggers drift detection; upgrade & uninstall refuse unless force=True
        layout_file = self.herdr_home / "layouts" / "maven-nexus.json"
        layout_file.write_text(layout_file.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        st_drift = herdr_install.status(self.herdr_home)
        self.assertEqual(st_drift["state"], "drifted")
        self.assertEqual(st_drift["modified"], ["layouts/maven-nexus.json"])

        with self.assertRaises(ValueError):
            herdr_install.upgrade_overlay(self.profile_root, self.helper_bin, self.herdr_home)
        with self.assertRaises(ValueError):
            herdr_install.uninstall_overlay(self.herdr_home)

        # 8. Forced upgrade backs up drifted state and installs new project binding cleanly
        up1 = herdr_install.upgrade_overlay(
            self.profile_root, self.helper_bin, self.herdr_home, project=proj_a, force=True
        )
        self.assertEqual(up1["status"], "upgraded")
        self.assertEqual(up1["binding"]["project_id"], proj_a)
        self.assertEqual(herdr_install.status(self.herdr_home)["state"], "intact")
        self._assert_shipped_and_user_untouched()

        # 9. Restore to pre-install backup cleanly removes all MAVEN files while keeping user/shipped files
        res_clean = herdr_install.restore_overlay(self.herdr_home, backup_id=inst["backup_id"])
        self.assertEqual(res_clean["status"], "restored")
        self.assertEqual(res_clean["restored_file_count"], 0)
        self.assertFalse(res_clean["restored_manifest"])
        self.assertEqual(herdr_install.status(self.herdr_home)["state"], "uninstalled")
        self.assertFalse((self.herdr_home / "layouts" / "maven-nexus.json").exists())
        self.assertFalse((self.herdr_home / "mods" / "maven-nexus").exists())
        self._assert_shipped_and_user_untouched()

    def test_uninstall_restore_roundtrip_and_auto_rollback_on_verify_failure(self) -> None:
        inst = herdr_install.install_overlay(self.profile_root, self.helper_bin, self.herdr_home)
        self.assertEqual(inst["status"], "installed")

        # Uninstall creates backup and removes MAVEN files only
        uninst = herdr_install.uninstall_overlay(self.herdr_home)
        self.assertEqual(uninst["status"], "uninstalled")
        self.assertGreater(uninst["removed_file_count"], 0)
        self.assertEqual(herdr_install.status(self.herdr_home)["state"], "uninstalled")
        self._assert_shipped_and_user_untouched()

        # Restore latest backup brings intact overlay right back
        restored = herdr_install.restore_overlay(self.herdr_home)
        self.assertEqual(restored["status"], "restored")
        self.assertTrue(restored["restored_manifest"])
        self.assertEqual(herdr_install.status(self.herdr_home)["state"], "intact")

        # Simulate a post-install verify failure during upgrade -> automatic rollback preserves prior version!
        proj_b = str(uuid4())
        marker = self.base / "verify-count"
        bad_checker = self.base / "bin" / "fail-post-herdr-app"
        bad_checker.write_text(
            f"#!/bin/sh\n"
            f"if [ ! -f {str(marker)!r} ]; then\n"
            f"  echo 1 > {str(marker)!r}\n"
            f"  exit 0\n"
            f"fi\n"
            f"n=$(cat {str(marker)!r})\n"
            f"if [ \"$n\" = \"1\" ]; then\n"
            f"  echo 2 > {str(marker)!r}\n"
            f"  exit 0\n"
            f"fi\n"
            f"echo 'simulated post-install check failure' >&2\n"
            f"exit 1\n",
            encoding="utf-8",
        )
        os.chmod(bad_checker, 0o700)

        with self.assertRaises(ValueError):
            herdr_install.upgrade_overlay(
                self.profile_root,
                self.helper_bin,
                self.herdr_home,
                project=proj_b,
                verify=True,
                herdr_bin=bad_checker,
            )
        st_after = herdr_install.status(self.herdr_home)
        self.assertEqual(st_after["state"], "intact")
        self.assertIsNone(st_after["binding"]["project_id"])
        self._assert_shipped_and_user_untouched()

    def test_security_guards_symlinks_overlap_unmanaged_conflict_and_corrupt_backup(self) -> None:
        # 1. Overlap between herdr_home and profile_root rejected
        with self.assertRaises(ValueError):
            herdr_install.install_overlay(self.profile_root, self.helper_bin, self.profile_root / "sub")

        # 2. Relative herdr_home rejected
        with self.assertRaises(ValueError):
            herdr_install.status("relative/herdr")

        # 3. Symlinked managed target rejected
        sym_home = self.base / "sym-home"
        (sym_home / "layouts").mkdir(parents=True, mode=0o700)
        target_outside = self.base / "outside.json"
        target_outside.write_text("{}", encoding="utf-8")
        (sym_home / "layouts" / "maven-nexus.json").symlink_to(target_outside)
        with self.assertRaises(ValueError):
            herdr_install.install_overlay(self.profile_root, self.helper_bin, sym_home, force=True)

        # 4. Unmanaged pre-existing maven-nexus.json rejected without force, backed up with force
        conflict_home = self.base / "conflict-home"
        (conflict_home / "layouts").mkdir(parents=True, mode=0o700)
        custom_layout = conflict_home / "layouts" / "maven-nexus.json"
        custom_layout.write_text('{"custom": true}\n', encoding="utf-8")
        self.assertEqual(herdr_install.status(conflict_home)["state"], "unmanaged_conflict")
        with self.assertRaises(ValueError):
            herdr_install.install_overlay(self.profile_root, self.helper_bin, conflict_home)
        forced = herdr_install.install_overlay(self.profile_root, self.helper_bin, conflict_home, force=True)
        self.assertEqual(forced["status"], "installed")

        # 5. Corrupting a backup file causes restore_overlay to reject BEFORE touching conflict_home
        b_file = conflict_home / ".maven-overlay" / "backups" / forced["backup_id"] / "files" / "layouts" / "maven-nexus.json"
        b_file.write_text('{"tampered": true}\n', encoding="utf-8")
        with self.assertRaises(ValueError) as ctx:
            herdr_install.restore_overlay(conflict_home, backup_id=forced["backup_id"])
        self.assertIn("sha-256", str(ctx.exception).lower())
        # Original intact installation untouched after rejected tampered restore
        self.assertEqual(herdr_install.status(conflict_home)["state"], "intact")

        # 6. Traversal backup_id rejected
        with self.assertRaises(ValueError):
            herdr_install.restore_overlay(conflict_home, backup_id="../evil")


if __name__ == "__main__":
    unittest.main()

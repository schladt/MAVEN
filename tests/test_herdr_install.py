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
from unittest.mock import patch
from uuid import uuid4

from tools.maven import cli, herdr_install
from tests.herdr_panels import desktop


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
        desktop(self.herdr_home)
        self.originals = {p: p.read_bytes() for p in (self.herdr_home / "mods").glob("*/*.js")}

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
        for path, original in self.originals.items():
            self.assertEqual(path.read_bytes(), original)

    def test_native_anchor_drift_stops_before_replacing_anything(self):
        args = self.profile_root, self.helper_bin, self.herdr_home
        herdr_install.install_overlay(*args)
        before = herdr_install.status(self.herdr_home)
        for path in (self.shipped_mod, self.herdr_home / 'mods/files/main.js'):
            path.write_text('// incompatible release')
            with self.assertRaisesRegex(ValueError, 'Unsupported Herdr'):
                herdr_install.upgrade_overlay(*args)
            self.assertEqual(herdr_install.status(self.herdr_home), before)
            path.write_bytes(self.originals[path])
        (self.herdr_home / 'mods/maven-tabs/custom.js').write_text('owned')
        with self.assertRaisesRegex(ValueError, 'drift'):
            herdr_install.upgrade_overlay(*args)

    @unittest.skipUnless(shutil.which('node'), 'Node required for click simulation')
    def test_command_click_targets_only_the_rendered_local_context(self):
        import subprocess
        herdr_install.install_overlay(self.profile_root, self.helper_bin, self.herdr_home)
        files = (self.herdr_home / 'mods/maven-files/main.js').read_text()
        script = files[files.index('const under = '):].replace('export default class', 'class')
        subprocess.run(['node', '--input-type=module', '-e', '''
import assert from 'node:assert/strict';
class View {}
const div = () => ({id() {return this}, when() {return this}, on_click(fn) {return fn}});
const calls = [];
let code = 0;
const exec = async (...args) => { calls.push(args); return {code}; };
const window = () => ({platform: 'macos'});
let checking = () => false;
''' + script + '''
let pending;
const f = new Fixture(), cx = {stop_propagation(){}, notify(){}, spawn(fn){pending = fn(cx)}};
f.context = {cwd: '/dir with spaces/$()'};
f.entry = {dir: false};
const click = f.render();
const cmd = {modifiers:{platform:true}};
click(cmd,cx);
f.entry = {dir: true};
f.render()(cmd,cx);
f.context = {cwd:'/dir with spaces/$()',on:'remote'};
click(cmd,cx);
f.render()(cmd,cx);
assert.deepEqual(calls, [
  ['/usr/bin/open',['-t','--','/dir with spaces/$()/x']],
  ['/usr/bin/open',['-a','Finder','--','/dir with spaces/$()/x']]]);
f.toggle = path => calls.push(path);
assert.match(f.context.openError, /own machine/);
f.render()({},cx);
assert.equal(calls.at(-1),'x');
f.context = {cwd:'/local'};
code = 1;
f.render()(cmd,cx);
await pending;
assert.match(f.context.openError, /Could not open/);
code = 0;
f.render()(cmd,cx);
await pending;
assert.equal(f.context.openError,null);
checking = () => true;
f.render()(cmd,cx);
assert.equal(calls.length,5);
'''], check=True, timeout=5)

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
        self.assertFalse((stage_dir / "herdr/mods/maven-companion").exists())
        self.assertEqual(staged["mcp_argv"][-2:], ["--project", proj_a])
        parts = self._parts(Path(staged["herdr_dir"]))
        self.assertEqual(parts["workspace"]["projectId"], proj_a)
        self.assertTrue(all(props["projectId"] == proj_a for props in parts.values()))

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
        layout = json.loads((self.herdr_home / 'layouts/maven-nexus.json').read_bytes())
        def mods(node):
            yield node.get('content', {}).get('mod')
            for child in node.get('children', []):
                yield from mods(child)
        self.assertTrue({'maven-tabs', 'maven-files', 'changes'} <= set(mods(layout)))
        self.assertEqual(inst["binding"]["runtime_root"], str(self.profile_root))
        self.assertEqual(inst["binding"]["helper_bin"], str(self.helper_bin))
        self.assertIsNotNone(inst["backup_id"])
        if herdr_bin is not None:
            self.assertTrue(inst["verified"])
            self.assertTrue(inst["verify_result"]["herdr_app_checked"])

        # Verify private permissions on all managed files (0600) and managed dirs (0700)
        for rel in staged["files"]:
            mode = stat.S_IMODE((self.herdr_home / rel).lstat().st_mode)
            self.assertEqual(mode, 0o600, f"{rel} should have 0600 permissions, got {oct(mode)}")
        for drel in ("mods/maven-nexus", ".maven-overlay", ".maven-overlay/backups"):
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

    def _parts(self, home):
        parts = {}
        def collect(node):
            if node.get("mod") == "maven-nexus":
                props = node["props"]
                parts[props["part"]] = props
            return node
        json.loads((home / "layouts/maven-nexus.json").read_bytes(), object_hook=collect)
        return parts

    def _previous_overlay(self):
        project = str(uuid4())
        herdr_install.install_overlay(self.profile_root, self.helper_bin, self.herdr_home)
        mod = self.herdr_home / "mods/maven-companion"
        mod.mkdir()
        layout = self.herdr_home / "layouts/maven-nexus.json"
        tree = json.loads(layout.read_bytes())
        tree["children"].append({"content": {"mod": mod.name, "props": {"projectId": project}}})
        layout.write_text(json.dumps(tree))
        receipt = self.herdr_home / ".maven-overlay/manifest.json"
        manifest = json.loads(receipt.read_bytes())
        manifest["binding"]["project_id"] = project
        files = manifest["files"]
        for name in ("main.js", "mod.json", "protocol.js"):
            (mod / name).write_text("{}")
            files[f"mods/maven-companion/{name}"] = herdr_install._sha256_file(mod / name)
        files["layouts/maven-nexus.json"] = herdr_install._sha256_file(layout)
        manifest["overlay_digest"] = herdr_install._overlay_digest(files)
        receipt.write_text(json.dumps(manifest))
        return project, mod

    def test_upgrade_retires_only_receipted_mod_and_restores_pin_in_both_directions(self):
        project, mod = self._previous_overlay()
        args = self.profile_root, self.helper_bin, self.herdr_home
        self.assertEqual(herdr_install.status(self.herdr_home)["state"], "intact")
        self.assertEqual(herdr_install.upgrade_overlay(*args, dry_run=True)["binding"]["project_id"], project)
        self.assertTrue(mod.exists())
        result = herdr_install.upgrade_overlay(*args)
        self.assertFalse(mod.exists())
        self.assertEqual(self._parts(self.herdr_home)["workspace"]["projectId"], project)
        self.assertEqual(herdr_install.upgrade_overlay(*args)["status"], "up_to_date")
        herdr_install.restore_overlay(self.herdr_home, backup_id=result["backup_id"])
        self.assertEqual((mod / "main.js").read_text(), "{}")
        self.assertEqual(herdr_install.status(self.herdr_home)["binding"]["project_id"], project)
        self.assertEqual(herdr_install.upgrade_overlay(*args)["status"], "upgraded")
        self.assertFalse(mod.exists())
        self._assert_shipped_and_user_untouched()

    def test_changed_receipt_cannot_claim_an_extra_file_for_retirement(self):
        _, mod = self._previous_overlay()
        extra = mod / "owner.txt"
        extra.write_text("mine")
        receipt = self.herdr_home / ".maven-overlay/manifest.json"
        manifest = json.loads(receipt.read_bytes())
        manifest["files"]["mods/maven-companion/owner.txt"] = herdr_install._sha256_file(extra)
        receipt.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "digest"):
            herdr_install.upgrade_overlay(self.profile_root, self.helper_bin, self.herdr_home)
        self.assertEqual(extra.read_text(), "mine")

    def test_retired_mod_edits_and_custom_files_are_never_adopted(self):
        _, mod = self._previous_overlay()
        args = self.profile_root, self.helper_bin, self.herdr_home
        extra = mod / "owner.txt"
        extra.write_text("mine")
        with self.assertRaisesRegex(ValueError, "drift"):
            herdr_install.upgrade_overlay(*args)
        self.assertEqual(extra.read_text(), "mine")
        extra.unlink()
        (mod / "main.js").write_text("edited")
        with self.assertRaisesRegex(ValueError, "drift"):
            herdr_install.upgrade_overlay(*args)
        self.assertEqual((mod / "main.js").read_text(), "edited")
        (mod / "main.js").write_text("{}")
        result = herdr_install.upgrade_overlay(*args)
        mod.mkdir()
        extra.write_text("custom")
        with self.assertRaisesRegex(ValueError, "Unmanaged"):
            herdr_install.restore_overlay(self.herdr_home, backup_id=result["backup_id"])
        herdr_install.uninstall_overlay(self.herdr_home)
        herdr_install.install_overlay(*args)
        self.assertEqual(extra.read_text(), "custom")

    def test_ui_ticket_uses_restricted_project_scope(self):
        project = str(uuid4())
        with patch.object(cli, "request", return_value={}) as call, patch.object(cli, "emit"):
            self.assertEqual(cli.main(["--root", str(self.profile_root), "ui-ticket",
                                       "--scope", "ui.project", "--project", project]), 0)
        call.assert_called_once_with(self.profile_root, "ui.ticket", {"scope": "ui.project", "project_id": project})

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
        herdr_install.uninstall_overlay(self.herdr_home)
        project, mod = self._previous_overlay()
        proj_b = str(uuid4())
        marker = self.base / "verify-count"
        bad_checker = self.base / "bin" / "fail-post-herdr-app"
        bad_checker.write_text(
            f"#!/bin/sh\n"
            f"case \"$2\" in */maven-nexus) ;; *) exit 0;; esac\n"
            f"if [ ! -f {str(marker)!r} ]; then echo 1 > {str(marker)!r}; exit 0; fi\n"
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
        self.assertEqual(st_after["binding"]["project_id"], project)
        self.assertEqual((mod / "main.js").read_text(), "{}")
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
        desktop(conflict_home)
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

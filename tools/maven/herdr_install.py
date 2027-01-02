"""Safe, reversible staging, installation, upgrade, and restoration of MAVEN Herdr overlays.

Manages ONLY MAVEN-owned overlay paths inside a Herdr home directory:
  - layouts/maven-nexus.json
  - themes/maven-nexus.json
  - mods/maven-nexus/**
  - mods/maven-tabs/** and mods/maven-files/** (derived locally)
  - .maven-overlay/{manifest.json, backups/<backup_id>/}

Never modifies Herdr shipped layouts/mods or user files (settings.json, keys.json,
shared.json, layouts/.state, or unrelated layouts/mods/themes).
Uses tools.maven.cli._stage for layout prop binding, enforces private permissions
(0700 dirs, 0600 files), rejects symlinks/path traversal, detects local drift,
creates checksummed pre-change backups, and rolls back automatically on failure.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from typing import Any

OVERLAY_SCHEMA_VERSION = 1
META_DIR_NAME = ".maven-overlay"
MANIFEST_NAME = "manifest.json"
BACKUPS_DIR_NAME = "backups"
BACKUP_META_NAME = "backup.json"

MANAGED_SINGLE_FILES = (
    "layouts/maven-nexus.json",
    "themes/maven-nexus.json",
)
MANAGED_MOD_DIRS = ("mods/maven-nexus", "mods/maven-tabs", "mods/maven-files")
OVERLAY_FILES = MANAGED_SINGLE_FILES + tuple(
    f"mods/maven-nexus/{name}" for name in (
        "mod.json", "main.js", "protocol.js", "views.js", "details.js", "discuss.js", "reconcile.js", "versions.js", "wordmark.svg",
    )
)
# Older receipts and their backups can own this directory. Its name alone never does.
_RETIRED_MOD = "mods/maven-companion"
# Editor/type files automatically rewritten by Herdr App and `herdr-app check`.
HERDR_GENERATED_MOD_FILES = frozenset({
    "gpui-kit.d.ts",
    "herdr.d.ts",
    "jsconfig.json",
})

_DIR_MODE = 0o700
_FILE_MODE = 0o600
_BACKUP_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _overlay_digest(file_hashes: dict[str, str]) -> str:
    return _sha256_bytes(_canonical_json(file_hashes).encode("utf-8"))


def default_herdr_home() -> Path:
    """Resolve the default Herdr home from HERDR_APP_HOME or ~/.config/herdr-app."""
    env_home = os.environ.get("HERDR_APP_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser().absolute()
    return (Path.home() / ".config" / "herdr-app").absolute()


def _resolve_herdr_home(herdr_home: Path | str | None) -> Path:
    raw = default_herdr_home() if herdr_home is None else Path(herdr_home).expanduser()
    if not str(raw).strip():
        raise ValueError("herdr_home must be a non-empty path")
    if not raw.is_absolute():
        raise ValueError("herdr_home must be an absolute path")
    if raw.is_symlink():
        raise ValueError("Refusing symlinked herdr_home directory")
    if raw.exists() and not raw.is_dir():
        raise ValueError("herdr_home must be a directory")
    return raw.resolve() if raw.exists() else raw.parent.resolve() / raw.name


def _mod_dirs(files: dict[str, str]) -> tuple[str, ...]:
    if any(rel.startswith(_RETIRED_MOD + "/") for rel in files):
        return (*MANAGED_MOD_DIRS, _RETIRED_MOD)
    return MANAGED_MOD_DIRS


def _validate_rel_managed(rel: str) -> str:
    if not isinstance(rel, str) or not rel or "\x00" in rel or rel.startswith("/") or "\\" in rel:
        raise ValueError(f"Invalid managed relative path: {rel!r}")
    parts = Path(rel).parts
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"Path traversal rejected in managed path: {rel!r}")
    if rel in MANAGED_SINGLE_FILES:
        return rel
    for mod_dir in (*MANAGED_MOD_DIRS, _RETIRED_MOD):
        if rel.startswith(mod_dir + "/"):
            return rel
    raise ValueError(f"Path outside MAVEN-managed Herdr overlay scope: {rel!r}")


def _assert_no_symlink_chain(base: Path, rel: str) -> Path:
    cur = base
    if cur.is_symlink():
        raise ValueError(f"Refusing symlink at {cur}")
    for part in Path(rel).parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Refusing symlink at managed overlay path {cur}")
    return cur


def _assert_dir_tree_no_symlinks(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"Refusing symlink at {path}")
    if not path.exists():
        return
    if not path.is_dir():
        raise ValueError(f"Expected directory at managed path {path}")
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        dp = Path(dirpath)
        for name in dirnames + filenames:
            child = dp / name
            if child.is_symlink():
                raise ValueError(f"Refusing symlink inside managed overlay directory: {child}")


def _assert_not_overlapping(herdr_home: Path, root: Path) -> None:
    hr = herdr_home.resolve() if herdr_home.exists() else herdr_home.parent.resolve() / herdr_home.name
    rr = root.resolve()
    if hr == rr or hr.is_relative_to(rr) or rr.is_relative_to(hr):
        raise ValueError("herdr_home and MAVEN profile root must not overlap")


def _ensure_private_dir(path: Path, *, chmod_existing: bool = False) -> None:
    if path.is_symlink():
        raise ValueError(f"Refusing symlink directory {path}")
    if path.exists():
        if not path.is_dir():
            raise ValueError(f"Expected directory at {path}")
        if chmod_existing:
            os.chmod(path, _DIR_MODE)
    else:
        path.mkdir(mode=_DIR_MODE, parents=False)
        os.chmod(path, _DIR_MODE)


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    if dest.is_symlink():
        raise ValueError(f"Refusing to overwrite symlink {dest}")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, _FILE_MODE)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, dest)
        os.chmod(dest, _FILE_MODE)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _atomic_write_json(dest: Path, payload: dict[str, Any]) -> None:
    raw = (json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    _atomic_write_bytes(dest, raw)


def _harden_tree_permissions(root_dir: Path) -> None:
    for dirpath, dirnames, filenames in os.walk(root_dir, followlinks=False):
        dp = Path(dirpath)
        if dp.is_symlink():
            raise ValueError(f"Refusing symlink in staged tree: {dp}")
        os.chmod(dp, _DIR_MODE)
        for name in filenames:
            fp = dp / name
            if fp.is_symlink():
                raise ValueError(f"Refusing symlink in staged tree: {fp}")
            os.chmod(fp, _FILE_MODE)


def _collect_managed_files(base: Path, manifest: dict[str, Any] | None = None) -> dict[str, str]:
    """Return {rel_posix_path: sha256} for all MAVEN-managed files present under base."""
    found: dict[str, str] = {}
    for rel in MANAGED_SINGLE_FILES:
        p = _assert_no_symlink_chain(base, rel)
        if p.exists():
            if not p.is_file():
                raise ValueError(f"Managed file path is not a regular file: {p}")
            found[rel] = _sha256_file(p)
    for mod_rel in _mod_dirs(manifest["files"] if manifest else {}):
        mod_dir = _assert_no_symlink_chain(base, mod_rel)
        if not mod_dir.exists():
            continue
        _assert_dir_tree_no_symlinks(mod_dir)
        for dirpath, _dirnames, filenames in os.walk(mod_dir, followlinks=False):
            for fname in sorted(filenames):
                if Path(dirpath) == mod_dir and fname in HERDR_GENERATED_MOD_FILES:
                    continue
                fp = Path(dirpath) / fname
                if not fp.is_file():
                    raise ValueError(f"Managed file path is not a regular file: {fp}")
                rel = fp.relative_to(base).as_posix()
                _validate_rel_managed(rel)
                found[rel] = _sha256_file(fp)
    return dict(sorted(found.items()))


def _extract_layout_binding(layout_path: Path) -> dict[str, Any]:
    if not layout_path.is_file():
        return {"runtime_root": None, "helper_bin": None, "project_id": None}
    try:
        tree = json.loads(layout_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"runtime_root": None, "helper_bin": None, "project_id": None}

    runtime_root = None
    helper_bin = None
    project_id = None

    def walk(node: Any) -> None:
        nonlocal runtime_root, helper_bin, project_id
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            p = node.get("props")
            if node.get("mod") == "maven-nexus" and isinstance(p, dict) and p.get("part") == "workspace":
                runtime_root = p.get("runtimeRoot")
                helper_bin = p.get("helperBin")
                project_id = p.get("projectId")
            for v in node.values():
                walk(v)

    walk(tree)
    return {"runtime_root": runtime_root, "helper_bin": helper_bin, "project_id": project_id}


def _meta_dir(herdr_home: Path) -> Path:
    return _assert_no_symlink_chain(herdr_home, META_DIR_NAME)


def _manifest_path(herdr_home: Path) -> Path:
    return _meta_dir(herdr_home) / MANIFEST_NAME


def _backups_dir(herdr_home: Path) -> Path:
    return _meta_dir(herdr_home) / BACKUPS_DIR_NAME


def _read_manifest(herdr_home: Path) -> dict[str, Any] | None:
    mp = _manifest_path(herdr_home)
    if mp.is_symlink():
        raise ValueError(f"Refusing symlinked manifest {mp}")
    if not mp.exists():
        return None
    try:
        data = json.loads(mp.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Corrupt MAVEN overlay manifest at {mp}: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema_version") != OVERLAY_SCHEMA_VERSION:
        raise ValueError(f"Unsupported MAVEN overlay manifest schema at {mp}")
    files = data.get("files")
    if not isinstance(files, dict):
        raise ValueError("Invalid manifest files map")
    for rel, digest in files.items():
        _validate_rel_managed(rel)
        if not isinstance(digest, str) or len(digest) != 64:
            raise ValueError(f"Invalid digest in manifest for {rel!r}")
    if data.get("overlay_digest") != _overlay_digest(files):
        raise ValueError(f"Overlay file list differs from its recorded digest at {mp}")
    return data


def _list_backups(herdr_home: Path) -> list[dict[str, Any]]:
    bdir = _backups_dir(herdr_home)
    if bdir.is_symlink() or not bdir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for entry in sorted(bdir.iterdir(), reverse=True):
        if entry.is_symlink() or not entry.is_dir() or not _BACKUP_ID_RE.fullmatch(entry.name):
            continue
        meta_file = entry / BACKUP_META_NAME
        if meta_file.is_symlink() or not meta_file.is_file():
            continue
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        out.append({
            "backup_id": entry.name,
            "created_at": meta.get("created_at"),
            "created_at_ns": int(meta.get("created_at_ns") or 0),
            "reason": meta.get("reason"),
            "file_count": len(meta.get("files") or {}),
            "had_manifest": meta.get("previous_manifest") is not None,
        })
    out.sort(key=lambda item: (item["created_at_ns"], item["backup_id"]), reverse=True)
    return out


# Herdr exposes no extension point for its tab strip or Files rows. Adapt the
# installed sources in staging only. No shipped mod is distributed or edited.
_TAB_TOGGLE = """
function nexusTab() {
  const selected = spaces().find(s => s.active)?.tabs.find(t => t.active);
  return selected && panes().some(p => p.tab === selected.id && p.mod === "maven-nexus");
}

function toggleNexus() {
  if (nexusTab()) run("maven-nexus.dock");
  else run("layout.toggle", { id: "nexus-workspace" });
}
"""

_TAB_BUTTON = """
        .child(h_flex().id("panel-nexus").h(28).px(9).flex_none().items_center().rounded(7)
          .accessibility_label("Nexus").tooltip("Toggle Nexus").text_size(12.5)
          .when(nexusTab() || !findNode(root, "nexus-workspace")?.hidden, el => el.bg(t.selected))
          .text_color(t.foreground).hover(s => s.bg(t.hover)).on_mouse_down("left", stop)
          .on_click(toggleNexus).child(panelLabels ? "Nexus" : "N"))
"""

_FILE_CLICK = """
        .on_click((event, cx) => {
          if (checking() || !this.current(context)) return;
          context.openError = null;
          context.opening = null;
          if (!event.modifiers?.platform || window()?.platform !== "macos")
            return entry.dir ? this.toggle(path, cx) : this.show(path, cx);
          cx.stop_propagation();
          if (context.on || !context.cwd?.startsWith("/")) {
            context.openError = "Open this path on its own machine.";
            cx.notify();
            return;
          }
          const target = under(context.cwd, path);
          const opening = context.opening = { target };
          cx.notify();
          cx.spawn(async inner => {
            if (!this.current(context) || context.opening !== opening) return;
            const args = entry.dir ? ["-a", "Finder"] : ["-t"];
            const ok = await exec("/usr/bin/open", [...args, "--", target]).then(r => r.code === 0, () => false);
            if (!ok && this.current(context) && context.opening === opening) {
              context.openError = "Could not open this item. Check its location and permissions.";
              inner.notify();
            }
          });
        })
"""


def _desktop_panels(home: Path, staged: Path) -> None:
    def source(name):
        path = _assert_no_symlink_chain(home, "mods/" + name)
        if not path.is_file():
            raise ValueError(f"Missing Herdr mod {name}. Open Herdr once to provision its shipped mods, then retry.")
        return path.read_text(encoding="utf-8")

    def replace(text, anchor, value):
        if text.count(anchor) != 1:
            raise ValueError(f"Unsupported Herdr mod near {anchor[:50]!r}. Check Herdr and MAVEN versions; no files replaced.")
        return text.replace(anchor, value)

    tabs = source("sheet-tabs/main.js")
    tabs = replace(tabs, 'const panelWidths = ', 'const panelWidths = 64 + ')
    tabs = replace(tabs, 'const iconWidths = ', 'const iconWidths = 32 + ')
    tabs = replace(tabs, 'const tabWidth = tabRoom - ', 'const tabWidth = tabRoom - (panelIcons ? 0 : 32) - ')
    anchor = '.when(panelIcons && enabled.includes("changes"),'
    tabs = replace(tabs, anchor, _TAB_BUTTON + '        ' + anchor)
    tabs = replace(tabs, 'this.scroll = ScrollHandle.new();', '''this.scroll = ScrollHandle.new();
    if (!checking()) cx.spawn(async () => {
      for (;;) if (await nextCommand() === "toggle-nexus") toggleNexus();
    });''')
    tabs = 'import { nextCommand } from "herdr";\n' + tabs + _TAB_TOGGLE
    sidebar = source("sheet-tabs/sidebar.js")
    files = 'import { checking } from "herdr";\n' + source("files/main.js")
    anchor = 'const path = prefix ?'
    files = replace(files, anchor, 'const context = this.context;\n      ' + anchor)
    files = replace(files, '.on_click((_e, cx) => entry.dir ? this.toggle(path, cx) : this.show(path, cx))', _FILE_CLICK)
    anchor = '.when(!this.file, el => el.child(v_flex().id("files-tree")'
    files = replace(files, anchor, '''.when(Boolean(this.context?.openError), el => el.child(
        div().px(10).py(4).text_size(12).text_color(t.blocked).child(this.context.openError)))
      ''' + anchor)
    for name, script in (("maven-tabs", tabs), ("maven-files", files)):
        directory = staged / "mods" / name
        directory.mkdir()
        (directory / "main.js").write_text(script, encoding="utf-8")
        _atomic_write_json(directory / "mod.json", {"place": "none"})
    (staged / "mods/maven-tabs/sidebar.js").write_text(sidebar, encoding="utf-8")
    layout = staged / "layouts/maven-nexus.json"
    tree = json.loads(layout.read_bytes())

    def bind(node):
        if node["id"] in ("tabs", "files"):
            node["content"]["mod"] = "maven-" + node["id"]
        for child in node.get("children", ()):
            bind(child)

    bind(tree)
    _atomic_write_json(layout, tree)


def stage_overlay(
    root: Path | str,
    destination: Path | str,
    helper: Path | str,
    *,
    project: str | None = None,
    herdr_home: Path | None = None,
) -> dict[str, Any]:
    """Derive desktop controls only for a known target, not a portable wheel stage."""
    from .cli import _stage

    root_path = Path(root).expanduser().absolute()
    dest_path = Path(destination).expanduser().absolute()
    helper_path = Path(helper).expanduser().absolute()

    staged = _stage(root_path, project, dest_path, helper_path)
    herdr_dir = Path(staged["directory"]) / "herdr"
    if herdr_home is not None:
        _desktop_panels(herdr_home, herdr_dir)
    _harden_tree_permissions(herdr_dir)
    files = _collect_managed_files(herdr_dir)
    binding = _extract_layout_binding(herdr_dir / "layouts" / "maven-nexus.json")
    return {
        **staged,
        "herdr_dir": str(herdr_dir),
        "files": files,
        "overlay_digest": _overlay_digest(files),
        "binding": binding,
    }


def status(herdr_home: Path | str | None = None) -> dict[str, Any]:
    """Inspect MAVEN Herdr overlay installation state, drift, bindings, and available backups."""
    home = _resolve_herdr_home(herdr_home)
    manifest = _read_manifest(home) if home.exists() else None
    actual = _collect_managed_files(home, manifest) if home.exists() else {}
    # Use the recorded owner and project pin even if the layout was locally edited
    # or its previous version carried the pin on a different block.
    binding = manifest["binding"] if manifest else _extract_layout_binding(home / "layouts/maven-nexus.json")
    backups = _list_backups(home) if home.exists() else []

    if manifest is None:
        if not actual:
            state = "uninstalled"
        else:
            state = "unmanaged_conflict"
        return {
            "herdr_home": str(home),
            "state": state,
            "installed": False,
            "overlay_digest": None,
            "installed_at": None,
            "binding": binding,
            "modified": [],
            "missing": [],
            "extra": [],
            "unmanaged_existing": sorted(actual.keys()),
            "managed_file_count": len(actual),
            "backups": backups,
        }

    expected = manifest["files"]
    modified = sorted(rel for rel, sha in expected.items() if rel in actual and actual[rel] != sha)
    missing = sorted(rel for rel in expected if rel not in actual)
    extra = sorted(rel for rel in actual if rel not in expected)
    state = "intact" if not (modified or missing or extra) else "drifted"
    return {
        "herdr_home": str(home),
        "state": state,
        "installed": True,
        "overlay_digest": manifest.get("overlay_digest"),
        "installed_at": manifest.get("installed_at"),
        "binding": binding,
        "modified": modified,
        "missing": missing,
        "extra": extra,
        "unmanaged_existing": [],
        "managed_file_count": len(actual),
        "backups": backups,
    }


def verify_overlay(
    herdr_home: Path | str,
    *,
    herdr_bin: Path | str | None = None,
    timeout: int = 20,
) -> dict[str, Any]:
    """Validate Nexus assets and run an isolated `herdr-app check` when available."""
    home = _resolve_herdr_home(herdr_home)
    if not home.is_dir():
        raise ValueError(f"Overlay directory does not exist: {home}")

    files = _collect_managed_files(home)
    required = {*OVERLAY_FILES, "mods/maven-tabs/sidebar.js"}
    required.update(f"{directory}/{name}" for directory in MANAGED_MOD_DIRS for name in ("main.js", "mod.json"))
    missing = sorted(required - files.keys())
    if missing:
        raise ValueError(f"Overlay missing required files: {', '.join(missing)}")

    manifest = _read_manifest(home)
    if manifest and manifest["files"] != files:
        raise ValueError("Installed overlay differs from the Nexus files; inspect `maven herdr status`.")
    for rel in required:
        if not rel.endswith(".json"):
            continue
        try:
            parsed = json.loads((home / rel).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"Invalid JSON in {rel}: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError(f"Expected JSON object in {rel}")

    resolved_bin = str(herdr_bin) if herdr_bin is not None else shutil.which("herdr-app")
    mod_checks: dict[str, dict[str, Any]] = {}
    if resolved_bin:
        # Run herdr-app check against a disposable isolated copy so verification
        # never writes generated .d.ts/jsconfig.json files into herdr_home.
        with tempfile.TemporaryDirectory(prefix="maven-herdr-verify-") as tmp_dir:
            verify_home = Path(tmp_dir)
            os.chmod(verify_home, _DIR_MODE)
            for rel in files:
                src = home / rel
                dst = verify_home / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dst)
            _harden_tree_permissions(verify_home)
            env = {**os.environ, "HERDR_APP_HOME": str(verify_home)}
            for mod_rel in MANAGED_MOD_DIRS:
                mod_name = Path(mod_rel).name
                proc = subprocess.run(
                    [resolved_bin, "check", str(verify_home / mod_rel)],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                )
                mod_checks[mod_name] = {
                    "ok": proc.returncode == 0,
                    "returncode": proc.returncode,
                    "stdout": proc.stdout.strip(),
                    "stderr": proc.stderr.strip(),
                }
                if proc.returncode != 0:
                    raise ValueError(
                        f"herdr-app check failed for {mod_name} (rc={proc.returncode}): "
                        f"{(proc.stderr or proc.stdout).strip()}"
                    )

    return {
        "ok": True,
        "herdr_home": str(home),
        "file_count": len(files),
        "overlay_digest": _overlay_digest(files),
        "herdr_app_checked": bool(resolved_bin),
        "mod_checks": mod_checks,
    }


def _create_backup(herdr_home: Path, *, reason: str) -> dict[str, Any]:
    _ensure_private_dir(herdr_home, chmod_existing=False)
    meta = _meta_dir(herdr_home)
    _ensure_private_dir(meta, chmod_existing=True)
    broot = _backups_dir(herdr_home)
    _ensure_private_dir(broot, chmod_existing=True)

    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y%m%dT%H%M%S") + f".{now.microsecond:06d}Z"
    backup_id = f"{stamp}-{secrets.token_hex(4)}"
    bdir = broot / backup_id
    _ensure_private_dir(bdir, chmod_existing=True)
    files_dir = bdir / "files"
    _ensure_private_dir(files_dir, chmod_existing=True)

    previous_manifest = _read_manifest(herdr_home)
    existing_files = _collect_managed_files(herdr_home, previous_manifest)
    if previous_manifest and _RETIRED_MOD in _mod_dirs(previous_manifest["files"]):
        def retired(files):
            return {rel: sha for rel, sha in files.items() if rel.startswith(_RETIRED_MOD + "/")}
        if retired(previous_manifest["files"]) != retired(existing_files):
            raise ValueError(f"Local changes in {_RETIRED_MOD}; preserve them separately before removal.")
    for rel, sha in existing_files.items():
        src = herdr_home / rel
        dst = files_dir / rel
        for parent in reversed(dst.parents):
            if parent == files_dir or files_dir in parent.parents:
                _ensure_private_dir(parent, chmod_existing=True)
        data = src.read_bytes()
        if _sha256_bytes(data) != sha:
            raise ValueError(f"Managed file changed during backup: {rel}")
        _atomic_write_bytes(dst, data)

    meta_payload = {
        "schema_version": OVERLAY_SCHEMA_VERSION,
        "backup_id": backup_id,
        "created_at": _utc_now(),
        "created_at_ns": time.time_ns(),
        "reason": reason,
        "files": existing_files,
        "previous_manifest": previous_manifest,
    }
    _atomic_write_json(bdir / BACKUP_META_NAME, meta_payload)
    return meta_payload


def _apply_staged_files(staged_herdr: Path, herdr_home: Path, staged_files: dict[str, str]) -> None:
    """Copy staged managed overlay files into herdr_home safely, preserving sibling user files."""
    _ensure_private_dir(herdr_home, chmod_existing=False)
    for top_dir in ("layouts", "themes", "mods"):
        d = _assert_no_symlink_chain(herdr_home, top_dir)
        _ensure_private_dir(d, chmod_existing=False)

    # 1. Atomically install single managed files (layouts/maven-nexus.json, themes/maven-nexus.json).
    for rel in MANAGED_SINGLE_FILES:
        if rel not in staged_files:
            continue
        dest = _assert_no_symlink_chain(herdr_home, rel)
        _atomic_write_bytes(dest, (staged_herdr / rel).read_bytes())

    # 2. Replace each managed mod directory cleanly via sibling staging dir + swap.
    for mod_rel in MANAGED_MOD_DIRS:
        src_dir = staged_herdr / mod_rel
        dest_dir = _assert_no_symlink_chain(herdr_home, mod_rel)
        if dest_dir.exists():
            _assert_dir_tree_no_symlinks(dest_dir)
        mods_parent = dest_dir.parent
        tmp_new = Path(tempfile.mkdtemp(prefix=f".{dest_dir.name}.new.", dir=str(mods_parent)))
        tmp_old: Path | None = None
        try:
            shutil.rmtree(tmp_new)
            shutil.copytree(src_dir, tmp_new, symlinks=False)
            _harden_tree_permissions(tmp_new)
            if dest_dir.exists():
                tmp_old = mods_parent / f".{dest_dir.name}.old.{secrets.token_hex(4)}"
                os.replace(dest_dir, tmp_old)
            os.replace(tmp_new, dest_dir)
            if tmp_old is not None and tmp_old.exists():
                shutil.rmtree(tmp_old)
        except BaseException:
            if tmp_old is not None and tmp_old.exists() and not dest_dir.exists():
                try:
                    os.replace(tmp_old, dest_dir)
                except OSError:
                    pass
            if tmp_new.exists():
                shutil.rmtree(tmp_new, ignore_errors=True)
            raise


def _stage_in_temp(root: Path, helper: Path, project: str | None, home: Path) -> tuple[Path, dict[str, Any]]:
    """Run cli._stage in a private temporary directory guaranteed outside root."""
    root_resolved = root.resolve(strict=True)
    tmp_parent = Path(tempfile.mkdtemp(prefix="maven-herdr-stage-"))
    os.chmod(tmp_parent, _DIR_MODE)
    try:
        if tmp_parent.resolve().is_relative_to(root_resolved):
            raise ValueError("Temporary staging directory overlaps profile root")
        stage_dest = tmp_parent / "overlay"
        staged = stage_overlay(root_resolved, stage_dest, helper, project=project, herdr_home=home)
        return tmp_parent, staged
    except BaseException:
        shutil.rmtree(tmp_parent, ignore_errors=True)
        raise


def _install_or_upgrade(
    *,
    mode: str,
    root: Path | str,
    helper: Path | str,
    herdr_home: Path | str | None,
    project: str | None,
    force: bool,
    dry_run: bool,
    verify: bool,
    herdr_bin: Path | str | None,
) -> dict[str, Any]:
    root_path = Path(root).expanduser().absolute()
    if not root_path.is_dir():
        raise ValueError(f"MAVEN profile root does not exist: {root_path}")
    helper_path = Path(helper).expanduser().absolute()
    home = _resolve_herdr_home(herdr_home)
    _assert_not_overlapping(home, root_path)

    cur = status(home)
    if mode == "install":
        if cur["state"] in ("intact", "drifted") and not force:
            raise ValueError(
                f"MAVEN Herdr overlay is already installed ({cur['state']}) at {home}; use upgrade_overlay or pass force=True"
            )
        if cur["state"] == "unmanaged_conflict" and not force:
            raise ValueError(
                f"Unmanaged MAVEN overlay files already exist at {home}: {', '.join(cur['unmanaged_existing'])}; pass force=True to back up and replace"
            )
    elif mode == "upgrade":
        if cur["state"] == "uninstalled":
            raise ValueError(f"MAVEN Herdr overlay is not installed at {home}; use install_overlay first")
        if cur["state"] == "unmanaged_conflict" and not force:
            raise ValueError(
                f"Unmanaged MAVEN overlay files exist without manifest at {home}: {', '.join(cur['unmanaged_existing'])}; pass force=True to back up and adopt"
            )
        if cur["state"] == "drifted" and not force:
            drift = cur["modified"] + cur["missing"] + cur["extra"]
            raise ValueError(
                f"Local drift detected in MAVEN Herdr overlay ({', '.join(drift)}); inspect status or pass force=True to back up and overwrite"
            )

        if project is None and cur["installed"]:
            project = cur["binding"]["project_id"]

    tmp_parent, staged = _stage_in_temp(root_path, helper_path, project, home)
    try:
        staged_herdr = Path(staged["herdr_dir"])
        staged_files = staged["files"]
        new_digest = staged["overlay_digest"]

        if mode == "upgrade" and cur["state"] == "intact" and cur["overlay_digest"] == new_digest and not force:
            return {
                "status": "up_to_date",
                "mode": mode,
                "herdr_home": str(home),
                "overlay_digest": new_digest,
                "binding": staged["binding"],
                "backup_id": None,
                "verified": False,
            }

        pre_verify = verify_overlay(staged_herdr, herdr_bin=herdr_bin) if verify else None
        if dry_run:
            return {
                "status": "dry_run",
                "mode": mode,
                "herdr_home": str(home),
                "current_state": cur["state"],
                "overlay_digest": new_digest,
                "files": sorted(staged_files.keys()),
                "binding": staged["binding"],
                "pre_verify": pre_verify,
            }

        backup = _create_backup(home, reason=f"pre_{mode}")
        backup_id = backup["backup_id"]
        try:
            _apply_staged_files(staged_herdr, home, staged_files)
            if _RETIRED_MOD in _mod_dirs(backup["files"]):
                shutil.rmtree(_assert_no_symlink_chain(home, _RETIRED_MOD))
            manifest_payload = {
                "schema_version": OVERLAY_SCHEMA_VERSION,
                "installed_at": _utc_now(),
                "mode": mode,
                "backup_id": backup_id,
                "overlay_digest": new_digest,
                "binding": staged["binding"],
                "files": staged_files,
            }
            _atomic_write_json(_manifest_path(home), manifest_payload)
            post_verify = verify_overlay(home, herdr_bin=herdr_bin) if verify else None
        except BaseException:
            # Automatically restore previous overlay state if installation or verification fails.
            _restore(home, backup_id, dry_run=False, rollback=True)
            raise

        return {
            "status": "installed" if mode == "install" else "upgraded",
            "mode": mode,
            "herdr_home": str(home),
            "overlay_digest": new_digest,
            "file_count": len(staged_files),
            "binding": staged["binding"],
            "backup_id": backup_id,
            "verified": bool(post_verify and post_verify.get("ok")),
            "verify_result": post_verify,
        }
    finally:
        shutil.rmtree(tmp_parent, ignore_errors=True)


def install_overlay(
    root: Path | str,
    helper: Path | str,
    herdr_home: Path | str | None = None,
    *,
    project: str | None = None,
    force: bool = False,
    dry_run: bool = False,
    verify: bool = False,
    herdr_bin: Path | str | None = None,
) -> dict[str, Any]:
    """Install the MAVEN Herdr overlay safely into herdr_home (staged via cli._stage)."""
    return _install_or_upgrade(
        mode="install",
        root=root,
        helper=helper,
        herdr_home=herdr_home,
        project=project,
        force=force,
        dry_run=dry_run,
        verify=verify,
        herdr_bin=herdr_bin,
    )


def upgrade_overlay(
    root: Path | str,
    helper: Path | str,
    herdr_home: Path | str | None = None,
    *,
    project: str | None = None,
    force: bool = False,
    dry_run: bool = False,
    verify: bool = False,
    herdr_bin: Path | str | None = None,
) -> dict[str, Any]:
    """Upgrade an installed MAVEN Herdr overlay safely with drift check, backup, and auto-rollback."""
    return _install_or_upgrade(
        mode="upgrade",
        root=root,
        helper=helper,
        herdr_home=herdr_home,
        project=project,
        force=force,
        dry_run=dry_run,
        verify=verify,
        herdr_bin=herdr_bin,
    )


def restore_overlay(
    herdr_home: Path | str | None = None,
    *,
    backup_id: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Restore MAVEN Herdr overlay files and manifest from a verified backup snapshot."""
    return _restore(_resolve_herdr_home(herdr_home), backup_id, dry_run=dry_run, rollback=False)


def _restore(home: Path, backup_id: str | None, *, dry_run: bool, rollback: bool) -> dict[str, Any]:
    backups = _list_backups(home)
    if not backups:
        raise ValueError(f"No MAVEN overlay backups found under {home}")

    selected_id = backup_id if backup_id is not None else backups[0]["backup_id"]
    if not isinstance(selected_id, str) or not _BACKUP_ID_RE.fullmatch(selected_id):
        raise ValueError(f"Invalid backup_id: {selected_id!r}")

    bdir = _backups_dir(home) / selected_id
    if bdir.is_symlink() or not bdir.is_dir():
        raise ValueError(f"Unknown backup_id: {selected_id!r}")
    meta_file = bdir / BACKUP_META_NAME
    if meta_file.is_symlink() or not meta_file.is_file():
        raise ValueError(f"Missing backup metadata for {selected_id!r}")

    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    if not isinstance(meta, dict) or meta.get("schema_version") != OVERLAY_SCHEMA_VERSION:
        raise ValueError(f"Unsupported backup metadata in {selected_id!r}")
    backed_files = meta.get("files")
    if not isinstance(backed_files, dict):
        raise ValueError(f"Invalid files map in backup {selected_id!r}")

    # Verify checksums of every backed-up file BEFORE touching herdr_home.
    files_dir = bdir / "files"
    verified_bytes: dict[str, bytes] = {}
    for rel, expected_sha in backed_files.items():
        _validate_rel_managed(rel)
        fp = _assert_no_symlink_chain(files_dir, rel)
        if not fp.is_file():
            raise ValueError(f"Backup {selected_id!r} is missing backed-up file {rel!r}")
        raw = fp.read_bytes()
        if _sha256_bytes(raw) != expected_sha:
            raise ValueError(f"Backup {selected_id!r} failed SHA-256 verification for {rel!r}")
        verified_bytes[rel] = raw

    if not rollback and status(home)["state"] in ("drifted", "unmanaged_conflict"):
        raise ValueError("Local changes in the overlay; preserve them separately before restoring.")
    current = _read_manifest(home)
    current_dirs = _mod_dirs(current["files"] if current else {})
    restored_dirs = _mod_dirs(backed_files)
    if _RETIRED_MOD in restored_dirs and _RETIRED_MOD not in current_dirs:
        if _assert_no_symlink_chain(home, _RETIRED_MOD).exists():
            raise ValueError(f"Unmanaged {_RETIRED_MOD} preserved; move it aside before restoring.")

    if dry_run:
        return {
            "status": "dry_run",
            "herdr_home": str(home),
            "backup_id": selected_id,
            "restore_files": sorted(verified_bytes.keys()),
            "restores_manifest": meta.get("previous_manifest") is not None,
        }

    # Remove current MAVEN-managed files/dirs only (never touching shipped or user files).
    for rel in MANAGED_SINGLE_FILES:
        target = _assert_no_symlink_chain(home, rel)
        if target.exists():
            target.unlink()
    for mod_rel in current_dirs:
        target_dir = _assert_no_symlink_chain(home, mod_rel)
        if target_dir.exists():
            _assert_dir_tree_no_symlinks(target_dir)
            shutil.rmtree(target_dir)

    # Restore backed-up files with private permissions.
    for rel, raw in sorted(verified_bytes.items()):
        dest = _assert_no_symlink_chain(home, rel)
        for parent in reversed(dest.parents):
            if parent == home or home in parent.parents:
                is_managed_dir = any(
                    parent == (home / m) or (home / m) in parent.parents for m in restored_dirs
                )
                _ensure_private_dir(parent, chmod_existing=is_managed_dir)
        _atomic_write_bytes(dest, raw)

    # Restore or remove manifest to match pre-backup state.
    mp = _manifest_path(home)
    prev_manifest = meta.get("previous_manifest")
    if prev_manifest is None:
        if mp.exists():
            mp.unlink()
    else:
        _ensure_private_dir(_meta_dir(home), chmod_existing=True)
        _atomic_write_json(mp, prev_manifest)

    return {
        "status": "restored",
        "herdr_home": str(home),
        "backup_id": selected_id,
        "restored_file_count": len(verified_bytes),
        "restored_manifest": prev_manifest is not None,
    }


def uninstall_overlay(
    herdr_home: Path | str | None = None,
    *,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Safely remove MAVEN-managed overlay files after backing them up (never touches user/shipped files)."""
    home = _resolve_herdr_home(herdr_home)
    cur = status(home)
    if cur["state"] == "uninstalled":
        return {
            "status": "already_uninstalled",
            "herdr_home": str(home),
            "backup_id": None,
            "removed_file_count": 0,
        }
    if cur["state"] in ("drifted", "unmanaged_conflict") and not force:
        details = cur["modified"] + cur["extra"] + cur["unmanaged_existing"]
        raise ValueError(
            f"Refusing to remove locally modified or unmanaged MAVEN overlay files ({', '.join(details)}); pass force=True to back up and remove"
        )
    if dry_run:
        return {
            "status": "dry_run",
            "herdr_home": str(home),
            "current_state": cur["state"],
            "would_remove_count": cur["managed_file_count"],
        }

    backup = _create_backup(home, reason="pre_uninstall")
    removed = 0
    for rel in MANAGED_SINGLE_FILES:
        target = _assert_no_symlink_chain(home, rel)
        if target.exists():
            target.unlink()
            removed += 1
    for mod_rel in _mod_dirs(backup["files"]):
        target_dir = _assert_no_symlink_chain(home, mod_rel)
        if target_dir.exists():
            _assert_dir_tree_no_symlinks(target_dir)
            removed += sum(1 for p in target_dir.rglob("*") if p.is_file())
            shutil.rmtree(target_dir)
    mp = _manifest_path(home)
    if mp.exists():
        mp.unlink()

    return {
        "status": "uninstalled",
        "herdr_home": str(home),
        "backup_id": backup["backup_id"],
        "removed_file_count": removed,
    }

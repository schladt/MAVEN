# Update MAVEN

Only an explicit request to update installed MAVEN software starts or resumes this operation. “Update this brief” is a local memory edit. Editing a checkout does not authorize installation, service changes, grants or deployment.

## Roll out MAVEN

“Roll out” means the paired release on all connected machines **and** validation in every open harness. Use the owner’s private coordinator, not the disposable Machine Center lab operation. If unavailable, report the missing operator tooling; do not substitute a single-device install.

1. **Run the paired update.** Use `maven-rollout run` from the active 0.2.0 release (`--repos ABS_PARENT` if the checkouts aren't under `~/projects`). It gates both `MAVEN` and `MAVEN-private` before building: clean `main`, no unfinished Git operation, and HEAD matching fresh `origin/main`. On failure report `Rollout halted: not all code in MAVEN and MAVEN-private is committed and pushed.` with the repository and reason. Never repair or publish Git state as part of rollout. Use `maven-rollout gate` to check sources alone.
2. **Stage connected machines.** The command uses `~/.local/share/maven/rollout-inventory.json`, cached builds and typed instructions. It delivers missing wheels and the entire managed skill catalog, then stages every connected host before activation. `maven-rollout stage` stops there. Use the updated operator and dependency set for the first full-catalog rollout. Verify actual skill bytes, versions and discovery links on each host, not just the paired wheels. Preserve edited or unproven copies for owner review. Never execute commit prose.
3. **Switch sequentially.** The same run rechecks the pair before each host and the final verdict, updates the daemon, applies harness and bundle changes and checks health. Stop on host failure or source drift. Report offline machines. Keep user edits and rollback evidence. Inspect any interrupted `rollout.json` before recovery; never replay an uncertain switch.
4. **Refresh sessions after activation**, coordinating session last. The rollout requests OMP `/reload` or Antigravity `/skills reload` only in the original idle Herdr editor. It rechecks the typed command before Enter. Antigravity can restart a stale enabled MAVEN MCP only with an exclusive direct child, matching workspace configuration and exact native Restart selection. Leave shared restarts, changed hooks/tools, uncertain outcomes, unsupported editors and sessions outside Herdr for manual review. Never send chat prompts, retry uncertain input or enable disabled integrations.
5. **Report exceptions** by machine, terminal, session or PID, reason and next action. Never interrupt work, dismiss a prompt, discard a draft or target a replacement process. For a closed session confirm the saved identity before resuming; for an unreachable host recheck the gate and authority when it returns.
6. **Verify again** with `maven-rollout verify`. This observes the latest run without sending input. Reconcile machines and sessions opened or closed during rollout. Check artifact digests, daemon device and fresh instance, and each running MCP’s physical launcher and profile. OMP background workers are not terminals. A shared daemon’s MCP path is not evidence that an individual client loaded it. Verify skills, hooks, plugins and MCP in each actual session. Report machine health separately from outstanding reloads; missing evidence is `unverified`, not success.

For a local read-only recheck use the installed release interpreter: `python -m tools.maven.rollout_sessions --device-id DEVICE_UUID --root ABS --maven-bin PHYSICAL_MAVEN` (optionally `--previous PRIOR_JSON` from the same device). It reports manual actions, not an automatic restart. Keep reports private. The command exits nonzero for incomplete coverage or unresolved sessions.

## Explicit fast modes

**Fast Coding** is local edits only. Do not test, review or deploy unless requested.
**Fast Rollout** is separate: `maven-rollout fast` updates all connected inventory
hosts concurrently, or use `--host local` or `--host ROUTE`. `--repos PARENT`
selects the working trees. This writes allowlisted files, including uncommitted
edits, directly into the running installation. No Git gate, wheel build, pip,
sandbox or alternate database. It uses existing dependencies and updates the
managed harnesses and the complete skill catalog. Check live health, sync and restart times,
failures and any pending sessions. A `fast-dev-…` build is dirty until a normal
`maven-rollout run` installs the pushed pair in a clean slot.

## Reconnect without changing a binding

Use the intended enrolled workspace and its own project MCP. Have the owner verify `maven --root ABS status` against the private profile, device and live instance. For a managed service, `maven-daemon status --root ABS --expected-device DEVICE_UUID` checks service and database health. The workspace server command is `maven --root ABS mcp --project PROJECT_UUID` using the matching installed executable; do not run a second server to bypass a failed connection.

Wait for the session, its descendants and any shared clients to be idle. Save drafts, resolve pending approvals and confirm the original workspace, profile and saved session ID. Do not clear history.

- **OMP:** `/reload tree` refreshes context, skills, commands and MCP discovery, not extension hooks or tools. For changed extensions use `/restart` on a saved idle session; it can interrupt active work. If closed, `omp --resume SESSION_ID`. For a stale enabled MAVEN server use `/mcp reconnect maven` once its other clients are safe to interrupt.
- **Antigravity:** `/skills reload`, then `/mcp` → enabled `maven` server → **Restart**. Opening the panel alone is not a restart. For changed hooks or plugins, safely close and reopen with `agy --conversation ID` (confirm the ID with `agy conversations list`). Check the shared backend too.
- Review all enabled integrations. If a broad refresh would interrupt another client, report it for manual handling rather than restarting shared services.

Verify `maven_project_scope()` and `maven_tasks()` from a real session in that workspace. A changed instance requires fresh context. A wrong device, project, missing tool or unbound workspace needs [target review](project.md), not a guessed replacement. Report the stale component and next step; never test by running a consumer or making a write.

## Owner-reviewed update, one device at a time

1. Pin the release, existing absolute profile root, device, installed executables, extensions, service options, peer routes, harness profiles, workspaces and skill destinations. Preserve owner edits, private rollback bundles, prior environment and a verified recovery path. Do not copy credentials or replace a profile.
2. Install the release side by side (`python -m pip install '.[local]'` from the selected source). Keep required local extensions compatible. For an existing managed service use `maven-daemon update --root ABS --executable NEW_MAVEN --expected-device DEVICE_UUID` with the existing options: `--public-only` for a public-only service or the matching `--extension NAME` selections. Preserve custom service identity. Within the enrolled release prefix the Herdr receiver follows `current/venv/bin/python`. Verify replication after both endpoints update. For a managed Herdr overlay preview `maven --root ABS herdr upgrade --dry-run` before an authorized `upgrade --verify`; preserve any project pin.
3. Inspect `maven-harness status --root ABS --project-workspace UUID=ABS_DIR`. Apply with `maven-harness apply --root ABS --maven-bin NEW_MAVEN --project-workspace UUID=ABS_DIR --phase activate --rollback-path BUNDLE`. Repeat the mapping for each intended workspace. Use `plan` instead of `apply` without `--rollback-path` for read-only inspection. Never overwrite unexplained drift.
4. Confirm installed skills, reconnect as above and check health, context, continuity and enabled routes. Report installed, reconnected, preserved and unchecked items per node. On failure inspect `maven-harness rollback --rollback-path BUNDLE --preview`. Omit `--preview` to restore the harness when requested. A harness rollback does not restore a service, database or peer route.

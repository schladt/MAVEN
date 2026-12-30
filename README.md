# MAVEN

MAVEN keeps project memory on your machine. The local service works without an open assistant or a cloud account. With an approved Herdr route, two enrolled devices exchange eligible changes automatically. A local save is not a delivery receipt or a backup.

Your direct instructions have equal authority on every active enrolled machine. **Sync Source** runs once here if the account is ready, without moving the timer. A preferred machine, the last writer and the original enrollment role never decide whose edits win. Check **Machines & Transport** for unresolved versions.

**No dead ends.** If MAVEN can’t finish, it must tell you what to do next. When the fix is known, it gives you that fix. When the outcome is unknown, it shows you how to check what happened before repeating anything.

## Before you start

- macOS or Linux. Each OS user installs MAVEN independently on each machine.
- Python 3.11+ with `venv` and pip. Git is useful for cloning; neither a source archive nor a non-Git project needs a repository to use memory.

## Local release 0.2.0

From the public checkout, install into a fresh, private environment. Keep the data directory outside repositories and synced folders. Use a short absolute path for the local socket.

```sh
umask 077
base="$HOME/.local/share/maven"
root="$base/profile"
bin="$base/0.2.0/bin"
python3 -m venv "$base/0.2.0"
"$bin/python" -m pip install '.[local]'
"$bin/maven" --root "$root" serve --ui
```

Use `maven --root "$root" status` from the same environment in another terminal. Stop the foreground process before installing its user service. The public runtime needs no private adapter, AWS account or AWS SDK.

```sh
"$bin/maven-daemon" install --root "$root" --executable "$bin/maven" --public-only
"$bin/maven-daemon" status --root "$root"
"$bin/maven" --root "$root" herdr install --verify
```

- **Herdr:** open Herdr once before desktop installation. Select `maven-nexus`. The **Nexus** toggle beside Files opens the panel; **Open in tab** and **Dock** switch placement. On Mac, Cmd-click a local file for the default text editor or a folder for Finder. **Settings → Nexus text size** does not change terminals. Back or Escape retraces item and History views. **Recorded here** is local arrival time, not necessarily when the author made a change. Select a peer warning for connection details. Use `herdr status`, `upgrade --verify`, `restore` or `uninstall` with the same data directory. Do not overwrite unexplained local edits.
- **Sync:** on already enrolled devices, use `"$bin/python" -IB -m tools.maven.peer_setup --help`. Pin the same receiver interpreter and data directory on both devices. For managed releases use `current/venv/bin/python` under the receiver's installation prefix. Configure the receiver first, then the initiator. Check Machines for confirmed revisions, remaining outbound changes and last verification. Zero outstanding records does not prove that a disconnected peer has no new work. Record sync does not copy arbitrary files or credentials.
- **Harnesses:** use `maven-harness plan --help` to preview workspace-scoped OMP and AGY integration. Stage before activation, retain the rollback bundle and verify a real session in a bound workspace before retiring the old integration.
- **Upgrade and repair:** install a new environment alongside the old one. Use `maven-daemon update` with the same arguments as install, the new executable and the existing data directory. Verify the same device ID and health. Keep the prior environment for rollback. A Herdr receiver in a managed release prefix follows `current/venv/bin/python`; verify replication once both endpoints are updated. `maven-daemon remove --root "$root"` removes the managed service, not your database or backup. Never delete your data to fix an installation.
- **Profile timestamps (schema 2):** Stop separate writers, scheduled jobs and old clients before upgrading. Use the **new** `maven-daemon update`; it stops the service, checks exclusive access, saves a private SQLite snapshot before migration and starts the new launcher. Allow space for a full snapshot plus the migration journal. Upgrade both peers before expecting synchronization of new edits. Never restart an older launcher against a converted profile. If rollback is necessary, stop writers again, reconcile any later work, run the new `maven --root "$root" timestamps --apply --restore SNAPSHOT_BASENAME` and switch back to the matching prior binaries while still stopped. This restores the database, not external files or provider actions. Keep snapshots private and retire them under the same retention and erasure rules as backups.
- **Offline report and backfill:** With the service stopped, `maven --root "$root" timestamps` reports local coverage without applying changes. Add `--apply` for a standalone upgrade. `--observations` reads one JSON object per line on stdin containing only `project_id`, `kind` (`task` or `knowledge`), `record_id`, `revision`, `started_at`, `finished_at` from a successful save (UTC ISO times). Preview first; add `--apply` to store matched bounds. **Saved by** is an observation, not an edit time. **Added** and **Imported** preserve calendar days. Collection, archival, receipt and calendar events describe sync activity, not message send times. Missing historical dates remain unknown. Managed writes record UTC microseconds; plain SQLite uses its millisecond clock in microsecond units.

The same offline report previews newly recoverable revision dates on an upgraded profile. `--apply` fills gaps only. Exact local import and cutover receipts can date a local insert. **Import batch** dates the run, not an individual row. **Legacy write** applies to the source note or task, not a later revision. Provider observations and business dates do not set the local insertion clock.

Ask your agent to run operations for you. For example, it can link a named connector account with `maven_register_secret` or the installed `maven-secrets` CLI. Supply references, never passwords or tokens. You complete any private input and provider consent. One link serves direct use and authorized Nexus collection. Linking does not start a sync.

For direct CLI use, `maven --root "$root" call OP` takes non-secret JSON arguments on stdin. The service checks the OS user on its private socket. The project MCP exposes a narrower interface.

`collect.run` waits for the selected sources and calendars to finish, including recovery after sleep. Interrupting the CLI does not cancel collection. If the result is `outcome_unknown`, check `maven --root "$root" call collect.status` with the same JSON selection on the original machine. Do not restart the collection while its outcome is uncertain. `mail_adapter.apply` also waits for its whole batch. After an unknown outcome, check each effect with `inbox.history` before applying anything again.

**1Password:** Provision one service account on each machine. Ask your agent to launch `"$bin/maven-secrets" access provision --vault-id VAULT_ID` in a private terminal and enter the token at the hidden prompt. The vault ID sets the default, not an allowlist. An explicit reference can target any vault the account can access. A denied request stops without trying another vault or desktop sign-in. Nexus → Settings shows the default and lets you disable or resume access. See [service setup and connector links](maven_resources/templates/skills/maven-core/references/secrets.md).

To select Nexus on each device, run `maven --root "$root" nexus PROJECT_UUID` from that project's bound workspace. Reconnect the project MCP and check `maven_project_scope()` for `scope=nexus`. A project name or an imported flag does not select Nexus.

## Guides

- [Getting started and upgrades](docs/getting-started.md)
- [Project workflow](docs/workflow.md) and [integrations](docs/integrations.md)
- [Architecture](docs/architecture.md) and [security and recovery](docs/security.md)
- [Contributing](CONTRIBUTING.md)

## License

[MIT](LICENSE). Third-party dependencies retain their own licenses and notices.

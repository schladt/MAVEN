# Antigravity CLI workers in Fleet

Keep the registered leader in omp. An `agy` worker starts an interactive local TUI in its own Herdr terminal. It is not ACP, a print job or an omp provider. A route selection is not permission to sign in, spend overage credits, approve a tool or change the project.

## Before selecting the route

- Use a supported macOS or Linux host, an installed MAVEN environment with MCP support and the native `agy` executable on the worker PATH. Fleet checks the identity, history and tool-result fields below, not the CLI version. An installer shim, daemon or wrapper that replaces the foreground process is not a supported worker.
- Use the **existing signed-in personal agy HOME** on the worker machine. Fleet uses it for discovery, launch, `hc connect`, resume and history checks. The enrolled seat profile scopes the route, not a separate login or directory. Do not copy credentials or a `.gemini` tree. HOME, `~/.gemini` and `~/.gemini/antigravity-cli` must be owner-controlled, without symlinks or group/other write access.
- Fleet starts and resumes workers in [Auto mode](https://antigravity.google/docs/cli/modes) (`--mode auto`) with `proceed-in-sandbox`. If native status does not confirm Auto and an enabled terminal sandbox, Fleet refuses the worker. No permission bypass, allow rules, automatic spending, API key routing, custom models or provider overrides. The worker's shell must be able to prove its process ancestry and access the original Herdr core. Fleet carries `HC_SESSION`, `HC_SOCKET` and `XDG_RUNTIME_DIR` if set. Ensure `hc`, `herdr-app`, `agy`, `maven-fleet` and the brief's required tools are on the worker PATH. Use a host with `ps` foreground process-group reporting and native executable lookup (`/proc` on Linux or libproc on macOS).
- [Choose a discovered worker](fleet-routes.md) with `/fleet`. The observed `model.id` must match the selected native status model, which can differ from the CLI selector. Effort (or no effort on a fixed model), account and Ultra plan must match. Fleet disables paid credit fallback for the session. No billing trial is required. Expiring discovery data affects new dispatches, not proof of an already-running worker.

## One-time shared bridge

`agy --settings` is session-only and covers `settings.json` keys. The CLI does not advertise a per-launch MCP or hooks file flag. To **display** the required shared wiring, run:

```sh
"$MAVEN_HOME/venv/bin/python" -I -m tools.fleet_agy config
```

Fleet never installs or edits these files. For first use, with agy stopped:

1. Inspect `~/.gemini/config/` as the owner. An owner-controlled `0755` directory is fine; leave it as is. No symlinks, shared hard links or directories writable by other users. A zero-byte `mcp_config.json` (`0644`) is an empty placeholder, **not** an installed bridge. An absent `hooks.json` is normal.
2. Only for absent or empty files, create them privately or set the empty file to `0600`, then save the displayed `mcp_config.json` value in `~/.gemini/config/mcp_config.json` and the `hooks.json` value in `~/.gemini/config/hooks.json`. Save each value as JSON, not the outer object. Existing exact, private matches need no edits. Leave `~/.gemini/antigravity-cli/settings.json` untouched; if present it must be owner-only (`0600`).
3. If anything conflicts, **preserve it and defer**. Extra servers, hooks, nonempty plugin directories, workspace `.agents/mcp_config.json` or `.agents/hooks.json` prevent launch. Never replace an existing personal MCP server or remove hooks to make a route eligible.

In an ordinary agy session the hooks return no decision and the Fleet MCP advertises no tools. No role or launch secret is stored in shared configuration. Only the launched worker gets worker-role tools after proving its native process and supervisor connection. Incomplete launch evidence does not grant access. Do not use a personal session to continue a Fleet conversation.

## What to expect

Fleet trusts only the assigned project directory for this launch via `trustedWorkspaces` in `--settings`. It never edits personal trust settings or grants tool approvals. A scratch directory or empty workspace list is not a match.

Use the registered leader for this project on the selected core. An interactive omp running in the foreground of a shell is supported. A leader restart can recover the same dispatch from the original seat and profile; handing over the seat, even back to the same session, does not transfer or renew authority over that dispatch. Keep the original assignment and use file check-in when the seat changes.

At startup the CLI may display a transcript under `antigravity/brain` before loading the plan, while native hooks name `transcript_full.jsonl`. Fleet waits briefly for complete native identity and worker MCP. It checks the paths against the exact conversation and reads only `transcript.jsonl` under `antigravity-cli/brain`, never the display path or full log. A competing display file or redirected path blocks startup.

Fleet uses the [interactive startup flags](https://antigravity.google/docs/cli/reference), including `--prompt-interactive` for the worker handshake and a session-only `--settings` override. Keep the brief in the case, not on the command line. The private MCP connection is a worker, not a borrowed leader server. In this terminal the worker first calls `mcp_maven_maven_context` with the exact project `cwd` and `view: "receipt"`, then runs `maven-fleet hello --wait-ready --directory "$MAVEN_TEAM_DIRECTORY"`. Only a verified release and acknowledgement permit starting the brief. Normal native approval prompts still require human decisions. If the wait expires, check the original launch; never repeat the work or dispatch a replacement.

Run Fleet tools **one at a time**. Wait for each result before the next operation, including receipt, hello, journal, report and readiness. Do not parallelize publication with other calls or use a background shell. A transient approval dialog or a status older than 60 seconds denies a new tool call; it does not extend trust or retire the worker. Wait for fresh native status and inspect the actual result before retrying anything. Never replay an uncertain action.

The [status line](https://antigravity.google/docs/cli/statusline) reports state changes, not heartbeats. **An acknowledged worker can stay idle indefinitely.** The leader checks the live worker, an unchanged transcript since the fully idle [Stop hook](https://antigravity.google/docs/hooks), and a quiet Herdr terminal. A pending confirmation, review or unfinished turn does not qualify. Checking status does not authorize new work or count as a completed assignment.

Fleet verifies the supervisor and its native child on the same foreground terminal. Status must come directly from that TUI. Hooks and MCP may also pass through one pinned child running the exact same native executable. A different language-server binary or unknown process chain is unsupported. Native user hooks can fail open on execution errors; they are evidence sources, not a substitute for permission review or OS isolation.

Fleet sends follow-ups through Herdr, not Collective. Only an idle native worker and a quiet, verified Herdr terminal can receive a message. Herdr cannot reserve the editor against a last-moment dialog or owner input. Never force a send. A busy worker can read a `file_only` notice later with `maven-fleet read-followup --request REQUEST_UUID`. This does not wake the worker.

`sent` is a Herdr receipt, not proof the worker saw the message. The leader can check `maven-fleet message-status --request REQUEST_UUID` without sending again. `received` confirms the exact input at the next native root invocation; it does not grant permission or confirm work. If delivery is uncertain, inspect the original terminal and receipt. After publication, use `maven-fleet exit --directory DIR --notify REQUEST_UUID` only for the outstanding readiness question; check `exit --status` separately. Neither command types an exit.

A fork, a switched conversation, conflicting settings or a replacement process causes a hold. Preserve the original case and use file check-in; do not type omp commands into agy. For a clean stop before the worker MCP or any invocation, `close --never-started` requires independent native checks and a separate leader attestation. An empty status, missing files or a missing worker hello alone cannot establish this. It is never a successful work review.

A Herdr “task complete” notice is not Fleet success, even if the CLI exited normally. Check the verified hello, readiness and report. If native proof is invalid, its private `reason` identifies the first failing check. Inspect the original terminal and preserve the case; never replay the assignment.

For routine completed work, use `maven-fleet report --directory "$MAVEN_TEAM_DIRECTORY" --summary "What was verified"` in the worker's native shell. Fleet captures the journal and file hashes from verified calls. Use the [explicit evidence workflow](../maven_resources/templates/skills/maven/references/team.md#explicit-evidence-for-exceptions) for unresolved work or missing evidence.

Completion is not an exit. Wait for the leader's exact exit request, worker readiness, no holds or dialogs and a fresh idle check. Then the leader runs `maven-fleet exit --directory "$DIR" --request-id "$REQUEST" --confirm-no-dialog --confirm-no-hold`, which types `/exit` through Herdr keys, and verifies that the original terminal finished. The owner never types it. Generated review requires evidence of the original startup and the exact `exit --notify` handback; extra or unverifiable inputs require review. Any authorized native cleanup remains separate; never remove profile files, transcripts or a conversation database by hand. An explicitly resumable assignment uses the original full [conversation ID](https://antigravity.google/docs/cli/conversations), never a prefix or `--continue`, and requires a fresh launch proof, receipt and hello before work resumes.

Personal and worker conversations share native history. Review only the verified worker's full ID and its exact tree. Never clean unrelated conversations. If a launch stopped without even a conversation ID, a nonempty inventory cannot prove a clean pre-invocation stop. Retain the case; do not clear history to force close-out.

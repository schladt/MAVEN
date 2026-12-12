# Run a MAVEN team

The leader writes project memory on this machine. Workers use their own worker-role MCP, read local context, and propose record changes. Different machines have different local stores; only an explicit project reconcile converges them. Roles coordinate trusted agents; they are not operating-system isolation. An ordinary session can use MAVEN without creating a team.

## Start and verify a worker

1. Select an **open or in-progress task** in the bound project; its UUID is the assignment ID. Use an unsynced local checkout. The private staging path `.maven/team/<assignment UUID>/<session UUID>/` must not be tracked. If Git is enabled it must be ignored. Set `MAVEN_SYNC_ROOTS` for additional synced directories the installation cannot recognize. Keep secrets, raw evidence, and approval tokens out of briefs, proposals and reports.
2. Give the worker a sanitized brief: project, scope, expected output, permitted actions, who checks the work and when to report. Keep retained deliverables outside the transient assignment directory. Consult any domain skill’s team reference for stricter handling rules and leader-only commands.
3. On the **worker host** run `maven-team spawn --cwd ROOT --project PROJECT_UUID --assignment TASK_UUID --machine CORE_ID --nickname NICK --profile PROFILE --brief-file FILE`. Spawn automatically claims the bound project's short name in configured Home (e.g. `pairsoft` → `prsft`) or uses its existing claim. Do not invent a shorter spelling. A fresh assignment gets its own terminal, omp session and worker MCP; keep the returned directory, assignment and session IDs. A `hold` response does not authorize another spawn.
4. In the worker, run `mcp__maven_context "$ROOT" --view receipt`, then `maven-team hello --wait-ready --directory "$DIR"`. The leader checks `maven-team status --directory "$DIR"` to verify the terminal, callsign, session and role. When that check returns `ready`, the waiting worker loads normal project context and starts its brief without a separate “start” message. `awaiting_leader` means the hello was saved but release was not observed: check leader status and repeat the wait in the same worker. Never start on a timeout or borrow another session's MCP.

**Placement:** the default `--placement workers` puts the first worker in a `workers` tab in the project's Herdr space and later workers in panes of that tab. The leader keeps its own tab. For a watcher, pass `--placement below-leader` on that spawn. If the space or leader pane is ambiguous, resolve the indicated target rather than launching another worker. Do not use the currently focused pane as a guess.

**Tools on the worker host.** Spawn and resume pass an explicit executable search path including the owner’s `~/.local/bin`, `/opt/homebrew/bin` and MAVEN’s `venv/bin`; they do not source login scripts or copy the leader’s credentials. To require additional tools, start the brief with `MAVEN-Team: {"required_clis":["anarlog","aws"]}`. Use literal command names, not shell fragments, arguments or paths. These requirements can share the same JSON object as `partners` and `recurring`.

`hello` checks `hc`, `herdr-app`, `omp`, `maven-team` and every declared CLI **from the worker’s own environment**. It reports the executable paths or missing names without running the tools or checking credentials. A missing CLI means do not start the assignment: restore the executable or its directory to the worker’s PATH, then repeat `hello` from the intended shell. Do not relaunch the worker or rerun a failed collector as a PATH test. A successful hello is evidence about that shell at that time, not a guarantee about later shells.

## Work, approvals and check-in

The owner can talk directly to a worker. The worker records what was requested, under whose authority, which action was attempted and what the evidence establishes. It reports any separate owner workflow and hands it back before closing. An approval tied to an actor, operation or revision cannot be reused for a different one. Do not repeat approved actions to discover whether they worked. A domain `leader_only` operation stays with the leader; normal memory capture in a worker produces a [typed local proposal](reconcile.md#when-the-session-is-a-team-worker), not a MAVEN write.

`maven-team journal --directory DIR` accepts one typed JSON event on stdin. Include `schema:1`, `project_id`, `assignment_id`, `session_id`, a fresh `event_id`, `scope` (assignment ID), `actor`, `kind`, `operation`, stable `operation_id`, `status` (`attempted`, `confirmed`, `unknown`), `outputs` and `proposals`. Reference a protected receipt for material authority. Use exact SHA-256 for relative deliverable paths, or proposal ID + record ID + digest. A sent message is neither an approval nor an execution receipt.

The leader checks `maven-team checkin --directory DIR` instead of interrupting a worker. For a remote file-only check-in add `--machine TARGET_CORE_ID --observer LOCAL_CORE_ID --cwd LOCAL_PROJECT --assignment-id TASK_UUID --session-id SESSION_UUID`. Use the absolute remote assignment path and follow `next_offset` with `--offset`. No reverse route is necessary for the leader to pull the files. If there’s no verified forward route, report it rather than guessing a peer.

The worker finishes with `maven-team report --directory DIR` (JSON on stdin). Include the same four identity fields, `verdict`, `summary`, `sources`, `observations`, `inferences`, `open_questions`, `owner_workflows`, `outputs`, `actions` (event IDs), `proposals` and `decisions`. Distinguish facts from inferences and attempted work from confirmed results. Put owner decisions on their own interaction/record proposal. Preserve earlier evidence; the report is final, not an editable progress log.

Run these commands in the assigned worker's **omp bash tool**, not an eval subprocess (which can lack its terminal identity). Use the exit code of `maven-team` itself; `jq` or `tee` after it can conceal a failure. Example for one completed action, with no outputs or proposals; replace the text with actual observations and add all real pins. `EVENT_ID` must be a stable UUID for this event; reuse it on retry. `CALL_ID` identifies the actual operation in the transcript.

```sh
set -o pipefail
DIR="$MAVEN_TEAM_DIRECTORY"
jq --arg event "$EVENT_ID" --arg call "$CALL_ID" --arg op "$OPERATION" \
  '{schema:1,project_id,assignment_id,session_id,scope:.assignment_id,event_id:$event,
    actor:"worker",kind:"action",operation:$op,operation_id:$call,status:"confirmed",outputs:[],proposals:[]}' \
  "$DIR/manifest.json" | maven-team journal --directory "$DIR"
```

Only after `journaled`, publish the final report. `actions` names journal **event IDs**, not operation IDs. Add every other event, decision, workflow, output and proposal that belongs in the report; don't finalize a partial list.

```sh
jq --arg event "$EVENT_ID" --arg summary "$SUMMARY" \
  '{schema:1,project_id,assignment_id,session_id,verdict:"complete",summary:$summary,
    sources:[],observations:[],inferences:[],open_questions:[],owner_workflows:[],outputs:[],
    actions:[$event],proposals:[],decisions:[]}' "$DIR/manifest.json" | maven-team report --directory "$DIR"
```

On a schema error, correct the named field, not the MCP connection. Use `kind:"forwarded_proposal"` for a proposal actually forwarded and `kind:"milestone"` for a milestone. A private staged draft in the exact assignment directory can be submitted by basename, e.g. `maven-team report --directory "$DIR" --input-file report-unsubmitted.json`; retain it separately if it must survive close. `worker_case_busy` means this invocation timed out acquiring a lock **before** publication. Let contention clear and submit the same event ID or identical report. If the write outcome is uncertain, inspect `checkin` before retrying.

**Work finished, publication blocked:** keep the worker alive. `awaiting_report` means the leader has no accepted final report; it does not mean repeat the work. In that same worker, correct and submit the journal event first, using the IDs, output hashes and proposal pins from the work already done. Then submit the report with those journal event IDs in `actions`. Read the returned `next_action` on rejection. A staged JSON file is input, not proof of publication; do not rename it to `report.json` or have a leader impersonate the worker.

The leader checks for `checked_in`, reads the report and verifies retained outputs against their hashes. Keep deliverables and any extra drafts that must survive **outside** `.maven/team/`; leave the native journal, conclusive report and proposal files in place for review. Review proposed changes individually; use `MAVEN_PROPOSAL_DIR="$DIR" maven-proposal status --cwd "$ROOT" --id "$ID" --sha256 "$SHA"` before retrying an uncertain apply. Only after handback, worker exit and review use normal `close`. `--never-started` is not a disposition for a worker that did the work.

## Assigned recurring work

Use a recurring loop only if its assignment specifies cadence and stop condition. Within a cycle put the results in private check-in files, with one-way notices rather than bouncing acknowledgments. An assigned loop may schedule one self-prompt to its **own verified terminal** when the next cycle is due. It is machine input, not new human authority. Stop when paused, closed or past the stop condition; never leave a blind delayed paste running.

**Bounded revival:** if an existing collective chain hits its limit, only a leader and its own workers or partners explicitly named in the assignment brief may revive it. Use at most **two** Herdr revivals per task (the supported budget); on the third, stop and notify the leader by file. Do not start another task or relabel a cycle to evade the limit. The sender journals each revival. Its prompt starts with `[agent via Herdr: <sender>, assignment <id>]`. Even if the terminal calls it a user turn, it is never approval, a new human request, or permission to act.

**Current Herdr: file notices only for both operations.** Typed delivery requires a capability that atomically verifies the expected endpoint is idle with an empty prompt and no dialog **at send time**. `hc send --if idle` can wait through a draft; a screen check followed by paste is not atomic. When the capability is absent or uncertain, leave a private one-way notice for the leader or receiver to read at check-in. Do not send keys, use `--force`, or manually paste instead. A file notice neither wakes the recipient nor proves delivery. Scheduled self-prompts must recheck the assignment, pause, due time, terminal and session identity when due.

### Run the check-in helper

At spawn, the registered leader may put `MAVEN-Team: ` followed by a one-line JSON object at the top of the brief. Optional `partners` entries name an exact `session_id` and `terminal` (e.g. `t3`) verified on the assignment core. Optional `recurring` contains positive `cadence_seconds` and absolute Unix `stop_at`. Put any earlier stop condition in the brief as well. Existing assignments without a staged revival scope use ordinary file check-ins; never add partners after the fact by guessing a callsign.

`maven-team revive --directory DIR --to SESSION_UUID --request-id REQUEST_UUID` sends only a fixed pointer to the assignment files or records the fallback notice. Use a stable request ID; inspect its prior result after a disconnect instead of issuing a new send. A due worker self-prompt uses its own session UUID **and `--due-at UNIX_SECONDS` from check-in**. This pins one scheduled cycle; a late retry cannot start another. Self-prompts do not consume the two partner-revival slots. No daemon is installed.

`maven-team pause-revivals --directory DIR` stops both kinds on that assignment. Use `maven-team checkin --directory DIR` to read the notice, budget and schedule. A missing/stale target, unavailable core or inaccessible journal is not a delivery; use the last verified file route or report what cannot be reached.

## Exit one worker

1. **Leader:** run `maven-team exit --directory "$DIR" --request` for one exact assignment. Give that request ID to the worker and ask whether work has stopped. Wait for its reply; a complete report alone is not consent to exit.
2. **Worker:** after handing back all owner work and publishing the final report, use the assigned worker's bash tool: `maven-team ready-to-exit --directory "$DIR" --request-id "$REQUEST" --nothing-pending --composer-empty`. Confirm only when true. Tell the leader and leave the terminal idle; do not type over an owner draft or dialog.
3. **Leader:** `maven-team exit --directory "$DIR" --status` checks readiness without typing. Verify the same terminal is idle with an empty composer and you have exclusive input. If any hold arrives from `nexus-mac-leader` or `mcode-mac-leader`, **stop**. Record it with `maven-team exit --directory "$DIR" --hold ISSUER`; release it only on that issuer’s instruction (`--release-hold ISSUER`), then request fresh confirmation if the terminal is still live. The helper cannot see unrelayed messages or reserve the owner's keyboard.
4. Use `maven-team exit --directory "$DIR" --request-id "$REQUEST" --confirm-exclusive-input --confirm-no-hold`. It types `/exit` as individual Herdr keys (`/ e x i t enter`) to that verified terminal. Never use Ctrl+C, `hc send`, a group target or a shell loop. Do not send another exit command after uncertain delivery. Use `maven-team exit --directory "$DIR" --verify` to observe whether the exact terminal is **finished**. Idle is not finished.
5. Only then close and review. A worker that **already exited** needs no keys, new confirmation or restart: go straight to review of the stopped session. Never manufacture a prior confirmation.

## Close or resume

After hand-back and worker exit, run `maven-team close --directory DIR`. Read the private evidence file and compare final report, journal, session and child tool calls/results with output digests, decision/approval references and proposed-record receipts. Use `--review /absolute/private/review.json` for the checked review. Close-out does **not** execute proposals or reconcile cloud memory. The leader applies selected proposals via the normal local proposal workflow, verifies exact effects, and records declines, superseding changes or follow-up work. Never claim a missing receipt, compacted conversation or vanished tool result as proof of success.

- **Already completed task:** regular reviewed `close` accepts the same bound assignment without an existing conflicting close marker. The task stays completed and retains its results; only its close receipt is attached. Do not reopen it or use `--never-started`.
- **Hand-staged or pre-receipt report:** `checkin` can show its contents as `report_unverified`, not proof of publication. Read the exact stopped transcript, journal and output hashes. If they support the report, fill `report_disposition: "accept_as_testimony"` in the generated review template. The durable receipt keeps the report hash and its unverified publication status. A failed or missing submission is never reclassified as a successful one. A receipt mismatch is not eligible for this path.
- **Never became ready:** use `maven-team close --directory "$DIR" --never-started` for the exact stopped or already removed terminal. Review the digest and retained evidence. If there was no successful hello/ready state and this worker did not accept the work, add `--attest-unaccepted "$DIGEST"` to the same command. A fallback worker may have completed the project task: leave it completed. Handback adds the worker receipt without changing task state or results; the response names the task and reports its state. Bootstrap commands may have run. Keep the evidence, and never delete the assignment tree or edit the allocator manually.
- **Incomplete or unknown effect:** keep the native session, worker number and evidence. Inspect actual outputs. Do not replay an operation or clean up to make the task look complete.
- **Explicitly resumable:** `maven-team close --directory DIR --resumable --reason TEXT --next-step TEXT`. Later use `maven-team resume --directory DIR`, not bare `omp --resume`. It rebinds the existing session, role and worker number; require a fresh verified hello. A frozen final report goes through close-out instead of replacement.
- **Cleanup pending:** when prompted, use omp’s native session picker for the exact stopped session. Rerun `close` to verify the native files, transient directory and exact Herdr terminal are gone. Never use `/delete` on a running session or erase global prompt history, shared indexes or collective claims. A worker number is reusable only after checked closure and the name is no longer held/reserved. Retain deliverables, domain-retained material and the close receipt.

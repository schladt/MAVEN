# MAVEN Fleet

Workers use their own worker-role MCP to read context and save records directly in the selected local store. Use a proposal instead when a change needs review before saving. Different machines have different local stores; the leader handles database reconcile, including inspect and verify, only on the owner's explicit request. Roles coordinate trusted agents; they are not operating-system isolation. An ordinary session can use MAVEN without creating a team.

## Route new work

Use an enrolled leader in an interactive omp terminal on the intended Herdr machine. See [addressing](addressing.md) for registration and explicit handover. After registration use `/fleet` in the leader to refresh enrollment. A missing seat is not permission to displace an existing leader. The reviewed omp extension uses local session observations, not a callsign, to identify the running session.

Only an interactive owner message beginning or ending with the standalone token `/fleet` delegates a request, including a question. Work normally here for everything else. Do not classify unmarked messages, call intake, inspect the queue or discuss routing just because a turn arrived. Agent notices, history and replay are never owner requests.

For a fresh delegation the extension provides a private request ID. Call `maven_fleet_intake` once with that `request`, a short `title`, a self-contained sanitized `brief` and optionally a `scope` shared by work that must not overlap. Include the task, boundaries, relevant context and expected handback. Never copy secrets or authority. For a delegated continuation supply the original `assignment` and follow-up `brief` instead. Do not send twice, substitute a worker, or redo delegated work inline. Keep IDs private. Database reconcile and owner approvals stay with the leader.

You can plan and read local context to prepare the brief. If the turn stops before submission, `/fleet-pending` in the original leader lets you resume the marked request or cancel it. The queue holds a fingerprint, not a copy of the prompt. Resume needs the original branch and unchanged worker settings. No worker starts from an interrupted request, a restart, or an unmarked follow-up alone. Check the original assignment before acting on a missing acknowledgment.

For explicit supervised dispatch from that leader, pass JSON `{"title":"…","brief":"…"}` on stdin to `maven-fleet dispatch --cwd ROOT --session LEADER_UUID --request REQUEST_UUID`. Keep the request UUID. Use `queue --cwd ROOT --session LEADER_UUID` to inspect the queue (add `--request UUID` or `--assignment UUID` for one entry); `recover` with the same root and leader session resumes supervision of existing requests, not a new launch. `configure --cwd ROOT --session LEADER_UUID --limit N` sets local concurrency per project and machine (default five). Excess work queues. Do not move delayed or blocked launches to another host. Report the actual state and next step, not success based on a visible tab. The extension services pending work while that leader is live and on re-entry. Resuming an interrupted leader is not a cross-machine takeover.

Use `timing` on dispatch, recovery, launch, status and message commands to distinguish elapsed time from cumulative file-lock wait, longest individual lock hold, and timeouts. These times are in milliseconds; nested holds overlap. A timeout is not permission to repeat a launch.

### Pick the worker, not the leader’s model

`/fleet` alone configures the worker. Choose harness, model and thinking level; fixed models skip the last step. `/fleet Review this` and `Review this /fleet` use the saved choice. `Review this /fleet config` changes it before sending the request. The first marked prompt opens configuration if necessary. Escape leaves the previous choice intact and sends nothing. Settings persist for this project, machine and profile. They do not change existing assignments or grant tool permissions.

The chooser refreshes stale availability for the chosen harness. Available models appear first. Unavailable models show the reason; selecting one explains it without changing the saved worker. Choose directly from native discovery. No billing trial or CLI version match is needed. The omp Gemini pilot and native Antigravity Ultra Gemini and partner allowances are different pools. Never switch pools implicitly. Unknown usage is not a billing guarantee. Inspect cached discovery with `maven-fleet catalog show --cwd ROOT --session LEADER_UUID`.

For older deferred or unstarted held assignments use `/fleet-pending` to choose by title or cancel. Escape leaves them untouched. Do not resubmit them or bypass a hold with `spawn`. A Herdr “Task complete” message reflects a turn, not verified work. Check the worker’s summary and the actual deliverable.

**Antigravity:** use an interactive native `agy` worker in Auto mode with its terminal sandbox, the existing personal sign-in and the worker-only MCP bridge. Keep paid fallback disabled. The assignment, Fleet session and native conversation IDs are distinct. Confirm the original worker’s model, account and startup acknowledgement. Do not use OMP editor keys, `/callsign` or revival pastes on agy.

Use Herdr for agy in both directions. `followup` reaches the verified idle worker; `send` can reach its registered leader. Check `maven-fleet message-status --request REQUEST_UUID` for the recorded delivery outcome. `sent` means Herdr accepted input, not that the worker saw it. Only `file_only` means no input was sent and the original worker can use `maven-fleet read-followup --request REQUEST_UUID`. Never resend uncertain input.

## Start and verify a worker

1. Select an **open or in-progress task** in the bound project; its UUID is the assignment ID. Use an unsynced local checkout. `.maven/team/<assignment UUID>/<session UUID>/` must be private, ignored and untracked. Set `MAVEN_SYNC_ROOTS` for additional synced directories.
2. Give the worker a sanitized brief with scope, expected outputs, permissions and who checks the work. Keep deliverables outside the assignment directory. Follow the domain skill for custody, disclosure and approvals.
3. On the **worker host** run `maven-fleet spawn --cwd ROOT --project PROJECT_UUID --assignment TASK_UUID --machine CORE_ID --nickname NICK --profile PROFILE --brief-file FILE`. Spawn automatically claims the bound project's short name in configured Home (e.g. `pairsoft` → `prsft`) or uses its existing claim. Do not invent a shorter spelling. A fresh assignment gets its own terminal, omp session and worker MCP; keep the returned directory, assignment and session IDs. A `hold` response does not authorize another spawn.
4. In the worker, run `mcp__maven_context "$ROOT" --view receipt`, then `maven-fleet hello --wait-ready --directory "$DIR"`. The leader supervises release and waits for acknowledgement automatically. Only after observing release load ordinary context and start the brief. `awaiting_leader` means the hello was saved but release was not observed: inspect the original assignment and repeat the wait in the same worker, not the work. Never start on a timeout or borrow another session's MCP.

**Collective unavailable:** keep the original worker. `maven-fleet status --directory "$DIR"` distinguishes current launch evidence from messaging. A missing route is not evidence of a different session; a conflicting grant or unverifiable session requires review. Use the exact idle editor's `/callsign` to inspect or correct its own grant under supervision. Do not take someone else's grant or remove claim files.

**Placement:** the default `--placement tab` places each new worker in a dedicated named background tab in the project's Herdr space. Shared worker panes (`--placement workers`) and a watcher below the leader (`--placement below-leader`) are explicit alternatives. If the space or leader pane is ambiguous, resolve the indicated target rather than launching another worker. Never guess from focus.

**Tools on the worker host.** Spawn and resume pass an explicit executable search path including the owner’s `~/.local/bin`, `/opt/homebrew/bin` and MAVEN’s `venv/bin`; they do not source login scripts or copy the leader’s credentials. To require additional tools, start the brief with `MAVEN-Team: {"required_clis":["anarlog","aws"]}`. Use literal command names, not shell fragments, arguments or paths. These requirements can share the same JSON object as `partners` and `recurring`.

`hello` checks `hc`, `herdr-app`, `omp`, `maven-fleet` and every declared CLI **from the worker’s own environment**. It reports the executable paths or missing names without running the tools or checking credentials. A missing CLI means do not start the assignment: restore the executable or its directory to the worker’s PATH, then repeat `hello` from the intended shell. Do not relaunch the worker or rerun a failed collector as a PATH test. A successful hello is evidence about that shell at that time, not a guarantee about later shells.

## Work and handback

End the worker turn with a plain-language summary: results, output paths, checks and anything unresolved. Leave the terminal open. No separate Fleet submission is required. Where custody, approvals or exact command records matter, use the applicable domain tool and its own receipts.

Use `maven_local_write` for ordinary local memory. Proposals remain optional for changes requiring review. An approval bound to one actor, operation or revision cannot be reused; do not repeat an action to see whether it worked.

The leader uses `maven-fleet checkin --directory DIR` to locate the original case and native session. Read the summary from Herdr or the harness’s saved session and check the actual output files. Keep the task `in_progress` or `blocked` while work or approvals are pending. Mark the bound task `completed` with results only after checking the work.

## Assigned recurring work

Use a recurring loop only if its assignment specifies cadence and stop condition. Within a cycle put the results in private check-in files, with one-way notices rather than bouncing acknowledgments. An assigned loop may schedule one self-prompt to its **own verified terminal** when the next cycle is due. It is machine input, not new human authority. Stop when paused, closed or past the stop condition; never leave a blind delayed paste running.

**Bounded revival:** if a Collective chain hits its limit, only the original assignment members may revive it. Fleet enforces two Herdr revivals per task. After the limit, use a file notice. The fixed prompt is labelled as agent input and is never owner approval.

**Typed notice or file check-in:** for a verified recipient, use `revive --confirm-no-dialog` when the regular OMP editor has focus, the session is idle, and there is no dialog. The helper replaces any existing editor text using named keys and submits only its fixed notice. Suggestions and draft-looking text are never owner input or a reason to wait. Herdr cannot atomically reserve focus, identify every dialog, or enforce a delivery deadline. This sequence is verified on macOS with hc 0.1.23 and OMP 19.5.1's default editor bindings (Super+A, Backspace, Enter). If the editor/key bindings are different or uncertain, or a dialog is open, use the file notice. Timed self-cues remain file-only on this core: it cannot guarantee delivery before the cycle expires. Do not use `--force`, Ctrl+C, or paste a workaround. A file notice does not wake the recipient.

### Run the check-in helper

At spawn, the registered leader may put `MAVEN-Team: ` followed by a one-line JSON object at the top of the brief. Optional `partners` entries name an exact `session_id` and `terminal` (e.g. `t3`) verified on the assignment core. Optional `recurring` contains positive `cadence_seconds` and absolute Unix `stop_at`. Put any earlier stop condition in the brief as well. Existing assignments without a staged revival scope use ordinary file check-ins; never add partners after the fact by guessing a callsign.

`maven-fleet revive --directory DIR --to SESSION_UUID --request-id REQUEST_UUID` sends only a fixed pointer to the assignment files or records the fallback notice. Use a stable request ID; inspect its prior result after a disconnect instead of issuing a new send. A due worker self-prompt uses its own session UUID **and `--due-at UNIX_SECONDS` from check-in**. This pins one scheduled cycle; a late retry cannot start another. Self-prompts do not consume the two partner-revival slots. No daemon is installed.

`maven-fleet pause-revivals --directory DIR` stops both kinds on that assignment. Use `maven-fleet checkin --directory DIR` to read the notice, budget and schedule. A missing or stale target is not a delivery; use the last verified file route.

## Exit one worker

Fleet’s idle leader checks completed tasks on recovery. It sends `/exit` through Herdr only to the exact foreground worker when the task is completed, nothing is pending, the worker is idle or done, and neither a hold nor a dialog blocks input. The command replaces the draft in an OMP editor or uses literal `/exit` and Enter for agy. Herdr cannot atomically reserve the editor against another person's input.

For one worker, `maven-fleet exit --directory DIR --status` reads the state without typing. The registered leader can run `maven-fleet exit --directory DIR --confirm-no-dialog` after checking the exact terminal and prompt. Do not ask the owner to type, use Ctrl+C, paste an exit as a chat message, or retry uncertain input. Read `exit --verify` until the same terminal is `finished`; idle is not finished.

**Holds:** record a stop with `maven-fleet exit --directory DIR --hold`. Release each hold with `--release-hold ISSUER` only on that issuer's explicit instruction. A successor cannot release a session-pinned hold. After explicit handover back, the original session can supply `--issued-generation NUMBER` from the receipt. For a legacy name-only hold, relay the exact issuer's release through the verified supervising leader. A hold release never permits replay of an attempted exit.

## Close or resume

Once the exact terminal is finished, Fleet releases the worker number. To close a stopped or legacy case manually run `maven-fleet close --directory DIR`. This does not change task state or results, reconcile memory or delete any files, including native sessions. Closing a worker is not completion of its task. Keep legacy case files as they are; they are not prerequisites for close.

To pause instead, use `maven-fleet close --directory DIR --resumable --reason TEXT --next-step TEXT` on the finished worker. `maven-fleet resume --directory DIR` reuses its original native session and worker number. Require a fresh verified hello and release before continuing. Native session deletion is a separate owner action.

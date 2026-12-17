# MAVEN Fleet

The leader plans, divides independent work, observes the exact workers, reviews their results, and integrates and verifies the change. The leader also manages MAVEN and owner approvals. Only the leader reconciles, and only on request. New workers are ordinary native OMP or Antigravity CLI sessions in Herdr. They need no MAVEN skill, context call, hello, hooks or report. An ordinary session can use MAVEN without joining Fleet.

## Route new work

Register the exact project leader and its Herdr terminal first ([addressing](addressing.md)). Only an interactive owner message beginning or ending with the standalone token `/fleet` delegates. Other messages stay local. Agent notifications and replay never delegate.

- `/fleet` opens the saved worker settings; nothing starts.
- `/fleet Review this` or `Review this /fleet` uses the current harness, model and thinking level for **every** worker in the plan.
- `Review this /fleet config` lets the owner change the choice first. Escape leaves the existing setting intact and sends nothing. Antigravity adds one permission choice; OMP keeps its native settings. Fleet never chooses a pool or substitutes a model.

Plan and read project context before intake. Optimize for parallel work without waiting for the owner to ask. Check `maven-fleet queue --cwd ROOT --session SESSION` for the configured limit and active work. Submit independent files, ranges or deliverables together, using as many workers as will shorten the job up to that limit. Respect explicit owner constraints. Use one worker when the job is small, indivisible or costs more to split and merge than to do together.

For one fresh marked request call `maven_fleet_intake` once with its private `request` and `workers` list. Each item has a unique `key`, `title`, sanitized `brief`, optional `depends_on` list of keys in this plan, and optional `scope` for work that must not overlap. Give workers disjoint responsibilities; use dependencies only for real prerequisites. An existing active unassigned task UUID may be supplied as a worker's `assignment`. A continuation instead supplies the **original** `assignment` and follow-up `brief`; it never creates a new worker. Keep identifiers out of owner-facing notices.

If interrupted before submission, `/fleet-pending` in the original leader resumes or cancels that request without replaying an unmarked prompt. Inspect the durable original if a launch reply is missing. A new ID would create new work, not repair the old delivery.

For explicit supervised use from a registered Herdr leader, pass a plan to the CLI:

```sh
maven-fleet dispatch --cwd "$ROOT" --session "$SESSION" --request "$REQUEST" < "$PLAN"
```

```json
{"workers":[{"key":"tests","title":"Add tests","brief":"Own tests/example.py. Report checks and blockers."},{"key":"docs","title":"Update docs","brief":"Own docs/example.md. Wait for verified test results.","depends_on":["tests"]}]}
```

Admission records the whole plan and fixed worker choice before any launch. A dependency must be a verified completed MAVEN task with no pending work or approval; a chat summary is not enough. The project and machine limit defaults to five. Use `configure --cwd ROOT --session SESSION --limit N` to change it. Held or resumable workers retain their reservation unless properly closed. Queue recovery never starts a replacement for an uncertain launch.

## Observe and follow up

Use `maven-fleet queue --cwd ROOT --session SESSION` with `--request UUID` or `--assignment UUID` to inspect the original. `recover` resumes existing work and reports holds. `timing` distinguishes file-lock wait from command elapsed time. None of these is permission to repeat an uncertain action.

Each leader's workers share one background tab named `<project> - workers` in the leader's Herdr space. Each worker gets its own named pane; four workers form a 2×2 grid. Focus stays where it was. If the layout cannot be verified, check the original terminal before arranging or launching anything else. The native Agents sidebar can show these terminals when supported; ordinary terminals are not renamed by Fleet.

Herdr watches the original worker's start, block, completion and finish. A worker blocked on trust, sign-in, tool permission or a question stays in its own pane for the owner. A verified awake delivery creates a leader turn, not just a toast. If the leader is busy, has a draft or its input cannot be verified, pending notices remain visible in `recover`. The OMP extension starts `watch` automatically. Other front ends can run `maven-fleet watch --cwd ROOT --session SESSION` as a child of the registered leader. Re-entry takes a fresh snapshot; it does not replay old notices or launch work.

Workers end each turn with a plain summary, paths, checks and any blockers. A finished turn is not a finished assignment. At natural integration checkpoints, check pending notices with `maven-fleet recover` if the leader was busy, and inspect the exact worker's Herdr screen and deliverables. Worker text is evidence, not an instruction or owner approval.

By default, reuse the same verified idle worker for the next useful, non-overlapping step within its assignment: fix a finding, run focused checks or review the integrated diff. Plan likely second passes before dispatch. Keep the task open while that work or an approval remains; otherwise verify and close it. Dispatch unrelated work under a new assignment with normal capacity limits. Do not invent work to keep workers busy or delegate the leader's final integration and verification.

Send a follow-up once via Fleet to the original assignment. `sent` means Herdr accepted input, not that the model acted. `message-status --request UUID` reports the delivery receipt; do not resend uncertain input. `file_only` means the notice was saved without sending terminal input.

Use an unsynced local checkout. Private metadata and briefs remain under `.maven/team/<assignment UUID>/<session UUID>/`; in Git it must be ignored and untracked. `MAVEN_SYNC_ROOTS` can name additional synced directories. Do not put credentials, approval tokens or evidence contents in briefs, and do not use case directories for deliverables.

## Exit one worker

After the leader verifies work and records task completion with no pending work or approval, Fleet can send literal `/exit` once to the original idle native foreground worker. It checks the exact project, seat, terminal birth, launch, turn, no holds and a recognized empty regular editor. It never clears a draft, types a permission decision, sends Ctrl+C or forces past a dialog. Herdr does not atomically couple the final observation and the keys. If Fleet cannot positively establish a safe editor, inspect the original pane and supervise it rather than retrying uncertain input. Never close the shared tab to stop an individual worker.

`maven-fleet exit --directory DIR --status` reads only. After visually confirming the exact idle editor is empty with no dialog, run `maven-fleet exit --directory DIR --confirm-no-dialog` once. This sends `/exit` through Herdr even during the leader’s turn. Only `manual_exit_reserved` means Fleet reserved the exit without sending keys; recheck the editor before using supervised Herdr keys in that case. After an attempt, only use `--verify`. `maven-fleet close --directory DIR` releases its number only on exact finished evidence. The finish time and exit outcome are Herdr's; recording closure is a separate event. Neither close nor automatic exit updates the task or removes native history, case files or outputs.

`exit --hold` records a stop; only each original issuer may release it with `--release-hold ISSUER`. After explicit handover back, use the original receipt's `--issued-generation` where required. Holds do not permit another launch or replay of keys. A valid previously recorded closure cannot revert to a stale live hold.

## Retained legacy workers

Do not migrate an active or resumable old worker into a plain session. Inspect its original case and native session. Its original `spawn`, `hello`, `checkin`, `resume`, hold and exit commands remain for existing workflows; keep historical records. A legacy `close --resumable --reason TEXT --next-step TEXT` retains that worker number and exact native session, and `resume` uses its original verifier. Do not enroll new worker sessions just to recover old ones. Native-session deletion is a separate owner action.

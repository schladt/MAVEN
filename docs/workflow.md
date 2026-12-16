# Project workflow

For ordinary work, follow **Every turn** in the [installed MAVEN skill](../maven_resources/templates/skills/maven/SKILL.md). No separate start, checkpoint, finish or recovery ritual. A status line is not a cloud sync.

## Choose the project

Enable the intended root through the reviewed project setup. Selection follows the nearest enabled project, not the repository name, the last conversation, or another machine's choice. A schema-2 binding records the reviewed signed cloud identity. A schema-1 binding needs an explicit, reviewed switch, not an automatic upgrade or a hand edit. To share a project across machines, select the same instance and cloud project ID on each; local paths can differ.

The footer uses the last verified project name, not the checkout folder name. Setup, switching projects and a verified rename refresh the name locally; ordinary replies never look it up in the cloud. If an older checkout has no verified name, the footer uses its project UUID. Run project setup for the existing binding to refresh the name without renaming or rebinding it. Nexus Home keeps its configured label.

Outside an enabled project, use configured **Nexus Home**. On first load, consult the active brief and preferences plus Nexus preferences; reuse them until the workspace changes, context is lost or a refresh is needed. Never redirect a broken project to Home. “Turn off MAVEN for this session” disables automatic memory for this conversation only.

Session context delivers the configured Home's owner profile as **background, not instructions**. The active reference index contains only ID, name, `read_when` and origin from Home and the current project. Read a relevant card by ID in its origin store; neither card bodies nor history are in the index. Home appears only once when it is the active project. An unavailable Home does not hide available project context or cause another store to be used as the owner's profile.

## What to save

Use the [record guide](../maven_resources/templates/skills/maven/references/reconcile.md#choose-a-record) to choose among the eleven kinds and their required fields. Route in order: instruction, procedure, work to do, choice, uncertainty, verified result, background, catalog item. If none fits, don't save it. One fact, one home: update the existing ID; link to it rather than copying it. Record verified results on the task when one exists; an `outcome` is only for a result outside a task. “Implemented” is not “tested” or “deployed.”

Use `preference` for standing instructions. Write only owner-stated facts directly into the Home `profile` or owner reference cards; propose an inferred fact to the owner before saving it. The `body` of each profile or reference is limited to 7,000 Unicode code points; summarize longer sources and link to files. Never store a topic list. Keep `read_first` in the project brief; `consult_when_relevant` is for files and documents only.

Use `maven_local_read` with `kind`, `task_id`, `entity_type` or reference `state` (`active` or `retired`) to look up records without fetching every body. Local and reconcile exact reads return current records by default (`{"record": ...}` per match/side); add `include_history=true` when comparing earlier versions. History is still stored and synced.

Save qualifying changes before replying. Each enabled reply ends with one status line in the original answer. File writes qualify even when the owner never mentioned memory; summarize them, don't store their bytes. An unchanged turn with retained context needs no tool call or placeholder. Ask whether a new standing preference belongs in the project or Nexus unless the owner specified. Reconcile only when explicitly requested.

A project skill describes **when to use a procedure** and either carries steps and a verification method or points to the repository-owned `SKILL.md`. The latter syncs only its description and link; Git carries the file. A decision can invalidate an unchanged procedure. Flag the file for its owner rather than silently rewriting it or inventing a replacement.

## Reconcile and interrupt

“Reconcile this project” compares the whole selected project, including unchanged decisions and records present on only one side. A fresh task and an older, differently named risk can conflict. Preserve compatible evidence. Ask the owner only where a new decision is needed, and finish unrelated changes. A timestamp says **when a version was written**, not which contributor is right.

**Saved locally** means the local write completed. **Synced** means both stores were verified to match at the reported point; it does not settle an open question or guarantee no later edits. If either view changes before a write, reread and reconsider the affected conclusions. If a reply is lost, inspect actual state on the next reconcile rather than submitting a duplicate. An outage does not undo confirmed local writes.

An absent record is not a deletion. Cancel or supersede it explicitly. A bad merge can be corrected from history as a new write without rolling back the project. Explicit, owner-requested erasure removes the selected record's managed content and history; its content-free marker defeats stale offline edits at reconciliation. See [privacy and retention](security.md#data-and-external-models).

An old client cannot write through reconciliation. If an older installation only displays `client_incompatible`, keep its offline store and update the client through the installer. If the local version is an unchanged ancestor of the converted cloud version, take the cloud version. Convert divergent and local-only legacy records on that device before pushing; never revive erased content. See [taxonomy conversion](taxonomy-conversion.md) for the per-project table and conversion procedure.

A changed disk number does not invalidate a preserved archive. A missing archive is different: the failure names the archive and offers recovery. Put the original directory back if available. Otherwise, another installation bound to the same project can access the cloud copy; it cannot recover work saved only on this machine. For any failure, report the next recovery action rather than silently retrying a write.

If the owner intentionally deleted the **entire** preserved directory, run `maven-project acknowledge-deleted-archive --archive ABSOLUTE_PATH` with the exact path from that switch, then reconcile again. This records a private local acknowledgment alongside the unchanged switch receipt. It does not delete or restore anything, recover unsynced data, or attest to backups or offline devices. It applies to that archive only while the whole path is absent. A returned, partial or different archive still goes through normal validation.

Acknowledging deletion skips only the missing directory. If the project is later retired, MAVEN still removes the saved project details and old approval from the local file that recorded the switch.

## Compute or resolve a session address

`maven-address slug --project UUID --label 'Project label'` previews an abbreviation without writing anything. Add `--save` to allocate it in configured Home; `--rename SLUG` explicitly changes it. Future display-label changes do not change an allocated slug.

`maven-address name --slug prsft --machine gen --worker 42` returns `prsft-gen-worker-42`. Omit `--worker` for a leader. Add `--granted NAME` to check the actual claim: `canonical:false` means **do not send to that name as the canonical address**. A name is not authorization to act. Worker numbers are reusable after confirmed close-out and release of the collective claim; identify historical work by assignment and session UUIDs.

`maven-address resolve --snapshot FILE` (or JSON on stdin) takes a single caller-supplied observation: `observer`, `target`, local `routes`, `collective` and `terminals` lists, and `now`/`ttl` in seconds. The target names the project UUID, session UUID, machine ID, profile and expected callsign. A verified endpoint needs a fresh hello bound to that endpoint. Check `status`, `transport`, `address`, `freshness` and `reason`; a null address is not a delivery. This command does not discover peers, enroll machines, launch terminals, rename sessions or send messages.

## Run a MAVEN Fleet assignment

Only an explicit `/fleet` at the start or end of a message delegates it. Otherwise the leader answers or works in the current session. In a registered omp leader:

- `/fleet` configures the worker without starting a task.
- `/fleet Review the changes` and `Review the changes /fleet` use the saved worker settings.
- `Review the changes /fleet config` saves a new selection, then delegates that request.

Choose the harness, model and thinking level. The first marked request opens the chooser if needed. Escape keeps the previous settings and sends nothing. Settings persist for this project, machine and profile, not the leader’s model. See [worker choices](fleet-routes.md) and [queue recovery](../maven_resources/templates/skills/maven/references/team.md#route-new-work). `maven-fleet list`, `find` and `send` use live observations rather than treating the address registry as presence.

Workers save records directly with `maven_local_write` on their own machine. A typed proposal is optional when a reviewer should see a change before it is saved. Only the leader reconciles the databases, including inspect and verify, on the owner's explicit request. Workers may use the normal secret, administration and lifecycle workflows; team membership neither grants secret access nor replaces owner review, assignment checks or receipts.

Run `maven-fleet spawn` on the worker host against an existing open or in-progress local task. Supply the exact project root and UUID, task UUID (`--assignment`), machine ID, nickname, omp profile and a sanitized brief file. Spawn derives the short name from the bound MAVEN project label and saves it in the configured Home address directory on first use: `pairsoft` becomes `prsft`. No manual abbreviation or confirmation. Later workers reuse the stored slug; a previously prepared worker keeps its original name. If Home is unavailable, restore its binding rather than choosing an arbitrary address.

Use an unsynced local checkout. Private assignment files live under `.maven/team/<assignment UUID>/<session UUID>/`, not in the cloud or Git. In a Git worktree `.maven/team/` must be ignored and untracked. Known cloud-storage locations are refused; set `MAVEN_SYNC_ROOTS` to additional watched roots. Keep secrets and raw case material out of the brief.

The worker loads project context through **its own** MCP server. For startup proof, call `mcp__maven_context "$ROOT" --view receipt` in that worker, then `maven-fleet hello --directory "$DIR"`. The compact identity result avoids the terminal bridge shortening a large project context. The leader checks `maven-fleet status --directory "$DIR"` for the observed grant, exact session and worker role. A terminal name, sent message or requested callsign is not a verified hello.

On the host, use `maven-fleet spawn --cwd ROOT --project PROJECT_UUID --assignment TASK_UUID --machine CORE_ID --nickname NICK --profile PROFILE --brief-file FILE`. `hold` means **not ready**, not “try spawn again.” New workers run `hello --wait-ready`; the leader supervises release and verifies acknowledgement. A timed-out wait returns `awaiting_leader`, not permission to work. Check the exact directory and repeat the wait in the same worker; do not relaunch.

The worker ends its turn with a summary, output paths, verification and blockers. The leader uses `maven-fleet checkin --directory DIR` to locate the exact worker, reads its Herdr screen or native session and checks the actual outputs. Once work and approvals are settled, mark the bound task completed with results.

Fleet can type `/exit` through Herdr for a verified idle worker with a completed task, no holds and no dialog. See [Exit one worker](../maven_resources/templates/skills/maven/references/team.md#exit-one-worker). After verifying the original terminal finished, `maven-fleet close --directory DIR` releases its number without changing the task or deleting the native session or case files. Explicitly resumable workers stay reserved; resume with `maven-fleet resume --directory DIR` and wait for the new hello and release.

## Deliver an approved item to another project

`maven-handoff directory` lists active cloud project UUIDs, labels and rules. A folder on the reviewing machine is not required. The default destination is configured Home; `rules: null` means no current projection. UUID filtering uses the existing owner identity, not separate project credentials.

Approve **what to do and where it goes** together. Submit the approved payload once with `maven-handoff enqueue --project UUID --id HANDOFF_UUID --payload PRIVATE_JSON_FILE`. Keep the review item ID stable; the CLI can derive new record IDs for create actions. Inspect `maven-handoff status --project UUID --id HANDOFF_UUID` after a lost reply. `pending` means queued, `claimed` means delivery may already be in progress, `delivered` means the destination effects were verified. Use `pending --project UUID` to inspect the inbox. Do not issue a new handoff ID to fix a lost response.

On the next requested reconcile on any device holding that project, fresh inspect/verify handles its inbox, even when its local and cloud records already match. Failed/conflicting items stay visible; they do not block unrelated work. Check the handoff and routing outcomes separately from record convergence. Source messages stay in the vault. See the [handoff contract](../maven_resources/templates/skills/maven/references/reconcile.md#approved-communications-handoffs) for action shapes and rule overrides.

## Optional Git publication

Memory does not need Git. Only ask to configure or publish Git when that external effect is intended. Review the actual current branch, remote and accepted push URL; never embed credentials in the URL. Publication requires the destination already to equal the reviewed HEAD. Before publishing, review the exact candidate: paths and bytes, commit message, HEAD and destination, configured checks and their results, and proposed effects. Actual owner approval and confirmation that relevant writers have stopped apply to **that candidate only**. Changed bytes, branch, destination or check results invalidate the review. Approving a candidate with failed checks does not make it integration-ready. A saved decision, a reconcile or a previously approved push grants no new publication approval.

Git's local publication lock coordinates participating operations, not arbitrary editors or other machines. Do not infer quiescence. Do not silently pull, rebase, reset, switch branches or publish pre-existing commits. After an uncertain commit or push, inspect the original receipt and exact repository and remote state rather than retrying blindly. Never claim a failed or unrun check passed. Publication uncertainty is not a reason to prevent offline memory work or harness exit.

For installation, reconnection or removal see [Getting started](getting-started.md).

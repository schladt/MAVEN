# Project workflow

For ordinary work, follow **Every turn** in the [installed MAVEN skill](../maven_resources/templates/skills/maven-core/SKILL.md). No separate start, checkpoint, finish or recovery ritual. A status line is not a cloud sync.

## Prompt controls

Append a standalone token to the request, even after a line break. **AGY requires this suffix**; OMP also accepts it at the start. These instructions limit what the assistant changes, not what it can read.

- `Compare the branches /chat-only` lets the assistant inspect Git history and files, then answer only in chat.
- `Plan the cache migration /plan-only` returns the plan in chat and creates one new Markdown file in the workspace, for example `cache-migration-plan.md`. The assistant chooses a project-specific name, never overwrites an existing file and reports the path or any creation failure. It does not execute the plan.
- `/chat-only` wins if both appear. A quoted example or a token in the middle is not a control. The next ordinary request runs normally.

Both modes allow read-only tools, including shell commands, Herdr, MCP, scoped MAVEN lookups and web search. Apart from the one new plan file, the assistant makes no changes: no edits, mutating commands, commits, pushes, memory writes or proposals, outbound messages, delegation, approvals, deployments or settings changes. Neither mode adds a MAVEN footer. These are instructions, not a sandbox or a change to the harness's normal history or continuity behavior.

`/review` uses [maven-review](../maven_resources/templates/skills/maven-review/SKILL.md). Request a diff or code review for security, performance and unnecessary complexity. Findings go to the requester; fixes require an explicit request.

`/approver` uses [maven-approver](../maven_resources/templates/skills/maven-approver/SKILL.md). Appoint a specific agent, name the task, requester and limits, and say when delegation ends. The requester sends proposed actions to that agent; it answers, approves in scope or offers an alternative. It hands back a decision log and stands down when you return. Delegation does not satisfy a personal approval or override a protected operation.

`/recall` and `/maven-recall` request historical context, not authorization. In OMP, the hook stages recall for the next ordinary turn.

## Choose the project

Enable the intended root through the reviewed project setup. Selection follows the nearest enabled project, not the repository name, the last conversation, or another machine's choice. A schema-2 binding records the reviewed signed cloud identity. A schema-1 binding needs an explicit, reviewed switch, not an automatic upgrade or a hand edit. To share a project across machines, select the same instance and cloud project ID on each; local paths can differ.

The footer uses the last verified project name, not the checkout folder name. Setup, switching projects and a verified rename refresh the name locally; ordinary replies never look it up in the cloud. If an older checkout has no verified name, the footer uses its project UUID. Run project setup for the existing binding to refresh the name without renaming or rebinding it. Nexus keeps its configured label.

Outside an enabled project, use configured **Nexus**. On first load, consult the active brief and preferences plus Nexus preferences; reuse them until the workspace changes, context is lost or a refresh is needed. Never redirect a broken project to Nexus. “Turn off MAVEN for this session” disables automatic memory for this conversation only.

Session context delivers the configured Nexus's owner profile as **background, not instructions**. The active reference index contains only ID, name, `read_when` and origin from Nexus and the current project. Read a relevant card by ID in its origin store; neither card bodies nor history are in the index. Nexus appears only once when it is the active project. An unavailable Nexus does not hide available project context or cause another store to be used as the owner's profile.

## What to save

Use the [record guide](../maven_resources/templates/skills/maven-core/references/reconcile.md#choose-a-record) to choose among the eleven kinds and their required fields. Route in order: instruction, procedure, work to do, choice, uncertainty, verified result, background, catalog item. If none fits, don't save it. One fact, one home: update the existing ID; link to it rather than copying it. Record verified results on the task when one exists; an `outcome` is only for a result outside a task. “Implemented” is not “tested” or “deployed.”

Use `preference` for standing instructions. Write only owner-stated facts directly into the Nexus `profile` or owner reference cards; propose an inferred fact to the owner before saving it. The `body` of each profile or reference is limited to 7,000 Unicode code points; summarize longer sources and link to files. Never store a topic list. Keep `read_first` in the project brief; `consult_when_relevant` is for files and documents only.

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

`maven-address slug --project UUID --label 'Project label'` previews an abbreviation without writing anything. Add `--save` to allocate it in configured Nexus; `--rename SLUG` explicitly changes it. Future display-label changes do not change an allocated slug.

`maven-address name --slug prsft --machine gen --worker 42` returns `prsft-gen-worker-42`. Omit `--worker` for a leader. Use `maven-fleet find --to prsft-gen-leader` to resolve the canonical name through Herdr, and `send --to` to reach that exact seat. A name is not authority. Worker numbers are reusable after verified close; identify historical work by assignment and session UUIDs.

`maven-address resolve --snapshot FILE` (or JSON on stdin) takes a single caller-supplied observation: `observer`, `target`, local `routes`, `collective` and `terminals` lists, and `now`/`ttl` in seconds. The target names the project UUID, session UUID, machine ID, profile and expected callsign. A verified endpoint needs a fresh hello bound to that endpoint. Check `status`, `transport`, `address`, `freshness` and `reason`; a null address is not a delivery. This command does not discover peers, enroll machines, launch terminals, rename sessions or send messages.

## Run a MAVEN Fleet assignment

Only an explicit `/fleet` at the start or end of a message delegates it. Otherwise the leader answers or works in the current session. In a registered omp leader:

- `/fleet` configures the worker without starting a task.
- `/fleet Review the changes` and `Review the changes /fleet` use the saved worker settings.
- `Review the changes /fleet config` saves a new selection, then delegates that request.

Choose one saved harness, model and thinking level. Antigravity adds a permission/sandbox preset; OMP inherits its existing permissions. Escape saves nothing. The leader parallelizes independent work by default up to the configured limit, using fewer workers when splitting would slow the job down. The leader handles dependencies, approval and verification locally. See [worker choices](fleet-routes.md) and [planning and recovery](../maven_resources/templates/skills/maven-core/references/team.md#route-new-work).

Each leader's OMP or AGY workers share one background Herdr tab named `<project> - workers`. Each worker gets a named pane and a private brief. Workers finish with a plain summary, checks and any blockers. No worker-side MAVEN, handshake or report is required. Herdr signals when the original worker needs attention or is done; the leader verifies deliverables before recording task completion. Only the leader reconciles, and only on request.

Fleet closes the exact finished terminal after completion, without changing the task or deleting native history. It can send literal `/exit` only when its [safety checks](../maven_resources/templates/skills/maven-core/references/team.md#exit-one-worker) pass. Use the original retained protocol for legacy or resumable workers.

## Drain retained handoffs

Use `maven-handoff pending --project UUID` or `status --project UUID --id HANDOFF_UUID` to inspect existing delivery. A requested reconcile can still process an existing item and verify its effects. Do not enqueue or reroute through the retired handoff entry. For an unclaimed item, cancel or reject only the exact current receipt digest. Report pending or uncertain legacy delivery separately from memory convergence.

## Optional Git publication

Memory does not need Git. Only ask to configure or publish Git when that external effect is intended. Review the actual current branch, remote and accepted push URL; never embed credentials in the URL. Publication requires the destination already to equal the reviewed HEAD. Before publishing, review the exact candidate: paths and bytes, commit message, HEAD and destination, configured checks and their results, and proposed effects. Actual owner approval and confirmation that relevant writers have stopped apply to **that candidate only**. Changed bytes, branch, destination or check results invalidate the review. Approving a candidate with failed checks does not make it integration-ready. A saved decision, a reconcile or a previously approved push grants no new publication approval.

Git's local publication lock coordinates participating operations, not arbitrary editors or other machines. Do not infer quiescence. Do not silently pull, rebase, reset, switch branches or publish pre-existing commits. After an uncertain commit or push, inspect the original receipt and exact repository and remote state rather than retrying blindly. Never claim a failed or unrun check passed. Publication uncertainty is not a reason to prevent offline memory work or harness exit.

For installation, reconnection or removal see [Getting started](getting-started.md).

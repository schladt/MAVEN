# Project workflow

For ordinary work, follow **Every turn** in the [installed MAVEN skill](../maven_resources/templates/skills/maven-core/SKILL.md). No separate start, checkpoint, finish or recovery ritual. A status line is not a cloud sync.

## Prompt controls

Append a standalone token to the request, even after a line break. **AGY requires this suffix**; OMP also accepts it at the start. These instructions limit what the assistant changes, not what it can read.

- `Compare the branches /chat-only` lets the assistant inspect Git history and files, then answer only in chat. `Ask the Nexus leader for its view /chat-only` also lets it message that agent for read-only advice. It can answer other agents' requests for advice too. The same no-persistent-change limit applies to everyone consulted, and implementation is never handed off.
- `Plan the cache migration /plan-only` returns the plan in chat and creates one new Markdown file in the workspace, for example `cache-migration-plan.md`. The assistant chooses a project-specific name, never overwrites an existing file and reports the path or any creation failure. It does not execute the plan.
- `/chat-only` wins if both appear. A quoted example or a token in the middle is not a control. The next ordinary request runs normally.

Both modes allow read-only tools, including shell commands, Herdr, MCP, scoped MAVEN lookups and web search. Apart from the one new plan file, the assistant makes no persistent changes: no edits, mutating commands, commits, pushes, memory writes or proposals, delegation, approvals, deployments, settings changes or other external side effects. It sends no messages except `/chat-only` consultation. Neither mode adds a MAVEN footer. These are instructions, not a sandbox or a change to the harness's normal history or continuity behavior.

`/review` uses [maven-review](../maven_resources/templates/skills/maven-review/SKILL.md). Request a diff or code review for security, performance and unnecessary complexity. Findings go to the requester; fixes require an explicit request.

`/approver` uses [maven-approver](../maven_resources/templates/skills/maven-approver/SKILL.md). Appoint a specific agent, name the task, requester and limits, and say when delegation ends. The requester sends proposed actions to that agent; it answers, approves in scope or offers an alternative. It hands back a decision log and stands down when you return. Delegation does not satisfy a personal approval or override a protected operation.

`/recall` and `/maven-recall` request historical context, not authorization. In OMP, the hook stages recall for the next ordinary turn.

## Long conversations

MAVEN saves each conversation as it grows, in the background, at any length. It saves the words typed by you, other agents and the assistant, with who wrote them. Of tools it keeps only names, outcomes and written files, never their input or output. Resume and compact a conversation as you like: there is no need to start a new one for memory's sake.

Nothing is added to a conversation that already has what it needs. A new conversation gets open work and recent requests with their final replies from the project's other conversations. After a compaction, it also gets back the earlier requests of yours that the compaction dropped.

`/recall status` in OMP shows whether this conversation is up to date and lists any recorded gap. The dashboard shows the same under **System & Health**.

Earlier versions stopped saving a conversation once its transcript passed 32 MiB. New messages are saved again from the first use of this version, and the missed part is recorded as a gap. Fill it with the same profile's `maven --root ABS`:

```sh
maven --root ABS recover inventory --project UUID              # Count what is missing. Changes nothing.
maven --root ABS recover start --project UUID --session ID     # Read the missed part in the background.
maven --root ABS recover stop --project UUID --session ID      # Keep what was recovered and leave the rest as a gap.
maven --root ABS recover verify --project UUID --session ID    # Compare the whole transcript with what is saved.
```

Add `--harness agy` for Antigravity. New messages keep being saved during a recovery, a restart continues where it stopped, and repeating a recovery adds nothing twice. Recover a conversation on one machine only; its messages reach the others by normal sync.

## Choose the project

In 0.2.0, match the project UUID and the physical workspace on the current device. Use `workspace.preview` and `workspace.save` to bind a path on that device. Check `maven_project_scope()` before using project tools. A missing or changed binding is not permission to switch projects.

For cross-project access the operator runs `maven --root ABS nexus PROJECT_UUID` in the active bound Nexus workspace on each device. Reconnect and verify `scope=nexus`. Neither a title nor a replicated record grants this scope. “Turn off MAVEN for this session” disables automatic memory for this conversation only.

## What to save

Use a task for work that needs a next step, owner or outcome. Use a knowledge proposal for durable decisions and reusable facts. Preserve the record ID and use the exact current revision for edits. If a write is interrupted, inspect its request receipt before retrying. A local receipt does not prove peer delivery.

## Work with a team

Use `/fleet` for an explicit assignment. The leader plans the work, supervises the workers, checks their results and updates project memory. Keep a follow-up on the same assignment with its worker. A message to another leader is not a new assignment. See [Fleet supervision](../maven_resources/templates/skills/maven-core/references/team.md) and [addressing](../maven_resources/templates/skills/maven-core/references/addressing.md).

For installation, reconnection or removal see [Getting started](getting-started.md).

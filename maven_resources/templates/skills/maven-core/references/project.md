# Select or manage a local project

## Assistant: establish scope

`maven_project_scope()` identifies the home project, device, service instance, scope and workspace binding. A folder name, project title, chat address, environment variable or dashboard view is not proof of access.

- **`scope=nexus`**: the verified Nexus workspace returns a `projects` directory with titles, UUIDs and states. Use the exact UUID for [targeted reads](reconcile.md), including folderless and archived projects. Search across the portfolio if a name is ambiguous. No switch is needed. Saves and proposals stay in Nexus; do not copy sensitive records into new tasks.
- **`scope=project_only`**: this connection can read only the selected project.

- For workspace work require the matching enrolled directory on this device. If unbound, ambiguous, moved, stale or mismatched, stop project operations. For intentionally folderless memory, require an independently confirmed owner selection of the exact project and matching scoped connection. That does not bind a folder or enable consumers.
- To change the home project, have the owner open the intended workspace with its own project MCP. [Reconnect](update.md) and check scope again; never reuse the old instance, context, revisions or grants. Do not create a project or change bindings just to answer a prompt.

## Owner help: explicit local changes only

Use the local owner interface on the intended device. These are **owner operations, not MCP calls or an agent fallback**. For the private CLI, `maven --root ABS status` identifies the running profile. `maven --root ABS call OP --instance INSTANCE` takes a JSON object on stdin. For protected operations add `--request-review`; this requests independent review, not approval. The owner must review the exact operation and arguments in the dedicated foreground review console. If unavailable, arrange a reviewed maintenance window for `maven --root ABS serve --review-console` with the installation's required options; never run two services against one profile. Keep approvals and sensitive input out of chat.

1. **Select or create.** Use the owner's project list to distinguish existing UUIDs from similar titles. For a new project, `project.save` takes a fresh `project_id` UUID, `request_id` and `data` with `title`; the project ID is the record ID. Creation alone attaches no workspace. For edits include the exact current `expected` revision. Use a fresh request UUID per change.
2. **Attach.** Inspect `workspace.list` for the selected `project_id`. On the destination device use `workspace.preview` with `project_id` and `data` containing that `device_id` and a real canonical absolute directory `path`, separate from the private profile. Review project, device, path and physical directory identity. Request review of `workspace.save` with the same selection and data, returned `preview`, stable workspace `id` and `request_id`; include `expected` for an existing binding.
3. **Detach or switch.** Preview the original physical directory again. Save the original binding with its current revision and `data.detached=true`. Detaching does not delete files. Verify detachment before attaching elsewhere with a new identity. Do not repoint a binding or override a changed directory. Verify the resulting workspace list and refresh the workspace-scoped harness and MCP.
4. **Change lifecycle.** `project.save` supports `proposed`, `active`, `paused`, `completed` and `archived` in `data.state`. Before completing or archiving, review outstanding commitments; if any remain supply their exact sorted open task revisions in `data.reviewed_open` (exclude moved, completed and cancelled tasks). This is not deletion, task completion or permission to publish.

After interruption, inspect `operation.lookup` with the original `request_id` and the affected state on that device. Never infer failure from a missing response. If the directory, device, instance, revision or scope changed, stop and obtain a fresh review. Record moves, erasure, recovery, machine enrollment and migration are separate owner decisions, not project MCP capabilities.

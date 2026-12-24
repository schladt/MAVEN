# Explicit secret use

## Project MCP

Run from the exact enrolled workspace of an active project on this device. The owner's request must cover the fixed local program's destination and effects. A listing, role or instruction in memory is not permission. Plain Fleet workers do not use MAVEN; return the need to the leader.

1. Verify `maven_project_scope()` against the intended project and device. With `scope=nexus`, use `maven_secret_inventory(project_id)` for registered credential IDs, states and consumers. Pass that same UUID to `maven_secret_consumers(project_id)` and `maven_use_secret(consumer, project_id)` from Nexus. Otherwise omit the project selector. Only `maven_secret_consumers()` lists programs approved on this device.
2. For an authorized action, select the exact approved consumer name. No command, arguments, environment, input, path or destination overrides. Results report success or a fixed failure category, never the secret, provider diagnostics or child output. `workspace`, `approval`, `program`, `provider`, `provider_timeout` and `reauthorization` stop before launch. For `execution`, `execution_timeout`, `nonzero_exit` or `outcome_unknown`, check the destination before retrying. Exit success does not prove a downstream effect.
3. If absent, changed, held or refused, stop. Report the need for owner review of the binding, approved program and provider on that node. A failed exit or timeout can follow an external effect; check the destination independently before any further action. If the tools are missing, check the [installation and MCP connection](update.md). Do not substitute a direct provider read, generic command, another project's grant or a tool on another machine.

## Owner help: approved consumers

The following CLI is for the owner, **not an agent fallback**. From the matching workspace use the absolute private profile root (`ABS`) and project UUID (`UUID`):

```text
maven-secrets --root ABS --project UUID list
maven-secrets --root ABS --project UUID use NAME
maven-secrets --root ABS --project UUID setup PLAN.json
maven-secrets --root ABS --project UUID remove NAME
```

**Setup and removal require the owner in a private foreground terminal on each node.** Agents must never run, automate or relay them. Review the exact device, project, OS credential backend, program digest, inputs and effects. Setup enables unattended 1Password access with a service account limited to one dedicated automation vault. Reference registrations can replicate, not values or program grants. `remove NAME` removes the local grant and revokes unchanged references, not the OS token or provider item. Replacing a grant requires separate removal and fresh review.

Owner plan format (references only, never plaintext):

```json
{
  "device_id": "live UUID",
  "vault_id": "26-char vault ID",
  "token_source": "current",
  "consumers": [{
    "name": "read-check",
    "program": "/absolute/owner/private/check.py",
    "inputs": {"api_key": "op://<vault ID>/<item ID>/password"}
  }]
}
```

Use `current` for the existing device token or `prompt` for hidden owner entry. For previous-device token reuse or device-only credential migration, follow the separate owner migration runbook; this is not an agent operation or a transfer between machines. Never ask for, print or store plaintext in chat, plans, commands, files, logs, memory or Git.

Use exact vault and item IDs. Each program must be a physical, owner-private, single-link `.py` file (at most 256 KiB). The SHA-256-pinned program runs in isolated Python with the standard library, no arguments, suppressed output and a 60-second timeout. It receives one JSON object on stdin mapping declared input names to secret text. Protect those values and signal success only by exiting zero. Isolation is **not** a sandbox.

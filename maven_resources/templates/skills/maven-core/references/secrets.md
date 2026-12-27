# MAVEN Secret Store (MSS)

Managed provider credentials live in 1Password. The OS credential store holds the **device service-account bootstrap**, not provider tokens. Never retrieve a value, ask for a token in chat, try a desktop login or substitute another profile. A provider consent request is separate from authorizing access to its stored credential.

For a managed skill, verify project scope, use its documented profile and run its installed entry point with the paired MAVEN interpreter from the enrolled project. A skill binding authorizes only that skill and profile; `maven_use_secret` is for fixed programs, not a way to invoke a skill. For a missing grant report the skill, profile, project and the command the owner needs. Stop before any provider operation.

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
maven-secrets --root ABS --project UUID setup NAME --program ABS.py --vault-id VAULT_ID --input FIELD=op://VAULT_ID/ITEM_ID/password
maven-secrets --root ABS --project UUID setup NAME --skill SLUG --profile PROFILE --vault-id VAULT_ID --input FIELD=op://VAULT_ID/ITEM_ID/password
maven-secrets --root ABS --project UUID remove NAME
```

Setup and removal act directly on this device. Set up one consumer at a time with 1–16 `--input` references to a dedicated automation vault. Use `--token-source current` for the existing device token or `--token-source prompt` for hidden owner entry. Never put values or tokens in chat, arguments, logs, files, memory or Git.

Each device service account must see exactly its dedicated vault. Keep read-only inputs separate from writable OAuth state and from recovery or personal vaults. Pre-create one Password item per documented field. Where the skill rotates a field, allow updates only in its dedicated automation vault. For the first use of each vault add `--token-source prompt` in the owner's terminal. No service token is copied from another device.

For unattended collection, the owner runs the skill setup command separately from the selected Nexus workspace with `--service` and a distinct consumer name. That grant is unavailable to an ordinary project invocation. Reference metadata can replicate, not values or grants. `remove NAME` revokes the local grant and unchanged references, not the provider item or OS bootstrap. Replace an incorrect binding by removing it and setting it up again.

Use exact vault and item IDs. Each program must be a physical, owner-private, single-link `.py` file (at most 256 KiB). The SHA-256-pinned program runs in isolated Python with the standard library, no arguments, suppressed output and a 60-second timeout. It receives one JSON object on stdin mapping declared input names to secret text. Protect those values and signal success only by exiting zero. Isolation is **not** a sandbox.

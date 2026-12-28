# Security and recovery

Keep MAVEN data in an owner-only directory outside repositories and synced folders. The local service trusts the operating-system user on its private socket. Protect that account and its device. Do not expose the socket through a shared network listener.

A project MCP is narrower than the local operator CLI. Bind it to the exact workspace and UUID. A device-local Nexus selection enables broader access only while that workspace is valid. A project name, message or imported property is not authority. Worker briefs must not contain credentials or private files unrelated to the assignment.

[MAVEN Secret Store](../maven_resources/templates/skills/maven-core/references/secrets.md) uses one locally provisioned 1Password service account. Restrict its permissions in 1Password. The default vault is not a security boundary: explicit references target the exact vault, item and field without changing accounts or falling back. Direct connectors and assigned Nexus collectors share device-local profile links. A link does not authorize collection, sending or changes. Programs remain pinned to a project, vault and input fields. Disabling access blocks new managed reads, setup and rotation, not cached credentials. Never put values in chat, arguments, receipts, logs or project records.

On an active installation, the local operator can enable, refresh or disable one communications source or calendar without repeating enrollment or waiting for peer sync. Manual and scheduled runs require the selected source’s current local binding. If it changes, refresh that source before collecting again. You can disable it even if the binding is gone. Scheduling is separate from permission to collect.

## Recovery

Supply the recovery token through the device wrapper, independently of the database being restored. Use exact vault and item IDs for recovery references. A denied read never falls back to a different vault, credential or interactive login.

Keep an encrypted backup apart from the local data directory and protect its recovery material independently. Verify the archive and the originals it references. Test restoration in an isolated destination before relying on a backup. A restored copy must not silently resume provider actions, scheduled work or peer traffic. Inspect its recovery holds and current restrictions before authorizing use.

Treat missing originals, a changed device identity or ambiguous write results as incomplete recovery. Preserve the original and inspect receipts before retrying. A successful sync, a second folder on the same disk or a running service is not proof of an independent recovery copy.

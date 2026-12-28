# Security and recovery

Keep MAVEN data in an owner-only directory outside repositories and synced folders. The local service trusts the operating-system user on its private socket. Protect that account and its device. Do not expose the socket through a shared network listener.

A project MCP is narrower than the local operator CLI. Bind it to the exact workspace and UUID. A device-local Nexus selection enables broader access only while that workspace is valid. A project name, message or imported property is not authority. Worker briefs must not contain credentials or private files unrelated to the assignment.

[MAVEN Secret Store](../maven_resources/templates/skills/maven-core/references/secrets.md) uses a 1Password service account and targets one configured vault by ID. Other vaults visible to the account are neither used nor a reason to reject it. Provision it separately in each machine’s OS credential store. Direct connectors and assigned Nexus collectors use the same device-local profile links; neither uses a desktop session. A profile link is not permission to collect, send or change anything. Program bindings stay project-specific. Disabling access blocks new reads, setup and rotation, not cached credentials. Keep recovery credentials independent. Never put values in chat, arguments, receipts, logs or project records.

## Recovery

Keep an encrypted backup apart from the local data directory and protect its recovery material independently. Verify the archive and the originals it references. Test restoration in an isolated destination before relying on a backup. A restored copy must not silently resume provider actions, scheduled work or peer traffic. Inspect its recovery holds and current restrictions before authorizing use.

Treat missing originals, a changed device identity or ambiguous write results as incomplete recovery. Preserve the original and inspect receipts before retrying. A successful sync, a second folder on the same disk or a running service is not proof of an independent recovery copy.

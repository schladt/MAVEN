# Local architecture

One user service owns a private profile on each device. The CLI and native UI connect to that service over a local socket. A workspace MCP exposes project tools, not the full operator interface. The service works offline and independently of an open assistant.

## Records and replication

A project UUID identifies records across machines. Each machine binds its own physical workspace. Choosing Nexus is a local operator action, not a replicated property of a project. See [project workflow](workflow.md).

The local store keeps record revisions and ancestry. A stale edit cannot overwrite the current head. When independent changes conflict, retain both histories and resolve from current evidence. A request receipt answers whether the local operation completed; peer confirmation answers a different question.

Enrolled peers exchange eligible revisions and policy controls over their configured route. Unavailable peers can catch up after reconnection. Check remaining work, confirmations and last verification on each device. A peer with no outbound backlog cannot attest to changes on a disconnected machine.

Original files are separate from their records. Transferring metadata does not transfer arbitrary workspace files. Only authorized content with a matching size and digest may be published as a local original. Replication is not a backup; keep an independently verified [recovery copy](security.md).

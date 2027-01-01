# Integrations

## OMP and Antigravity CLI

Use `maven-harness plan --help` to preview managed files for a bound workspace. Use `maven-harness apply --help` with a new private rollback path to install. Inspect conflicts instead of replacing personal edits. Keep the rollback bundle outside the workspace.

Open the harness in that workspace and call `maven_project_scope()`. Check the project UUID and device before using tasks or memory. After an update, verify that the harness loaded the intended launcher and skills. A new service version by itself does not refresh existing sessions. Preserve drafts and wait for busy sessions before restarting them.

## Herdr

With the service UI enabled, run `maven --root "$root" herdr install --verify` and select `maven-nexus`. `herdr status` inspects the overlay. The overlay and background service have separate lifecycles.

Use **System & Ops → Versions** to compare installed MAVEN and private packages, project skill files and MCP configuration with running services and open sessions. Select a session to see its observed builds and skill versions. A registered skill is discoverable, not necessarily read. Older clients may have no observations, and a shared MCP process does not identify its clients. **Refresh** checks connected enrolled machines without restarting anything; offline and unverified are not evidence of an outdated installation.

**Discuss with…** hands the open item, or the checked tasks, to an open OMP or Antigravity session, or to a new one in the project folder. It lists sessions on this machine and on connected machines with an approved MAVEN route. The machine running the session reads the records from its own store under its own sharing policy; only record IDs, revisions and the session ID cross the route. **Delivered** means the text is in that session's own transcript. Reload sessions that were already open when you installed this.

**System & Health → Project reconciliation** reviews a project's tasks, knowledge, working memory and saved conversations in a session you choose. It saves commitments that have no task yet, then records a verified date. **Reconcile…** opens the same session picker as Discuss; picking a session starts the run, and the next one takes one click. **Reconcile all** reviews every active project in one Nexus session. You can also type `/maven-reconcile` in OMP or Antigravity for that session's project, or `/maven-reconcile --all` in Nexus for every active one. The first complete review of a project on a machine covers all its saved history and can take a while. Later ones cover what was added since, plus all open work and active memory. The result lists recovered tasks separately from updated ones. **Partial** means something was missing or left to review; the last reconciled date does not move. Each review runs on the machine that hosts the session and covers what that machine holds.

Use [Fleet](fleet-routes.md) to delegate an explicit assignment. A leader supervises plain native workers. Peer messages are not owner instructions. For direct contact with a leader, use [verified addressing](../maven_resources/templates/skills/maven-core/references/addressing.md).

## Peer exchange

Use the [setup instructions](../README.md#local-release-020) on both enrolled devices. The receiver needs the correct local profile and installed interpreter. A working terminal route alone is not a grant to read project data.

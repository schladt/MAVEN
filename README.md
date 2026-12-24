# MAVEN

MAVEN keeps project memory on your machine. The local service works without an open assistant or a cloud account. With an approved Herdr route, two enrolled devices exchange eligible changes automatically. A local save is not a delivery receipt or a backup.

**No dead ends.** If MAVEN can’t finish, it must tell you what to do next. When the fix is known, it gives you that fix. When the outcome is unknown, it shows you how to check what happened before repeating anything.

## Before you start

- macOS, Linux, or Windows through WSL (run the installer inside WSL).
- Python 3.11+ with `venv` and pip. Git is useful for cloning; neither a source archive nor a non-Git project needs a repository to use memory.
- For cloud setup: AWS CLI v2 with `aws login` support (2.32.0+), an AWS account, network access, and an explicitly selected named identity. See [AWS CLI installation](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html). MAVEN is not a hosted model or a free cloud service.

## Local release 0.2.0

From the public checkout, install into a fresh, private environment. Keep the profile outside your repositories and synced folders. Use a short absolute path for the local socket.

```sh
umask 077
base="$HOME/.local/share/maven"
root="$base/profile"
bin="$base/0.2.0/bin"
python3 -m venv "$base/0.2.0"
"$bin/python" -m pip install '.[local]'
"$bin/maven" --root "$root" serve --ui
```

Use `maven --root "$root" status` from the same environment in another terminal. Stop the foreground process before installing its user service. The public runtime needs no private adapter, AWS account or AWS SDK.

```sh
"$bin/maven-daemon" install --root "$root" --executable "$bin/maven" --public-only
"$bin/maven-daemon" status --root "$root"
"$bin/maven" --root "$root" herdr install --verify
```

- **Herdr:** select `maven-nexus`. The desktop overlay is separate from the background service. Use `herdr status`, `upgrade --verify`, `restore` or `uninstall` on the same profile. Do not overwrite unexplained local edits.
- **Sync:** on already enrolled devices, use `"$bin/python" -IB -m tools.maven.peer_setup --help`. Pin the same receiver interpreter and profile on both devices. For managed releases use `current/venv/bin/python` under the receiver's installation prefix. Configure the receiver first, then the initiator. Check Machines for confirmed revisions, remaining outbound changes and last verification. Zero outstanding records does not prove that a disconnected peer has no new work. Record sync does not copy arbitrary files or credentials.
- **Harnesses:** use `maven-harness plan --help` to preview workspace-scoped OMP and AGY integration. Stage before activation, retain the rollback bundle and verify a real session in a bound workspace before retiring the old integration.
- **Upgrade and repair:** install a new environment alongside the old one. Use `maven-daemon update` with the same arguments as install, the new executable and the existing profile. Verify the same device ID and health. Keep the prior environment for rollback. A Herdr receiver in a managed release prefix follows `current/venv/bin/python`; verify replication once both endpoints are updated. `maven-daemon remove --root "$root"` removes the managed service, not your database or backup. Never delete a profile to fix an installation.

The local operator can run `maven --root "$root" call OP` with non-secret JSON arguments on stdin. The service checks the OS user on its private socket. The project MCP exposes a narrower interface. For credential consumers use `maven-secrets --root "$root" --project UUID setup --help`; supply references, never secret values.

To select Nexus on each device, run `maven --root "$root" nexus PROJECT_UUID` from that project's bound workspace. Reconnect the project MCP and check `maven_project_scope()` for `scope=nexus`. A project name or an imported flag does not select Nexus.

## Legacy cloud setup

The following instructions apply to the separate AWS-backed workflow, not local peer setup. Use the cloud installer only for that workflow.

```sh
git clone https://github.com/schladt/MAVEN.git
cd MAVEN
python3 install.py
```

Alternatively, extract the source archive and run `python3 install.py` there. No existing virtual environment or `.env` is required. The guided installer connects to an existing instance or prepares a separately reviewed deployment. The private installation defaults to `~/.maven`. Use `--local-only` to install software without cloud setup; this neither enables a project nor establishes cloud readiness.

Review the exact harness integration, restart the affected harness, and confirm it lists MAVEN. Writing a configuration file isn't a verified MCP connection. [Harness configuration](docs/integrations.md#harness-capability-matrix) covers OMP, Claude Code, Codex, Copilot CLI and Gemini CLI.

Open the intended folder and ask **“Enable MAVEN for this project.”** Review the absolute root, instance and cloud project ID. The source checkout isn't enabled by installation. A schema-1 binding requires a reviewed switch; don't edit it in place. With turn capture enabled, untracked folders use configured Nexus for local memory without enabling those folders. A damaged binding never redirects project work into Nexus.

## Working with project memory

| Ask the assistant | What happens |
| --- | --- |
| “What should I know before working on this?” | Reads the local brief: accepted decisions, open questions, verified outcomes, project skills and where to read more. No claim of fresh cloud knowledge. |
| “Remember why we chose this.” | Updates the relevant local record, keeping evidence and distinguishing a proposal from an accepted decision. |
| “Reconcile this project.” | Compares both inventories, reconciles compatible work, and verifies what reached both sides. A disputed decision is reported separately; unrelated work can still converge. |

[`maven-core`](maven_resources/templates/skills/maven-core/SKILL.md) handles ordinary project memory. Append `/chat-only` for an answer in chat or `/plan-only` for a plan in chat plus one new Markdown file. Both allow read-only research. See [prompt controls, review and delegated approvals](docs/workflow.md#prompt-controls). The [reconcile procedure](maven_resources/templates/skills/maven-core/references/reconcile.md) syncs knowledge **only on request**, not source files, transcripts or secrets. **Git publication, secret use, deployment and policy activation require separate approvals.**

## Setup, update and removal

- [Getting started](docs/getting-started.md): cloud identities, cost and permissions, private sign-in, installer options, and [resuming interrupted setup](docs/getting-started.md#resume-instance-setup).
- [Updating MAVEN](docs/getting-started.md#existing-instance-upgrade): separately review local software, cloud schema and service changes. This checkout is not evidence of installation, live rollout, Nexus migration or legacy deletion.
- [Uninstall and retirement](docs/getting-started.md#uninstall-and-retirement): choose project, machine and cloud scopes independently. Inspect exact targets, retention and any remaining charges; preserve the pinned recovery plan.
- [Project workflow and optional Git](docs/workflow.md) · [Architecture](docs/architecture.md) · [Secrets and harnesses](docs/integrations.md) · [Security and privacy](docs/security.md) · [Contributing](CONTRIBUTING.md).

## License

[MIT](LICENSE). Third-party dependencies retain their own licenses and notices.

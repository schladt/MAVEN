# Antigravity CLI workers in Fleet

Keep the registered leader in omp. An `agy` worker starts an interactive local TUI in its own Herdr terminal. It is not ACP, a print job or an omp provider. A route selection is not permission to sign in, spend overage credits, approve a tool or change the project.

## Before selecting the route

- Use a supported macOS or Linux host, installed MAVEN with MCP and native `agy` on the worker PATH. Fleet checks the live foreground process and conversation, not the CLI version.
- Use the **existing signed-in personal agy HOME** on the worker machine. Fleet uses it for discovery, launch, `hc connect`, resume and history checks. The enrolled seat profile scopes the route, not a separate login or directory. Do not copy credentials or a `.gemini` tree. HOME, `~/.gemini` and `~/.gemini/antigravity-cli` must be owner-controlled, without symlinks or group/other write access.
- Fleet starts and resumes workers in [Auto mode](https://antigravity.google/docs/cli/modes) (`--mode auto`) with `proceed-in-sandbox`. If native status does not confirm Auto and an enabled terminal sandbox, Fleet refuses the worker. No blanket permission bypass, automatic spending, API key routing, custom models or provider overrides. The worker's shell must be able to prove its process ancestry and access the original Herdr core. Fleet carries `HC_SESSION`, `HC_SOCKET` and `XDG_RUNTIME_DIR` if set. Ensure `hc`, `herdr-app`, `agy`, `maven-fleet` and the brief's required tools are on the worker PATH. Use a host with `ps` foreground process-group reporting and native executable lookup (`/proc` on Linux or libproc on macOS).
- [Choose a discovered worker](fleet-routes.md) with `/fleet`. The observed `model.id` must match the selected native status model, which can differ from the CLI selector. Effort (or no effort on a fixed model), account and Ultra plan must match. Fleet disables paid credit fallback for the session. No billing trial is required. Expiring discovery data affects new dispatches, not proof of an already-running worker.

## One-time shared bridge

`agy --settings` applies per session. To **display** the shared worker-only MCP bridge, run:

```sh
"$MAVEN_HOME/venv/bin/python" -I -m tools.fleet_agy config
```

Fleet never installs or edits these files. For first use, with agy stopped:

1. Inspect `~/.gemini/config/` as the owner. An owner-controlled `0755` directory is fine; leave it as is. No symlinks, shared hard links or directories writable by other users. A zero-byte `mcp_config.json` (`0644`) is an empty placeholder, **not** an installed bridge. An absent `hooks.json` is normal.
2. For an absent or empty MCP file, save the displayed `mcp_config.json` value as owner-only JSON at `~/.gemini/config/mcp_config.json`. Save the value, not the outer object. Leave personal settings unchanged.
3. If anything conflicts, **preserve it and defer**. Extra servers, nonempty plugin directories or conflicting workspace wiring still block launch. Fleet no longer uses tool hooks; exact legacy Fleet hook entries are inactive and do not need to be removed to launch.

Ordinary agy sessions get no Fleet MCP tools. Only the launched worker gets worker-role tools after proving its native process and supervisor connection. Do not use a personal session to continue a Fleet conversation.

## What to expect

Fleet trusts only the assigned project directory via `trustedWorkspaces` in `--settings`. The same session-only override allows just `mcp(maven/maven_context)` for the startup handshake. Personal settings stay unchanged. Existing Ask and Deny rules retain [their precedence](https://antigravity.google/docs/cli/permissions#cli-fine-grained-permissions); broader Allow rules block launch. No other tool is pre-approved.

Use the registered leader for this project on the selected core. An interactive omp running in the foreground of a shell is supported. A leader restart can recover the same dispatch from the original seat and profile; handing over the seat, even back to the same session, does not transfer or renew authority over that dispatch. Keep the original assignment and use file check-in when the seat changes.

Fleet waits for the native status line and the worker’s own context receipt. It identifies the exact conversation and its `transcript.jsonl` under `antigravity-cli/brain`. The native status line supplies model, effort, Auto/sandbox and working, idle or permission state. Fleet does not record per-tool actions.

Fleet uses the [interactive startup flags](https://antigravity.google/docs/cli/reference), including `--prompt-interactive` for the worker handshake and a session-only `--settings` override. Keep the brief in the case, not on the command line. The private MCP connection is a worker, not a borrowed leader server. In this terminal the worker first calls `mcp_maven_maven_context` with the exact project `cwd` and `view: "receipt"`, then runs `maven-fleet hello --wait-ready --directory "$MAVEN_TEAM_DIRECTORY"`. Only a verified release and acknowledgement permit starting the brief. Normal native approval prompts still require human decisions. If the wait expires, check the original launch; never repeat the work or dispatch a replacement.

**Follow-up:** Fleet sends through Herdr to the original native worker only when idle and not blocked. `sent` means Herdr accepted the input, not that a model processed it. After an uncertain reply check `message-status` without retrying. `file_only` means no input was sent; the worker can read it with `maven-fleet read-followup --request REQUEST_UUID`.

**Handback:** the worker ends its turn with a plain-language summary. The leader reads its native conversation or Herdr screen, checks the files, then records task completion. Fleet types `/exit` and Enter through Herdr once only when the verified worker is idle and no holds or permissions are pending. `finished` is required for releasing the number. Closing does not delete native conversations or require a second worker reply.

Personal and worker conversations share native history. Any deletion is a separate owner action. For a resumable assignment, use `maven-fleet resume --directory DIR` with the original full native conversation ID from the case, never a prefix or `--continue`.

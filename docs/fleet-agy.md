# Antigravity CLI workers in Fleet

Fleet runs native interactive `agy` in its own pane in the leader’s shared `<project> - workers` Herdr tab, not ACP, print mode or an OMP provider. Use the worker machine’s existing personal sign-in and owner-controlled `~/.gemini/antigravity-cli`. Fleet does not sign in, copy credentials, switch accounts or use paid credit fallback. It starts the exact saved native selector and thinking level. If unavailable, inspect the original selection rather than trying another provider.

The initial prompt is scoped to the worker’s private brief. A plain worker does not call MAVEN, run hello or load a Fleet tool hook. The exact old MAVEN-only bridge remains dormant without a legacy launch token; it need not be installed or removed for plain Fleet. Unrelated native configuration is not edited. A real project, provider or integration conflict is an actionable hold. Trust and sign-in prompts are native and remain the owner’s decision.

## Permission preset

Set the single Fleet preference next to thinking. It is local to this machine and leader profile, applies across projects, and is pinned when a plan is admitted. It does not change another harness or an existing terminal.

| Preset | Terminal sandbox | Native approval behavior |
|---|---|---|
| Review (default) | Requested | Ask for sensitive operations |
| Auto | Required by native Auto | Native Auto approves routine work and asks when required |
| YOLO | Off | Native Auto with always-proceed tool and artifact review; explicit native Ask/Deny rules remain in force |

YOLO is an explicit owner decision that removes OS containment and permits non-workspace access, subject to native rules. Choose it only for trusted work. Fleet uses `--mode auto` and the [session-only AGY settings](https://antigravity.google/docs/cli/reference) to disable the sandbox and paid-credit fallback. This combination was verified with AGY 1.5.32 on macOS. Other versions or managed accounts can reject Auto or enforce different sandbox behavior; confirm the effective native mode before unattended use. Fleet does not change personal `settings.json`, override native trust, automate permission prompts or fall back to a different policy. A task scope is not an OS policy.

For a direct owner choice in the registered leader terminal:

```sh
maven-fleet permissions --cwd "$ROOT" --session "$SESSION" --set yolo
```

Use `--set safe` to restore Review or `--set auto` for sandboxed Auto. Omit `--set` to inspect the preset. A lost response is not permission to start another worker.

Use [Fleet supervision](../maven_resources/templates/skills/maven-core/references/team.md) to read startup, resolve any prompts, follow up and close the individual worker, not the shared tab. Closing a finished worker does not delete its native conversation. Legacy AGY workers retain their original bridge and resume contract; a plain worker does not retrofit that protocol.

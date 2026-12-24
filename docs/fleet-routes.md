# Fleet worker selection

The owner saves one worker preset for the whole assignment. Worker and leader harnesses are independent. Fleet does not select a different provider, model or account when the preset is unavailable.

From the owner shell, inspect the registered leader’s current choice and available presets. Use the exact workspace, session and terminal, and choose `omp` or `agy` for the harness.

```sh
maven-fleet settings --owner --terminal "$TERMINAL" --cwd "$ROOT" --session "$SESSION" --harness "$HARNESS"
```

To save a displayed preset, repeat with `--revision "$REVISION" --preset "$PRESET"`. For AGY workers see [permission presets](fleet-agy.md). Resolve a stale revision by checking the current selection, not by trying other presets.

See [Fleet supervision](../maven_resources/templates/skills/maven-core/references/team.md) for explicit dispatch, follow-ups, verification and close-out. Ordinary work stays with the leader unless delegation is requested.

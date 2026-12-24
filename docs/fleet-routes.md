# Choose one Fleet worker

`/fleet` saves one harness, model and thinking level. A fixed model skips the thinking choice. Antigravity has one additional [permission preset](fleet-agy.md#permission-preset); OMP keeps its native permissions. This does not change the leader’s model or start any workers. Every worker in a plan uses the same saved choice. There is no pool, mixed routing, suggested model, usage-based choice or silent fallback.

The picker reads the selected native CLI's model list: `omp models ls --json --no-extensions` or `agy models`. It does not query quotas or sign in. The profile and CLI must already be usable. Native availability does not establish billing terms; Fleet does not change the sign-in or retry a request on another provider. A changed or unavailable selector stops the plan. The legacy catalog remains only for retained legacy offers and launch receipts; old quota preferences are not consulted for plain work.

For a registered leader without the OMP extension, inspect the exact native options, then make an explicit selection from that terminal:

```sh
maven-fleet settings --cwd "$ROOT" --session "$SESSION" --plain --harness agy
maven-fleet settings --cwd "$ROOT" --session "$SESSION" --plain --harness agy \
  --operator --revision "$REVISION" --preset "$OPTION_ID"
```

The selected ID and revision come from the first response. Change `--harness` to `omp` for OMP. The second command must run in a registered interactive leader terminal; it cannot confer authority on an automated model choice. Leave the old worker selection in place if the advertised options change while choosing. See [planning, dispatch and recovery](../maven_resources/templates/skills/maven-core/references/team.md#route-new-work).

# Choose a Fleet worker

Use `/fleet` to configure the worker. Choose the harness, provider and model, then the thinking level. A fixed model has no thinking-level choice. Fleet saves the exact selection. Only a request explicitly marked for Fleet uses it. Task wording never chooses a model or changes an account. If the selection is unavailable, check the reason and choose again; Fleet will not switch subscriptions for you. Selecting a worker grants no tool permissions.

The picker and `catalog show` use the native model list, including new models and thinking levels. Unavailable entries explain what is missing. No preset file is required. If omp advertises `apple/on-device`, it can run locally without a subscription. The worker must match that selector and have no serving account.

## Signed-in omp subscriptions

Use a profile with **one signed-in account per provider**. Fleet offers the models and thinking levels advertised by omp for OpenAI Codex (`openai-codex`), direct Claude (`anthropic`) and the Gemini monthly **pilot** (`google-ai-ultra`). The pilot is not native Ultra. You do not need a preset, enrollment file or previous Fleet assignment for these choices.

Fleet needs an unambiguous native credential pin. An account ID, or an email paired with an organization or project ID, can establish it. An email alone, masked identity or multiple accounts cannot. Check the signed-in subscription and disable paid fallback before use. Discovery proves neither project permission nor billing terms. Missing usage is shown as unknown, not estimated. The worker must still present the selected model, thinking level and matching native session pin before release.

## Discovery and limits

Configuration and explicitly marked dispatch can refresh missing or stale discovery. A dispatch with a selected harness refreshes only that harness. To refresh a particular CLI yourself or inspect the local cache, use the registered leader's exact project root and native session UUID:

```sh
maven-fleet catalog refresh --cwd "$ROOT" --session "$SESSION" --harness omp
maven-fleet catalog show --cwd "$ROOT" --session "$SESSION"
```

`refresh` queries native model and usage commands. `show` and queue recovery are offline. `show` lists selectors, thinking levels (`null` means fixed), executable path, usage and scope, not the account digest. Updating the CLI at the same path needs no new setup. Fleet keeps your selected model and effort, not a software version. If the selector disappears or the account or profile changes, Fleet will not silently choose a replacement. Catalog updates do not rewrite a running worker's identity.

Discovery expires after a day. Usage older than five minutes, missing resets and elapsed windows are unknown. A known empty window blocks. Direct Claude checks 5h and 7d, plus `7d:fable` for Fable; Codex checks 7d; pilot checks monthly. Other observed shared windows also apply. Each window is separate; a monthly percentage is not a weekly allowance.

## Native Antigravity

Use `--harness agy` with the worker machine's existing signed-in personal HOME. The Fleet seat profile does not select a separate agy login. Discovery uses `agy login --status`, `agy models` and [`agy usage --json`](https://antigravity.google/docs/cli/commands/usage) without starting a conversation. Check the [shared Fleet bridge](fleet-agy.md#one-time-shared-bridge) before launch. Discovery does not install it or prove it works. Preserve existing personal settings and servers.

Choose a discovered model and effort directly. No test conversation, billing trial or imported preset is needed. Workers start with session-only [`useG1Credits: false`](https://antigravity.google/docs/cli/credits), without ambient API credentials. Fleet checks the live model, effort, account and Ultra plan before releasing work. If the provider refuses the request, do not retry it on a different account or paid route.

The Gemini and partner quota displays are estimates of which allowance applies, not billing guarantees. Fleet checks Gemini and Neon against native Gemini usage and Claude and GPT against partner usage. New model families with no known mapping show unknown usage. The separate omp Gemini pilot is not a fallback.

## Optional favorites and limits

Use `catalog import` only to put favorites near the top of the picker or set quota limits. It replaces the preferences for this machine, project root and profile. It cannot add a model, change the account or pick a worker for you. Keep the JSON file local and owner-only (`0600`).

```json
{"presets":[{"harness":"omp","model":"anthropic/example","effort":"high","preferred":true,"minimum":0.15}]}
```

Use the exact `model` from `catalog show`. Omit `effort` to match all levels of that selector. A positive `minimum` requires that fraction remaining in every applicable window. `windows` adds required readings, for example `["5h"]`. Overlapping limits use the highest floor and all requested windows. Missing or stale readings block a choice with explicit limits, not an ordinary favorite. Earlier saved choices and limits still apply to matching native models; old enrollment receipts no longer control availability.

```sh
maven-fleet catalog import --cwd "$ROOT" --session "$SESSION" --input-file "$PREFERENCES"
```

Import `{"presets":[]}` to clear favorites and limits without changing the saved selection.

## Offline refresh

Add `--input-file` to `catalog refresh` to use a private capture without running a CLI. Supply `scope`, `cli`, `harness`, `observed_at` (original Unix seconds), `models` and `usage`. For omp use the `models ls --json --no-extensions` and [usage report](https://github.com/can1357/oh-my-pi/blob/main/packages/coding-agent/src/cli/usage-cli.ts) shapes; replace identity metadata with the corresponding native `metadata.account_sha256` before recording. For agy use the tab-separated model listing as a string, `command.data.groups[].buckets` usage and the matching top-level `account_sha256`. Never advance old timestamps or transfer captures across installations. Private cache state is not synced project memory.

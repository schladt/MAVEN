# Choose a Fleet worker

Use `/fleet` to configure the worker. Choose the harness, provider and model, then the thinking level. A fixed model has no thinking-level choice. Fleet saves the exact selection. Only a request explicitly marked for Fleet uses it. Task wording never chooses a model or changes an account. If the selection is unavailable, check the reason and choose again; Fleet will not switch subscriptions for you. Selecting a worker grants no tool permissions.

Discovery and eligibility are different. The picker and `catalog show` include unavailable models and explain why they cannot be selected. A model can have several thinking levels or several imported routes. A disabled entry has no launch route; a missing pool or account means Fleet has not established one. Check the individual reason before refreshing or importing evidence.

## Signed-in omp subscriptions

Use a profile with **one signed-in account per provider**. Fleet offers the models and thinking levels advertised by omp for OpenAI Codex (`openai-codex`), direct Claude (`anthropic`) and the Gemini monthly **pilot** (`google-ai-ultra`). The pilot is not native Ultra. You do not need a preset, enrollment file or previous Fleet assignment for these choices.

Fleet needs an unambiguous native credential pin. An account ID, or an email paired with an organization or project ID, can establish it. An email alone, masked identity or multiple accounts cannot. Check the signed-in subscription and disable paid fallback before use. Discovery proves neither project permission nor billing terms. Missing usage is shown as unknown, not estimated. The worker must still present the selected model, thinking level and matching native session pin before release.

## Discovery and limits

Configuration and explicitly marked dispatch can refresh missing or stale discovery. A dispatch with a selected harness refreshes only that harness. To refresh a particular CLI yourself or inspect the local cache, use the registered leader's exact project root and native session UUID:

```sh
maven-fleet catalog refresh --cwd "$ROOT" --session "$SESSION" --harness omp
maven-fleet catalog show --cwd "$ROOT" --session "$SESSION"
```

`refresh` queries native model and usage commands. `show` and queue recovery are offline. `show` lists selectors, thinking levels (`null` means fixed in omp), CLI installation identity, usage and scope, not the account digest. A changed account, profile, executable, build, model or effort invalidates the saved route. Changes to the catalog do not rewrite a running worker's identity.

Discovery expires after a day. Usage older than five minutes, missing resets and elapsed windows are unknown. A known empty window blocks. Direct Claude checks 5h and 7d, plus `7d:fable` for Fable; Codex checks 7d; pilot checks monthly. Other observed shared windows also apply. Each window is separate; a monthly percentage is not a weekly allowance.

## Native Antigravity

Use `--harness agy` with the worker machine's existing signed-in personal HOME. The Fleet seat profile does not select a separate agy login. Discovery uses `agy login --status`, `agy models` and [`agy usage --json`](https://antigravity.google/docs/cli/commands/usage) without starting a conversation. Check the [shared Fleet bridge](fleet-agy.md#one-time-shared-bridge) before launch. Discovery does not install it or prove it works. Preserve existing personal settings and servers.

Native choices require `agy` 1.5.22 or later, provider `google`, the verified personal Ultra account and a controlled billing trial for the selected pool (`ultra-gemini` or `ultra-partner`). A listing alone cannot prove which pool pays. Fleet can offer sibling efforts of the same verified model when the native selector and display name both agree, for example `gemini-4-neon-high` / `Gemini 4 Neon (High)` and `gemini-4-neon-low` / `Gemini 4 Neon (Low)`. It does not infer a different model family or pool. The live status model, effort, version, account and plan must still match at startup. The bridge, context, hello and release checks still apply.

For example, 20 discovered selectors with one verified model and four matching effort variants give four selectable choices and 16 unavailable entries. To add another model, include its own trial in the same enrollment, **keeping the existing presets**. A second verified model can have its own matching efforts. A different selector stem, an ambiguous label, or simply appearing alongside a verified model does not establish a sibling. A changed CLI build requires a new matching readback; refreshing the listing alone does not transfer qualification. If a live refresh fails, previously discovered names can remain visible but cannot be used until a successful refresh.

### Record a native trial

Use only a separately authorized, exclusive, disposable interactive trial. Require session-only [`useG1Credits: false`](https://antigravity.google/docs/cli/credits), no API route and normal permission controls. Retain the native conversation and review evidence. Fleet does not run a trial or clean up a worker during discovery.

1. In the private readback described below, record the trial's exact selector, effort, `account_sha256` (SHA-256 of the stripped, case-folded email), observed Ultra tier and `status_model` if the native status string differs from the selector. Include `useG1Credits: false` and `metering`. Omit `lifecycle` for a first launch: a billing trial is not a completed assignment.
2. `metering` contains `exclusive: true`, `api: false` and two samples, `before` and `after`. Each contains `at` (Unix seconds), `credits`, `ultra-gemini` and `ultra-partner` (each with `5h` and `weekly`), and `pilot` (`monthly`). Each window has `remaining` (fraction) and `reset` (Unix seconds). Both target readings must visibly decrease. Paid credits, non-target readings and reset times must not change. Only an untouched, completely full non-target meter may omit the reset on both sides. A reset, concurrent use or indistinguishable readings do not establish attribution.
3. Refresh `agy` and import within five minutes on the same account. Both target windows must be fresh and nonempty for first launch and sibling efforts. Never copy credentials or change accounts to force a match.

## Import private evidence or additional limits

This is for native trials, separately verified routes or optional quota limits. Keep files local, regular, single-link and owner-only (`0600`), outside synced directories. Do not include an email, raw account ID, credential, raw provider report or transcript.

- The private JSON readback contains `route`, `plan_tier`, `permission` (`allowed` only when verified), `billing` (`subscription-only`) and `expires_at` (Unix seconds). `route` contains `scope` and the applicable `inventory` entry's `cli` from `show`, plus `harness`, `version` (CLI version string), `provider`, `pool`, `model` (full `provider/id` for omp, exact variant ID for agy) and `effort` (string or JSON null). Use the observed facts, not invented evidence. For an omp subscription, omitting `account_sha256` and `lifecycle` binds the dedicated account from a refresh within five minutes.
- The enrollment JSON contains `scope` from `show` and a `presets` list. Each entry has `id`, `account` (a non-secret alias) and `receipt` (absolute path to the private readback). Optional `minimum` is a fraction remaining in **each** applicable window; a positive floor requires fresh readings for all of them. `windows` adds required meter keys. Example: `{"id":"review","account":"work","receipt":"/private/fleet/review.json","minimum":0.15}`.
- For independently reviewed workers, include the actual `account_sha256` and `lifecycle` with `session_id`, `evidence_sha256`, `review_sha256` and `verdict` (`complete`). On-device execution requires a verified `apple` route with `billing` set to `on-device`; a model listing alone is insufficient.

```sh
maven-fleet catalog import --cwd "$ROOT" --session "$SESSION" --input-file "$ENROLLMENT"
maven-fleet catalog show --cwd "$ROOT" --session "$SESSION"
```

Import replaces the local list for this host, project, root and profile. It returns a pin for each imported route. Keep the original enrollment for edits. An imported route takes precedence over discovery for the same omp model and effort or the same agy selector, even when that route is unavailable.

## Offline refresh

Add `--input-file` to `catalog refresh` to use a private capture without running a CLI. Supply `scope`, `cli`, `harness`, `observed_at` (original Unix seconds), `models` and `usage`. For omp use the `models ls --json --no-extensions` and [usage report](https://github.com/can1357/oh-my-pi/blob/main/packages/coding-agent/src/cli/usage-cli.ts) shapes; replace identity metadata with the corresponding native `metadata.account_sha256` before recording. For agy use the tab-separated model listing as a string, `command.data.groups[].buckets` usage and the matching top-level `account_sha256`. Never advance old timestamps or transfer captures across installations. Private cache state is not synced project memory.

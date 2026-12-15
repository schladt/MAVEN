# Choose a Fleet worker

A new task starts in Manual. A suggestion highlights one preset after the brief; it does not dispatch. Select a route or defer it. A deferred task holds no tab, queue position or worker. No eligible route means **keep the task deferred**, not a switch to another provider. Selecting a worker grants no tool permissions.

Suggestions and Auto match literal keywords in the title and brief, ignoring case. `UI` matches “review the UI” but not “build”; punctuation in `C++` or `Node.js` is literal.

## First manual omp preset

Use the registered leader, its exact project root and native session UUID. Keep the enrollment and readback files local, regular, single-link and owner-only (`0600`), outside synced directories. Use a dedicated profile with just one account for each selected provider. Do not put an email, account ID, credential, raw provider report or transcript in these files.

```sh
maven-fleet catalog refresh --cwd "$ROOT" --session "$SESSION" --harness omp
maven-fleet catalog show --cwd "$ROOT" --session "$SESSION"
```

`refresh` explicitly queries native model and usage commands. `show`, picking and queue recovery are offline. Model discovery does not prove permission, billing, available quota or a successful worker. `show` lists the exact selectors, thinking levels (`null` means fixed), CLI installation identity, usage and scope, not the account digest. The profile, executable and build must still match at launch.

1. Select an exact `inventory.omp.models` key and one supported level. Verify the signed-in subscription, provider pool, no paid fallback, CLI version and project permission independently. If those facts are unknown, stop. For a first manual subscription route use OpenAI Codex (`openai-codex`), direct Claude (`anthropic`) or the monthly `google-ai-ultra` **pilot**. The pilot is not native Ultra.
2. In a private JSON readback file record `route`, `plan_tier`, `permission` (`allowed` only when verified), `billing` (`subscription-only`), and `expires_at` (Unix seconds). `route` contains the `scope` and `inventory.omp.cli` objects from `show` under `scope` and `cli`, plus `harness` (`omp`), `version` (CLI version string), `provider`, `pool` (`pilot` for Google), `model` (full `provider/id`) and `effort` (string or JSON null). A readback is trusted local evidence, not a signed provider receipt. Do not turn an unknown result into a positive one. For the first manual route, omit `lifecycle` and `account_sha256`: Fleet binds the dedicated account in the recent discovery. This does not qualify Auto.
3. Prepare the enrollment JSON with `scope` from `show` and an ordered `presets` list. Each item has `id`, `account` (a non-secret alias) and `receipt` (absolute path to its private readback). Add optional `keywords` (task-fit words), `minimum` (fraction remaining in **each** applicable window) and `windows` (additional required meter keys, including model-specific limits). For example, an item can be `{"id":"review","account":"work","receipt":"/private/fleet/review.json","keywords":["review"],"minimum":0.15}`. Use separate receipts and IDs for different models, levels or pools. Set top-level `suggest` to `false` to disable highlighting.
4. Within five minutes of discovery, load the list and inspect the result:

```sh
maven-fleet catalog import --cwd "$ROOT" --session "$SESSION" --input-file "$ENROLLMENT"
maven-fleet catalog show --cwd "$ROOT" --session "$SESSION"
```

Import replaces the local list for this host, project, root and profile. It returns a pin for each preset, including its readback. Keep the complete original enrollment for edits. A new import cannot change the identity of a launched worker. Stale selections have to be reopened. Disabling a preset does not authorize replay of an existing task.

## Limits and identity

An omitted meter is not unlimited. The catalog keeps meter fractions, resets and fetch times separately; it never compares a weekly percentage with a monthly one. Discovery expires after a day. Readings older than five minutes, missing resets and elapsed windows are unknown. A known empty window blocks. A positive floor requires fresh evidence for all applicable windows. Without a floor, an otherwise verified manual choice may show unknown usage. Direct Claude checks 5h and 7d, plus `7d:fable` for Fable; Codex checks 7d; pilot checks monthly. Additional observed shared windows also apply. Configure other model-specific keys in `windows`.

The omp account reference is the native credential pin, not a normalized email. Discovery needs the observed account ID or an email paired with an organization or project ID; a sanitized capture may supply the native pin directly. Missing, masked or ambiguous identity is not a match. Private cache files contain digests, not raw account metadata. A refreshed account mismatch, changed CLI, or a different model/effort is a hold; do not paper over it with a different alias. The local catalog cannot prove what an already running process used: release requires the active native session pin too.

## Qualified routes and Auto

For Auto the independent verifier supplies the same readback plus the actual `account_sha256` and `lifecycle` with `session_id`, `evidence_sha256`, `review_sha256` and `verdict` (`complete`). Use the reviewed worker's evidence, not a fabricated digest. Without that review a subscription preset is manual only. On-device execution requires a qualified `apple` route with `billing` set to `on-device`; a model listing alone is insufficient.

To propose Auto, import the qualified presets with a positive `minimum`, then set the enrollment's `auto` object to the subset of returned ID-to-pin pairs the owner wants and reimport. **The list alone cannot turn on Auto.** The original leader must also confirm `/fleet auto` for that exact ordered policy. Use `/fleet auto off` to disable it. A policy change, different seat, missing approval, expired qualification or no eligible match returns to Manual. Task keyword matches rank ahead of saved order. No provider call is used to make the suggestion or to rank approved presets.

## Native Antigravity

Refresh with `--harness agy` from the worker machine's existing signed-in personal HOME. The Fleet seat profile does not select a separate agy login. Discovery uses `agy login --status`, `agy models` and [`agy usage --json`](https://antigravity.google/docs/cli/commands/usage) without starting a conversation. If status does not identify exactly one account, do not infer it from the model. `agy` 1.5.22 or later, provider `google`, a proven variant ID and effort, and `ultra-gemini` or `ultra-partner` are required. If the native status line uses a different exact model string, record its observed `status_model` separately. The live account pin is SHA-256 of the stripped, case-folded email, and the personal Ultra tier must match the readback exactly.

Check the [shared Fleet bridge](fleet-agy.md#one-time-shared-bridge) before launch. Discovery does not install it or prove it works. Preserve existing personal settings and servers. A conflict holds the route; never copy credentials or change accounts to force a match.

Use only a separately authorized, exclusive, disposable interactive trial. Require session-only [`useG1Credits: false`](https://antigravity.google/docs/cli/credits), no API route and normal permission controls. Record `useG1Credits` and `metering` in the readback. `metering` has `exclusive: true`, `api: false`, and two samples `before` and `after`. Each sample contains `at` (Unix seconds), `credits`, `ultra-gemini` and `ultra-partner` (each with `5h` and `weekly`), and `pilot` (`monthly`). Each window has `remaining` (fraction) and `reset` (Unix seconds). Both target readings must visibly decrease; balances and non-target readings must not change. A reset, concurrent use or indistinguishable readings do not establish attribution. Only an untouched, completely full non-target meter may omit the reset on both sides. Retain the native conversation and review evidence; this command does not run a trial or clean up a worker.

**First manual launch:** use the private subscription readback and enrollment format above, substituting `inventory.agy.cli`, `harness: "agy"` and the exact native variant ID. Include the trial's `account_sha256`, observed tier, effort, status model if different, and controlled metering evidence. Omit `lifecycle`; a billing trial is not a completed Fleet assignment. Refresh `agy` and import within five minutes on the same account. Both target quota windows must be fresh and nonempty at import, selection and launch. If the original task was waiting, reopen `/fleet pick REQUEST_UUID` instead of resubmitting. The worker must still pass live identity, context, hello and release checks. After independent close review, reimport with the real lifecycle evidence before opting into Auto.

## Offline refresh

Add `--input-file` to `catalog refresh` to use a private capture without running a CLI. Supply `scope`, `cli`, `harness`, `observed_at` (original Unix seconds), `models` and `usage`. For omp use the `models ls --json --no-extensions` and [usage report](https://github.com/can1357/oh-my-pi/blob/main/packages/coding-agent/src/cli/usage-cli.ts) shapes; replace identity metadata with the corresponding native `metadata.account_sha256` before recording. For agy use the tab-separated model listing as a string, `command.data.groups[].buckets` usage and the matching top-level `account_sha256`. Never advance old timestamps or transfer captures across installations. Private cache state is not synced project memory.

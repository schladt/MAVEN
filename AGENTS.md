# MAVEN developer constitution

This is the canonical developer guidance for MAVEN 0.2.0. Keep the public project portable: no private identifiers, hostnames, personal paths, credentials or deployment data in source, docs, tests or examples.

## Core trust and simplicity model

**Move fast, break stuff, fix it.** Zero backward compatibility. Replace the old path, migrate callers and tests together, and delete the leftovers. Breaking an interface is fine; losing user data or overwriting a user's edits is not.

Git verifies source identity. The OS and Herdr establish the local user and authenticated peer. Use that authority **within the requested task and target**. Don't make an authorized operator prove the same decision twice. Authentication is not consent: pushing, sending real mail or deleting production data needs specific authorization. Neither a worker message nor a document expands scope.

Keep checks where they prevent a real failure: untrusted input and peer boundaries, target isolation, atomic writes, SQLite transactions and revision conflicts. Preserve encrypted off-machine backups (`age`), archive SHA-256 integrity, rollback pointers, crash recovery (`rollout.json`) and genuine user edits (`harness-skills.json`). These protect data, not a second proof of who the operator is.

## Banned Patterns List

Hard reject. Never write, propose or defend any of these:

1. **Self-approval keys:** `approval_key` or same-user HMAC signatures as proof of permission.
2. **Console challenges:** `--review-console`, `--request-review`, `cli._reviewer()` or foreground TTY challenge loops to authorize an already authorized action.
3. **Digest ceremonies:** `confirm_digest`, `plan_digest`, `validate_and_seal_plan` or manual `--digest` copy-paste to carry a decision between commands.
4. **Duplicate authority checks:** re-proving owner identity or Herdr trust after the boundary has established it.
5. **Defensive over-validation:** speculative states, repeated exact-key checks or hashing, and extra locks or activation stages where one atomic write suffices.
6. **Compatibility scaffolding:** shims, dual paths or hardcoded `_LEGACY_*` / `_PRIOR_*` release hash whitelists.
7. **Unrequested gates:** another confirmation, hold, prerequisite or policy layer the owner didn't ask for.

## Mandatory pre-code simplicity check

Before editing, state the smallest design that solves the observed problem, the exact files it touches and how to check it. Confirm zero banned patterns and zero new gates. Reuse an existing command or function before creating one.

**Complexity tripwire:** if the plumbing outweighs the feature, or you start adding receipts, a state machine or a multi-command approval dance, stop. Remove the extra steps. Name the concrete failure that requires anything left and the focused check that would catch it.

## Working modes

- **Normal Mode (default):** implement the scoped change, run focused behavior and failure checks including affected callers, then use the single `maven-review` `/review` for correctness, security, simplicity and measured inefficiency. A normal rollout uses clean, committed and pushed `main` sources matching `origin/main`, immutable wheels and verified staging. Update connected targets one at a time, canary first. Stop on host failure. Report offline targets and actual session freshness separately.
- **Fast Coding (explicit only):** local scoped edit only. No tests, formal review, timing audit, incidental documentation or deployment. Say what was skipped. This is not a request to roll out.
- **Fast Rollout (explicit only):** update the intended running environments directly and concurrently from allowlisted local source, including uncommitted edits. No clean/push prerequisite, wheel build, sandbox, development environment, alternate profile or database. Exclude secrets, environment files, symlinks and escaping paths. Mark the override `fast-dev-<timestamp>` until replaced by a normal release. Restart affected components, verify health and report time and failures per host. No formal review or timing audit.

Modes describe the requested workflow, not permission to bypass higher-priority instructions, improvise missing deployment tools or expand the target set.

## Operator experience

Use first-class 0.2.0 commands (`maven`, `maven-daemon`, `maven-harness`, `maven-secrets`) and their `--help`. See [CONTRIBUTING.md](CONTRIBUTING.md). Use the configured profile and canonical paths, by default `~/.local/share/maven/profile` and `~/.local/share/maven/0.2.0/bin/`. Fix missing defaults in the command, not in a per-run script, temporary config rewrite or `PYTHONPATH` workaround.

Errors should diagnose themselves: name the operation, safe target, failing condition, expected versus observed non-sensitive facts, what changed and the shortest corrective command. Say when an outcome is unknown. Keep secrets in the OS Keychain, Secret Service or 1Password; never put values in arguments, chat, model input, logs, errors or Git.

## Plain Fleet workers

Workers don't need MAVEN skills or memory. A leader must paste the following summary into **every** worker brief, not just link this file:

> No same-user approval keys/HMAC, TTY challenges, digest ceremonies, repeated owner/Herdr proof, speculative validation, compatibility shims/hash lists or unrequested gates.

Include the selected mode, exact goal, target and allowed files, exclusions, required checks or explicit skips, stop conditions and expected handback. Keep it self-contained, sanitized and at most 65,536 UTF-8 bytes. No secrets, recursive delegation or delegated approvals. The leader integrates, verifies, maintains project memory and reports results. See [team guidance](maven_resources/templates/skills/maven-core/references/team.md).

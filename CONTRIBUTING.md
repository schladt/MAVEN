# Contributing to MAVEN

Start with the [developer constitution](AGENTS.md). MAVEN 0.2.0 is local-first. The public Python distribution is `maven-cloud-memory`; developing the local runtime requires Python 3.11 or newer, not a cloud account. See the [README](README.md) for the supported install and service lifecycle.

## Work locally

Use a virtual environment and install the local dependencies from the checkout:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[local]'
```

For a smoke check, use a disposable profile, not the operator's database:

```sh
root="$(mktemp -d)/profile"
maven --root "$root" status
maven --root "$root" serve --ui
```

Stop the foreground server when done. Use `maven-daemon`, `maven-harness` and `maven-secrets` for their respective managed operations. Check `--help` before changing a service, workspace or secret binding. Editing a skill template in `maven_resources/templates/skills/` changes the next package, not an open agent's instructions.

## Submit a focused change

- State the problem, smallest fix, affected files and verification. Update directly affected callers, tests and user guidance together. Remove superseded paths rather than keeping compatibility shims.
- Use synthetic fixtures and temporary profiles. Don't contact real providers, change a running installation or include private data in reproductions. Keep the public package usable on macOS and Linux.
- In Normal Mode, run the tests for the behavior and its callers. For example, for harness installation run `python -m unittest discover -s tests -p 'test_maven_harness_install.py'`. Exercise the failure path as well as success. For packaging changes, verify the built wheel outside the checkout.
- Use the unified `/review`. Report what changed, checks actually run, remaining limits and any recovery steps. Keep deployment separate from a source change.

Contributions use the project's MIT license.

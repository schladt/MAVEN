# Getting started

Follow the [local installation](../README.md#local-release-020) in a fresh environment. Use the same absolute profile path for all commands on this device. Keep the profile private and outside the checkout. Start with `maven --root "$root" status` and record the device ID.

## Connect a workspace

Create or select a project in Nexus. Preview and save the workspace binding for its UUID and the physical directory on this device. Do not copy a binding from a different machine. Follow [integrations](integrations.md) to install a harness and verify the returned scope from the workspace. Project names are not identifiers.

## Existing instance upgrade

1. Check service status and retain an independent, verified backup. Keep the current environment until its replacement works.
2. Install the replacement environment alongside it. Run `maven-daemon update --root "$root" --executable "$bin/maven" --public-only` with the new executable for a public-only service. Keep any configured extensions on an extended service.
3. Check `maven-daemon status --root "$root"` and `maven --root "$root" status`. Confirm the device ID is unchanged and the running build is the intended one. Refresh harnesses and verify project scope. Check both ends of any peer route separately.

If a replacement fails, inspect the reported failure before retrying. Point the managed service back at the retained executable if compatible. Never initialize a different profile to hide a failed start.

## Removal

Use `maven-harness rollback --help` with the saved bundle to undo managed harness edits. Remove the overlay with `maven --root "$root" herdr uninstall` and stop the managed service with `maven-daemon remove --root "$root"`. These operations are not permission to delete the profile, workspace, credentials or independent backups.

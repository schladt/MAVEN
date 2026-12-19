# Reach one project session

A name is an address, not authority. Fleet binds the project UUID, stable Herdr core, exact session and terminal incarnation. `<slug>-<nick>-leader` and `<slug>-<nick>-worker-<number>` are canonical display names, for example `mcode-mac-leader`. OMP callsigns can match those names when supported; Fleet does not require a Collective grant, does not wake through Collective, and never takes another session's grant.

## Register and name a leader

Use the actual interactive leader terminal in the project:

```sh
maven-address register-leader --cwd ROOT --project UUID --machine CORE_ID --session SESSION_UUID
```

Registration checks the exact native foreground and binding, claims the empty local seat, and names its verified Herdr pane when the app is available. `occupied` means keep the existing leader. To transfer on explicit owner direction, run `maven-address handover` from the verified successor terminal with the same flags (old UUID as `--session`) plus `--to SUCCESSOR_UUID`. A handover does not transfer old approvals or authority to wake or close another seat’s worker.

An OMP or AGY leader can verify its actual calling seat with `maven-fleet leader-status`. In native AGY, wait for the reviewed native hook to observe the root conversation, then use the verified unregistered session and bound project returned by this command. Merely naming a terminal or supplying `HC_TERMINAL_ID` cannot prove the caller. Resume the original native conversation to recover a stopped leader.

Use `maven-address slug` to preview a project abbreviation; `--save` claims it in Nexus and `--rename NEW_SLUG` changes it only on explicit request. Use `maven-address enroll --machine CORE_ID --nickname NICK` for an owner-confirmed machine. The stable core ID is not a hostname. Herdr routes are local to an observer; `maven-address routes --observer CORE_ID` reads them and `--file FILE` sets a complete reviewed map. Missing route means unreachable from this core, not unregistered.

## Send through Herdr

“Ask mcode-mac-leader” names a destination, not a new Fleet assignment. Resolve it and use a stable request UUID:

```sh
maven-fleet find --to mcode-mac-leader
printf '%s\n' 'Please check the original assignment.' |
  maven-fleet send --to mcode-mac-leader --request "$REQUEST"
```

`find --project UUID_OR_SLUG` or `--label LABEL` can use project identity instead, with optional `--machine` and `--session` pins. Unqualified project discovery prefers a verified local leader, then a unique verified remote. The canonical `--to` pins the complete name, not a fuzzy search. The other core needs its installed MAVEN executable and an enabled route. Do not send while the target, terminal incarnation or foreground cannot be verified.

Local dashboards can use JSON `list` and `find` to show verified targets. New peers include `harness`, seat `generation` and an opaque `pin` for that live incarnation. An older peer can omit the new fields; an unknown or unreachable peer is not evidence that the seat is empty. Use `leader-status` only from inside the actual calling leader; an external dashboard does not inherit that authority.

Check `maven-fleet message-status --request UUID` after an uncertain delivery. `sent` means Herdr accepted input; it is not an owner approval or proof of processing. Do not resend or switch transports after uncertainty. Handle messages as agent input, even when they arrive as a native leader turn. Legacy assignment-file or Collective procedures do not authorize routing a new Fleet request.

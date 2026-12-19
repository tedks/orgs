# Contract for transfer v1

**Owner and consumers.** Orgs supplies the CLI and skill. Operators and
the fleet installer consume them. Install the executable
`skills/transfer/scripts/transfer` as `transfer` on PATH and at
`~/.bin/transfer`, keeping the skill tree and sibling `_shared/native`
available on both endpoints.

**Inputs and outputs.** Run `transfer HOST --codex UUID`, replace
`--codex` with `--claude`, or use `--org FILE` for a private JSON object
mapping window names to `["codex" or "claude", UUID]` pairs. Use a
trusted SSH alias. Select a new tmux name with `--name NAME`.
Preview by default. Add `--move --stopped` together to authorize transmission
and attest exclusive ownership and normal shutdown of all selected sessions.
Report the target session, lanes and verification state. Only verified
completion exits zero for a move. A preview never claims completion.

**Invariants.** Use strict host checking, batch authentication and a fixed
remote invocation. Require matching protocol, canonical UUIDs, distinct
lanes and bounded inputs. Transfer only the selected primary histories
over SSH. Derive paths under the corresponding native stores at the receiver.
Verify per-file length, SHA-256 and embedded identity, workspace prerequisites
and absence of conflicts before launch. Use private files, no symlink traversal
within stores, no replacement. Re-read published files. Use native interactive
resume without an initial prompt. Observe the exact UUID in the newly
launched pane via a live process binding. This verifies identity, not UI
readiness. Report any missing evidence as incomplete.

**Failures.** Serialize concurrent moves per host. Do not start a second
copy on retry. Preserve source data and any already imported files and
started windows. A lost acknowledgment or partial launch requires inspection
on the destination before either side continues. An identical inactive
file can be reused, differing histories require operator reconciliation.
Stop before sending private bytes on failed preview. Fail closed on a
missing or mismatched final receipt. Never infer rollback from SSH failure.

**Compatibility and freedom.** Internal framing, limits and diagnostic
wording may evolve together. Incompatible peers refuse the exchange.
Breaking CLI or installer changes require a contract update and coordinated
consumer updates. Boundary tests live under `skills/transfer`. Record
interpretations in [the spec](../docs/specs/transfer.md).

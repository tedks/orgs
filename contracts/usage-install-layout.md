# Usage package layout

The Orgs flake exports these attributes under `packages.x86_64-linux`.
Home Manager installs all three from the same locked revision.

| Package | Installed executable | Entry point |
| --- | --- | --- |
| `token-usage` | `bin/token-usage` | `token_usage.py` |
| `token-tripwire` | `bin/token-tripwire` | `tripwire.py` |
| `token-calibrate` | `bin/token-calibrate` | `calibrate.py` |

Each command executes the pinned Python interpreter in the same process.
The three entry points share an immutable source directory with
`claude_panel.py`, `quota_service.py` and `quota_contract.py`. They run
from any working directory. Arguments, subprocess search path, configuration,
state and socket locations retain their [CLI semantics](usage-cli.md).
An invocation already running keeps its code when the generation changes.

The install layer owns any compatibility links, the scheduled environment,
units and activation. Keep optional external programs on the host's PATH.
Do not select code through a skill root or a mutable checkout. The
`usage-commands` flake check exercises the installed names with an empty
home and a custom store. See the [migration plan](../docs/specs/usage-tooling-migration.md)
for per-host acceptance, rollback and removal.

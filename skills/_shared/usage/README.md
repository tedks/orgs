# token-usage

Per-session token counts from Codex rollouts (`~/.codex/sessions`) and Claude
transcripts (`~/.claude/projects`). Counts only: no message, prompt, tool or
reasoning content enters the store.


```bash
token-usage sessions              # rolling 60-minute metrics per session
token-usage sessions --window 30 --project demo --json
token-usage totals --by model     # today (local), per provider and model
token-usage totals --day 2032-06-14 --by project
token-usage meters                # read published quota meters
token-usage refresh-claude        # explicit opt-in panel refresh
token-usage meters --check        # fail with a named provider/source reason on unreadable weekly meters
token-usage incidents --project demo --since 2032-06-14T00:00:00Z
token-usage posture               # one-line provider choice and meter evidence
token-usage posture --no-scan --json # same decision object read by harness-control get_usage
token-usage paths --json           # config file and state directory, no store access
```

Plain `meters` reads the published store without taking the collector lock.
It exits 75 if the last completed scan is missing, over 20 minutes old or
in the future. Run `scan` from the collector or use `meters --no-scan` to
accept a cached or absent store. Other usage reports and `meters --check`
scan first unless `--no-scan` is given.
Provider meter source errors persist until a valid reading for that provider is
captured. `meters --check --no-scan` checks those saved errors as well as the
stored weekly readings. An empty Claude `rate_limits` object is a normal
no-reading snapshot and does not create a source error; a populated but invalid
object does.
State lives in `${XDG_STATE_HOME:-~/.local/state}/token-usage/`: per-file
watermarks in `state.json` and one keyed record per turn in
`turns/<UTC date>.jsonl` (8 days kept). Config is
optional, at `${XDG_CONFIG_HOME:-~/.config}/token-usage/config.toml` or
`$TOKEN_USAGE_CONFIG`; the defaults are at the top of `token_usage.py`.

`token-usage [--config FILE] paths --json` reads the selected config and
prints a `token-usage-paths/1` object with `config`, `config_exists` and
`state_dir`. It requires `--json` and creates nothing. A missing config uses
the defaults. A config behind an unsearchable directory is treated as missing.
A visible config that cannot be read or parsed exits 1 with a diagnostic on
stderr and empty stdout.

`incidents` reads the tripwire's saved incident state: every open crossing and
recoveries closed in the last seven days by default. `--project` filters by
project; `--since` sets the earliest recovery time to include. The tripwire
keeps the recovery records for seven days, so an earlier `--since` cannot
restore pruned history.

`posture` uses the OpenAI and Anthropic seven-day meters and Anthropic's
five-hour meter. The legacy config key is an optional multiplier on OpenAI's
allowance rate; its default is 1 and it is normally unused:

```toml
[posture]
openai_anthropic_ratio = 1.0
```

If `~/.config/token-usage/config.toml` still explicitly sets
`openai_anthropic_ratio = 2.0` from the old target ratio, remove that setting
or change it to `1.0`: under the new semantics, `2.0` doubles OpenAI's
allowance rate.

For each window, allowance rate = (100 - used percent) / hours until reset,
with remaining time floored at 0.05 of that window's length. Anthropic's rate
is the smaller of its weekly and five-hour rates. The JSON `scores` values are
these rates in percentage points per hour, after any optional OpenAI
multiplier. The provider with the higher rate is preferred. A provider at
100% of its weekly meter is gated, as is Anthropic at 90% of its five-hour
meter; if both are gated, the preferred provider is `none`. Rates within 10%
use the sooner weekly reset as a tie-breaker. If the newest weekly observation
is over six hours old, posture is marked stale and falls back to the sooner
reset, with the age in its reason. A saved meter whose reset time has passed
is expired until a new observation arrives: its weekly usage and affected
score are `null`, its percentage cannot gate a provider, and posture takes the
stale sooner-reset fallback, subject to active hard gates, with the expired
meter's age in the reason. The JSON
`staleness.expired` map gives each expired meter's observation age in seconds.
Invalid or missing meter data makes posture unavailable, rather than guessing.
Its JSON contains provider, both scores, used percents, reset times, staleness
and the reason.

`meters --check` validates both weekly meters and checks newly scanned Codex
rollout and Claude statusline meter fields. It exits nonzero with a named
source or parse reason when available input has drifted, even if an older
valid meter is saved. On a quiet day with no new provider input, it can only
validate the saved readings; it cannot predict a format change before the
upgraded harness produces a meter. The updater job runs this check after a
Claude Code or Codex CLI pin change and prints the result. A tripwire tick
records a failing check immediately in `tripwire.log`; the next daily digest
includes one line with the number of failed ticks and latest named reason.

## Separate weekly Claude readings

Only `token-usage refresh-claude` samples the native Usage panel. It requires
a supported subscription login and launches a short-lived safe-mode client
on a private socket. It checks the selected built-in command before sending
Enter. Never submit a panel command to an existing agent. The optional
schedule belongs to the install layer. Success returns 0, an unavailable
panel returns 1 and the ten-minute cooldown returns 75 even after a failed
attempt. No panel text or login contents are stored.

The all-models and Fable rows supply `anthropic.seven_day` and
`anthropic.seven_day.model.fable`. Each has its own reset. Ambiguous dates,
a changed login or account binding, an expired window or a sample aged
20 minutes invalidate the pair. Check the source `claude usage panel` on
each reading. An absent reading is unknown. A newer independent reading,
a different live reset minute or a newer full-limit statusline wins over
the panel. Display and posture use the overlay without overwriting scanner
history or advancing scan time. Calibration and tripwire retain their inputs.

## Local quota observation identity

An operator may declare a local namespace for each provider in the existing
machine-owned config:

```toml
[quota.account_scopes]
openai = "local-account-a"
anthropic = "local-account-b"
```

These labels are **not authenticated account identities**. They must contain
1–128 ASCII letters, digits, dots, underscores or hyphens, starting with a
letter or digit. Omit a provider to disable its identity. The deployment owner
must bind the input sources to the declared account and change/remove the scope
when changing accounts. An unreported account switch is undetectable. Do not
put credentials or personal account information in these labels.
Invalid scope configuration is a configuration error for every command,
including tripwire scans; it is not silently treated as an absent scope.
Correct the label or omit the provider to restore operation.

Each `meters --json` object adds `account_scope` and `account_epoch`. The latter
is an opaque string shared by that provider's windows; consumers must key
comparisons and deduplication on both strings and retain prior epochs' evidence.
The first scan after a configuration transition persists a new epoch and an
activation time under the existing store lock. Only source observations strictly
after that floor and no later than the ingesting scan can receive the identity.
Saved observations are never relabeled. A missing or mismatched identity is
exported as two nulls, including with `--no-scan`. Removing and re-adding a scope
with intervening scans creates a new epoch. Configuration changes made and
reverted between scans cannot be detected; use a new label when rebinding.

`observed` remains the Codex token-count event timestamp or Claude statusline
capture `observed_at`, never the scan time. This does not establish when a
provider last fetched its quota. Quiet harnesses may provide only stale data;
`--check` validates available data rather than collecting a fresh provider
reading. Consumers still validate times, ages, percentages and window durations
and must not infer a reset from an elapsed reset timestamp alone.

## Quota service

`token-usage` doubles as the local quota service that QuotaWatch frontends
(i3status segment, terminal board, M5 over BLE) read. The frontend
repository's `docs/specs/quota-service.md` at public m5 revision
`e3f28c60b2dd90d19b0c4329b0af906571c8be72` defines `quota-snapshot/1`
(outbound) and `quota-observation/1` (inbound).
`quota_contract.py` is a byte-identical copy of that repository's
`desktop/quotawatch/contract.py`; its sha256 is pinned in
`tests/test_quota_service.py`, so a contract change shows up as a failing
test here, and m5's own contract tests run here as
`tests/test_quota_contract.py` (fixtures in `tests/fixtures/quota`). Every
snapshot the tests build passes `validate_snapshot(strict=True)`, the
producer's boundary test: no key the contract does not name. The code is
`quota_service.py`.

```bash
token-usage snapshot [--window M] [--panes] [--no-scan]   # quota-snapshot/1 JSON
token-usage observe [FILE] < observation.json              # store quota-observation/1
token-usage serve --socket PATH [--scan-every S]           # both over a Unix socket
```

- `snapshot` always prints JSON and exits 0 when it can print a valid
  document; a part that fails is empty or null and named in `errors`
  (`posture`, `incidents`, `seats`, `seats.panes`, `meters.<provider>` for a
  saved reader error, `meters.<id>` for an unusable saved reading,
  `meters.burn`, `store` for a failed scan, `seats.dropped`,
  `projects.dropped`, `incidents.dropped`, `meters.malformed`). Every
  reason is a fixed phrase from `quota_service.py` or one of
  `token_usage.py`'s own fixed meter-source phrases, never exception text or
  any other text read back from `state.json` or `tripwire.json`. A meter's
  `source` is a label from the service's own vocabulary: a native reader's
  string or a known observer (`linux-scrape.claude`, `linux-scrape.codex`)
  as it is, any other observation source as `observation`, and anything
  else saved as `unknown source`; a source chosen by an observer is never
  echoed. `observe` applies the same mapping before it writes, so
  `state.json` and the legacy `meters --json` never hold an observer's own
  string either. Each meter, seat, project and incident is checked
  against the contract on its own, so one bad record is dropped and counted
  rather than failing the document. It exits 1 for an unreadable config, a
  `--window` outside 1 to 10080, or (not expected) a document that still
  fails the strict contract. `--panes` asks the tripwire's tmux
  lookup for each session's pane. A seat names the project and the worktree
  directory, never the full working directory; a broad-search incident's
  detail drops the search root (everything from `, mostly`), and any detail
  that is not its condition's numeric form (`contract.DETAILS`) becomes
  null. An incident whose key is not `<session>|<condition>` of a usable
  session is dropped and counted in `errors["incidents.dropped"]`; a key
  both in history and open again keeps its newest record. Project, worktree
  and model names have `/`, `\`, `~`, control characters and the lone
  surrogates an undecodable directory byte becomes replaced with `_`; when
  that changed the name or it is over 64 characters, the label is its first
  55 characters, `~` and the first 8 hex digits of the SHA-256 of the
  original name (UTF-8 with surrogateescape: the bytes on disk), so `~`
  marks only that hash and distinct names stay distinct (projects are
  grouped by the original name). An empty model or project is `?`. A seat whose
  session id the contract cannot carry is dropped and counted in
  `errors["seats.dropped"]`.
- A stored meter is emitted only if it can be emitted truthfully: an id
  that defines its window (`anthropic.five_hour*` 300,
  `anthropic.seven_day*` and `openai` 10080) must carry it, `resets_at` must
  be after `observed_at`, at most one window (+300 s) and at most 31 days
  later (compared as durations; a declared window may be as long as the
  contract allows), `openai.secondary` may not be the 10080-minute window,
  and the reading may not be ahead of the service clock. With an account
  scope configured for its provider, a reading not observed under that
  scope (before the binding, or under another account) is skipped as
  "reading not from the configured account", in both stored tables.
  `allowance_pct_per_hour` and
  `exhausts_before_reset` are the contract's own `allowance()` and
  `exhausts()`; calibration supplies only `burn_pct_per_hour` (a flat or
  falling burn gives `exhausts_before_reset: false`). Anything else is skipped and named in `errors["meters.<id>"]`.
  An expired meter carries only its times. **Known gap:** the native Codex
  reader names `rate_limits.primary` `openai` by position, while the
  contract assigns Codex readings by window length; a primary that is not
  the weekly window is therefore skipped here rather than renamed. Fixing the
  reader changes existing `meters` output, so it is tracked separately.
  A burn is shown only when calibration
  measured it in the same reset window as the reading. Posture is null,
  with `errors["posture"]` naming why, when the snapshot skipped one of the
  readings posture uses (`openai`, `anthropic.seven_day`,
  `anthropic.five_hour`), so it never rests on a reading the snapshot
  declined to show. Cached shares are of the seats actually shown, so a
  dropped seat never shrinks the others'. `store.age_seconds` is the time
  since the last completed scan (`last_scan` in `state.json`: the scan's
  start clock plus everything since, lock wait included, written only after
  its turns are committed and pruning succeeded; if pruning fails, the
  scan's readings and watermarks are still saved with the previous
  `last_scan` (for a store without the key, its state file's mtime pinned
  in, read only on that failure, or null if it was never scanned or the
  mtime cannot be read) and the scan reports the error; for a store written before that key existed, the
  file's mtime, which `observe` pins into `last_scan` before it writes; a
  store first created by an observation reports null, never scanned);
  storing an observation does not move it.
  Snapshot reads, like `posture --no-scan`, take no store lock, so a running
  scan never delays them.
- `observe` validates the whole document first (schema, ids, 0–100 percents,
  `observed_at` at most 5 minutes ahead and 24 hours old, resets after
  observation, and no window that contradicts an id defining its own:
  `anthropic.five_hour` 300 minutes, `anthropic.seven_day[.model.*]` and
  `openai` 10080) and stores nothing if any part fails. For those ids a null
  window is stored as the defined value, which posture depends on. Unknown
  keys, bare-provider ids and resets more than one window away are
  rejected too (all of these are the contract's rules). The stored
  observation time is clamped to the service clock, so a scraper running
  ahead cannot outrank later native readings; a reading that would break
  the snapshot's bounds once clamped is rejected. A reading replaces the
  stored one only when its `observed_at`, at the millisecond precision it is
  stored with, is a later instant (an unparseable saved time never blocks
  it; a repost differing only below a millisecond is ignored); the result lists `accepted` and `ignored`
  ids. A rejection exits 1 with the reason on stderr; a busy store (the lock,
  or a state file or disk that cannot be read or written) exits 75
  (EX_TEMPFAIL): retry later. The four legacy ids (`openai`,
  `openai.secondary`, `anthropic.five_hour`, `anthropic.seven_day`) are
  stored where `meters` reads them; any other id (such as
  `anthropic.seven_day.model.fable`) is kept apart in `quota_meters` and
  appears only in `snapshot`. Observations take the configured local
  account scope (`[quota.account_scopes]`) like native readings: the
  observation contract has no account field, so a scraper must be logged in
  to the account the scope names.
- `serve` answers `GET /v1/snapshot[?window=M]` and
  `POST /v1/observations` (body at most 64 KB; 400 with `{"error": ...}` for
  a rejected document or a malformed request, 411 without an ASCII
  `Content-Length`, 413 when too large, 503 when the store is busy, 404 for
  anything else, 500 with a fixed reason if anything else goes wrong). The
  socket's parent directory must be owned by this user, mode 0700 and not a
  symlink. If it is missing, serve creates that one directory 0700 (never
  any of its ancestors: its own parent must already exist when the
  ancestors are checked, and is checked with them), and a shared or foreign
  directory is refused. The configured path must already be absolute,
  normalised (no `.`, `..` or repeated `/`) and free of symlinks in every
  component; anything else is refused, so the string checked is exactly the
  one clients resolve. Every existing ancestor of that path must be owned
  by root or this user and must not be writable by
  others unless sticky (as `/tmp` is); otherwise serve refuses to start,
  because clients resolve the path themselves and another account could
  redirect them. The supported location is `$XDG_RUNTIME_DIR` (whose
  ancestors are root-owned), as the unit uses; the check is made at start,
  so a host whose ancestors change ownership later is outside that scope.
  The same string longer than the 107-byte Unix socket limit is refused,
  since clients could not connect to it. Binding, the stale-socket check and cleanup all go
  through the opened directory (via `/proc/self/fd`, Linux), and one start
  at a time claims the path (a lock file beside the socket), so a lookup
  cannot be redirected and two starts cannot unlink each other's socket.
  The socket is mode 0600. It refuses to start when a server already
  answers on the path or the path is not a socket, and replaces a dead
  socket; a bind failure is reported as `token-usage: serve: <reason>`, exit
  1. A request with `Transfer-Encoding` or more than one `Content-Length` is
  refused (400) before anything is stored. Cleanup unlinks the socket under
  the claim lock while the listener is still open, so its inode cannot be
  reused by another start's socket in between. The `<name>.lock` file is
  kept: removing a flock file would let two starts lock different files. A
  background thread scans every
  `--scan-every` seconds (60; 0 disables), logging a failed scan to stderr.
  Requests never scan; `store.scanned` says whether the timer is on.
  Snapshots take no lock; observations take the store lock.

**Antigravity (`agy`).** Each scan reads at most the last 512 KB of
`paths.agy_log` (default `~/.gemini/antigravity-cli/cli.log`) and takes the
last line of one fixed shape: `E<MMDD> <time> ... RESOURCE_EXHAUSTED (code
429): Third-party quota reached. ... Resets in <N>h<N>m<N>s.` It keeps only
that line's timestamp and the reset duration and stores
`google.third_party` at 100% until the stated reset (`window_minutes` null).
It cannot report partial use, only exhaustion. The reading is kept in
`quota_meters`, so the legacy `meters` and `meters --check` output, the
tripwire's meter check and calibration samples are exactly as before; only
`snapshot` shows it. The log is opened non-blocking and read only if it is
a regular file, so a FIFO there cannot stall a scan. The log's timestamps are local
time without a year: the reader takes the latest year that puts the line at
or before now plus one day. A missing, unreadable or binary file, or a line
longer than 512 KB, is skipped and never fails a scan or `meters --check`.
The CLI rotates its log per run, so a reading persists in the store until a
newer one replaces it or its reset passes.

Nothing here is enabled by default: no cron row, unit or socket is installed,
and `serve` runs only when started by hand or by an opted-in unit.
`scripts/install/install-quota-service --enable` (or `install-all
--with-quota-service`) links and enables `token-usage-serve.service`, which
runs `serve` on `%t/token-usage/sock` (`%t` is the user manager's runtime
directory, its own `XDG_RUNTIME_DIR`) with the default 60 s
scan; `--enable` succeeds only once the socket answers, later plain deploys
only refresh it, and `--disable` removes it. Next to an enabled
token-tripwire row both scan the same store when the user manager's
environment selects the same store as the shell that installed the row
(`--enable` notes when it does not); the store lock makes that safe. `scripts/install/install-quotawatch --enable-bar` installs the
m5 frontend's i3status segment from an m5 checkout.

## What a turn is

The counting rules are in the module docstring. In short: a Codex turn is a
`token_count` event, claimed once across fork copies by
`(timestamp, total_tokens)` and skipped when it re-emits the previous total; a
Claude turn is one `requestId`, its cumulative streaming snapshots merged by
max. Context per turn is the full prompt the model re-read: Codex
`input_tokens`, Claude `input + cache_creation + cache_read`.

## Count fixtures

The tests rebuild and scan a synthetic store. The fixtures exercise Claude
streaming chunks and Codex cumulative count re-emissions.

## Tests

```bash
nix develop --command bazel test \
  //skills/_shared/usage:token_usage_test \
  //skills/_shared/usage:quota_service_test \
  //skills/_shared/usage:quota_contract_test \
  //skills/_shared/usage:usage_boundary_test
```

# token-tripwire

Edge-triggered incidents for a session that burns quota re-reading its context,
run every 10 minutes from cron (`token-tripwire tick`; add the row with
`scripts/install/install-token-tripwire --enable` or `install-all
--with-token-tripwire`).

The cron log location follows `~/.bin/token-usage`. The installer runs
`paths --json` with the cron row's environment and sends tick output to
`cron.log` under the reported state directory.

A session breaches when any of these thresholds hold over its trailing window.

| condition | default | recovers at |
|---|---|---|
| turns in the last 60 min | > 300 | ≤ 240 |
| cached input tokens in the last 60 min | > 60M | ≤ 48M |
| every 10-min bucket of the last 30 min has ≥ 10 turns averaging above the model's context line | > 400k for Fable, Astra and claude-opus-5-5; > 100k otherwise | latest bucket idle or averaging at or below 80% of its line |
| search-guard refusals in the last 60 min (`broad_search_window_min`) | > 3 (`broad_search_count`) | ≤ 2.4 (`recover_ratio` × 3) |

A latest bucket with 1–9 turns averaging above the recovery line is in the band; one at or
below that line counts as recovered, whatever its turn count, so a compacted lane
running a few turns recovers. A breach recovers only after 30 minutes continuously
clear; a tick inside the band restarts that clock. If the lane breaches
again, it becomes a new crossing after recovery. Settings are checked on load:
thresholds positive, `context_sustain_minutes` a whole number of 10-minute
buckets of at most 1440 minutes, `recover_ratio` below 1, finite numbers, panes of the form `%N`,
no unknown keys. Every incident and recovery remains in `tripwire.json` for
local pull readers; `token-tripwire status` shows current records, and recovered
records are kept seven days. `token-usage incidents` is the filtered pull view.
Pushes are limited to one message per crossing: a turns/h or cached/h crossing
goes to the offending session's own live pane only for Sol, Luna, Opus,
Sonnet, or Haiku; an average-context crossing goes to the offending Frontier
session's own pane only for Fable or Astra. Subagents without their own
verified composer, unknown models, and broad-search incidents are file-only.
No recovery or digest is pushed, and no alert goes to
a CTO or interface pane on another session's behalf. Before delivery, the
tripwire rechecks the model and the session's current pane so a queued alert
cannot be sent to a stale owner. A transient mapping failure keeps that
crossing file-only. An eligible message names the session, its
pane, model and cwd, the numbers, and the playbook: compact at a checkpoint,
a fresh worker with a small brief, or stop the loop.

A `[tripwire.projects]` key may be an exact project name or an `fnmatch` glob
(e.g. `"demo-speech-*"`, matched against the resolved project name — the
first path component under `projects_root`, or the literal `(unknown)`/
`(other)` placeholders `project_of()` gives a cwd outside it; a catch-all
`"*"` key also owns those). These mappings remain usable for grouping and
historical configuration, but do not choose a push destination. An exact key always wins over a matching glob,
even one that is textually longer; among matching globs the longest pattern
*string* wins (every character counts, wildcards and bracket classes
included, as a proxy for specificity), so a more specific prefix like
`demo-speech-*` outranks a catch-all `demo-*` for the same project. A tie
keeps whichever glob is declared first in the config. This lets one glob
entry own a whole family of sibling worktrees
(`~/Projects/demo-speech-<lane>-<date>`) instead of rotting as an
exact-match table that needs a new row per lane.

The `broad` condition reads the search-guard log
(`scripts/search-guard/`, `${XDG_STATE_HOME:-~/.local/state}/search-guard/log`
and its rotated `log.1`; `search_guard_log` in `[tripwire]` overrides the
path). It counts `"decision":"refused"` lines per session id inside the
trailing window (a refusal exactly one window old is outside; one stamped in
the future is not yet counted). Lines that are not JSON objects with a valid
timestamp and a string-or-null session are skipped, a missing log counts as
zero, and a refusal with no session id cannot be alerted on (it still shows
in the digest as `(unattributed)`). Only a UUID-shaped id (8-4-4-4-12 hex, any
case: Claude session ids and Codex thread ids) counts as a session; any other
id, such as a smoke test's made-up one, is treated like a missing id. The project comes from the logged `cwd`
through `token_usage.project_of`. A session that has token turns keeps the
project of its own row, whatever directory it searched. A session that only searches (no
turns in the store) is evaluated from the log alone: its project comes from
its most common logged `cwd` and its pane is the most common logged `pane`.
A string field holding a NUL or a lone surrogate (a JSON `\ud800` escape,
which cannot be written as UTF-8) is treated as missing, and an event whose
project cannot be resolved is dropped. If the log (or `log.1`) exists but
cannot be read, the count is unknown for that tick: one line goes to
stderr, no broad incident is opened, recovered or advanced (its clear clock
is untouched), and the other conditions run as usual; a missing log is just
empty. Refusals by Codex's `.codex/rules` exec policy are not logged, so for
Codex the tripwire sees only what the wrapper refuses. The digest gives the
count, most common tool and root, and never includes the logged `argv`, which
can hold search terms. Recovery follows the other conditions: at or below `recover_ratio` × the count,
and clear for `recover_after_minutes`.

Once a day the first tick after local midnight writes
`<state_dir>/digests/<yesterday>.{md,json}` (per project, model, top
sessions and a "Broad searches" section: per session the refusal count,
harness, pane, project and most common root and tool; the JSON carries the
full list). Nothing is sent to `interface_target`.
If the search-guard log is unreadable when the day's digest is built, the
markdown says "(search-guard log unreadable)" and the JSON has
`"broad_searches": null, "broad_searches_unreadable": true` (a readable log
gives a list, possibly empty, and `false`). A digest is built once per day and
is not rebuilt, so that day keeps no broad section; the incidents are
unaffected, and the log itself still has the lines.

```toml
[tripwire]
broad_search_count = 3         # refusals in the window that trip the alert
broad_search_window_min = 60
# tmux_socket = "default"     # explicit pin; same rank as a SPAWN_TMUX_* pin
# search_guard_log = "~/.local/state/search-guard/log"
[tripwire.providers.anthropic]   # optional per-provider overrides except the model context line
turns_per_hour = 300
```

For tripwire, non-empty `[tripwire] tmux_socket` and per-call
`SPAWN_TMUX_SOCKET` / `SPAWN_TMUX_LABEL` are explicit pins at the same rank.
If multiple pins disagree, the tick fails closed. When those pins are empty,
tripwire uses `$TMUX` only when a tmux server answers on its first field; a
stale socket inode falls through to `AGENT_SKILLS_TMUX_SOCKET`, then
`[tmux] socket` in the agent-skills config, then the default socket.
Missing and non-socket paths are rejected without launching tmux; socket
paths are checked by a Python subprocess with a one-second timeout and all
standard streams disconnected. Explicit `[tripwire] tmux_socket` and
`SPAWN_TMUX_*` pins skip that probe.
Tripwire always passes the selected target explicitly (`-L default` for the
default server) and removes `TMUX` and `TMUX_PANE` from child environments so
children cannot reuse the caller's tmux context.

The snapshot timer has a separate explicit pin, `TMUX_SNAPSHOT_SOCKET`. It
uses that pin when non-empty, else the shared skills socket, else the default.
It deliberately ignores `$TMUX` for selection so one caller cannot replace the
configured daily-driver recovery snapshot; when a different active server
answers its one-second Python probe, it prints one notice naming both sockets
and still snapshots the selected target. It clears `TMUX` and `TMUX_PANE` from
child and generated-restore environments; `TMUX_SNAPSHOT_SOCKET` is the
explicit pin.
Both tools use `tmux -L` for labels and `tmux -S` for absolute or `~/` paths.
The socket grammar matches. An invalid pin or shared socket value, conflicting
pins, or unreadable agent-skills config fails rather than selecting a
different server. A malformed or stale `$TMUX` path is ignored and falls
through; a probe timeout or an incompatible tmux client/server is treated as
no active server.

Stable target keys are `interface_target`, `default_target`, and
`[tripwire.projects.NAME].target`, each written as `session:window` (for
example, `example:0`). Tripwire resolves the exact session and window through
`list-panes` on the resolved socket. The target is an ownership/liveness gate;
it never selects the push destination. The alert stays on the offending
session's own pane, which need not equal the configured target. A target that
is missing or resolves to more than one pane is unowned; it never falls back
to a different pane. The daily digest lists an incident as `unowned` and warns
when a configured target does not identify exactly one pane. For demo
standups, the roster JSON may carry a top-level `target` with the same form.
`interface_target` is retained as a stable counterpart to the legacy setting,
but the current policy sends nothing to an interface pane. Legacy
`interface_pane`, `default_pane`, project `pane`, and roster `owner` pane ids
remain accepted for one release. The daily digest lists each legacy setting
and its replacement until it is migrated.

Delivery copies resource-watch: reserve durably, send through
`tmux-message`, and mark delivered only on a submitted/queued receipt from
the exact pane. A deferral is retried next tick only when its receipt says
no input was pasted, typed or cleared, and names no receipt and no other
pane; its private pending copy is then removed. After 12 such deferrals the
notice expires. Anything else, including a reservation found after a crash,
is ambiguous and is never re-sent. Digest creation is tracked per day. A clock that ran into the future and
was corrected leaves that future day's digest as the newest; no new digest is
built until the real date passes it. `token-tripwire tick
--dry-run` skips the scan, sends nothing and writes nothing: it evaluates
the store as the last real tick left it. `token-tripwire replay --from T --to T` evaluates past ticks from
the store; `token-tripwire status` lists stored incidents, including recent
recoveries, and `status --json` includes earlier recoveries in `history`.
`token-usage incidents` is the filtered pull view.

## Replay

`token-tripwire replay --from T --to T [--step MINUTES] [--json]` evaluates
the configured thresholds against the stored counts at each step of the
historical window. The default step is 10 minutes, and a nonpositive step
exits with an error. A successful replay exits 0. The default output has
one line per event with its time, phase, key, project, model, and detail.
With `--json` it emits an array of objects with `at`, `phase`, `key`,
`project`, `model`, `detail`, and `owner`. Replay sends no alerts and
leaves the stored tripwire state untouched.

The context rule also requires `context_min_turns_per_bucket` in each
evaluation bucket. A breach must remain clear for `recover_after_minutes`
before recovery, so a short pause does not produce a recovery followed by
another breach.

## Tests

```bash
nix develop --command bazel test \
  //skills/_shared/usage:tripwire_test \
  //skills/_shared/usage:tripwire_mutation_test
```

# token-calibrate

Every tripwire tick appends one row to `<state_dir>/calibration.jsonl`:
- the tokens this host's store took in since the previous row, attributed by
  ingestion (a byte watermark on the turn files, so a late-scanned turn counts
  once);
- the latest quota meters: Codex `rate_limits` (the `codex` limit only, with
  `plan_type`, `has_credits` and `unlimited`; never the credit balance) and the
  Claude statusline windows.

Rows older than 180 days are pruned (a defensible fit takes months).

`token-calibrate [--config FILE] sample` acquires the tripwire lock, scans
the configured sources, and appends a calibration sample. On success it
exits 0 and prints a JSON object with `ts`, `since`, `baseline`, and
`turns`. The `since` field is the previous sample timestamp or null for
the first sample. A `ValueError` during scanning or sampling exits 1
with a diagnostic on stderr.

`token-calibrate report [--json]` gives, per meter:
- the burn rate between distinct readings of the current reset window;
- a projected exhaustion time, counted from the last reading, and whether it
  falls before `resets_at`;
- the observed OpenAI:Anthropic ratio of weekly burn (meters chosen by their
  10080-minute window) against its historical 2:1 calibration reference. That
  reference does not control the live allowance-based `posture` decision.

**Weights are withheld until they are defensible.** Meters move in
whole-percent steps, so the fit regresses each meter's rise over
non-overlapping spans of at least three hours on the cached, uncached and
output tokens of the same span, plus the span's hours. The hours column takes
up burn from elsewhere only when it is constant-rate, such as a steady other
host or another tool on the same account. The method is non-negative least squares. Weights are reported only
when all of these hold:

- at least 30 spans and 10 points of rise;
- R² ≥ 0.5 (whole-percent rounding caps it well below 1);
- every reported class explains at least 2% of the variance on its own;
- no dropped class can stand in for a kept one (classes that move in
  lockstep are not reported);
- restoring the dropped classes moves no kept weight by more than 10%
  (otherwise the kept weight absorbs a dropped class's share);
- no dropped class moves almost in step with a kept one (|r| ≥ 0.9). Above that
  threshold, the fit cannot reliably attribute meter movement to either class;
- two of each weight's own standard errors stay within 20% of it (one split
  is one draw and can agree by chance). Two standard errors is roughly a 95%
  interval, not a bound: about one fitted weight in twenty lands outside it;
- each weight agrees within 25% both between alternate spans and between
  earlier and later spans (the latter catches a weight that changed).

Only identified classes appear in the weights. An eliminated class has no
measured weight, not a zero one. The report prints each weight's spread
beside it, as ± two standard errors and the split-half difference.

The synthetic fit tests exercise independent and correlated token classes,
unrelated meter changes, and competing usage outside the sampled store.
Check the reported error and spread before using fitted weights to compare
token classes.

A biased fit passes the gates more often than a clean one: tight error bars
say the fit is consistent, not that it is right.

Whether activity-driven classes fit at all depends on how activity moves
them; a second generator with the same |r| never fitted in three months.

So expect "raw only" for months, and for weights that the meter's whole-percent
steps cannot separate, for good. That is the defensible answer, not a fault.

Two kinds of known bias that no gate can catch:

- **Attribution.** The meters are account-wide while the counts are this
  host's. A meter driven by a token class this host never sees, and that
  correlates with one it does see, will be credited to the visible class. Burn
  from elsewhere that follows the same working hours as this host, rather
  than a constant rate, is also read as token weight; the hours column cannot
  separate it. The bias grows with the other hosts' share and has no ceiling.
  With another host carrying about 40% of the burn in the same hours, the
  weights came out 36–82% high while passing every gate.
- **Counting.** A duplicate turn row appended by a later scan (a crash between
  append and state save) is counted again.

The watermark for ingested turns travels inside each sample row, so a
torn or lost row recounts its tokens instead of losing them.

```bash
nix develop --command bazel test \
  //skills/_shared/usage:calibrate_test \
  //skills/_shared/usage:calibrate_mutation_test
```

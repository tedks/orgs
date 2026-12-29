# Retirement record contract

The offer assigns `<git-common-dir>/retirements/<unique-event>.shard`, a private pending
JSON file outside the working tree. After
validation the controller preserves its bytes in
`waiting/YYYY-MM-DD-sessionprefix-retire-<event>.md`, one shard per known
session, and updates only its bounded generated section in `waiting/INDEX.md`. The `.md` file contains JSON.
The agent must already have permission to write that private path. Workspace
sandboxing or an approval modal can prevent this; never bypass permissions or
send into a modal. The agent can decline or report DONE or STAY without leaving a
shard. The authorized caller can then write the retirement shard through the
deliberate caller continuation. The offer quotes
[Ted's waiting-list text](offer.md) byte for byte before operational instructions.
Use `RETIRE-STAY-<event>` to publish and keep the session open. If no
shard was left, use the existing caller continuation. The controller
preserves the publication receipt and returns pending without exit input.
If publication was interrupted and the offer was ambiguous or the Codex
footer needed a native witness, the agent must repeat `RETIRE-STAY-<event>`
if that reply is no longer current. Resume the same event without resending
the offer. Wait for publication before requesting exit.
Before leaving later, release or transfer anything acquired since publication
and record receipts in the owner's record. Reply only `RETIRE-EXIT-<event>`.
The controller resumes
the same published event and verifies the new reply before requesting exit.

Under the current offer, `RETIRE-DONE-<event>` requests exit after
publication. `RETIRE-DECLINED-<event>` declines writing the shard and
requests exit after the caller publishes it. An older publication-only
offer carries no exit request. Use the same later exit reply, unless the
controller has already attested a DONE reply under the Claude footer rule.
That rule never authorizes exit for a STAY reply. Before acting on a saved
DONE or DECLINED, check for a later STAY on the same event. Record the
withdrawal even on a deferred retry. A visible assistant STAY for the
event blocks exit even after a preface or with an unfamiliar suffix.
The controller sees only the captured screen. Resume promptly. If the
conversation has continued or the original reply is no longer visible,
get a fresh EXIT on the published event. Before publication,
discard the earlier DONE witness and verify STAY under the usual rules.
Only a fresh EXIT can then request exit.
The marker must be
the agent's entire final reply, without prose before or after it. The terminal
must show that marker as the final assistant block; trailing continuation text
or a later assistant response keeps completion pending. Trailing UI whitespace
is ignored. Blank rows and the
pure horizontal Claude composer separator are permitted suffix rows. A pinned
Codex target may also render one measured UI footer `  Worked for 2m 59s • 11:30 PM`,
`  Worked for 1m 21s · 12:23`, or `• Worked for 19s • 19:35`.
The anchored clock accepts valid 24-hour `00:00`–`23:59` or 12-hour
`1:00`–`12:59 AM/PM` (with an optional leading zero for hours 1–9).
Additional prose, duplicate footers, other status text,
and that footer on a Claude target still keep completion pending. A bullet-prefixed
Codex footer is accepted only when the pinned rollout's latest completed turn
has the exact event marker as `last_agent_message`. A later started turn,
partial rollout or changed final message keeps it pending. Before publication,
recheck the witnessed DONE, DECLINED or STAY marker. Before exit, recheck
the marker requesting exit, including a later EXIT on the same event.
A pinned Claude target may render one native duration row, optionally followed by
one UI status row in a measured form: the Claude 2.1.288 padded integer
`tokens` row or its `globalVersion` / `latestVersion` auto-update row, or the
Claude 2.1.322 joined row, which at 80 columns keeps only the count and its
separator (`110486 tokens·`) and at full width continues with ` · ` and the
auto-update fields. Intermediate widths are unmeasured; a form seen there stays
pending until it is measured and added. A narrow pane may
wrap that exact status into two or three display rows; only contiguous rows
that reassemble to the measured status are accepted. Because tmux may trim
one space at a wrap boundary, each boundary is checked both with and without
that space against the exact full-row pattern. The duration row is
`✻ Baked for 37s · done 6:25 PM`. Claude's
local renderer verifies the glyph and verb pool Baked, Brewed, Churned,
Cogitated, Cooked, Crunched, Sautéed, Worked, and seconds/minutes-plus-seconds
format. Only the measured default 12-hour AM/PM done time and the measured
status formats are accepted; unknown verbs, other time layouts, partial status, extra
prose or later assistant blocks remain pending.
Claude 2.1.332 can render a short final reply with a single right-aligned
hint, `new task? /clear to save 276.8k tokens`
(measured at 381 columns), whose last character sits two columns before the
right end of the composer rule. A pinned Claude target may render exactly that
row in place of the duration row: a count with one decimal and `k`, padding on
the left, nothing after it. Text alone is not evidence, because an assistant
could pad a row to the same shape. By row index, the hint must be the row
immediately after the marker and immediately above the composer rule, which on
2.1.332 is the renderer's own status slot; no row, not even a blank or rule-only
one, may sit between (a blank row there is unmeasured). A second styled
capture must show the same ANSI-stripped rows from the marker through the
composer prompt. The shared cursor-aware classifier must still identify
the composer at that position. The hint row must carry the renderer's
measured dark-theme styling of SGR 246
for the words and 153 for `/clear` and the count (assistant prose renders in the
default colour). Only ASCII spaces are trimmed. A hint with prose or any other
trailing cell (such as a no-break space), a second hint, a hint after a duration
row, one not directly after the marker and above the rule, at another offset or indented like prose,
unstyled or in another theme, another count format, a frame that changed
between the two reads, or a failed capture stays pending until measured.

Claude 2.1.332 can also render a bare integer token count (measured at 318
columns). A pinned Claude target may render exactly one row of ASCII spaces
followed by a positive integer without leading zeroes and ` tokens`, immediately
after the marker and immediately above the composer rule. The count ends two
columns before the rule's right edge. The same second-read proof applies
through the composer prompt. The styled count row requires spaces before
SGR `38;5;246` and a foreground reset (`39`)
immediately after the count. A separator or auto-update suffix belongs to the
measured duration footer forms. In the bare slot those suffixes, other
styling or placement, extra rows or cells, a changed frame and a failed or
timed-out capture all keep completion pending.

The rows below the composer, such as a
custom status line and the permission-mode row with or without a
background-agent indicator (`← 1 agent`), are outside the response rows and
never affect disposition; the same rows above the composer keep it pending.
The observed terminal
must render an assistant `●` or `•` row marker. Bare wrapped user text and
live composer text do not count. Unsupported response layouts stay pending
on ordinary observation. The controller may attest a cosmetic suffix for
an existing ordinary Claude retirement with `--attest-claude-footer` on
resume. This requires an already delivered offer or its preserved positive
paste/Enter evidence, and the original process and native session binding.
Two observations must agree on the visible final DONE or STAY marker, composer
boundary, and the native reply UUID. The statusline snapshot identifies the
session transcript. Its final main-conversation assistant message must have
ended its turn with exactly the event marker. Its native message ID ties
separate blocks of that reply together. The parser recognizes
same-session cost, owner, latch and route records, and checks that any
last-prompt leaf names either the reply or a main-conversation prompt snapshot
that directly follows it. An unsupported or incomplete tail leaves this route
pending. The private event records the reply UUID after validating the original
agent-authored shard and rechecks it at publication. A STAY witness applies
only to that publication attempt. If it fails, repeat the attestation on
the same event. If the footer persists after an attested STAY, the same
flag can verify a later EXIT on that published event. Both observations
must match EXIT and its native reply UUID must differ from the STAY UUID.
For DONE or EXIT, recheck the witness before exit, including on resume. The sender checks it again before typing and before Enter. The private publication and process-end
checks apply throughout.
The controller never accepts a reported alternate shard path.

If the shared sender reported an ambiguous **offer** after an actual paste and
positive Enter, `--resume` may observe this same event without sending again.
The pinned pane and process, complete byte-for-byte preserved event-specific
offer file (checked against its length and SHA-256 saved before the first send)
and sender input report must still agree on every pending resume,
including one with a cached DONE disposition. Only the current exact final assistant completion or
decline block above advances disposition; the sender report remains ambiguous
in the private record. A missing, wrong, quoted, incomplete or followed marker
does not advance. This is not a retry or a way to waive shard, resource,
private remote, native-session or exit checks. No such observation-only path
exists for an ambiguous exit command.
The saved offer is checked without re-reading a potentially changed native
session; exit still requires a fresh pinned native binding matching the shard.
An ambiguous offer persisted by the installed pre-change version has no saved digest.
For that exact legacy envelope only, reconstruct the pre-change offer text,
compare its complete bytes, then save its length and digest for later resumes.
Missing or partial digest fields on any other payload remain pending.

Record the session and its closeout. Keep project state in the project record.

```json
{
  "event": "copy the assigned event",
  "identity": {"copy": "the complete identity object in the offer"},
  "author": "agent",
  "date": "2026-09-26",
  "session_id": "your real provider-native session ID",
  "harness": "codex",
  "model": "your actual model",
  "working_directory": "/actual/worktree",
  "tmux_window": "session:window",
  "role": "your role",
  "provenance": "agent-authored from named evidence",
  "resources": [{"name": "owned server or lease", "status": "released", "receipt": "verification evidence"}],
  "exact_resume_command": "optional provider-native command; this field is last"
}
```

An empty resources list explicitly claims none remain. A transferred resource
needs `status: "transferred"`, a named `owner`, and a transfer acceptance
`receipt`. Unknown or pending resources block exit. Optional personal thanks
use `personal_thanks` and `thanks_provenance`, separate from controller receipts.
The optional native resume handle is for Ted to return to this agent.
Existing records remain private. Leave earlier fields intact on resume.

Retain every running exec session handle until that call completes or is
deliberately stopped. A yielded output chunk is not a completion receipt. Track
owned child processes, including descendants of shells; a shell exiting after
a stop signal does not establish that its children exited. Stop only processes
whose ownership and identity were verified, then check actual descendants
ended or document an accepted transfer. If a handle or child is still running,
unknown, or orphaned without verified release, keep resource status pending and
do not claim quiescence or submit DONE.

After an observed decline, or a reported DONE or STAY with no shard, the caller writes
the assigned file with `author: "caller"`, honest evidence attribution and
uncertainty, and `caller_authored: "written by <lead> on behalf of the session;
Ted may resume it"`. Record `declined: true` for a decline or
`no_agent_shard: true` for a reported DONE or STAY with no file. The controller records
the missing file before allowing that latter path. Supply the known native
session ID and `exact_resume_command` as the last field. Codex uses
`codex resume <session-id>`; Claude uses `cd <working-directory> && claude
--resume <session-id>` with shell quoting. If the native ID is unknown, record
`unavailable (native session ID unknown)` instead of a runnable command; the
shard and issue can be preserved, but verified retirement stays pending.
Never invent the agent's own-word thanks. A caller may include an actual
quotation only with
`thanks_provenance: "quoted-agent"`. Then invoke
`--resume PRIVATE_STATE --caller-shard` in the same mode. The private push
creates a `Caller-authored` INDEX row; after fresh remote verification, the
controller creates and syncs one dotfiles ditz issue under `retirements` with
the session ID, resume command, and private shard path before requesting exit.
The INDEX row names the deterministic issue ID when the shard is pushed; if
issue sync fails, exit stays pending for a deliberate retry.

The checkout must already have private `origin/master`. Privacy is checked for
every fetch/push URL. GitHub uses authenticated `gh repo view` with an explicit
github.com URL, independent of `GH_HOST`; unknown/public
remotes fail closed. `RETIRE_PRIVATE_CHECK` names an optional trusted site-owned
executable accepting one URL and returning zero only when that URL is verifiably
private (tests use local bare repositories). It is a privacy authority; never
set it to `true`. `RETIRE_REPO` and `RETIRE_SPAWN_SKILL` select alternate private
records and the existing shared skill. The default shared skill is the
sibling spawn-agent in the same resolved checkout; overrides must provide the
matching guarded sender and screen reader. No pane or unsent human text is saved.

Git transactions hold `.git/retirement.lock` (the common directory for
worktrees) around duplicate-session validation and publication; a per-event
lock protects longer orchestration. Shards and receipts are staged under the
event's private `.git/retirements/<event>.publication/` directory, not written
to the shared checkout. The helper creates a disposable detached worktree at
fetched `origin/master`, copies only the event's named paths, regenerates the
bounded INDEX section against that current tree, commits and pushes. A
non-fast-forward push retries from fresh origin at most three times. A failed
push blocks exit and keeps the event's staging files for deliberate resume.
Foreign JSON records are indexed only after a matching receipt claims their
event and path; malformed claimed remote metadata stops without changing the
shared checkout. The recovery procedure for an already drifted shared tree is
in [README.md](../README.md).
Check the event and session against the offer. The helper checks the
validated blob ID at the assigned path in the commit before pushing
each shard or receipt. The waiting entry must still be a regular file on
the fetched master before exit. If it moved or was drained, preserve the
receipt and reconcile with the owner before proceeding.
Confirm the approved remote accepted the push and its freshly fetched
master contains the publication commit. A concurrent advance is fine.
If the helper found the same entry already published, verify the fetched
commit it returned. If the result is uncertain, reconcile the event
before retrying. Keep the receipt tied to that event, commit and path.
Read the session identity from the recorded commit. Publish the receipt
and require an explicit request to leave before sending exit.
Claude `/exit` uses `--literal-exit`; Codex `/exit` uses `--typed-command`.
Both require an empty composer and type the command using the shared bounded
Enter recovery; Claude literal exit permits one Enter, Codex typed command
permits at most two with fresh owned-input evidence. An
ordinary stale draft defers exit without sending exit keys; preserve it and
resume only after deliberate composer reconciliation. Pasted Claude `/exit`
is ordinary text and cannot retire a harness.

Ruling RETIRE-FIX-R1 requires two independent exit receipts. Linux `/proc`
must show that the pinned agent, recorded native cores, and pane root have
ended. A missing PID or the same process in a zombie state establishes end.
A reused PID, changed boot ID, or unreadable start identity leaves exit pending.
The same retained dead pane must show a fresh harness-native notice naming the
exact UUID in the immutable verified shard.

The controller records the live root's PID, start time and boot ID with the
pane ID, socket and tmux server identity. Just before asking for exit, it opens
the original Linux slave PTY while that live identity matches. A
transaction-owned helper holds the descriptor across controller invocations
without reading or writing terminal data. Linux keeps that tty number allocated
while the helper holds it, so a respawn in the same pane gets a different tty.
Before and after capture, verification requires the same server and pane, the
original tty with its holder still alive, and `pane_dead=1`. This works when
tmux omits `pane_pid` after death. A live wrapper shell leaves exit pending.
The helper releases the descriptor after publication, a proven send deferral,
or loss of the state, pane, tty or server. It also releases the descriptor if
the controller exits before recording an exit attempt. It probes tmux at
five-second intervals, stops after three consecutive probe failures, and
expires 40 minutes after startup. That covers the maximum 30-minute exit
wait plus time for exit transport and publication.

Codex's notice block is
`Token usage: ...`, `To continue this session, run:`, then `codex resume UUID`.
Claude's block is `Resume this session with:` then `claude --resume UUID`
or `claude --model MODEL --resume UUID`. The explicit-model form uses a
single bare model selector of ASCII letters, digits and hyphens, beginning
with a letter or digit and distinct from a UUID. Count plain notices from
the unstyled capture and dim model notices from the styled capture. Either
form can independently establish freshness by increasing its own count.
For the model form, the newest match must be the final notice, followed
by tmux's status-0 dead-pane row for that pane's recorded exit. A narrow
pane can clip the row at the pane width. Claude must have been the pinned
pane root. The dead metadata must come from the anchored pane, and any
reported dead-pane PID must match the pinned root. A failed metadata
read leaves the model notice unverified.
A custom dead-pane format or a post-exit resize leaves the explicit-model lane
pending if the captured row differs from tmux's default row at the current width.
`Shutting down...` is optional. Before requesting exit, save the two counts
without terminal text. A legacy `before` count is the plain baseline. A
legacy model notice can use a zero baseline only when the controller supplies
`--attest-single-harness-pane` on that resume under the recovery procedure.
The private attestation record is history. If the Claude styled capture
fails before exit input, the baseline is incomplete and the controller
withholds input.
After the request, the plain path can still verify independently and the
model path requires a successful styled capture. A submitted command
receipt or an ambiguous attempt with actual input and a positive Enter count
is required; typed characters and proven no-input deferrals cannot retire.
Resume rereads the pinned pane and requires a greater count for the accepted
form. The controller verifies original process end and native session
binding separately from the pane text.

This check guards against lifecycle mistakes such as a wrong session, stale
or quoted text, a process that is still live, or a pane that changed hands.
The terminal is an unauthenticated channel for both Claude notice forms and
for Codex. A process with terminal access can deliberately render the cells
of a native notice and then end itself. Authenticating the writer is outside
this check's threat model. The harness-provided witness is tracked separately
as `retire-authenticated-exit-witness-20261128`.

A privileged temporary remount of the tmux server's `/dev/pts` is also outside
this threat model. A pane can respawn on the same tty number in another devpts
filesystem, then the original mount can be restored before verification.
This limit is tracked in `retire-authenticated-exit-witness-20261128`.

Before the exit request, an older transaction with neither a pane anchor nor
a tty hold can record a live anchor when the pinned harness also identifies
the pane root by PID, start time and boot ID. Once an exit is recorded, an
older transaction without an anchor or hold can use the original proof if the
retained dead pane reports the pinned root PID. A
missing PID, incomplete or expired tty proof, or collected pane leaves the
receipt pending. Preserve the verified shard, pending receipt, and private
state for controller follow-up.

A failed resume of a locally retired state does not republish or downgrade its
historical remote receipt. Current failure audits remain unconfirmed until the
current process/notice pair verifies; loaded or forged retired status is never
new publication authority. Historical accepted evidence and current pending
reverification are distinct.
An old notice, wrong UUID, bare resume command, absent pane or ended process
alone cannot establish retirement. Unsupported layouts and unknown caller
session IDs preserve the record pending exit verification. If the original
ended before any exit request, leave pending without sending into its shell.

Before offering retirement, the controller observes the pinned peer through
the canonical `skills/_shared/native/session_binding.py` and puts its verified provider-native
session UUID in the offer beside the assigned shard path. The retiring agent
copies that exact ID into the shard; it does not find a helper or rediscover
its session. The controller rechecks the pinned peer just before sending the
offer, before requesting exit, and again just before exit input. Codex uses
the canonical bounded `codex_status.py` reader on the pinned native core (or
original process): a unique writable CLI rollout descriptor, its first native
session metadata, and descriptor inode/device checks, with pinned `CODEX_HOME`.
Require `state: observed` and the same session UUID at each action boundary.
Only a Codex session running in its own process can be bound. A TUI attached to
the shared app-server daemon (what plain `codex` and `codex resume` do while the
daemon runs; some options happen to force a private process, only `--no-daemon`
guarantees one) holds no rollout descriptor: the daemon
writes every attached thread, and nothing the process exposes says which one is
its own. The reader reports `ambiguous_or_missing_live_rollout`, and retirement
stays pending. Such a client's `/exit` prints `To reconnect, run:` and leaves the
thread loaded in the daemon, so it is not an exit either. Launch and resume
lanes with `--no-daemon` where the CLI offers it; `spawn-agent` passes it when
the binary's own help lists it. An older CLI without the flag launches without
it, and nothing here shows such a session runs in its own process: if the
reader cannot bind it, retirement stays pending.
If the reader or binding is unavailable, report the blocker; do not search all
of home or `/nix/store` or infer a session from cwd, environment or newest rollout.
Claude reads only `current.<pid>` from pinned `CLAUDE_CONFIG_DIR/session-state`
and the installed hook's pinned `HOME/.claude/session-state` contract. Any
present pointer must contain the same UUID, process start ticks and boot ID;
missing, stale, malformed or conflicting bindings leave retirement pending before
exit input. No inherited environment UUID, newest-file search, cwd or timestamp
inference establishes attribution. The actor is rechecked around lookup and
again immediately before the sender call. Claude's pointer is asynchronous:
it reflects the last PreToolUse hook update. A `/clear` or `/resume` after DONE
without a later tool call can leave the old pointer, even before the sender's
readiness interval. Neither that window nor a switch during readiness can be
atomically excluded; an old pointer may leave a preserved record pending after
exit because the new native notice names a different session. The installed
capture hook and canonical Codex reader are prerequisites, not inferred IDs.
Exit notice capture joins wrapped rows and reads retained full scrollback;
history eviction or unsupported native layouts still leave completion pending.

Recognized Node wrappers and native children are one logical harness; both must
end. A replacement actor blocks completion. Nothing kills a process. Resumes
confirm commit reachability and the matching receipt before exit.
Investigate missing or conflicting entries before acting.
History discovery owns only `<32-lowercase-hex-event>.json` state filenames
in the private retirement directory. Other JSON names, including independent
publication receipts, are left untouched and do not block a new offer.
Malformed event state records stop with their bytes preserved for operator
reconciliation.
After a failed commit or receipt check, failure handling only
records the private attempt audit; it does not publish a new
receipt from cached state. Repeated resumes preserve the rejected evidence
until the operator reconciles it deliberately.
The ledger preserves the existing publication and exit status names.
An older combined transaction can finish observing an already submitted
exit with ordinary `--resume`. Other legacy actions require reconciliation.
Never replay a launch or send new input from that transaction.
Its index preserves all steward-owned legacy metadata outside the bounded
generated section. A legacy filename matching the same session ID prefix
(eight characters or more) blocks another shard until deliberate reconciliation.

Waits are bounded: `--wait` defaults to 300 seconds (maximum 1800), model-result
polling `--poll` defaults to 60 seconds (maximum 90); tests may shorten polling.
Use `--wait 1200` for a retirement that needs 10–20 minutes. If the observation
budget ends, continue with the same mode and target using
`scripts/retire.sh %PANE --resume PRIVATE_STATE --wait 1200`; a delivered offer is never resent.
Process exit has a separate fast poll. The shared sender has its own bounded
waits. Exit may end the harness before a sender receipt; the original process
end and fresh same-session native notice remain mandatory. Offer acceptance
and DONE remain separate. There is no ambiguous-send override or manual
relay in this script.

Screen markers are heuristics, not atomic human exclusion or cryptographic
actor attribution. An assistant/user deliberately spoofing another actor's
terminal framing can be ambiguous. Schema validation checks fields and resource
receipts. Check the work evidence before release.
Observation uses spawn-agent's public `read_response_rows(pane, socket)` for
Codex and `read_response_frame(pane, socket)` for Claude. Both APIs use the
same capture and composer classifier. The frame API also carries the Claude
prompt row and visible styling for the second-read comparison.
Disposition excludes archived redraws and the live composer. Keep the final
marker visible until the controller records the choice. For an ambiguous
offer, every resume before the publication receipt rechecks the exact
preserved offer and current final marker, even after a recorded DONE,
STAY or DECLINED. A delivered offer may use its recorded disposition to finish
publication. A saved choice alone cannot authorize exit on resume.
The socket is pinned in private state and reused for observation and transport;
server failure is not evidence that the pane disappeared. Recognized
`codex mcp-server` and exact Nix `codex-desktop` `app-server --listen stdio://`
support processes are excluded from harness identity, but their resources
still require shard receipts. Their process records remain in descendant
traversal so a nested interactive CLI cannot disappear with its parent.
Other `codex app-server` shapes and additional harness
invocations remain a safe deferral pending operator reconciliation.
Follow-up `retire-agent-helper-identification` tracks richer auxiliary-command
classification; do not weaken identity checks to bypass that deferral.
The npm `node …/codex.js mcp-server` shape also remains a safe helper-identity
deferral. `retire-agent-commit-ownership-recovery` tracks crashes between Git
commit and its ownership audit: reconcile an orphaned commit deliberately,
never infer ownership from its subject. `retire-agent-concurrent-lock-budget`
tracks the bounded Git-lock wait; busy transactions require a deliberate
resume rather than an overlapping publication attempt.

Each event also has an append-only private `<event>.jsonl` attempt ledger in
the Git common directory: target/pane, event marker, transport exit and receipt
type, completion disposition, verified shard path and original process exit.
It contains no payload or pane text; exact outgoing payloads remain separate.

The native rehearsal defaults to both harnesses; `--harness claude` or `codex`
allows independent diagnosis without claiming the combined gate. The cwd must
be a clean exclusively owned Git toplevel, have no remotes, and use a different
Git common directory from source. Owned cwd checks include ignored files and
refs. Source/shared hashes and dirty states record source fidelity, not global
containment. Agents retain normal host access. The published Claude `--trust`
launcher persists authorization for this exact disposable directory; retain
and document that grant rather than racing unrelated trust-store entries.

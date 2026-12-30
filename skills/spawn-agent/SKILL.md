---
name: spawn-agent
description: Spawn AI agents in steerable tmux windows for parallel or long-running work, including transcript-preserving Codex session forks with step-scoped compaction and structured final-recap handoffs. Use to spawn interactive agents, steer running tmux agents, or fork a Codex session for a separate step.
allowed-tools: Bash(~/.claude/skills/spawn-agent/scripts/*)
---

# spawn-agent

Launch interactive agents and send live messages through the shared tmux
interface. Use actual message text; files may carry large prompts or optional
supporting reports. Agents can receive steering between tool calls without
waiting for their turn to finish.

## Launch

1. Run `scripts/tmux-info.sh` from this skill to confirm the socket and targets.
   Read the [shared configuration](../_shared/configuration.md) for tmux and Codex defaults.
   Scripts prefer `$TMUX` only when its socket exists and the server answers a
   short probe; an unresponsive server falls through to the generic override
   and shared configuration. Per-call `SPAWN_TMUX_LABEL` or
   `SPAWN_TMUX_SOCKET` pins take precedence over the active server.
2. Use `scripts/agent-spawn.sh SESSION:WINDOW AGENT DIRECTORY [PROMPT]`.
   `AGENT` is `claude`, `codex`, or `agy`. For larger prompts pass
   `--prompt-file FILE`; the launcher preserves caller files.
3. Report the window, pane and socket. A successful task send confirms a new
   application receipt. If delivery fails, the child remains running: inspect
   the reported pane and reason before retrying; never blindly spawn again.

```bash
~/.claude/skills/spawn-agent/scripts/agent-spawn.sh \
  chaos:review codex ./project 'Review the auth module.'
~/.claude/skills/spawn-agent/scripts/agent-spawn.sh \
  chaos:review claude ./project --prompt-file /tmp/review-prompt
# Interactive start without a task is supported for every harness.
~/.claude/skills/spawn-agent/scripts/agent-spawn.sh chaos:helper agy ./project
```

All three launchers accept `--model MODEL`. For agy, choose a native ID from
`agy models`. On a tasked launch the sender checks the advertised model and
effort against the live footer before releasing the prompt. This selects the
model for the main response. In agy 1.5.26, native chat-title generation also
sent the prompt to Gemini Flash Lite. Interactive transport receipts cover
message delivery. They do not measure total model usage or billing.
Codex also accepts `--codex-bin EXECUTABLE`, or environment
`SPAWN_CODEX_MODEL` / `SPAWN_CODEX_BIN`. Its startup update check is suppressed
for that process only. Codex launches use `--no-alt-screen` to preserve tmux
scrollback for receipts longer than the visible pane. Existing alternate-screen
sessions can accept a message yet hide its receipt; ambiguity never permits replay.
Claude `--trust` grants directory trust before launch;
read [Claude trust](references/claude-trust.md) when using it or diagnosing a
trust modal. Never answer a modal with a task's Enter.

### Named lane dispatch

Give each named operational lead, implementer or expressly requested audit
lane a named, interactive tmux window of its own. Use `scripts/tmux-info.sh`
to identify the project session. For ordinary dispatch, use its existing
session name in `SESSION:WINDOW` and choose a new window name. Create a tmux
session only when the request explicitly calls for a separate session or
the project has no existing session.

For example, with the `project` session already running, launch a new
`api-impl` window with the assigned worktree, requested model and brief.

```bash
scripts/agent-spawn.sh project:api-impl codex ./api-impl --model MODEL \
  --prompt-file /path/to/brief
```

Verify that the live pane is in the chosen session and new window on the
selected socket. A different session or window is an identity mismatch.
Match the live provider, selected model and worktree to the assignment.
Track that identity evidence separately from the task's transport receipt.

Use identity-first for a model or provider change, an explicit request
or when a combined call cannot establish identity. Before changing owners,
follow “Work handoff” in the Orgs `doctrine/ROLES.md`. Confirm
that the launcher supports the target and that the sender can verify a
fresh receipt. Prepare the brief from the project record and role guidance.

**Combined.** For ordinary lanes, supply the brief in the launch as prompt
text or with `--prompt-file` when you can establish both identity and
delivery. Confirm the live identity for the returned pane and a fresh
submitted or queued receipt before reporting successful dispatch. If
identity is unverified or mismatched, report the assignment as unfulfilled
and state the observed delivery outcome separately, even if the task has a
receipt. Preserve the child and alert the accountable lead promptly to
decide whether to steer or stop it.

#### Identity-first

For a model or provider change, confirm the responsible CTO authorized it.
Under the November 2, 2026 ruling on `orgs-cto-self-migration-approver`, a CTO
decides its own move when remaining quota requires it and records why in
the lane record. That ruling covers quota only. For other changes to the
CTO's own assignment, follow the authority granted for the assignment.
Refer any unresolved authority question to the delegating owner.
Record the target provider and model. The provider or normalized model
selection must change. For the same provider, stop if the outgoing
selection is unknown. A family selector matches any version in the family.
Two distinct versioned selectors differ. Refer a tier mismatch to the CTO
before briefing. Resolve uncertain delivery before reassigning work.

1. Resolve the selected server to an absolute socket path. On a running
   server, run the tmux command selected by `scripts/tmux-info.sh` with
   `display-message -p '#{socket_path}'`. Pin that socket with
   `SPAWN_TMUX_SOCKET` for the launcher and sender and use
   `tmux -S "$socket"` for direct inspection. If there is no server for an
   authorized new session, select an explicit absolute socket path first.
2. Choose a fresh window name. Check the intended session by exact name
   with `tmux -S "$socket" list-windows -t "=$session" -F '#{window_name}'`
   and verify the name is absent before launch. To create a session on a
   running server, confirm its exact name is absent in the session inventory.
   If the inventory cannot establish the precondition, report the blocker.
   Launch without a brief using
   `SPAWN_TMUX_SOCKET="$socket" scripts/agent-spawn.sh "$session:$window" "$agent" "$worktree" --model "$model"`.
3. The unbriefed launcher prints the window and directory. Resolve the pane
   from tmux on the pinned socket. List the exact session's windows with
   `list-windows -t "=$session" -F '#{window_id} #{window_name}'`. Require
   exactly one match for the window name, then use
   `list-panes -t "$window_id" -F '#{pane_id}'` with that `@WINDOW_ID`.
   Require one pane and verify it is live and matches the requested
   provider, model and worktree. If identity mismatches or remains
   unverifiable, withhold the brief, report the blocker and alert the
   accountable lead. Record the brief as withheld and preserve any child.
4. Send the exact brief file at `"$brief"` on the same socket with
   `SPAWN_TMUX_SOCKET="$socket" scripts/tmux-message.sh send "$pane_id" --prompt-file "$brief"`
   and verify a fresh receipt.

If the requested launch is blocked, report the blocker. If a child exists
and a brief attempt has no fresh receipt, report the child with delivery
unconfirmed. Preserve and inspect any existing child in its window before
further action. Keep the original attempt for inspection without replaying
the task or launching a duplicate. Use the receipt from the actual brief.
Keep the window available for independent inspection and steering.

The same-provider council seat follows its native council route. The
assigning lead or operator can explicitly authorize a bounded internal helper
whose result attests only to its assigned task. Use the interactive route
above for named lanes and package ownership.

## Send and read

Use `tmux-message` for running-agent messages and pane reads. The installed
command prefixes ordinary agent text with `[msg ID | once]`.
When receiving that header, check the ID before acting. If you have
already seen it, acknowledge the original and do not repeat the task.
For a repeat of a consequential action, check the work record first.

```bash
tmux-message send chaos:review 'Please prioritize the failing test.'
tmux-message send chaos:review --prompt-file "$brief"
tmux-message read chaos:review
tmux-message send chaos:review --typed-command /compact
```

Keep the returned `message_id`. For an unconfirmed identified send only,
`tmux-message send TARGET --retry-id ID --prompt-file "$brief"` takes the
same original bytes. It checks for an earlier receipt before any new input.
After a possible Enter it only checks for confirmation. A queue can hide a
message before the transcript shows it. New input requires either a deferral
before paste or an independently removed draft with zero Enter attempts and
a bound transcript showing no delivery. Never use a pending file as a brief.
An unresolved paste still blocks new input. Commands never use message IDs.

The low-level `scripts/tmux-message.sh send` keeps byte-exact controller
traffic. Pass `--identify` there for the same behavior as the installed
command. Identified sends use at most one Enter and wait up to 60 seconds
for the lock and a clear composer, including the eight-second stability
window. Use `--max-wait` to change that budget. A submitted or queued
receipt proves acceptance only. Busy agent output can continue.

An unchanged draft, including a command-shaped draft or collapsed paste
marker, defers as `existing-input`. The sender leaves draft bytes and
cursor alone. A Claude `[Image #N]` placeholder defers as
`image-placeholder`. Known dialogs return `modal`. An unfamiliar layout
defers without paste or Enter. Claude's idle suggestion probe preserves
actual text, and its measured literal-exit route keeps its existing checks.
One pane lock serializes cooperating senders. Human typing can occur between
observations.

Use `--typed-command` for literal slash commands such as `/compact` and
`/status`. The option accepts one single-line slash command with optional
arguments and requires an empty composer. Retirement uses the documented
`--literal-exit` option for Claude and `--typed-command` for Codex.

Results are JSON. Exit 0 is `status=delivered` with a `submitted`,
`queued`, or `command` receipt. Exit 2 is deferred before outgoing input.
Exit 3 is ambiguous after outgoing input may have occurred. Failure reports
include `reason`, `pending_file`, `pane` when resolved, and `needs_review`.
`submit_not_attempted=true` records that the sender made zero Enter
attempts after ordinary paste. Receiver state requires independent evidence.

Run `tmux-message unresolved` to discover owner-only records of possible
stranded pastes, including crashes with unknown Enter state. A live receiver
with an unresolved attempt defers with `blocking_attempt_id`. A known
positive-Enter timeout follows the existing ambiguous pending-file path and
has no unresolved gate. After checking the matching attempt independently,
run `tmux-message resolve ATTEMPT_ID --disposition DISPOSITION`. Resolution
records the operator's finding and removes the stored payload without sending
pane input. See [transport details](references/tmux-messaging.md) for
dispositions and the record location. Pending files never authorize replay.

For a future attempt explicitly selected for structural diagnosis, `send` accepts
`--diagnostic-file ABSOLUTE_NEW_PATH`. It records bounded, redacted composer
structure from that invocation's existing samples only. The parent directory
must exist, be owned by the caller, have mode 0700, and contain no symlink in
its path; the new file is mode 0600. The option is off by default and never
changes paste, Enter, receipt, or recovery behavior. The artifact is private
layout metadata, not an anonymous transcript; the caller owns its retention.
Do not treat a diagnostic from a later send as evidence of an earlier ambiguous
attempt. See [transport details](references/tmux-messaging.md) for fields and
failure behavior.
On a changed-footer Codex pane, a bold `›` row followed by a blank row and
indented text may be an archived unsent composer. It is not a delivery receipt.
`receipt-timeout` after an attempted paste means the message may have been
submitted; inspect the pane and do not repaste the pending file.
Claude can display a queued user row as a flush-left `❯` message followed by
`ctrl+x ctrl+s to send now`, above a busy spinner and its live composer. A
screen capture alone cannot establish that this row came from Claude rather
than a transcript copy. The sender therefore leaves this shape ambiguous.
The empty-composer hint `Press up to edit queued messages` and background-task
rows alone do not prove receipt. This measured frame can return
`mixed-input-after-paste` after one Enter. Inspect promptly: Claude may redraw
with little scrollback. Mark `delivered` only with independent new receipt
evidence, such as a later submitted `❯` row without the send-now hint or a
recognized `Messages to be submitted` block. An agent response attributable
to the exact message supports `acknowledged (transport ambiguous)`, and may
show task completion, but does not verify the sender's transport result. If
neither exists, leave delivery unconfirmed and preserve the pending payload.
Use the identified repeat path above only with the original task and its ID.

The scoped parser suite runs with
`nix develop --command bazel test //skills/spawn-agent:tmux_message_test`.

For `needs_review=true`, read the pane and inspect the reported stage.
Identify the draft by its content and the matching attempt. The recorded
sender pane comes from `TMUX_PANE` and may be inherited from another shell.
Never use it as proof of who owns the paste. If a new
receipt is visible, record acceptance and resolve the attempt when it has an ID. If this attempt's paste is still in the
input, the operator permits deliberate Enter-only recovery based on sufficient evidence
including its collapsed paste marker. Preserve unrelated/mixed drafts and
modals. Never manually repaste an ambiguous attempt. Return to other useful work when
human typing is the blocker; a model call is unnecessary for that case.

`read` shows 200 history rows plus the visible pane. No agent implementation,
transcript, native queue API, process registry or daemon is needed. For agy, use plain text whose lines fit the pane, including short multiline
tasks with nonempty lines in an idle pane. Busy and queued panes accept single-line tasks. A final file newline is allowed. Agy delivery requires a recognized
native composer, the exact draft, one Enter, and a fresh styled submitted or
queued row. Trust screens, onboarding, unrecognized themes, collapsed pastes
and hidden receipts can require operator attention. An ambiguous attempt
stays journaled and must not be replayed. If an identical task is still
visibly queued, the sender defers before paste. Once submitted, a repeated
task needs an additional receipt visible alongside the earlier copies at the same pane size. If an earlier matching submission is already off screen, the sender defers before paste.
Read [transport details](references/tmux-messaging.md) for options, evidence
limits and extending screen recognition. The old `claude-send.sh` entrypoint
retains its legacy transport-only behavior; use `tmux-message` for confirmation.

## Fork and completion

For `codex --fork-session UUID`, read [Codex forks](references/codex-forks.md).
It preserves inherited context and optionally compacts it for one step. The
launcher sends both `/compact` and the assignment through `tmux-message`.
Fork ancestry and optional structured completion watching remain Codex-specific
helpers; they are not prerequisites for sending live messages.

Use a unique final-recap marker to distinguish completion from acceptance.
`codex-jsonl-watch.py recap` is an optional structured completion watcher for a
known Codex fork. Live steering and receipt checks use tmux. Do not wait for an
idle hook or final response before delivering a message to an empty composer.

## Other helpers

- `tmux-info.sh`: socket and target inventory.
- `claude-spawn.sh`: interactive Claude launch with resume/CLI arguments;
  use `tmux-message` afterward to send a task.
- `claude-trust-dir.sh`: inspect/grant workspace trust and verify trust behavior.
- `codex-rollout-path.sh`: optional fork preparation and completion metadata.
- [Reusable tools](references/reusable-tools.md): surrounding orchestration.

Claude retirement exits use `tmux-message send %PANE --literal-exit /exit` only
after verified private publication and an explicit request to leave. This types the slash command literally and
permits one Enter, then verifies a fresh shell resume notice. Process exit
remains a separate lifecycle receipt. Read the messaging reference for limits.

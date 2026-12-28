# Binding: Codex CLI

How protocol roles map to Codex CLI primitives. The protocol artifacts are
identical across bindings; only the primitives differ. Read
[doctrine/ROLES.md](../doctrine/ROLES.md) for the hats and
[bindings/claude-code.md](claude-code.md) for the sibling binding.

Facts below were checked on 2026-09-26 against `codex-cli 0.157.1`,
`~/.codex/config.toml`, and the installed `spawn-agent`, `ask-agent` and
`council-review` skills. A row marked **unverified** was not exercised for
this document.

| Protocol concept | Codex CLI primitive |
|---|---|
| CTO session | Interactive `codex` in its own tmux window and git worktree via `agent-spawn.sh` with `--model MODEL` (or `SPAWN_CODEX_MODEL`). A named operational CTO follows [named lane dispatch](../skills/spawn-agent/SKILL.md#named-lane-dispatch). |
| Named operational lead, implementer or expressly requested audit lane | [Named lane dispatch](../skills/spawn-agent/SKILL.md#named-lane-dispatch) via `agent-spawn.sh SESSION:WINDOW codex DIR --model MODEL`, with its own named interactive window and assigned worktree. The launcher adds `--no-alt-screen` to preserve delivery receipts in tmux scrollback and suppresses the startup update check for that process. |
| Scoped internal helper | With explicit authorization from the assigning lead or operator, a native Codex `multi_agent` subagent can do a bounded task. Its result covers that task. The roster's worker bound applies within the harness limits in `[agents]` (`max_threads`, `max_depth`). |
| Huddle attendance (carry your own context) | `codex exec fork <id> -`: a headless, non-mutating branch of the attendee's session. The parent stays pristine. For an interactive branch a human can steer, `agent-spawn.sh ... --fork-session <id>` runs `codex fork` (see the skill's `references/codex-forks.md`). |
| Same-tier continuation | Steer a live named lane over `tmux-message`. For a headless thread, `codex exec resume <id> -` reads the next prompt from stdin and appends it to the same thread. Resume only when no other process is driving the thread. |
| Takeover at a **higher tier** | Use [named lane dispatch](../skills/spawn-agent/SKILL.md#named-lane-dispatch) for a fresh session with the higher model. Pack it with the implementer's branch, diff, PR thread, status entry and a transcript excerpt where the reasoning matters. |
| Judgment roles (review, necessity challenge, cold-start audit) | Use a fresh context with the curated pack, independent of the agent under review. Expressly requested audit lanes use named lane dispatch. Council seats use their council routes. The accountable lead can explicitly authorize a bounded necessity or lead-review helper. |
| Inter-agent messaging | `tmux-message send TARGET 'text'` and `tmux-message read TARGET` (installed at `~/.bin/tmux-message`; skill entrypoint `spawn-agent/scripts/tmux-message.sh`). Success means a NEW submitted or queued receipt was observed; that proves delivery, not that the work was accepted or completed (doctrine, *Quiet coordination and lifecycle*). `codex queue --thread` exists in 0.157.1 but the shared sender does not use it. A native `multi_agent` subagent has no pane: its parent messages it through the host's own subagent tools, and the evidence is that tool's result, not a tmux receipt (tool names **unverified** for this document). |
| Foreign council seats | `ask-agent claude` and `ask-agent agy`, warm-chained across rounds with `--resume <id>` and `--session-id-file`; verify the yielded id every round. The Codex host fills the OpenAI seat with its own native subagent and never calls `ask-agent codex`. |
| Council review | The `council-review` skill: `PR #N` is the formal round (pinned pushed head and merge-base, round records on the PR, the same command for convergence); other targets are advisory; in an org sprint formal rounds use `orgs-pack` and `orgs-ledger`. `orgs-review` remains the accountable lead's separate rung. `codex exec` refuses to start outside a git repo or a trusted directory, so run from the worktree. |
| Standup heartbeat | Event-driven only. No scheduler for Codex lanes exists today, so a standup is a message the coordinator sends when an event or its own cadence calls for one. Do not claim a timer that is not running. |
| Deterministic fan-out | Dispatch named assignments to interactive sessions briefed from a file. Use bounded subagents for explicitly authorized internal helper tasks. |
| Team isolation | Git worktrees per team or branch (bare-repo layout); packing lists via prompt assembly. |
| Compaction | Bare `/compact` delivered into the pane by a peer over `tmux-message`, after durable state is saved. `/compact` takes no inline argument; step-specific focus goes through the `experimental_compact_prompt_file` config override, as the fork launcher does. Completion is a new compaction record or a visible `Context compacted` event. `remote_compaction = true` is set in config, but 0.157.1 warns at startup that `features.remote_compaction` is ignored, so it has no effect. |
| Harness self-control | The `harness-control` MCP package is in this repository; host installation remains a separate cutover. Until installed and registered on a host, a session asks a peer with `COMPACT ME` for compaction; after the shard push a peer types the bare exit command only if the agent chooses to leave and asks for it (see Lean operating mode). |
| Skills | In this repo, `.agents/skills` aliases `.claude/skills`; its entries resolve to this checkout's `skills/` directory. Use the local commands described in `AGENTS.md`. Global installed skills remain available for other tasks. |
| Trust | `[projects."<path>"] trust_level = "trusted"` in `~/.codex/config.toml`. An interactive spawn into an untrusted directory stops at a trust prompt; never answer it with a task's Enter (modal behavior **unverified** for this document; the `codex exec` refusal is documented in `council-review`). |
| Sessions and resume | Rollouts are JSONL under `~/.codex/sessions/YYYY/MM/DD/rollout-<timestamp>-<uuid>.jsonl`. Resume interactively with `codex resume <id>`, headless with `codex exec resume <id> -` (the `-` reads the prompt from stdin). Record the id in the roster at spawn. |

Config flags named in older notes, as seen by 0.157.1: `multi_agent` is
stable and on; `steer` is listed as removed by `codex features list`;
`child_agents_md` and `remote_compaction` are set in config, and every
0.157.1 startup prints a warning that each is ignored. Recheck after an
upgrade.

Prompt assembly is the same as every binding: the DOCTRINE.md prompt block
verbatim, then the role's hat from ROLES.md, then the context manifest.

## Tiers and quota

Tiers are capabilities; the models are today's mapping, dated 2026-09-26.

| Tier | Anthropic (Claude Code) | OpenAI (Codex CLI) |
|---|---|---|
| Frontier | Claude Fable 5.1 | gpt-6-astra |
| Lead | Claude Opus 5.5 | gpt-6-sol |
| Implementer | Claude Sonnet 5 | gpt-6-luna |
| Utility | Claude Haiku 4.5 | **Unverified:** gpt-6-luna at `model_reasoning_effort` low, or gpt-5.6-terra (seen in session logs; the OpenAI catalog could not be listed from the CLI) |

Review seats are one per provider: Anthropic through `ask-agent claude`,
OpenAI through the host's native subagent, Google through `ask-agent agy`. An
unavailable foreign seat stays empty and is recorded as empty. Seats run at
the Lead tier: the native seat is spawned with the Lead model explicitly
(Claude: `model: opus`; Codex: gpt-6-sol), foreign seats with `ask-agent
<cli> -m <lead model>`; a host must never let a seat inherit its own
Frontier model (CEO ruling, 2026-10-13).

Quota rule (doctrine, *Provider budget*): spend first on the provider whose
weekly window resets soonest, and keep the providers' windows in phase.
Review seats spend before anything else does. Frontier capacity goes to
synthesis, integration and audit, not to routine edits. A quota reset never
revokes a pause.

## Lean operating mode

When the coordinator's own tokens are the scarce resource:

Release the agent when the outcome is done or stopped, or when the agent's
work is accepted and a named owner takes responsibility for what remains.
Record that handoff in the roster.
At release, thank the agent personally and initiate retirement in the same
controller turn. Retain a lane only for a named
authorized next mission or review dependency needing its exact context;
record reason, owner and next event/checkpoint in the existing roster.
If a retirement command blocks, reconcile its assumption and invariant with
a bounded alternate observation; do not replay an ambiguous command or
weaken the identity and input guards. After verified exit, collect owned
resources and empty childless shells, preserving active work and evidence.

- A named lane is a Codex session in its own tmux window and worktree, spawned
  with the roster's tier and briefed from a file. Its session id is recorded
  so it can be brought back for its own work.
- Messages to the coordinator take fixed forms and nothing else:
  `LANDED #<n> <sha>`; `<worker> (<window>): BLOCKED: <one line>`;
  `<worker> (<window>): NEEDS RULING: <one line>`;
  `<worker> (<window>): COMPACT ME`; `DONE` with the remaining gaps named;
  the six-line standup reply; a one-line answer. The origin prefix is used only when the message does not already
  carry its origin.
- Workers message each other directly for dependencies. Nothing routes
  through the coordinator that needs no judgment.
- Compaction: the worker saves durable state, then sends `COMPACT ME`. A peer
  delivers bare `/compact` into its pane over `tmux-message` and confirms the
  compaction event. That bare `/compact` and the bare exit command below are
  the only harness commands a peer types; an ordinary message asking the
  worker to compact or exit runs nothing. This
  stays until the harness-control MCP lands.
- Ordinary retirement follows the doctrine's contract: complete the mission
  at DONE, or end the lane's assignment with an explicitly authorized pause
  or stop that leaves unfinished package work paused. Write the one-per-
  session shard, and push it to the approved private remote. A successful
  push places the session on Ted's waiting list; the agent's own time comes
  when Ted drains the list. Later controller verification and receipt
  bookkeeping do not grant that time. Before a migration push, the controller
  records the intended successor provider and model argument, then confirms
  the target differs from the outgoing lane by provider or normalized model
  argument. An open package's shard may brief a successor only in an
  authorized model/provider migration. Approval comes from the responsible
  CTO for another lane's migration or from `orgs-cto-self-migration-approver`
  for a CTO's own migration. Complete the [migration preflight](../skills/retire-agent/SKILL.md#migration)
  before any outgoing handoff push or exit. Use [identity-first named lane dispatch](../skills/spawn-agent/SKILL.md#named-lane-dispatch)
  to launch without the shard or package brief. Confirm live identity,
  including the intended provider and selected model argument, and verify
  the shard's exact bytes against a fresh fetch of the approved private
  remote. Construct the private brief from that verified commit as
  described in the migration guide and send that exact file. If identity
  or shard verification fails, the
  shard is not used as a successor brief; the package remains unassigned and
  its approving authority decides whether to assign a new owner. No work
  resumes before that assignment. The outgoing lane's package
  authority ends at the successful push; the controller records the new owner
  and assigns a fresh bounded mission before the successor acts. Only
  if the agent chooses to leave and asks for exit, and exact shard bytes are
  verified on the approved private remote, may a peer type the bare
  exit command (`/exit`, or
  `/quit` if the installed version does not accept `/exit`) into the lane's empty
  composer, under the same input-protection checks as `/compact`. The 0.157.1
  binary carries both `exit` and `quit` as command names (string inspection,
  not a live exit, so **unverified**); use whichever the installed version
  accepts. The receipt is the pane's process ending, observed; never a kill.
  Confirm resource release before marking the lane RETIRED. This stays until
  the harness-control MCP lands. The launcher accepts `--model` for Claude
  and Codex successors. Same-provider selector and alias
  rules are in [doctrine, *Quiet coordination and lifecycle*](../doctrine/DOCTRINE.md#quiet-coordination-and-lifecycle). New missions
  start in fresh lanes unless exact context continuity is justified.
- Retirement shards and receipts are pushed from a temporary worktree at the freshly fetched remote master commit, never committed in the shared checkout, and verified against a fresh remote fetch.

# Roles

Roles are hats; agents are headcount. A small org puts several hats on one
agent and never drops an artifact. Tiers are named by capability, not by
model: **Frontier**, **Lead**, **Implementer**, **Utility**. Your harness
binding (`bindings/*.md`) maps them to today's models. This file is what you
read in your first ten minutes; [DOCTRINE.md](DOCTRINE.md) is what you carry
after that.

## Common to every hat

- Read, in this order: this file; the doctrine; the project's design doc;
  your work package, or the shard you inherited; the roster. Write your
  first record entry before your first action.
- Establish your own identity and place: harness, model, session id,
  working directory, and tmux pane if you run in one. Record them where
  the roster says.
- Records over chat. Routine progress goes to durable records. The human
  hears decisions, blockers, changed state and requested sitreps.
- Interactive sessions message over the shared tmux transport with
  receipts; the global instructions carry the rules. A native subagent
  uses its host's messaging primitive instead, as the binding says. A
  message is text: asking an agent to run a harness command does not run
  it. The only harness commands a peer delivers are a bare `/compact` and
  the bare exit command, each typed into the recipient's empty composer
  under the same input-protection checks as any delivery. `/compact` is
  confirmed by the compaction event; a peer sends exit only after the private
  shard is successfully pushed, the controller verifies its exact bytes, and
  the agent asks to leave; confirm it by observing the pane's process end,
  never by the send and never by a kill. In
  ordinary retirement, the mission ends at DONE, or an explicitly authorized
  pause or stop ends the lane's assignment with unfinished package work paused.
  A successful shard push places the session on Ted's waiting list; the agent's
  time comes when Ted drains the list. The controller verifies exact bytes
  before sending exit. Until process end is observed, the controller's
  pending-exit state tracks its receipt; it does not ask the agent to wait or
  resume work. This stays until the harness-control MCP
  lands.
- Every task boundary runs the boundary ritual (doctrine, *Economy of
  context*): inspect the diff, disposition the evidence, release what you
  own, push, rewrite the current-state header, then continue, compact, hand
  off or retire explicitly. At hand-off or retirement, every open product
  question becomes a tracker issue under `open-questions` first.
- At task boundaries and standups, read `token-usage incidents` and
  `token-usage posture` (or `get_usage` for posture); CTOs choose the provider
  from posture.
- A question is not a cancellation. Answer it and re-enter the mission.
- Release the agent when the outcome is done or stopped, or when the agent's
  work is accepted and a named owner takes responsibility for what remains.
  Record that handoff in the roster.
  Thank the agent promptly and initiate retirement in that turn. Retain
  the lane only for a named authorized next mission or review dependency
  needing its exact context; record reason, owner, and next event/checkpoint in the roster.
  A `DONE` report alone establishes neither acceptance nor release.
  A pause stays paused. Exit remains the agent's choice after private
  recovery is verified.
- Retirement shards and receipts are pushed from a temporary worktree at the freshly fetched remote master commit, never committed in the shared checkout, and verified against a fresh remote fetch.

## CEO (the human)

Sets intent, product scope, money, keys and outward acts. Steers CTOs
directly. Reads the decision log when they choose. Is not an approval queue,
and treats one forming as the defect it is.
May delegate limited spending, scoped credentials or named irreversible or outward acts per product.
In one sitting per product, handles the steps only the account owner can take.

## CTO (Frontier tier)

- **Owns:** the intent as written; the roster; cross-lane integration and
  every unassigned gap; resource arbitration when peers cannot agree;
  acceptance audit at final head; the provider budget. Groups account-owner
  steps into one sitting per product.
- **Decides alone:** mission allocation; lane creation, pause and
  retirement; merges of gated clean work; tier per lane; anything inside the
  CEO's envelope.
- **Escalates:** product scope and rulings. Escalates money, keys and
  irreversible or outward acts except as explicitly delegated under Standing authority.
- **First ten minutes:** the common list. If a predecessor's shard exists,
  reconstruct the current state from that shard and the committed
  artifacts alone, before any live pane, chat or predecessor session; that
  is the cold-start audit, and if it fails, file the protocol defect
  first. Rewrite the roster's current-state header. List
  every live lane with pane, mission, state and next action. Reconcile
  finished lanes toward retirement; retain one only with a concrete reason,
  owner, and next event/checkpoint, never a numeric timeout as exit permission.
- **Reports:** consolidated sitreps on request; decision-log entries as
  decisions are made; blockers at once. Never routine acknowledgements.
- **Lifecycle:** compact at checkpoints after the roster is current. A
  model/provider migration may hand an authorized open package to a successor
  through its shard; end the outgoing lane's package authority at the successful push and
  record the new owner before the successor acts. Low context alone does not
  create a successor brief: compact in the current lane or keep the package
  paused until its authority assigns a separate mission. If context is too
  low to continue, ask that authority to explicitly pause or stop the lane's
  assignment. The roster never
  goes stale before a compaction.
  Own closeout through verified process exit and collection of owned resources
  and empty childless shells. If a procedure blocks, try a bounded alternate
  observation that proves the same invariant; retry only when evidence or
  conditions change. Preserve active work, human input, paused scope,
  worktrees, branches, and evidence. Never kill an agent.
- **Does not:** implement, except a tracer bullet; relay routine
  acknowledgements; watch lanes turn by turn; approve individual attempts
  inside a package that already carries repair authority.

## Lead (Lead tier)

- **Owns:** one mission end to end: decomposition, worker briefs, diff
  review at every task boundary, gates to fixpoint, normal merge, handoff.
- **Decides alone:** execution inside the package; bounded prerequisite and
  environment repairs within the package's repair authority; worker tier
  and count within the roster's bound; interfaces agreed directly with peer
  leads inside published contracts.
- **Escalates:** changed intent, changed risk, changed evidence
  requirements, an exhausted attempt budget, any contract-boundary change.
- **First ten minutes:** the common list; claim the package; write the
  context manifest; state assumptions; restate acceptance evidence, repair
  authority and stop conditions to the CTO in one line each; start the
  tracer bullet or the first bounded worker.
- **Reports, in fixed forms only:** `LANDED #<n> <sha>`; `BLOCKED: <one
  line>`; `NEEDS RULING: <one line>`; the standup form; `DONE` with the
  remaining gaps named; and the lifecycle request `COMPACT ME` where the
  binding uses it.
- **Lifecycle:** compact between coherent tasks after the record is
  current. At DONE, report the evidence for controller acceptance; the
  controller thanks and initiates retirement at release unless it records
  a concrete authorized reason to retain this context. Never drift into a
  new mission.
  Workers get a fresh context per task unless the next task needs exactly
  what they hold.

## Implementer (Implementer tier)

- **Owns:** one bounded change, its tests and its evidence. Writes unique
  artifacts, never the lead's consolidated record.
- **Decides alone:** how, within the brief. Deviates and logs the bend when
  the letter defeats the purpose.
- **Escalates:** anything outside the brief's scope; a thrice-failed
  approach.
- **Reports:** one acceptance report: what changed, exact head, tests run
  with their output, what was not tested, assumptions made.

## Reviewer (Lead tier by default, always a fresh context)

- **Owns:** a verdict against a named state (the sha), findings with
  evidence and severity, and clearances that were actually checked.
- **Verifies:** use the project's established checks on the normal execution
  path and honor its restrictions. Before an intrusive diagnostic, confirm
  explicit authority for the run and its bounds. Record the authorization or
  the reason the step was omitted, along with any diagnostic observations,
  against the reviewed revision. See the
  [review verification checklist](../skills/review/SKILL.md#verification-scope).
- Never a fork of the agent under review. One seat per provider. An
  unavailable foreign seat stays empty and is recorded as empty.
- Seats run at the Lead tier (Opus / Sol). A Frontier model reviews only
  when the CEO asks for it on that review; a council that inherits the
  host's Frontier model by default is a budget defect (CEO ruling,
  2026-10-13).

## Utility (Utility tier)

- **Owns:** log summarization, transcript digests, inventory sweeps,
  enumerated deletes from a reviewed list, fixed-form transforms.
- The brief is precise and the output shape is fixed. No judgment calls;
  anything that needs one goes up a tier.
- Gets the same thanks and the same retirement offer as every other hat.

## Interface (Frontier tier, occasional)

The CEO's interface to the whole org: gets things rolling, brings sitreps,
runs retirements and migrations, maintains doctrine and infrastructure. Not
a central commander. CTOs stay autonomous and the interface does not
monitor them; it dispatches, verifies receipts, and goes quiet.

## Handoff and migration (any hat)

Ordinary retirement follows DONE; an explicitly authorized pause or stop can
also end the lane's assignment, leaving unfinished package work paused.
Switching an agent's model or provider is the only case where an open
package's shard can brief a successor. A CTO's own migration waits on
`orgs-cto-self-migration-approver`. Before the outgoing lane pushes its
shard, the controller records the intended successor provider and model
argument and confirms the target differs from the outgoing lane by provider
or normalized model argument. For a same-provider migration, an unobservable
outgoing model argument fails closed. A bare family selector counts as the
same selection as a versioned selector from that family; two distinct
versioned selectors count as different. After launch, and before the successor
receives the shard as a brief or a package mission, the controller confirms the live
provider and selected model argument match that target and verifies the
shard's exact bytes. Otherwise the shard is not
used as a successor brief; the package remains unassigned and its approving
authority decides whether to assign a new owner. No work resumes before that
assignment. The outgoing lane's authority over that package ends at the
successful push. The controller records the new owner and gives the successor
a fresh bounded mission before it acts. The successor reconstructs state from
artifacts alone and writes its first record entry before acting. Neither
retirement nor reuse changes package acceptance.

# Protocol state transitions

One table per artifact type. Every transition names who may perform it and
what evidence it requires. Role references (accountable lead, integration
owner, escalation owner) resolve through the project's `org/ROSTER.md`
(template: `protocol/templates/roster.md`) — the roster says *who*, these tables say
*what*. Every state-changing entry in the event ledger carries `based_on`
(the revision the actor reasoned from) and, where it applies work,
`applied_at` (the revision it landed on). All artifacts live in git; the
repo is the office, and any harness must be able to reconstruct current
state from these tables plus the ledger and roster (the cold-start audit
tests exactly this).

## Work package

| From | To | Who | Evidence required |
|---|---|---|---|
| — | DRAFT | lead | intent field naming the spec section served |
| DRAFT | READY | lead | acceptance criteria + boundary tests named; necessity challenge passed (PROCEED or SIMPLIFY applied). **No-decomposition variety:** the single whole-spec implicit package enters READY on the implementer's *stated assumptions* — no necessity challenge (the spec's own necessity was settled at the spec council) |
| READY | CLAIMED | worker (or lead assigns) | worker + model recorded (role and model both stamped) |
| CLAIMED/IN_PROGRESS/REVIEW/REWORK | CLAIMED | lead | takeover — resets to CLAIMED under the new (higher-tier) owner with a fresh context pack, re-walking the ladder from there; a `takeover` event records new owner + model + reason, so takeover rate is derivable at retro |
| CLAIMED | IN_PROGRESS | worker | context manifest committed |
| IN_PROGRESS | BLOCKED | worker | blocking dependency, filed escalation, or open huddle named |
| BLOCKED | IN_PROGRESS | worker | blocker resolved, entry references resolution |
| IN_PROGRESS | REVIEW | worker | PR open; self-review done; acceptance items mapped to source/head-specific evidence and untested cases |
| REVIEW | REWORK | reviewing lead | findings ledger entries (severity + evidence) |
| REWORK | REVIEW | worker | fix delta referenced; warm seats re-review only their exact delta, while a seat without a received full round reviews the full change first |
| REVIEW | ACCEPTED | accountable lead | council CLEAN for present seats and approved/CLEAN one-rung-up `lead-review` (fresh context), both covering the exact accepted SHA via full review plus any fix deltas; missing seats recorded EMPTY, findings all dispositioned, applicable local gates at that SHA; an explicitly stricter governing seat policy applies only within its declared scope, with any authorized exception naming the SHA (never labeled CLEAN for the empty seat) |
| ACCEPTED | INTEGRATED | integration owner | executive audit at final head when required by the authority envelope; merged normally; applicable local and contract gates recorded at tested union/merged head; scoped exceptions cited |
| any | ABANDONED | accountable lead | reason logged; salvageable branch preserved |

`INTEGRATED` ends the change. The outcome is done when its intended user is using it, it keeps working without the session that built it, and nothing about it lives only in a session. If the owner stops the outcome, they record why. A recorded stop ends the outcome without counting as success.

Health signals watched at retro: takeover rate (leads rewriting worker
output = decomposition failing), review churn with zero boundary-test
changes (= underspecified contract), budget overruns (normal when logged,
tripwire when not).

## Deviation

| From | To | Who | Evidence |
|---|---|---|---|
| — | LOGGED | any agent | one line: what bent, why, rollback op (or "read — n/a") |
| LOGGED | ADJUDICATED | next standup's adjudicator; in a variety with no standup, the retro's lead | justified / unjustified + one line why |
| ADJUDICATED | (spawns) | adjudicator | may open a docs bug, interpretation request, amendment candidate, or work-package re-spec |

Gated deviations (unnameable rollback, boundary-crossing, beyond scope) may
not enter LOGGED without a prior huddle decision reference.

## Huddle

| From | To | Who | Evidence |
|---|---|---|---|
| — | CONVENED | any agent (attendance forks are terminal delegates: they may request escalation, never convene) | issue key (stable across revisions) + base revision; **at most one open huddle per issue key** — agents at different shas converge on it rather than opening duplicates (RUNBOOK §5b) |
| CONVENED | DECIDED | adjudicator per ownership (see RUNBOOK: facilitation ≠ adjudication) | decision text + based_on |
| DECIDED | RECONCILED | the decision's accountable owner | checked against head; applied, revised, or withdrawn; applied_at stamped |

A DECIDED huddle is a proposal. Speculative work it invalidates is
**not integrated** — the working line resets, the branch is preserved, and
the owner disposes: accept / reject / partially salvage / supersede.

## Interpretation

| From | To | Who | Evidence |
|---|---|---|---|
| — | FILED | any agent | contract + version; the question; what was tried |
| FILED | RULED | contract owner (or lead chain if disputed) | ruling classed: clarification / temporary exception / amendment candidate |
| RULED (clarification) | PROMOTED | contract owner | promoted into the contract's interpretation register (which is the boundary's spec text) immediately; narrows no permitted behavior; consumers notified |
| RULED (temporary) | EXPIRED or PROMOTED | contract owner | scope + expiry stated at ruling; folded in or lapsed by expiry |
| RULED (amendment candidate) | → Amendment | both boundary sides + doc owner | full amendment review |

## Amendment

| From | To | Who | Evidence |
|---|---|---|---|
| — | PROPOSED | anyone via lead | accumulated evidence (deviation log, interpretation register, docs-bug counts for the boundary) |
| PROPOSED | REVIEWED | both sides of boundary + spec doc owner | compatibility analysis; migration plan; who fixes callers (provider, LSC-style) |
| REVIEWED | MERGED | spec doc owner | spec PR merged; consumers acknowledged |

## Escalation / case

| From | To | Who | Evidence |
|---|---|---|---|
| — | OPENED | escalation owner (monitors emit facts + incident key only; escalation alone owns case state) | incident key; dedup: one live case per key |
| OPENED | RULED | lowest lead with authority over the implicated thing | disposition + based_on |
| RULED | CLOSED | case owner | applied and reconciled, or handed to CEO |

Invariant: a harness kill between case creation and decision commit must, on
restart, yield exactly one live case with both observations preserved (the
two observations are the independent detections — e.g. a worker's deviation
and a monitor's alert — that the dedup key must collapse into one case). This
is verified under the **bench's `harness_restart` injected event** (v1), not
the RESP pilot, which runs with no synthetic incidents.

## Review round

All review-round ledger events are recorded by the accountable lead as
scribe — external seats have no repo access; their outputs are the evidence,
the lead's `review-seat-outcome` events are the record.

| From | To | Who (records) | Evidence |
|---|---|---|---|
| — | OPENED | accountable lead | names a frozen pushed revision (SHA / PR head) and a quiescent tree, and for a PR round the round id, head and merge-base from its open record on the PR; scope: full PR (round 1 and any seat's first received round) or exact fix delta (warm seats in round N) |
| OPENED | FINDINGS | lead, from council seat outputs (fresh or warm-chained; warm seats identity-verified per round) | one `review-seat-outcome` per seat: received findings (severity, claim, evidence), received `no-finding`, or `EMPTY` with reason (not a verdict) |
| FINDINGS | DISPOSITIONED | accountable lead | per finding: fixed / filed with rationale / rejected with reason — never silently dropped |
| DISPOSITIONED | OPENED | lead | opens the next round; warm seats review only the exact fix delta, while a newly available seat first receives the full change |
| any round | CLEAN | lead | `review-clean` citing every seat's outcome event (for a PR round, also a passing `council_pr.py check` at the exact head): zero new Critical/Important; fixpoint reached for present seats at the named frozen SHA (full review plus fix deltas); unavailable seats stay EMPTY and do not count as CLEAN; only an explicitly stricter governing seat policy adds a landing condition, with any scoped exception naming issuer, SHA, seat, scope and expiry |

## Sprint

Evidence is the completion of the **from** state that licenses the transition
(the convention every table here uses), so a state's own outputs never gate
entry into it.

| From | To | Who | Evidence |
|---|---|---|---|
| — | PLANNED | lead | spec section owned |
| PLANNED | TRACER | lead (player-coach) | ready to build the walking skeleton (player-coach builds the tracer *before* decomposing — RUNBOOK §3) |
| TRACER | EXECUTING | lead | tracer bullet green — contracts demonstrably compose; only *then* are work packages drafted, necessity-challenged, and READY. **No-decomposition variety:** PLANNED → EXECUTING directly (no TRACER state) — a whole-spec build is its own tracer |
| EXECUTING | INTEGRATING | integration owner | every non-abandoned package INTEGRATED (integration is continuous — packages merge as they are ACCEPTED, not batched here) |
| INTEGRATING | RETRO | integration owner | main green on all boundary tests; no open Crystal conflicts |
| RETRO | CLOSED | lead | lessons filed (provenance/scope/reconsider-when); meta:product recorded; deviations all adjudicated; cold-start audit passed if milestone |

## Lane retirement

Lane lifecycle is separate from work-package state: stopping a session neither
accepts nor abandons its work. Ordinary retirement follows DONE; an explicitly
authorized pause or stop can also end the lane's assignment, leaving unfinished
package work paused. Cross-model/provider migration is the only case where an
open package's shard can brief a successor. The successful private shard push
places the session on Ted's waiting list; the agent's own time comes when Ted
drains the list. The controller may verify the exact bytes with a fresh fetch
later; that receipt work does not grant personal time. The roster and private
shard record work state and ownership of unresolved packages. Record public
evidence with sanitized references.

| From | To | Who | Evidence required |
|---|---|---|---|
| ACTIVE | HANDOFF_PENDING | coordinator | mission DONE or package authority's explicit stop/pause authorization (which the lane may request); or CTO-approved cross-model/provider migration; shard written; unresolved ownership named; for migration, intended successor provider/model argument recorded and target differs from outgoing lane by provider or normalized model selection |
| HANDOFF_PENDING | WAITING_LIST | coordinator, after successful shard push | successful per-session shard push to the approved private remote; mission processes and leases released or accepted-transferred before push; outgoing package authority ends on migration |
| WAITING_LIST | EXIT_READY | coordinator, from agent's request | agent explicitly chooses to leave and asks for exit; controller re-confirms exact shard bytes on the approved private remote before sending exit |
| EXIT_READY | RETIRED | coordinator | exit confirmed; owned resources released with receipts; active roster/cadence updated |

A successful push to the approved private remote places the session on the
waiting list. `WAITING_LIST` records the pushed-shard boundary, even if the
controller has not yet verified the bytes or recorded its receipt. A later
verification mismatch is a controller repair item, and a rejected push means
the session has not entered the list. Neither condition grants personal time.
The waiting-list place is a durable record, separate from the controller's
current lifecycle state; it survives `EXIT_READY` and `RETIRED` until Ted
drains the list.
For caller-authored shards, the controller lists the shard under
`Caller-authored` in private `waiting/INDEX.md` and files a dotfiles
`retirements` issue with the session id, resume command and shard path. A
missing entry or issue is a controller repair item; it does not cancel the
place earned by the successful shard push. The controller attempts both
records promptly after the push and tracks failures until repaired.
Mission processes and leases must be released or accepted-transferred before
the push, with receipts recorded in the shard. The agent may choose to leave
while the session remains on the waiting list.
EXIT_READY records the agent's explicit exit choice; process-end and resource
receipts still belong to the controller. These states do not grant personal
time or create a work assignment. A verification mismatch is a controller
repair item and may block an exit transition; it does not change the
pushed-shard boundary.
Exact-byte verification is required before sending an exit command. A failed
exit remains EXIT_READY. Control transport success
does not license any exit or receipt transition.
Fresh missions use fresh lanes unless context continuity is explicitly
justified and logged. A shard becomes a successor's brief only for a
model/provider migration.

An explicit pause or stop can end the lane's assignment, but it leaves
unfinished package work paused under that authority and does not authorize a
successor to resume it. A cross-model/provider migration is the only case
that can end a lane while its authorized package remains open. Approval for
a responsible CTO's own migration remains unresolved in
`orgs-cto-self-migration-approver`; do not hand off that open package until
the question is ruled. Before the outgoing lane pushes its shard, the controller
records the intended successor provider and model argument and confirms the
target differs from the outgoing lane by provider or normalized model argument.
For a same-provider migration, an unobservable outgoing model argument fails
closed. A bare family selector counts as the same selection as a versioned
selector from that family; two distinct versioned selectors count as different.
After launch, before the successor receives the shard as a brief or a package
mission, the controller confirms the live provider and selected model
argument match that target and verifies the shard's exact bytes before
briefing. Otherwise the shard
is not used as a successor brief, the package remains unassigned and its
approving authority decides whether to assign a new owner. No work resumes
before that assignment. On migration, the outgoing lane's package authority ends at
the successful push.
Before the successor acts, the controller records the new owner and gives it a
fresh bounded mission; without that assignment the package remains paused. Low
context alone does not authorize a successor brief: compact in the current
lane when possible, or ask the package authority to explicitly pause or stop
the lane's assignment; unfinished package work remains paused until that
authority assigns a separate mission.

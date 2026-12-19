# Transfer a coding session between machines

## Overview

Move one saved conversation or a named Orgs roster to a second trusted Linux
machine in one command. Resume the same native UUID with the recorded history,
without a new user turn, summary, fork or successor. The source is preserved
for recovery. A process restart has a gap. In-flight work, hidden model state
and uninterrupted awareness cannot be promised.

## Goals and non-goals

* The operator selects the destination and every lane. A preview inspects
  prerequisites without sending conversation contents. An explicit move
  automatically copies, verifies and launches in a new byobu-tmux session.
* Each endpoint belongs to the operator, uses a default local profile and
  independently has a compatible CLI, login to the same account, trusted
  project and dependencies. Support Codex CLI and Claude Code primary JSONL
  histories. Refuse ambiguous, missing, malformed or conflicting records.
  The operator authorizes the full contents, including sensitive tool output.
* Finish turns, checkpoint work and release resources first. The operator
  ensures source sessions have ended normally and has exclusive control of
  both ends until reconciliation. Check for observable live owners too.
  This is a cooperative cutover, without distributed fencing. Never type
  into existing panes, terminate agents, authorize trust, or retire a lane.
* Verify matching workspaces at the same absolute paths. For Git worktrees
  require matching clean commits and branches. Bare project roots require
  matching HEAD. Other directories require operator validation of contents.
  Worktrees, private coordination records, ignored files, external references,
  subordinate sessions and background processes must be provisioned separately.
  Do not copy profiles, authentication files, databases, or arbitrary trees.
* Preserve the UUID and bytes at import. Harnesses may append on resume.
  No promise of identical rendering, provider-side context, loaded tools,
  permissions, model selection or automatic continuation of an interrupted turn.

## Firewalled entities and contract boundaries

The operator and skill own selection, quiescence and reconciliation.
The CLI owns both ends of [transfer v1](../../contracts/transfer.md).
Dotfiles installs the skill, command and shared native identity readers.
Each harness owns the resume operation. The Orgs controller rebinds the
roster to the verified destination panes before new assignments.

## Boundary diagram

```mermaid
flowchart LR
  Operator -->|v1 lane list| Source
  Source -->|v1 over authenticated SSH| Receiver
  Receiver -->|native resume by UUID| Harnesses
  Harnesses -->|native session observations| Receiver
  Receiver -->|v1 lane receipts| Source
```

## Milestones and stops

1. Review the contract. Test a synthetic same-ID resume without a copied database.
2. Exercise preview, single and mixed-roster moves, import integrity,
   workspace mismatch, collisions, interrupted transport and unverified launch.
   No success on an unobserved identity. No launch before all imports verify.
3. After exact-head tests and review, publish to the installer owner. Verify
   command and skill availability per machine. Report unreachable hosts separately.

## Interpretations log and open questions

A move resumes existing sessions. No package passes to a different agent.
The scope is explicit, including when a tmux session contains unrelated panes.
Native storage and live identity evidence can change with harness versions.
Qualify new layouts before expanding support.

# Skills — the protocol as a graph

The protocol is a set of composable skills. **`sprint/` is the root** (the
overall runbook: how the skills connect); the rest are the individual acts.
A named **variety** (an ablation) is `sprint` composing a *subset* — never a
flag. Each skill's `SKILL.md` owns its own procedure; `sprint` owns how they
fit together.

## The graph

```
[spec] ─▶ [decompose] ─▶ ( [implement]×N ∥ [standup] ∥ [crystal] )
       ─▶ [council-review] ─▶ [review] ─▶ [integrate] ─▶ [retro]
                                    ▲
     [huddle] — the escalation floor, always available via doctrine
   · every step appends to [ledger]   · every role prompt is built by [pack]
```

Leaf skills are **unconditional about their own act**; all cross-skill wiring
("wrap your dev-loop in the guard", "deliver conflicts over the bus") lives in
`sprint` — so removing a skill from a variety removes its mechanism from every
prompt. Descriptive catalogs (ledger's event kinds, standup's triggers) are
references, not leaks.

## The skills

| skill | the act | wraps |
|---|---|---|
| `sprint` | **root runbook** — composes the graph; a variety trims it | `protocol/RUNBOOK.md` (absorbed) |
| `spec` | CEO+CTO author the contracts-first design doc | `docs/spec-template.md` |
| `decompose` | lead → tracer bullet, work packages, necessity challenge | templates, `pack` |
| `implement` | one worker builds one package in firewalled scope | — |
| `review` | the accountable lead's one-rung-up review to fixpoint (+ council CLEAN = ACCEPTED) | `pack` |
| `council-review` | `PR #N` formal cross-provider rounds to fixpoint, recorded on the PR; advisory reviews of other targets | `ask-agent`; `pack` and `ledger` in org sprints |
| `standup` | forced re-observation — redirect/halt a drifting agent | `tools/standup/` |
| `crystal` | speculative merge-check; report conflicts to the lead | `tools/crystal/` |
| `integrate` | merge ACCEPTED packages, keep the trunk green | — |
| `huddle` | escalate at the reversibility gate | — |
| `retro` | lessons, meta:product, amendments, cold-start audit | — |
| `pack` | **the firewall** — assemble a role's lean context | `protocol/templates/context-manifest.md` |
| `ledger` | the event log + status entries (the sprint's memory) | `protocol/STATES.md`, templates |

## Packaging

Protocol `SKILL.md` files carry `name: orgs-<skill>`; the shared council entry point is `name: council-review`.
They are the portable protocol artifacts; a harness binding
(`bindings/claude-code.md`) installs or symlinks them into that harness's
skill location. `tools/crystal/` and `tools/standup/` are the executables two
of the skills wrap.

## Reusable agent tooling

The same `skills/` directory also holds reusable skills for agent control,
review, issue tracking, repository setup, retirement, usage, host inspection, and isolated
browser operation. These include `ask-agent`, `council-review`, `host-hygiene`,
`initialize-repo`, `issue-tracking`, `lean-automation`, `real-desktop`, `retire-agent`,
`spawn-agent`, `stacked-prs`, `usage`, and `where`. Their shared configuration
and native identity helpers live under `_shared/`. Their own `SKILL.md` files
and relative scripts are the authoritative instructions. The
`harness-control/` package and root `flake.nix` use the same helpers.
The installed configuration name `agent-skills`, its environment variable
`AGENT_SKILLS_ROOT`, and the Python module `agent_skills_config.py` remain
stable compatibility interfaces while the source checkout moves to orgs.

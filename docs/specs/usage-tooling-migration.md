# Install the Orgs usage commands with Home Manager

Orgs owns the usage implementation and its tests in `skills/_shared/usage/`.
Home Manager selects one Orgs revision for all three commands. A checkout
update alone leaves the installed commands unchanged. The previous generation
is the rollback. This replaces the proposed per-host selector and proxies.

## Boundaries

- Orgs supplies the [commands](../../contracts/usage-cli.md), their
  [package layout](../../contracts/usage-install-layout.md), and the
  usage skill. The panel reader runs only on explicit refresh.
- The install repository pins the Orgs flake input and owns links, timers,
  units and cron. Machine configuration, local usage state, account
  bindings and sockets remain on the machine. Keep the same paths, flags,
  output, exit statuses and schedules.
- The frontend owns the quota service schemas. Keep the vendored validator,
  fixtures and contract tests together at the revision and digest recorded
  in the [usage README](../../skills/_shared/usage/README.md).
- The previous implementation is frozen. Fixes land in Orgs first.
  Preserve compatibility with an existing store and the prior generation.

## Publication audit (M2a)

This audit applies to the import and to anything else brought from the
private source. Changes written in Orgs afterwards take the usual review
and the publication guard.

1. In private, record the exact source revision and disposition of every
   file. Obtain the install owner's sign-off. Compare the six runtime
   modules and vendored artifacts against that source. Document any
   publication edits and verify that they leave executable behavior intact.
2. Keep the public synthetic count fixtures. Rebuild them only from
   synthetic data. Exclude local capture tools, private analyzers, their
   fixtures and tests. Review examples and tests for measured values.
3. Run the [publication guard](../../tools/publication_guard/README.md)
   on the complete export and each outgoing commit, including metadata,
   changed files and decompressed fixtures. Use a private deny list and
   exact reviewed synthetic exceptions. Require zero findings.
4. Have a fresh lead review both trees, the comparison, guard output,
   every intermediate change and its commit message for publication.
   Require a clean verdict before pushing. Keep the evidence and source
   identifiers private. The initial import is a single audited commit.
   Council review and release gates are separate.
5. Run the usage suites, including mutation checks and consumer boundaries,
   and the flake package check on the exact revision. Use temporary homes,
   synthetic transcripts and a simulated panel. Never sample a live account
   to validate the package.

## Rollout and rollback

The install owner stages the three packages together on one enrolled host.
Before activation compare `token-usage paths --json` under the scheduled
environment with its current result. Record the previous generation,
command destinations and service state. Resolve any shadowing links before
accepting the switch. Keep the prior generation and its dependencies available.

After authorized activation, check each installed name from both the shell
and scheduled environment against the expected store output. Verify paths
again, run `token-usage snapshot --no-scan` and confirm that harness-control
can still read posture. Where enabled, check the actual quota service process
and socket, and preserve the opt-in panel schedule. Confirm a successful
**scheduled** tripwire tick from this generation. Record the evidence per
host before proceeding. A blocked host retains its old install.

On failure, reactivate the previous generation and restore the previous links
and service state. Recheck resolution, paths, service and the scheduled tick.
Preserve the store. Never start a second collector or silently fall back to
another checkout.

## Removal

Wait for a successful scheduled tick on every enrolled host that can be
reached. A host that stays unreachable does not block removal. The install
owner records how it is brought current when it returns.

Review the list of old code and pinned directories
against active units, scheduled jobs and rollback dependencies. Remove only
superseded copies through the install owner's normal review. Keep one usage
skill and verify its command resolution. Moving harness-control and then the
remaining skills and messaging command to Home Manager are separate changes.

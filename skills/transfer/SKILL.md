---
name: transfer
description: Move stopped Codex CLI or Claude Code conversations, including a selected Orgs roster, to another trusted Linux machine over SSH and resume the same native UUIDs.
---

# Move an existing conversation

Use the installed `transfer` command from an independent controller or shell.
A transfer preserves saved history across a restart. It cannot preserve
running tools, unsent input, unrecorded thought or an uninterrupted process.
Never substitute a new agent, a fork or a summary. Never copy credentials,
account stores, or a general harness profile.

## Prepare

1. Confirm the operator owns both ends, authorizes this destination and
   approves sending the **entire selected histories**. They can contain
   private code, outputs and secrets. Use a known, pinned SSH alias and a
   single trusted user at both ends. Keep UUIDs, manifests and output private.
2. Identify each native UUID and harness from the private roster and native
   session evidence. For an org reconcile the complete intended lane list,
   including the controller. Resolve omissions and unrelated windows first.
   Save a private JSON file outside version control with mode 0600, for example

   ```json
   {
     "controller": ["codex", "11111111-1111-4111-8111-111111111111"],
     "worker": ["claude", "22222222-2222-4222-8222-222222222222"]
   }
   ```

3. Both ends need Linux, Python 3.10+, Git, standard profile paths, local
   filesystems, and this installation. The destination needs byobu-tmux,
   a compatible CLI logged into the same account, appropriate trust and
   matching model configuration. Claude needs the Orgs session-state hook.
   Use an empty destination for these IDs. Prepare matching clean worktrees
   at the **same absolute paths** from verified checkpoints. Provision private
   records, tool dependencies, ignored files and any referenced artifacts
   separately. Verify those and non-Git directory contents explicitly.
4. Preview from the source. This sends lane and workspace metadata including
   IDs, paths and hashes. It sends no history contents.

   ```sh
   transfer server --codex "$id"
   transfer server --claude "$id"
   transfer server --org "$roster" --name project
   ```

## Cut over

Finish turns, save changes, release leases and let the source processes
end normally with the operator. Preserve drafts. Never kill, force exit or
inject commands. A running agent cannot complete its own move. Arrange
an independent operator before stopping the controller. Confirm **every**
selected source has ended and prevent other starts on either side. Observable
live-owner checks are secondary to this operator guarantee.

Run the chosen command again with `--move --stopped`, for example

```sh
transfer server --org "$roster" --name project --move --stopped
```

This repeats preflight, copies the primary JSONL files, verifies all bytes,
then opens one new session with one window per lane and runs native resume
by UUID. No new prompt is sent. Observe each verification and attach with
the printed SSH command. Confirm the last exchange, model, trust and working
directory in each UI. Update private host, socket and pane bindings before
new work. Keep the source inactive.

## Recovery and limits

On failure, leave both ends alone until reconciled. Inspect destination
tmux windows, native session identities and file hashes. A lost reply can
mean the destination is running. Never retry blindly. Only retry with all
lanes stopped, no target session and absent or identical destination files.
A partial launch or divergent history needs an explicit owner decision.
If no destination ran, the original history remains available for rollback.
An existing destination history is never replaced. Reconcile older copies
before a return trip.

Use primary Codex CLI rollouts and primary Claude Code project histories,
not archived, sidechain, custom-store, or database-only sessions. Native
layouts and hooks vary by version. Limits are 64 lanes, 128 MiB per history,
16 MiB per line and 512 MiB total. Use simple ASCII names with letters,
digits, underscores and hyphens, starting with a letter or digit.

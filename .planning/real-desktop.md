# Drive an isolated real browser desktop

Maintain this living plan in accordance with .planning/PLANS.md.

## Purpose and big picture

An operator and an agent can take turns driving one named, headed Chrome
window on a private Linux desktop. An independent viewer can observe the
actions. A user can hold two isolated leases and release either one without
interrupting the other.

## Progress

- [x] Define the command, viewer custody, and source install interfaces.
- [x] Implement scoped browser actions, lease ownership, release, and the skill.
- [x] Verify invented loopback data with an independent interactive viewer.
- [x] Add lightweight CLI and protocol coverage to the portable tool suite.
- [ ] Complete publication review and independent installation verification.

## Surprises and discoveries

The TigerVNC server must allow changes to both input flags before the
lease can switch custody. The proof checks real keyboard input with a viewer
on its own desktop. A successful flag readback alone did not demonstrate
that the browser window received the input.

## Decision log

One owner-only runtime directory per lease contains the browser profile,
display credential, and Unix sockets. This makes ownership and release
specific to the caller's named lease. The driver pins the original top-level
document and exact elements in a separate Chrome execution world so replacing
a node with the same selector cannot retarget a pending operation. Operator
custody pauses browser commands until return and a fresh inspection.

## Outcomes and retrospective

The synthetic proof exercises the normal command entrypoint, actual browser
and independent viewer, both custody modes, rejection paths, and concurrent
cleanup. The installation package retains the tool directory and the
matching skill.

## Context and plan of work

A lease is the lifetime of one private Chrome profile and its desktop.
The launcher in tools/real-desktop/real-desktop creates a private directory
and starts the lease process in tools/real-desktop/server.cjs. The server
serializes typed browser commands over a local Unix socket.
tools/real-desktop/desktop.cjs owns the Xvnc display and i3 window manager.
tools/real-desktop/browser.cjs launches Chrome, checks continuity, and
performs the browser operations. tools/real-desktop/proof.cjs tests the
commands across two leases and an independent viewer.
skills/real-desktop/SKILL.md describes caller scope and operator return.

## Concrete steps and acceptance

On Linux with Node.js 22 or later, Chrome, TigerVNC, i3, xauth, xprop,
iproute2, and an owner-only XDG_RUNTIME_DIR, run these commands from the
repository root. The proof also needs Python 3 with Pillow and XCB support,
the X11 and XTest shared libraries, and TigerVNC vncviewer.

    cd tools/real-desktop
    npm ci --ignore-scripts --omit=dev
    ./real-desktop proof

Expect a JSON receipt with proof set to passed and the phases ready,
applied, and operator-observed. The same interactive-capable viewer sees all three phases. Input is
rejected by the server during automation and accepted after custody is granted.
The proof also exercises automatic action rejection under operator
custody, target replacement and navigation rejection, and intact access
to the second lease after releasing the first. Run
`nix develop --command bazel test //:portable_tools_test` from the
repository root to check the CLI and socket protocol without a desktop.

## Idempotence and recovery

The proof generates new loopback ports and lease names on each run and
releases its resources. Ordinary leases remain until release, browser
exit, driver timeout, or runtime cleanup. The proof reconciles named
leases in its own private runtime even if it loses a startup receipt.
Keep an unverified lease directory for precise host owner inspection
and preserve other leases.

## Interfaces and dependencies

The CLI in tools/real-desktop/real-desktop is the supported interface.
Its README specifies command arguments, standard input, receipts, viewer
forwarding, and host configuration. Keep the locked Playwright dependency
beside the executable and use the host's Chrome and desktop programs.
The installation owner can rerun the synthetic proof through the
installed entrypoint.

Initial implementation incorporates the real viewer input check and original
element continuity discovered during proof development.

The review follow-up adds startup recovery, native label validation,
custody rollback or hold, and explicit timeout behavior.

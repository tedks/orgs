# Real Desktop

Real Desktop runs a headed Chrome window on a private Linux virtual desktop.
Each named lease has its own temporary browser profile, X11 display, and
Unix sockets. The CLI and a human viewer can take turns using the window.
The lease survives the shell that starts it.

## Install and verify

Install Node.js 22 or newer with npm, Chrome with working Linux sandbox
support, TigerVNC (`Xvnc`, `vncconfig`), i3, X.Org `xauth` and `xprop`,
and iproute2 (`ss`). Put the host binaries on a trusted `PATH`. Use a
TigerVNC build that supports RFB Unix sockets. The host must supply an
absolute, owner-only `XDG_RUNTIME_DIR` with mode 0700 and no symlink
components. The desktop uses a fresh X authority file.

Install the locked Playwright package inside the tool directory. Retain
the whole directory and expose its executable on `PATH` through a symlink
or a wrapper that executes it in place.

```sh
cd tools/real-desktop
npm ci --ignore-scripts --omit=dev
./real-desktop --help
```

The default executable is the installed Google Chrome detected by
Playwright's Chrome channel. Set `REAL_DESKTOP_CHROME` to the absolute
path of a trusted Chrome or Chromium executable when using a different
installation. The setting is read by `start` and inherited by `proof`.
There is no site or account configuration file.

`./real-desktop proof` additionally requires TigerVNC `vncviewer`, Python 3
with Pillow and XCB support, and the X11 and XTest shared libraries. It
starts invented loopback pages and verifies independent viewer pixels,
operator input and return, origin and target rejection, concurrent
isolation, and release. It emits a JSON receipt and closes its two
browser leases and viewer desktop. It needs no physical display, existing
browser, or sign-in.

## Drive an approved origin

Substitute the caller-approved origin and page. An origin consists of
scheme, host, and optional port. URLs cannot contain user information.
Commands act on one lease. A name is 1–32 ASCII letters, digits,
underscores, or hyphens and starts with a letter or digit.

```sh
real-desktop start demo --origin https://example.org --url https://example.org/
real-desktop status demo
real-desktop inspect demo
real-desktop read demo main
real-desktop release demo
```

`start` returns the origin, custody mode, viewer count, and exact viewer
socket for the lease. `open NAME URL` opens another URL at the approved
origin. `inspect NAME` binds the current top-level document, lists visible
controls, and pins the elements with unique ID selectors in its result.
Use `inspect NAME CSS` after that to pin a different unique visible
element. `read NAME CSS` reads a visible element's rendered text.

Use `click NAME CSS` or pipe ordinary UTF-8 text to `input NAME CSS` once
the exact selector is pinned. For example, on a page with a text field
named `summary`:

```sh
real-desktop inspect demo '#summary'
printf '%s' 'Sample message' | real-desktop input demo '#summary'
```

Clicks and input validate the original document and target identity again
in Chrome immediately before acting. A navigation requires a fresh
`inspect NAME`. An element replacement requires inspecting the new
element. The CLI acts on the top-level DOM and uses DOM clicks and input
events. Frames, shadow roots, browser chrome, and sites that require
trusted native events need an attended operation. The origin boundary
applies to driver commands. Direct links and form targets at another origin are refused. Chrome may
still follow page-script navigation or redirects and load cross-origin
resources. An off-origin page denies driver
actions. Use `open` to return to an approved URL.

Use the driver for ordinary page content and nonsensitive input. Keep
passwords, tokens, payment details, and other secrets out of driver
commands and receipts. Password-field input, credential capture and
transfer, downloads, script execution on demand, and remote debugging
endpoints are unsupported.

## View and return control

In automation mode a viewer is read-only at the display server. With an
authorized local graphical session, use the exact `viewer_socket` from
`status` with TigerVNC.

```sh
vncviewer -ViewOnly=1 -Shared=1 -AcceptClipboard=0 -SendClipboard=0 "$viewer_socket"
```

For interactive control, disconnect the current viewers, run
`real-desktop attach demo`, and give the returned socket only to the
authorized operator. They connect with `-ViewOnly=0`. Until return, the
CLI refuses driving commands. Clipboard transfer is disabled at the
display server in both modes. This is a separate virtual desktop.

For remote viewing, the operator can forward the exact remote Unix
socket through authorized SSH. Set `local_socket` to a fresh socket path
under an operator-owned directory with mode 0700, `remote_socket` to the
path in the lease receipt, and `host` to the authorized SSH destination.

```sh
ssh -NT -o ExitOnForwardFailure=yes -o StreamLocalBindMask=0177 \
  -L "$local_socket:$remote_socket" "$host"
```

Use `"$local_socket"` with the viewer and close both viewer and forward
when done. Confirm the operator's return and check `status` reports zero
connected viewers. Run `real-desktop return demo`, then `inspect` to
re-establish the current document. An idle SSH forward can survive
viewer disconnect, so the zero count only establishes server-side
viewer state. Keep the socket path private. Anyone acting as the
desktop's Unix account can access that account's leases.

## Release and recover

`release NAME` stops the owned browser and virtual desktop and removes
their private lease directory. It refuses release while an interactive
viewer is connected. A successful receipt contains `"released":true`.
A lease stays available until release, browser exit, or host session
cleanup. Lease files live under
`$XDG_RUNTIME_DIR/real-desktop/NAME`. Leases are temporary and are not
restored after reboot.

Inspect `status` before retrying an interrupted operation. A failure or
timeout does not prove a page action had no effect. If cleanup cannot
be verified, preserve the exact lease directory for the host owner to
check. Avoid deleting shared X11 files or stopping unrelated processes.

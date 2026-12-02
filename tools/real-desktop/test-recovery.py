"""Exercise real desktop recovery with invented loopback data and owned fault fixtures."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from tempfile import mkdtemp
import json
import os
import shutil
import subprocess
import sys
import time

TOOL = Path(__file__).resolve().parent
ACTUAL_VNC = shutil.which('Xvnc')
ACTUAL_CONFIG = shutil.which('vncconfig')
HTML = b"""<!doctype html><title>Recovery fixture</title>
<button id="stall" onclick="const until = performance.now() + 12500;
while(performance.now() < until) {}">Pause synthetic renderer</button>"""

class Fixture(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Type', 'text/html')
        self.end_headers()
        self.wfile.write(HTML)

    def log_message(self, *_):
        pass

@contextmanager
def loopback():
    with ThreadingHTTPServer(('127.0.0.1', 0), Fixture) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}'
        finally:
            server.shutdown()
            thread.join()

def gone(target, timeout=25):
    deadline = time.monotonic() + timeout
    while target.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not target.exists(), 'owned runtime remained after verified teardown'

def script(path, text):
    path.write_text('#!/usr/bin/env python3\n' + text)
    path.chmod(0o700)

def call(entry, env, *args, error=None, timeout=50):
    proc = subprocess.run([entry, *args], env=env, capture_output=True, text=True,
                          timeout=timeout)
    if error:
        assert proc.returncode == 1, ('expected refusal', args[0], proc.returncode)
        assert proc.stdout == '', ('unexpected stdout', args[0])
        primary, *cleanup = error if isinstance(error, tuple) else (error,)
        expected = ['real-desktop: ' + primary]
        expected.extend('real-desktop cleanup: ' + cause for cause in cleanup)
        assert proc.stderr.splitlines() == expected, ('incorrect refusal', args[0], proc.stderr)
        return
    assert proc.returncode == 0, ('unexpected failure', args[0], proc.stderr)
    return json.loads(proc.stdout)

def artifact(tmp):
    tool = tmp / 'tool'
    shutil.copytree(TOOL, tool, ignore=shutil.ignore_patterns('node_modules'))
    (tool / 'node_modules').symlink_to(TOOL / 'node_modules')
    return tool / 'real-desktop'

def paths(tmp, runtime):
    env = os.environ.copy()
    env['XDG_RUNTIME_DIR'] = str(runtime)
    env['PATH'] = str(tmp / 'bin') + ':' + env['PATH']
    return env

def assert_flags(lease):
    env = os.environ.copy()
    env['DISPLAY'] = (lease / 'display').read_text().strip()
    env['XAUTHORITY'] = str(lease / 'Xauthority')
    for key in ('AcceptKeyEvents', 'AcceptPointerEvents'):
        value = subprocess.check_output([ACTUAL_CONFIG, '-get', key], env=env, text=True).strip().lower()
        assert value in ('off', '0', 'false')

def exercise(tmp, origin):
    assert ACTUAL_VNC and ACTUAL_CONFIG
    (tmp / 'bin').mkdir(mode=0o700)
    runtime = tmp / 'run'
    runtime.mkdir(mode=0o700)
    env = paths(tmp, runtime)
    entry = artifact(tmp)
    actual = TOOL / 'real-desktop'

    fake = tmp / 'bin/Xvnc'
    mode = tmp / 'desktop-failure'
    mode.write_text('partial')
    script(fake, f"""import os, signal, sys
from pathlib import Path
args = sys.argv[1:]
socket = Path(args[args.index('-rfbunixpath') + 1])
mode = Path({str(mode)!r}).read_text()
name = socket.parent.name
if mode == 'combined' and name == 'first':
    sys.exit(1)
if (mode == 'partial' and name not in ('partial', 'viewer')) or (mode == 'combined' and name != 'second'):
    os.execv({ACTUAL_VNC!r}, [{ACTUAL_VNC!r}, *args])
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
socket.write_text('invented stale endpoint for test')
signal.pause()
""")
    call(actual, env, 'start', 'partial', '--origin', origin, error='desktop-cleanup-unverified')
    partial = runtime / 'real-desktop/partial'
    assert (partial / 'display').is_file() and (partial / 'view.sock').is_file()
    assert not (partial / 'control.sock').exists()
    call(actual, env, 'proof', error='desktop-cleanup-unverified')
    proof, = runtime.glob('rd-proof-*')
    assert (proof / 'viewer/display').is_file() and (proof / 'viewer/view.sock').is_file()
    assert not list((proof / 'real-desktop').iterdir())
    print('partial lease and proof-viewer startup retained their own recovery records')

    mode.write_text('combined')
    call(actual, env, 'proof', error=('private-display-unavailable', 'proof-lease-cleanup-unverified'))
    combined, = set(runtime.glob('rd-proof-*')) - {proof}
    assert not (combined / 'real-desktop/first').exists()
    assert (combined / 'real-desktop/second/view.sock').is_file()
    fake.unlink()
    print('proof reported both its original failure and the cleanup failure')

    # Perturb the copied launcher to put the receipt and channel failures
    # at a known point in the real startup without hooks in the installed CLI.
    original = entry.read_text()
    mutation = "    return status;\n"
    assert original.count(mutation) == 1
    entry.write_text(original.replace(mutation, "    process.stdout.write('invented invalid receipt\\n');\n" + mutation))
    call(entry, env, 'proof', error='proof-receipt-invalid')
    assert set(runtime.glob('rd-proof-*')) == {proof, combined}
    print('proof reconciled both detached leases after real startup receipts were lost')

    before_ack = '    const status = await request(root, { command: \'status\' });'
    assert original.count(before_ack) == 1
    entry.write_text(original.replace(before_ack, before_ack + "\n    throw failure('startup-unconfirmed');"))
    call(entry, env, 'start', 'interrupted', '--origin', origin, error='startup-unconfirmed')
    gone(runtime / 'real-desktop/interrupted')
    print('unacknowledged detached startup shut down its own runtime')
    entry.write_text(original)

    marker = tmp / 'input-failure'
    script(tmp / 'bin/vncconfig', f"""import os, sys
from pathlib import Path
state = Path({str(marker)!r}).read_text()
arg = sys.argv[2]
if ((state in ('rollback', 'hold') and arg == 'AcceptPointerEvents=1')
    or (state == 'hold' and arg == 'AcceptKeyEvents=0')
    or (state == 'return-hold' and arg == 'AcceptPointerEvents=0')):
    sys.exit(1)
os.execv({ACTUAL_CONFIG!r}, [{ACTUAL_CONFIG!r}, *sys.argv[1:]])
""")
    held = runtime / 'real-desktop/custody'
    marker.write_text('rollback')
    call(actual, env, 'start', 'custody', '--origin', origin)
    try:
        call(actual, env, 'attach', 'custody', error='viewer-attach-failed')
        assert call(actual, env, 'status', 'custody')['mode'] == 'automation'
        assert_flags(held)

        marker.write_text('hold')
        call(actual, env, 'attach', 'custody', error='viewer-input-held')
        assert call(actual, env, 'status', 'custody')['mode'] == 'held'
        call(actual, env, 'inspect', 'custody', error='viewer-input-held')

        marker.write_text('normal')
        assert call(actual, env, 'return', 'custody')['mode'] == 'automation'
        assert_flags(held)
        assert call(actual, env, 'attach', 'custody')['mode'] == 'operator'
        marker.write_text('return-hold')
        call(actual, env, 'return', 'custody', error='viewer-input-held')
        assert call(actual, env, 'status', 'custody')['mode'] == 'held'
        call(actual, env, 'inspect', 'custody', error='viewer-input-held')
        marker.write_text('normal')
        assert call(actual, env, 'return', 'custody')['mode'] == 'automation'
        assert_flags(held)
    finally:
        call(actual, env, 'release', 'custody')
    print('partial viewer transitions verified rollback, held mode, refusal and recovery')

    call(actual, env, 'start', 'timeout', '--origin', origin)
    call(actual, env, 'inspect', 'timeout')
    call(actual, env, 'click', 'timeout', '#stall', error='operation-timeout')
    gone(runtime / 'real-desktop/timeout')
    print('operation timeout reported before verified lease teardown')


def main():
    runtime = Path(os.environ['XDG_RUNTIME_DIR'])
    info = runtime.lstat()
    if (not runtime.is_dir() or runtime.resolve() != runtime or
            info.st_uid != os.getuid() or info.st_mode & 0o777 != 0o700):
        raise RuntimeError('expected an absolute owner-only XDG_RUNTIME_DIR')
    root = Path(mkdtemp(prefix='rd-recovery-', dir=runtime))
    try:
        with loopback() as origin:
            exercise(root, origin)
    except BaseException:
        print(f'Owner-only recovery test directory retained at {root}', file=sys.stderr)
        raise
    else:
        # All actual leases have verified cleanup. Only synthetic recovery records remain.
        shutil.rmtree(root)


if __name__ == '__main__':
    main()

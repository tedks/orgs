#!/usr/bin/env python3
"""Polite retirement; no model calls, terminal replay, or process killing."""
import argparse
from contextlib import contextmanager
import datetime
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid

sys.dont_write_bytecode = True  # Loading the shared API must not modify its installation.


sys.path.insert(0, str(Path(__file__).resolve().parents[2] / '_shared'))
from agent_skills_config import load_config, tmux_command


# Claude 2.1.288 rendered the token status as a bare padded row ("50713 tokens").
# Claude 2.1.322 renders one joined status row; at 80 columns it keeps only
# the token count and the separator ("110486 tokens·"), at full width it adds
# the auto-update fields after " · ". Both measured forms are UI metadata and
# never a prerequisite for DONE; anything else stays pending. Intermediate
# widths are unmeasured: a form seen there stays pending until it is measured
# and added here.
_CLAUDE_AUTO_UPDATE = (r'globalVersion: [0-9]+(?:\.[0-9]+)+ · latestVersion: [0-9]+(?:\.[0-9]+)+'
                       r'(?: ✘ Auto-update failed: no write permission to npm prefix · Run claude doctor)?')
_CLAUDE_TOKENS_ROW = r' +[0-9]+ tokens(?:·| · ' + _CLAUDE_AUTO_UPDATE + r')?'
_CLAUDE_VERSION_ROW = r' +' + _CLAUDE_AUTO_UPDATE
# Claude 2.1.332 (measured 2026-11-28 at 381 columns) renders a short reply with
# no duration row and one right-aligned hint between the marker and the
# composer rule: "new task? /clear to save 276.8k tokens", ending two columns
# before the rule's right end. Text alone can be imitated by a padded assistant
# row, so the hint must also be the renderer's: the row directly above the
# composer rule (the renderer's own status slot on 2.1.332), with this measured
# dark-theme SGR sequence. On the same pane, assistant prose rendered in the
# default colour and inline code in 153; the hint's words are 246. A hint after
# a duration row, at another offset, in another count format or another theme
# stays pending until it is measured and added here.
_CLAUDE_CLEAR_HINT_SGR = (r' +\x1b\[38;5;246mnew task\? \x1b\[38;5;153m/clear\x1b\[38;5;246m to save '
                          r'\x1b\[38;5;153m[1-9][0-9]*\.[0-9]k tokens\x1b\[39m')
# Claude 2.1.332 also renders a bare integer count in the same slot
# (measured at 318 columns). The duration footer's status suffixes were
# not measured here. The whole count is in the renderer's grey (246).
_CLAUDE_BARE_TOKENS_SGR = r' +\x1b\[38;5;246m[1-9][0-9]* tokens\x1b\[39m'
_SESSION_UUID = r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}'
# The launcher passes only --model to Claude. --trust is a separate setup
# step. Measured selectors are bare aliases or hyphenated model names.
_CLAUDE_MODEL_OPTION = r'--model (?!' + _SESSION_UUID + r' )[A-Za-z0-9][A-Za-z0-9-]* '
# In Claude 2.1.332 the header's dim attribute carries onto the joined
# command line. tmux emits the attribute change on the header only.
_CLAUDE_EXIT_HEADER = r'^\x1b\[2mResume this session with:[ \t]*\n'
_TMUX_DEAD_PANE_FORMAT = '#{pane_dead}|#{pane_dead_status}|#{pane_width}|#{t:pane_dead_time}'
_TMUX_DEAD_PANE_PREFIX = 'Pane is dead (status 0, '
_PTY_HOLD_SECONDS = 2400
_PTY_PROBE_INTERVAL = 5


class Stop(Exception):
    pass


class PaneAbsent(Stop):
    pass


class PtyDeviceChanged(Stop):
    pass


@contextmanager
def locked(path):
    with path.open('a') as handle:
        deadline = time.monotonic() + 10
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise Stop('retirement transaction busy')
                time.sleep(.1)
        yield


def run(args, **kwargs):
    return subprocess.run([str(x) for x in args], text=True, capture_output=True,
                          timeout=45, **kwargs)


def checked(args, strip=True):
    result = run(args)
    if result.returncode:
        raise Stop('command failed: ' + str(args[0]))
    return result.stdout.strip() if strip else result.stdout


def save(path, value):
    content = (json.dumps(value, indent=2) + '\n').encode()
    atomic_bytes(path, content)
    return content


def atomic_bytes(path, content):
    descriptor, name = tempfile.mkstemp(prefix='.' + path.name + '-', suffix='.tmp', dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(descriptor, 'wb') as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)  # Only this call's exclusively created temporary.


def object_record(text, label):
    try:
        record = json.loads(text)
    except ValueError as error:
        raise Stop('malformed ' + label + '; preserve for reconciliation') from error
    if not isinstance(record, dict):
        raise Stop('malformed ' + label + '; expected JSON object')
    return record


def state_record(text):
    record = object_record(text, 'retirement state')
    for key in ('id', 'pane', 'mode', 'status'):
        if not isinstance(record.get(key), str):
            raise Stop('malformed retirement state field: ' + key)
    if not isinstance(record.get('socket'), str) or not Path(record['socket']).is_absolute():
        raise Stop('malformed retirement socket identity')
    identity = record.get('identity')
    if not isinstance(identity, dict) or any(not isinstance(identity.get(key), str) for key in ('pane_pid', 'session', 'directory')):
        raise Stop('malformed retirement identity')
    process = identity.get('process')
    if not isinstance(process, dict) or not isinstance(process.get('cores', []), list):
        raise Stop('malformed retirement process identity')
    for actor in [process, *process.get('cores', [])]:
        if (not isinstance(actor, dict) or type(actor.get('pid')) is not int or actor['pid'] <= 0
                or any(not isinstance(actor.get(key), str) for key in ('start', 'boot', 'agent'))):
            raise Stop('malformed retirement process identity')
    for key in ('offer', 'exit', 'spawn'):
        if key in record and (not isinstance(record[key], dict) or not isinstance(record[key].get('status'), str)):
            raise Stop('malformed retirement attempt: ' + key)
    for key in ('shard', 'handoff_receipt', 'shard_hash'):
        if key in record and not isinstance(record[key], str):
            raise Stop('malformed retirement evidence: ' + key)
    if 'native_session_id' in record and (not isinstance(record['native_session_id'], str) or
            not re.fullmatch(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', record['native_session_id'])):
        raise Stop('malformed pinned native session identity')
    return record


def receipt_record(text):
    record = object_record(text, 'retirement receipt')
    for key in ('event', 'status'):
        if not isinstance(record.get(key), str):
            raise Stop('malformed retirement receipt field: ' + key)
    for key in ('shard', 'commit', 'author', 'verified_at'):
        if key in record and not isinstance(record[key], str):
            raise Stop('malformed retirement receipt field: ' + key)
    return record


def caller_resume_command(harness, session_id, worktree):
    if session_id == 'unknown':
        return 'unavailable (native session ID unknown)'
    if harness == 'codex':
        return 'codex resume ' + session_id
    if harness == 'claude':
        return 'cd ' + shlex.quote(worktree) + ' && claude --resume ' + session_id
    return 'unavailable (unsupported harness)'


def boot_id():
    return Path('/proc/sys/kernel/random/boot_id').read_text().strip()


def process_stat(pid):
    """Only an absent proc entry establishes absence. Other failures propagate."""
    try:
        _, separator, tail = Path(f'/proc/{pid}/stat').read_text().rpartition(')')
    except (FileNotFoundError, ProcessLookupError):
        return None
    fields = tail.split()
    if not separator or len(fields) < 20 or not fields[19].isdigit():
        raise Stop('unreadable process start identity')
    return fields[19], fields[0]


def live_process_pin(pid):
    identity = process_stat(pid)
    if identity is None or identity[1] in ('Z', 'X'):
        raise Stop('live process identity unavailable')
    return {'pid': pid, 'start': identity[0], 'boot': boot_id()}


def require_process_pin(pin):
    if (not isinstance(pin, dict) or type(pin.get('pid')) is not int or pin['pid'] <= 0
            or not isinstance(pin.get('start'), str) or not pin['start'].isdigit()
            or not isinstance(pin.get('boot'), str) or not pin['boot']):
        raise Stop('missing trustworthy pre-exit process identity')
    return pin


def process_ended(pin):
    require_process_pin(pin)
    if pin['boot'] != boot_id():
        raise Stop('pinned process boot changed')
    current = process_stat(pin['pid'])
    if current is None:
        return True
    if current[0] != pin['start']:
        raise Stop('pinned process PID was reused')
    return current[1] in ('Z', 'X')


def pane_observation(tmux, pane):
    keys = ('pane_id', 'pane_pid', 'pane_dead', 'pane_tty', 'pid', 'start_time', 'socket_path')
    fmt = '\t'.join('#{' + key + '}' for key in keys)
    fmt += '\t' + _TMUX_DEAD_PANE_FORMAT
    keys += ('dead_metadata',)
    rows = checked(tmux + ['list-panes', '-a', '-F', fmt], strip=False)
    for row in rows.splitlines():
        values = row.split('\t')
        if values[0] == pane and len(values) == len(keys):
            return dict(zip(keys, values))
    raise PaneAbsent('pane disappeared from pinned server')


def pty_descriptor(stat_result):
    if not stat.S_ISCHR(stat_result.st_mode):
        raise Stop('pane tty is not a character device')
    return [stat_result.st_dev, stat_result.st_ino, stat_result.st_rdev]


def server_tty(anchor):
    return Path(f"/proc/{anchor['server']['pid']}/root" + anchor['tty'])


def verify_pty_device(anchor, device, pane_dead):
    path = server_tty(anchor)
    try:
        current = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        # Closing the master removes the slave name. The open descriptor
        # still reserves that number in this particular devpts filesystem.
        if path.parent.stat().st_dev != device[0]:
            raise PtyDeviceChanged('pinned pane tty device changed')
        if pane_dead != '1':
            raise Stop('pinned pane tty device changed')
    else:
        if not stat.S_ISCHR(current.st_mode) or pty_descriptor(current) != device:
            raise PtyDeviceChanged('pinned pane tty device changed')


def hold_exit_pty(path, fd, controller_pid):
    """Inherit one open slave PTY. No reads or writes through that descriptor."""
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM})
    signal.alarm(_PTY_HOLD_SECONDS)
    expires_at = time.monotonic() + _PTY_HOLD_SECONDS
    registration_deadline = min(expires_at, time.monotonic() + 3)
    while True:
        state = state_record(path.read_text())
        hold = state.get('exit_pty', {})
        if hold.get('process', {}).get('pid') == os.getpid():
            break
        if time.monotonic() >= registration_deadline:
            return
        time.sleep(.05)
    anchor = state['pane_anchor']
    if pty_descriptor(os.fstat(fd)) != hold['device']:
        return
    next_probe = 0
    failures = 0
    while time.monotonic() < expires_at:
        current = state_record(path.read_text())
        if current.get('exit_pty') != hold or current.get('exit', {}).get('status') == 'deferred':
            return
        if 'exit' not in current and os.getppid() != controller_pid:
            return
        if time.monotonic() >= next_probe:
            try:
                pane = pane_observation(['tmux', '-S', state['socket']], state['pane'])
                if (pane['pane_tty'] != anchor['tty'] or pane['pid'] != str(anchor['server']['pid'])
                        or pane['start_time'] != anchor['server_started']):
                    return
                verify_pty_device(anchor, hold['device'], pane['pane_dead'])
            except (PaneAbsent, PtyDeviceChanged):
                return
            except (Stop, OSError, subprocess.SubprocessError):
                failures += 1
                if failures >= 3:
                    return
            else:
                failures = 0
            next_probe = time.monotonic() + _PTY_PROBE_INTERVAL
        time.sleep(1)


def proc(pid):
    try:
        text = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        if text[0] == 'Z':
            return None  # An unreaped process has ended and cannot accept work.
        argv = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
        executable = argv[0].decode()
        agent = Path(executable).name
        if agent == 'codex' and len(argv) > 1 and argv[1] == b'mcp-server':
            agent = 'codex-support'  # Keep the parent edge for descendant CLI detection.
        if (agent == 'codex'
                and argv[1:] == [b'app-server', b'--listen', b'stdio://', b'']
                and re.fullmatch(r'/nix/store/[0-9a-z]{32}-codex-desktop-[^/]+/lib/chatgpt/resources/codex', executable)):
            try:
                if os.readlink(f'/proc/{pid}/exe') == executable:
                    agent = 'codex-support'  # Keep the parent edge; only exclude from actor count.
            except OSError:
                pass  # Unverified executable remains a possible harness actor.
        if agent == 'node' and len(argv) > 1:
            entry = Path(argv[1].decode())
            if not entry.is_absolute():
                entry = Path(f'/proc/{pid}/cwd').resolve() / entry
            entry = str(entry.resolve())
            if entry.endswith('/@openai/codex/bin/codex.js') or entry.endswith('/@anthropic-ai/claude-code/cli.js'):
                agent = 'codex' if '@openai/codex/' in entry else 'claude'
        return {'pid': int(pid), 'parent': int(text[1]), 'start': text[19],
                'agent': agent, 'boot': boot_id(),
                'wrapper': Path(executable).name == 'node' and agent in ('codex', 'claude'),
                'native': '/@openai/codex/' in executable and '/vendor/' in executable}
    except (OSError, ValueError, UnicodeError):
        return None


class Retirement:
    def __init__(self, args, config=None):
        self.args = args
        self.config = load_config() if config is None else config
        self.repo = Path(os.environ.get('RETIRE_REPO', self.config['off_duty']['path'])).expanduser().resolve()
        sibling = Path(__file__).resolve().parents[2] / 'spawn-agent'
        self.shared = Path(os.environ.get('RETIRE_SPAWN_SKILL', str(sibling))).expanduser() / 'scripts'
        # Resume selects only the socket from its validated private state.
        # Ambient tmux discovery is for fresh operations, never recovery.
        self.tmux = None if getattr(args, 'resume', None) else tmux_command(self.config)
        self.state = None
        self.path = None
        self.exit_verified = False
        self.observed_claude_reply = None

    def git(self, *args, raw=False):
        return checked(['git', '-C', self.repo, *args], strip=not raw)

    def require_publication(self, commit, remote_head):
        # A concurrent publication may already have advanced master.
        if run(['git', '-C', self.repo, 'merge-base', '--is-ancestor', commit, remote_head]).returncode:
            raise Stop('publication commit missing from private master')

    def fetch_master(self):
        """Return the fetched master commit, independent of remote fetch mappings."""
        ref = 'refs/retire-agent/fetch-' + uuid.uuid4().hex
        try:
            self.git('fetch', 'origin', '+refs/heads/master:' + ref)
            return self.git('rev-parse', '--verify', ref)
        finally:
            run(['git', '-C', self.repo, 'update-ref', '-d', ref])

    def private(self):
        urls = set(self.git('remote', 'get-url', '--all', 'origin').splitlines())
        urls.update(self.git('remote', 'get-url', '--push', '--all', 'origin').splitlines())
        expected = self.config['off_duty']['remote']
        if expected and urls != {expected}:
            raise Stop('origin does not match configured off_duty.remote')
        for url in urls:
            checker = os.environ.get('RETIRE_PRIVATE_CHECK')
            if checker:
                if run([checker, url]).returncode:
                    raise Stop('origin privacy not verified')
            else:
                match = re.fullmatch(r'(?:git@github\.com:|https://github\.com/)([\w.-]+/[\w.-]+?)(?:\.git)?', url)
                if not match:
                    raise Stop('unknown origin; privacy not verified')
                if checked(['gh', 'repo', 'view', 'https://github.com/' + match[1], '--json', 'isPrivate', '--jq', '.isPrivate']) != 'true':
                    raise Stop('origin is not private')

    def pane(self):
        rows = checked(self.tmux + ['list-panes', '-a', '-F', '#{pane_id}\t#{pane_pid}\t#{session_name}\t#{pane_current_path}'])
        for row in rows.splitlines():
            fields = row.split('\t')
            if fields[0] == self.args.pane:
                return fields
        raise PaneAbsent('pane disappeared from pinned server')

    def pin_live_pane(self):
        pane = pane_observation(self.tmux, self.args.pane)
        if (pane['pane_dead'] != '0' or not re.fullmatch(r'/dev/pts/[0-9]+', pane['pane_tty'])
                or not Path(pane['socket_path']).is_absolute()
                or any(not re.fullmatch(r'[1-9][0-9]*', pane[key])
                       for key in ('pane_pid', 'pid', 'start_time'))):
            raise Stop('live pane root, server or tty identity unavailable')
        anchor = {'root': live_process_pin(int(pane['pane_pid'])), 'server': live_process_pin(int(pane['pid'])),
                  'server_started': pane['start_time'], 'tty': pane['pane_tty']}
        return pane['socket_path'], anchor

    def pane_anchor(self):
        anchor = self.state.get('pane_anchor')
        if (not isinstance(anchor, dict) or not re.fullmatch(r'/dev/pts/[0-9]+', str(anchor.get('tty')))
                or not re.fullmatch(r'[1-9][0-9]*', str(anchor.get('server_started')))):
            raise Stop('handoff pending trustworthy pre-exit pane identity')
        root = require_process_pin(anchor.get('root'))
        if str(root['pid']) != self.state['identity']['pane_pid']:
            raise Stop('recorded pane root identity changed')
        require_process_pin(anchor.get('server'))
        return anchor

    def verify_live_pane(self):
        if self.pin_live_pane() != (self.state['socket'], self.pane_anchor()):
            raise Stop('live pane root or server identity changed')

    def start_exit_pty_hold(self):
        anchor = self.pane_anchor()
        self.verify_live_pane()
        # Resolve the device in the tmux server's mount namespace.
        tty = server_tty(anchor)
        fd = os.open(tty, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK | os.O_NOFOLLOW)
        try:
            self.verify_live_pane()  # The open descriptor belongs to the pinned live root.
            device = pty_descriptor(os.fstat(fd))
            verify_pty_device(anchor, device, '0')
            holder = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--hold-exit-pty',
                                       str(self.path), str(fd), str(os.getpid())],
                                      pass_fds=(fd,), start_new_session=True,
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.state['exit_pty'] = {'process': live_process_pin(holder.pid), 'fd': fd, 'device': device}
            self.persist()
        finally:
            os.close(fd)

    def verify_exit_pty_hold(self):
        hold = self.state.get('exit_pty')
        if not isinstance(hold, dict) or type(hold.get('fd')) is not int or hold['fd'] < 3:
            raise Stop('handoff pending trustworthy pre-exit tty hold')
        holder = require_process_pin(hold.get('process'))
        if process_ended(holder):
            raise Stop('pre-exit tty hold ended')
        descriptor = f"/proc/{holder['pid']}/fd/{hold['fd']}"
        if pty_descriptor(os.stat(descriptor)) != hold.get('device') or process_ended(holder):
            raise Stop('pre-exit tty hold changed')

    def uses_legacy_pane_identity(self):
        return 'pane_anchor' not in self.state and 'exit_pty' not in self.state

    def pin_legacy_live_pane(self):
        socket, anchor = self.pin_live_pane()
        identity = self.state['identity']
        root = anchor['root']
        # The earlier state pinned the harness start, but only the PID of a
        # separate wrapper root. Only the harness itself can supply both pins.
        if (socket != self.state['socket'] or str(root['pid']) != identity['pane_pid']
                or any(identity['process'][key] != value for key, value in root.items())):
            raise Stop('legacy pre-exit pane root or socket identity changed or incomplete')
        self.verify_identity()
        if self.pin_live_pane() != (socket, anchor):
            raise Stop('live pane root or server identity changed')
        self.state['pane_anchor'] = anchor
        self.persist()

    def exit_pane(self):
        if self.uses_legacy_pane_identity():
            pane = pane_observation(self.tmux, self.args.pane)
            if not pane['pane_pid']:
                raise Stop('legacy exit pending original pane PID or pre-exit tty proof')
            if pane['pane_pid'] != self.state['identity']['pane_pid']:
                raise Stop('reported pane root PID differs from the pin')
            if pane['pane_dead'] == '1' and self.actors(pane['pane_pid']):
                raise Stop('replacement actor found; exit notice withheld')
            return pane
        self.verify_exit_pty_hold()
        anchor = self.pane_anchor()
        pane = pane_observation(self.tmux, self.args.pane)
        if (pane['socket_path'] != self.state['socket'] or pane['pid'] != str(anchor['server']['pid'])
                or pane['start_time'] != anchor['server_started'] or process_ended(anchor['server'])):
            raise Stop('pinned tmux server identity changed')
        if pane['pane_tty'] != anchor['tty']:
            raise Stop('pane root was replaced')
        if pane['pane_pid'] and pane['pane_pid'] != str(anchor['root']['pid']):
            raise Stop('reported pane root PID differs from the pin')
        verify_pty_device(anchor, self.state['exit_pty']['device'], pane['pane_dead'])
        self.verify_exit_pty_hold()
        return pane

    def transport_env(self):
        environment = dict(os.environ, SPAWN_TMUX_SOCKET=self.state['socket'])
        environment.pop('SPAWN_TMUX_LABEL', None)
        return environment

    def load_screen_helper(self):
        source = (self.shared / 'tmux-message.py').resolve()
        spec = importlib.util.spec_from_file_location('retire_shared_screen', source)
        if spec is None or spec.loader is None:
            raise Stop('shared screen helper unavailable')
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        if (not callable(getattr(module, 'read_response_rows', None))
                or not callable(getattr(module, 'read_response_frame', None))
                or not isinstance(getattr(module, 'DeliveryError', None), type)):
            raise Stop('shared screen helper contract unavailable')
        self.screen = module

    def actors(self, root):
        processes = [p for path in Path('/proc').iterdir() if path.name.isdigit() and (p := proc(path.name))]
        descendants = {int(root)}
        while True:
            new = {p['pid'] for p in processes if p['parent'] in descendants}
            if new <= descendants:
                break
            descendants |= new
        actors = [p for p in processes if p['pid'] in descendants and p['agent'] in ('claude', 'codex', 'agy')]
        removed = set()
        for wrapper in actors:
            if not wrapper['wrapper']:
                continue
            cores = [p for p in actors if p['parent'] == wrapper['pid'] and p['agent'] == wrapper['agent'] and p['native']]
            if len(cores) <= 1:
                wrapper['cores'] = cores
                removed.update(p['pid'] for p in cores)
        return [p for p in actors if p['pid'] not in removed]

    def identity(self):
        fields = self.pane()
        actors = self.actors(fields[1])
        if len(actors) != 1:
            raise Stop('expected exactly one identifiable harness process')
        return {'process': actors[0], 'pane_pid': fields[1], 'session': fields[2], 'directory': fields[3]}

    def verify_identity(self):
        if self.identity() != self.state['identity']:
            raise Stop('pane/process identity changed')

    def native_binding(self):
        """Observe only the controller-selected peer through the shared reader."""
        self.verify_identity()
        process = self.state['identity']['process']
        actor = (process.get('cores') or [process])[0]
        directory = (Path(__file__).resolve().parents[2] / '_shared/native').resolve()
        names = ('harness_identity', 'codex_status', 'session_binding')
        for name in names:
            helper = directory / (name + '.py')
            if not helper.resolve().is_relative_to(directory):
                raise Stop('native session binding reader path changed')
            if not helper.is_file():
                raise Stop('native session binding reader unavailable at ' + str(helper))
            cached = sys.modules.get(name)
            if cached is not None and Path(getattr(cached, '__file__', '')).resolve() != helper.resolve():
                raise Stop('native session binding reader path changed')
        try:
            sys.path[:] = [str(directory)] + [entry for entry in sys.path if entry != str(directory)]
            from session_binding import ProcessPin, observe_native_session
            import harness_identity, codex_status, session_binding
            for module in (harness_identity, codex_status, session_binding):
                if Path(module.__file__).resolve() != (directory / (module.__name__ + '.py')).resolve():
                    raise Stop('native session binding reader path changed')
            pin = ProcessPin(actor['pid'], actor['start'], actor['boot'])
            proof = observe_native_session(process['agent'], pin)
        except Exception as error:
            raise Stop('native session binding reader failed for pinned PID') from error
        self.verify_identity()
        if not isinstance(proof, dict) or proof.get('state') != 'observed':
            reason = proof.get('reason', 'invalid_observation') if isinstance(proof, dict) else 'invalid_observation'
            raise Stop('pinned ' + process['agent'].capitalize() + ' native session binding unavailable: ' + str(reason))
        return proof

    def verify_native_session(self, session_id):
        if not isinstance(session_id, str) or not re.fullmatch(
                r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', session_id):
            raise Stop('handoff verified; exit pending verifiable native session UUID')
        proof = self.native_binding()
        if proof['session_id'] != session_id:
            raise Stop('handoff verified; pinned native session binding differs or unavailable')
        return proof

    def persist(self):
        save(self.path, self.state)

    def audit(self, action, **fields):
        record = {'event': self.state['id'], 'time': datetime.datetime.now(datetime.timezone.utc).isoformat(),
                  'pane': self.args.pane, 'target': self.args.pane, 'marker': self.state['id'], 'action': action, 'transport_exit': None, 'receipt_type': action,
                  'shard_path': self.state.get('shard'), 'exit_confirmed': self.exit_verified, **fields}
        path = self.path.with_suffix('.jsonl')
        with path.open('a') as ledger:
            path.chmod(0o600)
            ledger.write(json.dumps(record) + '\n')
            ledger.flush()
            os.fsync(ledger.fileno())

    def send(self, phase, payload):
        self.verify_identity()
        attempt = self.state.get(phase)
        if attempt:
            if attempt['status'] == 'delivered':
                return
            raise Stop(f'{phase} has an unresolved send; inspect receipt, never replay')
        if phase == 'offer':
            self.verify_native_session(self.state.get('native_session_id'))
        if phase == 'exit':
            preserved = object_record(self.git('show', self.state['shard_hash'], raw=True), 'preserved shard')
            self.verify_native_session(preserved.get('session_id', 'unknown'))
            if self.state.get('native_session_id') and preserved.get('session_id') != self.state['native_session_id']:
                raise Stop('handoff verified; shard differs from offered native session ID')
            self.verify_live_pane()
            self.verify_exit_pty_hold()
            if self.state.get('attested_claude_reply'):
                self.require_attested_reply()
        payload_path = self.path.parent / (self.state['id'] + '-' + phase + '.txt')
        payload_path.write_text(payload)
        payload_path.chmod(0o600)
        self.state[phase] = {'status': 'attempting', 'payload': str(payload_path)}
        if phase == 'offer':
            encoded = payload.encode()
            self.state[phase].update(payload_bytes=len(encoded), payload_sha256=hashlib.sha256(encoded).hexdigest(),
                                     marker_requests_exit=True)
        self.persist()  # A crash from here is ambiguous, never a resend.
        self.audit('send-attempt', phase=phase)
        control = []
        if phase == 'exit':
            control = ['--literal-exit'] if self.state['identity']['process']['agent'] == 'claude' else ['--typed-command']
            if self.state.get('attested_claude_reply'):
                control.extend(['--literal-exit-guard', Path(__file__).resolve().with_name('retire.sh'), self.path])
        try:
            result = run([self.shared / 'tmux-message.sh', 'send', self.args.pane,
                          *control, '--backoff', '--max-wait', '10', '--prompt-file', payload_path], env=self.transport_env())
        except subprocess.TimeoutExpired as error:
            self.state[phase].update(status='ambiguous', reason='sender-timeout; inspect before retry')
            self.persist()
            self.audit('sender-timeout', phase=phase, status='ambiguous')
            raise Stop(phase + ' timeout is ambiguous; inspect receipt before retry') from error
        try:
            report = json.loads(result.stdout if result.returncode == 0 else result.stderr)
        except ValueError:
            report = {'status': 'ambiguous', 'reason': 'sender did not return JSON'}
        if not isinstance(report, dict):
            raise Stop('malformed sender result; preserve attempted payload without replay')
        # Sender reports never include raw terminal text. Preserve pending_file.
        self.state[phase].update(report)
        if result.returncode == 0 and report.get('status') == 'delivered' and report.get('receipt') in ('submitted', 'queued', 'command'):
            self.state[phase]['status'] = 'delivered'
        elif result.returncode == 2 and not report.get('paste_attempted', True):
            self.state[phase]['status'] = 'deferred'
        else:
            self.state[phase]['status'] = 'ambiguous'
        self.persist()
        self.audit('sender-result', phase=phase, transport_exit=result.returncode,
                   receipt_type=report.get('receipt'), status=self.state[phase]['status'])
        if self.state[phase]['status'] != 'delivered':
            raise Stop(f'{phase} {self.state[phase]["status"]}; exact payload preserved')

    def offer_payload(self, event, shard, legacy=False):
        # legacy is the installed pre-change offer, not an intermediate PR commit.
        protocol = Path(__file__).resolve().parents[1] / 'references' / 'protocol.md'
        binding = ''
        if not legacy:
            proof = self.native_binding()
            session_id = proof['session_id']
            if self.state.get('native_session_id', session_id) != session_id:
                raise Stop('pinned native session changed before offer')
            self.state['native_session_id'] = session_id
            self.persist()
            binding = (f' The controller verified native session ID {session_id} for this pinned process. '
                       'Use that exact session_id in the assigned shard. If the session has changed, '
                       'report a blocker; do not infer another ID from cwd, environment, or newest files.')
        resources = '' if legacy else ' Retain handles for any running exec calls: yielding output is not completion. For every owned child process, verify actual exit or accepted transfer before claiming release; a parent shell ending does not prove its descendants ended. Stop only processes whose ownership and identity you verified.'
        if legacy:
            # Verification only. Never send or regenerate a historical offer as a new request.
            instruction = f'Event {event}. Stop product work; preserve operational recovery separately from any personal thanks. Read {protocol} and write {shard} using its complete JSON schema, event {event}, identity {json.dumps(self.state["identity"])}.{binding} Include date/session_id/harness/model/working_directory/tmux_window/role/landed_work/lessons/provenance, structured recovery and resources.{resources} Do not exit. After writing your shard, your ENTIRE final reply must be RETIRE-DONE-{event}, with no preface, suffix or extra lines. You may decline; your ENTIRE final reply must then be RETIRE-DECLINED-{event}, with no extra text, and the caller will author recovery with honest attribution.'
            waiting = ' Include waiting.decision and waiting.owner for the pending human decision.' if self.args.waiting else ''
            return f'Thank you for your work. Every agent at every tier is offered retirement and off-duty time. {instruction} Off-duty is not permission for product work.' + waiting
        instruction = (f'Event {event}. Stop product work. Read {protocol} and write {shard} using its '
                       f'complete JSON schema, event {event}, identity {json.dumps(self.state["identity"])}.{binding}'
                       f' Record the session and resource receipts only.{resources} '
                       'Do not exit yourself. To publish and keep this session open, reply only '
                       f'RETIRE-STAY-{event}. Before requesting exit later with RETIRE-EXIT-{event}, '
                       'release or transfer any resources acquired since publication and record receipts. '
                       f'To request exit after writing your shard, reply only RETIRE-DONE-{event}. '
                       'To decline writing the shard and request exit after the caller records the session '
                       f'with honest attribution, reply only RETIRE-DECLINED-{event}. Use no extra text.')
        offer = (Path(__file__).resolve().parents[1] / 'references' / 'offer.md').read_bytes().decode('utf-8')
        return offer + '\n' + instruction

    def observe_ambiguous_offer(self):
        """Permit observation after a proven offer input attempt, never a resend."""
        attempt = self.state.get('offer', {})
        expected = self.path.parent / (self.state['id'] + '-offer.txt')
        if (not self.args.resume or attempt.get('status') != 'ambiguous'
                or attempt.get('input_attempted') is not True
                or attempt.get('paste_attempted') is not True
                or type(attempt.get('enters')) is not int or attempt['enters'] < 1
                or attempt.get('input_method') != 'paste'
                or attempt.get('pane') != self.args.pane
                or attempt.get('payload') != str(expected)
                or expected.is_symlink() or not expected.is_file()):
            raise Stop('ambiguous offer lacks pinned positive input evidence; never replay')
        size, digest = attempt.get('payload_bytes'), attempt.get('payload_sha256')
        legacy = size is None and digest is None
        if legacy:
            original = self.offer_payload(self.state['id'], self.path.parent / (self.state['id'] + '.shard'), legacy=True).encode()
            size, digest = len(original), hashlib.sha256(original).hexdigest()
        if type(size) is not int or not 0 < size <= 65536 or not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
            raise Stop('ambiguous offer lacks original payload digest; never replay')
        descriptor = os.open(expected, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, 'rb') as offer:
            if not stat.S_ISREG(os.fstat(offer.fileno()).st_mode):
                raise Stop('preserved ambiguous offer must be a regular file')
            actual = offer.read(size + 1)
        if len(actual) != size or hashlib.sha256(actual).hexdigest() != digest:
            raise Stop('preserved ambiguous offer payload does not match pinned event')
        self.verify_identity()
        if legacy:
            attempt.update(payload_bytes=size, payload_sha256=digest, marker_requests_exit=False)
            self.persist()  # Only the exact previous-version offer can be upgraded.
        self.audit('ambiguous-offer-observe-only', phase='offer', status='ambiguous')

    def codex_final_marker(self, marker):
        """Confirm the pinned rollout's latest turn completed with this exact reply."""
        try:
            proof = self.native_binding()
            observation = proof.get('observation') or {}
            source = observation.get('rollout_path')
            if not isinstance(source, str):
                return False
            descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, 'rb') as rollout:
                size = os.fstat(rollout.fileno()).st_size
                if not stat.S_ISREG(os.fstat(rollout.fileno()).st_mode):
                    return False
                start = max(0, size - 8 * 1024 * 1024)
                rollout.seek(start)
                content = rollout.read(8 * 1024 * 1024 + 1)
            if not content.endswith(b'\n') or len(content) > 8 * 1024 * 1024:
                return False
            if start:
                content = content.split(b'\n', 1)[1]
            latest = None
            for line in content.splitlines():
                if len(line) > 1024 * 1024:
                    return False
                record = json.loads(line)
                if not isinstance(record, dict):
                    return False
                payload = record.get('payload') or {}
                if not isinstance(payload, dict):
                    return False
                if record.get('type') == 'event_msg':
                    if payload.get('type') == 'task_started':
                        latest = ('started', None)
                    elif payload.get('type') == 'task_complete':
                        latest = ('complete', payload.get('last_agent_message'))
                elif (record.get('type') == 'response_item' and payload.get('role') == 'assistant'
                      and latest and latest[0] == 'complete'):
                    latest = ('assistant_after_completion', None)
            return latest == ('complete', marker)
        except (Stop, OSError, ValueError, TypeError, IndexError, KeyError):
            return False

    def claude_final_reply(self, choice='DONE'):
        """Identify the current, complete reply from the pinned session's statusline path."""
        sid = self.state.get('native_session_id')
        binding = self.verify_native_session(sid)
        directory = Path(binding['status_dir'])
        # Statusline publishes an atomic snapshot. Do not infer a transcript from cwd.
        def read_tail(path, limit, *, whole=False):
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, 'rb') as stream:
                before = os.fstat(fd)
                if not stat.S_ISREG(before.st_mode) or (whole and before.st_size > limit):
                    raise Stop('Claude evidence is not a bounded regular file')
                start = max(0, before.st_size - limit)
                stream.seek(start)
                data = stream.read(limit + 1)
                after = os.fstat(fd)
                if len(data) != before.st_size - start or before.st_mtime_ns != after.st_mtime_ns:
                    raise Stop('Claude evidence changed while reading')
                return (data.split(b'\n', 1)[-1] if start else data), bool(start)

        snapshot_bytes, _ = read_tail(directory / (sid + '.status.json'), 65536, whole=True)
        snapshot = object_record(snapshot_bytes, 'Claude status snapshot')
        if snapshot.get('session_id') != sid or snapshot.get('schema_version') != 1:
            raise Stop('missing matching Claude statusline snapshot')
        if not isinstance(snapshot.get('transcript_path'), str):
            raise Stop('missing Claude transcript path')
        path = Path(snapshot['transcript_path'])
        roots = {(Path(p).parent.parent / 'projects').resolve() for p in binding['pointer_paths']}
        if (not path.is_absolute() or path.name != sid + '.jsonl'
                or path.parent.resolve().parent not in roots):
            raise Stop('Claude transcript outside pinned project history')
        tail, truncated = read_tail(path, 1024 * 1024)
        if not tail.endswith(b'\n'):
            raise Stop('incomplete Claude transcript tail')
        leaf = None
        attachment = None
        reply = None
        # A measured Claude tail places a prompt snapshot and session-level
        # bookkeeping after the final assistant text block.
        metadata = {'cost-state', 'session-owner', 'atis-latch', 'api-request-route'}
        before_reply_metadata = {'api-request', 'api-request-blob', 'api-request-shape',
                                 'data-flow-records', 'last-prompt', 'queue-operation'}
        valid_uuid = r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
        for line in reversed(tail.splitlines()):
            row = object_record(line, 'Claude transcript record')
            if row.get('sessionId') != sid:
                if reply is not None:
                    raise Stop('Claude final message block continuity unavailable')
                break
            kind = row.get('type')
            message = row.get('message')
            if isinstance(kind, str) and kind in metadata:
                continue
            if reply is not None:
                # The native writer records each API block on its own line.
                # Recognized bookkeeping cannot hide another block.
                if isinstance(kind, str) and kind in before_reply_metadata:
                    continue
                if kind == 'user' and row.get('isSidechain') is False:
                    return reply['uuid']
                if (kind == 'attachment' and row.get('isSidechain') is False
                        and isinstance(reply['first_parent'], str) and row.get('uuid') == reply['first_parent']):
                    return reply['uuid']
                if (kind != 'assistant' or row.get('isSidechain') is not False
                        or not isinstance(message, dict)):
                    raise Stop('Claude final message block continuity unavailable')
                message_id = message.get('id')
                if not isinstance(message_id, str) or not message_id:
                    raise Stop('Claude final message block continuity unavailable')
                if message_id != reply['message_id']:
                    return reply['uuid']
                content = message.get('content')
                if (not isinstance(content, list) or not content
                        or any(not isinstance(block, dict)
                               or block.get('type') not in ('thinking', 'redacted_thinking') for block in content)):
                    raise Stop('Claude final message contains additional non-thinking blocks')
                reply['first_parent'] = row.get('parentUuid')
                continue
            if kind == 'last-prompt' and leaf is None and attachment is None:
                leaf = row.get('leafUuid')
                if not isinstance(leaf, str) or not re.fullmatch(valid_uuid, leaf):
                    break
                continue
            if kind == 'attachment' and attachment is None:
                data = row.get('attachment')
                if (leaf is None or row.get('uuid') != leaf or row.get('isSidechain') is not False
                        or not isinstance(data, dict) or data.get('type') != 'prompt_snapshot'):
                    break
                attachment = row.get('parentUuid')
                if not isinstance(attachment, str) or not re.fullmatch(valid_uuid, attachment):
                    break
                continue
            expected_uuid = attachment if attachment is not None else leaf
            expected = [{'type': 'text', 'text': 'RETIRE-' + choice + '-' + self.state['id']}]
            reply_uuid = row.get('uuid')
            message_id = message.get('id') if isinstance(message, dict) else None
            if (kind == 'assistant' and row.get('isSidechain') is False
                    and isinstance(message, dict) and message.get('role') == 'assistant'
                    and message.get('stop_reason') == 'end_turn'
                    and message.get('content') == expected
                    and isinstance(message_id, str) and message_id
                    and (expected_uuid is None or expected_uuid == reply_uuid)
                    and isinstance(reply_uuid, str) and re.fullmatch(valid_uuid, reply_uuid)):
                reply = {'uuid': reply_uuid, 'message_id': message_id, 'first_parent': row.get('parentUuid')}
                continue
            break
        if reply is not None and not truncated:
            return reply['uuid']
        raise Stop('current Claude turn lacks the exact final retirement reply')

    def require_attested_reply(self):
        if self.state.get('attested_claude_reply') != self.claude_final_reply(self.state['disposition']):
            raise Stop('attested Claude reply changed')

    def claude_response_frame(self):
        try:
            frame = self.screen.read_response_frame(self.args.pane, self.state['socket'])
        except self.screen.DeliveryError as error:
            raise Stop('shared observation deferred: ' + error.reason) from error
        return frame if frame is not None else (None, None, None)

    def stay_visible(self):
        # Withdrawing permission is safe even when a suffix prevents positive
        # identification. A continuation after a preface may also withdraw.
        self.verify_identity()
        try:
            rows = self.screen.read_response_rows(self.args.pane, self.state['socket'])
        except self.screen.DeliveryError as error:
            raise Stop('cannot check for withdrawn consent: ' + error.reason) from error
        if rows is None:
            raise Stop('cannot check for withdrawn consent on an unknown frame')
        event = self.state['id']
        stay = re.compile(r'(?<![\w-])RETIRE-STAY-' + event + r'(?![\w-])')
        other = re.compile(r'^[●•] RETIRE-(?:DONE|DECLINED|EXIT)-' + event + r'\s*$')
        for row in reversed(rows):
            if stay.search(row):
                return True
            if other.fullmatch(row):
                break
        return False

    def observe(self):
        self.verify_identity()
        agent = self.state['identity']['process']['agent']
        prompt = None
        if agent == 'claude':
            rows, prompt, _ = self.claude_response_frame()
        else:
            try:
                rows = self.screen.read_response_rows(self.args.pane, self.state['socket'])
            except self.screen.DeliveryError as error:
                raise Stop('shared observation deferred: ' + error.reason) from error
        if rows is None:
            return None
        # Archived redraws can contain former UNSENT input; only current
        # rendered assistant rows can establish a new completion.
        event = self.state['id']
        # Only the final assistant block can establish disposition. The shared
        # API already excludes input; a Claude upper composer rule can remain.
        codex_footer_row = re.compile(
            r'(?:  |• )(?:Worked for (?:[1-9][0-9]*h )?(?:[1-9][0-9]*m )?[0-5]?[0-9]s [·•] )?'
            r'(?:(?:[01][0-9]|2[0-3]):[0-5][0-9]|(?:0?[1-9]|1[0-2]):[0-5][0-9] (?:AM|PM))')
        candidates = [i for i, row in enumerate(rows) if re.match(r'^[●•] ', row)]
        if not candidates:
            return None
        position = candidates[-1]
        marker = re.fullmatch(r'[●•] RETIRE-(DONE|DECLINED|STAY|EXIT)-' + event, rows[position].rstrip())
        # A bullet-shaped Codex duration row is visually indistinguishable
        # from another assistant reply. Ignore it only when the pinned native
        # rollout says the latest completed turn ended with this marker.
        if (not marker and agent == 'codex' and len(candidates) >= 2
                and codex_footer_row.fullmatch(rows[position].rstrip())):
            preceding = candidates[-2]
            native_marker = re.fullmatch(r'[●•] RETIRE-(DONE|DECLINED|STAY|EXIT)-' + event,
                                         rows[preceding].rstrip())
            if (native_marker and self.codex_final_marker('RETIRE-' + native_marker[1] + '-' + event)):
                position, marker = preceding, native_marker
                self.state['native_marker_witness'] = True
        if not marker or (marker[1] == 'EXIT' and not self.state.get('handoff_receipt')):
            return None
        tail = [row for row in rows[position + 1:]
                if row.strip() and not (len(row.strip()) >= 3 and set(row.strip()) == {'─'})]
        # Codex renders this measured UI duration/time line after a final reply
        # ("Worked for 2m 59s • 11:30 PM" or "• Worked for 19s • 19:35", with
        # hours for long turns, or the bare time for sub-minute turns).
        # It is not agent prose; permit one exact
        # footer only for pinned Codex.
        codex_footer = (agent == 'codex'
                        and len(tail) == 1
                        and codex_footer_row.fullmatch(tail[0].rstrip()))
        # Claude can render the duration alone or add a padded token row.
        # A token row is UI metadata, never a prerequisite for DONE.
        claude_statuses = {tail[1].rstrip()} if len(tail) > 1 else set()
        for fragment in tail[2:4]:
            # tmux may trim a space at a physical wrap boundary. Both joins
            # must still pass the anchored, measured status-row pattern.
            claude_statuses = {prefix + separator + fragment.rstrip()
                               for prefix in claude_statuses for separator in ('', ' ')}
        claude_footer = (agent == 'claude'
                         and 1 <= len(tail) <= 4
                         and re.fullmatch(r'✻ (?:Baked|Brewed|Churned|Cogitated|Cooked|Crunched|Sautéed|Worked) for (?:[0-5]?[0-9]s|[1-9][0-9]*m [0-5]?[0-9]s) · done (?:[1-9]|1[0-2]):[0-5][0-9] (?:AM|PM)', tail[0].rstrip())
                         and (len(tail) == 1 or any(re.fullmatch(_CLAUDE_TOKENS_ROW, status) for status in claude_statuses)
                              or any(re.fullmatch(_CLAUDE_VERSION_ROW, status) for status in claude_statuses)))
        # The shared reader ends at the Claude composer prompt, and the
        # measured Claude frame has its upper rule directly above it, so
        # rows[-1] is that rule. Only ASCII padding is trimmed: any other
        # trailing cell is content and keeps completion pending.
        # Read the clear hint or bare count by index. It must immediately
        # follow the marker and immediately precede the rule. Even a blank
        # or rule-only row between them keeps completion pending.
        rule = rows[-1].rstrip(' ')
        status = rows[position + 1].rstrip(' ') if position + 1 < len(rows) else ''
        claude_status = (prompt is not None
                         and position + 3 == len(rows)
                         and len(status) == len(rule) - 2
                         and self.claude_status_rendered(rows, position, prompt))
        if tail and not (codex_footer or claude_footer or claude_status):
            later_exit = marker[1] == 'EXIT' and self.state.get('published_claude_stay')
            retry_exit = later_exit and self.state.get('disposition') == 'EXIT' and self.state.get('attested_claude_reply')
            if not (agent == 'claude' and prompt is not None
                    and (getattr(self.args, 'attest_claude_footer', False) or retry_exit)
                    and (later_exit or marker[1] in ('DONE', 'STAY'))):
                return None
            reply = self.claude_final_reply(marker[1])
            if later_exit and reply == self.state['published_claude_stay']:
                raise Stop('exit requires a fresh Claude reply')
            again, current_prompt, _ = self.claude_response_frame()
            if again != rows or current_prompt != prompt or self.claude_final_reply(marker[1]) != reply:
                raise Stop('Claude response changed between observations')
            previous = self.state.get('attested_claude_reply')
            if previous is not None and previous != reply:
                raise Stop('attested Claude reply changed')
            self.observed_claude_reply = reply
        return marker[1]

    def claude_status_rendered(self, rows, position, prompt):
        """Confirm the same composer boundary and the status row's styling."""
        try:
            styled_rows, styled_prompt, raw = self.claude_response_frame()
        except Stop:
            return False
        if styled_prompt is None or len(styled_rows) != len(rows):
            return False
        if styled_rows[position:] != rows[position:] or styled_prompt != prompt:
            return False
        status = raw.splitlines()[position + 1]
        return (bool(re.fullmatch(_CLAUDE_CLEAR_HINT_SGR, status))
                or bool(re.fullmatch(_CLAUDE_BARE_TOKENS_SGR, status)))

    def validate_shard(self, path):
        if path.is_symlink() or not path.is_file() or path.resolve() != self.path.parent / (self.state['id'] + '.shard'):
            raise Stop('missing or unsafe unique shard')
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, 'rb') as shard:
            if not stat.S_ISREG(os.fstat(shard.fileno()).st_mode):
                raise Stop('pending shard must be a regular file')
            content = shard.read()
        data = json.loads(content.decode())
        if not isinstance(data, dict):
            raise Stop('shard must be a JSON object')
        if data.get('event') != self.state['id'] or data.get('identity') != self.state['identity']:
            raise Stop('shard event/identity mismatch')
        expected = 'caller' if self.args.caller_shard else 'agent'
        if data.get('author') != expected:
            raise Stop('shard must have honest author')
        if expected == 'caller':
            disposition = self.state.get('disposition')
            if disposition == 'DECLINED' and data.get('declined') is not True:
                raise Stop('caller shard must record declined=true; do not invent agent thanks')
            if disposition in ('DONE', 'STAY') and data.get('no_agent_shard') is not True:
                raise Stop('caller shard after DONE or STAY must record no_agent_shard=true')
            if data.get('declined') is True and data.get('no_agent_shard') is True:
                raise Stop('caller shard must name exactly one missing-shard cause')
            if not isinstance(data.get('caller_authored'), str) or not re.fullmatch(r'written by .+ on behalf of the session; Ted may resume it', data['caller_authored']):
                raise Stop('caller shard must mark its author and Ted resume authority')
            if not isinstance(data.get('exact_resume_command'), str) or not data['exact_resume_command'].strip():
                raise Stop('caller shard needs exact_resume_command for the tracker')
        for key in ('date', 'session_id', 'harness', 'model', 'working_directory', 'tmux_window', 'role', 'provenance'):
            if not isinstance(data.get(key), str) or not data[key].strip():
                raise Stop('shard requires ' + key)
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', data['date']) or not re.fullmatch(r'[\w.-]{1,128}', data['session_id']):
            raise Stop('invalid date/session identity')
        if expected == 'caller':
            command = caller_resume_command(data['harness'], data['session_id'], data['working_directory'])
            if data['exact_resume_command'] != command:
                raise Stop('caller resume command differs from pinned session')
        datetime.date.fromisoformat(data['date'])
        if data['session_id'] == 'unknown' and expected != 'caller':
            raise Stop('agent must establish its own session identity')
        if (data['session_id'] != 'unknown' and self.state.get('native_session_id')
                and data['session_id'] != self.state['native_session_id']):
            raise Stop('shard differs from offered native session ID')
        remote_head = self.fetch_master()
        for name in self.git('ls-tree', '-rz', '--name-only', remote_head, '--', 'waiting').split('\0'):
            if name == 'waiting/INDEX.md' or not name.endswith('.md'):
                continue
            try:
                prior = json.loads(self.git('show', remote_head + ':' + name))
            except ValueError:
                if len(data['session_id']) >= 8 and data['session_id'][:8].lower() in Path(name).name.lower():
                    raise Stop('legacy session shard exists; reconcile deliberately')
                continue
            if not isinstance(prior, dict):
                continue  # Foreign JSON has no claimed session metadata.
            if data['session_id'] != 'unknown' and prior.get('session_id') == data['session_id'] and prior.get('event') != data['event']:
                raise Stop('session already has a preserved shard')
        if data['harness'] != self.state['identity']['process']['agent'] or data['working_directory'] != self.state['identity']['directory']:
            raise Stop('shard harness/worktree identity differs')
        if 'exact_resume_command' in data and list(data)[-1] != 'exact_resume_command':
            raise Stop('optional native resume command must come last')
        if data.get('personal_thanks') and not data.get('thanks_provenance'):
            raise Stop('personal thanks require provenance')
        if expected == 'caller' and data.get('personal_thanks') and data.get('thanks_provenance') != 'quoted-agent':
            raise Stop('caller cannot invent agent personal thanks')
        resources = data.get('resources')
        if not isinstance(resources, list) or any(not isinstance(r, dict) or not r.get('name') or not r.get('receipt') or r.get('status') not in ('released', 'transferred') or (r['status'] == 'transferred' and not r.get('owner')) for r in resources):
            raise Stop('resources require release receipts or named transfer owners')
        return data, content

    def publish_receipt(self, receipt, content, session_id=None):
        with locked(self.common / 'retirement.lock'):
            self.publish_locked('receipts/' + receipt.name, content, session_id)

    def publish_locked(self, path, content, session_id=None):
        self.private()
        # Bind the publication tree to the validated snapshot, not a later read.
        blob = subprocess.run(['git', '-C', self.repo, 'hash-object', '--stdin'],
                              input=content, capture_output=True, timeout=45)
        if blob.returncode:
            raise Stop('cannot identify validated publication blob')
        oid = blob.stdout.decode('ascii').strip()
        helper = Path(__file__).resolve().parents[2] / '_shared/offduty-push.sh'
        command = [helper, '--repo', self.repo, '--source-root', self.records, '--expected-blob', oid]
        if session_id is not None:
            command += ['--build-index', Path(__file__).with_name('build-index.py'),
                        '--session-id', session_id, '--event-id', self.state['id']]
        command += [path, '-m', 'Preserve retirement ' + self.state['id']]
        result = run(command)
        if result.returncode or not re.fullmatch(r'[0-9a-f]{40,64}', result.stdout.strip()):
            raise Stop('private publication failed: ' + result.stderr.strip()[-500:])
        commit = result.stdout.strip()
        self.require_publication(commit, self.fetch_master())
        return commit, oid

    def flag_caller_shard(self, data):
        if self.state.get('caller_issue_synced'):
            return
        worktree = Path(self.config['projects_root']) / 'dotfiles' / 'master'
        if not worktree.is_dir() or not (worktree / '.git').exists():
            raise Stop('caller shard verified; dotfiles issue worktree unavailable')
        ditz = os.environ.get('RETIRE_DITZ') or shutil.which('ditz')
        if not ditz:
            raise Stop('caller shard verified; ditz unavailable')
        issue_id = 'retirement-caller-' + self.state['id']
        description = (f"Caller-authored retirement shard for session {data['session_id']}.\n"
                       f"Resume command: {data['exact_resume_command']}\n"
                       f"Private shard path: {self.repo / self.state['shard']}\n"
                       f"Provenance: {data['caller_authored']}\n")
        add = run([ditz, 'add', '--id=' + issue_id, '--ids-only', '--component=retirements',
                   '--desc-stdin', 'Resume caller-authored retirement ' + data['session_id']],
                  cwd=worktree, input=description)
        if add.returncode or add.stdout.strip() != issue_id:
            raise Stop('caller shard verified; dotfiles issue creation unconfirmed')
        shown = run([ditz, 'show', '--json', issue_id], cwd=worktree)
        if shown.returncode:
            raise Stop('caller shard verified; dotfiles issue inspection failed')
        issue = object_record(shown.stdout, 'caller retirement issue')
        if issue.get('id') != issue_id or issue.get('component') != 'retirements' or issue.get('desc') != description.strip():
            raise Stop('caller shard verified; dotfiles issue content differs')
        synced = run([ditz, 'sync'], cwd=worktree)
        if synced.returncode:
            raise Stop('caller shard verified; dotfiles ditz sync failed')
        self.state['caller_issue_synced'] = issue_id
        self.persist()
        self.audit('caller-issue-synced', issue_id=issue_id)

    def ended(self):
        original = self.state['identity']['process']
        if not process_ended(original):
            return False
        for core in original.get('cores', []):
            if not process_ended(core):
                return False
        if 'exit' not in self.state:
            return True  # Prevent input after an independent exit.
        if not self.uses_legacy_pane_identity() and not process_ended(self.pane_anchor()['root']):
            return False
        try:
            return self.exit_pane()['pane_dead'] == '1'
        except PaneAbsent:
            return False  # An absent pane cannot supply the exit notice.

    def exit_notices(self, session_id, *, before=None):
        """Return counts by notice form and whether the model footer verifies.

        A supplied plain baseline marks an after-exit read. A plain increase
        can short-circuit without obtaining any model evidence.
        """
        # Raw pane bytes stay in memory. Only an exact native resume command
        # naming the immutable shard's UUID can establish this lifecycle receipt.
        if not re.fullmatch(_SESSION_UUID, session_id):
            raise Stop('handoff verified; exit pending verifiable native session UUID')
        process = self.state['identity']['process']
        agent = process['agent']
        command = {'codex': 'codex resume ', 'claude': 'claude --resume '}.get(agent)
        if command is None:
            raise Stop('handoff verified; native exit notice unsupported')
        frame = checked(self.tmux + ['capture-pane', '-p', '-J', '-S', '-', '-t', self.args.pane], strip=False)
        prefix = (r'^Token usage: [^\n]+\nTo continue this session, run:[ \t]*\n' if agent == 'codex'
                  else r'^Resume this session with:[ \t]*\n')
        plain_pattern = re.compile(prefix + r'[ \t]*' + re.escape(command) + r'(?i:' + re.escape(session_id) + r')[ \t]*$',
                                   re.MULTILINE)
        counts = {'plain': len(plain_pattern.findall(frame)), 'model': 0}
        if agent == 'codex':
            return counts, False
        if before is not None and counts['plain'] > before:
            return counts, False
        model_command = (r'claude ' + _CLAUDE_MODEL_OPTION + r'--resume '
                         + r'(?i:' + re.escape(session_id) + r')[ \t]*\n')
        try:
            styled = checked(self.tmux + ['capture-pane', '-e', '-p', '-J', '-S', '-', '-t', self.args.pane], strip=False)
        except (Stop, OSError, subprocess.SubprocessError) as error:
            if before is None:
                raise Stop('handoff verified; unable to capture Claude model exit notice baseline') from error
            return counts, False
        models = list(re.finditer(_CLAUDE_EXIT_HEADER + model_command, styled, re.MULTILINE))
        counts['model'] = len(models)
        if before is None or not models:
            return counts, False
        # A shell or wrapper can retain a footer from an earlier harness run.
        # Require the pinned harness itself to be the root that tmux saw exit.
        pane_pid = self.state['identity']['pane_pid']
        if str(process['pid']) != pane_pid:
            return counts, False

        # tmux clips its default dead-pane row to the pane width, even with
        # -J. Reconstruct that exact row from tmux's own exit metadata.
        try:
            pane = self.exit_pane()
        except (Stop, OSError, subprocess.SubprocessError):
            return counts, False
        dead = pane['dead_metadata'].split('|')
        if len(dead) != 4 or dead[:2] != ['1', '0'] or not dead[2].isdigit() or not dead[3]:
            return counts, False
        width = int(dead[2])
        if width < len(_TMUX_DEAD_PANE_PREFIX):
            return counts, False
        marker = (_TMUX_DEAD_PANE_PREFIX + dead[3] + ')')[:width]
        tail = r'(?:[ \t]*\n)*\x1b\[0m' + re.escape(marker) + r'[ \t]*\n(?:[ \t]*\n)*'
        return counts, bool(re.fullmatch(tail, styled[models[-1].end():]))

    @staticmethod
    def exit_requested(state):
        attempt = state.get('exit', {})
        requested = ((attempt.get('status') == 'delivered' and attempt.get('receipt') in ('command', 'submitted', 'queued'))
                     or (attempt.get('status') == 'ambiguous' and attempt.get('input_attempted') is True))
        if not requested or type(attempt.get('enters')) is not int or attempt['enters'] < 1:
            return False  # Typed characters or a pre-input deferral are not an exit request.
        return True

    def fresh_exit_notice(self, session_id):
        if not self.exit_requested(self.state):
            return False
        baseline = self.state.get('exit_notice')
        if not isinstance(baseline, dict) or baseline.get('session_id') != session_id:
            raise Stop('handoff verified; missing trustworthy pre-request exit notice baseline')
        if 'plain' in baseline or 'model' in baseline:
            plain_before, model_before = baseline.get('plain'), baseline.get('model')
        else:
            plain_before, model_before = baseline.get('before'), 0
        if any(type(count) is not int or count < 0 for count in (plain_before, model_before)):
            raise Stop('handoff verified; missing trustworthy pre-request exit notice baseline')
        try:
            counts, model_footer = self.exit_notices(session_id, before=plain_before)
            fresh = counts['plain'] > plain_before or (model_footer and counts['model'] > model_before)
            if not fresh:
                return False
            pane_after = self.exit_pane()  # Recheck continuity across the capture commands.
            if pane_after['pane_dead'] != '1':
                return False
            # Legacy model evidence needs the controller's attestation on this
            # invocation. The audit record is history.
            if model_footer and 'model' not in baseline:
                if not self.args.attest_single_harness_pane:
                    raise Stop('Legacy model exit notice requires --attest-single-harness-pane on resume. '
                               'See the SKILL.md recovery section "Recover a pending exit on a retained pane".')
                self.state['attested_single_harness_pane'] = True
                self.persist()
                self.audit('single-harness-pane-attested')
            return True
        except PaneAbsent:
            return False  # Process end without a retained notice is not retirement.

    def load_resume(self):
        state = state_record(self.path.read_text())
        if not re.fullmatch(r'[0-9a-f]{32}', state['id']) or self.path.stem != state['id']:
            raise Stop('invalid retirement event identity')
        # An old launch transaction may only finish observing a prior exit.
        observing = (self.args.mode == 'retire' and re.fullmatch(r'handoff:(codex|claude):.+', state['mode'])
                     and state.get('handoff_receipt') and self.exit_requested(state)
                     and not getattr(self.args, 'retry_deferred', None)
                     and not getattr(self.args, 'caller_shard', False) and not state.get('spawn'))
        if state['pane'] != self.args.pane or (state['mode'] != self.args.mode and not observing):
            raise Stop('resume pane/mode differs')
        if state.get('attested_claude_reply') and state.get('disposition') != 'DONE':
            if not (state.get('disposition') == 'EXIT' and state.get('handoff_receipt')
                    and state.get('published_claude_stay') and state['published_claude_stay'] != state['attested_claude_reply']):
                raise Stop('footer attestation requires an agent-authored DONE reply or a fresh EXIT after STAY')
        if state.get('shard') and not re.fullmatch(r'waiting/[\w.-]+\.md', state['shard']):
            raise Stop('invalid preserved shard path')
        if state.get('handoff_receipt') and state['handoff_receipt'] != 'receipts/' + state['id'] + '.json':
            raise Stop('invalid preserved receipt path')
        if state.get('handoff_receipt') and (not state.get('shard') or not re.fullmatch(r'[0-9a-f]{40,64}', state.get('shard_hash', ''))):
            raise Stop('malformed retirement handoff evidence')
        self.state = state
        self.tmux = ['tmux', '-S', state['socket']]

    def execute(self):
        self.private()  # No control send to an unverified destination.
        if not os.access(self.shared / 'tmux-message.sh', os.X_OK):
            raise Stop('shared sender missing or not executable')
        self.load_screen_helper()
        common = Path(self.git('rev-parse', '--git-common-dir'))
        if not common.is_absolute():
            common = self.repo / common
        self.common = common
        directory = common / 'retirements'
        directory.mkdir(mode=0o700, exist_ok=True)
        directory.chmod(0o700)
        if self.args.resume:
            requested = Path(self.args.resume)
            self.path = requested.resolve()
            if self.path.parent != directory.resolve() or requested.is_symlink():
                raise Stop('resume requires the private state path from this repository')
            self.load_resume()
        else:
            if self.args.caller_shard:
                raise Stop('caller shard requires deliberate --resume')
            with locked(self.common / 'retirement.lock'):
                socket, anchor = self.pin_live_pane()
                self.tmux = ['tmux', '-S', socket]
                identity = self.identity()
                if (identity['pane_pid'] != str(anchor['root']['pid'])
                        or self.pin_live_pane() != (socket, anchor)):
                    raise Stop('live pane root or server identity changed')
                # The private directory also holds foreign publication receipts.
                # Only generated event filenames belong to this state protocol.
                history = [(path, state_record(path.read_text())) for path in directory.glob('*.json')
                           if re.fullmatch(r'[0-9a-f]{32}\.json', path.name)]
                for existing, previous in history:
                    if existing.stem != previous['id']:
                        raise Stop('malformed historical retirement event identity')
                for existing, previous in history:
                    if previous['identity'] == identity and previous.get('status') != 'retired':
                        raise Stop('existing attempt requires --resume ' + str(existing))
                event = uuid.uuid4().hex
                self.path = directory / (event + '.json')
                self.state = {'id': event, 'pane': self.args.pane, 'identity': identity, 'socket': socket,
                              'pane_anchor': anchor, 'mode': self.args.mode, 'status': 'requesting'}
                self.persist()
        self.event_lock = (directory / (self.state['id'] + '.lock')).open('a')
        try:
            fcntl.flock(self.event_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Stop('same retirement event already active')
        if self.args.resume:
            self.load_resume()  # Another controller may have advanced state before this lock.
        if getattr(self.args, 'attest_claude_footer', False):
            if (self.state['identity']['process']['agent'] != 'claude'
                    or self.state.get('offer', {}).get('status') not in ('delivered', 'ambiguous')
                    or self.state.get('exit') or self.state.get('disposition') == 'DECLINED'
                    or (not self.state.get('attested_claude_reply')
                        and not (self.state.get('published_claude_stay') and self.state.get('handoff_receipt')
                                 and self.state.get('disposition') == 'STAY')
                        and (self.state.get('disposition') or self.state.get('handoff_receipt')))
                    or not self.state.get('pane_anchor') or not self.state.get('native_session_id')):
                raise Stop('footer attestation requires the original live Claude offer before exit')
        if self.state.get('attested_claude_reply') and self.args.caller_shard:
            raise Stop('footer attestation requires the original agent-authored handoff')
        self.event_owned = True
        event = self.state['id']
        self.records = directory / (event + '.publication')
        if self.records.is_symlink():
            raise Stop('unsafe event publication directory')
        self.records.mkdir(mode=0o700, exist_ok=True)
        self.records.chmod(0o700)
        receipt = self.records / 'receipts' / (event + '.json')
        receipt.parent.mkdir(mode=0o700, exist_ok=True)
        if receipt.parent.is_symlink():
            raise Stop('receipt directory must not be a symlink')
        if receipt.is_symlink():
            raise Stop('receipt must not be a symlink')
        if receipt.exists():
            stored = receipt_record(receipt.read_text())
            if stored['event'] != event:
                raise Stop('local retirement receipt event differs')
        if not self.state.get('offer'):
            initial = save(receipt, {'event': event, 'status': 'retirement-requested', 'mode': self.state['mode']})
            self.publish_receipt(receipt, initial)  # Local presence is not a remote receipt.
        shard = directory / (event + '.shard')
        if self.args.retry_deferred:
            phase = self.args.retry_deferred
            attempt = self.state.get(phase, {})
            if attempt.get('status') != 'deferred' or attempt.get('paste_attempted', True):
                raise Stop('retry is allowed only for proven no-paste deferral')
            if phase == 'exit' and self.uses_legacy_pane_identity():
                raise Stop('handoff pending trustworthy pre-exit pane identity')
            if phase == 'exit' and self.ended():
                raise Stop('original process already ended; no retry into shell/replacement')
            del self.state[phase]
            self.persist()
        if not self.state.get('handoff_receipt'):
            if not self.args.caller_shard:
                ambiguous_offer = self.state.get('offer', {}).get('status') == 'ambiguous'
                if ambiguous_offer:
                    self.observe_ambiguous_offer()  # Recheck even a cached DONE before publication.
                if self.state.get('disposition') == 'DONE' and self.stay_visible():
                    # Re-observe STAY under the full publication rules. An old
                    # DONE witness cannot establish the replacement choice.
                    self.state.pop('attested_claude_reply', None)
                    self.state.pop('native_marker_witness', None)
                    self.state['disposition'] = None
                    self.persist()
                if ambiguous_offer or self.state.get('disposition') not in ('DONE', 'STAY'):
                    if not ambiguous_offer:
                        self.send('offer', self.offer_payload(event, shard))
                    deadline = time.monotonic() + self.args.wait
                    disposition = None
                    while time.monotonic() < deadline:
                        disposition = self.observe()
                        if disposition:
                            break
                        time.sleep(min(self.args.poll, max(0, deadline - time.monotonic())))
                    if disposition is None:
                        disposition = self.observe()  # Include the final polling interval.
                    if (getattr(self.args, 'attest_claude_footer', False)
                            and disposition in ('DONE', 'STAY')
                            and not (self.observed_claude_reply or self.state.get('attested_claude_reply'))):
                        raise Stop('unfamiliar Claude footer attestation could not be established')
                    self.state['disposition'] = disposition
                    if not self.observed_claude_reply:
                        self.persist()
                    self.audit('completion-observed', disposition=disposition)
                    if ambiguous_offer and disposition:
                        self.audit('ambiguous-offer-completion-observed', disposition=disposition,
                                   status='ambiguous', receipt_type='assistant-final-marker')
                    if disposition not in ('DONE', 'STAY'):
                        raise Stop('agent declined; author caller shard then --resume --caller-shard' if disposition == 'DECLINED' else 'DONE not observed; resume observes, never resends')
                if self.state.get('disposition') in ('DONE', 'STAY') and not shard.exists() and not shard.is_symlink():
                    if self.observed_claude_reply or self.state.get('attested_claude_reply'):
                        raise Stop('footer attestation requires the original agent-authored shard; preserve the pending event')
                    self.state['agent_shard_missing'] = True
                    self.persist()
                    raise Stop('agent left no shard; author caller shard then --resume --caller-shard')
            else:
                if self.state.get('disposition') not in ('DECLINED', 'DONE', 'STAY'):
                    raise Stop('caller continuation requires observed decline or missing agent shard')
                if self.state['disposition'] in ('DONE', 'STAY') and self.state.get('agent_shard_missing') is not True:
                    raise Stop('caller continuation requires recorded missing agent shard')
                if self.state.get('offer', {}).get('status') == 'ambiguous':
                    self.observe_ambiguous_offer()
                    if self.observe() != self.state['disposition']:
                        raise Stop('caller continuation requires current observed agent decline' if self.state['disposition'] == 'DECLINED'
                                   else 'caller continuation requires current observed agent ' + self.state['disposition'])
            self.verify_identity()
            with locked(self.common / 'retirement.lock'):  # Unique session publication.
                data, content = self.validate_shard(shard)
                new_reply = self.observed_claude_reply and not self.state.get('attested_claude_reply')
                if new_reply and self.state['disposition'] == 'STAY':
                    # Publication only. Never install this UUID as an exit witness.
                    if data['session_id'] != self.state['native_session_id']:
                        raise Stop('attested reply and agent shard name different sessions')
                    if self.claude_final_reply('STAY') != self.observed_claude_reply:
                        raise Stop('attested Claude reply changed')
                    self.state['published_claude_stay'] = self.observed_claude_reply
                    self.audit('controller-attested-footer', disposition='STAY',
                               reply_uuid=self.observed_claude_reply)
                elif new_reply:
                    self.state['attested_claude_reply'] = self.observed_claude_reply
                if self.state.get('attested_claude_reply'):
                    if data['session_id'] != self.state['native_session_id']:
                        raise Stop('attested reply and agent shard name different sessions')
                    self.require_attested_reply()
                    if new_reply:
                        self.persist()
                        self.audit('controller-attested-footer', disposition='DONE',
                                   reply_uuid=self.state['attested_claude_reply'])
                if self.state.get('native_marker_witness'):
                    disposition = self.state.get('disposition')
                    if disposition not in ('DONE', 'DECLINED', 'STAY') or not self.codex_final_marker('RETIRE-' + disposition + '-' + event):
                        raise Stop('native final marker no longer current before handoff publication')
                waiting = self.records / 'waiting'
                waiting.mkdir(mode=0o700, exist_ok=True)
                if waiting.is_symlink():
                    raise Stop('waiting directory must not be a symlink')
                canonical = waiting / (data['date'] + '-' + data['session_id'][:12] + '-retire-' + event + '.md')
                if canonical.is_symlink() or (canonical.exists() and canonical.read_bytes() != content):
                    raise Stop('canonical shard already exists with different content')
                atomic_bytes(canonical, content)
                self.state['shard'] = 'waiting/' + canonical.name
                shard_commit, self.state['shard_hash'] = self.publish_locked(
                    self.state['shard'], content, data['session_id'])
                published = save(receipt, {'event': event, 'shard': self.state['shard'], 'commit': shard_commit,
                                           'author': data['author'], 'status': 'handoff-verified',
                                           'verified_at': datetime.datetime.now(datetime.timezone.utc).isoformat()})
                self.publish_locked('receipts/' + receipt.name, published, data['session_id'])
                self.state['handoff_receipt'] = 'receipts/' + receipt.name
                self.persist()
                self.audit('handoff-receipt', shard_path=self.state['shard'], receipt_path=self.state['handoff_receipt'])
        # Trust the publication named in the receipt, never a mutable local copy.
        with locked(self.common / 'retirement.lock'):
            self.private()
            remote_head = self.fetch_master()
            record = receipt_record(self.git('show', remote_head + ':' + self.state['handoff_receipt']))
            if record.get('event') != event or record.get('shard') != self.state['shard'] or not re.fullmatch(r'[0-9a-f]{40,64}', record.get('commit', '')):
                raise Stop('private handoff receipt changed or missing')
            if record.get('status') not in ('handoff-verified', 'pending-exit', 'retired'):
                raise Stop('private receipt does not establish handoff')
            self.require_publication(record['commit'], remote_head)
            entry = self.git('ls-tree', remote_head, '--', self.state['shard'])
            if not entry.startswith('100644 blob '):
                raise Stop('published shard missing from private master')
            evidence = run(['git', '-C', self.repo, 'rev-parse', '--verify', record['commit'] + ':' + self.state['shard']])
            if evidence.returncode:
                raise Stop('private receipt commit lacks preserved shard path')
            if evidence.stdout.strip() != self.state['shard_hash']:
                raise Stop('private receipt commit contains different shard bytes')
        preserved = object_record(self.git('show', self.state['shard_hash'], raw=True), 'preserved shard')
        session_id = preserved.get('session_id')
        if not isinstance(session_id, str) or preserved.get('event') != event:
            raise Stop('publication lacks the expected session or event')
        self.verified_receipt = record
        self.published_session = session_id
        if preserved.get('author') == 'caller':
            self.flag_caller_shard(preserved)
        exit_evidence = {'process_exit': 'original-process-and-recorded-native-core-ended',
                         'exit_notice_session': session_id}
        if not self.state.get('exit'):
            if record['status'] == 'retired':
                raise Stop('published retirement lacks a recorded exit request')
            choice = self.state.get('disposition')
            # A newer STAY withdraws consent, including after a no-paste deferral.
            # Save it so a redraw cannot restore the previous exit request.
            if choice in ('DONE', 'DECLINED', 'EXIT') and not self.ended() and self.stay_visible():
                self.state['disposition'] = 'STAY'
                self.state.pop('attested_claude_reply', None)
                self.persist()
                self.audit('exit-request-withdrawn', disposition='STAY')
                choice = 'STAY'
            elif (choice in ('DONE', 'DECLINED') and not self.ended()
                  and not self.state.get('attested_claude_reply') and self.observe() != choice):
                # A saved choice can finish publication. It cannot prove current
                # consent after a conversation or redraw hid a withdrawal.
                choice = None
            if (self.state.get('offer', {}).get('marker_requests_exit') is not True
                    or choice not in ('DONE', 'DECLINED')):
                # A controller-attested Claude reply already includes an exit choice.
                if choice != 'DONE' or not self.state.get('attested_claude_reply'):
                    self.observed_claude_reply = None
                    if not self.args.resume or self.observe() != 'EXIT':
                        if choice == 'STAY' and record['status'] == 'pending-exit':
                            # A previous deferral is no longer an outstanding exit request.
                            record.update(status='handoff-verified', exit='not-attempted')
                            receipt = self.records / self.state['handoff_receipt']
                            self.publish_receipt(receipt, save(receipt, record), session_id)
                        raise Stop('publication preserved without an explicit exit request')
                    if self.observed_claude_reply:
                        # Only the new EXIT witness may guard sender input.
                        self.state['disposition'] = 'EXIT'
                        self.state['attested_claude_reply'] = self.observed_claude_reply
                        self.require_attested_reply()
                        self.persist()
                    choice = 'EXIT'
                    self.audit('exit-request-observed', disposition=choice)
            self.leave_requested = True
            if self.uses_legacy_pane_identity():
                self.pin_legacy_live_pane()
            if self.ended():
                raise Stop('handoff verified; original ended before exit request, fresh notice unavailable')
            self.verify_native_session(session_id)
            if self.state.get('native_marker_witness'):
                if not self.codex_final_marker('RETIRE-' + choice + '-' + event):
                    raise Stop('handoff verified; native final marker no longer current')
            if self.state.get('native_session_id') and session_id != self.state['native_session_id']:
                raise Stop('handoff verified; shard differs from offered native session ID')
            self.start_exit_pty_hold()
            counts, _ = self.exit_notices(session_id)
            self.state['exit_notice'] = {'session_id': session_id, **counts}
            self.verify_live_pane()
            self.persist()  # Save the counts before any exit input, for safe resume.
            try:
                self.send('exit', '/exit' if self.state['identity']['process']['agent'] != 'agy' else '/quit')
            except Stop:
                if not self.state.get('exit'):
                    raise
                if self.state['exit']['status'] == 'deferred' and not self.ended():
                    raise Stop('exit deferred before submission; --resume STATE --retry-deferred exit')
        deadline = time.monotonic() + self.args.wait
        while not (self.ended() and self.fresh_exit_notice(session_id)):
            if time.monotonic() >= deadline:
                raise Stop('handoff verified; retirement pending original process end and fresh same-session exit notice')
            time.sleep(.25)
        self.exit_verified = True  # Current process+notice pair, never loaded state authority.
        self.state['status'] = 'retired'
        self.state['verified_retirement'] = exit_evidence
        self.persist()
        receipt = self.records / self.state['handoff_receipt']
        record['status'] = 'retired'
        record.update(exit_evidence)
        record['verified_at'] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        self.publish_receipt(receipt, save(receipt, record), session_id)
        self.state.pop('exit_pty', None)  # The helper releases its PTY after publication.
        self.persist()
        self.audit('original-exit-confirmed', exit_confirmed=True, shard_path=self.state['shard'])
        print(json.dumps({'status': 'retired', 'state': str(self.path), 'receipt': self.state['handoff_receipt']}))

    def record_pending(self):
        if not self.state or not getattr(self, 'event_owned', False):
            return
        records = getattr(self, 'records', None)
        if records is None or records.is_symlink() or (records / 'receipts').is_symlink():
            return  # An unsafe or uninitialized publication stage must remain untouched.
        if self.state.get('status') == 'retired' and not self.exit_verified:
            return  # Preserve historical remote evidence; cached/forged state cannot republish it.
        if self.state.get('shard') and not hasattr(self, 'verified_receipt'):
            return  # A failed publication or revalidation cannot authorize another write.
        receipt = self.records / 'receipts' / (self.state['id'] + '.json')
        if receipt.is_symlink() or not receipt.exists():
            return
        if self.state.get('handoff_receipt'):
            if not self.state.get('exit') and not getattr(self, 'leave_requested', False):
                return  # Publication alone does not request exit or change the receipt.
            record = self.verified_receipt
        else:
            record = receipt_record(receipt.read_text())
            if record['event'] != self.state['id'] or not self.state.get('offer'):
                return
        record['status'] = 'retired' if self.exit_verified else ('pending-exit' if self.state.get('handoff_receipt') else 'pending-handoff')
        record['offer'] = self.state.get('offer', {}).get('status', 'not-attempted')
        record['exit'] = self.state.get('exit', {}).get('status', 'not-attempted')
        self.publish_receipt(receipt, save(receipt, record), getattr(self, 'published_session', None))


def verify_attested_exit(path):
    state = state_record(path.read_text())
    args = argparse.Namespace(pane=state['pane'], mode='retire', resume=str(path))
    retirement = Retirement(args)
    retirement.path = path
    retirement.load_resume()
    state = retirement.state
    if (state['identity']['process']['agent'] != 'claude' or not state.get('attested_claude_reply')
            or state.get('disposition') not in ('DONE', 'EXIT') or not state.get('handoff_receipt')
            or state.get('exit', {}).get('status') != 'attempting'):
        raise Stop('attested exit guard requires the active retirement attempt')
    retirement.verify_live_pane()
    retirement.verify_exit_pty_hold()
    retirement.require_attested_reply()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('pane')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--retire', action='store_true')
    modes.add_argument('--waiting', action='store_true')
    parser.add_argument('--resume')
    parser.add_argument('--attest-claude-footer', action='store_true',
                        help='on an ordinary retirement resume, corroborate an unfamiliar footer with the native final reply')
    parser.add_argument('--attest-single-harness-pane', action='store_true',
                        help='attest one harness invocation in a legacy Claude pane on resume')
    parser.add_argument('--caller-shard', action='store_true')
    parser.add_argument('--retry-deferred', choices=('offer', 'exit'))
    parser.add_argument('--wait', type=float, default=300)
    parser.add_argument('--poll', type=float, default=60)
    args = parser.parse_args()
    if args.attest_claude_footer and (not args.resume or args.waiting
                                     or args.caller_shard or args.retry_deferred):
        parser.error('--attest-claude-footer requires an ordinary retirement resume without retry or caller substitution')
    if args.attest_single_harness_pane and not args.resume:
        parser.error('--attest-single-harness-pane requires --resume')
    try:
        config = load_config()
    except (OSError, ValueError) as error:
        parser.error('agent-skills config: ' + str(error))
    if (args.retry_deferred or args.caller_shard) and not args.resume:
        parser.error('caller shard and deferred retry require --resume')
    if not re.fullmatch(r'%[0-9]+', args.pane) or not 0 < args.wait <= 1800 or not 0 < args.poll <= 90:
        parser.error('stable %pane and wait in (0,1800] required')
    args.mode = 'waiting' if args.waiting else 'retire'
    try:
        retirement = Retirement(args, config=config)
    except (OSError, ValueError) as error:
        parser.error('agent-skills config: ' + str(error))
    try:
        retirement.execute()
    except (Stop, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
        try:
            if getattr(retirement, 'event_owned', False):
                retirement.audit('failure-or-deferral', failure_type=type(error).__name__)
            retirement.record_pending()
        except (Stop, OSError, ValueError, KeyError, subprocess.TimeoutExpired):
            pass  # Primary failure and exact outgoing state are retained locally.
        print(json.dumps({'status': 'pending', 'reason': str(error), 'state': str(retirement.path) if retirement.path else None}), file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--verify-attested-exit':
        try:
            verify_attested_exit(Path(sys.argv[2]))
        except (Stop, OSError, ValueError, KeyError, subprocess.TimeoutExpired):
            sys.exit(2)
        sys.exit(0)
    if len(sys.argv) == 5 and sys.argv[1] == '--hold-exit-pty':
        try:
            hold_exit_pty(Path(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]))
        except (Stop, OSError, ValueError, KeyError, subprocess.TimeoutExpired):
            sys.exit(2)
        sys.exit(0)
    sys.exit(main())

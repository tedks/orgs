#!/usr/bin/env python3
"""Behavioral tests; isolated tmux server, local bare private Git, no models/network."""
from contextlib import contextmanager
import json
import importlib.util
import html
import os
from pathlib import Path
import re
import signal
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import termios
import time
import tty
import unittest
from unittest.mock import patch
from types import SimpleNamespace
import uuid

sys.dont_write_bytecode = True

HERE = Path(__file__).resolve().parent
SHARED = Path(os.environ.get('RETIRE_TEST_SHARED_SCRIPTS', str(HERE.parents[1] / 'spawn-agent' / 'scripts')))
# Sanitized real Claude Code 2.1.332 rows from the marker down (see its header).
# Read lazily: node-entrypoint tests run a copy of this file from another directory.
CLAUDE_HINT_FIXTURE = 'fixtures/claude-2.1.332-clear-hint-agent-footer.txt'
CLAUDE_HINT_EVENT = 'feedfacecafebeef0123456789abcdef'
CLAUDE_HINT_WIDTH = 381
CLAUDE_BARE_TOKEN_FIXTURE = 'fixtures/claude-2.1.332-bare-token-footer.txt'
CLAUDE_BARE_TOKEN_EVENT = 'ac' * 16
CLAUDE_BARE_TOKEN_WIDTH = 318
# Synthetic identities shared by the isolated fixtures.
FIXTURE_SESSION = str(uuid.UUID(hex='a' * 32))
OTHER_FIXTURE_SESSION = str(uuid.UUID(hex='b' * 32))
FIXTURE_PANE = f'%{1}'
# Only the renderer rows from the measured exit notice.
CLAUDE_MODEL_NOTICE_HEADER = '\x1b[2mResume this session with:'
CLAUDE_MODEL_NOTICE_COMMAND = 'claude --model opus --resume ' + FIXTURE_SESSION
CLAUDE_PLAIN_NOTICE = 'Resume this session with:\nclaude --resume ' + FIXTURE_SESSION + '\n'
ATTEST_SINGLE_HARNESS_PANE = '--attest-single-harness-pane'
TMUX_DEAD_TIME = 'Fri Jan  1 00:00:00 2021'
TMUX_DEAD_ROW = '\x1b[0mPane is dead (status 0, ' + TMUX_DEAD_TIME + ')\n'


def claude_hint_rows(mode, event, disposition):
    """The fixture rows with this test's event, and one named twin change."""
    real = [row.replace(CLAUDE_HINT_EVENT, event) for row in (HERE / CLAUDE_HINT_FIXTURE).read_text().split('\n')
            if row and not row.startswith('#')]
    rows = list(real)
    if disposition in ('DECLINED', 'STAY', 'EXIT'):
        rows[0] = rows[0].replace('RETIRE-DONE-', 'RETIRE-' + disposition + '-')
    marker, hint, permission = rows[0], rows[1], rows[6]
    assert 'RETIRE-' in marker and '●' in marker and 'new task?' in hint and '1 agent' in permission
    if mode.endswith('no-agent'):
        rows[6] = permission.replace(' · ← 1 agent', '')
    elif mode.endswith('agent-above'):
        rows.insert(2, permission)  # The indicator row in the response region.
    elif mode.endswith('prose'):
        prose = ' Recovery still needs correction.'
        rows[1] = hint.replace(' ' * len(prose), '', 1) + prose  # Same width and right edge.
    elif mode.endswith('duplicate'):
        rows.insert(2, hint)
    elif mode.endswith('duration'):
        rows.insert(1, '✻ Baked for 19s · done 1:27 PM')
    elif mode.endswith('later-assistant'):
        rows.insert(2, '● Recovery still needs correction.')
    elif mode.endswith('unaligned'):
        rows[1] = hint.replace(' ' * 10, '', 1)
    elif mode.endswith('indented'):
        rows[1] = '  ' + hint.lstrip(' ')
    elif mode.endswith('count'):
        rows[1] = hint.replace('276.8k tokens', '276800 tokens')  # Same width.
    elif mode.endswith('unstyled'):
        # Same text, place and width as the renderer's hint, without its SGR.
        rows[1] = re.sub(r'\x1b\[[0-9;]*m', '', hint)
    elif mode.endswith('above-blank'):
        rows.insert(2, '')  # The styled hint, one row away from the composer rule.
    elif mode.endswith('spoof'):
        # Council round 1 reproduction: an assistant continuation padded to the
        # hint's alignment after its own marker, then the empty status slot.
        rows[1] = re.sub(r'\x1b\[[0-9;]*m', '', hint)
        rows.insert(2, '')
    elif mode.endswith('nbsp'):
        rows[1] = hint + '\u00a0'  # One extra cell after the hint.
    elif mode.endswith('rule-continuation'):
        rows.insert(1, '  ' + '─' * 40)  # An assistant rule-only line before the real hint.
    elif mode.endswith('composer'):
        # The exact marker typed into the composer while the hint is visible.
        del rows[0]
        rows.insert(3, marker)
    elif mode.endswith('quoted'):
        rows[0] = marker.replace('●', ' ', 1)  # The bullet is followed by an SGR reset.
    elif mode.endswith('user'):
        rows[0] = marker.replace('●', '❯', 1)
    if mode not in ('claude-hint', 'claude-hint-ambiguous', 'claude-hint-decline', 'done-claude-hint'):
        # A twin must differ from the real rows, or its refusal proves nothing.
        assert rows != real, mode
    return rows


def claude_bare_token_rows(event, width=CLAUDE_BARE_TOKEN_WIDTH):
    rows = [row.replace(CLAUDE_BARE_TOKEN_EVENT, event)
            for row in (HERE / CLAUDE_BARE_TOKEN_FIXTURE).read_text().splitlines()
            if not row.startswith('#')]
    if width != CLAUDE_BARE_TOKEN_WIDTH:
        # Keep the fixture's right offset while narrowing the frame.
        rows[1] = rows[1][CLAUDE_BARE_TOKEN_WIDTH - width:]
        for index in (2, 4):
            rows[index] = rows[index].replace('─' * CLAUDE_BARE_TOKEN_WIDTH, '─' * width)
    return rows


def claude_status_frames():
    return (
        ('hint', claude_hint_rows('claude-hint', CLAUDE_BARE_TOKEN_EVENT, 'DONE')),
        ('bare count', claude_bare_token_rows(CLAUDE_BARE_TOKEN_EVENT)),
    )


def load_shared_observation():
    spec = importlib.util.spec_from_file_location('retire-test-observation', SHARED / 'tmux-message.py')
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def shard_data(event, identity):
    return {'event': event, 'identity': identity, 'author': 'agent',
            'date': '2026-09-26', 'session_id': FIXTURE_SESSION, 'harness': identity['process']['agent'],
            'model': 'test-model', 'working_directory': identity['directory'], 'tmux_window': 'private-test:0',
            'role': 'Utility', 'provenance': 'fixture-agent',
            'resources': []}


def process_token(pid):
    try:
        stat = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
    except (FileNotFoundError, ProcessLookupError):
        return None
    if stat[0] == 'Z':
        return None
    # Other read/parse failures are not proof of process end. Cleanup retains
    # its directory on such an error because its finalizer is already detached.
    return {'pid': int(pid), 'start': stat[19],
            'boot': Path('/proc/sys/kernel/random/boot_id').read_text().strip()}


def register_fixture(directory, pid, role, argv0=None):
    if role == 'pane-root':
        try:
            if str(directory).encode() not in Path(f'/proc/{pid}/cmdline').read_bytes():
                return  # A reparented actor must not claim init or an unrelated parent.
        except OSError:
            return
    token = process_token(pid)
    if token:
        with (directory / 'owned-processes.jsonl').open('a') as ledger:
            ledger.write(json.dumps(dict(token, role=role, argv0=argv0)) + '\n')


def fixture_records(directory):
    ledger = directory / 'owned-processes.jsonl'
    if not ledger.exists():
        return []
    # Append writers may not have flushed the trailing newline yet. Re-read
    # later rather than treating an incomplete record as ownership authority.
    return [json.loads(line) for line in ledger.read_text().splitlines(keepends=True)
            if line.endswith('\n')]


def fixture_command(directory, inner, keep_shell=True):
    # The surviving shell also owns a fixture HOME, rather than the host's
    # interactive history/config paths after the actor exits.
    environment = {'RETIRE_TEST_PYTHON': sys.executable, 'HOME': str(directory / 'actor-home'),
                   'HISTFILE': str(directory / 'actor-home/history'),
                   'CODEX_HOME': str(directory / 'codex-config'),
                   'CLAUDE_CONFIG_DIR': str(directory / 'claude-config')}
    exports = ' '.join(key + '=' + shlex.quote(value) for key, value in environment.items())
    command = 'export ' + exports + '; ' + shlex.join(['bash', '-c', inner])
    return command + '; exec bash --norc' if keep_shell else command


def terminal(directory, mode):
    directory = Path(directory)
    register_fixture(directory, os.getpid(), 'terminal')
    register_fixture(directory, os.getppid(), 'pane-root')
    session = (FIXTURE_SESSION.upper() if mode == 'claude-uppercase'
               else FIXTURE_SESSION)
    rollout = Path(os.environ['CODEX_HOME']) / 'sessions/rollout-fixture-' / ('rollout-' + session + '.jsonl')
    rollout.parent.mkdir(parents=True, exist_ok=True)
    if not rollout.exists():
        rollout.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': session, 'source': 'cli', 'cwd': os.getcwd()}}) + '\n')
    extra_fd = None
    if mode == 'ambiguous-native-fd':
        second = rollout.with_name(f'rollout-{OTHER_FIXTURE_SESSION}.jsonl')
        second.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': OTHER_FIXTURE_SESSION, 'source': 'cli', 'cwd': os.getcwd()}}) + '\n')
        extra_fd = second.open('a')
    native_fd = rollout.open('a')  # Provider reader requires a writable CLI rollout fd.
    if mode == 'missing-native-fd':
        native_fd.close()
    if mode.startswith('claude'):
        state_dir = Path(os.environ['HOME']) / '.claude/session-state'
        state_dir.mkdir(parents=True, exist_ok=True)
        start = Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19]
        boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        (state_dir / ('current.' + str(os.getpid()))).write_text(session + ' ' + start + ' ' + boot + '\n')
    old = termios.tcgetattr(0)
    tty.setraw(0)
    draft = b'human unfinished draft' if mode in ('draft', 'stable-draft') else b''
    pending = b''
    pasting = False
    pasted_payload = False
    pastes = enters = exit_enters = 0
    history = ''
    event = None
    due = None
    children = []
    typing_tick = 0
    footer_rows = None  # Fixture frame from the 2.1.332 reply onward.
    def record_codex_completion(message, later_started=False):
        native_fd.write(json.dumps({'type': 'event_msg', 'payload': {
            'type': 'task_complete', 'turn_id': 'fixture-turn',
            'last_agent_message': message}}) + '\n')
        if later_started:
            native_fd.write(json.dumps({'type': 'event_msg', 'payload': {
                'type': 'task_started', 'turn_id': 'later-fixture-turn'}}) + '\n')
        native_fd.flush()
    if mode in ('node-core', 'extra-core', 'linger-core'):
        core = str(directory / '@openai/codex/node_modules/@openai/codex-linux-x64/vendor/test/bin/codex')
        names = (core,) if mode == 'linger-core' else (core, core if mode == 'extra-core' else 'node')
        for name in names:
            if mode == 'linger-core':
                body = 'import signal,time; signal.signal(signal.SIGHUP,signal.SIG_IGN); fd=open(' + repr(str(rollout)) + ',"a"); time.sleep(360)'
                command = 'exec -a ' + shlex.quote(name) + ' ' + shlex.join([os.environ['RETIRE_TEST_PYTHON'], '-c', body])
                children.append(subprocess.Popen(['bash', '-c', command], start_new_session=True))
                register_fixture(directory, children[-1].pid, 'linger-core', name)
            else:
                body = 'import time; fd=open(' + repr(str(rollout)) + ',"a"); time.sleep(360)'
                children.append(subprocess.Popen(['bash', '-c', 'exec -a ' + shlex.quote(name) + ' ' + shlex.join([os.environ['RETIRE_TEST_PYTHON'], '-c', body])]))
                register_fixture(directory, children[-1].pid, 'child', name)
    if mode == 'cleanup-writer':
        parent = process_token(os.getpid())
        body = ("import time\nfrom pathlib import Path\n"
                + "target=Path(" + repr(str(directory / 'late-writer')) + ")\n"
                + "def parent_live():\n"
                + " try:\n  fields=Path('/proc/" + str(parent['pid']) + "/stat').read_text().rsplit(')',1)[1].split()\n"
                + " except OSError: return False\n"
                + " return fields[0]!='Z' and fields[19]==" + repr(parent['start']) + "\n"
                + "def write(message):\n try: target.write_text(message)\n except FileNotFoundError: pass\n"
                + "while parent_live():\n write('owned fixture writer')\n time.sleep(.01)\n"
                + "deadline=time.monotonic()+.25\n"
                + "while time.monotonic()<deadline:\n write('owned fixture shutdown tail')\n time.sleep(.01)\n")
        children.append(subprocess.Popen([os.environ['RETIRE_TEST_PYTHON'], '-c', body], start_new_session=True))
        register_fixture(directory, children[-1].pid, 'writer')
    def draw():
        plain_draft = not pasted_payload
        collapsed = f'[Pasted Content {len(draft.decode(errors="replace"))} chars]' if draft and not plain_draft else draft.decode(errors='replace')
        body = history + '\r\n› ' + collapsed + '\r\n\r\n  Test model · branch\r\n'
        if mode.startswith('claude'):
            if mode == 'claude-ghost' and event and not draft:
                collapsed = 'Try "summarize the work"'
            body = history + '\r\n' + '─' * 80 + '\r\n❯\u00a0' + collapsed + '\r\n' + '─' * 80 + '\r\n'
        visible_marker = mode in ('composer', 'claude-composer') and draft.startswith('● RETIRE-DONE-'.encode())
        if visible_marker:
            body = history + '\r\n› \r\n' + draft.decode(errors='replace') + '\r\n\r\n  Test model · branch\r\n'
            if mode == 'claude-composer':
                body = history + '\r\n' + '─' * 80 + '\r\n❯\u00a0\r\n' + draft.decode(errors='replace') + '\r\n' + '─' * 80 + '\r\n'
        if mode == 'modal':
            body = 'Do you trust the contents of this directory?\r\n  1. Yes\r\n  2. No\r\n'
        if footer_rows:
            # Typed control input (the literal /exit) still renders in the
            # fixture's own composer row; empty, the row is byte-identical.
            rows = list(footer_rows)
            prompt = next(i for i, line in enumerate(rows) if '❯\u00a0' in line and 'RETIRE-' not in line)
            rows[prompt] += collapsed
            body = history + '\r\n'.join(rows) + '\r\n'
        sys.stdout.write('\x1b[?2004h\x1b[2J\x1b[H' + body)
        row = history.count('\n') + (3 if mode.startswith('claude') else 2)
        if footer_rows:
            row = history.count('\n') + prompt + 1
        if mode == 'claude-real-reply-row-status-late' and 'globalVersion:' in history and os.get_terminal_size().columns < 125:
            row += 1  # The synthetic status line occupies two display rows.
        if visible_marker:
            row += 1
        cursor = 3 if mode == 'claude-ghost' and event and not draft else 3 + len(collapsed)
        sys.stdout.write(f'\x1b[{row};{cursor}H')
        sys.stdout.flush()
        (directory / 'terminal.json').write_text(json.dumps({'pastes': pastes, 'enters': enters, 'event': event}))
    try:
        draw()
        while True:
            if mode == 'draft' and not (directory / 'human-cleared-draft').exists():
                # Active human input changes faster than the sender stability window.
                typing_tick += 1
                draft = b'human unfinished draft ' + str(typing_tick).encode()
                draw()
            if due is not None and time.monotonic() >= due:
                if mode in ('claude-real-reply-row-late', 'claude-real-reply-row-status-late'):
                    history += '● RETIRE-DONE-' + event + '\r\n✻ Baked for 37s · done 6:25 PM\r\n'
                    if mode == 'claude-real-reply-row-status-late':
                        history += '  globalVersion: 2.1.288 · latestVersion: 2.1.289 ✘ Auto-update failed: no write permission to npm prefix · Run claude doctor\r\n'
                elif mode == 'codex-real-reply-row-late':
                    history += '• RETIRE-DONE-' + event + '\r\n• Worked for 19s • 19:35\r\n'
                    record_codex_completion('RETIRE-DONE-' + event)
                due = None
                draw()
            cleared = directory / 'human-cleared-history'
            if cleared.exists():
                history = '• Assistant output cleared.\r\n'
                cleared.unlink()
                draw()
            later_stay = directory / 'later-stay'
            if later_stay.exists():
                footer_rows = None
                history = '● RETIRE-STAY-' + event + '\r\n'
                if mode.startswith('codex'):
                    record_codex_completion('RETIRE-STAY-' + event)
                if (directory / 'prefaced-stay').exists():
                    history = '● I have decided to stay.\r\n\r\n  RETIRE-STAY-' + event + '\r\n'
                if (directory / 'unknown-suffix').exists():
                    history += '  Unrecognized footer\r\n● Extra text\r\n'
                later_stay.unlink()
                draw()
            later_exit = directory / 'later-exit'
            if later_exit.exists():
                if footer_rows:
                    footer_rows = claude_hint_rows(mode, event, 'EXIT')
                    history = ''
                else:
                    history = '● RETIRE-EXIT-' + event + '\r\n'
                later_exit.unlink()
                draw()
            fresh_decline = directory / 'human-fresh-decline'
            if fresh_decline.exists():
                history = '● RETIRE-DECLINED-' + event + '\r\n'
                fresh_decline.unlink()
                draw()
            new_draft = directory / 'human-typed-draft'
            if new_draft.exists():
                draft = b'human new draft'
                new_draft.unlink()
                draw()
            if (directory / 'human-independent-exit').exists():
                if exit_enters:
                    sys.stdout.write('\r\n\x1b[JToken usage: total=42\r\nTo continue this session, run:\r\n'
                                     f'  codex resume {FIXTURE_SESSION}\r\n')
                    sys.stdout.flush()
                return
            if mode in ('draft', 'stable-draft') and (directory / 'human-cleared-draft').exists():
                draft = b''
                mode = 'done'
                draw()
            if not select.select([0], [], [], .01 if mode == 'draft' else .1)[0]:
                continue
            pending += os.read(0, 65536)
            while pending:
                if pending.startswith(b'\x1b[200~'):
                    pastes += 1
                    pasting = True
                    pasted_payload = True
                    pending = pending[6:]
                elif pending.startswith(b'\x1b[201~'):
                    pasting = False
                    pending = pending[6:]
                elif pending.startswith(b'\x1b') and len(pending) < 6:
                    break
                else:
                    char, pending = pending[:1], pending[1:]
                    if not pasting and char == b'\r':
                        enters += 1
                        payload = draft.decode(errors='replace')
                        if payload == '/exit':
                            exit_enters += 1
                            # Independently prove order from the remote, before exit.
                            remote = directory / 'remote.git'
                            receipt = subprocess.run(['git', '--git-dir', str(remote), 'show', 'master:receipts/' + event + '.json'], capture_output=True, text=True)
                            verified = False
                            if receipt.returncode == 0:
                                record = json.loads(receipt.stdout)
                                source = directory / 'repo' / '.git' / 'retirements' / (event + '.shard')
                                data = json.loads(source.read_text())
                                expected = 'waiting/' + data['date'] + '-' + data['session_id'][:12] + '-retire-' + event + '.md'
                                remote_hash = subprocess.run(['git', '--git-dir', str(remote), 'rev-parse', 'master:' + expected], capture_output=True, text=True)
                                verified_hash = subprocess.run(['git', '--git-dir', str(remote), 'rev-parse', record.get('commit', 'missing') + ':' + expected], capture_output=True, text=True)
                                recorded_blob = subprocess.run(['git', '--git-dir', str(remote), 'show', record.get('commit', 'missing') + ':' + expected], capture_output=True)
                                master_blob = subprocess.run(['git', '--git-dir', str(remote), 'show', 'master:' + expected], capture_output=True)
                                verified = (record.get('status') in ('handoff-verified', 'pending-exit') and record.get('event') == event
                                            and record.get('shard') == expected and remote_hash.returncode == 0
                                            and verified_hash.returncode == 0 and remote_hash.stdout == verified_hash.stdout
                                            and recorded_blob.returncode == 0 and master_blob.returncode == 0
                                            and recorded_blob.stdout == master_blob.stdout
                                            and json.loads(recorded_blob.stdout)['event'] == event
                                            and json.loads(recorded_blob.stdout)['identity'] == identity)
                            (directory / 'exit-order.json').write_text(json.dumps({'receipt_before_exit': verified}))
                            if mode.startswith('claude') and pasted_payload:
                                # Real regression: Claude treats pasted /exit as prose.
                                history = '❯ /exit\r\n● Pasted text is an ordinary message.\r\n'
                                draft = b''
                                pasted_payload = False
                                draw()
                                continue
                            if mode == 'hold-notice':
                                history = ('Token usage: total=42\r\nTo continue this session, run:\r\n'
                                           f'  codex resume {FIXTURE_SESSION}\r\n')
                                draft = b''
                                draw()
                            if mode not in ('hold', 'hold-notice'):
                                (directory / 'terminal.json').write_text(json.dumps({'pastes': pastes, 'enters': enters, 'event': event, 'exit_pasted': pasted_payload, 'exit_enters': exit_enters}))
                                if mode != 'no-exit-notice':
                                    session = OTHER_FIXTURE_SESSION if mode.endswith('wrong-exit-notice') else FIXTURE_SESSION
                                    if mode.startswith('claude-model-exit-notice'):
                                        trailing = ' trailing text' if mode.endswith('-trailing') else ''
                                        notice = (CLAUDE_MODEL_NOTICE_HEADER + '\r\n'
                                                  + CLAUDE_MODEL_NOTICE_COMMAND + trailing + '\x1b[0m\r\n')
                                    elif mode.startswith('claude'):
                                        notice = 'Resume this session with:\r\nclaude --resume ' + session.lower() + '\r\n'
                                    else:
                                        usage = ('total=42 input=100000 (+ 90000 cached) output=10000 (reasoning 9000)'
                                                 if mode == 'narrow-notice' else 'total=42')
                                        notice = 'Token usage: ' + usage + '\r\nTo continue this session, run:\r\n  codex resume ' + session.lower() + '\r\n'
                                    # The native exit can leave only its notice
                                    # after the application screen is cleared.
                                    narrow = '-narrow' in mode
                                    if narrow:
                                        # The offer and exit composer use the normal width.
                                        # Resize the isolated pane only to render the notice.
                                        subprocess.run(['tmux', 'resize-window', '-t', os.environ['TMUX_PANE'],
                                                        '-x', '40'], check=True)
                                    clear = '\x1b[2J\x1b[3J\x1b[H' if narrow or mode.endswith('with-quote') else '\r\n\x1b[J'
                                    sys.stdout.write(clear + notice)
                                    sys.stdout.flush()
                                    if mode in ('claude', 'claude-ghost'):
                                        # Exercise the shared sender's live command receipt too.
                                        time.sleep(.15)
                                return
                        else:
                            (directory / 'delivered-offer.bin').write_bytes(payload.encode())
                            match = re.search(r'Event ([0-9a-f]{32})\.', payload)
                            event = match[1]
                            if mode == 'initial-receipt':
                                result = subprocess.run(['git', '--git-dir', str(directory / 'remote.git'), 'show', 'master:receipts/' + event + '.json'], text=True, capture_output=True)
                                (directory / 'pre-offer-receipt.json').write_text(json.dumps({'verified': result.returncode == 0 and json.loads(result.stdout).get('event') == event}))
                            identity = json.JSONDecoder().raw_decode(payload.split(', identity ', 1)[1])[0]
                            shard = directory / 'repo' / '.git' / 'retirements' / (event + '.shard')
                            data = shard_data(event, identity)
                            if mode == 'claude-uppercase':
                                data['session_id'] = session
                            if mode == 'codex-real-reply-row-invalid-shard':
                                data['session_id'] = 'unknown'
                            if mode.endswith('wrong-shard-id'):
                                data['session_id'] = OTHER_FIXTURE_SESSION
                            if mode == 'claude-switched-wrong-shard-id':
                                pointer = Path(os.environ['HOME']) / '.claude/session-state' / ('current.' + str(os.getpid()))
                                fields = pointer.read_text().split()
                                pointer.write_text(data['session_id'] + ' ' + ' '.join(fields[1:]) + '\n')
                            if mode == 'missing-role':
                                del data['role']
                            if mode == 'resource':
                                data['resources'] = [{'name': 'lease', 'status': 'pending'}]
                            if mode == 'path':
                                target = directory / 'outside.json'
                                target.write_text(json.dumps(data))
                                shard.symlink_to(target)
                            elif mode not in ('decline', 'ambiguous-decline', 'no-shard', 'stay-no-shard'):
                                shard.write_text(json.dumps(data))
                            if mode in ('push-reject', 'stay-push-reject', 'codex-witness-reject'):
                                hook = directory / 'remote.git' / 'hooks' / 'pre-receive'
                                hook.write_text('#!/bin/sh\nexit 1\n')
                                hook.chmod(0o700)
                            if mode == 'commit-reject':
                                hook = directory / 'repo' / '.git' / 'hooks' / 'pre-commit'
                                hook.write_text('#!/bin/sh\nexit 1\n')
                                hook.chmod(0o700)
                        history = ('❯' if mode.startswith('claude') else '›') + ' [Pasted Content ' + str(len(payload)) + ' chars]\r\n'
                        if mode.startswith('claude'):
                            history = '• Messages to be submitted after next tool call\r\n  ↳ [Pasted Content ' + str(len(payload)) + ' chars]\r\n'
                        if mode in ('claude-hint-ambiguous', 'claude-bare-token-ambiguous'):
                            # The stuck shape: offer ambiguous, shard written, marker final.
                            history = 'Assistant continues without acceptance evidence.\r\n'
                            footer_rows = (claude_bare_token_rows(event) if mode == 'claude-bare-token-ambiguous'
                                           else claude_hint_rows(mode, event, 'DONE'))
                        elif mode.startswith('ambiguous'):
                            history = 'Assistant continues without acceptance evidence.\r\n'
                            if mode != 'ambiguous':
                                marker_event = '0' * 32 if mode == 'ambiguous-done-wrong' else event
                                disposition = 'DECLINED' if mode == 'ambiguous-decline' else 'DONE'
                                history += '● RETIRE-' + disposition + '-' + marker_event + '\r\n'
                                if mode == 'ambiguous-done-suffix':
                                    history += '  Shard still needs correction.\r\n'
                                if mode == 'ambiguous-done-background':
                                    history += '  Worked for 2m 4s · 11:47\r\n'
                                    history += '1 background terminal running · /ps to view · /stop to close\r\n'
                                if mode == 'ambiguous-done-time':
                                    history += '  11:46\r\n'
                        else:
                            history += '• Accepted\r\n'
                            if payload != '/exit' and mode not in ('composer', 'claude-composer'):
                                disposition = 'DECLINED' if mode.startswith('decline') else 'DONE'
                                if mode in ('stay', 'stay-no-shard', 'stay-push-reject', 'claude-hint-stay-duration'):
                                    disposition = 'STAY'
                                if mode == 'quoted':
                                    history += 'RETIRE-DONE-' + event + '\r\n'
                                elif mode == 'old':
                                    history += '● RETIRE-DONE-' + ('0' * 32) + '\r\n'
                                elif mode == 'prose-marker':
                                    history += '● Shard written.\r\n  RETIRE-DONE-' + event + '\r\n'
                                elif mode in ('claude-real-reply-row-late', 'claude-real-reply-row-status-late', 'codex-real-reply-row-late'):
                                    due = time.monotonic() + 1
                                elif 'claude-hint' in mode:
                                    footer_rows = claude_hint_rows(mode, event, 'DECLINED' if mode.endswith('-decline') else disposition)
                                else:
                                    reply_bullet = '•' if mode.startswith('codex-12h-footer') or mode in ('codex-real-reply-row', 'codex-witness-reject', 'codex-real-reply-row-invalid-shard', 'decline-codex-real-reply-row', 'codex-spoofed-footer-reply',
                                                                   'codex-bullet-footer-later-turn',
                                                                   'codex-bullet-footer-malformed-rollout') else '●'
                                    history += reply_bullet + ' RETIRE-' + disposition + '-' + event + '\r\n'
                                    if mode in ('claude-real-reply-row', 'claude-real-reply-row-status'):
                                        history += '✻ Baked for 37s · done 6:25 PM\r\n'
                                        if mode == 'claude-real-reply-row-status':
                                            history += '  globalVersion: 2.1.288 · latestVersion: 2.1.289 ✘ Auto-update failed: no write permission to npm prefix · Run claude doctor\r\n'
                                    if mode.startswith('codex-12h-footer') or mode in ('codex-real-reply-row', 'codex-witness-reject', 'codex-real-reply-row-invalid-shard', 'decline-codex-real-reply-row', 'codex-spoofed-footer-reply',
                                                'codex-bullet-footer-later-turn',
                                                'codex-bullet-footer-malformed-rollout'):
                                        if not mode.startswith('codex-12h-footer'):
                                            history += '• Worked for 19s • 19:35\r\n'
                                        record_codex_completion(
                                            'Worked for 19s • 19:35' if mode == 'codex-spoofed-footer-reply'
                                            else 'RETIRE-' + disposition + '-' + event,
                                            later_started=(mode == 'codex-bullet-footer-later-turn'))
                                        if mode == 'codex-bullet-footer-malformed-rollout':
                                            native_fd.write('{')
                                            native_fd.flush()
                                    if mode == 'padded-marker':
                                        history = history[:-2] + '   \t\r\n'
                                    if 'codex-footer' in mode:
                                        footer = '  Worked for 1m 21s · 12:23'
                                        if 'hours' in mode:
                                            footer = '  Worked for 1h 8m 53s · 02:26'
                                        elif 'time-only' in mode:
                                            footer = '  02:55'
                                        elif 'bullet' in mode:
                                            footer = '  Worked for 19s • 19:35'
                                        history += footer + '\r\n'
                                        if mode.endswith('padded-footer'):
                                            history = history[:-2] + '   \t\r\n'
                                        if mode.endswith('extra-prose'):
                                            history += '  Recovery still needs correction.\r\n'
                                        elif mode.endswith('same-row-prose'):
                                            history = history[:-2] + ' Recovery still needs correction.\r\n'
                                    if mode.startswith('codex-12h-footer'):
                                        clock = '11:30 PM'
                                        if mode.endswith('-am'):
                                            clock = '1:00 AM'
                                        elif mode.endswith('-last-minute'):
                                            clock = '12:59 PM'
                                        elif mode.endswith('zero-hour'):
                                            clock = '00:30 PM'
                                        elif mode.endswith('high-hour'):
                                            clock = '13:30 PM'
                                        elif mode.endswith('high-minute'):
                                            clock = '11:60 PM'
                                        elif mode.endswith('bad-meridiem'):
                                            clock = '11:30 XM'
                                        footer = '  Worked for 2m 59s • ' + clock
                                        history += '\r\n' + footer + '\r\n'
                                        if mode.endswith('same-row-prose'):
                                            history = history[:-2] + ' Recovery still needs correction.\r\n'
                                        elif mode.endswith('duplicate'):
                                            history += footer + '\r\n'
                                    if 'claude-footer' in mode:
                                        timing = '✻ Baked for 19s · done 1:27 PM'
                                        if mode.endswith('minute'):
                                            timing = '✻ Sautéed for 1m 0s · done 12:27 AM'
                                        if mode.endswith('same-row-prose'):
                                            timing += ' Recovery still needs correction.'
                                        elif mode.endswith('unknown-verb'):
                                            timing = timing.replace('Baked', 'Invented')
                                        tokens = '50713 tokens'
                                        if mode.endswith('token-partial'):
                                            tokens = '50713 token'
                                        elif mode.endswith('token-dot'):
                                            # Claude 2.1.322 at 80 columns: count plus the separator only.
                                            tokens = '110486 tokens·'
                                        elif mode.endswith('token-joined'):
                                            # Claude 2.1.322 at full width: one joined status row.
                                            tokens = ('305836 tokens · globalVersion: 2.1.322 · latestVersion: 2.1.322'
                                                      ' ✘ Auto-update failed: no write permission to npm prefix · Run claude doctor')
                                        elif mode.endswith('token-dot-prose'):
                                            tokens = '110486 tokens· Recovery still needs correction.'
                                        # The 2.1.322 rows use the measured 19-column indent. The test pane
                                        # is 240 columns wide, so every token row here is one physical row
                                        # (the 2.1.288 modes keep their 200-space pad, 212 columns in all).
                                        # The wrap-join path is exercised only by the version-row tests
                                        # that resize the pane (test_claude_reply_row_with_*wrap*).
                                        pad = ' ' * 19 if mode.endswith(('token-dot', 'token-joined', 'token-dot-prose')) else ' ' * 200
                                        history += timing + '\r\n' + pad + tokens + '\r\n'
                                        if mode.endswith('extra-prose'):
                                            history += '  Recovery still needs correction.\r\n'
                                    if mode.endswith('suffix'):
                                        history += '  Do not retire yet; recovery still needs correction.\r\n'
                                    elif mode.endswith('later-assistant'):
                                        history += '● Recovery still needs correction.\r\n'
                        if mode == 'claude-model-exit-notice-with-quote':
                            history = ('● Quoted exit notice\r\n' + CLAUDE_MODEL_NOTICE_HEADER + '\r\n'
                                       + CLAUDE_MODEL_NOTICE_COMMAND + '\x1b[0m\r\n' + history)
                        draft = ('● RETIRE-DONE-' + event).encode() if mode in ('composer', 'claude-composer') else (b'ordinary human draft' if mode in ('claude-exit-draft', 'codex-exit-draft') else b'')
                        pasted_payload = False
                    elif not pasting and char == b'\x15':
                        draft = b''
                        pasted_payload = False
                    else:
                        draft += char
            # Buffer a bracketed paste as one composer update, rather than
            # redrawing a changing collapsed-paste count for every byte. Typed
            # input still redraws after each available input chunk.
            if not pasting:
                draw()
    finally:
        for child in children:
            if mode not in ('linger-core', 'cleanup-writer'):
                child.terminate()
                child.wait()
        native_fd.close()
        if extra_fd:
            extra_fd.close()
        termios.tcsetattr(0, termios.TCSADRAIN, old)


class Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        (self.directory / 'actor-home').mkdir()
        # The uniquely owned server and any extra default-shell panes inherit
        # fixture history/config paths, even without fixture_command.
        self.server_env = dict(os.environ, HOME=str(self.directory / 'actor-home'),
                               HISTFILE=str(self.directory / 'actor-home/history'))
        self.label = 'retire-test-' + uuid.uuid4().hex
        self.tmux = ['tmux', '-L', self.label, '-f', '/dev/null']
        self.server_identity = None
        self.repo = self.directory / 'repo'
        self.command('git', 'init', '--bare', str(self.directory / 'remote.git'))
        self.command('git', 'init', '-b', 'master', str(self.repo))
        self.git('config', 'user.email', 'test@example.invalid')
        self.git('config', 'user.name', 'Test')
        (self.repo / 'seed').write_text('private test\n')
        self.git('add', 'seed')
        self.git('commit', '-m', 'seed')
        self.git('remote', 'add', 'origin', str(self.directory / 'remote.git'))
        self.git('push', '-u', 'origin', 'master')
        shared = self.directory / 'shared' / 'scripts'
        shared.mkdir(parents=True)
        # Timing-only wrapper; real shared sender, real terminal, no transport stubs.
        sender = shared / 'tmux-message.sh'
        sender.write_text('#!/usr/bin/env bash\nphase=$1; pane=$2; shift 2\nexec ' + shlex.quote(str(SHARED / 'tmux-message.sh')) + ' "$phase" "$pane" "$@" --stable-wait .05 --max-wait .6 --submit-delay .05 --render-wait .5 --receipt-wait .5 --retry-wait .05 --poll-interval .02\n')
        # Options after --prompt-file are accepted by argparse in shared sender.
        sender.chmod(0o700)
        (shared / 'tmux-message.py').symlink_to(SHARED / 'tmux-message.py')
        spawn = shared / 'agent-spawn.sh'
        spawn.write_text('#!/usr/bin/env python3\nimport json,sys\nfrom pathlib import Path\nargs=sys.argv[1:]\nbrief=Path(args[args.index("--prompt-file")+1]).read_text()\nPath(' + repr(str(self.directory / 'spawn.json')) + ').write_text(json.dumps({"args":args,"brief":brief}))\n')
        spawn.chmod(0o700)
        checker = self.directory / 'private-check'
        checker.write_text('#!/bin/sh\n[ "$1" = ' + shlex.quote(str(self.directory / 'remote.git')) + ' ]\n')
        checker.chmod(0o700)
        config = self.directory / 'config.toml'
        config.write_text('projects_root = ' + json.dumps(str(self.directory / 'projects')) + '\n')
        dotfiles = self.directory / 'projects/dotfiles/master'
        dotfiles.mkdir(parents=True)
        self.command('git', 'init', '-b', 'master', str(dotfiles))
        ditz = self.directory / 'ditz'
        ditz.write_text('#!/usr/bin/env python3\nimport json,sys\nfrom pathlib import Path\nargs=sys.argv[1:]\nlog=Path(' + repr(str(self.directory / 'ditz-requests.jsonl')) + ')\ndesc=Path(' + repr(str(self.directory / 'ditz-desc')) + ')\nfail=Path(' + repr(str(self.directory / 'ditz-sync-fail')) + ')\nbody=sys.stdin.read() if "--desc-stdin" in args else ""\nwith log.open("a") as output: output.write(json.dumps({"args":args,"stdin":body})+"\\n")\nif args[0]=="add":\n desc.write_text(body.strip())\n print(next(x.split("=",1)[1] for x in args if x.startswith("--id=")))\nelif args[0]=="show": print(json.dumps({"id":args[-1],"component":"retirements","desc":desc.read_text()}))\nelif args[0]=="sync" and fail.exists(): sys.exit(1)\n')
        ditz.chmod(0o700)
        self.env = dict(os.environ, AGENT_SKILLS_CONFIG=str(config), SPAWN_TMUX_LABEL=self.label, RETIRE_REPO=str(self.repo), RETIRE_PRIVATE_CHECK=str(checker), RETIRE_SPAWN_SKILL=str(shared.parent), RETIRE_TEST_PYTHON=sys.executable)
        self.env['RETIRE_DITZ'] = str(ditz)
        self.env['XDG_STATE_HOME'] = str(self.directory / 'state')
        self.env['TMPDIR'] = str(self.directory)
        self.env['CLAUDE_SEND_LOCK_DIR'] = str(self.directory / 'sender-locks')
        self.env.pop('SPAWN_TMUX_SOCKET', None)
        self.env.pop('TMUX', None)

    def tearDown(self):
        self.release_fixture()

    def release_fixture(self):
        if getattr(self, 'fixture_release_attempted', False):
            return  # Never retry deletion after a retained release diagnostic.
        self.fixture_release_attempted = True
        # CPython TemporaryDirectory's private finalizer is detached so an
        # exception cannot later delete files beneath a still-writing actor.
        # cleanup() still explicitly removes the directory on Python 3.11+.
        self.temp._finalizer.detach()
        owned = {}
        signaled = set()
        def refresh_owned():
            for record in fixture_records(self.directory):
                key = tuple(record[field] for field in ('pid', 'start', 'boot', 'role'))
                owned[key] = record
                token = {field: record[field] for field in ('pid', 'start', 'boot')}
                if key not in signaled and record['role'] == 'linger-core' and process_token(record['pid']) == token:
                    try:
                        argv0 = Path(f"/proc/{record['pid']}/cmdline").read_bytes().split(b'\0')[0].decode()
                        if argv0 == record['argv0'] and argv0.startswith(str(self.directory / '@openai/codex/')):
                            os.kill(record['pid'], signal.SIGTERM)  # Original deliberate owned-core release only.
                            signaled.add(key)
                    except (ProcessLookupError, FileNotFoundError):
                        pass
        refresh_owned()
        self.release_server()
        deadline = time.monotonic() + 4
        while True:
            refresh_owned()  # Include actors enrolled during server shutdown.
            live = [record for record in owned.values() if process_token(record['pid']) ==
                    {key: record[key] for key in ('pid', 'start', 'boot')}]
            if not live:
                break
            if time.monotonic() >= deadline:
                diagnostic = self.directory / 'cleanup-pending.json'
                diagnostic.write_text(json.dumps({'retained': str(self.directory), 'owned_live': live,
                                                  'reason': 'owned processes still live after server release'}, indent=2) + '\n')
                self.fail('owned fixture cleanup pending; retained ' + str(diagnostic))
            time.sleep(.02)
        self.temp.cleanup()
        self.fixture_released = True

    def command(self, *args):
        return subprocess.check_output(args, text=True, stderr=subprocess.DEVNULL, env=self.server_env).strip()

    def git(self, *args):
        return self.command('git', '-C', str(self.repo), *args)

    def release_server(self):
        server = subprocess.run(self.tmux + ['display-message', '-p', '#{pid} #{start_time}'],
                                text=True, capture_output=True, env=self.server_env, timeout=5)
        if server.returncode == 0:
            self.assertEqual(server.stdout.strip(), self.server_identity)
            self.command(*self.tmux, 'kill-server')
        self.server_identity = None

    def new_fixture_pane(self, *options):
        pane, server = self.command(*self.tmux, 'new-session', '-d', '-P',
                                    '-F', '#{pane_id} #{pid} #{start_time}', *options).split(' ', 1)
        if self.server_identity is not None:
            self.assertEqual(server, self.server_identity)
        self.server_identity = server
        return pane

    def actor(self, mode='done', node=False, relative=False, retain_dead=True):
        (self.directory / 'terminal.json').unlink(missing_ok=True)
        fixture = Path(__file__).resolve()
        if node:
            fixture = self.directory / '@openai' / 'codex' / 'bin' / 'codex.js'
            fixture.parent.mkdir(parents=True)
            fixture.write_bytes(Path(__file__).read_bytes())
            link = self.directory / 'codex'
            link.symlink_to(fixture)
            fixture = link
            if relative:
                fixture = Path('codex')
        command = shlex.join([sys.executable, str(fixture), '--terminal', str(self.directory), mode])
        # argv[0] is the harness identity. The optional shell tests refusal.
        inner = 'exec -a ' + ('node' if node else ('claude' if mode.startswith('claude') else 'codex')) + ' ' + command
        outer = fixture_command(self.directory, inner, keep_shell=not retain_dead)
        options = ['-c', str(self.directory)] if relative else []
        widths = {'claude-hint': CLAUDE_HINT_WIDTH, 'claude-bare-token': CLAUDE_BARE_TOKEN_WIDTH}
        width = str(next((width for prefix, width in widths.items() if prefix in mode), 240))
        pane = self.new_fixture_pane('-x', width, '-y', '40', *options, outer)
        if retain_dead:
            self.command(*self.tmux, 'set-option', '-w', '-t', pane, 'remain-on-exit', 'on')
        self.pane = pane
        self.wait_for(lambda: (self.directory / 'terminal.json').exists())
        return pane

    def wait_for(self, predicate):
        deadline = time.monotonic() + 4
        while not predicate():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.02)

    def invoke(self, *args):
        return subprocess.run([os.environ.get('RETIRE_TEST_SCRIPT', str(HERE / 'retire.sh')), self.pane, '--wait', '.4', '--poll', '.02', *args], env=self.env, text=True, capture_output=True, timeout=12)

    def state(self):
        paths = list((self.repo / '.git' / 'retirements').glob('*.json'))
        self.assertEqual(len(paths), 1)
        return paths[0], json.loads(paths[0].read_text())

    def staged(self, state, relative):
        return self.repo / '.git' / 'retirements' / (state['id'] + '.publication') / relative

    def remote_editor(self):
        editor = self.directory / 'remote-editor'
        if not editor.exists():
            self.command('git', 'clone', str(self.directory / 'remote.git'), str(editor))
            self.command('git', '-C', str(editor), 'config', 'user.email', 'test@example.invalid')
            self.command('git', '-C', str(editor), 'config', 'user.name', 'Test')
        else:
            self.command('git', '-C', str(editor), 'pull', '--ff-only')
        return editor

    def editor_git(self, editor, *args):
        return self.command('git', '-C', str(editor), *args)

    def observed(self):
        return json.loads((self.directory / 'terminal.json').read_text())

    def source(self):
        entry = Path(os.environ.get('RETIRE_TEST_SCRIPT', str(HERE / 'retire.sh')))
        return entry.with_name('retire.py').read_text()

    def instrument(self, before, after):
        stage = self.directory / ('instrumented-' + uuid.uuid4().hex)
        stage.mkdir()
        stage = stage / 'skills/retire-agent/scripts'
        stage.mkdir(parents=True)
        active = Path(os.environ.get('RETIRE_TEST_SCRIPT', str(HERE / 'retire.sh')))
        shutil.copytree(active.resolve().parents[2] / '_shared', stage.parents[1] / '_shared')
        source = self.source()
        if before not in source:
            self.fail('INVALID-INSTRUMENTATION: missing stable anchor')
        (stage / 'retire.py').write_text(source.replace(before, after, 1))
        shutil.copy2(HERE / 'build-index.py', stage / 'build-index.py')
        offer = HERE.parent / 'references' / 'offer.md'
        if offer.exists():
            (stage.parent / 'references').mkdir()
            shutil.copy2(offer, stage.parent / 'references' / 'offer.md')
        entry = stage / 'retire.sh'
        entry.write_bytes((HERE / 'retire.sh').read_bytes())
        entry.chmod(0o700)
        return entry

    def test_process_end_during_stat_read_is_ended(self):
        with patch.object(Path, 'read_text', side_effect=ProcessLookupError):
            self.assertIsNone(process_token(os.getpid()))

    def test_fixture_ledger_waits_for_complete_record(self):
        ledger = self.directory / 'owned-processes.jsonl'
        record = {'pid': os.getpid(), 'start': 'fixture', 'boot': 'fixture', 'role': 'writer'}
        ledger.write_text(json.dumps(record))
        self.assertEqual(fixture_records(self.directory), [])
        with ledger.open('a') as handle:
            handle.write('\n')
        self.assertEqual(fixture_records(self.directory), [record])
        ledger.unlink()  # This simulated record never enrolled a real actor.

    def test_failed_release_preserves_diagnostic_on_second_call(self):
        record = dict(process_token(os.getpid()), role='writer', argv0=None)
        (self.directory / 'owned-processes.jsonl').write_text(json.dumps(record) + '\n')
        with patch('time.monotonic', side_effect=[0, 5]):
            with self.assertRaises(self.failureException):
                self.release_fixture()
        diagnostic = self.directory / 'cleanup-pending.json'
        original = diagnostic.read_bytes()
        self.release_fixture()
        self.assertEqual(diagnostic.read_bytes(), original)
        # Only the test's own live controller was simulated; no actor/server
        # exists, so explicitly remove this owned negative-test directory.
        self.temp.cleanup()

    def test_cleanup_waits_for_owned_shutdown_writer(self):
        self.actor('cleanup-writer')
        self.wait_for(lambda: (self.directory / 'late-writer').exists())
        self.wait_for(lambda: any(record['role'] == 'writer' for record in fixture_records(self.directory)))
        writer = next(record for record in fixture_records(self.directory) if record['role'] == 'writer')
        self.assertIsNotNone(process_token(writer['pid']))
        directory = self.directory
        read_records = fixture_records
        reads = 0
        def late_enrollment(path):
            nonlocal reads
            reads += 1
            records = read_records(path)
            return [record for record in records if record['role'] != 'writer'] if reads == 1 else records
        with patch(__name__ + '.fixture_records', side_effect=late_enrollment):
            self.release_fixture()
        self.assertGreaterEqual(reads, 2)
        self.assertFalse(directory.exists())
        current = process_token(writer['pid'])
        self.assertNotEqual(current, {key: writer[key] for key in ('pid', 'start', 'boot')})

    def test_foreign_private_json_does_not_block_new_retirement(self):
        self.actor()
        directory = self.repo / '.git' / 'retirements'
        directory.mkdir(mode=0o700)
        foreign = {
            'lane-v-private-publication.json': '{"blob":"foreign","private_remote":true}',
            'lane-w-receipt.json': '{"status":"verified","path":"waiting/other.md"}',
            'unknown.json': '{not even valid JSON',
        }
        for name, content in foreign.items():
            (directory / name).write_text(content)
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.observed()['exit_enters'], 1)
        for name, content in foreign.items():
            self.assertEqual((directory / name).read_text(), content)
        self.assertEqual(len(list(directory.glob('*-offer.txt'))), 1)

    def test_wrapper_preserves_pending_and_usage_failure_status(self):
        self.actor('modal')
        pending = self.invoke()
        self.assertEqual(pending.returncode, 2, pending.stderr)
        self.assertEqual(json.loads(pending.stderr)['status'], 'pending')
        usage = self.invoke('--wait', '1801')
        self.assertEqual(usage.returncode, 2, usage.stderr)
        self.assertIn('wait in (0,1800]', usage.stderr)
        self.assertNotIn('Traceback', usage.stderr)
        missing_pane = subprocess.run(
            [os.environ.get('RETIRE_TEST_SCRIPT', str(HERE / 'retire.sh')),
             '--resume', '/no/such/state'], env=self.env, text=True,
            capture_output=True, timeout=12)
        self.assertEqual(missing_pane.returncode, 2, missing_pane.stderr)
        self.assertIn('the following arguments are required: pane', missing_pane.stderr)

    def test_claude_real_reply_row_with_valid_shard(self):
        self.actor('claude-real-reply-row')
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.observed()['exit_enters'], 1)

    def test_codex_real_reply_row_with_valid_shard(self):
        self.actor('codex-real-reply-row')
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.observed()['exit_enters'], 1)

    def test_claude_reply_row_with_native_status_suffix(self):
        self.actor('claude-real-reply-row-status')
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.observed()['exit_enters'], 1)

    def test_claude_reply_row_with_wrapped_native_status(self):
        self.actor('claude-real-reply-row-status-late')
        first = self.invoke('--wait', '.05')
        self.assertEqual(first.returncode, 2, first.stderr)
        path, state = self.state()
        self.assertEqual(state['offer']['status'], 'delivered')
        self.command(*self.tmux, 'resize-window', '-t', self.pane, '-x', '80')
        result = self.invoke('--resume', str(path), '--wait', '3')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.observed()['exit_enters'], 1)

    def test_claude_reply_row_with_space_at_wrap(self):
        self.actor('claude-real-reply-row-status-late')
        first = self.invoke('--wait', '.05')
        self.assertEqual(first.returncode, 2, first.stderr)
        path, state = self.state()
        self.assertEqual(state['offer']['status'], 'delivered')
        self.command(*self.tmux, 'resize-window', '-t', self.pane, '-x', '92')
        result = self.invoke('--resume', str(path), '--wait', '3')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_codex_declined_reply_row_with_bullet_footer(self):
        self.actor('decline-codex-real-reply-row')
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        path, state = self.state()
        self.assertEqual(state['disposition'], 'DECLINED')
        shard = path.with_suffix('.shard')
        data = shard_data(state['id'], state['identity'])
        data.update(author='caller', declined=True, provenance='caller after native declined reply',
                    caller_authored='written by lead on behalf of the session; Ted may resume it',
                    exact_resume_command='codex resume ' + FIXTURE_SESSION)
        shard.write_text(json.dumps(data))
        resumed = self.invoke('--resume', str(path), '--caller-shard')
        self.assertEqual(resumed.returncode, 0, resumed.stderr)

    def test_codex_footer_shaped_later_reply_stays_pending(self):
        self.assert_completion_block_pending('codex-spoofed-footer-reply')

    def test_codex_new_turn_after_footer_stays_pending(self):
        self.assert_completion_block_pending('codex-bullet-footer-later-turn')

    def test_codex_partial_rollout_after_footer_stays_pending(self):
        self.assert_completion_block_pending('codex-bullet-footer-malformed-rollout')

    def test_codex_cached_footer_witness_rechecked_before_publication(self):
        self.actor('codex-real-reply-row-invalid-shard')
        first = self.invoke()
        self.assertEqual(first.returncode, 2, first.stderr)
        self.assertIn('agent must establish its own session identity', first.stderr)
        path, state = self.state()
        self.assertEqual(state['disposition'], 'DONE')
        self.assertTrue(state['native_marker_witness'])
        shard = path.with_suffix('.shard')
        data = json.loads(shard.read_text())
        data['session_id'] = FIXTURE_SESSION
        shard.write_text(json.dumps(data))
        rollout = self.directory / f'codex-config/sessions/rollout-fixture-/rollout-{FIXTURE_SESSION}.jsonl'
        with rollout.open('a') as stream:
            stream.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'task_started', 'turn_id': 'later-turn'}}) + '\n')
        result = self.invoke('--resume', str(path))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('native final marker no longer current before handoff publication', result.stderr)
        self.assertNotIn('handoff_receipt', self.state()[1])
        self.assertFalse((self.repo / 'waiting').exists())

    def test_codex_footer_witness_rechecked_before_exit(self):
        self.actor('codex-real-reply-row')
        before = "            self.verify_native_session(session_id)\n"
        after = ("            self.verify_native_session(session_id)\n"
                 "            with open(self.native_binding()['observation']['rollout_path'], 'a') as stream:\n"
                 "                stream.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'task_started', 'turn_id': 'later-turn'}}) + '\\n')\n")
        entry = self.instrument(before, after)
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('handoff verified; native final marker no longer current', result.stderr)
        self.assertTrue(self.state()[1].get('handoff_receipt'))
        self.assertFalse((self.directory / 'exit-order.json').exists())

    def test_claude_real_reply_row_on_resume(self):
        self.actor('claude-real-reply-row-late')
        first = self.invoke('--wait', '.05')
        self.assertEqual(first.returncode, 2, first.stderr)
        path, state = self.state()
        self.assertEqual(state['offer']['status'], 'delivered')
        result = self.invoke('--resume', str(path), '--wait', '2')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.observed()['pastes'], 1)

    def test_codex_real_reply_row_on_resume(self):
        self.actor('codex-real-reply-row-late')
        first = self.invoke('--wait', '.05')
        self.assertEqual(first.returncode, 2, first.stderr)
        path, state = self.state()
        self.assertEqual(state['offer']['status'], 'delivered')
        result = self.invoke('--resume', str(path), '--wait', '2')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.observed()['pastes'], 1)

    def test_reply_row_cannot_publish_invalid_shard_on_resume(self):
        self.actor('claude-real-reply-row-late')
        self.assertEqual(self.invoke('--wait', '.05').returncode, 2)
        path, _ = self.state()
        shard = path.with_suffix('.shard')
        original = shard.read_bytes()
        data = json.loads(original)
        data['session_id'] = 'unknown'
        shard.write_text(json.dumps(data))
        bad = self.invoke('--resume', str(path), '--wait', '2')
        self.assertEqual(bad.returncode, 2, bad.stderr)
        self.assertIn('agent must establish its own session identity', bad.stderr)
        self.assertNotIn('handoff_receipt', self.state()[1])
        shard.write_bytes(original)
        good = self.invoke('--resume', str(path), '--wait', '2')
        self.assertEqual(good.returncode, 0, good.stderr)
        self.assertEqual(self.observed()['pastes'], 1)

    def test_wait_zero_rejected_and_maximum_accepted(self):
        self.actor()
        self.assertEqual(self.invoke('--wait', '0').returncode, 2)
        result = self.invoke('--wait', '1800')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.observed()['exit_enters'], 1)

    def test_twenty_minute_wait_is_accepted(self):
        self.actor()
        result = self.invoke('--wait', '1200')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.observed()['exit_enters'], 1)

    def test_codex_retires_dead_pane_and_path_only_commit(self):
        self.actor()
        (self.repo / 'unrelated').write_text('preserve staged content')
        self.git('add', 'unrelated')
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads((self.directory / 'exit-order.json').read_text())['receipt_before_exit'])
        self.assert_retained_dead_pane()
        self.assertIn('A  unrelated', self.git('status', '--short'))
        self.assertNotIn('unrelated', self.git('ls-tree', '-r', '--name-only', 'origin/master'))
        path, state = self.state()
        ledger = [json.loads(line) for line in path.with_suffix('.jsonl').read_text().splitlines()]
        actions = [record['action'] for record in ledger]
        self.assertLess(actions.index('handoff-receipt'), actions.index('original-exit-confirmed'))
        exit_send = next(i for i, record in enumerate(ledger) if record['action'] == 'send-attempt' and record.get('phase') == 'exit')
        self.assertLess(actions.index('handoff-receipt'), exit_send)
        self.assertTrue(any(record.get('receipt_type') == 'submitted' for record in ledger))
        self.assertFalse(any('payload' in record for record in ledger))
        index = self.git('show', 'origin/master:waiting/INDEX.md')
        self.assertIn('Session | Provider | Role | State | Last verified', index)
        self.assertIn(f'{FIXTURE_SESSION} | OpenAI | Utility | retired', index)
        self.assertFalse((self.repo / 'waiting').exists())
        self.assertFalse((self.repo / 'receipts').exists())

    def test_drifted_shared_checkout_cannot_trap_shard_or_receipt(self):
        self.actor()
        (self.repo / 'local-stray').write_text('local commit\n')
        self.git('add', 'local-stray')
        self.git('commit', '-m', 'unrelated local commit')
        (self.repo / 'seed').write_text('dirty shared file\n')
        (self.repo / 'receipts').mkdir()
        (self.repo / 'receipts' / 'unrelated.json').write_text('{"status":"local"}\n')
        head = self.git('rev-parse', 'HEAD')
        before = self.git('status', '--porcelain=v1')
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git('rev-parse', 'HEAD'), head)
        self.assertEqual(self.git('status', '--porcelain=v1'), before)
        self.assertFalse((self.repo / 'waiting').exists())
        path, state = self.state()
        self.assertEqual(self.git('show', 'origin/master:' + state['shard']), path.with_suffix('.publication').joinpath(state['shard']).read_text().strip())
        self.assertEqual(json.loads(self.git('show', 'origin/master:' + state['handoff_receipt']))['status'], 'retired')

    def test_stable_ordinary_draft_defers_offer(self):
        self.actor('stable-draft')
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        path, state = self.state()
        offer = state['offer']
        self.assertEqual((offer['status'], offer['reason']), ('deferred', 'existing-input'))
        self.assertFalse(offer['input_attempted'])
        self.assertEqual(self.observed()['pastes'], 0)
        self.assertEqual(self.observed()['enters'], 0)
        self.assertIn('› human unfinished draft', self.command(*self.tmux, 'capture-pane', '-p', '-t', self.pane))
        (self.directory / 'human-cleared-draft').touch()
        self.wait_for(lambda: 'human unfinished draft' not in
                      self.command(*self.tmux, 'capture-pane', '-p', '-t', self.pane))
        resumed = self.invoke('--resume', str(path), '--retry-deferred', 'offer')
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(self.state()[1]['id'], state['id'])
        self.assertEqual(self.observed()['pastes'], 1)
        self.assertEqual(self.observed()['exit_enters'], 1)

    def test_claude_stable_ordinary_draft_defers_literal_exit(self):
        self.actor('claude-exit-draft')
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('exit deferred before submission', result.stderr)
        state = self.state()[1]
        self.assertEqual(state['exit']['status'], 'deferred')
        self.assertFalse(state['exit']['input_attempted'])
        self.assertEqual(state['exit']['input_method'], 'typed')
        self.assertEqual(state['exit']['enters'], 0)
        self.assertEqual(self.observed()['pastes'], 1)
        self.assertFalse((self.directory / 'exit-order.json').exists())
        self.assertIn('ordinary human draft', self.command(*self.tmux, 'capture-pane', '-p', '-t', self.pane))
        self.assertTrue(state.get('handoff_receipt'))
        self.assertEqual(self.git('rev-parse', 'origin/master:' + state['shard']), state['shard_hash'])

    def test_codex_stable_ordinary_draft_defers_typed_exit(self):
        self.actor('codex-exit-draft')
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        state = self.state()[1]
        self.assertEqual(state['exit']['status'], 'deferred')
        self.assertFalse(state['exit']['input_attempted'])
        self.assertEqual(state['exit']['input_method'], 'typed')
        self.assertEqual(state['exit']['enters'], 0)
        self.assertEqual(self.observed()['pastes'], 1)
        self.assertIn('ordinary human draft', self.command(*self.tmux, 'capture-pane', '-p', '-t', self.pane))
        self.assertFalse((self.directory / 'exit-order.json').exists())
        self.assertEqual(self.git('rev-parse', 'origin/master:' + state['shard']), state['shard_hash'])

    def test_native_reader_failure_is_pending_without_exit(self):
        self.actor()
        entry = self.instrument("            proof = observe_native_session(process['agent'], pin)", "            raise RuntimeError('fixture reader unavailable')")
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('native session binding reader failed for pinned PID', result.stderr)
        self.assertNotIn('Traceback', result.stderr)
        self.assertNotIn('offer', self.state()[1])
        self.assertNotIn('exit', self.state()[1])

    def test_codex_offer_supplies_verified_id_and_resources(self):
        self.actor('resource')
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        state = self.state()[1]
        payload = Path(state['offer']['payload']).read_text()
        self.assertEqual(state['native_session_id'], FIXTURE_SESSION)
        self.assertIn('controller verified native session ID ' + state['native_session_id'], payload)
        self.assertIn('write ' + str(Path(state['offer']['payload']).with_name(state['id'] + '.shard')), payload)
        self.assertNotIn('Use exactly python3', payload)
        self.assertIn('Retain handles for any running exec calls', payload)
        self.assertIn('parent shell ending does not prove its descendants ended', payload)

    def test_missing_codex_reader_blocks_before_offer(self):
        self.actor()
        entry = self.instrument("        process = self.state['identity']['process']", "        process = self.state['identity']['process']")
        (entry.resolve().parents[2] / '_shared/native/codex_status.py').unlink()
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('native session binding reader unavailable', result.stderr)
        self.assertNotIn('offer', self.state()[1])

    def test_missing_shared_binding_blocks_before_offer(self):
        self.actor()
        entry = self.instrument("        process = self.state['identity']['process']", "        process = self.state['identity']['process']")
        (entry.resolve().parents[2] / '_shared/native/session_binding.py').unlink()
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('native session binding reader unavailable', result.stderr)
        self.assertNotIn('offer', self.state()[1])

    def test_shared_response_frame_required_before_offer(self):
        self.actor('claude')
        shared = self.directory / 'shared' / 'scripts' / 'tmux-message.py'
        old = shared.with_name('legacy-tmux-message.py')
        old.write_text('class DeliveryError(Exception):\n    pass\n\ndef read_response_rows(pane, socket):\n    return None\n')
        old.replace(shared)
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('shared screen helper contract unavailable', result.stderr)
        self.assertEqual(self.observed()['pastes'], 0)

    def test_offer_rechecks_binding_before_sender_input(self):
        self.actor('claude')
        before = "        attempt = self.state.get(phase)"
        after = ('        if phase == "offer":\n'
                 '            pointer = self.repo.parent / "actor-home/.claude/session-state" / ("current." + str(self.state["identity"]["process"]["pid"]))\n'
                 '            fields = pointer.read_text().split()\n'
                 f'            pointer.write_text("{OTHER_FIXTURE_SESSION} " + " ".join(fields[1:]) + "\\n")\n' + before)
        entry = self.instrument(before, after)
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('native session binding differs', result.stderr)
        self.assertNotIn('offer', self.state()[1])
        self.assertEqual(self.observed()['pastes'], 0)

    def test_wrong_native_session_shard_never_requests_exit(self):
        self.actor('wrong-shard-id')
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('shard differs from offered native session ID', result.stderr)
        state = self.state()[1]
        self.assertNotIn('handoff_receipt', state)
        self.assertNotIn('exit', state)
        self.assertNotIn('exit_notice', state)
        self.assertFalse((self.directory / 'exit-order.json').exists())

    def assert_native_fd_pending(self, mode):
        self.actor(mode)
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('pinned Codex native session binding unavailable', result.stderr)
        self.assertNotIn('offer', self.state()[1])
        self.assertNotIn('exit', self.state()[1])
        self.assertEqual(self.observed()['pastes'], 0)

    def test_codex_missing_native_fd_never_requests_exit(self):
        self.assert_native_fd_pending('missing-native-fd')

    def test_codex_ambiguous_native_fd_never_requests_exit(self):
        self.assert_native_fd_pending('ambiguous-native-fd')

    def test_claude_missing_pointer_never_requests_exit(self):
        self.actor('claude')
        next((self.directory / 'actor-home/.claude/session-state').glob('current.*')).unlink()
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('pinned Claude native session binding unavailable', result.stderr)
        self.assertNotIn('exit', self.state()[1])

    def test_claude_conflicting_present_pointers_never_request_exit(self):
        self.actor('claude')
        pointer = next((self.directory / 'actor-home/.claude/session-state').glob('current.*'))
        configured = self.directory / 'claude-config/session-state' / pointer.name
        configured.parent.mkdir(parents=True)
        fields = pointer.read_text().split()
        configured.write_text(OTHER_FIXTURE_SESSION + ' ' + ' '.join(fields[1:]) + '\n')
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('pinned Claude native session binding unavailable', result.stderr)
        self.assertNotIn('exit', self.state()[1])
        self.assertFalse((self.directory / 'exit-order.json').exists())

    def test_binding_change_after_publication_blocks_exit_baseline(self):
        self.actor('claude')
        before = "            if record['status'] == 'retired':"
        after = ('            pointer = self.repo.parent / "actor-home/.claude/session-state" / ("current." + str(self.state["identity"]["process"]["pid"]))\n'
                 '            fields = pointer.read_text().split()\n'
                 f'            pointer.write_text("{OTHER_FIXTURE_SESSION} " + " ".join(fields[1:]) + "\\n")\n' + before)
        entry = self.instrument(before, after)
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('native session binding differs', result.stderr)
        state = self.state()[1]
        self.assertIn('handoff_receipt', state)
        self.assertNotIn('exit_notice', state)
        self.assertNotIn('exit', state)
        self.assertEqual(self.observed()['enters'], 1)  # offer only
        self.assertFalse((self.directory / 'exit-order.json').exists())

    def test_send_rechecks_binding_after_notice_baseline(self):
        self.actor('claude')
        before = "        if phase == 'exit':\n            preserved = object_record"
        after = ('        if phase == "exit":\n'
                 '            pointer = self.repo.parent / "actor-home/.claude/session-state" / ("current." + str(self.state["identity"]["process"]["pid"]))\n'
                 '            fields = pointer.read_text().split()\n'
                 f'            pointer.write_text("{OTHER_FIXTURE_SESSION} " + " ".join(fields[1:]) + "\\n")\n' + before)
        entry = self.instrument(before, after)
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('native session binding differs', result.stderr)
        state = self.state()[1]
        self.assertIn('exit_notice', state)
        self.assertNotIn('exit', state)
        self.assertEqual(self.observed()['enters'], 1)  # offer only
        self.assertFalse((self.directory / 'exit-order.json').exists())

    def test_changed_binding_retry_never_requests_exit(self):
        self.actor('claude-exit-draft')
        self.assertEqual(self.invoke().returncode, 2)
        path, state = self.state()
        self.assertEqual(state['exit']['status'], 'deferred')
        pointer = next((self.directory / 'actor-home/.claude/session-state').glob('current.*'))
        fields = pointer.read_text().split()
        pointer.write_text(OTHER_FIXTURE_SESSION + ' ' + ' '.join(fields[1:]) + '\n')
        self.command(*self.tmux, 'send-keys', '-t', self.pane, 'C-u')
        result = self.invoke('--resume', str(path), '--retry-deferred', 'exit')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('native session binding differs', result.stderr)
        self.assertEqual(self.observed()['enters'], 1)
        self.assertFalse((self.directory / 'exit-order.json').exists())
        self.assertNotEqual(self.state()[1]['status'], 'retired')

    def test_claude_stale_process_pointer_never_requests_exit(self):
        self.actor('claude')
        pointer = next((self.directory / 'actor-home/.claude/session-state').glob('current.*'))
        fields = pointer.read_text().split()
        pointer.write_text(fields[0] + ' 0 ' + fields[2] + '\n')
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('pinned Claude native session binding unavailable', result.stderr)
        self.assertNotIn('exit', self.state()[1])
        self.assertFalse((self.directory / 'exit-order.json').exists())

    def test_claude_wrong_native_session_shard_never_requests_exit(self):
        self.actor('claude-wrong-shard-id')
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('shard differs from offered native session ID', result.stderr)
        self.assertNotIn('exit', self.state()[1])
        self.assertFalse((self.directory / 'exit-order.json').exists())

    def test_uppercase_claude_pointer_matches_native_notice(self):
        self.actor('claude-uppercase')
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        state = self.state()[1]
        self.assertEqual(state['native_session_id'], FIXTURE_SESSION.upper())
        self.assertEqual(state['status'], 'retired')
        self.assertTrue(json.loads((self.directory / 'exit-order.json').read_text())['receipt_before_exit'])

    def test_switched_native_session_cannot_replace_offered_id(self):
        self.actor('claude-switched-wrong-shard-id')
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('shard differs from offered native session ID', result.stderr)
        state = self.state()[1]
        self.assertEqual(state['native_session_id'], FIXTURE_SESSION)
        self.assertNotIn('handoff_receipt', state)
        self.assertNotIn('exit', state)
        self.assertFalse((self.directory / 'exit-order.json').exists())

    def test_narrow_pane_joined_native_exit_notice(self):
        self.actor('narrow-notice')
        self.command(*self.tmux, 'resize-window', '-t', self.pane, '-x', '60')
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.state()[1]['status'], 'retired')

    def test_retry_deferred_exit_requires_current_pair(self):
        self.actor('codex-exit-draft')
        self.assertEqual(self.invoke().returncode, 2)
        path, state = self.state()
        self.assertEqual(state['exit']['status'], 'deferred')
        self.command(*self.tmux, 'send-keys', '-t', self.pane, 'C-u')
        result = self.invoke('--resume', str(path), '--retry-deferred', 'exit')
        self.assertEqual(result.returncode, 0, result.stderr)
        current = self.state()[1]
        self.assertEqual(current['status'], 'retired')
        self.assertGreaterEqual(current['exit']['enters'], 1)
        self.assertTrue(json.loads((self.directory / 'exit-order.json').read_text())['receipt_before_exit'])

    def test_wrong_session_exit_notice_is_pending(self):
        self.actor('wrong-exit-notice')
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('fresh same-session exit notice', result.stderr)
        self.assertNotEqual(self.state()[1]['status'], 'retired')
        self.assertTrue(self.state()[1].get('handoff_receipt'))

    def test_claude_wrong_session_exit_notice_is_pending(self):
        self.actor('claude-wrong-exit-notice')
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('fresh same-session exit notice', result.stderr)
        self.assertNotEqual(self.state()[1]['status'], 'retired')

    def test_claude_model_exit_notice_retires_dead_pane(self):
        self.actor('claude-model-exit-notice', retain_dead=True)
        result = self.invoke()
        self.assert_retained_dead_pane()
        self.assertEqual(result.returncode, 0, result.stderr)
        state = self.state()[1]
        self.assertEqual(state['status'], 'retired')
        self.assertEqual(state['exit_notice'], {'session_id': FIXTURE_SESSION, 'plain': 0, 'model': 0})
        self.assertEqual(self.observed()['exit_enters'], 1)

    def claude_model_exit_cleared_quote_pending(self):
        self.actor('claude-model-exit-notice-with-quote', retain_dead=True)
        stuck = self.invoke()
        self.assert_retained_dead_pane()
        self.assertEqual(stuck.returncode, 2, stuck.stderr)
        self.assertIn('retirement pending original process end and fresh same-session exit notice', stuck.stderr)
        path, pending = self.state()
        saved = pending['exit_notice']
        self.assertEqual(saved, {'session_id': FIXTURE_SESSION, 'plain': 0, 'model': 1})
        self.assertEqual(pending['exit']['enters'], 1)
        self.assertIsNone(process_token(pending['identity']['process']['pid']))
        receipt_path = 'origin/master:' + pending['handoff_receipt']
        self.assertEqual(json.loads(self.git('show', receipt_path))['status'], 'pending-exit')
        return path, pending, receipt_path

    def legacy_claude_model_exit_pending(self):
        path, pending, receipt_path = self.claude_model_exit_cleared_quote_pending()
        # Store the pre-change representation of the same captured baseline.
        pending['exit_notice'] = {'session_id': FIXTURE_SESSION, 'before': pending['exit_notice']['plain']}
        del pending['pane_anchor']
        holder = pending.pop('exit_pty')['process']
        path.write_text(json.dumps(pending))
        self.wait_for(lambda: process_token(holder['pid']) != holder)
        return path, pending, receipt_path

    def invoke_legacy_claude_resume(self, path, state, *options):
        # Exercise the old PID format on both servers, preserving it if present.
        pane_root = str(state['identity']['process']['pid'])
        before = '            return dict(zip(keys, values))'
        entry = self.instrument(before, '            index = keys.index("pane_pid")\n'
                                f'            values[index] = values[index] or {pane_root!r}\n' + before)
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            return self.invoke('--resume', str(path), *options)

    def test_legacy_exit_without_reported_pid_stays_pending(self):
        path, pending, _ = self.legacy_claude_model_exit_pending()
        before = '            return dict(zip(keys, values))'
        entry = self.instrument(before, '            values[keys.index("pane_pid")] = ""\n' + before)
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            self.assert_pending_exit_resume(path, pending, 'legacy exit pending original pane PID')

    def test_legacy_claude_model_exit_resume_requires_attestation(self):
        path, pending, receipt_path = self.legacy_claude_model_exit_pending()
        original_receipt = self.git('show', receipt_path)
        for previously_attested in (False, True):
            with self.subTest(previously_attested=previously_attested):
                if previously_attested:
                    pending['attested_single_harness_pane'] = True
                    path.write_text(json.dumps(pending))
                resumed = self.invoke_legacy_claude_resume(path, pending)
                self.assertEqual(resumed.returncode, 2, resumed.stderr)
                self.assertIn(ATTEST_SINGLE_HARNESS_PANE, resumed.stderr)
                self.assertIn('SKILL.md recovery section', resumed.stderr)
                self.assertEqual(self.git('show', receipt_path), original_receipt)
                self.assertEqual(self.state()[1]['exit'], pending['exit'])
                self.assertEqual(self.observed()['exit_enters'], 1)
        ledger = [json.loads(line) for line in path.with_suffix('.jsonl').read_text().splitlines()]
        self.assertEqual([row['phase'] for row in ledger if row['action'] == 'send-attempt'], ['offer', 'exit'])

    def test_stuck_claude_model_exit_recovers_with_attested_resume(self):
        path, pending, receipt_path = self.legacy_claude_model_exit_pending()
        resumed = self.invoke_legacy_claude_resume(path, pending, ATTEST_SINGLE_HARNESS_PANE)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        state = self.state()[1]
        self.assertEqual(state['status'], 'retired')
        self.assertEqual(state['exit_notice'], pending['exit_notice'])
        self.assertIs(state['attested_single_harness_pane'], True)
        self.assertEqual(state['exit'], pending['exit'])
        self.assertEqual(state['shard_hash'], pending['shard_hash'])
        receipt = json.loads(self.git('show', receipt_path))
        self.assertEqual((receipt['status'], receipt['exit_notice_session']), ('retired', FIXTURE_SESSION))
        ledger = [json.loads(line) for line in path.with_suffix('.jsonl').read_text().splitlines()]
        self.assertEqual([row['phase'] for row in ledger if row['action'] == 'send-attempt'], ['offer', 'exit'])
        self.assertIn('single-harness-pane-attested', [row['action'] for row in ledger])
        self.assertEqual(self.observed()['exit_enters'], 1)

    def pending_fresh_exit_notice(self, mode='claude-model-exit-notice'):
        self.actor(mode)
        before = '        self.exit_verified = True  # Current process+notice pair, never loaded state authority.'
        entry = self.instrument(before, '        raise Stop("fixture held publication")\n' + before)
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('fixture held publication', result.stderr)
        self.assert_retained_dead_pane()
        return self.state()

    def assert_pending_exit_resume(self, path, state, reason):
        result = self.invoke('--resume', str(path))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn(reason, result.stderr)
        self.assertEqual(self.state()[1]['exit'], state['exit'])
        receipt = json.loads(self.git('show', 'origin/master:' + state['handoff_receipt']))
        self.assertEqual(receipt['status'], 'pending-exit')
        self.assertEqual(self.observed()['exit_enters'], 1)

    def legacy_pre_exit_state(self):
        before = '            self.start_exit_pty_hold()'
        entry = self.instrument(before, '            raise Stop("fixture stopped before exit")\n' + before)
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            stopped = self.invoke()
        self.assertEqual(stopped.returncode, 2, stopped.stderr)
        self.assertIn('fixture stopped before exit', stopped.stderr)
        path, state = self.state()
        self.assertIn('handoff_receipt', state)
        self.assertNotIn('exit', state)
        self.assertNotIn('exit_pty', state)
        anchor = state.pop('pane_anchor')
        path.write_text(json.dumps(state))
        return path, state, anchor

    def test_legacy_pre_exit_resume_pins_original_live_root(self):
        self.actor()
        path, state, anchor = self.legacy_pre_exit_state()
        resumed = self.invoke('--resume', str(path))
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(self.state()[1]['pane_anchor'], anchor)
        receipt = json.loads(self.git('show', 'origin/master:' + state['handoff_receipt']))
        self.assertEqual(receipt['status'], 'retired')
        self.assertEqual(self.observed()['exit_enters'], 1)

    def test_legacy_pre_exit_resume_refuses_changed_pane_root(self):
        self.actor()
        path, state, _ = self.legacy_pre_exit_state()
        self.command(*self.tmux, 'respawn-pane', '-k', '-t', self.pane, 'exec sleep 30')
        replacement = self.command(*self.tmux, 'display-message', '-p', '-t', self.pane, '#{pane_pid}')
        self.assertNotEqual(replacement, state['identity']['pane_pid'])
        resumed = self.invoke('--resume', str(path))
        self.assertEqual(resumed.returncode, 2, resumed.stderr)
        self.assertIn('legacy pre-exit pane root or socket identity changed or incomplete', resumed.stderr)
        self.assertEqual(self.state()[1], state)
        self.assertFalse((self.directory / 'exit-order.json').exists())

    def test_legacy_pre_exit_resume_requires_recorded_pane_root_start(self):
        self.actor(retain_dead=False)
        path, state, anchor = self.legacy_pre_exit_state()
        self.assertNotEqual(state['identity']['process']['pid'], anchor['root']['pid'])
        resumed = self.invoke('--resume', str(path))
        self.assertEqual(resumed.returncode, 2, resumed.stderr)
        self.assertIn('legacy pre-exit pane root or socket identity changed or incomplete', resumed.stderr)
        self.assertEqual(self.state()[1], state)
        self.assertFalse((self.directory / 'exit-order.json').exists())

    def test_legacy_deferred_exit_cannot_acquire_a_new_anchor(self):
        self.actor()
        path, state, _ = self.legacy_pre_exit_state()
        state['exit'] = {'status': 'deferred', 'paste_attempted': False}
        path.write_text(json.dumps(state))
        resumed = self.invoke('--resume', str(path), '--retry-deferred', 'exit')
        self.assertEqual(resumed.returncode, 2, resumed.stderr)
        self.assertIn('trustworthy pre-exit pane identity', resumed.stderr)
        self.assertEqual(self.state()[1], state)
        self.assertFalse((self.directory / 'exit-order.json').exists())

    def assert_reported_pane_root_mismatch(self, mode):
        path, state = self.pending_fresh_exit_notice(mode)
        before = '            return dict(zip(keys, values))'
        entry = self.instrument(before, '            values[keys.index("pane_pid")] = "1"\n' + before)
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            self.assert_pending_exit_resume(path, state, 'reported pane root PID differs from the pin')

    def test_plain_codex_exit_rejects_mismatched_reported_pid(self):
        self.assert_reported_pane_root_mismatch('done')

    def test_plain_claude_exit_rejects_mismatched_reported_pid(self):
        self.assert_reported_pane_root_mismatch('claude')

    def test_exit_rejects_changed_server_tty_device(self):
        path, state = self.pending_fresh_exit_notice()
        before = 'def verify_pty_device(anchor, device, pane_dead):'
        entry = self.instrument(before, before + '\n    device = [device[0] + 1, *device[1:]]')
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            self.assert_pending_exit_resume(path, state, 'pinned pane tty device changed')

    def test_killed_holder_refuses_dead_respawn_with_reused_tty(self):
        path, state = self.pending_fresh_exit_notice()
        holder = state['exit_pty']['process']
        pin = os.pidfd_open(holder['pid'])
        try:
            self.assertEqual(process_token(holder['pid']), holder)
            signal.pidfd_send_signal(pin, signal.SIGTERM)
            self.wait_for(lambda: process_token(holder['pid']) != holder)
        finally:
            os.close(pin)
        notice = CLAUDE_MODEL_NOTICE_HEADER + '\n' + CLAUDE_MODEL_NOTICE_COMMAND + '\x1b[0m\n'
        reserved = []
        try:
            for _ in range(20):
                self.command(*self.tmux, 'respawn-pane', '-k', '-t', self.pane,
                             'sleep .4; printf %s ' + shlex.quote(notice))
                tty = self.command(*self.tmux, 'display-message', '-p', '-t', self.pane, '#{pane_tty}')
                if tty == state['pane_anchor']['tty']:
                    break
                # Keep any earlier free slot occupied while retrying allocation.
                reserved.append(os.open(tty, os.O_RDONLY | os.O_NOCTTY))
                time.sleep(.05)
            self.assertEqual(tty, state['pane_anchor']['tty'])
            self.wait_for(lambda: self.command(*self.tmux, 'display-message', '-p',
                                              '-t', self.pane, '#{pane_dead}') == '1')
            self.assertIn(CLAUDE_MODEL_NOTICE_COMMAND, self.command(*self.tmux, 'capture-pane', '-p', '-t', self.pane))
            self.assert_pending_exit_resume(path, state, 'pre-exit tty hold ended')
        finally:
            for fd in reserved:
                os.close(fd)

    def test_replaced_holder_identity_stays_pending(self):
        path, state = self.pending_fresh_exit_notice()
        with self.pause_pty_holder(state):
            changed = json.loads(path.read_text())
            pin = changed['exit_pty']['process']
            pin['start'] = str(int(pin['start']) + 1)
            path.write_text(json.dumps(changed))
            self.assert_pending_exit_resume(path, state, 'pinned process PID was reused')

    def test_holder_boot_mismatch_stays_pending(self):
        path, state = self.pending_fresh_exit_notice()
        with self.pause_pty_holder(state):
            changed = json.loads(path.read_text())
            changed['exit_pty']['process']['boot'] = 'different-boot'
            path.write_text(json.dumps(changed))
            self.assert_pending_exit_resume(path, state, 'pinned process boot changed')

    def test_holder_releases_on_proven_exit_deferral(self):
        self.actor('claude-exit-draft')
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        state = self.state()[1]
        holder = state['exit_pty']['process']
        self.wait_for(lambda: process_token(holder['pid']) != holder)
        self.assertEqual(state['exit']['status'], 'deferred')
        self.assertFalse(state['exit']['input_attempted'])
        self.assertEqual(state['exit']['enters'], 0)
        self.assertFalse((self.directory / 'exit-order.json').exists())
        receipt = json.loads(self.git('show', 'origin/master:' + state['handoff_receipt']))
        self.assertEqual(receipt['status'], 'pending-exit')

    def test_holder_releases_when_controller_dies_before_exit_attempt(self):
        self.actor()
        before = "            try:\n                self.send('exit',"
        entry = self.instrument(before, '            os._exit(3)\n' + before)
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            result = self.invoke()
        self.assertEqual(result.returncode, 3, result.stderr)
        state = self.state()[1]
        holder = state['exit_pty']['process']
        self.wait_for(lambda: process_token(holder['pid']) != holder)
        self.assertNotIn('exit', state)
        self.assertFalse((self.directory / 'exit-order.json').exists())
        receipt = json.loads(self.git('show', 'origin/master:' + state['handoff_receipt']))
        self.assertEqual(receipt['status'], 'handoff-verified')

    def assert_holder_expires_with_inherited_blocked_alarm(self, *, suppress_alarm=False):
        before = '                                      pass_fds=(fd,), start_new_session=True,'
        entry = self.instrument(before, before + '\n'
                                '                                      preexec_fn=lambda: signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM}),')
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            before = '    signal.signal(signal.SIGALRM, signal.SIG_DFL)'
            entry = self.instrument(before, '    inherited_mask = signal.pthread_sigmask(signal.SIG_BLOCK, set())\n' + before)
        bound = 4
        observation = self.directory / 'holder-alarm.json'
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            before = '    signal.alarm(_PTY_HOLD_SECONDS)'
            after = (f'    _PTY_HOLD_SECONDS = {bound}\n'
                     '    current_mask = signal.pthread_sigmask(signal.SIG_BLOCK, set())\n'
                     f'    Path({str(observation)!r}).write_text(json.dumps([time.monotonic(),\n'
                     '        signal.SIGALRM in inherited_mask, signal.SIGALRM in current_mask]))\n')
            entry = self.instrument(before, after if suppress_alarm else after + before)
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            path, state = self.pending_fresh_exit_notice()
        started, inherited_blocked, still_blocked = json.loads(observation.read_text())
        self.assertTrue(inherited_blocked)
        self.assertFalse(still_blocked)
        holder = state['exit_pty']['process']
        descriptor = Path(f"/proc/{holder['pid']}/fd/{state['exit_pty']['fd']}")
        self.assertEqual(process_token(holder['pid']), holder)
        self.assertTrue(descriptor.is_symlink())
        self.wait_for(lambda: process_token(holder['pid']) != holder)
        self.assertFalse(descriptor.is_symlink())
        elapsed = time.monotonic() - started
        self.assertGreaterEqual(elapsed, bound - .05)
        self.assertLess(elapsed, bound + 1.5)
        self.assert_pending_exit_resume(path, state, 'pre-exit tty hold ended')

    def test_holder_expiry_unblocks_inherited_alarm(self):
        self.assert_holder_expires_with_inherited_blocked_alarm()

    def test_holder_expiry_uses_monotonic_deadline_without_alarm(self):
        self.assert_holder_expires_with_inherited_blocked_alarm(suppress_alarm=True)

    def holder_device_probe_pending(self, fault, fault_source):
        before = '_PTY_PROBE_INTERVAL = 5'
        entry = self.instrument(before, '_PTY_PROBE_INTERVAL = 1')
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            before = 'def verify_pty_device(anchor, device, pane_dead):'
            entry = self.instrument(before, before + '\n'
                                    '    if sys.argv[1] == "--hold-exit-pty" and pane_dead == "1":\n'
                                    f'        if Path({str(fault)!r}).exists():\n' + fault_source)
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            return self.pending_fresh_exit_notice()

    def test_holder_releases_on_confirmed_device_mismatch(self):
        fault = self.directory / 'holder-device-mismatch'
        path, state = self.holder_device_probe_pending(fault, '            device = [device[0] + 1, *device[1:]]')
        holder = state['exit_pty']['process']
        descriptor = Path(f"/proc/{holder['pid']}/fd/{state['exit_pty']['fd']}")
        self.assertEqual(process_token(holder['pid']), holder)
        self.assertTrue(descriptor.is_symlink())
        fault.touch()
        self.wait_for(lambda: process_token(holder['pid']) != holder)
        self.assertFalse(descriptor.is_symlink())
        self.assert_pending_exit_resume(path, state, 'pre-exit tty hold ended')

    def test_holder_retries_transient_device_probe_failure(self):
        fault = self.directory / 'holder-device-transient'
        failed = self.directory / 'holder-device-failed'
        retried = self.directory / 'holder-device-retried'
        path, state = self.holder_device_probe_pending(
            fault, f'            if not Path({str(failed)!r}).exists():\n'
            f'                Path({str(failed)!r}).touch()\n'
            '                raise PermissionError("fixture transient device probe")\n'
            f'            Path({str(retried)!r}).touch()')
        holder = state['exit_pty']['process']
        fault.touch()
        self.wait_for(retried.exists)
        self.assertEqual(process_token(holder['pid']), holder)
        resumed = self.invoke('--resume', str(path))
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(self.observed()['exit_enters'], 1)

    @contextmanager
    def pause_pty_holder(self, state):
        # A descheduled holder keeps its descriptor open during the control action.
        holder = state['exit_pty']['process']
        pidfd = os.pidfd_open(holder['pid'])
        try:
            self.assertEqual(process_token(holder['pid']), holder)
            signal.pidfd_send_signal(pidfd, signal.SIGSTOP)
            try:
                yield
            finally:
                signal.pidfd_send_signal(pidfd, signal.SIGCONT)
        finally:
            os.close(pidfd)

    def test_respawn_before_exit_request_is_refused(self):
        self.actor('stable-draft')
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        path, state = self.state()
        self.assertNotIn('exit', state)
        self.command(*self.tmux, 'respawn-pane', '-k', '-t', self.pane, 'exec sleep 30')
        script = self.instrument(
            '        self.private()  # No control send to an unverified destination.',
            '        self.path = Path(self.args.resume)\n'
            '        self.load_resume()\n'
            '        self.start_exit_pty_hold()\n'
            '        return',
        )
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(script)}):
            result = self.invoke('--resume', str(path))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('live pane root or server identity changed', result.stderr)
        self.assertNotIn('exit_pty', self.state()[1])

    def test_dead_respawn_with_same_notice_is_refused(self):
        path, state = self.pending_fresh_exit_notice()
        notice = CLAUDE_MODEL_NOTICE_HEADER + '\n' + CLAUDE_MODEL_NOTICE_COMMAND + '\x1b[0m\n'
        with self.pause_pty_holder(state):
            self.command(*self.tmux, 'respawn-pane', '-k', '-t', self.pane,
                         'printf %s ' + shlex.quote(notice))
            self.wait_for(lambda: self.command(*self.tmux, 'display-message', '-p',
                                              '-t', self.pane, '#{pane_dead}') == '1')
            self.assertIn(CLAUDE_MODEL_NOTICE_COMMAND, self.command(*self.tmux, 'capture-pane', '-p', '-t', self.pane))
            self.assert_pending_exit_resume(path, state, 'pane root was replaced')

    def test_different_pane_on_same_server_is_refused(self):
        path, state = self.pending_fresh_exit_notice()
        replacement = self.new_fixture_pane('exec sleep 30')
        with self.pause_pty_holder(state):
            self.command(*self.tmux, 'kill-pane', '-t', self.pane)
            self.assertNotEqual(replacement, self.pane)
            self.assert_pending_exit_resume(path, state, 'pending original process end and fresh same-session exit notice')

    def test_new_tmux_server_at_same_socket_is_refused(self):
        path, state = self.pending_fresh_exit_notice()
        original_pane = self.pane
        with self.pause_pty_holder(state):
            self.release_server()
            self.actor('hold')
            self.assertEqual(self.pane, original_pane)
            self.assertEqual(self.command(*self.tmux, 'display-message', '-p', '#{socket_path}'), state['socket'])
            result = self.invoke('--resume', str(path))
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn('pinned tmux server identity changed', result.stderr)
            self.assertEqual(self.observed()['pastes'], 0)
            receipt = json.loads(self.git('show', 'origin/master:' + state['handoff_receipt']))
            self.assertEqual(receipt['status'], 'pending-exit')

    def test_reused_pid_cannot_prove_exit(self):
        path, state = self.pending_fresh_exit_notice()
        original = state['identity']['process']
        before = '    """Only an absent proc entry establishes absence. Other failures propagate."""'
        entry = self.instrument(before, before + f'\n    if pid == {original["pid"]}:\n'
                                f'        return {str(int(original["start"]) + 1)!r}, "Z"')
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            self.assert_pending_exit_resume(path, state, 'pinned process PID was reused')

    def test_live_wrapper_is_pending_after_actor_exit(self):
        self.actor(retain_dead=False)
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        path, state = self.state()
        self.assertIsNone(process_token(state['identity']['process']['pid']))
        root = state['pane_anchor']['root']
        self.assertEqual(process_token(root['pid']), root)
        self.assertEqual(self.command(*self.tmux, 'display-message', '-p', '-t', self.pane, '#{pane_dead}'), '0')
        self.assert_pending_exit_resume(path, state, 'pending original process end and fresh same-session exit notice')

    def test_process_end_still_requires_dead_pane(self):
        path, state = self.pending_fresh_exit_notice()
        before = '        return pane\n\n    def transport_env'
        entry = self.instrument(before, '        pane["pane_dead"] = "0"\n' + before)
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            self.assert_pending_exit_resume(path, state, 'pending original process end and fresh same-session exit notice')

    def test_exit_capture_requires_pane_still_dead(self):
        path, state = self.pending_fresh_exit_notice()
        before = '            pane_after = self.exit_pane()  # Recheck continuity across the capture commands.'
        entry = self.instrument(before, before + '\n            pane_after["pane_dead"] = "0"')
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            self.assert_pending_exit_resume(path, state, 'pending original process end and fresh same-session exit notice')

    def test_legacy_pending_exit_without_pre_exit_pin_is_refused(self):
        path, state = self.pending_fresh_exit_notice()
        with self.pause_pty_holder(state):
            missing_hold = dict(state)
            del missing_hold['exit_pty']
            path.write_text(json.dumps(missing_hold))
            self.assert_pending_exit_resume(path, state, 'trustworthy pre-exit tty hold')
            missing_anchor = dict(state)
            del missing_anchor['pane_anchor']
            path.write_text(json.dumps(missing_anchor))
            self.assert_pending_exit_resume(path, state, 'trustworthy pre-exit pane identity')

    def test_empty_process_start_cannot_prove_exit(self):
        path, state = self.pending_fresh_exit_notice()
        state['identity']['process']['start'] = ''
        path.write_text(json.dumps(state))
        self.assert_pending_exit_resume(path, state, 'trustworthy pre-exit process identity')

    def assert_retained_dead_pane(self):
        observation = self.command(*self.tmux, 'list-panes', '-a', '-F', '#{pane_id} #{pane_dead}')
        self.assertIn(self.pane + ' 1', observation.splitlines())

    def test_modern_claude_model_exit_ignores_attestation(self):
        for attest in (False, True):
            with self.subTest(attest=attest):
                self.assertTrue(self.claude_model_notice_fresh(model_before=0, attest=attest))
        path, original, receipt_path = self.claude_model_exit_cleared_quote_pending()
        original_receipt = self.git('show', receipt_path)
        resumed = self.invoke('--resume', str(path), ATTEST_SINGLE_HARNESS_PANE)
        self.assertEqual(resumed.returncode, 2, resumed.stderr)
        self.assertIn('pending original process end and fresh same-session exit notice', resumed.stderr)
        self.assertEqual(self.git('show', receipt_path), original_receipt)
        state = self.state()[1]
        self.assertEqual(state['exit_notice'], original['exit_notice'])
        self.assertNotIn('attested_single_harness_pane', state)
        self.assertEqual(self.observed()['exit_enters'], 1)

    def test_modern_claude_model_exit_does_not_record_attestation(self):
        path, _ = self.pending_fresh_exit_notice()
        result = self.invoke('--resume', str(path), ATTEST_SINGLE_HARNESS_PANE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('attested_single_harness_pane', self.state()[1])

    def test_legacy_claude_plain_exit_ignores_attestation(self):
        path, pending = self.pending_fresh_exit_notice(mode='claude')
        pending['exit_notice'] = {'session_id': FIXTURE_SESSION, 'before': pending['exit_notice']['plain']}
        path.write_text(json.dumps(pending))
        result = self.invoke('--resume', str(path), ATTEST_SINGLE_HARNESS_PANE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('attested_single_harness_pane', self.state()[1])

    def test_attest_single_harness_pane_requires_resume(self):
        self.pane = FIXTURE_PANE
        result = self.invoke(ATTEST_SINGLE_HARNESS_PANE)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('usage:', result.stderr)
        self.assertIn(ATTEST_SINGLE_HARNESS_PANE + ' requires --resume', result.stderr)
        self.assertFalse((self.repo / '.git' / 'retirements').exists())

    def test_legacy_claude_model_exit_refuses_different_pane_root(self):
        path, pending, receipt_path = self.legacy_claude_model_exit_pending()
        prior_receipt = self.git('show', receipt_path)
        different_pid = str(os.getpid())
        self.assertNotEqual(pending['identity']['pane_pid'], different_pid)
        pending['identity']['pane_pid'] = different_pid
        path.write_text(json.dumps(pending))
        result = self.invoke_legacy_claude_resume(path, pending, ATTEST_SINGLE_HARNESS_PANE)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('reported pane root PID differs from the pin', result.stderr)
        self.assertEqual(self.git('show', receipt_path), prior_receipt)
        self.assertNotIn('attested_single_harness_pane', self.state()[1])
        self.assertEqual(self.observed()['exit_enters'], 1)

    def test_claude_model_exit_cleared_quote_can_mask_real_notice(self):
        self.claude_model_exit_cleared_quote_pending()
        screen = self.command(*self.tmux, 'capture-pane', '-p', '-J', '-S', '-', '-t', self.pane)
        self.assertEqual(screen.count(CLAUDE_MODEL_NOTICE_COMMAND), 1)
        self.assertNotIn('Quoted exit notice', screen)

    def run_wrapped_claude_model_exit(self, mode, suffix):
        self.actor(mode, retain_dead=True)
        result = self.invoke()
        self.assert_retained_dead_pane()
        capture = [*self.tmux, 'capture-pane', '-p', '-t', self.pane]
        notice = CLAUDE_MODEL_NOTICE_COMMAND + suffix
        self.assertEqual(self.command(*self.tmux, 'display-message', '-p', '-t', self.pane, '#{pane_width}'), '40')
        self.assertNotIn(notice, self.command(*capture))
        self.assertIn(notice, self.command(*capture, '-J'))
        return result

    def test_wrapped_claude_model_exit_notice_retires_dead_pane(self):
        result = self.run_wrapped_claude_model_exit('claude-model-exit-notice-narrow', '')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.state()[1]['status'], 'retired')

    def test_wrapped_claude_model_exit_notice_trailing_text_stays_pending(self):
        result = self.run_wrapped_claude_model_exit('claude-model-exit-notice-narrow-trailing', ' trailing text')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('fresh same-session exit notice', result.stderr)
        state = self.state()[1]
        receipt = json.loads(self.git('show', 'origin/master:' + state['handoff_receipt']))
        self.assertEqual(receipt['status'], 'pending-exit')

    def test_claude_styled_baseline_capture_failure_withholds_exit(self):
        self.actor('claude')
        before = "            styled = checked(self.tmux + ['capture-pane', '-e', '-p', '-J', '-S', '-'"
        entry = self.instrument(before, "            raise Stop('fixture styled capture unavailable')\n" + before)
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('unable to capture Claude model exit notice baseline', result.stderr)
        state = self.state()[1]
        self.assertTrue(state.get('handoff_receipt'))
        self.assertNotIn('exit_notice', state)
        self.assertNotIn('exit', state)
        self.assertFalse((self.directory / 'exit-order.json').exists())


    def model_notice_observer(self, pane=FIXTURE_PANE, agent='claude'):
        script = Path(os.environ.get('RETIRE_TEST_SCRIPT', str(HERE / 'retire.sh'))).with_name('retire.py')
        spec = importlib.util.spec_from_file_location('retire-claude-model-notice-test', script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        observer = module.Retirement(SimpleNamespace(pane=pane, attest_single_harness_pane=True))
        observer.tmux = ['tmux', '-L', 'inert-owned-unit-test']
        observer.state = {'identity': {'pane_pid': '123', 'process': {'agent': agent, 'pid': 123}},
                          'exit': {'status': 'ambiguous', 'input_attempted': True, 'enters': 1},
                          'exit_notice': {'session_id': FIXTURE_SESSION, 'before': 0}}
        observer.exit_pane = lambda: {'pane_dead': '1'}
        observer.persist = lambda: None
        observer.audit = lambda *_: None
        return module, observer

    def claude_model_notice_fresh(self, command=CLAUDE_MODEL_NOTICE_COMMAND, header=CLAUDE_MODEL_NOTICE_HEADER,
                                  before=0, model_before=None, tail='', opening='', agent='claude',
                                  styled_error=None, dead_metadata='1|0|240|' + TMUX_DEAD_TIME,
                                  dead_row=TMUX_DEAD_ROW, plain_capture=None, process_pid=123, metadata_error=None,
                                  reported_pid='123', attest=True):
        module, observer = self.model_notice_observer(agent=agent)
        observer.args.attest_single_harness_pane = attest
        observer.state['identity']['process']['pid'] = process_pid
        if model_before is None:
            observer.state['exit_notice']['before'] = before
        else:
            observer.state['exit_notice'] = {'session_id': FIXTURE_SESSION, 'plain': before, 'model': model_before}
        styled = opening + header + '\n' + command + '\n' + tail + '\n' + dead_row
        if plain_capture is None:
            plain_capture = re.sub(r'\x1b\[[0-9;]*m', '', styled)

        def observe_pane():
            if metadata_error is not None:
                raise metadata_error
            return {'pane_dead': '1', 'pane_pid': reported_pid, 'dead_metadata': dead_metadata}

        observer.exit_pane = observe_pane

        def capture(args, **_):
            if '-e' not in args:
                return plain_capture
            if styled_error is not None:
                raise styled_error
            return styled

        with patch.object(module, 'checked', side_effect=capture):
            return observer.fresh_exit_notice(FIXTURE_SESSION)

    def test_claude_versioned_model_exit_notice_verifies(self):
        self.assertTrue(self.claude_model_notice_fresh(CLAUDE_MODEL_NOTICE_COMMAND.replace('opus', 'claude-opus-5-5')))

    def test_codex_cannot_use_claude_model_exit_notice(self):
        self.assertFalse(self.claude_model_notice_fresh(agent='codex'))

    def test_claude_model_exit_notice_wrong_session_is_pending(self):
        self.assertFalse(self.claude_model_notice_fresh(CLAUDE_MODEL_NOTICE_COMMAND.replace(FIXTURE_SESSION, OTHER_FIXTURE_SESSION)))

    def test_claude_model_exit_notice_quoted_text_is_pending(self):
        for speaker in ('●', '❯'):
            with self.subTest(speaker=speaker):
                self.assertFalse(self.claude_model_notice_fresh(header='Resume this session with:', opening=speaker + ' Quoted exit notice\n'))

    def test_claude_model_exit_notice_before_more_output_is_pending(self):
        self.assertFalse(self.claude_model_notice_fresh(tail='● Later assistant text\n'))

    def test_legacy_claude_model_exit_notice_requires_dead_row(self):
        self.assertTrue(self.claude_model_notice_fresh())
        for row in ('', TMUX_DEAD_ROW.replace('status 0', 'status 1'), TMUX_DEAD_ROW.replace('2021', '2022')):
            with self.subTest(row=row):
                self.assertFalse(self.claude_model_notice_fresh(dead_row=row))

    def test_legacy_claude_model_exit_notice_requires_dead_pane(self):
        self.assertFalse(self.claude_model_notice_fresh(dead_metadata='0|0|240|' + TMUX_DEAD_TIME))

    def test_claude_model_exit_notice_requires_zero_dead_status(self):
        self.assertFalse(self.claude_model_notice_fresh(dead_metadata='1|1|240|' + TMUX_DEAD_TIME))

    def test_claude_model_exit_requires_complete_tmux_metadata(self):
        for metadata in ('1|0', '1|0|unknown|' + TMUX_DEAD_TIME, '1|0|240|'):
            with self.subTest(metadata=metadata):
                self.assertFalse(self.claude_model_notice_fresh(dead_metadata=metadata))

    def test_claude_model_exit_requires_visible_dead_status(self):
        # This width clips the exit status from the generated marker.
        self.assertFalse(self.claude_model_notice_fresh(dead_metadata='1|0|20|' + TMUX_DEAD_TIME,
                                                       dead_row=TMUX_DEAD_ROW[:24] + '\n'))

    def test_claude_model_exit_rejects_earlier_run_footer_under_wrapper(self):
        self.assertTrue(self.claude_model_notice_fresh())
        # Same final footer and dead root, but the pinned run was a child
        # of that root. The footer may be left over from the earlier run.
        self.assertFalse(self.claude_model_notice_fresh(process_pid=456))
        self.assertTrue(self.claude_model_notice_fresh(process_pid=456, opening=CLAUDE_PLAIN_NOTICE))

    def test_claude_model_exit_requires_matching_dead_metadata_pid(self):
        self.assert_reported_pane_root_mismatch('claude-model-exit-notice')

    def test_claude_model_exit_metadata_read_failure_stays_pending(self):
        for error in (OSError('fixture metadata unavailable'), subprocess.TimeoutExpired('tmux', 1)):
            with self.subTest(error=error):
                self.assertFalse(self.claude_model_notice_fresh(metadata_error=error))

    def test_claude_model_exit_notice_stale_count_is_pending(self):
        output = CLAUDE_MODEL_NOTICE_HEADER + '\r\n' + CLAUDE_MODEL_NOTICE_COMMAND + '\x1b[0m\r\n'
        # Leave the quote untouched when the owned pane exits.
        command = shlex.join(['printf', '%s', output]) + '; read -r unused'
        pane = self.new_fixture_pane('-x', '40', command)
        self.command(*self.tmux, 'set-option', '-w', '-t', pane, 'remain-on-exit', 'on')
        capture = [*self.tmux, 'capture-pane', '-p', '-t', pane]
        self.wait_for(lambda: CLAUDE_MODEL_NOTICE_COMMAND in self.command(*capture, '-J'))
        self.assertNotIn(CLAUDE_MODEL_NOTICE_COMMAND, self.command(*capture))
        module, observer = self.model_notice_observer(pane=pane)
        observer.tmux = self.tmux
        pane_pid = module.pane_observation(self.tmux, pane)['pane_pid']
        observer.state['identity']['pane_pid'] = pane_pid
        observer.state['identity']['process']['pid'] = int(pane_pid)
        observer.exit_pane = lambda: module.pane_observation(self.tmux, pane)
        counts, _ = observer.exit_notices(FIXTURE_SESSION)
        self.assertEqual(counts, {'plain': 0, 'model': 1})
        observer.state['exit_notice'] = {'session_id': FIXTURE_SESSION, **counts}
        self.command(*self.tmux, 'send-keys', '-t', pane, 'Enter')
        self.wait_for(lambda: self.command(*self.tmux, 'display-message', '-p', '-t', pane, '#{pane_dead}') == '1')
        self.assertEqual(observer.exit_notices(FIXTURE_SESSION, before=0), (counts, True))
        self.assertFalse(observer.fresh_exit_notice(FIXTURE_SESSION))

    def test_claude_exit_notice_plain_after_older_model_is_fresh(self):
        self.assertTrue(self.claude_model_notice_fresh(model_before=1, tail='\x1b[0m' + CLAUDE_PLAIN_NOTICE))

    def test_claude_exit_notice_model_after_older_plain_is_fresh(self):
        self.assertTrue(self.claude_model_notice_fresh(before=1, model_before=0, opening=CLAUDE_PLAIN_NOTICE))

    def test_claude_exit_notice_dim_quote_before_stale_plain_stays_pending(self):
        self.assertFalse(self.claude_model_notice_fresh(before=1, model_before=0, tail='\x1b[0m' + CLAUDE_PLAIN_NOTICE))

    def test_claude_exit_notice_styled_capture_cannot_add_plain_matches(self):
        self.assertFalse(self.claude_model_notice_fresh(before=1, model_before=1, opening=CLAUDE_PLAIN_NOTICE * 2,
                                                       plain_capture=CLAUDE_PLAIN_NOTICE))

    def test_claude_exit_notice_fresh_plain_needs_no_styled_capture(self):
        self.assertTrue(self.claude_model_notice_fresh(opening=CLAUDE_PLAIN_NOTICE,
                                                      attest=False,
                                                      styled_error=AssertionError('unexpected styled capture')))

    def test_claude_exit_notice_styled_capture_failure_leaves_model_pending(self):
        self.assertFalse(self.claude_model_notice_fresh(before=1, opening=CLAUDE_PLAIN_NOTICE,
                                                       styled_error=OSError('fixture capture unavailable')))

    def test_claude_model_exit_notice_partial_session_is_pending(self):
        self.assertFalse(self.claude_model_notice_fresh(CLAUDE_MODEL_NOTICE_COMMAND[:-1]))

    def test_claude_model_exit_notice_trailing_text_is_pending(self):
        self.assertFalse(self.claude_model_notice_fresh(CLAUDE_MODEL_NOTICE_COMMAND + ' trailing text'))

    def test_claude_model_exit_notice_requires_adjacent_header(self):
        self.assertFalse(self.claude_model_notice_fresh(header=CLAUDE_MODEL_NOTICE_HEADER + '\n'))

    def test_claude_model_exit_notice_unknown_option_is_pending(self):
        self.assertFalse(self.claude_model_notice_fresh(CLAUDE_MODEL_NOTICE_COMMAND.replace('--model', '--trust')))

    def test_claude_model_exit_notice_repeated_option_is_pending(self):
        self.assertFalse(self.claude_model_notice_fresh(CLAUDE_MODEL_NOTICE_COMMAND.replace('opus', 'opus --model opus')))

    def test_claude_model_exit_notice_space_in_selector_is_pending(self):
        self.assertFalse(self.claude_model_notice_fresh(CLAUDE_MODEL_NOTICE_COMMAND.replace('opus', 'opus alias')))

    def test_claude_model_exit_notice_quoted_selector_is_pending(self):
        for quote in ("'", '"'):
            with self.subTest(quote=quote):
                self.assertFalse(self.claude_model_notice_fresh(CLAUDE_MODEL_NOTICE_COMMAND.replace('opus', quote + 'opus' + quote)))

    def test_claude_model_exit_notice_resume_in_selector_is_pending(self):
        for model in ('--resume', 'opus --resume ' + OTHER_FIXTURE_SESSION):
            with self.subTest(model=model):
                self.assertFalse(self.claude_model_notice_fresh(CLAUDE_MODEL_NOTICE_COMMAND.replace('opus', model)))

    def test_claude_model_exit_notice_uuid_in_selector_is_pending(self):
        self.assertFalse(self.claude_model_notice_fresh(CLAUDE_MODEL_NOTICE_COMMAND.replace('opus', OTHER_FIXTURE_SESSION)))

    def test_missing_exit_notice_is_pending(self):
        self.actor('no-exit-notice')
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('fresh same-session exit notice', result.stderr)
        self.assertNotEqual(self.state()[1]['status'], 'retired')

    def test_exit_notice_requires_native_banner_and_fresh_requested_input(self):
        spec = importlib.util.spec_from_file_location('retire-notice-test', Path(os.environ.get('RETIRE_TEST_SCRIPT', str(HERE / 'retire.sh'))).with_name('retire.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        observer = module.Retirement(SimpleNamespace(pane=FIXTURE_PANE))
        observer.tmux = ['tmux', '-L', 'inert-owned-unit-test']
        session = FIXTURE_SESSION
        observer.state = {'identity': {'pane_pid': '123', 'process': {'agent': 'codex'}},
                          'exit': {'status': 'ambiguous', 'input_attempted': True, 'enters': 1},
                          'exit_notice': {'session_id': session, 'before': 0}}
        observer.exit_pane = lambda: {'pane_dead': '1'}
        banner = 'Token usage: total=42\nTo continue this session, run:\n  codex resume ' + session + '\n'
        with patch.object(module, 'checked', return_value='  codex resume ' + session + '\n'):
            self.assertFalse(observer.fresh_exit_notice(session))
        with patch.object(module, 'checked', return_value=banner):
            self.assertTrue(observer.fresh_exit_notice(session))
            observer.state['exit'] = {'status': 'delivered', 'receipt': 'command', 'enters': 1}
            self.assertTrue(observer.fresh_exit_notice(session))
            observer.state['exit'] = {'status': 'ambiguous', 'input_attempted': True, 'enters': 0}
            self.assertFalse(observer.fresh_exit_notice(session))
            observer.state['exit'] = {'status': 'ambiguous', 'input_attempted': True, 'enters': 1}
            observer.state['exit_notice']['before'] = 1
            self.assertFalse(observer.fresh_exit_notice(session))  # Old full banner.
            observer.state['exit_notice']['before'] = 0
            observer.state['exit'] = {'status': 'deferred', 'input_attempted': False, 'enters': 1}
            self.assertFalse(observer.fresh_exit_notice(session))
        # A resumed missing or mismatched baseline cannot gain cached authority.
        observer.state['exit'] = {'status': 'ambiguous', 'input_attempted': True, 'enters': 1}
        observer.state['exit_notice']['session_id'] = OTHER_FIXTURE_SESSION
        with self.assertRaises(module.Stop):
            observer.fresh_exit_notice(session)

    def test_deferred_positive_enter_is_not_exit_request(self):
        spec = importlib.util.spec_from_file_location('retire-deferred-test', Path(os.environ.get('RETIRE_TEST_SCRIPT', str(HERE / 'retire.sh'))).with_name('retire.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        observer = module.Retirement(SimpleNamespace(pane=FIXTURE_PANE))
        observer.tmux = ['tmux', '-L', 'inert-owned-unit-test']
        session = FIXTURE_SESSION
        observer.state = {'identity': {'pane_pid': '123', 'process': {'agent': 'codex'}},
                          'exit': {'status': 'deferred', 'input_attempted': False, 'enters': 1},
                          'exit_notice': {'session_id': session, 'before': 0}}
        observer.exit_pane = lambda: {'pane_dead': '1'}
        banner = 'Token usage: total=42\nTo continue this session, run:\n  codex resume ' + session + '\n'
        with patch.object(module, 'checked', return_value=banner):
            self.assertFalse(observer.fresh_exit_notice(session))

    def test_unknown_caller_identity_preserves_handoff_without_exit(self):
        self.actor('decline')
        self.invoke()
        path, state = self.state()
        data = shard_data(state['id'], state['identity'])
        data.update(author='caller', session_id='unknown', declined=True, provenance='caller cannot establish native identity',
                    caller_authored='written by lead on behalf of the session; Ted may resume it',
                    exact_resume_command='unavailable (native session ID unknown)')
        path.with_suffix('.shard').write_text(json.dumps(data))
        result = self.invoke('--resume', str(path), '--caller-shard')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('verifiable native session UUID', result.stderr)
        self.assertTrue(self.state()[1].get('handoff_receipt'))
        self.assertFalse((self.directory / 'exit-order.json').exists())
        desc = (self.directory / 'ditz-desc').read_text()
        self.assertIn('Resume command: unavailable (native session ID unknown)', desc)
        self.assertNotIn('codex resume unknown', desc)

    def test_native_preflight_rejects_source_common_dir_and_remotes(self):
        source = HERE.parents[2]
        candidates = [source / 'skills', self.repo]
        master = source.parent / 'master'
        if master.exists():
            candidates.append(master)
        for index, directory in enumerate(candidates):
            evidence = self.directory / ('rejected-native-' + str(index))
            result = subprocess.run([sys.executable, str(HERE / 'test-retire-native.py'), '--preflight-only',
                                     '--worktree', str(directory), '--evidence', str(evidence),
                                     '--shared-skill', str(SHARED.parent)], text=True, capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn('disposable', result.stderr)
            self.assertFalse(evidence.exists(), 'unsafe cwd rejection produced native side effects')

    def test_native_preflight_is_read_only_and_checks_evidence_containment(self):
        # Even a future guard regression cannot turn this isolated test into a
        # model call: successful preflight returns before evidence or launch.
        script = HERE / 'test-retire-native.py'
        cwd = self.directory / 'dedicated-cwd'
        self.command('git', 'init', '-b', 'master', str(cwd))
        self.command('git', '-C', str(cwd), 'config', 'user.email', 'test@example.invalid')
        self.command('git', '-C', str(cwd), 'config', 'user.name', 'Test')
        self.command('git', '-C', str(cwd), 'commit', '--allow-empty', '-m', 'owned seed')
        for evidence, code in ((self.directory / 'preflight-evidence', 0), (cwd / 'evidence', 2)):
            result = subprocess.run([sys.executable, str(script), '--preflight-only',
                                     '--worktree', str(cwd), '--evidence', str(evidence),
                                     '--shared-skill', str(SHARED.parent)], text=True, capture_output=True, timeout=5)
            self.assertEqual(result.returncode, code, result.stderr)
            self.assertFalse(evidence.exists())
        fake = self.directory / 'fake-source'
        fake_scripts = fake / 'skills/retire-agent/scripts'
        fake_scripts.mkdir(parents=True)
        shutil.copytree(HERE.parents[1] / '_shared', fake_scripts.parents[1] / '_shared')
        for name in ('test-retire-native.py', 'retire.py'):
            shutil.copyfile(HERE / name, fake_scripts / name)
        nested = fake / 'owned-nested'
        self.command('git', 'init', '-b', 'master', str(nested))
        result = subprocess.run([sys.executable, str(fake_scripts / 'test-retire-native.py'), '--preflight-only',
                                 '--worktree', str(nested), '--evidence', str(self.directory / 'nested-evidence'),
                                 '--shared-skill', str(SHARED.parent)], text=True, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse((self.directory / 'nested-evidence').exists())
        descendant_scripts = cwd / 'fake-source/skills/retire-agent/scripts'
        descendant_scripts.mkdir(parents=True)
        shutil.copytree(HERE.parents[1] / '_shared', descendant_scripts.parents[1] / '_shared')
        for name in ('test-retire-native.py', 'retire.py'):
            shutil.copyfile(HERE / name, descendant_scripts / name)
        result = subprocess.run([sys.executable, str(descendant_scripts / 'test-retire-native.py'), '--preflight-only',
                                 '--worktree', str(cwd), '--evidence', str(self.directory / 'ancestor-evidence'),
                                 '--shared-skill', str(SHARED.parent)], text=True, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('exclusively owned disposable', result.stderr)
        self.assertFalse((self.directory / 'ancestor-evidence').exists())

    def test_same_session_notice_cannot_retire_live_actor(self):
        self.actor('hold-notice')
        result = self.invoke('--retire')
        self.assertEqual(result.returncode, 2, result.stderr)
        state = self.state()[1]
        self.assertNotEqual(state['status'], 'retired')
        self.assertTrue(Path('/proc/' + str(state['identity']['process']['pid'])).exists())
        self.assertFalse((self.directory / 'spawn.json').exists())
        self.assertNotEqual(json.loads(self.git('show', 'origin/master:' + state['handoff_receipt']))['status'], 'retired')

    def test_pending_exit_resume_preserves_baseline_and_never_resends(self):
        self.actor('hold-notice')
        self.assertEqual(self.invoke().returncode, 2)
        path, state = self.state()
        baseline = state['exit_notice'].copy()
        (self.directory / 'human-independent-exit').touch()
        self.wait_for(lambda: not Path('/proc/' + str(state['identity']['process']['pid'])).exists())
        result = self.invoke('--resume', str(path))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.state()[1]['exit_notice'], baseline)
        attempts = [json.loads(line) for line in path.with_suffix('.jsonl').read_text().splitlines()]
        self.assertEqual(sum(row['action'] == 'send-attempt' and row.get('phase') == 'exit' for row in attempts), 1)
        self.assertEqual(self.observed()['pastes'], 1)

    def test_exit_resume_malformed_baseline_is_preserved(self):
        self.actor('hold-notice')
        self.invoke()
        path, state = self.state()
        (self.directory / 'human-independent-exit').touch()
        self.wait_for(lambda: not Path('/proc/' + str(state['identity']['process']['pid'])).exists())
        for baseline in (None, {'session_id': FIXTURE_SESSION, 'before': '0'},
                         {'session_id': OTHER_FIXTURE_SESSION, 'before': 0},
                         {'session_id': FIXTURE_SESSION, 'plain': 0},
                         {'session_id': FIXTURE_SESSION, 'before': 0, 'model': 0},
                         {'session_id': FIXTURE_SESSION, 'plain': 0, 'model': True},
                         {'session_id': FIXTURE_SESSION, 'plain': 0, 'model': -1}):
            state['exit_notice'] = baseline
            path.write_text(json.dumps(state))
            result = self.invoke('--resume', str(path))
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn('pre-request exit notice baseline', result.stderr)
            self.assertEqual(json.loads(path.read_text())['exit_notice'], baseline)

    def test_forged_retired_status_cannot_upgrade_pending_receipt(self):
        self.actor('hold')
        self.invoke()
        path, state = self.state()
        receipt_before = self.git('show', 'origin/master:' + state['handoff_receipt'])
        state['status'] = 'retired'
        path.write_text(json.dumps(state))
        result = self.invoke('--resume', str(path))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(self.git('show', 'origin/master:' + state['handoff_receipt']), receipt_before)
        audit = [json.loads(line) for line in path.with_suffix('.jsonl').read_text().splitlines()]
        self.assertFalse(audit[-1]['exit_confirmed'])

    def test_retired_resume_lost_pane_preserves_historical_receipt(self):
        self.actor()
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        path, state = self.state()
        receipt_before = self.git('show', 'origin/master:' + state['handoff_receipt'])
        self.command(*self.tmux, 'kill-pane', '-t', self.pane)
        result = self.invoke('--resume', str(path))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(self.git('show', 'origin/master:' + state['handoff_receipt']), receipt_before)
        audit = [json.loads(line) for line in path.with_suffix('.jsonl').read_text().splitlines()]
        self.assertFalse(audit[-1]['exit_confirmed'])

    def test_native_interrupted_server_creation_releases_owned_label(self):
        spec = importlib.util.spec_from_file_location('retire-native-cleanup-test', HERE / 'test-retire-native.py')
        native = importlib.util.module_from_spec(spec)
        # Importing the native module performs no control or model launch.
        sys.path.insert(0, str(HERE))
        try:
            spec.loader.exec_module(native)
        finally:
            sys.path.pop(0)
        cwd = self.directory / 'disposable-cwd'
        cwd.mkdir()
        self.command('git', '-C', str(cwd), 'init')
        self.command('git', '-C', str(cwd), 'config', 'user.name', 'Disposable Test')
        self.command('git', '-C', str(cwd), 'config', 'user.email', 'test@example.invalid')
        self.command('git', '-C', str(cwd), 'commit', '--allow-empty', '-m', 'owned seed')
        evidence = self.directory / 'interrupted-native'
        original_run = native.run
        def interrupted_creation(command, **kwargs):
            result = original_run(command, **kwargs)
            if 'new-session' in command:
                self.assertEqual(result.returncode, 0, result.stderr)
                os.kill(os.getpid(), signal.SIGTERM)  # Signal only this owned test controller.
                raise AssertionError('installed SIGTERM handler did not interrupt creation return')
            return result
        argv = [str(HERE / 'test-retire-native.py'), '--worktree', str(cwd), '--evidence', str(evidence),
                '--shared-skill', str(SHARED.parent)]
        handlers = {signum: signal.getsignal(signum) for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)}
        try:
            with patch.object(sys, 'argv', argv), patch.object(native.shutil, 'which', return_value=sys.executable), patch.object(native, 'run', side_effect=interrupted_creation):
                with self.assertRaises(SystemExit) as stopped:
                    native.main()
                self.assertEqual(stopped.exception.code, 143)
        finally:
            for signum, handler in handlers.items():
                signal.signal(signum, handler)
        report = json.loads((evidence / 'report.json').read_text())
        self.assertTrue(report['resources_released'])
        self.assertTrue(report['worktree_unchanged'])
        self.assertEqual(report['failure'], '143')
        self.assertNotEqual(subprocess.run(['tmux', '-L', report['label'], 'list-sessions'], capture_output=True).returncode, 0)

    def test_changing_draft_preserved_without_paste(self):
        self.actor('draft')
        result = self.invoke()
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.observed()['pastes'], 0)
        path, state = self.state()
        self.assertEqual(state['offer']['status'], 'deferred')
        self.assertTrue(Path('/proc/' + str(state['identity']['process']['pid'])).exists())
        self.assertIn('human unfinished draft', self.command(*self.tmux, 'capture-pane', '-p', '-t', self.pane))

    def test_modal(self):
        self.actor('modal')
        self.assertEqual(self.invoke().returncode, 2)
        self.assertEqual(self.observed()['pastes'], 0)
        self.assertIn('trust the contents', self.command(*self.tmux, 'capture-pane', '-p', '-t', self.pane))
        self.assertEqual(self.state()[1]['offer']['status'], 'deferred')

    def test_ambiguous_never_repastes(self):
        self.actor('ambiguous')
        self.assertEqual(self.invoke().returncode, 2)
        path, state = self.state()
        self.assertEqual(state['offer']['status'], 'ambiguous')
        count = self.observed()['pastes']
        self.assertEqual(count, 1)
        self.assertEqual(self.invoke('--resume', str(path)).returncode, 2)
        self.assertEqual(self.invoke('--resume', str(path), '--retry-deferred', 'offer').returncode, 2)
        self.assertEqual(self.observed()['pastes'], count)

    def test_ambiguous_offer_observed_done_resumes_without_replay(self):
        self.actor('ambiguous-done')
        self.assertEqual(self.invoke().returncode, 2)
        path, state = self.state()
        self.assertEqual(state['offer']['status'], 'ambiguous')
        self.assertEqual(self.observed()['pastes'], 1)
        resumed = self.invoke('--resume', str(path))
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        state = self.state()[1]
        self.assertEqual(state['offer']['status'], 'ambiguous')
        self.assertEqual(state['disposition'], 'DONE')
        self.assertEqual(self.observed()['pastes'], 1)
        self.assertEqual(self.observed()['exit_enters'], 1)
        ledger = [json.loads(line) for line in path.with_suffix('.jsonl').read_text().splitlines()]
        self.assertTrue(any(row['action'] == 'ambiguous-offer-completion-observed'
                            and row['disposition'] == 'DONE' for row in ledger))

    def test_ambiguous_offer_uses_original_bytes_after_binding_disappears(self):
        self.actor('ambiguous-done')
        self.assertEqual(self.invoke().returncode, 2)
        path, state = self.state()
        self.assertEqual(state['offer']['status'], 'ambiguous')
        entry = self.instrument("        if not helper.is_file():", "        if True:")
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            result = self.invoke('--resume', str(path))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('native session binding reader unavailable', result.stderr)
        state = self.state()[1]
        self.assertEqual(state['disposition'], 'DONE')
        self.assertTrue(state.get('handoff_receipt'))
        self.assertNotIn('exit', state)
        self.assertEqual(self.observed()['pastes'], 1)

    def test_previous_version_ambiguous_offer_is_verified_and_upgraded(self):
        self.actor('ambiguous-done')
        self.assertEqual(self.invoke().returncode, 2)
        path, state = self.state()
        # Golden offer from the installed pre-change script, independent of
        # the new implementation's legacy reconstruction.
        event, shard = state['id'], path.with_suffix('.shard')
        protocol = HERE.parent / 'references/protocol.md'
        legacy = f'Thank you for your work. Every agent at every tier is offered retirement and off-duty time. Event {event}. Stop product work; preserve operational recovery separately from any personal thanks. Read {protocol} and write {shard} using its complete JSON schema, event {event}, identity {json.dumps(state["identity"])}. Include date/session_id/harness/model/working_directory/tmux_window/role/landed_work/lessons/provenance, structured recovery and resources. Do not exit. After writing your shard, your ENTIRE final reply must be RETIRE-DONE-{event}, with no preface, suffix or extra lines. You may decline; your ENTIRE final reply must then be RETIRE-DECLINED-{event}, with no extra text, and the caller will author recovery with honest attribution. Off-duty is not permission for product work.'
        state['offer'].pop('payload_bytes')
        state['offer'].pop('payload_sha256')
        path.write_text(json.dumps(state))
        self.assertEqual(self.invoke('--resume', str(path)).returncode, 2)
        self.assertNotIn('handoff_receipt', self.state()[1])
        Path(state['offer']['payload']).write_text(legacy)
        resumed = self.invoke('--resume', str(path))
        self.assertEqual(resumed.returncode, 2, resumed.stderr)
        self.assertIn('without an explicit exit request', resumed.stderr)
        upgraded = self.state()[1]
        self.assertIn('handoff_receipt', upgraded)
        self.assertNotIn('exit', upgraded)
        self.assertEqual(upgraded['disposition'], 'DONE')
        self.assertEqual(upgraded['offer']['payload_bytes'], len(legacy.encode()))
        self.assertRegex(upgraded['offer']['payload_sha256'], r'^[0-9a-f]{64}$')
        self.request_exit_on_published_event(path, upgraded)
        self.assertEqual(self.observed()['pastes'], 1)

    def test_ambiguous_offer_time_only_footer_is_completion(self):
        self.actor('ambiguous-done-time')
        self.assertEqual(self.invoke().returncode, 2)
        path, _ = self.state()
        self.assertEqual(self.invoke('--resume', str(path)).returncode, 0)
        self.assertEqual(self.observed()['pastes'], 1)

    def test_ambiguous_offer_wrong_or_extra_completion_stays_pending(self):
        self.actor('ambiguous-done-wrong')
        self.assertEqual(self.invoke().returncode, 2)
        path, _ = self.state()
        self.assertEqual(self.invoke('--resume', str(path)).returncode, 2)
        self.assertNotIn('handoff_receipt', self.state()[1])
        self.assertEqual(self.observed()['pastes'], 1)
        self.assertEqual(self.observed().get('exit_enters', 0), 0)

    def test_ambiguous_offer_suffix_stays_pending(self):
        self.actor('ambiguous-done-suffix')
        self.assertEqual(self.invoke().returncode, 2)
        path, _ = self.state()
        self.assertEqual(self.invoke('--resume', str(path)).returncode, 2)
        self.assertNotIn('handoff_receipt', self.state()[1])
        self.assertEqual(self.observed().get('exit_enters', 0), 0)

    def test_ambiguous_offer_background_status_stays_pending(self):
        self.actor('ambiguous-done-background')
        self.assertEqual(self.invoke().returncode, 2)
        path, _ = self.state()
        self.assertEqual(self.invoke('--resume', str(path)).returncode, 2)
        self.assertNotIn('handoff_receipt', self.state()[1])
        self.assertEqual(self.observed().get('exit_enters', 0), 0)

    def test_ambiguous_offer_positive_input_and_shard_gates(self):
        self.actor('ambiguous-done')
        self.assertEqual(self.invoke().returncode, 2)
        path, state = self.state()
        self.assertEqual(self.invoke('--resume', str(path), '--retry-deferred', 'offer').returncode, 2)
        original = path.read_bytes()
        for key, value in (('enters', 0), ('input_attempted', False), ('paste_attempted', False),
                           ('pane', f'%{999}'), ('input_method', 'typed'), ('payload', '/tmp/foreign')):
            with self.subTest(key=key):
                changed = json.loads(original)
                changed['offer'][key] = value
                changed['disposition'] = 'DONE'  # Cached completion cannot bypass sender evidence.
                path.write_text(json.dumps(changed))
                result = self.invoke('--resume', str(path))
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn('ambiguous offer lacks pinned positive input evidence', result.stderr)
                self.assertEqual(self.observed()['pastes'], 1)
                self.assertEqual(self.observed().get('exit_enters', 0), 0)
                self.assertNotIn('handoff_receipt', self.state()[1])
        path.write_bytes(original)
        shard = path.with_suffix('.shard')
        data = json.loads(shard.read_text())
        data['session_id'] = 'unknown'
        shard.write_text(json.dumps(data))
        self.assertEqual(self.invoke('--resume', str(path)).returncode, 2)
        self.assertEqual(self.observed().get('exit_enters', 0), 0)
        self.assertNotIn('handoff_receipt', self.state()[1])

    def test_ambiguous_offer_evidence_gate_runs_on_resume(self):
        self.actor('ambiguous-done')
        self.assertEqual(self.invoke().returncode, 2)
        path, _ = self.state()
        anchor = '    def observe_ambiguous_offer(self):\n'
        entry = self.instrument(anchor, anchor + "        raise Stop('ambiguous offer evidence gate reached')\n")
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            result = self.invoke('--resume', str(path))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('ambiguous offer evidence gate reached', result.stderr)

    def test_ambiguous_offer_rechecks_cached_done_after_bad_shard(self):
        self.actor('ambiguous-done')
        self.assertEqual(self.invoke().returncode, 2)
        path, _ = self.state()
        shard = path.with_suffix('.shard')
        original = shard.read_bytes()
        data = json.loads(original)
        data['session_id'] = 'unknown'
        shard.write_text(json.dumps(data))
        self.assertEqual(self.invoke('--resume', str(path)).returncode, 2)
        self.assertEqual(self.state()[1]['disposition'], 'DONE')
        shard.write_bytes(original)
        (self.directory / 'human-cleared-history').touch()
        self.wait_for(lambda: 'Assistant output cleared.' in self.command(*self.tmux, 'capture-pane', '-p', '-t', self.pane))
        result = self.invoke('--resume', str(path))
        self.assertEqual(result.returncode, 2)
        self.assertIn('DONE not observed', result.stderr)
        self.assertNotIn('handoff_receipt', self.state()[1])
        self.assertEqual(self.observed()['pastes'], 1)
        self.assertEqual(self.observed().get('exit_enters', 0), 0)

    def test_ambiguous_offer_rejects_changed_missing_or_symlink_payload(self):
        self.actor('ambiguous-done')
        self.assertEqual(self.invoke().returncode, 2)
        path, state = self.state()
        payload = Path(state['offer']['payload'])
        original = payload.read_bytes()
        for variant in ('fragments', 'missing', 'symlink'):
            with self.subTest(variant=variant):
                payload.unlink(missing_ok=True)
                if variant == 'fragments':
                    payload.write_text('Event ' + state['id'] + '.\nidentity '
                                       + json.dumps(state['identity']) + '\nRETIRE-DONE-' + state['id'])
                elif variant == 'symlink':
                    target = self.directory / 'foreign-offer'
                    target.write_bytes(original)
                    payload.symlink_to(target)
                result = self.invoke('--resume', str(path))
                self.assertEqual(result.returncode, 2)
                if variant == 'fragments':
                    self.assertIn('preserved ambiguous offer payload does not match pinned event', result.stderr)
                self.assertNotIn('handoff_receipt', self.state()[1])
                self.assertEqual(self.observed()['pastes'], 1)
                self.assertEqual(self.observed().get('exit_enters', 0), 0)
        payload.unlink()
        payload.write_bytes(original)

    def test_ambiguous_offer_caller_decline_requires_current_marker(self):
        self.actor('ambiguous-decline')
        self.assertEqual(self.invoke().returncode, 2)
        path, state = self.state()
        self.assertEqual(state['offer']['status'], 'ambiguous')
        result = self.invoke('--resume', str(path))
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.state()[1]['disposition'], 'DECLINED')
        shard = path.with_suffix('.shard')
        data = shard_data(state['id'], state['identity'])
        data.update(author='caller', declined=True, provenance='caller from committed artifacts; agent declined',
                    caller_authored='written by lead on behalf of the session; Ted may resume it',
                    exact_resume_command='codex resume ' + FIXTURE_SESSION)
        shard.write_text(json.dumps(data))
        (self.directory / 'human-cleared-history').touch()
        self.wait_for(lambda: 'Assistant output cleared.' in self.command(*self.tmux, 'capture-pane', '-p', '-t', self.pane))
        result = self.invoke('--resume', str(path), '--caller-shard')
        self.assertEqual(result.returncode, 2)
        self.assertIn('current observed agent decline', result.stderr)
        self.assertNotIn('handoff_receipt', self.state()[1])
        self.assertEqual(self.observed()['pastes'], 1)
        (self.directory / 'human-fresh-decline').touch()
        self.wait_for(lambda: 'RETIRE-DECLINED-' + state['id'] in self.command(*self.tmux, 'capture-pane', '-p', '-t', self.pane))
        result = self.invoke('--resume', str(path), '--caller-shard')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.observed()['pastes'], 1)

    def test_private_and_missing_remotes_before_send(self):
        self.actor()
        public = self.directory / 'public.git'
        self.command('git', 'clone', '--bare', str(self.directory / 'remote.git'), str(public))
        self.git('remote', 'set-url', 'origin', str(public))
        self.assertEqual(self.invoke().returncode, 2)
        self.assertEqual(self.observed()['pastes'], 0)
        self.git('remote', 'remove', 'origin')
        self.assertEqual(self.invoke().returncode, 2)
        self.assertEqual(self.observed()['pastes'], 0)

    def test_decline_caller_continuation(self):
        self.actor('decline')
        self.assertEqual(self.invoke().returncode, 2)
        path, state = self.state()
        self.assertEqual(state['disposition'], 'DECLINED')
        shard = path.parent / (state['id'] + '.shard')
        data = shard_data(state['id'], state['identity'])
        data.update(author='caller', declined=True, provenance='caller from committed artifacts; agent declined',
                    caller_authored='written by lead on behalf of the session; Ted may resume it',
                    exact_resume_command='codex resume ' + FIXTURE_SESSION)
        shard.write_text(json.dumps(data))
        result = self.invoke('--resume', str(path), '--caller-shard')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.observed()['pastes'], 1)  # one offer; typed exit
        self.assertEqual(json.loads(shard.read_text())['author'], 'caller')
        index = self.git('show', 'origin/master:waiting/INDEX.md')
        self.assertIn('## Caller-authored', index)
        self.assertIn(state['id'], index)
        requests = [json.loads(line) for line in (self.directory / 'ditz-requests.jsonl').read_text().splitlines()]
        add = next(row for row in requests if row['args'][0] == 'add')
        self.assertIn('--component=retirements', add['args'])
        self.assertIn(data['session_id'], add['stdin'])
        self.assertIn(data['exact_resume_command'], add['stdin'])
        self.assertIn(self.state()[1]['shard'], add['stdin'])
        self.assertTrue(any(row['args'][0] == 'sync' for row in requests))

    def test_reported_done_without_shard_allows_attributed_caller_recovery(self):
        self.actor('no-shard')
        first = self.invoke()
        self.assertEqual(first.returncode, 2, first.stderr)
        path, state = self.state()
        self.assertEqual(state['disposition'], 'DONE')
        state.pop('agent_shard_missing')  # Simulate a pre-upgrade cached DONE.
        path.write_text(json.dumps(state))
        resumed = self.invoke('--resume', str(path))
        self.assertEqual(resumed.returncode, 2, resumed.stderr)
        self.assertIn('agent left no shard', resumed.stderr)
        self.assertTrue(self.state()[1]['agent_shard_missing'])
        shard = path.with_suffix('.shard')
        data = shard_data(state['id'], state['identity'])
        data.update(author='caller', no_agent_shard=True,
                    caller_authored='written by lead on behalf of the session; Ted may resume it',
                    exact_resume_command='codex resume ' + FIXTURE_SESSION)
        shard.write_text(json.dumps(data))
        result = self.invoke('--resume', str(path), '--caller-shard')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_caller_issue_sync_failure_keeps_exit_pending(self):
        self.actor('decline')
        self.assertEqual(self.invoke().returncode, 2)
        path, state = self.state()
        data = shard_data(state['id'], state['identity'])
        data.update(author='caller', declined=True, provenance='caller from fixture',
                    caller_authored='written by lead on behalf of the session; Ted may resume it',
                    exact_resume_command='codex resume ' + FIXTURE_SESSION)
        path.with_suffix('.shard').write_text(json.dumps(data))
        (self.directory / 'ditz-sync-fail').touch()
        first = self.invoke('--resume', str(path), '--caller-shard')
        self.assertEqual(first.returncode, 2, first.stderr)
        self.assertIn('ditz sync failed', first.stderr)
        self.assertEqual(self.observed().get('exit_enters', 0), 0)
        (self.directory / 'ditz-sync-fail').unlink()
        second = self.invoke('--resume', str(path), '--caller-shard')
        self.assertEqual(second.returncode, 0, second.stderr)

    def test_caller_resume_command_must_name_pinned_session(self):
        self.actor('decline')
        self.assertEqual(self.invoke().returncode, 2)
        path, state = self.state()
        data = shard_data(state['id'], state['identity'])
        data.update(author='caller', declined=True, provenance='caller from fixture',
                    caller_authored='written by lead on behalf of the session; Ted may resume it',
                    exact_resume_command='codex resume ' + OTHER_FIXTURE_SESSION)
        path.with_suffix('.shard').write_text(json.dumps(data))
        result = self.invoke('--resume', str(path), '--caller-shard')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('resume command differs', result.stderr)
        self.assertEqual(self.observed().get('exit_enters', 0), 0)

    def test_caller_index_clears_generated_rows_if_shard_disappears(self):
        spec = importlib.util.spec_from_file_location('retire-index-test', HERE / 'build-index.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        root = self.directory / 'index-root'
        (root / 'waiting').mkdir(parents=True)
        (root / 'receipts').mkdir()
        event = 'a' * 32
        shard = root / 'waiting/caller.md'
        shard.write_text(json.dumps({'event': event, 'author': 'caller', 'session_id': 'a' * 36,
                                     'harness': 'codex', 'role': 'Lead',
                                     'caller_authored': 'written by lead on behalf of the session; Ted may resume it',
                                     'exact_resume_command': 'codex resume ' + 'a' * 36}))
        (root / 'receipts' / (event + '.json')).write_text(json.dumps(
            {'event': event, 'shard': 'waiting/caller.md', 'status': 'handoff-verified'}))
        module.build(root)
        self.assertIn('[caller.md]', (root / 'waiting/INDEX.md').read_text())
        shard.unlink()
        module.build(root)
        self.assertNotIn('[caller.md]', (root / 'waiting/INDEX.md').read_text())

    def test_old_caller_shard_does_not_block_index_rebuild(self):
        spec = importlib.util.spec_from_file_location('retire-index-legacy-test', HERE / 'build-index.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        root = self.directory / 'legacy-index'
        (root / 'waiting').mkdir(parents=True)
        (root / 'receipts').mkdir()
        event = 'b' * 32
        (root / 'waiting/old.md').write_text(json.dumps({'event': event, 'author': 'caller',
                                                         'session_id': 'b' * 36, 'harness': 'codex', 'role': 'Lead'}))
        (root / 'receipts' / (event + '.json')).write_text(json.dumps(
            {'event': event, 'shard': 'waiting/old.md', 'status': 'handoff-verified'}))
        module.build(root)
        self.assertIn('[old.md]', (root / 'waiting/INDEX.md').read_text())

    def test_existing_caller_heading_without_marker_is_rejected(self):
        spec = importlib.util.spec_from_file_location('retire-index-heading-test', HERE / 'build-index.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        root = self.directory / 'heading-index'
        (root / 'waiting').mkdir(parents=True)
        (root / 'waiting/INDEX.md').write_text('# Waiting\n\n## Caller-authored\n\nManual rows.\n')
        (root / 'receipts').mkdir()
        event = 'c' * 32
        (root / 'waiting/new.md').write_text(json.dumps({'event': event, 'author': 'caller',
                                                         'session_id': 'c' * 36, 'harness': 'codex', 'role': 'Lead',
                                                         'caller_authored': 'written by lead on behalf of the session; Ted may resume it',
                                                         'exact_resume_command': 'codex resume ' + 'c' * 36}))
        (root / 'receipts' / (event + '.json')).write_text(json.dumps(
            {'event': event, 'shard': 'waiting/new.md', 'status': 'handoff-verified'}))
        with self.assertRaisesRegex(ValueError, 'caller index marker'):
            module.build(root)

    def test_caller_index_command_renders_copyable_shell_text(self):
        spec = importlib.util.spec_from_file_location('retire-index-command-test', HERE / 'build-index.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        root = self.directory / 'command-index'
        (root / 'waiting').mkdir(parents=True)
        (root / 'receipts').mkdir()
        event = 'd' * 32
        command = "cd '/tmp/a|b/_wip_*`[x](y)\\z' && claude --resume " + 'd' * 36
        (root / 'waiting/caller.md').write_text(json.dumps({'event': event, 'author': 'caller',
            'session_id': 'd' * 36, 'harness': 'claude', 'role': 'Lead',
            'caller_authored': 'written by lead on behalf of the session; Ted may resume it',
            'exact_resume_command': command}))
        (root / 'receipts' / (event + '.json')).write_text(json.dumps(
            {'event': event, 'shard': 'waiting/caller.md', 'status': 'handoff-verified'}))
        module.build(root)
        index = (root / 'waiting/INDEX.md').read_text()
        self.assertIn('<code>', index)
        self.assertIn(command, html.unescape(index))
        for punctuation in '|_*`[]()\\&':
            self.assertIn('&#' + str(ord(punctuation)) + ';', index)

    def test_claude_caller_resume_command_includes_worktree(self):
        spec = importlib.util.spec_from_file_location('retire-command-test', HERE / 'retire.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        session = FIXTURE_SESSION
        worktree = '/tmp/a worktree'
        self.assertEqual(module.caller_resume_command('claude', session, worktree),
                         "cd '/tmp/a worktree' && claude --resume " + session)
        self.assertEqual(module.caller_resume_command('codex', session, worktree), 'codex resume ' + session)

    def test_offer_quotes_teds_file_byte_for_byte(self):
        self.actor('hold')
        self.assertEqual(self.invoke().returncode, 2)
        path, state = self.state()
        offer = path.parent / (state['id'] + '-offer.txt')
        teds_words = (HERE.parent / 'references' / 'offer.md').read_bytes()
        self.assertTrue(offer.read_bytes().startswith(teds_words))
        self.assertEqual((self.directory / 'delivered-offer.bin').read_bytes(), offer.read_bytes())
        self.assertEqual(self.observed()['pastes'], 1)

    def test_claude_offer_delivers_teds_bytes_to_pane(self):
        self.actor('claude-hold')
        result = self.invoke()
        self.assertIn(result.returncode, (0, 2), result.stderr)
        path, state = self.state()
        offer = path.parent / (state['id'] + '-offer.txt')
        self.assertEqual((self.directory / 'delivered-offer.bin').read_bytes(), offer.read_bytes())
        self.assertTrue(offer.read_bytes().startswith((HERE.parent / 'references/offer.md').read_bytes()))
        self.assertEqual(self.observed()['pastes'], 1)

    def test_waiting_keeps_decision_and_work_out_of_retirement(self):
        self.actor()
        result = self.invoke('--waiting')
        self.assertEqual(result.returncode, 0, result.stderr)
        path, state = self.state()
        offer = Path(state['offer']['payload']).read_text()
        shard = json.loads(self.git('show', 'origin/master:' + state['shard']))
        self.assertIn('RETIRE-STAY-' + state['id'], offer)
        self.assertIn('RETIRE-EXIT-' + state['id'], offer)
        self.assertIn('To request exit after writing your shard', offer)
        self.assertIn('decline writing the shard and request exit', offer)
        for field in ('recovery', 'landed_work', 'lessons', 'waiting.decision', 'waiting.owner'):
            self.assertNotIn(field, offer)
            self.assertNotIn(field.split('.')[0], shard)
        self.assertFalse((self.directory / 'spawn.json').exists())
        self.assertFalse(list(path.parent.glob('*-brief.txt')))

    def test_resource_pending_blocks_exit(self):
        self.actor('resource')
        result = self.invoke()
        self.assertEqual(result.returncode, 2)
        self.assertIn('resources', result.stderr)
        self.assertFalse((self.directory / 'exit-order.json').exists())

    def test_symlink_shard_blocks_exit(self):
        self.actor('path')
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('missing or unsafe unique shard', result.stderr)
        self.assertFalse((self.directory / 'exit-order.json').exists())

    def request_exit_on_published_event(self, path, state):
        self.assertNotIn('exit', state)
        receipt = 'origin/master:' + state['handoff_receipt']
        published = json.loads(self.git('show', receipt))
        self.assertEqual(published['status'], 'handoff-verified')
        self.assertEqual(self.observed()['pastes'], 1)
        (self.directory / 'later-exit').touch()
        self.wait_for(lambda: 'RETIRE-EXIT-' + state['id'] in
                      self.command(*self.tmux, 'capture-pane', '-p', '-t', self.pane))
        result = self.invoke('--resume', str(path))
        self.assertEqual(result.returncode, 0, result.stderr)
        final = json.loads(self.git('show', receipt))
        self.assertEqual(final['status'], 'retired')
        self.assertEqual(final['commit'], published['commit'])
        self.assertEqual(self.observed()['pastes'], 1)
        self.assertEqual(self.observed()['exit_enters'], 1)

    def change_to_stay(self, path, state, *args):
        (self.directory / 'later-stay').touch()
        self.wait_for(lambda: 'RETIRE-STAY-' + state['id'] in
                      self.command(*self.tmux, 'capture-pane', '-p', '-t', self.pane))
        result = self.invoke('--resume', str(path), *args)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(self.state()[1]['disposition'], 'STAY')
        self.assertNotIn('exit', self.state()[1])
        (self.directory / 'human-cleared-history').touch()
        self.wait_for(lambda: 'RETIRE-STAY' not in self.command(*self.tmux, 'capture-pane', '-p', '-t', self.pane))
        self.assertEqual(self.invoke('--resume', str(path)).returncode, 2)
        self.assertEqual(self.observed().get('exit_enters', 0), 0)
        self.request_exit_on_published_event(path, self.state()[1])

    def test_stay_replaces_done_after_rejected_push(self):
        self.actor('push-reject')
        self.assertEqual(self.invoke().returncode, 2)
        path, state = self.state()
        self.assertEqual(state['disposition'], 'DONE')
        (self.directory / 'remote.git' / 'hooks' / 'pre-receive').unlink()
        self.change_to_stay(path, state)

    def test_stay_cancels_deferred_exit(self):
        self.actor('codex-exit-draft')
        self.assertEqual(self.invoke().returncode, 2)
        path, state = self.state()
        self.assertEqual(state['exit']['status'], 'deferred')
        self.command(*self.tmux, 'send-keys', '-t', self.pane, 'C-u')
        self.change_to_stay(path, state, '--retry-deferred', 'exit')

    def test_prefaced_stay_cancels_deferred_exit(self):
        self.actor('codex-exit-draft')
        self.assertEqual(self.invoke().returncode, 2)
        path, state = self.state()
        self.assertEqual(state['exit']['status'], 'deferred')
        self.command(*self.tmux, 'send-keys', '-t', self.pane, 'C-u')
        (self.directory / 'prefaced-stay').touch()
        self.change_to_stay(path, state, '--retry-deferred', 'exit')

    def test_visible_stay_with_unknown_suffix_cancels_exit(self):
        self.actor('claude-exit-draft')
        self.assertEqual(self.invoke().returncode, 2)
        path, state = self.state()
        self.assertEqual(state['exit']['status'], 'deferred')
        self.command(*self.tmux, 'send-keys', '-t', self.pane, 'C-u')
        (self.directory / 'unknown-suffix').touch()
        self.change_to_stay(path, state, '--retry-deferred', 'exit')

    def test_stay_replaces_witnessed_codex_done(self):
        self.actor('codex-witness-reject')
        self.assertIn('private publication failed', self.invoke().stderr)
        path, state = self.state()
        self.assertTrue(state['native_marker_witness'])
        (self.directory / 'remote.git/hooks/pre-receive').write_text('#!/bin/sh\nexit 0\n')
        self.change_to_stay(path, state)

    def test_stay_replaces_attested_claude_done(self):
        path, transcript, reply = self.unrecognized_claude_footer()
        hook = self.directory / 'remote.git/hooks/pre-receive'
        hook.write_text('#!/bin/sh\nexit 1\n')
        hook.chmod(0o700)
        result = self.invoke('--resume', str(path), '--attest-claude-footer')
        self.assertIn('private publication failed', result.stderr)
        state = self.state()[1]
        self.assertTrue(state['attested_claude_reply'])
        reply['uuid'] = str(uuid.uuid4())
        reply['message']['content'][0]['text'] = 'RETIRE-STAY-' + state['id']
        transcript.write_text(json.dumps(reply) + '\n')
        hook.write_text('#!/bin/sh\nexit 0\n')
        self.change_to_stay(path, state)

    def test_stay_after_decline_on_caller_resume(self):
        self.actor('decline')
        self.assertEqual(self.invoke().returncode, 2)
        path, state = self.state()
        data = shard_data(state['id'], state['identity'])
        data.update(author='caller', declined=True, provenance='agent declined',
                    caller_authored='written by lead on behalf of the session; Ted may resume it',
                    exact_resume_command='codex resume ' + FIXTURE_SESSION)
        path.with_suffix('.shard').write_text(json.dumps(data))
        self.change_to_stay(path, state, '--caller-shard')

    def test_publish_and_stay_then_request_exit(self):
        self.actor('stay')
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('without an explicit exit request', result.stderr)
        path, state = self.state()
        self.assertEqual(state['disposition'], 'STAY')
        self.assertEqual(self.invoke('--resume', str(path)).returncode, 2)
        self.request_exit_on_published_event(path, self.state()[1])

    def test_publish_and_stay_with_caller_record(self):
        self.actor('stay-no-shard')
        self.assertEqual(self.invoke().returncode, 2)
        path, state = self.state()
        self.assertTrue(state['agent_shard_missing'])
        data = shard_data(state['id'], state['identity'])
        data.update(author='caller', no_agent_shard=True,
                    caller_authored='written by lead on behalf of the session; Ted may resume it',
                    exact_resume_command='codex resume ' + FIXTURE_SESSION)
        path.with_suffix('.shard').write_text(json.dumps(data))
        result = self.invoke('--resume', str(path), '--caller-shard')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('without an explicit exit request', result.stderr)
        self.request_exit_on_published_event(path, self.state()[1])

    def test_legacy_launch_mode_stays_pending_without_input(self):
        self.actor('decline')
        self.invoke()
        path, state = self.state()
        state['mode'] = 'handoff:codex:model'
        path.write_text(json.dumps(state))
        before = self.observed()['pastes']
        remote = self.git('rev-parse', 'origin/master')
        result = self.invoke('--resume', str(path))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('resume pane/mode differs', result.stderr)
        self.git('fetch', 'origin', 'master')
        self.assertEqual(self.git('rev-parse', 'origin/master'), remote)
        self.assertEqual(self.observed()['pastes'], before)
        self.assertEqual(json.loads(path.read_text()), state)
        self.assertFalse((self.directory / 'spawn.json').exists())

    def test_legacy_launch_mode_observes_submitted_exit_only(self):
        self.actor('hold-notice')
        self.assertEqual(self.invoke().returncode, 2)
        path, state = self.state()
        state['mode'] = 'handoff:claude:opus'
        state['offer'].pop('marker_requests_exit')
        path.write_text(json.dumps(state))
        (self.directory / 'human-independent-exit').touch()
        self.wait_for(lambda: not Path('/proc/' + str(state['identity']['process']['pid'])).exists())
        result = self.invoke('--resume', str(path))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.state()[1]['status'], 'retired')
        self.assertEqual(self.observed()['pastes'], 1)
        ledger = [json.loads(line) for line in path.with_suffix('.jsonl').read_text().splitlines()]
        self.assertEqual([row['phase'] for row in ledger if row['action'] == 'send-attempt'], ['offer', 'exit'])
        self.assertFalse((self.directory / 'spawn.json').exists())
        self.assertFalse(list(path.parent.glob('*-brief.txt')))

    def test_live_process_blocks_retired_status(self):
        self.actor('hold')
        result = self.invoke('--retire')
        self.assertEqual(result.returncode, 2)
        self.assertTrue((self.directory / 'exit-order.json').exists())
        self.assertFalse((self.directory / 'spawn.json').exists())

    def test_changed_identity_and_malformed_state(self):
        self.actor('decline')
        self.invoke()
        path, state = self.state()
        state['identity']['process']['start'] = 'wrong'
        path.write_text(json.dumps(state))
        result = self.invoke('--resume', str(path))
        self.assertEqual(result.returncode, 2)
        self.assertIn('identity changed', result.stderr)
        state['id'] = '../../escape'
        path.write_text(json.dumps(state))
        self.assertIn('invalid retirement event', self.invoke('--resume', str(path)).stderr)

    def test_push_failure_blocks_exit(self):
        self.actor()
        hook = self.directory / 'remote.git' / 'hooks' / 'pre-receive'
        hook.write_text('#!/bin/sh\nexit 1\n')
        hook.chmod(0o700)
        self.assertEqual(self.invoke().returncode, 2)
        self.assertFalse((self.directory / 'exit-order.json').exists())

    def test_old_done_does_not_complete(self):
        self.actor('old')
        self.assertEqual(self.invoke().returncode, 2)
        self.assertEqual(self.observed()['pastes'], 1)
        self.assertFalse((self.directory / 'exit-order.json').exists())

    def test_wrapped_user_done_does_not_complete(self):
        self.actor('quoted')
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('DONE not observed', result.stderr)
        self.assertEqual(self.observed()['pastes'], 1)
        self.assertFalse((self.directory / 'exit-order.json').exists())

    def assert_composer_marker_excluded(self, mode):
        self.actor(mode)
        self.assertEqual(self.invoke().returncode, 2)
        self.assertEqual(self.observed()['pastes'], 1)
        self.assertFalse((self.directory / 'exit-order.json').exists())
        path, state = self.state()
        self.assertIsNone(state['disposition'])
        self.assertNotIn('handoff_receipt', state)
        self.assertIn('● RETIRE-DONE-' + state['id'], self.command(*self.tmux, 'capture-pane', '-p', '-t', self.pane))
        shared = load_shared_observation()
        rows = shared.read_response_rows(self.pane, state['socket'])
        self.assertIsNotNone(rows)  # A recognized input surface, not unknown-layout vacuity.
        self.assertIn('• Accepted', rows)
        self.assertFalse(any('RETIRE-DONE-' + state['id'] in row for row in rows))

    def test_composer_done_does_not_complete(self):
        self.assert_composer_marker_excluded('composer')

    def test_claude_composer_done_does_not_complete(self):
        self.assert_composer_marker_excluded('claude-composer')

    def test_removed_launch_flags_rejected_before_any_input(self):
        self.actor()
        for args in [('--handoff', 'codex', 'model'), ('--roles', 'roles')]:
            result = self.invoke(*args)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn('unrecognized arguments', result.stderr)
        self.assertEqual(self.observed()['pastes'], 0)
        self.assertFalse((self.repo / '.git/retirements').exists())

    def test_later_note_and_changed_stage_do_not_invalidate_publication(self):
        self.actor('hold')
        self.assertEqual(self.invoke().returncode, 2)
        path, state = self.state()
        self.staged(state, state['shard']).write_text('untrusted local copy')
        editor = self.remote_editor()
        target = editor / state['shard']
        original = json.loads(target.read_text())
        target.write_text(json.dumps(dict(original, note='later closeout')))
        self.editor_git(editor, 'add', '--', state['shard'])
        self.editor_git(editor, 'commit', '-m', 'later note')
        self.editor_git(editor, 'push', 'origin', 'HEAD:master')
        (self.directory / 'human-independent-exit').touch()
        self.wait_for(lambda: not Path('/proc/' + str(state['identity']['process']['pid'])).exists())
        result = self.invoke('--resume', str(path))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(self.git('show', 'origin/master:' + state['shard']))['note'], 'later closeout')

    def test_real_node_entrypoint_needs_no_launcher(self):
        self.actor('node-core', node=True)
        (self.directory / 'shared' / 'scripts' / 'agent-spawn.sh').unlink()
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.directory / 'spawn.json').exists())

    def test_extra_native_core_is_not_collapsed(self):
        self.actor('extra-core', node=True)
        result = self.invoke()
        self.assertEqual(result.returncode, 2)
        self.assertIn('exactly one', result.stderr)
        self.assertEqual(self.observed()['pastes'], 0)

    def test_explicit_no_paste_deferral_retry(self):
        self.actor('draft')
        self.assertEqual(self.invoke().returncode, 2)
        path, state = self.state()
        self.assertFalse(state['offer']['paste_attempted'])
        (self.directory / 'human-cleared-draft').touch()  # fixture human clears its own draft
        self.wait_for(lambda: 'human unfinished draft' not in self.command(*self.tmux, 'capture-pane', '-p', '-t', self.pane))
        result = self.invoke('--resume', str(path), '--retry-deferred', 'offer')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.observed()['pastes'], 1)

    def test_legacy_index_metadata_preserved(self):
        waiting = self.repo / 'waiting'
        waiting.mkdir()
        original = '# Steward index\n\n| Session | Provider | Role | State | Last verified |\n| legacy | Anthropic | Lead | parked by the operator | yesterday |\n\nException: keep decision owner.\n'
        (waiting / 'INDEX.md').write_text(original)
        (waiting / '2026-09-25-deadbeef-lead.md').write_text('Legacy shard and its evidence.\n')
        self.git('add', 'waiting')
        self.git('commit', '-m', 'legacy records')
        self.git('push')
        self.actor()
        self.assertEqual(self.invoke().returncode, 0)
        self.assertTrue((waiting / 'INDEX.md').read_text().startswith(original))
        self.assertIn('retire-agent:begin', self.git('show', 'origin/master:waiting/INDEX.md'))

    def test_legacy_session_prefix_blocks_duplicate(self):
        waiting = self.repo / 'waiting'
        waiting.mkdir()
        (waiting / '2026-09-25-aaaaaaaa-lead.md').write_text('Existing recovery for this session.\n')
        self.git('add', 'waiting')
        self.git('commit', '-m', 'existing legacy shard')
        self.git('push')
        self.actor()
        result = self.invoke()
        self.assertEqual(result.returncode, 2)
        self.assertIn('legacy session shard', result.stderr)
        self.assertFalse((self.directory / 'exit-order.json').exists())

    def test_non_ascii_foreign_shard_does_not_block_retirement(self):
        waiting = self.repo / 'waiting'
        waiting.mkdir()
        (waiting / 'é.md').write_text('{}\n')
        self.git('add', 'waiting')
        self.git('commit', '-m', 'foreign unicode shard')
        self.git('push')
        self.actor()
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_symlinked_publication_stage_stays_untouched_on_resume(self):
        self.actor('missing-role')
        self.assertEqual(self.invoke('--waiting').returncode, 2)
        path, state = self.state()
        stage = path.parent / (state['id'] + '.publication')
        stage.rename(self.directory / 'preserved-stage')
        outside = self.directory / 'outside-stage'
        outside.mkdir()
        (outside / 'sentinel').write_text('untouched\n')
        stage.symlink_to(outside, target_is_directory=True)
        result = self.invoke('--waiting', '--resume', str(path))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('unsafe event publication directory', result.stderr)
        self.assertEqual(sorted(item.name for item in outside.iterdir()), ['sentinel'])

    def test_nonobject_shard_is_controlled_failure(self):
        self.actor('missing-role')
        self.invoke('--waiting')
        path, state = self.state()
        shard = path.with_suffix('.shard')
        shard.write_text('[]')
        before = self.observed()['pastes']
        result = self.invoke('--waiting', '--resume', str(path))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('shard must be a JSON object', result.stderr)
        self.assertEqual(self.observed()['pastes'], before)
        self.assertFalse((self.directory / 'exit-order.json').exists())

    def test_index_symlink_preserves_outside_file(self):
        waiting = self.repo / 'waiting'
        waiting.mkdir()
        outside = self.directory / 'human-index'
        original = 'Unrelated human record.\n'
        outside.write_text(original)
        (waiting / 'INDEX.md').symlink_to(outside)
        self.git('add', 'waiting/INDEX.md')
        self.git('commit', '-m', 'unsafe remote index link')
        self.git('push')
        self.actor()
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('unsafe index path', result.stderr)
        self.assertEqual(outside.read_text(), original)
        self.assertFalse((self.directory / 'exit-order.json').exists())

    def test_gh_privacy_pins_remote_host(self):
        gh = self.directory / 'gh'
        log = self.directory / 'gh-args.json'
        gh.write_text('#!/usr/bin/env python3\nimport json,os,sys\nfrom pathlib import Path\n'
                      + 'Path(' + repr(str(log)) + ').write_text(json.dumps(sys.argv[1:]))\n'
                      + 'repo=sys.argv[3]\n'
                      + 'print("true" if repo == "https://github.com/owner/private" or (not repo.startswith("https://github.com/") and os.environ.get("GH_HOST") == "enterprise.invalid") else "false")\n')
        gh.chmod(0o700)
        spec = importlib.util.spec_from_file_location('retirement-test', Path(os.environ.get('RETIRE_TEST_SCRIPT', str(HERE / 'retire.sh'))).with_name('retire.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        env = dict(self.env, PATH=str(self.directory) + ':' + os.environ['PATH'], GH_HOST='enterprise.invalid')
        env.pop('RETIRE_PRIVATE_CHECK')
        with patch.dict(os.environ, env, clear=True):
            retirement = module.Retirement(SimpleNamespace(pane=FIXTURE_PANE))
            self.git('remote', 'set-url', 'origin', 'https://github.com/owner/public.git')
            with self.assertRaises(module.Stop):
                retirement.private()
            self.assertEqual(json.loads(log.read_text())[2], 'https://github.com/owner/public')
            self.git('remote', 'set-url', 'origin', 'git@github.com:owner/private.git')
            retirement.private()  # positive production-gh branch, still no network
            self.assertEqual(json.loads(log.read_text())[2], 'https://github.com/owner/private')

    def test_duplicate_session_transaction_race(self):
        panes = [self.actor(), self.actor()]
        barrier = ('        (self.path.parent / (self.state["id"] + ".validated")).touch()\n'
                   '        until = time.monotonic() + .5\n'
                   '        while len(list(self.path.parent.glob("*.validated"))) < 2 and time.monotonic() < until:\n'
                   '            time.sleep(.01)\n'
                   '        return data, content\n')
        entry = self.instrument('        return data, content\n', barrier)
        processes = [subprocess.Popen([str(entry), pane, '--wait', '2', '--poll', '.02'], env=self.env,
                                      text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for pane in panes]
        results = []
        for process in processes:
            out, err = process.communicate(timeout=15)
            results.append((process.returncode, out, err))
        self.assertEqual(sorted(result[0] for result in results), [0, 2], results)
        self.assertTrue(any('session already has' in result[2] for result in results), results)
        self.git('fetch', 'origin', 'master')
        shards = [name for name in self.git('ls-tree', '-r', '--name-only', 'origin/master', '--', 'waiting').splitlines()
                  if name.endswith('.md') and name != 'waiting/INDEX.md']
        self.assertEqual(len(shards), 1)
        self.assertEqual(json.loads(self.git('show', 'origin/master:' + shards[0]))['session_id'], FIXTURE_SESSION)
        self.assertFalse((self.repo / 'waiting').exists())

    def test_independent_exit_after_publication_remains_pending(self):
        self.actor()
        before = "        if not self.state.get('exit'):\n"
        after = ('        (self.repo.parent / "human-independent-exit").touch()\n'
                 '        until = time.monotonic() + 3\n'
                 '        while not self.ended() and time.monotonic() < until:\n'
                 '            time.sleep(.02)\n' + before)
        entry = self.instrument(before, after)
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            result = self.invoke('--retire')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('ended before exit request', result.stderr)
        self.assertEqual(self.observed()['pastes'], 1)
        self.assertFalse((self.directory / 'exit-order.json').exists())
        self.assertFalse((self.directory / 'spawn.json').exists())
        self.assertTrue(self.state()[1].get('handoff_receipt'))

    def test_independent_exit_leaves_replacement_untouched(self):
        self.actor()
        inner = 'exec -a codex ' + shlex.join([sys.executable, str(Path(__file__).resolve()), '--terminal', str(self.directory), 'done'])
        outer = fixture_command(self.directory, inner)
        before = "        if not self.state.get('exit'):\n"
        after = ('        signal = self.repo.parent / "human-independent-exit"\n'
                 '        signal.touch()\n'
                 '        until = time.monotonic() + 3\n'
                 '        while not self.ended() and time.monotonic() < until:\n'
                 '            time.sleep(.02)\n'
                 '        signal.unlink()\n'
                 '        stats = self.repo.parent / "terminal.json"\n'
                 '        stats.unlink(missing_ok=True)\n'
                 '        checked(self.tmux + ["respawn-pane", "-k", "-t", self.args.pane, ' + repr(outer) + '])\n'
                 '        until = time.monotonic() + 3\n'
                 '        while not stats.exists() and time.monotonic() < until:\n'
                 '            time.sleep(.02)\n'
                 '        if not stats.exists():\n'
                 '            raise Stop("fixture replacement did not become ready")\n' + before)
        entry = self.instrument(before, after)
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            result = self.invoke('--retire')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('ended before exit request', result.stderr)
        self.assertFalse((self.directory / 'spawn.json').exists())
        self.assertFalse((self.directory / 'exit-order.json').exists())
        self.assertEqual(self.observed()['pastes'], 0)  # replacement fixture is live and untouched

    def test_malformed_state_and_history_preserved(self):
        self.actor('decline')
        self.invoke()
        path, state = self.state()
        original = path.read_text()
        before = self.observed()['pastes']
        for malformed in ('[]', '{"id": 9}', json.dumps(dict(state, offer=[])), json.dumps(dict(state, identity={'process': []})), json.dumps(dict(state, shard=[]))):
            with self.subTest(malformed=malformed):
                path.write_text(malformed)
                result = self.invoke('--resume', str(path))
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn('malformed retirement', result.stderr)
                self.assertNotIn('Traceback', result.stderr)
                self.assertEqual(path.read_text(), malformed)
                self.assertEqual(self.observed()['pastes'], before)
        path.write_text(original)
        history = path.parent / ('f' * 32 + '.json')
        history.write_text('[]')
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('malformed retirement state', result.stderr)
        self.assertEqual(history.read_text(), '[]')
        self.assertEqual(self.observed()['pastes'], before)

    def test_historical_event_filename_id_mismatch_preserved(self):
        self.actor('decline')
        self.invoke()
        path, state = self.state()
        wrong = path.parent / ('f' * 32 + '.json')
        content = json.dumps(dict(state, id='0' * 32))
        wrong.write_text(content)
        before = self.observed()['pastes']
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('malformed historical retirement event identity', result.stderr)
        self.assertEqual(wrong.read_text(), content)
        self.assertEqual(self.observed()['pastes'], before)

    def test_malformed_receipt_and_index_preserved(self):
        self.actor('hold')
        self.invoke()
        path, state = self.state()
        receipt = self.staged(state, state['handoff_receipt'])
        original = receipt.read_text()
        before = self.observed()['pastes']
        for malformed in ('[]', '{"event": []}', json.dumps({'event': state['id'], 'status': []})):
            receipt.write_text(malformed)
            result = self.invoke('--resume', str(path))
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn('malformed retirement receipt', result.stderr)
            self.assertNotIn('Traceback', result.stderr)
            self.assertEqual(receipt.read_text(), malformed)
        receipt.write_text(original)
        (self.directory / 'human-independent-exit').touch()
        self.wait_for(lambda: not Path('/proc/' + str(state['identity']['process']['pid'])).exists())
        original_index = self.git('show', 'origin/master:waiting/INDEX.md')
        editor = self.remote_editor()
        bad = editor / 'waiting' / 'malformed.md'
        claimed_receipt = editor / 'receipts' / ('e' * 32 + '.json')
        claimed_receipt.write_text(json.dumps({'event': 'e' * 32, 'shard': 'waiting/malformed.md', 'status': 'pending-exit'}))
        for malformed in (json.dumps({'event': 'e' * 32, key: []}) for key in ('harness', 'session_id', 'role')):
            bad.write_text(malformed)
            self.editor_git(editor, 'add', 'waiting/malformed.md', 'receipts/' + 'e' * 32 + '.json')
            self.editor_git(editor, 'commit', '-m', 'malformed remote metadata')
            self.editor_git(editor, 'push', 'origin', 'HEAD:master')
            result = self.invoke('--resume', str(path))
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn('malformed index shard', result.stderr)
            self.assertNotIn('Traceback', result.stderr)
            self.assertEqual(bad.read_text(), malformed)
            self.git('fetch', 'origin', 'master')
            self.assertEqual(self.git('show', 'origin/master:waiting/INDEX.md'), original_index)
        self.assertEqual(self.observed()['pastes'], before)

    def test_claude_literal_exit_real_terminal(self):
        self.actor('claude')
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        observed = self.observed()
        self.assertEqual(observed['pastes'], 1)  # offer only; literal exit never pasted
        self.assertFalse(observed['exit_pasted'])
        self.assertEqual(observed['exit_enters'], 1)
        self.assertEqual(observed['enters'], 2)  # offer plus one exit Enter
        self.assertTrue(json.loads((self.directory / 'exit-order.json').read_text())['receipt_before_exit'])
        path, state = self.state()
        self.assertEqual(state['exit']['receipt'], 'command')
        self.assertEqual(state['exit']['transport'], 'literal')
        self.assertEqual(state['exit']['input_method'], 'typed')

    def test_post_offer_push_failure_blocks_exit(self):
        self.actor('push-reject')
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('private publication failed', result.stderr)
        self.assertEqual(self.observed()['pastes'], 1)
        path, state = self.state()
        self.assertEqual(state['offer']['status'], 'delivered')
        self.assertEqual(state['disposition'], 'DONE')
        self.assertNotIn('exit', state)
        self.assertFalse((self.directory / 'exit-order.json').exists())

    def test_validated_snapshot_ignores_later_symlink_swap(self):
        self.actor()
        before = '        return data, content\n'
        after = ('        (self.repo.parent / "validated-snapshot").write_bytes(content)\n'
                 '        changed = json.loads(content)\n'
                 '        changed["role"] = "UNVALIDATED CHANGED MISSION"\n'
                 '        outside = self.repo.parent / "swapped-source"\n'
                 '        outside.write_text(json.dumps(changed))\n'
                 '        path.unlink()\n'
                 '        path.symlink_to(outside)\n' + before)
        entry = self.instrument(before, after)
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        path, state = self.state()
        canonical = self.staged(state, state['shard'])
        self.assertEqual(canonical.read_bytes(), (self.directory / 'validated-snapshot').read_bytes())
        self.assertNotIn('UNVALIDATED CHANGED MISSION', self.git('show', 'origin/master:' + state['shard']))

    def test_wrapper_exit_waits_for_lingering_core(self):
        self.actor('linger-core', node=True)
        result = self.invoke('--retire')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('pending original process end', result.stderr)
        path, state = self.state()
        self.assertFalse(Path('/proc/' + str(state['identity']['process']['pid'])).exists())
        core = state['identity']['process']['cores'][0]
        self.assertTrue(Path('/proc/' + str(core['pid'])).exists())
        record = json.loads(self.git('show', 'origin/master:' + state['handoff_receipt']))
        self.assertNotEqual(record['status'], 'retired')
        self.assertFalse((self.directory / 'spawn.json').exists())
        self.assertEqual(process_token(core['pid']), {key: core[key] for key in ('pid', 'start', 'boot')})
        os.kill(core['pid'], signal.SIGTERM)  # exact test-owned lingering core
        time.sleep(.05)
        result = self.invoke('--retire', '--resume', str(path))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.directory / 'spawn.json').exists())

    def test_resume_uses_pinned_socket(self):
        self.actor('missing-role')
        self.invoke('--waiting')
        path, state = self.state()
        data = json.loads(path.with_suffix('.shard').read_text())
        data['role'] = 'Utility'
        path.with_suffix('.shard').write_text(json.dumps(data))
        self.env['SPAWN_TMUX_LABEL'] = 'different-' + uuid.uuid4().hex
        self.env.pop('TMUX', None)
        result = self.invoke('--waiting', '--resume', str(path))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.observed()['pastes'], 1)

    def test_socket_failure_is_not_pane_disappearance(self):
        self.actor('hold')
        self.invoke('--retire')
        path, state = self.state()
        (self.directory / 'human-independent-exit').touch()
        self.wait_for(lambda: not Path('/proc/' + str(state['identity']['process']['pid'])).exists())
        state['socket'] = str(self.directory / 'missing-socket')
        path.write_text(json.dumps(state))
        result = self.invoke('--retire', '--resume', str(path))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('command failed: tmux', result.stderr)
        self.assertFalse((self.directory / 'spawn.json').exists())
        self.assertNotEqual(json.loads(self.git('show', 'origin/master:' + state['handoff_receipt']))['status'], 'retired')

        # Socket failure cannot itself establish the process-side lifecycle
        # result, even when the separate notice guard would also reject it.
        spec = importlib.util.spec_from_file_location('retire-socket-test', Path(os.environ.get('RETIRE_TEST_SCRIPT', str(HERE / 'retire.sh'))).with_name('retire.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        observer = module.Retirement(SimpleNamespace(pane=self.pane))
        observer.state = state
        observer.tmux = ['tmux', '-S', state['socket']]
        with self.assertRaises(module.Stop):
            observer.ended()

    def test_steward_dirty_index_stays_local_while_remote_index_updates(self):
        waiting = self.repo / 'waiting'
        waiting.mkdir()
        index = waiting / 'INDEX.md'
        original = '# Steward index\n\nDo not publish unfinished edits.\n\n'
        index.write_text(original)
        self.git('add', 'waiting')
        self.git('commit', '-m', 'steward baseline')
        self.git('push')
        edited = original + 'Unfinished human draft.\n'
        index.write_text(edited)
        self.actor()
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(index.read_text(), edited)
        remote_index = self.git('show', 'origin/master:waiting/INDEX.md')
        self.assertTrue(remote_index.startswith(original))
        self.assertIn('retire-agent:begin', remote_index)
        self.assertEqual(self.observed()['pastes'], 1)
        self.assertTrue((self.directory / 'exit-order.json').exists())

    def test_unowned_local_commit_does_not_block_or_get_pushed(self):
        self.actor()
        (self.repo / 'human-work').write_text('Not authorized for publication.\n')
        self.git('add', 'human-work')
        self.git('commit', '-m', 'unfinished human work')
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.observed()['pastes'], 1)
        self.assertNotIn('human-work', self.git('ls-tree', '-r', '--name-only', 'origin/master'))

    def test_prose_before_done_stays_pending(self):
        self.actor('prose-marker')
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('DONE not observed', result.stderr)
        self.assertEqual(self.observed()['pastes'], 1)
        self.assertEqual(self.state()[1]['offer']['status'], 'delivered')
        self.assertFalse((self.directory / 'exit-order.json').exists())

    def test_relative_node_entrypoint_uses_target_cwd(self):
        self.actor(node=True, relative=True)
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_retry_without_resume_has_no_attempt(self):
        self.actor()
        result = self.invoke('--retry-deferred', 'offer')
        self.assertEqual(result.returncode, 2)
        self.assertIn('require --resume', result.stderr)
        self.assertFalse((self.repo / '.git' / 'retirements').exists())
        self.assertEqual(self.observed()['pastes'], 0)

    def test_saved_stay_survives_failed_publication_and_cleared_screen(self):
        self.actor('stay-push-reject')
        failed = self.invoke()
        self.assertEqual(failed.returncode, 2, failed.stderr)
        self.assertIn('private publication failed', failed.stderr)
        path, state = self.state()
        self.assertEqual(state['disposition'], 'STAY')
        self.assertNotIn('handoff_receipt', state)
        (self.directory / 'remote.git' / 'hooks' / 'pre-receive').unlink()
        (self.directory / 'human-cleared-history').touch()
        self.wait_for(lambda: 'RETIRE-STAY' not in self.command(*self.tmux, 'capture-pane', '-p', '-t', self.pane))
        resumed = self.invoke('--resume', str(path))
        self.assertEqual(resumed.returncode, 2, resumed.stderr)
        self.assertIn('without an explicit exit request', resumed.stderr)
        self.assertEqual(self.state()[1]['id'], state['id'])
        self.request_exit_on_published_event(path, self.state()[1])

    def test_saved_done_survives_cleared_screen(self):
        self.actor('missing-role')
        self.invoke('--waiting')
        path, state = self.state()
        self.assertEqual(state['disposition'], 'DONE')
        data = json.loads(path.with_suffix('.shard').read_text())
        data['role'] = 'Utility'
        path.with_suffix('.shard').write_text(json.dumps(data))
        (self.directory / 'human-cleared-history').touch()
        self.wait_for(lambda: 'RETIRE-DONE' not in self.command(*self.tmux, 'capture-pane', '-p', '-t', self.pane))
        result = self.invoke('--waiting', '--resume', str(path))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('handoff_receipt', self.state()[1])
        self.assertNotIn('exit', self.state()[1])
        (self.directory / 'later-exit').touch()
        self.wait_for(lambda: 'RETIRE-EXIT-' + state['id'] in
                      self.command(*self.tmux, 'capture-pane', '-p', '-t', self.pane))
        result = self.invoke('--waiting', '--resume', str(path))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.observed()['pastes'], 1)

    def test_last_poll_interval_is_observed(self):
        self.actor()
        before = '                    while time.monotonic() < deadline:\n                        disposition = self.observe()\n'
        # Drive one ordinary miss and expire the deadline during that sample.
        # The real terminal observer can then see DONE only at the final read.
        after = ('                    observe = self.observe\n'
                 '                    def miss_first_poll():\n'
                 '                        nonlocal deadline\n'
                 '                        deadline = time.monotonic()\n'
                 '                        self.observe = observe\n'
                 '                        return None\n'
                 '                    self.observe = miss_first_poll\n' + before)
        entry = self.instrument(before, after)
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            result = self.invoke('--wait', '4')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.state()[1]['disposition'], 'DONE')

    def test_exit_deferral_reports_retry_without_waiting(self):
        self.actor()
        before = "        if not self.state.get('exit'):\n"
        after = ('        (self.repo.parent / "human-typed-draft").touch()\n'
                 '        time.sleep(.15)\n' + before)
        entry = self.instrument(before, after)
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('--retry-deferred exit', result.stderr)
        self.assertEqual(self.state()[1]['exit']['status'], 'deferred')
        self.assertEqual(self.observed()['pastes'], 1)
        self.assertFalse((self.directory / 'exit-order.json').exists())

    def test_failed_initial_push_is_verified_before_resumed_offer(self):
        self.actor('initial-receipt')
        hook = self.directory / 'remote.git' / 'hooks' / 'pre-receive'
        hook.write_text('#!/bin/sh\nexit 1\n')
        hook.chmod(0o700)
        self.assertEqual(self.invoke().returncode, 2)
        path, state = self.state()
        self.assertNotIn('offer', state)
        self.assertEqual(self.observed()['pastes'], 0)
        hook.unlink()
        result = self.invoke('--resume', str(path))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads((self.directory / 'pre-offer-receipt.json').read_text())['verified'])

    def test_sender_timeout_is_ambiguous_and_not_replayed(self):
        self.actor()
        before = '    return subprocess.run([str(x) for x in args], text=True, capture_output=True,\n'
        after = ('    if str(args[0]).endswith("tmux-message.sh"):\n'
                 '        raise subprocess.TimeoutExpired(args, 45)\n' + before)
        entry = self.instrument(before, after)
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('timeout is ambiguous', result.stderr)
        path, state = self.state()
        self.assertEqual(state['offer']['status'], 'ambiguous')
        self.assertEqual(self.invoke('--resume', str(path)).returncode, 2)
        self.assertEqual(self.observed()['pastes'], 0)
        self.assertIn('sender-timeout', path.with_suffix('.jsonl').read_text())

    def test_claude_ghost_literal_exit_real_terminal(self):
        self.actor('claude-ghost')
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        observed = self.observed()
        self.assertEqual(observed['pastes'], 1)
        self.assertFalse(observed['exit_pasted'])
        self.assertEqual(observed['exit_enters'], 1)
        self.assertEqual(observed['enters'], 2)
        self.assertEqual(self.state()[1]['exit']['transport'], 'literal')

    def test_unreachable_publication_blocks_exit(self):
        self.actor('hold')
        self.assertEqual(self.invoke().returncode, 2)
        path, state = self.state()
        editor = self.remote_editor()
        # Keep the same tree and receipt, but leave the publication out of master history.
        self.editor_git(editor, 'checkout', '--orphan', 'replacement')
        self.editor_git(editor, 'commit', '-m', 'unrelated history')
        self.editor_git(editor, 'push', '--force', 'origin', 'HEAD:master')
        before = self.observed()['pastes']
        result = self.invoke('--resume', str(path))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('publication commit missing from private master', result.stderr)
        self.assertEqual(self.observed()['pastes'], before)

    def test_replaced_staging_file_cannot_be_pushed(self):
        self.actor()
        before = "                self.state['shard'] = 'waiting/' + canonical.name"
        after = before + "\n                canonical.write_bytes(content + b' ')"
        entry = self.instrument(before, after)
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('publication tree differs from validated blob', result.stderr)
        self.assertFalse((self.directory / 'exit-order.json').exists())
        self.assertEqual(self.git('ls-tree', 'origin/master', '--', 'waiting'), '')

    def test_replaced_receipt_cannot_be_pushed(self):
        self.actor()
        before = "            self.publish_receipt(receipt, initial)"
        after = "            receipt.write_bytes(initial + b' ')\n" + before
        entry = self.instrument(before, after)
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('publication tree differs from validated blob', result.stderr)
        self.assertEqual(self.observed()['pastes'], 0)
        self.assertEqual(self.git('ls-tree', 'origin/master', '--', 'receipts'), '')

    def test_successful_helper_must_return_a_published_commit(self):
        self.actor()
        before = '        commit = result.stdout.strip()'
        after = '        commit = "0" * 40'
        entry = self.instrument(before, after)
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('publication commit missing from private master', result.stderr)
        self.assertEqual(self.observed()['pastes'], 0)

    def test_pending_fifo_swap_never_blocks(self):
        self.actor()
        before = '        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW'
        after = '        path.unlink()\n        os.mkfifo(path)\n' + before
        entry = self.instrument(before, after)
        try:
            result = subprocess.run([str(entry), self.pane, '--wait', '.4', '--poll', '.02'], env=self.env,
                                    text=True, capture_output=True, timeout=2)
        except subprocess.TimeoutExpired:
            self.fail('FIFO swap blocked the retirement controller')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('pending shard must be a regular file', result.stderr)
        self.assertFalse((self.directory / 'exit-order.json').exists())

    def test_foreign_adjacent_temp_preserved(self):
        self.actor('missing-role')
        self.invoke('--waiting')
        path, state = self.state()
        shard = path.with_suffix('.shard')
        data = json.loads(shard.read_text())
        data['role'] = 'Utility'
        shard.write_text(json.dumps(data))
        foreign = self.staged(state, 'receipts/' + state['id'] + '.tmp')
        foreign.write_text('foreign unfinished data')
        result = self.invoke('--waiting', '--resume', str(path))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(foreign.read_text(), 'foreign unfinished data')

    def test_mcp_support_server_is_not_second_harness(self):
        spec = importlib.util.spec_from_file_location('retirement-test', Path(os.environ.get('RETIRE_TEST_SCRIPT', str(HERE / 'retire.sh'))).with_name('retire.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with patch.object(Path, 'read_bytes', return_value=b'codex\0mcp-server\0'):
            self.assertEqual(module.proc(os.getpid())['agent'], 'codex-support')
        with patch.object(Path, 'read_bytes', return_value=b'codex\0'):
            self.assertEqual(module.proc(os.getpid())['agent'], 'codex')

    def test_desktop_codex_app_server_classifier_is_exact(self):
        spec = importlib.util.spec_from_file_location('retirement-desktop-test', Path(os.environ.get('RETIRE_TEST_SCRIPT', str(HERE / 'retire.sh'))).with_name('retire.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        desktop = '/nix/store/kpmq44z3v3pwammvi1iff193yqim4cg2-codex-desktop-26.911.61220/lib/chatgpt/resources/codex'
        cli = str(Path('/users') / 'actor' / '.npm-global/lib/node_modules/@openai/codex/vendor/bin/codex')
        cases = (
            (desktop, (b'app-server', b'--listen', b'stdio://'), desktop, True),
            (desktop, (b'resume',), desktop, False),
            (desktop, (b'app-server', b'--listen', b'tcp://'), desktop, False),
            (desktop, (b'app-server', b'--listen', b'stdio://'), cli, False),
            (cli, (b'app-server', b'--listen', b'stdio://'), cli, False),
        )
        for executable, args, actual_exe, auxiliary in cases:
            with self.subTest(executable=executable, args=args, actual_exe=actual_exe):
                argv = b'\0'.join([executable.encode(), *args, b''])
                with patch.object(Path, 'read_bytes', return_value=argv), patch.object(module.os, 'readlink', return_value=actual_exe):
                    result = module.proc(os.getpid())
                if auxiliary:
                    self.assertEqual(result['agent'], 'codex-support')
                else:
                    self.assertEqual(result['agent'], 'codex')
        argv = b'\0'.join([desktop.encode(), b'app-server', b'--listen', b'stdio://', b''])
        with patch.object(Path, 'read_bytes', return_value=argv), patch.object(module.os, 'readlink', side_effect=OSError):
            self.assertEqual(module.proc(os.getpid())['agent'], 'codex')

    def test_auxiliary_parent_does_not_hide_nested_cli_actor(self):
        spec = importlib.util.spec_from_file_location('retirement-tree-test', Path(os.environ.get('RETIRE_TEST_SCRIPT', str(HERE / 'retire.sh'))).with_name('retire.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        desktop = '/nix/store/kpmq44z3v3pwammvi1iff193yqim4cg2-codex-desktop-26.911.61220/lib/chatgpt/resources/codex'
        parents = {100: 1, 101: 100, 102: 101}
        commands = {
            100: b'/usr/bin/codex\0resume\0',
            102: b'/usr/bin/codex\0resume\0',
        }
        paths = [Path('/proc') / str(pid) for pid in parents]

        def read_text(path):
            if str(path) == '/proc/sys/kernel/random/boot_id':
                return 'fixture-boot'
            pid = int(path.parent.name)
            fields = ['S', str(parents[pid]), *(['0'] * 18)]
            fields[19] = '123'
            return f'{pid} (codex) ' + ' '.join(fields)

        def read_bytes(path):
            return commands[int(path.parent.name)]

        observer = module.Retirement.__new__(module.Retirement)
        for support_command in (desktop.encode() + b'\0app-server\0--listen\0stdio://\0',
                                b'/usr/bin/codex\0mcp-server\0'):
            with self.subTest(support_command=support_command):
                commands[101] = support_command
                with (patch.object(Path, 'iterdir', return_value=paths),
                      patch.object(Path, 'read_text', read_text),
                      patch.object(Path, 'read_bytes', read_bytes),
                      patch.object(module.os, 'readlink', return_value=desktop)):
                    self.assertEqual([actor['pid'] for actor in observer.actors(100)], [100, 102])

    def test_remote_requested_receipt_cannot_authorize_exit(self):
        self.actor('hold')
        self.invoke('--retire')
        path, state = self.state()
        receipt = self.staged(state, state['handoff_receipt'])
        data = json.loads(receipt.read_text())
        data['status'] = 'retirement-requested'
        receipt.write_text(json.dumps(data))
        editor = self.remote_editor()
        (editor / state['handoff_receipt']).write_text(json.dumps(data))
        self.editor_git(editor, 'add', '--', state['handoff_receipt'])
        self.editor_git(editor, 'commit', '-m', 'fixture remote tamper')
        self.editor_git(editor, 'push', 'origin', 'HEAD:master')
        self.git('fetch', 'origin', 'master')
        (self.directory / 'human-independent-exit').touch()
        self.wait_for(lambda: not Path('/proc/' + str(state['identity']['process']['pid'])).exists())
        tampered = self.git('show', 'origin/master:' + state['handoff_receipt'])
        for _ in range(2):
            result = self.invoke('--retire', '--resume', str(path))
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn('does not establish handoff', result.stderr)
            self.assertFalse((self.directory / 'spawn.json').exists())
            self.assertEqual(self.git('show', 'origin/master:' + state['handoff_receipt']), tampered)
            self.assertEqual(receipt.read_text(), json.dumps(data))

    def test_stale_tracking_ref_cannot_authorize_exit_after_remote_removal(self):
        self.actor('hold')
        self.invoke('--retire')
        path, state = self.state()
        editor = self.remote_editor()
        self.editor_git(editor, 'rm', state['shard'])
        self.editor_git(editor, 'commit', '-m', 'remove remote shard')
        self.editor_git(editor, 'push', 'origin', 'HEAD:master')
        self.git('config', '--replace-all', 'remote.origin.fetch',
                 '+refs/heads/other:refs/remotes/origin/other')
        (self.directory / 'human-independent-exit').touch()
        self.wait_for(lambda: not Path('/proc/' + str(state['identity']['process']['pid'])).exists())
        result = self.invoke('--retire', '--resume', str(path))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('published shard missing from private master', result.stderr)
        self.assertFalse((self.directory / 'spawn.json').exists())

    def test_dirty_shared_attributes_do_not_change_published_bytes(self):
        self.actor('missing-role')
        self.assertEqual(self.invoke('--waiting').returncode, 2)
        path, _ = self.state()
        shard = path.with_suffix('.shard')
        data = json.loads(shard.read_text())
        data['role'] = 'Utility'
        source = (json.dumps(data, indent=2) + '\n').replace('\n', '\r\n').encode()
        shard.write_bytes(source)
        (self.repo / '.gitattributes').write_text('waiting/*.md text eol=lf\n')
        result = self.invoke('--waiting', '--resume', str(path))
        self.assertEqual(result.returncode, 0, result.stderr)
        state = self.state()[1]
        remote_bytes = subprocess.check_output(['git', '--git-dir', str(self.directory / 'remote.git'),
                                                'show', 'master:' + state['shard']])
        self.assertEqual(remote_bytes, source)
        self.assertEqual((self.repo / '.gitattributes').read_text(), 'waiting/*.md text eol=lf\n')

    def test_committed_remote_attributes_preserve_exact_shard_bytes(self):
        (self.repo / '.gitattributes').write_text('waiting/*.md text eol=lf\n')
        self.git('add', '.gitattributes')
        self.git('commit', '-m', 'remote shard attributes')
        self.git('push')
        self.actor('missing-role')
        self.assertEqual(self.invoke('--waiting').returncode, 2)
        path, _ = self.state()
        shard = path.with_suffix('.shard')
        data = json.loads(shard.read_text())
        data['role'] = 'Utility'
        source = (json.dumps(data, indent=2) + '\n').replace('\n', '\r\n').encode()
        shard.write_bytes(source)
        result = self.invoke('--waiting', '--resume', str(path))
        self.assertEqual(result.returncode, 0, result.stderr)
        state = self.state()[1]
        remote_bytes = subprocess.check_output(['git', '--git-dir', str(self.directory / 'remote.git'),
                                                'cat-file', 'blob', 'master:' + state['shard']])
        self.assertEqual(remote_bytes, source)

    def test_resume_rereads_state_after_event_lock(self):
        self.actor('missing-role')
        self.invoke('--waiting')
        path, state = self.state()
        data = json.loads(path.with_suffix('.shard').read_text())
        data['role'] = 'Utility'
        path.with_suffix('.shard').write_text(json.dumps(data))
        before = "        self.event_lock = (directory / (self.state['id'] + '.lock')).open('a')\n"
        after = ('        if self.args.resume:\n'
                 '            disk = json.loads(self.path.read_text())\n'
                 '            disk["after_lock_fixture"] = True\n'
                 '            save(self.path, disk)\n' + before)
        entry = self.instrument(before, after)
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            result = self.invoke('--waiting', '--resume', str(path))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.state()[1].get('after_lock_fixture'))

    def test_remote_bad_commit_receipt_never_self_heals(self):
        self.actor('hold')
        self.invoke('--retire')
        path, state = self.state()
        receipt = self.staged(state, state['handoff_receipt'])
        data = json.loads(receipt.read_text())
        data['commit'] = self.git('rev-list', '--max-parents=0', 'HEAD')
        receipt.write_text(json.dumps(data))
        editor = self.remote_editor()
        (editor / state['handoff_receipt']).write_text(json.dumps(data))
        self.editor_git(editor, 'add', '--', state['handoff_receipt'])
        self.editor_git(editor, 'commit', '-m', 'fixture mismatched commit')
        self.editor_git(editor, 'push', 'origin', 'HEAD:master')
        self.git('fetch', 'origin', 'master')
        (self.directory / 'human-independent-exit').touch()
        self.wait_for(lambda: not Path('/proc/' + str(state['identity']['process']['pid'])).exists())
        tampered = self.git('show', 'origin/master:' + state['handoff_receipt'])
        for _ in range(2):
            result = self.invoke('--retire', '--resume', str(path))
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn('private receipt commit lacks preserved shard path', result.stderr)
            self.assertFalse((self.directory / 'spawn.json').exists())
            self.assertEqual(self.git('show', 'origin/master:' + state['handoff_receipt']), tampered)
            self.assertEqual(receipt.read_text(), json.dumps(data))

    def assert_completion_block_pending(self, mode):
        self.actor(mode)
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('DONE not observed', result.stderr)
        self.assertEqual(self.observed()['pastes'], 1)
        path, state = self.state()
        self.assertIsNone(state['disposition'])
        self.assertNotIn('handoff_receipt', state)
        self.assertFalse((self.directory / 'exit-order.json').exists())
        self.assertTrue(Path('/proc/' + str(state['identity']['process']['pid'])).exists())

    def test_codex_ui_footer_allows_marker_completion(self):
        self.actor('done-codex-footer')
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.observed()['exit_enters'], 1)

    def test_codex_ui_footer_with_hours_allows_marker_completion(self):
        self.actor('done-codex-footer-hours')
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_codex_12h_ui_footer_allows_marker_completion(self):
        self.actor('codex-12h-footer')
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.observed()['exit_enters'], 1)

    def test_codex_12h_ui_footer_accepts_am(self):
        self.actor('codex-12h-footer-am')
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_codex_12h_ui_footer_accepts_last_minute(self):
        self.actor('codex-12h-footer-last-minute')
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_codex_12h_ui_footer_rejects_zero_hour(self):
        self.assert_completion_block_pending('codex-12h-footer-zero-hour')

    def test_codex_12h_ui_footer_rejects_high_hour(self):
        self.assert_completion_block_pending('codex-12h-footer-high-hour')

    def test_codex_12h_ui_footer_rejects_high_minute(self):
        self.assert_completion_block_pending('codex-12h-footer-high-minute')

    def test_codex_12h_ui_footer_rejects_bad_meridiem(self):
        self.assert_completion_block_pending('codex-12h-footer-bad-meridiem')

    def test_codex_12h_ui_footer_rejects_same_row_prose(self):
        self.assert_completion_block_pending('codex-12h-footer-same-row-prose')

    def test_codex_12h_ui_footer_rejects_duplicate_footer(self):
        self.assert_completion_block_pending('codex-12h-footer-duplicate')

    def test_codex_12h_ui_footer_rejects_later_response(self):
        self.assert_completion_block_pending('codex-12h-footer-later-assistant')

    def test_codex_ui_bullet_footer_allows_marker_completion(self):
        self.actor('done-codex-footer-bullet')
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.observed()['exit_enters'], 1)

    def test_codex_ui_bullet_footer_same_row_prose_is_pending(self):
        self.assert_completion_block_pending('done-codex-footer-bullet-same-row-prose')

    def test_codex_ui_footer_time_only_allows_marker_completion(self):
        self.actor('done-codex-footer-time-only')
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_codex_ui_footer_trailing_padding_is_allowed(self):
        self.actor('done-codex-footer-padded-footer')
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_codex_ui_footer_never_hides_additional_prose(self):
        self.assert_completion_block_pending('done-codex-footer-extra-prose')

    def test_codex_ui_footer_same_row_prose_is_pending(self):
        self.assert_completion_block_pending('done-codex-footer-same-row-prose')

    def test_claude_cannot_use_codex_ui_footer(self):
        self.assert_completion_block_pending('claude-codex-footer')

    def test_claude_native_ui_footer_allows_marker_completion(self):
        self.actor('claude-footer')
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.observed()['exit_enters'], 1)

    def test_claude_verified_verb_minute_footer_allows_completion(self):
        self.actor('claude-footer-minute')
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_claude_2_1_322_narrow_token_row_allows_completion(self):
        # Measured 2026-11-11 on Claude Code 2.1.322 at 80 columns: '110486 tokens·'.
        self.actor('claude-footer-token-dot')
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_claude_2_1_322_joined_status_row_allows_completion(self):
        # Measured 2026-11-11 at full width: tokens and auto-update fields on one row.
        self.actor('claude-footer-token-joined')
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_claude_token_row_with_trailing_prose_is_pending(self):
        self.assert_completion_block_pending('claude-footer-token-dot-prose')

    def test_codex_cannot_use_claude_ui_footer(self):
        self.assert_completion_block_pending('done-claude-footer')

    def test_claude_ui_footer_extra_prose_is_pending(self):
        self.assert_completion_block_pending('claude-footer-extra-prose')

    def test_claude_ui_footer_same_row_prose_is_pending(self):
        self.assert_completion_block_pending('claude-footer-same-row-prose')

    def test_claude_ui_footer_partial_tokens_is_pending(self):
        self.assert_completion_block_pending('claude-footer-token-partial')

    def test_claude_ui_footer_unknown_verb_is_pending(self):
        self.assert_completion_block_pending('claude-footer-unknown-verb')

    def test_claude_ui_footer_later_assistant_is_pending(self):
        self.assert_completion_block_pending('claude-footer-later-assistant')

    def test_claude_2_1_332_clear_hint_footer_allows_completion(self):
        # Real rows: marker, right-aligned /clear hint, composer, status line
        # and the permission-mode row ending in the background-agent indicator.
        self.actor('claude-hint')
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.observed()['pastes'], 1)
        self.assertEqual(self.observed()['exit_enters'], 1)

    def test_claude_2_1_332_clear_hint_without_agent_indicator_allows_completion(self):
        self.actor('claude-hint-no-agent')
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.observed()['exit_enters'], 1)

    def test_claude_2_1_332_clear_hint_decline_is_observed(self):
        self.actor('claude-hint-decline')
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('agent declined', result.stderr)
        self.assertEqual(self.state()[1]['disposition'], 'DECLINED')

    def test_claude_agent_indicator_above_composer_is_pending(self):
        self.assert_completion_block_pending('claude-hint-agent-above')

    def test_claude_clear_hint_with_prose_is_pending(self):
        self.assert_completion_block_pending('claude-hint-prose')

    def test_claude_duplicate_clear_hint_is_pending(self):
        self.assert_completion_block_pending('claude-hint-duplicate')

    def test_claude_clear_hint_after_duration_is_pending(self):
        # Unmeasured on 2.1.332: stays pending until a real capture shows it.
        # Adjacency, right edge and styling each refuse it, so no single
        # mutation turns this red; it stays as a regression.
        self.assert_completion_block_pending('claude-hint-duration')

    def test_claude_clear_hint_later_assistant_is_pending(self):
        self.assert_completion_block_pending('claude-hint-later-assistant')

    def test_claude_unaligned_clear_hint_is_pending(self):
        self.assert_completion_block_pending('claude-hint-unaligned')

    def test_claude_indented_clear_hint_is_pending(self):
        self.assert_completion_block_pending('claude-hint-indented')

    def test_claude_unmeasured_clear_hint_count_is_pending(self):
        self.assert_completion_block_pending('claude-hint-count')

    def test_claude_hint_frame_changed_between_reads_is_pending(self):
        raw = claude_hint_rows('claude-hint', CLAUDE_BARE_TOKEN_EVENT, 'DONE')
        self.assertEqual(self.observe_claude_status_frame(raw), 'DONE')
        changed = raw[:1] + [raw[1].replace('276.8k', '101.5k')] + raw[2:]
        self.assertIsNone(self.observe_claude_status_frame(raw, styled=changed))

    def test_claude_hint_marker_changed_between_reads_is_pending(self):
        # The genuine styled hint is unchanged, but the reader saw another
        # marker row than the second capture holds: not one frame.
        raw = claude_hint_rows('claude-hint', CLAUDE_BARE_TOKEN_EVENT, 'DONE')
        changed = [raw[0].replace(CLAUDE_BARE_TOKEN_EVENT, '1' * 32)] + raw[1:]
        self.assertIsNone(self.observe_claude_status_frame(raw, styled=changed))

    def test_claude_hint_capture_error_is_pending(self):
        raw = claude_hint_rows('claude-hint', CLAUDE_BARE_TOKEN_EVENT, 'DONE')
        self.assertIsNone(self.observe_claude_status_frame(raw, capture_error=OSError('missing tmux')))

    def test_claude_rule_only_continuation_before_hint_is_pending(self):
        self.assert_completion_block_pending('claude-hint-rule-continuation')

    def test_claude_unstyled_clear_hint_is_pending(self):
        self.assert_completion_block_pending('claude-hint-unstyled')

    def test_claude_clear_hint_not_above_rule_is_pending(self):
        self.assert_completion_block_pending('claude-hint-above-blank')

    def test_claude_padded_assistant_hint_spoof_is_pending(self):
        # Reproduction from council round 1. Two guards refuse it (position and
        # styling), so no single mutation turns this test red; each guard has its
        # own twin above.
        self.assert_completion_block_pending('claude-hint-spoof')

    def test_claude_clear_hint_trailing_nbsp_is_pending(self):
        self.assert_completion_block_pending('claude-hint-nbsp')

    def test_claude_composer_marker_with_hint_is_pending(self):
        self.assert_completion_block_pending('claude-hint-composer')
        state = self.state()[1]
        self.assertNotIn('exit', state)
        self.assertEqual(self.observed().get('exit_enters', 0), 0)
        # The twin is real only if the exact marker is inside the recognized composer.
        spec = importlib.util.spec_from_file_location('retire-hint-composer', SHARED / 'tmux-message.py')
        shared = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = shared
        spec.loader.exec_module(shared)
        frame = shared.Tmux(self.pane, socket=state['socket']).frame()
        inp = shared.composer(frame)
        self.assertEqual(inp.harness, 'claude')
        lines = shared.styles.strip_ansi(frame.raw).splitlines()
        self.assertIn('● RETIRE-DONE-' + state['id'], lines[inp.start:inp.end])
        self.assertIn('new task? /clear to save', lines[inp.start - 2])

    # The quoted and user-marker twins are refused before the hint predicate
    # (no assistant marker row), so no mutation of that predicate can fail
    # them; they stay as regressions on the real rows.
    def test_claude_clear_hint_quoted_marker_is_pending(self):
        self.assert_completion_block_pending('claude-hint-quoted')

    def test_claude_clear_hint_user_marker_is_pending(self):
        self.assert_completion_block_pending('claude-hint-user')

    def test_codex_cannot_use_claude_clear_hint(self):
        self.assert_completion_block_pending('done-claude-hint')

    def observe_claude_status_frame(self, raw, styled=None, agent='claude', capture_error=None):
        entry = Path(os.environ.get('RETIRE_TEST_SCRIPT', str(HERE / 'retire.sh')))
        spec = importlib.util.spec_from_file_location('retire-claude-status-frame', entry.with_name('retire.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        observer = module.Retirement.__new__(module.Retirement)
        observer.state = {'id': CLAUDE_BARE_TOKEN_EVENT, 'identity': {'process': {'agent': agent}},
                          'socket': str(self.directory / 'unused.sock')}
        observer.args = SimpleNamespace(pane=FIXTURE_PANE)
        observer.shared = SHARED
        observer.load_screen_helper()
        observer.verify_identity = lambda: None
        screen = observer.screen

        def capture(rows):
            rendered = '\n'.join(rows) + '\n'
            plain = screen.styles.strip_ansi(rendered).splitlines()
            cursor_y = next(i for i, row in enumerate(plain) if row.startswith('❯'))
            return screen.Frame(rendered, 2, cursor_y)

        first = capture(raw)
        second = capture_error if capture_error is not None else capture(raw if styled is None else styled)
        with patch.object(screen, 'Tmux') as tmux:
            tmux.return_value.frame.side_effect = [first, second]
            return observer.observe()

    def test_claude_status_composer_boundary_moved_between_reads_is_pending(self):
        for footer, rows in claude_status_frames():
            for extra in ('  More output.', rows[2]):
                with self.subTest(footer=footer, extra=extra[:20]):
                    # The old three rows are intact. A second rule gives the
                    # prompt a recognizable composer at a different index.
                    styled = rows[:3] + [extra] + rows[3:]
                    self.assertIsNone(self.observe_claude_status_frame(rows, styled=styled))

    def test_claude_status_composer_prompt_changed_between_reads_is_pending(self):
        for footer, rows in claude_status_frames():
            with self.subTest(footer=footer):
                styled = rows[:3] + [rows[3] + 'New draft'] + rows[4:]
                self.assertIsNone(self.observe_claude_status_frame(rows, styled=styled))

    def test_claude_status_nonzero_capture_is_pending(self):
        for footer, rows in claude_status_frames():
            with self.subTest(footer=footer):
                error = subprocess.CalledProcessError(1, ['tmux', 'capture-pane'])
                self.assertIsNone(self.observe_claude_status_frame(rows, capture_error=error))

    def test_claude_bare_token_footer_allows_completion_at_two_widths(self):
        for width in (80, CLAUDE_BARE_TOKEN_WIDTH):
            with self.subTest(width=width):
                rows = claude_bare_token_rows(CLAUDE_BARE_TOKEN_EVENT, width)
                self.assertEqual(self.observe_claude_status_frame(rows), 'DONE')

    def test_codex_cannot_use_claude_bare_token_footer(self):
        rows = claude_bare_token_rows(CLAUDE_BARE_TOKEN_EVENT)
        self.assertIsNone(self.observe_claude_status_frame(rows, agent='codex'))

    def test_claude_bare_token_after_extra_row_is_pending(self):
        rows = claude_bare_token_rows(CLAUDE_BARE_TOKEN_EVENT)
        for extra in ('', '  Still working.', '  ' + '─' * 40):
            with self.subTest(extra=extra):
                self.assertIsNone(self.observe_claude_status_frame(rows[:1] + [extra] + rows[1:]))

    def test_claude_bare_token_before_extra_row_is_pending(self):
        rows = claude_bare_token_rows(CLAUDE_BARE_TOKEN_EVENT)
        for extra in ('', '  Still working.', '  ' + '─' * 40):
            with self.subTest(extra=extra):
                self.assertIsNone(self.observe_claude_status_frame(rows[:2] + [extra] + rows[2:]))

    def test_claude_bare_token_off_by_one_is_pending(self):
        rows = claude_bare_token_rows(CLAUDE_BARE_TOKEN_EVENT)
        for status in (rows[1][1:], ' ' + rows[1]):
            with self.subTest(offset=len(status) - len(rows[1])):
                self.assertIsNone(self.observe_claude_status_frame(rows[:1] + [status] + rows[2:]))

    def test_claude_bare_token_left_aligned_or_prose_indented_is_pending(self):
        rows = claude_bare_token_rows(CLAUDE_BARE_TOKEN_EVENT)
        for indent in ('', '  '):
            with self.subTest(indent=len(indent)):
                status = indent + rows[1].lstrip(' ')
                self.assertIsNone(self.observe_claude_status_frame(rows[:1] + [status] + rows[2:]))

    def assert_bare_token_value_pending(self, value, width=CLAUDE_BARE_TOKEN_WIDTH):
        rows = claude_bare_token_rows(CLAUDE_BARE_TOKEN_EVENT, width)
        count = value + ' tokens'
        rows[1] = ' ' * (width - 2 - len(count)) + '\x1b[38;5;246m' + count + '\x1b[39m'
        self.assertIsNone(self.observe_claude_status_frame(rows))

    def test_claude_bare_token_unpadded_at_right_offset_is_pending(self):
        width = 80
        self.assert_bare_token_value_pending('1' * (width - 2 - len(' tokens')), width)

    def test_claude_bare_token_decimal_at_right_offset_is_pending(self):
        self.assert_bare_token_value_pending('12.3k')

    def test_claude_bare_token_zero_or_leading_zero_is_pending(self):
        for value in ('0', '0142307'):
            with self.subTest(value=value):
                self.assert_bare_token_value_pending(value)

    def test_claude_bare_token_unstyled_is_pending(self):
        rows = claude_bare_token_rows(CLAUDE_BARE_TOKEN_EVENT)
        rows[1] = re.sub(r'\x1b\[[0-9;]*m', '', rows[1])
        self.assertIsNone(self.observe_claude_status_frame(rows))

    def test_claude_bare_token_missing_opening_colour_is_pending(self):
        rows = claude_bare_token_rows(CLAUDE_BARE_TOKEN_EVENT)
        rows[1] = rows[1].replace('\x1b[38;5;246m', '')
        self.assertIsNone(self.observe_claude_status_frame(rows))

    def test_claude_bare_token_missing_closing_reset_is_pending(self):
        # tmux emits this reset on a real pane. This twin pins the pattern's
        # required bytes.
        rows = claude_bare_token_rows(CLAUDE_BARE_TOKEN_EVENT)
        rows[1] = rows[1].replace('\x1b[39m', '')
        self.assertIsNone(self.observe_claude_status_frame(rows))

    def test_claude_bare_token_other_colour_is_pending(self):
        rows = claude_bare_token_rows(CLAUDE_BARE_TOKEN_EVENT)
        rows[1] = rows[1].replace('246m', '153m')
        self.assertIsNone(self.observe_claude_status_frame(rows))

    def test_claude_bare_token_trailing_cell_is_pending(self):
        rows = claude_bare_token_rows(CLAUDE_BARE_TOKEN_EVENT)
        rows[1] = rows[1][1:] + '\u00a0'  # Keep the right offset.
        self.assertIsNone(self.observe_claude_status_frame(rows))

    def test_claude_bare_token_with_duration_status_suffix_is_pending(self):
        rows = claude_bare_token_rows(CLAUDE_BARE_TOKEN_EVENT)
        for suffix in ('·', ' · globalVersion: 2.1.322 · latestVersion: 2.1.332'):
            with self.subTest(suffix=suffix):
                status = rows[1][len(suffix):].replace('tokens', 'tokens' + suffix)
                self.assertIsNone(self.observe_claude_status_frame(rows[:1] + [status] + rows[2:]))

    def test_claude_bare_token_frame_changed_between_reads_is_pending(self):
        rows = claude_bare_token_rows(CLAUDE_BARE_TOKEN_EVENT)
        changes = (rows[0].replace(CLAUDE_BARE_TOKEN_EVENT, '0' * 32),
                   rows[1].replace('142307', '152307'), rows[2][:-1])
        for index, change in enumerate(changes):
            with self.subTest(row=index):
                styled = list(rows)
                styled[index] = change
                self.assertIsNone(self.observe_claude_status_frame(rows, styled=styled))

    def test_claude_bare_token_capture_error_is_pending(self):
        rows = claude_bare_token_rows(CLAUDE_BARE_TOKEN_EVENT)
        for error in (OSError('styled capture failed'), subprocess.TimeoutExpired('capture-pane', 1)):
            with self.subTest(error=type(error).__name__):
                self.assertIsNone(self.observe_claude_status_frame(rows, capture_error=error))

    def unrecognized_claude_footer(self, disposition='DONE'):
        self.actor('claude-hint-stay-duration' if disposition == 'STAY' else 'claude-hint-duration')
        pending = self.invoke()
        self.assertEqual(pending.returncode, 2, pending.stderr)
        path, state = self.state()
        self.assertIsNone(state['disposition'])
        config = self.directory / 'actor-home/.claude'
        transcript = config / 'projects/fixture' / (FIXTURE_SESSION + '.jsonl')
        transcript.parent.mkdir(parents=True)
        snapshot = {'schema_version': 1, 'session_id': FIXTURE_SESSION, 'transcript_path': str(transcript)}
        (config / 'session-state' / (FIXTURE_SESSION + '.status.json')).write_text(json.dumps(snapshot))
        reply = {'type': 'assistant', 'sessionId': FIXTURE_SESSION, 'isSidechain': False,
                 'uuid': str(uuid.uuid4()), 'message': {'id': 'fixture-message', 'role': 'assistant',
                 'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': 'RETIRE-' + disposition + '-' + state['id']}]}}
        transcript.write_text(json.dumps(reply) + '\n')
        return path, transcript, reply

    def test_attested_stay_publishes_without_exit(self):
        path, transcript, reply = self.unrecognized_claude_footer('STAY')
        result = self.invoke('--resume', str(path), '--attest-claude-footer')
        self.assertEqual(result.returncode, 2, result.stderr)
        state = self.state()[1]
        self.assertEqual(state['disposition'], 'STAY')
        self.assertNotIn('attested_claude_reply', state)
        self.assertNotIn('exit', state)
        ledger = [json.loads(line) for line in path.with_suffix('.jsonl').read_text().splitlines()]
        self.assertTrue(any(row.get('reply_uuid') == reply['uuid'] and row.get('disposition') == 'STAY'
                            for row in ledger))
        self.assertIn('handoff_receipt', state)
        (self.directory / 'later-exit').touch()
        marker = 'RETIRE-EXIT-' + state['id']
        self.wait_for(lambda: marker in self.command(*self.tmux, 'capture-pane', '-p', '-t', self.pane))
        # The unknown footer persists. Neither the screen alone nor the old
        # native STAY reply can authorize exit.
        self.assertEqual(self.invoke('--resume', str(path)).returncode, 2)
        args = ('--resume', str(path), '--attest-claude-footer')
        self.assertEqual(self.invoke(*args).returncode, 2)
        self.assertNotIn('exit', self.state()[1])
        message = dict(reply['message'], id='fresh-message', content=[{'type': 'text', 'text': marker}])
        transcript.write_text(json.dumps(dict(reply, message=message)) + '\n')
        self.assertIn('fresh Claude reply', self.invoke(*args).stderr)
        self.assertNotIn('exit', self.state()[1])
        later = dict(reply, uuid=str(uuid.uuid4()), message=message)
        transcript.write_text(json.dumps(reply) + '\n' + json.dumps(later) + '\n')
        result = self.invoke(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.state()[1]['attested_claude_reply'], later['uuid'])
        self.assertEqual(self.observed()['pastes'], 1)
        self.assertEqual(self.observed()['exit_enters'], 1)

    def test_attested_stay_rechecks_reply_before_publication(self):
        path, transcript, reply = self.unrecognized_claude_footer('STAY')
        before = "                data, content = self.validate_shard(shard)\n"
        changed = json.dumps(dict(reply, uuid=str(uuid.uuid4()))) + '\n'
        after = before + f"                Path({str(transcript)!r}).write_text({changed!r})\n"
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(self.instrument(before, after))}):
            result = self.invoke('--resume', str(path), '--attest-claude-footer')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('attested Claude reply changed', result.stderr)
        self.assertEqual(self.invoke('--resume', str(path)).returncode, 2)
        self.assertNotIn('handoff_receipt', self.state()[1])
        self.assertNotIn('exit', self.state()[1])

    def test_claude_footer_attestation_cannot_override_stay(self):
        path, _, reply = self.unrecognized_claude_footer('STAY')
        self.assertIn('RETIRE-STAY-', self.command(*self.tmux, 'capture-pane', '-p', '-t', self.pane))
        result = self.invoke('--resume', str(path), '--attest-claude-footer')
        self.assertEqual(result.returncode, 2, result.stderr)
        state = self.state()[1]
        self.assertNotIn('attested_claude_reply', state)
        self.assertNotIn('exit', state)
        state.update(disposition='STAY', attested_claude_reply=reply['uuid'])
        path.write_text(json.dumps(state))
        result = self.invoke('--resume', str(path))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('footer attestation requires an agent-authored DONE reply', result.stderr)
        self.assertFalse((self.directory / 'exit-order.json').exists())

    def test_attested_claude_footer_finishes_same_event_once(self):
        path, transcript, reply = self.unrecognized_claude_footer()
        # Structural projection of a disposable Claude Code transcript. All
        # IDs and message content are generated fixture values.
        attachment_uuid = str(uuid.uuid4())
        context = {'type': 'attachment', 'uuid': str(uuid.uuid4()), 'isSidechain': False}
        thinking = dict(reply, uuid=str(uuid.uuid4()), parentUuid=context['uuid'],
                        message=dict(reply['message'], content=[{'type': 'thinking'}]))
        reply['parentUuid'] = thinking['uuid']
        metadata = (
            {'type': 'attachment', 'uuid': attachment_uuid, 'parentUuid': reply['uuid'],
             'isSidechain': False, 'attachment': {'type': 'prompt_snapshot'}},
            {'type': 'last-prompt', 'leafUuid': attachment_uuid},
            {'type': 'session-owner'}, {'type': 'atis-latch'}, {'type': 'api-request-route'}, {'type': 'cost-state'},
        )
        rows = [context, {'type': 'last-prompt', 'leafUuid': context['uuid']},
                {'type': 'api-request-blob'}, {'type': 'data-flow-records'}, thinking, reply, *metadata]
        transcript.write_text(''.join(json.dumps(dict(row, sessionId=FIXTURE_SESSION)) + '\n' for row in rows))
        result = self.invoke('--resume', str(path), '--attest-claude-footer')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.state()[1]['attested_claude_reply'], reply['uuid'])
        self.assertEqual(self.observed()['pastes'], 1)
        self.assertEqual(self.observed()['exit_enters'], 1)
        self.assertEqual(self.state()[1]['status'], 'retired')
        self.assertEqual(self.invoke('--resume', str(path), '--attest-claude-footer').returncode, 2)
        self.assertEqual(self.observed()['exit_enters'], 1)

    def test_attested_claude_footer_refuses_same_pane_with_another_session(self):
        path, _, _ = self.unrecognized_claude_footer()
        pointer = next((self.directory / 'actor-home/.claude/session-state').glob('current.*'))
        _, start, boot = pointer.read_text().split()
        pointer.write_text(f'{OTHER_FIXTURE_SESSION} {start} {boot}\n')
        result = self.invoke('--retire', '--resume', str(path), '--attest-claude-footer')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('pinned native session changed before offer', result.stderr)
        self.assertNotIn('exit', self.state()[1])
        self.assertEqual(self.observed().get('exit_enters', 0), 0)

    def test_attested_claude_footer_rechecks_reply_before_exit(self):
        path, transcript, reply = self.unrecognized_claude_footer()
        before = "            self.verify_exit_pty_hold()\n            if self.state.get('attested_claude_reply'):"
        after = ("            Path(" + repr(str(transcript)) + ").write_text('{}\\n')\n" + before)
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(self.instrument(before, after))}):
            result = self.invoke('--resume', str(path), '--attest-claude-footer')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertTrue(self.state()[1].get('handoff_receipt'))
        self.assertNotIn('exit', self.state()[1])
        self.assertEqual(self.observed().get('exit_enters', 0), 0)

    def test_attested_claude_footer_requires_current_bound_final_reply(self):
        path, transcript, reply = self.unrecognized_claude_footer()
        for change in ({'type': 'user'}, {'sessionId': OTHER_FIXTURE_SESSION}, {'type': 'unknown'},
                       {'type': 'last-prompt', 'leafUuid': str(uuid.uuid4())},
                       {'uuid': 'malformed'},
                       {'message': dict(reply['message'], stop_reason='tool_use')},
                       {'message': {key: value for key, value in reply['message'].items() if key != 'id'}},
                       {'message': dict(reply['message'], content=[{'type': 'text', 'text': 'stay'}])}):
            with self.subTest(change=change):
                transcript.write_text(json.dumps(reply) + '\n' + json.dumps(dict(reply, **change)) + '\n')
                result = self.invoke('--resume', str(path), '--attest-claude-footer')
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn('current Claude turn lacks the exact final retirement reply', result.stderr)
                self.assertNotIn('exit', self.state()[1])
        self.assertEqual(self.observed()['pastes'], 1)
        self.assertEqual(self.observed().get('exit_enters', 0), 0)

    def test_attested_claude_footer_refuses_sidechain_reply(self):
        path, transcript, reply = self.unrecognized_claude_footer()
        transcript.write_text(json.dumps(dict(reply, isSidechain=True, uuid=str(uuid.uuid4()))) + '\n')
        result = self.invoke('--resume', str(path), '--attest-claude-footer')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('current Claude turn lacks the exact final retirement reply', result.stderr)
        self.assertNotIn('exit', self.state()[1])

    def test_attested_claude_footer_refuses_additional_visible_block(self):
        path, transcript, reply = self.unrecognized_claude_footer()
        previous = dict(reply, uuid=str(uuid.uuid4()),
                        message=dict(reply['message'], content=[{'type': 'text', 'text': 'extra'}]))
        for intervening in ([], [{'type': 'cost-state', 'sessionId': FIXTURE_SESSION}]):
            with self.subTest(intervening=intervening):
                transcript.write_text(''.join(json.dumps(row) + '\n' for row in [previous, *intervening, reply]))
                result = self.invoke('--resume', str(path), '--attest-claude-footer')
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn('Claude final message contains additional non-thinking blocks', result.stderr)
                self.assertNotIn('exit', self.state()[1])

    def test_attested_claude_footer_leaves_missing_shard_unattested(self):
        path, _, _ = self.unrecognized_claude_footer()
        shard = path.with_suffix('.shard')
        original = shard.read_bytes()
        shard.unlink()
        result = self.invoke('--resume', str(path), '--attest-claude-footer')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('footer attestation requires the original agent-authored shard', result.stderr)
        _, pending = self.state()
        self.assertIsNone(pending['disposition'])
        self.assertNotIn('attested_claude_reply', pending)
        self.assertNotIn('handoff_receipt', pending)
        self.assertNotIn('exit', pending)
        shard.write_bytes(original)
        recovered = self.invoke('--resume', str(path), '--attest-claude-footer')
        self.assertEqual(recovered.returncode, 0, recovered.stderr)

    def test_attested_claude_footer_requires_transcript_under_pinned_projects(self):
        path, transcript, _ = self.unrecognized_claude_footer()
        snapshot = transcript.parents[2] / 'session-state' / (FIXTURE_SESSION + '.status.json')
        outside = self.directory / 'other-projects' / 'fixture' / transcript.name
        outside.parent.mkdir(parents=True)
        outside.write_bytes(transcript.read_bytes())
        data = json.loads(snapshot.read_text())
        for candidate in (outside, transcript.with_name('wrong.jsonl')):
            snapshot.write_text(json.dumps(dict(data, transcript_path=str(candidate))))
            result = self.invoke('--resume', str(path), '--attest-claude-footer')
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn('Claude transcript outside pinned project history', result.stderr)
            self.assertNotIn('exit', self.state()[1])

    def test_attested_claude_footer_refuses_unknown_offer_input(self):
        path, _, _ = self.unrecognized_claude_footer()
        _, state = self.state()
        state['offer'].update(status='ambiguous', enters=0)
        path.write_text(json.dumps(state))
        result = self.invoke('--resume', str(path), '--attest-claude-footer')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('ambiguous offer lacks pinned positive input evidence', result.stderr)
        self.assertNotIn('exit', self.state()[1])

    def test_attested_claude_footer_rechecks_before_publication(self):
        path, transcript, _ = self.unrecognized_claude_footer()
        before = "                data, content = self.validate_shard(shard)\n"
        after = before + ("                Path(" + repr(str(transcript)) + ").write_text('{}\\n')\n")
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(self.instrument(before, after))}):
            result = self.invoke('--resume', str(path), '--attest-claude-footer')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertNotIn('handoff_receipt', self.state()[1])
        self.assertNotIn('exit', self.state()[1])

    def test_attested_claude_footer_refuses_cached_completion(self):
        path, _, _ = self.unrecognized_claude_footer()
        _, state = self.state()
        recorded = {'disposition': 'DONE'}
        handoff = {'handoff_receipt': 'receipts/' + state['id'] + '.json',
                   'shard': 'waiting/fixture.md', 'shard_hash': '0' * 40}
        for evidence in (recorded, handoff):
            path.write_text(json.dumps(dict(state, **evidence)))
            result = self.invoke('--resume', str(path), '--attest-claude-footer')
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn('footer attestation requires the original live Claude offer before exit', result.stderr)
            self.assertNotIn('exit', self.state()[1])

    def assert_attested_exit_guard(self, check):
        path, transcript, _ = self.unrecognized_claude_footer()
        # Interpose immediately around the real transport's guard invocation.
        # Before the chosen input boundary, supersede the Claude reply.
        wrapper = Path(self.env['RETIRE_SPAWN_SKILL']) / 'scripts/tmux-message.sh'
        original = wrapper.with_name('timing-wrapper')
        wrapper.rename(original)
        verifier = wrapper.with_name('verifier')
        count = wrapper.with_name('guard-count')
        entry = Path(os.environ.get('RETIRE_TEST_SCRIPT', str(HERE / 'retire.sh')))
        verifier.write_text(
            '#!/usr/bin/env python3\nimport os,sys\nfrom pathlib import Path\n'
            f'count=Path({str(count)!r})\n'
            'n=int(count.read_text())+1 if count.exists() else 1\n'
            'count.write_text(str(n))\n'
            f'if n == {check}: Path({str(transcript)!r}).write_text("{{}}\\n")\n'
            f'os.execv({str(entry)!r}, [{str(entry)!r}, sys.argv[1]])\n')
        verifier.chmod(0o700)
        wrapper.write_text(
            '#!/usr/bin/env python3\nimport os,sys\nargs=sys.argv[1:]\n'
            'if "--literal-exit-guard" in args:\n'
            f'    args[args.index("--literal-exit-guard")+1]={str(verifier)!r}\n'
            f'os.execv({str(original)!r}, [{str(original)!r}, *args])\n')
        wrapper.chmod(0o700)
        result = self.invoke('--resume', str(path), '--attest-claude-footer')
        self.assertEqual(result.returncode, 2, result.stderr)
        attempt = self.state()[1]['exit']
        self.assertEqual(attempt['reason'], 'literal-exit-guard-refused')
        self.assertEqual(attempt['input_attempted'], check == 2)
        self.assertEqual(attempt['status'], 'ambiguous' if check == 2 else 'deferred')
        self.assertEqual(attempt['enters'], 0)
        self.assertEqual(self.observed().get('exit_enters', 0), 0)

    def test_attested_claude_footer_guard_before_typing(self):
        self.assert_attested_exit_guard(1)

    def test_attested_claude_footer_guard_before_enter(self):
        self.assert_attested_exit_guard(2)

    def test_stuck_ambiguous_claude_hint_transaction_recovers_with_plain_resume(self):
        self.assert_stuck_ambiguous_claude_status_recovers_with_plain_resume('claude-hint-ambiguous')

    def test_stuck_ambiguous_claude_bare_token_transaction_recovers_with_plain_resume(self):
        self.assert_stuck_ambiguous_claude_status_recovers_with_plain_resume('claude-bare-token-ambiguous')

    def assert_stuck_ambiguous_claude_status_recovers_with_plain_resume(self, mode):
        # The agent writes its shard after a positively attempted offer.
        # Simulate a pre-fix resume that didn't recognize the final footer.
        self.actor(mode)
        self.assertEqual(self.invoke().returncode, 2)
        path, state = self.state()
        self.assertEqual(state['offer']['status'], 'ambiguous')
        self.assertTrue(path.with_suffix('.shard').is_file())
        # Both public readers sample the real fixture pane before plain resume.
        shared = load_shared_observation()
        rows, prompt, _ = shared.read_response_frame(self.pane, state['socket'])
        self.assertIsNotNone(prompt)
        self.assertEqual(rows, shared.read_response_rows(self.pane, state['socket']))
        self.assertIn('● RETIRE-DONE-' + state['id'], rows)
        prefix = self.instrument('        if tail and not (codex_footer or claude_footer or claude_status):',
                                 '        if tail and not (codex_footer or claude_footer):')
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(prefix)}):
            stuck = self.invoke('--resume', str(path))
        self.assertEqual(stuck.returncode, 2, stuck.stderr)
        self.assertIn('DONE not observed', stuck.stderr)
        state = self.state()[1]
        self.assertIsNone(state['disposition'])
        self.assertNotIn('handoff_receipt', state)
        resumed = self.invoke('--resume', str(path))
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        state = self.state()[1]
        self.assertEqual(state['offer']['status'], 'ambiguous')
        self.assertEqual(state['disposition'], 'DONE')
        self.assertTrue(state.get('handoff_receipt'))
        self.assertEqual(self.observed()['pastes'], 1)  # Never resent.
        self.assertEqual(self.observed()['exit_enters'], 1)
        self.assertEqual(json.loads(self.git('show', 'origin/master:' + state['shard']))['event'], state['id'])
        ledger = [json.loads(line) for line in path.with_suffix('.jsonl').read_text().splitlines()]
        self.assertTrue(any(row['action'] == 'ambiguous-offer-completion-observed'
                            and row['disposition'] == 'DONE' for row in ledger))

    def test_codex_marker_suffix_is_not_completion(self):
        self.assert_completion_block_pending('done-suffix')

    def test_claude_marker_suffix_is_not_completion(self):
        self.assert_completion_block_pending('claude-suffix')

    def test_codex_later_assistant_invalidates_marker(self):
        self.assert_completion_block_pending('done-later-assistant')

    def test_claude_later_assistant_invalidates_marker(self):
        self.assert_completion_block_pending('claude-later-assistant')

    def test_decline_suffix_is_not_disposition(self):
        self.assert_completion_block_pending('decline-suffix')

    def legacy_index(self):
        waiting = self.repo / 'waiting'
        waiting.mkdir(exist_ok=True)
        index = waiting / 'INDEX.md'
        text = '# Steward record\n\n| Legacy session | Anthropic | Utility | Waiting on the operator |\n'
        index.write_text(text)
        self.git('add', '--', 'waiting/INDEX.md')
        self.git('commit', '-m', 'legacy steward index')
        self.git('push')
        return index, text

    def test_index_preflight_failure_preserves_legacy_then_resumes(self):
        index, original = self.legacy_index()
        self.actor()
        before = '        result = run(command)\n'
        after = ('        if index and self.state.get("shard") and not self.args.resume:\n'
                 '            raise Stop("fixture-publication-precondition-failure")\n' + before)
        entry = self.instrument(before, after)
        with patch.dict(os.environ, {'RETIRE_TEST_SCRIPT': str(entry)}):
            result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('fixture-publication-precondition-failure', result.stderr)
        self.assertEqual(index.read_text(), original)
        path, state = self.state()
        self.assertEqual(state['disposition'], 'DONE')
        result = self.invoke('--resume', str(path))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(index.read_text().startswith(original))
        self.assertIn('Steward record', self.git('show', 'origin/master:waiting/INDEX.md'))

    def test_own_legacy_index_write_recovers_after_commit_hook_failure(self):
        index, original = self.legacy_index()
        self.actor('commit-reject')
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('private publication failed', result.stderr)
        self.assertEqual(index.read_text(), original)
        self.assertEqual(self.git('show', 'origin/master:waiting/INDEX.md'), original.strip())
        path, state = self.state()
        (self.repo / '.git' / 'hooks' / 'pre-commit').unlink()
        result = self.invoke('--resume', str(path))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(index.read_text(), original)
        self.assertIn('<!-- retire-agent:begin -->', self.git('show', 'origin/master:waiting/INDEX.md'))

    def test_foreign_json_metadata_is_not_claimed(self):
        index, original = self.legacy_index()
        files = {'list.md': '[]', 'foreign.md': '{"event":"foreign-owner","harness":[]}',
                 'unclaimed.md': json.dumps({'event': 'e' * 32, 'harness': []})}
        for name, content in files.items():
            (index.parent / name).write_text(content)
        other_receipt = self.repo / 'receipts' / ('e' * 32 + '.json')
        other_receipt.parent.mkdir(exist_ok=True)
        other_bytes = json.dumps({'event': 'e' * 32, 'status': 'pending-exit', 'shard': 'waiting/another-owner.md'})
        other_receipt.write_text(other_bytes)
        self.git('add', 'waiting', 'receipts')
        self.git('commit', '-m', 'foreign remote records')
        self.git('push')
        self.actor()
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(index.read_text().startswith(original))
        self.assertEqual(other_receipt.read_text(), other_bytes)
        for name, content in files.items():
            self.assertEqual((index.parent / name).read_text(), content)
            self.assertNotIn('[' + name + ']', self.git('show', 'origin/master:waiting/INDEX.md'))

    def test_locally_deleted_index_is_not_recreated_in_shared_checkout(self):
        index, original = self.legacy_index()
        index.unlink()
        self.actor()
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(index.exists())
        remote_index = self.git('show', 'origin/master:waiting/INDEX.md')
        self.assertTrue(remote_index.startswith(original))
        self.assertIn('retire-agent:begin', remote_index)
        self.assertTrue((self.directory / 'exit-order.json').exists())

    def test_padded_final_marker_completes(self):
        self.actor('padded-marker')
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.state()[1]['disposition'], 'DONE')
        self.assertTrue(json.loads((self.directory / 'exit-order.json').read_text())['receipt_before_exit'])

    def test_wrong_blob_receipt_never_self_heals(self):
        self.actor('hold')
        self.invoke('--retire')
        path, state = self.state()
        editor = self.remote_editor()
        canonical = editor / state['shard']
        verified = canonical.read_bytes()
        canonical.write_text('different shard bytes')
        self.editor_git(editor, 'add', '--', state['shard'])
        self.editor_git(editor, 'commit', '-m', 'fixture different shard snapshot')
        wrong_commit = self.editor_git(editor, 'rev-parse', 'HEAD')
        canonical.write_bytes(verified)
        receipt = self.staged(state, state['handoff_receipt'])
        data = json.loads(receipt.read_text())
        data['commit'] = wrong_commit
        receipt.write_text(json.dumps(data))
        (editor / state['handoff_receipt']).write_text(json.dumps(data))
        self.editor_git(editor, 'add', '--', state['shard'], state['handoff_receipt'])
        self.editor_git(editor, 'commit', '-m', 'fixture restored shard with wrong receipt')
        self.editor_git(editor, 'push', 'origin', 'HEAD:master')
        self.git('fetch', 'origin', 'master')
        (self.directory / 'human-independent-exit').touch()
        self.wait_for(lambda: not Path('/proc/' + str(state['identity']['process']['pid'])).exists())
        tampered = self.git('show', 'origin/master:' + state['handoff_receipt'])
        for _ in range(2):
            result = self.invoke('--retire', '--resume', str(path))
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn('private receipt commit contains different shard bytes', result.stderr)
            self.assertFalse((self.directory / 'spawn.json').exists())
            self.assertEqual(self.git('show', 'origin/master:' + state['handoff_receipt']), tampered)
            self.assertEqual(receipt.read_text(), json.dumps(data))

    def test_corrupt_other_receipt_preserves_generated_index(self):
        waiting = self.repo / 'waiting'
        waiting.mkdir()
        event = 'e' * 32
        shard = waiting / 'other.md'
        shard.write_text(json.dumps({'event': event, 'session_id': 'other-session', 'harness': 'claude', 'role': 'Utility'}))
        receipt = self.repo / 'receipts' / (event + '.json')
        receipt.parent.mkdir()
        receipt.write_text(json.dumps({'event': event, 'shard': 'waiting/other.md', 'status': 'pending-exit'}))
        self.git('add', '--', 'waiting', 'receipts')
        self.git('commit', '-m', 'fixture other owned record')
        self.git('push')
        self.actor('hold')
        self.invoke('--retire')
        path, state = self.state()
        remote_index = self.git('show', 'origin/master:waiting/INDEX.md')
        self.assertIn('[other.md]', remote_index)
        (self.directory / 'human-independent-exit').touch()
        self.wait_for(lambda: not Path('/proc/' + str(state['identity']['process']['pid'])).exists())
        editor = self.remote_editor()
        remote_receipt = editor / 'receipts' / (event + '.json')
        for malformed in ('not JSON', '[]', json.dumps({'status': 'retired'}), json.dumps({'event': [], 'status': 'retired'}), json.dumps({'event': 'f' * 32, 'status': 'retired', 'shard': 'waiting/other.md'})):
            remote_receipt.write_text(malformed)
            self.editor_git(editor, 'add', 'receipts/' + event + '.json')
            self.editor_git(editor, 'commit', '-m', 'malformed other receipt')
            self.editor_git(editor, 'push', 'origin', 'HEAD:master')
            for _ in range(2):
                result = self.invoke('--retire', '--resume', str(path))
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn('malformed retirement receipt', result.stderr)
                self.assertEqual(remote_receipt.read_text(), malformed)
                self.git('fetch', 'origin', 'master')
                self.assertEqual(self.git('show', 'origin/master:waiting/INDEX.md'), remote_index)
                self.assertFalse((self.directory / 'spawn.json').exists())


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--terminal':
        terminal(sys.argv[2], sys.argv[3])
    else:
        unittest.main()

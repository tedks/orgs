"""Run both CLI ends with separate homes and simulated SSH and tmux."""
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

CLI = Path(__file__).resolve().parent / "scripts/transfer"

# Exercise the real receiver and native readers. A dummy pane owns the
# fixture rollout and writes the same PID-bound pointer as the Claude hook.
SSH = r"""
import os, sys, subprocess
from pathlib import Path
assert sys.argv[-3:] == ['--', 'server', '~/.bin/transfer --receive']
assert '-oStrictHostKeyChecking=yes' in sys.argv
data = sys.stdin.buffer.read()
target = Path(os.environ['TARGET'])
assert b'not-for-transfer' not in data
assert (b'example message' in data) == (b'"action":"move"' in data)
if b'"action":"move"' in data and os.getenv('DAMAGE'):
    data = data.replace(b'example message', b'example messagE')
env = dict(os.environ, HOME=str(target))
result = subprocess.run([sys.executable, env['CLI'], '--receive'], input=data,
    stdout=subprocess.PIPE, env=env)
if os.getenv('LOST') and b'"action":"move"' in data:
    sys.exit(1)
sys.stdout.buffer.write(result.stdout)
sys.exit(result.returncode)
"""

TMUX = r"""
import json, os, sys, subprocess
from pathlib import Path
home = Path.home()
op, *args = sys.argv[1:]
log = home/'launches'
if op == 'has-session':
    sys.exit(0 if log.exists() else 1)
if op == 'display-message':
    print((home/args[args.index('-t')+1]).read_text())
    sys.exit()
assert op in ('new-session','new-window')
name = args[args.index('-n')+1]
pos = args.index('-c')
cwd, program, *cmd = args[pos+1:]
with log.open('a') as out:
    print(json.dumps([name,Path(program).name,*cmd]),file=out)
pane = '%' + str(len(log.read_text().splitlines()))
p = subprocess.Popen([program,*cmd],cwd=cwd,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
(home/pane).write_text(str(p.pid))
print('$1',pane)
"""

HARNESS = r"""
import os, sys, time
from pathlib import Path
home = Path.home()
sid = sys.argv[-1]
if sys.argv[1] == 'resume':
    handle = next((home/'.codex/sessions').glob('*/*/*/*'+sid+'.jsonl')).open('ab')
else:
    assert sys.argv[1] == '--resume'
    if os.getenv('WRONG'):
        sid = '11111111-1111-4111-8111-111111111111'
    path = home/'.claude/session-state'
    path.mkdir(parents=True,exist_ok=True)
    start = Path('/proc/self/stat').read_text().rsplit(')',1)[1].split()[19]
    boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    (path/f'current.{os.getpid()}').write_text(f'{sid} {start} {boot}')
for _ in range(250):
    if not home.exists():
        break
    time.sleep(.02)
"""


class Transfer(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.source = self.root / "src"
        self.target = self.root / "dst"
        self.cwd = self.root / "example project"
        self.cwd.mkdir()
        self.target.mkdir()
        self.a, self.b = str(uuid.uuid4()), str(uuid.uuid4())
        self.codex = Path(f".codex/sessions/2026/01/01/rollout-2026-01-01T01-01-01-{self.a}.jsonl")
        self.claude = Path(f".claude/projects/-example/{self.b}.jsonl")
        self.write(self.codex, [
            dict(type="session_meta", ordinal=0, payload=dict(id=self.a, cwd=str(self.cwd),
                 history_mode="paginated", source="cli")),
            dict(type="response_item", ordinal=1, payload=dict(type="message", text="example message"))])
        self.write(self.claude, [dict(type="user", sessionId=self.b, cwd=str(self.cwd),
                                      message={"content": "example message"})])
        (self.source / ".codex/auth.json").write_text("not-for-transfer")
        self.roster = self.root / "roster"
        self.roster.write_text(json.dumps({"lead": ["codex", self.a], "app": ["claude", self.b]}))
        self.env = dict(PATH=f"{self.root}:{os.environ['PATH']}", HOME=str(self.source),
                        CLI=str(CLI), TARGET=str(self.target), PYTHONDONTWRITEBYTECODE="1")
        for name, code in (("ssh", SSH), ("byobu-tmux", TMUX), ("codex", HARNESS), ("claude", HARNESS)):
            path = self.root / name
            path.write_text(f"#!{sys.executable}\n" + code)
            path.chmod(0o700)

    def write(self, path, rows):
        (self.source / path).parent.mkdir(parents=True, exist_ok=True)
        (self.source / path).write_text("".join(json.dumps(row) + "\n" for row in rows))

    def call(self, *args, success=False, **env):
        result = subprocess.run([sys.executable, CLI, "server", *args], env={**self.env, **env},
                                text=True, capture_output=True, timeout=20)
        self.assertEqual(result.returncode == 0, success, result)
        self.assertNotIn("example message", result.stdout + result.stderr)
        return result.stdout

    def move(self, **kw):
        return self.call("--org", self.roster, "--move", "--stopped", **kw)

    def test_mixed_and_retry(self):
        self.call("--org", self.roster, success=True)
        self.assertEqual(list(self.target.iterdir()), [])
        output = self.move(success=True)
        for path in (self.codex, self.claude):
            self.assertEqual((self.target / path).read_bytes(), (self.source / path).read_bytes())
            self.assertEqual((self.target / path).stat().st_mode & 0o777, 0o600)
        self.assertFalse((self.target / ".codex/auth.json").exists())
        self.assertEqual(output.count("verified"), 2)
        self.move()
        self.assertEqual([json.loads(x) for x in (self.target / "launches").read_text().splitlines()],
                         [["lead", "codex", "resume", "--no-daemon", "--no-alt-screen", self.a],
                          ["app", "claude", "--resume", self.b]])

    def test_single(self):
        self.call("--codex", self.a, "--move", "--stopped", success=True)
        self.assertFalse((self.target / self.claude).exists())

    def test_bad_input(self):
        self.call("--codex", self.a, "--move")
        self.call("--claude", "../../file")
        self.call("--codex", self.a, "--name", "x;pwd")
        self.roster.write_text('{"a": [], "a": ["claude", "' + self.b + '"]}')
        self.move()
        path = self.source / self.codex
        path.write_text(path.read_text().replace('"ordinal": 1', '"ordinal": 3'))
        self.call("--codex", self.a)
        self.assertFalse((self.target / "launches").exists())

    def test_conflicting_claude_records(self):
        message = dict(type="user", sessionId=self.b, cwd=str(self.cwd),
                       message={"content": "example message"})
        for row in [dict(type="system", sessionId=self.a),
                    dict(type="system", cwd=str(self.root)),
                    dict(message, cwd=str(self.root))]:
            with self.subTest(row=row):
                self.write(self.claude, [message, row])
                self.call("--claude", self.b)
        self.assertFalse((self.target / "launches").exists())

    def test_corrupt_stream(self):
        self.move(DAMAGE="1")
        self.assertFalse((self.target / self.codex).exists())
        self.assertFalse((self.target / "launches").exists())

    def test_conflict(self):
        path = self.target / self.claude
        path.parent.mkdir(parents=True)
        path.write_text("keep")
        self.move()
        self.assertEqual(path.read_text(), "keep")
        self.assertFalse((self.target / self.codex).exists())

    def test_symlink(self):
        (self.target / ".codex").symlink_to(self.root)
        self.move()
        self.assertFalse((self.root / "sessions").exists())

    def test_unverified(self):
        self.assertNotIn("verified", self.move(WRONG="1"))
        self.assertTrue((self.target / "launches").exists())

    def test_interrupted(self):
        self.assertNotIn("verified", self.move(LOST="1"))
        self.assertTrue((self.source / self.codex).exists())
        self.assertTrue((self.target / "launches").exists())

    def test_workspace(self):
        tool = runpy.run_path(str(CLI))
        check = tool["workspace"]
        (self.cwd / ".git").mkdir()
        with patch("subprocess.check_output", side_effect=[b"abc", b"topic", b"false", b"?? draft"]):
            with self.assertRaisesRegex(ValueError, "dirty"):
                check(str(self.cwd))
        with self.assertRaisesRegex(ValueError, "workspace"):
            check(str(self.root / "missing"))


if __name__ == "__main__":
    unittest.main()

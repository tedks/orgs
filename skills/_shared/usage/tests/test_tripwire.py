#!/usr/bin/env python3
"""Tests for token-tripwire. Run: python3 skills/_shared/usage/tests/test_tripwire.py

Thresholds are pinned at both sides of every boundary so that
mutate_tripwire.py can prove each comparison is load-bearing.
"""
import contextlib
import io
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from datetime import timedelta
from unittest import mock
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
import token_usage as tu
import tripwire as tw
from test_token_usage import DAY_END, FIXTURE_OPEN, FIXTURE_HOUR_END, FIXTURE_SESSION, Env, materialise

T0 = tu.parse_ts("2026-10-15T12:00:00Z")
FAKE_SENDER = """#!/bin/sh
# argv: send PANE --backoff --max-wait N MSG
printf '%s\\t%s\\n' "$2" "$6" >> "$FAKE_LOG"
mode=$(cat "$FAKE_MODE" 2>/dev/null || echo delivered)
no_input='"paste_attempted":false,"input_attempted":false'
case "$mode" in
  delivered) echo "{\\"status\\":\\"delivered\\",\\"receipt\\":\\"submitted\\",\\"pane\\":\\"$2\\"}" ;;
  queued) echo "{\\"status\\":\\"delivered\\",\\"receipt\\":\\"queued\\",\\"pane\\":\\"$2\\"}" ;;
  deferred) echo "{\\"status\\":\\"deferred\\",$no_input,\\"pending_file\\":\\"$FAKE_PENDING\\"}" >&2; exit 2 ;;
  deferred-pasted) echo '{"status":"deferred","paste_attempted":true,"input_attempted":false}' >&2; exit 2 ;;
  deferred-typed) echo '{"status":"deferred","paste_attempted":false,"input_attempted":true}' >&2; exit 2 ;;
  deferred-bare) echo '{"status":"deferred"}' >&2; exit 2 ;;
  deferred-receipt) echo "{\\"status\\":\\"deferred\\",$no_input,\\"receipt\\":\\"submitted\\"}" >&2; exit 2 ;;
  deferred-cleared) echo "{\\"status\\":\\"deferred\\",$no_input,\\"clear_attempted\\":true}" >&2; exit 2 ;;
  deferred-otherpane) echo "{\\"status\\":\\"deferred\\",$no_input,\\"pane\\":\\"%999\\"}" >&2; exit 2 ;;
  command) echo "{\\"status\\":\\"delivered\\",\\"receipt\\":\\"command\\",\\"pane\\":\\"$2\\"}" ;;
  unknown) echo "{\\"status\\":\\"delivered\\",\\"receipt\\":\\"unknown\\",\\"pane\\":\\"$2\\"}" ;;
  nondict) echo '[1]' ;;
  wrongpane) echo '{"status":"delivered","receipt":"submitted","pane":"%999"}' ;;
  *) echo garbage; exit 1 ;;
esac
"""


def U(name):
    """A stable UUID-shaped session id for a test name: the tripwire only
    alerts on UUID-shaped ids (Claude session ids, Codex thread ids)."""
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, name))


def setUpModule():
    # Use the post-2007 New York clock rules even without a system zone database.
    os.environ["TZ"] = "EST5EDT,M3.2.0,M11.1.0"
    time.tzset()


class TripEnv(Env):
    def __init__(self, extra=""):
        super().__init__()
        self.sender = os.path.join(self.root, "fake-sender")
        with open(self.sender, "w") as stream:
            stream.write(FAKE_SENDER)
        os.chmod(self.sender, stat.S_IRWXU)
        self.sent_log = os.path.join(self.root, "sent.log")
        self.mode = os.path.join(self.root, "mode")
        os.environ["FAKE_LOG"], os.environ["FAKE_MODE"] = self.sent_log, self.mode
        self.pending = os.path.join(self.root, "tmux-message-fake", "message")
        os.environ["FAKE_PENDING"] = self.pending
        # The search-guard log defaults to $XDG_STATE_HOME/search-guard/log: keep
        # every test off the operator's real one.
        os.environ["XDG_STATE_HOME"] = os.path.join(self.root, "xdg-state")
        self.sg_log = os.path.join(os.environ["XDG_STATE_HOME"], "search-guard", "log")
        with open(self.config, "a") as stream:
            stream.write(f'''[tripwire]
sender = "{self.sender}"
interface_pane = "%321"
[tripwire.projects.demo]
pane = "%700"
''' + extra)
        self.cfg = tu.load_config(self.config)
        self.store = tu.Store(self.cfg)
        self.store.ensure()
        self.panes = {}

    def set_mode(self, mode):
        with open(self.mode, "w") as stream:
            stream.write(mode)

    def sent(self):
        try:
            with open(self.sent_log) as stream:
                return [line.rstrip("\n").split("\t", 1) for line in stream]
        except FileNotFoundError:
            return []

    def turns(self, sid, start, minutes, per_10min, ctx=1000, cached=None, provider="openai", project="demo",
               model="gpt-6-sol", pane="%700"):
        """Evenly spaced turns from start for `minutes`, per_10min per bucket."""
        recs = []
        spacing = 600.0 / per_10min
        for i in range(int(minutes / 10 * per_10min)):
            ts = start + timedelta(seconds=spacing * (i + 0.5))
            recs.append({"k": f"t:{sid}:{tu.iso(ts)}:{i}", "ts": tu.iso(ts), "p": provider, "sid": sid,
                         "model": model, "cwd": f"{self.home}/Projects/{project}/wt", "n": 1,
                         "cached": ctx if cached is None else cached, "unc": 0, "cw": 0, "out": 1,
                         "ctx": ctx})
        self.store.append(recs)
        self.panes[sid] = pane

    def refuse(self, session, ts, root="/home/u", tool="find", cwd="demo", pane="%5", harness="claude",
               decision="refused", argv=None, log=None, **extra):
        """Append one search-guard log line (the log_event() shape). cwd is a
        project name under this env's projects_root, or None / a full path."""
        if cwd is not None and not cwd.startswith("/"):
            cwd = f"{self.home}/Projects/{cwd}/wt"
        rec = {"ts": ts if isinstance(ts, str) else tu.iso(ts).replace(".000Z", "Z"), "host": "h",
               "source": "wrapper", "decision": decision, "cwd": cwd, "tool": tool, "root": root,
               "argv": argv or [tool, root], "pane": pane, "session": session, "harness": harness}
        rec.update(extra)
        self.write_log([json.dumps(rec)], log)

    def write_log(self, lines, log=None):
        path = log or self.sg_log
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as stream:
            stream.write("".join(line + "\n" for line in lines))

    def tick(self, now, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            tw.tick(self.cfg, now, panes=kw.pop("panes", self.panes), **kw)
        return out.getvalue()

    def state(self):
        return tw.load_state(os.path.join(self.store.dir, "tripwire.json"))

    def conds(self, now, sid):
        return tw.evaluate(self.cfg, now, self.store)[sid]["conds"]


class Thresholds(unittest.TestCase):
    """Each condition one unit either side of its threshold and its recovery line."""

    def setUp(self):
        self.env = TripEnv()

    def tearDown(self):
        self.env.close()

    def test_turns_boundary(self):
        self.env.turns("a", T0 - timedelta(minutes=60), 60, 50)  # exactly 300 in the hour
        self.env.turns("b", T0 - timedelta(minutes=60), 60, 50)
        self.env.store.append([{"k": "extra", "ts": tu.iso(T0 - timedelta(minutes=1)), "p": "openai", "sid": "b",
                                     "model": "m", "cwd": "", "n": 1, "cached": 0, "unc": 0, "cw": 0,
                                     "out": 0, "ctx": 0}])
        self.assertEqual(self.env.conds(T0, "a")["turns"][:2], (False, False))
        self.assertEqual(self.env.conds(T0, "b")["turns"][0], True)

    def test_turns_recovery_line(self):
        self.env.turns("a", T0 - timedelta(minutes=60), 60, 40)  # 240 = 0.8 x 300
        self.env.turns("b", T0 - timedelta(minutes=60), 60, 41)  # 246
        self.assertEqual(self.env.conds(T0, "a")["turns"][:2], (False, True))
        self.assertEqual(self.env.conds(T0, "b")["turns"][:2], (False, False))

    def test_cached_boundary(self):
        # 60 turns x 1,000,000 cached = exactly 60M
        self.env.turns("a", T0 - timedelta(minutes=60), 60, 10, cached=1_000_000)
        self.env.turns("b", T0 - timedelta(minutes=60), 60, 10, cached=1_000_000)
        self.env.store.append([{"k": "extra", "ts": tu.iso(T0 - timedelta(minutes=1)), "p": "openai", "sid": "b",
                                     "model": "m", "cwd": "", "n": 0, "cached": 1, "unc": 0, "cw": 0,
                                     "out": 0, "ctx": 0}])
        self.assertEqual(self.env.conds(T0, "a")["cached"][:2], (False, False))
        self.assertEqual(self.env.conds(T0, "b")["cached"][0], True)

    def test_cached_recovery_line(self):
        self.env.turns("a", T0 - timedelta(minutes=60), 60, 8, cached=1_000_000)  # 48M = 0.8 x 60M
        self.env.turns("b", T0 - timedelta(minutes=60), 60, 9, cached=1_000_000)  # 54M
        self.assertEqual(self.env.conds(T0, "a")["cached"][:2], (False, True))
        self.assertEqual(self.env.conds(T0, "b")["cached"][:2], (False, False))

    def test_context_boundary(self):
        self.env.turns("over", T0 - timedelta(minutes=30), 30, 10, ctx=100_001)
        self.env.turns("at", T0 - timedelta(minutes=30), 30, 10, ctx=100_000)
        self.assertEqual(self.env.conds(T0, "over")["context"][0], True)
        self.assertEqual(self.env.conds(T0, "at")["context"][:2], (False, False))

    def test_context_needs_every_bucket(self):
        # 20 minutes at high context: not yet sustained for 30.
        self.env.turns("short", T0 - timedelta(minutes=20), 20, 10, ctx=200_000)
        self.assertEqual(self.env.conds(T0, "short")["context"][0], False)

    def test_context_turn_floor(self):
        self.env.turns("thin", T0 - timedelta(minutes=30), 30, 9, ctx=200_000)
        self.env.turns("busy", T0 - timedelta(minutes=30), 30, 10, ctx=200_000)
        self.assertEqual(self.env.conds(T0, "thin")["context"][0], False)
        self.assertEqual(self.env.conds(T0, "busy")["context"][0], True)

    def test_context_recovery_line(self):
        self.env.turns("a", T0 - timedelta(minutes=10), 10, 10, ctx=80_000)
        self.env.turns("b", T0 - timedelta(minutes=10), 10, 10, ctx=80_001)
        self.assertEqual(self.env.conds(T0, "a")["context"][1], True)
        self.assertEqual(self.env.conds(T0, "b")["context"][1], False)

    def test_context_idle_latest_bucket_recovers(self):
        self.env.turns("a", T0 - timedelta(minutes=40), 30, 10, ctx=200_000)  # last 10 min idle
        self.assertEqual(self.env.conds(T0, "a")["context"][1], True)

    def test_context_sparse_latest_bucket(self):
        # Breached for 30 min, then the latest bucket has 5 turns: high context
        # is the band (no flapping at the floor); low context, as after a
        # compaction, is a recovery.
        for sid, ctx, want in (("hot", 200_000, (False, False)), ("edge", 80_001, (False, False)),
                               ("cool", 80_000, (False, True))):
            self.env.turns(sid, T0 - timedelta(minutes=40), 30, 10, ctx=200_000)
            self.env.turns(sid, T0 - timedelta(minutes=10), 10, 5, ctx=ctx)
            self.assertEqual(self.env.conds(T0, sid)["context"][:2], want, sid)

    def test_context_bucket_edge(self):
        # A turn exactly sustain minutes old is outside the window.
        self.env.turns("a", T0 - timedelta(minutes=30), 30, 10, ctx=200_000)
        self.env.store.append([{"k": "edge", "ts": tu.iso(T0 - timedelta(minutes=30)), "p": "openai", "sid": "a",
                                "model": "m", "cwd": "", "n": 1000, "cached": 0, "unc": 0, "cw": 0,
                                "out": 0, "ctx": 0}])
        self.assertEqual(self.env.conds(T0, "a")["context"][0], True)

    def test_long_provider_window_is_read(self):
        env = TripEnv('[tripwire.providers.anthropic]\ncontext_sustain_minutes = 120\n')
        try:
            env.turns("a", T0 - timedelta(minutes=120), 120, 10, ctx=300_000, provider="anthropic")
            self.assertEqual(env.conds(T0, "a")["context"][0], True)
        finally:
            env.close()

    def test_model_family_sets_context_threshold(self):
        env = TripEnv()
        try:
            env.turns("a", T0 - timedelta(minutes=30), 30, 10, ctx=300_000, provider="anthropic", model="Fable")
            env.turns("o", T0 - timedelta(minutes=30), 30, 10, ctx=300_000, provider="openai")
            self.assertEqual(env.conds(T0, "a")["context"][0], False)
            self.assertEqual(env.conds(T0, "o")["context"][0], True)
        finally:
            env.close()


class Message(unittest.TestCase):
    def test_session_text_is_sanitised(self):
        inc = {"phase": "breach", "session": "s1", "pane": "%1", "model": "m\x1b[2J",
               "cwd": "/w\n/" + "x" * 400, "detail": "d"}
        text = tw.describe([("s1|turns", inc)])
        self.assertNotIn("\x1b", text)
        self.assertNotIn("\n", text)
        self.assertLess(len(text), 400)
        self.assertIn("s1 (pane %1", text)


class SocketResolution(unittest.TestCase):
    """Resolve explicit pins, a live active server, then configured fallbacks."""

    def setUp(self):
        # Keep Unix socket paths short even with deeply nested build directories.
        self.tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(self.tmp.cleanup)
        self.config = os.path.join(self.tmp.name, "agent-skills/config.toml")
        env = {k: v for k, v in os.environ.items()
               if k not in ("AGENT_SKILLS_TMUX_SOCKET", "AGENT_SKILLS_CONFIG", "TMUX",
                            "SPAWN_TMUX_SOCKET", "SPAWN_TMUX_LABEL", "TMUX_TMPDIR")}
        env["XDG_CONFIG_HOME"] = self.tmp.name
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def skills(self, text):
        os.makedirs(os.path.dirname(self.config), exist_ok=True)
        with open(self.config, "w") as stream:
            stream.write(text)

    def active_socket(self):
        path = os.path.join(self.tmp.name, "tmux.sock")
        server = socket.socket(socket.AF_UNIX)
        self.addCleanup(server.close)
        server.bind(path)
        probe = mock.patch.object(tw.subprocess, "run",
                                  return_value=subprocess.CompletedProcess([], 0))
        self.probe = probe.start()
        self.addCleanup(probe.stop)
        os.environ["TMUX"] = f"{path},123,0,0"
        return path

    def socket(self, raw=None):
        return tw.settings({"tripwire": raw or {}})["tmux_socket"]

    def test_default_without_skills_config(self):
        self.assertEqual(self.socket(), "default")
        self.skills('[tmux]\nsocket = ""\n')
        self.assertEqual(self.socket(), "default")

    def test_target_keys_accept_session_window_names(self):
        tw.settings({"tripwire": {"interface_target": "example:0", "default_target": "example:0",
                                   "projects": {"example": {"target": "example:0"}}}})

    def test_follows_skills_then_overrides(self):
        self.skills('[tmux]\nsocket = "personal"\n')
        self.assertEqual(self.socket(), "personal")
        os.environ["AGENT_SKILLS_TMUX_SOCKET"] = "envsock"
        self.assertEqual(self.socket(), "envsock")
        self.assertEqual(self.socket({"tmux_socket": "explicit"}), "explicit")
        os.environ["SPAWN_TMUX_LABEL"] = "explicit"
        self.assertEqual(self.socket({"tmux_socket": "explicit"}), "explicit")
        del os.environ["SPAWN_TMUX_LABEL"]
        os.environ["AGENT_SKILLS_TMUX_SOCKET"] = ""  # set but empty overrides the file, as in orgs
        self.assertEqual(self.socket(), "default")
        home = os.path.expanduser("~")
        self.assertEqual(self.socket({"tmux_socket": "~/s"}), f"{home}/s")
        self.assertEqual(self.socket({"tmux_socket": "/run/x/s"}), "/run/x/s")

    def test_active_tmux_socket_beats_config_and_generic_environment(self):
        self.skills('[tmux]\nsocket = "configured"\n')
        active = self.active_socket()
        os.environ["TMUX_PANE"] = "%31"
        self.assertEqual(self.socket(), active)
        os.environ["AGENT_SKILLS_TMUX_SOCKET"] = "stale-generic"
        self.assertEqual(self.socket(), active)
        self.assertEqual(self.probe.call_count, 2)
        for call in self.probe.call_args_list:
            args, kwargs = call
            self.assertEqual(args[0], ["tmux", "-S", active, "display-message", "-p", "#{socket_path}"])
            self.assertEqual((kwargs["stdin"], kwargs["stdout"], kwargs["stderr"], kwargs["timeout"]),
                             (subprocess.DEVNULL, subprocess.DEVNULL, subprocess.DEVNULL, 1))
            self.assertNotIn("TMUX", kwargs["env"])
            self.assertNotIn("TMUX_PANE", kwargs["env"])

    def test_tripwire_socket_is_an_explicit_pin_ahead_of_active_and_shared(self):
        active = self.active_socket()
        self.skills('[tmux]\nsocket = "shared"\n')
        os.environ["AGENT_SKILLS_TMUX_SOCKET"] = "shared-env"
        self.assertEqual(self.socket({"tmux_socket": "configured-pin"}), "configured-pin")
        os.environ["SPAWN_TMUX_LABEL"] = "configured-pin"
        self.assertEqual(self.socket({"tmux_socket": "configured-pin"}), "configured-pin")
        os.environ["SPAWN_TMUX_LABEL"] = "other-pin"
        with self.assertRaisesRegex(ValueError, "conflicting tmux socket pins"):
            self.socket({"tmux_socket": "configured-pin"})
        self.probe.assert_not_called()

    def test_equivalent_label_and_absolute_path_are_peer_pins(self):
        tmux_tmpdir = self.tmp.name
        os.environ["TMUX_TMPDIR"] = tmux_tmpdir
        absolute = os.path.join(tmux_tmpdir, f"tmux-{os.getuid()}", "daily")
        os.environ["SPAWN_TMUX_LABEL"] = "daily"
        self.assertEqual(self.socket({"tmux_socket": absolute}), "daily")

    def test_per_invocation_socket_beats_active_tmux(self):
        active = self.active_socket()
        os.environ["SPAWN_TMUX_SOCKET"] = "/run/user/1000/pinned.sock"
        self.assertEqual(self.socket(), "/run/user/1000/pinned.sock")
        self.assertNotEqual(self.socket(), active)
        self.probe.assert_not_called()

    def test_missing_active_tmux_socket_falls_through(self):
        self.skills('[tmux]\nsocket = "configured"\n')
        os.environ["TMUX"] = os.path.join(self.tmp.name, "missing.sock") + ",123,0,0"
        probe = mock.patch.object(tw.subprocess, "run")
        self.probe = probe.start()
        self.addCleanup(probe.stop)
        self.assertEqual(self.socket(), "configured")
        self.probe.assert_not_called()
        os.environ["AGENT_SKILLS_TMUX_SOCKET"] = "generic"
        self.assertEqual(self.socket(), "generic")

    def test_stale_active_socket_inode_falls_through(self):
        self.skills('[tmux]\nsocket = "configured"\n')
        path = os.path.join(self.tmp.name, "dead.sock")
        stale = socket.socket(socket.AF_UNIX)
        stale.bind(path)
        stale.close()
        probe = mock.patch.object(tw.subprocess, "run",
                                  return_value=subprocess.CompletedProcess([], 1, "", "no server"))
        self.probe = probe.start()
        self.addCleanup(probe.stop)
        os.environ["TMUX"] = f"{path},123,0,0"
        self.assertEqual(self.socket(), "configured")
        self.probe.assert_called_once()
        args, kwargs = self.probe.call_args
        self.assertEqual(args[0], ["tmux", "-S", path, "display-message", "-p", "#{socket_path}"])
        self.assertEqual((kwargs["stdin"], kwargs["stdout"], kwargs["stderr"], kwargs["timeout"]),
                         (subprocess.DEVNULL, subprocess.DEVNULL, subprocess.DEVNULL, 1))
        self.assertNotIn("TMUX", kwargs["env"])
        os.environ["AGENT_SKILLS_TMUX_SOCKET"] = "generic"
        self.assertEqual(self.socket(), "generic")

    def test_stalled_active_socket_falls_through_to_generic_environment(self):
        path = os.path.join(self.tmp.name, "stalled.sock")
        stalled = socket.socket(socket.AF_UNIX)
        self.addCleanup(stalled.close)
        stalled.bind(path)
        os.environ["TMUX"] = f"{path},123,0,0"
        os.environ["AGENT_SKILLS_TMUX_SOCKET"] = "generic"
        probe = mock.patch.object(tw.subprocess, "run",
                                  side_effect=subprocess.TimeoutExpired("tmux", 1))
        self.probe = probe.start()
        self.addCleanup(probe.stop)
        self.assertEqual(self.socket(), "generic")
        self.probe.assert_called_once()
        args, kwargs = self.probe.call_args
        self.assertEqual(args[0], ["tmux", "-S", path, "display-message", "-p", "#{socket_path}"])
        self.assertEqual(kwargs["timeout"], 1)
        self.assertEqual((kwargs["stdin"], kwargs["stdout"], kwargs["stderr"]),
                         (subprocess.DEVNULL, subprocess.DEVNULL, subprocess.DEVNULL))
        self.assertNotIn("TMUX", kwargs["env"])

    def test_stale_active_socket_uses_explicit_default_and_sanitized_children(self):
        path = os.path.join(self.tmp.name, "dead-default.sock")
        stale = socket.socket(socket.AF_UNIX)
        stale.bind(path)
        stale.close()
        os.environ["TMUX"] = f"{path},123,0,0"
        probe = mock.patch.object(tw.subprocess, "run", side_effect=[
            subprocess.CompletedProcess([], 1),
            subprocess.CompletedProcess([], 0, stdout="pane\n"),
        ])
        self.probe = probe.start()
        self.addCleanup(probe.stop)
        tw_settings = tw.settings({})
        self.assertEqual(tw_settings["tmux_socket"], "default")
        self.assertEqual(tw.tmux(tw_settings, "list-panes"), "pane\n")
        self.assertEqual(self.probe.call_count, 2)
        probe_args, probe_kwargs = self.probe.call_args_list[0]
        self.assertEqual(probe_args[0], ["tmux", "-S", path, "display-message", "-p", "#{socket_path}"])
        self.assertNotIn("TMUX", probe_kwargs["env"])
        command_args, command_kwargs = self.probe.call_args_list[1]
        self.assertEqual(command_args[0], ["tmux", "-L", "default", "list-panes"])
        self.assertNotIn("TMUX", command_kwargs["env"])

    def test_stalled_active_socket_falls_through_to_explicit_default(self):
        path = os.path.join(self.tmp.name, "stalled-default.sock")
        stalled = socket.socket(socket.AF_UNIX)
        self.addCleanup(stalled.close)
        stalled.bind(path)
        os.environ["TMUX"] = f"{path},123,0,0"
        probe = mock.patch.object(tw.subprocess, "run", side_effect=[
            subprocess.TimeoutExpired("tmux", 1),
            subprocess.CompletedProcess([], 0, stdout="pane\n"),
        ])
        self.probe = probe.start()
        self.addCleanup(probe.stop)
        tw_settings = tw.settings({})
        self.assertEqual(tw_settings["tmux_socket"], "default")
        self.assertEqual(tw.tmux(tw_settings, "list-panes"), "pane\n")
        self.assertEqual(self.probe.call_count, 2)
        probe_args, probe_kwargs = self.probe.call_args_list[0]
        self.assertEqual(probe_args[0], ["tmux", "-S", path, "display-message", "-p", "#{socket_path}"])
        self.assertEqual((probe_kwargs["stdin"], probe_kwargs["stdout"], probe_kwargs["stderr"],
                          probe_kwargs["timeout"]),
                         (subprocess.DEVNULL, subprocess.DEVNULL, subprocess.DEVNULL, 1))
        self.assertNotIn("TMUX", probe_kwargs["env"])
        command_args, command_kwargs = self.probe.call_args_list[1]
        self.assertEqual(command_args[0], ["tmux", "-L", "default", "list-panes"])
        self.assertNotIn("TMUX", command_kwargs["env"])

    def test_sender_child_environment_clears_tmux(self):
        os.environ["TMUX"] = "/tmp/inherited.sock,123,0,0"
        os.environ["TMUX_PANE"] = "%93"
        proc = mock.Mock(returncode=0)
        proc.communicate.return_value = ('{"status":"delivered","receipt":"submitted","pane":"%1"}\n', "")
        with mock.patch.object(tw.subprocess, "Popen", return_value=proc) as popen:
            tw_settings = tw.settings({"tripwire": {"tmux_socket": "default"}})
            self.assertEqual(tw.send(tw_settings, "%1", "message"), "delivered")
        child_env = popen.call_args.kwargs["env"]
        self.assertNotIn("TMUX", child_env)
        self.assertNotIn("TMUX_PANE", child_env)
        self.assertEqual(child_env["SPAWN_TMUX_SOCKET"], tw.socket_path({"tmux_socket": "default"}))

    def test_socket_args_and_path(self):
        self.assertEqual(tw.socket_args({"tmux_socket": "default"}), ["-L", "default"])
        self.assertEqual(tw.socket_args({"tmux_socket": "/run/x/s"}), ["-S", "/run/x/s"])
        self.assertEqual(tw.socket_path({"tmux_socket": "/run/x/s"}), "/run/x/s")
        os.environ["TMUX_TMPDIR"] = "/t"
        self.assertEqual(tw.socket_path({"tmux_socket": "default"}), f"/t/tmux-{os.getuid()}/default")

    def test_refuses_bad_sockets_and_configs(self):
        for bad in (3, False, 0):
            with self.assertRaises(ValueError, msg=bad):
                self.socket({"tmux_socket": bad})
        for bad in ("rel/x", "-x", ".", "..", "work space", "a;b", "$(x)", "/a b", "~fixture"):
            with self.assertRaises(ValueError, msg=bad):
                self.socket({"tmux_socket": bad})
        for text in ("[tmux\n", "[tmux]\nsocket = 3\n", "tmux = 1\n"):
            self.skills(text)
            with self.assertRaises(ValueError, msg=text):
                self.socket()
        os.environ["AGENT_SKILLS_CONFIG"] = os.path.join(self.tmp.name, "missing.toml")
        with self.assertRaises(ValueError):
            self.socket()


class Validation(unittest.TestCase):
    def test_context_override_is_rejected_in_favor_of_model_table(self):
        for raw in ({"avg_context": 150_000},
                    {"providers": {"anthropic": {"avg_context": 400_000}}}):
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, "model-specific"):
                tw.settings({"tripwire": raw})

    def test_bad_settings_are_refused(self):
        for bad in ({"context_sustain_minutes": 25}, {"context_sustain_minutes": 0},
                    {"recover_ratio": 1.0}, {"recover_ratio": 1.5}, {"turns_per_hour": -1},
                    {"turns_per_hour": True}, {"avg_context": "100k"}, {"recover_after_minutes": -5},
                    {"providers": {"openai": {"recover_ratio": 2}}},
                    {"providers": {"openai": {"turns_per_hr": 5}}}, {"providers": {"openai": 3}},
                    {"providers": []}, {"projects": "x"}, {"turns_per_hr": 5},
                    {"recover_ratio": float("nan")}, {"avg_context": float("inf")},
                    {"interface_pane": "example:0"}, {"default_pane": "321"},
                    {"interface_target": 0}, {"default_target": "missing-colon"},
                    {"projects": {"x": {"pane": "%1 "}}}, {"interface_pane": 0}, {"default_pane": False},
                    {"projects": {"x": {"target": "%1"}}},
                    {"projects": {"x": {"pane": None}}}, {"interface_pane": []},
                    {"projects": {"x": 5}}, {"projects": {"x": "%1"}}, {"projects": {"x": {"roster": 5}}},
                    {"projects": {"x": {"pain": "%1"}}}, {"context_sustain_minutes": 1450},
                    {"providers": {"gemini": {"turns_per_hour": 5}}},
                    # A glob key gets exactly the same table validation as an exact one.
                    {"projects": {"demo-speech-*": {"pain": "%1"}}},
                    {"projects": {"demo-speech-*": "%1"}},
                    {"projects": {"demo-speech-*": {"pane": "%1 "}}}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                tw.settings({"tripwire": bad})

    def test_defaults_are_valid(self):
        self.assertEqual(tw.settings({})["turns_per_hour"], 300)
        self.assertEqual(tw.MAX_DEFERRALS, 12)


def ev(breach=False, recovered=False, project="demo"):
    row = {"provider": "openai", "model": "gpt-6-sol", "cwd": "/w", "project": project}
    return {"lane": {"row": row, "conds": {"turns": (breach, recovered, "turns/h detail")}}}


class Phases(unittest.TestCase):
    """apply() driven directly with synthetic evaluations."""

    TW = tw.tu.merge(tw.DEFAULTS, {"projects": {"demo": {"pane": "%700"}}})

    def run_ticks(self, state, steps):
        for minute, evaluation in steps:
            tw.apply(state, evaluation, T0 + timedelta(minutes=minute), {"lane": "%700"}, self.TW,
                     lambda text: None)

    def test_band_resets_the_recovery_clock(self):
        state = tw.new_state()
        self.run_ticks(state, [(0, ev(breach=True))])
        state["incidents"]["lane|turns"]["delivery"] = "delivered"
        # clear at 10, band at 20, clear from 30: recovery 30 min after 30.
        self.run_ticks(state, [(10, ev(recovered=True)), (20, ev()), (30, ev(recovered=True)),
                               (40, ev(recovered=True)), (50, ev(recovered=True))])
        self.assertEqual(state["incidents"]["lane|turns"]["phase"], "breach")
        self.run_ticks(state, [(60, ev(recovered=True))])
        self.assertEqual(state["incidents"]["lane|turns"]["phase"], "recovered")

    def test_rebreach_after_delivered_recovery_alerts_again(self):
        state = tw.new_state()
        self.run_ticks(state, [(0, ev(breach=True))])
        inc = state["incidents"]["lane|turns"]
        inc["delivery"] = "delivered"
        self.run_ticks(state, [(10, ev(recovered=True)), (40, ev(recovered=True))])
        self.assertEqual(inc["phase"], "recovered")
        inc["delivery"] = "delivered"
        self.run_ticks(state, [(50, ev(breach=True))])
        new = state["incidents"]["lane|turns"]
        self.assertEqual((new["phase"], new["delivery"], new["since"]), ("breach", "ready", tu.iso(T0 + timedelta(minutes=50))))

    def test_rebreach_after_recovery_is_a_new_crossing(self):
        state = tw.new_state()
        self.run_ticks(state, [(0, ev(breach=True))])
        state["incidents"]["lane|turns"]["delivery"] = "delivered"
        self.run_ticks(state, [(10, ev(recovered=True)), (40, ev(recovered=True))])
        self.assertEqual(state["incidents"]["lane|turns"]["delivery"], "recovered")
        self.run_ticks(state, [(50, ev(breach=True))])
        inc = state["incidents"]["lane|turns"]
        self.assertEqual((inc["phase"], inc["delivery"], inc["since"]), ("breach", "ready", tu.iso(T0 + timedelta(minutes=50))))
        self.assertNotIn("clear_since", inc)

    def test_unannounced_breach_recovers_silently(self):
        for delivery in ("ready", "unowned", "expired"):
            state = tw.new_state()
            self.run_ticks(state, [(0, ev(breach=True))])
            state["incidents"]["lane|turns"]["delivery"] = delivery
            self.run_ticks(state, [(10, ev(recovered=True)), (40, ev(recovered=True))])
            self.assertEqual(state["incidents"]["lane|turns"]["phase"], "recovered", delivery)
            self.assertEqual(state["incidents"]["lane|turns"]["delivery"], "recovered", delivery)

    def test_phase_change_resets_deferrals(self):
        state = tw.new_state()
        self.run_ticks(state, [(0, ev(breach=True))])
        inc = state["incidents"]["lane|turns"]
        inc.update(delivery="delivered", deferrals=11)
        self.run_ticks(state, [(10, ev(recovered=True)), (40, ev(recovered=True))])
        self.assertEqual((inc["phase"], inc["deferrals"]), ("recovered", 0))
        inc["deferrals"] = 7
        self.run_ticks(state, [(50, ev(breach=True))])  # withdrawn before it was sent
        current = state["incidents"]["lane|turns"]
        self.assertEqual((current["phase"], current.get("deferrals", 0)), ("breach", 0))

    def test_load_turns_a_reservation_into_ambiguous(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.json")
            state = tw.new_state()
            state["incidents"]["x|turns"] = {"phase": "breach", "delivery": "attempting", "session": "x"}
            state["digests"]["2026-10-14"] = {"delivery": "attempting"}
            tu.atomic_write(path, state)
            loaded = tw.load_state(path)
            self.assertEqual(loaded["incidents"]["x|turns"]["delivery"], "ambiguous")
            self.assertEqual(loaded["digests"]["2026-10-14"]["delivery"], "unowned")


class Lifecycle(unittest.TestCase):
    def setUp(self):
        self.env = TripEnv()
        # A lane at 400 turns/h for an hour, then silent.
        self.env.turns("lane", T0 - timedelta(minutes=60), 60, 67)

    def tearDown(self):
        self.env.close()

    def test_one_crossing_notice_and_file_only_recovery(self):
        self.env.tick(T0)
        self.env.tick(T0 + timedelta(minutes=10))
        sent = self.env.sent()
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], "%700")
        self.assertIn("lane", sent[0][1])
        self.assertIn("crossed turns/h", sent[0][1])
        self.assertIn("Playbook", sent[0][1])
        # Silent from T0: 335/h at +10, 268 (inside the band) at +20, and at
        # or under the 240 recovery line from +30. Recovery needs 30 min clear.
        for m in range(20, 60, 10):
            self.env.tick(T0 + timedelta(minutes=m))
        self.assertEqual(len(self.env.sent()), 1)
        self.env.tick(T0 + timedelta(minutes=60))
        sent = self.env.sent()
        self.assertEqual(len(sent), 1)
        self.env.tick(T0 + timedelta(minutes=70))
        self.assertEqual(len(self.env.sent()), 1)
        self.assertEqual(self.env.state()["incidents"]["lane|turns"]["phase"], "recovered")

    def test_brief_clear_does_not_recover(self):
        # Clear from +30 (201/h), busy again before 30 min have passed: at +40
        # the hour holds 134 old + 150 new turns, inside the band.
        self.env.turns("lane", T0 + timedelta(minutes=30), 60, 150)
        for m in range(0, 130, 10):
            self.env.tick(T0 + timedelta(minutes=m))
        self.assertEqual(len(self.env.sent()), 1)
        self.assertEqual(self.env.state()["incidents"]["lane|turns"]["phase"], "breach")

    def test_deferred_is_retried(self):
        os.makedirs(os.path.dirname(self.env.pending))
        with open(self.env.pending, "w") as stream:
            stream.write("payload")
        self.env.set_mode("deferred")
        self.env.tick(T0)
        self.assertEqual(self.env.state()["incidents"]["lane|turns"]["delivery"], "ready")
        self.assertFalse(os.path.exists(os.path.dirname(self.env.pending)))  # private copy dropped
        self.env.set_mode("delivered")
        self.env.tick(T0 + timedelta(minutes=10))
        self.assertEqual(len(self.env.sent()), 2)  # deferred attempt plus submitted retry
        self.assertEqual(self.env.state()["incidents"]["lane|turns"]["delivery"], "delivered")

    def test_queued_receipt_is_delivered(self):
        self.env.set_mode("queued")
        self.env.tick(T0)
        self.assertEqual(self.env.state()["incidents"]["lane|turns"]["delivery"], "delivered")

    def test_deferrals_expire(self):
        self.env.set_mode("deferred")
        for i in range(tw.MAX_DEFERRALS - 1):
            self.env.tick(T0 + timedelta(minutes=i))
        self.assertEqual(self.env.state()["incidents"]["lane|turns"]["delivery"], "ready")
        self.env.tick(T0 + timedelta(minutes=tw.MAX_DEFERRALS))
        self.assertEqual(self.env.state()["incidents"]["lane|turns"]["delivery"], "expired")
        self.env.tick(T0 + timedelta(minutes=tw.MAX_DEFERRALS + 1))
        self.assertEqual(len(self.env.sent()), tw.MAX_DEFERRALS)

    def test_crash_mid_send_is_never_resent(self):
        seen = []

        def crash(cfg, pane, msg):
            with open(os.path.join(self.env.store.dir, "tripwire.json")) as stream:
                seen.append(json.load(stream)["incidents"]["lane|turns"]["delivery"])
            raise RuntimeError("killed mid-send")

        real = tw.send
        tw.send = crash
        try:
            with self.assertRaises(RuntimeError):
                self.env.tick(T0)
        finally:
            tw.send = real
        self.assertEqual(seen[-1], "attempting")  # reservation was durable before the paste
        self.env.tick(T0 + timedelta(minutes=10))
        self.assertEqual(self.env.sent(), [])
        self.assertEqual(self.env.state()["incidents"]["lane|turns"]["delivery"], "ambiguous")
        # The crossing may have been seen; recovery is recorded without a push.
        for m in range(20, 70, 10):
            self.env.tick(T0 + timedelta(minutes=m))
        sent = self.env.sent()
        self.assertEqual(sent, [])
        self.assertEqual(self.env.state()["incidents"]["lane|turns"]["phase"], "recovered")

    def test_ambiguous_is_never_retried(self):
        for mode in ("garbage", "wrongpane", "deferred-pasted", "deferred-typed", "deferred-bare", "deferred-receipt",
                     "deferred-cleared", "deferred-otherpane", "command", "unknown", "nondict"):
            with self.subTest(mode=mode):
                env = TripEnv()
                try:
                    env.turns("lane", T0 - timedelta(minutes=60), 60, 67)
                    env.set_mode(mode)
                    env.tick(T0)
                    env.tick(T0 + timedelta(minutes=10))
                    self.assertEqual(len(env.sent()), 1)
                    self.assertEqual(env.state()["incidents"]["lane|turns"]["delivery"], "ambiguous")
                finally:
                    env.close()

    def test_dry_run_sends_and_writes_nothing(self):
        def snapshot():
            out = {}
            for base, _, files in os.walk(self.env.root):
                for name in files:
                    path = os.path.join(base, name)
                    with open(path, "rb") as stream:
                        out[path] = stream.read()
            return out

        before = snapshot()
        out = self.env.tick(T0, dry_run=True)
        self.assertIn("DRY-RUN to %700", out)
        self.assertEqual(self.env.sent(), [])
        self.assertEqual(snapshot(), before)

    def test_unowned_logs_without_sending(self):
        env = TripEnv()
        try:
            env.turns("other", T0 - timedelta(minutes=60), 60, 67, project="nobody", pane=None)
            env.tick(T0)
            sent = [s for s in env.sent() if not s[1].startswith("TOKEN-DIGEST")]
            self.assertEqual(sent, [])
            self.assertEqual(env.state()["incidents"]["other|turns"]["delivery"], "unowned")
            for m in range(10, 100, 10):
                env.tick(T0 + timedelta(minutes=m))
            self.assertEqual(env.state()["incidents"]["other|turns"]["phase"], "recovered")
            self.assertNotIn("recovered", "".join(s[1] for s in env.sent()))
        finally:
            env.close()

    def test_unowned_incident_is_in_the_digest(self):
        env = TripEnv()
        try:
            now = tu.parse_ts("2026-10-15T04:10:00Z")  # 00:10 EDT
            env.turns("other", now - timedelta(minutes=60), 60, 67, project="nobody")
            env.tick(now)
            with open(os.path.join(env.store.dir, "digests", "2026-10-14.md")) as stream:
                self.assertIn("other|turns breach", stream.read())
        finally:
            env.close()

    def test_glob_project_does_not_override_session_pane(self):
        # Exercises the TOML quoted-key syntax an operator would actually write.
        env = TripEnv('[tripwire.projects."demo-speech-*"]\npane = "%685"\n')
        try:
            env.turns("lane2", T0 - timedelta(minutes=60), 60, 67, project="demo-speech-lane1-fixture")
            env.tick(T0)
            sent = [s for s in env.sent() if not s[1].startswith("TOKEN-DIGEST")]
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0][0], "%700")
        finally:
            env.close()

    def test_corrupt_state_fails_closed(self):
        with open(os.path.join(self.env.store.dir, "tripwire.json"), "w") as stream:
            stream.write('{"schema": 2, "incidents": {"x": {"phase": "bogus", "delivery": "ready",'
                         ' "session": "x"}}, "digests": {}}')
        with self.assertRaises(ValueError):
            self.env.tick(T0)
        self.assertEqual(self.env.sent(), [])


class Ownership(unittest.TestCase):
    def test_target_resolves_to_the_unique_pane(self):
        cfg = {"tmux_socket": "test", "projects": {"example": {"target": "example:0", "pane": "%9"}},
               "default_target": "fallback:0", "default_pane": "%8"}
        output = "example\t0\tmain\t%5\n"
        with mock.patch.object(tw, "tmux", return_value=output) as run:
            self.assertEqual(tw.owner_pane(cfg, "example"), "%5")
        run.assert_called_once_with(cfg, "list-panes", "-t", "=example:=0", "-F",
                                    "#{session_name}\t#{window_index}\t#{window_name}\t#{pane_id}")

    def test_unresolved_target_is_unowned_without_fallback(self):
        cfg = {"tmux_socket": "test", "projects": {"example": {"target": "missing:0", "pane": "%9"}},
               "default_target": "fallback:0", "default_pane": "%8"}
        with mock.patch.object(tw, "tmux", return_value=""):
            self.assertIsNone(tw.owner_pane(cfg, "example"))
        output = "missing\t0\tmain\t%4\nmissing\t0\tmain\t%5\n"
        with mock.patch.object(tw, "tmux", return_value=output):
            self.assertIsNone(tw.owner_pane({"tmux_socket": "test", "projects": {"x": {"target": "x:0"}}}, "x"))

    def test_unresolved_target_suppresses_before_send(self):
        incident = {"delivery": "ready", "owner": "%5", "session": "s", "project": "example",
                    "model": "gpt-6-sol", "phase": "breach", "pane": "%5", "cwd": "example",
                    "detail": "turns", "condition": "turns"}
        state = {"incidents": {"s|turns": incident}}
        cfg = {"tmux_socket": "test", "projects": {"example": {"target": "example:0"}}}
        with mock.patch.object(tw, "tmux", return_value=""), \
                mock.patch.object(tw, "send") as send:
            tw.deliver(state, cfg, T0, lambda _line: None, lambda: None, panes={"s": "%5"},
                       refresh=lambda: {"s": "%5"})
        self.assertEqual(incident["delivery"], "unowned")
        send.assert_not_called()

    def test_target_beats_legacy_roster_pane_and_unresolved_roster_target_is_unowned(self):
        with tempfile.TemporaryDirectory() as d:
            roster = os.path.join(d, "lanes.json")
            with open(roster, "w") as stream:
                json.dump({"owner": "lead synthetic-model %78", "target": "demo:0"}, stream)
            cfg = {"tmux_socket": "test", "projects": {"demo": {"roster": roster, "pane": "%1"}},
                   "default_pane": "%9"}
            with mock.patch.object(tw, "tmux", return_value="demo\t0\tmain\t%78\n"):
                self.assertEqual(tw.owner_pane(cfg, "demo"), "%78")
            with mock.patch.object(tw, "tmux", return_value=""):
                self.assertIsNone(tw.owner_pane(cfg, "demo"))


@unittest.skipUnless(shutil.which("tmux"), "tmux required")
class TargetResolutionIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="tripwire-target-test-", dir="/tmp")
        self.addCleanup(self.tmp.cleanup)
        self.socket = os.path.join(self.tmp.name, "tmux.sock")
        self.env = {key: value for key, value in os.environ.items()
                    if key not in ("TMUX", "TMUX_PANE")}
        subprocess.run(["tmux", "-f", "/dev/null", "-S", self.socket,
                        "new-session", "-d", "-s", "demo-other", "-n", "main-other"],
                       env=self.env, check=True, capture_output=True)
        self.addCleanup(lambda: subprocess.run(["tmux", "-S", self.socket, "kill-server"],
                                               env=self.env, capture_output=True))

    def test_missing_session_prefix_is_unowned_but_exact_session_resolves(self):
        cfg = {"tmux_socket": self.socket}
        self.assertIsNone(tw.resolve_target(cfg, "demo:0"))
        self.assertEqual(tw.resolve_target(cfg, "demo-other:0"), "%0")

    def test_missing_window_prefix_is_unowned_but_exact_window_resolves(self):
        cfg = {"tmux_socket": self.socket}
        self.assertIsNone(tw.resolve_target(cfg, "demo-other:main"))
        self.assertEqual(tw.resolve_target(cfg, "demo-other:main-other"), "%0")

    def test_split_target_with_multiple_panes_is_ambiguous(self):
        subprocess.run(["tmux", "-S", self.socket, "split-window", "-d", "-t", "=demo-other:=0"],
                       env=self.env, check=True, capture_output=True)
        self.assertIsNone(tw.resolve_target({"tmux_socket": self.socket}, "demo-other:0"))


class OwnershipGate(unittest.TestCase):
    def state(self):
        incident = {"delivery": "ready", "owner": "%5", "session": "sid", "project": "demo",
                    "model": "gpt-6-sol", "phase": "breach", "pane": "%5", "cwd": "/tmp/demo",
                    "detail": "turns",
                    "condition": "turns", "since": tu.iso(T0)}
        return {"incidents": {"sid|turns": incident}}

    def test_different_owner_target_gates_but_delivery_stays_on_offender_pane(self):
        state = self.state()
        tw_config = {"tmux_socket": "test", "projects": {"demo": {"target": "owner:0"}}}
        with mock.patch.object(tw, "tmux", return_value="owner\t0\tmain\t%77\n"), \
                mock.patch.object(tw, "send", return_value="delivered") as send:
            tw.deliver(state, tw_config, T0, lambda _line: None, lambda: None,
                       panes={"sid": "%5"}, refresh=lambda: {"sid": "%5"})
        incident = state["incidents"]["sid|turns"]
        self.assertEqual(incident["delivery"], "delivered")
        self.assertEqual(incident["owner"], "%5")
        self.assertEqual(send.call_args.args[:2], (tw_config, "%5"))

    def test_no_stable_target_keeps_offender_pane_delivery(self):
        state = self.state()
        tw_config = {"tmux_socket": "test"}
        with mock.patch.object(tw, "tmux", side_effect=AssertionError("no target to resolve")), \
                mock.patch.object(tw, "send", return_value="delivered") as send:
            tw.deliver(state, tw_config, T0, lambda _line: None, lambda: None,
                       panes={"sid": "%5"}, refresh=lambda: {"sid": "%5"})
        incident = state["incidents"]["sid|turns"]
        self.assertEqual(incident["delivery"], "delivered")
        self.assertEqual(incident["owner"], "%5")
        self.assertEqual(send.call_args.args[:2], (tw_config, "%5"))

    def test_unresolved_owner_target_suppresses_push_and_clears_incident_owner(self):
        state = self.state()
        tw_config = {"tmux_socket": "test", "projects": {"demo": {"target": "missing:0"}}}
        with mock.patch.object(tw, "tmux", return_value=""), mock.patch.object(tw, "send") as send:
            tw.deliver(state, tw_config, T0, lambda _line: None, lambda: None,
                       panes={"sid": "%5"}, refresh=lambda: {"sid": "%5"})
        incident = state["incidents"]["sid|turns"]
        self.assertEqual(incident["delivery"], "unowned")
        self.assertIsNone(incident["owner"])
        send.assert_not_called()

    def test_legacy_roster_pane_remains_accepted(self):
        with tempfile.TemporaryDirectory() as d:
            roster = os.path.join(d, "lanes.json")
            with open(roster, "w") as stream:
                json.dump({"owner": "lead synthetic-model %78"}, stream)
            cfg = {"projects": {"demo": {"roster": roster, "pane": "%1"}}}
            self.assertEqual(tw.owner_pane(cfg, "demo"), "%78")

    def test_legacy_target_warnings_include_roster_owner(self):
        with tempfile.TemporaryDirectory() as d:
            roster = os.path.join(d, "lanes.json")
            with open(roster, "w") as stream:
                json.dump({"owner": "lead synthetic-model %78"}, stream)
            warnings = tw.legacy_target_warnings({"projects": {"demo": {"roster": roster}}})
            self.assertEqual(warnings, [f"{roster} owner -> target"])

    def test_roster_owner_wins_then_pane_then_default(self):
        with tempfile.TemporaryDirectory() as d:
            roster = os.path.join(d, "lanes.json")
            with open(roster, "w") as stream:
                json.dump({"owner": "cto %685", "lanes": {}}, stream)
            cfg = {"projects": {"demo": {"roster": roster, "pane": "%1"}, "dot": {"pane": "%321"},
                                "gone": {"roster": os.path.join(d, "missing.json"), "pane": "%2"}},
                   "default_pane": "%9"}
            self.assertEqual(tw.owner_pane(cfg, "demo"), "%685")
            self.assertEqual(tw.owner_pane(cfg, "dot"), "%321")
            self.assertEqual(tw.owner_pane(cfg, "gone"), "%2")
            self.assertEqual(tw.owner_pane(cfg, "elsewhere"), "%9")
            self.assertIsNone(tw.owner_pane({"projects": {}, "default_pane": ""}, "x"))
            for bad in ("worker %123, cto %685", "%685 or %1", "cto", 685, None, "cto %685x"):
                with open(roster, "w") as stream:
                    json.dump({"owner": bad}, stream)
                self.assertEqual(tw.owner_pane(cfg, "demo"), "%1", bad)  # falls back to the pane
            for good, pane in (("%685", "%685"), (" cto  %685 ", "%685"), ("lead-2 %7", "%7")):
                with open(roster, "w") as stream:
                    json.dump({"owner": good}, stream)
                self.assertEqual(tw.owner_pane(cfg, "demo"), pane, good)

    def test_session_pane_rejects_reused_pid(self):
        with tempfile.TemporaryDirectory() as d:
            me = os.getpid()
            for name, start in (("live", tw.proc_start(me)), ("reused", tw.proc_start(me) + 1)):
                with open(os.path.join(d, f"{name}.json"), "w") as stream:
                    json.dump({"sessionId": name, "pid": me, "procStart": str(start),  # as Claude writes it
                               "tmux": "x:@1.%4"}, stream)
            with mock.patch.object(tw, "tmux", return_value=f"%4\t{me}\t/dev/pts/4"), \
                    mock.patch.object(tw, "pane_process", return_value=True), \
                    mock.patch.object(tw, "pane_foreground", return_value=True), \
                    mock.patch.object(tw, "child_pids", return_value=[]):
                panes = tw.session_panes({"tmux_socket": "token-tripwire-test-no-such-socket"}, d)
            self.assertEqual(panes.get("live"), "%4")
            self.assertNotIn("reused", panes)

    def test_session_pane_requires_direct_attached_process(self):
        with tempfile.TemporaryDirectory() as d:
            pid = os.getpid()
            with open(os.path.join(d, "live.json"), "w") as stream:
                json.dump({"sessionId": "live", "pid": pid, "procStart": str(tw.proc_start(pid)),
                           "tmux": "x:@1.%4"}, stream)
            listing = f"%4\t{pid}\t/dev/pts/4"
            with mock.patch.object(tw, "tmux", return_value=listing), \
                    mock.patch.object(tw, "pane_process", return_value=False), \
                    mock.patch.object(tw, "pane_foreground", return_value=True), \
                    mock.patch.object(tw, "child_pids", return_value=[]):
                self.assertEqual(tw.session_panes({"tmux_socket": "test"}, d), {})
            with mock.patch.object(tw, "tmux", return_value=listing), \
                    mock.patch.object(tw, "pane_process", return_value=True), \
                    mock.patch.object(tw, "pane_foreground", return_value=True), \
                    mock.patch.object(tw, "child_pids", return_value=[]):
                self.assertEqual(tw.session_panes({"tmux_socket": "test"}, d), {"live": "%4"})
            with mock.patch.object(tw, "tmux", return_value="%4\t123\t/dev/pts/4"), \
                    mock.patch.object(tw, "pane_process", return_value=True), \
                    mock.patch.object(tw, "pane_foreground", return_value=True), \
                    mock.patch.object(tw, "child_pids", return_value=[]):
                self.assertEqual(tw.session_panes({"tmux_socket": "test"}, d), {})

    def test_foreground_child_of_tmux_shell_can_own_pane(self):
        with tempfile.TemporaryDirectory() as d:
            child = os.getpid()
            with open(os.path.join(d, "child.json"), "w") as stream:
                json.dump({"sessionId": "child", "pid": child, "procStart": str(tw.proc_start(child)),
                           "tmux": "x:@1.%4"}, stream)
            listing = "%4\t123\t/dev/pts/4"
            children = lambda pid: [str(child)] if pid == "123" else []
            foreground = lambda pid: pid != "123"
            with mock.patch.object(tw, "tmux", return_value=listing), \
                    mock.patch.object(tw, "pane_process", return_value=True), \
                    mock.patch.object(tw, "pane_foreground", side_effect=foreground), \
                    mock.patch.object(tw, "child_pids", side_effect=children):
                self.assertEqual(tw.session_panes({"tmux_socket": "test"}, d), {"child": "%4"})

    def test_two_interactive_agents_in_one_pane_are_ambiguous(self):
        with tempfile.TemporaryDirectory() as d:
            for sid, pid, start in (("parent", 123, 10), ("child", 124, 20)):
                with open(os.path.join(d, sid + ".json"), "w") as stream:
                    json.dump({"sessionId": sid, "pid": pid, "procStart": str(start),
                               "tmux": "x:@1.%4"}, stream)
            with mock.patch.object(tw, "tmux", return_value="%4\t123\t/dev/pts/4"), \
                    mock.patch.object(tw, "pane_process", return_value=True), \
                    mock.patch.object(tw, "pane_foreground", return_value=True), \
                    mock.patch.object(tw, "child_pids", side_effect=lambda p: ["124"] if p == "123" else []), \
                    mock.patch.object(tw, "proc_start", side_effect=lambda p: {123: 10, 124: 20}[p]):
                self.assertEqual(tw.session_panes({"tmux_socket": "test"}, d), {})

    def test_one_session_in_two_live_panes_is_ambiguous(self):
        with tempfile.TemporaryDirectory() as d:
            for pane, pid, start in (("%4", 123, 10), ("%5", 124, 20)):
                with open(os.path.join(d, str(pid) + ".json"), "w") as stream:
                    json.dump({"sessionId": "shared", "pid": pid, "procStart": str(start),
                               "tmux": "x:@1." + pane}, stream)
            listing = "%4\t123\t/dev/pts/4\n%5\t124\t/dev/pts/5"
            with mock.patch.object(tw, "tmux", return_value=listing), \
                    mock.patch.object(tw, "pane_process", return_value=True), \
                    mock.patch.object(tw, "pane_foreground", return_value=True), \
                    mock.patch.object(tw, "child_pids", return_value=[]), \
                    mock.patch.object(tw, "proc_start", side_effect=lambda p: {123: 10, 124: 20}[p]):
                self.assertEqual(tw.session_panes({"tmux_socket": "test"}, d), {})

    def test_pane_process_requires_both_terminal_fds(self):
        with mock.patch.object(tw.os, "readlink", side_effect=["/dev/pts/4", "/dev/pts/5"]):
            self.assertFalse(tw.pane_process("123", "/dev/pts/4"))
        with mock.patch.object(tw.os, "readlink", side_effect=["/dev/pts/4", "/dev/pts/4"]):
            self.assertTrue(tw.pane_process("123", "/dev/pts/4"))
        self.assertFalse(tw.pane_process("bad", "/dev/pts/4"))

    def test_codex_wrapper_child_owns_only_its_main_rollout(self):
        sid = U("direct-rollout")
        with tempfile.TemporaryDirectory() as d:
            rollout = os.path.join(d, f"rollout-2026-10-15-{sid}.jsonl")
            nested_sid = U("nested-rollout")
            nested = os.path.join(d, f"rollout-2026-10-16-{nested_sid}.jsonl")
            with open(rollout, "w") as stream:
                stream.write(json.dumps({"type": "session_meta", "payload": {"id": sid,
                                  "thread_source": "user", "source": "cli"}}) + "\n")
            with open(nested, "w") as stream:
                stream.write(json.dumps({"type": "session_meta", "payload": {"id": nested_sid,
                                  "thread_source": "subagent", "source": "cli"}}) + "\n")
            self.assertTrue(tw.main_rollout(rollout, sid))
            self.assertFalse(tw.main_rollout(nested, nested_sid))
            self.assertFalse(tw.main_rollout(rollout, nested_sid))
            with open(nested, "w") as stream:
                stream.write(json.dumps({"type": "session_meta", "payload": {"id": nested_sid,
                                  "thread_source": "subagent", "source": {"subagent": {}}}}) + "\n")
            self.assertFalse(tw.main_rollout(nested, nested_sid))
            real_listdir = os.listdir
            real_open = open
            def fds(path):
                if path == "/proc/123/fd":
                    return ["4", "5"]
                return real_listdir(path)
            def opened(path, *args, **kwargs):
                if path == "/proc/123/comm":
                    return io.BytesIO(b"codex\n")
                return real_open(path, *args, **kwargs)
            children = lambda pid: ["123"] if pid == "122" else []
            with mock.patch.object(tw, "tmux", return_value="%4\t122\t/dev/pts/4"), \
                    mock.patch.object(tw, "pane_process", return_value=True), \
                    mock.patch.object(tw, "pane_foreground", return_value=True), \
                    mock.patch.object(tw, "child_pids", side_effect=children), \
                    mock.patch.object(tw.os, "listdir", side_effect=fds), \
                    mock.patch.object(tw.os, "readlink", side_effect=lambda p: rollout if p.endswith("/4") else nested), \
                    mock.patch("builtins.open", side_effect=opened):
                self.assertEqual(tw.session_panes({"tmux_socket": "test"}, d), {sid: "%4"})
            def nonascii(path, *args, **kwargs):
                if path == "/proc/123/comm":
                    raw = io.BytesIO("é-build\n".encode())
                    return (io.TextIOWrapper(raw, encoding=kwargs["encoding"])
                            if "encoding" in kwargs else raw)
                return real_open(path, *args, **kwargs)
            with mock.patch.object(tw, "tmux", return_value="%4\t123\t/dev/pts/4"), \
                    mock.patch.object(tw, "pane_process", return_value=True), \
                    mock.patch.object(tw, "pane_foreground", return_value=True), \
                    mock.patch.object(tw, "child_pids", return_value=[]), \
                    mock.patch("builtins.open", side_effect=nonascii):
                self.assertEqual(tw.session_panes({"tmux_socket": "test"}, d), {})
            # A hidden or detached child cannot be assigned as recipient.
            with mock.patch.object(tw, "tmux", return_value="%4\t122\t/dev/pts/4"), \
                    mock.patch.object(tw, "pane_process", return_value=True), \
                    mock.patch.object(tw, "pane_foreground", return_value=True), \
                    mock.patch.object(tw, "child_pids", return_value=[]), \
                    mock.patch.object(tw.os, "listdir", side_effect=lambda p: [] if p == "/proc/122/fd" else real_listdir(p)), \
                    mock.patch("builtins.open", side_effect=opened):
                self.assertEqual(tw.session_panes({"tmux_socket": "test"}, d), {})

    def test_session_pane_needs_a_recorded_start(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "old.json"), "w") as stream:
                json.dump({"sessionId": "old", "pid": 2**22 + 12345, "tmux": "x:@1.%5"}, stream)  # no such pid
            with open(os.path.join(d, "none.json"), "w") as stream:
                json.dump({"sessionId": "none", "pid": 2**22 + 12345, "procStart": "None",
                           "tmux": "x:@1.%6"}, stream)
            dead = str(2**22 + 12345)
            with mock.patch.object(tw, "tmux", return_value=f"%6\t{dead}\t/dev/pts/6"), \
                    mock.patch.object(tw, "pane_process", return_value=True), \
                    mock.patch.object(tw, "pane_foreground", return_value=True), \
                    mock.patch.object(tw, "child_pids", return_value=[]):
                panes = tw.session_panes({"tmux_socket": "token-tripwire-test-no-such-socket"}, d)
            self.assertNotIn("old", panes)
            self.assertNotIn("none", panes)


class ProjectGlobs(unittest.TestCase):
    """[tripwire.projects] keys may be fnmatch globs: exact beats glob,
    longest glob wins among globs, and no match falls through unowned."""

    def test_exact_beats_glob(self):
        cfg = {"projects": {"demo-speech-lane1": {"pane": "%1"},
                            "demo-speech-*": {"pane": "%2"}},
               "default_pane": ""}
        self.assertEqual(tw.owner_pane(cfg, "demo-speech-lane1"), "%1")

    def test_exact_beats_a_longer_matching_glob(self):
        # The exact key is shorter than the glob that also matches it, so a
        # "longest wins" rule alone would pick the glob; exact match must
        # still win outright.
        cfg = {"projects": {"cs": {"pane": "%1"}, "cs*": {"pane": "%2"}}, "default_pane": ""}
        self.assertEqual(tw.owner_pane(cfg, "cs"), "%1")

    def test_longest_glob_wins(self):
        cfg = {"projects": {"demo-*": {"pane": "%1"},
                            "demo-speech-*": {"pane": "%2"}},
               "default_pane": ""}
        self.assertEqual(tw.owner_pane(cfg, "demo-speech-lane1-fixture"), "%2")
        self.assertEqual(tw.owner_pane(cfg, "demo-other"), "%1")

    def test_no_match_is_unowned(self):
        cfg = {"projects": {"demo-speech-*": {"pane": "%1"}}, "default_pane": ""}
        self.assertIsNone(tw.owner_pane(cfg, "example"))

    def test_glob_falls_back_through_default_pane(self):
        cfg = {"projects": {"demo-speech-*": {}}, "default_pane": "%9"}
        self.assertEqual(tw.owner_pane(cfg, "demo-speech-lane9"), "%9")

    def test_glob_roster_still_wins_over_pane(self):
        with tempfile.TemporaryDirectory() as d:
            roster = os.path.join(d, "lanes.json")
            with open(roster, "w") as stream:
                json.dump({"owner": "cto %685"}, stream)
            cfg = {"projects": {"demo-speech-*": {"roster": roster, "pane": "%1"}}, "default_pane": ""}
            self.assertEqual(tw.owner_pane(cfg, "demo-speech-lane1"), "%685")


class Digest(unittest.TestCase):
    def test_daily_digest_warns_about_legacy_pane_ids(self):
        env = TripEnv()
        try:
            env.turns("big", tu.parse_ts("2026-10-14T14:00:00Z"), 60, 10)
            env.tick(tu.parse_ts("2026-10-15T04:10:00Z"))
            path = os.path.join(env.store.dir, "digests", "2026-10-14.md")
            with open(path, encoding="utf-8") as stream:
                text = stream.read()
            self.assertIn("Deprecated pane id settings", text)
            self.assertIn("interface_pane", text)
            self.assertIn("[tripwire.projects.demo].pane", text)
            with open(path[:-3] + ".json", encoding="utf-8") as stream:
                data = json.load(stream)
            self.assertTrue(any("interface_pane" in warning for warning in data["configuration_warnings"]))
        finally:
            env.close()

    def test_unresolved_target_is_unowned_without_push_and_digest_lists_it(self):
        env = TripEnv('target = "missing:0"\n')
        try:
            env.cfg["tripwire"]["tmux_socket"] = "default"
            env.turns("unresolved", T0 - timedelta(minutes=60), 60, 67)
            with mock.patch.object(tw, "tmux", return_value=""):
                env.tick(T0)
            incident = env.state()["incidents"]["unresolved|turns"]
            self.assertEqual(incident["delivery"], "unowned")
            self.assertIsNone(incident["owner"])
            self.assertEqual(env.sent(), [])
            digest_path = os.path.join(env.store.dir, "digests", "2026-10-14.md")
            with open(digest_path, encoding="utf-8") as stream:
                digest_text = stream.read()
            self.assertIn("unresolved|turns breach", digest_text)
            self.assertIn("delivery=unowned owner=none", digest_text)
        finally:
            env.close()

    def test_multi_pane_target_is_unowned_and_warned_in_digest(self):
        env = TripEnv('target = "demo:0"\n')
        try:
            env.cfg["tripwire"]["tmux_socket"] = "default"
            env.turns("ambiguous", T0 - timedelta(minutes=60), 60, 67)
            panes = "demo\t0\tmain\t%11\ndemo\t0\tmain\t%12\n"
            with mock.patch.object(tw, "tmux", return_value=panes):
                env.tick(T0)
            incident = env.state()["incidents"]["ambiguous|turns"]
            self.assertEqual(incident["delivery"], "unowned")
            self.assertIsNone(incident["owner"])
            self.assertEqual(env.sent(), [])
            digest_path = os.path.join(env.store.dir, "digests", "2026-10-14.md")
            with open(digest_path, encoding="utf-8") as stream:
                digest_text = stream.read()
            self.assertIn("ambiguous|turns breach", digest_text)
            self.assertIn("[tripwire.projects.demo].target 'demo:0' resolves to 2 panes", digest_text)
            with open(digest_path[:-3] + ".json", encoding="utf-8") as stream:
                data = json.load(stream)
            self.assertTrue(any("resolves to 2 panes" in warning
                                for warning in data["configuration_warnings"]))
        finally:
            env.close()

    def test_invalid_roster_target_is_reported_in_digest_configuration_warnings(self):
        env = TripEnv()
        try:
            roster = os.path.join(env.root, "lanes.json")
            with open(roster, "w", encoding="utf-8") as stream:
                json.dump({"owner": "cto %700", "target": 5}, stream)
            env.cfg["tripwire"]["tmux_socket"] = "default"
            env.cfg["tripwire"]["projects"]["demo"]["roster"] = roster
            with mock.patch.object(tw, "tmux", return_value=""):
                env.tick(T0)
            digest_path = os.path.join(env.store.dir, "digests", "2026-10-14.json")
            with open(digest_path, encoding="utf-8") as stream:
                data = json.load(stream)
            self.assertTrue(any("lanes.json target 5 does not resolve" in warning
                                for warning in data["configuration_warnings"]))
        finally:
            env.close()

    def test_project_target_fallback_from_roster_is_reported_in_digest(self):
        env = TripEnv()
        try:
            roster = os.path.join(env.root, "lanes.json")
            with open(roster, "w", encoding="utf-8") as stream:
                json.dump({"owner": "not a pane"}, stream)
            env.cfg["tripwire"]["tmux_socket"] = "default"
            env.cfg["tripwire"]["projects"]["demo"].update(
                roster=roster, target="missing:0")
            with mock.patch.object(tw, "tmux", return_value=""):
                env.tick(T0)
            digest_path = os.path.join(env.store.dir, "digests", "2026-10-14.json")
            with open(digest_path, encoding="utf-8") as stream:
                data = json.load(stream)
            self.assertTrue(any("[tripwire.projects.demo].target 'missing:0'" in warning
                                and "would be unowned" in warning
                                for warning in data["configuration_warnings"]))
        finally:
            env.close()

    def test_failed_meter_check_is_summarized_once_in_next_digest(self):
        env = TripEnv()
        try:
            # No provider meters exist in this private state store.
            env.tick(T0)
            env.tick(T0 + timedelta(minutes=10))
            with open(os.path.join(env.store.dir, "tripwire.log"), encoding="utf-8") as stream:
                self.assertIn("METER-CHECK-ERROR", stream.read())
            env.tick(tu.parse_ts("2026-10-16T04:10:00Z"))
            with open(os.path.join(env.store.dir, "digests", "2026-10-15.md"), encoding="utf-8") as stream:
                lines = [line for line in stream if line.startswith("- Failed on")]
            self.assertEqual(len(lines), 1)
            self.assertIn("2 ticks", lines[0])
            self.assertIn("openai weekly quota meter unavailable", lines[0])
        finally:
            env.close()

    def test_corrupt_meter_failure_summary_is_rejected(self):
        env = TripEnv()
        try:
            path = os.path.join(env.store.dir, "tripwire.json")
            state = tw.new_state()
            state["meter_check_failures"]["2026-10-15"] = {"count": "many", "reason": "bad"}
            with open(path, "w", encoding="utf-8") as stream:
                json.dump(state, stream)
            with self.assertRaises(ValueError):
                tw.load_state(path)
        finally:
            env.close()

    def test_invalid_meter_failure_day_is_rejected(self):
        env = TripEnv()
        try:
            path = os.path.join(env.store.dir, "tripwire.json")
            state = tw.new_state()
            state["meter_check_failures"]["not-a-day"] = {"count": 1, "reason": "bad"}
            with open(path, "w", encoding="utf-8") as stream:
                json.dump(state, stream)
            with self.assertRaises(ValueError):
                tw.load_state(path)
        finally:
            env.close()

    def test_source_parse_failure_reaches_digest(self):
        env = TripEnv()
        try:
            with patch.object(tu, "scan", return_value={"meter_errors": {
                    "anthropic": "invalid newest Claude weekly rate_limits.seven_day"}}):
                env.tick(T0)
            env.tick(tu.parse_ts("2026-10-16T04:10:00Z"))
            with open(os.path.join(env.store.dir, "digests", "2026-10-15.md"), encoding="utf-8") as stream:
                text = stream.read()
            self.assertIn("anthropic: invalid newest Claude weekly rate_limits.seven_day", text)
        finally:
            env.close()

    def test_usage_scan_failure_is_not_swallowed_as_meter_failure(self):
        env = TripEnv()
        try:
            with patch.object(tu, "scan", side_effect=OSError("usage store unavailable")):
                with self.assertRaisesRegex(OSError, "usage store unavailable"):
                    env.tick(T0)
            self.assertEqual(env.state()["meter_check_failures"], {})
        finally:
            env.close()

    def test_meter_check_exception_does_not_block_tripwire_alert(self):
        env = TripEnv()
        try:
            env.turns("lane", T0 - timedelta(minutes=60), 60, 67)
            with patch.object(tu, "scan", return_value={}), \
                 patch.object(tu, "checked_weekly_meters", side_effect=TypeError("broken meter state")):
                env.tick(T0)
            self.assertEqual(len(env.sent()), 1)
            state = env.state()
            self.assertIn("TypeError: broken meter state",
                          state["meter_check_failures"]["2026-10-15"]["reason"])
        finally:
            env.close()

    def test_daily_digest_is_files_only(self):
        env = TripEnv()
        try:
            env.turns("big", tu.parse_ts("2026-10-14T14:00:00Z"), 60, 10, cached=5_000_000)
            env.turns("small", tu.parse_ts("2026-10-14T15:00:00Z"), 60, 10, cached=10)
            now = tu.parse_ts("2026-10-15T04:10:00Z")  # 00:10 EDT on 10-15
            env.tick(now)
            env.tick(now + timedelta(minutes=10))
            digests = [s for s in env.sent() if s[1].startswith("TOKEN-DIGEST")]
            self.assertEqual(digests, [])
            self.assertTrue(os.path.exists(os.path.join(env.store.dir, "digests", "2026-10-14.md")))
        finally:
            env.close()


    def test_digest_is_not_queued_or_retried(self):
        env = TripEnv()
        try:
            env.turns("big", tu.parse_ts("2026-10-14T14:00:00Z"), 60, 10)
            env.turns("big2", tu.parse_ts("2026-10-15T14:00:00Z"), 60, 10)
            env.set_mode("deferred")
            env.tick(tu.parse_ts("2026-10-15T04:10:00Z"))
            self.assertEqual(env.state()["digests"]["2026-10-14"]["delivery"], "unowned")
            env.set_mode("delivered")
            env.tick(tu.parse_ts("2026-10-16T04:10:00Z"))
            digests = env.state()["digests"]
            self.assertEqual(digests["2026-10-14"]["delivery"], "unowned")
            self.assertEqual(digests["2026-10-15"]["delivery"], "unowned")
            sent = [s[1] for s in env.sent() if s[1].startswith("TOKEN-DIGEST")]
            self.assertEqual(sent, [])
        finally:
            env.close()

    def test_clock_stepped_back_does_not_rebuild(self):
        env = TripEnv()
        try:
            env.turns("big", tu.parse_ts("2026-10-14T14:00:00Z"), 60, 10)
            env.tick(tu.parse_ts("2026-10-16T04:10:00Z"))
            env.tick(tu.parse_ts("2026-10-15T04:10:00Z"))
            self.assertEqual(sorted(env.state()["digests"]), ["2026-10-15"])
        finally:
            env.close()

    def test_clock_stepped_back_does_not_queue_a_digest(self):
        env = TripEnv()
        try:
            env.turns("big", tu.parse_ts("2026-10-15T14:00:00Z"), 60, 10)
            env.set_mode("deferred")
            env.tick(tu.parse_ts("2026-10-16T04:10:00Z"))
            env.tick(tu.parse_ts("2026-10-15T04:10:00Z"))  # clock stepped back a day
            self.assertEqual(env.state()["digests"]["2026-10-15"]["delivery"], "unowned")
            env.set_mode("delivered")
            env.tick(tu.parse_ts("2026-10-16T04:20:00Z"))
            self.assertEqual(env.state()["digests"]["2026-10-15"]["delivery"], "unowned")
        finally:
            env.close()

    def test_dst_day_and_no_interface_pane(self):
        env = TripEnv()
        try:
            env.cfg["tripwire"]["interface_pane"] = ""
            env.turns("big", tu.parse_ts("2026-11-01T14:00:00Z"), 60, 10)
            env.tick(tu.parse_ts("2026-11-02T05:10:00Z"))  # 00:10 EST, after the 25-hour day
            item = env.state()["digests"]["2026-11-01"]
            self.assertEqual(item["delivery"], "unowned")
            self.assertEqual([s for s in env.sent() if s[1].startswith("TOKEN-DIGEST")], [])
        finally:
            env.close()

    def test_old_digests_are_pruned(self):
        env = TripEnv()
        try:
            state = tw.new_state()
            state["digests"]["2026-09-01"] = {"delivery": "delivered"}
            tu.atomic_write(os.path.join(env.store.dir, "tripwire.json"), state)
            env.tick(tu.parse_ts("2026-10-15T04:10:00Z"))
            self.assertNotIn("2026-09-01", env.state()["digests"])
        finally:
            env.close()


class BroadSearch(unittest.TestCase):
    """The search-guard refusal count: a fourth condition per session."""

    def setUp(self):
        self.env = TripEnv()

    def tearDown(self):
        self.env.close()

    def refusals(self, session, n, ago_min=5, **kw):
        for i in range(n):
            self.env.refuse(session, T0 - timedelta(minutes=ago_min, seconds=i), **kw)

    def broad(self, session=U("s"), now=T0):
        return self.env.conds(now, session)["broad"]

    def test_defaults(self):
        settings = tw.settings({})
        self.assertEqual((settings["broad_search_count"], settings["broad_search_window_min"]), (3, 60))
        self.assertEqual(settings["search_guard_log"], "")

    def test_count_boundary(self):
        self.refusals(U("at"), 3)
        self.refusals(U("over"), 4)
        self.assertEqual(self.broad(U("at"))[:2], (False, False))  # 3 is the band: not > 3, not <= 2.4
        self.assertEqual(self.broad(U("over"))[0], True)

    def test_recovery_line(self):
        self.refusals(U("low"), 2)  # 2 <= 0.8 x 3
        self.refusals(U("band"), 3)
        self.assertEqual(self.broad(U("low"))[:2], (False, True))
        self.assertEqual(self.broad(U("band"))[:2], (False, False))

    def test_window_edge(self):
        # Four refusals, one exactly a window old: outside. A second of slack: inside.
        for sid, extra_age in ((U("old"), timedelta(minutes=60)), (U("new"), timedelta(minutes=59, seconds=59))):
            self.refusals(sid, 3, ago_min=1)
            self.env.refuse(sid, T0 - extra_age)
        self.assertEqual(self.broad(U("old"))[0], False)
        self.assertEqual(self.broad(U("new"))[0], True)

    def test_future_refusals_are_not_counted(self):
        self.refusals(U("s"), 3)
        self.env.refuse(U("s"), T0 + timedelta(seconds=1))
        self.assertEqual(self.broad()[0], False)
        self.env.refuse(U("s"), T0)  # now itself is inside
        self.assertEqual(self.broad()[0], True)

    def test_thresholds_come_from_config(self):
        env = TripEnv()
        try:
            env.cfg["tripwire"].update(broad_search_count=1, broad_search_window_min=10)
            env.refuse(U("a"), T0 - timedelta(minutes=1))
            env.refuse(U("a"), T0 - timedelta(minutes=2))
            env.refuse(U("b"), T0 - timedelta(minutes=1))
            env.refuse(U("b"), T0 - timedelta(minutes=10))  # a window old
            self.assertEqual(env.conds(T0, U("a"))["broad"][0], True)
            self.assertEqual(env.conds(T0, U("b"))["broad"][:2], (False, False))  # 1 is > 0.8 but not > 1
            env.cfg["tripwire"].update(broad_search_count=5, broad_search_window_min=60)
            for sid, n in ((U("four"), 4), (U("five"), 5)):  # 0.8 x 5 = 4: the recovery line, inclusive
                for i in range(n):
                    env.refuse(sid, T0 - timedelta(minutes=1, seconds=i))
            self.assertEqual(env.conds(T0, U("four"))["broad"][:2], (False, True))
            self.assertEqual(env.conds(T0, U("five"))["broad"][:2], (False, False))
        finally:
            env.close()

    def test_log_path_from_config(self):
        elsewhere = os.path.join(self.env.root, "elsewhere", "log")
        self.env.cfg["tripwire"]["search_guard_log"] = elsewhere
        for i in range(4):
            self.env.refuse(U("s"), T0 - timedelta(minutes=i), log=elsewhere)
        self.assertEqual(self.broad()[0], True)

    def test_rotated_log_is_read(self):
        self.refusals(U("s"), 2)
        self.refusals(U("s"), 2, ago_min=20, log=self.env.sg_log + ".1")
        self.assertEqual(self.broad()[0], True)

    def test_unreadable_input_is_skipped(self):
        self.assertNotIn(U("s"), tw.evaluate(self.env.cfg, T0, self.env.store))  # no log at all
        self.refusals(U("s"), 4)
        self.env.write_log(["", "not json", "[1]", "null", '{"ts": "yesterday", "decision": "refused", "session": "s"}',
                            '{"decision": "refused", "session": "s"}', '{"ts": 5, "session": "s"}',
                            '{"ts": "2026-10-15T11:59:00Z", "decision": "refused", "session": 7}',
                            '{"ts": "2026-10-15T11:59:00Z", "decision": "refused", "session": "%s", "root": 5, "tool": []}' % U("s"),
                            "\x00\xff{"])
        # Only the last well-formed line is a refusal (with junk root/tool): 5 in all.
        got = self.broad()
        self.assertEqual(got[0], True)
        self.assertIn("5>3", got[2])

    def test_only_refusals_count(self):
        self.refusals(U("s"), 3)
        self.env.refuse(U("s"), T0 - timedelta(minutes=1), decision="allowed")
        self.env.refuse(U("s"), T0 - timedelta(minutes=1), decision="override")
        self.assertEqual(self.broad()[0], False)

    def test_sessions_are_counted_apart_and_null_session_never_alerts(self):
        self.refusals(U("a"), 2)
        self.refusals(U("b"), 2)
        self.refusals(None, 9)
        result = tw.evaluate(self.env.cfg, T0, self.env.store)
        self.assertEqual(sorted(result), sorted([U("a"), U("b")]))
        self.assertEqual(result[U("a")]["conds"]["broad"][0], False)

    def test_detail_names_count_root_and_tool_but_not_argv(self):
        self.refusals(U("s"), 3, root="/home/u", tool="rg")
        self.env.refuse(U("s"), T0 - timedelta(minutes=2), root="/tmp", tool="find", argv=["find", "SECRETTERM"])
        self.env.refuse(U("s"), T0 - timedelta(minutes=3), root="/home/u", tool="rg")
        detail = self.broad()[2]
        self.assertIn("5>3", detail)
        self.assertIn("/home/u", detail)
        self.assertNotIn("SECRETTERM", detail)

    def test_row_comes_from_the_log_for_a_session_with_no_turns(self):
        self.refusals(U("s"), 4, cwd="demo", pane="%12", harness="codex")
        got = tw.evaluate(self.env.cfg, T0, self.env.store)[U("s")]
        self.assertEqual((got["row"]["project"], got["pane"]), ("demo", "%12"))

    def test_project_is_derived_with_token_usage_project_of(self):
        self.refusals(U("s"), 4, cwd=None)
        self.assertEqual(tw.evaluate(self.env.cfg, T0, self.env.store)[U("s")]["row"]["project"], "(unknown)")
        self.refusals(U("t"), 4, cwd="/elsewhere/x")
        self.assertEqual(tw.evaluate(self.env.cfg, T0, self.env.store)[U("t")]["row"]["project"], "(other)")

    def test_bad_settings_are_refused(self):
        for bad in ({"broad_search_count": 0}, {"broad_search_count": -1}, {"broad_search_count": True},
                    {"broad_search_count": "3"}, {"broad_search_window_min": 0}, {"broad_search_window_min": 1441},
                    {"broad_search_window_min": float("inf")}, {"search_guard_log": 5},
                    {"providers": {"openai": {"broad_search_count": 5}}}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                tw.settings({"tripwire": bad})
        tw.settings({"tripwire": {"broad_search_window_min": 1440, "broad_search_count": 0.5}})

    def test_broad_search_incident_is_recorded_without_push(self):
        self.refusals(U("s"), 4, root="/home/u", tool="rg", argv=["rg", "SECRETTERM", "/home/u"])
        self.env.tick(T0)
        self.env.tick(T0 + timedelta(minutes=10))
        sent = self.env.sent()
        self.assertEqual(sent, [])
        self.assertEqual(self.env.state()["incidents"][U("s") + "|broad"]["delivery"], "unowned")
        # The refusals age out at +55; clear from +60, so recovery is due at +90.
        for m in range(20, 90, 10):
            self.env.tick(T0 + timedelta(minutes=m))
        self.assertEqual(self.env.sent(), [])
        self.env.tick(T0 + timedelta(minutes=90))
        self.assertEqual(self.env.sent(), [])
        self.env.tick(T0 + timedelta(minutes=100))
        self.assertEqual(self.env.sent(), [])
        self.assertEqual(self.env.state()["incidents"][U("s") + "|broad"]["phase"], "recovered")

    def test_session_with_turns_recovers_too(self):
        # The session keeps taking turns (so it stays in the evaluation) but
        # stops searching: its zero count must still close the incident.
        self.env.turns(U("s"), T0 - timedelta(minutes=60), 180, 1)
        self.refusals(U("s"), 4)
        self.env.tick(T0)
        self.assertEqual(self.env.sent(), [])
        for m in range(10, 100, 10):
            self.env.tick(T0 + timedelta(minutes=m))
        self.assertEqual(self.env.sent(), [])
        self.assertEqual(self.env.state()["incidents"][U("s") + "|broad"]["phase"], "recovered")

    def test_unowned_session_is_logged_without_sending(self):
        self.refusals(U("s"), 4, cwd="nobody")
        self.env.tick(T0)
        self.assertEqual(self.env.sent(), [])
        self.assertEqual(self.env.state()["incidents"][U("s") + "|broad"]["delivery"], "unowned")

    def test_cwd_less_session_is_unowned(self):
        self.refusals(U("s"), 4, cwd=None)
        self.env.tick(T0)
        self.assertEqual(self.env.sent(), [])
        self.assertEqual(self.env.state()["incidents"][U("s") + "|broad"]["delivery"], "unowned")

    def test_existing_conditions_are_unchanged_beside_it(self):
        self.env.turns(U("s"), T0 - timedelta(minutes=60), 60, 67)
        self.refusals(U("s"), 4)
        conds = self.env.conds(T0, U("s"))
        self.assertEqual([conds[c][0] for c in ("turns", "broad")], [True, True])
        self.env.tick(T0)
        self.assertEqual(len(self.env.sent()), 1)  # only the eligible loop crossing
        self.assertIn("crossed turns/h", self.env.sent()[0][1])
        self.assertIn("Playbook: compact", self.env.sent()[0][1])
        self.assertNotIn("scripts/search-guard/README.md", self.env.sent()[0][1])

    def tick_quiet(self, now):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.env.tick(now)
        return err.getvalue()

    def test_unreadable_log_leaves_an_open_breach_alone(self):
        self.env.turns(U("s"), T0 - timedelta(minutes=60), 180, 1)
        self.refusals(U("s"), 4)
        self.tick_quiet(T0)
        self.assertEqual(self.env.sent(), [])
        os.remove(self.env.sg_log)
        os.makedirs(self.env.sg_log)  # open() now fails with EISDIR, not ENOENT
        for m in range(10, 130, 10):  # long past the recovery time
            err = self.tick_quiet(T0 + timedelta(minutes=m))
            self.assertEqual(len([l for l in err.splitlines() if l.strip()]), 1, err)
        self.assertEqual(self.env.sent(), [])
        inc = self.env.state()["incidents"][U("s") + "|broad"]
        self.assertEqual(inc["phase"], "breach")
        self.assertNotIn("clear_since", inc)
        # Readable again and clear: only now does it recover.
        os.rmdir(self.env.sg_log)
        for m in range(130, 200, 10):
            self.tick_quiet(T0 + timedelta(minutes=m))
        self.assertEqual(self.env.sent(), [])

    def test_unreadable_rotated_log_is_unknown_too(self):
        self.refusals(U("s"), 4)
        self.tick_quiet(T0)
        os.makedirs(self.env.sg_log + ".1")
        os.remove(self.env.sg_log)
        for m in range(10, 130, 10):
            self.tick_quiet(T0 + timedelta(minutes=m))
        self.assertEqual(self.env.state()["incidents"][U("s") + "|broad"]["phase"], "breach")

    def test_unreadable_log_does_not_stop_token_conditions(self):
        os.makedirs(self.env.sg_log)
        self.env.turns("lane", T0 - timedelta(minutes=60), 60, 67)
        self.tick_quiet(T0)
        self.assertIn("crossed turns/h", self.env.sent()[0][1])

    def test_missing_log_is_still_empty(self):
        self.refusals(U("s"), 4)
        self.tick_quiet(T0)
        os.remove(self.env.sg_log)  # ENOENT: the log is empty, not unknown
        for m in range(10, 100, 10):
            self.tick_quiet(T0 + timedelta(minutes=m))
        self.assertEqual(self.env.sent(), [])

    def test_nul_in_a_logged_field_never_kills_the_tick(self):
        for i in range(4):
            self.env.refuse(U("s"), T0 - timedelta(minutes=1, seconds=i), cwd="/a\x00b")
        self.env.refuse("t\x00u", T0 - timedelta(minutes=1))
        self.env.tick(T0)  # must not raise
        got = tw.evaluate(self.env.cfg, T0, self.env.store)
        self.assertEqual(sorted(got), [U("s")])
        self.assertEqual(got[U("s")]["row"]["project"], "(unknown)")

    def test_an_event_that_cannot_resolve_is_dropped_not_fatal(self):
        real = tw.tu.project_of

        def boom(cwd, cfg):
            if "bad" in str(cwd):
                raise ValueError("embedded null byte")
            return real(cwd, cfg)

        tw.tu.project_of = boom
        try:
            self.refusals(U("s"), 4, cwd="/x/bad")
            self.refusals(U("ok"), 4)
            got = tw.evaluate(self.env.cfg, T0, self.env.store)
            self.assertEqual(sorted(got), [U("ok")])
            self.env.turns("big", tu.parse_ts("2026-10-14T14:00:00Z"), 60, 10)
            self.env.refuse(U("s"), "2026-10-14T10:00:00Z", cwd="/x/bad")
            self.env.tick(tu.parse_ts("2026-10-15T04:10:00Z"))  # digest path too
        finally:
            tw.tu.project_of = real

    def test_digest_is_saved_for_a_day_with_refusals_but_not_sent(self):
        for i in range(2):
            self.env.refuse(U("s"), tu.parse_ts("2026-10-14T10:00:00Z") + timedelta(minutes=i))
        self.env.tick(tu.parse_ts("2026-10-15T04:10:00Z"))
        self.assertEqual(self.env.sent(), [])
        with open(os.path.join(self.env.store.dir, "digests", "2026-10-14.md")) as stream:
            self.assertIn("Broad searches", stream.read())

    def test_a_quiet_day_sends_no_digest(self):
        self.env.tick(tu.parse_ts("2026-10-15T04:10:00Z"))
        self.assertEqual([x for x in self.env.sent() if x[1].startswith("TOKEN-DIGEST")], [])

    def test_a_session_with_turns_is_owned_by_its_own_project(self):
        env = TripEnv('[tripwire.projects.other]\npane = "%701"\n')
        try:
            env.turns(U("s"), T0 - timedelta(minutes=60), 60, 67, project="demo")
            for i in range(4):
                env.refuse(U("s"), T0 - timedelta(minutes=1, seconds=i), cwd="other")
            env.tick(T0)
            sent = [x for x in env.sent() if not x[1].startswith("TOKEN-DIGEST")]
            self.assertEqual([x[0] for x in sent], ["%700"])  # demo's owner, not other's
        finally:
            env.close()

    def test_a_search_only_session_takes_its_most_common_cwd(self):
        self.refusals(U("s"), 3, cwd="demo")
        self.env.refuse(U("s"), T0 - timedelta(seconds=1), cwd="nobody")  # the latest, but one of four
        self.assertEqual(tw.evaluate(self.env.cfg, T0, self.env.store)[U("s")]["row"]["project"], "demo")

    def test_only_uuid_shaped_session_ids_can_alert(self):
        for i in range(4):
            self.env.refuse("t", T0 - timedelta(minutes=1, seconds=i))  # a smoke test's made-up id
        self.assertEqual(tw.evaluate(self.env.cfg, T0, self.env.store), {})
        self.env.tick(T0)
        self.assertEqual(self.env.sent(), [])
        self.assertEqual(self.env.state()["incidents"], {})
        real = FIXTURE_SESSION.upper()
        for i in range(4):
            self.env.refuse(real, T0 - timedelta(minutes=1, seconds=i))
        self.assertEqual(sorted(tw.evaluate(self.env.cfg, T0, self.env.store)), [real])
        self.env.tick(T0)
        self.assertEqual(self.env.sent(), [])

    def test_near_miss_ids_are_not_sessions(self):
        for bad in ("0123abcd-4567-89ab-cdef-0123456789a", FIXTURE_SESSION + 'c',
                    "0123abcd-4567-89ab-cdef-0123456789ag", "0123abcd456789abcdef0123456789ab",
                    "03481426-37a0-5b7a-a00a-f56e74c836e8\n", " 03481426-37a0-5b7a-a00a-f56e74c836e8", "sess-1"):
            for i in range(4):
                self.env.refuse(bad, T0 - timedelta(minutes=1, seconds=i))
        self.assertEqual(tw.evaluate(self.env.cfg, T0, self.env.store), {})

    def test_fake_ids_are_listed_as_unattributed_in_the_digest(self):
        self.digest_env()
        for i in range(3):
            self.env.refuse("t", tu.parse_ts("2026-10-14T10:00:00Z") + timedelta(minutes=i))
        self.env.tick(tu.parse_ts("2026-10-15T04:10:00Z"))
        with open(os.path.join(self.env.store.dir, "digests", "2026-10-14.json")) as stream:
            data = json.load(stream)["broad_searches"]
        self.assertEqual([(r["session"], r["refused"]) for r in data], [("(unattributed)", 3)])

    def test_lone_surrogate_in_a_log_field_never_kills_the_tick(self):
        # JSON "\\ud800" decodes to a string UTF-8 cannot encode: written to
        # tripwire.log or the digest it would raise, every tick, until it aged out.
        for i in range(4):
            self.env.refuse(U("s"), T0 - timedelta(minutes=1, seconds=i), cwd=None, root="a\ud800b", tool="\ud800")
        self.env.tick(T0)
        self.assertIn(U("s") + "|broad", self.env.state()["incidents"])
        with open(os.path.join(self.env.store.dir, "tripwire.log"), encoding="utf-8") as stream:
            self.assertIn("BREACH", stream.read())

    def test_lone_surrogate_in_the_digest_fields_never_kills_the_tick(self):
        self.digest_env()
        for i in range(2):
            self.env.refuse(U("s"), tu.parse_ts("2026-10-14T10:00:00Z") + timedelta(minutes=i),
                            harness="\ud800", pane="\ud800", tool="\ud800", root="\ud800", cwd="\ud800")
        self.env.tick(tu.parse_ts("2026-10-15T04:10:00Z"))
        with open(os.path.join(self.env.store.dir, "digests", "2026-10-14.md"), encoding="utf-8") as stream:
            md = stream.read()
        self.assertIn("## Open incidents", md)  # written to the end, not left partial
        self.assertIn("2 refused", md)

    def test_digest_json_tells_unreadable_from_none(self):
        self.digest_env()
        os.makedirs(self.env.sg_log)
        self.env.tick(tu.parse_ts("2026-10-15T04:10:00Z"))
        path = os.path.join(self.env.store.dir, "digests", "2026-10-14.json")
        with open(path) as stream:
            data = json.load(stream)
        self.assertEqual((data["broad_searches"], data["broad_searches_unreadable"]), (None, True))
        os.rmdir(self.env.sg_log)
        self.env.tick(tu.parse_ts("2026-10-16T04:10:00Z"))
        with open(os.path.join(self.env.store.dir, "digests", "2026-10-15.json")) as stream:
            data = json.load(stream)
        self.assertEqual((data["broad_searches"], data["broad_searches_unreadable"]), ([], False))

    def digest_env(self):
        self.env.turns("big", tu.parse_ts("2026-10-14T14:00:00Z"), 60, 10)

    def test_digest_lists_sessions_for_the_local_day(self):
        self.digest_env()
        day = tu.parse_ts("2026-10-14T04:00:00Z")  # local midnight, EDT
        for i in range(3):
            self.env.refuse(U("heavy"), day + timedelta(hours=i + 1), root="/home/u", pane="%12", harness="codex")
        self.env.refuse(U("heavy"), day + timedelta(hours=5), root="/tmp")
        self.env.refuse(U("heavy"), day, root="/home/u", pane="%12", harness="codex")  # local midnight itself
        for hours in (6, 8):
            self.env.refuse(U("light"), day + timedelta(hours=hours), root="/nix", pane="%3", harness="claude")
        self.env.refuse(U("light"), "2026-10-14T03:59:59Z")  # the evening before, local
        self.env.refuse(U("light"), "2026-10-15T04:00:00Z")  # next local midnight
        self.env.refuse(None, day + timedelta(hours=7), pane="%8")
        self.env.tick(tu.parse_ts("2026-10-15T04:10:00Z"))
        with open(os.path.join(self.env.store.dir, "digests", "2026-10-14.md")) as stream:
            md = stream.read()
        self.assertIn("## Broad searches", md)
        section = md.split("## Broad searches", 1)[1].split("\n## ", 1)[0]
        rows = [r for r in section.splitlines() if r.startswith("- ")]
        self.assertEqual(len(rows), 3)
        self.assertIn(U("heavy"), rows[0])  # most refusals first
        for needle in ("5 refused", "codex", "%12", "/home/u"):
            self.assertIn(needle, rows[0])
        self.assertIn(U("light"), rows[1])
        self.assertIn("2 refused", rows[1])
        self.assertIn("/nix", rows[1])
        self.assertIn("(unattributed)", rows[2])
        with open(os.path.join(self.env.store.dir, "digests", "2026-10-14.json")) as stream:
            data = json.load(stream)["broad_searches"]
        self.assertEqual([(r["session"], r["refused"]) for r in data], [(U("heavy"), 5), (U("light"), 2), ("(unattributed)", 1)])
        self.assertEqual(data[0]["root"], "/home/u")  # 4 of 5: the most common
        self.assertEqual(self.env.sent(), [])
        self.assertIn("5 refused", md)
        self.assertIn("2 refused", md)

    def test_digest_without_refusals_says_none(self):
        self.digest_env()
        self.env.tick(tu.parse_ts("2026-10-15T04:10:00Z"))
        with open(os.path.join(self.env.store.dir, "digests", "2026-10-14.md")) as stream:
            md = stream.read()
        self.assertIn("## Broad searches\n\n(none)", md)
        self.assertEqual(self.env.sent(), [])


class Fixture(unittest.TestCase):
    """Synthetic counts cross explicit thresholds within the first hour."""

    def test_synthetic_session_breaches_in_first_hour(self):
        env = Env()
        try:
            materialise(env.home)
            tu.scan(env.cfg, tu.parse_ts(DAY_END))
            env.cfg["tripwire"] = {"turns_per_hour": 1, "cached_per_hour": 100}
            events = tw.replay(env.cfg, tu.parse_ts(FIXTURE_OPEN), tu.parse_ts(FIXTURE_HOUR_END), 10)
            first = min(e["at"] for e in events if e["key"].startswith(FIXTURE_SESSION) and e["phase"] == "breach")
            started = FIXTURE_OPEN
            self.assertLess(tu.parse_ts(first) - tu.parse_ts(started), timedelta(hours=1))
            conds = {e["key"].split("|")[1] for e in events
                     if e["key"].startswith(FIXTURE_SESSION) and e["phase"] == "breach"}
            self.assertEqual(conds, {"turns", "cached"})
            # No project is owned here: as live, an unowned breach never recovers aloud.
            self.assertEqual([e for e in events if e["phase"] == "recovered"], [])
        finally:
            env.close()


class Locking(unittest.TestCase):
    def test_busy_lock_skips(self):
        import fcntl
        env = TripEnv()
        try:
            fd = os.open(os.path.join(env.store.dir, "tripwire.lock"), os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            env.turns("lane", T0 - timedelta(minutes=60), 60, 67)
            env.tick(T0)
            os.close(fd)
            self.assertEqual(env.sent(), [])
            with open(os.path.join(env.store.dir, "tripwire.log")) as stream:
                self.assertIn("SKIP", stream.read())
        finally:
            env.close()


class PullPolicyRegression(unittest.TestCase):
    def test_claude_subagent_cannot_push_to_parent_pane(self):
        parent = U("parent")
        session = parent + "/agent-a1"
        key = session + "|turns"
        state = tw.new_state()
        row = {"provider": "anthropic", "model": "claude-sonnet-5-5",
               "cwd": "/work", "project": "demo"}
        evaluation = {session: {"row": row, "conds": {"turns": (True, False, "320>300")}}}
        # Even a caller-supplied child mapping cannot authorize a parent pane.
        tw.apply(state, evaluation, T0, {parent: "%9", session: "%9"}, tw.settings({}), lambda _: None)
        self.assertEqual((state["incidents"][key]["owner"], state["incidents"][key]["delivery"]),
                         (None, "unowned"))
        # A queued record from older state must also be suppressed.
        state["incidents"][key].update(owner="%9", pane="%9", delivery="ready")
        with mock.patch.object(tw, "send", side_effect=AssertionError("parent pane must not receive child alert")):
            tw.deliver(state, tw.settings({}), T0, lambda _: None, lambda: None,
                       panes={parent: "%9", session: "%9"})
        self.assertEqual(state["incidents"][key]["delivery"], "unowned")

    def test_delivered_owner_remains_the_actual_recipient(self):
        sid = U("recipient")
        key = sid + "|turns"
        state = tw.new_state()
        state["incidents"][key] = {"phase": "breach", "delivery": "delivered", "session": sid,
                                   "owner": "%9", "pane": "%9", "model": "gpt-6-sol",
                                   "provider": "openai", "cwd": "/work", "project": "demo",
                                   "since": tu.iso(T0), "detail": "crossed"}
        row = {"provider": "openai", "model": "gpt-6-sol", "cwd": "/work", "project": "demo"}
        tw.apply(state, {sid: {"row": row, "conds": {"turns": (True, False, "still high")}}},
                 T0 + timedelta(minutes=10), {sid: "%10"}, tw.settings({}), lambda _: None)
        self.assertEqual((state["incidents"][key]["owner"], state["incidents"][key]["pane"]),
                         ("%9", "%9"))

    def test_incident_keeps_observed_pane_without_push_authority(self):
        state = tw.new_state()
        sid = U("broad-pane")
        row = {"provider": "anthropic", "model": "claude-opus-5-5", "cwd": "/work", "project": "demo"}
        evaluation = {sid: {"row": row, "conds": {"broad": (True, False, "refusals")}, "pane": "%5"}}
        tw.apply(state, evaluation, T0, {}, tw.settings({}), lambda _: None)
        inc = state["incidents"][sid + "|broad"]
        self.assertEqual(inc["pane"], "%5")
        self.assertIsNone(inc["owner"])
        tw.apply(state, evaluation, T0 + timedelta(minutes=10), {}, tw.settings({}), lambda _: None)
        self.assertEqual(inc["pane"], "%5")

    def test_only_allowed_crossings_get_the_sessions_own_pane(self):
        tw_cfg = tw.settings({})
        now = T0
        cases = [
            ("gpt-6-sol", "turns", True),
            ("claude-sonnet-4-5", "cached", True),
            ("claude-sonnet-4-5", "context", False),
            ("claude-opus-4-6", "turns", True),
            ("claude-opus-4-6", "context", False),
            ("Frontier Fable", "context", True),
            ("Frontier Fable", "turns", False),
            ("unknown-model", "turns", False),
            ("claude-opus-4-6", "broad", False),
        ]
        for model, condition, allowed in cases:
            with self.subTest(model=model, condition=condition):
                state = tw.new_state()
                session = U(model + condition)
                row = {"provider": "anthropic" if model.startswith("claude-") else "openai",
                       "model": model, "cwd": "/work", "project": "demo"}
                evaluation = {session: {"row": row, "conds": {
                    c: (c == condition, False, "breach") for c in tw.CONDITIONS}, "pane": "%77"}}
                tw.apply(state, evaluation, now, {session: "%77"}, tw_cfg, lambda _: None)
                inc = state["incidents"][session + "|" + condition]
                if allowed:
                    self.assertEqual((inc["owner"], inc["delivery"]), ("%77", "ready"))
                else:
                    self.assertIsNone(inc["owner"])
                    self.assertEqual(inc["delivery"], "unowned")

    def test_context_threshold_is_model_specific(self):
        cfg = {"tripwire": {}}
        self.assertEqual(tw.session_limits(tw.settings(cfg), "anthropic", "Frontier Fable")["avg_context"], 400_000)
        self.assertEqual(tw.session_limits(tw.settings(cfg), "anthropic", "claude-opus-5-5")["avg_context"], 400_000)
        self.assertEqual(tw.session_limits(tw.settings(cfg), "anthropic", "claude-haiku-4-5")["avg_context"], 100_000)
        self.assertEqual(tw.session_limits(tw.settings(cfg), "anthropic", "future-model")["avg_context"], 100_000)

    def test_recovery_is_retained_and_never_queued(self):
        state = tw.new_state()
        key = U("retained") + "|turns"
        state["incidents"][key] = {"phase": "breach", "delivery": "delivered", "session": U("retained"),
                                   "since": tu.iso(T0), "detail": "crossed", "owner": "%77"}
        tw.close(state["incidents"], key, state["incidents"][key], tu.iso(T0 + timedelta(minutes=40)), lambda _: None)
        self.assertEqual(state["incidents"][key]["phase"], "recovered")
        self.assertEqual(state["incidents"][key]["delivery"], "recovered")
        with mock.patch.object(tw, "send", side_effect=AssertionError("recovery must not send")):
            tw.deliver(state, tw.settings({}), T0 + timedelta(minutes=40), lambda _: None,
                       lambda: None)

    def test_pane_is_rechecked_immediately_before_send(self):
        sid = U("moved")
        key = sid + "|turns"
        state = tw.new_state()
        state["incidents"][key] = {"phase": "breach", "delivery": "ready", "session": sid,
                                   "owner": "%77", "pane": "%77", "model": "gpt-6-sol",
                                   "cwd": "/work", "project": "demo", "detail": "turns/h 301>300"}
        with mock.patch.object(tw, "send", side_effect=AssertionError("stale pane must not send")):
            tw.deliver(state, tw.settings({}), T0, lambda _: None, lambda: None,
                       panes={sid: "%77"}, refresh=lambda: {sid: "%88"})
        self.assertEqual((state["incidents"][key]["delivery"], state["incidents"][key]["owner"]),
                         ("unowned", None))

    def test_each_crossing_gets_a_separate_message(self):
        env = TripEnv()
        try:
            state = tw.new_state()
            for cond in ("turns", "cached"):
                key = U("two-crossings") + "|" + cond
                state["incidents"][key] = {"phase": "breach", "delivery": "ready", "session": U("two-crossings"),
                                           "owner": "%77", "pane": "%77", "model": "gpt-6-sol",
                                           "cwd": "/work", "project": "demo", "detail": cond}
            tw.deliver(state, tw.settings(env.cfg), T0, lambda _: None, lambda: None,
                       panes={U("two-crossings"): "%77"})
            sent = env.sent()
            self.assertEqual(len(sent), 2)
            self.assertNotEqual(sent[0][1], sent[1][1])
            self.assertEqual({item["delivery"] for item in state["incidents"].values()}, {"delivered"})
        finally:
            env.close()

    def test_idle_legacy_queue_cannot_send_to_stale_owner(self):
        env = TripEnv()
        try:
            session = U("stale-owner")
            state = tw.new_state()
            state["incidents"][session + "|turns"] = {
                "phase": "breach", "delivery": "ready", "session": session,
                "owner": "%321", "pane": "%321", "model": "gpt-6-sol",
                "cwd": "/work", "project": "demo", "detail": "turns/h 400>300", "since": tu.iso(T0),
            }
            tu.atomic_write(os.path.join(env.store.dir, "tripwire.json"), state)
            env.tick(T0, panes={})  # idle session: absent from current evaluation and pane map
            self.assertEqual(env.sent(), [])
            self.assertEqual(env.state()["incidents"][session + "|turns"]["delivery"], "unowned")
        finally:
            env.close()

    def test_active_legacy_queue_is_not_retargeted_to_a_new_pane(self):
        env = TripEnv()
        try:
            session = U("moved-owner")
            env.turns(session, T0 - timedelta(minutes=10), 10, 1, pane="%700")
            state = tw.new_state()
            state["incidents"][session + "|turns"] = {
                "phase": "breach", "delivery": "ready", "session": session,
                "owner": "%321", "pane": "%321", "model": "gpt-6-sol",
                "cwd": "/work", "project": "demo", "detail": "turns/h 400>300", "since": tu.iso(T0),
            }
            tu.atomic_write(os.path.join(env.store.dir, "tripwire.json"), state)
            env.tick(T0)
            self.assertEqual(env.sent(), [])
            self.assertEqual(env.state()["incidents"][session + "|turns"]["delivery"], "unowned")
        finally:
            env.close()

    def test_recovered_incidents_remain_listable_for_seven_days(self):
        state = tw.new_state()
        key = U("seven-days") + "|turns"
        state["incidents"][key] = {"phase": "recovered", "delivery": "recovered", "session": U("seven-days"),
                                   "since": tu.iso(T0 - timedelta(days=8)),
                                   "recovered": tu.iso(T0 - timedelta(days=6))}
        tw.apply(state, {}, T0, {}, tw.settings({}), lambda _: None)
        self.assertIn(key, state["incidents"])
        tw.apply(state, {}, T0 + timedelta(days=2), {}, tw.settings({}), lambda _: None)
        self.assertNotIn(key, state["incidents"])

    def test_rebreach_preserves_previous_recovery_in_history(self):
        state = tw.new_state()
        sid = U("repeat-crossing")
        key = sid + "|turns"
        state["incidents"][key] = {"phase": "recovered", "delivery": "recovered", "session": sid,
                                    "since": tu.iso(T0 - timedelta(hours=2)),
                                    "recovered": tu.iso(T0 - timedelta(hours=1)),
                                    "project": "demo", "model": "gpt-6-sol"}
        row = {"provider": "openai", "model": "gpt-6-sol", "cwd": "/work", "project": "demo"}
        evaluation = {sid: {"row": row, "conds": {"turns": (True, False, "new crossing")}}}
        tw.apply(state, evaluation, T0, {sid: "%77"}, tw.settings({}), lambda _: None)
        self.assertEqual(state["incidents"][key]["since"], tu.iso(T0))
        self.assertEqual(len(state["history"]), 1)
        self.assertEqual(state["history"][0]["recovered"], tu.iso(T0 - timedelta(hours=1)))
        tw.apply(state, {}, T0 + timedelta(days=8), {}, tw.settings({}), lambda _: None)
        self.assertEqual(state["history"], [])

    def test_malformed_recovered_timestamp_does_not_crash_tick(self):
        state = tw.new_state()
        key = U("bad-recovery") + "|turns"
        state["incidents"][key] = {"phase": "recovered", "delivery": "recovered",
                                    "session": U("bad-recovery"), "since": tu.iso(T0),
                                    "recovered": "invalid"}
        tw.apply(state, {}, T0, {}, tw.settings({}), lambda _: None)
        self.assertNotIn(key, state["incidents"])


if __name__ == "__main__":
    unittest.main()

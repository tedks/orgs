#!/usr/bin/env python3
"""Tests for the quota service. Run: python3 skills/_shared/usage/tests/test_quota_service.py

Every test works in a private temporary HOME, config and state dir (the Env
of test_token_usage); nothing reads or writes the operator's store, tmux or
Antigravity log.
"""
import contextlib
import errno
import fcntl
import hashlib
import itertools
import http.client
import io
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
import calibrate
import claude_panel as panel
import quota_contract as contract
import quota_service as qs
import token_usage as tu
import tripwire as tw
from test_token_usage import DAY_END, FIXTURE_PROJECT, FIXTURE_SESSION, Env, materialise
from test_tripwire import TripEnv

# sha256 of m5's desktop/quotawatch/contract.py this copy was taken from. A
# change there is a schema change: re-copy the file and update this pin.
CONTRACT_SHA256 = "afac23cacb98c580d15999f314a82ffcb8ef858c649a2296703471a24d1f1e52"
HI = "2032-06-15T00:35:00Z"


def setUpModule():
    # Use the post-2007 New York clock rules even without a system zone database.
    os.environ["TZ"] = "EST5EDT,M3.2.0,M11.1.0"
    time.tzset()


def at(text):
    return tu.parse_ts(text)


def sha8(name):
    """An independent statement of the long-name rule's suffix."""
    return hashlib.sha256(name.encode("utf-8", "surrogateescape")).hexdigest()[:8]


def strict(doc):
    """The producer's boundary test: no key the contract does not name."""
    return contract.validate_snapshot(doc, strict=True)


def build(*args, **kw):
    return strict(qs.build_snapshot(*args, **kw))


def write_state(env, meters, **extra):
    store = tu.Store(env.cfg)
    store.ensure()
    tu.atomic_write(store.state_path, dict(tu.empty_state(), meters=meters, **extra))
    return store


def run_cli(env, *argv, stdin=None):
    out, err = io.StringIO(), io.StringIO()
    stdin_patch = mock.patch.object(sys, "stdin", stdin) if stdin is not None else contextlib.nullcontext()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), stdin_patch:
        rc = tu.main(["--config", env.config, *argv])
    return rc, out.getvalue(), err.getvalue()


def posture_meters(observed="2026-11-28T07:00:00Z"):
    return {
        "openai": {"used_percent": 15.0, "window_minutes": 10080, "observed": observed,
                   "resets_at": "2026-12-04T02:00:00Z", "source": "codex token_count.rate_limits.primary"},
        "anthropic.seven_day": {"used_percent": 62.0, "window_minutes": 10080, "observed": observed,
                                "resets_at": "2026-12-02T10:00:00Z", "source": "claude statusline rate_limits"},
        "anthropic.five_hour": {"used_percent": 40.0, "window_minutes": 300, "observed": observed,
                                "resets_at": "2026-11-28T10:00:00Z", "source": "claude statusline rate_limits"},
    }


def observation(observed_at, meters, source="linux-scrape.claude"):
    return {"schema": "quota-observation/1", "source": source, "observed_at": observed_at, "meters": meters}


class ClaudePanel(unittest.TestCase):
    SCREEN = """Settings  Status   Config   Usage   Stats
    2x usage and a free reset
    Current week (all models) · Up to 2x
    ██            ┃      43% used
    Resets Dec 31, 11am (America/New_York) · day 6 of 7
    Current week (Fable)
                  ┃       0% used
    Resets Jan 1, 12:30am (America/New_York)
    PRIVATE-SENTINEL 85% used
    esc to close"""
    NOW = at("2037-12-30T15:00:00Z")
    NEW_YEAR_SCREEN = """Settings Status Config Usage Stats
    Current week (all models) · 2x
    ████       ┃   32% used
    Resets Jan 2, 2038, 11am (America/New_York) · day 2 of 7
    Current week (Fable)
    ██████     ┃   64% used
    Resets Jan 2, 2038, 11am (America/New_York)"""

    def setUp(self):
        self.env = Env()
        self.addCleanup(self.env.close)
        self.stamp = [1, 2, 3]
        stamp = mock.patch.object(panel, "login_stamp", return_value=self.stamp)
        self.login = stamp.start()
        self.addCleanup(stamp.stop)

    def test_distinct_windows_and_strict_parse(self):
        rows = panel.parse_panel(self.SCREEN, self.NOW)
        self.assertEqual(rows[panel.WEEK], [43, at("2037-12-31T16:00:00Z").timestamp()])
        self.assertEqual(rows[panel.FABLE], [0, at("2038-01-01T05:30:00Z").timestamp()])
        for bad in ("", self.SCREEN * 2, self.SCREEN.replace("(Fable)", "(Other)"),
                    self.SCREEN.replace("0% used", "101% used"),
                    self.SCREEN.replace("0% used", "0% left"),
                    self.SCREEN.replace("Jan 1,", "Jan 8,"),
                    self.SCREEN.replace("Jan 1,", "Dec 29,"),
                    self.SCREEN.replace("America/New_York", "EST"),
                    self.SCREEN.replace("Usage", "Other")):
            with self.assertRaises(ValueError):
                panel.parse_panel(bad, self.NOW)
        for text, start in [("Mar 8, 2:30am", "2037-03-07"), ("Nov 1, 1:30am", "2037-10-31")]:
            with self.assertRaises(ValueError):
                panel.reset_time(f"Resets {text} (America/New_York)", at(start+"T10:00:00Z"))

    def test_new_year_panel(self):
        reset = at("2038-01-02T16:00:00Z").timestamp()
        rows = panel.parse_panel(self.NEW_YEAR_SCREEN, at("2037-12-28T15:00:00Z"))
        self.assertEqual(rows, {panel.WEEK: [32, reset], panel.FABLE: [64, reset]})

    def test_weekly_titles(self):
        expected = panel.parse_panel(self.SCREEN, self.NOW)
        for screen in (self.SCREEN.replace(" · Up to 2x", ""),
                       self.SCREEN.replace("Up to 2x", "2x"),
                       self.SCREEN.replace("(Fable)", "(Fable) · Up to 2x")):
            self.assertEqual(panel.parse_panel(screen, self.NOW), expected)

        screen = self.NEW_YEAR_SCREEN
        for bad in (screen.replace(" · 2x", " · 3x"),
                    screen.replace(" · 2x", " · 2x extra"),
                    screen.replace("(Fable)", "(Fable) · 2x"),
                    screen + "\nCurrent week (all models)",
                    screen.split("Current week (Fable)")[0]):
            with self.assertRaises(ValueError):
                panel.parse_panel(bad, self.NOW)

    def test_reset_year_rollover_and_window(self):
        reset = at("2038-01-02T16:00:00Z").timestamp()
        for date in ("Jan 2", "Jan 2, 2038"):
            line = f"Resets {date}, 11am (America/New_York)"
            self.assertEqual(panel.reset_time(line, self.NOW), reset)
        for year in ("202", "02038", "2037", "2039"):
            with self.assertRaises(ValueError):
                panel.reset_time(f"Resets Jan 2, {year}, 11am (America/New_York)", self.NOW)

        limit = "Resets Jan 6, 2038, 3:00pm (UTC)"
        self.assertEqual(panel.reset_time(limit, self.NOW), (self.NOW + timedelta(days=7)).timestamp())
        for line in ("Resets Dec 30, 2037, 3pm (UTC)", limit.replace("3:00", "3:01")):
            with self.assertRaises(ValueError):
                panel.reset_time(line, self.NOW)

    def test_reset_uses_panel_zone_at_new_year(self):
        for start, date, year, clock, zone, expected in [
                ("06:00", "Jan 1", 2038, "12pm", "UTC", "12:00"),
                ("06:00", "Jan 1", 2038, "12pm", "America/New_York", "17:00"),
                # It is still Dec 31 in New York, even though UTC is already in 2038.
                ("02:00", "Dec 31", 2037, "11pm", "America/New_York", "04:00"),
                ("02:00", "Jan 1", 2038, "12am", "America/New_York", "05:00")]:
            now = at(f"2038-01-01T{start}:00Z")
            reset = at(f"2038-01-01T{expected}:00Z")
            for label in (date, f"{date}, {year}"):
                line = f"Resets {label}, {clock} ({zone})"
                with self.subTest(line=line):
                    self.assertEqual(panel.reset_time(line, now), reset.timestamp())

    def test_english_reset_without_locale_parsing(self):
        # Exercise English month and meridiem parsing even on C-only workers.
        with mock.patch.object(panel, "datetime", wraps=datetime) as dates:
            dates.strptime.side_effect = AssertionError("strptime depends on LC_TIME")
            for clock, expected in (("12am", "00:00"), ("09:05am", "09:05"),
                                    ("12pm", "12:00"), ("9:05pm", "21:05")):
                line = f"Resets Jan 02, 2038, {clock} (UTC)"
                self.assertEqual(panel.reset_time(line, self.NOW), at(f"2038-01-02T{expected}:00Z").timestamp())

    def test_invalid_calendar_date_and_clock(self):
        now = at("2038-02-27T00:00:00Z")
        for text in ("Feb 30, 11am", "Feb 28, 0am", "Feb 28, 13pm", "Feb 28, 1:60pm",
                     "Feb 28, 1:5pm", "Foo 28, 11am"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                panel.reset_time(f"Resets {text} (UTC)", now)

    def test_strict_explicit_reset(self):
        for line in ("Resets Jan 2, 2038, 11am (America/New_York) · day 8 of 7",
                     "Resets Jan 2, 2038, 11am (America/New_York) · day 0 of 7",
                     "Resets Jan 2, 2038, 11am (America/New_York) extra",
                     "Resets Jan 2, 2038, 11am (America/Chicago)",
                     "Resets jan 2, 2038, 11am (America/New_York)"):
            with self.subTest(line=line), self.assertRaises(ValueError):
                panel.reset_time(line, self.NOW)

    def test_reset_rejects_dst_gap_and_fold(self):
        for text, start in [("Mar 8, 2037, 2:30am", "2037-03-07T10:00:00Z"),
                            ("Nov 1, 2037, 1:30am", "2037-10-31T10:00:00Z"),
                            # Only the second occurrence is still in the future.
                            ("Nov 1, 2037, 1:30am", "2037-11-01T06:00:00Z"),
                            ("Nov 1, 1:30am", "2037-11-01T06:00:00Z")]:
            with self.subTest(text=text, start=start), self.assertRaises(ValueError):
                panel.reset_time(f"Resets {text} (America/New_York)", at(start))

    def sample(self):
        with mock.patch.object(panel, "capture", return_value=self.SCREEN) as capture, \
                mock.patch.object(panel, "datetime", wraps=datetime) as clock:
            clock.now.side_effect = [self.NOW - timedelta(seconds=1), self.NOW, self.NOW]
            self.assertTrue(panel.refresh(self.env.cfg))
            self.assertFalse(panel.refresh(self.env.cfg))
            capture.assert_called_once()
        path = tu.Store(self.env.cfg).state_path
        saved = tu.load_state(path)
        self.assertNotIn("PRIVATE-SENTINEL", json.dumps(saved))
        self.assertIsNone(saved["last_scan"])
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        return saved

    def test_panel_to_both_readers_without_changing_scan_or_auth(self):
        saved = self.sample()
        with mock.patch.object(panel, "capture", side_effect=AssertionError):
            meters = self.env.json("--now", tu.iso(self.NOW), "meters", "--no-scan")
            self.assertEqual(meters[panel.WEEK]["used_percent"], 43)
            self.assertEqual(meters[panel.FABLE]["used_percent"], 0)
            self.assertEqual(meters[panel.FABLE]["source"], "claude usage panel")
            self.assertIsNone(meters[panel.FABLE]["account_epoch"])
            doc = build(self.env.cfg, self.NOW, scanned=False)
            self.assertEqual({m["id"]: m["used_percent"] for m in doc["meters"]},
                             {panel.FABLE: 0, panel.WEEK: 43})
            self.assertEqual({m["source"] for m in doc["meters"]}, {panel.SOURCE})
            self.assertEqual(tu.load_state(tu.Store(self.env.cfg).state_path), saved)
        self.login.return_value = [1, 2, 4]
        self.assertEqual(build(self.env.cfg, self.NOW)["meters"], [])

    def test_account_clock_and_window_changes(self):
        saved = self.sample()
        cfg = tu.merge(self.env.cfg, {"quota": {"account_scopes": {"anthropic": "second"}}})
        self.assertEqual(tu.display_meters(saved, cfg, self.NOW), {})
        for age in (-1, 1200):
            self.assertEqual(tu.display_meters(saved, self.env.cfg, self.NOW+timedelta(seconds=age)), {})
        later = self.NOW + timedelta(seconds=3)
        old = dict(observed=tu.iso(later), used_percent=17, window_minutes=10080,
                   source="claude statusline rate_limits", resets_at=at("2037-12-31T16:00:00Z").timestamp())
        for change in ({"used_percent": 100}, {"resets_at": old["resets_at"]+60},
                       {"source": "linux-scrape.claude"}, {}):
            state = dict(saved, meters={panel.WEEK: dict(old, **change)})
            meters = tu.display_meters(state, self.env.cfg, later)
            self.assertEqual(panel.FABLE in meters, not change)
            self.assertEqual(meters[panel.WEEK]["used_percent"], change.get("used_percent", 17)
                             if change else 43)
        # A redraw from the prior window cannot supersede a live panel,
        # even at 100%. Seconds within the displayed minute are immaterial.
        for change in ({"used_percent": 100, "resets_at": self.NOW.timestamp()},
                       {"resets_at": old["resets_at"] + 59}):
            state = dict(saved, meters={panel.WEEK: dict(old, **change)})
            meters = tu.display_meters(state, self.env.cfg, later)
            self.assertEqual(meters[panel.WEEK]["used_percent"], 43)
            self.assertIn(panel.FABLE, meters)
        saved["meter_bindings"]["anthropic"]["epoch"] = "new"
        self.assertEqual(tu.display_meters(saved, self.env.cfg, self.NOW), {})

    def test_future_attempt_cannot_wedge_refresh(self):
        write_state(self.env, {}, last_scan=None, claude_panel={"attempt": "2099-12-30T12:00:00Z"})
        self.sample()

    def test_failure_is_redacted_and_rate_limited(self):
        with mock.patch.object(panel, "capture", side_effect=ValueError("PRIVATE-SENTINEL")) as capture:
            rc, out, err = run_cli(self.env, "refresh-claude")
            self.assertEqual((rc, out, err), (1, "", "Claude usage panel unavailable\n"))
            self.assertEqual(run_cli(self.env, "refresh-claude")[0], 75)
            capture.assert_called_once()
        self.assertEqual(self.env.json("meters", "--no-scan"), {})

    def test_private_socket_and_menu_gate(self):
        start = "Safe mode: all customizations are off\nFable 5.2\n❯ "
        menu = "  ❯ /usage   Show session cost, plan usage, and activity stats\n❯ /usage"
        for native in (True, False):
            calls = []
            frames = iter([start, menu if native else "  ❯ /usage   Custom skill\n❯ /usage",
                           self.SCREEN] + [""]*30)

            def invoke(argv, **kwargs):
                calls.append(argv)
                if argv[0] == "claude":
                    return json.dumps(dict(loggedIn=True, authMethod="claude.ai",
                                           apiProvider="firstParty", subscriptionType="max"))
                self.assertNotIn("TMUX", kwargs["env"])
                self.assertEqual(argv[1:3], calls[1][1:3])
                self.assertEqual(argv[1], "-S")
                return next(frames) if "capture-pane" in argv else ""

            with mock.patch.object(subprocess, "check_output", side_effect=invoke), \
                    mock.patch.object(time, "sleep"):
                if native:
                    self.assertEqual(panel.capture(), self.SCREEN)
                else:
                    with self.assertRaises(ValueError):
                        panel.capture()
            self.assertIn("--safe-mode", calls[1])
            self.assertEqual(sum("Enter" in args for args in calls), int(native))
            self.assertEqual(calls[-1][-1], "kill-server")


class Contract(unittest.TestCase):
    def test_vendored_copy_is_pinned(self):
        with open(os.path.join(os.path.dirname(HERE), "quota_contract.py"), "rb") as stream:
            self.assertEqual(hashlib.sha256(stream.read()).hexdigest(), CONTRACT_SHA256)

    def test_labels(self):
        cases = {("anthropic.five_hour", 300): "Claude 5h", ("anthropic.seven_day", 10080): "Claude wk",
                 ("anthropic.seven_day.model.fable", 10080): "Claude wk Fable",
                 ("anthropic.seven_day.model.verylongname", 10080): "Claude wk Veryl",
                 ("openai", 10080): "Codex wk", ("openai.secondary", 300): "Codex 5h",
                 ("openai", None): "Codex", ("openai.secondary", 60): "Codex 2",
                 ("google.third_party", None): "Agy 3p",
                 ("github.actions_minutes", None): "github.actions_"}
        for (mid, window), want in cases.items():
            got = qs.label(mid, window)
            self.assertEqual(got, want, mid)
            self.assertRegex(got, contract.LABEL)


class FixtureSnapshot(unittest.TestCase):
    """The synthetic count fixture day, scanned once."""

    @classmethod
    def setUpClass(cls):
        cls.env = Env()
        materialise(cls.env.home)
        rc, out, err = run_cli(cls.env, "--now", HI, "snapshot")
        assert rc == 0, err
        cls.text, cls.doc = out, strict(json.loads(out))

    @classmethod
    def tearDownClass(cls):
        cls.env.close()

    def setUp(self):
        self.tripwire_path = os.path.join(tu.Store(self.env.cfg).dir, "tripwire.json")

    def tearDown(self):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.tripwire_path)

    def test_validates(self):
        strict(self.doc)
        self.assertTrue(self.doc["store"]["scanned"])
        self.assertEqual(self.doc["store"]["age_seconds"], 0)
        self.assertEqual(self.doc["window_minutes"], 60)
        self.assertTrue(self.doc["seats"])

    def test_seats_agree_with_sessions(self):
        rows = tu.sessions(self.env.cfg, at(HI), 60)
        seats = self.doc["seats"]
        self.assertEqual([s["session"] for s in seats], [r["session"] for r in rows])
        for seat, row in zip(seats, rows):
            self.assertEqual(seat["cached_per_hour"], row["cached_per_hour"])
            self.assertEqual(seat["turns_per_hour"], row["turns_per_hour"])
            self.assertEqual(seat["uncached_per_hour"], row["uncached"])  # 60-minute window: scale 1
            self.assertEqual(seat["output_per_hour"], row["output"])
            self.assertEqual(seat["avg_context"], row["avg_context"])
            self.assertEqual(seat["project"], row["project"])
            self.assertEqual(seat["worktree"], os.path.basename(row["cwd"]))
        sol = next(s for s in seats if s["session"] == FIXTURE_SESSION)
        self.assertEqual(sol["project"], FIXTURE_PROJECT)
        for provider in {s["provider"] for s in seats}:
            share = sum(s["cached_share"] for s in seats if s["provider"] == provider)
            self.assertAlmostEqual(share, 1.0, places=2)
        for project in self.doc["projects"]:
            mine = [s for s in seats if (s["project"], s["provider"]) == (project["project"], project["provider"])]
            self.assertEqual(project["seats"], len(mine))
            self.assertEqual(project["live_seats"], sum(s["live"] for s in mine))
            self.assertAlmostEqual(project["cached_per_hour"], sum(s["cached_per_hour"] for s in mine), delta=len(mine))
        cached = [p["cached_per_hour"] for p in self.doc["projects"]]
        self.assertEqual(cached, sorted(cached, reverse=True))

    def test_window_scales_uncached_and_output(self):
        doc = build(self.env.cfg, at(HI), 30, scanned=False)
        rows = {r["session"]: r for r in tu.sessions(self.env.cfg, at(HI), 30)}
        for seat in doc["seats"]:
            self.assertEqual(seat["uncached_per_hour"], round(rows[seat["session"]]["uncached"] * 2))
            self.assertEqual(seat["output_per_hour"], round(rows[seat["session"]]["output"] * 2))
        self.assertFalse(doc["store"]["scanned"])

    def test_no_full_cwd_anywhere(self):
        self.assertNotIn(self.env.home, self.text)
        self.assertNotIn(self.env.root, self.text)
        for row in tu.sessions(self.env.cfg, at(HI), 60):
            if row["cwd"]:
                self.assertNotIn(row["cwd"], self.text)

    def test_meters_sorted_and_burn_error_named(self):
        # At HI the last synthetic Codex reading (observed after the test time) is
        # ahead of the clock: skipped and named, never emitted bent.
        self.assertEqual(self.doc["meters"], [])
        self.assertEqual(self.doc["errors"]["meters.openai"], "observed after the service clock")
        doc = build(self.env.cfg, at(DAY_END), 60)
        ids = [m["id"] for m in doc["meters"]]
        self.assertEqual(ids, sorted(ids))
        self.assertIn("openai", ids)
        self.assertEqual(doc["errors"].get("meters.burn"), "no calibration history")

    def test_missing_five_hour_meter_gives_null_posture_and_error(self):
        self.assertNotIn("anthropic.five_hour", [m["id"] for m in self.doc["meters"]])
        self.assertIsNone(self.doc["posture"])
        self.assertIn("posture", self.doc["errors"])

    def write_tripwire(self, state):
        with open(self.tripwire_path, "w") as stream:
            json.dump(state, stream) if not isinstance(state, str) else stream.write(state)

    def test_incidents_from_tripwire(self):
        self.write_tripwire({"schema": 2, "digests": {}, "incidents": {
            f"{FIXTURE_SESSION}|turns": {"phase": "breach", "since": "2032-06-15T00:18:00Z", "session": FIXTURE_SESSION,
                                  "project": "demo", "model": "gpt-6-sol", "pane": "%7",
                                  "cwd": "/secret/path", "detail": "400 turns/h > 300", "delivery": "unowned"},
            f"{FIXTURE_SESSION}|weird": {"phase": "breach", "since": "2032-06-15T00:18:00Z", "session": FIXTURE_SESSION,
                                  "delivery": "unowned"},
            "other|broad": {"phase": "breach", "since": "2032-06-15T00:00:00Z", "session": "other",
                            "pane": 12, "detail": "broad searches/60m 5>3, mostly find of /secret/root",
                            "delivery": "unowned"},
            "old|context": {"phase": "recovered", "since": "2032-06-13T00:00:00Z",
                            "recovered": "2032-06-13T01:00:00Z", "session": "old", "delivery": "recovered"},
        }, "history": [{"key": "recent|context", "phase": "recovered", "since": "2032-06-15T00:01:00Z",
                        "recovered": "2032-06-15T00:03:00.5Z", "session": "recent", "delivery": "recovered"}]})
        doc = build(self.env.cfg, at(HI), 60)
        text = json.dumps(doc)
        self.assertNotIn("/secret", text)
        by_key = {i["key"]: i for i in doc["incidents"]}
        self.assertEqual(set(by_key), {f"{FIXTURE_SESSION}|turns", "other|broad", "recent|context"})
        self.assertEqual(by_key["other|broad"]["pane"], None)
        self.assertEqual(by_key["other|broad"]["detail"], "broad searches/60m 5>3")
        self.assertEqual(by_key["recent|context"]["recovered"], "2032-06-15T00:03:00.500Z")
        self.assertIsNone(by_key[f"{FIXTURE_SESSION}|turns"]["recovered"])
        sol = next(s for s in doc["seats"] if s["session"] == FIXTURE_SESSION)
        self.assertEqual(sol["pane"], "%7")
        self.assertEqual(sol["incidents"], ["turns"])
        self.assertNotIn("incidents", doc["errors"])
        # An explicit pane mapping wins over the incident's.
        doc = build(self.env.cfg, at(HI), 60, panes={FIXTURE_SESSION: "%9", "x": "bogus"})
        self.assertEqual(next(s for s in doc["seats"] if s["session"] == FIXTURE_SESSION)["pane"], "%9")

    def test_malformed_tripwire_state(self):
        for bad in ("{not json", json.dumps({"incidents": []})):
            self.write_tripwire(bad)
            doc = build(self.env.cfg, at(HI), 60)
            self.assertEqual(doc["incidents"], [])
            self.assertIn("incidents", doc["errors"])

    def test_panes_failure_is_named(self):
        with mock.patch.object(tw, "session_panes", side_effect=RuntimeError("no tmux")):
            rc, out, _ = run_cli(self.env, "--now", HI, "snapshot", "--no-scan", "--panes")
        self.assertEqual(rc, 0)
        doc = strict(json.loads(out))
        self.assertEqual(doc["errors"]["seats.panes"], "pane lookup failed: RuntimeError")
        self.assertFalse(doc["store"]["scanned"])
        with mock.patch.object(tw, "session_panes", return_value={FIXTURE_SESSION: "%44"}):
            rc, out, _ = run_cli(self.env, "--now", HI, "snapshot", "--no-scan", "--panes")
        sol = next(s for s in json.loads(out)["seats"] if s["session"] == FIXTURE_SESSION)
        self.assertEqual(sol["pane"], "%44")

    def test_snapshot_rejects_bad_window(self):
        rc, out, err = run_cli(self.env, "--now", HI, "snapshot", "--no-scan", "--window", "0")
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("window", err)


class Meters(unittest.TestCase):
    def setUp(self):
        self.env = Env()

    def tearDown(self):
        self.env.close()

    def meter(self, doc, mid):
        return next(m for m in doc["meters"] if m["id"] == mid)

    def test_expired_and_live_meters(self):
        meters = posture_meters()
        meters["openai.secondary"] = {"used_percent": 80, "window_minutes": 300,
                                      "observed": "2026-11-28T01:10:00Z", "resets_at": 1795842000,  # 05:00Z
                                      "source": "codex token_count.rate_limits.secondary"}
        meters["google.third_party"] = {"used_percent": 100.0, "window_minutes": None,
                                        "observed": "2026-11-28T06:00:00Z",
                                        "resets_at": "2026-11-28T08:00:30Z", "source": "agy cli.log quota error"}
        write_state(self.env, meters)
        now = at("2026-11-28T08:00:00Z")
        doc = build(self.env.cfg, now, 60, scanned=False)
        sec = self.meter(doc, "openai.secondary")
        self.assertTrue(sec["expired"])
        self.assertEqual((sec["used_percent"], sec["seconds_to_reset"], sec["allowance_pct_per_hour"]),
                         (None, None, None))
        self.assertEqual(sec["resets_at"], "2026-11-28T05:00:00.000Z")
        self.assertEqual(sec["label"], "Codex 5h")
        five = self.meter(doc, "anthropic.five_hour")
        self.assertFalse(five["expired"])
        self.assertEqual(five["seconds_to_reset"], 7200)
        self.assertEqual(five["allowance_pct_per_hour"], 30.0)  # 60 points over 2 h
        self.assertEqual(five["age_seconds"], 3600)
        self.assertEqual(five["observed_at"], "2026-11-28T07:00:00.000Z")
        agy = self.meter(doc, "google.third_party")
        self.assertEqual(agy["allowance_pct_per_hour"], 0.0)
        self.assertEqual(agy["seconds_to_reset"], 30)
        self.assertIsNotNone(doc["posture"])
        self.assertEqual(doc["posture"], tu.quota_posture(meters, self.env.cfg, now))

    def test_codex_weekly_reading_expires_then_a_fresh_one_is_live(self):
        source = "codex token_count.rate_limits.primary"
        reset = int(at("2032-06-14T07:00:00Z").timestamp())
        next_reset = int((at("2032-06-14T08:05:00Z") + timedelta(days=7)).timestamp())
        for used in (99.0, 100.0):
            with self.subTest(used=used):
                meters = posture_meters(observed="2032-06-14T06:00:00Z")
                meters["anthropic.seven_day"]["resets_at"] = "2032-06-18T10:00:00Z"
                meters["anthropic.five_hour"]["resets_at"] = "2032-06-14T10:00:00Z"
                meters["openai"].update(used_percent=used, resets_at=reset)
                store = write_state(self.env, meters)

                # Before the reset the limit counts, and only 100% is a hard gate.
                doc = build(self.env.cfg, at("2032-06-14T06:30:00Z"), 60)
                self.assertEqual(self.meter(doc, "openai")["used_percent"], used)
                self.assertEqual(doc["posture"]["gated"], {"openai": used == 100, "anthropic": False})

                # After it the usage is unknown. The times and source remain.
                now = at("2032-06-14T08:00:00Z")
                doc = build(self.env.cfg, now, 60)
                self.assertEqual(self.meter(doc, "openai"), {
                    "id": "openai", "provider": "openai", "label": "Codex wk", "window_minutes": 10080,
                    "used_percent": None, "observed_at": "2032-06-14T06:00:00.000Z", "age_seconds": 7200,
                    "resets_at": "2032-06-14T07:00:00.000Z", "expired": True, "seconds_to_reset": None,
                    "allowance_pct_per_hour": None, "burn_pct_per_hour": None, "exhausts_before_reset": None,
                    "source": source})
                posture = doc["posture"]
                self.assertEqual(posture, tu.quota_posture(meters, self.env.cfg, now))
                self.assertEqual(posture["gated"], {"openai": False, "anthropic": False})
                self.assertIsNone(posture["used_percent"]["openai"])
                self.assertIsNone(posture["scores"]["openai"])
                self.assertEqual(posture["staleness"]["expired"], {"openai": 7200})
                # Characterized: the stale fallback takes the sooner reset, which
                # is the one already past, so it still names OpenAI.
                self.assertEqual(posture["provider"], "openai")
                self.assertIn("meter expired without observation (openai 2h old)", posture["reason"])

                # Characterized: only the snapshot hides expired usage. The CLI
                # prints the saved reading, with its unknown account as nulls.
                rc, out, _ = run_cli(self.env, "--now", "2032-06-14T08:00:00Z", "meters", "--no-scan", "--json")
                self.assertEqual(rc, 0)
                self.assertEqual(json.loads(out)["openai"], {
                    "used_percent": used, "window_minutes": 10080, "observed": "2032-06-14T06:00:00Z",
                    "resets_at": reset, "source": source, "account_scope": None, "account_epoch": None})

                # A low reading from the new window replaces it and counts again.
                state = tu.load_state(store.state_path)
                tu.note_meter(state, "openai", at("2032-06-14T08:05:00Z"), {
                    "used_percent": 2, "window_minutes": 10080, "resets_at": next_reset}, source)
                tu.atomic_write(store.state_path, state)
                doc = build(self.env.cfg, at("2032-06-14T08:10:00Z"), 60)
                live = self.meter(doc, "openai")
                self.assertEqual((live["used_percent"], live["expired"], live["observed_at"], live["resets_at"],
                                  live["seconds_to_reset"], live["source"]),
                                 (2.0, False, "2032-06-14T08:05:00.000Z", "2032-06-21T08:05:00.000Z",
                                  7 * 86400 - 300, source))
                posture = doc["posture"]
                self.assertEqual(posture["used_percent"]["openai"], 2.0)
                self.assertAlmostEqual(posture["scores"]["openai"], 98 / (168 - 1 / 12))
                self.assertFalse(posture["gated"]["openai"])
                self.assertFalse(posture["staleness"]["stale"])
                self.assertEqual(posture["staleness"]["expired"], {})
                self.assertEqual(posture["provider"], "openai")
                self.assertIn("higher remaining quota allowance rate", posture["reason"])

    def test_allowance_floor(self):
        meters = posture_meters()
        meters["anthropic.five_hour"]["resets_at"] = "2026-11-28T08:01:00Z"
        meters["openai.secondary"] = {"used_percent": 40, "window_minutes": None, "observed": "2026-11-28T07:00:00Z",
                                      "resets_at": "2026-11-28T08:00:06Z", "source": "s"}
        write_state(self.env, meters)
        doc = build(self.env.cfg, at("2026-11-28T08:00:00Z"), 60)
        self.assertEqual(self.meter(doc, "anthropic.five_hour")["allowance_pct_per_hour"], 240.0)  # 0.25 h floor
        self.assertEqual(self.meter(doc, "openai.secondary")["allowance_pct_per_hour"], 3600.0)  # one-minute floor

    def test_unusable_meter_is_skipped_and_named(self):
        meters = posture_meters()
        meters["openai.secondary"] = {"used_percent": "lots", "observed": "2026-11-28T07:00:00Z"}
        meters["Weird"] = {"used_percent": 1, "observed": "2026-11-28T07:00:00Z", "source": "s"}
        meters["anthropic.seven_day.model.x"] = {"used_percent": 1, "window_minutes": 10080,
                                                 "observed": "2026-11-28T07:00:00Z", "resets_at": "soon",
                                                 "source": "s"}
        write_state(self.env, meters, meter_errors={"anthropic": "invalid newest Claude weekly rate_limits.seven_day"})
        doc = build(self.env.cfg, at("2026-11-28T08:00:00Z"), 60)
        ids = [m["id"] for m in doc["meters"]]
        self.assertEqual(ids, ["anthropic.five_hour", "anthropic.seven_day", "openai"])
        for key in ("meters.openai.secondary", "meters.malformed", "meters.anthropic.seven_day.model.x"):
            self.assertIn(key, doc["errors"])
        self.assertEqual(doc["errors"]["meters.anthropic"], "invalid newest Claude weekly rate_limits.seven_day")

    def test_burn_from_calibration(self):
        meters = posture_meters()
        write_state(self.env, meters)
        reset = 1796205600  # 2026-12-02T10:00:00Z
        rows = []
        for ts, used in (("2026-11-28T05:00:00Z", 10), ("2026-11-28T07:00:00Z", 14)):
            rows.append({"ts": ts, "tokens": {}, "meters": {"anthropic.seven_day": {
                "used_percent": used, "observed": ts, "resets_at": reset, "window_minutes": 10080}}})
        with open(calibrate.path_of(self.env.cfg), "w") as stream:
            stream.writelines(json.dumps(r) + "\n" for r in rows)
        doc = build(self.env.cfg, at("2026-11-28T08:00:00Z"), 60)
        week = self.meter(doc, "anthropic.seven_day")
        self.assertEqual(week["burn_pct_per_hour"], 2.0)
        self.assertTrue(week["exhausts_before_reset"])  # 86 points at 2/h is 43 h, inside 4 days
        self.assertIsNone(self.meter(doc, "openai")["burn_pct_per_hour"])
        self.assertNotIn("meters.burn", doc["errors"])
        with mock.patch.object(calibrate, "burn", side_effect=ZeroDivisionError("boom")):
            doc = build(self.env.cfg, at("2026-11-28T08:00:00Z"), 60)
        self.assertEqual(doc["errors"]["meters.burn"], "burn calculation failed")
        self.assertIsNone(self.meter(doc, "anthropic.seven_day")["burn_pct_per_hour"])

    def test_malformed_state_still_prints_a_valid_snapshot(self):
        store = tu.Store(self.env.cfg)
        store.ensure()
        with open(store.state_path, "w") as stream:
            stream.write("{broken")
        rc, out, _ = run_cli(self.env, "--now", "2026-11-28T08:00:00Z", "snapshot", "--no-scan")
        self.assertEqual(rc, 0)
        doc = strict(json.loads(out))
        self.assertEqual(doc["meters"], [])
        self.assertIn("meters", doc["errors"])
        self.assertIsNone(doc["store"]["age_seconds"])

    def test_no_state_file_has_no_age(self):
        doc = build(self.env.cfg, at("2026-11-28T08:00:00Z"), 60)
        self.assertIsNone(doc["store"]["age_seconds"])
        self.assertIsNone(doc["posture"])
        self.assertIn("posture", doc["errors"])

    def test_store_age_falls_back_to_mtime_and_observe_pins_it(self):
        store = write_state(self.env, posture_meters())  # an older store: no last_scan key
        scanned = at("2026-11-28T07:30:00Z").timestamp()
        os.utime(store.state_path, (scanned, scanned))
        now = at("2026-11-28T08:00:00Z")
        self.assertEqual(build(self.env.cfg, now, 60)["store"]["age_seconds"], 1800)
        result = qs.observe(self.env.cfg, observation("2026-11-28T07:59:00Z", [
            {"id": "openai.secondary", "used_percent": 5, "window_minutes": 300, "resets_at": None}]), now)
        self.assertEqual(result["accepted"], ["openai.secondary"])
        self.assertNotEqual(os.stat(store.state_path).st_mtime, scanned)  # the write moved the mtime
        self.assertEqual(tu.load_state(store.state_path)["last_scan"], "2026-11-28T07:30:00.000Z")
        self.assertEqual(build(self.env.cfg, now, 60)["store"]["age_seconds"], 1800)
        # A completed scan takes over from the pinned mtime.
        with mock.patch.object(tu.time, "monotonic", return_value=1000.0):
            rc, _, err = run_cli(self.env, "--now", "2026-11-28T07:50:00Z", "scan")
        self.assertEqual(rc, 0, err)
        self.assertEqual(build(self.env.cfg, now, 60)["store"]["age_seconds"], 600)

    def test_reads_do_not_wait_for_the_store_lock(self):
        store = write_state(self.env, posture_meters())
        now = "2026-11-28T08:00:00Z"
        scanned = at(now).timestamp()
        os.utime(store.state_path, (scanned, scanned))
        holder = subprocess.Popen([sys.executable, "-c", (
            "import fcntl, os, sys, time\n"
            "fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            "print('held', flush=True)\n"
            "time.sleep(60)\n"), os.path.join(store.dir, "lock")], stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "held")
            probe = os.open(os.path.join(store.dir, "lock"), os.O_RDWR)
            try:
                with self.assertRaises(BlockingIOError):  # the lock really is held, as by a scan
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(probe)
            for argv in (("meters", "--json"), ("snapshot", "--no-scan"), ("posture", "--no-scan", "--json")):
                started = time.monotonic()
                rc, out, err = run_cli(self.env, "--now", now, *argv)
                self.assertEqual(rc, 0, err)
                self.assertLess(time.monotonic() - started, 5, argv)  # a scan would wait up to 120 s
                json.loads(out)
        finally:
            holder.kill()
            holder.wait()

    def test_store_age_is_time_since_scan_not_observation(self):
        clock = itertools.chain([1000.0, 1000.0], itertools.repeat(1000.25))
        with mock.patch.object(tu.time, "monotonic", side_effect=lambda: next(clock)):
            rc, _, err = run_cli(self.env, "--now", "2026-11-28T07:00:00Z", "scan")
        self.assertEqual(rc, 0, err)

        now = at("2026-11-28T08:00:00.249Z")
        result = qs.observe(self.env.cfg, observation("2026-11-28T07:59:00Z", [
            {"id": "anthropic.seven_day.model.fable", "used_percent": 5, "window_minutes": None,
             "resets_at": None}]), now)
        self.assertEqual(result["accepted"], ["anthropic.seven_day.model.fable"])
        store = tu.Store(self.env.cfg)
        self.assertEqual(tu.load_state(store.state_path)["last_scan"], "2026-11-28T07:00:00.250Z")

        # The whole-second age increases one millisecond later, using scan completion.
        self.assertEqual(build(self.env.cfg, now, 60)["store"]["age_seconds"], 3599)
        boundary = now + timedelta(milliseconds=1)
        self.assertEqual(build(self.env.cfg, boundary, 60)["store"]["age_seconds"], 3600)


class ProducerRules(unittest.TestCase):
    """Validate producer privacy, consistency, and diagnostic reasons."""
    NOW = "2026-11-28T08:00:00Z"

    def setUp(self):
        self.env = Env()
        self.now = at(self.NOW)
        self.store = tu.Store(self.env.cfg)
        self.store.ensure()

    def tearDown(self):
        self.env.close()

    def turn(self, sid, model="claude-opus-5-5", cwd=None, provider="anthropic", i=0):
        ts = tu.iso(self.now - timedelta(minutes=5 + i))
        return {"k": f"t:{sid}:{i}", "ts": ts, "p": provider, "sid": sid, "model": model,
                "cwd": cwd if cwd is not None else f"{self.env.home}/Projects/proj/wt", "n": 1,
                "cached": 100, "unc": 1, "cw": 0, "out": 1, "ctx": 101}

    def test_names_sanitised_and_bad_sessions_dropped(self):
        self.store.append([
            self.turn("good-1", model="vendor/model\x07x" + "m" * 200),
            self.turn("bad id with spaces", i=1),
            self.turn("x" * 200, i=2),
            self.turn("good-2", cwd=f"{self.env.home}/Projects/p\x01q/work\ttree", i=3),
            self.turn("good-3", model="", cwd=f"{self.env.home}/Projects/" + "P" * 70 + "/w\\t" + "W" * 70, i=4),
        ])
        doc = build(self.env.cfg, self.now, 60)
        seats = {s["session"]: s for s in doc["seats"]}
        self.assertEqual(set(seats), {"good-1", "good-2", "good-3"})
        self.assertEqual(seats["good-3"]["model"], "?")
        self.assertEqual(seats["good-3"]["project"], "P" * 55 + "~" + sha8("P" * 70))
        self.assertEqual(seats["good-3"]["worktree"], ("w_t" + "W" * 70)[:55] + "~" + sha8("w\\t" + "W" * 70))
        self.assertEqual(doc["errors"]["seats.dropped"], "2 seats failed validation")
        self.assertEqual(seats["good-1"]["model"],
                         ("vendor_model_x" + "m" * 200)[:55] + "~" + sha8("vendor/model\x07x" + "m" * 200))
        self.assertEqual(seats["good-2"]["project"], "p_q~" + sha8("p\x01q"))
        self.assertEqual(seats["good-2"]["worktree"], "work_tree~" + sha8("work\ttree"))
        self.assertNotIn(self.env.home, json.dumps(doc))

    def meters_case(self, meters):
        write_state(self.env, meters)
        return build(self.env.cfg, self.now, 60)

    def test_inconsistent_readings_are_skipped_with_fixed_reasons(self):
        base = {"used_percent": 10, "observed": "2026-11-28T07:00:00Z", "source": "s"}
        doc = self.meters_case({
            "openai": dict(base, window_minutes=300, resets_at="2026-11-28T09:00:00Z"),
            "anthropic.five_hour": dict(base, window_minutes=10080, resets_at="2026-11-28T09:00:00Z"),
            "anthropic.seven_day": dict(base, window_minutes=10080, resets_at="2026-12-28T00:00:00Z"),
            "anthropic.seven_day.model.fable": dict(base, window_minutes=10080,
                                                    resets_at="2026-11-28T06:00:00Z"),
            "openai.secondary": dict(base, window_minutes=300, resets_at="2026-11-28T06:00:00Z",
                                     source="/home/u/person-1/rollout.jsonl"),
            "google.third_party": dict(base, window_minutes=None, observed="2026-11-28T08:10:00Z",
                                       resets_at=None),
        })
        self.assertEqual(doc["meters"], [])
        self.assertEqual({k: v for k, v in doc["errors"].items() if k.startswith("meters.") and k != "meters.burn"}, {
            "meters.openai": "window is not the id's 10080 minutes",
            "meters.anthropic.five_hour": "window is not the id's 300 minutes",
            "meters.anthropic.seven_day": "reset more than one window after the observation",
            "meters.anthropic.seven_day.model.fable": "reset not after the observation",
            "meters.openai.secondary": "reset not after the observation",
            "meters.google.third_party": "observed after the service clock",
        })
        self.assertNotIn("/home", json.dumps(doc))

    def test_expired_meter_carries_only_its_times(self):
        reset = "2032-06-14T07:00:00Z"
        write_state(self.env, {"anthropic.seven_day": {
            "used_percent": 50, "window_minutes": 10080, "observed": "2032-06-13T00:00:00Z",
            "resets_at": reset, "source": "s"}})
        rows = [{"ts": ts, "tokens": {}, "meters": {"anthropic.seven_day": {
            "used_percent": used, "observed": ts, "resets_at": int(at(reset).timestamp()),
            "window_minutes": 10080}}}
            for ts, used in (("2032-06-14T04:00:00Z", 10), ("2032-06-14T06:30:00Z", 30))]
        with open(calibrate.path_of(self.env.cfg), "w") as stream:
            stream.writelines(json.dumps(r) + "\n" for r in rows)
        m = build(self.env.cfg, at("2032-06-14T08:00:00Z"), 60)["meters"][0]
        self.assertTrue(m["expired"])
        self.assertEqual([m[k] for k in ("used_percent", "seconds_to_reset", "allowance_pct_per_hour",
                                         "burn_pct_per_hour", "exhausts_before_reset")], [None] * 5)
        self.assertEqual(m["age_seconds"], 32 * 3600)

    def test_error_text_never_names_a_file(self):
        secret = os.path.join(self.env.root, "state")
        with open(self.store.state_path, "w") as stream:
            stream.write('{"schema": 999}')
        with open(os.path.join(self.store.dir, "tripwire.json"), "w") as stream:
            stream.write('{"incidents": []}')
        rc, out, err = run_cli(self.env, "--now", self.NOW, "snapshot")  # the scan fails too
        self.assertEqual(rc, 0, err)
        doc = strict(json.loads(out))
        self.assertNotIn(secret, out)
        self.assertNotIn("/", "".join(doc["errors"].values()))
        self.assertEqual(doc["errors"]["store"], "scan failed: state or config unreadable")
        self.assertEqual(doc["errors"]["meters"], "state file unreadable")
        self.assertEqual(doc["errors"]["incidents"], "tripwire state malformed")
        for key in doc["errors"]:
            self.assertRegex(key, contract.ERROR_KEY)

    def test_error_keys_and_reasons_are_forced_to_fit(self):
        errors = {}
        qs.put_error(errors, "meters.Bad Id!", "x/y")
        qs.put_error(errors, "bogus.part", "line one\nline two")
        qs.put_error(errors, "seats.panes", "r" * 201)
        self.assertEqual(errors, {"meters.bad_id_": "failed", "store.part": "failed", "seats.panes": "failed"})

    def test_scan_lock_timeout_reason(self):
        self.assertEqual(qs.scan_failure(SystemExit("token-usage: another scan holds the lock")),
                         "scan failed: lock timeout")
        self.assertEqual(qs.scan_failure(OSError(f"{self.env.root}/x: denied")),
                         "scan failed: a source or the store is unreadable")

    def test_incident_rows_are_made_to_fit(self):
        write_state(self.env, {})
        with open(os.path.join(self.store.dir, "tripwire.json"), "w") as stream:
            json.dump({"incidents": {
                "s1|turns": {"phase": "breach", "since": "2026-11-28T07:00:00Z", "session": "s1",
                             "recovered": "2026-11-28T06:00:00Z", "pane": "12",
                             "detail": "turns/h 315>300", "project": "a/b", "model": "m"},
                "s2|cached": {"phase": "breach", "since": "2026-11-28T07:00:00Z", "session": "bad id",
                              "pane": "%3", "detail": "cached/h 61.0M>60.0M"},
                "s3|context": {"phase": "breach", "since": "2026-11-28T07:00:00Z", "session": "s3",
                               "detail": "avg ctx 127.8k-387.5k>100.0k for 30m"},
                "s4|cached": {"phase": "breach", "since": "2026-11-28T07:00:00Z", "session": "s4",
                              "detail": "cached/h lots, see /home/u/x"},
                "s5|turns": {"phase": "breach", "since": "2026-11-28T07:00:00Z",
                             "detail": "turns/h 315>300"},
                "s6|turns": {"phase": "breach", "since": "2026-11-28T07:30:00Z", "session": "s6",
                             "detail": "turns/h 400>300"},
            }, "history": [
                {"key": "s6|turns", "phase": "recovered", "session": "s6", "since": "2026-11-28T05:00:00Z",
                 "recovered": "2026-11-28T06:00:00Z", "detail": "turns/h 310>300"},
            ]}, stream)
        doc = build(self.env.cfg, self.now, 60)
        by_key = {i["key"]: i for i in doc["incidents"]}
        self.assertEqual(set(by_key), {"s1|turns", "s3|context", "s4|cached", "s6|turns"})
        self.assertEqual(doc["errors"]["incidents.dropped"], "2 incidents without a usable session key")
        self.assertEqual(by_key["s1|turns"]["recovered"], None)  # stale value on a breach
        self.assertEqual(by_key["s1|turns"]["pane"], None)
        self.assertEqual(by_key["s1|turns"]["detail"], "turns/h 315>300")
        self.assertEqual(by_key["s1|turns"]["project"], "a_b~" + sha8("a/b"))
        self.assertEqual(by_key["s3|context"]["detail"], "avg ctx 127.8k-387.5k>100.0k for 30m")
        self.assertIsNone(by_key["s4|cached"]["detail"])  # not the condition's numeric form
        self.assertEqual((by_key["s6|turns"]["phase"], by_key["s6|turns"]["detail"]),
                         ("breach", "turns/h 400>300"))  # the open record beats its history

    def test_posture_invariants(self):
        write_state(self.env, posture_meters())
        good = tu.quota_posture(posture_meters(), self.env.cfg, self.now)
        gated = dict(good, gated={"openai": True, "anthropic": False}, provider="openai")
        both = dict(good, gated={"openai": True, "anthropic": True}, provider="anthropic")
        none_wrongly = dict(good, gated={"openai": False, "anthropic": False}, provider="none")
        for bad in (gated, both, none_wrongly):
            with mock.patch.object(tu, "quota_posture", return_value=bad):
                doc = build(self.env.cfg, self.now, 60)
            self.assertIsNone(doc["posture"])
            self.assertEqual(doc["errors"]["posture"], "posture failed validation")

    def test_allowance_and_exhausts_are_the_contracts(self):
        meters = posture_meters()
        meters["anthropic.five_hour"]["resets_at"] = "2026-11-28T09:13:17Z"
        write_state(self.env, meters)
        rows = [{"ts": ts, "tokens": {}, "meters": {
            "anthropic.seven_day": {"used_percent": used, "observed": ts,
                                    "resets_at": "2026-12-02T10:00:00Z", "window_minutes": 10080},
            "openai": {"used_percent": 15, "observed": ts, "resets_at": "2026-12-04T02:00:00Z",
                       "window_minutes": 10080}}}
            for ts, used in (("2026-11-28T05:00:00Z", 62), ("2026-11-28T07:00:00Z", 62))]
        with open(calibrate.path_of(self.env.cfg), "w") as stream:
            stream.writelines(json.dumps(r) + "\n" for r in rows)
        doc = build(self.env.cfg, self.now, 60)
        for m in doc["meters"]:
            left = (at(m["resets_at"]) - self.now).total_seconds()
            self.assertAlmostEqual(m["allowance_pct_per_hour"],
                                   contract.allowance(m["used_percent"], left, m["window_minutes"]), places=3)
        week = next(m for m in doc["meters"] if m["id"] == "anthropic.seven_day")
        self.assertEqual(week["burn_pct_per_hour"], 0.0)
        self.assertIs(week["exhausts_before_reset"], False)  # a flat burn never exhausts: False, not null
        five = next(m for m in doc["meters"] if m["id"] == "anthropic.five_hour")
        self.assertIsNone(five["burn_pct_per_hour"])
        self.assertIsNone(five["exhausts_before_reset"])

    def test_session_length_limits(self):
        self.store.append([
            self.turn("s" * 64, i=0),
            self.turn("s" * 65, i=1),
            self.turn("p" * 64, i=2) | {"agent": "a" * 64},
            self.turn("q" * 64, i=3) | {"agent": "a" * 65},
            self.turn("\u0661\u0662", i=4),  # Arabic-Indic digits are not [0-9]
        ])
        with open(os.path.join(self.store.dir, "tripwire.json"), "w") as stream:
            json.dump({"incidents": {
                ("i" * 64) + "|turns": {"phase": "breach", "since": "2026-11-28T07:00:00Z",
                                        "session": "i" * 64, "detail": "turns/h 315>300"},
                ("j" * 65) + "|turns": {"phase": "breach", "since": "2026-11-28T07:00:00Z",
                                        "session": "j" * 65, "detail": "turns/h 315>300"},
            }, "history": []}, stream)
        doc = build(self.env.cfg, self.now, 60)
        self.assertEqual({s["session"] for s in doc["seats"]}, {"s" * 64, "p" * 64 + "/" + "a" * 64})
        self.assertEqual(doc["errors"]["seats.dropped"], "3 seats failed validation")
        self.assertEqual([i["session"] for i in doc["incidents"]], ["i" * 64])
        self.assertEqual(doc["errors"]["incidents.dropped"], "1 incidents without a usable session key")

    def test_names_the_producer_has_to_change(self):
        self.assertNotEqual(qs.clean_name("a\\b"), qs.clean_name("a_b"))
        self.assertEqual(qs.clean_name("a_b"), "a_b")                    # needed no change
        self.assertEqual(qs.clean_name("a\\b"), "a_b~" + sha8("a\\b"))
        one, two = "n" * 79 + "1", "n" * 79 + "2"
        self.assertNotEqual(qs.clean_name(one), qs.clean_name(two))
        self.assertEqual({len(qs.clean_name(one)), len(qs.clean_name(two))}, {64})
        self.assertEqual(qs.clean_name(one), qs.clean_name(one))
        self.assertEqual(qs.clean_name("k" * 64), "k" * 64)
        self.assertEqual(qs.clean_name("k" * 65), "k" * 55 + "~" + sha8("k" * 65))
        self.assertEqual((qs.clean_name(""), qs.clean_name(None), qs.clean_name("", empty="")), ("?", "?", ""))
        self.assertRegex(qs.clean_name("\ud800x/"), contract.NAME)  # a lone surrogate from JSON
        # '~' is reserved for the hash suffix: a directory literally named like
        # a generated label is itself changed, so it cannot collide with it.
        self.assertEqual(qs.clean_name("a_b~1a2b3c4d"), "a_b_1a2b3c4d~" + sha8("a_b~1a2b3c4d"))
        self.assertNotEqual(qs.clean_name("a_b~1a2b3c4d"), qs.clean_name("a\\b"))
        self.assertEqual(qs.clean_name("~"), "_~" + sha8("~"))
        # An undecodable directory byte (0xff) arrives as U+DCFF; the hash is of the bytes on disk.
        undecodable = os.fsdecode(b"proj\xffx")
        self.assertEqual(qs.clean_name(undecodable),
                         "proj_x~" + hashlib.sha256(b"proj\xffx").hexdigest()[:8])
        for name in ("a\\b", "a_b~1a2b3c4d", undecodable, "n" * 80, "plain"):
            self.assertRegex(qs.clean_name(name), contract.NAME)

    def test_long_projects_sharing_a_prefix_stay_two_rows(self):
        root = f"{self.env.home}/Projects/"
        self.store.append([self.turn("s1", cwd=root + "q" * 79 + "1/wt", i=0),
                           self.turn("s2", cwd=root + "q" * 79 + "2/wt", i=1),
                           self.turn("s3", cwd=root + "q" * 79 + "2/wt2", i=2)])
        doc = build(self.env.cfg, self.now, 60)
        rows = {p["project"]: p["seats"] for p in doc["projects"]}
        self.assertEqual(rows, {qs.clean_name("q" * 79 + "1"): 1, qs.clean_name("q" * 79 + "2"): 2})
        self.assertEqual(len(doc["projects"]), 2)

    def test_undecodable_directory_name_in_a_seat(self):
        raw = os.fsdecode(b"bad\xffdir")
        self.store.append([self.turn("s1", cwd=f"{self.env.home}/Projects/{raw}/{raw}-wt", model="m~1")])
        seat = build(self.env.cfg, self.now, 60)["seats"][0]
        self.assertEqual(seat["project"], "bad_dir~" + hashlib.sha256(b"bad\xffdir").hexdigest()[:8])
        self.assertEqual(seat["worktree"], "bad_dir-wt~" + hashlib.sha256(b"bad\xffdir-wt").hexdigest()[:8])
        self.assertEqual(seat["model"], "m_1~" + sha8("m~1"))

    def test_detail_numbers_may_carry_b(self):
        write_state(self.env, {})
        with open(os.path.join(self.store.dir, "tripwire.json"), "w") as stream:
            json.dump({"incidents": {"s1|cached": {
                "phase": "breach", "since": "2026-11-28T07:00:00Z", "session": "s1",
                "detail": "cached/h " + tu.human(1_234_000_000) + ">" + tu.human(60_000_000)}}, "history": []}, stream)
        inc = build(self.env.cfg, self.now, 60)["incidents"][0]
        self.assertEqual(inc["detail"], "cached/h 1.2B>60.0M")

    def test_new_meter_bounds(self):
        base = {"used_percent": 10, "observed": "2026-11-28T07:00:00Z", "source": "s"}
        doc = self.meters_case({
            "openai.secondary": dict(base, window_minutes=10080, resets_at="2026-12-01T00:00:00Z"),
            "google.third_party": dict(base, window_minutes=None, resets_at="2027-01-05T00:00:00Z"),
            "anthropic.five_hour": dict(base, window_minutes=300, resets_at="2026-11-28T09:00:00Z",
                                        source="s" * 65),
        })
        self.assertEqual([m["id"] for m in doc["meters"]], ["anthropic.five_hour"])
        self.assertEqual(doc["meters"][0]["source"], "unknown source")  # a 65-character saved source
        self.assertEqual(doc["errors"]["meters.openai.secondary"], "weekly Codex window stored as openai.secondary")
        self.assertEqual(doc["errors"]["meters.google.third_party"], "reset more than 31 days after the observation")

    def test_reason_runs_and_fixed_phrases(self):
        errors = {}
        qs.put_error(errors, "store", "x" * 49)
        qs.put_error(errors, "seats", "x" * 48)
        self.assertEqual(errors, {"store": "failed", "seats": "x" * 48})
        phrases = [v for k, v in vars(qs).items() if k.startswith("R_")] + [
            qs.LOCK_BUSY, qs.scan_failure(SystemExit()), qs.scan_failure(ValueError()),
            qs.scan_failure(OSError()), qs.scan_failure(KeyError()),
            "pane lookup failed: RuntimeError", "999 seats failed validation",
            "999 incidents without a usable session key"]
        for mid in ("anthropic.seven_day", "openai.secondary", "google.third_party"):
            phrases.append(qs.meter_problem(mid, {"used_percent": 1, "window_minutes": 10080,
                                                  "observed": "2026-11-28T07:00:00Z",
                                                  "resets_at": "2027-06-01T00:00:00Z", "source": "s"},
                                            self.now))
        for phrase in phrases:
            self.assertRegex(phrase, contract.REASON)

    def test_posture_that_fails_the_contract_is_null(self):
        write_state(self.env, posture_meters())
        good = tu.quota_posture(posture_meters(), self.env.cfg, self.now)
        bad = dict(good, reason="see /etc/passwd")
        with mock.patch.object(tu, "quota_posture", return_value=bad):
            doc = build(self.env.cfg, self.now, 60)
        self.assertIsNone(doc["posture"])
        self.assertEqual(doc["errors"]["posture"], "posture failed validation")
        self.assertIsNotNone(build(self.env.cfg, self.now, 60)["posture"])

    def test_posture_reasons_pass_in_every_branch(self):
        cases = []
        for used5 in (40, 95):
            for openai_used in (15, 100):
                for observed in ("2026-11-28T07:00:00Z", "2026-11-27T20:00:00Z"):
                    m = posture_meters(observed)
                    m["anthropic.five_hour"]["used_percent"] = used5
                    m["openai"]["used_percent"] = openai_used
                    cases.append(m)
        expired = posture_meters()
        expired["anthropic.five_hour"]["resets_at"] = "2026-11-28T07:30:00Z"
        cases.append(expired)
        for meters in cases:
            posture = tu.quota_posture(meters, self.env.cfg, self.now)
            self.assertTrue(qs._fits(generated_at=self.NOW, posture=posture), posture["reason"])
            self.assertNotIn("/", posture["reason"])

    def test_label_has_no_colon(self):
        self.assertEqual(qs.label("github.a_b", None), "github.a_b")
        self.assertNotIn(":", qs.label("anthropic.seven_day.model.x", 10080))


class Observe(unittest.TestCase):
    NOW = "2026-11-28T08:00:00Z"

    def setUp(self):
        self.env = Env()
        self.store = write_state(self.env, posture_meters())
        self.now = at(self.NOW)

    def tearDown(self):
        self.env.close()

    def state_bytes(self):
        with open(self.store.state_path, "rb") as stream:
            return stream.read()

    def saved(self):
        """Every stored reading: the legacy table and the quota-only one."""
        state = tu.load_state(self.store.state_path)
        return dict(state.get("quota_meters", {}), **state["meters"])

    def test_accept_then_ignore(self):
        doc = observation("2026-11-28T07:59:00Z", [
            {"id": "anthropic.seven_day", "used_percent": 63, "window_minutes": 10080,
             "resets_at": "2026-12-02T10:00:00Z"},
            {"id": "anthropic.seven_day.model.fable", "used_percent": 66.5, "window_minutes": None,
             "resets_at": "2026-12-02T10:00:00Z"}])
        self.assertEqual(qs.observe(self.env.cfg, doc, self.now),
                         {"accepted": ["anthropic.seven_day", "anthropic.seven_day.model.fable"], "ignored": []})
        fable = self.saved()["anthropic.seven_day.model.fable"]
        self.assertEqual(fable["source"], "linux-scrape.claude")
        self.assertEqual(fable["observed"], "2026-11-28T07:59:00.000Z")
        self.assertEqual(fable["window_minutes"], 10080)  # fixed by the id
        self.assertEqual(fable["used_percent"], 66.5)
        self.assertEqual(set(fable), {"observed", "used_percent", "window_minutes", "resets_at", "source"})
        before = self.state_bytes()
        # The same reading again, and an older one: both ignored, nothing written.
        self.assertEqual(qs.observe(self.env.cfg, doc, self.now)["ignored"],
                         ["anthropic.seven_day", "anthropic.seven_day.model.fable"])
        older = observation("2026-11-28T07:30:00Z", [
            {"id": "anthropic.seven_day.model.fable", "used_percent": 1, "window_minutes": 10080,
             "resets_at": None},
            {"id": "openai.secondary", "used_percent": 3, "window_minutes": 300, "resets_at": None}])
        self.assertEqual(qs.observe(self.env.cfg, older, self.now),
                         {"accepted": ["openai.secondary"], "ignored": ["anthropic.seven_day.model.fable"]})
        self.assertEqual(self.saved()["anthropic.seven_day.model.fable"]["used_percent"], 66.5)
        self.assertNotEqual(before, self.state_bytes())  # openai.secondary was new
        snap = build(self.env.cfg, self.now, 60)
        self.assertEqual(next(m for m in snap["meters"] if m["id"] == "anthropic.seven_day")["source"],
                         "linux-scrape.claude")

    def test_rejections_change_nothing(self):
        before = self.state_bytes()
        mtime = os.stat(self.store.state_path).st_mtime_ns
        good = {"id": "anthropic.seven_day", "used_percent": 1, "window_minutes": 10080, "resets_at": None}
        cases = {
            "future": observation("2026-11-28T08:06:00Z", [good]),
            "stale": observation("2026-11-27T07:59:00Z", [good]),
            "bad id": observation(self.NOW, [good, dict(good, id="anthropic.Seven")]),
            "unknown provider": observation(self.NOW, [dict(good, id="acme.week")]),
            "bad percent": observation(self.NOW, [dict(good, used_percent=100.5)]),
            "bool percent": observation(self.NOW, [dict(good, used_percent=True)]),
            "reset before observed": observation(self.NOW, [dict(good, resets_at="2026-11-28T07:00:00Z")]),
            "schema": dict(observation(self.NOW, [good]), schema="quota-observation/2"),
            "window contradicts id": observation(self.NOW, [dict(good, window_minutes=300)]),
            "openai window": observation(self.NOW, [dict(good, id="openai", window_minutes=300)]),
            "five-hour window": observation(self.NOW, [dict(good, id="anthropic.five_hour", window_minutes=10080)]),
            "scoped window": observation(self.NOW, [dict(good, id="anthropic.seven_day.model.fable",
                                                         window_minutes=300)]),
            "empty": observation(self.NOW, []),
            "unknown key": dict(observation(self.NOW, [good]), note="hi"),
            "unknown meter key": observation(self.NOW, [dict(good, extra=1)]),
            "bare provider id": observation(self.NOW, [dict(good, id="anthropic")]),
            "reset too far": observation(self.NOW, [dict(good, resets_at="2026-12-28T00:00:00Z")]),
        }
        for name, doc in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                qs.observe(self.env.cfg, doc, self.now)
        self.assertEqual(self.state_bytes(), before)
        self.assertEqual(os.stat(self.store.state_path).st_mtime_ns, mtime)

    def test_null_window_stored_as_the_defined_value(self):
        meters = [{"id": mid, "used_percent": pct, "window_minutes": None, "resets_at": reset}
                  for mid, pct, reset in (("openai", 20, "2026-12-04T02:00:00Z"),
                                          ("anthropic.seven_day", 63, "2026-12-02T10:00:00Z"),
                                          ("anthropic.five_hour", 45, "2026-11-28T10:00:00Z"),
                                          ("anthropic.seven_day.model.fable", 66, None),
                                          ("openai.secondary", 3, None))]
        result = qs.observe(self.env.cfg, observation("2026-11-28T07:59:00Z", meters), self.now)
        self.assertEqual(len(result["accepted"]), 5)
        saved = self.saved()
        self.assertEqual({mid: saved[mid]["window_minutes"] for mid in result["accepted"]},
                         {"openai": 10080, "anthropic.seven_day": 10080, "anthropic.five_hour": 300,
                          "anthropic.seven_day.model.fable": 10080, "openai.secondary": None})
        posture = tu.quota_posture(saved, self.env.cfg, self.now)
        self.assertEqual(posture["used_percent"], {"openai": 20.0, "anthropic": 63.0})
        rc, out, err = run_cli(self.env, "--now", self.NOW, "posture", "--no-scan", "--json")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["used_percent"], {"openai": 20.0, "anthropic": 63.0})
        self.assertEqual(run_cli(self.env, "--now", self.NOW, "meters", "--no-scan", "--check")[0], 0)
        snap = build(self.env.cfg, self.now, 60)
        self.assertIsNotNone(snap["posture"])
        self.assertEqual(next(m for m in snap["meters"] if m["id"] == "openai")["label"], "Codex wk")

    def test_observed_time_is_clamped_to_the_service_clock(self):
        ahead = observation("2026-11-28T08:04:00Z", [
            {"id": "openai.secondary", "used_percent": 9, "window_minutes": 300, "resets_at": None}])
        self.assertEqual(qs.observe(self.env.cfg, ahead, self.now)["accepted"], ["openai.secondary"])
        self.assertEqual(self.saved()["openai.secondary"]["observed"], "2026-11-28T08:00:00.000Z")
        # A native reading a minute later now wins, as it should.
        later = observation("2026-11-28T08:01:00Z", [
            {"id": "openai.secondary", "used_percent": 10, "window_minutes": 300, "resets_at": None}])
        self.assertEqual(qs.observe(self.env.cfg, later, at("2026-11-28T08:01:00Z"))["accepted"],
                         ["openai.secondary"])

    def test_busy_store_is_a_retry_not_a_rejection(self):
        doc = observation("2026-11-28T07:59:00Z", [
            {"id": "openai.secondary", "used_percent": 9, "window_minutes": 300, "resets_at": None}])
        lock = self.store.lock()
        try:
            with self.assertRaises(qs.StoreBusy) as caught:
                qs.observe(self.env.cfg, doc, self.now, lock_timeout=0.2)
        finally:
            os.close(lock)
        self.assertIn("store lock", str(caught.exception))
        with open(self.store.state_path, "w") as stream:
            stream.write("{broken")
        with self.assertRaises(qs.StoreBusy) as caught:
            qs.observe(self.env.cfg, doc, self.now)
        self.assertEqual(str(caught.exception), "state file unreadable")
        with mock.patch.object(qs, "observe", side_effect=qs.StoreBusy(qs.LOCK_BUSY)):
            stdin = io.TextIOWrapper(io.BytesIO(json.dumps(doc).encode()))
            rc, out, err = run_cli(self.env, "--now", self.NOW, "observe", stdin=stdin)
        self.assertEqual((rc, out), (75, ""))  # busy: retry later; a rejection is 1
        self.assertIn("store lock", err)

    def test_cli(self):
        path = os.path.join(self.env.root, "obs.json")
        with open(path, "w") as stream:
            json.dump(observation("2026-11-28T07:59:00Z", [
                {"id": "openai.secondary", "used_percent": 7, "window_minutes": 300, "resets_at": None}]), stream)
        rc, out, _ = run_cli(self.env, "--now", self.NOW, "observe", path)
        self.assertEqual((rc, json.loads(out)), (0, {"accepted": ["openai.secondary"], "ignored": []}))
        stdin = io.TextIOWrapper(io.BytesIO(b'{"schema": "quota-observation/1"}'))
        rc, out, err = run_cli(self.env, "--now", self.NOW, "observe", stdin=stdin)
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("rejected", err)
        self.assertIn("source", err)
        stdin = io.TextIOWrapper(io.BytesIO(b"x" * (qs.BODY_LIMIT + 1)))
        rc, _, err = run_cli(self.env, "--now", self.NOW, "observe", stdin=stdin)
        self.assertEqual(rc, 1)
        self.assertIn("bytes", err)

    def test_existing_cli_json_unchanged_by_unrelated_meter(self):
        args = ("--now", self.NOW)
        legacy = [("meters", "--no-scan", "--json"), ("meters", "--no-scan"),
                  ("posture", "--no-scan", "--json"), ("meters", "--no-scan", "--check", "--json")]
        before = [run_cli(self.env, *args, *cmd) for cmd in legacy]
        qs.observe(self.env.cfg, observation("2026-11-28T07:59:00Z", [
            {"id": "anthropic.seven_day.model.fable", "used_percent": 66, "window_minutes": 10080,
             "resets_at": "2026-12-02T10:00:00Z"}]), self.now)
        # A non-legacy id lives in quota_meters: the legacy output is byte-identical.
        self.assertEqual([run_cli(self.env, *args, *cmd) for cmd in legacy], before)
        self.assertIn("anthropic.seven_day.model.fable",
                      [m["id"] for m in build(self.env.cfg, self.now, 60)["meters"]])


AGY_ERROR = ("E{stamp} 12345 log.go:398] model unreachable: RESOURCE_EXHAUSTED (code 429): "
             "Third-party quota reached. Please switch models or upgrade. Resets in {left}.: "
             "RESOURCE_EXHAUSTED (code 429): Third-party quota reached. Resets in {left}.")


class Agy(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.log = os.path.join(self.env.home, ".gemini", "antigravity-cli", "cli.log")
        os.makedirs(os.path.dirname(self.log))
        self.state = tu.empty_state()

    def tearDown(self):
        self.env.close()

    def write(self, data, mode="w"):
        with open(self.log, mode + ("b" if isinstance(data, bytes) else "")) as stream:
            stream.write(data)

    def read(self, now):
        self.state = tu.empty_state()
        result = qs.note_agy_meter(self.state, self.env.cfg, at(now))
        self.assertNotIn("google.third_party", self.state["meters"])  # never the legacy table
        return result, self.state.get("quota_meters", {}).get("google.third_party")

    def test_last_matching_line(self):
        self.write("\n".join([
            "I1128 01:09:00.000001 1 log.go:1] starting",
            AGY_ERROR.format(stamp="0615 01:00:00.000000", left="1h0m0s"),
            AGY_ERROR.format(stamp="0615 02:00:00.000000", left="2h0m0s"),
            "W1128 01:11:00.000000 1 log.go:1] RESOURCE_EXHAUSTED (code 429): something else. Resets in 5s.",
            "E1128 01:12:00.000000 1 log.go:1] RESOURCE_EXHAUSTED (code 429): Third-party quota reached. no reset",
        ]) + "\n")
        result, meter = self.read("2032-06-15T09:00:00Z")
        self.assertTrue(result)
        # The parser skips the trailing warning and the incomplete error.
        self.assertEqual(meter, {"observed": "2032-06-15T06:00:00.000Z", "used_percent": 100.0,
                                 "window_minutes": None, "resets_at": "2032-06-15T08:00:00.000Z",
                                 "source": "agy cli.log quota error"})

    def test_optional_hours_and_minutes(self):
        self.write(AGY_ERROR.format(stamp="1128 01:10:00.000000", left="42s") + "\n")
        self.assertEqual(self.read("2026-11-28T12:00:00Z")[1]["resets_at"], "2026-11-28T06:10:42.000Z")
        self.write(AGY_ERROR.format(stamp="1128 01:10:00.000000", left="3m0s") + "\n")
        self.assertEqual(self.read("2026-11-28T12:00:00Z")[1]["resets_at"], "2026-11-28T06:13:00.000Z")

    def test_year_rollover(self):
        # 23:50 local on New Year's Eve, read at 00:30 local on New Year's Day.
        self.write(AGY_ERROR.format(stamp="1231 23:50:00.000000", left="1h0m0s") + "\n")
        meter = self.read("2027-01-01T05:30:00Z")[1]
        self.assertEqual(meter["observed"], "2027-01-01T04:50:00.000Z")
        self.assertEqual(meter["resets_at"], "2027-01-01T05:50:00.000Z")
        # A line a few minutes ahead of a slow clock on New Year's Eve is next year's.
        self.write(AGY_ERROR.format(stamp="0101 00:10:00.000000", left="10s") + "\n")
        self.assertEqual(self.read("2027-01-01T04:00:00Z")[1]["observed"], "2027-01-01T05:10:00.000Z")
        # More than a day ahead: last year.
        self.write(AGY_ERROR.format(stamp="0103 00:10:00.000000", left="10s") + "\n")
        self.assertEqual(self.read("2027-01-01T04:00:00Z")[1]["observed"], "2026-01-03T05:10:00.000Z")
        # Feb 29 skips to the latest leap year at or before now.
        self.write(AGY_ERROR.format(stamp="0229 12:00:00.000000", left="10s") + "\n")
        self.assertEqual(self.read("2026-03-01T12:00:00Z")[1]["observed"][:10], "2024-02-29")

    def test_no_match_missing_and_garbage(self):
        self.assertEqual(self.read("2026-11-28T12:00:00Z"), (None, None))  # missing
        self.write("I1128 01:09:00.000001 1 log.go:1] all good\n")
        self.assertEqual(self.read("2026-11-28T12:00:00Z"), (None, None))
        self.write(os.urandom(200_000) + b"\xff\xfe\x00E1399 99:99:99.999999 x\n")
        self.assertEqual(self.read("2026-11-28T12:00:00Z"), (None, None))
        os.unlink(self.log)
        os.makedirs(self.log)  # a directory where the file should be
        self.assertEqual(self.read("2026-11-28T12:00:00Z"), (None, None))

    def test_only_the_tail_is_read(self):
        line = AGY_ERROR.format(stamp="1128 01:10:00.000000", left="10s") + "\n"
        self.write(line + "x" * (tu.AGY_TAIL + 10) + "\n")  # the match is before the tail
        self.assertEqual(self.read("2026-11-28T12:00:00Z"), (None, None))
        self.write("y" * (tu.AGY_TAIL * 2))  # one oversized line, no newline
        self.assertEqual(self.read("2026-11-28T12:00:00Z"), (None, None))
        self.write("z" * (tu.AGY_TAIL * 2) + "\n" + line)  # a match after an oversized line
        self.assertIsNotNone(self.read("2026-11-28T12:00:00Z")[1])

    def test_scan_records_it_and_never_fails_on_it(self):
        self.write(AGY_ERROR.format(stamp="1128 01:10:00.000000", left="2h0m0s") + "\n")
        tu.scan(self.env.cfg, at("2026-11-28T12:00:00Z"))
        saved = tu.load_state(tu.Store(self.env.cfg).state_path)
        self.assertEqual(saved["quota_meters"]["google.third_party"]["resets_at"], "2026-11-28T08:10:00.000Z")
        self.assertNotIn("google.third_party", saved["meters"])
        self.assertNotIn("meter_errors", saved)
        with mock.patch.object(tu, "note_agy_meter", side_effect=RuntimeError("broken reader")):
            stats = tu.scan(self.env.cfg, at("2026-11-28T12:01:00Z"))
        self.assertEqual(stats, {"file_errors": 0, "files_read": 0, "records": 0})

    def test_existing_commands_with_an_agy_meter(self):
        """The legacy commands are byte-identical with an agy quota line in the
        log: meters (text and --json, with and without --no-scan), meters
        --check, posture; calibration samples and the tripwire tick do not
        carry the new meter; only the snapshot shows it."""
        meters = posture_meters()
        write_state(self.env, dict(meters))
        now = "2026-11-28T08:00:00Z"
        legacy = [("meters",), ("meters", "--json"), ("meters", "--no-scan"), ("meters", "--no-scan", "--json"),
                  ("meters", "--check"), ("meters", "--check", "--json"), ("meters", "--no-scan", "--check"),
                  ("posture", "--no-scan", "--json"), ("posture", "--no-scan")]
        with mock.patch.object(tu, "time", wraps=time) as clock:
            clock.monotonic.return_value = 100.0
            tu.scan(self.env.cfg, at(now))
            before = [run_cli(self.env, "--now", now, *cmd) for cmd in legacy]
            self.write(AGY_ERROR.format(stamp="1128 01:10:00.000000", left="86h54m42s") + "\n")
            after = [run_cli(self.env, "--now", now, *cmd) for cmd in legacy]  # meters --check scans it in
        self.assertEqual(after, before)
        state = tu.load_state(tu.Store(self.env.cfg).state_path)
        self.assertIn("google.third_party", state["quota_meters"])
        self.assertNotIn("google.third_party", state["meters"])
        calibrate.sample(self.env.cfg, at(now))
        row = calibrate.sample(self.env.cfg, at("2026-11-28T08:10:00Z"))
        self.assertNotIn("google.third_party", row["meters"])
        report = calibrate.report(self.env.cfg, at("2026-11-28T08:10:00Z"))
        self.assertNotIn("google.third_party", report["meters"])
        snap = build(self.env.cfg, at(now), 60)
        agy = next(m for m in snap["meters"] if m["id"] == "google.third_party")
        self.assertEqual((agy["label"], agy["window_minutes"], agy["expired"]), ("Agy 3p", None, False))

    def test_a_fifo_cannot_stall_the_reader(self):
        os.mkfifo(self.log)
        done = []
        reader = threading.Thread(target=lambda: done.append(self.read("2026-11-28T12:00:00Z")), daemon=True)
        reader.start()
        reader.join(3)
        self.assertEqual(done, [(None, None)])


class TripwireDetailsFitTheContract(unittest.TestCase):
    def test_real_tripwire_details(self):
        env = TripEnv()
        try:
            start = at("2026-11-28T07:00:00Z")
            env.turns("fd0238d4-f353-545b-8401-59f839befa84", start, 60, 60, ctx=500_000,
                      cached=2_000_000)
            now = at("2026-11-28T08:00:00Z")
            conds = tw.evaluate(env.cfg, now, env.store)["fd0238d4-f353-545b-8401-59f839befa84"]["conds"]
            for cond, (breach, _, detail) in conds.items():
                self.assertTrue(breach, cond)
                self.assertRegex(detail, contract.DETAILS[cond])
            broad = "broad searches/60m 5>3, mostly find of /home/u"
            self.assertRegex(broad.split(", mostly", 1)[0], contract.DETAILS["broad"])
        finally:
            env.close()


class TickWithAgyMeter(unittest.TestCase):
    def test_tick(self):
        env = TripEnv()
        try:
            meters = posture_meters()
            meters["google.third_party"] = {"used_percent": 100.0, "window_minutes": None,
                                            "observed": "2026-11-28T06:00:00.000Z",
                                            "resets_at": "2026-11-29T06:00:00.000Z",
                                            "source": "agy cli.log quota error"}
            write_state(env, meters)
            env.tick(at("2026-11-28T08:00:00Z"))
            env.tick(at("2026-11-28T08:10:00Z"))
            with open(os.path.join(env.store.dir, "tripwire.log")) as stream:
                log = stream.read()
            self.assertNotIn("CALIBRATE-ERROR", log)
            self.assertNotIn("METER-CHECK-ERROR", log)
        finally:
            env.close()


class UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=10)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(10)
        self.sock.connect(self.path)


class Serve(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        materialise(self.env.home)
        tu.scan(self.env.cfg, at(DAY_END))
        # sun_path holds about 108 bytes; a deep TMPDIR (Bazel's) gets a short private dir.
        self.short = None if len(self.env.root) < 60 else tempfile.mkdtemp(prefix="qs-", dir="/tmp")
        self.base = self.short or self.env.root
        os.mkdir(os.path.join(self.base, "run"), 0o700)  # like $XDG_RUNTIME_DIR: it exists
        self.sock = os.path.join(self.base, "run", "quotawatch", "quota.sock")
        self.server = qs.make_server(self.env.cfg, self.sock, scan_every=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)
        self.env.close()
        if self.short:
            shutil.rmtree(self.short)

    def request(self, method, path, body=None, headers=None):
        conn = UnixHTTP(self.sock)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read())
        finally:
            conn.close()

    def test_round_trip(self):
        self.assertEqual(stat.S_IMODE(os.stat(self.sock).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(self.sock)).st_mode), 0o700)
        status, doc = self.request("GET", "/v1/snapshot?window=30")
        self.assertEqual(status, 200)
        strict(doc)
        self.assertEqual(doc["window_minutes"], 30)
        self.assertFalse(doc["store"]["scanned"])
        self.assertEqual(self.request("GET", "/v1/snapshot?window=x")[0], 400)
        self.assertEqual(self.request("GET", "/v1/other")[0], 404)
        self.assertEqual(self.request("DELETE", "/v1/snapshot")[0], 404)
        now = datetime.now(timezone.utc).replace(microsecond=0)
        obs = observation(now.strftime("%Y-%m-%dT%H:%M:%SZ"), [
            {"id": "openai.secondary", "used_percent": 12, "window_minutes": 300, "resets_at": None}])
        status, result = self.request("POST", "/v1/observations", json.dumps(obs).encode())
        self.assertEqual((status, result), (200, {"accepted": ["openai.secondary"], "ignored": []}))
        status, result = self.request("POST", "/v1/observations", json.dumps(obs).encode())
        self.assertEqual(result["ignored"], ["openai.secondary"])
        status, result = self.request("POST", "/v1/observations", b'{"schema": "nope"}')
        self.assertEqual(status, 400)
        self.assertIn("schema", result["error"])
        self.assertEqual(self.request("POST", "/v1/observations", b"\xff\xfe")[0], 400)
        self.assertEqual(self.request("POST", "/v1/snapshot", b"{}")[0], 404)
        status, doc = self.request("GET", "/v1/snapshot")
        self.assertIn("openai.secondary", [m["id"] for m in doc["meters"]])

    def test_snapshot_while_the_store_lock_is_held(self):
        lock = tu.Store(self.env.cfg).lock()  # as a running scan holds it
        try:
            started = time.monotonic()
            self.assertEqual(self.request("GET", "/v1/snapshot")[0], 200)
            self.assertLess(time.monotonic() - started, 5)
        finally:
            os.close(lock)

    def test_busy_store_is_503(self):
        with mock.patch.object(qs, "observe", side_effect=qs.StoreBusy(qs.LOCK_BUSY)):
            status, result = self.request("POST", "/v1/observations", b"{}")
        self.assertEqual(status, 503)
        self.assertIn("store lock", result["error"])

    def test_oversize_body(self):
        status, result = self.request("POST", "/v1/observations", b" " * (qs.BODY_LIMIT + 1))
        self.assertEqual(status, 413)
        self.assertIn("bytes", result["error"])
        self.assertEqual(self.request("GET", "/v1/snapshot")[0], 200)  # still serving

    def test_second_server_refuses(self):
        with self.assertRaisesRegex(RuntimeError, "already answering"):
            qs.make_server(self.env.cfg, self.sock, scan_every=0)
        self.assertEqual(self.request("GET", "/v1/snapshot")[0], 200)

    def test_dead_socket_is_replaced_and_files_are_not(self):
        dead = os.path.join(self.base, "dead.sock")
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(dead)
        s.close()  # the path stays, nothing listens
        server = qs.make_server(self.env.cfg, dead, scan_every=0)
        server.server_close()
        self.assertFalse(os.path.exists(dead))
        plain = os.path.join(self.base, "plain")
        open(plain, "w").close()
        with self.assertRaisesRegex(RuntimeError, "not a socket"):
            qs.make_server(self.env.cfg, plain, scan_every=0)
        self.assertTrue(os.path.isfile(plain))

    def test_scan_timer_survives_a_failing_scan(self):
        calls = []

        def scan(cfg, now=None):
            calls.append(now)
            raise SystemExit("token-usage: another scan holds the lock")

        sock = os.path.join(self.base, "timer.sock")
        err = io.StringIO()
        with mock.patch.object(tu, "scan", scan), contextlib.redirect_stderr(err):
            server = qs.make_server(self.env.cfg, sock, scan_every=0.05)
            try:
                deadline = time.monotonic() + 5
                while len(calls) < 2 and time.monotonic() < deadline:
                    time.sleep(0.02)
            finally:
                server.server_close()
        self.assertGreaterEqual(len(calls), 2)
        self.assertIn("scan failed", err.getvalue())
        self.assertTrue(server.scan_every > 0)


class SnapshotAndObservationRobustness(unittest.TestCase):
    """Exercise invalid input, store failures, and socket framing."""
    NOW = "2026-11-28T08:00:00Z"

    def setUp(self):
        self.env = Env()
        self.now = at(self.NOW)
        self.store = tu.Store(self.env.cfg)
        self.store.ensure()
        self.short = tempfile.mkdtemp(prefix="qs-", dir="/tmp")  # sun_path is about 108 bytes

    def tearDown(self):
        self.env.close()
        shutil.rmtree(self.short)

    def obs(self, observed_at, **meter):
        m = dict({"id": "openai.secondary", "used_percent": 5, "window_minutes": 300, "resets_at": None}, **meter)
        return observation(observed_at, [m])

    # Saved diagnostics are reduced to fixed reasons before serialization.
    def test_hostile_saved_text_cannot_reach_a_snapshot(self):
        secret = "hunter2 the vault code"
        meters = posture_meters()
        meters["openai.secondary"] = {"used_percent": 5, "window_minutes": 300, "observed": "2026-11-28T07:00:00Z",
                                      "resets_at": None, "source": secret}
        meters[secret] = {"used_percent": 1, "observed": "2026-11-28T07:00:00Z", "source": "s"}
        meters["Bad.Id hunter2"] = {"used_percent": 1, "observed": "2026-11-28T07:00:00Z", "source": "s"}
        write_state(self.env, meters, meter_errors={"openai": secret, secret: secret},
                    quota_meters={"google.x": {"used_percent": 1, "observed": "2026-11-28T07:00:00Z",
                                               "window_minutes": None, "resets_at": None, "source": secret}})
        with open(os.path.join(self.store.dir, "tripwire.json"), "w") as stream:
            json.dump({"incidents": {
                "s1|turns": {"phase": "breach", "since": "2026-11-28T07:00:00Z", "session": "s1",
                             "detail": "turns/h 1>0 " + secret, "pane": secret, "cwd": secret},
                secret + "|turns": {"phase": "breach", "since": "2026-11-28T07:00:00Z", "session": secret},
            }, "history": []}, stream)
        with mock.patch.object(tu, "quota_posture", side_effect=ValueError(secret)):
            doc = build(self.env.cfg, self.now, 60)
        text = json.dumps(doc)
        self.assertNotIn("hunter2", text)
        self.assertEqual(doc["errors"]["meters.openai"], "meter source error")
        self.assertEqual(doc["errors"]["posture"], "posture unavailable")
        self.assertEqual(doc["errors"]["meters.malformed"], "unknown or malformed meter id")
        self.assertEqual(doc["errors"]["meters.sources"], "meter source error")
        sources = {m["id"]: m["source"] for m in doc["meters"]}
        self.assertEqual(sources["openai.secondary"], qs.SOURCE_UNKNOWN)
        self.assertEqual(sources["google.x"], qs.SOURCE_UNKNOWN)
        self.assertEqual(doc["errors"]["incidents.dropped"], "1 incidents without a usable session key")
        self.assertIsNone(doc["incidents"][0]["detail"])
        self.assertIsNone(doc["incidents"][0]["pane"])
        # A saved source outside the service's vocabulary is shown as a fixed label.
        meters["anthropic.seven_day"]["source"] = secret
        write_state(self.env, meters)
        doc = build(self.env.cfg, self.now, 60)
        self.assertNotIn("hunter2", json.dumps(doc))
        self.assertEqual(next(m for m in doc["meters"] if m["id"] == "anthropic.seven_day")["source"],
                         qs.SOURCE_UNKNOWN)
        # Every error value is one of this module's phrases or token_usage's fixed phrases.
        phrases = {v for k, v in vars(qs).items() if k.startswith("R_")} | qs.METER_ERROR_REASONS
        for reason in doc["errors"].values():
            counted = re.fullmatch(r"[0-9]+ (seats failed validation"
                                   r"|incidents without a usable session key|projects failed validation)", reason)
            self.assertTrue(reason in phrases or counted or reason.startswith((
                "window", "reset", "invalid", "unknown", "observed", "unusable", "weekly", "reading",
                "stored")), reason)

    # Bind errors and socket directory permissions.
    def test_a_bind_failure_is_reported_not_masked(self):
        path = os.path.join(self.short, "sock")
        denied = OSError(errno.EACCES, "Permission denied")
        with mock.patch.object(socket.socket, "bind", side_effect=denied):
            with self.assertRaises(OSError):  # not AttributeError from a half-built server
                qs.make_server(self.env.cfg, path, scan_every=0)
            err = io.StringIO()
            args = mock.Mock(config=self.env.config, cmd="serve", socket=path, scan_every=0)
            with contextlib.redirect_stderr(err):
                self.assertEqual(qs.main(args, self.now), 1)
        self.assertIn("token-usage: serve:", err.getvalue())

    def test_the_socket_directory_must_be_private(self):
        shared = os.path.join(self.short, "shared")
        os.mkdir(shared)
        os.chmod(shared, 0o755)
        with self.assertRaisesRegex(RuntimeError, "open to other users"):
            qs.make_server(self.env.cfg, os.path.join(shared, "sock"), scan_every=0)
        self.assertEqual(os.listdir(shared), [])
        real = os.path.join(self.short, "real")
        os.mkdir(real, 0o700)
        os.symlink(real, os.path.join(self.short, "link"))
        with self.assertRaisesRegex(ValueError, "no symlinks"):  # refused before anything is opened
            qs.make_server(self.env.cfg, os.path.join(self.short, "link", "sock"), scan_every=0)
        self.assertEqual(os.listdir(real), [])
        with mock.patch.object(qs.os, "getuid", return_value=os.getuid() + 1), \
                mock.patch.object(qs, "_check_ancestors"):  # the leaf's own owner check
            with self.assertRaisesRegex(RuntimeError, "not owned by this user"):
                qs.make_server(self.env.cfg, os.path.join(real, "sock"), scan_every=0)

    def test_missing_parents_are_all_created_private(self):
        for d in ("a", "a/b"):
            os.mkdir(os.path.join(self.short, d), 0o700)
            os.chmod(os.path.join(self.short, d), 0o700)
        path = os.path.join(self.short, "a", "b", "c", "sock")  # only "c" is serve's to create
        server = qs.make_server(self.env.cfg, path, scan_every=0)
        try:
            for d in ("a/b/c",):
                self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.short, d)).st_mode), 0o700, d)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        finally:
            server.server_close()

    def test_claims_are_serialised_and_cleanup_spares_another_socket(self):
        path = os.path.join(self.short, "sock")
        lock = os.open(path + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)  # as another start mid-claim
        result = []
        starter = threading.Thread(target=lambda: result.append(qs.make_server(self.env.cfg, path, scan_every=0)))
        starter.start()
        time.sleep(0.5)
        self.assertFalse(os.path.exists(path))  # it waits for the claim, it does not bind
        os.close(lock)
        starter.join(5)
        first = result[0]
        # Another start replaced this socket (say after first was hung): first's
        # cleanup must not unlink the newcomer's.
        os.unlink(path)
        second = qs.make_server(self.env.cfg, path, scan_every=0)
        first.server_close()
        self.assertTrue(stat.S_ISSOCK(os.stat(path).st_mode))
        second.server_close()
        self.assertFalse(os.path.exists(path))

    # An observation can be retried after a store failure.
    def test_store_io_failure_is_busy_not_rejected(self):
        write_state(self.env, posture_meters())
        doc = self.obs("2026-11-28T07:59:00Z")
        with mock.patch.object(tu, "atomic_write", side_effect=OSError(errno.ENOSPC, "No space left on device")):
            with self.assertRaises(qs.StoreBusy) as caught:
                qs.observe(self.env.cfg, doc, self.now)
        self.assertEqual(str(caught.exception), qs.R_STORE_IO)
        with mock.patch.object(tu.Store, "lock", side_effect=OSError(errno.EROFS, "Read-only file system")):
            with self.assertRaises(qs.StoreBusy):
                qs.observe(self.env.cfg, doc, self.now)
        stdin = io.TextIOWrapper(io.BytesIO(json.dumps(doc).encode()))
        with mock.patch.object(tu, "atomic_write", side_effect=OSError(errno.ENOSPC, "No space left on device")):
            rc, out, err = run_cli(self.env, "--now", self.NOW, "observe", stdin=stdin)
        self.assertEqual((rc, out), (75, ""))
        self.assertIn("retry later", err)

    # Reject malformed window lengths and observation payloads.
    def test_window_bounds_and_ascii_digits(self):
        for window in ("1000000000000", "10081", "0"):
            rc, out, err = run_cli(self.env, "--now", self.NOW, "snapshot", "--no-scan", "--window", window)
            self.assertEqual((rc, out), (1, ""), window)
            self.assertIn("window must be 1 to 10080", err)
        self.assertEqual(run_cli(self.env, "--now", self.NOW, "snapshot", "--no-scan", "--window", "10080")[0], 0)

    def test_deep_json_is_a_rejection(self):
        stdin = io.TextIOWrapper(io.BytesIO(b"[" * 60000))
        rc, out, err = run_cli(self.env, "--now", self.NOW, "observe", stdin=stdin)
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("rejected", err)

    def test_a_corrupt_meter_window_cannot_take_down_the_snapshot(self):
        meters = posture_meters()
        meters["openai.secondary"] = {"used_percent": 5, "window_minutes": 10 ** 13,
                                      "observed": "2026-11-28T07:00:00Z", "resets_at": "2026-11-28T09:00:00Z",
                                      "source": "s"}
        write_state(self.env, meters)
        doc = build(self.env.cfg, self.now, 60)
        self.assertEqual(doc["errors"]["meters.openai.secondary"], "invalid window_minutes")
        self.assertIn("openai", [m["id"] for m in doc["meters"]])

    def test_one_bad_seat_does_not_sink_the_snapshot(self):
        ts = tu.iso(self.now - timedelta(minutes=5))
        self.store.append([
            {"k": "good", "ts": ts, "p": "anthropic", "sid": "good", "model": "m", "cwd": "", "n": 1,
             "cached": 10, "unc": 1, "cw": 0, "out": 1, "ctx": 11},
            {"k": "bad", "ts": ts, "p": "anthropic", "sid": "bad", "model": "m", "cwd": "", "n": 1,
             "cached": -50, "unc": 1, "cw": 0, "out": 1, "ctx": 11}])
        rc, out, err = run_cli(self.env, "--now", self.NOW, "snapshot", "--no-scan")
        self.assertEqual(rc, 0, err)
        doc = strict(json.loads(out))
        self.assertEqual([s["session"] for s in doc["seats"]], ["good"])
        self.assertIn("seats.dropped", doc["errors"])

    # Burn and posture depend on valid readings from the same window.
    def test_burn_from_another_reset_window_is_not_shown(self):
        meters = posture_meters()
        write_state(self.env, meters)
        rows = [{"ts": ts, "tokens": {}, "meters": {"anthropic.seven_day": {
            "used_percent": used, "observed": ts, "resets_at": "2026-11-25T10:00:00Z", "window_minutes": 10080}}}
            for ts, used in (("2026-11-28T05:00:00Z", 10), ("2026-11-28T07:00:00Z", 14))]
        with open(calibrate.path_of(self.env.cfg), "w") as stream:
            stream.writelines(json.dumps(r) + "\n" for r in rows)
        week = next(m for m in build(self.env.cfg, self.now, 60)["meters"] if m["id"] == "anthropic.seven_day")
        self.assertIsNone(week["burn_pct_per_hour"])  # measured in the window that reset 2026-11-25
        self.assertIsNone(week["exhausts_before_reset"])

    def test_posture_is_null_when_a_reading_it_uses_was_skipped(self):
        meters = posture_meters()
        meters["openai"]["observed"] = "2026-11-28T08:30:00Z"  # after the service clock: skipped
        write_state(self.env, meters)
        self.assertIsNotNone(tu.quota_posture(meters, self.env.cfg, self.now))  # it would have answered
        doc = build(self.env.cfg, self.now, 60)
        self.assertIsNone(doc["posture"])
        self.assertEqual(doc["errors"]["posture"], qs.R_POSTURE_INPUT)
        self.assertEqual(doc["errors"]["meters.openai"], "observed after the service clock")

    # Validate readings after clamping and compare timestamps as instants.
    def test_a_reading_invalid_once_clamped_is_rejected(self):
        write_state(self.env, posture_meters())
        before = open(self.store.state_path, "rb").read()
        ahead = "2026-11-28T08:04:00Z"
        doc = observation(ahead, [{"id": "google.x", "used_percent": 5, "window_minutes": None,
                                   "resets_at": "2026-12-29T08:04:00Z"}])  # 31 days after the claimed time
        contract.validate_observation(doc, self.now)  # the contract accepts it as sent
        with self.assertRaisesRegex(ValueError, "clamped"):
            qs.observe(self.env.cfg, doc, self.now)
        self.assertEqual(open(self.store.state_path, "rb").read(), before)

    def test_replacement_compares_instants(self):
        meters = posture_meters()
        meters["openai.secondary"] = {"used_percent": 1, "window_minutes": 300, "observed": "z",
                                      "resets_at": None, "source": "s"}
        meters["anthropic.five_hour"]["observed"] = "2026-11-28T07:00:00Z"
        write_state(self.env, meters)
        self.assertEqual(qs.observe(self.env.cfg, self.obs("2026-11-28T06:00:00Z"), self.now)["accepted"],
                         ["openai.secondary"])  # an unparseable saved time never blocks
        later = observation("2026-11-28T07:00:00.100Z", [{"id": "anthropic.five_hour", "used_percent": 41,
                                                           "window_minutes": 300, "resets_at": None}])
        self.assertEqual(qs.observe(self.env.cfg, later, self.now)["accepted"], ["anthropic.five_hour"])
        self.assertEqual(tu.load_state(self.store.state_path)["meters"]["anthropic.five_hour"]["used_percent"], 41)

    # Distinguish an observation from a completed scan.
    def test_first_observation_into_a_new_store_is_not_a_scan(self):
        self.assertFalse(os.path.exists(self.store.state_path))
        qs.observe(self.env.cfg, self.obs("2026-11-28T07:59:00Z"), self.now)
        self.assertIsNone(build(self.env.cfg, self.now, 60)["store"]["age_seconds"])

    def test_last_scan_is_when_the_scan_completed(self):
        clock = itertools.chain([1000.0, 1000.0], itertools.repeat(1009.0))
        with mock.patch.object(tu.time, "monotonic", side_effect=lambda: next(clock)):
            tu.scan(self.env.cfg, self.now)
        self.assertEqual(tu.load_state(self.store.state_path)["last_scan"], "2026-11-28T08:00:09.000Z")

    def test_http_framing(self):
        path = os.path.join(self.short, "sock")
        server = qs.make_server(self.env.cfg, path, scan_every=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def raw(data, half_close=False):
            conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            conn.settimeout(10)
            conn.connect(path)
            conn.sendall(data)
            if half_close:
                conn.shutdown(socket.SHUT_WR)
            reply = b""
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                reply += chunk
            conn.close()
            return reply.split(b" ", 2)[1]

        try:
            self.assertEqual(raw("GET /v1/snapshot?window=١٢ HTTP/1.0\r\n\r\n".encode()), b"400")
            self.assertEqual(raw(b"GET /v1/snapshot?window=1000000000000 HTTP/1.0\r\n\r\n"), b"400")
            self.assertEqual(raw("POST /v1/observations HTTP/1.0\r\nContent-Length: ١٢\r\n\r\n{}".encode()), b"411")
            self.assertEqual(raw(b"POST /v1/observations HTTP/1.0\r\nContent-Length: 100\r\n\r\n{}", True), b"400")
            body = b"[" * 60000
            self.assertEqual(raw(b"POST /v1/observations HTTP/1.0\r\nContent-Length: %d\r\n\r\n" % len(body) + body),
                             b"400")
            with mock.patch.object(qs, "build_snapshot", side_effect=OverflowError("boom")):
                self.assertEqual(raw(b"GET /v1/snapshot HTTP/1.0\r\n\r\n"), b"500")  # still a status line
            with mock.patch.object(tu, "atomic_write", side_effect=OSError(errno.ENOSPC, "full")):
                body = json.dumps(self.obs(tu.iso(datetime.now(timezone.utc)).replace(".000Z", "Z"))).encode()
                self.assertEqual(raw(b"POST /v1/observations HTTP/1.0\r\nContent-Length: %d\r\n\r\n" % len(body)
                                     + body), b"503")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)


class SocketLifecycleAndMeterIsolation(unittest.TestCase):
    """Exercise socket ownership, safe cleanup, and meter isolation."""
    NOW = "2026-11-28T08:00:00Z"

    def setUp(self):
        self.env = Env()
        self.now = at(self.NOW)
        self.store = tu.Store(self.env.cfg)
        self.store.ensure()
        self.short = tempfile.mkdtemp(prefix="qs-", dir="/tmp")

    def tearDown(self):
        self.env.close()
        shutil.rmtree(self.short)

    def meter_of(self, doc, mid):
        return next((m for m in doc["meters"] if m["id"] == mid), None)

    # Validate every socket path ancestor before opening the listener.
    def test_an_untrusted_ancestor_is_refused(self):
        open_dir = os.path.join(self.short, "open")
        os.mkdir(open_dir)
        os.chmod(open_dir, 0o777)  # writable by others, no sticky bit
        inner = os.path.join(open_dir, "inner")
        os.mkdir(inner, 0o700)
        with self.assertRaisesRegex(RuntimeError, "ancestor"):
            qs.make_server(self.env.cfg, os.path.join(inner, "sock"), scan_every=0)
        self.assertEqual(os.listdir(inner), [])
        # The same through a symlink whose target lies under the open directory.
        link_home = os.path.join(self.short, "links")
        os.mkdir(link_home, 0o700)
        os.symlink(inner, os.path.join(link_home, "via"))
        with self.assertRaisesRegex(ValueError, "no symlinks"):  # any symlinked component is refused
            qs.make_server(self.env.cfg, os.path.join(link_home, "via", "sock"), scan_every=0)
        # A sticky world-writable ancestor (like /tmp) with our own directory below it is fine.
        sticky = os.path.join(self.short, "sticky")
        os.mkdir(sticky)
        os.chmod(sticky, 0o1777)
        server = qs.make_server(self.env.cfg, os.path.join(sticky, "mine", "sock"), scan_every=0)
        server.server_close()

    def test_an_ancestor_owned_by_another_user_is_refused(self):
        real_lstat = os.lstat
        foreign = os.path.join(self.short, "theirs")
        os.mkdir(foreign, 0o755)

        def lstat(path, *a, **k):
            st = real_lstat(path, *a, **k)
            if os.path.abspath(path) == foreign:
                return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, os.getuid() + 1,
                                       st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime))
            return st
        with mock.patch.object(qs.os, "lstat", side_effect=lstat):
            with self.assertRaisesRegex(RuntimeError, "ancestor"):
                qs.make_server(self.env.cfg, os.path.join(foreign, "mine", "sock"), scan_every=0)

    # Reject source labels that could expose credentials.
    def test_a_token_shaped_source_is_never_emitted(self):
        token = "ghp_0123456789abcdefghijklmnopqrstuv"
        write_state(self.env, posture_meters(), quota_meters={
            "google.x": {"used_percent": 1, "observed": "2026-11-28T07:00:00Z", "window_minutes": None,
                         "resets_at": None, "source": token.lower()}})
        qs.observe(self.env.cfg, observation("2026-11-28T07:59:00Z", [
            {"id": "openai.secondary", "used_percent": 5, "window_minutes": 300, "resets_at": None}],
            source="sk-live.abcdef0123456789"), self.now)
        qs.observe(self.env.cfg, observation("2026-11-28T07:59:00Z", [
            {"id": "anthropic.seven_day.model.fable", "used_percent": 5, "window_minutes": None,
             "resets_at": None}], source="linux-scrape.claude"), self.now)
        doc = build(self.env.cfg, self.now, 60)
        text = json.dumps(doc)
        self.assertNotIn("ghp_", text)
        self.assertNotIn("sk-live", text)
        self.assertEqual(self.meter_of(doc, "google.x")["source"], qs.SOURCE_OBSERVATION)
        self.assertEqual(self.meter_of(doc, "openai.secondary")["source"], qs.SOURCE_OBSERVATION)
        self.assertEqual(self.meter_of(doc, "anthropic.seven_day.model.fable")["source"], "linux-scrape.claude")
        self.assertEqual(self.meter_of(doc, "openai")["source"], "codex token_count.rate_limits.primary")

    # ---- cleanup holds the listener until the unlink
    def test_cleanup_unlinks_while_the_listener_is_still_open(self):
        path = os.path.join(self.short, "sock")
        server = qs.make_server(self.env.cfg, path, scan_every=0)
        seen = []
        real_unlink = os.unlink

        def unlink(name, *a, **k):
            seen.append(server.socket.fileno())
            return real_unlink(name, *a, **k)
        with mock.patch.object(qs.os, "unlink", side_effect=unlink):
            server.server_close()
        self.assertEqual(len(seen), 1)
        self.assertNotEqual(seen[0], -1)  # still bound when the name went
        self.assertFalse(os.path.exists(path))

    # ---- HTTP framing
    def test_ambiguous_framing_is_refused_without_storing(self):
        write_state(self.env, posture_meters())
        before = open(self.store.state_path, "rb").read()
        path = os.path.join(self.short, "sock")
        server = qs.make_server(self.env.cfg, path, scan_every=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        body = json.dumps(observation(tu.iso(datetime.now(timezone.utc)).replace(".000Z", "Z"), [
            {"id": "openai.secondary", "used_percent": 9, "window_minutes": 300, "resets_at": None}])).encode()

        def status(head):
            conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            conn.settimeout(10)
            conn.connect(path)
            conn.sendall(head + b"\r\n\r\n" + body)
            conn.shutdown(socket.SHUT_WR)
            reply = conn.recv(65536)
            conn.close()
            return reply.split(b" ", 2)[1]
        try:
            n = str(len(body)).encode()
            self.assertEqual(status(b"POST /v1/observations HTTP/1.1\r\nContent-Length: " + n
                                    + b"\r\nContent-Length: 3"), b"400")
            self.assertEqual(status(b"POST /v1/observations HTTP/1.1\r\nContent-Length: " + n
                                    + b"\r\nTransfer-Encoding: chunked"), b"400")
            self.assertEqual(open(self.store.state_path, "rb").read(), before)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)

    # ---- duplicates are judged at the persisted precision
    def test_a_sub_millisecond_repost_is_ignored(self):
        write_state(self.env, posture_meters())
        doc = observation("2026-11-28T07:59:00.100500Z", [
            {"id": "openai.secondary", "used_percent": 9, "window_minutes": 300, "resets_at": None}])
        self.assertEqual(qs.observe(self.env.cfg, doc, self.now)["accepted"], ["openai.secondary"])
        before = open(self.store.state_path, "rb").read()
        self.assertEqual(qs.observe(self.env.cfg, doc, self.now),
                         {"accepted": [], "ignored": ["openai.secondary"]})
        self.assertEqual(open(self.store.state_path, "rb").read(), before)

    # ---- scan age: counts the lock wait, published only after prune
    def test_scan_age_counts_the_lock_wait(self):
        holder = os.open(os.path.join(self.store.dir, "lock"), os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(holder, fcntl.LOCK_EX)
        threading.Timer(0.6, os.close, args=(holder,)).start()
        tu.scan(self.env.cfg, self.now)
        stamped = tu.parse_ts(tu.load_state(self.store.state_path)["last_scan"])
        self.assertGreaterEqual((stamped - self.now).total_seconds(), 0.5)

    def test_a_failed_prune_publishes_no_new_scan_age(self):
        tu.scan(self.env.cfg, self.now)
        first = tu.load_state(self.store.state_path)["last_scan"]
        with mock.patch.object(tu.Store, "prune", side_effect=OSError(errno.EACCES, "denied")):
            with self.assertRaises(OSError):
                tu.scan(self.env.cfg, self.now + timedelta(hours=1))
        self.assertEqual(tu.load_state(self.store.state_path)["last_scan"], first)

    # ---- shares from the seats actually shown
    def test_shares_come_from_the_seats_that_survive(self):
        ts = tu.iso(self.now - timedelta(minutes=5))
        self.store.append([
            {"k": "a", "ts": ts, "p": "anthropic", "sid": "good", "model": "m", "cwd": "", "n": 1,
             "cached": 100, "unc": 1, "cw": 0, "out": 1, "ctx": 101},
            {"k": "b", "ts": ts, "p": "anthropic", "sid": "huge", "model": "m", "cwd": "", "n": 1,
             "cached": 2 * 10 ** 12, "unc": 1, "cw": 0, "out": 1, "ctx": 101}])  # over the contract's bound
        doc = build(self.env.cfg, self.now, 60)
        self.assertEqual([s["session"] for s in doc["seats"]], ["good"])
        self.assertEqual(doc["seats"][0]["cached_share"], 1.0)
        self.assertEqual([p["cached_share"] for p in doc["projects"]], [1.0])

    # ---- account scope applies to quota_meters too
    def test_quota_meters_follow_the_account_scope(self):
        with open(self.env.config, "a") as stream:
            stream.write('[quota.account_scopes]\nanthropic = "acct-a"\n')
        cfg = tu.load_config(self.env.config)
        write_state(self.env, posture_meters())
        tu.scan(cfg, self.now - timedelta(minutes=5))  # binds scope acct-a
        qs.observe(cfg, observation("2026-11-28T07:59:00Z", [
            {"id": "anthropic.seven_day.model.fable", "used_percent": 5, "window_minutes": None,
             "resets_at": None}]), self.now)
        self.assertIsNotNone(self.meter_of(build(cfg, self.now, 60), "anthropic.seven_day.model.fable"))
        with open(self.env.config) as stream:
            text = stream.read().replace('"acct-a"', '"acct-b"')
        with open(self.env.config, "w") as stream:
            stream.write(text)
        cfg = tu.load_config(self.env.config)
        rc, out, err = run_cli(self.env, "--now", self.NOW, "snapshot", "--no-scan")
        self.assertEqual(rc, 0, err)
        doc = strict(json.loads(out))
        self.assertIsNone(self.meter_of(doc, "anthropic.seven_day.model.fable"))
        self.assertEqual(doc["errors"]["meters.anthropic.seven_day.model.fable"],
                         "reading not from the configured account")
        # And an export failure hides the quota-only table as well.
        with mock.patch.object(tu, "export_meters", side_effect=ValueError("bad scopes")):
            doc = build(cfg, self.now, 60)
        self.assertEqual(doc["meters"], [])

    # Reject a Unix socket path that clients cannot reach.
    def test_a_path_clients_cannot_reach_is_refused(self):
        deep = self.short
        while len(os.fsencode(deep)) < 110:
            deep = os.path.join(deep, "d" * 20)
        os.makedirs(deep, 0o700)
        with self.assertRaisesRegex(ValueError, "too long"):
            qs.make_server(self.env.cfg, os.path.join(deep, "s"), scan_every=0)

    # ---- the contract's window range, not a 31-day cap
    def test_a_long_declared_window_is_kept(self):
        doc = observation("2026-11-28T07:59:00Z", [{"id": "google.long", "used_percent": 5,
                                                    "window_minutes": 90 * 1440,
                                                    "resets_at": "2026-12-18T07:59:00Z"}])
        contract.validate_observation(doc, self.now)
        self.assertEqual(qs.observe(self.env.cfg, doc, self.now)["accepted"], ["google.long"])
        m = self.meter_of(build(self.env.cfg, self.now, 60), "google.long")
        self.assertEqual(m["window_minutes"], 129600)
        # A huge declared window is compared as a duration, without overflow.
        write_state(self.env, {"google.huge": {"used_percent": 5, "window_minutes": 10 ** 8,
                                               "observed": "2026-11-28T07:00:00Z",
                                               "resets_at": "2026-11-28T09:00:00Z", "source": "s"}})
        self.assertIsNotNone(self.meter_of(build(self.env.cfg, self.now, 60), "google.huge"))

    # ---- malformed meter_errors cannot abort a snapshot
    def test_malformed_meter_errors_fall_back(self):
        write_state(self.env, posture_meters())
        real = tu.load_state

        def load(path):
            state = real(path)
            state["meter_errors"] = {"openai": ["not", "a", "string"], "anthropic": {"x": 1}}
            return state
        with mock.patch.object(tu, "load_state", side_effect=load):
            doc = build(self.env.cfg, self.now, 60)
        self.assertEqual(doc["errors"]["meters.openai"], "meter source error")
        with mock.patch.object(tu, "load_state", side_effect=lambda p: dict(real(p), meter_errors=["x"])):
            doc = build(self.env.cfg, self.now, 60)
        self.assertEqual(doc["errors"]["meters.sources"], "meter source error")

    # Malformed diagnostics and failures during server construction.
    def test_seats_dropped_reason_covers_every_cause(self):
        ts = tu.iso(self.now - timedelta(minutes=5))
        self.store.append([{"k": "b", "ts": ts, "p": "anthropic", "sid": "huge", "model": "m", "cwd": "",
                            "n": 1, "cached": 2 * 10 ** 12, "unc": 1, "cw": 0, "out": 1, "ctx": 101}])
        self.assertEqual(build(self.env.cfg, self.now, 60)["errors"]["seats.dropped"],
                         "1 seats failed validation")

    def test_a_failed_server_construction_leaks_no_descriptor(self):
        before = len(os.listdir("/proc/self/fd"))
        with mock.patch.object(qs, "_Server", side_effect=OSError(errno.EMFILE, "Too many open files")):
            with self.assertRaises(OSError):
                qs.make_server(self.env.cfg, os.path.join(self.short, "sock"), scan_every=0)
        self.assertEqual(len(os.listdir("/proc/self/fd")), before)


class SocketPathsAndStoreUpdates(unittest.TestCase):
    """Check socket path validation and resilient store updates."""
    NOW = "2026-11-28T08:00:00Z"

    def setUp(self):
        self.env = Env()
        self.now = at(self.NOW)
        self.store = tu.Store(self.env.cfg)
        self.store.ensure()
        self.short = tempfile.mkdtemp(prefix="qs-", dir="/tmp")

    def tearDown(self):
        self.env.close()
        shutil.rmtree(self.short)

    # ---- one rule for the socket path: absolute, normalised, symlink-free
    def test_only_an_absolute_normalised_symlink_free_path_is_served(self):
        real = os.path.join(self.short, "real")
        os.mkdir(real, 0o700)
        os.symlink(real, os.path.join(self.short, "link"))
        refused = [
            os.path.relpath(os.path.join(real, "sock")),           # relative
            os.path.join(self.short, "real", ".", "sock"),         # not normalised
            self.short + "//real/sock",                            # not normalised
            os.path.join(self.short, "link", "..", "real", "sock"),  # .. after a symlink
            os.path.join(self.short, "link", "sock"),              # symlinked parent
        ]
        hop = os.path.join(self.short, "hop")
        os.mkdir(hop, 0o700)
        os.symlink(os.path.join(self.short, "link"), os.path.join(hop, "two"))
        refused.append(os.path.join(hop, "two", "sock"))           # two hops
        for path in refused:
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "absolute, normalised"):
                qs.make_server(self.env.cfg, path, scan_every=0)
        self.assertEqual(os.listdir(real), [])
        server = qs.make_server(self.env.cfg, os.path.join(real, "sock"), scan_every=0)
        server.server_close()

    def test_the_length_limit_applies_to_the_configured_string(self):
        name = "s" * (qs.AF_UNIX_PATH_MAX - len(self.short) - 1)
        path = self.short + "//" + name  # over the limit as written, under it once normalised
        self.assertGreater(len(os.fsencode(path)), qs.AF_UNIX_PATH_MAX)
        with self.assertRaises(ValueError):
            qs.make_server(self.env.cfg, path, scan_every=0)

    # ---- observation sources are mapped before they are written
    def test_an_observed_source_is_stored_as_its_label(self):
        write_state(self.env, posture_meters())
        token = "sk-live.abcdef0123456789"
        qs.observe(self.env.cfg, observation("2026-11-28T07:59:00Z", [
            {"id": "openai.secondary", "used_percent": 5, "window_minutes": 300, "resets_at": None},
            {"id": "anthropic.seven_day.model.fable", "used_percent": 5, "window_minutes": None,
             "resets_at": None}], source=token), self.now)
        with open(self.store.state_path) as stream:
            self.assertNotIn("sk-live", stream.read())
        state = tu.load_state(self.store.state_path)
        self.assertEqual(state["meters"]["openai.secondary"]["source"], qs.SOURCE_OBSERVATION)
        self.assertEqual(state["quota_meters"]["anthropic.seven_day.model.fable"]["source"], qs.SOURCE_OBSERVATION)
        rc, out, _ = run_cli(self.env, "--now", self.NOW, "meters", "--no-scan", "--json")
        self.assertEqual(rc, 0)
        self.assertNotIn("sk-live", out)
        qs.observe(self.env.cfg, observation("2026-11-28T07:59:30Z", [
            {"id": "openai.secondary", "used_percent": 6, "window_minutes": 300, "resets_at": None}],
            source="linux-scrape.codex"), self.now)
        self.assertEqual(tu.load_state(self.store.state_path)["meters"]["openai.secondary"]["source"],
                         "linux-scrape.codex")

    # ---- a non-string saved source cannot abort the snapshot
    def test_a_list_or_object_source_does_not_abort_the_snapshot(self):
        meters = posture_meters()
        meters["openai.secondary"] = {"used_percent": 5, "window_minutes": 300,
                                      "observed": "2026-11-28T07:00:00Z", "resets_at": None,
                                      "source": ["not", "a", "string"]}
        write_state(self.env, meters, quota_meters={"google.x": {
            "used_percent": 1, "window_minutes": None, "observed": "2026-11-28T07:00:00Z",
            "resets_at": None, "source": {"an": "object"}}})
        doc = build(self.env.cfg, self.now, 60)
        sources = {m["id"]: m["source"] for m in doc["meters"]}
        self.assertEqual(sources["openai.secondary"], qs.SOURCE_UNKNOWN)
        self.assertEqual(sources["google.x"], qs.SOURCE_UNKNOWN)
        self.assertIn("openai", sources)
        self.assertIsNotNone(doc["posture"])

    # ---- a failed prune still saves the scan's state, with the previous last_scan
    def test_a_failed_prune_still_saves_state(self):
        tu.scan(self.env.cfg, self.now)
        first = tu.load_state(self.store.state_path)["last_scan"]
        log = os.path.join(self.env.home, ".gemini", "antigravity-cli", "cli.log")
        os.makedirs(os.path.dirname(log))
        with open(log, "w") as stream:
            stream.write(AGY_ERROR.format(stamp="1128 02:10:00.000000", left="2h0m0s") + "\n")
        with mock.patch.object(tu.Store, "prune", side_effect=OSError(errno.EISDIR, "Is a directory")):
            with self.assertRaises(OSError):
                tu.scan(self.env.cfg, self.now + timedelta(hours=1))
        state = tu.load_state(self.store.state_path)
        self.assertEqual(state["last_scan"], first)                    # age not advanced
        self.assertIn("google.third_party", state["quota_meters"])     # but the scan's readings are saved


class SocketParentCreationAndPruneFailure(unittest.TestCase):
    """Check socket directory creation and scan age after prune failure."""
    NOW = "2026-11-28T08:00:00Z"

    def setUp(self):
        self.env = Env()
        self.now = at(self.NOW)
        self.store = tu.Store(self.env.cfg)
        self.store.ensure()
        self.short = tempfile.mkdtemp(prefix="qs-", dir="/tmp")

    def tearDown(self):
        self.env.close()
        shutil.rmtree(self.short)

    # ---- serve creates at most the socket's own directory
    def test_only_the_socket_directory_itself_is_ever_created(self):
        deep = os.path.join(self.short, "a", "b", "sock")
        with self.assertRaisesRegex(RuntimeError, "must already exist"):
            qs.make_server(self.env.cfg, deep, scan_every=0)
        self.assertEqual(os.listdir(self.short), [])  # nothing created, not even "a"
        one = os.path.join(self.short, "a", "sock")
        server = qs.make_server(self.env.cfg, one, scan_every=0)
        try:
            self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(one)).st_mode), 0o700)
        finally:
            server.server_close()

    def test_a_directory_someone_else_made_first_is_refused(self):
        made = os.path.join(self.short, "made")
        real_mkdir = os.mkdir

        def racing_mkdir(path, mode=0o777, *a, **k):
            if path == made:  # another account wins the race and creates it shared
                real_mkdir(path, 0o755)
                os.chmod(path, 0o755)
                raise FileExistsError(path)
            return real_mkdir(path, mode, *a, **k)
        with mock.patch.object(qs.os, "mkdir", side_effect=racing_mkdir):
            with self.assertRaisesRegex(RuntimeError, "open to other users"):
                qs.make_server(self.env.cfg, os.path.join(made, "sock"), scan_every=0)
        self.assertEqual(os.listdir(made), [])

    # ---- a failed prune on a store without last_scan keeps its age
    def transcript(self):
        path = os.path.join(self.env.home, ".claude", "projects", "p", "s.jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as stream:
            stream.write('{"type": "user"}\n')
        return path

    def test_a_failed_prune_on_a_legacy_store_keeps_its_age(self):
        write_state(self.env, posture_meters())  # no last_scan key: a store from older code
        eight_days = (self.now - timedelta(days=8)).timestamp()
        os.utime(self.store.state_path, (eight_days, eight_days))
        before = build(self.env.cfg, self.now, 60)["store"]["age_seconds"]
        self.assertEqual(before, 8 * 86400)
        path = self.transcript()
        with mock.patch.object(tu.Store, "prune", side_effect=OSError(errno.EISDIR, "Is a directory")):
            with self.assertRaises(OSError):
                tu.scan(self.env.cfg, self.now)
        state = tu.load_state(self.store.state_path)
        self.assertGreater(state["files"][path]["offset"], 0)  # the watermark is persisted
        self.assertEqual(build(self.env.cfg, self.now, 60)["store"]["age_seconds"], before)

    def test_a_failed_prune_on_a_new_store_reports_never_scanned(self):
        self.assertFalse(os.path.exists(self.store.state_path))
        path = self.transcript()
        with mock.patch.object(tu.Store, "prune", side_effect=OSError(errno.EISDIR, "Is a directory")):
            with self.assertRaises(OSError):
                tu.scan(self.env.cfg, self.now)
        state = tu.load_state(self.store.state_path)
        self.assertGreater(state["files"][path]["offset"], 0)
        self.assertIsNone(build(self.env.cfg, self.now, 60)["store"]["age_seconds"])


class SocketParentValidationAndScanAge(unittest.TestCase):
    """Validate socket parents and scan age after a successful prune."""
    NOW = "2026-11-28T08:00:00Z"

    def setUp(self):
        self.env = Env()
        self.now = at(self.NOW)
        self.store = tu.Store(self.env.cfg)
        self.store.ensure()
        self.short = tempfile.mkdtemp(prefix="qs-", dir="/tmp")

    def tearDown(self):
        self.env.close()
        for root, dirs, _ in os.walk(self.short):
            for d in dirs:
                os.chmod(os.path.join(root, d), 0o700)
        shutil.rmtree(self.short)

    def test_the_containing_directory_is_validated_not_assumed(self):
        containing = os.path.join(self.short, "shared")
        real = qs._check_ancestors

        def walk_then_race(parent):
            real(parent)
            os.mkdir(containing)          # another account creates it after the walk,
            os.chmod(containing, 0o777)   # writable by others, no sticky bit
        with mock.patch.object(qs, "_check_ancestors", side_effect=walk_then_race):
            with self.assertRaises(RuntimeError):
                qs.make_server(self.env.cfg, os.path.join(containing, "mine", "sock"), scan_every=0)
        if os.path.isdir(containing):
            self.assertEqual(os.listdir(containing), [])  # no private leaf made inside it
        # Without the race: a missing containing directory is refused by the walk itself.
        with self.assertRaisesRegex(RuntimeError, "must already exist"):
            qs._check_ancestors(os.path.join(self.short, "absent", "mine"))

    def test_a_successful_prune_never_reads_the_legacy_mtime(self):
        write_state(self.env, posture_meters())  # no last_scan key
        real_stat = os.stat
        state_path = self.store.state_path

        def stat(path, *a, **k):
            if os.fspath(path) == state_path:
                raise OSError(errno.EIO, "Input/output error")
            return real_stat(path, *a, **k)
        with mock.patch.object(tu.os, "stat", side_effect=stat):
            tu.scan(self.env.cfg, self.now)  # must not fail: prune succeeds
        self.assertEqual(tu.load_state(state_path)["last_scan"][:19], "2026-11-28T08:00:00")
        # And on a failing prune the unreadable mtime becomes null, not an error of its own.
        write_state(self.env, posture_meters())
        with mock.patch.object(tu.os, "stat", side_effect=stat), \
                mock.patch.object(tu.Store, "prune", side_effect=OSError(errno.EISDIR, "Is a directory")):
            with self.assertRaises(OSError) as caught:
                tu.scan(self.env.cfg, self.now)
        self.assertEqual(caught.exception.errno, errno.EISDIR)
        self.assertIsNone(tu.load_state(state_path)["last_scan"])


if __name__ == "__main__":
    unittest.main()

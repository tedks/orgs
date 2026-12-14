"""The contract validators against the cases the first council round found.

Run: python3 scripts/usage/tests/test_quota_contract.py

Copied from the m5 repository's desktop/tests/test_contract.py, changed only
in the import path and the fixture location (tests/fixtures/quota, copies of
m5's desktop/tests/fixtures), so the vendored quota_contract.py is tested
where it is used.

Every case here was once accepted (or crashed) and should not have been, or is
a legitimate document that must keep validating. The fixtures are synthetic.
"""
import copy
import json
import os
import sys
import unittest
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import quota_contract as contract  # noqa: E402

FIX = os.path.join(HERE, "fixtures", "quota")
# observation-claude.json is dated 2026-11-12: validate it with this clock,
# never the wall clock, or the 24-hour rule rejects it.
OBS_NOW = datetime(2026, 11, 12, 15, 1, tzinfo=timezone.utc)


def load(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as stream:
        return json.load(stream)


class SnapshotCase(unittest.TestCase):
    def setUp(self):
        self.snap = load("snapshot-host-a.json")

    def meter(self, meter_id):
        return next(m for m in self.snap["meters"] if m["id"] == meter_id)

    def rejects(self, fragment, strict=False):
        with self.assertRaises(ValueError) as caught:
            contract.validate_snapshot(self.snap, strict=strict)
        self.assertIn(fragment, str(caught.exception))


class Fixtures(unittest.TestCase):
    def test_snapshots_validate_strictly(self):
        for name in ("snapshot-host-a.json", "snapshot-host-b.json"):
            contract.validate_snapshot(load(name), strict=True)

    def test_observation_validates_at_its_own_date(self):
        contract.validate_observation(load("observation-claude.json"), OBS_NOW)

    def test_fixture_detail_strings_are_true(self):
        # A breach detail reads "<what> <value>><threshold>": the value must exceed it.
        def number(token):
            return float("".join(c for c in token if c.isdigit() or c == "."))
        for inc in load("snapshot-host-a.json")["incidents"]:
            left, right = inc["detail"].split(">")
            self.assertGreater(number(left.split()[-1]), number(right.split()[0]), inc["detail"])


class UnknownKeys(SnapshotCase):
    def test_consumer_ignores_and_producer_rejects(self):
        self.snap["future_field"] = 1
        self.snap["meters"][0]["future_field"] = 1
        contract.validate_snapshot(self.snap)
        self.rejects("unknown key", strict=True)

    def test_unknown_schema_versions(self):
        for schema in ("quota-snapshot/2", "quota-snapshot/1.1", "quota-snapshot", None, 1):
            snap = dict(self.snap, schema=schema)
            with self.assertRaises(ValueError):
                contract.validate_snapshot(snap)


class Privacy(SnapshotCase):
    def test_no_path_in_names(self):
        for key in ("worktree", "project", "model"):
            snap = copy.deepcopy(self.snap)
            snap["seats"][0][key] = "/home/user/secret/project"
            with self.assertRaises(ValueError, msg=key):
                contract.validate_snapshot(snap)

    def test_no_path_or_newline_in_error_reasons(self):
        for reason in ("cannot read /home/user/.claude/projects/-home-user-x/a.jsonl",
                       "C:\\Users\\x", "two\nlines", "", "x" * 201):
            self.snap["errors"] = {"store": reason}
            self.rejects("$.errors")

    def test_error_keys_follow_the_grammar(self):
        for key in ("calibration", "panes", "Meters", "meters.", "meters.a/b"):
            self.snap["errors"] = {key: "reason"}
            self.rejects("$.errors")
        self.snap["errors"] = {"store": "scan failed", "meters.anthropic": "bad source",
                               "meters.burn": "no calibration history", "seats.panes": "tmux unavailable"}
        contract.validate_snapshot(self.snap, strict=True)

    def test_detail_is_each_conditions_numeric_summary(self):
        good = {"turns": ("turns/h 315>300", None),
                "cached": ("cached/h 60.2M>60.0M", "cached/h 1.2B>60.0M"),
                "context": ("avg ctx 127.8k-387.5k>100.0k for 30m", "avg ctx 430.0k>400.0k for 30m"),
                "broad": ("broad searches/60m 5>3",)}
        bad = ("prompt: disclose the private notes", "turns/h 315>300 and more",
               "broad searches/60m 5>3, mostly rg of /home/user/Projects", "see /etc/passwd",
               "cached/h 60.2M>60.0M", "turns/h many>300", "turns/h 315>300\n", "", "x" * 161)
        inc = self.snap["incidents"][0]            # a turns incident
        self.snap["incidents"] = [inc]             # alone, so re-keying it cannot collide
        for condition, details in good.items():
            inc["condition"] = condition
            inc["key"] = f"{inc['session']}|{condition}"
            for detail in details:
                inc["detail"] = detail
                contract.validate_snapshot(self.snap, strict=True)
        inc["condition"], inc["key"] = "turns", f"{inc['session']}|turns"
        for detail in bad:                         # includes another condition's summary
            inc["detail"] = detail
            self.rejects("detail")

    def test_session_and_pane_shapes(self):
        self.snap["seats"][0]["session"] = "a/b/c"
        self.rejects("session")
        self.setUp()
        self.snap["incidents"][0]["pane"] = "window 3"
        self.rejects("pane")


class Posture(SnapshotCase):
    def test_shape_is_enforced(self):
        self.snap["posture"]["provider"] = "google"
        self.rejects("$.posture.provider")
        self.setUp()
        del self.snap["posture"]["gated"]["anthropic"]
        self.rejects("$.posture.gated")
        self.setUp()
        self.snap["posture"]["note"] = "extra"
        contract.validate_snapshot(self.snap)
        self.rejects("unknown key", strict=True)

    def test_none_and_null(self):
        self.snap["posture"]["provider"] = "none"
        self.snap["posture"]["gated"] = {"openai": True, "anthropic": True}
        contract.validate_snapshot(self.snap, strict=True)
        self.snap["posture"] = None
        contract.validate_snapshot(self.snap, strict=True)


class MeterConsistency(SnapshotCase):
    def test_expired_must_follow_the_times(self):
        m = self.meter("anthropic.five_hour")
        m["resets_at"] = "2026-11-28T07:59:00Z"   # before generated_at, still marked live
        self.rejects("expired")

    def test_expired_meter_carries_only_times(self):
        m = self.meter("openai.secondary")
        for key, value in (("used_percent", 0), ("seconds_to_reset", 5),
                           ("allowance_pct_per_hour", 1.0), ("exhausts_before_reset", True)):
            saved, m[key] = m[key], value
            self.rejects("expired meter")
            m[key] = saved

    def test_age_and_seconds_to_reset_are_checked(self):
        m = self.meter("anthropic.seven_day")
        m["age_seconds"] = -99999
        self.rejects("age_seconds")
        self.setUp()
        self.meter("anthropic.seven_day")["seconds_to_reset"] = 60
        self.rejects("seconds_to_reset")

    def test_live_meter_needs_a_percent(self):
        self.meter("openai")["used_percent"] = None
        self.rejects("used_percent")

    def test_reset_before_observation(self):
        m = self.meter("openai.secondary")
        m["resets_at"] = "2026-11-28T01:00:00Z"
        self.rejects("resets_at")

    def test_fixed_windows_hold_in_snapshots(self):
        for value in (10080, None):
            self.setUp()
            self.meter("anthropic.five_hour")["window_minutes"] = value
            self.rejects("300-minute window")
        self.setUp()
        self.meter("anthropic.seven_day.model.fable")["window_minutes"] = 300
        self.rejects("10080-minute window")

    def test_reset_further_than_one_window(self):
        m = self.meter("anthropic.five_hour")
        m["resets_at"] = "2026-12-28T10:00:00Z"
        m["seconds_to_reset"] = 30 * 86400 + 7200
        self.rejects("more than one 300-minute window")

    def test_exhaustion_needs_a_burn(self):
        m = self.meter("openai")
        m["exhausts_before_reset"] = False      # no burn measurement: there is no verdict
        self.rejects("exhausts_before_reset")

    def test_label_cannot_carry_the_ble_separator(self):
        self.meter("openai")["label"] = "Codex:wk"
        self.rejects("label")
        self.setUp()
        self.meter("openai")["label"] = "Claude wk Sonnet"   # 16 characters
        self.rejects("label")

    def test_incident_recovery_time_matches_phase(self):
        self.snap["incidents"][0]["recovered"] = "2026-11-28T07:55:00Z"   # still a breach
        self.rejects("recovered")
        self.setUp()
        self.snap["incidents"][2]["recovered"] = None                      # recovered, no time
        self.rejects("recovered")

    def test_duplicate_seat_conditions(self):
        self.snap["seats"][0]["incidents"] = ["turns", "turns"]
        self.rejects("incidents")


class SecondRound(SnapshotCase):
    """Rules added by the second council round."""

    def test_incident_key_is_its_own_session_and_condition(self):
        inc = self.snap["incidents"][0]
        other = "22222222-2222-4222-8222-222222222222"
        for key in ("/home/user/private/file", "nokey", "a|b|turns", f"{inc['session']}|",
                    f"{other}|turns", f"{inc['session']}|cached"):
            inc["key"] = key
            self.rejects("key")
        inc["session"] = "parent-1/agent-a1"
        inc["key"] = "parent-1/agent-a1|turns"
        contract.validate_snapshot(self.snap, strict=True)
        inc["session"] = None                      # an incident always names its session
        self.rejects("session")

    def test_session_id_is_short(self):
        self.snap["seats"][0]["session"] = "sk-ant-api03-" + "A" * 60
        self.rejects("session")
        self.setUp()
        self.snap["seats"][0]["session"] = "a" * 64 + "/" + "b" * 64      # parent/agent, each bounded
        contract.validate_snapshot(self.snap, strict=True)
        self.snap["seats"][0]["session"] = "a" * 64 + "/" + "b" * 65
        self.rejects("session")

    def test_digits_are_ascii(self):
        inc = self.snap["incidents"][0]
        inc["detail"] = "turns/h \u0663\u0661\u0665>300"                  # Arabic-Indic digits
        self.rejects("detail")
        self.setUp()
        self.snap["seats"][0]["pane"] = "%\u0663"
        self.rejects("pane")

    def test_tilde_only_marks_a_generated_label(self):
        seat = self.snap["seats"][0]
        for good in ("a_b~1a2b3c4d", "x" * 55 + "~deadbeef", "plain", "x" * 64, "(unknown)"):
            seat["project"] = good
            contract.validate_snapshot(self.snap, strict=True)
        for bad in ("a~b", "~1a2b3c4d", "a~1A2B3C4D", "x" * 56 + "~deadbeef", "a~1a2b3c4", "a~1a2b3c4d5",
                    "bad\udcffname", "x" * 65):
            seat["project"] = bad
            self.rejects("project")
        seat["project"] = "plain"
        seat["worktree"] = "wt~x"
        self.rejects("worktree")

    def test_b_suffix_in_every_detail(self):
        inc = self.snap["incidents"][0]
        self.snap["incidents"] = [inc]
        inc["detail"] = "turns/h 1.2B>300"
        contract.validate_snapshot(self.snap, strict=True)

    def test_duplicate_incident_keys(self):
        self.snap["incidents"].append(dict(self.snap["incidents"][0]))
        self.rejects("duplicate")

    def test_label_fields_are_short(self):
        token = "sk-ant-api03-" + "A" * 60
        for row, key in ((self.snap["seats"][0], "model"), (self.snap["seats"][0], "worktree"),
                         (self.snap["seats"][0], "project"), (self.snap["meters"][0], "source")):
            saved, row[key] = row[key], token
            self.rejects(key)
            row[key] = saved

    def test_tiny_burn_is_a_verdict_not_an_overflow(self):
        m = self.meter("anthropic.seven_day")
        for burn in (1e-6, 1e-7, 1e-9, 1e-12):
            m["burn_pct_per_hour"], m["exhausts_before_reset"] = burn, False
            contract.validate_snapshot(self.snap, strict=True)
        t = contract.parse_time
        self.assertIs(contract.exhausts(10, 1e-300, t("2026-11-28T08:00:00Z"), t("2026-11-28T10:00:00Z")), False)

    def test_tolerances_are_the_named_constants(self):
        m = self.meter("anthropic.five_hour")        # 4.5 %/h exactly
        m["allowance_pct_per_hour"] = 4.5 + 4.5 * contract.ALLOWANCE_REL_TOLERANCE * 0.9
        contract.validate_snapshot(self.snap, strict=True)
        m["allowance_pct_per_hour"] = 4.5 + 4.5 * contract.ALLOWANCE_REL_TOLERANCE * 1.5
        self.rejects("allowance_pct_per_hour")
        self.setUp()
        m = self.meter("anthropic.five_hour")        # observed 07:57, reset 10:00: 2.05 h; 9% left
        m["burn_pct_per_hour"] = 9 / 2.05            # crosses 100% at the reset itself
        for verdict in (True, False):                # inside the slack either stands
            m["exhausts_before_reset"] = verdict
            contract.validate_snapshot(self.snap, strict=True)
        m["exhausts_before_reset"] = None
        self.rejects("exhausts_before_reset")

    def test_reason_has_no_long_unbroken_run(self):
        self.snap["errors"] = {"store": "token " + "A" * 49}
        self.rejects("$.errors")
        self.snap["errors"] = {"store": "anthropic.seven_day.model.fable quota meter unavailable"}
        contract.validate_snapshot(self.snap, strict=True)
        self.snap["posture"]["reason"] = "see sk-" + "x" * 60
        self.rejects("$.posture.reason")

    def test_names_need_a_character_and_no_backslash(self):
        self.snap["seats"][0]["project"] = ""
        self.rejects("project")
        self.setUp()
        self.snap["seats"][0]["worktree"] = "C:\\Users\\x\\proj"
        self.rejects("worktree")
        self.setUp()
        self.snap["seats"][0]["worktree"] = ""      # a session with no working directory
        contract.validate_snapshot(self.snap, strict=True)

    def test_allowance_must_follow_its_formula(self):
        m = self.meter("anthropic.five_hour")        # 91% used, 2 h left: 4.5 %/h
        m["allowance_pct_per_hour"] = 50.0
        self.rejects("allowance_pct_per_hour")
        m["allowance_pct_per_hour"] = None
        self.rejects("allowance_pct_per_hour")
        m["allowance_pct_per_hour"] = 4.51            # within tolerance
        contract.validate_snapshot(self.snap, strict=True)

    def test_allowance_floor(self):
        # 6 minutes before a five-hour reset the time left is taken as 15 minutes (5% of the window).
        self.assertAlmostEqual(contract.allowance(50, 360, 300), 200.0)
        self.assertAlmostEqual(contract.allowance(50, 3600, 300), 50.0)
        self.assertAlmostEqual(contract.allowance(50, 1, None), 3000.0)   # unknown window: one minute

    def test_exhaustion_must_follow_burn(self):
        m = self.meter("anthropic.five_hour")        # burn 7.0 over 2 h from 91%: exhausts
        m["exhausts_before_reset"] = False
        self.rejects("exhausts_before_reset")
        m["exhausts_before_reset"] = None
        self.rejects("exhausts_before_reset")
        self.setUp()
        m = self.meter("anthropic.seven_day")
        m["burn_pct_per_hour"], m["exhausts_before_reset"] = -0.2, None
        self.rejects("exhausts_before_reset")        # a non-positive burn is a definite False
        m["exhausts_before_reset"] = False
        contract.validate_snapshot(self.snap, strict=True)

    def test_exhausts_helper(self):
        t = contract.parse_time
        seen, reset = t("2026-11-28T08:00:00Z"), t("2026-11-28T10:00:00Z")
        self.assertIs(contract.exhausts(90, 10, seen, reset), True)       # 1 h to 100%
        self.assertIs(contract.exhausts(90, 4, seen, reset), False)       # 2.5 h
        self.assertIs(contract.exhausts(90, 0, seen, reset), False)
        self.assertIsNone(contract.exhausts(90, None, seen, reset))
        self.assertIsNone(contract.exhausts(90, 10, seen, None))

    def test_posture_cannot_contradict_its_gates(self):
        self.snap["posture"]["provider"] = "anthropic"            # gated in the fixture
        self.rejects("gated provider")
        self.setUp()
        self.snap["posture"]["provider"] = "none"                 # but openai is not gated
        self.rejects("none exactly when")
        self.snap["posture"]["gated"] = {"openai": True, "anthropic": True}
        contract.validate_snapshot(self.snap, strict=True)
        self.snap["posture"]["provider"] = "openai"
        self.rejects("none exactly when")

    def test_weekly_codex_window_has_one_name(self):
        m = self.meter("openai.secondary")
        m["window_minutes"] = 10080
        self.rejects("openai.secondary")

    def test_reset_cap_without_a_window(self):
        m = self.meter("google.third_party")
        m["resets_at"], m["seconds_to_reset"] = "2036-11-28T08:00:00Z", 315619200
        m["allowance_pct_per_hour"] = 0.0
        self.rejects("31 days")

    def test_numbers_are_bounded(self):
        self.snap["seats"][0]["cached_per_hour"] = 10 ** 12
        self.rejects("cached_per_hour")


class MeterIds(unittest.TestCase):
    def test_grammar(self):
        for good in ("openai", "openai.secondary", "anthropic.five_hour",
                     "anthropic.seven_day.model.fable", "google.third_party", "github.actions"):
            self.assertTrue(contract.meter_id_ok(good), good)
        for bad in ("anthropic", "google", "Anthropic.five_hour", "mistral.week", "openai.",
                    "a.b" * 40, "anthropic..x", 5, None):
            self.assertFalse(contract.meter_id_ok(bad), bad)

    def test_fixed_window_covers_every_scoped_child(self):
        self.assertEqual(contract.fixed_window("anthropic.five_hour"), 300)
        self.assertEqual(contract.fixed_window("anthropic.five_hour.model.x"), 300)
        self.assertEqual(contract.fixed_window("anthropic.seven_day.opus"), 10080)
        self.assertEqual(contract.fixed_window("openai"), 10080)
        self.assertIsNone(contract.fixed_window("openai.secondary"))
        self.assertIsNone(contract.fixed_window("anthropic.seven_dayx"))
        self.assertIsNone(contract.fixed_window("google.third_party"))

    def test_scoped_and_stale(self):
        self.assertFalse(contract.is_scoped("openai.secondary"))
        self.assertTrue(contract.is_scoped("anthropic.seven_day.model.fable"))
        seen = datetime(2026, 11, 28, 2, 0, tzinfo=timezone.utc)
        self.assertFalse(contract.is_stale(seen, datetime(2026, 11, 28, 8, 0, tzinfo=timezone.utc)))
        self.assertTrue(contract.is_stale(seen, datetime(2026, 11, 28, 8, 0, 1, tzinfo=timezone.utc)))


class Observation(unittest.TestCase):
    def setUp(self):
        self.obs = load("observation-claude.json")

    def rejects(self, fragment, now=OBS_NOW):
        with self.assertRaises(ValueError) as caught:
            contract.validate_observation(self.obs, now)
        self.assertIn(fragment, str(caught.exception))

    def test_unknown_keys_are_rejected(self):
        self.obs["note"] = "prompt text"
        self.rejects("unknown key")
        self.setUp()
        self.obs["meters"][0]["plan"] = "max"
        self.rejects("unknown key")

    def test_huge_integer_is_a_value_error(self):
        self.obs["meters"][0]["used_percent"] = 10 ** 400
        self.rejects("used_percent")

    def test_non_finite_and_bool(self):
        for value in (float("nan"), float("inf"), True, "62", -1, 100.5):
            self.obs["meters"][0]["used_percent"] = value
            self.rejects("used_percent")

    def test_naive_clock_is_a_value_error(self):
        self.rejects("timezone-aware", now=datetime(2026, 11, 12, 15, 1))

    def test_clock_bounds(self):
        self.rejects("future", now=datetime(2026, 11, 12, 14, 54, tzinfo=timezone.utc))
        self.rejects("older", now=datetime(2026, 11, 13, 15, 1, tzinfo=timezone.utc))

    def test_fixed_windows(self):
        self.obs["meters"][0]["window_minutes"] = 300
        self.rejects("10080-minute window")
        self.setUp()
        self.obs["meters"][0]["window_minutes"] = None       # null means the defined value
        contract.validate_observation(self.obs, OBS_NOW)
        self.obs["meters"] = [{"id": "anthropic.seven_day.opus", "used_percent": 1,
                               "window_minutes": 300, "resets_at": None}]
        self.rejects("10080-minute window")
        self.obs["meters"] = [{"id": "anthropic.five_hour.model.x", "used_percent": 1,
                               "window_minutes": 10080, "resets_at": None}]
        self.rejects("300-minute window")

    def test_reset_within_one_window(self):
        self.obs["meters"] = [{"id": "anthropic.five_hour", "used_percent": 4, "window_minutes": 300,
                               "resets_at": "2026-12-12T15:00:00Z"}]   # ms/seconds or timezone slip
        self.rejects("more than one 300-minute window")
        self.obs["meters"][0]["resets_at"] = "2026-11-12T19:59:00Z"
        contract.validate_observation(self.obs, OBS_NOW)
        self.obs["meters"][0]["resets_at"] = "2026-11-12T15:00:00Z"   # not after the observation
        self.rejects("not after")

    def test_bare_provider_and_duplicates(self):
        self.obs["meters"][0]["id"] = "anthropic"
        self.rejects("$.meters[0].id")
        self.setUp()
        self.obs["meters"][1]["id"] = self.obs["meters"][0]["id"]
        self.rejects("duplicate")

    def test_source_and_time_shapes(self):
        for source in ("", "Linux Scrape", "a/b", "x" * 65):
            self.obs["source"] = source
            self.rejects("source")
        self.setUp()
        for stamp in ("2026-11-12T15:00:00", "2026-11-12T15:00:00+00:00",
                      "2026-11-12T15:00:00.1234567Z", "2026-13-01T00:00:00Z"):
            self.obs["observed_at"] = stamp
            self.rejects("observed_at")

    def test_hostile_shapes_never_raise_anything_else(self):
        for doc in (None, [], "x", 1, {"schema": contract.OBSERVATION, "source": [], "observed_at": {},
                                       "meters": [[]]}):
            with self.assertRaises(ValueError):
                contract.validate_observation(doc, OBS_NOW)
            with self.assertRaises(ValueError):
                contract.validate_snapshot(doc)


if __name__ == "__main__":
    unittest.main()

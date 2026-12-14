#!/usr/bin/env python3
"""Tests for token-calibrate. Run: python3 skills/_shared/usage/tests/test_calibrate.py

Synthetic samples only. The fit must refuse to report weights until the data
can carry them, and must still succeed on whole-percent meters like the real
ones when the token classes vary independently.
"""
import json
import os
import random
import stat
import sys
import unittest
from datetime import timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
import calibrate as cal
import token_usage as tu
from test_token_usage import Env

T0 = tu.parse_ts("2026-10-15T12:00:00Z")
RESET = 1792649883


def at(minute):
    return T0 + timedelta(minutes=minute)


def meter(used, observed, resets_at=RESET, window=10080):
    return {"used_percent": used, "observed": tu.iso(observed), "resets_at": resets_at,
            "window_minutes": window, "source": "test"}


def row(minute, cached=0, uncached=0, output=0, openai=None, baseline=False, **extra):
    meters = {"openai": openai} if openai else {}
    meters.update(extra)
    return {"ts": tu.iso(at(minute)), "host": "h", "baseline": baseline,
            "tokens": {"openai": {"cached": cached, "uncached": uncached, "cache_write": 0, "output": output}},
            "meters": meters}


class Solver(unittest.TestCase):
    def test_nnls_recovers_exact_weights(self):
        rng = random.Random(7)
        a = [[rng.randint(0, 1000) for _ in range(3)] for _ in range(40)]
        b = [2 * x + 5 * z for x, _, z in a]
        w, sse = cal.nnls(a, b)
        self.assertEqual([round(x, 6) for x in w], [2, 0, 5])
        self.assertLess(sse, 1e-6)

    def test_nnls_never_negative(self):
        rng = random.Random(8)
        a = [[rng.randint(1, 1000) for _ in range(3)] for _ in range(40)]
        b = [x - 3 * y for x, y, _ in a]  # the unconstrained solution has a negative weight
        w, _ = cal.nnls(a, b)
        self.assertTrue(all(x >= 0 for x in w), w)

    def test_token_scale_is_not_singular(self):
        rng = random.Random(9)
        a = [[rng.randint(10**11, 10**12), rng.randint(10**8, 10**9), rng.randint(10**7, 10**8)] for _ in range(40)]
        b = [x * 1e-10 + z * 1e-7 for x, _, z in a]
        w, _ = cal.nnls(a, b)
        self.assertAlmostEqual(w[0] / 1e-10, 1, places=6)
        self.assertAlmostEqual(w[2] / 1e-7, 1, places=6)

    def test_singular_system(self):
        self.assertIsNone(cal.solve([[0, 0], [0, 0]], [1, 2]))
        self.assertIsNone(cal.solve([[1.0, 1.0 + 1e-15 * i] for i in range(1, 30)], [2.0] * 29))
        self.assertIsNone(cal.solve([[1, 2], [2, 4], [3, 6]], [1, 2, 3]))

    def test_standard_errors_match_closed_form(self):
        # A^T A = [[11, 4], [4, 3]], so (A^T A)^-1 has diagonal 3/17, 11/17;
        # residuals 0, 1, 0, 1 give sigma^2 = 2 / (4 - 2) = 1.
        se = cal.standard_errors([[1, 0], [0, 1], [1, 1], [3, 1]], [1, 2, 2, 5], [1, 1])
        self.assertAlmostEqual(se[0], (3 / 17) ** 0.5, places=9)
        self.assertAlmostEqual(se[1], (11 / 17) ** 0.5, places=9)
        self.assertIsNone(cal.standard_errors([[1, 0], [0, 1]], [1, 2], [1, 2]))


class Points(unittest.TestCase):
    def test_spans_close_after_three_hours(self):
        samples = [row(0, openai=meter(10, at(0)))]
        samples += [row(10 * i, cached=1, openai=meter(10 + i // 6, at(10 * i))) for i in range(1, 37)]
        got = [p[:2] for p in cal.points(samples, "openai")]
        self.assertEqual(got, [([18, 0, 0], 3), ([18, 0, 0], 3)])  # 0->180 min, 180->360 min

    def test_repeated_reading_accumulates(self):
        samples = [row(0, openai=meter(10, at(0))),
                   row(100, cached=100, openai=meter(10, at(0))),     # same reading: accumulate
                   row(190, cached=50, openai=meter(12, at(185)))]
        self.assertEqual([p[:2] for p in cal.points(samples, "openai")], [([150, 0, 0], 2)])

    def test_short_span_waits(self):
        samples = [row(0, openai=meter(10, at(0))), row(170, cached=5, openai=meter(11, at(170))),
                   row(190, cached=6, openai=meter(12, at(190)))]
        self.assertEqual([p[:2] for p in cal.points(samples, "openai")], [([11, 0, 0], 2)])

    def test_span_restarts(self):
        cases = {
            "new window": row(100, cached=5, openai=meter(12, at(100), RESET + 1)),
            "meter went down": row(100, cached=5, openai=meter(5, at(100))),
            "saturated": row(100, cached=5, openai=meter(100, at(100))),
            "baseline": row(100, cached=5, openai=meter(12, at(100)), baseline=True),
            "gap": row(100 + 6 * 60 + 1, cached=5, openai=meter(12, at(100 + 6 * 60 + 1))),
        }
        for name, middle in cases.items():
            with self.subTest(name):
                t = tu.parse_ts(middle["ts"])
                after = {**row(0, cached=7), "ts": tu.iso(t + timedelta(minutes=200)),
                         "meters": {"openai": {**middle["meters"]["openai"], "used_percent": 50,
                                               "observed": tu.iso(t + timedelta(minutes=200))}}}
                got = cal.points([row(0, openai=meter(10, at(0))), middle, after], "openai")
                if name == "saturated":
                    self.assertEqual(got, [])  # the reading after saturation is a new base
                else:
                    self.assertEqual([p[0] for p in got], [[7, 0, 0]], got)  # nothing from before

    def test_gap_boundary(self):
        exact = [row(0, openai=meter(10, at(0))), row(360, cached=4, openai=meter(12, at(359)))]
        self.assertEqual([p[:2] for p in cal.points(exact, "openai")], [([4, 0, 0], 2)])


def fleet(mode, seed, n=2000):
    """A meter at 2e-9 %/cached token and 4e-6 %/output token, floored to whole
    percent like the real ones and read every 10 minutes. mode: 'indep' (token
    classes vary independently), 'lockstep' (they move together) or 'other'
    (the meter follows something else entirely)."""
    rng = random.Random(seed)
    samples, used, window = [], 0.0, 0
    for i in range(n):
        if mode == "lockstep":
            k = rng.choice([0, 0, 0.2, 1, 3])
            cached, unc, out = int(20e6 * k), int(20e4 * k), int(20e3 * k)
        else:
            cached = int(rng.choice([0, 0.3, 1, 3]) * rng.randint(1, 40) * 1e6)
            out = int(rng.choice([0, 0.3, 1, 3]) * rng.randint(1, 40) * 1e3)
            unc = int(rng.choice([0, 1, 3]) * rng.randint(1, 40) * 1e4)
        used += rng.uniform(0, 0.15) if mode == "other" else cached * 2e-9 + out * 4e-6
        if used >= 99:
            used, window = 0.0, window + 1
        samples.append(row(10 * i, cached, unc, out, openai=meter(float(int(used)), at(10 * i), RESET + window)))
    return samples


class Fit(unittest.TestCase):
    def test_gates_are_pinned(self):
        self.assertEqual((cal.MIN_POINTS, cal.MIN_RISE, cal.MIN_R2, cal.MAX_WEIGHT_SPREAD, cal.MIN_GAIN, cal.SPAN,
                          cal.MAX_SHIFT, cal.MAX_DROPPED_CORRELATION, cal.MAX_WEIGHT_SE, cal.KEEP),
                         (30, 10, 0.5, 0.25, 0.02, timedelta(hours=3), 0.1, 0.9, 0.2, timedelta(days=180)))

    def test_whole_percent_meters_fit_close_to_truth(self):
        f = cal.fit(fleet("indep", 5, 13000), "openai")  # three months of ticks
        self.assertEqual(f["status"], "fitted", f)
        self.assertLessEqual(max(f["weight_error"].values()), cal.MAX_WEIGHT_SE)
        self.assertEqual(f["identified"], ["cached", "output"])
        w = f["weights_pct_per_mtok"]
        self.assertAlmostEqual(w["cached"] / 0.002, 1, delta=0.1)
        self.assertAlmostEqual(w["output"] / 4.0, 1, delta=0.1)
        self.assertNotIn("uncached", w)  # eliminated: no measured weight, not a zero one

    def test_a_class_that_adds_nothing_is_dropped(self):
        samples = fleet("indep", 8, 13000)
        pts = cal.points(samples, "openai")
        full, _ = cal.nnls([p[0] + [p[3]] for p in pts], [p[1] for p in pts])
        self.assertGreater(full[1], 0)  # unconstrained NNLS gives uncached a small weight
        f = cal.fit(samples, "openai")
        self.assertEqual((f["status"], f["identified"]), ("fitted", ["cached", "output"]))
        self.assertNotIn("uncached", f["weights_pct_per_mtok"])

    def test_lockstep_classes_are_never_weighted(self):
        for seed in range(1, 7):
            f = cal.fit(fleet("lockstep", seed), "openai")
            self.assertEqual(f["identified"], [], (seed, f))
            self.assertNotIn("weights_pct_per_mtok", f)

    def test_unrelated_meter_is_never_weighted(self):
        for seed in range(1, 7):
            f = cal.fit(fleet("other", seed), "openai")
            self.assertTrue(f["status"].startswith("raw only"), (seed, f))
            self.assertNotIn("weights_pct_per_mtok", f)

    def test_weight_that_changed_mid_history_is_withheld(self):
        # The cached weight rises 60% halfway through. Alternate spans mix both
        # periods and agree; earlier and later spans do not.
        # (Seed 5 fits if only alternate spans are compared.)
        rng = random.Random(5)
        samples, used, window = [], 0.0, 0
        for i in range(4000):
            cached = int(rng.choice([0, 0.3, 1, 3]) * rng.randint(1, 40) * 1e6)
            out = int(rng.choice([0, 0.3, 1, 3]) * rng.randint(1, 40) * 1e3)
            used += (1 if i < 2000 else 1.6) * cached * 2e-9 + out * 4e-6
            if used >= 99:
                used, window = 0.0, window + 1
            samples.append(row(10 * i, cached, 0, out, openai=meter(float(int(used)), at(10 * i), RESET + window)))
        f = cal.fit(samples, "openai")
        self.assertTrue(f["status"].startswith("raw only: unstable"), f)

    def test_unstable_halves_withhold_weights(self):
        # Precise enough (two standard errors under 20%), yet cached differs by
        # 28% between halves: the split catches what the error bars miss.
        f = cal.fit(fleet("indep", 4, 13000), "openai")
        self.assertTrue(f["status"].startswith("raw only: unstable"), f)

    def test_low_r2_withholds_weights(self):
        # A real but weak relationship: each span's rise is its tokens' share
        # plus zero-mean noise (+0.9, +0.9, -0.9, -0.9, ...) that both halves see alike.
        rng = random.Random(11)
        samples, used = [row(0, openai=meter(10.0, at(0)))], 10.0
        for span in range(1, 61):
            tokens = rng.randint(3, 9) * 10**6
            used += tokens * 3e-7 + (0.9 if span % 4 in (1, 2) else -0.9)
            samples.append(row(180 * span, cached=tokens, openai=meter(round(used, 9), at(180 * span))))
        f = cal.fit(samples, "openai")
        self.assertEqual(f["identified"], ["cached"], f)
        self.assertLess(f["r2"], cal.MIN_R2)
        self.assertTrue(f["status"].startswith("raw only: R^2"), f)

    def test_activity_driven_month_is_too_imprecise(self):
        # Correlated synthetic inputs make individual weights imprecise.
        # These seeds exercise the standard-error gate independently of the other gates.
        for seed in (24, 48):
            rng = random.Random(seed)
            samples, used, window = [], 0.0, 0
            for i in range(4320):
                k = rng.choice([0, 0, 0.3, 1, 3]) * rng.uniform(0.5, 1.5)
                cached = int(k * rng.uniform(5, 30) * 1e6)
                unc = int(k * rng.uniform(1, 5) * 1e4)
                out = int(k * rng.uniform(5, 30) * 1e3)
                used += cached * 2e-9 + out * 4e-6
                if used >= 99:
                    used, window = 0.0, window + 1
                samples.append(row(10 * i, cached, unc, out, openai=meter(float(int(used)), at(10 * i), RESET + window)))
            f = cal.fit(samples, "openai")
            self.assertNotEqual(f["status"], "fitted", (seed, f))
            self.assertGreater(max(v for v in f.get("weight_error", {"x": 1}).values() if v is not None), 0.2, f)

    def test_correlated_dropped_class_withholds_weights(self):
        # Output rides along with cached; cached alone adds little, is dropped,
        # and output would absorb its share. Withhold instead.
        for seed in range(1, 21):
            rng = random.Random(seed)
            samples, used, window = [], 0.0, 0
            for i in range(4320):
                k = rng.choice([0, 0, 0.3, 1, 3]) * rng.uniform(0.5, 1.5)
                cached = int(k * rng.uniform(5, 30) * 1e6)
                out = int(cached * 1e-3 * rng.uniform(0.6, 1.4))
                used += cached * 2e-9 + out * 4e-6
                if used >= 99:
                    used, window = 0.0, window + 1
                samples.append(row(10 * i, cached, 0, out, openai=meter(float(int(used)), at(10 * i), RESET + window)))
            f = cal.fit(samples, "openai")
            self.assertNotEqual(f["status"], "fitted", (seed, f))

    def test_dropped_class_with_real_weight_withholds(self):
        # Uncached rides with cached (|r| ~0.85, under the 0.9 gate) and has a
        # real weight. Elimination keeps uncached and drops cached, whose share
        # the kept weight absorbs; restoring cached moves it by over 20%.
        rng = random.Random(1)
        samples, used, window = [], 0.0, 0
        for i in range(13000):
            cached = int(rng.choice([0, 0.3, 1, 3]) * rng.randint(1, 40) * 1e6)
            out = int(rng.choice([0, 0.3, 1, 3]) * rng.randint(1, 40) * 1e3)
            unc = int(cached * 0.01 * rng.uniform(0.1, 1.9))
            used += cached * 2e-9 + out * 4e-6 + unc * 4e-7
            if used >= 99:
                used, window = 0.0, window + 1
            samples.append(row(10 * i, cached, unc, out, openai=meter(float(int(used)), at(10 * i), RESET + window)))
        f = cal.fit(samples, "openai")
        self.assertLess(f["dropped_correlation"], cal.MAX_DROPPED_CORRELATION, f)
        self.assertLessEqual(max(f["weight_error"].values()), cal.MAX_WEIGHT_SE, f)
        self.assertTrue(f["status"].startswith("raw only: restoring the dropped classes"), f)

    def test_background_burn_is_not_a_token_weight(self):
        # Another host burns 0.3 points an hour regardless of this host's tokens.
        rng = random.Random(5)
        samples, used, window = [], 0.0, 0
        for i in range(13000):
            cached = int(rng.choice([0, 0.3, 1, 3]) * rng.randint(1, 40) * 1e6)
            out = int(rng.choice([0, 0.3, 1, 3]) * rng.randint(1, 40) * 1e3)
            used += cached * 2e-9 + out * 4e-6 + 0.05  # 0.05 per 10-minute tick
            if used >= 99:
                used, window = 0.0, window + 1
            samples.append(row(10 * i, cached, 10**5, out, openai=meter(float(int(used)), at(10 * i), RESET + window)))
        f = cal.fit(samples, "openai")
        self.assertEqual(f["status"], "fitted", f)
        # Without the hours column the steady uncached feed absorbs the background.
        self.assertEqual(sorted(f["weights_pct_per_mtok"]), ["cached", "output"])
        self.assertAlmostEqual(f["background_pct_per_hour"] / 0.3, 1, delta=0.1)

    def test_too_few_spans_is_raw(self):
        samples = fleet("indep", 4)
        spans = cal.points(samples, "openai")
        cut = tu.parse_ts(spans[29][2])  # the base of span 30: keep exactly 29 spans
        f = cal.fit([s for s in samples if tu.parse_ts(s["ts"]) <= cut], "openai")
        self.assertEqual(f["spans"], 29)
        self.assertTrue(f["status"].startswith("raw only: 29 spans"), f)

    def test_too_little_rise_is_raw(self):
        # 40 three-hour spans, each rise exactly proportional to its tokens, 9.75 points in all.
        rng = random.Random(5)
        samples, used = [row(0, openai=meter(10.0, at(0)))], 10.0
        for span in range(1, 41):
            tokens = rng.randint(1, 9) * 10**6
            used += tokens * 2.4e-8  # about 9.6 points over the 40 spans
            samples.append(row(180 * span, cached=tokens, openai=meter(round(used, 9), at(180 * span))))
        f = cal.fit(samples, "openai")
        self.assertLess(f["total_rise"], 10)
        self.assertGreaterEqual(f["spans"], 30)
        self.assertTrue(f["status"].startswith("raw only"), f)


class Burn(unittest.TestCase):
    def test_rate_from_distinct_readings(self):
        samples = [row(0, openai=meter(10, at(0))), row(120, openai=meter(30, at(120)))]
        samples += [row(120 + 10 * i, openai=meter(30, at(120))) for i in range(1, 31)]  # 5 h of repeats
        b = cal.burn(samples, "openai", at(420))
        self.assertEqual((b["percent_per_hour"], b["readings"], b["age_hours"]), (10.0, 2, 5.0))
        self.assertEqual(b["exhausts_at"], tu.iso(at(120) + timedelta(hours=7)))
        self.assertTrue(b["exhausts_before_reset"])

    def test_short_span_has_no_rate(self):
        samples = [row(0, openai=meter(10, at(0))), row(50, openai=meter(30, at(50)))]
        self.assertNotIn("percent_per_hour", cal.burn(samples, "openai", at(50)))

    def test_posture_uses_weekly_meters(self):
        first = {"openai": meter(10, at(0), window=300), "openai.secondary": meter(10, at(0)),
                 "anthropic.seven_day": meter(10, at(0))}
        later = {"openai": meter(70, at(120), window=300), "openai.secondary": meter(30, at(120)),
                 "anthropic.seven_day": meter(20, at(120))}
        env = Env()
        try:
            tu.Store(env.cfg).ensure()
            with open(cal.path_of(env.cfg), "w") as stream:
                for minute, meters in ((0, first), (120, later)):
                    stream.write(json.dumps({**row(minute), "meters": meters}) + "\n")
            rep = cal.report(env.cfg, at(120))
            self.assertEqual(rep["posture"]["weekly_meters"], {"openai": "openai.secondary",
                                                               "anthropic": "anthropic.seven_day"})
            self.assertEqual(rep["posture"]["observed_openai_to_anthropic"], 2.0)
            self.assertEqual(rep["posture"]["target_openai_to_anthropic"], 2.0)
        finally:
            env.close()


class Sample(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.store = tu.Store(self.env.cfg)
        self.store.ensure()

    def tearDown(self):
        self.env.close()

    def add(self, minute, cached, provider="openai"):
        ts = tu.iso(at(minute))
        self.store.append([{"k": f"{provider}:{ts}:{cached}", "ts": ts, "p": provider, "sid": "s",
                            "model": "m", "cwd": "", "n": 1, "cached": cached, "unc": 1, "cw": 2, "out": 3,
                            "ctx": cached}])

    def test_tokens_by_ingestion(self):
        self.add(-5, 1000)
        first = cal.sample(self.env.cfg, at(0))
        self.assertTrue(first["baseline"])
        self.assertEqual(first["tokens"]["openai"]["cached"], 0)  # the baseline counts nothing
        self.add(5, 20)
        self.add(-30, 7)          # scanned late: its turn is older than the previous sample
        self.add(6, 30, "anthropic")
        second = cal.sample(self.env.cfg, at(10))
        self.assertFalse(second["baseline"])
        self.assertEqual(second["tokens"]["openai"], {"cached": 27, "uncached": 2, "cache_write": 4, "output": 6})
        self.assertEqual(second["tokens"]["anthropic"]["cached"], 30)
        self.assertEqual(second["since"], tu.iso(at(0)))
        third = cal.sample(self.env.cfg, at(20))
        self.assertEqual(third["tokens"]["openai"]["cached"], 0)  # nothing counted twice
        self.assertEqual(stat.S_IMODE(os.stat(cal.path_of(self.env.cfg)).st_mode), 0o600)

    def test_duplicate_rows_count_once(self):
        cal.sample(self.env.cfg, at(0))
        self.add(5, 20)
        self.add(5, 20)  # the same key appended twice (a scan interrupted before saving state)
        self.assertEqual(cal.sample(self.env.cfg, at(10))["tokens"]["openai"]["cached"], 20)

    def test_torn_row_recounts_instead_of_losing(self):
        cal.sample(self.env.cfg, at(0))
        self.add(5, 20)
        with open(cal.path_of(self.env.cfg), "a") as stream:
            stream.write('{"ts": "2026-10-15T12:10:00Z", "tokens": {"openai": {"ca')  # crash mid-append
        self.assertEqual(cal.sample(self.env.cfg, at(20))["tokens"]["openai"]["cached"], 20)
        self.assertEqual([r["ts"] for r in cal.read_samples(self.env.cfg)], [tu.iso(at(0)), tu.iso(at(20))])

    def test_torn_line_waits_until_complete(self):
        cal.sample(self.env.cfg, at(0))
        path = os.path.join(self.store.turns_dir, at(1).date().isoformat() + ".jsonl")
        line = json.dumps({"k": "x", "ts": tu.iso(at(1)), "p": "openai", "cached": 9, "n": 1})
        with open(path, "a") as stream:
            stream.write(line[:10])
        self.assertEqual(cal.sample(self.env.cfg, at(10))["tokens"]["openai"]["cached"], 0)
        with open(path, "a") as stream:
            stream.write(line[10:] + "\n")
        self.assertEqual(cal.sample(self.env.cfg, at(20))["tokens"]["openai"]["cached"], 9)

    def test_refuses_to_go_back(self):
        cal.sample(self.env.cfg, at(10))
        for minute in (10, 5):
            with self.assertRaises(ValueError):
                cal.sample(self.env.cfg, at(minute))

    def test_malformed_rows_are_skipped(self):
        cal.sample(self.env.cfg, at(0))
        with open(cal.path_of(self.env.cfg), "a") as stream:
            stream.write("{}\n[1]\nnot json\n" + json.dumps({"ts": "bad", "tokens": {}, "meters": {}}) + "\n")
        self.assertEqual(len(cal.read_samples(self.env.cfg)), 1)
        self.assertEqual(cal.last_sample(self.env.cfg)["ts"], tu.iso(at(0)))
        self.assertEqual(cal.sample(self.env.cfg, at(10))["since"], tu.iso(at(0)))

    def test_old_rows_are_pruned(self):
        cal.sample(self.env.cfg, at(0))
        cal.sample(self.env.cfg, at(0) + cal.KEEP)
        self.assertEqual(len(cal.read_samples(self.env.cfg)), 2)  # not yet stale by a day
        late = at(0) + cal.KEEP + timedelta(days=1, minutes=1)
        cal.sample(self.env.cfg, late)
        self.assertEqual([s["ts"] for s in cal.read_samples(self.env.cfg)],
                         [tu.iso(at(0) + cal.KEEP), tu.iso(late)])

    def test_bad_leading_rows_do_not_stop_pruning(self):
        with open(cal.path_of(self.env.cfg), "w") as stream:
            stream.write("torn\n{}\n" * 30)  # more bad lines than the quick look reads
        cal.sample(self.env.cfg, at(0))
        late = at(0) + cal.KEEP + timedelta(days=1, minutes=1)
        cal.sample(self.env.cfg, late)
        with open(cal.path_of(self.env.cfg)) as stream:
            self.assertEqual([json.loads(line)["ts"] for line in stream], [tu.iso(late)])

    def test_scanned_meter_keeps_flags_never_balance(self):
        day = os.path.join(self.env.home, ".codex/sessions/2026/10/15")
        os.makedirs(day)
        events = [{"timestamp": tu.iso(at(-2)), "type": "session_meta", "payload": {"id": "s1", "cwd": "/w"}}]
        for minute, limit, used in ((-1, "codex", 7.0), (-0.5, "premium", 99.0)):
            events.append({"timestamp": tu.iso(at(minute)), "type": "event_msg", "payload": {
                "type": "token_count", "info": None, "rate_limits": {
                    "limit_id": limit, "plan_type": "pro",
                    "primary": {"used_percent": used, "window_minutes": 10080, "resets_at": RESET},
                    "credits": {"has_credits": True, "unlimited": False, "balance": "PRIVATE-BALANCE"}}}})
        with open(os.path.join(day, "rollout-x-e411f1d9-b767-5f4d-9344-bd51e165d176.jsonl"), "w") as stream:
            stream.writelines(json.dumps(e) + "\n" for e in events)
        tu.scan(self.env.cfg, at(0))
        got = cal.sample(self.env.cfg, at(0))["meters"]["openai"]
        self.assertEqual(got["used_percent"], 7.0)  # the premium bucket did not overwrite it
        self.assertEqual((got["plan_type"], got["has_credits"], got["unlimited"]), ("pro", True, False))
        for path in (cal.path_of(self.env.cfg), self.store.state_path):
            with open(path) as stream:
                self.assertNotIn("PRIVATE-BALANCE", stream.read())


class TickHook(unittest.TestCase):
    def test_tick_samples_and_dry_run_does_not(self):
        from test_tripwire import TripEnv
        env = TripEnv()
        try:
            env.tick(at(0), dry_run=True)
            self.assertEqual(cal.read_samples(env.cfg), [])
            env.tick(at(0))
            env.tick(at(10))
            self.assertEqual([s["ts"] for s in cal.read_samples(env.cfg)], [tu.iso(at(0)), tu.iso(at(10))])
        finally:
            env.close()

    def test_calibration_failure_never_blocks_an_alert(self):
        from test_tripwire import TripEnv
        env = TripEnv()
        real = cal.sample

        def broken(*args, **kwargs):
            raise KeyError("ts")

        try:
            env.turns("lane", at(-60), 60, 67)
            cal.sample = broken
            env.tick(at(0))
            self.assertEqual(len(env.sent()), 1)  # the alert still went out
            with open(os.path.join(env.store.dir, "tripwire.log")) as stream:
                self.assertIn("CALIBRATE-ERROR KeyError", stream.read())
        finally:
            cal.sample = real
            env.close()


if __name__ == "__main__":
    unittest.main()

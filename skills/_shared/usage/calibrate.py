#!/usr/bin/env python3
"""token-calibrate: relate token counts to provider quota meters.

  token-calibrate sample            append one sample (the tripwire tick does this)
  token-calibrate report [--json]   meters, burn rates, projected exhaustion, and
                                    a weight fit once one is defensible

Each sample records, per provider, the tokens this host's store took in since
the previous sample (cached, uncached, cache_write, output), next to the
latest quota meter readings (Codex token_count.rate_limits, newest event
across rollouts; Claude statusline rate_limits). Tokens are attributed by
ingestion -- a byte watermark on the append-only turn files -- so a turn
scanned late still counts once, in the sample that took it in.

Meters move in whole-percent steps, so the fit uses rises over spans of at
least three hours, regressed on the tokens taken in over the same span, with
non-negative weights (exact 3-variable NNLS). It is reported only when it is
defensible: at least MIN_POINTS spans, a total rise of at least MIN_RISE
points, R^2 >= MIN_R2, every reported class explaining variance on its own
(classes that move in lockstep cannot be told apart and are not reported; a
dropped class whose restoration moves a kept weight, or that moves in step
with a kept one, withholds the fit), the
span's hours fitted alongside so constant-rate burn from elsewhere is not read
as a token weight,
two standard errors within MAX_WEIGHT_SE of each weight, and weights that
agree within MAX_WEIGHT_SPREAD both between alternate spans and between
earlier and later spans. The report shows that spread beside each
weight. The gates are conservative on purpose: expect weeks of data, and
expect "raw only" to be the common answer. Until then the report gives raw numbers and says
why no weights are shown.

Known bias, stated rather than hidden: the meters are account-wide and count
every host, while the token counts are this host's. Weights fitted on one
host absorb the other hosts' share. Summing samples across the fleet is the
cure; until then the report names the hosts its samples came from.
"""
import argparse
import fcntl
import itertools
import json
import os
import socket
import sys
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import token_usage as tu

FIELDS = ("cached", "uncached", "cache_write", "output")
FIT_FIELDS = ("cached", "uncached", "output")  # cache_write is folded into uncached
MIN_POINTS = 30
MIN_RISE = 10
MIN_R2 = 0.5                   # whole-percent meters cap R^2 well below 1
MAX_WEIGHT_SPREAD = 0.25       # |w_half1 - w_half2| / w, per reported class
MAX_SHIFT = 0.1                # |w_all_classes - w_kept| / w, per reported class
MAX_WEIGHT_SE = 0.2            # two standard errors / w, per reported class
MAX_DROPPED_CORRELATION = 0.9  # |r| between a dropped and a kept class
MIN_GAIN = 0.02                # variance a class must explain on its own to be kept
GAP = timedelta(hours=6)       # longer between samples: a reading's history is broken
SPAN = timedelta(hours=3)      # shortest span a fitted rise is measured over
KEEP = timedelta(days=180)     # calibration rows kept: a defensible fit takes months
WEEK = 10080                   # minutes in a weekly window
METER_PROVIDER = {"openai": "openai", "openai.secondary": "openai",
                  "anthropic.five_hour": "anthropic", "anthropic.seven_day": "anthropic"}
# Historical burn-ratio reference, separate from live allowance-based posture.
POSTURE = {"openai": 2.0, "anthropic": 1.0}


def path_of(cfg):
    return os.path.join(tu.Store(cfg).dir, "calibration.jsonl")


def valid(row):
    return (isinstance(row, dict) and tu.parse_ts(row.get("ts")) is not None
            and isinstance(row.get("tokens"), dict) and isinstance(row.get("meters"), dict))


def read_samples(cfg):
    """Every well-formed sample; anything else (a torn or foreign line) is skipped."""
    out = []
    try:
        with open(path_of(cfg), encoding="utf-8") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if valid(row):
                    out.append(row)
    except FileNotFoundError:
        pass
    return out


def count(value):
    """A non-negative integer count, or 0 for anything else in a turn row."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def ingest(store, prev):
    """Tokens per provider appended to the store since the previous sample.

    The watermark is a byte offset per day file, kept in each sample row, so
    the counts and the watermark that produced them land in one append: a row
    lost or torn before it is complete leaves the previous watermark, and its
    tokens are counted by the next sample instead of lost. Only complete lines
    are consumed. Without a previous row the watermark starts at the end of
    every file and nothing is counted: a baseline.
    Returns (tokens, turns, baseline, marks).
    """
    marks = prev.get("marks") if prev else None
    baseline = not isinstance(marks, dict) or not all(
        isinstance(v, int) and not isinstance(v, bool) for v in marks.values())
    if baseline:
        marks = {}
    tokens = {p: dict.fromkeys(FIELDS, 0) for p in ("openai", "anthropic")}
    turns = dict.fromkeys(tokens, 0)
    try:
        names = sorted(n for n in os.listdir(store.turns_dir) if tu.DAY_FILE.match(n))
    except FileNotFoundError:
        names = []
    new_marks, seen = {}, set()
    for name in names:
        path = os.path.join(store.turns_dir, name)
        with open(path, "rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            if baseline:
                new_marks[name] = size
                continue
            start = marks.get(name, 0)
            if start > size:  # the file was rewritten: start over
                start = 0
            stream.seek(start)
            data = stream.read(size - start)
        complete = data[:data.rfind(b"\n") + 1]
        new_marks[name] = start + len(complete)
        for line in complete.splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict) or rec.get("k") in seen or rec.get("p") not in tokens:
                continue
            seen.add(rec.get("k"))
            t = tokens[rec["p"]]
            t["cached"] += count(rec.get("cached"))
            t["uncached"] += count(rec.get("unc"))
            t["cache_write"] += count(rec.get("cw"))
            t["output"] += count(rec.get("out"))
            turns[rec["p"]] += count(rec.get("n"))
    return tokens, turns, baseline, new_marks


def last_sample(cfg):
    """The newest well-formed row, reading only the file's tail."""
    try:
        with open(path_of(cfg), "rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            stream.seek(max(0, size - 65536))
            lines = stream.read().splitlines()
    except FileNotFoundError:
        return None
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if valid(row):
            return row
    return None


def prune(cfg, now):
    """Drop rows older than KEEP, at most once a day (when the oldest is stale)."""
    path = path_of(cfg)
    oldest = None
    try:
        with open(path, encoding="utf-8") as stream:
            for line in itertools.islice(stream, 50):  # the first well-formed row
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if valid(row):
                    oldest = tu.parse_ts(row["ts"])
                    break
            else:
                oldest = now - KEEP - timedelta(days=2)  # a run of bad lines: rewrite once
    except FileNotFoundError:
        return
    if oldest is None or now - oldest <= KEEP + timedelta(days=1):
        return
    keep = [s for s in read_samples(cfg) if now - tu.parse_ts(s["ts"]) <= KEEP]
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.writelines(json.dumps(s, sort_keys=True, separators=(",", ":")) + "\n" for s in keep)
    os.replace(tmp, path)


def sample(cfg, now, store=None):
    """Append one sample. The caller holds the tripwire lock."""
    store = store or tu.Store(cfg)
    store.ensure()
    prev = last_sample(cfg)
    if prev is not None and tu.parse_ts(prev["ts"]) >= now:
        raise ValueError(f"calibration: a sample at or after {tu.iso(now)} exists; refusing to go back")
    tokens, turns, baseline, marks = ingest(store, prev)
    meters = tu.load_state(store.state_path)["meters"]
    row = {"ts": tu.iso(now), "since": prev["ts"] if prev else None, "baseline": baseline,
           "host": socket.gethostname().split(".")[0], "tokens": tokens, "turns": turns, "meters": meters,
           "marks": marks}
    fd = os.open(path_of(cfg), os.O_CREAT | os.O_RDWR | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a+b") as stream:
        size = os.fstat(stream.fileno()).st_size
        # A row torn by a crash has no newline: end it, so this row stays readable.
        torn = size > 0 and os.pread(stream.fileno(), 1, size - 1) != b"\n"
        stream.write((b"\n" if torn else b"") + json.dumps(row, sort_keys=True, separators=(",", ":")).encode() + b"\n")
    prune(cfg, now)
    return row


# ---------------------------------------------------------------- fitting

def solve(a, b):
    """Least squares for small dense systems via normal equations; None if singular.

    Columns are scaled to unit maximum first, so the pivot test is relative
    to the data rather than an absolute epsilon.
    """
    n = len(a[0])
    scale = [max(abs(r[i]) for r in a) for i in range(n)]
    if any(s == 0 for s in scale):
        return None
    a = [[r[i] / scale[i] for i in range(n)] for r in a]
    ata = [[sum(r[i] * r[j] for r in a) for j in range(n)] for i in range(n)]
    atb = [sum(r[i] * y for r, y in zip(a, b)) for i in range(n)]
    tol = 1e-12 * max(ata[i][i] for i in range(n))
    m = [row[:] + [v] for row, v in zip(ata, atb)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(m[r][col]))
        if abs(m[pivot][col]) <= tol:
            return None
        m[col], m[pivot] = m[pivot], m[col]
        for r in range(n):
            if r != col:
                f = m[r][col] / m[col][col]
                m[r] = [x - f * y for x, y in zip(m[r], m[col])]
    return [m[i][n] / m[i][i] / scale[i] for i in range(n)]


def nnls(a, b):
    """Exact non-negative least squares for a few columns: best feasible subset."""
    n = len(a[0])
    best = ([0.0] * n, sum(y * y for y in b))
    for k in range(1, n + 1):
        for cols in itertools.combinations(range(n), k):
            w = solve([[r[c] for c in cols] for r in a], b)
            if w is None or any(x < 0 for x in w):
                continue
            full = [0.0] * n
            for c, x in zip(cols, w):
                full[c] = x
            sse = sum((y - sum(wi * xi for wi, xi in zip(full, r))) ** 2 for r, y in zip(a, b))
            if sse < best[1]:
                best = (full, sse)
    return best


def meter_of(sample_row, meter):
    m = sample_row["meters"].get(meter)
    if not isinstance(m, dict) or isinstance(m.get("used_percent"), bool) \
            or not isinstance(m.get("used_percent"), (int, float)) or tu.parse_ts(m.get("observed")) is None:
        return None
    return m


def points(samples, meter):
    """(tokens, meter rise) over non-overlapping spans of at least SPAN.

    Meters move in whole-percent steps, so a ten-minute rise is mostly 0 or 1
    and says little. A span closes at the first fresh reading SPAN or more
    after it opened, and the next span opens there. Increments, not running
    totals: two cumulative series that both rise can correlate strongly whatever
    drives them, which would pass an R^2
    gate without meaning anything.

    A span is abandoned at a new resets_at, a meter that went down, a
    saturated meter (100%: credits in use), a baseline sample, or a gap over
    GAP between samples. A reading repeated by later samples adds nothing;
    their tokens accumulate in the open span.
    """
    provider = METER_PROVIDER[meter]
    out, base, acc, prev_ts = [], None, None, None
    for s in samples:
        ts = tu.parse_ts(s["ts"])
        t = s["tokens"].get(provider) or {}
        vec = [t.get("cached", 0), t.get("uncached", 0) + t.get("cache_write", 0), t.get("output", 0)]
        if s.get("baseline") or (prev_ts is not None and ts - prev_ts > GAP):
            base, acc = None, None
        prev_ts = ts
        if acc is not None:
            acc = [x + y for x, y in zip(acc, vec)]
        m = meter_of(s, meter)
        if m is None:
            continue
        # A repeated reading has the base's observation time or a later one
        # under SPAN, so it never closes a span: its tokens just accumulate.
        if m["used_percent"] >= 100:
            base, acc = None, None
            continue
        if base is None or acc is None or base.get("resets_at") != m.get("resets_at") \
                or m["used_percent"] < base["used_percent"]:
            base, acc = m, [0, 0, 0]
            continue
        if tu.parse_ts(m["observed"]) - tu.parse_ts(base["observed"]) < SPAN:
            continue
        hours = (tu.parse_ts(m["observed"]) - tu.parse_ts(base["observed"])).total_seconds() / 3600
        out.append((acc, m["used_percent"] - base["used_percent"], base["observed"], hours))
        base, acc = m, [0, 0, 0]
    return out


def identified(a, b, sst, tokens):
    """Backward elimination over the token columns: drop any class whose
    removal loses less than MIN_GAIN of the variance, then refit. Columns not
    in tokens (the span's hours, for burn from elsewhere) are always fitted
    and never reported as a class. Classes that move in lockstep can stand in
    for each other: if any dropped class fits as well as a kept one, nothing
    is reported. Returns (kept token columns, full weight vector, sse)."""
    n = len(a[0])
    forced = [c for c in range(n) if c not in tokens]
    cols = list(tokens)
    while cols:
        use = cols + forced
        w, sse = nnls([[r[c] for c in use] for r in a], b)
        costs = []  # a zero-weight class costs nothing to drop, so it goes first
        for c in cols:
            rest = [k for k in use if k != c]
            without = nnls([[r[k] for k in rest] for r in a], b)[1] if rest else sum(y * y for y in b)
            costs.append(((without - sse) / sst if sst else 0.0, c))
        cost, weakest = min(costs)
        if cost >= MIN_GAIN:
            # A dropped class that fits as well in place of a kept one means
            # the two move together and the choice between them is arbitrary.
            for c in cols:
                for d in set(tokens) - set(cols):
                    swap = [d if k == c else k for k in use]
                    if (nnls([[r[k] for k in swap] for r in a], b)[1] - sse) / sst < MIN_GAIN:
                        return [], [0.0] * n, sse
            full = [0.0] * n
            for c, x in zip(use, w):
                full[c] = x
            return cols, full, sse
        cols = [c for c in cols if c != weakest]
    return [], [0.0] * n, sum(y * y for y in b)


def standard_errors(a, b, w):
    """Least-squares standard error of each weight, or None when singular.

    sigma^2 (A^T A)^-1 with sigma^2 = sse / (n - p). Whole-percent rounding
    is not Gaussian noise, so these are a yardstick, not an exact interval.
    """
    n, p = len(a), len(a[0])
    if n <= p:
        return None
    sse = sum((y - sum(wi * xi for wi, xi in zip(w, r))) ** 2 for r, y in zip(a, b))
    sigma2 = sse / (n - p)
    ata = [[sum(r[j] * r[k] for r in a) for k in range(p)] for j in range(p)]
    out = []
    for i in range(p):
        # (A^T A)^-1 [i][i] via one solve against the unit vector.
        unit = [1.0 if k == i else 0.0 for k in range(p)]
        col = solve_square(ata, unit)
        if col is None:
            return None
        out.append((sigma2 * max(col[i], 0.0)) ** 0.5)
    return out


def solve_square(m, v):
    """Solve m x = v for a small square m; None if singular."""
    n = len(m)
    scale = [max(abs(m[i][i]), 1e-300) for i in range(n)]
    aug = [[m[i][j] / (scale[i] * scale[j]) ** 0.5 for j in range(n)] + [v[i] / scale[i] ** 0.5] for i in range(n)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(aug[r][col]))
        if abs(aug[pivot][col]) <= 1e-12:
            return None
        aug[col], aug[pivot] = aug[pivot], aug[col]
        for r in range(n):
            if r != col:
                f = aug[r][col] / aug[col][col]
                aug[r] = [x - f * y for x, y in zip(aug[r], aug[col])]
    return [aug[i][n] / aug[i][i] / scale[i] ** 0.5 for i in range(n)]


def correlation(x, y):
    mx, my = sum(x) / len(x), sum(y) / len(y)
    sxy = sum((p - mx) * (q - my) for p, q in zip(x, y))
    sxx = sum((p - mx) ** 2 for p in x)
    syy = sum((q - my) ** 2 for q in y)
    return sxy / (sxx * syy) ** 0.5 if sxx and syy else 0.0


def fit(samples, meter):
    pts = points(samples, meter)
    total_rise = sum(p[1] for p in pts)
    result = {"meter": meter, "spans": len(pts), "total_rise": total_rise}
    if len(pts) < MIN_POINTS or total_rise < MIN_RISE:
        result["status"] = (f"raw only: {len(pts)} spans and {total_rise:g} points of rise, "
                            f"need {MIN_POINTS} and {MIN_RISE}")
        return result
    # Columns: the token classes, then the span's hours. A meter that also
    # rises with time alone (other hosts, other harnesses on the account)
    # must not be read as a token weight.
    a = [p[0] + [p[3]] for p in pts]
    b = [p[1] for p in pts]
    mean = sum(b) / len(b)
    sst = sum((y - mean) ** 2 for y in b)
    tokens = range(len(FIT_FIELDS))
    cols, w, sse = identified(a, b, sst, tokens)
    r2 = 1 - sse / sst if sst else 0.0
    result["r2"] = round(r2, 3)
    result["identified"] = [FIT_FIELDS[c] for c in cols]
    # A dropped class that carries real weight lends its share to a kept one
    # it moves with: the kept weight is then biased, however stable. Refit
    # with every class; if a kept weight moves by more than MAX_SHIFT,
    # withhold. (Mere correlation is not enough: on a real host every class
    # rises with activity, and a dropped class of weight zero changes nothing.)
    # And when a dropped class moves almost in step with a kept one (|r| at or
    # above MAX_DROPPED_CORRELATION), no fit can say which of them the meter
    # follows, even if restoring it changes nothing.
    shift = tangled = 0.0
    if cols:
        everything, _ = nnls(a, b)
        shift = max(abs(everything[c] - w[c]) / w[c] for c in cols)
        tangled = max((abs(correlation([r[c] for r in a], [r[d] for r in a]))
                       for c in cols for d in tokens if d not in cols), default=0.0)
        result["shift_with_dropped"] = round(shift, 3)
        result["dropped_correlation"] = round(tangled, 3)
        # Stability: fit alternate spans separately on the identified classes;
        # each weight's disagreement between the halves, relative to the full fit.
        use = cols + [len(FIT_FIELDS)]
        sub = [[r[c] for c in use] for r in a]
        mid = len(sub) // 2
        # Alternate spans test noise; earlier vs later spans test drift (a
        # weight that changed mid-history would agree across alternate halves).
        fits = [nnls(sub[i::2], b[i::2])[0] for i in (0, 1)] + [nnls(sub[:mid], b[:mid])[0],
                                                               nnls(sub[mid:], b[mid:])[0]]
        result["weight_spread"] = {FIT_FIELDS[c]: round(max(abs(fits[0][k] - fits[1][k]),
                                                            abs(fits[2][k] - fits[3][k])) / w[c], 3)
                                   for k, c in enumerate(cols)}
        # One split is one draw and can agree by chance, so each weight is also
        # gated on its own standard errors (two of them, roughly a 95% interval,
        # not a bound) staying within MAX_WEIGHT_SE.
        se = standard_errors(sub, b, [w[c] for c in use])
        result["weight_error"] = {FIT_FIELDS[c]: round(2 * se[k] / w[c], 3) if se else None
                                  for k, c in enumerate(cols)}
    if not cols:
        result["status"] = "raw only: no token class is identifiable (none explains the meter, or classes move together)"
    elif r2 < MIN_R2:
        result["status"] = f"raw only: R^2 {r2:.2f} < {MIN_R2}"
    elif tangled >= MAX_DROPPED_CORRELATION:
        result["status"] = (f"raw only: a dropped token class moves in step with a kept one (r={tangled:.2f}, "
                            f"max {MAX_DROPPED_CORRELATION}); which one the meter follows cannot be told")
    elif shift > MAX_SHIFT:
        result["status"] = (f"raw only: restoring the dropped classes moves a kept weight by {shift:.2f} "
                            f"(max {MAX_SHIFT}); the kept weight absorbs a dropped class's share")
    elif any(e is None or e > MAX_WEIGHT_SE for e in result["weight_error"].values()):
        result["status"] = ("raw only: imprecise (a weight's two standard errors are "
                            + ", ".join(f"{k} {'?' if e is None else f'{e:.0%}'}"
                                        for k, e in result["weight_error"].items())
                            + f"; max {MAX_WEIGHT_SE:.0%})")
    elif max(result["weight_spread"].values()) > MAX_WEIGHT_SPREAD:
        result["status"] = (f"raw only: unstable between alternate spans (a weight differs by "
                            f"{max(result['weight_spread'].values()):.2f}, max {MAX_WEIGHT_SPREAD})")
    else:
        result["status"] = "fitted"
        # Only identified classes: an eliminated class has no measured weight, not a zero one.
        result["weights_pct_per_mtok"] = {FIT_FIELDS[c]: round(w[c] * 1e6, 6) for c in cols}
        result["background_pct_per_hour"] = round(w[len(FIT_FIELDS)], 6)
    return result


# ---------------------------------------------------------------- projection

def burn(samples, meter, now, hours=24):
    """Percent per hour between distinct readings of the latest reset window."""
    seen, readings = set(), []
    for s in samples:
        m = meter_of(s, meter)
        if m is None or m["observed"] in seen:
            continue
        seen.add(m["observed"])
        at = tu.parse_ts(m["observed"])
        if at >= now - timedelta(hours=hours):
            readings.append((at, m))
    if not readings:
        return None
    readings.sort(key=lambda r: r[0])
    last = readings[-1][1]
    same = [(t, m) for t, m in readings if m.get("resets_at") == last.get("resets_at")]
    t0, m0 = same[0]
    t1, m1 = same[-1]
    span = (t1 - t0).total_seconds() / 3600
    out = {"used_percent": m1["used_percent"], "resets_at": m1.get("resets_at"), "observed": m1["observed"],
           "window_minutes": m1.get("window_minutes"), "readings": len(same), "span_hours": round(span, 2),
           "age_hours": round((now - t1).total_seconds() / 3600, 2)}
    if span >= 1:
        rate = (m1["used_percent"] - m0["used_percent"]) / span
        out["percent_per_hour"] = round(rate, 3)
        if rate > 0 and m1["used_percent"] < 100:
            hours_left = (100 - m1["used_percent"]) / rate
            exhausts = t1 + timedelta(hours=hours_left)  # from the reading, not from now
            out["exhausts_at"] = tu.iso(exhausts)
            reset = m1.get("resets_at")
            if isinstance(reset, (int, float)) and not isinstance(reset, bool):
                out["exhausts_before_reset"] = exhausts.timestamp() < reset
    return out


def weekly(rows, provider):
    """The provider's weekly meter: the one whose window is 10080 minutes."""
    for meter, row in rows.items():
        b = row["burn"] or {}
        if METER_PROVIDER[meter] == provider and b.get("window_minutes") == WEEK:
            return meter
    return None


def report(cfg, now):
    samples = read_samples(cfg)
    meters = sorted({k for s in samples for k in s["meters"] if k in METER_PROVIDER})
    rows = {m: {"burn": burn(samples, m, now), "fit": fit(samples, m)} for m in meters}
    chosen = {p: weekly(rows, p) for p in ("openai", "anthropic")}
    rates = {p: (rows[m]["burn"] or {}).get("percent_per_hour") if m else None for p, m in chosen.items()}
    posture = {"target_openai_to_anthropic": POSTURE["openai"] / POSTURE["anthropic"],
               "weekly_meters": chosen}
    if rates["openai"] is not None and rates["anthropic"]:
        posture["observed_openai_to_anthropic"] = round(rates["openai"] / rates["anthropic"], 2)
    else:
        posture["observed_openai_to_anthropic"] = None
        posture["note"] = "needs a rising weekly meter on both providers over at least an hour"
    hosts = sorted({s.get("host") or "?" for s in samples})
    return {"samples": len(samples), "hosts": hosts, "meters": rows, "posture": posture,
            "bias": "meters are account-wide; token counts are these hosts' only"}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="token-calibrate", description=__doc__.split("\n\n")[0])
    ap.add_argument("--config")
    ap.add_argument("--now", help=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("sample")
    r = sub.add_parser("report")
    r.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    cfg = tu.load_config(args.config)
    now = tu.parse_now(args.now)
    if args.cmd == "sample":
        store = tu.Store(cfg)
        store.ensure()
        fd = os.open(os.path.join(store.dir, "tripwire.lock"), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)  # never interleave with a tick's sample
            tu.scan(cfg, now)
            row = sample(cfg, now, store)
        except ValueError as error:
            print(f"token-calibrate: {error}", file=sys.stderr)
            return 1
        finally:
            os.close(fd)
        print(json.dumps({k: row[k] for k in ("ts", "since", "baseline", "turns")}))
        return 0
    rep = report(cfg, now)
    if args.json:
        json.dump(rep, sys.stdout, indent=1, sort_keys=True)
        print()
        return 0
    print(f"{rep['samples']} samples from {', '.join(rep['hosts']) or '-'}; {rep['bias']}")
    for meter, row in rep["meters"].items():
        b = row["burn"] or {}
        line = f"{meter}: {b.get('used_percent', '?')}% used (observed {b.get('observed', '?')})"
        if "percent_per_hour" in b:
            line += f", {b['percent_per_hour']}%/h over {b['span_hours']}h"
        if "exhausts_at" in b:
            line += f", exhausts {b['exhausts_at']}" + (" BEFORE reset" if b.get("exhausts_before_reset") else "")
        print(line)
        f = row["fit"]
        detail = ""
        if f["status"] == "fitted":
            detail = ", R^2 {}, %/Mtok {}".format(f["r2"], ", ".join(
                f"{k} {v:g} ±{f['weight_error'][k]:.0%} (halves differ {f['weight_spread'][k]:.0%})"
                for k, v in f["weights_pct_per_mtok"].items()))
        print(f"  fit: {f['status']}{detail}")
    p = rep["posture"]
    print(f"posture OpenAI:Anthropic weekly burn target {p['target_openai_to_anthropic']}:1, observed "
          + (f"{p['observed_openai_to_anthropic']}:1" if p["observed_openai_to_anthropic"] is not None
             else f"n/a ({p['note']})"))
    return 0


if __name__ == "__main__":
    sys.exit(main())

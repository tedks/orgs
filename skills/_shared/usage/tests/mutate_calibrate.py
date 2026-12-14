#!/usr/bin/env python3
"""Mutation check for calibration: each gate and attribution rule must be load-bearing.

Same method as mutate_tripwire.py; a mutant names its file. Exit status is
the number of survivors.
"""
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(HERE)
C, T, U = "calibrate.py", "tripwire.py", "token_usage.py"

MUTANTS = [
    (C, "min spans 30", "MIN_POINTS = 30", "MIN_POINTS = 29"),
    (C, "min rise gate", "or total_rise < MIN_RISE:", ":"),
    (C, "r2 gate", "elif r2 < MIN_R2:", "elif False:"),
    (C, "weight spread gate", 'elif max(result["weight_spread"].values()) > MAX_WEIGHT_SPREAD:', "elif False:"),
    (C, "weak class kept", "if cost >= MIN_GAIN:", "if True:"),
    (C, "lockstep swap ignored", "                        return [], [0.0] * n, sse\n", "                        pass\n"),
    (C, "negative weights allowed", "if w is None or any(x < 0 for x in w):", "if w is None:"),
    (C, "relative pivot", "tol = 1e-12 * max(ata[i][i] for i in range(n))", "tol = 1e-300"),
    (C, "span not enforced", 'tu.parse_ts(base["observed"]) < SPAN:', 'tu.parse_ts(base["observed"]) < timedelta(0):'),
    (C, "spans overlap", '        base, acc = m, [0, 0, 0]\n    return out', "    return out"),
    (C, "gap not restarted", "ts - prev_ts > GAP", "ts - prev_ts > GAP * 100"),
    (C, "baseline not restarted", 'if s.get("baseline") or ', "if "),
    (C, "reset window ignored", 'base.get("resets_at") != m.get("resets_at") \\\n', "False \\\n"),
    (C, "falling meter ignored", 'or m["used_percent"] < base["used_percent"]:', ":"),
    (C, "saturated meter used", 'if m["used_percent"] >= 100:', "if False:"),
    (C, "burn counts repeats", 'if m is None or m["observed"] in seen:', "if m is None:"),
    (C, "burn exhaustion from now", "exhausts = t1 + timedelta(hours=hours_left)", "exhausts = now + timedelta(hours=hours_left)"),
    (C, "half-hour burn span", "if span >= 1:", "if span >= 0:"),
    (C, "weekly by window", 'b.get("window_minutes") == WEEK', "True"),
    (C, "posture 2:1", 'POSTURE = {"openai": 2.0, "anthropic": 1.0}', 'POSTURE = {"openai": 1.0, "anthropic": 1.0}'),
    (C, "baseline counts history", "                new_marks[name] = size\n                continue\n", "                pass\n"),
    (C, "watermark not in the row", '           "marks": marks}', "}"),
    (C, "no drift check", "+ [nnls(sub[:mid], b[:mid])[0],", "+ [nnls(sub[0::2], b[0::2])[0],"),
    (C, "drift check unused", "abs(fits[2][k] - fits[3][k])) / w[c], 3)", "0) / w[c], 3)"),
    (C, "bad leading rows stop pruning", "oldest = now - KEEP - timedelta(days=2)  # a run of bad lines: rewrite once",
     "return"),
    (C, "no hours column", "a = [p[0] + [p[3]] for p in pts]", "a = [p[0] + [0.0] for p in pts]"),
    (C, "dropped-class correlation ignored", "elif tangled >= MAX_DROPPED_CORRELATION:", "elif False:"),
    (C, "shift ignored", "elif shift > MAX_SHIFT:", "elif False:"),
    (C, "standard errors ignored", 'elif any(e is None or e > MAX_WEIGHT_SE for e in result["weight_error"].values()):',
     "elif False:"),
    (C, "standard error reads the wrong diagonal", "max(col[i], 0.0)", "max(col[0], 0.0)"),
    (C, "standard error degrees of freedom", "sigma2 = sse / (n - p)", "sigma2 = sse / n"),
    (C, "eliminated class reported", "{FIT_FIELDS[c]: round(w[c] * 1e6, 6) for c in cols}",
     "{f: round(x * 1e6, 6) for f, x in zip(FIT_FIELDS, w)}"),
    (C, "torn line consumed", 'complete = data[:data.rfind(b"\\n") + 1]', "complete = data"),
    (C, "duplicates counted", 'rec.get("k") in seen or ', ""),
    (C, "clock may go back", 'if prev is not None and tu.parse_ts(prev["ts"]) >= now:', "if False:"),
    (C, "malformed rows read", "                if valid(row):\n                    out.append(row)", "                out.append(row)"),
    (C, "no pruning", "keep = [s for s in read_samples(cfg) if now - tu.parse_ts(s[\"ts\"]) <= KEEP]",
     "keep = read_samples(cfg)"),
    (C, "sample file mode", "os.O_CREAT | os.O_RDWR | os.O_APPEND, 0o600)", "os.O_CREAT | os.O_RDWR | os.O_APPEND, 0o644)"),
    (C, "torn tail joined", '(b"\\n" if torn else b"")', 'b""'),
    (T, "calibration error stops the tick",
     "except Exception as error:  # noqa: BLE001 -- calibration never blocks an alert",
     "except OSError as error:  # noqa: BLE001 -- calibration never blocks an alert"),
    (U, "premium bucket overwrites",
     'if isinstance(rl, dict) and rl.get("limit_id") in (None, "codex"):',
     'if isinstance(rl, dict):'),
    (U, "balance recorded", 'flags = {"plan_type": text(rl.get("plan_type"))}',
     'flags = {"plan_type": text(rl.get("plan_type")), "balance": credits.get("balance")}'),
]


def main():
    sources = {}
    for name in {m[0] for m in MUTANTS}:
        with open(os.path.join(SRC, name), encoding="utf-8") as stream:
            sources[name] = stream.read()
    survivors = []
    with tempfile.TemporaryDirectory(prefix="mutate-calibrate.") as tmp:
        work = os.path.join(tmp, "usage")
        shutil.copytree(SRC, work, ignore=shutil.ignore_patterns("__pycache__"))
        # -B: no .pyc, so a same-size mutant written within the same second
        # can never run a previous mutant's cached bytecode.
        suite = [sys.executable, "-B", os.path.join(work, "tests", "test_calibrate.py")]
        if subprocess.run(suite, capture_output=True, timeout=600, check=False).returncode != 0:
            print("BASELINE FAILS: fix the suite before mutating")
            return len(MUTANTS)
        for name, label, old, new in MUTANTS:
            base = sources[name]
            if base.count(old) != 1:
                print(f"STALE   {label}: pattern found {base.count(old)} times")
                survivors.append(label)
                continue
            target = os.path.join(work, name)
            mutated = base.replace(old, new)
            compile(mutated, target, "exec")
            with open(target, "w", encoding="utf-8") as stream:
                stream.write(mutated)
            run = subprocess.run(suite, capture_output=True, text=True, timeout=600, check=False)
            with open(target, "w", encoding="utf-8") as stream:
                stream.write(base)
            status = "killed" if run.returncode != 0 else "SURVIVED"
            print(f"{status:8} {label}")
            if run.returncode == 0:
                survivors.append(label)
    print(f"{len(MUTANTS) - len(survivors)}/{len(MUTANTS)} mutants killed")
    return len(survivors)


if __name__ == "__main__":
    sys.exit(main())

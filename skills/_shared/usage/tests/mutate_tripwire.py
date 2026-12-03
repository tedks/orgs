#!/usr/bin/env python3
"""Check that the tripwire tests catch changes to guard logic.

Copy the usage package into a temporary directory and run the pristine suite.
Then change one condition at a time and rerun the tripwire tests. The exit
status is the number of surviving mutants.
"""
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(HERE)

MUTANTS = [
    ('turns breach >', 'conds["turns"] = (turns > lim', 'conds["turns"] = (turns >= lim'),
    ('turns recovery <=', 'turns <= ratio * lim["turns_per_hour"]', 'turns < ratio * lim["turns_per_hour"]'),
    ('cached breach >', 'conds["cached"] = (cached > lim', 'conds["cached"] = (cached >= lim'),
    ('cached recovery <=', 'cached <= ratio * lim["cached_per_hour"]', 'cached < ratio * lim["cached_per_hour"]'),
    ('context breach >', 'a is not None and a > thr', 'a is not None and a >= thr'),
    ('context every bucket', 'breach = all(', 'breach = any('),
    ('context recovery <=', 'last_ctx / last_turns <= ratio * thr', 'last_ctx / last_turns < ratio * thr'),
    ('context floor >=', 'b[0] >= floor', 'b[0] > floor'),
    ('recover after >=', 'if clear_for >= timedelta', 'if clear_for > timedelta'),
    ('default turns 300', '"turns_per_hour": 300,', '"turns_per_hour": 301,'),
    ('default cached 60M', '"cached_per_hour": 60_000_000,', '"cached_per_hour": 60_000_001,'),
    ('default sustain 30', '"context_sustain_minutes": 30,', '"context_sustain_minutes": 20,'),
    ('default floor 10', '"context_min_turns_per_bucket": 10,', '"context_min_turns_per_bucket": 9,'),
    ('default ratio 0.8', '"recover_ratio": 0.8,', '"recover_ratio": 0.81,'),
    ('default recover after 30', '"recover_after_minutes": 30,', '"recover_after_minutes": 20,'),
    ('provider override ignored', 'out.update((tw.get("providers")', '(lambda *a: None)((tw.get("providers")'),
    ('receipt pane unchecked', 'and receipt.get("pane") == pane', ''),
    ('deferral is ambiguous', 'if (proc.returncode == 2 and receipt.get("status") == "deferred"', 'if (False'),
    ('ambiguous retried', 'if inc["delivery"] == "ready" and inc.get("owner"):',
 'if inc["delivery"] in ("ready", "ambiguous") and inc.get("owner"):'),
    ('roster ignored', 'if entry.get("roster"):\n        kind, value = roster_target',
     'if False:\n        kind, value = roster_target'),
    ('deferral paste flag unchecked', 'and receipt.get("paste_attempted") is False ', 'and True '),
    ('deferral input flag unchecked', 'and receipt.get("input_attempted") is False', 'and True'),
    ('deferral receipt unchecked', 'and "receipt" not in receipt', ''),
    ('deferral clear unchecked', 'and not receipt.get("clear_attempted")', ''),
    ('deferral pane unchecked', 'and receipt.get("pane", pane) == pane', ''),
    ('pending kept', 'os.unlink(path)', 'return'),
    ('reservation not saved', 'save()  # durable reservation before any paste', 'pass'),
    ('crash reservation retried', 'item["delivery"] = "ambiguous"', 'pass'),
    ('band keeps clear clock', 'inc.pop("clear_since", None)\n        return', 'return'),
    ('no rebreach after recovery', 'if breach and (inc is None or inc["phase"] == "recovered"):',
 'if breach and inc is None:'),
    ('sparse bucket must be full', 'recovered = last_turns == 0 or last_ctx',
 'recovered = last_turns == 0 or last_turns >= floor and last_ctx'),
    ('idle bucket not recovered', 'recovered = last_turns == 0 or ', 'recovered = '),
    ('procStart type mismatch', 'str(started) == str(rec.get("procStart"))', 'started == rec.get("procStart")'),
    ('unknown provider accepted', 'if set(providers) - {"openai", "anthropic"}:', 'if False:'),
    ('project entry unchecked', 'set(entry) - {"pane", "target", "roster"}', 'False'),
    ('roster type unchecked', 'if not isinstance(entry.get("roster", ""), str):', 'if False:'),
    ('sustain unbounded', 'if lim["context_sustain_minutes"] > 1440:', 'if False:'),
    ('dead pid accepted', 'started is not None and str(started)', 'str(started)'),
    ('falsey pane accepted', 'if pane != "" and not', 'if pane and not'),
    ('pane form unchecked', 'isinstance(pane, str) and re.fullmatch(r"%\\d+", pane)', 'isinstance(pane, str) and True'),
    ('default max deferrals 12', 'MAX_DEFERRALS = 12', 'MAX_DEFERRALS = 13'),
    ('digest rebuilt (same day or clock step)', 'all(day > d for d in digests)', 'True'),
    ('digest not pruned', 'del digests[old]', 'pass'),
    ('roster owner searched', 're.fullmatch(r"(?:', 're.search(r"(?:'),
    ('pid reuse accepted', 'and str(started) == str(rec.get("procStart"))', ''),
    ('ratio 1 accepted', 'if lim["recover_ratio"] >= 1:', 'if lim["recover_ratio"] > 1:'),
    ('sustain not whole buckets', 'if lim["context_sustain_minutes"] % BUCKET_MIN:', 'if False:'),
    ('unknown limit keys accepted', 'if unknown:  # a provider table', 'if False:  # a provider table'),
    ('unknown top-level keys accepted', 'unknown = set(tw) - set(DEFAULTS)', 'unknown = set()'),
    ('non-finite accepted', 'and math.isfinite(value)', ''),
    ('non-positive accepted', 'or lim[key] <= 0:', 'or lim[key] < 0:'),
    ('dry run scans', '    if dry_run:\n        state = load_state(state_path)\n        return run()\n', ''),
    ('control chars pasted', 're.sub(r"[\\x00-\\x1f\\x7f]"', 're.sub(r"[\\x00]"'),
    ('unowned missing from digest', 'stream.write("## Open incidents\\n\\n")\n                for key, inc in',
 'stream.write("## Open incidents\\n\\n")\n                for key, inc in [] and'),
    ('exact project match skipped', 'if project in projects:\n        return projects[project]\n',
 'if False:\n        return projects[project]\n'),
    ('longest glob not preferred', 'if len(key) > len(best_key) and fnmatch.fnmatchcase(project, key):',
 'if len(key) < len(best_key) and fnmatch.fnmatchcase(project, key):'),
    ('glob match unchecked', 'fnmatch.fnmatchcase(project, key)', 'True'),
    ('broad breach >', 'cond = (n > count, n <= ratio * count', 'cond = (n >= count, n <= ratio * count'),
    ('broad recovery <=', 'n <= ratio * count, detail', 'n < ratio * count, detail'),
    ('broad window edge', 'start < event["_dt"] <= now', 'start <= event["_dt"] <= now'),
    ('broad future refusals', 'start < event["_dt"] <= now', 'start < event["_dt"]'),
    ('broad null session', 'if event["session"] and start', 'if start'),
    ('broad non-refusals', 'rec.get("decision") != "refused"', 'False'),
    ('broad rotated log unread', 'for name in (path + ".1", path):', 'for name in (path,):'),
    ('broad log path ignored', 'return os.path.expanduser(tw["search_guard_log"])',
 'return os.path.join(os.path.expanduser("~"), "nolog")'),
    ('broad default count 3', '"broad_search_count": 3,', '"broad_search_count": 4,'),
    ('broad default window 60', '"broad_search_window_min": 60,', '"broad_search_window_min": 59,'),
    ('broad count zero accepted', 'tw["broad_search_count"] <= 0', 'tw["broad_search_count"] < 0'),
    ('broad window bound', 'not 0 < window <= 1440', 'not 0 < window < 1440'),
    ('broad window zero accepted', 'not 0 < window <= 1440', 'not 0 <= window <= 1440'),
    ('broad log path type unchecked', 'isinstance(tw["search_guard_log"], str)', 'True'),
    ('broad most common', 'max(counts, key=counts.get, default=None)', 'min(counts, key=counts.get, default=None)'),
    ('broad pane fallback', '"pane": own_pane or ev.get("pane"),', '"pane": own_pane,'),
    ('broad digest lower bound', 'if lo <= event["_dt"] < hi:', 'if lo < event["_dt"] < hi:'),
    ('broad digest upper bound', 'if lo <= event["_dt"] < hi:', 'if lo <= event["_dt"] <= hi:'),
    ('broad digest order', 'rows.sort(key=lambda r: (-r["refused"], r["session"]))',
 'rows.sort(key=lambda r: (r["refused"], r["session"]))'),
    ('broad digest unattributed', 'event["session"] or "(unattributed)"', 'event["session"] or "none"'),
    ('broad read error is empty', '        except OSError:\n            return None',
 '        except OSError:\n            continue'),
    ('broad missing log unknown', 'except FileNotFoundError:\n            continue',
 'except FileNotFoundError:\n            return None'),
    ('broad unknown still advances', 'getattr(evaluation, "broad_unknown", False) and key.endswith("|broad")', 'False'),
    ('broad unknown not flagged', 'out.broad_unknown = True', 'pass'),
    ('broad NUL kept', 'None if isinstance(v, str) and unprintable(v) else v', 'v'),
    ('broad unresolvable event kept', 'except (ValueError, OSError):\n            continue\n        kept.append',
 'except (ValueError, OSError):\n            pass\n        kept.append'),
    ('broad latest cwd', 'cwd = most_common(e["cwd"] for e in events) or ""', 'cwd = events[-1]["cwd"] or ""'),
    ('broad any session id', 'if session is not None and not SESSION_ID.fullmatch(session):', 'if False:'),
    ('broad id search not match', 'SESSION_ID.fullmatch(session)', 'SESSION_ID.search(session)'),
    ('broad id case', '[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}',
 '[0-9a-f]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}'),
    ('broad digest line guard', 'if not rows:  # none, or None when the log was unreadable',
 'if False:  # none, or None when the log was unreadable'),
    ('broad unprintable NUL', 'if "\\x00" in text:', 'if False:'),
    ('broad unprintable surrogate', 'text.encode("utf-8")', 'text'),
    ('broad unreadable flag', '"broad_searches_unreadable": broad is None', '"broad_searches_unreadable": False'),
    ('model context 100k', 'else 100_000\n    return out', 'else 100_001\n    return out'),
    ('million-window context 400k', 'out["avg_context"] = 400_000 if', 'out["avg_context"] = 400_001 if'),
    ('pane needs attached terminal', 'if pane_process(pid, tty) and pane_foreground(pid):', 'if True:'),
    ('Claude needs direct pid', 'if p == str(pid)), None)', 'if True), None)'),
    ('pane refreshed before send', 'refresh().get(inc["session"]) != pane', 'False'),
    ('rebreach keeps history', 'state["history"].append({**inc, "key": key})', 'pass'),
    ('Codex subagent metadata excluded', 'meta.get("thread_source") == "user"',
 'meta.get("thread_source") in ("user", "subagent")'),
    ('Claude child gets parent pane',
 'own_pane = panes.get(session) if "/" not in session else None\n'
 '                eligible = push_allowed(row["model"], cond)\n'
 '                incidents[key]',
 'own_pane = panes.get(session)\n'
 '                eligible = push_allowed(row["model"], cond)\n'
 '                incidents[key]'),
    ('Claude child legacy queue sent', 'if "/" not in session and push_allowed(inc.get("model"), condition)',
 'if push_allowed(inc.get("model"), condition)'),
    ('non-ASCII comm aborts lookup', 'with open(f"/proc/{pid}/comm", "rb") as stream:',
 'with open(f"/proc/{pid}/comm", encoding="ascii") as stream:'),
]


def main():
    with open(os.path.join(SRC, "tripwire.py"), encoding="utf-8") as stream:
        base = stream.read()
    survivors = []
    with tempfile.TemporaryDirectory(prefix="mutate-tripwire.") as tmp:
        work = os.path.join(tmp, "usage")
        shutil.copytree(SRC, work, ignore=shutil.ignore_patterns("__pycache__"))
        target = os.path.join(work, "tripwire.py")
        # -B: no .pyc, so a same-size mutant written within the same second
        # can never run a previous mutant's cached bytecode.
        suite = [sys.executable, "-B", os.path.join(work, "tests", "test_tripwire.py")]
        # A broken baseline would make every mutant look killed.
        if subprocess.run(suite, capture_output=True, timeout=300, check=False).returncode != 0:
            print("BASELINE FAILS: fix the suite before mutating")
            return len(MUTANTS)
        for name, old, new in MUTANTS:
            if base.count(old) != 1:
                print(f"STALE   {name}: pattern found {base.count(old)} times")
                survivors.append(name)
                continue
            mutated = base.replace(old, new)
            compile(mutated, target, "exec")
            with open(target, "w", encoding="utf-8") as stream:
                stream.write(mutated)
            run = subprocess.run(suite, capture_output=True, text=True, timeout=300, check=False)
            status = "killed" if run.returncode != 0 else "SURVIVED"
            print(f"{status:8} {name}")
            if run.returncode == 0:
                survivors.append(name)
    print(f"{len(MUTANTS) - len(survivors)}/{len(MUTANTS)} mutants killed")
    return len(survivors)


if __name__ == "__main__":
    sys.exit(main())

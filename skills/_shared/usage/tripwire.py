#!/usr/bin/env python3
"""token-tripwire: local incidents with narrow own-pane crossing alerts.

  token-tripwire tick [--dry-run]     scan, evaluate, record incidents and digest
  token-tripwire replay --from T --to T [--step M]
                                      evaluate past ticks from the store; prints
                                      the incidents that would have been recorded
  token-tripwire status [--json]      stored incidents and their delivery state

A session breaches when, over the trailing window:
  turns       turns in the last 60 min > turns_per_hour
  cached      cached input tokens in the last 60 min > cached_per_hour
  context     every 10-min bucket of the last context_sustain_minutes has
              turns, and each bucket's average context > avg_context
  broad       search-guard refused more than broad_search_count whole-tree
              searches in the last broad_search_window_min minutes (read from
              the guard's JSON log; counts only, never the search terms)
It recovers when the same measure falls to recover_ratio x threshold or below
(context: when the latest bucket is idle or its average is at/below that,
whatever its turn count; a sparse bucket above it is in the band), and stays there for
recover_after_minutes. Incidents and recoveries are stored locally. An eligible
crossing may be pushed once to its own live pane; no recovery or digest is
pushed. Thresholds live in [tripwire] of the token-usage config; provider
overrides cannot change the model-specific context line.

Delivery follows resource-watch: an incident is reserved ("attempting")
before any paste; a submitted/queued receipt from the exact pane marks it
delivered; a deferral that attempted no input leaves it ready for the next
tick (up to MAX_DEFERRALS, then it expires); anything else, including a
reservation found after a crash, is ambiguous and is not retried. Ambiguous
never becomes a second paste.
"""
import argparse
import fcntl
import fnmatch
import json
import math
import os
import re
import stat
import subprocess
import sys
import tomllib
from collections import defaultdict
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import calibrate
import token_usage as tu

SCHEMA = 2
DELIVERIES = ("ready", "attempting", "delivered", "ambiguous", "unowned", "expired", "recovered")
# Keep closed incident records for the incidents command.
MAX_DEFERRALS = 12
# tmux-message waits up to MAX_WAIT for the pane lock and again for stable
# input, then submits and polls for a receipt; SEND_TIMEOUT covers all of it.
MAX_WAIT = 60
SEND_TIMEOUT = 2 * MAX_WAIT + 180
DIGEST_KEEP_DAYS = 14
INCIDENT_KEEP_DAYS = 7
CONDITIONS = ("turns", "cached", "context", "broad")
PLAYBOOK = ("Playbook: compact at a checkpoint; or a fresh worker with a small brief; "
            "or stop the loop.")
DEFAULTS = {
    "turns_per_hour": 300,
    "cached_per_hour": 60_000_000,
    "avg_context": 100_000,  # replaced by session_limits()'s model-specific line
    "context_sustain_minutes": 30,
    # A bucket counts toward the context condition only with at least this
    # many turns: a large context re-read a few times an hour is cheap.
    "context_min_turns_per_bucket": 10,
    "recover_ratio": 0.8,
    # A breach recovers only after this long continuously clear, so a lane
    # that pauses for ten minutes is not announced as recovered and re-breached.
    "recover_after_minutes": 30,
    # Broad searches: alert when a session's search-guard refusals in the
    # trailing window exceed the count. Recovery reuses recover_ratio and
    # recover_after_minutes. The log is search-guard's own; "" means
    # ${XDG_STATE_HOME:-~/.local/state}/search-guard/log.
    "broad_search_count": 3,
    "broad_search_window_min": 60,
    "search_guard_log": "",
    # Legacy pane entries remain accepted for one release; named targets avoid
    # reusing pane ids after a tmux server restart.
    "default_pane": "",
    "interface_pane": "",
    "default_target": "",
    "interface_target": "",
    # A non-empty value explicitly pins the tripwire's socket, at the same
    # rank as a SPAWN_TMUX_* pin. Empty follows a live active server, then the
    # shared skills' socket, then the default. A label means `tmux -L`, an
    # absolute path `tmux -S`.
    "tmux_socket": "",
    "sender": "tmux-message",
    "providers": {},
    "projects": {},
}
BUCKET_MIN = 10


LIMIT_KEYS = ("turns_per_hour", "cached_per_hour", "avg_context",
              "context_sustain_minutes", "context_min_turns_per_bucket", "recover_ratio")


def settings(cfg):
    raw = cfg.get("tripwire") or {}
    if not isinstance(raw, dict):
        raise ValueError("[tripwire] must be a table")
    providers = raw.get("providers") or {}
    if ("avg_context" in raw or
            isinstance(providers, dict) and any(isinstance(entry, dict) and "avg_context" in entry
                                                    for entry in providers.values())):
        raise ValueError("[tripwire] avg_context override is retired; the model-specific context line is authoritative")
    tw = tu.merge(DEFAULTS, raw)
    validate(tw)
    tw["tmux_socket"] = resolve_socket(tw["tmux_socket"])
    return tw


def skills_socket():
    """Return the shared-skills environment/config fallback, if configured."""
    if "AGENT_SKILLS_TMUX_SOCKET" in os.environ:
        return os.environ["AGENT_SKILLS_TMUX_SOCKET"]
    explicit = os.environ.get("AGENT_SKILLS_CONFIG")
    path = explicit or os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
                                    "agent-skills/config.toml")
    try:
        with open(os.path.expanduser(path), "rb") as stream:
            section = tomllib.load(stream).get("tmux") or {}
    except FileNotFoundError:
        if explicit:
            raise ValueError(f"agent-skills config not found: {path}")
        return ""
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ValueError(f"cannot read agent-skills config {path}: {error}")
    socket = section.get("socket", "") if isinstance(section, dict) else None
    if not isinstance(socket, str):
        raise ValueError("agent-skills config: [tmux].socket must be a string")
    return socket


# The same grammar .bin/snapshot-personal-tmux accepts, so the two tools
# refuse the same values instead of one silently diverging from the other.
SOCKET_LABEL = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
SOCKET_PATH = re.compile(r"/[A-Za-z0-9_./-]+")


def resolve_socket(configured):
    # Both forms of explicit selection are pins. If they disagree, fail
    # closed instead of silently sending the alert to one caller's choice.
    pins = [value for value in (os.environ.get("SPAWN_TMUX_SOCKET"),
                                os.environ.get("SPAWN_TMUX_LABEL"), configured) if value]
    pins = [normalise_socket(value) for value in pins]
    if pins and any(socket_identity(value) != socket_identity(pins[0]) for value in pins[1:]):
        raise ValueError("conflicting tmux socket pins")
    if pins:
        return pins[0]

    active = os.environ.get("TMUX", "").split(",", 1)[0]
    if active and SOCKET_PATH.fullmatch(active) and active_tmux_socket(active):
        return active

    # The skills value, when set, wins even when empty, matching the shared
    # resolver's environment override semantics.
    if "AGENT_SKILLS_TMUX_SOCKET" in os.environ:
        socket = os.environ["AGENT_SKILLS_TMUX_SOCKET"] or "default"
    else:
        socket = skills_socket() or "default"
    return normalise_socket(socket)


def normalise_socket(socket):
    if socket.startswith("~/"):
        socket = os.path.join(os.path.expanduser("~"), socket[2:])
    if not (SOCKET_LABEL.fullmatch(socket) or SOCKET_PATH.fullmatch(socket)):
        raise ValueError(f"tmux socket must be a plain label or absolute path, not {socket!r}")
    return socket


def socket_identity(socket):
    """Compare labels and paths by the filesystem socket they name."""
    return os.path.realpath(socket_path({"tmux_socket": socket}))


def active_tmux_socket(path):
    """Return true only when a tmux server answers on this socket path."""
    try:
        if not stat.S_ISSOCK(os.stat(path).st_mode):
            return False
    except OSError:
        return False
    try:
        result = subprocess.run(["tmux", "-S", path, "display-message", "-p", "#{socket_path}"],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=1, check=False,
                                env=tmux_child_env())
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def tmux_child_env(**updates):
    """Do not let a child reuse the caller's inherited tmux context."""
    env = dict(os.environ)
    env.pop("TMUX", None)
    env.pop("TMUX_PANE", None)
    env.update(updates)
    return env


def socket_args(tw):
    return ["-S" if "/" in tw["tmux_socket"] else "-L", tw["tmux_socket"]]


def socket_path(tw):
    if "/" in tw["tmux_socket"]:
        return tw["tmux_socket"]
    return os.path.join(os.environ.get("TMUX_TMPDIR", "/tmp"), f"tmux-{os.getuid()}", tw["tmux_socket"])


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def validate(tw):
    """Reject settings that would mis-window or make breach and recovery overlap."""
    unknown = set(tw) - set(DEFAULTS)
    if unknown:
        raise ValueError(f"[tripwire]: unknown keys {sorted(unknown)}")
    if not isinstance(tw.get("tmux_socket"), str):
        raise ValueError("[tripwire] tmux_socket must be a string")
    providers = tw.get("providers")
    if not isinstance(providers, dict) or not isinstance(tw.get("projects"), dict):
        raise ValueError("[tripwire] providers and projects must be tables")
    if set(providers) - {"openai", "anthropic"}:
        raise ValueError(f"[tripwire.providers]: only openai and anthropic, not {sorted(set(providers) - {'openai', 'anthropic'})}")
    for provider in [None, *providers]:
        if provider is not None and not isinstance(providers[provider], dict):
            raise ValueError(f"[tripwire.providers.{provider}] must be a table")
        lim = limits(tw, provider)
        where = f"[tripwire.providers.{provider}]" if provider else "[tripwire]"
        unknown = set(lim) - set(LIMIT_KEYS)
        if unknown:  # a provider table may only override thresholds
            raise ValueError(f"{where}: unknown keys {sorted(unknown)}")
        for key in LIMIT_KEYS:
            if not number(lim[key]) or lim[key] <= 0:
                raise ValueError(f"{where}: {key} must be a positive number")
        if lim["context_sustain_minutes"] > 1440:
            raise ValueError(f"{where}: context_sustain_minutes must be at most 1440 (a day)")
        if lim["context_sustain_minutes"] % BUCKET_MIN:
            raise ValueError(f"{where}: context_sustain_minutes must be a multiple of {BUCKET_MIN}")
        if lim["recover_ratio"] >= 1:
            raise ValueError(f"{where}: recover_ratio must be below 1")
    if not number(tw["recover_after_minutes"]) or tw["recover_after_minutes"] < 0:
        raise ValueError("[tripwire]: recover_after_minutes must be a non-negative number")
    if not number(tw["broad_search_count"]) or tw["broad_search_count"] <= 0:
        raise ValueError("[tripwire]: broad_search_count must be a positive number")
    window = tw["broad_search_window_min"]
    if not number(window) or not 0 < window <= 1440:
        raise ValueError("[tripwire]: broad_search_window_min must be a number of minutes in (0, 1440]")
    if not isinstance(tw["search_guard_log"], str):
        raise ValueError("[tripwire]: search_guard_log must be a path")
    panes = [("default_pane", tw["default_pane"]), ("interface_pane", tw["interface_pane"])]
    targets = [("default_target", tw["default_target"]), ("interface_target", tw["interface_target"])]
    for project, entry in tw["projects"].items():
        if not isinstance(entry, dict) or set(entry) - {"pane", "target", "roster"}:
            raise ValueError(f"[tripwire.projects.{project}] must be a table of target, pane and/or roster")
        if not isinstance(entry.get("roster", ""), str):
            raise ValueError(f"[tripwire.projects.{project}] roster must be a path")
        panes.append((f"projects.{project}.pane", entry.get("pane", "")))
        targets.append((f"projects.{project}.target", entry.get("target", "")))
    for where, pane in panes:
        if pane != "" and not (isinstance(pane, str) and re.fullmatch(r"%\d+", pane)):  # "" means none
            raise ValueError(f"[tripwire] {where}: a pane must be a tmux pane id like %321")
    for where, target in targets:
        if target != "" and not valid_target(target):
            raise ValueError(f"[tripwire] {where}: expected a session:window target")


def limits(tw, provider):
    out = {k: tw[k] for k in LIMIT_KEYS}
    out.update((tw.get("providers") or {}).get(provider) or {})
    return out


# Keep this list explicit: unknown labels may be recorded but must not create
# a push. Fable/Astra are the Frontier model families in the current policy.
MODEL_FAMILIES = {
    "sol": re.compile(r"(?<![a-z0-9])sol(?![a-z0-9])", re.I),
    "luna": re.compile(r"(?<![a-z0-9])luna(?![a-z0-9])", re.I),
    "opus": re.compile(r"(?<![a-z0-9])opus(?![a-z0-9])", re.I),
    "sonnet": re.compile(r"(?<![a-z0-9])sonnet(?![a-z0-9])", re.I),
    "haiku": re.compile(r"(?<![a-z0-9])haiku(?![a-z0-9])", re.I),
    "fable": re.compile(r"(?<![a-z0-9])fable(?![a-z0-9])", re.I),
    "astra": re.compile(r"(?<![a-z0-9])astra(?![a-z0-9])", re.I),
}
MILLION_WINDOW_MODELS = (
    re.compile(r"(?<![a-z0-9])fable(?![a-z0-9])", re.I),
    re.compile(r"(?<![a-z0-9])astra(?![a-z0-9])", re.I),
    re.compile(r"(?<![a-z0-9])claude-opus-5-5(?![a-z0-9])", re.I),
)


def model_family(model):
    text = str(model or "")
    return next((family for family, pattern in MODEL_FAMILIES.items() if pattern.search(text)), None)


def push_allowed(model, condition):
    family = model_family(model)
    if family in ("sol", "luna", "opus", "sonnet", "haiku"):
        return condition in ("turns", "cached")
    return family in ("fable", "astra") and condition == "context"


def session_limits(tw, provider, model):
    out = limits(tw, provider)
    label = str(model or "")
    out["avg_context"] = 400_000 if any(pattern.search(label) for pattern in MILLION_WINDOW_MODELS) else 100_000
    return out


# ---------------------------------------------------------------- evaluation

class Evaluation(dict):
    """evaluate()'s result. broad_unknown: the search-guard log could not be
    read this tick, so no broad incident may be advanced or closed."""
    broad_unknown = False


def evaluate(cfg, now, store=None):
    """{session: {"row": metrics, "conds": {cond: (breach, recovered, detail)}}}

    breach and recovered are both False inside the hysteresis band, where the
    incident keeps whatever state it had.
    """
    store = store or tu.Store(cfg)
    tw = settings(cfg)
    longest = max([60] + [int(limits(tw, p)["context_sustain_minutes"]) for p in [None, *tw["providers"]]])
    recs = store.read(now - timedelta(minutes=longest), now)
    by_session = defaultdict(list)
    for rec in recs:
        by_session[tu.session_key(rec)].append(rec)
    rows = {r["session"]: r for r in tu.sessions(cfg, now, 60, store)}
    out = Evaluation()
    for key, srecs in by_session.items():
        row = rows.get(key)
        if row is None:
            continue  # turns older than the hour only; context alone cannot breach
        lim = session_limits(tw, row["provider"], row["model"])
        ratio = float(lim["recover_ratio"])
        conds = {}
        turns = row["turns"]
        conds["turns"] = (turns > lim["turns_per_hour"], turns <= ratio * lim["turns_per_hour"],
                          f"turns/h {turns}>{lim['turns_per_hour']}")
        cached = row["cached"]
        conds["cached"] = (cached > lim["cached_per_hour"], cached <= ratio * lim["cached_per_hour"],
                           f"cached/h {tu.human(cached)}>{tu.human(lim['cached_per_hour'])}")
        conds["context"] = context_condition(srecs, now, lim, ratio)
        out[key] = {"row": row, "conds": conds}
    broad_conditions(cfg, tw, now, out)
    return out


# Claude session ids and Codex thread ids are UUIDs; anything else in the log
# (a smoke test's "t", a hand-set id) is not a session that can be alerted.
SESSION_ID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def unprintable(text):
    """A string that cannot be used downstream: a NUL breaks path resolution,
    and a lone surrogate (a JSON "\\ud800" escape) cannot be encoded as UTF-8,
    so writing it to a log or the digest would raise on every tick."""
    if "\x00" in text:
        return True
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return False


def search_guard_log(tw):
    if tw["search_guard_log"]:
        return os.path.expanduser(tw["search_guard_log"])
    state = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.join(state, "search-guard", "log")


def read_broad_searches(tw):
    """Every well-formed refusal in the search-guard log (and its rotated
    log.1) as a dict with a parsed "_dt", or None when a file exists but cannot
    be read (the count is then unknown, not zero). A missing file is empty; a
    line that is not a JSON object with a timestamp, a "refused" decision and a
    string or null session is skipped, never fatal; a session that is not
    UUID-shaped becomes None. A string field holding a
    NUL or a lone surrogate is treated as missing."""
    path = search_guard_log(tw)
    events = []
    for name in (path + ".1", path):
        try:
            with open(name, encoding="utf-8", errors="replace") as stream:
                lines = stream.readlines()
        except FileNotFoundError:
            continue
        except OSError:
            return None
        for line in lines:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict) or rec.get("decision") != "refused":
                continue
            dt = tu.parse_ts(rec.get("ts"))
            rec = {k: None if isinstance(v, str) and unprintable(v) else v for k, v in rec.items()}
            session = rec.get("session")
            if dt is None or not (session is None or isinstance(session, str)):
                continue
            if session is not None and not SESSION_ID.fullmatch(session):
                session = None  # unattributed: counted in the digest, never alerted
            events.append({"_dt": dt, "session": session,
                           **{k: rec[k] if isinstance(rec.get(k), str) and rec[k] else None
                              for k in ("cwd", "tool", "root", "pane", "harness")}})
    return events


def resolvable(events, cfg):
    """Events whose cwd resolves to a project; one that raises is dropped so a
    hostile log line can never fail the tick."""
    kept = []
    for event in events:
        try:
            if event["cwd"]:
                tu.project_of(event["cwd"], cfg)
        except (ValueError, OSError):
            continue
        kept.append(event)
    return kept


def most_common(values):
    """The most frequent non-null value; a tie keeps the one seen first."""
    counts = {}
    for value in values:
        if value is not None:
            counts[value] = counts.get(value, 0) + 1
    return max(counts, key=counts.get, default=None)  # max keeps the first of equals


def broad_conditions(cfg, tw, now, out):
    """Add the "broad" condition for every session with a refusal in the
    window, creating the entry for one that only appears in the log (it may
    have taken no turns). A session with none carries no broad condition, and
    apply() closes its open incident as idle, the same as a zero count."""
    window = tw["broad_search_window_min"]
    start = now - timedelta(minutes=window)
    recent = defaultdict(list)
    events = read_broad_searches(tw)
    if events is None:
        print("token-tripwire: search-guard log unreadable; broad-search incidents unchanged this tick",
              file=sys.stderr)
        out.broad_unknown = True
        return
    for event in resolvable(events, cfg):
        if event["session"] and start < event["_dt"] <= now:
            recent[event["session"]].append(event)
    ratio = float(tw["recover_ratio"])
    count = tw["broad_search_count"]
    for key in recent:
        events = recent[key]
        n = len(events)
        root = clean(most_common(e["root"] for e in events), 80)
        tool = clean(most_common(e["tool"] for e in events), 20)
        detail = f"broad searches/{window:g}m {n}>{count:g}, mostly {tool} of {root}"
        cond = (n > count, n <= ratio * count, detail)
        if key not in out:
            cwd = most_common(e["cwd"] for e in events) or ""
            harness = most_common(e["harness"] for e in events)
            out[key] = {"row": {"session": key, "provider": {"claude": "anthropic", "codex": "openai"}.get(harness, "?"),
                                "model": "?", "cwd": cwd, "project": tu.project_of(cwd, cfg)},
                        "conds": {}}
        out[key]["conds"]["broad"] = cond
        pane = most_common(e["pane"] for e in events)
        if pane:
            out[key]["pane"] = pane


def context_condition(recs, now, lim, ratio):
    sustain = int(lim["context_sustain_minutes"])
    n = sustain // BUCKET_MIN  # validate() makes this exact and >= 1
    buckets = [[0, 0] for _ in range(n)]  # [turns, ctx_sum], newest last
    for rec in recs:
        age = (now - rec["_dt"]).total_seconds() / 60
        if age < 0 or age >= n * BUCKET_MIN:
            continue
        b = buckets[n - 1 - int(age // BUCKET_MIN)]
        b[0] += rec.get("n", 0)
        b[1] += rec.get("ctx", 0)
    floor = max(1, int(lim["context_min_turns_per_bucket"]))
    avgs = [b[1] / b[0] if b[0] >= floor else None for b in buckets]
    thr = lim["avg_context"]
    breach = all(a is not None and a > thr for a in avgs)
    # Recovery: the latest bucket is idle, or its average (at any turn count;
    # a compacted lane may run only a few turns) is at/below the line. A
    # sparse bucket at high context is in the band, so a lane hovering at
    # the floor does not flap between alert and recovery.
    last_turns, last_ctx = buckets[-1]
    recovered = last_turns == 0 or last_ctx / last_turns <= ratio * thr
    shown = max((a for a in avgs if a is not None), default=0)
    low = min((a for a in avgs if a is not None), default=0)
    return (breach, recovered,
            f"avg ctx {tu.human(low)}-{tu.human(shown)}>{tu.human(thr)} for {sustain}m")


# ---------------------------------------------------------------- ownership

def valid_target(value):
    if not isinstance(value, str) or value.count(":") != 1:
        return False
    session, window = value.split(":")
    return (bool(session.strip()) and bool(window.strip())
            and not any(ord(char) < 32 or ord(char) == 127 for char in value)
            and not value.startswith("-"))


def resolve_target(tw, target):
    """Resolve an exact session:window to its only pane; never choose a guess."""
    return resolve_target_status(tw, target)[0]


def resolve_target_status(tw, target):
    """Return (pane, status, count), accepting only one exact live pane."""
    if not valid_target(target):
        return None, "invalid", 0
    session, window = target.split(":", 1)
    exact_target = f"={session}:={window}"
    panes = []
    fmt = "#{session_name}\t#{window_index}\t#{window_name}\t#{pane_id}"
    for line in tmux(tw, "list-panes", "-t", exact_target, "-F", fmt).splitlines():
        fields = line.split("\t")
        if len(fields) != 4:
            continue
        found_session, window_index, window_name, pane = fields
        if (found_session == session and window in (window_index, window_name)
                and re.fullmatch(r"%\d+", pane)):
            panes.append(pane)
    if len(panes) == 1:
        return panes[0], "resolved", 1
    if len(panes) > 1:
        return None, "multiple", len(panes)
    return None, "unresolved", 0


def roster_target(path):
    """Return ('target'|'pane', value), preferring an explicit roster target."""
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as stream:
            record = json.load(stream)
    except (OSError, ValueError, AttributeError):
        return None, None
    if not isinstance(record, dict):
        return None, None
    if "target" in record:
        return "target", record["target"]
    owner = record.get("owner")
    # Accept "%N" or a role/model prefix followed by "%N". Existing rosters
    # include values such as "cto GPT-6-Astra %78".
    m = re.fullmatch(r"(?:[A-Za-z][\w.-]*(?:\s+[\w.-]+)*\s+)?(%\d+)", owner.strip()) \
        if isinstance(owner, str) else None
    return ("pane", m.group(1)) if m else (None, None)


def roster_owner(path):
    kind, value = roster_target(path)
    return value if kind == "pane" else None


def project_entry(tw, project):
    """The project's [tripwire.projects.*] table. An exact key wins outright
    (whatever characters it contains); otherwise every glob key is matched
    against the resolved project name with fnmatch, and the longest matching
    pattern wins (a tie keeps whichever is declared first). {} when nothing
    matches; owner_pane() then falls back to default_target/default_pane, or
    unowned if those are empty too.
    """
    projects = tw.get("projects") or {}
    if project in projects:
        return projects[project]
    best_key, best = "", {}
    for key, entry in projects.items():
        if len(key) > len(best_key) and fnmatch.fnmatchcase(project, key):
            best_key, best = key, entry
    return best


def owner_pane(tw, project):
    entry = project_entry(tw, project)
    if entry.get("roster"):
        kind, value = roster_target(entry["roster"])
        if kind == "target":
            return resolve_target(tw, value)
        if kind == "pane":
            return value
    if entry.get("target"):
        return resolve_target(tw, entry["target"])
    if entry.get("pane"):
        return entry["pane"]
    if tw.get("default_target"):
        return resolve_target(tw, tw["default_target"])
    return tw.get("default_pane") or None


def stable_owner_target_configured(tw, project):
    """Whether the selected owner path includes a stable target liveness gate."""
    entry = project_entry(tw, project)
    if entry.get("roster"):
        kind, _value = roster_target(entry["roster"])
        if kind == "target":
            return True
        if kind == "pane":
            return False  # the accepted legacy roster value takes precedence
    if entry.get("target"):
        return True
    return bool(tw.get("default_target"))


def target_configuration_warnings(tw):
    """Explain configured stable targets that cannot gate an owned incident."""
    targets = []
    if tw.get("default_target"):
        targets.append(("[tripwire].default_target", tw["default_target"]))
    for project, entry in sorted((tw.get("projects") or {}).items()):
        roster = entry.get("roster")
        if roster:
            kind, value = roster_target(roster)
            if kind == "target":
                targets.append((f"{os.path.expanduser(roster)} target", value))
                continue
            if kind == "pane":
                continue  # the accepted legacy roster value takes precedence
        if entry.get("target"):
            targets.append((f"[tripwire.projects.{project}].target", entry["target"]))
    warnings = []
    for where, target in targets:
        _pane, status, count = resolve_target_status(tw, target)
        if status == "multiple":
            warnings.append(f"{where} {target!r} resolves to {count} panes; incidents using this target would be unowned")
        elif status != "resolved":
            warnings.append(f"{where} {target!r} does not resolve to one live pane; incidents using this target would be unowned")
    return warnings


def legacy_target_warnings(tw):
    """Names of persisted pane-id settings still awaiting target migration."""
    warnings = []
    if tw.get("default_pane"):
        warnings.append("[tripwire].default_pane -> default_target")
    if tw.get("interface_pane"):
        warnings.append("[tripwire].interface_pane -> interface_target")
    for project, entry in sorted((tw.get("projects") or {}).items()):
        if entry.get("pane"):
            warnings.append(f"[tripwire.projects.{project}].pane -> target")
        roster = entry.get("roster")
        if roster:
            kind, _ = roster_target(roster)
            if kind == "pane":
                warnings.append(f"{os.path.expanduser(roster)} owner -> target")
    return sorted(set(warnings))


def tmux(tw, *args):
    try:
        return subprocess.run(["tmux", *socket_args(tw), *args], capture_output=True,
                              text=True, timeout=10, check=False,
                              env=tmux_child_env()).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def proc_start(pid):
    """Start time of a live pid as Claude records it (procStart), or None.

    Comparing it rejects a session file whose pid now belongs to another process.
    """
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as stream:
            return int(stream.read().rsplit(")", 1)[1].split()[19])  # field 22, starttime
    except (OSError, IndexError, ValueError):
        return None


def pane_process(pid, tty):
    """The pane's direct process must still be attached to its terminal."""
    if not (pid.isdigit() and tty.startswith("/dev/pts/")):
        return False
    try:
        return all(os.readlink(f"/proc/{pid}/fd/{fd}") == tty for fd in (0, 1))
    except OSError:
        return False


def pane_foreground(pid):
    """Whether this process owns the terminal's foreground process group."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as stream:
            fields = stream.read().rsplit(")", 1)[1].split()
        return int(fields[2]) > 0 and fields[2] == fields[5]  # pgrp == tpgid
    except (OSError, IndexError, ValueError):
        return False


def child_pids(pid):
    """Direct children of one Linux task; unknown is safely empty."""
    try:
        with open(f"/proc/{pid}/task/{pid}/children", encoding="ascii") as stream:
            return [child for child in stream.read().split() if child.isdigit()]
    except OSError:
        return []


def main_rollout(path, session):
    """The first metadata event identifies an interactive Codex session.

    A Codex process can keep native-subagent rollouts open too. Read only
    their first event and never retain or log the other metadata fields.
    """
    try:
        with open(path, encoding="utf-8") as stream:
            rec = json.loads(stream.readline(2_000_000))
    except (OSError, ValueError):
        return False
    if not isinstance(rec, dict) or rec.get("type") != "session_meta":
        return False
    meta = rec.get("payload")
    return (isinstance(meta, dict) and meta.get("id") == session
            and meta.get("thread_source") == "user" and isinstance(meta.get("source"), str))


def session_panes(tw, claude_sessions_dir="~/.claude/sessions"):
    """{session id: pane} for the interactive foreground agent in each pane.

    A shell or Node wrapper can be tmux's pane_pid while its child is the
    agent. Require the pane TTY and its foreground group at every candidate;
    headless/nested tool processes with pipes cannot become a recipient.
    """
    live = {}
    for line in tmux(tw, "list-panes", "-a", "-F", "#{pane_id}\t#{pane_pid}\t#{pane_tty}").splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        pane, root_pid, tty = parts
        if not (re.fullmatch(r"%\d+", pane) and root_pid.isdigit() and tty.startswith("/dev/pts/")):
            continue
        stack, seen, candidates = [(root_pid, 0)], set(), []
        while stack and len(seen) < 256:
            pid, depth = stack.pop()
            if pid in seen:
                continue
            seen.add(pid)
            stack.extend((child, depth + 1) for child in child_pids(pid))
            if pane_process(pid, tty) and pane_foreground(pid):
                candidates.append((depth, pid))
        if not stack:
            live[pane] = sorted(candidates)

    found = {}  # pane -> [(depth, session)]
    root = os.path.expanduser(claude_sessions_dir)
    try:
        names = os.listdir(root)
    except OSError:
        names = []
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(root, name), encoding="utf-8") as stream:
                rec = json.load(stream)
        except (OSError, ValueError):
            continue
        if not isinstance(rec, dict):
            continue
        m = re.search(r"%\d+$", str(rec.get("tmux") or ""))
        pid = rec.get("pid")
        if not (m and isinstance(pid, int) and isinstance(rec.get("sessionId"), str)):
            continue
        pane = m.group(0)
        depth = next((d for d, p in live.get(pane, ()) if p == str(pid)), None)
        started = proc_start(pid)
        if depth is not None and started is not None and str(started) == str(rec.get("procStart")):
            found.setdefault(pane, []).append((depth, rec["sessionId"]))

    # The interactive Codex process may hold rollouts for native subagents.
    # Only a rollout with main-session metadata identifies the pane owner.
    rollout_re = re.compile(r"rollout-.*-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$")
    for pane, candidates in live.items():
        for depth, pid in candidates:
            try:
                with open(f"/proc/{pid}/comm", "rb") as stream:
                    comm = stream.read(64).strip()
                if comm != b"codex":
                    continue
                fds = os.listdir(f"/proc/{pid}/fd")
            except OSError:
                continue
            rollouts = []
            for fd in fds:
                try:
                    target = os.readlink(f"/proc/{pid}/fd/{fd}")
                except OSError:
                    continue
                m = rollout_re.search(target)
                if m and main_rollout(target, m.group(1)):
                    rollouts.append((target, m.group(1)))
            if rollouts:
                if len({session for _, session in rollouts}) == 1:
                    found.setdefault(pane, []).append((depth, rollouts[0][1]))
                break  # the shallowest interactive Codex process owns the pane

    panes, duplicate_sessions = {}, set()
    for pane, candidates in found.items():
        # Multiple interactive agents in one foreground tree do not establish
        # which session is receiving input; withhold pushes for both.
        sessions = {sid for _, sid in candidates}
        if len(sessions) == 1:
            session = next(iter(sessions))
            if session in panes:
                duplicate_sessions.add(session)
            else:
                panes[session] = pane
    for session in duplicate_sessions:
        del panes[session]
    return panes


# ---------------------------------------------------------------- state

def new_state():
    return {"schema": SCHEMA, "incidents": {}, "history": [], "digests": {}, "meter_check_failures": {}}


def load_state(path):
    """Load and check state. A reservation left by a crash mid-send becomes
    ambiguous: the paste may have landed, so it is never retried."""
    if not os.path.exists(path):
        return new_state()
    with open(path, encoding="utf-8") as stream:
        state = json.load(stream)
    if not isinstance(state, dict) or state.get("schema") != SCHEMA \
            or not isinstance(state.get("incidents"), dict) or not isinstance(state.get("history", []), list) \
            or not isinstance(state.get("digests"), dict) \
            or not isinstance(state.get("meter_check_failures", {}), dict):
        raise ValueError(f"{path}: invalid tripwire state (schema {SCHEMA} expected); repair or move it aside")
    state.setdefault("history", [])
    for item in state["history"]:
        if (not isinstance(item, dict) or item.get("phase") != "recovered"
                or not isinstance(item.get("session"), str) or not isinstance(item.get("key"), str)
                or tu.parse_ts(item.get("recovered")) is None):
            raise ValueError(f"{path}: invalid tripwire incident history")
    state.setdefault("meter_check_failures", {})
    for day, item in state["meter_check_failures"].items():
        try:
            valid_day = isinstance(day, str) and date.fromisoformat(day).isoformat() == day
        except ValueError:
            valid_day = False
        if (not isinstance(item, dict) or isinstance(item.get("count"), bool)
                or not isinstance(item.get("count"), int) or item["count"] < 1
                or not isinstance(item.get("reason"), str) or not valid_day):
            raise ValueError(f"{path}: invalid meter check summary {day!r}")
    for kind, table in (("incident", state["incidents"]), ("digest", state["digests"])):
        for key, item in table.items():
            if not isinstance(item, dict) or item.get("delivery") not in DELIVERIES \
                    or (kind == "incident" and (item.get("phase") not in ("breach", "recovered")
                                                or not isinstance(item.get("session"), str))):
                raise ValueError(f"{path}: invalid {kind} {key!r}")
            if item["delivery"] == "attempting":
                item["delivery"] = "ambiguous"
            if kind == "digest":
                # Digest delivery was retired; queued records from schema 2
                # are preserved as data and never replayed.
                item["delivery"] = "unowned"
            elif item.get("phase") == "recovered":
                item["delivery"] = "recovered"
    return state


def apply(state, evaluation, now, panes, tw, log):
    """Advance incident phases. Returns nothing; queued work has delivery 'ready'."""
    incidents = state["incidents"]
    stamp = tu.iso(now)
    seen = set()
    for session, ev in evaluation.items():
        row = ev["row"]
        for cond, (breach, recovered, detail) in ev["conds"].items():
            key = f"{session}|{cond}"
            seen.add(key)
            inc = incidents.get(key)
            if breach and (inc is None or inc["phase"] == "recovered"):
                if inc is not None:
                    state["history"].append({**inc, "key": key})
                # A Claude subagent shares its parent's terminal. That is
                # not the offending subagent's own composer, so file-only.
                own_pane = panes.get(session) if "/" not in session else None
                eligible = push_allowed(row["model"], cond)
                incidents[key] = {
                    "phase": "breach", "since": stamp, "detail": detail, "session": session,
                    "provider": row["provider"], "model": row["model"], "cwd": row["cwd"],
                    "project": row["project"], "pane": own_pane or ev.get("pane"),
                    "owner": own_pane if eligible else None,
                    "delivery": "ready" if eligible and own_pane else "unowned",
                }
                log(f"BREACH {key} {detail} owner={incidents[key]['owner'] or '-'}")
            elif inc is not None and inc["phase"] == "breach":
                inc["detail_now"] = detail
                own_pane = panes.get(session) if "/" not in session else None
                eligible = push_allowed(row["model"], cond)
                inc.update(model=row["model"], provider=row["provider"])
                if inc["delivery"] == "ready":
                    # Keep the pane reserved when queued so deliver() can
                    # reject a stale pane mapping instead of silently retargeting.
                    if not eligible or not own_pane:
                        inc.update(delivery="unowned", owner=None)
                elif inc["delivery"] == "unowned":
                    # A file-only crossing does not acquire a new recipient
                    # later. Preserve delivered/attempted owner as audit data.
                    inc["owner"] = None
                    if own_pane or ev.get("pane"):
                        inc["pane"] = own_pane or ev["pane"]
                settle(incidents, key, inc, recovered, now, tw, log)
    for key, inc in list(incidents.items()):
        if getattr(evaluation, "broad_unknown", False) and key.endswith("|broad"):
            continue  # the search-guard log was unreadable: neither recovered nor still breaching
        if key not in seen and inc["phase"] == "breach":
            inc["detail_now"] = "idle"
            settle(incidents, key, inc, True, now, tw, log)  # no turns at all
    cutoff = now - timedelta(days=INCIDENT_KEEP_DAYS)
    for key, inc in list(incidents.items()):
        if inc["phase"] == "recovered" and inc.get("recovered"):
            closed_at = tu.parse_ts(inc["recovered"])
            if closed_at is None or closed_at <= cutoff:
                del incidents[key]
    state["history"] = [item for item in state["history"]
                        if (closed_at := tu.parse_ts(item.get("recovered"))) is not None and closed_at > cutoff]


def settle(incidents, key, inc, recovered, now, tw, log):
    """Close a breach once it has been clear for recover_after_minutes."""
    if not recovered:
        inc.pop("clear_since", None)
        return
    inc.setdefault("clear_since", tu.iso(now))
    clear_for = now - tu.parse_ts(inc["clear_since"])
    if clear_for >= timedelta(minutes=float(tw["recover_after_minutes"])):
        close(incidents, key, inc, tu.iso(now), log)


def close(incidents, key, inc, stamp, log):
    previous = inc["delivery"]
    inc.update(phase="recovered", recovered=stamp, delivery="recovered", deferrals=0)
    log(f"RECOVERED {key} previous_delivery={previous}")


def clean(value, limit=160):
    """Session-supplied text (cwd, model) made safe to paste: no control
    characters, bounded length."""
    text = re.sub(r"[\x00-\x1f\x7f]", "?", str(value or "?"))
    return text if len(text) <= limit else text[:limit - 1] + "…"


def describe(items):
    """One message body for a pane's queued incidents."""
    by_session = defaultdict(list)
    for key, inc in items:
        by_session[(inc["phase"], inc["session"])].append((key.rsplit("|", 1)[1], inc))
    parts = []
    for (phase, session), conds in sorted(by_session.items()):
        inc = conds[0][1]
        where = f"pane {inc['pane'] or '?'}, {clean(inc['model'], 60)}, {clean(inc['cwd'])}"
        if phase == "breach":
            parts.append(f"{clean(session, 80)} ({where}) crossed " + "; ".join(i["detail"] for _, i in conds)
                         + ". " + PLAYBOOK)
        else:
            parts.append(f"{clean(session, 80)} ({where}) recovered: " + ", ".join(c for c, _ in conds))
    return " | ".join(parts)


def deliver(state, tw, now, log, save, dry_run=False, panes=None, refresh=None):
    queued = []
    for key, inc in state["incidents"].items():
        if inc["delivery"] == "ready" and inc.get("owner"):
            session = inc.get("session", "")
            condition = key.rsplit("|", 1)[-1]
            pane = (panes or {}).get(session)
            if "/" not in session and push_allowed(inc.get("model"), condition) and pane and pane == inc["owner"]:
                queued.append((key, inc))
            else:
                inc.update(delivery="unowned", owner=None)
                log(f"SEND-SUPPRESSED {key} stale-or-ineligible-owner")
                save()
    results = {}
    for key, inc in sorted(queued):
        pane = inc["owner"]
        if (stable_owner_target_configured(tw, inc.get("project", ""))
                and owner_pane(tw, inc.get("project", "")) is None):
            inc.update(delivery="unowned", owner=None)
            log(f"SEND-SUPPRESSED {key} owner-target-unresolved-before-send")
            save()
            continue
        if refresh is not None and refresh().get(inc["session"]) != pane:
            inc.update(delivery="unowned", owner=None)
            log(f"SEND-SUPPRESSED {key} target-or-pane-changed-before-send")
            save()
            continue
        msg = (f"TOKEN-TRIPWIRE {now.astimezone().strftime('%H:%M')}: " + describe([(key, inc)])
               + f" (token-usage sessions --project {clean(inc['project'], 80)})")
        if dry_run:
            print(f"DRY-RUN to {pane}: {msg}")
            continue
        inc["delivery"] = "attempting"
        save()  # durable reservation before any paste
        log(f"SEND-ATTEMPT pane={pane} key={key}")
        outcome = send(tw, pane, msg)
        inc["delivery"] = deferred(inc, outcome, log)
        save()
        log(f"SEND-RESULT pane={pane} outcome={outcome}")
        results[pane] = outcome
    return results


def deferred(item, outcome, log):
    """Count a retryable deferral; past MAX_DEFERRALS the notice expires."""
    if outcome != "ready":
        return outcome
    item["deferrals"] = item.get("deferrals", 0) + 1
    if item["deferrals"] >= MAX_DEFERRALS:
        log(f"EXPIRED after {item['deferrals']} deferrals")
        return "expired"
    return "ready"


def send(tw, pane, msg):
    """'delivered', 'ready' (deferred before any input; safe to retry) or 'ambiguous'."""
    env = tmux_child_env(SPAWN_TMUX_SOCKET=socket_path(tw))
    try:
        proc = subprocess.Popen([tw["sender"], "send", pane, "--backoff", "--max-wait", str(MAX_WAIT), msg],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    except OSError:
        return "ambiguous"
    try:
        out, err = proc.communicate(timeout=SEND_TIMEOUT)
    except subprocess.TimeoutExpired:
        # SIGTERM lets the sender release its pane lock; a hung paste is
        # still ambiguous and is never retried.
        proc.terminate()
        try:
            proc.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
        return "ambiguous"
    try:
        receipt = json.loads((out if proc.returncode == 0 else err).strip().splitlines()[-1])
    except (ValueError, IndexError):
        return "ambiguous"
    if not isinstance(receipt, dict):
        return "ambiguous"
    if (proc.returncode == 0 and receipt.get("status") == "delivered"
            and receipt.get("receipt") in ("submitted", "queued") and receipt.get("pane") == pane):
        return "delivered"
    # Retry only a deferral that says outright it touched no input.
    if (proc.returncode == 2 and receipt.get("status") == "deferred"
            and receipt.get("paste_attempted") is False and receipt.get("input_attempted") is False
            and not receipt.get("clear_attempted") and "receipt" not in receipt
            and receipt.get("pane", pane) == pane):
        drop_pending(receipt.get("pending_file"))
        return "ready"
    return "ambiguous"


def drop_pending(path):
    """Remove the sender's private copy of a deferred, never-pasted payload.

    Only the exact file tmux-message names, inside its own mkdtemp directory
    and owned by us; we resend a fresh copy next tick.
    """
    if not isinstance(path, str):
        return
    parent = os.path.dirname(path)
    if os.path.basename(path) != "message" or not os.path.basename(parent).startswith("tmux-message-"):
        return
    try:
        if os.lstat(parent).st_uid != os.getuid():
            return
        os.unlink(path)
        os.rmdir(parent)
    except OSError:
        pass


# ---------------------------------------------------------------- digest

def broad_digest(cfg, tw, lo, hi):
    """Refusals in [lo, hi) grouped by session, most refused first. Counts and
    the most common harness, pane, project, root and tool; never argv."""
    groups = defaultdict(list)
    events = read_broad_searches(tw)
    if events is None:
        return None
    for event in resolvable(events, cfg):
        if lo <= event["_dt"] < hi:
            groups[event["session"] or "(unattributed)"].append(event)
    rows = [{"session": session, "refused": len(events),
             "harness": most_common(e["harness"] for e in events),
             "pane": most_common(e["pane"] for e in events),
             "project": most_common(tu.project_of(e["cwd"], cfg) for e in events),
             "root": most_common(e["root"] for e in events),
             "tool": most_common(e["tool"] for e in events)}
            for session, events in groups.items()]
    rows.sort(key=lambda r: (-r["refused"], r["session"]))
    return rows


def broad_line(rows):
    if not rows:  # none, or None when the log was unreadable
        return ""
    return (f" Broad searches: {sum(r['refused'] for r in rows)} refused in {len(rows)} sessions "
            f"(worst {clean(rows[0]['session'], 80)}, {rows[0]['refused']}).")


def digest(cfg, tw, state, now, store_dir, log, save, dry_run=False):
    """Once per local day, summarise yesterday to files only."""
    yesterday = now.astimezone().date() - timedelta(days=1)
    day = yesterday.isoformat()
    digests = state["digests"]
    # Build each day once, and never one older than the newest built (a clock
    # stepped back across midnight must not resend an earlier day).
    if all(day > d for d in digests):
        lo, hi = tu.local_day_bounds(yesterday)
        store = tu.Store(cfg)
        sessions = tu.totals(cfg, lo, hi, "session", store)
        projects = tu.totals(cfg, lo, hi, "project", store)
        models = tu.totals(cfg, lo, hi, "model", store)
        broad = broad_digest(cfg, tw, lo, hi)
        configuration_warnings = sorted(set(legacy_target_warnings(tw)
                                            + target_configuration_warnings(tw)))
        out_dir = os.path.join(store_dir, "digests")
        top = sessions[0] if sessions else None
        if not dry_run:
            os.makedirs(out_dir, mode=0o700, exist_ok=True)
            path = os.path.join(out_dir, yesterday.isoformat() + ".md")
            with open(path, "w", encoding="utf-8") as stream:
                stream.write(f"# Token digest {yesterday.isoformat()} (local day)\n\n")
                for title, rows, by in (("Projects", projects, "project"), ("Models", models, "model"),
                                        ("Top sessions", sessions[:10], "session")):
                    stream.write(f"## {title}\n\n```\n{tu.table(rows, tu.total_cols(by))}\n```\n\n")
                stream.write("## Broad searches\n\n")
                if broad is None:
                    stream.write("(search-guard log unreadable)\n\n")
                for row in (broad or [])[:10]:
                    stream.write(f"- {clean(row['session'], 80)}: {row['refused']} refused, "
                                 f"{row['harness'] or '?'}, pane {row['pane'] or '?'}, project {clean(row['project'], 60)}, "
                                 f"root {clean(row['root'], 80)} ({row['tool'] or '?'})\n")
                if broad is not None:
                    stream.write("\n" if broad else "(none)\n\n")
                if configuration_warnings:
                    stream.write("## Configuration warnings\n\nDeprecated pane id settings remain valid for one release; migrate them to stable targets. Unresolved or ambiguous stable targets also block incident ownership:\n\n")
                    for warning in configuration_warnings:
                        stream.write(f"- {warning}\n")
                    stream.write("\n")
                meter_failure = state["meter_check_failures"].get(day)
                if meter_failure:
                    count = meter_failure["count"]
                    ticks = "tick" if count == 1 else "ticks"
                    stream.write("## Meter self-check\n\n"
                                 f"- Failed on {count} {ticks}; latest: "
                                 f"{clean(meter_failure['reason'])}\n\n")
                stream.write("## Open incidents\n\n")
                for key, inc in sorted(state["incidents"].items()):
                    stream.write(f"- {key} {inc['phase']} since {inc['since']} delivery={inc['delivery']} "
                                 f"owner={inc.get('owner') or 'none'}: {inc['detail']}\n")
                if not state["incidents"]:
                    stream.write("(none)\n")
            with open(os.path.join(out_dir, yesterday.isoformat() + ".json"), "w", encoding="utf-8") as stream:
                json.dump({"projects": projects, "models": models, "sessions": sessions, "broad_searches": broad,
                           "broad_searches_unreadable": broad is None,
                           "configuration_warnings": configuration_warnings,
                           "meter_check_failure": state["meter_check_failures"].get(day)},
                          stream, indent=1)
        else:
            path = "(dry-run)"
        if top:
            line = (f"TOKEN-DIGEST {yesterday.isoformat()}: top offender {clean(top['session'], 80)} "
                    f"({top['provider']}, {top['turns']} turns, {tu.human(top['cached'])} cached, "
                    f"avg ctx {tu.human(top['avg_context'])}).{broad_line(broad)} Digest: {path}")
        elif broad:  # refusals on a day with no token sessions are still news
            line = f"TOKEN-DIGEST {yesterday.isoformat()}: no token sessions.{broad_line(broad)} Digest: {path}"
        else:
            line = None
        digests[day] = {"line": line, "path": path, "delivery": "unowned"}
        log(f"DIGEST {day} {path}")
    for old, item in list(digests.items()):
        if old < (yesterday - timedelta(days=DIGEST_KEEP_DAYS)).isoformat():
            del digests[old]
    for old in list(state["meter_check_failures"]):
        if old < (yesterday - timedelta(days=DIGEST_KEEP_DAYS)).isoformat():
            del state["meter_check_failures"][old]
    save()
    return None


# ---------------------------------------------------------------- commands

def tick(cfg, now, dry_run=False, panes=None):
    """One sample. --dry-run writes nothing: it skips the scan and evaluates
    the store as the last real tick left it."""
    tw = settings(cfg)
    store = tu.Store(cfg)
    log_path = os.path.join(store.dir, "tripwire.log")
    state_path = os.path.join(store.dir, "tripwire.json")
    meter_failure = None

    def log(text):
        line = f"{now.astimezone().isoformat(timespec='seconds')} {text}\n"
        if dry_run:
            print(line, end="")
            return
        with open(log_path, "a", encoding="utf-8") as stream:
            stream.write(line)

    def save():
        if not dry_run:
            tu.atomic_write(state_path, state)

    def run():
        live_panes = panes if panes is not None else session_panes(tw)
        if meter_failure:
            day = now.astimezone().date().isoformat()
            entry = state["meter_check_failures"].setdefault(day, {"count": 0, "reason": meter_failure})
            entry.update(count=entry["count"] + 1, reason=meter_failure)
            log(f"METER-CHECK-ERROR {meter_failure}")
        apply(state, evaluate(cfg, now, store), now, live_panes, tw, log)
        save()
        refresh = (lambda: session_panes(tw)) if panes is None and not dry_run else None
        deliver(state, tw, now, log, save, dry_run, live_panes, refresh)
        digest(cfg, tw, state, now, store.dir, log, save, dry_run)
        return 0

    if dry_run:
        state = load_state(state_path)
        return run()
    store.ensure()
    lock_fd = os.open(os.path.join(store.dir, "tripwire.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("SKIP previous tick still running")
            return 0
        scan_stats = tu.scan(cfg, now)
        if not isinstance(scan_stats, dict):
            raise TypeError(f"token-usage scan returned {type(scan_stats).__name__}, expected dict")
        source_errors = scan_stats.get("meter_errors", {})
        if source_errors:
            meter_failure = "; ".join(f"{name}: {reason}" for name, reason in sorted(source_errors.items()))
        else:
            try:
                tu.checked_weekly_meters(tu.load_state(store.state_path)["meters"])
            except Exception as error:  # noqa: BLE001 -- meter diagnostics never block incident delivery
                if meter_failure is None:
                    meter_failure = f"meter check crashed: {type(error).__name__}: {error}"
        if meter_failure:
            meter_failure = clean(meter_failure)
        try:
            calibrate.sample(cfg, now, store)
        except Exception as error:  # noqa: BLE001 -- calibration never blocks an alert
            log(f"CALIBRATE-ERROR {type(error).__name__}: {error}")
        state = load_state(state_path)
        return run()
    finally:
        os.close(lock_fd)


def replay(cfg, start, end, step_min):
    """Alerts the tripwire would have raised, with every send succeeding."""
    tw = settings(cfg)
    store = tu.Store(cfg)
    state = new_state()
    events = []
    t = start
    while t <= end:
        apply(state, evaluate(cfg, t, store), t, {}, tw, lambda text: None)
        for key, inc in state["incidents"].items():
            # An unowned breach is listed once and, as live, never recovers aloud.
            if inc["delivery"] == "ready" or (inc["delivery"] == "unowned" and not inc.get("replayed")):
                events.append({"at": tu.iso(t), "key": key, "phase": inc["phase"],
                               "detail": inc.get("detail_now") if inc["phase"] == "recovered" else inc["detail"],
                               "project": inc["project"], "model": inc["model"],
                               "owner": inc.get("owner")})
                if inc["delivery"] == "ready":
                    inc["delivery"] = "delivered"
                else:
                    inc["replayed"] = True
        for key in [k for k, i in state["incidents"].items() if i["phase"] == "recovered"]:
            del state["incidents"][key]
        t += timedelta(minutes=step_min)
    return events


def main(argv=None):
    ap = argparse.ArgumentParser(prog="token-tripwire", description=__doc__.split("\n\n")[0])
    ap.add_argument("--config")
    ap.add_argument("--now", help=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("tick")
    t.add_argument("--dry-run", action="store_true", help="no scan, sends or writes; evaluates the store as last scanned")
    r = sub.add_parser("replay")
    r.add_argument("--from", dest="start", required=True)
    r.add_argument("--to", dest="end", required=True)
    r.add_argument("--step", type=int, default=10, help="minutes between ticks (default 10)")
    r.add_argument("--json", action="store_true")
    s = sub.add_parser("status")
    s.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    cfg = tu.load_config(args.config)
    now = tu.parse_now(args.now)
    try:
        if args.cmd == "tick":
            return tick(cfg, now, args.dry_run)
        if args.cmd == "replay":
            if args.step <= 0:
                raise SystemExit("token-tripwire: --step must be positive")
            events = replay(cfg, tu.parse_now(args.start), tu.parse_now(args.end), args.step)
            if args.json:
                json.dump(events, sys.stdout, indent=1)
                print()
            else:
                for e in events:
                    print(f"{e['at']} {e['phase']:9} {e['key']} {e['project']} {e['model']} {e['detail']}")
            return 0
        if args.cmd == "status":
            state = load_state(os.path.join(tu.Store(cfg).dir, "tripwire.json"))
            if args.json:
                json.dump(state, sys.stdout, indent=1, sort_keys=True)
                print()
            else:
                for key, inc in sorted(state["incidents"].items()):
                    print(f"{key} {inc['phase']} since={inc['since']} delivery={inc['delivery']} "
                          f"owner={inc.get('owner') or '-'} {inc['detail']}")
                if not state["incidents"]:
                    print("(no open incidents)")
            return 0
    except ValueError as error:
        print(f"token-tripwire: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

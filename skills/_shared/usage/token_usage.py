#!/usr/bin/env python3
"""token-usage: per-session token counts from Codex rollouts and Claude transcripts.

Counts only. Message, prompt, tool and reasoning content is never read into
the store: each turn is token counts plus the labels needed to act on them
(timestamp, provider, session id, model, and the working directory, which
names the project and worktree).

  token-usage scan                  tail new transcript bytes into the store
  token-usage sessions [--window M] rolling per-session metrics (default 60 min)
  token-usage totals [--day D] [--by project|model|session]
  token-usage meters                read the latest published provider quota meters
  token-usage refresh-claude        explicitly sample the safe-mode Usage panel
  token-usage posture               provider choice from the quota meters
  token-usage incidents             the tripwire's open and recent incidents
  token-usage paths --json          report config and state paths without scanning
  token-usage snapshot [--window M] [--panes] [--no-scan]
                                    the quota-snapshot/1 document (always JSON)
  token-usage observe [FILE]        store a quota-observation/1 (stdin default)
  token-usage serve --socket PATH [--scan-every S]
                                    snapshot and observe over a Unix socket

Plain meters reads the store. Other usage reports and meters --check scan
first unless --no-scan is given. Add --json for
machine output. snapshot, observe and serve live in quota_service.py.

Counting rules:
  Codex  a turn is a token_count event carrying info. Fork rollouts have
         copied their parent's events verbatim, so
         (timestamp, total_tokens, usage) is claimed once across all files,
         parents first. A fork's first session_meta names it; the copied
         parent meta after it does not. An event whose total_tokens equals the
         previous one in the same file is a re-emit with no new usage.
         input_tokens includes cached_input_tokens; uncached = input - cached.
         Context per turn = input_tokens.
  Claude a turn is an assistant request (requestId, else uuid). Streaming
         writes cumulative snapshots, so each field is the max seen; growth
         after the first snapshot is stored as a zero-turn delta. input_tokens
         excludes cache reads and writes. Context per turn = input +
         cache_creation + cache_read.

Store: <state_dir>/turns/<UTC date>.jsonl, one record per turn or delta, each
with a unique key "k" so a replayed append after a crash is counted once.
Per-file watermarks (inode, byte offset) live in <state_dir>/state.json.
"""
import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import stat
import sys
import tempfile
import time
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone

SCHEMA = 2  # 2: dedup keys carry the usage vector; watermarks carry head/tail digests
DAY_FILE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.jsonl$")

DEFAULTS = {
    "projects_root": "~/Projects",
    "paths": {
        "codex_sessions": "~/.codex/sessions",
        "claude_projects": "~/.claude/projects",
        # Antigravity CLI log; only its third-party quota error line is read.
        "agy_log": "~/.gemini/antigravity-cli/cli.log",
        "state_dir": "${XDG_STATE_HOME}/token-usage",
    },
    "scan": {
        # Files untouched for longer than this are not opened, and turns older
        # than this are not stored. It bounds a first scan of a long history.
        "horizon_hours": 48,
        # Turn files older than this many days are pruned. Eight covers a
        # weekly quota window.
        "retain_days": 8,
    },
    "posture": {
        # Optional OpenAI allowance multiplier; normally left at 1.
        "openai_anthropic_ratio": 1.0,
    },
}


# ---------------------------------------------------------------- config

def config_path():
    explicit = os.environ.get("TOKEN_USAGE_CONFIG")
    if explicit:
        return explicit
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "token-usage", "config.toml")


def merge(base, extra):
    out = dict(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(path=None, *, report_exists=False):
    path = path or config_path()
    cfg = DEFAULTS
    exists = os.path.exists(path)
    if exists:
        try:
            import tomllib
        except ImportError:  # Python < 3.11
            raise SystemExit(f"token-usage: {path} needs Python 3.11+ (tomllib) to read")
        with open(path, "rb") as stream:
            cfg = merge(DEFAULTS, tomllib.load(stream))
    account_scopes(cfg)
    return (cfg, exists) if report_exists else cfg


def report_paths(path):
    path = path or config_path()
    try:
        cfg, exists = load_config(path, report_exists=True)
        state_dir = Store(cfg).dir
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        print(f"token-usage: {path}: {error}", file=sys.stderr)
        return 1
    print(json.dumps({
        "schema": "token-usage-paths/1",
        "config": path,
        "config_exists": exists,
        "state_dir": state_dir,
    }))
    return 0


def account_scopes(cfg):
    """Explicit local namespaces, not authenticated provider account identities."""
    quota = cfg.get("quota", {})
    scopes = quota.get("account_scopes", {}) if isinstance(quota, dict) else None
    if (not isinstance(scopes, dict) or any(
            provider not in ("openai", "anthropic") or not isinstance(scope, str)
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", scope) is None
            for provider, scope in scopes.items())):
        raise ValueError("quota.account_scopes must map openai/anthropic to nonempty local labels "
                         "(1-128 ASCII letters, digits, dot, underscore or hyphen)")
    return scopes


def expand(path):
    state = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.expanduser(path.replace("${XDG_STATE_HOME}", state))


# ---------------------------------------------------------------- time

def parse_ts(text):
    """ISO-8601 with optional Z and fraction -> aware UTC datetime, or None."""
    if not isinstance(text, str) or len(text) < 19:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


# ---------------------------------------------------------------- state

def atomic_write(path, data):
    fd, name = tempfile.mkstemp(prefix=os.path.basename(path) + ".", dir=os.path.dirname(path))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, sort_keys=True, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def last_scan(state, state_path):
    """When the last scan completed: state["last_scan"], or for a store written
    before that key existed, the state file's mtime. None if neither is known."""
    if "last_scan" in state:
        return parse_ts(state["last_scan"])
    try:
        return datetime.fromtimestamp(os.stat(state_path).st_mtime, timezone.utc)
    except (OSError, OverflowError, ValueError):
        return None


def empty_state():
    return {"schema": SCHEMA, "files": {}, "seen_codex": {}, "seen_claude": {}, "meters": {}}


def load_state(path):
    if not os.path.exists(path):
        return empty_state()
    with open(path, encoding="utf-8") as stream:
        state = json.load(stream)
    if not isinstance(state, dict) or state.get("schema") != SCHEMA:
        raise ValueError(f"{path}: unknown state schema; move the whole directory "
                         f"{os.path.dirname(path)} aside to rebuild (its turns/ use the old keys too)")
    for key, default in empty_state().items():
        if not isinstance(state.get(key), type(default)):
            raise ValueError(f"{path}: malformed {key}")
    if ("meter_errors" in state and (not isinstance(state["meter_errors"], dict)
            or any(not isinstance(k, str) or not isinstance(v, str)
                   for k, v in state["meter_errors"].items()))):
        raise ValueError(f"{path}: malformed meter_errors")
    bindings = state.get("meter_bindings", {})
    if not isinstance(bindings, dict):
        raise ValueError(f"{path}: malformed meter_bindings")
    for provider, binding in bindings.items():
        if (provider not in ("openai", "anthropic") or not isinstance(binding, dict)
                or parse_ts(binding.get("since")) is None
                or not isinstance(binding.get("epoch"), str) or not binding["epoch"]
                or "scope" not in binding
                or (binding.get("scope") is not None and (
                    not isinstance(binding["scope"], str) or not binding["scope"]))):
            raise ValueError(f"{path}: malformed meter_bindings.{provider}")
    return state


def update_meter_bindings(state, cfg, now):
    """Called under the store lock; a transition never relabels saved readings."""
    scopes = account_scopes(cfg)
    bindings = state.setdefault("meter_bindings", {})
    for provider in ("openai", "anthropic"):
        old = bindings.get(provider)
        scope = scopes.get(provider)
        if old is None or old["scope"] != scope:
            bindings[provider] = {"scope": scope, "epoch": str(uuid.uuid4()), "since": iso(now)}


def export_meters(state, cfg):
    """Mask obsolete identity even for --no-scan after a configuration change."""
    scopes = account_scopes(cfg)
    result = {}
    for name, saved in state["meters"].items():
        meter = dict(saved)
        provider = name.split(".", 1)[0]
        binding = state.get("meter_bindings", {}).get(provider, {})
        observed, since = parse_ts(meter.get("observed")), parse_ts(binding.get("since"))
        if not (scopes.get(provider) and scopes[provider] == binding.get("scope")
                == meter.get("account_scope") and binding.get("epoch")
                == meter.get("account_epoch") and observed and since and observed > since):
            meter.update(account_scope=None, account_epoch=None)
        result[name] = meter
    return result


class Store:
    def __init__(self, cfg):
        self.dir = expand(cfg["paths"]["state_dir"])
        self.turns_dir = os.path.join(self.dir, "turns")
        self.state_path = os.path.join(self.dir, "state.json")

    def ensure(self):
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        os.chmod(self.dir, 0o700)  # makedirs' mode is masked by umask
        os.makedirs(self.turns_dir, mode=0o700, exist_ok=True)

    def lock(self, timeout=120):
        self.ensure()
        fd = os.open(os.path.join(self.dir, "lock"), os.O_CREAT | os.O_RDWR, 0o600)
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                if time.monotonic() > deadline:
                    os.close(fd)
                    raise SystemExit("token-usage: another scan holds the lock")
                time.sleep(0.5)

    def append(self, records):
        by_day = defaultdict(list)
        for rec in records:
            by_day[rec["ts"][:10]].append(rec)
        for day, recs in sorted(by_day.items()):
            path = os.path.join(self.turns_dir, day + ".jsonl")
            fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_APPEND, 0o600)
            torn = os.fstat(fd).st_size > 0 and os.pread(fd, 1, os.fstat(fd).st_size - 1) != b"\n"
            with os.fdopen(fd, "a", encoding="utf-8") as stream:
                if torn:
                    stream.write("\n")  # end a line an interrupted append left open
                for rec in recs:
                    stream.write(json.dumps(rec, sort_keys=True, separators=(",", ":")) + "\n")
                stream.flush()
                os.fsync(stream.fileno())

    def read(self, start, end):
        """Turn records with start <= ts < end, each key counted once."""
        out, seen = [], set()
        day = start.date()
        while day <= end.date():
            path = os.path.join(self.turns_dir, day.isoformat() + ".jsonl")
            day += timedelta(days=1)
            try:
                with open(path, encoding="utf-8") as stream:
                    lines = stream.readlines()
            except FileNotFoundError:
                continue  # no turns that day, or pruned by a concurrent scan
            for line in lines:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue  # a torn line from an interrupted append
                ts = parse_ts(rec.get("ts"))
                if ts is None or not start <= ts < end or rec.get("k") in seen:
                    continue
                seen.add(rec.get("k"))
                rec["_dt"] = ts
                out.append(rec)
        return out

    def prune(self, now, retain_days):
        cutoff = (now - timedelta(days=retain_days)).date().isoformat()
        for name in os.listdir(self.turns_dir):
            m = DAY_FILE.match(name)
            if m and m.group(1) < cutoff:
                os.unlink(os.path.join(self.turns_dir, name))


# ---------------------------------------------------------------- scanning

CHUNK = 8 << 20
HEAD = 4096


def candidate_files(root, suffix, min_mtime):
    """Paths in sorted order: a parent rollout sorts before its later forks."""
    found = []
    for dirpath, _, names in os.walk(os.path.expanduser(root)):
        for name in names:
            if name.endswith(suffix):
                path = os.path.join(dirpath, name)
                try:
                    if os.stat(path).st_mtime >= min_mtime:
                        found.append(path)
                except OSError:
                    continue
    return sorted(found)


def head_digest(stream, length=None):
    """(length, digest) of the first line, or of its first HEAD bytes if longer.

    None while neither exists yet. Given a length, digests exactly that many
    bytes (None if the file is now shorter).
    """
    stream.seek(0)
    data = stream.read(length or HEAD)
    if length is None:
        nl = data.find(b"\n")
        length = nl + 1 if nl >= 0 else (HEAD if len(data) == HEAD else 0)
    if not length or len(data) < length:
        return None
    return [length, hashlib.sha1(data[:length]).hexdigest()]


def tail_bytes(stream, offset):
    """The HEAD bytes before offset, or None unless they end a line."""
    start = max(0, offset - HEAD)
    stream.seek(start)
    data = stream.read(offset - start)
    if len(data) != offset - start or (offset and not data.endswith(b"\n")):
        return None
    return data


def digest(data):
    return hashlib.sha1(data).hexdigest()


def valid_digest(value):
    return (isinstance(value, list) and len(value) == 2 and isinstance(value[0], int)
            and not isinstance(value[0], bool) and value[0] > 0 and isinstance(value[1], str))


def watermark_holds(stream, st, wm):
    """True when the bytes the watermark vouches for are still in place."""
    offset, head, tail = wm.get("offset", 0), wm.get("head"), wm.get("tail")
    if wm.get("ino") != st.st_ino or st.st_size < offset:
        return False
    if head is not None and (not valid_digest(head) or head_digest(stream, head[0]) != head):
        return False
    if offset == 0:
        return True
    if head is None or not isinstance(tail, str):
        return False
    before = tail_bytes(stream, offset)
    return before is not None and digest(before) == tail


def read_new_chunks(path, wm):
    """Yield lists of complete lines appended since the watermark.

    wm["offset"] advances as each list is yielded. A different inode, a file
    shorter than the offset, a changed first HEAD bytes, or changed HEAD bytes
    just before the offset means the file was replaced or rewritten: start
    again from 0 (record keys make that safe). The producers only append, so
    this is defence, not a guarantee: an equal-length edit deeper in the
    already-read body goes unseen. A detected rewrite that changes a counted
    record counts the new version beside the old one.
    Reads in CHUNK pieces so a cold read of a large rollout stays small.
    """
    with open(path, "rb") as stream:
        st = os.fstat(stream.fileno())
        if not watermark_holds(stream, st, wm):
            # Replaced, truncated, rewritten, or a watermark this version
            # cannot check: read it again from the start.
            wm.clear()
            wm.update(ino=st.st_ino, offset=0)
        if wm.get("head") is None:
            wm["head"] = head_digest(stream)
        window = tail_bytes(stream, wm["offset"]) or b""  # rolling HEAD bytes before the offset
        stream.seek(wm["offset"])
        remaining = st.st_size - wm["offset"]
        carry = b""
        while remaining > 0:
            data = stream.read(min(CHUNK, remaining))
            if not data:
                break
            remaining -= len(data)
            data = carry + data
            end = data.rfind(b"\n")
            if end < 0:
                carry = data  # a partial line, possibly still being written
                continue
            carry = data[end + 1:]
            wm["offset"] += end + 1
            # Digest exactly the bytes consumed, never a re-read of the file.
            window = (window + data[: end + 1])[-HEAD:]
            wm["tail"] = digest(window)
            yield data[: end + 1].splitlines()


def count(value):
    """A token counter: a non-negative int (missing counts as 0), else None."""
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def text(value):
    return value if isinstance(value, str) else None


def codex_session_id(path, wm):
    if wm.get("sid"):
        return wm["sid"]
    m = re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$", path)
    return m.group(1) if m else os.path.basename(path)


def scan_codex_lines(path, wm, lines, state, horizon, emit, meter_errors=None, meter_success=None,
                     scope_now=None):
    seen = state["seen_codex"]
    for raw in lines:
        is_tok = b'"token_count"' in raw
        if not (is_tok or b'"turn_context"' in raw or b'"session_meta"' in raw):
            continue
        try:
            rec = json.loads(raw)
        except ValueError:
            if meter_errors is not None and b'"token_count"' in raw and b'"rate_limits"' in raw:
                meter_errors.setdefault("openai", "malformed Codex rate_limits JSON")
            continue
        if not isinstance(rec, dict):
            continue
        kind = rec.get("type")
        p = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
        if kind == "session_meta":
            # A fork's own meta comes first, then a copy of its parent's:
            # only the first names this file's session.
            if not wm.get("sid"):
                wm["sid"] = text(p.get("id")) or text(p.get("session_id"))
                wm["cwd"] = text(p.get("cwd")) or wm.get("cwd")
            continue
        if kind == "turn_context":
            wm["model"] = text(p.get("model")) or wm.get("model")
            wm["cwd"] = text(p.get("cwd")) or wm.get("cwd")
            continue
        if not (kind == "event_msg" and p.get("type") == "token_count"):
            continue
        ts = parse_ts(rec.get("timestamp"))
        if ts is None:
            if meter_errors is not None and "rate_limits" in p:
                meter_errors.setdefault("openai", "invalid Codex rate_limits event timestamp")
            continue
        rl = p.get("rate_limits")
        if meter_errors is not None and "rate_limits" in p and isinstance(rl, dict) \
                and rl.get("limit_id") in (None, "codex"):
            primary = rl.get("primary")
            used = primary.get("used_percent") if isinstance(primary, dict) else None
            reset = primary.get("resets_at") if isinstance(primary, dict) else None
            window = primary.get("window_minutes") if isinstance(primary, dict) else None
            if (not finite_number(used) or not 0 <= used <= 100
                    or window != 10080 or meter_time(reset) is None):
                meter_errors.setdefault("openai", "invalid Codex weekly rate_limits.primary")
            elif meter_success is not None:
                meter_success.add("openai")
        elif meter_errors is not None and "rate_limits" in p and rl is not None and not isinstance(rl, dict):
            meter_errors.setdefault("openai", "malformed Codex rate_limits object")
        # Only the codex limit is the subscription meter; other limit ids
        # (e.g. a premium bucket) would overwrite it with unrelated readings.
        if isinstance(rl, dict) and rl.get("limit_id") in (None, "codex"):
            for window, name in (("primary", "openai"), ("secondary", "openai.secondary")):
                if isinstance(rl.get(window), dict):
                    note_meter(state, name, ts, rl[window], f"codex token_count.rate_limits.{window}",
                               account_flags(rl), scope_now=scope_now)
        info = p.get("info")
        if not isinstance(info, dict):
            continue
        last = info.get("last_token_usage")
        totals_ = info.get("total_token_usage")
        total = totals_.get("total_tokens") if isinstance(totals_, dict) else None
        if not isinstance(last, dict) or not isinstance(total, int):
            continue
        inp, cached, out, cw = (count(last.get(k)) for k in (
            "input_tokens", "cached_input_tokens", "output_tokens", "cache_write_input_tokens"))
        if None in (inp, cached, out, cw):
            continue  # malformed counters: skip the record, never the file
        prev, wm["prev_total"] = wm.get("prev_total"), total
        key = f"o:{rec['timestamp']}|{total}|{inp},{cached},{out},{cw}"
        if key in seen or total == prev:
            continue  # inherited from a parent rollout, or a no-usage re-emit
        seen[key] = iso(ts)
        if ts < horizon:
            continue
        emit({
            "k": key, "ts": iso(ts), "p": "openai", "sid": codex_session_id(path, wm),
            "model": wm.get("model") or "?", "cwd": wm.get("cwd") or "",
            "n": 1, "cached": cached, "unc": max(0, inp - cached), "cw": cw, "out": out, "ctx": inp,
        })


def claude_ids(path, rec):
    """(session, agent) for a transcript; subagent files carry their parent's session."""
    sid = text(rec.get("sessionId")) or os.path.basename(path)[: -len(".jsonl")]
    parts = path.split(os.sep)
    agent = None
    if len(parts) >= 3 and parts[-2] == "subagents":
        agent = os.path.basename(path)[: -len(".jsonl")]
    return sid, agent


def scan_claude_lines(path, wm, lines, state, horizon, emit):
    seen = state["seen_claude"]
    for raw in lines:
        if b'"assistant"' not in raw:
            continue
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("type") != "assistant":
            continue
        msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
        model = msg.get("model")
        if not isinstance(model, str) or not model or model.startswith("<"):
            continue  # <synthetic> records never reached a model
        ts = parse_ts(rec.get("timestamp"))
        usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
        if ts is None:
            continue
        vec = [count(usage.get(k)) for k in (
            "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")]
        rid = text(rec.get("requestId")) or text(rec.get("uuid"))
        if not rid or None in vec:
            continue
        sid, agent = claude_ids(path, rec)
        wm["cwd"] = text(rec.get("cwd")) or wm.get("cwd")
        base = {"ts": iso(ts), "p": "anthropic", "sid": sid, "model": model, "cwd": wm.get("cwd") or ""}
        if agent:
            base["agent"] = agent
        old = seen.get(rid)
        if old is None:
            seen[rid] = [vec, iso(ts)]
            if ts < horizon:
                continue
            emit(dict(base, k=f"a:{rid}", n=1, unc=vec[0], cw=vec[1], cached=vec[2],
                      out=vec[3], ctx=vec[0] + vec[1] + vec[2]))
            continue
        grown = [max(a, b) for a, b in zip(old[0], vec)]
        if grown == old[0]:
            continue
        delta = [a - b for a, b in zip(grown, old[0])]
        old[0] = grown
        first = parse_ts(old[1])
        if first is None or first < horizon:
            continue
        # Growth belongs to the request's turn: same timestamp, and any input
        # growth raises that turn's context.
        emit(dict(base, ts=old[1], k=f"a:{rid}@{','.join(map(str, grown))}", n=0, unc=delta[0],
                  cw=delta[1], cached=delta[2], out=delta[3], ctx=delta[0] + delta[1] + delta[2]))


def account_flags(rl):
    """Plan and credit flags from a Codex rate_limits event. Never the credit
    balance: that stays in the rollouts (CTO ruling, 2026-10-15)."""
    credits = rl.get("credits") if isinstance(rl.get("credits"), dict) else {}
    flags = {"plan_type": text(rl.get("plan_type"))}
    for key in ("has_credits", "unlimited"):
        flags[key] = credits.get(key) if isinstance(credits.get(key), bool) else None
    return flags


def note_meter(state, name, ts, window, source, extra=None, scope_now=None):
    used = window.get("used_percent")
    if isinstance(used, bool) or not isinstance(used, (int, float)):
        return
    old = state["meters"].get(name)
    if old and old["observed"] >= iso(ts):
        return
    state["meters"][name] = {
        "observed": iso(ts), "used_percent": float(used),
        "window_minutes": window.get("window_minutes"), "resets_at": window.get("resets_at"),
        "source": source, **(extra or {}),
    }
    binding = state.get("meter_bindings", {}).get(name.split(".", 1)[0], {})
    since = parse_ts(binding.get("since"))
    if (binding.get("scope") and since and scope_now is not None
            and since < ts <= scope_now):
        state["meters"][name].update(account_scope=binding["scope"], account_epoch=binding["epoch"])


def note_claude_meter(state, cfg, scope_now=None):
    """Freshest statusline snapshot; its rate limits are account-wide."""
    root = os.path.join(os.path.dirname(expand(cfg["paths"]["claude_projects"])), "session-state")
    best = None
    try:
        names = [n for n in os.listdir(root) if n.endswith(".status.json")]
    except FileNotFoundError:
        return
    except OSError:
        return "cannot read Claude statusline source directory"
    stamped = []
    inaccessible = False
    for name in names:
        try:
            stamped.append((os.stat(os.path.join(root, name)).st_mtime, name))
        except FileNotFoundError:
            continue  # status file rotated away during this scan
        except OSError:
            inaccessible = True
    if inaccessible:
        return "cannot inspect a Claude statusline source file"
    source_error = None
    if stamped:
        newest_name = max(stamped)[1]
        try:
            with open(os.path.join(root, newest_name), encoding="utf-8") as stream:
                newest = json.load(stream)
        except FileNotFoundError:
            newest = None  # a normal rotation race; inspect the remaining snapshots
        except (OSError, ValueError):
            newest = None
            source_error = "malformed newest Claude statusline JSON"
        observed = newest.get("observed_at") if isinstance(newest, dict) else None
        limits = newest.get("rate_limits") if isinstance(newest, dict) else None
        weekly = limits.get("seven_day") if isinstance(limits, dict) else None
        five_hour = limits.get("five_hour") if isinstance(limits, dict) else None
        used = weekly.get("used_percentage") if isinstance(weekly, dict) else None
        reset = weekly.get("resets_at") if isinstance(weekly, dict) else None
        used5 = five_hour.get("used_percentage") if isinstance(five_hour, dict) else None
        reset5 = five_hour.get("resets_at") if isinstance(five_hour, dict) else None
        # An empty rate_limits object is a normal statusline snapshot while a
        # provider has no active quota reading (notably just after reset).
        # The capture loop below skips it and can still use an older populated
        # snapshot; non-empty malformed readings remain a source error.
        if newest is not None and not source_error and limits != {}:
            if (not finite_number(observed) or observed <= 0 or observed >= 1e11
                    or not isinstance(weekly, dict) or not finite_number(used)
                    or not 0 <= used <= 100 or meter_time(reset) is None):
                source_error = "invalid newest Claude weekly rate_limits.seven_day"
            elif five_hour is not None and (
                    not isinstance(five_hour, dict) or not finite_number(used5)
                    or not 0 <= used5 <= 100 or meter_time(reset5) is None):
                source_error = "invalid newest Claude five-hour rate_limits.five_hour"
    # Freshest files first: the greatest observed_at among the newest 20, or
    # the first valid one beyond them if none of those is.
    for i, (_, name) in enumerate(sorted(stamped, reverse=True)):
        if best is not None and i >= 20:
            break
        try:
            with open(os.path.join(root, name), encoding="utf-8") as stream:
                snap = json.load(stream)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            continue
        observed = snap.get("observed_at") if isinstance(snap, dict) else None
        limits = snap.get("rate_limits") if isinstance(snap, dict) else None
        if (isinstance(observed, (int, float)) and not isinstance(observed, bool)
                and 0 < observed < 1e11 and math.isfinite(observed)  # range first: 10**1000 overflows
                and isinstance(limits, dict) and limits
                and (best is None or observed > best[0])):
            best = (observed, limits)
    if best is None:
        return source_error
    weekly = best[1].get("seven_day")
    used = weekly.get("used_percentage") if isinstance(weekly, dict) else None
    reset = weekly.get("resets_at") if isinstance(weekly, dict) else None
    if (not isinstance(weekly, dict) or not finite_number(used) or not 0 <= used <= 100
            or meter_time(reset) is None):
        return source_error or "invalid fallback Claude weekly rate_limits.seven_day"
    five_hour = best[1].get("five_hour")
    if five_hour is not None:
        used5 = five_hour.get("used_percentage") if isinstance(five_hour, dict) else None
        reset5 = five_hour.get("resets_at") if isinstance(five_hour, dict) else None
        if (not isinstance(five_hour, dict) or not finite_number(used5) or not 0 <= used5 <= 100
                or meter_time(reset5) is None):
            return source_error or "invalid fallback Claude five-hour rate_limits.five_hour"
    observed = datetime.fromtimestamp(best[0], timezone.utc)
    captured = False
    for bucket, minutes in (("five_hour", 300), ("seven_day", 10080)):
        window = best[1].get(bucket)
        if isinstance(window, dict):
            note_meter(state, f"anthropic.{bucket}", observed,
                       {"used_percent": window.get("used_percentage"), "window_minutes": minutes,
                        "resets_at": window.get("resets_at")}, "claude statusline rate_limits",
                       scope_now=scope_now)
            captured = True
    return source_error or (True if captured else None)


AGY_TAIL = 512 << 10  # bytes of the log's end that are searched
AGY_LINE = re.compile(
    rb"^E(\d{2})(\d{2}) (\d{2}):(\d{2}):(\d{2})\.(\d{6}) [^\n]*?"
    rb"RESOURCE_EXHAUSTED \(code 429\): Third-party quota reached\.[^\n]*?"
    rb"Resets in (?:(\d{1,5})h)?(?:(\d{1,2})m)?(\d{1,2})s\.", re.M)


def agy_time(groups, now):
    """A yearless local log stamp as UTC: the latest year at or before now + 1 day."""
    month, day, hour, minute, second, micro = (int(g) for g in groups)
    limit = now + timedelta(days=1)
    year_now = now.astimezone().year
    for year in range(year_now + 1, year_now - 8, -1):  # eight years always hold a Feb 29
        try:
            at = datetime(year, month, day, hour, minute, second, micro).astimezone()
        except (ValueError, OverflowError):
            continue  # Feb 29 in a common year, or a nonsense date
        if at <= limit:
            return at.astimezone(timezone.utc)
    return None


# Meter ids the legacy store has always kept in state["meters"]. Any other id
# (the agy reader's, a scraper's per-model meter) lives in
# state["quota_meters"], which only the quota snapshot reads.
LEGACY_METERS = ("anthropic.five_hour", "anthropic.seven_day", "openai", "openai.secondary")


def note_quota_meter(state, name, ts, window, source, extra=None, scope_now=None):
    """note_meter into state["quota_meters"] (newest observed wins there too)."""
    quota = state.get("quota_meters")
    if not isinstance(quota, dict):
        quota = state["quota_meters"] = {}
    note_meter({"meters": quota, "meter_bindings": state.get("meter_bindings", {})},
               name, ts, window, source, extra, scope_now=scope_now)


def note_agy_meter(state, cfg, now):
    """google.third_party from the last Antigravity CLI 429 "Third-party quota
    reached ... Resets in NhNmNs." line in the final AGY_TAIL bytes of the log.

    Keeps only that line's timestamp and reset duration: exhausted (100%)
    until the stated reset. Never raises for a missing, unreadable or binary
    file; a line longer than AGY_TAIL is simply not seen. The path is opened
    non-blocking and read only if it is a regular file, so a FIFO or device
    there cannot stall a scan that holds the store lock.

    The reading goes to state["quota_meters"], not state["meters"]: the
    legacy `meters` output, the tripwire's meter check and calibration
    samples read state["meters"] and stay exactly as they were; only the
    quota snapshot shows it.
    """
    path = (cfg.get("paths") or {}).get("agy_log")
    if not isinstance(path, str) or not path:
        return None
    try:
        fd = os.open(expand(path), os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    except (OSError, ValueError):
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        start = max(0, st.st_size - AGY_TAIL)
        data = os.pread(fd, AGY_TAIL, start)
    except OSError:
        return None
    finally:
        os.close(fd)
    if start > 0:
        nl = data.find(b"\n")
        if nl < 0:
            return None  # one line longer than the tail: not the fixed shape
        data = data[nl + 1:]
    for m in reversed(list(AGY_LINE.finditer(data))):
        at = agy_time(m.groups()[:6], now)
        if at is None:
            continue
        h, mi, se = (int(g) if g else 0 for g in m.groups()[6:])
        resets = at + timedelta(hours=h, minutes=mi, seconds=se)
        note_quota_meter(state, "google.third_party", at,
                         {"used_percent": 100, "window_minutes": None, "resets_at": iso(resets)},
                         "agy cli.log quota error", scope_now=now)
        return True
    return None


def prune_seen(state, horizon):
    cutoff = iso(horizon - timedelta(hours=1))
    state["seen_codex"] = {k: v for k, v in state["seen_codex"].items() if v >= cutoff}
    state["seen_claude"] = {k: v for k, v in state["seen_claude"].items() if v[1] >= cutoff}


_NO_SCAN = object()  # state had no last_scan key


def scan(cfg, now=None):
    """Tail every source into the store. Returns counts of what happened."""
    now = now or datetime.now(timezone.utc)
    store = Store(cfg)
    horizon = now - timedelta(hours=float(cfg["scan"]["horizon_hours"]))
    scan_started = time.monotonic()  # `now` is the scan's start, before any lock wait
    lock = store.lock()
    try:
        state = load_state(store.state_path)
        update_meter_bindings(state, cfg, now)
        pending = []
        meter_errors = {}
        persisted_errors = state.get("meter_errors", {})
        if (not isinstance(persisted_errors, dict)
                or any(not isinstance(k, str) or not isinstance(v, str)
                       for k, v in persisted_errors.items())):
            raise ValueError(f"{store.state_path}: malformed meter_errors")
        persisted_errors = dict(persisted_errors)
        meter_success = set()
        stats = {"files_read": 0, "records": 0}
        sources = (
            (cfg["paths"]["codex_sessions"], scan_codex_lines),
            (cfg["paths"]["claude_projects"], scan_claude_lines),
        )
        live = set()
        stats["file_errors"] = 0
        for root, parser in sources:
            for path in candidate_files(expand(root), ".jsonl", horizon.timestamp()):
                live.add(path)
                wm = state["files"].setdefault(path, {})
                read = False
                try:
                    for lines in read_new_chunks(path, wm):
                        read = True
                        if parser is scan_codex_lines:
                            parser(path, wm, lines, state, horizon, pending.append,
                                   meter_errors, meter_success, scope_now=now)
                        else:
                            parser(path, wm, lines, state, horizon, pending.append)
                except FileNotFoundError:
                    continue  # normal rotation race after the candidate was discovered
                except OSError:
                    stats["file_errors"] += 1  # vanished or unreadable: skip, keep scanning
                    if parser is scan_codex_lines:
                        meter_errors.setdefault("openai", "cannot read Codex rollout meter source")
                stats["files_read"] += read
        # Keep watermarks only for files still inside the horizon; an old file
        # that is touched again is re-read from 0 and its keys dedupe it.
        state["files"] = {p: w for p, w in state["files"].items() if p in live}
        claude_meter_error = note_claude_meter(state, cfg, scope_now=now)
        if isinstance(claude_meter_error, str) and claude_meter_error:
            meter_errors["anthropic"] = claude_meter_error
        elif claude_meter_error is True:
            meter_success.add("anthropic")
        try:
            note_agy_meter(state, cfg, now)
        except Exception:  # noqa: BLE001 -- an optional exhaustion reader never fails a scan
            pass
        for provider in meter_success - meter_errors.keys():
            persisted_errors.pop(provider, None)
        persisted_errors.update(meter_errors)
        if persisted_errors:
            state["meter_errors"] = persisted_errors
        else:
            state.pop("meter_errors", None)
        prune_seen(state, horizon)
        store.append(pending)  # turns first: a crash here replays keyed records
        previous_scan = state.get("last_scan", _NO_SCAN)
        try:
            store.prune(now, int(cfg["scan"]["retain_days"]))
        except BaseException:
            # The scan's readings and watermarks are still saved; only the
            # store age does not advance for a scan that did not complete.
            if previous_scan is _NO_SCAN:
                # No key yet (older code, or a new store): the age was the
                # state file's mtime, which this write moves, so pin it; null
                # when there is no file or its mtime cannot be read.
                try:
                    previous_scan = iso(datetime.fromtimestamp(os.stat(store.state_path).st_mtime,
                                                               timezone.utc))
                except (OSError, OverflowError, ValueError):
                    previous_scan = None
            state["last_scan"] = previous_scan
            atomic_write(store.state_path, state)
            raise
        # The quota snapshot's store age: when this scan completed, as its
        # start clock plus everything since, lock wait included. Stamped only
        # once the turns are committed and pruning succeeded, and never moved
        # by an observation.
        state["last_scan"] = iso(now + timedelta(seconds=max(0.0, time.monotonic() - scan_started)))
        atomic_write(store.state_path, state)
        stats["records"] = len(pending)
        if persisted_errors:
            stats["meter_errors"] = persisted_errors
        return stats
    finally:
        os.close(lock)


# ---------------------------------------------------------------- metrics

_PROJECTS = {}


def project_of(cwd, cfg):
    """First path component under projects_root: projects/example/branch -> example."""
    if not cwd:
        return "(unknown)"
    root = cfg.get("projects_root", "~/Projects")
    if (root, cwd) not in _PROJECTS:
        rel = os.path.relpath(os.path.realpath(cwd), os.path.realpath(expand(root)))
        _PROJECTS[root, cwd] = "(other)" if rel == "." or rel.startswith("..") else rel.split(os.sep)[0]
    return _PROJECTS[root, cwd]


def session_key(rec):
    return rec["sid"] + ("/" + rec["agent"] if rec.get("agent") else "")


def new_bucket():
    return {"turns": 0, "cached": 0, "uncached": 0, "cache_write": 0, "output": 0, "ctx_sum": 0}


def add(bucket, rec):
    bucket["turns"] += rec.get("n", 0)
    bucket["cached"] += rec.get("cached", 0)
    bucket["uncached"] += rec.get("unc", 0)
    bucket["cache_write"] += rec.get("cw", 0)
    bucket["output"] += rec.get("out", 0)
    bucket["ctx_sum"] += rec.get("ctx", 0)


def finish(bucket):
    out = {k: v for k, v in bucket.items() if k != "ctx_sum"}
    out["avg_context"] = round(bucket["ctx_sum"] / bucket["turns"]) if bucket["turns"] else 0
    return out


def sessions(cfg, now, window_min, store=None):
    """Per-session metrics for turns in [now - window, now), rates per hour."""
    store = store or Store(cfg)
    start = now - timedelta(minutes=window_min)
    rows = {}
    for rec in sorted(store.read(start, now), key=lambda r: r["_dt"]):
        key = session_key(rec)
        row = rows.get(key)
        if row is None:
            row = rows[key] = {"session": key, "provider": rec["p"], "first": rec["ts"], "b": new_bucket()}
        add(row["b"], rec)
        row.update(last=rec["ts"], model=rec["model"], cwd=rec["cwd"])
    scale = 60.0 / window_min
    out = []
    for row in rows.values():
        b = finish(row.pop("b"))
        row.update(b)
        row["project"] = project_of(row["cwd"], cfg)
        row["turns_per_hour"] = round(b["turns"] * scale, 1)
        row["cached_per_hour"] = round(b["cached"] * scale)
        out.append(row)
    out.sort(key=lambda r: (-r["cached"], r["session"]))
    return out


def local_day_bounds(day):
    """UTC bounds of a local calendar day; each midnight resolves its own DST offset."""
    lo = datetime.combine(day, datetime.min.time()).astimezone()
    hi = datetime.combine(day + timedelta(days=1), datetime.min.time()).astimezone()
    return lo.astimezone(timezone.utc), hi.astimezone(timezone.utc)


def totals(cfg, start, end, by, store=None):
    store = store or Store(cfg)
    groups = defaultdict(new_bucket)
    sessions_seen = defaultdict(set)
    for rec in store.read(start, end):
        if by == "project":
            key = project_of(rec["cwd"], cfg)
        elif by == "model":
            key = rec["model"]
        elif by == "session":
            key = session_key(rec)
        else:
            key = rec["p"]
        add(groups[(rec["p"], key)], rec)
        sessions_seen[(rec["p"], key)].add(session_key(rec))
    rows = []
    for (provider, key), bucket in groups.items():
        row = {"provider": provider, by: key, "sessions": len(sessions_seen[(provider, key)])}
        row.update(finish(bucket))
        rows.append(row)
    rows.sort(key=lambda r: (-r["cached"], r[by]))
    return rows


# ---------------------------------------------------------------- output

def human(n):
    n = float(n)
    for unit, size in (("B", 1e9), ("M", 1e6), ("k", 1e3)):
        if abs(n) >= size * 0.99995:  # so 999,950 reads 1.0M, not 1000.0k
            return f"{n / size:.1f}{unit}"
    return f"{n:.0f}"


def table(rows, cols):
    if not rows:
        return "(no turns)"
    cells = [[h for h, _ in cols]]
    for row in rows:
        cells.append([fmt(row) for _, fmt in cols])
    widths = [max(len(c[i]) for c in cells) for i in range(len(cols))]
    return "\n".join("  ".join(c.ljust(w) for c, w in zip(line, widths)).rstrip() for line in cells)


def short_session(key):
    sid, _, agent = key.partition("/")
    return sid[:13] + ("/" + agent[-7:] if agent else "")


SESSION_COLS = [
    ("session", lambda r: short_session(r["session"])),
    ("prov", lambda r: r["provider"][:6]),
    ("model", lambda r: r["model"]),
    ("project", lambda r: r["project"]),
    ("turns/h", lambda r: f"{r['turns_per_hour']:.0f}"),
    ("cached/h", lambda r: human(r["cached_per_hour"])),
    ("avg ctx", lambda r: human(r["avg_context"])),
    ("uncached", lambda r: human(r["uncached"])),
    ("output", lambda r: human(r["output"])),
    ("last", lambda r: r["last"][11:16] + "Z"),
]


def total_cols(by):
    return [
        ("provider", lambda r: r["provider"]),
        (by, lambda r: str(r[by])),
        ("sessions", lambda r: str(r["sessions"])),
        ("turns", lambda r: str(r["turns"])),
        ("cached", lambda r: human(r["cached"])),
        ("uncached", lambda r: human(r["uncached"])),
        ("cache_wr", lambda r: human(r["cache_write"])),
        ("output", lambda r: human(r["output"])),
        ("avg ctx", lambda r: human(r["avg_context"])),
    ]


def emit_out(args, data, text):
    if args.json:
        json.dump(data, sys.stdout, indent=1, sort_keys=True)
        sys.stdout.write("\n")
    else:
        print(text)


def parse_now(text):
    if not text:
        return datetime.now(timezone.utc)
    dt = parse_ts(text)
    if dt is None:
        raise SystemExit(f"token-usage: --now {text!r} is not ISO-8601 with a zone")
    return dt


def checked_weekly_meters(meters):
    """Return the two required weekly meter records or a named failure."""
    required = ("openai", "anthropic.seven_day")
    valid = {}
    for name in required:
        meter = meters.get(name) if isinstance(meters, dict) else None
        if not isinstance(meter, dict):
            raise ValueError(f"{name} weekly quota meter unavailable")
        used, window = meter.get("used_percent"), meter.get("window_minutes")
        if not finite_number(used) or not 0 <= used <= 100:
            raise ValueError(f"{name} weekly quota meter has invalid used_percent")
        if isinstance(window, bool) or window != 10080:
            raise ValueError(f"{name} weekly quota meter has invalid window_minutes")
        observed, resets = parse_ts(meter.get("observed")), meter_time(meter.get("resets_at"))
        if observed is None:
            raise ValueError(f"{name} weekly quota meter has invalid observed time")
        if resets is None:
            raise ValueError(f"{name} weekly quota meter has invalid resets_at")
        valid[name] = meter
    return valid


def meter_time(value):
    """Parse meter timestamps from ISO strings or Unix seconds."""
    parsed = parse_ts(value)
    if parsed is not None:
        return parsed
    if finite_number(value):
        try:
            return datetime.fromtimestamp(value, timezone.utc)
        except (OverflowError, OSError, ValueError):
            pass
    return None


def finite_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError):
        return False


def quota_posture(meters, cfg, now):
    """Return the remaining-quota allowance decision, or raise a named error."""
    weekly = checked_weekly_meters(meters)
    multiplier = cfg.get("posture", {}).get("openai_anthropic_ratio", 1.0)
    if not finite_number(multiplier) or multiplier <= 0:
        raise ValueError("posture.openai_anthropic_ratio must be a positive finite number")

    def allowance_rate(used, resets, window_minutes):
        window_hours = window_minutes / 60
        hours_left = max((resets - now).total_seconds() / 3600, 0.05 * window_hours)
        return (100 - used) / hours_left

    scores, stale, expired = {}, {}, {}
    weekly_expired = {provider: meter_time(weekly[name]["resets_at"]) <= now
                      for provider, name in (("openai", "openai"),
                                             ("anthropic", "anthropic.seven_day"))}
    gated = {"openai": not weekly_expired["openai"] and weekly["openai"]["used_percent"] >= 100,
             "anthropic": not weekly_expired["anthropic"] and weekly["anthropic.seven_day"]["used_percent"] >= 100}
    five_hour = meters.get("anthropic.five_hour") if isinstance(meters, dict) else None
    if not isinstance(five_hour, dict):
        raise ValueError("anthropic.five_hour quota meter unavailable")
    used5, win5 = five_hour.get("used_percent"), five_hour.get("window_minutes")
    if (not finite_number(used5)
            or not 0 <= used5 <= 100 or isinstance(win5, bool) or win5 != 300
            or parse_ts(five_hour.get("observed")) is None):
        raise ValueError("anthropic.five_hour quota meter is invalid")
    reset5 = meter_time(five_hour.get("resets_at"))
    if reset5 is None:
        raise ValueError("anthropic.five_hour quota meter has invalid resets_at")
    five_hour_expired = reset5 <= now
    gated["anthropic"] |= not five_hour_expired and used5 >= 90
    for provider, name in (("openai", "openai"), ("anthropic", "anthropic.seven_day")):
        meter = weekly[name]
        observed, resets = parse_ts(meter["observed"]), meter_time(meter["resets_at"])
        age = (now - observed).total_seconds()
        stale[provider] = age > 6 * 3600 or weekly_expired[provider]
        if weekly_expired[provider]:
            expired[name] = max(0, int(age))
        scores[provider] = (None if weekly_expired[provider] else
                            allowance_rate(meter["used_percent"], resets, meter["window_minutes"]))
    if scores["openai"] is not None:
        scores["openai"] *= multiplier
        if not math.isfinite(scores["openai"]):
            raise ValueError("posture.openai_anthropic_ratio produces a non-finite allowance rate")
    if five_hour_expired:
        expired["anthropic.five_hour"] = max(0, int((now - parse_ts(five_hour["observed"])).total_seconds()))
        scores["anthropic"] = None
    elif scores["anthropic"] is not None:
        scores["anthropic"] = min(scores["anthropic"], allowance_rate(used5, reset5, win5))
    # A fresh five-hour gate reading must not mask stale weekly data; an
    # expired five-hour reading also forces the stale fallback.
    newest_observed = max(parse_ts(m["observed"]) for m in weekly.values())
    weekly_stale = (now - newest_observed).total_seconds() > 6 * 3600
    is_stale = weekly_stale or bool(expired)
    staleness = {"stale": is_stale, "newest_observed": iso(newest_observed),
                 "age_seconds": max(0, int((now - newest_observed).total_seconds())),
                 "expired": expired}
    if all(gated.values()):
        provider = "none"
        reasons = []
        if gated["openai"]:
            reasons.append("OpenAI weekly usage is at least 100%")
        if not weekly_expired["anthropic"] and weekly["anthropic.seven_day"]["used_percent"] >= 100:
            reasons.append("Anthropic weekly usage is at least 100%")
        if not five_hour_expired and used5 >= 90:
            reasons.append("Anthropic five-hour usage is at least 90%")
        reason = "both providers are gated: " + "; ".join(reasons)
    elif gated["openai"]:
        provider = "anthropic"
        reason = "OpenAI is gated; Anthropic remains available"
    elif gated["anthropic"]:
        provider = "openai"
        reason = "Anthropic is gated; OpenAI remains available"
    elif is_stale:
        # With stale readings, choose the sooner reset rather than imply an allowance estimate.
        resets = {p: meter_time(weekly[n]["resets_at"])
                  for p, n in (("openai", "openai"), ("anthropic", "anthropic.seven_day"))}
        provider = min(resets, key=resets.get)
        stale_sources = [
            f"{p} {(max(0, int((now - parse_ts(weekly[name]['observed'])).total_seconds())) // 3600)}h old"
            for p, name in (("openai", "openai"), ("anthropic", "anthropic.seven_day"))
            if stale[p] and name not in expired]
        source_note = f" ({', '.join(stale_sources)})" if stale_sources else ""
        reason = f"stale meter observation{source_note}; fallback to sooner reset"
    else:
        a, b = scores["openai"], scores["anthropic"]
        close = abs(a - b) <= 0.10 * max(abs(a), abs(b))
        if close:
            resets = {p: meter_time(weekly[n]["resets_at"])
                      for p, n in (("openai", "openai"), ("anthropic", "anthropic.seven_day"))}
            provider = min(resets, key=resets.get)
            reason = f"allowance rates within 10%; {provider} resets sooner"
        else:
            provider = max(scores, key=scores.get)
            reason = f"{provider} has the higher remaining quota allowance rate"
    if expired:
        ages = ", ".join(f"{name} {age // 3600}h old" for name, age in expired.items())
        reason += f"; meter expired without observation ({ages})"
    if weekly_stale and not reason.startswith("stale meter observation"):
        reason += f"; newest weekly meter observation {staleness['age_seconds'] // 3600}h old"
    return {"provider": provider, "scores": scores,
            "used_percent": {"openai": None if weekly_expired["openai"] else weekly["openai"]["used_percent"],
                             "anthropic": None if weekly_expired["anthropic"] else weekly["anthropic.seven_day"]["used_percent"]},
            "resets_at": {"openai": iso(meter_time(weekly["openai"]["resets_at"])),
                          "anthropic": iso(meter_time(weekly["anthropic.seven_day"]["resets_at"]))},
            "stale": stale, "staleness": staleness, "gated": gated, "reason": reason}


def incident_rows(state, now, since, project=None):
    """Open records plus recent closed records; tolerate older state shapes."""
    if not isinstance(state, dict):
        raise ValueError("tripwire incidents state must be an object")
    incidents = state.get("incidents", {})
    if not isinstance(incidents, dict):
        raise ValueError("tripwire incidents state is malformed")
    history = state.get("history", [])
    if not isinstance(history, list):
        raise ValueError("tripwire incident history must be a list")
    combined = list(incidents.items())
    for index, item in enumerate(history):
        if (not isinstance(item, dict) or not isinstance(item.get("key"), str)
                or item.get("phase") != "recovered" or parse_ts(item.get("recovered")) is None):
            raise ValueError(f"tripwire incident history entry {index} is malformed")
        combined.append((item["key"], item))
    out = []
    for key, item in combined:
        if not isinstance(key, str) or not isinstance(item, dict) \
                or item.get("phase") not in ("breach", "recovered"):
            raise ValueError(f"tripwire incident {key!r} is malformed")
        if not isinstance(item.get("since"), str) or parse_ts(item.get("since")) is None:
            raise ValueError(f"tripwire incident {key!r} has invalid since")
        if project and item.get("project") != project:
            continue
        closed = parse_ts(item.get("recovered"))
        if item["phase"] == "recovered" and closed is None:
            raise ValueError(f"tripwire incident {key!r} has invalid recovered time")
        if item["phase"] == "breach" or (closed is not None and since <= closed <= now):
            out.append({**item, "key": key})
    out.sort(key=lambda item: (item.get("since", ""), item["key"]))
    return out


def display_meters(state, cfg, now):
    if "claude_panel" in state:
        import claude_panel
        claude_panel.overlay(state, cfg, now)
    return state["meters"]


def main(argv=None):
    ap = argparse.ArgumentParser(prog="token-usage", description=__doc__.split("\n\n")[0])
    ap.add_argument("--config", help="config file (default: $TOKEN_USAGE_CONFIG or "
                    "$XDG_CONFIG_HOME/token-usage/config.toml)")
    ap.add_argument("--now", help=argparse.SUPPRESS)  # tests: a fixed clock
    sub = ap.add_subparsers(dest="cmd", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true")
    common.add_argument("--no-scan", action="store_true", help="read the store without scanning")
    sub.add_parser("scan", parents=[common])
    s = sub.add_parser("sessions", parents=[common])
    s.add_argument("--window", type=int, default=60, help="minutes (default 60)")
    s.add_argument("--project", help="only this project")
    t = sub.add_parser("totals", parents=[common])
    t.add_argument("--day", help="local date YYYY-MM-DD (default today)")
    t.add_argument("--by", choices=("provider", "project", "model", "session"), default="project")
    m = sub.add_parser("meters", parents=[common],
                       description="Read the published meters. --no-scan also permits an older or missing store.")
    m.add_argument("--check", action="store_true", help="check available source formats and require both weekly meters; quiet days reuse saved readings")
    i = sub.add_parser("incidents", parents=[common])
    i.add_argument("--project", help="only this project")
    i.add_argument("--since", help="include recovered incidents closed since this ISO-8601 time (default 7 days)")
    sub.add_parser("posture", parents=[common])
    p = sub.add_parser("paths", help="print config file and state directory without scanning")
    p.add_argument("--json", action="store_true", required=True, help="print token-usage-paths/1 JSON")
    sub.add_parser("refresh-claude", help="sample the Claude Usage panel once (10 min cooldown)")
    q = sub.add_parser("snapshot", help="print quota-snapshot/1 JSON")
    q.add_argument("--window", type=int, default=60, help="seat window in minutes (default 60)")
    q.add_argument("--panes", action="store_true", help="look up each session's tmux pane")
    q.add_argument("--no-scan", action="store_true", help="read the store without scanning")
    o = sub.add_parser("observe", help="store a quota-observation/1 document")
    o.add_argument("file", nargs="?", help="the document (default stdin)")
    v = sub.add_parser("serve", help="snapshot and observe over a Unix socket")
    v.add_argument("--socket", required=True, help="socket path (mode 0600)")
    v.add_argument("--scan-every", type=float, default=60, help="seconds between scans (0 disables)")
    args = ap.parse_args(argv)

    if args.cmd == "paths":
        return report_paths(args.config)
    now = parse_now(args.now)
    if args.cmd == "refresh-claude":
        import claude_panel
        try:
            if claude_panel.refresh(load_config(args.config)):
                print("Claude usage panel refreshed")
                return 0
            print("Claude usage panel refresh deferred (10 minute cooldown)", file=sys.stderr)
            return 75
        except Exception:  # No subprocess output, raw panel or login detail in diagnostics.
            print("Claude usage panel unavailable", file=sys.stderr)
            return 1
    if args.cmd in ("snapshot", "observe", "serve"):
        # One module object whether this file runs as a script or is imported.
        sys.modules.setdefault("token_usage", sys.modules[__name__])
        here = os.path.dirname(os.path.realpath(__file__))
        if here not in sys.path:
            sys.path.insert(0, here)
        import quota_service
        return quota_service.main(args, now)
    try:
        cfg = load_config(args.config)
        # A freezable worker polling its budget must never become the store writer.
        read_only = args.no_scan or (args.cmd == "meters" and not args.check)
        stats = None if read_only else scan(cfg, now)
        if args.cmd == "scan":
            stats = stats or {}
            emit_out(args, stats, " ".join(f"{k}={v}" for k, v in sorted(stats.items())))
        elif args.cmd == "sessions":
            if args.window <= 0:
                raise SystemExit("token-usage: --window must be positive")
            rows = sessions(cfg, now, args.window)
            if args.project:
                rows = [r for r in rows if r["project"] == args.project]
            emit_out(args, rows, table(rows, SESSION_COLS))
        elif args.cmd == "totals":
            day = datetime.strptime(args.day, "%Y-%m-%d").date() if args.day else now.astimezone().date()
            lo, hi = local_day_bounds(day)
            if lo < now - timedelta(days=int(cfg["scan"]["retain_days"])):
                print(f"token-usage: {day} is past retain_days; totals may be partial", file=sys.stderr)
            rows = totals(cfg, lo, min(hi, now), args.by)
            emit_out(args, {"day": day.isoformat(), "by": args.by, "rows": rows},
                     f"{day.isoformat()} (local)\n" + table(rows, total_cols(args.by)))
        elif args.cmd == "meters":
            state_path = Store(cfg).state_path
            saved = load_state(state_path)
            if not args.no_scan and not args.check:
                last = last_scan(saved, state_path)
                read_at = now if args.now else datetime.now(timezone.utc)
                if last is None or not 0 <= (read_at - last).total_seconds() <= 20 * 60:
                    when = iso(last) if last is not None else "unknown"
                    print(f"token-usage: last completed scan: {when}; run token-usage scan "
                          "from the collector or use meters --no-scan for cached data", file=sys.stderr)
                    return 75
            display_meters(saved, cfg, now)
            meters = export_meters(saved, cfg)
            if args.check:
                errors = dict(saved.get("meter_errors", {}))
                errors.update((stats or {}).get("meter_errors", {}))
                for provider, reason in sorted(errors.items()):
                    print(f"token-usage: meters check: {provider}: {reason}", file=sys.stderr)
                    return 1
                try:
                    checked_weekly_meters(meters)
                except ValueError as error:
                    print(f"token-usage: meters check: {error}", file=sys.stderr)
                    return 1
            emit_out(args, meters, "\n".join(
                f"{k}: {v['used_percent']:.1f}% used (window {v['window_minutes']} min, "
                f"observed {v['observed']})" +
                (f" resets {iso(meter_time(v['resets_at']))} (Claude usage panel)"
                 if v.get("source") == "claude usage panel" else "")
                for k, v in sorted(meters.items())) or "(no meters)")
        elif args.cmd == "posture":
            meters = display_meters(load_state(Store(cfg).state_path), cfg, now)
            posture = quota_posture(meters, cfg, now)
            def metric(value, places):
                return "null" if value is None else f"{value:.{places}f}"
            emit_out(args, posture,
                     f"preferred={posture['provider']}; "
                     f"OpenAI={metric(posture['used_percent']['openai'], 1)}% score={metric(posture['scores']['openai'], 3)} "
                     f"reset={posture['resets_at']['openai']}; Anthropic="
                     f"{metric(posture['used_percent']['anthropic'], 1)}% score={metric(posture['scores']['anthropic'], 3)} "
                     f"reset={posture['resets_at']['anthropic']}; staleness={posture['staleness']}; "
                     f"reason={posture['reason']}")
        elif args.cmd == "incidents":
            since = parse_now(args.since) if args.since else now - timedelta(days=7)
            path = os.path.join(Store(cfg).dir, "tripwire.json")
            try:
                with open(path, encoding="utf-8") as stream:
                    tripwire_state = json.load(stream)
            except FileNotFoundError:
                tripwire_state = {"incidents": {}}
            rows = incident_rows(tripwire_state, now, since, args.project)
            emit_out(args, rows, "\n".join(
                f"{r['key']} {r['phase']} since={r.get('since', '?')} "
                f"project={r.get('project', '?')} {r.get('detail', '')}" for r in rows) or "(no incidents)")
    except ValueError as error:
        print(f"token-usage: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

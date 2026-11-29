#!/usr/bin/env python3
"""The quota service: token-usage's store as quota-snapshot/1 and quota-observation/1.

  token-usage snapshot [--window M] [--panes] [--no-scan]
  token-usage observe [FILE]
  token-usage serve --socket PATH [--scan-every S]

The contracts are in quota_contract.py, a byte-identical copy of the m5
repository's desktop/quotawatch/contract.py (spec: docs/specs/quota-service.md
there). Counts only, like the store: a seat carries a session id, model,
project and worktree directory name, never the working directory.

This module imports token_usage; token_usage imports it only lazily, from
main(), for these three commands. tripwire and calibrate are imported lazily
too, so a broken optional part cannot stop a snapshot.
"""
import fcntl
import hashlib
import http.server
import json
import os
import re
import socket
import socketserver
import stat
import sys
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import quota_contract as contract
import token_usage as tu

LIVE = timedelta(minutes=10)
BODY_LIMIT = 64 << 10
# The agy reader is a native reader and lives beside the others in
# token_usage (scan calls it; importing this module from there would be a
# cycle). Re-exported here as part of the service's surface.
note_agy_meter = tu.note_agy_meter

# Free text that reaches a snapshot is either a count, a label from this
# file, or one of these fixed reasons. Exception messages are never
# forwarded: tu.load_state and friends put the state file's path in theirs.
R_STATE = "state file unreadable"
R_SCOPES = "meter account scope configuration invalid"
R_NO_CALIBRATION = "no calibration history"
R_CALIBRATION = "calibration history unreadable"
R_BURN = "burn calculation failed"
R_POSTURE = "posture unavailable"
R_POSTURE_SHAPE = "posture failed validation"
R_TRIPWIRE_IO = "tripwire state unreadable"
R_TRIPWIRE_BAD = "tripwire state malformed"
R_TURNS = "turn store unreadable"
R_SOURCE = "meter source error"
R_STORE_IO = "store unreadable or unwritable; retry later"
R_POSTURE_INPUT = "a reading posture depends on failed the snapshot's checks"

# Saved diagnostics are passed through only when they are one of token_usage's
# own fixed phrases; anything else in state.json is replaced, never forwarded.
METER_ERROR_REASONS = frozenset((
    "malformed Codex rate_limits JSON",
    "invalid Codex rate_limits event timestamp",
    "invalid Codex weekly rate_limits.primary",
    "malformed Codex rate_limits object",
    "cannot read Codex rollout meter source",
    "cannot read Claude statusline source directory",
    "cannot inspect a Claude statusline source file",
    "malformed newest Claude statusline JSON",
    "invalid newest Claude weekly rate_limits.seven_day",
    "invalid newest Claude five-hour rate_limits.five_hour",
    "invalid fallback Claude weekly rate_limits.seven_day",
    "invalid fallback Claude five-hour rate_limits.five_hour",
))
METER_ERROR_PROVIDERS = ("openai", "anthropic")
# quota_posture's ValueError messages, which name only fixed meter ids and
# settings. Any other text becomes R_POSTURE.
POSTURE_REASON = re.compile(
    r"(?:(?:openai|anthropic\.seven_day) weekly quota meter (?:unavailable|has invalid "
    r"(?:used_percent|window_minutes|observed time|resets_at))"
    r"|anthropic\.five_hour quota meter (?:unavailable|is invalid|has invalid resets_at)"
    r"|posture\.openai_anthropic_ratio (?:must be a positive finite number"
    r"|produces a non-finite allowance rate))\Z")
# The meters quota_posture reads: if the snapshot skips one, posture is null.
POSTURE_INPUTS = ("anthropic.five_hour", "anthropic.seven_day", "openai")
# A meter's source label comes from this service's own vocabulary: the
# native readers' strings and the observers it knows by name are emitted as
# they are; any other observation source becomes SOURCE_OBSERVATION and any
# other saved text SOURCE_UNKNOWN. A source id is chosen by the observer, so
# even a well-formed one is not echoed.
NATIVE_SOURCES = frozenset((
    "codex token_count.rate_limits.primary", "codex token_count.rate_limits.secondary",
    "claude statusline rate_limits", "agy cli.log quota error",
))
KNOWN_OBSERVERS = frozenset(("linux-scrape.claude", "linux-scrape.codex"))
SOURCE_OBSERVATION = "observation"
SOURCE_UNKNOWN = "unknown source"
MAX_WINDOW_MINUTES = 10080  # seats are measured over at most a week
AF_UNIX_PATH_MAX = 107      # sun_path is 108 bytes including the terminating NUL


def source_label(source):
    if not isinstance(source, str):
        return SOURCE_UNKNOWN  # a list or object in saved state: never a set lookup
    if source in NATIVE_SOURCES or source in KNOWN_OBSERVERS:
        return source
    if contract.SOURCE_ID.match(source):
        return SOURCE_OBSERVATION
    return SOURCE_UNKNOWN


def utc_iso(dt):
    return tu.iso(dt)


def put_error(errors, key, reason):
    """errors[key] = reason, made to fit the contract's ERROR_KEY and REASON."""
    if not contract.ERROR_KEY.match(key):
        part, _, detail = key.partition(".")
        detail = re.sub(r"[^a-z0-9_.-]", "_", detail.lower())[:64]
        key = part if part in contract.ERROR_PARTS else "store"
        if detail:
            key += "." + detail
    if not isinstance(reason, str) or not contract.REASON.match(reason):
        reason = "failed"
    errors[key] = reason


def clean_name(value, empty="?"):
    """A project, worktree or model label (spec: "Names the producer has to
    change"). Each '/', '\\', '~', U+0000-U+001F, U+007F and lone surrogate
    (an undecodable directory byte arrives as U+DC80-U+DCFF) becomes '_'.
    If that changed the name, or the result is over 64 characters, the label
    is the result's first 55 characters, '~', and the first 8 hex digits of
    the SHA-256 of the original name (UTF-8 with surrogateescape, which is the
    bytes on disk for an undecodable directory name), so distinct names stay
    distinct and '~' appears only before that hash. Anything else is emitted
    as it is; an empty name becomes `empty`."""
    if not isinstance(value, str) or not value:
        return empty
    result = re.sub("[/\\\\~\x00-\x1f\x7f\ud800-\udfff]", "_", value)
    if result == value and len(result) <= 64:
        return result
    try:
        raw = value.encode("utf-8", "surrogateescape")
    except UnicodeError:  # a surrogate outside U+DC80-U+DCFF: JSON, not a filesystem
        raw = value.encode("utf-8", "surrogatepass")
    return result[:55] + "~" + hashlib.sha256(raw).hexdigest()[:8]


def label(meter_id, window_minutes):
    if meter_id == "anthropic.five_hour":
        text = "Claude 5h"
    elif meter_id == "anthropic.seven_day":
        text = "Claude wk"
    elif meter_id.startswith("anthropic.seven_day.model."):
        text = "Claude wk " + meter_id[len("anthropic.seven_day.model."):].capitalize()
    elif meter_id in ("openai", "openai.secondary"):
        named = {10080: "Codex wk", 300: "Codex 5h"}
        text = named.get(window_minutes) if isinstance(window_minutes, int) \
            and not isinstance(window_minutes, bool) else None
        text = text or ("Codex" if meter_id == "openai" else "Codex 2")
    elif meter_id == "google.third_party":
        text = "Agy 3p"
    else:
        text = meter_id
    return text.replace(":", " ")[:15]


def _fits(**parts):
    """True when these parts, in an otherwise empty snapshot, pass the strict contract."""
    doc = {"schema": contract.SNAPSHOT, "generated_at": parts.pop("generated_at"), "host": "h",
           "window_minutes": 60, "store": {"scanned": False, "age_seconds": None},
           "meters": [], "posture": None, "seats": [], "projects": [], "incidents": [], "errors": {}}
    doc.update(parts)
    try:
        contract.validate_snapshot(doc, strict=True)
        return True
    except ValueError:
        return False


def _window_ok(value):
    return value is None or (isinstance(value, int) and not isinstance(value, bool) and value > 0)


def meter_problem(meter_id, saved, now):
    """Why a saved reading cannot be emitted as the contract requires, or None."""
    if not contract.meter_id_ok(meter_id):
        return "unknown or malformed meter id"
    if not isinstance(saved, dict):
        return "unusable stored reading"
    used, window = saved.get("used_percent"), saved.get("window_minutes")
    observed = tu.parse_ts(saved.get("observed"))
    raw_reset = saved.get("resets_at")
    resets = tu.meter_time(raw_reset) if raw_reset is not None else None
    if not tu.finite_number(used) or not 0 <= used <= 100:
        return "invalid used_percent"
    if not _window_ok(window) or (window is not None and window >= 10 ** 12):
        return "invalid window_minutes"  # the contract's integer range
    fixed = contract.fixed_window(meter_id)
    if meter_id == "openai.secondary" and window == 10080:
        return "weekly Codex window stored as openai.secondary"
    if fixed is not None and window != fixed:
        # e.g. a Codex primary that is the 5-hour window: the native reader
        # names readings by position, the contract by window length.
        return f"window is not the id's {fixed} minutes"
    if observed is None:
        return "invalid observed time"
    if (observed - now).total_seconds() > contract.MAX_FUTURE_SECONDS:
        return "observed after the service clock"
    if raw_reset is not None and resets is None:
        return "invalid resets_at"
    if resets is not None:
        # Durations as numbers: a long declared window is the contract's to
        # allow, and must not overflow date arithmetic.
        ahead = (resets - observed).total_seconds()
        if ahead <= 0:
            return "reset not after the observation"
        span = fixed or window
        if span and ahead > span * 60 + contract.MAX_FUTURE_SECONDS:
            return "reset more than one window after the observation"
        if ahead > contract.MAX_RESET_DAYS * 86400:
            return f"reset more than {contract.MAX_RESET_DAYS} days after the observation"
    return None


def meter_error_key(meter_id):
    """meters.<id> for a contract id; a malformed id never becomes key text."""
    return f"meters.{meter_id}" if contract.meter_id_ok(meter_id) else "meters.malformed"


def build_meter(meter_id, saved, now, samples, errors):
    """One contract Meter from a saved reading, or None (named in errors)."""
    try:
        problem = meter_problem(meter_id, saved, now)
    except (OverflowError, ValueError, TypeError):
        problem = "unusable stored reading"
    if problem:
        put_error(errors, meter_error_key(meter_id),
                  "unknown or malformed meter id" if not contract.meter_id_ok(meter_id) else problem)
        return None
    used, window = saved["used_percent"], saved.get("window_minutes")
    observed = tu.parse_ts(saved["observed"])
    resets = tu.meter_time(saved["resets_at"]) if saved.get("resets_at") is not None else None
    expired = resets is not None and resets <= now
    allowance = seconds = burn = exhausts = None
    if not expired:
        if resets is not None:
            left = (resets - now).total_seconds()
            seconds = int(left)
            allowance = round(contract.allowance(used, left, window), 3)
        if samples:
            try:
                import calibrate  # the measured burn only; the verdict is the contract's
                measured = calibrate.burn(samples, meter_id, now) or {}
                rate = measured.get("percent_per_hour")
                # Only a burn measured in this reading's own reset window.
                same_window = (measured.get("resets_at") is not None and resets is not None
                               and tu.meter_time(measured["resets_at"]) == resets)
                burn = rate if tu.finite_number(rate) and same_window else None
            except Exception:  # noqa: BLE001 -- burn is optional; the reading still stands
                put_error(errors, "meters.burn", R_BURN)
        exhausts = contract.exhausts(used, burn, observed, resets)
    meter = {
        "id": meter_id, "provider": meter_id.split(".")[0], "label": label(meter_id, window),
        "window_minutes": window,
        "used_percent": None if expired else float(used),
        "resets_at": utc_iso(resets) if resets is not None else None,
        "observed_at": utc_iso(observed),
        "age_seconds": int((now - observed).total_seconds()),
        "expired": expired, "seconds_to_reset": seconds,
        "allowance_pct_per_hour": allowance,
        "burn_pct_per_hour": burn, "exhausts_before_reset": exhausts,
        "source": source_label(saved.get("source")),
    }
    if not _fits(generated_at=utc_iso(now), meters=[meter]):
        put_error(errors, f"meters.{meter_id}", "reading failed validation")
        return None
    return meter


def calibration_samples(cfg, errors):
    """The calibration rows, or None (named in errors) when there are none."""
    try:
        import calibrate
        samples = calibrate.read_samples(cfg)
    except Exception:  # noqa: BLE001
        put_error(errors, "meters.burn", R_CALIBRATION)
        return None
    if not samples:
        put_error(errors, "meters.burn", R_NO_CALIBRATION)
    return samples


def tripwire_rows(cfg, now, errors):
    """tu.incident_rows over tripwire.json: open ones and those recovered in 24 h."""
    path = os.path.join(tu.Store(cfg).dir, "tripwire.json")
    try:
        with open(path, encoding="utf-8") as stream:
            state = json.load(stream)
        return tu.incident_rows(state, now, now - timedelta(hours=24))
    except FileNotFoundError:
        return []
    except OSError:
        put_error(errors, "incidents", R_TRIPWIRE_IO)
    except (ValueError, TypeError, AttributeError):
        put_error(errors, "incidents", R_TRIPWIRE_BAD)
    return []


def contract_incident(row, now):
    """One contract Incident; None for a condition the contract does not know;
    DROPPED for a row whose key is not `<session>|<condition>` of a usable
    session (counted in errors["incidents.dropped"])."""
    key = row["key"]
    session, _, condition = key.rpartition("|")
    if condition not in contract.CONDITIONS:
        return None
    if (row.get("session") != session or not isinstance(session, str)
            or not contract.SESSION.match(session)):
        return DROPPED
    detail = row.get("detail") if isinstance(row.get("detail"), str) else None
    if detail is not None:
        # broad: "broad searches/60m N>M, mostly TOOL of ROOT"; ROOT is a path.
        detail = detail.split(", mostly", 1)[0]
        if not contract.DETAILS[condition].match(detail):
            detail = None
    recovered = tu.parse_ts(row.get("recovered")) if row["phase"] == "recovered" else None
    if row["phase"] == "recovered" and recovered is None:
        return None
    pane = row.get("pane")
    project, model = row.get("project"), row.get("model")
    incident = {
        "key": key, "condition": condition, "phase": row["phase"],
        "since": utc_iso(tu.parse_ts(row["since"])),
        "recovered": utc_iso(recovered) if recovered is not None else None,
        "session": session,
        "project": clean_name(project) if isinstance(project, str) else None,
        "model": clean_name(model) if isinstance(model, str) else None,
        "pane": pane if isinstance(pane, str) and contract.PANE.match(pane) else None,
        "detail": detail,
    }
    return incident if _fits(generated_at=utc_iso(now), incidents=[incident]) else DROPPED


DROPPED = object()


def build_incidents(cfg, now, errors):
    """Contract incidents, one per key: a key both in history and open again
    keeps its newest record."""
    by_key, dropped = {}, 0
    for row in tripwire_rows(cfg, now, errors):
        inc = contract_incident(row, now)
        if inc is DROPPED:
            dropped += 1
        elif inc is not None:
            old = by_key.get(inc["key"])
            if old is None or (inc["since"], inc["phase"] == "breach") > (old["since"], old["phase"] == "breach"):
                by_key[inc["key"]] = inc
    if dropped:
        put_error(errors, "incidents.dropped", f"{dropped} incidents without a usable session key")
    return sorted(by_key.values(), key=lambda i: (i["since"], i["key"]))


def worktree_of(cwd):
    if not isinstance(cwd, str) or not cwd:
        return ""
    return clean_name(os.path.basename(os.path.normpath(cwd)), empty="")


def build_seats(cfg, now, window_min, panes, incidents, errors):
    rows = tu.sessions(cfg, now, window_min)
    dropped = 0
    kept = []
    def counts_ok(r):
        return all(isinstance(r.get(k), int) and not isinstance(r.get(k), bool) and r[k] >= 0
                   for k in ("turns", "cached", "uncached", "output", "avg_context"))
    for r in rows:
        if (isinstance(r["session"], str) and contract.SESSION.match(r["session"])
                and r["provider"] in contract.PROVIDERS and counts_ok(r)):
            kept.append(r)
        else:
            dropped += 1
    scale = 60.0 / window_min
    open_by_session = defaultdict(list)
    for inc in incidents:
        if inc["phase"] == "breach" and inc["session"] is not None:
            open_by_session[inc["session"]].append(inc)
    seats = []
    for r in kept:
        pane = (panes or {}).get(r["session"])
        if not (isinstance(pane, str) and contract.PANE.match(pane)):
            pane = next((i["pane"] for i in open_by_session[r["session"]] if i["pane"]), None)
        last = tu.parse_ts(r["last"])
        seats.append({
            "session": r["session"], "provider": r["provider"], "model": clean_name(r["model"]),
            "project": clean_name(r["project"]), "worktree": worktree_of(r.get("cwd")), "pane": pane,
            "live": last is not None and now - last <= LIVE,
            "first": utc_iso(tu.parse_ts(r["first"])), "last": utc_iso(last),
            "turns_per_hour": r["turns_per_hour"],
            "cached_per_hour": r["cached_per_hour"],
            "uncached_per_hour": round(r["uncached"] * scale),
            "output_per_hour": round(r["output"] * scale),
            "avg_context": r["avg_context"],
            "cached_share": 0,  # set below, from the seats that are shown
            "incidents": sorted({i["condition"] for i in open_by_session[r["session"]]}),
            "_turns": r["turns"], "_cached": r["cached"], "_uncached": r["uncached"],
            "_output": r["output"], "_project": r["project"],
        })
    # Each seat is checked on its own, so one bad seat cannot sink the snapshot.
    fitted = []
    for seat in seats:
        public = {k: v for k, v in seat.items() if not k.startswith("_")}
        if _fits(generated_at=utc_iso(now), seats=[public]):
            fitted.append(seat)
        else:
            dropped += 1
    seats = fitted
    if dropped:
        put_error(errors, "seats.dropped", f"{dropped} seats failed validation")
    # Shares are of the cached tokens of the seats shown, never of dropped rows.
    provider_cached = defaultdict(int)
    for seat in seats:
        provider_cached[seat["provider"]] += seat["_cached"]
    for seat in seats:
        total = provider_cached[seat["provider"]]
        seat["cached_share"] = round(seat["_cached"] / total, 4) if total else 0
    projects = {}
    for s in seats:
        # Grouped by the original name; the label follows from it.
        p = projects.setdefault((s["_project"], s["provider"]), {
            "project": s["project"], "provider": s["provider"], "seats": 0, "live_seats": 0,
            "_turns": 0, "_cached": 0, "_uncached": 0, "_output": 0})
        p["seats"] += 1
        p["live_seats"] += s["live"]
        for k in ("_turns", "_cached", "_uncached", "_output"):
            p[k] += s[k]
    out_projects = []
    for p in projects.values():
        total = provider_cached[p["provider"]]
        out_projects.append({
            "project": p["project"], "provider": p["provider"], "seats": p["seats"],
            "live_seats": p["live_seats"],
            "turns_per_hour": round(p["_turns"] * scale, 1),
            "cached_per_hour": round(p["_cached"] * scale),
            "uncached_per_hour": round(p["_uncached"] * scale),
            "output_per_hour": round(p["_output"] * scale),
            "cached_share": round(p["_cached"] / total, 4) if total else 0,
            "_cached": p["_cached"],
        })
    out_projects.sort(key=lambda p: (-p["_cached"], p["project"], p["provider"]))
    good = [p for p in out_projects if _fits(generated_at=utc_iso(now), projects=[
        {k: v for k, v in p.items() if not k.startswith("_")}])]
    if len(good) != len(out_projects):
        put_error(errors, "projects.dropped", f"{len(out_projects) - len(good)} projects failed validation")
    out_projects = good
    for item in seats + out_projects:
        for k in [k for k in item if k.startswith("_")]:
            del item[k]
    return seats, out_projects


def host_name():
    name = re.sub(r"[^A-Za-z0-9._-]", "_", socket.gethostname().split(".")[0])[:64]
    return name if re.match(r"[A-Za-z0-9]", name) else "localhost"


def last_scan(state, state_path):
    """When the last scan completed: state["last_scan"], or for a store written
    before that key existed, the state file's mtime. None if neither is known."""
    if "last_scan" in state:
        return tu.parse_ts(state["last_scan"])
    try:
        return datetime.fromtimestamp(os.stat(state_path).st_mtime, timezone.utc)
    except (OSError, OverflowError, ValueError):
        return None


def build_posture(state, cfg, now, errors, skipped=()):
    """quota_posture over the saved readings, or null with a fixed reason.

    Posture is null when the snapshot itself skipped a reading posture reads
    (POSTURE_INPUTS), so it never rests on a reading the snapshot declined to
    show."""
    if any(meter_id in skipped for meter_id in POSTURE_INPUTS):
        put_error(errors, "posture", R_POSTURE_INPUT)
        return None
    try:
        posture = tu.quota_posture(state["meters"], cfg, now)
    except ValueError as error:
        text = str(error)
        put_error(errors, "posture", text if POSTURE_REASON.match(text) else R_POSTURE)
        return None
    except Exception:  # noqa: BLE001 -- a malformed saved meter must not stop the snapshot
        put_error(errors, "posture", R_POSTURE)
        return None
    if not _fits(generated_at=utc_iso(now), posture=posture):
        put_error(errors, "posture", R_POSTURE_SHAPE)
        return None
    return posture


def build_snapshot(cfg, now, window_min=60, panes=None, scanned=True, errors=None):
    """A quota-snapshot/1 dict that passes the strict (producer) contract.
    Takes no lock: state is replaced atomically and turn files are append-only.
    Failed parts are empty or null and named in errors with a fixed reason."""
    if (isinstance(window_min, bool) or not isinstance(window_min, int)
            or not 0 < window_min <= MAX_WINDOW_MINUTES):
        raise ValueError(f"window must be 1 to {MAX_WINDOW_MINUTES} minutes")
    now = now.astimezone(timezone.utc).replace(microsecond=now.microsecond // 1000 * 1000)
    out_errors = {}
    for key, reason in (errors or {}).items():
        put_error(out_errors, key, reason)
    errors = out_errors
    store = tu.Store(cfg)
    state = None
    try:
        state = tu.load_state(store.state_path)
    except (OSError, ValueError):
        put_error(errors, "meters", R_STATE)
        put_error(errors, "posture", R_STATE)
    age = None
    if state is not None:
        last = last_scan(state, store.state_path)
        if last is not None:
            age = max(0, int((now - last).total_seconds()))
    meters = []
    posture = None
    if state is not None:
        saved_errors = state.get("meter_errors", {})
        if not isinstance(saved_errors, dict):
            put_error(errors, "meters.sources", R_SOURCE)
            saved_errors = {}
        for provider, reason in saved_errors.items():
            if isinstance(provider, str) and provider in METER_ERROR_PROVIDERS:
                known = isinstance(reason, str) and reason in METER_ERROR_REASONS
                put_error(errors, f"meters.{provider}", reason if known else R_SOURCE)
            else:
                put_error(errors, "meters.sources", R_SOURCE)  # a saved error for no known reader
        samples = calibration_samples(cfg, errors)
        # Ids beyond the legacy four live in quota_meters (token_usage keeps
        # them out of the legacy `meters` output). Both tables go through the
        # same account-scope export; legacy ids win a clash.
        extra = state.get("quota_meters", {})
        if not isinstance(extra, dict):
            extra = {}
            put_error(errors, "meters.quota_meters", "stored quota meters malformed")
        try:
            exported = tu.export_meters(state, cfg)
            exported_extra = tu.export_meters(
                {"meters": extra, "meter_bindings": state.get("meter_bindings", {})}, cfg)
            scopes = tu.account_scopes(cfg)
        except ValueError:
            exported = exported_extra = {}
            scopes = {}
            put_error(errors, "meters", R_SCOPES)
        readings = {k: v for k, v in exported_extra.items() if k not in exported}
        readings.update(exported)
        skipped = set()
        for meter_id in sorted(readings, key=str):
            reading = readings[meter_id]
            provider = meter_id.split(".", 1)[0] if isinstance(meter_id, str) else None
            if (scopes.get(provider) and isinstance(reading, dict)
                    and reading.get("account_scope") is None):
                # A configured account scope, and this reading was not
                # observed under it (before the binding, or another account).
                put_error(errors, meter_error_key(meter_id), "reading not from the configured account")
                skipped.add(meter_id)
                continue
            m = build_meter(meter_id, reading, now, samples, errors)
            if m is None:
                skipped.add(meter_id)
            else:
                meters.append(m)
        posture = build_posture(state, cfg, now, errors, skipped)
    incidents = build_incidents(cfg, now, errors)
    try:
        seats, projects = build_seats(cfg, now, window_min, panes, incidents, errors)
    except (OSError, ValueError):
        seats, projects = [], []
        put_error(errors, "seats", R_TURNS)
        put_error(errors, "projects", R_TURNS)
    doc = {
        "schema": contract.SNAPSHOT, "generated_at": utc_iso(now), "host": host_name(),
        "window_minutes": window_min, "store": {"scanned": bool(scanned), "age_seconds": age},
        "meters": meters, "posture": posture, "seats": seats, "projects": projects,
        "incidents": incidents, "errors": errors,
    }
    return contract.validate_snapshot(doc, strict=True)


# ---------------------------------------------------------------- observe

class StoreBusy(Exception):
    """The store could not take the observation now: retry later (CLI exit 75, HTTP 503)."""


EX_TEMPFAIL = 75  # sysexits.h: try again later
LOCK_BUSY = "store lock busy: another scan or observation holds the token-usage store lock; retry later"


def observe(cfg, doc, now, lock_timeout=120):
    """Validate and store a quota-observation/1.

    Raises ValueError for a rejected document (do not retry it unchanged) and
    StoreBusy when the store lock, state or disk cannot take it now (retry
    later); otherwise returns {"accepted": [...], "ignored": [...]}, where
    ignored ids had a stored reading at least as new.

    The stored observation time is clamped to this service's clock, so an
    observer whose clock runs ahead cannot hold a meter against newer native
    readings; each reading is checked again as it will be stored (clamped), so
    nothing is saved that a snapshot would then have to skip. Readings are
    compared as instants. Legacy ids go to state["meters"], every other id to
    state["quota_meters"], which the legacy `meters` output never shows.
    """
    contract.validate_observation(doc, now)  # every rejection rule is the contract's
    # The instant as it will be persisted (milliseconds), so a repost that
    # differs below that precision compares equal and is ignored.
    stamp = tu.iso(min(contract.parse_time(doc["observed_at"]), now))
    observed = tu.parse_ts(stamp)
    staged = []
    for i, m in enumerate(doc["meters"]):
        # Null means "the defined value" for an id that fixes its window.
        window = m["window_minutes"] if m["window_minutes"] is not None else contract.fixed_window(m["id"])
        resets = contract.parse_time(m["resets_at"]) if m["resets_at"] is not None else None
        reading = {"used_percent": m["used_percent"], "window_minutes": window,
                   "resets_at": tu.iso(resets) if resets is not None else None}
        problem = meter_problem(m["id"], dict(reading, observed=stamp, source=doc["source"]), now)
        if problem:
            raise ValueError(f"$.meters[{i}]: not storable once observed_at is clamped "
                             f"to the service clock ({problem})")
        staged.append((m["id"], reading))
    store = tu.Store(cfg)
    try:
        lock = store.lock(timeout=lock_timeout)
    except SystemExit:
        raise StoreBusy(LOCK_BUSY) from None
    except OSError:
        raise StoreBusy(R_STORE_IO) from None
    try:
        fresh = not os.path.exists(store.state_path)
        try:
            state = tu.load_state(store.state_path)
        except (OSError, ValueError):
            raise StoreBusy(R_STATE) from None  # its message names the file
        if fresh:
            state["last_scan"] = None  # a store an observation created has never been scanned
        elif "last_scan" not in state:
            # An older store dates its last scan by the file's mtime, which
            # this write would move: pin that time before writing.
            prior = last_scan(state, store.state_path)
            if prior is not None:
                state["last_scan"] = tu.iso(prior)
        tu.update_meter_bindings(state, cfg, now)
        quota = state.get("quota_meters")
        if not isinstance(quota, dict):
            quota = state["quota_meters"] = {}
        accepted, ignored = [], []
        # Stored as its label, never the observer's own string: a source id is
        # chosen by the caller and could carry anything SOURCE_ID admits.
        stored_source = source_label(doc["source"])
        for mid, reading in staged:
            table = state["meters"] if mid in tu.LEGACY_METERS else quota
            old = table.get(mid)
            old_at = tu.parse_ts(old.get("observed")) if isinstance(old, dict) else None
            if old_at is not None and old_at >= observed:
                ignored.append(mid)
                continue
            table.pop(mid, None)  # unusable or older: note_meter's string order is not used
            if table is quota:
                tu.note_quota_meter(state, mid, observed, reading, stored_source, scope_now=now)
            else:
                tu.note_meter(state, mid, observed, reading, stored_source, scope_now=now)
            accepted.append(mid)
        if accepted:
            try:
                tu.atomic_write(store.state_path, state)
            except OSError:
                raise StoreBusy(R_STORE_IO) from None
        return {"accepted": accepted, "ignored": ignored}
    finally:
        os.close(lock)


# ---------------------------------------------------------------- serve

ASCII_INT = re.compile(r"[0-9]{1,9}\Z")


class _Handler(http.server.BaseHTTPRequestHandler):
    server_version = "token-usage-quota/1"
    timeout = 10  # a client that stalls mid-request does not hold a thread forever

    def address_string(self):
        return "unix"  # AF_UNIX peers have no address

    def log_message(self, fmt, *args):
        pass  # one line per frontend poll would drown the scan errors

    def _send(self, code, obj):
        body = (json.dumps(obj, sort_keys=True, indent=1) + "\n").encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _guarded(self, handler):
        """Every request gets a status line, whatever goes wrong inside."""
        try:
            handler()
        except Exception:  # noqa: BLE001
            try:
                self._send(500, {"error": "internal error"})
            except OSError:
                pass

    def do_GET(self):
        self._guarded(self._get)

    def do_POST(self):
        self._guarded(self._post)

    def _get(self):
        path, _, query = self.path.partition("?")
        if path != "/v1/snapshot":
            return self._send(404, {"error": "not found"})
        window = 60
        for part in filter(None, query.split("&")):
            name, _, value = part.partition("=")
            if name == "window":
                if not ASCII_INT.match(value) or not 0 < int(value) <= MAX_WINDOW_MINUTES:
                    return self._send(400, {"error": f"window must be 1 to {MAX_WINDOW_MINUTES} minutes"})
                window = int(value)
        srv = self.server
        try:
            doc = build_snapshot(srv.cfg, datetime.now(timezone.utc), window, scanned=srv.scan_every > 0)
        except ValueError:
            return self._send(500, {"error": "snapshot could not be built"})
        self._send(200, doc)

    def _post(self):
        if self.path != "/v1/observations":
            return self._send(404, {"error": "not found"})
        if self.headers.get_all("Transfer-Encoding"):
            self.close_connection = True
            return self._send(400, {"error": "transfer encodings are not supported; send Content-Length"})
        lengths = self.headers.get_all("Content-Length") or []
        if len(lengths) > 1:
            self.close_connection = True
            return self._send(400, {"error": "more than one Content-Length"})
        length = lengths[0] if lengths else None
        if length is None or not ASCII_INT.match(length):
            return self._send(411, {"error": "Content-Length required"})
        if int(length) > BODY_LIMIT:
            self.close_connection = True
            return self._send(413, {"error": f"body over {BODY_LIMIT} bytes"})
        raw = self.rfile.read(int(length))
        if len(raw) != int(length):
            self.close_connection = True
            return self._send(400, {"error": "incomplete body"})
        try:
            doc = json.loads(raw)
        except (ValueError, RecursionError):
            return self._send(400, {"error": "body is not a JSON document the service can read"})
        try:
            result = observe(self.server.cfg, doc, datetime.now(timezone.utc))
        except ValueError as error:  # the contract's reason
            return self._send(400, {"error": str(error)})
        except StoreBusy as error:
            return self._send(503, {"error": str(error)})
        self._send(200, result)

    def _not_found(self):
        self._send(404, {"error": "not found"})

    do_PUT = do_DELETE = do_PATCH = _not_found


CLAIM_WAIT = 10  # seconds a start waits for another start's claim of the same path


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """Bound by make_server inside a checked private directory, through its
    descriptor: stop, dir_fd, name and inode exist before anything can fail,
    so server_close can always run."""
    daemon_threads = True

    def server_close(self):
        stop = getattr(self, "stop", None)
        if stop is not None:
            stop.set()
        dir_fd = getattr(self, "dir_fd", None)
        try:
            if dir_fd is not None and getattr(self, "inode", None) is not None:
                # Under the claim lock and with the listener still open, so the
                # inode cannot be freed and reused by another start's socket
                # between the check and the unlink.
                with _claim_lock(dir_fd, self.name):
                    try:
                        st = os.stat(self.name, dir_fd=dir_fd, follow_symlinks=False)
                        if st.st_ino == self.inode:  # still ours: never another start's socket
                            os.unlink(self.name, dir_fd=dir_fd)
                    except OSError:
                        pass
                    super().server_close()
            else:
                super().server_close()
        except (OSError, RuntimeError):
            super().server_close()
        finally:
            if dir_fd is not None:
                os.close(dir_fd)
                self.dir_fd = None


def _ancestors(path):
    """Every proper prefix of an absolute path, from / down."""
    out, head = [], os.path.dirname(path)
    while True:
        out.append(head)
        if head == os.path.dirname(head):
            break
        head = os.path.dirname(head)
    return list(reversed(out))


def _check_ancestors(parent):
    """Refuse a socket directory below an ancestor another account controls.

    Each existing ancestor of the directory, as written and as resolved
    (realpath), must be owned by root or by this user, and must not be
    writable by group or others unless it has the sticky bit (as /tmp does:
    others can add entries there but not rename ours). Symlinked ancestors
    are checked by owner, and their targets through the resolved path. The
    supported location is $XDG_RUNTIME_DIR, whose ancestors (/, /run,
    /run/user) are root-owned; clients resolve the path themselves, so this
    check is what keeps another account from redirecting them."""
    uid = os.getuid()
    parent = os.path.abspath(parent)
    # The directory itself is _private_dir's to check (owner, 0700, no link).
    for chain in (_ancestors(parent), _ancestors(os.path.realpath(parent))):
        for path in chain:
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                # Every ancestor, the socket directory's own parent included,
                # must exist when it is checked: only the socket directory
                # itself is serve's to create.
                raise RuntimeError(f"{path}: an ancestor of the socket directory must already exist "
                                   "(serve creates only the socket's own directory)") from None
            if st.st_uid not in (0, uid):
                raise RuntimeError(f"{path}: an ancestor of the socket directory is owned by another user")
            if stat.S_ISLNK(st.st_mode):
                continue
            if st.st_mode & 0o022 and not st.st_mode & stat.S_ISVTX:
                raise RuntimeError(f"{path}: an ancestor of the socket directory is writable by others "
                                   f"without the sticky bit (mode {stat.S_IMODE(st.st_mode):o})")


def _private_dir(parent):
    """Open the socket's parent directory, creating it (0700) if missing.

    At most this one directory is created, with a single mkdir; its own
    parent must already exist (and has passed the ancestor check), so no
    directory another account could slip in between is ever trusted. The
    directory, whether made here or found, is then opened without following
    a link and must be owned by this user with no group or other bits. A
    directory someone else created first fails that check. Everything
    afterwards goes through the returned descriptor."""
    parent = os.path.abspath(parent)
    if not os.path.isdir(os.path.dirname(parent)):
        raise RuntimeError(f"{os.path.dirname(parent)}: the socket directory's parent must already exist "
                           "(serve creates only the socket's own directory)")
    old = os.umask(0o077)
    try:
        try:
            os.mkdir(parent, 0o700)
        except FileExistsError:
            pass
    finally:
        os.umask(old)
    try:
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as error:
        raise RuntimeError(f"{parent}: cannot open the socket directory without following a link ({error.strerror})")
    st = os.fstat(fd)
    if st.st_uid != os.getuid():
        os.close(fd)
        raise RuntimeError(f"{parent}: the socket directory is not owned by this user")
    if st.st_mode & 0o077:
        os.close(fd)
        raise RuntimeError(f"{parent}: the socket directory is open to other users "
                           f"(mode {stat.S_IMODE(st.st_mode):o}; it must be 0700)")
    return fd


class _claim_lock:
    """flock on <name>.lock inside the private directory: one start at a time
    replaces a dead socket and binds, and cleanup cannot interleave with it."""

    def __init__(self, dir_fd, name):
        self.dir_fd, self.name = dir_fd, name

    def __enter__(self):
        self.fd = os.open(self.name + ".lock", os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW,
                          0o600, dir_fd=self.dir_fd)
        deadline = time.monotonic() + CLAIM_WAIT
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if time.monotonic() > deadline:
                    os.close(self.fd)
                    raise RuntimeError(f"{self.name}: another start is claiming this socket")
                time.sleep(0.05)

    def __exit__(self, *exc):
        os.close(self.fd)  # releases the flock
        return False


def _bind(server, dir_fd, name):
    """Under the claim lock: replace a dead socket, refuse a live one or a
    non-socket, bind (0600 via umask), listen."""
    via = f"/proc/self/fd/{dir_fd}/{name}"  # the checked directory, not a path walk
    with _claim_lock(dir_fd, name):
        try:
            st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            st = None
        if st is not None:
            if not stat.S_ISSOCK(st.st_mode):
                raise RuntimeError(f"{name} exists and is not a socket; refusing to replace it")
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            probe.settimeout(2)
            try:
                probe.connect(via)
            except (ConnectionRefusedError, FileNotFoundError):
                os.unlink(name, dir_fd=dir_fd)  # a dead server's socket
            except OSError as error:
                raise RuntimeError(f"{name}: cannot tell whether a server is live ({error.strerror})")
            else:
                raise RuntimeError(f"{name}: a server is already answering")
            finally:
                probe.close()
        old = os.umask(0o177)
        try:
            server.socket.bind(via)
        finally:
            os.umask(old)
        server.socket.listen(server.request_queue_size)
        server.inode = os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_ino


def _scan_loop(server):
    while not server.stop.is_set():
        try:
            tu.scan(server.cfg)
        except BaseException as error:  # noqa: BLE001 -- includes the lock timeout's SystemExit
            if isinstance(error, KeyboardInterrupt):
                raise
            print(f"token-usage serve: {scan_failure(error)}", file=sys.stderr)
        server.stop.wait(server.scan_every)


def make_server(cfg, socket_path, scan_every=60):
    """A bound, not yet serving, server; the scan thread starts here when scan_every > 0.

    The socket's parent must be (or is created as) a 0700 directory owned by
    this user; see _private_dir. Raises OSError or RuntimeError with the
    reason, never anything from a half-built server."""
    if not tu.finite_number(scan_every) or scan_every < 0:
        raise ValueError("--scan-every must be a non-negative number of seconds")
    name = os.path.basename(socket_path)
    if not name or name in (".", ".."):
        raise ValueError("--socket must name a file")
    # One rule: the configured string must already be absolute, normalised
    # and free of symlinks, so what is checked here is exactly what clients
    # resolve (no "..", "//", "./" or link hop that they would walk differently).
    full = socket_path
    parent = os.path.dirname(full)
    if (not isinstance(full, str) or full != os.path.abspath(full)
            or os.path.realpath(parent) != parent):
        raise ValueError("--socket must be an absolute, normalised path with no symlinks "
                         f"in it (got {socket_path!r})")
    if len(os.fsencode(full)) > AF_UNIX_PATH_MAX:
        # serve binds through a short /proc alias, but clients connect by this path.
        raise ValueError(f"--socket path is too long for a Unix socket "
                         f"({len(os.fsencode(full))} bytes; at most {AF_UNIX_PATH_MAX})")
    _check_ancestors(parent)
    dir_fd = _private_dir(os.path.dirname(full))
    try:
        server = _Server(socket_path, _Handler, bind_and_activate=False)
    except BaseException:
        os.close(dir_fd)
        raise
    server.cfg, server.scan_every, server.stop = cfg, scan_every, threading.Event()
    server.dir_fd, server.name, server.inode = dir_fd, name, None
    try:
        _bind(server, dir_fd, name)
    except BaseException:
        server.server_close()
        raise
    if scan_every > 0:
        threading.Thread(target=_scan_loop, args=(server,), daemon=True, name="scan").start()
    return server


def serve(cfg, socket_path, scan_every=60):
    server = make_server(cfg, socket_path, scan_every)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


# ---------------------------------------------------------------- CLI

def session_panes(cfg, errors):
    try:
        import tripwire
        return tripwire.session_panes(tripwire.settings(cfg))
    except BaseException as error:  # noqa: BLE001 -- settings can SystemExit on a bad pin
        if isinstance(error, KeyboardInterrupt):
            raise
        put_error(errors, "seats.panes", f"pane lookup failed: {type(error).__name__}")
        return None


def scan_failure(error):
    """A fixed reason for a failed scan; the exception text can name a file."""
    if isinstance(error, SystemExit):
        return "scan failed: lock timeout"
    if isinstance(error, ValueError):
        return "scan failed: state or config unreadable"
    if isinstance(error, OSError):
        return "scan failed: a source or the store is unreadable"
    return f"scan failed: {type(error).__name__}"


def main(args, now):
    """Dispatch for token_usage.main. Returns the exit status."""
    try:
        cfg = tu.load_config(args.config)
    except (ValueError, OSError) as error:
        print(f"token-usage: {error}", file=sys.stderr)
        return 1
    if args.cmd == "snapshot":
        errors = {}
        scanned = False
        if not args.no_scan:
            try:
                tu.scan(cfg, now)
                scanned = True
            except BaseException as error:  # noqa: BLE001 -- still print what the store holds
                if isinstance(error, KeyboardInterrupt):
                    raise
                errors["store"] = scan_failure(error)
        panes = session_panes(cfg, errors) if args.panes else None
        try:
            doc = build_snapshot(cfg, now, args.window, panes, scanned, errors)
        except ValueError as error:
            print(f"token-usage: snapshot: {error}", file=sys.stderr)
            return 1
        json.dump(doc, sys.stdout, sort_keys=True, indent=1)
        sys.stdout.write("\n")
        return 0
    if args.cmd == "observe":
        try:
            if args.file:
                with open(args.file, "rb") as stream:
                    raw = stream.read(BODY_LIMIT + 1)
            else:
                raw = sys.stdin.buffer.read(BODY_LIMIT + 1)
            if len(raw) > BODY_LIMIT:
                raise ValueError(f"document over {BODY_LIMIT} bytes")
            result = observe(cfg, json.loads(raw), now)
        except StoreBusy as error:
            print(f"token-usage: observe: {error}", file=sys.stderr)
            return EX_TEMPFAIL
        except RecursionError:
            print("token-usage: observe rejected: document nested too deeply to read", file=sys.stderr)
            return 1
        except (OSError, ValueError) as error:
            print(f"token-usage: observe rejected: {error}", file=sys.stderr)
            return 1
        json.dump(result, sys.stdout, sort_keys=True)
        sys.stdout.write("\n")
        return 0
    if args.cmd == "serve":
        try:
            serve(cfg, args.socket, args.scan_every)
        except (OSError, RuntimeError, ValueError) as error:
            print(f"token-usage: serve: {error}", file=sys.stderr)
            return 1
        return 0
    raise AssertionError(args.cmd)

"""Explicit, bounded Claude Code Usage panel refresh. No terminal text is saved."""
import json
import os
import re
import stat
import subprocess
import tempfile
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import token_usage as tu

WEEK = "anthropic.seven_day"
FABLE = WEEK + ".model.fable"
SOURCE = "claude usage panel"
TTL = timedelta(minutes=20)
COOLDOWN = timedelta(minutes=10)
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def reset_time(line, now):
    match = re.fullmatch(
        r"Resets ([A-Z][a-z]{2}) ([0-9]{1,2}), (?:([0-9]{4}), )?"
        r"([0-9]{1,2})(?::([0-9]{2}))?([ap]m) "
        r"\((America/New_York|UTC)\)(?: · day [1-7] of 7)?", line)
    if not match:
        raise ValueError
    month, day, shown_year, hour, minute, period, zone = match.groups()
    # The panel is English even when the sampler's LC_TIME is not.
    month = MONTHS.index(month) + 1
    hour = int(hour)
    if not 1 <= hour <= 12:
        raise ValueError
    hour = hour % 12 + (12 if period == "pm" else 0)
    tz = ZoneInfo(zone)
    year = now.astimezone(tz).year
    for y in (year, year + 1):
        if shown_year is not None and int(shown_year) != y:
            continue
        try:
            wall = datetime(y, month, int(day), hour, int(minute or 0))
        except ValueError:
            continue
        # Check ambiguity before the window can exclude one side of a fold.
        candidates = set()
        for fold in (0, 1):
            utc = wall.replace(tzinfo=tz, fold=fold).astimezone(timezone.utc)
            if utc.astimezone(tz).replace(tzinfo=None) == wall:
                candidates.add(utc)
        if len(candidates) == 1:
            reset = candidates.pop()
            if now < reset <= now + timedelta(days=7):
                return int(reset.timestamp())
    raise ValueError


def parse_panel(screen, now):
    lines = [line.strip() for line in screen.splitlines() if line.strip()]
    if not any(line.split() == ["Settings", "Status", "Config", "Usage", "Stats"]
               for line in lines):
        raise ValueError
    result = {}
    for mid, title in ((WEEK, "Current week (all models)"), (FABLE, "Current week (Fable)")):
        positions = [i for i, line in enumerate(lines) if line.startswith(title)]
        if len(positions) != 1 or positions[0] + 2 >= len(lines):
            raise ValueError
        i = positions[0]
        allowed = (title, title + " · Up to 2x")
        if mid == WEEK:
            allowed += (title + " · 2x",)
        if lines[i] not in allowed:
            raise ValueError
        bar = re.fullmatch(r"[ █▏▎▍▌▋▊▉┃]+ *([0-9]{1,3})% used", lines[i+1])
        if not bar or int(bar[1]) > 100:
            raise ValueError
        result[mid] = [int(bar[1]), reset_time(lines[i+2], now)]
    return result


def login_stamp():
    # Metadata only. A rewrite (even a routine refresh) invalidates the cache.
    if any(os.environ.get(k) for k in (
            "CLAUDE_CONFIG_DIR", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
            "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_BASE_URL")):
        raise ValueError
    info = os.lstat(os.path.expanduser("~/.claude/.credentials.json"))
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError
    return [info.st_dev, info.st_ino, info.st_ctime_ns]


def capture():
    # A new private server, never a session or a pane on the operator's socket.
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    env.update(CLAUDE_CODE_SAFE_MODE="1", TZ="America/New_York", LC_ALL="C.UTF-8")

    def run(*args):
        return subprocess.check_output(args, env=env, stderr=subprocess.DEVNULL,
                                       stdin=subprocess.DEVNULL, timeout=6, text=True)

    auth = json.loads(run("claude", "auth", "status", "--json"))
    if (auth.get("loggedIn") is not True or auth.get("authMethod") != "claude.ai"
            or auth.get("apiProvider") != "firstParty" or auth.get("subscriptionType") != "max"):
        raise ValueError
    with tempfile.TemporaryDirectory(prefix="usage-") as tmp:
        socket = os.path.join(tmp, "tmux")

        def tmux(*args):
            return run("tmux", "-S", socket, *args)

        def wait_for(predicate):
            for _ in range(28):
                screen = tmux("capture-pane", "-p", "-t", "quota:")
                if predicate(screen):
                    return screen
                time.sleep(.25)
            raise ValueError

        try:
            run("byobu-tmux", "-S", socket, "-f", "/dev/null", "new-session", "-d",
                "-x", "189", "-y", "97", "-s", "quota", "timeout", "-k", "2", "35",
                "claude", "--safe-mode", "--tools", "", "--model", "claude-fable-5-2")
            wait_for(lambda s: "Safe mode: all customizations are off" in s
                     and "Fable 5.2" in s and re.search(r"(?m)^❯[^\S\n]*$", s))
            tmux("send-keys", "-t", "quota:", "-l", "/usage")
            # A custom skill can shadow the built-in and incur inference.
            # Submit only the exact selected native menu item and composer.
            wait_for(lambda s: re.search(
                r"(?m)^ +❯ /usage +Show session cost, plan usage, and activity stats *$", s)
                and re.search(r"(?m)^❯[^\S\n]+/usage *$", s))
            tmux("send-keys", "-t", "quota:", "Enter")
            return wait_for(lambda s: "Current week (Fable)" in s and "esc to close" in s)
        finally:
            # Only this private server, even if startup or the menu timed out.
            try:
                tmux("kill-server")
            except (OSError, subprocess.SubprocessError):
                pass


def refresh(cfg):
    store = tu.Store(cfg)
    # Reserve before I/O. Neither concurrent callers nor failed attempts can
    # cause a tight provider loop. Never hold the collector lock across a UI.
    fd = store.lock(timeout=3)
    try:
        state = tu.load_state(store.state_path)
        now = datetime.now(timezone.utc)
        prior = tu.parse_ts(state.get("claude_panel", {}).get("attempt"))
        if prior and timedelta(0) <= now - prior < COOLDOWN:
            return False
        if "last_scan" not in state:
            last = tu.last_scan(state, store.state_path)
            state["last_scan"] = tu.iso(last) if last else None
        tu.update_meter_bindings(state, cfg, now)
        binding = state["meter_bindings"]["anthropic"]
        ticket = {"attempt": tu.iso(now)}
        state["claude_panel"] = ticket
        tu.atomic_write(store.state_path, state)
    finally:
        os.close(fd)
    stamp = login_stamp()
    screen = capture()
    observed = datetime.now(timezone.utc)
    rows = parse_panel(screen, observed)
    fd = store.lock(timeout=3)
    try:
        state = tu.load_state(store.state_path)
        if (stamp != login_stamp() or state.get("claude_panel") != ticket
                or state["meter_bindings"]["anthropic"] != binding):
            raise ValueError
        state["claude_panel"].update(stamp=stamp, epoch=binding["epoch"],
                                     observed=tu.iso(observed), rows=rows)
        tu.atomic_write(store.state_path, state)
    finally:
        os.close(fd)
    return True


def overlay(state, cfg, now):
    """Prefer a fresh direct reading for display. Never persist it over scanner data."""
    try:
        panel = state["claude_panel"]
        observed = tu.parse_ts(panel["observed"])
        binding = state["meter_bindings"]["anthropic"]
        if (not observed or not timedelta(0) <= now - observed < TTL
                or panel["epoch"] != binding["epoch"]
                or binding["scope"] != tu.account_scopes(cfg).get("anthropic")
                or panel["stamp"] != login_stamp()):
            return
        display = {"meters": {}, "meter_bindings": state["meter_bindings"]}
        for mid in (WEEK, FABLE):
            used, reset = panel["rows"][mid]
            if (type(used) is not int or not 0 <= used <= 100 or type(reset) is not int
                    or not now.timestamp() < reset <= observed.timestamp() + 604800):
                return
            old = state["meters"].get(mid) or state.get("quota_meters", {}).get(mid)
            if old and tu.parse_ts(old["observed"]) >= observed:
                redraw_reset = tu.meter_time(old.get("resets_at"))
                if old.get("source") != "claude statusline rate_limits" or not redraw_reset:
                    return
                # Redraws can outlive the cached window. Compare live windows
                # at the panel's minute precision, never across minute boundaries.
                if redraw_reset > now and (int(redraw_reset.timestamp()) // 60 != reset // 60
                                           or old.get("used_percent") == 100):
                    return
            tu.note_meter(display, mid, observed, {"used_percent": used, "resets_at": reset,
                          "window_minutes": 10080}, SOURCE, scope_now=now)
        state["meters"].update(display["meters"])
    except (KeyError, TypeError, ValueError, OSError, AttributeError, OverflowError):
        return  # Optional evidence cannot suppress unrelated meters.

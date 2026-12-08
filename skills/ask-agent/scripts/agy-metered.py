"""One native agy invocation in a neutral workspace, with private call accounting."""
import datetime as dt
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import uuid


COUNTERS = ("input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens", "total_tokens")
MODEL = re.compile(r"gemini-4-(?:neon|carbon|hydrogen)-(?:low|medium|high|xhigh)")
SID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
DENY = ["command(*)", "read_file(*)", "write_file(*)", "read_url(*)", "mcp(*)"]


class Refused(Exception):
    """Only constant, safe diagnostics may leave the adapter."""


def private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise Refused("private state directory required")
    return path


def save(path, value):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
        try:
            json.dump(value, f, separators=(",", ":"))
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


def quota_route(blob, now):
    if blob["status"] != "SUCCESS" or blob["command"]["name"] != "usage":
        raise Refused("unverified quota response")
    groups = [g for g in blob["command"]["data"]["groups"] if g["name"] == "Gemini Models"]
    if len(groups) != 1:
        raise Refused("ambiguous Gemini quota group")
    buckets = {}
    for row in groups[0]["buckets"]:
        name = row["id"]
        if name not in {"gemini-weekly", "gemini-5h"}:
            continue
        fraction = row["remaining_fraction"]
        if (name in buckets or type(fraction) not in (int, float) or
                not math.isfinite(fraction) or not 0 <= fraction <= 1 or
                row["window"] != name.removeprefix("gemini-") or
                type(row.get("disabled", False)) is not bool):
            raise Refused("invalid Gemini quota bucket")
        buckets[name] = None if row.get("disabled") else fraction
        if buckets[name] == 0:
            reset = dt.datetime.fromisoformat(row["reset_time"].replace("Z", "+00:00"))
            if reset.tzinfo is None or reset <= now:
                raise Refused("stale Gemini quota reset")
    if 0 in buckets.values():
        return "key"
    if set(buckets) == {"gemini-weekly", "gemini-5h"} and any(v is not None for v in buckets.values()):
        return "subscription"
    raise Refused("incomplete Gemini quota")


def usage_of(value):
    if not isinstance(value, dict) or not all(type(value.get(k)) is int and value[k] >= 0 for k in COUNTERS):
        return None
    return {k: value[k] for k in COUNTERS}


def check_init(init, model, resume):
    if init["event"] != "init":
        raise Refused("missing native identity")
    sid = init["conversation_id"]
    if not SID.fullmatch(sid) or (resume and sid != resume):
        raise Refused("conversation mismatch")
    if init["init"]["model"] != model or init["init"]["permission_mode"] != "strict":
        raise Refused("native seat mismatch")
    return sid


def read_turn(data, sid, resume, receipt):
    events = [json.loads(line) for line in data.splitlines() if line.strip()]
    if not events or events[-1]["event"] != "result":
        raise Refused("incomplete native stream")
    steps = {}
    for event in events[:-1]:
        if event["event"] != "step_update":
            raise Refused("unexpected stream event")
        step = event["step_update"]
        if step["conversation_id"] != sid or step["step_type"] not in {"user_input", "agent_response", "system_message"}:
            raise Refused("unexpected tool activity or conversation")
        if step["state"] == "DONE" and step["step_type"] == "agent_response":
            index = step["step_index"]
            counts = usage_of(step.get("usage"))
            if type(index) is not int or index in steps or counts is None:
                raise Refused("ambiguous per-call usage")
            steps[index] = counts
    result = events[-1]["result"]
    if result["conversation_id"] != sid:
        raise Refused("result identity mismatch")
    if steps:
        counts = {k: sum(s[k] for s in steps.values()) for k in COUNTERS}
        if not resume and counts != usage_of(result.get("usage")):
            raise Refused("inconsistent per-call usage")
        if counts["total_tokens"] > 0:
            receipt["usage"] = counts
    if (result["status"] != "SUCCESS" or receipt["usage"] is None or
            not isinstance(result["response"], str) or not result["response"].strip()):
        raise Refused("unsuccessful or unmetered native result")
    return sid, result["response"]


def run(policy, model, resume, sid_tmp):
    if not MODEL.fullmatch(model) or (resume and not SID.fullmatch(resume)):
        raise Refused("explicit Gemini model and valid conversation identity required")
    if policy not in {"key", "quota"}:
        raise Refused("unknown metering policy")
    root = private_dir(Path(os.environ.get("XDG_STATE_HOME") or Path.home()/".local/state")/"ask-agent-agy")
    sessions = private_dir(root/"sessions")
    binary = shutil.which("agy")
    if not binary or not Path(binary).is_absolute():
        raise Refused("trusted absolute agy executable required")
    # Only operator-owned runtime inputs reach agy. In particular, endpoint,
    # proxy, ADC and unrelated secret variables do not cross this boundary.
    env = {k: os.environ[k] for k in ("HOME", "PATH", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
                                       "XDG_STATE_HOME", "SSL_CERT_FILE", "LANG") if k in os.environ}
    prompt = sys.stdin.buffer.read().decode("utf-8")
    if not prompt.strip():
        raise Refused("empty prompt")
    call = str(uuid.uuid4())
    record = root/(call + ".json")
    receipt = dict(version=1, call=call, policy=policy, model=model, route=None,
                   status="preflight", usage=None, cli_exit=None, exit=None)
    save(record, receipt)
    print("ask-agent: call " + call, file=sys.stderr)
    try:
        with tempfile.TemporaryDirectory(prefix="ask-agent-neutral-", dir="/tmp") as cwd:
            if policy == "quota":
                probe = subprocess.run([binary, "usage", "--json"], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15)
                if probe.returncode:
                    raise Refused("quota probe failed")
                route = quota_route(json.loads(probe.stdout), dt.datetime.now(dt.timezone.utc))
            else:
                route = "key"
            receipt["route"] = route
            binding = {"route": route, "model": model}
            if resume:
                bound = sessions/resume
                if not bound.is_file() or json.loads(bound.read_bytes()) != binding:
                    raise Refused("resume must match a verified route and model")
            if route == "key":
                if not os.environ.get("GEMINI_API_KEY"):
                    raise Refused("missing environment credential")
                env["GEMINI_API_KEY"] = os.environ["GEMINI_API_KEY"]
            settings = dict(modelProvider="gemini" if route == "key" else "", toolPermission="strict",
                            allowNonWorkspaceAccess=False, permissions={"deny": DENY}, useG1Credits=False)
            args = [binary, "--model", model, "--settings", json.dumps(settings), "--disable-slash-commands",
                    "--input-format", "stream-json", "--output-format", "stream-json"]
            if resume:
                args += ["--conversation", resume]
            message = json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"
            with subprocess.Popen(args, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL) as child:
                try:
                    # The CLI announces the selected model and conversation before reading stdin.
                    # Bound even a partial init line; no prompt has crossed the pipe yet.
                    signal.alarm(30)
                    try:
                        init = json.loads(child.stdout.readline(128 * 1024))
                    finally:
                        signal.alarm(0)
                    sid = check_init(init, model, resume)
                    receipt["status"] = "submitted-outcome-unknown"
                    save(record, receipt)
                    data, _ = child.communicate(message.encode(), timeout=900)
                finally:
                    if child.poll() is None:
                        child.kill()
                    receipt["cli_exit"] = child.wait()
            sid, reply = read_turn(data, sid, resume, receipt)
            if receipt["cli_exit"]:
                raise Refused("native process failed")
            if env.get("GEMINI_API_KEY") and env["GEMINI_API_KEY"] in reply:
                raise Refused("credential-shaped reply withheld")
            save(sessions/sid, binding)
            if sid_tmp:
                Path(sid_tmp).write_text(sid + "\n")
            receipt.update(status="complete", exit=0)
            save(record, receipt)
            sys.stdout.write(reply if reply.endswith("\n") else reply + "\n")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError, Refused):
        receipt["exit"] = 1
        save(record, receipt)
        raise


def interrupted(signum, frame):
    raise Refused("dispatch interrupted")


if __name__ == "__main__":
    for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT, signal.SIGQUIT, signal.SIGALRM):
        signal.signal(sig, interrupted)
    try:
        run(*sys.argv[1:])
    except Refused as exc:
        sys.exit("ask-agent: " + str(exc))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        sys.exit("ask-agent: metered call unavailable or incomplete; check the private receipt before any further dispatch")

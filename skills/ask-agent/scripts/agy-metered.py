"""One native agy invocation in a neutral workspace, with private call accounting."""
from contextlib import contextmanager, ExitStack
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid


COUNTERS = ("input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens", "total_tokens")
MODEL = re.compile(r"gemini-4-(?:neon|carbon|hydrogen)-(?:low|medium|high|xhigh)")
SID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
SEAT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
DENY = ["command(*)", "read_file(*)", "write_file(*)", "read_url(*)", "mcp(*)"]
REVIEW_PROFILE = "formal-review-v1"
NIX_STORE = Path("/nix/store")
BWRAP = "/usr/bin/bwrap"
# Allow cold startup beyond the 30s init wait while the home is locked and credits are off.
MAX_QUOTA_AGE = 120
SIGNIN_FILES = {"antigravity-oauth-token", "antigravity-oauth-token-unified-session"}
REVIEW_HEAD = b"ref: refs/heads/review\n"


class Refused(Exception):
    """Only constant, safe diagnostics may leave the adapter."""


DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def open_child(parent, name):
    try:
        return os.open(name, DIRECTORY_FLAGS, dir_fd=parent)
    except FileNotFoundError:
        try:
            os.mkdir(name, mode=0o700, dir_fd=parent)
            os.fsync(parent)
        except FileExistsError:
            pass
        return os.open(name, DIRECTORY_FLAGS, dir_fd=parent)


@contextmanager
def private_dir(path):
    if not path.is_absolute() or ".." in path.parts:
        raise Refused("absolute state path without parent traversal required")
    directory = os.open(path.anchor, DIRECTORY_FLAGS)
    enclosed = False
    try:
        for name in path.parts[1:]:
            child = open_child(directory, name)
            os.close(directory)
            directory = child
            info = os.fstat(directory)
            if (info.st_uid not in (0, os.getuid()) or
                    (not enclosed and info.st_mode & 0o022 and not (info.st_uid == 0 and info.st_mode & stat.S_ISVTX))):
                raise Refused("unsafe state directory ancestry")
            enclosed |= info.st_uid == os.getuid() and not (info.st_mode & 0o077)
        info = os.fstat(directory)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise Refused("private state directory required")
        yield directory
    finally:
        os.close(directory)


def save(directory, name, value):
    scratch = ".tmp-" + uuid.uuid4().hex
    fd = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(value, f, separators=(",", ":"))
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(scratch, name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        try:
            os.unlink(scratch, dir_fd=directory)
        except FileNotFoundError:
            pass


def load_binding(directory, name):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except OSError:
        raise Refused("unavailable or unsafe session binding or receipt") from None
    with os.fdopen(fd) as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise Refused("unsafe session binding")
        try:
            value = json.load(f)
        except ValueError:
            raise Refused("malformed session binding or receipt") from None
        if not isinstance(value, dict):
            raise Refused("malformed session binding or receipt")
        return value


def reserve_session(root, sessions, sid, resume, binding, call):
    # Serialize the short claim, then leave a durable hold during the native call.
    try:
        fcntl.flock(sessions, fcntl.LOCK_EX)
        if resume:
            previous = load_binding(sessions, sid)
            if any(previous.get(k) != v for k, v in binding.items()) or "turns" not in previous:
                raise Refused("resume requires an idle verified route, model, and profile")
            prior_call = previous.get("call")
            if not isinstance(prior_call, str) or not SID.fullmatch(prior_call):
                raise Refused("missing completed call binding")
            terminal = load_binding(root, prior_call + ".json")
            if (terminal.get("call") != prior_call or terminal.get("status") != "complete"
                    or terminal.get("exit") != 0 or terminal.get("cli_exit") != 0
                    or any(terminal.get(k) != v for k, v in binding.items())):
                raise Refused("prior call lacks a successful terminal receipt")
            if binding["profile"] == REVIEW_PROFILE:
                seat = previous.get("seat_id")
                if (not isinstance(seat, str) or not SEAT.fullmatch(seat)
                        or terminal.get("seat_id") != seat or terminal.get("conversation_id") != sid):
                    raise Refused("invalid formal reviewer seat binding")
        else:
            try:
                os.stat(sid, dir_fd=sessions, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise Refused("fresh conversation already bound")
            previous = {"turns": 0, "last_step": -1, "usage": dict.fromkeys(COUNTERS, 0)}
        save(sessions, sid, {"pending": True, "call": call})
        return previous
    finally:
        fcntl.flock(sessions, fcntl.LOCK_UN)


def quota_route(blob, now, *, subscription_only=False):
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
                not 0 <= fraction <= 1 or
                row["window"] != name.removeprefix("gemini-") or
                type(row.get("disabled", False)) is not bool):
            raise Refused("invalid Gemini quota bucket")
        buckets[name] = None if row.get("disabled") else fraction
        # A completely unused window may have no reset scheduled. Require
        # future reset evidence for any partially consumed subscription bucket.
        if subscription_only and 0 < fraction < 1 and "reset_time" not in row:
            raise Refused("missing Gemini quota reset")
        if buckets[name] == 0 or (subscription_only and "reset_time" in row):
            reset = dt.datetime.fromisoformat(row["reset_time"].replace("Z", "+00:00"))
            if reset.tzinfo is None or reset <= now:
                raise Refused("stale Gemini quota reset")
    if subscription_only and any(v is None or v == 0 for v in buckets.values()):
        raise Refused("formal quota unavailable")
    if 0 in buckets.values():
        return "key"
    if set(buckets) == {"gemini-weekly", "gemini-5h"} and any(v is not None for v in buckets.values()):
        return "subscription"
    raise Refused("incomplete Gemini quota")


def usage_of(value):
    if not isinstance(value, dict) or not all(type(value.get(k)) is int and value[k] >= 0 for k in COUNTERS):
        return None
    return {k: value[k] for k in COUNTERS}


def check_init(init, model, resume, agent):
    if init["event"] != "init":
        raise Refused("missing native identity")
    sid = init["conversation_id"]
    if not SID.fullmatch(sid) or (resume and sid != resume):
        raise Refused("conversation mismatch")
    if init["init"]["model"] != model or init["init"]["permission_mode"] != "strict":
        raise Refused("native seat mismatch")
    if init["init"].get("agent") != agent:
        raise Refused("unexpected native agent profile")
    return sid


def read_turn(data, sid, previous, receipt):
    events = [json.loads(line) for line in data.splitlines() if line.strip()]
    if not events or events[-1]["event"] != "result":
        raise Refused("incomplete native stream")
    result = events[-1]["result"]
    if result["conversation_id"] != sid:
        raise Refused("result identity mismatch")
    aggregate = usage_of(result.get("usage"))
    receipt["reported_session_usage"] = aggregate
    steps = {}
    user_index = None
    last_step = previous["last_step"]
    for event in events[:-1]:
        if event["event"] != "step_update":
            raise Refused("unexpected stream event")
        step = event["step_update"]
        if step["conversation_id"] != sid or step["step_type"] not in {"user_input", "agent_response", "system_message"}:
            raise Refused("unexpected tool activity or conversation")
        index = step["step_index"]
        if type(index) is not int or index <= previous["last_step"]:
            raise Refused("stale step")
        last_step = max(last_step, index)
        if step["step_type"] == "user_input" and step["state"] == "DONE":
            if user_index is not None:
                raise Refused("multiple user turns")
            user_index = index
        if step["state"] == "DONE" and step["step_type"] == "agent_response":
            if user_index is None or index <= user_index:
                raise Refused("response outside the submitted turn")
            counts = usage_of(step.get("usage"))
            if type(index) is not int or index in steps or counts is None:
                raise Refused("ambiguous per-call usage")
            steps[index] = counts
    if result.get("num_turns") != previous["turns"] + 1:
        raise Refused("unexpected conversation turn count")
    if steps:
        counts = {k: sum(s[k] for s in steps.values()) for k in COUNTERS}
        if aggregate != {k: previous["usage"][k] + counts[k] for k in COUNTERS}:
            raise Refused("inconsistent per-call usage")
        if counts["total_tokens"] > 0:
            receipt["usage"] = counts
    if (result["status"] != "SUCCESS" or receipt["usage"] is None or
            not isinstance(result["response"], str) or not result["response"].strip()):
        raise Refused("unsuccessful or unmetered native result")
    return result["response"], {"turns": result["num_turns"], "last_step": last_step, "usage": aggregate}


def run(policy, model, resume, sid_tmp, sid_file, reviewer):
    if not MODEL.fullmatch(model) or (resume and not SID.fullmatch(resume)):
        raise Refused("explicit Gemini model and valid conversation identity required")
    if (policy not in ({"key", "quota", "subscription"} if reviewer else {"key", "quota"})
            or reviewer not in {"", "1"}):
        raise Refused("unknown metering policy")
    if reviewer:
        os.umask(0o077)
    path = Path(os.environ.get("XDG_STATE_HOME") or Path.home()/".local/state")/"ask-agent-agy"
    with private_dir(path) as root:
        sessions = open_child(root, "sessions")
        try:
            info = os.fstat(sessions)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise Refused("private sessions directory required")
            return run_seat(policy, model, resume, sid_tmp, sid_file, root, sessions, path, reviewer)
        finally:
            os.close(sessions)


def reviewer_agent():
    rule = Path(__file__).with_name("agy-reviewer-rule.md").read_bytes()
    return (b"---\nname: formal-diff-review\ndescription: Review supplied text.\nmainAgent: true\n"
            b"subagent: false\ntools: [finish]\ncommandExecutionPolicy: off\ninheritMcp: false\n"
            b"inheritScopes: none\n---\n" + rule)


def qualify_legacy_key_reviewer(binary):
    with tempfile.TemporaryDirectory(prefix="ask-agent-agy-version-", dir="/tmp") as directory:
        env = {"HOME": directory, "PATH": os.environ.get("PATH", os.defpath)}
        version = subprocess.run([binary, "--version"], cwd=directory, env=env,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, timeout=15)
    if version.returncode or version.stdout.strip() != b"1.5.26":
        raise Refused("formal review requires qualified agy 1.5.26")


def approved_quota_binary():
    """The deployer selects one profile and pins its resolved executable."""
    profile = Path(os.environ.get("AGY_REVIEWER_BINARY", ""))
    pin = Path(os.environ.get("AGY_REVIEWER_APPROVAL", ""))
    if not profile.is_absolute() or not pin.is_absolute():
        raise Refused("explicit reviewer profile and approval required")
    binary = profile.resolve(strict=True)
    if not binary.is_relative_to(NIX_STORE) or not binary.is_file() or not os.access(binary, os.X_OK):
        raise Refused("expected an executable in the Nix store")
    expected = os.fsencode(binary)
    fd = os.open(pin, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                or os.read(fd, len(expected) + 2) not in (expected, expected + b"\n")):
            raise Refused("missing or mismatched reviewer approval")
    finally:
        os.close(fd)
    return str(binary)


def quota_compatibility(binary, workspace):
    """Check the CLI surface on every patch. This does not qualify inference."""
    command = quota_sandbox(binary, workspace)

    def output(*args):
        result = subprocess.run([*command, *args], cwd=workspace, env={},
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=15)
        if result.returncode:
            raise Refused("formal agy compatibility check failed")
        return result.stdout.strip()

    version = output("--version")
    if not re.fullmatch(rb"1\.6\.(?:[5-9]|[1-9][0-9]+)", version):
        raise Refused("formal quota requires qualified agy 1.6.x starting at 1.6.5")
    help_text = output("--help")
    for flag in (b"agent", b"model", b"settings", b"disable-slash-commands",
                 b"input-format", b"output-format"):
        match = re.search(rb"(?m)^[ \t]*--" + flag + rb"(?:[ \t]+.*)?$", help_text)
        if not match or (flag.endswith(b"-format") and b"stream-json" not in match[0]):
            raise Refused("incompatible formal agy flags")
    if not re.search(rb"(?m)^[ \t]*--json(?:[ \t]|$)", output("help", "usage")):
        raise Refused("incompatible formal agy quota command")
    return version.decode("ascii")


def quota_sandbox(binary, profile, workspace=None):
    """No host home, runtime sockets or session bus. A fresh home for model input."""
    args = [BWRAP, "--die-with-parent", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
            "--clearenv", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
    for path in ("/nix/store", "/lib/x86_64-linux-gnu", "/lib64/ld-linux-x86-64.so.2",
                 "/etc/ssl/certs/ca-certificates.crt", "/etc/resolv.conf", "/etc/hosts",
                 "/etc/nsswitch.conf"):
        args += ["--ro-bind", path, path]
    if workspace:
        # Never mount the account's brain, logs or conversations into a
        # fresh review. A CLI that needs to rewrite its login must refuse.
        args += ["--perms", "0700", "--tmpfs", "/reviewer"]
        login = [Path(".gemini/antigravity-cli")/name for name in sorted(SIGNIN_FILES)]
        for relative in [*login, Path("config/antigravity/credential-user-scope")]:
            if (profile/relative).exists():
                private_signin_file(profile/relative)
                args += ["--ro-bind", str(profile/relative), str(Path("/reviewer")/relative)]
        args += ["--ro-bind", str(workspace), "/work"]
    else:
        args += ["--bind", str(profile), "/reviewer"]
    args += ["--chdir", "/work" if workspace else "/reviewer"]
    for name, value in dict(HOME="/reviewer", PATH="/bin", LANG="C.UTF-8",
                            SSL_CERT_FILE="/etc/ssl/certs/ca-certificates.crt",
                            XDG_CONFIG_HOME="/reviewer/config", XDG_DATA_HOME="/reviewer/data",
                            XDG_STATE_HOME="/reviewer/state", XDG_CACHE_HOME="/reviewer/cache").items():
        args += ["--setenv", name, value]
    return [*args, binary]


def private_signin_file(path):
    # Only the native CLI handles contents. These are the file locations
    # consulted by a signed-out 1.6.5 CLI without a session bus.
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
            info.st_nlink != 1 or info.st_mode & 0o077 or not info.st_size):
        raise Refused("unsafe isolated sign-in state")


@contextmanager
def reviewer_quota(binary, profile):
    """Hold the same home exclusively from the fresh probe through process exit."""
    if not profile.is_dir():
        raise Refused("isolated reviewer sign-in required")
    with private_dir(profile) as directory:
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        validate_reviewer_home(profile, quota=True)
        probe = subprocess.run([*quota_sandbox(binary, profile), "usage", "--json"], cwd=profile, env={},
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, timeout=15)
        if probe.returncode:
            raise Refused("isolated reviewer quota unavailable")
        sampled = time.clock_gettime(time.CLOCK_BOOTTIME)
        validate_reviewer_home(profile, quota=True)
        yield json.loads(probe.stdout), sampled


def reviewer_directory(path, allowed, *, exact=False):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise Refused("unsafe formal reviewer directory")
    entries = {child.name for child in path.iterdir()}
    if not entries <= allowed or (exact and entries != allowed):
        raise Refused("unexpected formal reviewer directory contents")
    return entries


def reviewer_file(path, expected, *, structured=False):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise Refused("unavailable or unsafe formal reviewer file") from None
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise Refused("unsafe formal reviewer file")
        limit = 4096 if structured else len(expected)
        data = f.read(limit + 1)
        try:
            value = json.loads(data) if structured and len(data) <= limit else data
        except ValueError:
            raise Refused("malformed formal reviewer configuration") from None
        if value != expected:
            raise Refused("formal reviewer profile changed")


def validate_reviewer_home(profile, *, quota=False):
    allowed = {".gemini", "config", "data", "state", "cache"}
    entries = reviewer_directory(profile, allowed if quota else allowed | {"workspace"})
    for shelf in entries & {"config", "data", "state", "cache"}:
        if quota and shelf == "config":
            config = profile/shelf
            if reviewer_directory(config, {"antigravity"}):
                if reviewer_directory(config/"antigravity", {"credential-user-scope"}):
                    private_signin_file(config/"antigravity/credential-user-scope")
        else:
            reviewer_directory(profile/shelf, set())
    if quota and ".gemini" not in entries:
        raise Refused("isolated reviewer sign-in required")
    if ".gemini" not in entries:
        return
    gemini = profile/".gemini"
    entries = reviewer_directory(gemini, {"antigravity-cli", "config"})
    if quota and "antigravity-cli" not in entries:
        raise Refused("isolated reviewer sign-in required")
    if "antigravity-cli" in entries:
        # These native paths carry runtime data, not user customization inputs.
        cli = gemini/"antigravity-cli"
        runtime = {
            "brain", "builtin", "cache", "cli.log", "conversation_summaries.db",
            "conversation_summaries.db-shm", "conversation_summaries.db-wal",
            "conversations", "crashes", "implicit", "installation_id", "jetbox_summaries.pb",
            "jetbox_summaries_proto.pb", "jetski_state.pbtxt", "log", "presence",
        }
        if quota:
            runtime.update({"media_cas", "updater", "last_check.timestamp"})
            runtime.update(SIGNIN_FILES)
        contents = reviewer_directory(cli, runtime)
        if quota and not contents & SIGNIN_FILES:
            raise Refused("isolated reviewer sign-in required")
        for name in contents:
            if name in SIGNIN_FILES:
                private_signin_file(cli/name)
                continue
            info = (cli/name).lstat()
            if name == "cli.log" and stat.S_ISLNK(info.st_mode) and info.st_uid == os.getuid():
                if re.fullmatch(r"log/cli-[0-9]{8}_[0-9]{6}\.log", os.readlink(cli/name)):
                    continue
            if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)) or info.st_uid != os.getuid():
                raise Refused("unsafe formal reviewer runtime state")
    if "config" in entries:
        config = gemini/"config"
        files = reviewer_directory(config, {".migrated", "config.json", "mcp_config.json", "projects"})
        for name in files & {".migrated", "mcp_config.json"}:
            reviewer_file(config/name, b"")
        if "config.json" in files:
            reviewer_file(config/"config.json", {"plugins": {"swarm": {"enabled": True}}}, structured=True)
        if "projects" in files:
            projects = config/"projects"
            if reviewer_directory(projects, {"default-cli-project.json"}):
                reviewer_file(projects/"default-cli-project.json",
                              {"id": "default-cli-project", "name": "CLI Project", "projectResources": {}},
                              structured=True)


def prepare_reviewer(profile, agent, resume):
    workspace = profile/"workspace"
    if resume and not profile.is_dir():
        raise Refused("formal reviewer seat is missing")
    with private_dir(profile) as directory:
        fcntl.flock(directory, fcntl.LOCK_EX)
        if not workspace.exists() and not workspace.is_symlink():
            # A missing workspace may leave a stored native conversation pointing
            # at another discovery root. Only initialize an unused profile.
            if resume or any(profile.iterdir()):
                raise Refused("formal reviewer workspace is missing")
            with tempfile.TemporaryDirectory(prefix=".workspace-", dir=profile) as staging:
                git = Path(staging)/".git"
                git.mkdir()
                (git/"HEAD").write_bytes(REVIEW_HEAD)
                (git/"refs").mkdir()
                (git/"objects").mkdir()
                profiles = Path(staging)/".agents/agents"
                profiles.mkdir(parents=True)
                (profiles/"formal-diff-review.md").write_bytes(agent)
                os.rename(staging, workspace)
                os.fsync(directory)
        info = workspace.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise Refused("private native reviewer workspace required")
        validate_reviewer_home(profile)
        reviewer_directory(workspace, {".git", ".agents"}, exact=True)
        git = workspace/".git"
        reviewer_directory(git, {"HEAD", "refs", "objects"}, exact=True)
        reviewer_file(git/"HEAD", REVIEW_HEAD)
        reviewer_directory(git/"refs", set(), exact=True)
        reviewer_directory(git/"objects", set(), exact=True)
        agents = workspace/".agents"
        reviewer_directory(agents, {"agents"}, exact=True)
        reviewer_directory(agents/"agents", {"formal-diff-review.md"}, exact=True)
        reviewer_file(agents/"agents/formal-diff-review.md", agent)
    return workspace


def claim_quota_review(root, call, binary, model, prompt, digest):
    """Consume one operator clearance, including on later refusal or interruption."""
    claimed = call + ".clearance"
    try:
        os.rename("quota-review-once.json", claimed, src_dir_fd=root, dst_dir_fd=root)
    except FileNotFoundError:
        raise Refused("formal subscription unavailable without single-use clearance") from None
    os.fsync(root)
    info = os.stat(claimed, dir_fd=root, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4096:
        raise Refused("unsafe reviewer clearance")
    approval = load_binding(root, claimed)
    expires = approval.pop("expires", None)
    now = dt.datetime.now(dt.timezone.utc).timestamp()
    if (type(expires) is not int or not now < expires <= now + 900 or approval != {
            "policy": "owner-confirmed-subscription-only-no-credits",
            "binary": binary, "model": model, "profile_sha256": digest,
            "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest()}):
        raise Refused("expired or mismatched reviewer clearance")
    return expires


def run_seat(policy, model, resume, sid_tmp, sid_file, root, sessions, path, reviewer):
    # Only operator-owned runtime inputs reach agy. In particular, endpoint,
    # proxy, ADC and unrelated secret variables do not cross this boundary.
    env = {k: os.environ[k] for k in ("HOME", "PATH", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
                                       "XDG_STATE_HOME", "SSL_CERT_FILE", "LANG") if k in os.environ}
    quota_env = env.copy()
    try:
        prompt = sys.stdin.buffer.read().decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("prompt must be UTF-8") from None
    if not prompt.strip():
        raise Refused("empty prompt")
    call = str(uuid.uuid4())
    record = call + ".json"
    receipt = dict(version=1, call=call, policy=policy, model=model, route=None,
                   status="preflight", usage=None, cli_exit=None, exit=None)
    if reviewer:
        receipt["profile"] = "formal-quota-v1" if policy == "quota" else REVIEW_PROFILE
    save(root, record, receipt)
    print("ask-agent: call " + call, file=sys.stderr)
    reserved_resume = None
    quota_review = reviewer and policy == "quota"
    resources = ExitStack()
    try:
        if reviewer:
            agent_spec = reviewer_agent()
            digest = hashlib.sha256(agent_spec).hexdigest()
            receipt["profile_sha256"] = digest
        if policy == "subscription":
            receipt["route"] = "subscription"
            raise Refused("formal subscription unavailable pending isolated native authentication qualification")
        if quota_review:
            if resume:
                raise Refused("single-use review requires a fresh conversation")
            binary = approved_quota_binary()
            with tempfile.TemporaryDirectory(prefix="compat-", dir=path) as workspace:
                receipt["cli_version"] = quota_compatibility(binary, workspace)
            expires = claim_quota_review(root, call, binary, model, prompt, digest)
            profile = path/"formal-quota-v1"
            quota, sampled = resources.enter_context(reviewer_quota(binary, profile))
        else:
            binary = shutil.which("agy")
            if not binary or not Path(binary).is_absolute():
                raise Refused("trusted absolute agy executable required")
            if reviewer:
                qualify_legacy_key_reviewer(binary)
        with tempfile.TemporaryDirectory(prefix="ask-agent-neutral-", dir=path) as cwd:
            if quota_review:
                route = quota_route(quota, dt.datetime.now(dt.timezone.utc), subscription_only=True)
                if route != "subscription":
                    raise Refused("subscription quota required")
            elif policy == "quota":
                # Native account discovery stays with the operator. The probe has no prompt or key.
                probe = subprocess.run([binary, "usage", "--json"], cwd=cwd, env=quota_env, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15)
                if probe.returncode:
                    raise Refused("quota probe failed")
                route = quota_route(json.loads(probe.stdout), dt.datetime.now(dt.timezone.utc))
            else:
                route = "key"
            receipt["route"] = route
            binding = {"route": route, "model": model, "profile": receipt.get("profile")}
            if reviewer:
                binding["profile_sha256"] = receipt["profile_sha256"]
            key = os.environ.get("GEMINI_API_KEY") if route == "key" else None
            if route == "key" and not key:
                raise Refused("missing environment credential")
            if resume:
                reserved_resume = reserve_session(root, sessions, resume, True, binding, call)
            settings = dict(modelProvider="gemini" if route == "key" else "", toolPermission="strict",
                            allowNonWorkspaceAccess=False, permissions={"deny": DENY}, useG1Credits=False)
            command = [binary]
            if quota_review:
                agent = "formal-diff-review"
                workspace = prepare_reviewer(Path(cwd), agent_spec, False)
                command = quota_sandbox(binary, profile, workspace)
                env = {}
            elif reviewer:
                agent = "formal-diff-review"
                parent = path/REVIEW_PROFILE/digest
                if resume:
                    seat = reserved_resume["seat_id"]
                else:
                    seat = str(uuid.uuid4())
                    with private_dir(parent) as directory:
                        os.mkdir(seat, mode=0o700, dir_fd=directory)
                        os.fsync(directory)
                receipt["seat_id"] = binding["seat_id"] = seat
                profile = parent/seat
                cwd = prepare_reviewer(profile, agent_spec, resume)
                env.update(HOME=str(profile), XDG_CONFIG_HOME=str(profile/"config"),
                           XDG_DATA_HOME=str(profile/"data"), XDG_STATE_HOME=str(profile/"state"),
                           XDG_CACHE_HOME=str(profile/"cache"))
            else:
                agent = "prompt-review"
                profiles = Path(cwd)/".agents/agents"
                profiles.mkdir(parents=True)
                (profiles/(agent + ".md")).write_text(
                    "---\nname: prompt-review\ndescription: Review supplied text.\nmainAgent: true\n"
                    "subagent: false\ntools: [finish]\ncommandExecutionPolicy: off\ninheritMcp: false\n"
                    "---\nUse the supplied text only. Return your answer directly.\n")
            if key:
                env["GEMINI_API_KEY"] = key
            args = [*command, "--agent", agent, "--model", model, "--settings", json.dumps(settings), "--disable-slash-commands",
                    "--input-format", "stream-json", "--output-format", "stream-json"]
            if resume:
                args += ["--conversation", resume]
            message = json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"
            if sid_tmp:
                # Let the caller distinguish preflight refusal from failure after native startup.
                Path(sid_tmp).write_text("starting\n")
            with subprocess.Popen(args, cwd=cwd, env=env, bufsize=0, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL) as child:
                try:
                    # The CLI announces the selected model and conversation before reading stdin.
                    # Bound even a partial init line; no prompt has crossed the pipe yet.
                    signal.alarm(30)
                    try:
                        init = json.loads(child.stdout.readline(128 * 1024))
                    finally:
                        signal.alarm(0)
                    sid = check_init(init, model, resume, agent)
                    if quota_review:
                        native = init["init"]
                        if native.get("cwd") != "/work" or native.get("tools") != ["finish"]:
                            raise Refused("unexpected reviewer workspace or tools")
                        validate_reviewer_home(profile, quota=True)
                    receipt["conversation_id"] = sid
                    previous = reserved_resume if resume else reserve_session(root, sessions, sid, False, binding, call)
                    receipt["status"] = "submitted-outcome-unknown"
                    save(root, record, receipt)
                    if quota_review:
                        # Session reservation and fsync can block. Recheck
                        # at the last boundary before the first prompt byte.
                        receipt["status"] = "preflight"
                        now = dt.datetime.now(dt.timezone.utc)
                        if (now.timestamp() >= expires or quota_route(quota, now, subscription_only=True) != route
                                or time.clock_gettime(time.CLOCK_BOOTTIME) - sampled >= MAX_QUOTA_AGE):
                            raise Refused("reviewer clearance or quota expired")
                        receipt["status"] = "submitted-outcome-unknown"
                    data, _ = child.communicate(message.encode(), timeout=900)
                finally:
                    if child.poll() is None:
                        child.kill()
                    receipt["cli_exit"] = child.wait()
        reply, cursor = read_turn(data, sid, previous, receipt)
        if receipt["cli_exit"]:
            raise Refused("native process failed")
        if env.get("GEMINI_API_KEY") and env["GEMINI_API_KEY"] in reply:
            raise Refused("credential-shaped reply withheld")
        if quota_review:
            save(sessions, sid, {"closed": True, "call": call})
        else:
            save(sessions, sid, binding | cursor | {"call": call})
        if sid_tmp:
            try:
                Path(sid_tmp).write_text(sid + "\n")
                os.replace(sid_tmp, sid_file)
            except OSError:
                receipt.update(status="session-output-failed", exit=5)
                save(root, record, receipt)
                print("ask-agent: could not write session id", file=sys.stderr)
                sys.stdout.write(reply if reply.endswith("\n") else reply + "\n")
                sys.stdout.flush()
                return 5
        print("ask-agent: session id: " + sid, file=sys.stderr)
        sys.stdout.write(reply if reply.endswith("\n") else reply + "\n")
        sys.stdout.flush()
        receipt.update(status="complete", exit=0)
        save(root, record, receipt)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError, Refused):
        if reserved_resume is not None and receipt["status"] == "preflight":
            save(sessions, resume, reserved_resume)
        if receipt["status"] == "complete":
            receipt["status"] = "completion-unconfirmed"
        receipt["exit"] = 1
        save(root, record, receipt)
        raise
    finally:
        resources.close()


def interrupted(signum, frame):
    raise Refused("dispatch interrupted")


def main():
    for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT, signal.SIGQUIT, signal.SIGALRM):
        signal.signal(sig, interrupted)
    try:
        sys.exit(run(*sys.argv[1:]))
    except Refused as exc:
        sys.exit("ask-agent: " + str(exc))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        sys.exit("ask-agent: metered call unavailable or incomplete; check the private receipt before any further dispatch")


if __name__ == "__main__":
    main()

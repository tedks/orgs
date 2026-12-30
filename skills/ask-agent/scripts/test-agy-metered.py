"""Exercise the installed-style bash entry point with a deterministic native CLI."""
import json
import os
import runpy
from pathlib import Path
import subprocess
import tempfile
import unittest
import uuid


ENTRY = Path(__file__).resolve().with_name("agent-query.sh")
MODEL = "gemini-4-neon-high"
FIXTURE = r'''#!/usr/bin/env python3
import json, os, sys, uuid
from pathlib import Path
home = Path.home()
operator = Path(__file__).resolve().parent
scenario = (operator/"scenario").read_text()
args = sys.argv[1:]
def emit(event):
    print(json.dumps(event), flush=True)
def log(kind):
    with (operator/"events").open("a") as f:
        print(kind, file=f)
def require(value):
    if not value:
        sys.exit(99)
if args == ["usage", "--json"]:
    if home != operator:
        require(home == operator/"state/ask-agent-agy/formal-quota-v1")
        require(Path.cwd() == home and not sys.stdin.read())
        require(all(Path(os.environ["XDG_"+k+"_HOME"]) == home/k.lower()
                    for k in ("CONFIG", "DATA", "STATE", "CACHE")))
        require("GOOGLE_GEMINI_BASE_URL" not in os.environ)
        require(not (home/".agents").exists())
    require("GEMINI_API_KEY" not in os.environ)
    log("probe")
    if scenario == "signed-out":
        sys.exit(1)
    buckets = [{"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0,
                "reset_time": "2099-01-01T00:00:00Z"},
               {"id":"gemini-5h", "window":"5h", "remaining_fraction":1}]
    if scenario in ("available", "disabled", "stale") or scenario.startswith("1."):
        buckets[0]["remaining_fraction"] = 0.7
    if scenario == "disabled":
        buckets[0]["disabled"] = True
    if scenario == "stale":
        buckets[0]["reset_time"] = "2000-01-01T00:00:00Z"
    if scenario == "oversize":
        buckets[0]["remaining_fraction"] = 10**400
    if scenario == "unknown":
        buckets = []
    if scenario == "expired":
        buckets[0]["reset_time"] = "2000-01-01T00:00:00Z"
    emit({"command":{"name":"usage","data":{"groups":[{"name":"Gemini Models","buckets":buckets}]}},
          "status":"SUCCESS"})
    sys.exit()
if args == ["--version"]:
    require("GEMINI_API_KEY" not in os.environ)
    require(home != operator and Path.cwd() == home)
    require(not any(var.startswith("XDG_") for var in os.environ))
    with (operator/"versions").open("a") as f:
        print("version", file=f)
    if (home.name.startswith("compat-") and scenario != "version") or scenario.startswith("1."):
        print(scenario if scenario.startswith("1.") else "1.6.5")
        sys.exit()
    print("1.5.27" if scenario == "version" else "1.5.26")
    sys.exit()
if args in (["--help"], ["help", "usage"]):
    require(home != operator and Path.cwd() == home and not sys.stdin.read())
    require("GEMINI_API_KEY" not in os.environ)
    if args[0] == "--help":
        print("  --agent\n  --model\n  --settings\n  --disable-slash-commands", file=sys.stderr)
        print("  --input-format text, stream-json", file=sys.stderr)
        print("  --output-format text" + ("" if scenario == "stream" else ", stream-json"), file=sys.stderr)
    else:
        print("  --json-schema" if scenario == "usage-flag" else "  --json  Output JSON")
    sys.exit()
log("init")
model = args[args.index("--model")+1]
agent = args[args.index("--agent")+1]
spec = json.loads(args[args.index("--settings")+1])
require("private prompt" not in repr(args) and "fixture-key" not in repr(args))
require("GOOGLE_GEMINI_BASE_URL" not in os.environ)
require(spec["modelProvider"] == ("" if scenario == "available" else "gemini"))
require(("GEMINI_API_KEY" in os.environ) == (scenario != "available"))
require(spec["toolPermission"] == "strict" and "command(*)" in spec["permissions"]["deny"])
require(Path(".agents/agents", agent+".md").is_file())
resume = "--conversation" in args
sid = args[args.index("--conversation")+1] if resume else str(uuid.uuid4())
if agent == "formal-diff-review":
    require(home != operator and Path.cwd().parent == home)
    require(all(Path(os.environ["XDG_"+kind+"_HOME"]).parent == home
                for kind in ("CONFIG", "DATA", "STATE", "CACHE")))
    require(not (home/".gemini/config/GEMINI.md").exists())
    require(not (home/".agents/skills/probe/SKILL.md").exists())
    require((Path(".git")/"HEAD").is_file())
    require("Formal frozen-diff review" in Path(".agents/agents", agent+".md").read_text())
    memory = home/".gemini/antigravity-cli/brain/canary"
    if resume:
        require(memory.read_text() == sid)
    else:
        require(not memory.exists())
        memory.parent.mkdir(parents=True)
        memory.write_text(sid)
    with (operator/"formal-workdirs").open("a") as f:
        print(Path.cwd(), file=f)
else:
    require(home == operator and not Path("AGENTS.md").exists())
emit({"event":"init","conversation_id":sid, "init":{"model":"other" if scenario=="model" else model,
      "agent":agent,"permission_mode":"strict"}})
msg = sys.stdin.readline()
if not msg:
    sys.exit()
require(json.loads(msg)["message"]["content"] == "private prompt")
log("dispatch")
print("fixture-key: private prompt", file=sys.stderr)
if scenario == "partial":
    sys.exit(27)
prior = 2 if resume else 0
def step(i, kind, **fields):
    emit({"event":"step_update","step_update":dict(conversation_id=sid,state="DONE",step_index=i,
                                                   step_type=kind,**fields)})
counts = dict(input_tokens=7, output_tokens=3, thinking_tokens=0, cache_read_tokens=2, total_tokens=10)
step(0 if scenario == "stale" else prior,"user_input")
if scenario=="tool":
    step(prior+1,"run_command")
step(prior+1,"agent_response", usage=None if scenario=="missing" else counts)
emit({"event":"result", "result":{"status":"SUCCESS", "conversation_id":sid, "num_turns":1+resume,
      "usage":{k:v*(1+resume) for k,v in counts.items()},"response":"fixture-key" if scenario=="leak" else "answer"}})
'''


class Metered(unittest.TestCase):
    def setUp(self):
        # A sandbox may map root-owned ancestors of the default temp dir
        # to an unknown uid. Use its designated private mount directly:
        # tempfile's automatic search can silently fall back to another path.
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get("AGY_TEST_TMPDIR"))
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        cli = self.home/"agy"
        cli.write_text(FIXTURE)
        cli.chmod(0o700)
        self.env = dict(HOME=str(self.home), PATH=str(self.home)+":"+os.environ["PATH"],
                        GEMINI_API_KEY="fixture-key", GOOGLE_GEMINI_BASE_URL="invalid",
                        XDG_STATE_HOME=str(self.home/"state"))
        self.sid = self.home/"sid"
        self.root = self.home/"state/ask-agent-agy"
        # Install the real entry point beside a harness that substitutes only
        # the immutable store root. Never consult an actual deployment.
        self.entry = self.home/"agent-query.sh"
        self.entry.write_bytes(ENTRY.read_bytes())
        self.entry.chmod(0o700)
        (self.home/"agy-metered.py").write_text(f"""
import importlib.util
from pathlib import Path
spec = importlib.util.spec_from_file_location("adapter", {str(ENTRY.with_name("agy-metered.py"))!r})
adapter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(adapter)
adapter.NIX_STORE = Path.home()
adapter.main()
""")
        self.binary = self.home/"reviewer"
        self.binary.write_text(FIXTURE)
        self.binary.chmod(0o700)
        self.profile = self.home/"profile"
        self.profile.symlink_to(self.binary)
        self.pin = self.home/"approval"
        self.pin.write_text(str(self.binary) + "\n")
        self.pin.chmod(0o600)
        self.env.update(AGY_REVIEWER_BINARY=str(self.profile), AGY_REVIEWER_APPROVAL=str(self.pin))

    def call(self, scenario, *options, mode="key", operator=True):
        (self.home/"scenario").write_text(scenario)
        context = ["--agy-operator"] if operator and "--agy-reviewer" not in options else []
        entry = self.entry if mode == "quota" and not context else ENTRY
        return subprocess.run([str(entry),"agy",*context,"--agy-route",mode,"-m",MODEL,"-S",str(self.sid),
                               *options,"private prompt"],env=self.env,capture_output=True)

    def counts(self):
        log = self.home/"events"
        return log.read_text().splitlines() if log.exists() else []

    def receipts(self):
        return [json.loads(p.read_bytes()) for p in self.root.glob("*.json")]

    def test_fresh_resume(self):
        self.assertEqual(self.call("ok").stdout,b"answer\n")
        sid = self.sid.read_text().strip()
        proc = self.call("ok","-r",sid)
        self.assertEqual((proc.returncode,proc.stdout),(0,b"answer\n"))
        self.assertEqual(self.sid.read_text().strip(),sid)
        self.assertEqual([r["usage"]["total_tokens"] for r in self.receipts()],[10,10])
        for p in self.root.glob("*.json"):
            self.assertEqual(p.stat().st_mode & 0o777,0o600)
            self.assertNotIn("private prompt",p.read_text())
            self.assertNotIn("fixture-key",p.read_text())

    def test_quota_selection(self):
        for scenario,route in (("ok","key"),("available","subscription")):
            with self.subTest(scenario=scenario):
                proc = self.call(scenario,mode="quota")
                self.assertEqual(proc.returncode,0,proc.stderr)
                call_id = proc.stderr.splitlines()[0].split()[-1].decode()
                self.assertEqual(json.loads((self.root/(call_id+".json")).read_bytes())["route"],route)
        self.assertEqual(self.counts(),["probe","init","dispatch"]*2)

    def test_formal_profile_resumes_without_adopting_ordinary_sessions(self):
        global_config = self.home/".gemini/config"
        global_config.mkdir(parents=True)
        (global_config/"GEMINI.md").write_text("operator-only-rule")
        skill = self.home/".agents/skills/probe"
        skill.mkdir(parents=True)
        (skill/"SKILL.md").write_text("operator-only-skill")
        self.assertEqual(self.call("ok").returncode, 0)
        ordinary = self.sid.read_text().strip()
        self.assertNotEqual(self.call("ok", "-r", ordinary, operator=False).returncode, 0)
        self.assertEqual(self.call("ok", operator=False).returncode, 0)
        formal = self.sid.read_text().strip()
        self.assertNotEqual(ordinary, formal)
        self.assertNotEqual(self.call("ok", "-r", formal).returncode, 0)
        self.assertEqual(self.call("ok", "--agy-reviewer", "-r", formal).returncode, 0)
        self.assertEqual(self.sid.read_text().strip(), formal)
        self.assertEqual(self.counts(), ["init", "dispatch"] * 3)
        workdirs = (self.home/"formal-workdirs").read_text().splitlines()
        self.assertEqual(len(workdirs), 2)
        self.assertEqual(workdirs[0], workdirs[1])
        self.assertTrue(Path(workdirs[0]).is_dir())
        completed = [r for r in self.receipts() if r.get("profile") and r["status"] == "complete"]
        self.assertEqual([r["usage"]["total_tokens"] for r in completed], [10, 10])
        self.assertEqual({r["profile_sha256"] for r in completed}, {Path(workdirs[0]).parent.parent.name})
        self.assertEqual({r["seat_id"] for r in completed}, {Path(workdirs[0]).parent.name})

    def test_formal_fresh_seats_do_not_share_native_memory(self):
        sids = []
        for _ in range(2):
            self.assertEqual(self.call("ok", operator=False).returncode, 0)
            sids.append(self.sid.read_text().strip())
        first, second = map(Path, (self.home/"formal-workdirs").read_text().splitlines())
        self.assertNotEqual(first, second)
        self.assertEqual(first.parent.parent, second.parent.parent)
        self.assertEqual(self.call("ok", "-r", sids[0], operator=False).returncode, 0)
        self.assertEqual(Path((self.home/"formal-workdirs").read_text().splitlines()[-1]), first)
        # A damaged first seat must leave the second SID and a fresh seat usable.
        (first/".git").rename(self.home/"displaced-first-git")
        self.assertNotEqual(self.call("ok", "-r", sids[0], operator=False).returncode, 0)
        self.assertEqual(self.call("ok", "-r", sids[1], operator=False).returncode, 0)
        self.assertEqual(self.call("ok", operator=False).returncode, 0)
        self.assertEqual(self.counts(), ["init", "dispatch"] * 5)

    def test_formal_resume_rejects_unverified_or_malformed_seat_binding(self):
        self.assertEqual(self.call("ok", operator=False).returncode, 0)
        first = self.sid.read_text().strip()
        self.assertEqual(self.call("ok", operator=False).returncode, 0)
        second = self.sid.read_text().strip()
        binding = self.root/"sessions"/first
        actual = json.loads(binding.read_bytes())
        unrelated = json.loads((self.root/"sessions"/second).read_bytes())["seat_id"]
        for contents, diagnostic in (
            (json.dumps(actual | {"seat_id": "../../outside"}), b"invalid formal reviewer seat binding"),
            (json.dumps(actual | {"seat_id": unrelated}), b"invalid formal reviewer seat binding"),
            (json.dumps({k: v for k, v in actual.items() if k != "seat_id"}), b"invalid formal reviewer seat binding"),
            ("not JSON", b"malformed session binding or receipt"),
            ("[]", b"malformed session binding or receipt"),
        ):
            with self.subTest(contents=contents):
                binding.write_text(contents)
                result = self.call("ok", "-r", first, operator=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(diagnostic, result.stderr)
                self.assertEqual(self.counts(), ["init", "dispatch"] * 2)

    def test_formal_resume_rejects_symlinked_or_malformed_receipt(self):
        self.assertEqual(self.call("ok", operator=False).returncode, 0)
        sid = self.sid.read_text().strip()
        receipt = next(self.root.glob("*.json"))
        displaced = receipt.rename(self.home/"displaced-receipt")
        receipt.symlink_to(displaced)
        result = self.call("ok", "-r", sid, operator=False)
        self.assertIn(b"unavailable or unsafe session binding or receipt", result.stderr)
        self.assertNotEqual(result.returncode, 0)
        receipt.unlink()
        displaced.rename(receipt)
        receipt.write_text("{")
        result = self.call("ok", "-r", sid, operator=False)
        self.assertIn(b"malformed session binding or receipt", result.stderr)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.sid.read_text().strip(), sid)
        self.assertEqual(self.counts(), ["init", "dispatch"])

    def test_formal_resume_requires_matching_policy_digest(self):
        self.assertEqual(self.call("ok", operator=False).returncode, 0)
        sid = self.sid.read_text().strip()
        binding = self.root/"sessions"/sid
        previous = json.loads(binding.read_bytes())
        previous["profile_sha256"] = "0" * 64
        binding.write_text(json.dumps(previous))
        proc = self.call("ok", "-r", sid, operator=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(self.counts(), ["init", "dispatch"])
        self.assertEqual(self.sid.read_text().strip(), sid)

    def create_quota_home(self):
        # parents=True only applies the requested mode to the leaf.
        for path in (self.root.parent, self.root, self.root/"formal-quota-v1"):
            path.mkdir(mode=0o700)

    def test_formal_subscription_refuses_before_startup(self):
        self.sid.write_text("existing\n")
        self.create_quota_home()
        for mode, scenario in (("subscription", "ok"), ("quota", "available")):
            with self.subTest(mode=mode):
                result = self.call(scenario, "--agy-reviewer", mode=mode)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"formal subscription unavailable", result.stderr)
                self.assertEqual(result.stdout, b"")
                self.assertEqual(self.sid.read_text(), "existing\n")
                if mode == "subscription":
                    self.assertFalse((self.home/"versions").exists())
                    self.assertFalse((self.root/"formal-review-v1").exists())
        self.assertEqual(self.counts(), ["probe"])
        self.assertEqual((self.home/"versions").read_text().splitlines(), ["version"])
        self.assertTrue(all(r["route"] == "subscription" and r["usage"] is None
                            and len(r["profile_sha256"]) == 64
                            and r["status"] == "preflight" for r in self.receipts()))

    def test_formal_quota_pins_one_executable_before_startup(self):
        self.create_quota_home()
        def refused():
            result = self.call("available", mode="quota", operator=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((self.home/"versions").exists())
            self.assertEqual(self.counts(), [])

        # A valid operator agy on PATH must not mask any of these failures.
        self.env["AGY_REVIEWER_BINARY"] = ""
        refused()
        self.env["AGY_REVIEWER_BINARY"] = str(self.profile)
        self.pin.chmod(0o644)
        refused()
        self.pin.chmod(0o600)
        self.pin.write_text(str(self.home/"agy"))
        refused()
        self.pin.write_text(str(self.binary))
        self.binary.chmod(0o600)
        refused()
        self.binary.chmod(0o700)
        self.pin.rename(self.home/"target")
        refused()
        self.pin.symlink_to(self.home/"target")
        refused()
        self.pin.unlink()
        (self.home/"target").rename(self.pin)
        self.profile.unlink()
        refused()
        self.profile.symlink_to(ENTRY)
        self.pin.write_text(str(ENTRY))
        refused()
        self.profile.unlink()
        self.profile.symlink_to(self.binary)
        self.pin.write_text(str(self.binary))
        (self.home/"agy").unlink()
        result = self.call("available", mode="quota", operator=False)
        self.assertIn(b"pending effective policy verification", result.stderr)
        self.assertEqual(self.counts(), ["probe"])

    def test_formal_quota_never_selects_key_or_submits(self):
        self.create_quota_home()
        scenarios = ("ok", "unknown", "expired", "disabled", "stale", "signed-out")
        for scenario in scenarios:
            result = self.call(scenario, mode="quota", operator=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(result.stdout)
        self.assertEqual(self.counts(), ["probe"] * len(scenarios))
        self.assertTrue(all(r["route"] is None and r["status"] == "preflight"
                            for r in self.receipts()))

    def test_formal_quota_rechecks_cli_contract_on_patch_changes(self):
        self.create_quota_home()
        self.assertNotEqual(self.call("1.6.5", "--agy-reviewer", mode="key").returncode, 0)
        for scenario in ("1.5.26", "1.5.32", "1.6.4", "1.6.05", "1.6.5-rc", "1.7.0",
                         "stream", "usage-flag"):
            result = self.call(scenario, "--agy-reviewer", mode="quota")
            self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.counts(), [])
        for patch in ("1.6.5", "1.6.6", "1.6.12"):
            result = self.call(patch, "--agy-reviewer", mode="quota")
            self.assertIn(b"pending effective policy verification", result.stderr)
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(any(r.get("cli_version") == patch for r in self.receipts()))
        self.assertEqual(self.counts(), ["probe"] * 3)

    def test_formal_quota_never_falls_back_to_operator_home(self):
        for case in ("missing", "symlink", "public", "operator-config"):
            profile = self.root/"formal-quota-v1"
            if case == "symlink":
                profile.symlink_to(self.home, target_is_directory=True)
            if case == "public":
                profile.unlink()
                profile.mkdir()
                profile.chmod(0o755)
            if case == "operator-config":
                profile.chmod(0o700)
                (profile/".gemini").symlink_to(self.home, target_is_directory=True)
            result = self.call("available", "--agy-reviewer", mode="quota")
            self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.counts(), [])

    def test_gemini_cli_is_not_a_dispatch_target(self):
        result = subprocess.run([str(ENTRY), "gemini", "private prompt"], env=self.env,
                                capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"Unknown agent", result.stderr)
        self.assertEqual(self.counts(), [])

    def test_reviewer_rule_is_finish_only(self):
        helper = runpy.run_path(str(ENTRY.with_name("agy-metered.py")))
        rule = helper["reviewer_agent"]()
        header, body = rule.split(b"\n---\n")
        self.assertEqual(header.splitlines()[4:],
                         [b"subagent: false", b"tools: [finish]", b"commandExecutionPolicy: off",
                          b"inheritMcp: false", b"inheritScopes: none"])
        self.assertEqual(body, ENTRY.with_name("agy-reviewer-rule.md").read_bytes())

    def test_legacy_unmetered_review_refuses_without_startup(self):
        prompt = self.home/"prompt"
        prompt.write_text("private prompt")
        self.sid.write_text("existing\n")
        proc = subprocess.run([str(ENTRY), "agy", "-d", str(self.home), "-f", str(prompt),
                               "-S", str(self.sid)], env=self.env, capture_output=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(b"formal agy requires --agy-route", proc.stderr)
        self.assertEqual(self.counts(), [])
        self.assertEqual(self.sid.read_text(), "existing\n")

    def test_formal_review_refuses_unqualified_native_version(self):
        for mode in ("key", "quota"):
            with self.subTest(mode=mode):
                result = self.call("version", mode=mode, operator=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"requires qualified agy", result.stderr)
                self.assertFalse((self.root/"formal-review-v1").exists())
        self.assertEqual((self.home/"versions").read_text().splitlines(), ["version", "version"])
        self.assertEqual(self.counts(), [])

    def test_formal_review_refuses_a_changed_workspace_rule(self):
        self.assertEqual(self.call("ok", "--agy-reviewer").returncode, 0)
        sid = self.sid.read_text().strip()
        workspace = Path((self.home/"formal-workdirs").read_text().strip())
        profile = workspace/".agents/agents/formal-diff-review.md"
        profile.write_text(profile.read_text() + "\nUnexpected reviewer instruction.\n")
        result = self.call("ok", "--agy-reviewer", "-r", sid)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"formal reviewer profile changed", result.stderr)
        self.assertEqual(self.sid.read_text().strip(), sid)
        self.assertEqual(self.counts(), ["init", "dispatch"])

    def test_formal_warm_resume_validates_workspace_and_home(self):
        changes = (
            ("missing-workspace", "workspace", "remove"),
            ("missing-git", "workspace/.git", "remove"),
            ("missing-refs", "workspace/.git/refs", "remove"),
            ("missing-objects", "workspace/.git/objects", "remove"),
            ("altered-head", "workspace/.git/HEAD", "alter"),
            ("linked-head", "workspace/.git/HEAD", "link"),
            ("linked-agents", "workspace/.agents/agents", "link"),
            ("extra-workspace-rule", "workspace/AGENTS.md", "add"),
            ("extra-home-skill", ".gemini/config/skills/fixture/SKILL.md", "add"),
            ("extra-native-settings", ".gemini/antigravity-cli/settings.json", "add"),
            ("extra-xdg-config", "config/extra", "add"),
        )
        for name, relative, operation in changes:
            with self.subTest(name=name):
                self.env["XDG_STATE_HOME"] = str(self.home/name)
                self.assertEqual(self.call("ok", operator=False).returncode, 0)
                sid = self.sid.read_text().strip()
                profiled_workspace = (self.home/"formal-workdirs").read_text().splitlines()[-1]
                target = Path(profiled_workspace).parent/relative
                if operation in {"remove", "link"}:
                    displaced = target.rename(self.home/("displaced-" + name))
                    if operation == "link":
                        target.symlink_to(displaced)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text("injected reviewer context")
                prior = self.counts()
                result = self.call("ok", "-r", sid, operator=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, b"")
                self.assertEqual(self.sid.read_text().strip(), sid)
                self.assertEqual(self.counts(), prior)
                if operation == "remove":
                    self.assertFalse(target.exists())

    def test_quota_refusals(self):
        for scenario in ("unknown","expired","oversize"):
            self.assertNotEqual(self.call(scenario,mode="quota").returncode,0)
        self.assertEqual(self.counts(),["probe"]*3)

    def test_wrong_model_before_prompt(self):
        self.assertNotEqual(self.call("model").returncode,0)
        self.assertEqual(self.counts(),["init"])
        self.assertEqual(self.sid.read_bytes(),b"")

    def test_post_submission_failures(self):
        for i,scenario in enumerate(("partial","missing","tool","leak"),1):
            result = self.call(scenario)
            self.assertNotEqual(result.returncode,0)
            self.assertEqual(result.stdout,b"")
            self.assertNotIn(b"fixture-key",result.stderr)
            self.assertNotIn(b"private prompt",result.stderr)
            self.assertEqual(self.counts().count("dispatch"),i)
            self.assertEqual(self.sid.read_bytes(),b"")

    def test_ambiguous_resume_stays_held(self):
        self.assertEqual(self.call("ok").returncode,0)
        sid = self.sid.read_text().strip()
        self.assertNotEqual(self.call("partial","-r",sid).returncode,0)
        self.assertNotEqual(self.call("ok","-r",sid).returncode,0)
        self.assertEqual(self.counts().count("dispatch"),2)

    def test_old_turn_is_not_current_usage(self):
        self.assertEqual(self.call("ok").returncode,0)
        result = self.call("stale","-r",self.sid.read_text().strip())
        self.assertNotEqual(result.returncode,0)
        self.assertEqual(result.stdout,b"")

    def test_insecure_binding(self):
        self.assertEqual(self.call("ok").returncode,0)
        sid = self.sid.read_text().strip()
        binding = self.root/"sessions"/sid
        original = binding.rename(self.home/"saved")
        binding.symlink_to(original)
        self.assertNotEqual(self.call("ok","-r",sid).returncode,0)
        self.assertEqual(self.counts().count("dispatch"),1)

    def test_resume_requires_terminal_receipt_before_init(self):
        self.assertEqual(self.call("ok").returncode,0)
        sid = self.sid.read_text().strip()
        record = next(self.root.glob("*.json"))
        receipt = json.loads(record.read_bytes())
        receipt["status"] = "submitted-outcome-unknown"
        record.write_text(json.dumps(receipt))
        self.assertNotEqual(self.call("ok","-r",sid).returncode,0)
        self.assertEqual(self.counts(),["init","dispatch"])

    def test_receipt_writes_stay_with_open_directory(self):
        api = runpy.run_path(str(ENTRY.with_name("agy-metered.py")))
        store = self.home/"ledger"
        with api["private_dir"](store) as directory:
            original = store.rename(self.home/"original")
            store.mkdir()
            api["save"](directory, "receipt.json", {"exit": 0})
            self.assertEqual(json.loads((original/"receipt.json").read_bytes()), {"exit": 0})
            self.assertFalse((store/"receipt.json").exists())

    def test_closed_answer_stream_clears_session_output(self):
        (self.home/"scenario").write_text("ok")
        read_end, write_end = os.pipe()
        os.close(read_end)
        with os.fdopen(write_end, "wb") as output:
            result = subprocess.run([str(ENTRY), "agy", "--agy-operator", "--agy-route", "key", "-m", MODEL,
                                     "-S", str(self.sid), "private prompt"],
                                    env=self.env, stdout=output, stderr=subprocess.PIPE)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.sid.read_bytes(), b"")
        self.assertEqual(self.counts().count("dispatch"), 1)
        self.assertEqual(self.receipts()[0]["usage"]["total_tokens"], 10)

    def test_preconditions(self):
        self.sid.write_text("prior\n")
        self.assertNotEqual(self.call("ok","-d",str(self.home)).returncode,0)
        self.assertNotEqual(self.call("ok","-r",str(uuid.uuid4())).returncode,0)
        del self.env["GEMINI_API_KEY"]
        self.assertNotEqual(self.call("ok").returncode,0)
        self.assertEqual(self.counts(),[])
        self.assertEqual(self.sid.read_text(), "prior\n")


if __name__ == "__main__":
    unittest.main()

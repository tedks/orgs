#!/usr/bin/env python3
"""Check the audited runtime files, command layout and CLI contracts."""
import ast
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from test_token_usage import Env, tu

HERE = Path(__file__).absolute().parent
USAGE = HERE.parent
ROOT = USAGE.parents[2]
PROGRAMS = {"calibrate.py", "claude_panel.py", "quota_contract.py", "quota_service.py", "token_usage.py", "tripwire.py"}


def posture_reader():
    # Load the consumer's exact validator without starting its MCP server.
    source = HERE / "harness-posture-source.py"
    module = ast.parse(source.read_bytes(), filename=str(source))
    reader, = (node for node in module.body
               if isinstance(node, ast.FunctionDef) and node.name == "_read_usage_posture")
    namespace = {"json": json, "subprocess": subprocess}
    code = compile(ast.Module(body=[reader], type_ignores=[]), str(source), "exec")
    exec(code, namespace)
    return namespace[reader.name]


class Boundaries(unittest.TestCase):
    def test_program_files_match_the_audited_pins(self):
        # Regenerate from the approved source with sha256sum on PROGRAMS.
        pins = [line.split() for line in (HERE / "program-files.sha256").read_text().splitlines()]
        self.assertCountEqual([name for _, name in pins], PROGRAMS)
        for expected, name in pins:
            with self.subTest(name=name):
                self.assertEqual(hashlib.sha256((USAGE / name).read_bytes()).hexdigest(), expected)

    def test_entry_points_run_through_symlink_from_unrelated_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            link = root / "selected"
            link.symlink_to(USAGE, target_is_directory=True)
            cwd = root / "unrelated"
            cwd.mkdir()
            config = root / "missing.toml"
            env = {"HOME": str(root), "PATH": os.environ["PATH"],
                   "AGENT_SKILLS_ROOT": str(cwd), "PYTHONDONTWRITEBYTECODE": "1"}
            cases = [
                ("token_usage.py", ("snapshot", "--no-scan"), "schema", "quota-snapshot/1"),
                ("tripwire.py", ("status", "--json"), "incidents", {}),
                ("calibrate.py", ("report", "--json"), "samples", 0),
            ]
            for program, args, key, expected in cases:
                with self.subTest(program=program):
                    result = subprocess.run(
                        [link / program, "--config", config, *args], cwd=cwd, env=env,
                        capture_output=True, text=True, timeout=10, check=True,
                    )
                    self.assertEqual(json.loads(result.stdout)[key], expected)

    def test_real_cli_output_passes_the_consumers(self):
        from importlib.util import module_from_spec, spec_from_file_location

        path = ROOT / "tools/quota_reset/monitor.py"
        spec = spec_from_file_location("quota_reset_monitor", path)
        monitor = module_from_spec(spec)
        spec.loader.exec_module(monitor)

        env = Env()
        self.addCleanup(env.close)
        observed = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(seconds=5)
        scopes = {"openai": "fixture-codex", "anthropic": "fixture-claude"}
        with open(env.config, "a", encoding="utf-8") as config:
            config.write('\n[quota.account_scopes]\nopenai = "fixture-codex"\nanthropic = "fixture-claude"\n')

        state = tu.empty_state()
        tu.update_meter_bindings(state, tu.load_config(env.config), observed - timedelta(minutes=1))
        for name, percent, minutes in [
            ("openai", 19, 10080), ("anthropic.seven_day", 37, 10080),
            ("anthropic.five_hour", 41, 300),
        ]:
            provider = name.split(".")[0]
            state["meters"][name] = {
                "account_scope": scopes[provider],
                "account_epoch": state["meter_bindings"][provider]["epoch"],
                "observed": tu.iso(observed),
                "resets_at": tu.iso(observed + timedelta(minutes=minutes // 2)),
                "source": "synthetic-meter",
                "used_percent": percent,
                "window_minutes": minutes,
            }
        store = tu.Store(env.cfg)
        store.ensure()
        tu.atomic_write(store.state_path, state)
        bindir = Path(env.root) / "bin"
        bindir.mkdir()
        token_usage = bindir / "token-usage"
        token_usage.symlink_to(USAGE / "token_usage.py")
        cli_env = {"HOME": env.home, "PATH": str(bindir) + os.pathsep + os.environ["PATH"],
                   "TOKEN_USAGE_CONFIG": env.config, "PYTHONDONTWRITEBYTECODE": "1"}
        with patch.dict(os.environ, cli_env, clear=True):
            posture = posture_reader()()
            self.assertEqual(posture["used_percent"], {"openai": 19, "anthropic": 37})
            self.assertFalse(posture["staleness"]["stale"])
            result = subprocess.run(
                [token_usage, "meters", "--check", "--json"], check=True,
                capture_output=True, text=True, timeout=10,
            )
        meters = json.loads(result.stdout)
        self.assertEqual(meters.keys(), state["meters"].keys())
        for name, meter in meters.items():
            with self.subTest(meter=name):
                actual = monitor.valid_reading(name, meter, datetime.now(timezone.utc))
                self.assertIsNotNone(actual)
                self.assertEqual(actual["account_scope"], state["meters"][name]["account_scope"])
                self.assertEqual(actual["account_epoch"], state["meters"][name]["account_epoch"])
                self.assertEqual(actual["used_percent"], state["meters"][name]["used_percent"])


if __name__ == "__main__":
    unittest.main()

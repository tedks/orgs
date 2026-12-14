#!/usr/bin/env python3
"""Exercise ordinary launches against a real, disposable tmux server."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time


def main():
    if "TEST_SRCDIR" in os.environ:
        skills = Path(os.environ["TEST_SRCDIR"]) / os.environ["TEST_WORKSPACE"] / "skills"
    else:
        skills = Path(__file__).resolve().parents[2]
    # Keep the Unix socket path short even in a deep Bazel sandbox.
    with tempfile.TemporaryDirectory(prefix="orgs-spawn-index-", dir="/tmp") as temp:
        root = Path(temp)
        socket = root / "tmux"
        config = root / "agents.toml"
        config.touch()

        # The shell config loader follows symlinks to find its dependencies.
        # Materialize the declared runfiles so it stays inside the fixture.
        for relative in (
            "spawn-agent/scripts/agent-spawn.sh",
            "spawn-agent/scripts/tmux-ctx.sh",
            "_shared/config.sh",
            "_shared/agent_skills_config.py",
        ):
            destination = root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(skills / relative, destination)
        spawn = root / "spawn-agent/scripts/agent-spawn.sh"

        env = dict(os.environ, SPAWN_TMUX_SOCKET=str(socket),
                   AGENT_SKILLS_CONFIG=str(config), PYTHONDONTWRITEBYTECODE="1")
        env.pop("TMUX", None)
        env.pop("TMUX_PANE", None)

        def run(*args):
            return subprocess.check_output(args, env=env, text=True, timeout=10).strip()

        def tmux(*args):
            return run("tmux", "-S", str(socket), *args)

        codex = root / "codex-fixture"
        codex.write_text(
            '#!/bin/sh\n'
            'if [ "$1" = --help ]; then exit 0; fi\n'
            'printf "spawn-index-fixture-ready %s\\n" "$PWD"\n'
            'exec sleep 60\n'
        )
        codex.chmod(0o700)
        try:
            print(run("tmux", "-V"), flush=True)
            # The fixture needs only bare tmux. Byobu's startup janitor
            # can touch per-user runtime state outside the private socket.
            tmux("-f", "/dev/null", "new-session", "-d", "-s", "collision", "-n",
                 "collision", "exec sleep 60")
            tmux("new-window", "-d", "-t", "collision:4", "-n", "occupied", "exec sleep 60")
            tmux("select-window", "-t", "collision:4")
            listing = ("list-windows", "-t", "=collision", "-F",
                       "#{window_index} #{window_name} #{window_active} #{pane_id}")
            before = [row.split() for row in tmux(*listing).splitlines()]
            assert [row[:3] for row in before] == [["0", "collision", "0"], ["4", "occupied", "1"]], before
            print(f"Occupied windows before launch: {before}", flush=True)

            print(run(str(spawn), "collision:worker", "codex", temp, "--codex-bin", str(codex)))
            after = [row.split() for row in tmux(*listing).splitlines()]
            assert [(row[0], row[1]) for row in after] == [
                ("0", "collision"), ("1", "worker"), ("4", "occupied"),
            ], after
            assert [after[0][3], after[2][3]] == [row[3] for row in before], after
            pane = after[1][3]
            deadline = time.monotonic() + 3
            while f"spawn-index-fixture-ready {temp}" not in tmux("capture-pane", "-p", "-t", pane):
                assert time.monotonic() < deadline, "launched Codex fixture never became ready"
                time.sleep(0.05)
            print(f"PASS: Codex fixture ready at collision:1 {pane}, with original panes intact")
        finally:
            if socket.is_socket():
                subprocess.run(
                    ["tmux", "-S", str(socket), "kill-server"], env=env,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=10, check=False,
                )


if __name__ == "__main__":
    main()

#!/usr/bin/env bash
set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1
# Bazel places this entrypoint at the package root; direct execution leaves it
# beside the Python suite in scripts/.
here="$(dirname "$0")"
if [[ -f "$here/scripts/test-tmux-message.py" ]]; then
    here="$here/scripts"
fi
python3 "$here/test-tmux-message.py"
exec python3 "$here/test-tmux-response-frame.py"

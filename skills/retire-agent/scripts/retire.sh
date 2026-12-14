#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
if (( $# == 1 )) && [[ "$1" == /* ]]; then
    exec python3 "$SCRIPT_DIR/retire.py" --verify-attested-exit "$1"
fi
exec python3 "$SCRIPT_DIR/retire.py" "$@"

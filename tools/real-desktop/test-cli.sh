#!/usr/bin/env bash
set -euo pipefail

exec node --test "$(dirname "$0")/test-cli.cjs"

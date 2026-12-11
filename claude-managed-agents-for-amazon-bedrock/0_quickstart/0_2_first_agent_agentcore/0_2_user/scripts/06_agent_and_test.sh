#!/usr/bin/env bash
# Step 6. Create the agent and ask it one question on your runtime, as the app caller role.
source "$(dirname "$0")/lib.sh"
PY="$QS_DIR/.venv/bin/python"

step "Agent"
"$PY" "$QS_DIR/scripts/cma.py" create-agent

step "Smoke test"
"$PY" "$QS_DIR/scripts/cma.py" chat --once "Run: uname -m; id -u; pwd. Then tell me in one sentence where you are running."

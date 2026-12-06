#!/usr/bin/env bash
# skill: internal (run by hooks and adapters, not by the agent)
# Stable compatibility entrypoint; session policy lives in the shared Python core.
SCRIPT_DIR=$(CDPATH= cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
source "$SCRIPT_DIR/python-launcher.sh"
planning_exec_python "$SCRIPT_DIR/session_state.py" "$@"

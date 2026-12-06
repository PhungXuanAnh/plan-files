#!/usr/bin/env bash
# Shared PreToolUse ownership, restore-readiness, and maintenance gate.
# The policy lives in hook_pre_tool.py and runs inside the correlated tool lifecycle.
source "$(dirname -- "${BASH_SOURCE[0]}")/python-launcher.sh"
planning_exec_python "$(dirname -- "${BASH_SOURCE[0]}")/hook_lifecycle.py" pre "$@"

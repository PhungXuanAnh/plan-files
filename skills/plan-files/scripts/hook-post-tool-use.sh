#!/usr/bin/env bash
# plan-files: canonical PostToolUse hook entrypoint. The policy lives in
# hook_post_tool.py and runs inside the correlated tool lifecycle.
source "$(dirname -- "${BASH_SOURCE[0]}")/python-launcher.sh"
planning_exec_python "$(dirname -- "${BASH_SOURCE[0]}")/hook_lifecycle.py" post "$@"

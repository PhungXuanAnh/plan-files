#!/usr/bin/env bash
# Shared UserPromptSubmit entrypoint: PROVIDER REPO_ROOT BIND_TOOL. Policy: hook_prompt.py.
source "$(dirname -- "${BASH_SOURCE[0]}")/python-launcher.sh"
planning_exec_python "$(dirname -- "${BASH_SOURCE[0]}")/hook_prompt.py" submit "$@"

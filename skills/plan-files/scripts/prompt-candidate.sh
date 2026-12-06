#!/usr/bin/env bash
# skill: internal (run by hooks and adapters, not by the agent)
# Suspend any prior lease and print candidate identity for an adapter to wrap:
# PROVIDER BIND_TOOL, provider JSON on stdin. Policy: hook_prompt.py.
source "$(dirname -- "${BASH_SOURCE[0]}")/python-launcher.sh"
planning_exec_python "$(dirname -- "${BASH_SOURCE[0]}")/hook_prompt.py" candidate "$@"

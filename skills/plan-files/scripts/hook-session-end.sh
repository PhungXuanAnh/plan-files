#!/usr/bin/env bash
# Session closure releases authority without completing plan items.
source "$(dirname -- "${BASH_SOURCE[0]}")/python-launcher.sh"
planning_exec_python "$(dirname -- "${BASH_SOURCE[0]}")/hook_lifecycle.py" end "$@"

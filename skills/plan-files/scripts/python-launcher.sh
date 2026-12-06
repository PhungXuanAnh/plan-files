#!/usr/bin/env bash
# skill: internal (run by hooks and adapters, not by the agent)
# Run a skill script with the first python3 on PATH that is not a version-manager
# shim. A pyenv/asdf shim spends ~45 ms in its own scripts before Python starts,
# and every hook event starts Python; the hooks use only the standard library.
# -S skips site-packages setup (~10 ms) that stdlib-only scripts never use.
# PWF_PYTHON overrides the choice.
#
#   python-launcher.sh SCRIPT [ARGS...]                 run directly
#   source python-launcher.sh; planning_exec_python SCRIPT [ARGS...]

planning_exec_python() {
    local python=${PWF_PYTHON:-} directory
    if [ -z "$python" ]; then
        python=python3
        local IFS=:
        local -
        set -f  # PATH entries are directories, never glob patterns
        for directory in $PATH; do
            directory=${directory:-.}
            case "${directory%/}" in */shims) continue ;; esac
            if [ -f "$directory/python3" ] && [ -x "$directory/python3" ]; then
                python="$directory/python3"
                break
            fi
        done
    fi
    exec "$python" -S "$@"
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    planning_exec_python "$@"
fi

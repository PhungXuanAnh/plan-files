#!/bin/bash
# plan-files: shell API for provider scripts that still run in Bash. The hook
# policies run in Python (hook_lifecycle.py, hook_prompt.py); every function
# here only names paths or delegates to the Python core. Source; do not execute.
#
# Provides:
#   planning_skill_dir                — absolute installed skills/plan-files directory
#   planning_script_path NAME         — absolute path of a skill script for messages
#   planning_doc_path RELPATH         — absolute path of SKILL.md or a references/ file
#   planning_helper_command NAME      — how a message spells a helper: global name or python3 PATH
#   planning_bind_command PROVIDER TOOL — how a message spells the bind adapter: global name or bash PATH
#   planning_plan_file DIR            — the authoritative plan file of a task directory
#   planning_log_dir                  — print this machine's hook log dir for a state-accepting root
#   current_phase_pointer PLAN_FILE   — print only a valid exact `Phase N` pointer
#   count_phases PLAN_FILE            — set TOTAL COMPLETE IN_PROGRESS PENDING BLOCKED DEFERRED
#   check_task_plan_format PLAN_FILE  — echo every format issue code, one per line
#   planning_item_context PLAN_FILE   — print contracted item state as compact JSON
#   planning_progress_fingerprint FILE — print semantic plan progress fingerprint
#   planning_assert_finalizable PLAN_FILE [ROOT] — print FINALIZABLE or the blocking issue
#   planning_file_budget_warning DIR  — echo line/byte/scope warning when needed
#   planning_handoff_warning DIR      — echo warning when optional handoff.md is stale

_PWF_SCRIPTS=$(CDPATH= cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

# planning_python SCRIPT [ARGS...] — run a skill script without a version-manager shim.
planning_python() {
    bash "$_PWF_SCRIPTS/python-launcher.sh" "$@"
}

# Messages must name paths the agent can act on directly; a bare script name makes it guess or search.
planning_skill_dir() {
    (CDPATH= cd -P -- "$_PWF_SCRIPTS/.." 2>/dev/null && printf '%s' "$PWD")
}

planning_script_path() {
    printf '%s/scripts/%s' "$(planning_skill_dir)" "${1:-}"
}

planning_doc_path() {
    printf '%s/%s' "$(planning_skill_dir)" "${1:-}"
}

# planning_global_command NAME TARGET — print NAME when it is on PATH and runs
# exactly TARGET, so a look-alike earlier on PATH is never advertised.
planning_global_command() {
    local _found
    _found=$(command -v -- "$1" 2>/dev/null) || return 1
    [ "$(readlink -f -- "$_found")" = "$(readlink -f -- "$2")" ] || return 1
    printf '%s' "$1"
}

planning_helper_command() {
    local _path _quoted
    _path=$(planning_script_path "$1")
    planning_global_command "$1" "$_path" && return 0
    printf -v _quoted '%q' "$_path"
    printf 'python3 %s' "$_quoted"
}

planning_bind_command() {
    local _quoted
    planning_global_command "pwf-bind-$1" "$2" && return 0
    printf -v _quoted '%q' "$2"
    printf 'bash %s' "$_quoted"
}

planning_plan_file() {
    planning_python "$_PWF_SCRIPTS/plan_paths.py" "${1:-.}"
}

# planning_log_dir — create and print this machine's hook log directory for the
# root in $PWD, only when that root accepts plan state, so a stray fallback root
# leaves nothing behind.
planning_log_dir() {
    local _dir
    bash "$_PWF_SCRIPTS/resolve-project-root.sh" --accepts-state "$PWD" || return 1
    _dir=$(planning_python "$_PWF_SCRIPTS/machine_state.py" hook-logs "$PWD") || return 1
    mkdir -p "$_dir" 2>/dev/null && printf '%s' "$_dir"
}

current_phase_pointer() {
    planning_python "$_PWF_SCRIPTS/hook_plan_checks.py" current-phase "${1:-}" 2>/dev/null
}

count_phases() {
    read TOTAL COMPLETE IN_PROGRESS PENDING BLOCKED DEFERRED <<EOF
$(planning_python "$_PWF_SCRIPTS/hook_plan_checks.py" count-phases "${1:-}" 2>/dev/null)
EOF
    : "${TOTAL:=0}" "${COMPLETE:=0}" "${IN_PROGRESS:=0}" "${PENDING:=0}" "${BLOCKED:=0}" "${DEFERRED:=0}"
}

check_task_plan_format() {
    planning_python "$_PWF_SCRIPTS/hook_plan_checks.py" format-issues "${1:-}"
}

planning_item_context() {
    planning_python "$_PWF_SCRIPTS/plan_state.py" context "${1:-}" 2>/dev/null
}

planning_progress_fingerprint() {
    planning_python "$_PWF_SCRIPTS/plan_state.py" fingerprint "${1:-}" 2>/dev/null
}

planning_assert_finalizable() {
    local _plan_file="${1:-}" _project_root="${2:-}"
    if [ -n "$_project_root" ]; then
        planning_python "$_PWF_SCRIPTS/plan_state.py" assert-finalizable "$_plan_file" --project-root "$_project_root" 2>/dev/null
    else
        planning_python "$_PWF_SCRIPTS/plan_state.py" assert-finalizable "$_plan_file" 2>/dev/null
    fi
}

planning_file_budget_warning() {
    planning_python "$_PWF_SCRIPTS/hook_plan_checks.py" budget-warning "${1:-}" 2>/dev/null || true
}

planning_handoff_warning() {
    planning_python "$_PWF_SCRIPTS/hook_plan_checks.py" handoff-warning "${1:-}" 2>/dev/null || true
}

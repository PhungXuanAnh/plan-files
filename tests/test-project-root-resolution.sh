#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
RESOLVER="$REPO_ROOT/skills/plan-files/scripts/resolve-project-root.sh"
CHECKPOINT_TOOL="$REPO_ROOT/skills/plan-files/scripts/plan_checkpoint.py"
TEST_DIR=$(mktemp -d)
trap 'rm -rf "$TEST_DIR"' EXIT
# Session leases and hook logs live under XDG_STATE_HOME; keep them out of the real home.
export XDG_STATE_HOME="$TEST_DIR/state"

unset CLAUDE_PROJECT_DIR
fail() { printf 'FAIL: %s\n' "$1" >&2; exit 1; }
assert_eq() { [ "$1" = "$2" ] || fail "$3 (expected '$2', got '$1')"; }

# --- Tier 2 fallback: real git submodule, no .plan-files anywhere ------
SUB="$TEST_DIR/sub"
mkdir -p "$SUB"
(cd "$SUB" && git init -q && git commit -q --allow-empty -m init)
WS1="$TEST_DIR/ws1"
git init -q "$WS1"
(cd "$WS1" && git -c protocol.file.allow=always submodule add -q "$SUB" mod && git commit -q -m add)
assert_eq "$(bash "$RESOLVER" "$WS1/mod")" "$WS1" \
    "submodule cwd must resolve to the superproject root, not the submodule's own toplevel"

# --- Tier 1: plain non-git folder with independent repo checkouts, only the
#     outer folder has a .plan-files pointer ----------------------------
WS2="$TEST_DIR/ws2"
mkdir -p "$WS2/repoA"
(cd "$WS2/repoA" && git init -q && git commit -q --allow-empty -m init)
printf 'SOME-TASK\n' > "$WS2/.plan-files"
assert_eq "$(bash "$RESOLVER" "$WS2/repoA")" "$WS2" \
    "a plain non-git folder's existing .plan-files must resolve as root even with no git relationship to the inner repo"

# --- Tier 1 ambiguity: BOTH the outer root and an inner child repo have their
#     own .plan-files (for example because a session was once opened
#     directly inside the child repo). Outermost must win so the outer
#     workspace-level plan stays authoritative whenever cwd drifts into — or
#     a session simply starts inside — the child, instead of silently
#     resolving to the child's (possibly stale) plan. ------------------------
WS3="$TEST_DIR/ws3"
mkdir -p "$WS3/viralize"
printf 'WORKSPACE-TASK\n' > "$WS3/.plan-files"
printf 'CHILD-ONLY-TASK\n' > "$WS3/viralize/.plan-files"
(cd "$WS3/viralize" && git init -q && git commit -q --allow-empty -m init)
assert_eq "$(bash "$RESOLVER" "$WS3/viralize")" "$WS3" \
    "when both an outer and inner .plan-files exist, the outermost must win"

# --- A session opened directly inside a child repo that is nested in a
#     workspace with no .plan-files of its own must still resolve to the
#     outer workspace root, not the child's own toplevel. --------------------
WS4="$TEST_DIR/ws4"
mkdir -p "$WS4/viralize"
printf 'WORKSPACE-TASK\n' > "$WS4/.plan-files"
(cd "$WS4/viralize" && git init -q && git commit -q --allow-empty -m init)
assert_eq "$(bash "$RESOLVER" "$WS4/viralize")" "$WS4" \
    "opening a session directly inside a nested child repo must still resolve to the outer workspace root"

# --- A repo genuinely opened standalone (no workspace ancestor at all) must
#     resolve to its own git toplevel, independent of any other project. -----
WS5="$TEST_DIR/standalone-repo"
mkdir -p "$WS5"
(cd "$WS5" && git init -q && git commit -q --allow-empty -m init)
assert_eq "$(bash "$RESOLVER" "$WS5")" "$WS5" \
    "a standalone repo with no workspace ancestor must resolve to its own root"

# --- Bootstrap for a brand new, non-git-related workspace with no
#     .plan-files anywhere yet: an empty .plan-files at the intended
#     root (created once, before the first task) is enough — no separate
#     marker file is needed. --------------------------------------------------
WS6="$TEST_DIR/ws6"
mkdir -p "$WS6/repoA"
(cd "$WS6/repoA" && git init -q && git commit -q --allow-empty -m init)
: > "$WS6/.plan-files"
assert_eq "$(bash "$RESOLVER" "$WS6/repoA")" "$WS6" \
    "an empty .plan-files at the intended root must resolve as root before any task exists"

# --- No signal anywhere: falls back to the starting directory itself -------
WS7="$TEST_DIR/ws7/deep/nested"
mkdir -p "$WS7"
assert_eq "$(bash "$RESOLVER" "$WS7")" "$WS7" \
    "with no .plan-files and no git repo, the resolver must fall back to the starting directory"

WS_OLD="$TEST_DIR/obsolete"
mkdir -p "$WS_OLD/tmp/plan-with-files/demo" "$WS_OLD/child"
printf 'demo\n' > "$WS_OLD/.plan-with-files"
assert_eq "$(bash "$RESOLVER" "$WS_OLD/child")" "$WS_OLD/child" "an obsolete marker cannot select the project root"
! bash "$RESOLVER" --accepts-state "$WS_OLD" || fail "obsolete planning paths must not accept hook state"
: > "$WS_OLD/.plan-files"
assert_eq "$(bash "$RESOLVER" "$WS_OLD/child")" "$WS_OLD" "the current marker resolves the root beside obsolete state"
bash "$RESOLVER" --accepts-state "$WS_OLD" || fail "the current marker must accept hook state"

# --- A physical cwd behind a symlinked tmp/ has no pointer ancestor: it falls
#     back to itself (and accepts no hook state) unless the host declares the
#     project, while a cwd with its own pointer ancestor ignores the hint. ----
WS9="$TEST_DIR/ws9"
mkdir -p "$WS9" "$TEST_DIR/store9/tmp/plan-files/demo/sub"
ln -s "$TEST_DIR/store9/tmp" "$WS9/tmp"
: > "$WS9/.plan-files"
PHYS9=$(cd "$WS9/tmp/plan-files/demo/sub" && pwd -P)
assert_eq "$(bash "$RESOLVER" "$PHYS9")" "$PHYS9" "a physical cwd without a hint falls back to itself"
! bash "$RESOLVER" --accepts-state "$PHYS9" || fail "a fallback root must not accept hook state"
bash "$RESOLVER" --accepts-state "$WS9" || fail "a pointer root must accept hook state"
assert_eq "$(CLAUDE_PROJECT_DIR="$WS9" bash "$RESOLVER" "$PHYS9")" "$WS9" \
    "a physical cwd behind a symlinked tmp/ must resolve to CLAUDE_PROJECT_DIR's root"
assert_eq "$(CLAUDE_PROJECT_DIR="$WS9" bash "$RESOLVER" "$WS2/repoA")" "$WS2" \
    "a cwd with its own pointer ancestor must ignore the host hint"

# --- A workspace moved under an outer pointer and reached through a symlink
#     at its old path: hook shells keep the logical $PWD while Python sees the
#     physical cwd, so both spellings must resolve to the same root. ---------
WS10="$TEST_DIR/ws10"
mkdir -p "$WS10/project"
: > "$WS10/.plan-files"
: > "$WS10/project/.plan-files"
ln -s "$WS10/project" "$TEST_DIR/old-path"
assert_eq "$(bash "$RESOLVER" "$TEST_DIR/old-path")" "$(bash "$RESOLVER" "$WS10/project")" \
    "a symlinked path must resolve to the same root as its physical path"
assert_eq "$(cd "$TEST_DIR/old-path" && bash "$RESOLVER")" "$WS10" \
    "a logical \$PWD through a symlink must resolve like the physical cwd"

# --- plan_checkpoint.py's --deactivate-pointer must preserve .plan-files at
#     the true (resolved) project root, not a hardcoded parent-count guess —
#     even when invoked with cwd inside a nested submodule. ------------------
WS8="$TEST_DIR/ws8"
SUB8="$TEST_DIR/sub8"
mkdir -p "$SUB8"
(cd "$SUB8" && git init -q && git commit -q --allow-empty -m init)
git init -q "$WS8"
(cd "$WS8" && git -c protocol.file.allow=always submodule add -q "$SUB8" viralize && git commit -q -m add)
mkdir -p "$WS8/tmp/plan-files/DEMO"
cat > "$WS8/tmp/plan-files/DEMO/tasks.md" <<'EOF'
## Task Identity
demo
## Goal
verify deactivate-pointer resolves the true root
## Workflow Profile
**Profile:** A
## Current Phase
Phase 1
## Active Item
V1.1
## Phases
### Phase 1: Do the thing
- [ ] [V1.1] the thing works
  - Evidence: pending
- **Status:** in_progress
EOF
printf 'DEMO\n' > "$WS8/.plan-files"
(cd "$WS8/viralize" && python3 "$CHECKPOINT_TOOL" --plan "$WS8/tmp/plan-files/DEMO/tasks.md" \
    complete V1.1 --evidence "verified" --deactivate-pointer >/dev/null)
assert_eq "$(cat "$WS8/.plan-files")" "DEMO" \
    "deactivate-pointer must preserve .plan-files at the superproject root even when run from inside a submodule"

echo "project root resolution tests: PASS"

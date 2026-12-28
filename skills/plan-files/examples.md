# Compact Examples

## Active task

```markdown
# Plan: Fix Login Bug

## Goal
Fix the failed login flow without changing unrelated authentication behavior.

## Task Identity
- Deliverable: Restore successful login after a valid credential check
- Anchors: AUTH-421
- Non-goals: session storage refactors, signup validation

## Current Phase
Phase 2

## Active Item
P2.1

## Workflow Profile
**Profile:** A

## Resume Checkpoint
- **Next action:** Complete P2.1: patch the missing `await` in `src/auth/login.ts`.
- **Blocker:** none
- **Details:** none

## Phases

### Phase 1: Reproduce and Locate
- **Status:** complete

### Phase 2: Implement Fix
- [ ] [P2.1] The user lookup is awaited before the login decision.
  - Evidence: pending

**Done when:**
- [ ] [V2.1] `pytest tests/auth/test_login.py` passes.
  - Evidence: pending
- **Status:** in_progress

### Phase 3: Verify Regression
- [ ] [P3.1] The authentication regression suite passes.
  - Evidence: pending
- **Status:** pending

**Done when:**
- [ ] [V3.1] `pytest tests/auth` passes.
  - Evidence: pending

## Outputs
- Phase 1 — Reproduction notes: artifacts/login-repro.md
```

Outputs grows as handoff results appear; after the PR opens, the agent appends `- Task — PR: https://github.com/org/auth/pull/88 (org/auth, branch fix/login-await)`. Profile A cannot finalize without that Task line. Only current/incomplete work stays detailed. The completed phase retains its heading and status because its evidence has moved to history.

On a new prompt, ownership hooks expose a short candidate notice and Goal preview; a denied operational attempt supplies full Task Identity and routing recovery. A request to continue `AUTH-421` is `SAME`, so the agent binds; a report-performance request is `DIFFERENT` even if it touches the same auth module; only unclear wording requires a question. A purely textual answer needs no routing command.

If that task began as research with “production implementation” under Non-goals, “Here are the lead's answers; implement this plan” is also SAME. Bind, record the authorization and answers, revise the outdated scope/profile and pending phases, then implement. Keep unrelated restrictions. By contrast, “Use AUTH-421 as an example while reviewing the planning hooks” names the task as background and does not ask to continue its implementation.

For “continue that work” with unclear task identity, run the hook's `clarify` command, ask which task, and wait. The next prompt retains the candidate; no `release` is needed just to ask. For “explain why the hook blocked this plan; do not implement yet”, run the supplied `discuss` command directly. Diagnosis, questions, and requested reports outside the plan remain available; the answer does not complete any phase.

## Adding the next piece of work

Reuse `file_fingerprint` from the bounded overview or the previous edit. When the current phase is settled, a phase with its outcomes can be created and started in one call:

```bash
python3 <skill-dir>/scripts/plan_edit.py --compact --expected-fingerprint <file_fingerprint> \
  phase-add --title "Verify redirect" \
  --item "The redirect returns the requested destination." \
  --verify "The redirect regression passes." --start
```

For distinct new work when every earlier phase is complete/blocked/deferred, use `reopen --title ... --decision ... --item ...`; it records the authorization and keeps unrelated deferred work unchanged. When the user instead resumes an existing paused phase, use `resume N --decision ...` to preserve its IDs and evidence. Add work explicitly postponed by the user with `phase-add --status deferred --reason ...`; leaving it pending makes it eligible for automatic continuation. Use `complete Pn.m --evidence ...` when the active outcome is true, or `pause --status blocked --reason ...` for an external dependency. Short findings prose can be edited directly; do not create a second copy of each item evidence there. After finishing the session lease, pass the known `--plan <plan.md>` to `assert-finalizable`.

## Archive during compaction

Before:

```markdown
## Verification
- Phase 1 reproduction output ...
- Phase 1 focused test output ...
- Phase 1 rerun output ...
- Phase 2 required check: `pytest tests/auth/test_login.py`
```

After `plan.md`:

```markdown
## Verification
- `pytest tests/auth/test_login.py`: required for current phase.
- History: `history.md#completed-phases`
```

After `history.md`:

```markdown
## Completed Phases
- Phase 1 — reproduced missing `await`; evidence: `tests/auth/reproduction.md`.

## Verification History
- Phase 1 — `pytest tests/auth/test_reproduction.py` passed.
```

Recurring failures belong in `findings.md` as symptom/root cause/workaround; resolved audit detail belongs in `history.md`.

For a larger plan, resume without loading every file:

```bash
python3 <skill-dir>/scripts/plan_state.py overview
python3 <skill-dir>/scripts/plan_state.py restore-check
python3 <skill-dir>/scripts/plan_state.py phase 2
python3 <skill-dir>/scripts/plan_state.py section findings.md "Current Summary"
```

Use the returned file fingerprint for a routine edit:

```bash
python3 <skill-dir>/scripts/plan_edit.py --expected-fingerprint <sha256> \
  entry-append --file plan.md \
  --heading "Files Touched" --entry '- src/auth/login.ts: await fix'
```

These commands resolve this session’s owned plan. Pass `--plan <task-dir>/plan.md` (or the positional path for `plan_state.py`) for explicit reads or offline unowned work; an explicit path cannot authorize writes to another session’s task. Read `references/plan-operations.md` for structural, archival, decision, and handoff commands. Directly read or patch the Markdown when the intended repair is too unusual for those safe primitives.

When the hot window already has 12 phase headings, add the next phase with both current fingerprints. The editor archives and evicts the oldest eligible complete phase before writing the new monotonic ID:

```bash
python3 <skill-dir>/scripts/plan_edit.py --expected-fingerprint <tasks-sha> \
  phase-add --title "Follow-up verification" \
  --expected-history-fingerprint <history-sha-or-missing>
```

For explicit phase compaction, run `compact-oldest` with the same two fingerprints and repeat only while the budget warning remains. Rollover and archive operations create a bounded transaction journal, commit history before hot state under a lock, and automatically recover that journal on the next `plan_edit.py` call.

## Optional handoff

Create this only when a short Resume Checkpoint cannot capture volatile state:

```markdown
# Handoff

Updated: 2026-08-09T18:30:00+07:00
Reverify after: 2026-08-09T19:00:00+07:00

## Resume Checkpoint
- **Current phase:** Phase 2
- **Why paused:** waiting for the test database
- **Exact next action:** run `pytest tests/auth/test_login.py`
- **Expected result:** login regression passes
- **Blocker or user input:** test database availability

## Working State
- **Branch / revision:** `fix-login` / `abc1234`
- **Modified or untracked files:** `src/auth/login.ts`
- **Running processes or volatile state:** none
- **State captured at:** 2026-08-09T18:30:00+07:00; reverify before acting
```

Overwrite the file at the next pause. Ignore and re-verify it after `Reverify after` or when a required planning file is newer. For a volatile result kept in `plan.md`, use `- [external-state observed=2026-08-09T18:30:00+07:00 reverify-after=2026-08-09T19:00:00+07:00] staging smoke: PASS`.

## Changed user decision

```markdown
## Active Decisions
| ID | Decision | Rationale | Date |
|----|----------|-----------|------|
| D2 | Use JSON storage | User prioritized portability | 2026-08-09 |

## Superseded Decisions
| ID | Old Decision | Replaced By | Reason |
|----|--------------|-------------|--------|
| D1 | Use SQLite | D2 | User changed the portability requirement |
```

Read the ledger before editing it; never silently delete the earlier choice.

## Repair before execution

If a plan has `Phase 99` as Current Phase without such a phase, a missing status, and `**Profile:** [A | B | C]`, the next PreTool blocks operational work. Read the owned plan and fix all three fields; reads and owned-plan edits still pass. PostTool repeats the unresolved diagnosis even when the plan has not changed. Once repaired, that diagnosis disappears; a compact Stop warning remains while work is actionable.

Every hook message names the absolute path of what it asks for, so copy the command as printed: `Run: python3 /abs/skill-dir/scripts/plan_state.py restore-check /abs/project/tmp/plan-files/<task>/plan.md`. Do not re-derive the location; a background `find` across the home directory is never the recovery. If the host already returns a task id, wait/get that result before dependent work instead of launching the same command again.

If old findings contain `## Phase 5 Evidence`, preserve its useful detail in a linked findings file, then replace that exact section with a short summary and link. Native Edit/Write works, or use `plan_edit.py --expected-fingerprint <findings-sha> --compact section-replace --file findings.md --heading "Phase 5 Evidence" --content "<summary and link>"`. The heading must already exist exactly once. Leave room below the budget for the next discovery. For shell-only tools, `cat > <owned-plan>/findings-detail.md <<'MD'` with a literal body and closing `MD` is recognized; inline Python is not made maintenance-safe by including the same path in its arguments.

## Answering a question without owning the plan

The user asks why the last run behaved a certain way, and the prompt hook reports a pending candidate. If the answer needs no tools, answer and stop without binding. To inspect or record the plan, run `discuss` first. A report may use native Write/Edit under owned `artifacts/`, or a literal `cp findings.md <outside-report.md>`; helper previews and fixed `xargs cat` readers remain available. If the same prompt also asked for real implementation/tests, use `bind <task-id> --reason "user requested implementation/tests"` before advancing. Merely wanting a tool is not permission to upgrade.

## Small followups and intentional pauses

For a three-sentence correction within a complete phase, reuse the hash from `overview` and call `reopen --append 2 --decision '<authorization row>' --item 'The corrected text passes the requested check'`. Perform the edit and check, then `complete <returned-item> --evidence '<actual result>' --deactivate-pointer`. Existing phase evidence survives; no extra phase or ceremonial verification item is required. Final restore/finalization checks still apply.

## Two sessions in one folder

Give session A task `api-fix` and session B task `docs-update`. Each creates its own `tmp/plan-files/<task-id>/` files; the first recognized write reserves only that task. After binding, `plan_state.py overview` and `plan_checkpoint.py progress ...` without paths resolve that session’s own task. A third session doing ordinary code work receives no planning candidate merely because the other plans exist.

To continue A’s unfinished work in B after A has validly stopped, name the plan and bind it normally. To transfer during A’s active turn, first have A run its hook-supplied bind adapter with `handoff api-fix`. B must finish or explicitly hand off its own task before binding another. Then name `tmp/plan-files/api-fix/plan.md` in B’s prompt and follow B’s supplied bind command. Do not copy A’s session id or edit `.sessions/`. Separate task folders do not coordinate simultaneous edits to the same source file.

### A different hook rejects a Claude command

The planning PreTool hook records a Bash attempt, then a second hook denies it before execution. Claude writes an error result for the same tool id but emits no PostToolUseFailure. On the next tool or Stop event, the shared lifecycle reconciles that typed result and removes only the rejected call's receipt. A concurrently running job remains reserved. If a new prompt suspended execution, the normal bind now succeeds after all actual jobs finish. No private-file edit, hook disabling, or task takeover is needed. Missing evidence follows the documented recovery path instead of being guessed from file age.

In Codex, that rejection may have no correlated terminal event. After receiving the native pre-execution denial, the agent runs the supplied bind adapter with `tools <task> --command '<exact rejected command>'`. It uses the sole matching receipt and generation with `ack-rejected`, quoting the same command and stating the observed denial in `--reason`. The helper removes only this receipt, including across a new prompt; the agent must still bind and restore before continuing. Identical concurrent attempts, missing metadata, or a running/background call cannot be resolved this way. A timeout requires investigation, not an acknowledgement of rejection.

For “continue after approval,” first `pause --all-remaining --status blocked --reason 'Waiting for approval'`, then `plan_checkpoint.py park --reason 'Resume when approval arrives'`. The candidate stays discoverable and `assert-finalizable` succeeds without clearing it. Write a handoff last if needed. A later authorized `resume N --decision ...` clears the parked marker and preserves original IDs and partial evidence.

## First operational call in a session

Read the absolute `SKILL.md` path the ownership message names before anything else, including before bind: that read is allowed in every routing state and counts once the plan is bound. Loading the skill through the host's `Skill` tool counts too. Otherwise read it even when the rules already appear in context — the gate observes tool calls, not context. Skip it and the first operational call answers `SKILL NOT LOADED` with the same path; diagnosis reads and owned-plan repair still work while it blocks, so there is never a reason to release the plan or report an environment blocker.

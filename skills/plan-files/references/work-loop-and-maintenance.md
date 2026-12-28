# Work Loop and Maintenance Details

Read this reference when handling long waits, repeated failures, compaction, continuation across phases, an intentional pause, or where a plan's files live.

## Phase loop

Before a phase, read bounded overview and only the phase/decision/finding detail it lacks for the next action. Run restore-check for complete diagnostics when overview.restore.ok is false. Use checkpoint start (or phase-add with items and --start) to move Current Phase, Active Item, and status together. Do not load every planning file for one known edit.

Give each phase executable acceptance outcomes. After meaningful work, keep verification, current errors, and touched files current. When a phase creates or selects a handoff result, add it to `## Outputs` right away (for example, immediately after opening the PR) and review that list when the phase completes. When an item becomes true, checkpoint immediately. A phase completes only after its acceptance outcomes pass.

When Current Phase settles, advance to the next non-settled phase and continue in the same turn. Commentary may report progress; final output is only for terminal state. Completing one item or phase, updating Resume Checkpoint, or receiving a Stop continuation is not permission to stop. A Stop repeated without any plan change ends the turn after the [no-progress limit](routing-and-hooks.md#stop-without-progress); that leaves the work unfinished and is not completion.

Append a phase only for the same goal. Phase 13+ uses history-first rollover: archive the oldest eligible non-current complete phase, preserve the monotonic high-water id, then allocate the new id. If twelve hot phases are all unfinished, finish/compact them or split work with a genuinely independent goal/owner.

## Plan-owned files

Keep every temporary file and directory of a plan inside its task folder, in named subfolders:
research, prototypes, extracted sources, logs, reports, generated fixtures, scratch scripts, backups
and `handoff.md`. Environments and heavy regenerable files go where the
`local-files-and-container-output` instruction says (`tmp-env/<task-id>/`), with their path recorded
in the task folder. Shared maintained source code is not a temporary artifact, even when named
`local.py`.

When the workspace's `tmp` is a symlink into local-only storage (such as `.local-files/tmp`), the
plan data lives there and `tmp/plan-files/<task-id>/` reaches it through that symlink; never
create a second copy. Tool-required aliases and the `.plan-files` marker are discovery metadata, not
artifact stores.

When consolidating or moving an existing plan, preserve evidence and uncommitted changes, move Git
worktrees with `git worktree move`/`repair`, update live path references, and label historical
snapshots instead of treating their old commands and results as current. Container output follows
the same instruction: it stays in the container unless the user asks for an export.

## Errors and alternative paths

Log errors immediately with attempt and resolution.

Log a failure that changes your approach: it altered the plan, revealed a constraint, or left the item unfinished. A failure you immediately retried and got past is not an error, it is a retry, and recording it produces planning noise with no resume value. If the same retry-able failure recurs, that pattern is itself a finding and belongs in `findings.md` as a gotcha.

A failed click, selector, timeout, rejected execution route, or tool path is not an external blocker while a materially different path remains. Diagnose before retrying and attempt three materially different viable approaches before declaring an external impasse.

Retain errors by future value:

- unresolved/current operational errors stay in `plan.md`;
- recurring root causes and workarounds move to `findings.md`;
- audit-worthy resolved failures move to `history.md`;
- resolved noise is removed after its phase settles.

## Async waits

Run `plan_state.py`, `plan_edit.py`, `plan_checkpoint.py`, session binding/root resolution and their path discovery in the foreground. Use the script directory next to the loaded `SKILL.md`; do not scan the home directory to rediscover a known installation. These are short, dependency-bearing operations: wait for the result before another plan mutation or implementation step. Do not combine them with a background build/test command; split the calls. Independent jobs may run in parallel inside one call when a bare `wait` joins them (`make a & make b & wait`).

Grok exposes `background` (some versions/tools use `is_background`); Claude exposes `run_in_background`. Keep the applicable flag false. For Codex or another tool that yields a running session after its foreground time budget, use the returned wait/output tool in the same turn. Do not rerun a still-running checkpoint: collect its result first. Keep waits bounded so user updates remain possible.

Grok also permits the user to background a foreground command with Ctrl+B or a new message; a completion `<system-reminder>` is a host task notification, not a planning validation failure. The notification alone does not reveal which trigger applied. A home-wide `find` may take a long time even when its output is small. Hooks can deny an explicit background request they receive, but cannot undo host/UI scheduling or remove already queued notifications. Use the returned task id to collect output and continue; do not change harness binaries or disable all background work.

For a long command, external job, or test run, prefer a streaming/monitor tool that returns output into the same turn. Do not end turns merely to poll; each turn re-triggers Stop without proving useful progress. In Claude, a native background job or background subagent notifies the session when it ends: once nothing else is actionable, end the reply; Stop keeps the lease without marking the phase blocked, and the notification resumes the work. If no monitor exists and the external wait genuinely spans turns, record the exact resume check and mark the phase `blocked (reason)`, then continue other actionable phases.

## Exact verification

Name commands or observable checks before implementation. Do not replace a user-requested E2E, staging check, or external observation with a cheaper substitute. Keep only checks still required plus the latest relevant baseline in hot state; archive detailed completed evidence.

## Compaction order

Run `plan_state.py budgets` and use targeted operations. Never raw-truncate.

1. Consolidate old Progress Notes.
2. Archive completed Verification entries.
3. Archive resolved errors.
4. Archive the oldest non-current complete phase with `compact-oldest`.
5. Consolidate repeated findings while preserving a short Current Summary, durable conclusions, gotchas, and sources. Leave room for the next update. Existing legacy findings sections are editable through section-replace; use native Edit/Write for broader narrative repair.
6. Compress superseded decisions without losing rationale that explains the active choice.
7. Split only independent follow-up work if the coherent hot state still cannot fit.

Preserve Goal, Task Identity, Outputs, current and unfinished phases, Active Item, exact next action/blocker, required checks, active decisions, relevant findings, and current file/error state. Never automatically archive pending, current, blocked, or deferred phases. Never delete evidenced work.

`history.md` stores concise trusted phase outcomes, verification evidence, resolved root causes, and durable references. Do not auto-read it or copy external content into it.

## Handoff and freshness

Resume Checkpoint is the normal resume source. Create/overwrite `handoff.md` only when an intentional pause has volatile details that do not fit concisely: running processes, partial commands, live external state, or multi-repo working state. Never append or duplicate goals, decisions, findings, or completed narrative.

Write handoff after required planning files and include:

```markdown
Updated: 2026-08-28T10:00:00+07:00
Reverify after: 2026-08-28T10:30:00+07:00
```

On resume, ignore and re-verify it if expired or if tasks/findings/decisions are newer. Clear obsolete handoff state. External-state Verification markers follow the same observed/reverify-after rule.

If a true dependency blocks the active phase, use `plan_edit.py pause --phase <N> --status blocked --reason "..."`, adding partial evidence or handoff content when needed. It synchronizes Active Item and Resume Checkpoint so other actionable phases can continue. Use `deferred` only on explicit user instruction. `phase-update` can set the status of a non-active phase; it does not perform the active-work pause transition. Retitling a phase or omitting the reason leaves it actionable.

## Finalization

For a user-requested clarification or discussion-only turn, follow the `clarify`/`discuss` routing contract in [routing-and-hooks.md](routing-and-hooks.md). Keep unfinished phase state; these modes allow yielding without claiming execution is finalizable. Never use them to abandon authorized actionable work.

After all in-scope work settles:

1. Complete the final item with current evidence and `--deactivate-pointer`. When every item is already checked — a plan that finished in an earlier turn without the flag — run `plan_checkpoint.py deactivate-pointer --project-root <root>` instead. For an intentional pause with blocked/deferred work and no actionable phases, use `plan_checkpoint.py park --reason ...` to retain a resume association for the next prompt; valid Stop releases exclusive execution. Write any handoff after parking. Neither command may hide actionable work. The compatibility deactivation name finishes only the current session; both leave the workspace marker and other sessions unchanged.
2. Run `plan_checkpoint.py --plan <known-plan.md> assert-finalizable --project-root <root>`; after finishing the lease the explicit plan path is required. Step 1, Stop and this command share one set of conditions: settled phases, valid structure and profile, no unchecked work outside phases, and, when every phase is complete, everything `restore-check` reports. No extra restore-check, overview or full-file reread is needed.
3. If a command names an issue, target-read and repair that issue, then run `deactivate-pointer`: the final item is already recorded and the session still owns the plan. Clear a handoff that the completed work made obsolete with `plan_edit.py handoff-clear`. `OUTPUT_PR_MISSING` or `OUTPUT_DELIVERABLE_MISSING` means `## Outputs` lacks the Task line the profile hands off; add it first.
4. A passing `assert-finalizable` returns `scope_review` with the current Goal and Non-goals; if a resumed or reopened phase made either one stale (for example a Non-goal the user later authorized), edit it before reporting.
5. Preserve the task directory as history and return the user-facing outcome.

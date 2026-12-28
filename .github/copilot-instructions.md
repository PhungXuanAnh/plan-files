# Repository architecture

This repository contains one host-neutral planning skill plus provider-specific hook adapters. Keep behavior in the canonical skill/scripts and keep provider wrappers thin.

## Canonical skill layout

- `skills/plan-files/SKILL.md` is the compact entrypoint. It contains only routing, trust, hot-state, work-loop, checkpoint, and maintenance invariants.
- `skills/plan-files/references/` contains conditional detail:
  - `routing-and-hooks.md` — root resolution, ownership, sessions, provider behavior, Stop limit, and failure policy.
  - `recovery.md` — tool receipts, rejected calls, native exits, reserved tasks, and damaged records.
  - `format-contract.md` — the only supported Markdown section/phase/item grammar and repair rules.
  - `plan-operations.md` — bounded reads, fingerprinted edits, archival, schemas, and recovery.
  - `work-loop-and-maintenance.md` — continuation, waits, errors, compaction, and handoff.
  - `observing-runs.md` — privacy-safe telemetry and deterministic behavioral evaluation.
- `skills/plan-files/templates/` defines new planning files. There is one authoritative `plan.md` format; retain legacy `tasks.md` compatibility until no legacy plans remain; do not add a second authoritative plan or an unbounded mode.
- `skills/plan-files/scripts/` contains shared provider-neutral behavior:
  - `plan_paths.py` — canonical `plan.md` resolution and temporary `tasks.md` compatibility.
  - `plan_state.py` — parsing, validation, budgets, bounded reads, overview/resume-pack, and restore checks.
  - `plan_checkpoint.py` — execution transitions (`start`, `progress`, `complete`, finalizability).
  - `plan_edit.py` — fingerprinted structural/section edits and transactional lifecycle operations.
  - `session_state.py` (stable `session-state.sh` launcher) and `resolve-project-root.sh` — resumable associations, exclusive execution, shared helper locking, and workspace resolution. `session_runtime.py` tracks runtime identity/in-flight tools; `hook_lifecycle.py` coordinates guarded lifecycle events. `tool_results.py` normalizes bounded host-recorded terminal errors; raw tool output is not lifecycle evidence. `tool_recovery.py` provides explicit, exact-command acknowledgement of a received pre-execution denial when a host omits its terminal event; it never grants ownership or clears unrelated receipts.
  - `hook_pre_tool.py` (entry `pre-tool-gate.sh`) and `maintenance-tool-allowed.py` — restore/maintenance enforcement and semantic tool classification. `shell_commands.py` holds what each known shell program reads or changes; add a program there, not in a gate.
  - `hook_post_tool.py` and `hook_stop.py` (entries `hook-post-tool-use.sh`, `hook-agent-stop.sh`) — canonical PostTool and Stop policy; `hook_plan_checks.py` holds the plan checks and warnings every event shares, on top of `plan_state.py`, the only plan parser and the only owner of the closing conditions (`finalizability_issues`).
  - `hook_prompt.py` (entry `hook-user-prompt-submit.sh`) and `hook-bind-session.sh` — shared prompt and session-binding behavior for providers with compatible envelopes.
  - `hook_runtime.py` — runs `session_state.py`, `maintenance-tool-allowed.py` and `plan_state.py` command lines in the hook process, plus hook logs and command spelling. Every hook event is one Python process: never start another Python process from a hook policy.
  - `python-launcher.sh` — starts every hook and helper with the first `python3` on PATH that is not a version-manager shim, with `-S` (`PWF_PYTHON` overrides). `hook-common.sh` is a thin shell API for Bash callers and delegates to the Python core.
  - `observe.py` and `behavioral_eval.py` — telemetry reporting and isolated regression evaluation.
  - `global_commands.py` (shell: `planning_helper_command`/`planning_bind_command` in `hook-common.sh`) — spells a command in hook messages as its installed short name only while PATH resolves that name to this checkout, else as `python3`/`bash` plus the absolute path.

Use snake_case for importable Python module filenames. Resolve all skill script paths relative to `SKILL.md`; never hardcode a user's installation path in the canonical skill.

## Runtime planning state

Planning state is private and project-local:

```text
<project-root>/
├── .plan-files                  # workspace root marker; legacy contents ignored
└── tmp/plan-files/
    └── <task-id>/
        ├── plan.md                   # trusted authoritative hot plan
        ├── findings.md               # discoveries and untrusted external content
        ├── decisions.md              # trusted user-decision ledger
        ├── history.md                # optional trusted cold archive
        └── handoff.md                # optional overwrite-only volatile snapshot
```

Per-machine state stays out of the project tree (`machine_state.py`):

```text
${XDG_STATE_HOME:-~/.local/state}/plan-files/
├── plan-directories/<inode>-<mark hash>/
│   └── sessions/                 # private prompt-scoped ownership state (`.sessions`)
└── <root name>-<root hash>/
    ├── sessions/                 # the same, until the workspace has a tmp/plan-files
    └── hook-logs/                # hook debug logs
```

- `SessionStore` moves legacy `<project-root>/tmp/plan-files/.sessions/` records and the records a workspace kept before it had a plan directory into the store on open; the newer copy wins.
- The store belongs to the physical `tmp/plan-files`, identified by its inode and an extended attribute, not to a workspace: symlinked, bind-mounted and renamed workspaces reach the same records. Get its path from `machine_state.sessions_dir`, and read `SessionStore.sessions` each time: creating the first plan moves the records.
- An execution lease exclusively reserves a task; a persistent association only nominates it for resumption. Valid Stop and SessionEnd release execution, while blocked Stop and outstanding tools retain it. Read-only discussions may coexist; record writes require exclusive access and a fresh snapshot. `.sessions/` is the only ownership source and `.plan-files` only marks the root. New prompts use the session’s prior task or an explicit plan path; unrelated sessions receive no candidate or plan enforcement.
- On every new prompt, classify the candidate as `SAME`, `DIFFERENT`, or `AMBIGUOUS`. Bind before loading SAME state; never mutate a DIFFERENT candidate; ask before changing an AMBIGUOUS one.
- `overview`/`resume-pack` schema 2 has a strict cap of 4,096 serialized characters and names targeted follow-up reads for shortened sections.
- `restore-check` schema 1 validates non-placeholder identity/resume fields, Active Item, verification, decisions/findings, and handoff/external-evidence freshness without returning complete file bodies.
- Use `plan_checkpoint.py` immediately when an Active Item's evidence becomes true. Do not independently edit checkbox, phase status, Current Phase, and Active Item.
- Use `plan_edit.py` for phase/item/archive mutations; `phase-add --item ... --start` assembles execution state atomically. Direct Markdown edits are appropriate for short narrative sections. Keep execution transitions in `plan_checkpoint.py`.

## Limits and lifecycle

Maintenance limits are enforcement boundaries, not reasons to truncate:

| File/scope | Limit |
|---|---:|
| `plan.md` | 300 lines / 24 KiB |
| `findings.md` | 250 lines / 32 KiB |
| `decisions.md` | 150 lines / 12 KiB |
| `handoff.md` | 50 lines / 6 KiB |
| hot phase headings | 12 |
| visible items | about 100 |
| Current Phase | 15 items / 4 KiB |

- Keep one coherent goal in one bounded `plan.md`. Add Phase 13+ only for the same goal.
- `phase-add` and `compact-oldest` history-first archive the oldest eligible non-current complete phase and preserve a monotonic phase-id high-water mark.
- Never evict pending/current/blocked/deferred work or delete evidenced work to meet a limit. Split only work with an independent goal or ownership boundary.
- Rollover and phase/entry archival use `.plan-edit-transaction.json` under a plan-directory lock. The next `plan_edit.py` or `plan_checkpoint.py` write automatically reconciles interrupted history/tasks writes first; fingerprint conflicts fail closed. Do not edit the journal manually.
- `handoff.md` requires timezone-aware ISO-8601 `Updated` and `Reverify after` fields. Expired or dependency-stale state must be re-verified.

## Hook architecture and parity

Provider adapters live under:

- `.codex/hooks/plan-files/scripts/`
- `.claude/hooks/plan-files/scripts/`
- `.github/hooks/scripts/`
- `.grok/hooks/plan-files/scripts/`
- `.agy/hooks/plan-files/scripts/` (Antigravity CLI, `agy`)

Codex, Claude Code, GitHub Copilot, Grok Build, and Antigravity CLI must preserve the same behavioral contract:

- PreTool: resolve session ownership, block invalid restore/item state and over-budget unrelated mutation, but allow read-only diagnosis and owned-plan maintenance.
- PostTool: inject bounded context, targeted restore/compaction guidance, and risk-aware checkpoint reminders. Read-only exploration and plan maintenance have zero semantic risk; likely evidence and operational mutations raise risk. Count unknown activity separately: it cannot trigger the early risk threshold, but prolonged unknown-only activity gets a conditional checkpoint review. Keep execution gating conservative and migrate older mixed-risk caches under the shared lock.
- Stop: continue actionable/invalid work until every phase is settled and finalization succeeds; five repeats without a plan change end the turn with the plan unfinished and resumable.
- Failures: a crash in a policy gives no decision and one line in `hook-failures.log`; only a session that holds a plan is blocked when ownership cannot be checked.
- Telemetry: log provider plus hashed task/session scope, injection sizes, semantic class/risk, and Stop continuations; never log raw session ids, task names, paths, injected context or raw hook input previews.

Keep the Codex, Claude Code, and Copilot `common.sh` compatibility bridges byte-identical. `grok_adapter.py` may contain only Grok envelope/session normalization, and `agy_adapter.py` only agy envelope/session normalization and context delivery. Provider event scripts must remain thin launch shims into the canonical cores; provider-only code may translate event arguments, session identity, or output envelopes, but must not redefine planning policy. Keep semantic-delta policy single-sourced in `hook_post_tool.py` and Stop policy single-sourced in `hook_stop.py`.

Treat the hook design as an Abstract Core + Provider Adapter architecture. These roles are language-independent. The core is Python, run in one process per hook event; the `.sh` entrypoints only launch it.

- The abstract core accepts a logical normalized hook request and produces a logical provider-neutral result. It exclusively owns root/session resolution, plan parsing, restore/maintenance gating, semantic risk, checkpoint guidance, Stop/finalization decisions, message text, locking, and telemetry policy.
- A provider adapter converts the raw provider event/input/session/capabilities to the core contract, invokes the core, and converts the result to the exact provider output envelope. It may not read plan Markdown to make policy decisions or duplicate core messages and conditions.
- If equivalent logic is required by two providers, extract it to `skills/plan-files/scripts/`; never solve parity by copying one provider script into another.
- Provider-only events may remain local only when no cross-provider event exists. They must still delegate overlapping candidate, ownership, and plan-state semantics to canonical scripts.
- Test policy at the shared-core boundary. Provider tests should focus on input normalization, capability flags, session identity, and output rendering for every supported envelope.
- A new provider must be implemented as a new adapter around the existing core, not as a fork of Codex, Claude, or Copilot policy code.

Port shared hook code to Python when shell complexity creates a meaningful maintenance or correctness cost—for example, complex JSON/protocol conversion, state transitions, concurrency/locking, error recovery, testability problems, or a large expected change surface. When porting:

- Migrate a complete shared responsibility or the complete runtime, not scattered branches inside provider wrappers.
- Switch every affected provider entrypoint and its tests to the new implementation together.
- Prove behavioral and output-envelope parity before removing the old implementation.
- Remove superseded Bash policy once parity passes; never leave Bash and Python as two authoritative implementations of the same behavior.
- Preserve stable hook paths or update installers/configuration atomically when a path must change.

The core entry is `hook_lifecycle.lifecycle(event, provider, arguments, raw)` (prompts: `hook_prompt.py`); adapters are launch shims, or a module such as `agy_adapter.py` or `grok_adapter.py` when the envelope needs converting.

## Repository installation

- Run `make install` from this checkout to install the global planning skill and hooks for Codex, Claude Code, GitHub Copilot, Grok Build, and Antigravity CLI (agy); it also installs the Kiro skill.
- `make install` is safe to repeat. Correct links are preserved, stale links are replaced, and Claude Code/Codex planning hook groups are merged without duplication.
- Skill files and provider hook scripts execute from this repository, so edits to those files apply to global installations without reinstalling.
- Claude Code merges `.claude/settings.json.sample` into `~/.claude/settings.json`, preserving unrelated settings and hook groups. Codex similarly merges `.codex/hooks.json.sample` into `~/.codex/hooks.json`.
- Copilot's global hook configuration is a symlink to `.github/hooks/plan-files.json.sample`.
- `make install-commands` (part of `make install`) links `plan_state.py`, `plan_edit.py`, `plan_checkpoint.py` and `pwf-bind-<provider>` into `COMMAND_DIR` (default `~/.local/bin`, which must be on PATH). Hook messages then print these short names instead of full paths; the gate accepts a short bind name only when PATH resolves it to this checkout's adapter. `make test` and `make behavioral-eval` drop `COMMAND_DIR` from PATH so assertions see the full-path spelling.
- Grok installs `.grok/hooks/plan-files.json.sample` atomically to `$GROK_HOME/hooks/plan-files.json` (default `~/.grok`) while preserving sibling hook files; set `GROK_HOME` explicitly for isolated runtimes.
- Antigravity CLI installs the `plan-files` entry of `.agy/hooks/plan-files.json.sample` into `$AGY_HOME/hooks.json` (default `~/.gemini/config`), replacing only that name; set `AGY_HOME` explicitly for isolated runtimes.
- Rerun the relevant hook installer (or `make install`) after changing a Claude/Codex sample hook definition or moving this checkout. Script-only edits do not require reinstalling.
- If Codex reports an untrusted changed hook definition, review it with `/hooks`. Restart sessions opened before a local config was renamed to `.sample`, so cached local/global layers do not both execute.

## Change and validation rules

- Update the compact entrypoint, focused reference, template, examples/README, and provider comments/tests together when behavior changes; do not duplicate all conditional detail back into `SKILL.md`.
- Output-schema changes should be additive when possible and documented in `references/plan-operations.md` or `references/observing-runs.md`.
- Preserve unrelated dirty worktree state. Never push code or submit review comments unless the user explicitly asks.
- Keep tests concise and consolidate related cases. `make test` runs `make lint` (pyflakes: undefined and unused names), then `TEST_JOBS` (default 4) test files at a time.

Before handing off a behavioral change, run the applicable checks, including:

```bash
make test
make behavioral-eval
python3 <skill-creator-dir>/scripts/quick_validate.py skills/plan-files
python3 -m py_compile skills/plan-files/scripts/*.py .agy/hooks/plan-files/scripts/*.py .grok/hooks/plan-files/scripts/*.py
bash -n skills/plan-files/scripts/*.sh \
  .codex/hooks/plan-files/scripts/*.sh \
  .claude/hooks/plan-files/scripts/*.sh \
  .github/hooks/scripts/*.sh \
  .grok/hooks/plan-files/scripts/*.sh .agy/hooks/plan-files/scripts/*.sh
git diff --check
```

Also verify provider `common.sh` identity and exercise every provider adapter whenever shared hook behavior changes.

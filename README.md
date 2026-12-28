# Planning with Files

Persistent file-based planning for AI coding agents.

The canonical skill lives in [skills/plan-files](./skills/plan-files). IDE-specific skill folders should link to that folder instead of copying it. Provider hook paths stay in the IDE-specific folders because each tool expects hooks in a different location and format, but duplicated behavior lives in canonical shared scripts and the provider files remain thin launch shims. Repository hook configs end in `.sample`; only the global hook layer is enabled by default.

## Current Workflow

For each complex task, the agent uses a workspace marker, per-session routing, and one task directory:

```text
<project root>/
├── .plan-files          # workspace root marker; no task default
└── tmp/plan-files/
    └── <task-id>/
        ├── plan.md
        ├── findings.md
        ├── decisions.md
        ├── history.md       # optional cold archive
        └── handoff.md       # optional latest resume snapshot
```

Session leases and hook logs belong to processes on one machine, so they live outside the project tree (which may be synced or committed to other machines), in `${XDG_STATE_HOME:-~/.local/state}/plan-files/`:

```text
├── plan-directories/<inode>-<mark hash>/
│   └── sessions/                         # private resume associations and execution leases
└── <root name>-<sha256(root realpath)[:16]>/
    ├── sessions/                         # the same, until the workspace has a tmp/plan-files
    └── hook-logs/                        # hook debug logs read by observe.py
```

Records an older version kept in `<project root>/tmp/plan-files/.sessions/` move into `sessions/` automatically the first time a hook or helper opens the session store; the newer copy of a record wins. The store follows the physical `tmp/plan-files/`, so workspaces that reach it through symlinks or bind mounts share their records, and renaming a workspace keeps them. Older `tmp/hook-logs/plan-files/` logs are not moved; delete them when no longer needed.

Session hooks add `tmp/*` and `.plan-files` to the project root's `.git/info/exclude` without duplicating existing entries. They skip this when `.git` is not a directory. This keeps untracked runtime files local without changing `.gitignore`.

Only this layout and the [current tasks format](skills/plan-files/references/format-contract.md) are supported. The former `tmp/plan-with-files/` directory and `.plan-with-files` markers are ignored. Every plan requires `## Active Item`; every phase uses one `- **Status:**` body line, and every phase checkbox retains its ID and evidence, including completed work. Inline phase statuses are rejected.

- `plan.md` is the single authoritative plan: task identity, goal, current phase, phases/items/evidence, handoff outputs, concise progress, errors, and verification. `## Outputs` names each phase and task result (PR, branch, report, deployed URL) and where to find it; Profile A cannot finalize without the PR URL there, nor Profile C without its deliverable. Its maintenance ceiling is 300 lines/24 KiB, 12 phases, about 100 visible items, and 15 items/4 KiB in Current Phase.
- `findings.md` stores research, discoveries, and untrusted external content.
- `decisions.md` stores user decisions, changed direction, superseded choices, and open decision questions.
- `history.md` stores trusted completed-work summaries and is read only when needed.
- `handoff.md` is overwritten only for an intentional pause whose volatile state does not fit in `plan.md`.

All plan-owned temporary artifacts also belong inside that same task folder; environments and heavy regenerable files go to `tmp-env/<task-id>/`. See [plan-owned files](skills/plan-files/references/work-loop-and-maintenance.md#plan-owned-files).

Bounded `overview`/`resume-pack` output, also returned by `bind`, is capped at 4,096 characters and supplies targeted follow-up reads for truncated sections. `restore-check` validates semantic resume fields plus handoff/external-evidence freshness before operational work. PostTool reminders use semantic risk classes, so read-only exploration and plan maintenance do not create false stale pressure while likely evidence and mutations still require timely checkpoints. Early validation also catches malformed legacy plans, missing profiles and inconsistent phase status before operational tools. PostTool repeats unresolved repair warnings, while healthy progress/finalization advisories share the semantic/time debounce; unchanged reads do not force an injection. Short planning commands run in the foreground; background builds/tests remain supported. Hook messages name the absolute path of every script and document they ask for, so the agent never guesses an install location or searches for a skill script, and the ownership message offers every routing verb its gate accepts, including `discuss` for a question that implements nothing. Operational work on an owned plan also requires the skill to have been read once in the session; reading through an installed symlink counts as reading the canonical file. When every phase is settled, `plan_edit.py resume N --decision ...` reactivates authorized blocked/deferred work with its IDs and evidence intact; `reopen` records authorization and starts a new phase for distinct work. Both synchronize execution state before further operational mutation. See the [early enforcement matrix](skills/plan-files/references/routing-and-hooks.md#early-enforcement-and-stop-audit).

Create explicitly postponed work with `phase-add --status deferred --reason ...`; ordinary pending work participates in automatic continuation. Small authorized followups can use `reopen --append N` to reuse a complete phase without losing evidence. `decisions-compact` archives superseded decisions; `decisions-consolidate` archives explicitly selected active rows while retaining a requirement-preserving summary. `park --reason ...` finalizes settled paused work while retaining a resume association after valid Stop releases execution. During discussion, requested reports can be written inside the owned plan's `artifacts/` directory or copied to explicit report targets outside plans. `hook_explain.py` previews the real shared gate without executing the proposed command or writing state.

There is no `progress.md`. Keep current progress and verification in `plan.md`; archive completed detail in `history.md` when needed.

New plans use `plan.md`. Existing `tasks.md` plans keep working in place with the same format, limits, ownership, checkpoints, and hooks. Do not create `plan.md` beside an existing `tasks.md`; two distinct files block execution until their state is reconciled. Compatibility will be removed only after no legacy runtime plans remain. See [filename compatibility](skills/plan-files/references/plan-operations.md#filename-compatibility).

## Project Root Resolution

Every hook needs to agree on a single `<project root>` for the storage model above, regardless of which directory inside a workspace a tool call happens to run in. `skills/plan-files/scripts/resolve-project-root.sh` resolves it in this order:

1. Walk upward from the tool call's cwd collecting every ancestor that already has a `.plan-files` file (present, even empty, is enough — no separate marker file). The **farthest** (outermost) match wins. A `.plan-files` can legitimately exist at more than one nesting level (an outer workspace-level plan, plus a leftover one inside a child repo); picking the nearest one would silently resolve to the wrong plan whenever cwd drifts into — or a session simply starts inside — that child repo.
2. Otherwise, walk upward the same way from `CLAUDE_PROJECT_DIR`, the project directory Claude Code declares to every hook. Claude Code runs hooks in the session's drifting shell cwd as a physical path, so a cwd under a plan whose `tmp/` is a symlink to storage outside the project (for example Dropbox) has no `.plan-files` ancestor of its own.
3. Otherwise, fall back to `git rev-parse --show-toplevel`, then walk out through every enclosing git superproject (`--show-superproject-working-tree`), so a cwd inside a registered git submodule resolves to the outermost superproject root, not the submodule's own toplevel.
4. Otherwise, the cwd itself. Hooks write no logs or session state at such a fallback root unless it already has a `.plan-files`, a `tmp/plan-files` directory, or a `.git` entry.

The cwd and `CLAUDE_PROJECT_DIR` are walked as physical paths, so a workspace reached through a symlink (for example its old path after a move) resolves to the same root under every spelling.

### Workspaces that are not a repo themselves

Some workspaces are a plain folder — not a git repository at all — that simply contains several independent repo checkouts as subdirectories, for example:

```text
my-workspace/            # not a git repo
├── service-a/           # its own git repo
├── service-b/           # its own git repo
└── service-c/           # its own git repo
```

`git rev-parse` has no notion of "root" for a folder like this (there is no `.gitmodules` relationship tying the checkouts together), so step 2 above cannot help — only step 1 (an existing `.plan-files`) can name the true root:

- If `my-workspace/.plan-files` already exists (from ordinary prior use — session routing creates an empty marker if missing, see below), everything already works with no extra setup.
- For a brand new such workspace with no `.plan-files` anywhere yet, run `touch .plan-files` at the intended root once, before creating the first task there.

### Opening a session directly inside a child repo

It is common to `cd` into one specific repo (say `service-a/`) and start an agent session there directly, instead of at the workspace root. This is fully supported: as long as the workspace root has a `.plan-files`, the resolver walks upward from `service-a/` and finds it — **the session's plan is stored under the parent workspace root (`my-workspace/tmp/plan-files/...`), not under `service-a/`.** Ordinary work inside `service-a/` (editing files, running commands, git operations) is unaffected; only the plan-tracking storage location is centralized at the workspace root. There is intentionally no mechanism for a nested child repo to "opt out" and keep its own independent plan — every plan for a given workspace lives in one place, by design.

A repo that is genuinely opened standalone — with no workspace folder as an ancestor on disk at all — is unaffected by any of this: step 1 finds nothing above it, so step 2 falls back to that repo's own `git rev-parse --show-toplevel`, and it is treated as its own independent project root.

## Repository Layout

```text
plan-files/
├── skills/
│   └── plan-files/          # Canonical skill source
│       ├── SKILL.md
│       ├── examples.md
│       ├── references/              # Focused routing, format, operations, evaluation details
│       ├── scripts/                 # Canonical planning tools and shared shell hook cores
│       └── templates/
│           ├── plan.md
│           ├── findings.md
│           ├── decisions.md
│           ├── history.md
│           └── handoff.md
├── .claude/hooks/                         # Claude Code hook scripts
├── .codex/hooks/                          # Codex hook scripts
├── .grok/hooks/                           # Native Grok Build hook sample + adapter scripts
├── .agy/hooks/                            # Antigravity CLI (agy) hook sample + adapter
├── .github/hooks/                         # GitHub Copilot hook scripts
├── CHANGELOG.md
├── CONTRIBUTORS.md
├── LICENSE
└── README.md
```

## Hook Architecture: Abstract Core and Provider Adapters

The hook system follows an Abstract Core + Adapter architecture. These are architectural roles independent of implementation language. The core is Python and each hook event runs in one Python process; the `.sh` entrypoints only start it through `python-launcher.sh`, which skips version-manager shims.

```text
Codex / Claude / Copilot / Grok / agy event
             │ provider-specific JSON, fields, session id
             ▼
      Provider Adapter
             │ normalized hook request
             ▼
       Abstract Hook Core
             │ provider-neutral hook result
             ▼
      Provider Adapter
             │ provider-specific output envelope
             ▼
             Agent
```

The abstract core owns all planning behavior: project-root and session resolution, restore and maintenance gates, phase/item state, semantic risk, checkpoint guidance, Stop finalization, and telemetry policy. This role is fulfilled by the `hook_*.py` modules and their shared helpers under `skills/plan-files/scripts/`, run in one Python process per event; the `hook-*.sh` files there only launch them.

A provider adapter owns only the protocol boundary. It converts the provider's event name, input fields, session identity, and capabilities into the logical core request, invokes the canonical core, then converts the provider-neutral result into the exact JSON envelope expected by Codex, Claude Code, GitHub Copilot, Grok Build, or Antigravity CLI (agy). The scripts under `.codex/hooks/`, `.claude/hooks/`, `.github/hooks/`, `.grok/hooks/`, and `.agy/hooks/` fulfill this adapter role and should remain small.

To prevent duplication:

- Never copy planning decisions, parsing rules, reminder text, Stop policy, or telemetry policy into a provider directory.
- If behavior is needed by two providers, move it into a canonical core/helper and keep only conversion at the provider boundary.
- A provider-only event may remain local, but it must reuse canonical candidate, session, and plan-state operations wherever those semantics overlap.
- Test shared behavior once at the core level and test each adapter only for input normalization, capability selection, and output-envelope rendering.
- Adding a provider means adding an adapter, not forking an existing provider's policy implementation.

Porting from Bash to Python is appropriate when JSON/protocol handling, state transitions, error handling, locking, testing, or the expected volume of changes has become difficult to maintain safely in shell. Treat the migration as an architectural change, not a line-by-line translation:

- Migrate a complete shared responsibility or the complete hook runtime, including its tests and all provider entrypoints that consume it.
- Preserve the core entry `lifecycle(event, provider, arguments, raw)` and the existing observable provider behavior.
- Remove the superseded Bash policy after the new implementation passes parity tests; do not maintain the same policy in both Bash and Python.
- Keep stable provider hook paths where possible so installed configurations do not break.

## Use

Ask the agent to use the `plan-files` skill for any multi-step task. The agent should:

1. Use a distinct task id for each participating session. `.sessions/` owns routing; `.plan-files` marks the workspace root.
2. If a candidate is offered from this session’s prior task or an explicit plan path, compare only its Task Identity + Goal with the latest request and classify it as `SAME`, `DIFFERENT`, or `AMBIGUOUS`.
3. Run the supplied `bind` for `SAME` before loading state, `release` for a genuinely `DIFFERENT` goal, or `clarify` then ask for `AMBIGUOUS`. Clarification preserves the candidate. Normal Stop/SessionEnd releases execution. Codex/Claude exit also retires tracked native tool receipts whose completion hooks were missed, so the next session binds without reclaim confirmation; this does not mark unfinished work complete. Verified dead local runtimes without outstanding tools are recovered on bind. If unknown or legacy ownership remains, the message says `RESERVED`; after the user confirms all writers have stopped, `reclaim <task-id> --reason "..."` deactivates those leases and binds. See [native exit recovery](skills/plan-files/references/recovery.md#native-exit-recovery) for abrupt exits and Claude conversation switches. Explicitly implementing the same research plan after answers is SAME; reconcile its authorized scope before execution.
4. Create a new task folder when a separate complex request needs one. PreTool reserves the task before its first recognized plan write (native Edit/Write, apply_patch, or a shell `>`/`>>`/`tee` into its Markdown), also right after `release` in the same prompt; PostTool confirms creation. A released task cannot be claimed back by writing to it. `<bind adapter> --help` lists the routing verbs.
5. Start with one useful phase. Read `plan_state.py overview` and follow only needed targets; `restore.ok: true` needs no immediate duplicate restore-check. Edit short prose directly. Use fingerprinted commands for structure: `phase-add --item ... --verify ... --start` assembles and starts the phase in one write. Global `--compact` returns short editor JSON; `fingerprint --file` returns the full edit hash, and `--json` returns both hashes.
6. Checkpoint the Active Item immediately after its evidence becomes true; the checkpoint synchronizes the exact Resume next action.
7. Keep a rolling window of at most 12 hot phase headings: `phase-add` archives the oldest eligible complete phase before adding a thirteenth, and `compact-oldest` performs the same history-first eviction explicitly. Archive writes are locked and journaled for automatic crash recovery. Split only an independent goal; never raw-truncate or raise the ceiling.

Codex, Claude Code, GitHub Copilot, Grok Build, and Antigravity CLI (agy) implement this prompt-scoped handshake through shared cores under `skills/plan-files/scripts/`. Provider wrappers translate event arguments, session identity, and output envelopes. All five repeat the same action-first recovery contract at PreTool and pending Stop. An unidentified session or one without a candidate receives no full plan injection or Stop enforcement. A pending candidate must be resolved before work; clarification wait permits only questions and exact routing commands. A future provider reuses the same core.

Each new user prompt requires classification using its saved association; bind once before continuing work. A text-only answer may yield without routing, but attempted work keeps ownership recovery active. Valid Stop releases execution without marking paused work complete; blocked Stop and unfinished tools retain it. `release` rejects a candidate and is not routine cleanup. Use `discuss` for discussion-only turns; reads, questions, reports, and plan repair remain allowed, while commands known to change a repository, service or remote data (`git push`, `kubectl delete`) are refused. An explicit same-task `bind --reason "user authorization"` can upgrade discussion when execution was already requested; otherwise wait for a new prompt. Neither discussion nor clarification marks unfinished phases complete.

Without a prior task/candidate for this session, an exact `tmp/plan-files/<task-id>/*.md` path in the user prompt supplies a candidate. An unrelated session receives no candidate regardless of `.plan-files` contents. As a stronger safety net, PreToolUse auto-claims a session that has no candidate immediately before a recognized mutation that targets Markdown in exactly one existing plan directory. A pending candidate always needs an explicit `bind`, even when the mutation targets that same plan, and multi-plan mutations are blocked as ambiguous.

Claude calls rejected by another PreTool hook are reconciled from session-correlated native error results before the next routing/Stop check, without manually clearing private state. A receipt records an attempted call, not proof that it executed. When Codex omits a correlated event, an agent that received the explicit pre-execution denial can inspect and acknowledge only that exact call through `tools` and `ack-rejected`. This is deliberate recovery, not automatic detection; running and unknown-outcome calls remain reserved. See [rejected-call recovery](skills/plan-files/references/recovery.md#rejected-call-recovery).

Two Codex sessions, two Claude Code sessions, or mixed providers may run in the same folder with different plans. A task has at most one executor, while multiple read-only discussions may coexist: conflicting binds/writes fail; `release`, completion, and per-session disabling do not change another session’s plan. To transfer before normal Stop, its owner runs the supplied bind adapter with `handoff <task-id>` before the receiver binds. The compatibility `--deactivate-pointer` option finishes only the caller’s complete lease and preserves the root marker.

Helpers without a plan path resolve the current session’s owned task. Explicit `--plan` does not grant write permission to another session’s task. Both checkpoints and structural edits use the shared routing lock followed by the plan lock, with generation revalidation. Separate plans do not prevent source-file or Git conflicts, and native writes outside these helpers cannot hold a transaction lock across arbitrary editor execution. See [concurrency and migration](skills/plan-files/references/routing-and-hooks.md#concurrent-sessions-and-migration), including old `.sessions/` records and abandoned ownership.

A session that does not use this skill can work and stop normally while hooks remain installed; it needs no release or opt-out. Explicitly naming a plan or targeting its Markdown opts into routing. `PLANNING_DISABLED=1` affects only that process environment and retains existing reservations; `.plan-files-skip` disables the whole project.

Stop completion is re-evaluated on every invocation, including recursive invocations marked `stop_hook_active=true`. Incomplete or structurally invalid actionable work remains blocked until the plan changes; five repeats without any plan change end the turn with the plan unfinished and resumable. An item, checkpoint, or phase is progress rather than a final-answer boundary, so the agent must continue through every non-settled phase in the plan. A phase with a genuine external dependency must use `blocked (reason)`, while a phase explicitly postponed by the user must use `deferred (reason)`; both are settled and prevent non-actionable recursive Stop loops. Planning/discussion mode, disabled sessions, unowned sessions, and fully settled plans still allow Stop.

When compacting findings, preserve detail in a linked file and leave room for the next update. Native Edit/Write, a scoped literal `cat` heredoc with a quoted delimiter, and `section-replace` on a unique existing findings heading (including a legacy heading) are supported repair paths. Arbitrary inline Python remains opaque to the maintenance gate; its denial now names usable alternatives. See [plan operations](skills/plan-files/references/plan-operations.md).

PostTool counts unknown calls separately from recognized evidence and mutations. Unknown activity no longer triggers an early stale warning; after three minutes it can request a conditional checkpoint review. Evidence-based early reminders and Stop enforcement remain active.

Run `make behavioral-eval` for an isolated 12→13 rollover/new-session comparison. It verifies the 4,096-character packet, semantic restore diagnosis, risk-aware reminder behavior, finalization enforcement, session routing, and history-first recovery without mutating the working project.

The canonical skill remains host-neutral. Each ownership-aware hook adapter resolves its own session identity and injects a directly executable bind command, so the skill never hardcodes `/home/...` or requires the agent to discover hook scripts. An absolute command produced by a hook may point through a symlink or to the source tree; both are valid.

GitHub's `user-prompt-transformed.py` remains a provider-specific envelope adapter: it preserves the incoming transformed prompt and returns it as `modifiedTransformedPrompt` with candidate context appended. Root resolution, candidate selection and session state remain provider-neutral in the canonical modules it imports.

Grok's native adapter follows the [official hook contract](https://docs.x.ai/build/features/hooks): it validates camelCase `sessionId` against `GROK_SESSION_ID`, maps the shared PreToolUse block verdict to Grok's `deny`, gates Stop when `reason == "end_turn"`, and delegates shutdown/channel_closed to shared SessionEnd cleanup. An allowing `UserPromptSubmit` cannot inject context, so the next denied PreToolUse or pending Stop includes the bounded Task Identity, Goal, and exact bind/release commands. PostToolUse always performs creation-confirmation/cache side effects; it also emits standard `additionalContext` for Grok releases that deliver it, but correctness does not depend on that channel. Grok forcibly ends a turn after eight Stop continuations, so an unfinished lease remains resumable on the next prompt.

Official Grok truncates PreTool denial reasons to 256 Unicode characters before they reach the model. The Grok adapter advertises that transport limit to the shared core: long reasons are written intact to a private feedback file, and the short deny names its path and the gate that fired (ownership, restore, reopen, maintenance, plan format, skill) so the recovery is recognizable before the file is opened. Any tool call containing that current feedback path anywhere in its arguments is allowed, regardless of tool name or other arguments. Other calls still follow normal gates. Feedback access itself does not bind/release a plan; prompt and ownership transitions invalidate the file. No Grok source change, rebuild, or replacement of the official executable is needed. See [routing and hook semantics](skills/plan-files/references/routing-and-hooks.md).

The Antigravity CLI (`agy`) adapter is one Python file, `.agy/hooks/plan-files/scripts/agy_adapter.py`, run for `PreInvocation`, `PreToolUse`, `PostToolUse`, and `Stop`. It checks `conversationId` against `ANTIGRAVITY_CONVERSATION_ID`, runs the turn's first PreInvocation as prompt submit, injects context as `systemMessage` steps, delivers PostToolUse context at the next PreInvocation (agy's PostToolUse cannot inject), renders `block` as `deny` for PreToolUse and `continue` for Stop, and gates only a Stop whose `terminationReason` is `NO_TOOL_CALL`; a Stop with `fullyIdle: false` (background work still running) may end the reply, and the turn agy starts when that work finishes is not routed as a new prompt.

## Install Shape

Install all supported skills and hooks globally from this checkout:

```bash
make install-global
```

`make install-commands` (included above) links short command names into `COMMAND_DIR` (default `~/.local/bin`; it must be on PATH): `plan_state.py`, `plan_edit.py`, `plan_checkpoint.py`, and `pwf-bind-codex`/`pwf-bind-claude`/`pwf-bind-copilot`/`pwf-bind-grok`/`pwf-bind-agy` for the provider bind adapters. While PATH resolves a name to this checkout, hook messages print it instead of `python3 <absolute path>` or `bash <adapter path>`, which keeps each block message shorter; otherwise they keep the full-path spelling. `make check-installs` lists the links.

`make install-hooks` installs only the hooks. Claude Code merges the planning groups in `.claude/settings.json.sample` into the regular global file `~/.claude/settings.json`; missing groups are added, stale or duplicate planning groups are replaced, and unrelated settings and hook groups are preserved even when they share the same event. Codex merges its sample into `~/.codex/hooks.json`. Copilot's global hook config remains a symlink to its `.sample` file. Grok installs an owned native file at `${GROK_HOME:-$HOME/.grok}/hooks/plan-files.json` and leaves every sibling JSON hook untouched. Antigravity CLI keeps every hook in one name-keyed `${AGY_HOME:-$HOME/.gemini/config}/hooks.json`; `make install-hook-agy` writes only its `plan-files` entry, keeps the other names, and writes through a symlinked file. Hook scripts execute from this checkout, so script-only edits apply globally without reinstalling. Rerun the relevant installer after changing a sample definition or moving this checkout.

Install only the native Grok hook into the normal global home:

```bash
make install-hook-grok
```

Install the Grok skill and hook together, or target an isolated runtime explicitly:

```bash
make install-grok
GROK_HOME=/path/to/isolated/grok-home make install-hook-grok
```

Install the skill and hooks for Antigravity CLI (`agy`), then confirm with `/hooks` in agy:

```bash
make install-agy
AGY_HOME=/path/to/isolated/gemini-config make install-hook-agy
```

The Grok installer writes atomically, is byte-idempotent, and refuses to overwrite an unrelated existing `plan-files.json`. `.grok/hooks/plan-files.json.sample` is the source-controlled project example; it deliberately does not end in `.json`, so opening this checkout cannot register a duplicate project layer. Rename/copy it to `.json` only when a trusted project-local layer is intentional, then grant Grok project hook trust.

Do not rename the `.sample` files back to active project-local config names unless a second local hook layer is intentional. Codex and Grok run every matching global and project hook, so enabling both layers executes both configurations.

## License

MIT License.

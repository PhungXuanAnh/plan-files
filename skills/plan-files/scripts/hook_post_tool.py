# skill: internal (run by hooks and adapters, not by the agent)
"""Shared PostToolUse policy: bounded plan context, semantic-risk checkpoint reminders and repair guidance.

A session without an owned plan gets nothing, so non-planning work stays unpolluted.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import time
from typing import NamedTuple

from hook_runtime import (LockedLog, classify, context_output, doc_path, enter_project_root, helper_command,
                          plan_file, plan_state, planning_disabled, privacy_key, shell_quote, state)

MAX_GOAL_CHARS = 700
MAX_PHASE_CHARS = 100
ACTIONABLE_STOP_RISK = ("[plan-files] STOP WILL BLOCK: actionable phases remain. Continue the Active Item and "
                        "remaining phases; checkpoint evidence immediately.")
STATE_KEYS = ("last_phase_num", "last_remaining_count", "last_goal_len", "last_phase_len", "last_nudge_ts",
              "last_plan_fingerprint", "unchanged_tool_count", "unchanged_risk_score", "unchanged_unknown_count",
              "risk_schema", "last_checkpoint_ts", "last_item_nudge_ts", "last_stale_ts", "last_review_ts",
              "item_nudge_streak")


class Nudge(NamedTuple):
    emit: bool
    inject_full: bool
    stale: bool
    review: bool
    lag: int
    unchanged: int
    unknown: int
    risk: int


def setting(name: str, default: int) -> int:
    return integer(os.environ.get(name) or default)


def integer(value: object) -> int:
    try:
        return int(str(value).strip())
    except ValueError:
        return 0


def read_state(path: str) -> dict[str, str]:
    """First `key=value` of each key; a missing file reads as empty."""
    values: dict[str, str] = {}
    try:
        lines = Path(path).read_text(errors="replace").splitlines()
    except OSError:
        return values
    for line in lines:
        key, separator, value = line.partition("=")
        if separator and key not in values:
            values[key] = value
    return values


@contextmanager
def locked(path: str):
    """Yield whether the lock is held; an unopenable lock file skips the guarded work."""
    try:
        lock = open(path, "a")
    except OSError:
        yield False
        return
    with lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield True


def write_state(path: str, values: dict[str, object]) -> None:
    temporary = f"{path}.tmp"
    try:
        with open(temporary, "w") as output:
            output.write("".join(f"{key}={values[key]}\n" for key in STATE_KEYS))
        os.replace(temporary, path)
    except OSError:
        pass


def plan_section(lines: list[str], name: str) -> str:
    """Body of every `## <name>` section without comments or surrounding blank lines."""
    heading = re.compile(rf"^## {re.escape(name)}\s*$")
    captured = []
    capturing = False
    for line in lines:
        if heading.match(line):
            capturing = True
            continue
        if line.startswith("## "):
            capturing = False
        if capturing:
            captured.append(line)
    body = []
    in_comment = False
    for line in captured:
        if "<!--" in line:
            in_comment = True
        if not in_comment:
            body.append(line)
        if "-->" in line:
            in_comment = False
    while body and body[0] == "":
        body.pop(0)
    while body and not body[-1].strip():
        body.pop()
    return "\n".join(body)


class PostToolPolicy:
    def __init__(self, arguments: list[str], raw: str):
        self.provider = arguments[0] if arguments else ""
        self.repo_root = arguments[1] if len(arguments) > 1 else ""
        self.bind_tool = arguments[2] if len(arguments) > 2 else ""
        self.raw = raw

    def run(self) -> str:
        if not self.provider or not os.path.isdir(f"{self.repo_root}/skills/plan-files/scripts"):
            return "{}"
        enter_project_root()
        if planning_disabled():
            return "{}"
        session = state("session-id", stdin=self.raw).output
        if not session:
            return "{}"
        self.session = session
        os.environ["PWF_SESSION_ADAPTER"] = self.provider
        os.environ["PWF_SESSION_ID"] = session
        event = state("event-id", stdin=self.raw).output
        if event and not state("event-check", self.provider, session, event).ok:
            return "{}"
        if state("route-status", self.provider, session).output == "discussing":
            return "{}"
        plan_dir = state("resolve", self.provider, session).output
        mutation_plan = classify("mutation-plan-id", os.getcwd(), stdin=self.raw).output
        if plan_dir and mutation_plan and os.path.basename(plan_dir) != mutation_plan:
            return "{}"
        # Only finish the reservation made by the matching PreTool event.
        if not plan_dir and mutation_plan:
            plan_dir = state("created", self.provider, session, mutation_plan, "--event", event).output
        if not plan_dir:
            return self.ownership_warning()
        self.plan_dir = plan_dir
        return self.plan_context()

    def ownership_warning(self) -> str:
        candidate = state("pending-candidate", self.provider, self.session).output
        # Only the parent routes a prompt; a subagent cannot act on this warning.
        if (candidate and os.access(self.bind_tool, os.X_OK)
                and state("routing-required", self.provider, self.session, "check").ok
                and not classify("subagent-call", stdin=self.raw).ok):
            warning = state("candidate-context", candidate, self.bind_tool).output
            if warning:
                import hook_plan_checks as checks
                return context_output("PostToolUse", "[plan-files] STOP WILL BLOCK: ownership is unresolved for this prompt.\n"
                                      + checks.bounded_warning(warning))
        return "{}"

    def plan_context(self) -> str:
        # Imported only for a session that owns a plan: the parser costs other sessions about 10 ms per call.
        import hook_plan_checks as checks
        plan_dir, session = self.plan_dir, self.session
        plan = plan_file(plan_dir)
        tool_class, weight = "unknown", 1
        try:
            fields = json.loads(classify("tool-class", plan_dir, stdin=self.raw).stdout)
            tool_class, weight = fields["class"], integer(fields["semantic_weight"])
        except (ValueError, KeyError, TypeError):
            pass

        log = LockedLog("post-tool-use.log")
        log("=== post-tool-use ===")
        log(f"scope provider={self.provider} task={os.path.basename(plan_dir)} session={privacy_key(f'{self.provider}:{session}')}")
        log(f"tool class={tool_class} semantic_weight={weight}")
        log(f"cwd: {os.getcwd()}")
        log(f"plan source: {self.provider} session lease -> {plan_dir} -> {plan}")
        log(f"stdin bytes={len(self.raw.rstrip(chr(10)))}")
        if not os.path.isfile(plan):
            log(f"{plan or 'plan.md'}: ABSENT -> emitting {{}} (no-op, zero pollution)")
            return "{}\n"
        log(f"{plan}: present ({os.path.getsize(plan)} bytes)")

        plan_view = checks.read_plan(plan)
        counts = checks.PhaseCounts(plan_view)
        log(f"phases: total={counts.total} complete={counts.complete} in_progress={counts.in_progress} pending={counts.pending} blocked={counts.blocked} deferred={counts.deferred}")

        background = classify("planning-background-warning", stdin=self.raw).output
        # Evaluate before settlement/debounce, so unchanged violations never go silent.
        integrity = checks.integrity_warning(plan, plan_view)
        compaction = checks.budget_warning(plan_dir)
        restore = checks.restore_warning(plan_dir)
        # Zero-weight calls (read-only exploration, plan maintenance) stay quiet on a finished plan.
        reopen = checks.settled_plan_warning(plan_dir, os.getcwd()) if weight > 0 else ""
        stop_risk = ""
        if integrity:
            stop_risk = f"[plan-files] STOP WILL BLOCK: repair plan integrity now.\n{integrity}"
        elif (counts.total > 0 and counts.settled < counts.total
              and counts.settled + counts.in_progress > 0):
            # Stop lets the reply end while the only outstanding work notifies on completion.
            if state("awaits-notification", self.provider, session).ok:
                stop_risk = ("[plan-files] BACKGROUND WORK RUNNING: ending this reply keeps the task until its "
                             "completion notification; do not poll it. Then continue the Active Item and checkpoint evidence.")
            else:
                stop_risk = ACTIONABLE_STOP_RISK
        finalize = ""
        if counts.total > 0 and counts.settled >= counts.total and not integrity:
            if plan_view.contracted:
                issue = plan_state("assert-finalizable", plan, "--project-root", os.getcwd()).output
                if issue != "FINALIZABLE":
                    finalize = (f"[plan-files] FINALIZATION ACTION REQUIRED ({issue}). Verify the settled plan with: "
                                f"{helper_command('plan_checkpoint.py')} --plan {shell_quote(plan)} assert-finalizable "
                                f"--project-root {shell_quote(os.getcwd())}.")
            if not (compaction or restore or finalize or background or reopen):
                return "{}\n"

        trunc_marker = (f"[truncated by post-tool-use hook — full text in {plan}; this section is too long for "
                        "per-call injection, consider shortening it there]")

        def cap(text: str, limit: int, label: str) -> str:
            if len(text) > limit:
                log(f"{label}: {len(text)} chars -> TRUNCATED to {limit}")
                return "\n".join(line[:limit] for line in text.split("\n")) + "\n" + trunc_marker
            log(f"{label}: {len(text)} chars (within cap {limit})")
            return text

        goal_raw = plan_section(plan_view.lines if plan_view else [], "Goal")
        phase_raw = checks.current_phase_pointer(plan_view)
        log(f"extracted Goal: {len(goal_raw)} chars; Current Phase: {len(phase_raw)} chars")
        goal_body = cap(goal_raw, MAX_GOAL_CHARS, "Goal")
        phase_body = cap(phase_raw, MAX_PHASE_CHARS, "Current Phase")

        remaining = checks.remaining_in_phase(plan_view)
        phase_num = remaining.phase if remaining else ""
        remaining_count = str(remaining.count) if remaining else ""
        remaining_line = ""
        if remaining:
            if remaining.count == 0:
                remaining_line = f"{phase_num}: 0 unchecked items in this phase — if all 'Done when' criteria genuinely verified (see anti-substitution rule), mark phase complete."
            else:
                remaining_line = f"{phase_num}: {remaining.count} unchecked item(s). First: {remaining.first}"
            log(f"remaining: count={remaining.count} first({len(remaining.first)} chars)")

        fingerprint = checks.progress_fingerprint(plan)
        context = checks.item_context(plan)
        contracted = bool(context.get("contracted"))
        active_item = checks.single_line(context.get("active_item"))
        active_text = checks.single_line(context.get("active_text"))
        active_evidence = checks.single_line(context.get("active_evidence"))

        decision = self.nudge_decision(log, fingerprint, phase_num, remaining_count, len(goal_body), len(phase_body),
                                       tool_class, weight, contracted and bool(active_item), active_item)
        if decision is None:
            return "{}\n"
        emit_nudge, inject_full, stale, review = decision.emit, decision.inject_full, decision.stale, decision.review
        lag, unchanged, unknown, risk = decision.lag, decision.unchanged, decision.unknown, decision.risk

        emit_context_nudge = emit_nudge
        # A healthy actionable or settled state is advisory and shares the debounce; faults bypass it.
        if stale or review:
            emit_context_nudge = emit_nudge = True
        if not emit_context_nudge:
            if not integrity:
                stop_risk = ""
            finalize = ""
        if stop_risk or compaction or restore or finalize or background or reopen:
            emit_nudge = True
        if not emit_nudge:
            log(f"injection emitted=false chars=0 bytes=0 full=false stale={str(stale).lower()} reason=debounce tool_class={tool_class} risk={risk}")
            log("debounce active -> {} (silent)")
            return "{}\n"

        summary = ""
        if inject_full:
            if goal_body:
                summary = f"## Goal\n{goal_body}"
            if phase_body:
                summary = f"{summary}\n\n## Current Phase\n{phase_body}" if summary else f"## Current Phase\n{phase_body}"

        nudge = ""
        checkpoint = helper_command("plan_checkpoint.py")
        if emit_context_nudge:
            if contracted and active_item:
                # Full item text and rules come once per plan change; until then a reminder is one line.
                if inject_full:
                    nudge = (f"[plan-files] Active Item {active_item}: {active_text} Evidence: {active_evidence or 'pending'}\n"
                             "[plan-files] If this tool result satisfies the outcome, your next workflow operation must be the structured checkpoint before any unrelated tool. Otherwise continue the same item and record material partial/error evidence; arbitrary tool success is not semantic completion.")
                else:
                    nudge = f"[plan-files] Active Item {active_item} unchanged: if this result proves its outcome, run the structured checkpoint before any unrelated tool."
                repeat = setting("PWF_STALE_REPEAT_SECS", 600)
                if stale:
                    nudge += (f"\n[plan-files] STALE ITEM STATE: no plan change for {lag}s across {unchanged} tool result(s) (latest class {tool_class}). Checkpoint {active_item} now if its evidence predicate is true. If it is legitimately a long multi-step item, record what you have with '{checkpoint} progress {active_item} --evidence ...' and keep going. This line repeats at most every {repeat}s until the plan changes.")
                elif review:
                    nudge += (f"\n[plan-files] CHECKPOINT REVIEW: no plan change for {lag}s with {unknown} unclassified tool result(s). Their effect is unknown. Check whether {active_item} has new evidence; if so, record it with '{checkpoint} progress {active_item} --evidence ...' or complete the item when its predicate is true. Otherwise continue the same item. This review repeats at most every {repeat}s until the plan changes.")
            else:
                nudge = (f"[plan-files] Update {plan} with what you just did. If a phase is now complete, update {plan} status. If the plan-files skill rules are no longer in your context (post-/compact, or you have forgotten them), reload them by reading {doc_path('SKILL.md')} before continuing.")
        # The actionable-phases reminder is static, so it travels with the full context only.
        if not inject_full and stop_risk == ACTIONABLE_STOP_RISK:
            stop_risk = ""
        for warning in (stop_risk, reopen, compaction, restore, finalize, background):
            if warning:
                nudge = f"{nudge}\n{checks.bounded_warning(warning)}" if nudge else checks.bounded_warning(warning)
        if inject_full and remaining_line:
            nudge = f"{nudge}\n{remaining_line}"

        if summary:
            text = f"=== Current task (Goal + Current Phase from {plan}) ===\n{summary}\n\n{nudge}"
        else:
            text = nudge
        log(f"injection emitted=true chars={len(text)} bytes={len(text.encode())} full={str(inject_full).lower()} stale={str(stale).lower()} reason=nudge tool_class={tool_class} risk={risk}")
        log(f"additionalContext: {len(text)} chars")
        log("--- additionalContext begin ---")
        log.raw(text + "\n")
        log("--- additionalContext end ---")
        output = context_output("PostToolUse", text)
        log(f"stdout: {len(output)} chars")
        return output + "\n"

    def nudge_decision(self, log, fingerprint: str, phase_num: str, remaining_count: str, goal_len: int,
                       phase_len: int, tool_class: str, weight: int, item_active: bool, active_item: str) -> Nudge | None:
        """Semantic delta and item-aware stale detection, decided and recorded under the cache lock.

        A contracted plan gets one reminder after the first unchanged result and then at most one per
        backed-off interval; parallel bursts share the counter and collapse into the same window.
        """
        nudge_debounce = setting("PWF_NUDGE_DEBOUNCE_SECS", 60)
        item_debounce = setting("PWF_ITEM_NUDGE_DEBOUNCE_SECS", 30)
        risk_threshold = setting("PWF_STALE_RISK_THRESHOLD", 3)
        stale_max_age = setting("PWF_STALE_MAX_AGE_SECS", 180)
        stale_repeat = setting("PWF_STALE_REPEAT_SECS", 600)
        item_nudge_max = setting("PWF_ITEM_NUDGE_MAX_SECS", 240)
        state_file = state("cache", self.provider, self.session).output
        if not state_file:
            return None
        before = read_state(state_file)
        last_nudge = integer(before.get("last_nudge_ts", 0))
        last_checkpoint = integer(before.get("last_checkpoint_ts", 0))
        now = int(time.time())
        log(f"delta (pre-lock): fingerprint='{fingerprint}' (was '{before.get('last_plan_fingerprint', '')}') active_item='{active_item}' unchanged_tools={integer(before.get('unchanged_tool_count', 0))} risk={integer(before.get('unchanged_risk_score', 0))} checkpoint_age={now - last_checkpoint if last_checkpoint > 0 else 0}s")

        emit = inject_full = changed = stale = review = False
        lag = unchanged = risk = unknown = 0
        with locked(f"{state_file}.lock") as acquired:
            if acquired:
                saved = read_state(state_file)
                unchanged = integer(saved.get("unchanged_tool_count", 0))
                risk = integer(saved.get("unchanged_risk_score", 0))
                unknown = integer(saved.get("unchanged_unknown_count", 0))
                checkpoint_ts = integer(saved.get("last_checkpoint_ts", 0))
                item_nudge_ts = integer(saved.get("last_item_nudge_ts", 0))
                stale_ts = integer(saved.get("last_stale_ts", 0))
                review_ts = integer(saved.get("last_review_ts", 0))
                streak = integer(saved.get("item_nudge_streak", 0))
                # Older caches mixed opaque activity into evidence risk; restart those counters.
                if saved.get("risk_schema", "") != "2":
                    risk = unknown = stale_ts = review_ts = 0
                since_nudge = now - integer(saved.get("last_nudge_ts", 0))

                if fingerprint and fingerprint != saved.get("last_plan_fingerprint", ""):
                    changed = True
                elif (phase_num != saved.get("last_phase_num", "") or remaining_count != saved.get("last_remaining_count", "")
                      or str(goal_len) != saved.get("last_goal_len", "") or str(phase_len) != saved.get("last_phase_len", "")):
                    changed = True

                if changed:
                    emit = inject_full = True
                    unchanged = risk = unknown = 0
                    checkpoint_ts = now
                    item_nudge_ts = stale_ts = review_ts = streak = 0
                else:
                    unchanged += 1
                    if tool_class == "unknown":
                        unknown += 1
                    elif tool_class in ("evidence_likely", "operational_mutation"):
                        risk += weight
                    if item_active:
                        lag = now - checkpoint_ts if checkpoint_ts > 0 else 0
                        if risk >= risk_threshold or (risk + unknown > 0 and lag >= stale_max_age):
                            # Re-arm on an interval: past the threshold a growing counter carries no news.
                            if risk > 0:
                                if stale_ts == 0 or now - stale_ts >= stale_repeat:
                                    stale = True
                                    stale_ts = now
                            elif review_ts == 0 or now - review_ts >= stale_repeat:
                                review = True
                                review_ts = now
                        # Back off geometrically: a long browser or E2E journey is many calls on one item.
                        interval = item_debounce
                        remaining_streak = streak
                        while remaining_streak > 0 and interval < item_nudge_max:
                            interval *= 2
                            remaining_streak -= 1
                        interval = min(interval, item_nudge_max)
                        if weight > 0 and (item_nudge_ts == 0 or now - item_nudge_ts >= interval):
                            emit = True
                            item_nudge_ts = now
                            streak += 1
                    elif since_nudge >= nudge_debounce:
                        emit = True

                if emit:
                    last_nudge = now
                write_state(state_file, {
                    "last_phase_num": phase_num, "last_remaining_count": remaining_count, "last_goal_len": goal_len,
                    "last_phase_len": phase_len, "last_nudge_ts": last_nudge, "last_plan_fingerprint": fingerprint,
                    "unchanged_tool_count": unchanged, "unchanged_risk_score": risk, "unchanged_unknown_count": unknown,
                    "risk_schema": 2, "last_checkpoint_ts": checkpoint_ts, "last_item_nudge_ts": item_nudge_ts,
                    "last_stale_ts": stale_ts, "last_review_ts": review_ts, "item_nudge_streak": streak,
                })

        log(f"item_state fingerprint={fingerprint or 'unavailable'} active_item={active_item or 'none'} plan_changed={str(changed).lower()} unchanged_tools={unchanged} risk={risk} tool_class={tool_class} checkpoint_lag={lag}s stale={str(stale).lower()} emit_nudge={str(emit).lower()} inject_full={str(inject_full).lower()} unknown_count={unknown} checkpoint_review={str(review).lower()}")
        return Nudge(emit, inject_full, stale, review, lag, unchanged, unknown, risk)


def post_tool_use(arguments: list[str], raw: str) -> str:
    return PostToolPolicy(arguments, raw).run()

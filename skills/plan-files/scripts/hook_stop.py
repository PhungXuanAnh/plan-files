# skill: internal (run by hooks and adapters, not by the agent)
"""Shared Stop policy: continue actionable or invalid work until every phase settles and finalization succeeds.

A session that keeps stopping without any change to its plan is let go after NO_PROGRESS_LIMIT
repeats: the plan stays unfinished and resumable, and only execution is released.
"""
from __future__ import annotations

from functools import cached_property
import hashlib
import os
from pathlib import Path
import time

import hook_plan_checks as checks
from hook_post_tool import integer, locked, read_state
from hook_runtime import (LockedLog, bind_command, enter_project_root, json_text, plan_file, planning_disabled,
                          privacy_key, shell_quote, state)
from plan_state import finalizability_issues
from session_runtime import turn_id

ALLOW = "{}"
NO_PROGRESS_LIMIT = 5
LAST_ATTEMPT_WARNING = (" LAST ATTEMPT: the next Stop without a plan change ends this turn with the work unfinished. If you "
                        "cannot continue, make your next reply say plainly what is unfinished, why, and what the user can do.")


def text_digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class StopPolicy:
    def __init__(self, arguments: list[str], raw: str, payload: dict):
        self.provider = arguments[0] if arguments else ""
        self.repo_root = arguments[1] if len(arguments) > 1 else ""
        self.pending_guard = arguments[2] if len(arguments) > 2 else "0"
        self.output_style = arguments[3] if len(arguments) > 3 else "top"
        self.bind_tool = arguments[4] if len(arguments) > 4 else ""
        self.raw = raw
        self.payload = payload

    @cached_property
    def log(self) -> LockedLog:
        return LockedLog("agent-stop.log")

    def block(self, reason: str) -> str:
        if self.output_style == "copilot":
            return json_text({"hookSpecificOutput": {"hookEventName": "Stop", "decision": "block", "reason": reason}})
        return json_text({"decision": "block", "reason": reason})

    def record_attempt(self, cause: str) -> tuple[str, int]:
        """This attempt's progress state, and how many Stops in a row the same cause has already blocked.

        A new prompt, or any change of the cause, starts over.
        """
        path = state("stop-state", self.provider, self.session).output
        if not path:
            return "no_progress", NO_PROGRESS_LIMIT
        with locked(f"{path}.lock"):
            previous = read_state(path)
            earlier_cause = previous.get("fingerprint", "")
            if not earlier_cause:
                progress_state, count = "initial", 0
            elif earlier_cause == cause:
                progress_state, count = "no_progress", integer(previous.get("no_progress_count", 0)) + 1
            else:
                progress_state, count = "progress", 0
            try:
                with open(f"{path}.tmp", "w") as output:
                    output.write(f"fingerprint={cause}\nno_progress_count={count}\nlast_stop_ts={int(time.time())}\n")
                os.replace(f"{path}.tmp", path)
            except OSError:
                return "no_progress", NO_PROGRESS_LIMIT  # Repeats that cannot be counted must not block forever.
        return progress_state, count

    def refuse(self, reason: str, cause: str) -> str:
        """Block this Stop for a cause other than unfinished phases, until it has repeated too often."""
        _, count = self.record_attempt(cause)
        if count >= NO_PROGRESS_LIMIT:
            return self.end_unfinished(count)
        if count == NO_PROGRESS_LIMIT - 1:
            reason += LAST_ATTEMPT_WARNING
        output = self.block(reason)
        self.log(f"stop continuation=true output_chars={len(output)} reason={cause.partition(':')[0]} no_progress_count={count}")
        return output

    def end_unfinished(self, count: int) -> str:
        """Let the turn end: release execution, keep the plan and its association for the next prompt."""
        counter = state("stop-state", self.provider, self.session).output
        if counter:
            Path(counter).unlink(missing_ok=True)
        released = state("end-session", self.provider, self.session, self.generation).ok
        self.log(f"stop continuation=false output_chars=2 reason=no-progress-limit no_progress_count={count} "
                 f"released={str(released).lower()}")
        return ALLOW

    def awaits_notification(self) -> bool:
        """The host starts a new turn when background work it reports, or this session's receipts, finish."""
        if self.payload.get("host_background_running") is True:
            return True
        return state("awaits-notification", self.provider, self.session).ok

    def yield_execution(self) -> str | None:
        """Release execution; the output to return instead when that is refused."""
        refusal = state("yield", self.provider, self.session, self.generation)
        if refusal.ok:
            return None
        if self.awaits_notification():
            return ALLOW
        return self.refuse(f"[plan-files] {(refusal.stdout + refusal.stderr).rstrip(chr(10))}", "release")

    def run(self) -> str:
        if not self.provider or not os.path.isdir(f"{self.repo_root}/skills/plan-files/scripts"):
            return ALLOW
        enter_project_root()
        if planning_disabled():
            return ALLOW
        self.session = state("session-id", stdin=self.raw).output
        if not self.session:
            return ALLOW
        os.environ["PWF_SESSION_ADAPTER"] = self.provider
        os.environ["PWF_SESSION_ID"] = self.session
        self.generation = state("generation", self.provider, self.session).output
        os.environ["PWF_TURN_ID"] = turn_id(self.payload)
        current = state("event-current", self.provider, self.session)
        if not current.ok:
            return ALLOW
        health = state("health", self.provider, self.session)
        if not health.ok:
            report = (health.stdout + health.stderr).rstrip("\n")
            return self.refuse(f"[plan-files] Invalid session ownership: {report}. Diagnose the state; an owning session can explicitly handoff a duplicate legacy reservation.", "health")
        # Explicit ambiguity or discussion may wait without clearing the candidate or plan.
        if state("route-status", self.provider, self.session).output in {"waiting", "discussing"}:
            return self.yield_execution() or ALLOW
        plan_dir = state("resolve", self.provider, self.session).output
        if not plan_dir:
            return self.unowned()
        return self.owned(plan_dir)

    def unowned(self) -> str:
        candidate = ""
        if self.pending_guard == "1" and state("routing-required", self.provider, self.session, "check").ok:
            candidate = state("pending-candidate", self.provider, self.session).output
        if candidate:
            context = ""
            if os.access(self.bind_tool, os.X_OK):
                context = state("candidate-context", candidate, self.bind_tool).output
            reason = context or (f"[plan-files] OWNERSHIP ACTION REQUIRED before stopping. Candidate '{candidate}' is still pending. Do not stop or report a blocker. Run the provided bind or release command from the ownership prompt, then continue.")
            return self.refuse(reason, "ownership")
        return self.yield_execution() or ALLOW

    def owned(self, plan_dir: str) -> str:
        plan = plan_file(plan_dir)
        log = self.log
        log("=== agent-stop ===")
        task = os.path.basename(plan_dir)
        log(f"scope provider={self.provider} task={privacy_key(task)} session={privacy_key(f'{self.provider}:{self.session}')}")
        log(f"stdin bytes={len(self.raw.rstrip(chr(10)))}")
        if not os.path.isfile(plan):
            log("plan: ABSENT -> emitting {} (no-op)")
            return "{}\n"
        log(f"plan: present ({os.path.getsize(plan)} bytes)")

        plan_view = checks.read_plan(plan)
        counts = checks.PhaseCounts(plan_view)
        log(f"phases: total={counts.total} complete={counts.complete} in_progress={counts.in_progress} pending={counts.pending} blocked={counts.blocked} deferred={counts.deferred}")
        remaining = checks.remaining_in_phase(plan_view)
        remaining_line = ""
        if remaining:
            if remaining.count > 0:
                remaining_line = f" {remaining.phase}: {remaining.count} unchecked item(s). First unchecked: {remaining.first}"
            log(f"remaining: count={remaining.count}")

        integrity = checks.integrity_warning(plan, plan_view)
        if integrity:
            return self.refuse(integrity, f"integrity:{text_digest(integrity)}") + "\n"

        if counts.settled >= counts.total:
            # Both relinquish execution; paused tasks keep their resume association.
            if counts.blocked == 0 and counts.deferred == 0 and counts.total > 0:
                finish = state("finish", self.provider, self.session, task, self.generation)
                if not finish.ok:
                    if self.awaits_notification():
                        log("decision: ALL COMPLETE, AWAITING BACKGROUND WORK -> lease retained until the host notification")
                        return "{}\n"
                    report = (finish.stdout + finish.stderr).rstrip("\n")
                    if finalizability_issues(plan_view):
                        release = (f"PWF_PROJECT_ROOT={shell_quote(os.getcwd())} "
                                   f"{bind_command(self.provider, self.bind_tool)} release {shell_quote(task)}")
                        report += f". If this prompt did no work under this finished plan, run {release} instead."
                    return self.refuse(f"[plan-files] {report}", f"release:{text_digest(report)}")
                log(f"decision: ALL COMPLETE ({counts.complete}/{counts.total}) -> lease finished, pointer untouched, allow stop")
            else:
                refused = self.yield_execution()
                if refused:
                    return refused
                log(f"decision: ALL SETTLED with blocked={counts.blocked} deferred={counts.deferred} -> execution yielded, association retained, allow stop")
            log("stop continuation=false output_chars=2")
            return "{}\n"

        # Planning mode: every phase still pending, so the agent is discussing the plan, not implementing it.
        if counts.complete == 0 and counts.in_progress == 0 and counts.blocked == 0 and counts.deferred == 0:
            return self.allow_stop(log, "decision: PLANNING MODE (all phases pending) -> emitting {} (allow stop)")
        # Discussion mode: no Current Phase and nothing settled yet, even with a phase tracked in_progress.
        if not remaining and counts.complete == 0 and counts.blocked == 0 and counts.deferred == 0:
            return self.allow_stop(log, "decision: DISCUSSION MODE (Current Phase empty, no settled phase) -> emitting {} (allow stop)")
        if self.awaits_notification():
            log("decision: AWAITING BACKGROUND WORK -> lease retained, allow stop until the host notification")
            log("stop continuation=false output_chars=2")
            return "{}\n"
        return self.continuation(log, plan, counts, remaining_line)

    def allow_stop(self, log: LockedLog, decision: str) -> str:
        refused = self.yield_execution()
        if refused:
            return refused
        log(decision)
        log("stop continuation=false output_chars=2")
        return "{}\n"

    def continuation(self, log: LockedLog, plan: str, counts: checks.PhaseCounts, remaining_line: str) -> str:
        """Block the stop with the named item and repeated-Stop recovery guidance."""
        fingerprint = checks.progress_fingerprint(plan)
        context = checks.item_context(plan)
        active_item = checks.single_line(context.get("active_item"))
        active_text = checks.single_line(context.get("active_text"))
        first_item = checks.single_line(context.get("first_unchecked_item"))
        first_text = checks.single_line(context.get("first_unchecked_text"))
        target_item = active_item or first_item
        target_text = active_text or first_text

        progress_state, no_progress = self.record_attempt(fingerprint or "unavailable")

        target_line = f" Active Item {target_item}: {target_text}" if target_item else ""
        if progress_state == "no_progress":
            recovery = f" No structured plan progress was detected across {no_progress} repeated Stop attempt(s). Do not answer this hook with another summary. Resume the named item now: call the next operational tool; if its evidence is already satisfied, run the structured checkpoint immediately. A failed execution path is not a blocker while a materially different path remains."
            if no_progress >= 2:
                recovery += " If this is because a background/async process (a running command, external job, test run) simply has not finished yet, stop ending the turn just to re-check it -- that only re-triggers this same Stop block. Wait inside the turn instead, with a blocking command, a longer tool timeout or the host's own wait tool (Monitor in Claude Code), or mark this phase 'blocked (reason)' if the wait will genuinely span many turns."
            if no_progress == NO_PROGRESS_LIMIT - 1:
                recovery += LAST_ATTEMPT_WARNING
        elif progress_state == "progress":
            recovery = " Structured plan progress occurred since the previous Stop; continue directly from the named item without a progress-only final."
        else:
            recovery = " Continue directly from the named item without a progress-only final."
        log(f"progress fingerprint={fingerprint or 'unavailable'} state={progress_state} no_progress_count={no_progress} active_item={active_item or 'none'} first_item={first_item or 'none'}")

        if no_progress >= NO_PROGRESS_LIMIT:
            return self.end_unfinished(no_progress) + "\n"

        settled = counts.settled
        reason = (f"[plan-files] Task incomplete ({settled}/{counts.total} phases settled: {counts.complete} complete, {counts.blocked} blocked, {counts.deferred} deferred).{remaining_line}{target_line}{recovery} "
                  "Completing one item or checkpoint is progress, not a stopping boundary. Do not emit a final answer while any phase remains actionable. Continue every unchecked item in every non-settled phase, starting with Current Phase; after each phase, advance Current Phase and keep working until every phase is settled. If a genuine external dependency leaves a phase with no actionable path, update its checkpoint and set '- **Status:** blocked (reason)'. Use '- **Status:** deferred (reason)' only when the user explicitly postpones that phase. Then continue any other non-settled phases; stop only when every phase is complete, blocked, or deferred.")
        log(f"decision: BLOCK ({settled}/{counts.total} phases settled, blocked={counts.blocked} deferred={counts.deferred} progress_state={progress_state} no_progress_count={no_progress})")
        output = self.block(reason)
        log(f"stop continuation=true output_chars={len(output)} progress_state={progress_state} no_progress_count={no_progress}")
        log(f"stdout: {len(output)} chars")
        return output + "\n"


def agent_stop(arguments: list[str], raw: str, payload: dict) -> str:
    return StopPolicy(arguments, raw, payload).run()

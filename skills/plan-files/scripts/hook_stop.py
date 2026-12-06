# skill: internal (run by hooks and adapters, not by the agent)
"""Shared Stop policy: continue actionable or invalid work until every phase settles and finalization succeeds."""
from __future__ import annotations

import os
import time

import hook_plan_checks as checks
from hook_post_tool import integer, locked, read_state
from hook_runtime import LockedLog, enter_project_root, json_text, plan_file, planning_disabled, privacy_key, state
from session_runtime import turn_id

ALLOW = "{}"


class StopPolicy:
    def __init__(self, arguments: list[str], raw: str, payload: dict):
        self.provider = arguments[0] if arguments else ""
        self.repo_root = arguments[1] if len(arguments) > 1 else ""
        self.pending_guard = arguments[2] if len(arguments) > 2 else "0"
        self.output_style = arguments[3] if len(arguments) > 3 else "top"
        self.bind_tool = arguments[4] if len(arguments) > 4 else ""
        self.raw = raw
        self.payload = payload

    def block(self, reason: str) -> str:
        if self.output_style == "copilot":
            return json_text({"hookSpecificOutput": {"hookEventName": "Stop", "decision": "block", "reason": reason}})
        return json_text({"decision": "block", "reason": reason})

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
        return self.block(f"[plan-files] {(refusal.stdout + refusal.stderr).rstrip(chr(10))}")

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
            return self.block(f"[plan-files] Invalid session ownership: {report}. Diagnose the state; an owning session can explicitly handoff a duplicate legacy reservation.")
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
            return self.block(reason)
        return self.yield_execution() or ALLOW

    def owned(self, plan_dir: str) -> str:
        plan = plan_file(plan_dir)
        log = LockedLog("agent-stop.log")
        log("=== agent-stop ===")
        log(f"scope provider={self.provider} task={os.path.basename(plan_dir)} session={privacy_key(f'{self.provider}:{self.session}')}")
        log(f"cwd: {os.getcwd()}")
        log(f"plan source: {self.provider} session lease -> {plan_dir} -> {plan}")
        log(f"stdin bytes={len(self.raw.rstrip(chr(10)))}")
        if not os.path.isfile(plan):
            log(f"{plan or 'plan.md'}: ABSENT -> emitting {{}} (no-op)")
            return "{}\n"
        log(f"{plan}: present ({os.path.getsize(plan)} bytes)")

        lines = checks.read_lines(plan)
        counts = checks.count_phases(lines)
        log(f"phases: total={counts.total} complete={counts.complete} in_progress={counts.in_progress} pending={counts.pending} blocked={counts.blocked} deferred={counts.deferred}")
        pointer = checks.current_phase_pointer(lines)
        remaining = checks.remaining_in_phase(lines, pointer)
        remaining_line = ""
        if remaining:
            if remaining.count > 0:
                remaining_line = f" {remaining.phase}: {remaining.count} unchecked item(s). First unchecked: {remaining.first}"
            log(f"remaining: count={remaining.count}")

        integrity = checks.integrity_warning(plan)
        if integrity:
            output = self.block(integrity)
            log(f"stop continuation=true output_chars={len(output)} reason=integrity")
            return output + "\n"

        if counts.settled >= counts.total:
            # Both relinquish execution; paused tasks keep their resume association.
            if counts.blocked == 0 and counts.deferred == 0 and counts.total > 0:
                finish = state("finish", self.provider, self.session, os.path.basename(plan_dir), self.generation)
                if not finish.ok:
                    if self.awaits_notification():
                        log("decision: ALL COMPLETE, AWAITING BACKGROUND WORK -> lease retained until the host notification")
                        return "{}\n"
                    return self.block(f"[plan-files] {(finish.stdout + finish.stderr).rstrip(chr(10))}")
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

        no_progress = 0
        progress_state = "initial"
        hook_state = state("cache", self.provider, self.session).output
        if hook_state and fingerprint:
            stop_state = f"{hook_state}.stop"
            with locked(f"{stop_state}.lock"):
                previous = read_state(stop_state)
                previous_fingerprint = previous.get("fingerprint", "")
                if previous_fingerprint and previous_fingerprint == fingerprint:
                    no_progress = integer(previous.get("no_progress_count", 0)) + 1
                    progress_state = "no_progress"
                elif previous_fingerprint:
                    progress_state = "progress"
                temporary = f"{stop_state}.tmp"
                try:
                    with open(temporary, "w") as output:
                        output.write(f"fingerprint={fingerprint}\nno_progress_count={no_progress}\nlast_stop_ts={int(time.time())}\n")
                    os.replace(temporary, stop_state)
                except OSError:
                    pass

        target_line = f" Active Item {target_item}: {target_text}" if target_item else ""
        if progress_state == "no_progress":
            recovery = f" No structured plan progress was detected across {no_progress} repeated Stop attempt(s). Do not answer this hook with another summary. Resume the named item now: call the next operational tool; if its evidence is already satisfied, run the structured checkpoint immediately. A failed execution path is not a blocker while a materially different path remains."
            if no_progress >= 2:
                recovery += " If this is because a background/async process (a running command, external job, test run) simply has not finished yet, stop ending the turn just to re-check it -- that only re-triggers this same Stop block. Use a tool that streams its output back into the same turn without ending it instead (for example Claude Code's Monitor tool), or mark this phase 'blocked (reason)' if the wait will genuinely span many turns."
        elif progress_state == "progress":
            recovery = " Structured plan progress occurred since the previous Stop; continue directly from the named item without a progress-only final."
        else:
            recovery = " Continue directly from the named item without a progress-only final."
        log(f"progress fingerprint={fingerprint or 'unavailable'} state={progress_state} no_progress_count={no_progress} active_item={active_item or 'none'} first_item={first_item or 'none'}")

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

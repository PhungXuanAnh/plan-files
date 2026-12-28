#!/usr/bin/env python3
# skill: internal (run by hooks and adapters, not by the agent)
"""Plan checks and the model-facing warnings every hook event shares, on top of plan_state's parser.

Usage (the shell API in hook-common.sh delegates here):
  hook_plan_checks.py count-phases PLAN_FILE        total complete in_progress pending blocked deferred
  hook_plan_checks.py format-issues PLAN_FILE       one issue code per line
  hook_plan_checks.py current-phase PLAN_FILE       the exact `Phase N` pointer, if valid
  hook_plan_checks.py handoff-warning PLAN_DIR
  hook_plan_checks.py budget-warning PLAN_DIR
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import NamedTuple

from hook_runtime import doc_path, helper_command, plan_file, plan_state, script_path, shell_quote
from plan_state import SETTLED, Phase, PlanState, explain_issue, parse_plan, visible_lines

STATUS_ISSUES = ("BLOCKED_NO_REASON", "DEFERRED_NO_REASON", "PHASE_STATUS_INVALID")
PROFILE_LINE = re.compile(r"\*\*Profile:\*\*\s*(A|B|C)\s*$")


def read_plan(plan: str | Path) -> PlanState | None:
    """The parsed plan, or None when the file is missing or is not UTF-8 text."""
    try:
        return parse_plan(Path(plan))
    except (OSError, UnicodeDecodeError):
        return None


class PhaseCounts:
    def __init__(self, state: PlanState | None):
        statuses = [phase.status for phase in state.phases] if state else []
        self.total = len(statuses)
        self.complete = statuses.count("complete")
        self.in_progress = statuses.count("in_progress")
        self.pending = statuses.count("pending")
        self.blocked = statuses.count("blocked")
        self.deferred = statuses.count("deferred")

    @property
    def settled(self) -> int:
        return self.complete + self.blocked + self.deferred

    def __str__(self) -> str:
        return f"{self.total} {self.complete} {self.in_progress} {self.pending} {self.blocked} {self.deferred}"


def truncate(text: str, limit: int) -> str:
    return text[:limit] + "..." if len(text) > limit else text


def section_body(lines: list[str], heading: str) -> list[str]:
    """Non-blank lines of the first `## <heading>` section, up to the next `## ` heading."""
    body = []
    capturing = False
    for line in lines:
        if line.rstrip() == f"## {heading}":
            capturing = True
            continue
        if capturing and line.startswith("## "):
            break
        if capturing and line.strip():
            body.append(line)
    return body


def current_phase_pointer(state: PlanState | None) -> str:
    """The exact `Phase N` pointer of `## Current Phase`, or an empty string."""
    if state is None or state.current_phase is None:
        return ""
    return f"Phase {state.current_phase}"


def layout_valid(visible: list[str]) -> bool:
    """One Current Phase, then one Phases section that holds every phase heading."""
    headings = [line.rstrip() for line in visible if line.startswith("## ")]
    if headings.count("## Current Phase") != 1 or headings.count("## Phases") != 1:
        return False
    if headings.index("## Current Phase") > headings.index("## Phases"):
        return False
    inside = [line for line in section_body(visible, "Phases") if line.startswith("### Phase")]
    everywhere = [line for line in visible if line.startswith("### Phase")]
    return len(inside) == len(everywhere)


def current_phase_valid(state: PlanState, visible: list[str]) -> bool:
    """Current Phase names an existing phase; it may be empty only while no phase has started."""
    if state.current_phase is not None:
        return state.phase(state.current_phase) is not None
    if section_body(visible, "Current Phase"):
        return False
    return all(phase.status in {"", "pending"} for phase in state.phases)


def profile_issue(visible: list[str]) -> str:
    headings = [line for line in visible if line.rstrip() == "## Workflow Profile"]
    if len(headings) != 1:
        return "PROFILE_MISSING"
    for line in section_body(visible, "Workflow Profile"):
        if "**Profile:**" in line:
            return "" if PROFILE_LINE.search(line) else "PROFILE_UNFILLED"
    return "PROFILE_UNFILLED"


def format_issues(state: PlanState | None) -> list[str]:
    """Every structural, status and profile issue code of a plan, in reporting order."""
    if state is None:
        return ["PLAN_UNREADABLE"]
    visible = visible_lines(state.lines)
    issues: list[str] = []
    if "PHASE_HEADING_INVALID" in state.issues:
        issues.append("PHASE_HEADING_INVALID")
    if not layout_valid(visible):
        issues.append("SECTION_LAYOUT_INVALID")
    else:
        if not current_phase_valid(state, visible):
            issues.append("CURRENT_PHASE_INVALID")
        if not state.phases:
            issues.append("NO_PHASES")
    for code in STATUS_ISSUES:
        if code in state.issues:
            issues.append(code)
    profile = profile_issue(visible)
    if profile:
        issues.append(profile)
    # Later parser issues are often consequences of the first one.
    if state.issues and state.issues[0] not in issues:
        issues.append(state.issues[0])
    return issues


def format_message(issue: str, plan: str) -> str:
    """One model-facing explanation per format rule, shared by every hook event."""
    skill = doc_path("SKILL.md")
    messages = {
        "SECTION_LAYOUT_INVALID": f'FORMAT CONTRACT VIOLATION in {plan}: include exactly one "## Current Phase" followed later by exactly one "## Phases", and keep every "### Phase N: Title" heading inside the Phases section.',
        "CURRENT_PHASE_INVALID": f'FORMAT CONTRACT VIOLATION in {plan}: the non-comment body of "## Current Phase" must be empty or exactly "Phase N" naming a phase that exists under "## Phases". Empty is valid ONLY while no phase has ever been complete, in_progress, blocked, or deferred (true discussion/never-started mode) — once any phase has been resolved, Current Phase must name the last resolved phase (e.g. "Phase 10"), even if that phase is complete. Set it to the correct "Phase N" instead of leaving it empty.',
        "PHASE_HEADING_INVALID": f'FORMAT CONTRACT VIOLATION in {plan}: every phase heading must be exactly "### Phase N: Title" with an integer, colon, and non-empty title.',
        "NO_PHASES": f'FORMAT CONTRACT VIOLATION in {plan}: 0 phases detected. Required heading format is exactly "### Phase N: Title" (level-3, colon, no decorations, no backticks), and each phase MUST have one recognized status. See {skill} > FORMAT CONTRACT. Fix the plan file headings/status markers, then continue.',
        "PHASE_STATUS_INVALID": f'FORMAT CONTRACT VIOLATION in {plan}: every phase must have exactly one recognized "- **Status:**" body line, unindented and with nothing after the status or its parenthesised reason.',
        "BLOCKED_NO_REASON": f'FORMAT CONTRACT VIOLATION in {plan}: "**Status:** blocked" requires a non-empty parenthesised reason. Use "- **Status:** blocked (external dependency)" only when a genuine external dependency prevents progress. Do not use it to silence the hook after a transient error.',
        "DEFERRED_NO_REASON": f'FORMAT CONTRACT VIOLATION in {plan}: "**Status:** deferred" requires a non-empty parenthesised reason. Use "- **Status:** deferred (user-directed reason)" only when the user explicitly postpones the phase. Do not use it to silence the hook after a transient error.',
        "PROFILE_MISSING": f'MISSING SECTION in {plan}: "## Workflow Profile" not found. This section is REQUIRED before implementation begins. It declares the agent handoff point: Profile A = PR-Handoff (stop after CI green), B = Staging-Verified (stop after staging E2E), C = Research/Document (no code/PR). Add it between "## Current Phase" and "## Phases", with "**Profile:** A" (or B or C) filled in. See {skill} > Workflow Profile.',
        "PROFILE_UNFILLED": f'UNFILLED SECTION in {plan}: "## Workflow Profile" found but **Profile:** is not set to A, B, or C (placeholder still present or missing). Replace the "[A | B | C]" placeholder with exactly one letter: A (PR-Handoff — stop after CI green + reviewers), B (Staging-Verified — stop after staging E2E passes), or C (Research/Document — deliverable file complete). See {skill} > Workflow Profile.',
        "ACTIVE_ITEM_SECTION_INVALID": f'OUTCOME-ITEM CONTRACT VIOLATION in {plan}: "## Active Item" must appear exactly once, positioned after "## Current Phase" and before "## Phases", and its non-comment body must be empty or exactly one existing ID of the form "P<phase>.<n>" or "V<phase>.<n>" (for example "P2.1"). Fix the section count/position, or replace the body with a single valid ID or leave it empty.',
        "ACTIVE_ITEM_REQUIRED": f'OUTCOME-ITEM CONTRACT VIOLATION in {plan}: Current Phase is in_progress and still has at least one unchecked item, but "## Active Item" is empty. Set its body to exactly one unchecked P/V ID from that phase before continuing work.',
        "ACTIVE_ITEM_INVALID": f'OUTCOME-ITEM CONTRACT VIOLATION in {plan}: "## Active Item" names an ID that either does not exist, is already checked, or belongs to a phase other than Current Phase — or every phase is already settled while Active Item is still non-empty. If every phase is settled, clear Active Item; otherwise set it to exactly one unchecked ID that belongs to Current Phase.',
        "ITEM_ID_INVALID": f'OUTCOME-ITEM CONTRACT VIOLATION in {plan}: every phase checkbox, including completed work, requires a "[P<phase>.<n>]" or "[V<phase>.<n>]" ID right after the checkbox mark. Add one, for example "- [ ] [P2.1] observable outcome".',
        "ITEM_ID_DUPLICATE": f'OUTCOME-ITEM CONTRACT VIOLATION in {plan}: the same P/V ID is used on more than one checkbox. Every ID must be unique across the entire plan file — renumber whichever checkbox duplicates an existing ID.',
        "ITEM_PHASE_MISMATCH": f'OUTCOME-ITEM CONTRACT VIOLATION in {plan}: a checkbox ID phase number does not match the "### Phase N" heading it is written under (for example "[P2.1]" appearing inside "### Phase 3"). Either correct the ID phase number to match its heading, or move the checkbox into the phase its ID names.',
        "ITEM_EVIDENCE_MISSING": f'OUTCOME-ITEM CONTRACT VIOLATION in {plan}: every phase checkbox, including completed work, requires an indented "  - Evidence: ..." line directly beneath it. Add one immediately after the checkbox line, for example "  - Evidence: pending" while the item is unchecked.',
        "CHECKED_ITEM_EVIDENCE_PENDING": f'OUTCOME-ITEM CONTRACT VIOLATION in {plan}: an item is checked "[x]" but its Evidence line is still a placeholder (empty, "pending", "none", "n/a", "todo", or "tbd"). Replace it with concrete non-placeholder evidence — a command result, UI/API state, test result, or artifact reference — before the item may stay checked, or uncheck it if the work is not actually done.',
        "PLAN_UNREADABLE": f'PLAN UNREADABLE: {plan} cannot be read as UTF-8 text. Restore the file or fix its encoding with a native Edit/Write before other work.',
    }
    return messages.get(issue) or f"FORMAT CONTRACT VIOLATION in {plan}: {explain_issue(issue)}."


def unchecked_items(phase: Phase) -> list[str]:
    """Unchecked items as the plan spells them, without the checkbox."""
    texts = []
    for item in phase.items:
        if not item.checked:
            texts.append(f"[{item.item_id}] {item.text}" if item.item_id else item.text)
    return texts


def integrity_warning(plan: str, state: PlanState | None) -> str:
    """Stop-invalid plan state, also enforced before tools and repeated after them."""
    parts = [f"{format_message(code, plan)} Fix the plan structure, then continue." for code in format_issues(state)]
    if state is not None:
        parts.extend(warning for warning in (status_lie(plan, state), stale_pointer(plan, state),
                                             hidden_work(plan, state)) if warning)
    if not parts:
        return ""
    combined = "\n".join(f"({index}/{len(parts)}) {part}" for index, part in enumerate(parts, 1))
    return f"[plan-files] {combined}"


def status_lie(plan: str, state: PlanState) -> str:
    """The first complete phase that still holds unchecked items."""
    for phase in state.phases:
        unchecked = unchecked_items(phase)
        if phase.status == "complete" and unchecked:
            return f"STATUS LIES in {plan}: Phase {phase.num} is marked '**Status:** complete' but still has {len(unchecked)} unchecked '- [ ]' item(s). First: {truncate(unchecked[0], 200)} | Either (a) finish the items and check the boxes, or (b) demote the phase to '**Status:** in_progress' and update '## Current Phase' to Phase {phase.num}, or (c) split the remaining items into a new '### Phase N+1: ...' with '**Status:** pending'. Do not stop with unchecked items inside a 'complete' phase."
    return ""


def stale_pointer(plan: str, state: PlanState) -> str:
    """Current Phase names a settled phase while another phase is still actionable."""
    current = state.phase(state.current_phase) if state.current_phase is not None else None
    if current is None or current.status not in SETTLED:
        return ""
    for phase in state.phases:
        if phase.status not in SETTLED:
            return f"STALE '## Current Phase' in {plan}: it points at settled Phase {current.num}, but Phase {phase.num} is actionable. Add its outcome items while it is pending, then run python3 {script_path('plan_checkpoint.py')} start <first-item-id>; this moves Current Phase, Active Item, status, and Resume Checkpoint together. For a new phase use python3 {script_path('plan_edit.py')} --expected-fingerprint <file-sha256> phase-add --title '<title>' --item '<outcome>' --start. Do not set an empty phase to in_progress or edit the execution fields separately."
    return ""


def hidden_work(plan: str, state: PlanState) -> str:
    """Unchecked work renamed to `### Step N:` would be invisible to every phase scan."""
    heading = non_phase_work(visible_lines(state.lines))
    if not heading:
        return ""
    return f"FORMAT CONTRACT VIOLATION in {plan}: heading '### {heading}' contains unchecked '- [ ]' work items but is NOT a recognized phase heading. The ONLY heading form recognized as work is '### Phase N: Title' (level-3, the literal word 'Phase', a number, a colon). Rename it to a valid phase and add one recognized status. Do NOT stop until every block of unchecked work lives under a '### Phase N:' heading."


def non_phase_work(visible: list[str]) -> str:
    """The first non-phase `### ` heading whose body holds unchecked work."""
    heading = ""
    for line in visible:
        if line.startswith("## ") or re.match(r"### Phase\s+\d", line):
            heading = ""
        elif line.startswith("### "):
            heading = line.removeprefix("### ").strip()
        elif heading and line.startswith("- [ ]"):
            return truncate(heading, 200)
    return ""


def bounded_warning(text: str, limit: int = 3000) -> str:
    """Repeated context stays bounded; full diagnosis remains available to Stop."""
    if len(text) > limit:
        return f"{text[:limit]}… [diagnosis shortened; read the owned plan and {doc_path('references/format-contract.md')} for repair]"
    return text


def budget_warning(plan_dir: str) -> str:
    plan = plan_file(plan_dir)
    if not plan_dir or not os.path.isfile(plan):
        return ""
    return plan_state("budget-warning", plan).output


def handoff_warning(plan_dir: str) -> str:
    """A handoff is stale when any required planning file is newer than it."""
    handoff = Path(plan_dir) / "handoff.md"
    if not plan_dir or not handoff.is_file():
        return ""
    handoff_time = handoff.stat().st_mtime_ns
    newer = []
    for name in ("plan.md", "tasks.md", "findings.md", "decisions.md"):
        path = Path(plan_dir) / name
        if path.is_file() and path.stat().st_mtime_ns > handoff_time:
            newer.append(name)
    if not newer:
        return ""
    return f"[plan-files] STALE HANDOFF: {', '.join(newer)} is newer than handoff.md. Ignore handoff.md on resume; refresh it only after final planning updates when intentionally pausing."


def restore_warning(plan_dir: str, with_discussion: bool = False) -> str:
    """Restore issue metadata and repairs; planning file bodies stay unloaded."""
    plan = plan_file(plan_dir)
    if not plan_dir or not os.path.isfile(plan):
        return ""
    try:
        report = json.loads(plan_state("restore-check", plan).stdout)
    except ValueError:
        return ""
    if not isinstance(report, dict):
        return ""
    if report.get("discussion_mode"):
        if not with_discussion:
            return ""
        return ("[plan-files] DISCUSSION ONLY. Start the user-authorized Active Item before operational work: "
                f"{helper_command('plan_checkpoint.py')} start <ID>.")
    if report.get("ok", True):
        return ""
    issues = report.get("issues", [])
    try:
        parts = ["{code} in {source} ## {heading}: {repair}".format(**issue) for issue in issues[:3]]
    except (KeyError, TypeError):
        return ""
    if len(issues) > len(parts):
        parts.append(f"{len(issues) - len(parts)} more issue(s)")
    return ("[plan-files] RESTORE STATE ACTION REQUIRED: " + "; ".join(parts) +
            f". For the bounded complete diagnosis run: {helper_command('plan_state.py')} restore-check {plan}")


def settled_plan_warning(plan_dir: str, root: str, discuss: str = "", release: str = "") -> str:
    """Reopen guidance for a plan whose every phase is complete, blocked or deferred.

    Such a plan has nowhere to record new work and Stop accepts it as finished, so further
    work must reopen or resume it. Every command stays literal and copy-runnable.
    """
    plan = plan_file(plan_dir)
    if not plan_dir or not os.path.isfile(plan):
        return ""
    counts = PhaseCounts(read_plan(plan))
    if counts.total == 0 or counts.settled != counts.total:
        return ""
    edit = helper_command("plan_edit.py")
    checkpoint = helper_command("plan_checkpoint.py")
    plan_arg, root_arg = shell_quote(plan), shell_quote(root)
    try:
        sha = hashlib.sha256(Path(plan).read_bytes()).hexdigest()
    except OSError:
        sha = ""
    discuss = f"run exactly {discuss}" if discuss else "run the discussion bind command instead"
    release = f"run exactly {release}" if release else "run the release bind command"
    return (f"[plan-files] SETTLED PLAN REOPEN REQUIRED: all {counts.total} phases in {plan} are complete, blocked, or deferred. "
            "Editing only this plan's own files (handoff, findings, narrative sections) needs no reopen: use native Edit/Write on them or the section-replace/entry-append helper verbs, never an inline script. "
            f"For any other work, from {root} run one option (helpers default --plan to this session lease). "
            f'(1) Distinct new work: {edit} --compact --expected-fingerprint {sha} reopen --title "<phase title>" --decision "| <ID> | <what the user authorized> | <why> | <date> |" --item "<first outcome>"; add --supersede <OLD-ID> for a replaced decision, more --item/--verify for the phase, --goal/--deliverable/--non-goals/--profile if scope moved. '
            f'(2) Resume a blocked/deferred phase, keeping its IDs and evidence: {edit} --expected-fingerprint {sha} resume <N> --decision "| <ID> | Resume the existing work | User authorized resumption | <date> |". '
            f"(3) Discussion only, deliverable not executed: {discuss} (allows a discussion Stop with execution gated; never use it to pause authorized implementation). "
            f"(4) No new work authorized: {checkpoint} --plan {plan_arg} deactivate-pointer --project-root {root_arg}, then {checkpoint} --plan {plan_arg} assert-finalizable --project-root {root_arg}. "
            "If that already reported ok (including session_finish at_stop), do not rerun it; read-only diagnosis stays allowed. Otherwise end this reply so Stop releases the session. "
            f"(5) This prompt's work is unrelated to this plan: {release}, then do that work without this plan.")


class RemainingItems(NamedTuple):
    phase: str
    count: int
    first: str


def remaining_in_phase(state: PlanState | None) -> RemainingItems | None:
    """Unchecked items of Current Phase: count and first text."""
    phase = state.phase(state.current_phase) if state and state.current_phase is not None else None
    if phase is None:
        return None
    unchecked = unchecked_items(phase)
    first = truncate(unchecked[0], 200) if unchecked else ""
    return RemainingItems(f"Phase {phase.num}", len(unchecked), first)


def item_context(plan: str) -> dict:
    try:
        return json.loads(plan_state("context", plan).stdout)
    except ValueError:
        return {}


def progress_fingerprint(plan: str) -> str:
    return plan_state("fingerprint", plan).output


def single_line(value: object) -> str:
    return " ".join(str(value or "").split())


def cli() -> int:
    if len(sys.argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    operation, argument = sys.argv[1:]
    if operation == "count-phases":
        print(PhaseCounts(read_plan(argument)))
    elif operation == "current-phase":
        print(current_phase_pointer(read_plan(argument)), end="")
    elif operation == "format-issues":
        print("\n".join(format_issues(read_plan(argument))), end="")
    elif operation == "handoff-warning":
        print(handoff_warning(argument), end="")
    elif operation == "budget-warning":
        print(budget_warning(argument), end="")
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())

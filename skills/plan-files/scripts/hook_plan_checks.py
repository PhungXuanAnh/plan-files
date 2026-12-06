#!/usr/bin/env python3
# skill: internal (run by hooks and adapters, not by the agent)
"""Plan structure checks and the model-facing warnings every hook event shares.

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

STATUS_PATTERNS = (
    ("complete", re.compile(r"\*\*Status:\*\*\s*complete([^a-zA-Z_]|$)")),
    ("in_progress", re.compile(r"\*\*Status:\*\*\s*in_progress([^a-zA-Z_]|$)")),
    ("pending", re.compile(r"\*\*Status:\*\*\s*pending([^a-zA-Z_]|$)")),
    ("blocked", re.compile(r"\*\*Status:\*\*\s*blocked\s*\(\s*[^)\s][^)]*\)")),
    ("deferred", re.compile(r"\*\*Status:\*\*\s*deferred\s*\(\s*[^)\s][^)]*\)")),
)
STRICT_STATUS_LINE = re.compile(
    r"^\s*-\s+\*\*Status:\*\*\s*((complete|in_progress|pending)\s*"
    r"|(blocked|deferred)\s*\(\s*[^)\s].*\)\s*)$")
PHASE_HEADING = re.compile(r"^### Phase\s+\d+:\s+\S")
PHASE_HEADING_PREFIX = re.compile(r"^### Phase\s+\d+:\s+")
CURRENT_PHASE_BODY = re.compile(r"^Phase\s+\d+\s*$")
SETTLED = ("complete", "blocked", "deferred")


def read_lines(path: str | Path) -> list[str]:
    try:
        return Path(path).read_text(errors="replace").splitlines()
    except OSError:
        return []


def uncommented_lines(lines: list[str]) -> list[str]:
    """Lines outside HTML comments; a line that opens or closes a comment is dropped whole."""
    kept = []
    in_comment = False
    for line in lines:
        if "<!--" in line:
            in_comment = True
        if in_comment:
            if "-->" in line:
                in_comment = False
            continue
        kept.append(line)
    return kept


def visible_lines(lines: list[str]) -> list[str]:
    """Lines with every comment line blanked, keeping line positions (plan_state.visible_lines)."""
    visible = []
    in_comment = False
    for line in lines:
        if "<!--" in line:
            in_comment = True
        visible.append("" if in_comment else line)
        if in_comment and "-->" in line:
            in_comment = False
    return visible


def line_status(line: str) -> str:
    for status, pattern in STATUS_PATTERNS:
        if pattern.search(line):
            return status
    return ""


class PhaseSummary:
    """One `### Phase` block: number, status, unchecked item count and first unchecked text."""

    def __init__(self, number: str):
        self.number = number
        self.status = ""
        self.unchecked = 0
        self.first_unchecked = ""


def phase_summaries(lines: list[str]) -> list[PhaseSummary]:
    """One entry per `### Phase` block, from its heading to the next ### or ## heading."""
    phases: list[PhaseSummary] = []
    current: PhaseSummary | None = None
    for line in uncommented_lines(lines):
        if line.startswith("### Phase"):
            number = re.search(r"Phase\s+(\d+)", line)
            current = PhaseSummary(number.group(1) if number else "")
            phases.append(current)
            continue
        if line.startswith("### ") or line.startswith("## "):
            current = None
            continue
        if current is None:
            continue
        if line.startswith("- [ ]"):
            current.unchecked += 1
            if not current.first_unchecked:
                current.first_unchecked = truncate(re.sub(r"^- \[ \] *", "", line).replace("\t", " "), 200)
            continue
        if not current.status:
            current.status = line_status(line)
    return phases


class PhaseCounts:
    def __init__(self):
        self.total = self.complete = self.in_progress = self.pending = self.blocked = self.deferred = 0

    @property
    def settled(self) -> int:
        return self.complete + self.blocked + self.deferred

    def __str__(self) -> str:
        return f"{self.total} {self.complete} {self.in_progress} {self.pending} {self.blocked} {self.deferred}"


def count_phases(lines: list[str]) -> PhaseCounts:
    counts = PhaseCounts()
    for phase in phase_summaries(lines):
        counts.total += 1
        if phase.status:
            setattr(counts, phase.status, getattr(counts, phase.status) + 1)
    return counts


def truncate(text: str, limit: int) -> str:
    return text[:limit] + "..." if len(text) > limit else text


def section_body(lines: list[str], heading: str) -> list[str]:
    """Lines of the first `## <heading>` section, up to the next `## ` heading."""
    pattern = re.compile(rf"^## {re.escape(heading)}\s*$")
    body = []
    capturing = False
    for line in lines:
        if pattern.match(line):
            capturing = True
            continue
        if capturing and line.startswith("## "):
            break
        if capturing:
            body.append(line)
    return body


def current_phase_pointer(lines: list[str]) -> str:
    """The exact `Phase N` pointer of `## Current Phase`, or an empty string."""
    body = []
    in_comment = False
    for line in section_body(lines, "Current Phase"):
        if "<!--" in line:
            in_comment = True
        if not in_comment and line.strip():
            body.append(line)
        if in_comment and "-->" in line:
            in_comment = False
    if len(body) == 1 and CURRENT_PHASE_BODY.match(body[0]):
        return body[0]
    return ""


def phase_lines_in_section(visible: list[str]) -> list[str]:
    return [line for line in section_body(visible, "Phases") if line.startswith("### Phase")]


def format_issues(path: str) -> list[str]:
    """Every structural, status and profile issue code of a plan, in reporting order."""
    lines = read_lines(path)
    counts = count_phases(lines)
    visible = visible_lines(lines)
    issues: list[str] = []

    def add(code: str) -> None:
        if code not in issues:
            issues.append(code)

    current_headings = [index for index, line in enumerate(visible) if re.match(r"^## Current Phase\s*$", line)]
    phases_headings = [index for index, line in enumerate(visible) if re.match(r"^## Phases\s*$", line)]
    layout_bad = len(current_headings) != 1 or len(phases_headings) != 1
    if not layout_bad and current_headings[0] >= phases_headings[0]:
        layout_bad = True

    for line in visible:
        if line.startswith("### Phase") and not PHASE_HEADING.match(line):
            add("PHASE_HEADING_INVALID")
        if re.match(r"^### Phase.*\[(complete|in_progress|pending)\]\s*$", line):
            add("PHASE_HEADING_INVALID")

    if not layout_bad and len(phase_lines_in_section(visible)) != counts.total:
        layout_bad = True
    if layout_bad:
        add("SECTION_LAYOUT_INVALID")
    else:
        add_current_phase_issue(visible, counts, add)

    no_reason = False
    status_lines = [line for line in visible if re.search(r"\*\*Status:\*\*\s*blocked", line)]
    if any(not STATUS_PATTERNS[3][1].search(line) for line in status_lines):
        add("BLOCKED_NO_REASON")
        no_reason = True
    bare_deferred = re.compile(r"\*\*Status:\*\*\s*deferred(\s*\(\s*\)|\s*$|\s+[^(])")
    deferred_lines = [line for line in visible if re.search(r"\*\*Status:\*\*\s*deferred", line)]
    if (any(bare_deferred.search(line) for line in visible)
            and any(not STATUS_PATTERNS[4][1].search(line) for line in deferred_lines)):
        add("DEFERRED_NO_REASON")
        no_reason = True

    if counts.total == 0:
        add("NO_PHASES")
    # A bare blocked/deferred marker is also an unrecognized status; the specific code above says more.
    if not no_reason and phase_status_invalid(visible):
        add("PHASE_STATUS_INVALID")

    profile_headings = [line for line in visible if re.match(r"^## Workflow Profile\s*$", line)]
    if len(profile_headings) != 1:
        add("PROFILE_MISSING")
    else:
        profile_line = ""
        for line in section_body(visible, "Workflow Profile"):
            if "**Profile:**" in line:
                profile_line = line
                break
        if not re.search(r"\*\*Profile:\*\*\s*(A|B|C)\s*$", profile_line):
            add("PROFILE_UNFILLED")

    item_issue = item_contract_issue(path)
    if item_issue:
        add(item_issue)
    return issues


def add_current_phase_issue(visible: list[str], counts: PhaseCounts, add) -> None:
    body = [line for line in section_body(visible, "Current Phase") if line.strip()]
    if len(body) > 1:
        add("CURRENT_PHASE_INVALID")
    elif body:
        if not CURRENT_PHASE_BODY.match(body[0]):
            add("CURRENT_PHASE_INVALID")
            return
        number = re.search(r"\d+", body[0]).group(0)
        target = re.compile(rf"^### Phase\s+{number}:\s+")
        if not any(target.match(line) for line in phase_lines_in_section(visible)):
            add("CURRENT_PHASE_INVALID")
    elif counts.in_progress or counts.complete or counts.blocked or counts.deferred:
        add("CURRENT_PHASE_INVALID")


def phase_status_invalid(visible: list[str]) -> bool:
    """Some strict `### Phase N: Title` block lacks exactly one strict status line."""
    markers = None
    for line in visible + ["## "]:
        if PHASE_HEADING_PREFIX.match(line) or line.startswith("### ") or line.startswith("## "):
            if markers is not None and markers != 1:
                return True
            markers = 0 if PHASE_HEADING_PREFIX.match(line) else None
            continue
        if markers is not None and STRICT_STATUS_LINE.match(line):
            markers += 1
    return False


def item_contract_issue(path: str) -> str:
    result = plan_state("validate", path)
    if result.returncode == 2 and result.output:
        return result.output
    if not result.ok:
        return "ITEM_STATE_TOOL_UNAVAILABLE"
    return ""


def format_message(issue: str, plan: str) -> str:
    """One model-facing explanation per format rule, shared by every hook event."""
    skill = doc_path("SKILL.md")
    messages = {
        "SECTION_LAYOUT_INVALID": f'FORMAT CONTRACT VIOLATION in {plan}: include exactly one "## Current Phase" followed later by exactly one "## Phases", and keep every "### Phase N: Title" heading inside the Phases section.',
        "CURRENT_PHASE_INVALID": f'FORMAT CONTRACT VIOLATION in {plan}: the non-comment body of "## Current Phase" must be empty or exactly "Phase N" naming a phase that exists under "## Phases". Empty is valid ONLY while no phase has ever been complete, in_progress, blocked, or deferred (true discussion/never-started mode) — once any phase has been resolved, Current Phase must name the last resolved phase (e.g. "Phase 10"), even if that phase is complete. Set it to the correct "Phase N" instead of leaving it empty.',
        "PHASE_HEADING_INVALID": f'FORMAT CONTRACT VIOLATION in {plan}: every phase heading must be exactly "### Phase N: Title" with an integer, colon, and non-empty title.',
        "NO_PHASES": f'FORMAT CONTRACT VIOLATION in {plan}: 0 phases detected. Required heading format is exactly "### Phase N: Title" (level-3, colon, no decorations, no backticks), and each phase MUST have one recognized status. See {skill} > FORMAT CONTRACT. Fix the plan file headings/status markers, then continue.',
        "PHASE_STATUS_INVALID": f'FORMAT CONTRACT VIOLATION in {plan}: every phase must have exactly one recognized "- **Status:**" body line.',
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
        "ITEM_STATE_TOOL_UNAVAILABLE": f'ENVIRONMENT ISSUE while validating outcome items in {plan}: python3 or {script_path("plan_state.py")} could not be run (missing python3 on PATH, or the skill scripts directory is not intact). This is not a plan-content problem — fix the environment and retry; do not edit the plan to work around it.',
    }
    return messages.get(issue, "")


def integrity_warning(plan: str) -> str:
    """Stop-invalid plan state, also enforced before tools and repeated after them."""
    lines = read_lines(plan)
    counts = count_phases(lines)
    pointer = current_phase_pointer(lines)
    parts = [f"{format_message(code, plan)} Fix the plan structure, then continue." for code in format_issues(plan)]

    summaries = phase_summaries(lines)
    for phase in summaries:
        if phase.number and phase.status == "complete" and phase.unchecked > 0:
            parts.append(f"STATUS LIES in {plan}: Phase {phase.number} is marked '**Status:** complete' but still has {phase.unchecked} unchecked '- [ ]' item(s). First: {phase.first_unchecked} | Either (a) finish the items and check the boxes, or (b) demote the phase to '**Status:** in_progress' and update '## Current Phase' to Phase {phase.number}, or (c) split the remaining items into a new '### Phase N+1: ...' with '**Status:** pending'. Do not stop with unchecked items inside a 'complete' phase.")
            break

    # A pointer at a settled phase is stale only while another phase is still actionable.
    if pointer and counts.settled < counts.total:
        current_number = re.search(r"\d+", pointer).group(0)
        current_status = ""
        next_incomplete = ""
        for phase in summaries:
            if not phase.number:
                continue
            if phase.number == current_number:
                current_status = phase.status
            if not next_incomplete and phase.status not in SETTLED:
                next_incomplete = f"Phase {phase.number}"
        if current_status in SETTLED and next_incomplete:
            parts.append(f"STALE '## Current Phase' in {plan}: it points at settled {pointer}, but {next_incomplete} is actionable. Add its outcome items while it is pending, then run python3 {script_path('plan_checkpoint.py')} start <first-item-id>; this moves Current Phase, Active Item, status, and Resume Checkpoint together. For a new phase use python3 {script_path('plan_edit.py')} --expected-fingerprint <file-sha256> phase-add --title '<title>' --item '<outcome>' --start. Do not set an empty phase to in_progress or edit the execution fields separately.")

    # Unchecked work renamed to `### Step N:` would be invisible to every phase scan.
    heading = non_phase_work(lines)
    if heading:
        parts.append(f"FORMAT CONTRACT VIOLATION in {plan}: heading '### {heading}' contains unchecked '- [ ]' work items but is NOT a recognized phase heading. The ONLY heading form recognized as work is '### Phase N: Title' (level-3, the literal word 'Phase', a number, a colon). Rename it to a valid phase and add one recognized status. Do NOT stop until every block of unchecked work lives under a '### Phase N:' heading.")

    if not parts:
        return ""
    combined = "\n".join(f"({index}/{len(parts)}) {part}" for index, part in enumerate(parts, 1))
    return f"[plan-files] {combined}"


def non_phase_work(lines: list[str]) -> str:
    """The first non-phase `### ` heading whose body holds unchecked work."""
    heading = ""
    is_phase = False
    unchecked = 0
    for line in uncommented_lines(lines) + ["## "]:
        if line.startswith("### ") or line.startswith("## "):
            if heading and unchecked and not is_phase:
                return truncate(heading, 200)
            heading = re.sub(r"^### *", "", line) if line.startswith("### ") else ""
            is_phase = bool(re.match(r"^### Phase\s+\d", line))
            unchecked = 0
            continue
        if heading and line.startswith("- [ ]"):
            unchecked += 1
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
    counts = count_phases(read_lines(plan))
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


def remaining_in_phase(lines: list[str], pointer: str) -> RemainingItems | None:
    """Unchecked items of the phase a `Phase N` pointer names: count and first text."""
    match = re.search(r"Phase [0-9]+", pointer)
    if not match:
        return None
    phase = match.group(0)
    heading = re.compile(rf"^### {phase}([: ]|$)")
    count = 0
    first = ""
    in_phase = False
    for line in uncommented_lines(lines):
        if line.startswith("### "):
            if in_phase:
                break
            in_phase = bool(heading.match(line))
            continue
        if in_phase and line.startswith("- [ ]"):
            count += 1
            if not first:
                first = re.sub(r"^- \[ \] *", "", line)
    return RemainingItems(phase, count, truncate(first, 200))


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
        print(count_phases(read_lines(argument)))
    elif operation == "current-phase":
        print(current_phase_pointer(read_lines(argument)), end="")
    elif operation == "format-issues":
        print("\n".join(format_issues(argument)), end="")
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

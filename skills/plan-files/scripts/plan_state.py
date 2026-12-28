#!/usr/bin/env python3
"""Parse and validate plan-files outcome-item state."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from plan_paths import PLAN_FILENAMES, conflicting_plan_files, resolve_plan_file


PHASE_RE = re.compile(r"^### Phase\s+(\d+):\s+(?!.*\[(?:complete|in_progress|pending)\]\s*$)(.+?)\s*$")
CHECKBOX_RE = re.compile(r"^- \[([ xX])\](?: \[([PV]\d+\.\d+)\])?\s+(.+)$")
ITEM_ID_RE = re.compile(r"^[PV](\d+)\.(\d+)$")
EVIDENCE_RE = re.compile(r"^  - Evidence:\s*(.*)$")
STATUS_RE = re.compile(r"^- \*\*Status:\*\*\s+(complete|in_progress|pending|blocked|deferred)(?:\s+\((.*)\))?\s*$")
MISSING_REASON_ISSUES = {"blocked": "BLOCKED_NO_REASON", "deferred": "DEFERRED_NO_REASON"}
SETTLED = {"complete", "blocked", "deferred"}
PLACEHOLDER_EVIDENCE = {"", "pending", "none", "n/a", "todo", "tbd"}
PLACEHOLDER_TEXT = {"", "-", "pending", "todo", "tbd", "n/a", "na", "unknown"}
STATUS_ISSUES = ("BLOCKED_NO_REASON", "DEFERRED_NO_REASON", "PHASE_STATUS_INVALID")
PROFILE_RE = re.compile(r"\*\*Profile:\*\*\s*([ABC])")
PROFILE_LINE = re.compile(r"\*\*Profile:\*\*\s*(A|B|C)\s*$")
TASK_OUTPUT_RE = re.compile(r"^- Task\s*[—–-]\s*\S", re.IGNORECASE)
URL_RE = re.compile(r"https?://\S")


def pointer_path(project_root: Path) -> Path:
    return project_root / ".plan-files"


def plan_root(project_root: Path) -> Path:
    return project_root / "tmp" / "plan-files"


def resolve_project_root(start: Path | None = None) -> Path:
    """Resolve the true project root from a directory, via the shared resolver.

    A fixed parent-count (e.g. `plan.parents[3]`) breaks the moment a plan
    lives somewhere the storage model's usual depth doesn't hold — a
    submodule, a non-git multi-repo workspace, or any other layout the
    shared resolver already handles. Delegate to it instead of assuming.
    """
    origin = start or Path.cwd()
    resolver = Path(__file__).resolve().parent / "resolve-project-root.sh"
    result = subprocess.run(
        ["bash", str(resolver), str(origin)],
        capture_output=True,
        text=True,
        check=False,
    )
    output = result.stdout.strip()
    return Path(output) if output else origin


def active_plan_path(project_root: Path | None = None) -> Path:
    """Resolve the current prompt's session lease; never use the root marker."""
    from session_state import active_plan
    return active_plan(project_root)


def resolve_plan_argument(explicit: Path | None, project_root: Path | None = None) -> Path:
    """Use the explicit plan when given, else the workspace's active plan."""
    if explicit is None:
        return active_plan_path(project_root)
    if explicit.name in PLAN_FILENAMES and not explicit.exists():
        return resolve_plan_file(explicit.parent)
    return explicit


FILE_BUDGETS: dict[str, tuple[int, int]] = {
    **dict.fromkeys(PLAN_FILENAMES, (300, 24 * 1024)),
    "findings.md": (250, 32 * 1024),
    "decisions.md": (150, 12 * 1024),
    "handoff.md": (50, 6 * 1024),
}
TASKS_PHASE_LIMIT = 12
TASKS_ITEM_LIMIT = 100
CURRENT_PHASE_ITEM_LIMIT = 15
CURRENT_PHASE_BYTE_LIMIT = 4 * 1024
DEFAULT_VIEW_CHARS = 4 * 1024
DEFAULT_OVERVIEW_CHARS = 4 * 1024
MIN_OVERVIEW_CHARS = 2 * 1024
ACTIVE_TEXT_CHARS = 300
ACTIVE_EVIDENCE_CHARS = 500
EXTERNAL_STATE_RE = re.compile(
    r"\[external-state\s+observed=([^\s\]]+)\s+reverify-after=([^\s\]]+)\]",
    re.IGNORECASE,
)


@dataclass
class Item:
    item_id: str | None
    phase_num: int
    line_index: int
    checked: bool
    text: str
    evidence_index: int | None
    evidence: str


@dataclass
class Phase:
    num: int
    title: str
    status: str
    heading_index: int
    end_index: int
    items: list[Item]


@dataclass
class PlanState:
    path: Path
    lines: list[str]
    contracted: bool
    current_phase: int | None
    active_item: str | None
    phases: list[Phase]
    issues: list[str]

    @property
    def items(self) -> list[Item]:
        return [item for phase in self.phases for item in phase.items if item.item_id]

    def item(self, item_id: str) -> Item | None:
        return next((item for item in self.items if item.item_id == item_id), None)

    def phase(self, num: int) -> Phase | None:
        return next((phase for phase in self.phases if phase.num == num), None)


def _section_indices(lines: list[str], heading: str) -> list[int]:
    return [index for index, line in enumerate(lines) if line.strip() == heading]


def _section_end(lines: list[str], start: int) -> int:
    for index in range(start + 1, len(lines)):
        if lines[index].startswith("## "):
            return index
    return len(lines)


def visible_lines(lines: list[str]) -> list[str]:
    """Blank every line inside an HTML comment, keeping line positions."""
    visible: list[str] = []
    in_comment = False
    for line in lines:
        if "<!--" in line:
            in_comment = True
        visible.append("" if in_comment else line)
        if "-->" in line:
            in_comment = False
    return visible


def _visible_body(lines: list[str], start: int, end: int) -> list[str]:
    body = visible_lines(lines[start + 1 : end])
    return [line.strip() for line in body if line.strip()]


def file_fingerprint(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _bounded_text(text: str, max_chars: int) -> tuple[str, bool]:
    if max_chars <= 0 or len(text) <= max_chars:
        return text, False
    return text[:max_chars], True


def section_text(path: Path, heading: str) -> str:
    lines = path.read_text(encoding="utf-8").splitlines()
    label = heading if heading.startswith("## ") else f"## {heading}"
    indices = _section_indices(lines, label)
    if len(indices) != 1:
        raise ValueError(f"expected exactly one {label} section in {path}")
    return "\n".join(_visible_body(lines, indices[0], _section_end(lines, indices[0])))


def _field_value(text: str, label: str) -> str:
    pattern = re.compile(rf"^- (?:\*\*)?{re.escape(label)}:(?:\*\*)?\s*(.*)$", re.IGNORECASE)
    values = [match.group(1).strip() for line in text.splitlines() if (match := pattern.match(line))]
    return values[0] if len(values) == 1 else ""


def _placeholder(value: str, *, allow_none: bool = False) -> bool:
    normalized = re.sub(r"[`*_]", "", value).strip().lower().rstrip(".")
    if allow_none and normalized in {"none", "no blocker", "no active decisions"}:
        return False
    if normalized in PLACEHOLDER_TEXT or normalized == "none":
        return True
    placeholder_candidate = re.sub(r"^[-*]\s+", "", normalized).strip()
    if re.fullmatch(r"\[[^\]]+\]", placeholder_candidate) or re.fullmatch(
        r"<[^>]+>", placeholder_candidate
    ):
        return True
    return not bool(re.search(r"[a-z0-9]", normalized))


def _section_or_empty(path: Path, heading: str) -> str:
    try:
        return section_text(path, heading)
    except (OSError, ValueError):
        return ""


def scope_review(plan: Path) -> dict[str, str]:
    """Goal and Non-goals to re-read when a phase resumes or the plan closes."""
    identity = _section_or_empty(plan, "Task Identity")
    return {
        "goal": _section_or_empty(plan, "Goal"),
        "non_goals": _field_value(identity, "Non-goals"),
        "hint": "Confirm Goal and Non-goals match the work now authorized or delivered; "
                "edit those sections in the plan if they no longer do.",
    }


def _aware_datetime(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def handoff_metadata(text: str) -> tuple[datetime | None, datetime | None]:
    updated = re.findall(r"^Updated:\s*(.+?)\s*$", text, re.MULTILINE)
    reverify = re.findall(r"^Reverify after:\s*(.+?)\s*$", text, re.MULTILINE)
    if len(updated) != 1 or len(reverify) != 1:
        return None, None
    return _aware_datetime(updated[0]), _aware_datetime(reverify[0])


def handoff_freshness_payload(plan_dir: Path, now: datetime | None = None) -> dict[str, object]:
    handoff = plan_dir / "handoff.md"
    if not handoff.is_file():
        return {"present": False, "state": "absent", "requires_reverification": False, "reasons": []}
    text = handoff.read_text(encoding="utf-8")
    updated, reverify = handoff_metadata(text)
    reasons: list[str] = []
    if updated is None or reverify is None:
        reasons.append("HANDOFF_FRESHNESS_METADATA_INVALID")
    elif reverify <= updated:
        reasons.append("HANDOFF_FRESHNESS_WINDOW_INVALID")
    current = now or datetime.now(timezone.utc)
    if reverify is not None and current >= reverify:
        reasons.append("HANDOFF_EXPIRED")
    newer_files = [
        name
        for name in (*PLAN_FILENAMES, "findings.md", "decisions.md")
        if (plan_dir / name).is_file() and (plan_dir / name).stat().st_mtime_ns > handoff.stat().st_mtime_ns
    ]
    if newer_files:
        reasons.append("HANDOFF_DEPENDENCY_NEWER")
    return {
        "present": True,
        "state": "stale" if reasons else "fresh",
        "updated_at": updated.isoformat() if updated else None,
        "reverify_after": reverify.isoformat() if reverify else None,
        "newer_files": newer_files,
        "requires_reverification": bool(reasons),
        "reasons": reasons,
    }


def external_evidence_freshness(plan: Path, now: datetime | None = None) -> dict[str, object]:
    verification = _section_or_empty(plan, "Verification")
    current = now or datetime.now(timezone.utc)
    entries: list[dict[str, object]] = []
    issues: list[str] = []
    for offset, line in enumerate(verification.splitlines(), start=1):
        if "[external-state" not in line.lower():
            continue
        match = EXTERNAL_STATE_RE.search(line)
        if not match:
            issues.append("EXTERNAL_EVIDENCE_FRESHNESS_METADATA_INVALID")
            entries.append({"line": offset, "state": "invalid"})
            continue
        observed = _aware_datetime(match.group(1))
        reverify = _aware_datetime(match.group(2))
        if observed is None or reverify is None or reverify <= observed:
            issues.append("EXTERNAL_EVIDENCE_FRESHNESS_METADATA_INVALID")
            entries.append({"line": offset, "state": "invalid"})
            continue
        stale = current >= reverify
        if stale:
            issues.append("EXTERNAL_EVIDENCE_STALE")
        entries.append(
            {
                "line": offset,
                "state": "stale" if stale else "fresh",
                "observed_at": observed.isoformat(),
                "reverify_after": reverify.isoformat(),
            }
        )
    return {
        "entries": entries,
        "state": "stale" if issues else ("fresh" if entries else "absent"),
        "requires_reverification": bool(issues),
        "reasons": list(dict.fromkeys(issues)),
    }


def _view_payload(path: Path, selector: dict[str, object], text: str, max_chars: int) -> dict[str, object]:
    bounded, truncated = _bounded_text(text, max_chars)
    return {
        "file": str(path),
        **selector,
        "fingerprint": file_fingerprint(path),
        "text": bounded,
        "chars": len(text),
        "bytes": len(text.encode("utf-8")),
        "truncated": truncated,
    }


def budget_payload(plan: Path) -> dict[str, object]:
    plan_dir = plan.parent
    state = parse_plan(plan)
    files: dict[str, object] = {}
    over: list[str] = []
    for name, (line_limit, byte_limit) in FILE_BUDGETS.items():
        path = plan_dir / name
        if not path.is_file():
            continue
        raw = path.read_bytes()
        lines = raw.count(b"\n") + (1 if raw and not raw.endswith(b"\n") else 0)
        entry = {
            "lines": lines,
            "line_limit": line_limit,
            "bytes": len(raw),
            "byte_limit": byte_limit,
            "over": lines > line_limit or len(raw) > byte_limit,
        }
        files[name] = entry
        if entry["over"]:
            over.append(name)

    current = state.phase(state.current_phase) if state.current_phase is not None else None
    current_text = ""
    if current:
        current_text = "\n".join(state.lines[current.heading_index : current.end_index])
    structure = {
        "phases": len(state.phases),
        "phase_limit": TASKS_PHASE_LIMIT,
        "items": sum(len(phase.items) for phase in state.phases),
        "item_limit": TASKS_ITEM_LIMIT,
        "current_phase_items": len(current.items) if current else 0,
        "current_phase_item_limit": CURRENT_PHASE_ITEM_LIMIT,
        "current_phase_bytes": len(current_text.encode("utf-8")),
        "current_phase_byte_limit": CURRENT_PHASE_BYTE_LIMIT,
    }
    if structure["phases"] > TASKS_PHASE_LIMIT:
        over.append(f"{plan.name}:phases")
    if structure["items"] > TASKS_ITEM_LIMIT:
        over.append(f"{plan.name}:items")
    if structure["current_phase_items"] > CURRENT_PHASE_ITEM_LIMIT:
        over.append(f"{plan.name}:current-phase-items")
    if structure["current_phase_bytes"] > CURRENT_PHASE_BYTE_LIMIT:
        over.append(f"{plan.name}:current-phase-bytes")
    return {
        "plan": str(plan),
        "fingerprint": file_fingerprint(plan),
        "files": files,
        "structure": structure,
        "over": over,
        "ok": not over,
    }


def budget_warning(plan: Path) -> str:
    payload = budget_payload(plan)
    if payload["ok"]:
        return ""
    parts: list[str] = []
    for name, values in payload["files"].items():
        if values["over"]:
            parts.append(
                f"{name}={values['lines']}/{values['line_limit']} lines;"
                f"{values['bytes']}/{values['byte_limit']} bytes"
            )
    structure = payload["structure"]
    labels = {
        f"{plan.name}:phases": ("phases", "phase_limit", "phase entries"),
        f"{plan.name}:items": ("items", "item_limit", "item entries"),
        f"{plan.name}:current-phase-items": (
            "current_phase_items",
            "current_phase_item_limit",
            "current-phase items",
        ),
        f"{plan.name}:current-phase-bytes": (
            "current_phase_bytes",
            "current_phase_byte_limit",
            "current-phase bytes",
        ),
    }
    for issue in payload["over"]:
        if issue not in labels:
            continue
        actual_key, limit_key, label = labels[issue]
        parts.append(f"{plan.name}={structure[actual_key]}/{structure[limit_key]} {label}")
    detail = ", ".join(parts)
    return (
        f"[plan-files] COMPACTION NEEDED (actual/target): {detail}. "
        "Keep hot current state; use targeted plan operations to archive completed phases, completed "
        "verification, and resolved errors to history.md; consolidate findings/decisions by lifecycle; "
        "overwrite handoff.md instead of appending. Split independent follow-up work into another task. "
        "Leave room for the next update while preserving material findings. Never raw-truncate."
    )


def compact_budget_payload(plan: Path) -> dict[str, object]:
    """Return resume-relevant usage; the `budgets` command keeps full limits."""
    payload = budget_payload(plan)
    structure = payload["structure"]
    assert isinstance(structure, dict)
    files = payload["files"]
    assert isinstance(files, dict)
    return {
        "ok": payload["ok"],
        "over": payload["over"],
        "files": {
            name: [values["lines"], values["bytes"]]
            for name, values in files.items()
            if isinstance(values, dict)
        },
        "structure": {
            "phases": structure["phases"],
            "items": structure["items"],
            "current_phase_items": structure["current_phase_items"],
            "current_phase_bytes": structure["current_phase_bytes"],
        },
        "details": "plan_state.py budgets PLAN",
    }


def _phase_status(lines: list[str], start: int, end: int) -> tuple[str, str]:
    """The phase's status and an empty issue, or an empty status and the issue code that explains it."""
    matches = [match for line in lines[start + 1 : end] if (match := STATUS_RE.match(line))]
    if len(matches) != 1:
        return "", "PHASE_STATUS_INVALID"
    status, reason = matches[0].groups()
    if status in MISSING_REASON_ISSUES and not (reason or "").strip():
        return "", MISSING_REASON_ISSUES[status]
    return status, ""


def _phase_items(lines: list[str], phase_num: int, start: int, end: int) -> list[Item]:
    items: list[Item] = []
    checkbox_indices = [index for index in range(start + 1, end) if CHECKBOX_RE.match(lines[index])]
    for offset, line_index in enumerate(checkbox_indices):
        match = CHECKBOX_RE.match(lines[line_index])
        assert match is not None
        mark, item_id, text = match.groups()
        item_end = checkbox_indices[offset + 1] if offset + 1 < len(checkbox_indices) else end
        evidence_matches = [
            (index, EVIDENCE_RE.match(lines[index]))
            for index in range(line_index + 1, item_end)
            if EVIDENCE_RE.match(lines[index])
        ]
        evidence_index = evidence_matches[0][0] if len(evidence_matches) == 1 else None
        evidence = evidence_matches[0][1].group(1).strip() if len(evidence_matches) == 1 else ""
        items.append(
            Item(
                item_id=item_id,
                phase_num=phase_num,
                line_index=line_index,
                checked=mark.lower() == "x",
                text=text.strip(),
                evidence_index=evidence_index,
                evidence=evidence,
            )
        )
    return items


def parse_plan(path: Path) -> PlanState:
    raw_lines = path.read_text(encoding="utf-8").splitlines()
    # Template comments show phase syntax as an example; they never declare phases.
    lines = visible_lines(raw_lines)
    issues: list[str] = []
    if conflicting_plan_files(path):
        issues.append("PLAN_FILENAME_CONFLICT")

    current_sections = _section_indices(lines, "## Current Phase")
    active_sections = _section_indices(lines, "## Active Item")
    phases_sections = _section_indices(lines, "## Phases")
    contracted = bool(active_sections)

    current_phase: int | None = None
    if len(current_sections) == 1:
        body = _visible_body(lines, current_sections[0], _section_end(lines, current_sections[0]))
        if len(body) == 1 and re.fullmatch(r"Phase\s+(\d+)", body[0]):
            current_phase = int(re.fullmatch(r"Phase\s+(\d+)", body[0]).group(1))  # type: ignore[union-attr]

    active_item: str | None = None
    if len(active_sections) != 1 or len(current_sections) != 1 or len(phases_sections) != 1:
        issues.append("ACTIVE_ITEM_SECTION_INVALID")
    elif not (current_sections[0] < active_sections[0] < phases_sections[0]):
        issues.append("ACTIVE_ITEM_SECTION_INVALID")
    else:
        body = _visible_body(lines, active_sections[0], _section_end(lines, active_sections[0]))
        if len(body) > 1 or (body and not ITEM_ID_RE.fullmatch(body[0])):
            issues.append("ACTIVE_ITEM_SECTION_INVALID")
        elif body:
            active_item = body[0]

    phases: list[Phase] = []
    phase_headings: list[tuple[int, re.Match[str]]] = []
    if len(phases_sections) == 1:
        for index in range(phases_sections[0] + 1, len(lines)):
            if lines[index].startswith("## "):
                break
            match = PHASE_RE.match(lines[index])
            if match:
                phase_headings.append((index, match))
            elif lines[index].startswith("### Phase"):
                issues.append("PHASE_HEADING_INVALID")

    phases_end = _section_end(lines, phases_sections[0]) if len(phases_sections) == 1 else len(lines)
    for offset, (heading_index, match) in enumerate(phase_headings):
        end_index = phase_headings[offset + 1][0] if offset + 1 < len(phase_headings) else phases_end
        num = int(match.group(1))
        status, status_issue = _phase_status(lines, heading_index, end_index)
        # The status line under a malformed heading counts toward the phase above it.
        if status_issue and "PHASE_HEADING_INVALID" not in issues:
            issues.append(status_issue)
        phases.append(
            Phase(
                num=num,
                title=match.group(2),
                status=status,
                heading_index=heading_index,
                end_index=end_index,
                items=_phase_items(lines, num, heading_index, end_index),
            )
        )

    phase_numbers = [phase.num for phase in phases]
    if len(phase_numbers) != len(set(phase_numbers)):
        issues.append("PHASE_NUMBER_DUPLICATE")

    seen: set[str] = set()
    for phase in phases:
        for item in phase.items:
            if not item.item_id:
                issues.append("ITEM_ID_INVALID")
                continue
            if item.item_id in seen:
                issues.append("ITEM_ID_DUPLICATE")
            seen.add(item.item_id)
            id_match = ITEM_ID_RE.fullmatch(item.item_id)
            if not id_match or int(id_match.group(1)) != phase.num:
                issues.append("ITEM_PHASE_MISMATCH")
            if item.evidence_index is None:
                issues.append("ITEM_EVIDENCE_MISSING")
            if item.checked and item.evidence.strip().lower() in PLACEHOLDER_EVIDENCE:
                issues.append("CHECKED_ITEM_EVIDENCE_PENDING")

    all_settled = bool(phases) and all(phase.status in SETTLED for phase in phases)
    if all_settled and active_item:
        issues.append("ACTIVE_ITEM_INVALID")
    elif active_item:
        active = next((item for phase in phases for item in phase.items if item.item_id == active_item), None)
        if not active or active.checked or current_phase != active.phase_num:
            issues.append("ACTIVE_ITEM_INVALID")
    elif current_phase is not None:
        phase = next((candidate for candidate in phases if candidate.num == current_phase), None)
        if phase and phase.status == "in_progress" and any(not item.checked for item in phase.items):
            issues.append("ACTIVE_ITEM_REQUIRED")

    return PlanState(
        path=path,
        lines=raw_lines,
        contracted=contracted,
        current_phase=current_phase,
        active_item=active_item,
        phases=phases,
        issues=list(dict.fromkeys(issues)),
    )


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


def non_phase_work(visible: list[str]) -> str:
    """The first heading outside every phase whose body holds unchecked work."""
    heading = "top of the file"
    for line in visible:
        if re.match(r"### Phase\s+\d", line):
            heading = ""
        # A single # may be a shell comment in a code block.
        elif re.match(r"#{2,3} ", line):
            heading = line.strip()
        elif heading and line.startswith("- [ ]"):
            return heading
    return ""


def progress_fingerprint(state: PlanState) -> str:
    canonical: list[str] = [f"current={state.current_phase or ''}", f"active={state.active_item or ''}"]
    for phase in state.phases:
        canonical.append(f"phase={phase.num}:{phase.status}")
        for item in phase.items:
            canonical.append(
                "item={}:{:d}:{}:{}".format(
                    item.item_id or f"invalid@{item.line_index}",
                    int(item.checked),
                    item.text,
                    item.evidence,
                )
            )
    blocker_sections = _section_indices(state.lines, "## Resume Checkpoint")
    if len(blocker_sections) == 1:
        for line in _visible_body(state.lines, blocker_sections[0], _section_end(state.lines, blocker_sections[0])):
            if line.startswith("- **Blocker:**") or line.startswith("- **Next action:**"):
                canonical.append(line)
    return hashlib.sha256("\n".join(canonical).encode()).hexdigest()[:16]


def first_unchecked(state: PlanState) -> Item | None:
    phase = state.phase(state.current_phase) if state.current_phase is not None else None
    return next((item for item in (phase.items if phase else []) if not item.checked), None)


def context_payload(state: PlanState) -> dict[str, object]:
    active = state.item(state.active_item) if state.active_item else None
    first = first_unchecked(state)
    active_text, _ = _bounded_text(active.text if active else "", ACTIVE_TEXT_CHARS)
    active_evidence, _ = _bounded_text(active.evidence if active else "", ACTIVE_EVIDENCE_CHARS)
    first_text, _ = _bounded_text(first.text if first else "", ACTIVE_TEXT_CHARS)
    return {
        "contracted": state.contracted,
        "current_phase": state.current_phase,
        "active_item": state.active_item,
        "active_text": active_text,
        "active_evidence": active_evidence,
        "first_unchecked_item": first.item_id if first else None,
        "first_unchecked_text": first_text,
        "total_phases": len(state.phases),
        "total_items": sum(len(phase.items) for phase in state.phases),
        "file_fingerprint": file_fingerprint(state.path),
        "fingerprint": progress_fingerprint(state),
        "issue": state.issues[0] if state.issues else "",
    }


def _active_decisions_ready(text: str) -> bool:
    for line in text.splitlines():
        stripped = line.strip()
        normalized = re.sub(r"[`*_]", "", stripped).strip().lower().rstrip(".")
        if normalized in {"- none", "none", "- no active decisions", "no active decisions"}:
            return True
        if stripped.startswith("|") and stripped.endswith("|"):
            cells = [cell.strip() for cell in stripped.strip("|").split("|")]
            if len(cells) >= 2 and cells[0].lower() != "id" and not set(cells[0]) <= {"-", ":"}:
                if not _placeholder(cells[1]):
                    return True
        elif stripped.startswith(('- ', '* ')) and not _placeholder(stripped[2:]):
            return True
    return False


def restore_payload(plan: Path) -> dict[str, object]:
    """Validate that bounded hot state is semantically sufficient to resume."""
    state = parse_plan(plan)
    issues: list[dict[str, str]] = []
    checks: dict[str, bool] = {}

    def record(
        field: str,
        ok: bool,
        code: str,
        source: Path,
        heading: str,
        repair: str,
    ) -> None:
        checks[field] = ok
        if not ok:
            issues.append(
                {
                    "code": code,
                    "field": field,
                    "source": source.name,
                    "heading": heading,
                    "repair": repair,
                }
            )

    record(
        "format",
        not state.issues,
        "RESTORE_FORMAT_INVALID",
        plan,
        "Phases",
        "repair the plan format: " + explain_issues(state.issues),
    )
    goal = _section_or_empty(plan, "Goal")
    record(
        "goal",
        not _placeholder(goal),
        "RESTORE_GOAL_MISSING",
        plan,
        "Goal",
        "replace Goal with one concise, specific end state",
    )

    identity = _section_or_empty(plan, "Task Identity")
    identity_fields = {
        "deliverable": ("Deliverable", False),
        "anchors": ("Anchors", True),
        "non_goals": ("Non-goals", True),
    }
    for field, (label, allow_none) in identity_fields.items():
        value = _field_value(identity, label)
        record(
            f"identity_{field}",
            not _placeholder(value, allow_none=allow_none),
            f"RESTORE_IDENTITY_{field.upper()}_MISSING",
            plan,
            "Task Identity",
            f"set '- {label}:' to a concrete value" + (" or explicit none" if allow_none else ""),
        )

    resume = _section_or_empty(plan, "Resume Checkpoint")
    next_action = _field_value(resume, "Next action")
    next_action_ok = not _placeholder(next_action, allow_none=not state.active_item)
    if state.active_item and not re.search(rf"\b{re.escape(state.active_item)}\b", next_action, re.IGNORECASE):
        next_action_ok = False
    record(
        "next_action",
        next_action_ok,
        "RESTORE_NEXT_ACTION_MISSING",
        plan,
        "Resume Checkpoint",
        "name the exact command/edit/outcome to do next and include the Active Item ID",
    )
    blocker = _field_value(resume, "Blocker")
    record(
        "blocker",
        not _placeholder(blocker, allow_none=True),
        "RESTORE_BLOCKER_MISSING",
        plan,
        "Resume Checkpoint",
        "set Blocker to 'none' or name the concrete external dependency",
    )

    actionable = any(phase.status not in SETTLED for phase in state.phases)
    # Discussion plans have not begun execution. PreTool still gates operational
    # calls until an item is explicitly started; absence here is not corrupt state.
    discussion = (
        state.contracted and bool(state.phases)
        and state.current_phase is None and not state.active_item
        and all(phase.status == "pending" for phase in state.phases)
    )
    active_ok = state.contracted and (
        discussion or not actionable or (
            state.active_item is not None
            and not any(issue in state.issues for issue in ("ACTIVE_ITEM_INVALID", "ACTIVE_ITEM_REQUIRED"))
        )
    )
    record(
        "active_item",
        active_ok,
        "RESTORE_ACTIVE_ITEM_MISSING",
        plan,
        "Active Item",
        "set Active Item to exactly one unchecked P/V ID in Current Phase",
    )

    verification = _section_or_empty(plan, "Verification")
    record(
        "verification",
        not _placeholder(verification),
        "RESTORE_VERIFICATION_MISSING",
        plan,
        "Verification",
        "list the exact required checks and their latest relevant result",
    )

    decisions = plan.parent / "decisions.md"
    active_decisions = _section_or_empty(decisions, "Active Decisions")
    record(
        "active_decisions",
        _active_decisions_ready(active_decisions),
        "RESTORE_ACTIVE_DECISIONS_MISSING",
        decisions,
        "Active Decisions",
        "record current decision rows or the explicit bullet '- None.'",
    )

    findings = plan.parent / "findings.md"
    findings_summary = _section_or_empty(findings, "Current Summary")
    record(
        "findings_summary",
        not _placeholder(findings_summary),
        "RESTORE_FINDINGS_MISSING",
        findings,
        "Current Summary",
        "summarize the findings relevant to the next action or state explicitly that none are relevant",
    )
    handoff = handoff_freshness_payload(plan.parent)
    checks["handoff_freshness"] = not bool(handoff["requires_reverification"])
    for reason in handoff["reasons"]:
        issues.append(
            {
                "code": str(reason),
                "field": "handoff_freshness",
                "source": "handoff.md",
                "heading": "Handoff metadata",
                "repair": (
                    "ignore and clear the stale handoff, or re-verify volatile state and overwrite it "
                    "with current Updated/Reverify after ISO-8601 timestamps"
                ),
            }
        )
    external = external_evidence_freshness(plan)
    checks["external_evidence_freshness"] = not bool(external["requires_reverification"])
    for reason in external["reasons"]:
        issues.append(
            {
                "code": str(reason),
                "field": "external_evidence_freshness",
                "source": plan.name,
                "heading": "Verification",
                "repair": (
                    "re-run the external check and replace its marker with "
                    "[external-state observed=<ISO-8601> reverify-after=<ISO-8601>]"
                ),
            }
        )
    return {
        "schema_version": 1,
        "ok": not issues,
        "plan": str(plan),
        "active_item": state.active_item,
        "discussion_mode": discussion,
        "checks": checks,
        "freshness": {"handoff": handoff, "external_evidence": external},
        "issues": issues,
    }


def overview_json(payload: dict[str, object]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _overview_metadata(
    payload: dict[str, object],
    sections: dict[str, tuple[Path, str, str]],
    total_max_chars: int,
    degraded: list[str],
) -> dict[str, object]:
    truncated: dict[str, object] = {}
    targets: dict[str, list[str]] = {}
    for key, (path, heading, original) in sections.items():
        returned = str(payload.get(key, ""))
        if len(returned) >= len(original):
            continue
        truncated[key] = {
            "chars": len(original),
            "bytes": len(original.encode("utf-8")),
            "lines": len(original.splitlines()),
            "returned_chars": len(returned),
            "returned_lines": len(returned.splitlines()),
            "omitted": not returned,
        }
        targets[key] = [path.name, heading]
    metadata = {
        "schema_version": 2,
        "total_limit_chars": total_max_chars,
        "serialized_chars": 0,
        "truncated_sections": truncated,
        "next_read": {
            "command": "plan_state.py section FILE HEADING --max-chars 0",
            "targets": targets,
        },
    }
    if degraded:
        metadata["truncated_sections"] = {key: {"omitted": value["omitted"]} for key, value in truncated.items()}
        metadata["degraded"] = degraded
        metadata["next_read"]["phases"] = "plan_state.py phase PLAN N"
        metadata["next_read"]["fingerprints"] = "plan_state.py fingerprint FILE"
    return metadata


def _render_overview(
    payload: dict[str, object],
    sections: dict[str, tuple[Path, str, str]],
    total_max_chars: int,
    degraded: list[str],
) -> str:
    payload["view_meta"] = _overview_metadata(payload, sections, total_max_chars, degraded)
    for _ in range(4):
        rendered = overview_json(payload)
        meta = payload["view_meta"]
        assert isinstance(meta, dict)
        if meta["serialized_chars"] == len(rendered):
            return rendered
        meta["serialized_chars"] = len(rendered)
    return overview_json(payload)


def overview_payload(plan: Path, max_chars: int, total_max_chars: int = DEFAULT_OVERVIEW_CHARS) -> dict[str, object]:
    state = parse_plan(plan)

    def optional_section(path: Path, heading: str) -> tuple[str, str]:
        if not path.is_file():
            return "", ""
        try:
            text = section_text(path, heading)
        except ValueError:
            return "", ""
        return text, _bounded_text(text, max_chars)[0]

    # The resume packet needs the current/actionable frontier, not a replay of
    # every completed hot heading. Counts preserve the full lifecycle summary;
    # targeted phase reads remain available for any omitted completed phase.
    overview_phases = [
        phase
        for phase in state.phases
        if phase.status not in SETTLED or phase.num == state.current_phase
    ]
    phases = [
        {
            "phase": phase.num,
            "title": phase.title,
            "status": phase.status,
            "items": len(phase.items),
            "unchecked": sum(not item.checked for item in phase.items),
        }
        for phase in overview_phases
    ]
    phase_counts = {
        status: sum(phase.status == status for phase in state.phases)
        for status in ("pending", "in_progress", "complete", "blocked", "deferred")
    }
    decisions = plan.parent / "decisions.md"
    findings = plan.parent / "findings.md"
    section_specs = {
        "goal": (plan, "Goal"),
        "task_identity": (plan, "Task Identity"),
        "resume_checkpoint": (plan, "Resume Checkpoint"),
        "verification": (plan, "Verification"),
        "errors": (plan, "Errors Encountered"),
        "files_touched": (plan, "Files Touched"),
        "outputs": (plan, "Outputs"),
        "active_decisions": (decisions, "Active Decisions"),
        "open_decision_questions": (decisions, "Open Decision Questions"),
        "findings_summary": (findings, "Current Summary"),
    }
    sections: dict[str, tuple[Path, str, str]] = {}
    section_values: dict[str, str] = {}
    for key, (path, heading) in section_specs.items():
        original, bounded = optional_section(path, heading)
        sections[key] = (path, heading, original)
        section_values[key] = bounded

    restore = restore_payload(plan)
    restore_issues = restore["issues"]
    assert isinstance(restore_issues, list)
    restore_summary = {
        "ok": restore["ok"],
        "issue_count": len(restore_issues),
        "issues": restore_issues[:3],
        "details": "plan_state.py restore-check PLAN",
    }

    payload: dict[str, object] = {
        **context_payload(state),
        "plan": str(plan),
        **section_values,
        "phases": phases,
        "phase_counts": phase_counts,
        "restore": restore_summary,
        "budgets": compact_budget_payload(plan),
        "fingerprints": {
            path.name: file_fingerprint(path)
            for path in sorted(plan.parent.glob("*.md"))
            if path.is_file()
        },
    }
    degraded: list[str] = []
    if total_max_chars == 0:
        _render_overview(payload, sections, total_max_chars, degraded)
        return payload
    if total_max_chars < MIN_OVERVIEW_CHARS:
        raise ValueError(
            f"overview total limit must be 0 (unbounded) or at least {MIN_OVERVIEW_CHARS} characters"
        )

    # Preserve restore-critical state first. Lower-value completed detail is
    # removed before active decisions, findings, identity, goal, open questions,
    # or the exact resume checkpoint. Metadata always tells the caller how to
    # recover every shortened section with one targeted read.
    trim_order = (
        "errors",
        "files_touched",
        "verification",
        "outputs",
        "active_decisions",
        "findings_summary",
        "task_identity",
        "goal",
        "open_decision_questions",
        "resume_checkpoint",
    )

    def shorten(keys: tuple[str, ...]) -> str:
        """Cut these texts, in order, until the overview fits."""
        rendered = _render_overview(payload, sections, total_max_chars, degraded)
        for key in keys:
            if len(rendered) <= total_max_chars:
                break
            value = str(payload[key])
            if not value:
                continue
            payload[key] = ""
            empty_rendered = _render_overview(payload, sections, total_max_chars, degraded)
            if len(empty_rendered) <= total_max_chars:
                low, high = 0, len(value)
                while low < high:
                    middle = (low + high + 1) // 2
                    payload[key] = value[:middle]
                    if len(_render_overview(payload, sections, total_max_chars, degraded)) <= total_max_chars:
                        low = middle
                    else:
                        high = middle - 1
                payload[key] = value[:low]
            rendered = _render_overview(payload, sections, total_max_chars, degraded)
        return rendered

    rendered = shorten(trim_order)

    # Last resort: shed structural detail rather than fail. A resume that
    # returns nothing is strictly worse than one that returns the restore-
    # critical core and names the follow-up read, and a plan large enough to
    # hit this is exactly when the caller most needs orientation.
    if len(rendered) > total_max_chars:
        # Per-section truncation bookkeeping is the first thing to go: on a
        # heavily trimmed plan it grew larger than the content it described,
        # which is what pushed overview over its own cap and made it fail.
        degraded.append("truncation_detail")
        rendered = _render_overview(payload, sections, total_max_chars, degraded)
    if len(rendered) > total_max_chars:
        payload["fingerprints"] = {
            name: value
            for name, value in dict(payload["fingerprints"]).items()
            if name == plan.name
        }
        degraded.append("fingerprints")
        rendered = _render_overview(payload, sections, total_max_chars, degraded)
    if len(rendered) > total_max_chars:
        payload["phases"] = [
            {key: entry[key] for key in ("phase", "status", "unchecked")}
            for entry in list(payload["phases"])
        ]
        degraded.append("phase_titles")
        rendered = _render_overview(payload, sections, total_max_chars, degraded)
    if len(rendered) > total_max_chars:
        active_phase = state.current_phase
        payload["phases"] = [
            entry for entry in list(payload["phases"]) if entry.get("phase") == active_phase
        ]
        degraded.append("non_current_phases")
        rendered = _render_overview(payload, sections, total_max_chars, degraded)
    if len(rendered) > total_max_chars:
        # Their limits count characters, and JSON escapes make quotes and control characters longer.
        degraded.append("active_item_text")
        shorten(("active_evidence", "first_unchecked_text", "active_text"))
    return payload


def phase_payload(plan: Path, phase_num: int, max_chars: int) -> dict[str, object]:
    state = parse_plan(plan)
    phase = state.phase(phase_num)
    if not phase:
        raise ValueError(f"Phase {phase_num} does not exist")
    text = "\n".join(state.lines[phase.heading_index : phase.end_index]).strip()
    return _view_payload(
        plan,
        {
            "phase": phase.num,
            "title": phase.title,
            "status": phase.status,
            "items": len(phase.items),
            "unchecked": sum(not item.checked for item in phase.items),
        },
        text,
        max_chars,
    )


def item_payload(plan: Path, item_id: str, max_chars: int) -> dict[str, object]:
    state = parse_plan(plan)
    item = state.item(item_id)
    if not item:
        raise ValueError(f"item {item_id} does not exist")
    text = state.lines[item.line_index]
    if item.evidence_index is not None:
        text = f"{text}\n{state.lines[item.evidence_index]}"
    return _view_payload(
        plan,
        {
            "item": item.item_id,
            "phase": item.phase_num,
            "checked": item.checked,
            "evidence": item.evidence,
        },
        text,
        max_chars,
    )


# One line of self-sufficient prose per code that can appear in state.issues or
# finalizability_issues(), so a caller never has to read this file to learn what
# a bare code means. RESTORE_*, HANDOFF_* and EXTERNAL_* codes explain themselves
# through the repair text of restore_payload().
ISSUE_EXPLANATIONS: dict[str, str] = {
    "PLAN_FILENAME_CONFLICT": (
        "plan.md and tasks.md both exist in one task; preserve and reconcile "
        "both into a single authoritative plan before continuing"
    ),
    "PHASE_HEADING_INVALID": 'use "### Phase N: Title" and a separate "- **Status:**" body line',
    "PHASE_NUMBER_DUPLICATE": "two phases have the same number; renumber one of them together with its item IDs",
    "SECTION_LAYOUT_INVALID": (
        'include exactly one "## Current Phase" followed later by exactly one "## Phases", '
        "with every phase heading inside the Phases section"
    ),
    "CURRENT_PHASE_INVALID": '"## Current Phase" must name an existing phase as "Phase N" once any phase has started',
    "NO_PHASES": 'the plan has no "### Phase N: Title" heading under "## Phases"',
    "PROFILE_MISSING": 'add exactly one "## Workflow Profile" section with "**Profile:** A", B or C',
    "PROFILE_UNFILLED": 'set "**Profile:**" under "## Workflow Profile" to exactly one of A, B or C',
    "WORK_OUTSIDE_PHASES": 'unchecked work sits under a heading that is not "### Phase N: Title"',
    "PHASE_STATUS_INVALID": (
        "a phase does not have exactly one recognized status line; write it unindented as "
        '"- **Status:** pending", in_progress, complete, blocked (reason) or deferred (reason), with nothing after it'
    ),
    "BLOCKED_NO_REASON": 'a blocked phase needs its external dependency: "- **Status:** blocked (reason)"',
    "DEFERRED_NO_REASON": 'a deferred phase needs the user\'s reason: "- **Status:** deferred (reason)"',
    "ACTIVE_ITEM_SECTION_INVALID": (
        '"## Active Item" must appear exactly once, after "## Current Phase" and before '
        '"## Phases", with a body that is empty or exactly one existing "P<phase>.<n>" / '
        '"V<phase>.<n>" ID'
    ),
    "ACTIVE_ITEM_REQUIRED": (
        "Current Phase is in_progress with an unchecked item, but Active Item is empty — "
        "set it to exactly one unchecked P/V ID from that phase"
    ),
    "ACTIVE_ITEM_INVALID": (
        "Active Item names an ID that does not exist, is already checked, or belongs to a "
        "different phase than Current Phase — or every phase is settled while Active Item "
        "is still non-empty; clear it once settled, otherwise point it at a valid unchecked ID"
    ),
    "ITEM_ID_INVALID": (
        "a phase checkbox has no [P<phase>.<n>] / [V<phase>.<n>] ID right "
        "after the checkbox mark"
    ),
    "ITEM_ID_DUPLICATE": "the same P/V ID is used on more than one checkbox — every ID must be unique",
    "ITEM_PHASE_MISMATCH": (
        "a checkbox ID's phase number does not match the ### Phase heading it is written under"
    ),
    "ITEM_EVIDENCE_MISSING": (
        'a phase checkbox has no indented "  - Evidence: ..." line beneath it'
    ),
    "CHECKED_ITEM_EVIDENCE_PENDING": (
        'an item is checked "[x]" but its Evidence line is still a placeholder '
        "(empty/pending/none/n-a/todo/tbd) — replace it with concrete evidence or uncheck the item"
    ),
    "PHASES_ACTIONABLE": "at least one phase is not yet complete, blocked, or deferred",
    "STATUS_LIES": "a phase is marked complete but still has an unchecked item beneath it",
    "OUTPUT_PR_MISSING": (
        'Profile A needs the handoff PR under "## Outputs": add a line such as '
        '"- Task — PR: https://<host>/<repo>/pull/<n> (<repo>, branch <name>)"'
    ),
    "OUTPUT_DELIVERABLE_MISSING": (
        'Profile C needs the final deliverable under "## Outputs": add a line such as '
        '"- Task — <report>: <path relative to the task folder or URL>"'
    ),

}


def explain_issue(code: str, project_root: Path | None = None,
                  plan: Path | None = None) -> str:
    explanation = ISSUE_EXPLANATIONS.get(code)
    if not explanation:
        return code
    return f"{code} ({explanation})"


def explain_issues(codes: Iterable[str], project_root: Path | None = None,
                   plan: Path | None = None) -> str:
    repairs: dict[str, str] = {}
    if plan is not None:
        for issue in restore_payload(plan)["issues"]:
            repairs[issue["code"]] = f"{issue['code']} ({issue['source']} ## {issue['heading']}: {issue['repair']})"
    return "; ".join(repairs.get(code) or explain_issue(code, project_root, plan) for code in codes)


def is_parked(state: PlanState) -> bool:
    indices = _section_indices(state.lines, "## Resume Checkpoint")
    if len(indices) != 1 or state.active_item or state.issues:
        return False
    body = "\n".join(_visible_body(state.lines, indices[0], _section_end(state.lines, indices[0])))
    return (not _placeholder(_field_value(body, "Parked"))
            and all(phase.status in SETTLED for phase in state.phases)
            and any(phase.status in {"blocked", "deferred"} for phase in state.phases))


def _workflow_profile(lines: list[str]) -> str:
    indices = _section_indices(lines, "## Workflow Profile")
    if len(indices) != 1:
        return ""
    for line in _visible_body(lines, indices[0], _section_end(lines, indices[0])):
        match = PROFILE_RE.fullmatch(line)
        if match:
            return match.group(1)
    return ""


def output_issues(state: PlanState) -> list[str]:
    """Profile A/C handoff checks for a fully complete plan that tracks Outputs."""
    indices = _section_indices(state.lines, "## Outputs")
    # Plans created before the Outputs section existed keep their old contract.
    if len(indices) != 1:
        return []
    # Blocked/deferred work has not been handed off yet, so a pause never needs it.
    if not state.phases or any(phase.status != "complete" for phase in state.phases):
        return []
    body = _visible_body(state.lines, indices[0], _section_end(state.lines, indices[0]))
    task_outputs = [line for line in body if TASK_OUTPUT_RE.match(line)]
    profile = _workflow_profile(state.lines)
    if profile == "A" and not any(URL_RE.search(line) for line in task_outputs):
        return ["OUTPUT_PR_MISSING"]
    if profile == "C" and not task_outputs:
        return ["OUTPUT_DELIVERABLE_MISSING"]
    return []


def finalizability_issues(state: PlanState, project_root: Path | None = None) -> list[str]:
    """Every reason a session may not close this plan, shared by the helpers, Stop and lease release."""
    issues = [*state.issues, *format_issues(state)]
    if non_phase_work(visible_lines(state.lines)):
        issues.append("WORK_OUTSIDE_PHASES")
    if not state.phases or any(phase.status not in SETTLED for phase in state.phases):
        issues.append("PHASES_ACTIONABLE")
    if any(phase.status == "complete" and any(not item.checked for item in phase.items) for phase in state.phases):
        issues.append("STATUS_LIES")
    if state.active_item:
        issues.append("ACTIVE_ITEM_INVALID")
    issues.extend(output_issues(state))
    # Evidence may expire while a plan waits on blocked or deferred work; resuming it checks again.
    if not state.issues and all(phase.status == "complete" for phase in state.phases):
        issues.extend(issue["code"] for issue in restore_payload(state.path)["issues"])
    return list(dict.fromkeys(issues))


COMMAND_HELP = {
    "validate": "check the plan against the format contract and print its issues",
    "fingerprint": "print the progress hash; --file prints SHA-256, --json prints both",
    "context": "print the compact active-item context the hooks use",
    "restore-check": "verify the plan carries everything needed to resume; lists repairs",
    "assert-finalizable": "verify every phase is settled and the plan can be closed",
    "overview": "bounded resume packet: goal, identity, active item, next action, phase counts, restore issues",
    "resume-pack": "overview plus the sections a fresh session needs first",
    "section": "print one '## Heading' body from any planning file",
    "phase": "print one phase block from the plan",
    "item": "print one P/V item with its evidence",
    "budgets": "report line/byte usage against every file and structural limit",
    "budget-warning": "print the single-line budget warning the hooks inject, or nothing",
}
PLAN_ARG_HELP = ("path to the plan's plan.md file (legacy tasks.md supported), not the task directory; "
                 "omit it to use the task owned by this provider/session in .sessions/")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Bounded, read-only inspection of a planning task folder.",
        epilog=(
            "Use overview/context for state plus 'file_fingerprint' (full SHA-256). "
            "For an edit token alone use fingerprint --file; the default fingerprint "
            "output is the legacy 16-hex progress hash, not an edit token."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in ("validate", "fingerprint", "context", "restore-check", "assert-finalizable"):
        subparser = subparsers.add_parser(command, help=COMMAND_HELP[command])
        subparser.add_argument("plan", type=Path, nargs="?", help=PLAN_ARG_HELP)
        if command == "fingerprint":
            formats = subparser.add_mutually_exclusive_group()
            formats.add_argument("--file", dest="file_hash", action="store_true",
                                 help="print only the full file SHA-256 used by plan_edit.py")
            formats.add_argument("--json", action="store_true",
                                 help="print file_fingerprint and progress fingerprint as JSON")
        if command == "assert-finalizable":
            subparser.add_argument("--project-root", type=Path, help="workspace root that owns .plan-files")

    for command in ("overview", "resume-pack"):
        overview = subparsers.add_parser(command, help=COMMAND_HELP[command])
        overview.add_argument("plan", type=Path, nargs="?", help=PLAN_ARG_HELP)
        overview.add_argument("--max-chars", type=int, default=2 * 1024, help="per-section cap; 0 means unbounded")
        overview.add_argument(
            "--total-max-chars",
            type=int,
            default=DEFAULT_OVERVIEW_CHARS,
            help=(
                f"serialized cap; 0 means unbounded, otherwise at least {MIN_OVERVIEW_CHARS}. "
                "Over-budget state is degraded and reported in view_meta.degraded, never an error."
            ),
        )

    section = subparsers.add_parser("section", help=COMMAND_HELP["section"])
    section.add_argument("file", type=Path, help="planning file, e.g. decisions.md")
    section.add_argument("heading", help="heading text without the leading '## '")
    section.add_argument("--max-chars", type=int, default=DEFAULT_VIEW_CHARS, help="cap; 0 means unbounded")

    phase = subparsers.add_parser("phase", help=COMMAND_HELP["phase"])
    phase.add_argument("plan", type=Path, nargs="?", help=PLAN_ARG_HELP)
    phase.add_argument("number", type=int, help="phase number, e.g. 2")
    phase.add_argument("--max-chars", type=int, default=DEFAULT_VIEW_CHARS, help="cap; 0 means unbounded")

    item = subparsers.add_parser("item", help=COMMAND_HELP["item"])
    item.add_argument("plan", type=Path, nargs="?", help=PLAN_ARG_HELP)
    item.add_argument("item_id", help="item id, e.g. P2.1 or V2.1")
    item.add_argument("--max-chars", type=int, default=2 * 1024, help="cap; 0 means unbounded")

    budgets = subparsers.add_parser("budgets", help=COMMAND_HELP["budgets"])
    budgets.add_argument("plan", type=Path, nargs="?", help=PLAN_ARG_HELP)
    budget_message = subparsers.add_parser("budget-warning", help=COMMAND_HELP["budget-warning"])
    budget_message.add_argument("plan", type=Path, nargs="?", help=PLAN_ARG_HELP)
    return parser


def main(argv: Iterable[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if hasattr(args, "plan"):
            args.plan = resolve_plan_argument(args.plan, getattr(args, "project_root", None))
        if args.command == "section":
            target = args.file
            if not target.is_file() and target.parent == Path("."):
                # A bare planning filename belongs to the active plan; reading
                # decisions.md should not require retyping its directory.
                owned = active_plan_path()
                target = owned if target.name in PLAN_FILENAMES else owned.parent / target.name
            text = section_text(target, args.heading)
            print(json.dumps(_view_payload(target, {"heading": args.heading}, text, args.max_chars), separators=(",", ":")))
            return 0
        if args.command == "budgets":
            print(json.dumps(budget_payload(args.plan), separators=(",", ":")))
            return 0
        if args.command == "budget-warning":
            print(budget_warning(args.plan), end="")
            return 0
        if args.command in {"overview", "resume-pack"}:
            from session_state import identity, workspace_store
            store = workspace_store(args.plan)
            before = store.snapshot(args.plan.parent.name) if store else ""
            payload = overview_payload(args.plan, args.max_chars, args.total_max_chars)
            who = identity()
            if who and before and store.accepts_state():
                with store.lock():
                    if before == store.snapshot(args.plan.parent.name):
                        store.remember_read(store.route(*who), args.plan.parent.name)
            print(overview_json(payload))
            return 0
        if args.command == "phase":
            print(json.dumps(phase_payload(args.plan, args.number, args.max_chars), separators=(",", ":")))
            return 0
        if args.command == "item":
            print(json.dumps(item_payload(args.plan, args.item_id, args.max_chars), separators=(",", ":")))
            return 0
        if args.command == "restore-check":
            payload = restore_payload(args.plan)
            print(json.dumps(payload, separators=(",", ":")))
            return 0 if payload["ok"] else 2
        state = parse_plan(args.plan)
    except (OSError, ValueError) as error:
        print(json.dumps({"ok": False, "error": str(error)}, separators=(",", ":")))
        return 2
    if args.command == "validate":
        # One exact code per run, unlike assert-finalizable below, so callers can compare it.
        if state.issues:
            print(state.issues[0])
            return 2
        return 0
    if args.command == "fingerprint":
        if args.file_hash:
            print(file_fingerprint(state.path))
        elif args.json:
            print(json.dumps({"file": str(state.path), "file_fingerprint": file_fingerprint(state.path),
                              "fingerprint": progress_fingerprint(state)}, separators=(",", ":")))
        else:
            print(progress_fingerprint(state))
        return 0
    if args.command == "context":
        print(json.dumps(context_payload(state), separators=(",", ":")))
        return 0
    issues = finalizability_issues(state, args.project_root)
    if issues:
        print(explain_issues(issues, args.project_root, state.path))
        return 2
    print("FINALIZABLE")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

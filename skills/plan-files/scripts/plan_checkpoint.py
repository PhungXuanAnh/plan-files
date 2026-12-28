#!/usr/bin/env python3
"""Atomically transition a contracted plan-files item."""

from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Iterable

from plan_paths import resolve_plan_file

from session_state import guarded, identity, store_for_plan, SessionError, UnfinishedTools

from plan_state import (
    _placeholder,
    file_fingerprint,
    pointer_path,
    resolve_plan_argument,
    resolve_project_root,
    ITEM_ID_RE,
    PHASE_RE,
    PLACEHOLDER_EVIDENCE,
    STATUS_RE,
    SETTLED,
    explain_issues,
    finalizability_issues,
    scope_review,
    parse_plan,
    progress_fingerprint,
    visible_lines,
)


class CheckpointError(RuntimeError):
    pass


def _clean_evidence(value: str) -> str:
    evidence = " ".join(value.split()).strip()
    if evidence.lower() in PLACEHOLDER_EVIDENCE:
        raise CheckpointError("evidence must be concise and non-placeholder")
    return evidence


def _replace_section_body(lines: list[str], heading: str, value: str | None) -> None:
    indices = [index for index, line in enumerate(lines) if line.strip() == heading]
    if len(indices) != 1:
        raise CheckpointError(f"expected exactly one {heading} section")
    start = indices[0]
    end = next((index for index in range(start + 1, len(lines)) if lines[index].startswith("## ")), len(lines))
    replacement = [value] if value else []
    lines[start + 1 : end] = replacement + ([""] if end < len(lines) else [])


def _set_resume_field(lines: list[str], label: str, value: str | None, create: bool = False) -> None:
    indices = [index for index, line in enumerate(lines) if line.strip() == "## Resume Checkpoint"]
    if not indices:
        if create:
            raise CheckpointError('missing "## Resume Checkpoint" section')
        return
    if len(indices) != 1:
        raise CheckpointError('expected exactly one "## Resume Checkpoint" section')
    start = indices[0]
    end = next((index for index in range(start + 1, len(lines)) if lines[index].startswith("## ")), len(lines))
    prefix = f"- **{label}:**"
    matches = [index for index in range(start + 1, end) if lines[index].startswith(prefix)]
    if not matches:
        if create and value is not None:
            lines.insert(start + 1, f"{prefix} {value}")
        return
    if len(matches) != 1:
        raise CheckpointError(f"Resume Checkpoint must contain exactly one {prefix} field")
    if value is None:
        del lines[matches[0]]
    else:
        lines[matches[0]] = f"{prefix} {value}"


def _next_action(item) -> str:
    return f"Complete {item.item_id}: {item.text}"


def _set_phase_status(lines: list[str], phase_num: int, status: str) -> None:
    visible = visible_lines(lines)
    headings = [(index, PHASE_RE.match(line)) for index, line in enumerate(visible)]
    headings = [(index, match) for index, match in headings if match]
    target_offset = next((offset for offset, (_, match) in enumerate(headings) if int(match.group(1)) == phase_num), None)
    if target_offset is None:
        raise CheckpointError(f"Phase {phase_num} does not exist")
    heading_index, match = headings[target_offset]
    end = headings[target_offset + 1][0] if target_offset + 1 < len(headings) else next(
        (index for index in range(heading_index + 1, len(visible)) if visible[index].startswith("## ")),
        len(visible),
    )
    status_indices = [index for index in range(heading_index + 1, end) if STATUS_RE.match(visible[index])]
    if len(status_indices) != 1:
        raise CheckpointError(f"Phase {phase_num} must have exactly one body status")
    lines[status_indices[0]] = f"- **Status:** {status}"


def _atomic_write(path: Path, lines: list[str]) -> None:
    text = "\n".join(lines) + "\n"
    mode = path.stat().st_mode
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        _validate_for_transition(Path(temporary))
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _validate_for_transition(plan: Path, allowed_issues: set[str] | None = None):
    state = parse_plan(plan)
    unexpected = [issue for issue in state.issues if issue not in (allowed_issues or set())]
    if unexpected:
        raise CheckpointError(f"plan contract invalid: {explain_issues(unexpected)}")
    if not state.contracted:
        raise CheckpointError("plan has no outcome-item contract; add ## Active Item first")
    return state


def _set_item_evidence(lines: list[str], item, evidence: str, checked: bool | None = None) -> None:
    if item.evidence_index is None:
        raise CheckpointError(f"{item.item_id} has no Evidence line")
    lines[item.evidence_index] = f"  - Evidence: {evidence}"
    if checked is not None:
        mark = "x" if checked else " "
        lines[item.line_index] = re.sub(r"^- \[[ xX]\]", f"- [{mark}]", lines[item.line_index], count=1)


def _next_unchecked(state, completed_id: str):
    current_phase = state.phase(state.current_phase) if state.current_phase is not None else None
    if current_phase:
        for item in current_phase.items:
            if item.item_id != completed_id and not item.checked:
                return current_phase, item
    current_index = next((index for index, phase in enumerate(state.phases) if phase.num == state.current_phase), -1)
    for phase in state.phases[current_index + 1 :]:
        if phase.status in SETTLED:
            continue
        item = next((candidate for candidate in phase.items if not candidate.checked), None)
        if not item or not item.item_id:
            raise CheckpointError(f"Phase {phase.num} has no contracted unchecked item")
        return phase, item
    return None, None


def apply_start(state, item_id: str):
    """Validate and return the lines that make item_id the Active Item.

    plan_edit's `reopen` performs the same transition on a plan it is still
    assembling in memory. Sharing this keeps one authority for what "started"
    means -- Current Phase, Active Item, phase status, and Resume Checkpoint
    move together or not at all.
    """
    item = state.item(item_id)
    if not item or item.checked:
        raise CheckpointError(f"{item_id} is not an unchecked contracted item")
    phase = state.phase(item.phase_num)
    if phase.status in SETTLED:
        raise CheckpointError(
            f"Phase {phase.num} is {phase.status}; use plan_edit.py resume {phase.num} --decision <authorization-row> "
            "for paused work, or reopen for distinct new work"
        )
    if state.active_item and state.active_item != item_id:
        raise CheckpointError(f"{state.active_item} is already active")
    if state.current_phase not in {None, item.phase_num}:
        current = state.phase(state.current_phase)
        if not current or current.status not in SETTLED:
            raise CheckpointError(f"Current Phase {state.current_phase} is still actionable")

    lines = list(state.lines)
    _set_resume_field(lines, "Parked", None)
    _replace_section_body(lines, "## Current Phase", f"Phase {item.phase_num}")
    _replace_section_body(lines, "## Active Item", item_id)
    _set_resume_field(lines, "Next action", _next_action(item))
    _set_resume_field(lines, "Blocker", "none")
    if phase and phase.status == "pending":
        _set_phase_status(lines, item.phase_num, "in_progress")
    return lines


@guarded
def start(plan: Path, item_id: str) -> dict[str, object]:
    state = _validate_for_transition(plan, {"ACTIVE_ITEM_REQUIRED"})
    lines = apply_start(state, item_id)
    _atomic_write(plan, lines)
    new_state = _validate_for_transition(plan)
    item = state.item(item_id)
    return {"operation": "start", "item": item_id, "phase": item.phase_num, **_fingerprints(new_state)}


def _fingerprints(state) -> dict[str, str]:
    """Both hashes, under names that say which is which.

    `fingerprint` is the 16-hex semantic progress hash used to detect that the
    plan advanced. `file_fingerprint` is the full SHA-256 of the file and is the
    only value `plan_edit.py --expected-fingerprint` accepts. Emitting only the
    former made the two look interchangeable, so passing it to plan_edit failed
    with a "stale fingerprint" error that reads like a concurrent write.
    """
    return {
        "fingerprint": progress_fingerprint(state),
        "file_fingerprint": file_fingerprint(state.path),
    }


@guarded
def progress(plan: Path, item_id: str, evidence_value: str) -> dict[str, object]:
    state = _validate_for_transition(plan)
    if state.active_item != item_id:
        raise CheckpointError(f"{item_id} is not Active Item ({state.active_item or 'none'} is); "
                              "checkpoint the Active Item first, then the next item becomes active")
    item = state.item(item_id)
    if not item or item.checked:
        raise CheckpointError(f"{item_id} is not an unchecked contracted item")
    lines = list(state.lines)
    _set_item_evidence(lines, item, _clean_evidence(evidence_value))
    _set_resume_field(lines, "Next action", _next_action(item))
    _atomic_write(plan, lines)
    new_state = _validate_for_transition(plan)
    return {"operation": "progress", "item": item_id, "phase": item.phase_num, **_fingerprints(new_state)}


@guarded
def complete(plan: Path, item_id: str, evidence_value: str, requested_next: str | None, deactivate: bool) -> dict[str, object]:
    state = _validate_for_transition(plan)
    if state.active_item != item_id:
        raise CheckpointError(f"{item_id} is not Active Item ({state.active_item or 'none'} is); "
                              "checkpoint the Active Item first, then the next item becomes active")
    item = state.item(item_id)
    if not item or item.checked:
        raise CheckpointError(f"{item_id} is not an unchecked contracted item")

    next_phase, next_item = _next_unchecked(state, item_id)
    if requested_next and (not next_item or requested_next != next_item.item_id):
        expected = next_item.item_id if next_item else "none"
        raise CheckpointError(f"next item must be {expected}")
    if deactivate and next_item:
        raise CheckpointError("cannot finish this session while another item remains actionable")

    lines = list(state.lines)
    _set_item_evidence(lines, item, _clean_evidence(evidence_value), checked=True)
    if next_phase and next_phase.num == item.phase_num:
        _replace_section_body(lines, "## Active Item", next_item.item_id)
    else:
        _set_phase_status(lines, item.phase_num, "complete")
        if next_phase and next_item:
            _replace_section_body(lines, "## Current Phase", f"Phase {next_phase.num}")
            _replace_section_body(lines, "## Active Item", next_item.item_id)
            if next_phase.status == "pending":
                _set_phase_status(lines, next_phase.num, "in_progress")
        else:
            _replace_section_body(lines, "## Active Item", None)
    if next_item:
        _set_resume_field(lines, "Next action", _next_action(next_item))
        _set_resume_field(lines, "Blocker", "none")
    else:
        _set_resume_field(lines, "Next action", "Run finalization checks and close the completed task")
        _set_resume_field(lines, "Blocker", "none")

    _atomic_write(plan, lines)
    new_state = _validate_for_transition(plan)
    all_settled = all(phase.status in SETTLED for phase in new_state.phases)
    return {
        "operation": "complete",
        "item": item_id,
        "phase": item.phase_num,
        "next_item": next_item.item_id if next_item else None,
        "all_settled": all_settled,
        **_fingerprints(new_state),
    }


def deactivate_pointer(plan: Path, project_root: Path | None) -> dict[str, object]:
    """Compatibility finalizer. The root marker is never cleared by a session."""
    state = parse_plan(plan)
    blocking = finalizability_issues(state, project_root)
    if blocking:
        raise CheckpointError(
            "plan is not finalizable: " + explain_issues(blocking, project_root, plan))
    root = project_root.resolve() if project_root else resolve_project_root(plan.parent.resolve())
    pointer = pointer_path(root)
    return {
        "operation": "deactivate-pointer",
        "pointer": str(pointer),
        "cleared": False,
        "reason": "session_scoped",
        **_fingerprints(state),
    }


@guarded
def park(plan: Path, project_root: Path | None, reason: str) -> dict[str, object]:
    state = _validate_for_transition(plan)
    blocking = finalizability_issues(state)
    if blocking or not any(phase.status in {"blocked", "deferred"} for phase in state.phases):
        raise CheckpointError("park requires all phases settled and at least one blocked/deferred phase; use pause first")
    reason = _clean_evidence(reason)
    if _placeholder(reason):
        raise CheckpointError("park reason must be non-placeholder")
    root = project_root.resolve() if project_root else resolve_project_root(plan.parent.resolve())
    pointer = pointer_path(root)
    lines = list(state.lines)
    _set_resume_field(lines, "Parked", reason, create=True)
    _atomic_write(plan, lines)
    return {"operation": "park", "parked": True, "pointer": str(pointer),
            **_fingerprints(_validate_for_transition(plan))}


def assert_finalizable(plan: Path, project_root: Path | None) -> dict[str, object]:
    state = parse_plan(plan)
    issues = finalizability_issues(state, project_root)
    if issues:
        raise CheckpointError(
            f"plan is not finalizable: {explain_issues(issues, project_root, plan)}")
    return {"operation": "assert-finalizable", "finalizable": True, "scope_review": scope_review(plan),
            **_fingerprints(state)}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Execution transitions for a planning task. Use this instead of editing the "
            "checkbox, phase status, Current Phase, and Active Item separately."
        ),
    )
    parser.add_argument(
        "--plan",
        type=Path,
        help=(
            "path to the plan's plan.md file (legacy tasks.md supported), not the task directory; omit it to use "
            "the task owned by this provider/session in .sessions/"
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    start_parser = subparsers.add_parser("start", help="make an item the Active Item and open its phase")
    start_parser.add_argument("item", help="item id in Current Phase, e.g. P2.1")

    progress_parser = subparsers.add_parser(
        "progress", help="record partial or error evidence while the outcome is still false"
    )
    progress_parser.add_argument("item", help="the current Active Item id")
    progress_parser.add_argument("--evidence", required=True, help="observable partial state, not an activity log")

    complete_parser = subparsers.add_parser(
        "complete", help="check the item off and advance Active Item / Current Phase"
    )
    complete_parser.add_argument("item", help="the current Active Item id")
    complete_parser.add_argument(
        "--evidence", required=True, help="concrete non-placeholder evidence that the outcome is now true"
    )
    complete_parser.add_argument("--next", help="assert the expected next item id; fails if it differs")
    complete_parser.add_argument(
        "--deactivate-pointer",
        action="store_true",
        help="finish this session lease on full completion; preserve the workspace marker",
    )

    final_parser = subparsers.add_parser(
        "assert-finalizable", help="verify every phase is settled and the plan can be closed"
    )
    final_parser.add_argument("--project-root", type=Path, help="workspace root that owns .plan-files")

    pointer_parser = subparsers.add_parser(
        "deactivate-pointer",
        help="finish the caller's complete lease; compatibility name, workspace marker is preserved",
    )
    pointer_parser.add_argument("--project-root", type=Path, help="workspace root that owns .plan-files")
    park_parser = subparsers.add_parser("park", help="record an intentional pause; valid Stop yields execution and retains the resume association")
    park_parser.add_argument("--reason", required=True, help="why the settled blocked/deferred task should remain discoverable")
    park_parser.add_argument("--project-root", type=Path, help="workspace root that owns .plan-files")
    return parser


def main(argv: Iterable[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        try:
            args.plan = resolve_plan_argument(args.plan, getattr(args, "project_root", None))
        except ValueError as error:
            raise CheckpointError(str(error)) from error
        if args.plan.is_dir():
            candidate = resolve_plan_file(args.plan)
            hint = (
                f"--plan must point at the plan.md file (legacy tasks.md supported), not the task directory. Use: --plan {candidate}"
                if candidate.is_file()
                else f"--plan must point at plan.md (legacy tasks.md supported); {args.plan} is a directory"
            )
            raise CheckpointError(hint)
        if not args.plan.is_file():
            raise CheckpointError(f"plan file does not exist: {args.plan}")
        who = identity()
        store = store_for_plan(args.plan) if who else None
        generation = store.read(store.route(*who)).get("generation", "legacy") if who else None
        if args.command == "start":
            payload = start(args.plan, args.item)
        elif args.command == "progress":
            payload = progress(args.plan, args.item, args.evidence)
        elif args.command == "complete":
            payload = complete(args.plan, args.item, args.evidence, args.next, args.deactivate_pointer)
        elif args.command == "deactivate-pointer":
            payload = deactivate_pointer(args.plan, args.project_root)
        elif args.command == "park":
            payload = park(args.plan, args.project_root, args.reason)
        else:
            payload = assert_finalizable(args.plan, args.project_root)
        if args.command == "deactivate-pointer" or (args.command == "complete" and args.deactivate_pointer):
            if who and all(phase.status == "complete" for phase in parse_plan(args.plan).phases):
                try:
                    store.transition(*who, "finish", args.plan.parent.name, generation)
                except UnfinishedTools:
                    # The receipt can be this very call. The plan is final; Stop
                    # releases the session once the turn's tools are collected.
                    payload["session_finish"] = "at_stop: end this reply; Stop finishes the session"
                except SessionError as error:
                    if args.command != "complete":
                        raise
                    raise SessionError(f"{args.item} is recorded as complete, but this session still owns the plan: "
                                       f"{error}. Repair that, then run deactivate-pointer") from error
    except (CheckpointError, SessionError, OSError) as error:
        print(json.dumps({"ok": False, "error": str(error)}, separators=(",", ":")))
        return 2
    print(json.dumps({"ok": True, "plan": str(args.plan), **payload}, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

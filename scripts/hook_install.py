"""Shared idempotent merging of planning hook groups; preserve unrelated hooks."""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

PLANNING_COMMAND_MARKER = "plan-files/scripts/"


def is_planning_hook(hook: Any) -> bool:
    if not isinstance(hook, dict):
        return False
    command = hook.get("command")
    return isinstance(command, str) and PLANNING_COMMAND_MARKER in command


def is_planning_group(group: Any) -> bool:
    if not isinstance(group, dict):
        return False
    hooks = group.get("hooks")
    if not isinstance(hooks, list):
        return False
    return any(is_planning_hook(hook) for hook in hooks)


def merge_event_groups(
    existing: Any, incoming: Any, event: str, source: Path
) -> list[Any]:
    """Put the incoming planning groups where the old ones were; every other hook keeps its group and order."""
    if not isinstance(incoming, list) or not incoming:
        raise ValueError(f"hook sample event '{event}' must be a non-empty array: {source}")
    if not all(is_planning_group(group) for group in incoming):
        raise ValueError(
            f"hook sample event '{event}' contains a non-planning group: {source}"
        )
    if existing is None:
        return copy.deepcopy(incoming)
    if not isinstance(existing, list):
        raise ValueError(f"global settings hook event '{event}' is not an array")

    merged: list[Any] = []
    insertion_index = None
    for group in existing:
        if not is_planning_group(group):
            merged.append(copy.deepcopy(group))
            continue
        if insertion_index is None:
            insertion_index = len(merged)
        other_hooks = [hook for hook in group["hooks"] if not is_planning_hook(hook)]
        if other_hooks:
            merged.append({**copy.deepcopy(group), "hooks": copy.deepcopy(other_hooks)})
    if insertion_index is None:
        insertion_index = len(merged)
    merged[insertion_index:insertion_index] = copy.deepcopy(incoming)
    return merged

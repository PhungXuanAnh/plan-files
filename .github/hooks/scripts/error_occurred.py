#!/usr/bin/env python3
"""Copilot ErrorOccurred adapter: remind the owner of a plan to record the error there.

No other provider has this event, so it has no shared policy; ownership comes from the shared core.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "skills/plan-files/scripts"))
from hook_runtime import (LockedLog, context_output, enter_project_root, plan_file, planning_disabled,  # noqa: E402
                          privacy_key, state)
from session_state import remembered_project_roots  # noqa: E402

MAX_MESSAGE_CHARS = 200


def error_message(raw: str) -> str:
    """The text of `{"error": "..."}` or `{"error": {"message": "..."}}`."""
    try:
        payload = json.loads(raw)
    except ValueError:
        return ""
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        error = error.get("message")
    return error[:MAX_MESSAGE_CHARS] if isinstance(error, str) else ""


def error_occurred(raw: str) -> str:
    enter_project_root()
    session = state("session-id", stdin=raw).output
    if planning_disabled() or not session:
        return "{}"
    plan_dir = state("resolve", "copilot", session).output
    message = error_message(raw)
    if not plan_dir or not message:
        return "{}"
    plan = plan_file(plan_dir)
    LockedLog("error-occurred.log")(f"event=ErrorOccurred task={privacy_key(os.path.basename(plan_dir))} input_bytes={len(raw)}")
    return context_output("ErrorOccurred", f"[plan-files] Error detected: {message}. Log this error in {plan} under "
                                           "Errors Encountered with the attempt number and resolution.")


if __name__ == "__main__":
    with remembered_project_roots():
        print(error_occurred(sys.stdin.read()))

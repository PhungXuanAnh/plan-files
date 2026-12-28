#!/usr/bin/env python3
"""Grok Build adapter: Grok hook envelopes in, shared plan-files cores, Grok envelopes out.

Usage: grok_adapter.py UserPromptSubmit|PreToolUse|PostToolUse|Stop  (Grok hook JSON on stdin)
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

ADAPTER_DIR = Path(__file__).resolve().parent
REPO_ROOT = ADAPTER_DIR.parents[3]
BIND_TOOL = str(ADAPTER_DIR / "bind-session.sh")
PROVIDER = "grok"
# Grok truncates a PreToolUse denial reason to this many characters.
REASON_LIMIT = "256"
EVENTS = ("UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop")

sys.path.insert(0, str(REPO_ROOT / "skills/plan-files/scripts"))
from hook_lifecycle import lifecycle  # noqa: E402
from hook_prompt import user_prompt_submit  # noqa: E402
from hook_runtime import json_text, preserved_process_state  # noqa: E402
from session_state import remembered_project_roots  # noqa: E402


def verified_payload(raw: str) -> dict | None:
    """The hook input, when it names the session Grok itself exports."""
    try:
        payload = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    session = payload.get("sessionId") or payload.get("session_id")
    if not session or session != os.environ.get("GROK_SESSION_ID"):
        return None
    return payload


def submit_prompt(raw: str) -> str:
    """Grok does not deliver prompt context, so the next PreToolUse denial or Stop surfaces it instead."""
    with preserved_process_state(), remembered_project_roots():
        user_prompt_submit(PROVIDER, str(REPO_ROOT), BIND_TOOL, raw)
    return "{}"


def gate_tool(raw: str) -> str:
    """Grok's PreToolUse vocabulary is deny/allow where the shared core says block or nothing."""
    verdict = json.loads(lifecycle("pre", PROVIDER, [BIND_TOOL, "Grok Build", REASON_LIMIT], raw))
    if verdict.get("decision") == "block":
        return json_text({**verdict, "decision": "deny"})
    return json_text({"decision": "allow"})


def stop(raw: str, reason: object) -> str:
    if reason in {"shutdown", "channel_closed"}:
        return lifecycle("end", PROVIDER, [], raw)
    # Cancelled and failed turns are not a turn the agent chose to end.
    if reason != "end_turn":
        return "{}"
    return lifecycle("stop", PROVIDER, [str(REPO_ROOT), "1", "top", BIND_TOOL], raw)


def handle(event: str, raw: str) -> str:
    payload = verified_payload(raw)
    if payload is None:
        return json_text({"decision": "allow"}) if event == "PreToolUse" else "{}"
    if event == "UserPromptSubmit":
        return submit_prompt(raw)
    if event == "PreToolUse":
        return gate_tool(raw)
    if event == "PostToolUse":
        return lifecycle("post", PROVIDER, [str(REPO_ROOT), BIND_TOOL], raw)
    return stop(raw, payload.get("reason"))


def main() -> int:
    event = sys.argv[1] if len(sys.argv) == 2 else ""
    if event not in EVENTS:
        print(__doc__, file=sys.stderr)
        return 2
    print(handle(event, sys.stdin.read()), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
# skill: internal (run by hooks and adapters, not by the agent)
"""Prompt routing: suspend any prior lease and name the candidate plan for this prompt.

Usage (provider JSON on stdin; prints the UserPromptSubmit output envelope):
  hook_prompt.py submit PROVIDER REPO_ROOT BIND_TOOL
An adapter with another envelope imports `logged_candidate`.
A prompt made only of host task notifications keeps the lease pending verification.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

from hook_runtime import (LockedLog, classify, context_output, log_failure, preserved_process_state, shell_cwd, state)
from session_runtime import turn_id
from session_state import planning_disabled, project_root, remembered_project_roots
from tool_results import prompt_notice


def prompt_candidate(provider: str, bind_tool: str, raw: str) -> str:
    """Candidate context for this prompt, or an empty string when nothing is pending."""
    if not provider or not os.access(bind_tool, os.X_OK):
        return ""
    cwd = shell_cwd()
    if planning_disabled(project_root(Path(cwd))):
        return ""
    session = state("session-id", stdin=raw).output
    if not session:
        return ""
    # An agent started from another agent's shell inherits that agent's session variables too.
    os.environ["PWF_SESSION_ADAPTER"] = provider
    os.environ["PWF_SESSION_ID"] = session
    # A Codex subagent's task arrives as a prompt under its parent's session id.
    if classify("subagent-call", stdin=raw).ok:
        return ""
    named_plan = classify("prompt-plan-id", cwd, stdin=raw).output
    try:
        payload = json.loads(raw)
    except ValueError:
        payload = {}
    try:
        os.environ["PWF_TURN_ID"] = turn_id(payload) if isinstance(payload, dict) else ""
    except UnicodeEncodeError:
        os.environ["PWF_TURN_ID"] = ""
    try:
        os.environ["PWF_NOTICE"] = prompt_notice(payload)
    except (AttributeError, TypeError, ValueError):
        os.environ["PWF_NOTICE"] = ""
    os.environ["PWF_PROJECT_ROOT"] = cwd
    candidate = state("pending", provider, session, named_plan).output
    if not candidate:
        return ""
    return state("candidate-context", candidate, bind_tool, "--compact").output


def logged_candidate(provider: str, bind_tool: str, raw: str) -> str:
    """Candidate context for an adapter; a routing failure is logged and never stops the prompt."""
    log = LockedLog("user-prompt-submit.log")
    log(f"event=UserPromptSubmit provider={provider} input_bytes={len(raw.rstrip(chr(10)))}")
    try:
        context = prompt_candidate(provider, bind_tool, raw)
    except Exception as error:  # noqa: BLE001 - see "Failure policy" in references/routing-and-hooks.md
        log_failure("prompt", provider, error)
        context = ""
    log("candidate_context=emitted" if context else "candidate=none")
    return context


def user_prompt_submit(provider: str, repo_root: str, bind_tool: str, raw: str) -> str:
    if not provider or not os.path.isdir(f"{repo_root}/skills/plan-files/scripts") or not os.access(bind_tool, os.X_OK):
        return "{}"
    context = logged_candidate(provider, bind_tool, raw)
    if not context:
        return "{}"
    return context_output("UserPromptSubmit", context)


def cli() -> int:
    operation, *arguments = sys.argv[1:] or [""]
    if operation != "submit":
        print(__doc__, file=sys.stderr)
        return 2
    try:
        raw = sys.stdin.read()
    except UnicodeDecodeError:
        raw = ""  # Not a provider payload: no session to route.
    # Missing arguments fail the entry checks below and extra ones are ignored, as the Bash entrypoints did.
    padded = [*arguments, "", "", ""]
    with preserved_process_state(), remembered_project_roots():
        print(user_prompt_submit(*padded[:3], raw), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())

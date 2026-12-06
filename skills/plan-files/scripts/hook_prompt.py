#!/usr/bin/env python3
# skill: internal (run by hooks and adapters, not by the agent)
"""Prompt routing: suspend any prior lease and name the candidate plan for this prompt.

Usage (provider JSON on stdin):
  hook_prompt.py submit PROVIDER REPO_ROOT BIND_TOOL   UserPromptSubmit output envelope
  hook_prompt.py candidate PROVIDER BIND_TOOL          bare candidate context, for an adapter to wrap
A prompt made only of host task notifications keeps the lease pending verification.
"""
from __future__ import annotations

import json
import os
import sys
import traceback

from hook_runtime import (classify, context_output, log_dir, planning_disabled, preserved_process_state, shell_cwd, state,
                          utc_timestamp)
from session_runtime import turn_id
from session_state import remembered_project_roots
from tool_results import prompt_notice


def prompt_candidate(provider: str, bind_tool: str, raw: str) -> str:
    """Candidate context for this prompt, or an empty string when nothing is pending."""
    if not provider or not os.access(bind_tool, os.X_OK) or planning_disabled():
        return ""
    session = state("session-id", stdin=raw).output
    if not session:
        return ""
    # A Codex subagent's task arrives as a prompt under its parent's session id.
    if classify("subagent-call", stdin=raw).ok:
        return ""
    cwd = shell_cwd()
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


def user_prompt_submit(provider: str, repo_root: str, bind_tool: str, raw: str) -> str:
    if not provider or not os.path.isdir(f"{repo_root}/skills/plan-files/scripts") or not os.access(bind_tool, os.X_OK):
        return "{}"
    directory = log_dir()
    log_file = directory / "user-prompt-submit.log" if directory else None

    def log(line: str) -> None:
        if log_file is None:
            return
        try:
            with open(log_file, "a") as output:
                output.write(f"[{utc_timestamp()}] {line}\n")
        except OSError:
            pass

    log(f"event=UserPromptSubmit provider={provider} root={shell_cwd()} input_bytes={len(raw.rstrip(chr(10)))}")
    try:
        context = prompt_candidate(provider, bind_tool, raw)
    except Exception:  # Candidate routing used to run as its own process; its failure only meant no candidate.
        traceback.print_exc()
        context = ""
    if not context:
        log("candidate=none")
        return "{}"
    log("candidate_context=emitted")
    return context_output("UserPromptSubmit", context)


def cli() -> int:
    operation, *arguments = sys.argv[1:] or [""]
    if operation not in {"submit", "candidate"}:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        raw = sys.stdin.read()
    except UnicodeDecodeError:
        raw = ""  # Not a provider payload: no session to route.
    # Missing arguments fail the entry checks below and extra ones are ignored, as the Bash entrypoints did.
    padded = [*arguments, "", "", ""]
    with preserved_process_state(), remembered_project_roots():
        if operation == "submit":
            print(user_prompt_submit(*padded[:3], raw), end="")
        else:
            print(prompt_candidate(*padded[:2], raw), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())

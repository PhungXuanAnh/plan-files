#!/usr/bin/env python3
"""Copilot userPromptTransformed adapter: append the shared candidate context to the transformed prompt."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[3]
BIND_TOOL = REPO_ROOT / ".github/hooks/scripts/bind-session.sh"
sys.path.insert(0, str(REPO_ROOT / "skills/plan-files/scripts"))
from hook_prompt import logged_candidate  # noqa: E402
from session_state import project_root, remembered_project_roots  # noqa: E402


def provider_output(raw: str) -> dict:
    try:
        payload = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(payload, dict):
        return {}
    prompt = payload.get("transformedPrompt")
    directory = payload.get("cwd") or os.getcwd()
    if not isinstance(prompt, str) or not isinstance(directory, str) or not os.path.isdir(directory):
        return {}
    with remembered_project_roots():
        os.chdir(project_root(Path(directory)))
        context = logged_candidate("copilot", str(BIND_TOOL), raw)
    if not context:
        return {}
    return {"modifiedTransformedPrompt": f"{prompt}\n\n{context}"}


if __name__ == "__main__":
    print(json.dumps(provider_output(sys.stdin.read())))

"""Shared correlated-tool lifecycle around the PreTool/PostTool policies."""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime

from feedback_transport import feedback_path, render
from hook_runtime import classify, log_failure, preserved_process_state
from session_state import SessionError, SessionStore, project_root, remembered_project_roots
from session_runtime import (begin_collection, begin_tool, end_tool, reconcile_background, reconcile_notifications,
                             reconcile_tool_results, reconcile_turn_end, turn_id)


def handle(event: str, provider: str, arguments: list[str], raw: str) -> str:
    """The hook output for one lifecycle event, with every policy run in this process."""
    payload = json.loads(raw or "{}")
    session = payload.get("session_id") or payload.get("sessionId")
    store = SessionStore(project_root())
    enabled = session and store.accepts_state() and os.environ.get("PLANNING_DISABLED") != "1" and not (store.root / ".plan-files-skip").exists()
    if enabled and "--explain" not in arguments:
        reconcile_tool_results(store, provider, session, payload)
        reconcile_notifications(store, provider, session, payload)
    if event == "end":
        if enabled:
            row = store.read(store.route(provider, session))
            from session_runtime import runtime_identity
            runtime = runtime_identity()
            if row.get("runtime") and runtime and row["runtime"] != runtime:
                return "{}\n"
            timestamp = payload.get("timestamp")
            observed = (datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp()
                        if isinstance(timestamp, str) else timestamp / 1000
                        if isinstance(timestamp, (int, float)) else None)
            exit_reasons = []
            if len(arguments) == 2 and arguments[0] == "--native-tools-stopped-on":
                exit_reasons = arguments[1].split(",")
            native_tools_stopped = (payload.get("hook_event_name") == "SessionEnd"
                                    and payload.get("reason") in exit_reasons)
            store.yield_turn(provider, session, row.get("generation", "legacy"), ending=True,
                             turn=turn_id(payload), observed=observed, runtime=runtime,
                             native_tools_stopped=native_tools_stopped)
        return "{}\n"
    if event == "post" and enabled:
        if not end_tool(store, provider, session, payload):
            return "{}\n"
        if payload.get("hook_event_name") == "PermissionDenied":
            return "{}\n"  # Cleanup only; this event does not accept PostTool context.
    if event == "stop" and enabled:
        reconcile_background(store, provider, session, payload)
        reconcile_turn_end(store, provider, session, payload)
    if event == "pre" and enabled and begin_collection(store, provider, session, payload, preview="--explain" in arguments):
        return "{}\n"
    try:
        output = run_policy(event, provider, arguments, raw, payload)
    except Exception as error:  # noqa: BLE001 - see "Failure policy" in references/routing-and-hooks.md
        log_failure(event, provider, error)
        return "{}\n"
    if event == "pre" and enabled:
        response = json.loads(output or "{}")
        if response.get("decision") not in {"block", "deny"}:
            try:
                begin_tool(store, provider, session, payload, preview="--explain" in arguments)
            except SessionError as error:
                reason = f"[plan-files] {error}"
                if "--explain" in arguments:
                    return json.dumps({"decision": "block", "reason": reason}) + "\n"
                limit = arguments[2] if len(arguments) > 2 else "0"
                try:
                    rendered = render(feedback_path(str(store.route(provider, session))), reason, int(limit))
                    return json.dumps(rendered, ensure_ascii=False) + "\n"
                except (OSError, ValueError, IndexError):
                    return json.dumps({"decision": "block", "reason": reason})
    if event == "post" and payload.get("hook_event_name") == "PostToolUseFailure":
        response = json.loads(output or "{}")
        if "hookSpecificOutput" in response:
            response["hookSpecificOutput"]["hookEventName"] = payload["hook_event_name"]
        output = json.dumps(response)
    return output


def run_policy(event: str, provider: str, arguments: list[str], raw: str, payload: dict) -> str:
    with preserved_process_state():
        os.environ["PWF_TURN_ID"] = turn_id(payload)
        # Each event imports only its own policy: imports are most of a hook's run time.
        if event == "pre":
            from hook_pre_tool import pre_tool_gate
            return pre_tool_gate([provider, *arguments], raw)
        if event == "post":
            from hook_post_tool import post_tool_use
            return post_tool_use([provider, *arguments], raw)
        from hook_stop import agent_stop
        return agent_stop([provider, *arguments], raw, payload)


def plan_at_stake(provider: str, raw: str) -> bool:
    """Whether this session's record names a plan, or cannot tell."""
    try:
        payload = json.loads(raw)
    except ValueError:
        return False
    session = payload.get("session_id") or payload.get("sessionId") if isinstance(payload, dict) else None
    if not session:
        return False
    try:
        store = SessionStore(project_root())
        row = store.read(store.route(provider, session))
    except (SessionError, OSError):
        return True
    return bool(row.get("task") or row.get("candidate") or row.get("associated"))


def lifecycle(event: str, provider: str, arguments: list[str], raw: str) -> str:
    with remembered_project_roots():
        try:
            return handle(event, provider, arguments, raw)
        except (SessionError, OSError, ValueError, IndexError) as error:
            log_failure(event, provider, error)
            if event == "pre" and plan_at_stake(provider, raw) and not classify("read-only", stdin=raw).ok:
                return json.dumps({"decision": "block", "reason": f"[plan-files] lifecycle check failed: {error}"}) + "\n"
            print(f"plan-files lifecycle: {error}", file=sys.stderr)
            return "{}\n"


def main() -> int:
    event, provider, *arguments = sys.argv[1:]
    with remembered_project_roots():
        print(handle(event, provider, arguments, sys.stdin.read()), end="")
    return 0


if __name__ == "__main__":
    event, provider, *arguments = sys.argv[1:]
    print(lifecycle(event, provider, arguments, sys.stdin.read()), end="")

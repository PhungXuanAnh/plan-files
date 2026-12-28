"""Runtime identity and correlated in-flight tools for the shared session store.

No timeout is evidence of a dead writer. Linux process identities include host,
boot and process start time; providers without such evidence retain manual recovery.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sys

from global_commands import BIND_COMMANDS
from plan_paths import resolve_plan_file


def process_identity(pid: int) -> tuple[str, str]:
    data = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()
    return data[19], data[0]  # starttime, state; pid reuse is not the same runtime


def host_identity() -> tuple[str, str]:
    machine = Path("/etc/machine-id").read_text().strip()
    return hashlib.sha256(machine.encode()).hexdigest(), Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def ancestor_pids() -> set[int]:
    """Pids of the visible parent chain of this process."""
    pids = set()
    try:
        pid = os.getppid()
        for _ in range(64):
            if pid <= 1:
                break
            pids.add(pid)
            pid = int(Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return pids


def host_agent() -> tuple[str, int]:
    """Provider name and pid of the nearest agent process above this one, or ("", 0)."""
    names = ("codex", "claude", "copilot", "agy")
    executables = {str(Path(path).resolve()): name for name in names if (path := shutil.which(name))}
    try:
        pid = os.getppid()
        for _ in range(32):
            if pid <= 1:
                break
            base = Path(f"/proc/{pid}")
            argv = base.joinpath("cmdline").read_bytes().split(b"\0")
            executable = Path(os.fsdecode(argv[0])).name
            script = os.fsdecode(argv[1]) if len(argv) > 1 else ""
            if executable in names:
                return executable, pid
            installed = executables.get(str(base.joinpath("exe").resolve()))
            if installed:
                return installed, pid
            if executable in {"node", "bun"} and "/@github/copilot/" in script:
                return "copilot", pid
            pid = int(base.joinpath("stat").read_text().rsplit(") ", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return "", 0


def runtime_identity() -> str:
    try:
        machine, boot = host_identity()
        _, pid = host_agent()
        if not pid:
            return ""
        start, _ = process_identity(pid)
        return f"{machine}:{boot}:{pid}:{start}"
    except (OSError, ValueError, IndexError):
        return ""


def runtime_dead(row: dict) -> bool:
    try:
        machine, boot, pid, start = row.get("runtime", "").split(":")
        local_machine, local_boot = host_identity()
        if machine != local_machine:
            return False
        if boot != local_boot:
            return True
        try:
            actual, state = process_identity(int(pid))
        except FileNotFoundError:
            return True
        return actual != start or state == "Z"
    except (OSError, ValueError, IndexError):
        return False


def classifier():
    name = "planning_tool_classifier"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name("maintenance-tool-allowed.py"))
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


def event_id(payload: dict) -> str:
    return next((str(payload[key]) for key in ("tool_use_id", "toolUseId", "tool_call_id", "toolCallId") if payload.get(key)), "")


def turn_id(payload: dict) -> str:
    raw = payload.get("turn_id") or payload.get("turnId")
    return hashlib.sha256(str(raw).encode()).hexdigest() if raw else ""


def agent_prefix(agent: str) -> str:
    """Receipt prefix of one Claude subagent, so its host notification can retire them."""
    return "agent:" + hashlib.sha256(agent.encode()).hexdigest() + ":"


def launched_agent(payload: dict) -> str:
    """Agent id of a Claude subagent the call started in the background."""
    name = str(payload.get("tool_name") or payload.get("toolName") or "").lower()
    result = payload.get("tool_response")
    if name not in {"agent", "task"} or not isinstance(result, dict):
        return ""
    agent = result.get("agentId")
    if result.get("status") != "async_launched" or not isinstance(agent, str):
        return ""
    return agent


def tool_key(payload: dict) -> str:
    event = event_id(payload)
    if event:
        key = hashlib.sha256(event.encode()).hexdigest()
        # Claude subagents can outlive the main turn, so its Stop must not retire their calls.
        agent = payload.get("agent_id")
        return agent_prefix(str(agent)) + key if agent else key
    if not payload.get("timestamp"):
        return ""  # Legacy hosts lacking both correlation and lifecycle metadata.
    module = classifier()
    value = [payload.get("tool_name") or payload.get("toolName"), module.payload_tool_input(payload)]
    return "anonymous:" + hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def is_helper(payload: dict) -> bool:
    module = classifier()
    for segment in module.planning_helper_segments(module.shell_command_text(module.payload_tool_input(payload))):
        if any(Path(word).name in {"session-state.sh", "session_state.py", "bind-session.sh",
                                  "plan_edit.py", "plan_checkpoint.py", "plan_state.py", *BIND_COMMANDS}
               for word in segment.argv):
            return module.shell_runs_planning_helper(module.payload_tool_input(payload))
    return False


def native_tools(file: Path) -> dict:
    """Generation-matched receipts for tools stopped by the host at exit."""
    try:
        receipts = json.loads(file.with_suffix(".native-tools").read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(receipts, dict):
        return {}
    return {key: generation for key, generation in receipts.items()
            if isinstance(key, str) and isinstance(generation, str)}


def remember_native_tools(file: Path, pending: dict, receipts: dict) -> None:
    from session_state import atomic_text
    current = {key: generation for key, generation in receipts.items()
               if pending.get(key) == generation}
    atomic_text(file.with_suffix(".native-tools"), json.dumps(current))


def native_tool(payload: dict) -> bool:
    name = str(payload.get("tool_name") or payload.get("toolName") or "")
    if name.startswith("functions."):
        name = name.removeprefix("functions.")
    return name.lower() in {"bash", "exec_command", "write_stdin", "apply_patch",
                            "edit", "write", "multiedit", "notebookedit"}


def background_result(payload: dict) -> tuple[str, bool]:
    """Recognize native asynchronous shell handles; never infer completion from age."""
    name = str(payload.get("tool_name") or payload.get("toolName") or "").rsplit(".", 1)[-1].lower()
    args = classifier().payload_tool_input(payload)
    if name not in {"exec_command", "write_stdin", "bash", "read_bash", "taskoutput"}:
        return "", False
    result = payload.get("tool_response", payload.get("tool_result", payload.get("toolResult", {})))
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            pass
    # Structured native status wins. In a text result Codex writes its status above "Output:"; the
    # program's own output, which may contain the same words, follows.
    status = result.partition("\nOutput:")[0] if isinstance(result, str) else ""
    handle = ""
    running = False
    if isinstance(result, dict):
        state = result.get("task", result)
        if not isinstance(state, dict):
            state = result
        handle = state.get("session_id") or state.get("shellId") or state.get("backgroundTaskId") or state.get("task_id") or ""
        running = bool(handle) and state.get("exit_code", state.get("exitCode")) is None
    match = re.search(r"(?:Process running with session ID|Shell ID|Background task ID)[: ]+(\S+)", status)
    if match:
        handle, running = match[1], True
    if name in {"write_stdin", "read_bash", "taskoutput"} and isinstance(args, dict):
        handle = args.get("session_id") or args.get("shellId") or args.get("task_id") or handle
    terminal = (isinstance(result, dict) and (state.get("exit_code", state.get("exitCode")) is not None
                or state.get("status") in {"completed", "failed", "killed"})) or bool(
        re.search(r"(?:Process exited with code|Exit code:|exited with exit code)\s*-?\d+", status))
    if not handle or not (running or terminal):
        return "", False
    family = "shell" if name in {"bash", "read_bash", "taskoutput"} else "exec"
    return "background:" + hashlib.sha256(f"{family}:{handle}".encode()).hexdigest(), running and not terminal


def reconcile_background(store, provider: str, session: str, payload: dict) -> None:
    """Reconcile native Stop's in-flight registry, never command output or age.

    Claude versions without TaskOutput report shell completion through their
    task registry. Missing/invalid registries convey no completion evidence.
    Native tool ids are unique within a session, including across prompts.
    """
    from session_state import atomic_text
    tasks = payload.get("background_tasks")
    if provider != "claude" or not isinstance(tasks, list) or any(
            not isinstance(task, dict) or not isinstance(task.get("id"), str) for task in tasks):
        return
    live = {"background:" + hashlib.sha256(f"shell:{task['id']}".encode()).hexdigest() for task in tasks}
    file = store.route(provider, session)
    if not file.exists():
        return
    with store.lock():
        row = store.read(file)
        turn = turn_id(payload)
        if turn and row.get("turn") and row["turn"] != turn:
            return
        runtime = runtime_identity()
        if row.get("runtime") and runtime and row["runtime"] != runtime:
            return
        pending = store.tools(file)
        remaining = {key: value for key, value in pending.items()
                     if not key.startswith("background:") or key in live}
        if remaining != pending:
            atomic_text(file.with_suffix(".tools"), json.dumps(remaining))


def reconcile_turn_end(store, provider: str, session: str, payload: dict) -> None:
    """Retire synchronous receipts at the native end-of-turn Stop.

    Codex has no failure event: a call that fails (apply_patch verification,
    sibling-hook denial) gets PreToolUse only, and nested exec-* ids are absent
    from its rollout. Claude can run PreToolUse for a streamed call that it then
    discards, so neither the call nor its result reaches the transcript. agy
    sends no PostToolUse for a call that a permission prompt or another hook
    denied. These hosts run the main-thread Stop after the model received every
    synchronous result of the turn, and a session runs one turn at a time.
    Native async handles and Claude subagent calls stay outstanding.
    """
    from session_state import atomic_text
    turn = turn_id(payload)
    if provider == "codex" and turn:
        kept = ("background:",)
    elif provider == "claude" and not payload.get("agent_id"):
        kept = ("background:", "agent:")
    elif provider == "agy":
        # A background command's PostToolUse arrives when it finishes, after this Stop.
        if payload.get("host_background_running"):
            return
        kept = ()
    else:
        return
    file = store.route(provider, session)
    if not file.exists():
        return
    with store.lock():
        row = store.read(file)
        # Codex awaits Stop hooks before starting another turn. A recorded turn
        # still fences foreign Stops; rows created mid-turn may lack one.
        if turn and row.get("turn") and row["turn"] != turn:
            return
        runtime = runtime_identity()
        if row.get("runtime") and runtime and row["runtime"] != runtime:
            return
        pending = store.tools(file)
        remaining = {key: value for key, value in pending.items() if key.startswith(kept)}
        if remaining != pending:
            atomic_text(file.with_suffix(".tools"), json.dumps(remaining))


def reconcile_tool_results(store, provider: str, session: str, payload: dict) -> None:
    """Retire only correlated terminal receipts, without granting authority.

PreTool records an attempted call, not proof that all other hooks allowed it.
Read host evidence outside the routing lock, then compare receipts again so a
concurrent reclaim/new generation cannot be modified by this reconciliation.
"""
    from session_state import SessionError, atomic_text
    from tool_results import terminal_error_keys
    if provider != "claude" or not payload.get("transcript_path"):
        return
    file = store.route(provider, session)
    if not file.exists():
        return
    try:
        with store.lock():
            snapshot = store.tools(file)
    except (SessionError, OSError):
        # Preserve the existing read-only diagnosis/explicit recovery routes.
        # Normal execution and yield still reject invalid receipt state.
        return
    keys = {key for key, generation in snapshot.items()
            if ":" not in key and isinstance(generation, str)}
    finished = terminal_error_keys(provider, session, payload["transcript_path"], keys)
    if not finished:
        return
    try:
        with store.lock():
            pending = store.tools(file)
            remaining = {key: generation for key, generation in pending.items()
                         if key not in finished or generation != snapshot.get(key)}
            if remaining != pending:
                atomic_text(file.with_suffix(".tools"), json.dumps(remaining))
    except (SessionError, OSError):
        return


def notified_offset(file: Path, path: str) -> int:
    """Transcript offset after the last notification that already retired agent receipts."""
    try:
        mark = json.loads(file.with_suffix(".notified").read_text())
    except (OSError, ValueError):
        return 0
    if not isinstance(mark, dict) or mark.get("transcript") != path or not isinstance(mark.get("offset"), int):
        return 0
    return mark["offset"]


def retire_notified_receipts(store, provider: str, session: str, path: str) -> None:
    """Retire receipts of background jobs and subagents with a terminal host notification.

    A stopped, killed or failed subagent never sends PostToolUse for its
    in-flight call. A resumed subagent notifies again under the same id, so
    only notifications after the recorded offset retire its receipts.
    """
    from session_state import SessionError, atomic_text
    from tool_results import finished_tasks
    file = store.route(provider, session)
    try:
        with store.lock():
            snapshot = store.tools(file)
    except (SessionError, OSError):
        return  # Keep receipts for the read-only diagnosis and explicit recovery routes.
    if not any(key.startswith(("background:", "agent:")) for key in snapshot):
        return
    notified = finished_tasks(provider, session, path)
    start = notified_offset(file, path)
    finished = {"background:" + hashlib.sha256(f"shell:{task}".encode()).hexdigest() for task in notified}
    agents = tuple(agent_prefix(task) for task, offset in notified.items() if offset >= start)
    try:
        with store.lock():
            pending = store.tools(file)
            remaining = {}
            for key, generation in pending.items():
                retired = key in finished or key.startswith(agents)
                if not retired or generation != snapshot.get(key):
                    remaining[key] = generation
            if remaining != pending:
                atomic_text(file.with_suffix(".tools"), json.dumps(remaining))
            if agents:
                end = max(notified.values()) + 1
                atomic_text(file.with_suffix(".notified"), json.dumps({"transcript": path, "offset": end}))
    except (SessionError, OSError):
        return


def reconcile_notifications(store, provider: str, session: str, payload: dict) -> None:
    """Apply Claude's host-queued task notifications, never their prompt text.

    A finished notice retires its background receipt. A lease kept for a
    notification-only prompt is confirmed by that prompt's host record, else suspended.
    """
    from session_state import SessionError, atomic_text
    from tool_results import host_notified
    if provider != "claude":
        return
    file = store.route(provider, session)
    if not file.exists():
        return
    path = payload.get("transcript_path", "")
    retire_notified_receipts(store, provider, session, path)
    try:
        with store.lock():
            row = store.read(file)
    except (SessionError, OSError):
        return  # Unreadable state is rejected by every route that reads it.
    if not row.get("notice"):
        return
    verified = all(host_notified(provider, session, path, notice) for notice in row["notice"].split(","))
    # A lease kept unverified must not survive a failed update: errors
    # propagate, and the lifecycle then blocks PreTool.
    with store.lock():
        current = store.read(file)
        if current.get("generation") != row.get("generation") or not current.get("notice"):
            return
        if verified and current["notice"] == row["notice"]:
            del current["notice"]
            atomic_text(file, "".join(f"{key}={value}\n" for key, value in current.items()))
        else:
            store.suspend(file, current, current.get("task") or current.get("associated", ""))


def begin_collection(store, provider: str, session: str, payload: dict, *, preview: bool = False) -> bool:
    """Read results of this session's existing job even across prompt routing.

    This cannot launch work, send stdin, read an unknown handle, or acquire a
    task. The receipt retains its original generation until PostTool drains it.
    """
    from session_state import atomic_text
    name = str(payload.get("tool_name") or payload.get("toolName") or "").rsplit(".", 1)[-1].lower()
    if name not in {"write_stdin", "read_bash", "taskoutput"}:
        return False
    args = classifier().payload_tool_input(payload)
    if not isinstance(args, dict) or args.get("chars"):
        return False
    handle = args.get({"write_stdin": "session_id", "read_bash": "shellId", "taskoutput": "task_id"}[name])
    key = tool_key(payload)
    if not handle or not key:
        return False
    family = "exec" if name == "write_stdin" else "shell"
    background = "background:" + hashlib.sha256(f"{family}:{handle}".encode()).hexdigest()
    file = store.route(provider, session)
    with store.lock(preview=preview):
        row = store.read(file)
        pending = store.tools(file)
        if not row.get("task") or background not in pending:
            return False
        store.exclusive(file, row["task"])
        if not preview:
            native = native_tools(file)
            if key.startswith("anonymous:"):
                pending.setdefault(key, []).append(pending[background])
            else:
                pending[key] = pending[background]
                if native.get(background) == pending[background]:
                    native[key] = pending[key]
            atomic_text(file.with_suffix(".tools"), json.dumps(pending))
            remember_native_tools(file, pending, native)
        return True


def begin_tool(store, provider: str, session: str, payload: dict, *, preview: bool = False) -> None:
    from session_state import SessionError, atomic_text
    module = classifier()
    poll = str(payload.get("tool_name") or payload.get("toolName") or "").rsplit(".", 1)[-1].lower() in {"write_stdin", "read_bash", "taskoutput"}
    args = module.payload_tool_input(payload)
    # Even a read is tracked while it runs in the background, so Stop knows that its notification will come.
    in_background = isinstance(args, dict) and any(args.get(flag) is True for flag in module.BACKGROUND_FLAGS)
    if (module.is_read_only_call(payload) and not poll and not in_background) or is_helper(payload):
        return
    file = store.route(provider, session)
    with store.lock(preview=preview):
        row = store.read(file)
        task = row.get("task") or row.get("associated")
        if not task or row.get("status") not in {"owned", "discussing", "creating"}:
            return
        command = module.shell_command_text(args)
        # Shell detachment has no completion event. Use the host's tracked async
        # tool instead; its returned handle remains outstanding until collected.
        if command and module.leaves_detached_job(command):
            raise SessionError("untracked shell detachment cannot safely yield execution; join parallel jobs with a "
                               "bare `wait` that always runs (`a & b & wait`), or use a native asynchronous tool "
                               "and collect its result")
        # A Codex subagent runs its own turns under the parent's session and lease.
        turn = turn_id(payload)
        if turn and row.get("turn") and turn != row["turn"] and not payload.get("agent_id"):
            raise SessionError("tool call belongs to an earlier turn than this session's current prompt, so it "
                               "cannot run under the current lease; bind, resolve and hook_explain cannot change "
                               "that. Issue the call again in the current turn.")
        if row["status"] == "discussing":
            if module.plan_op_class(payload, store.task_path(task)) != "record":
                return
            store.exclusive(file, task)
        store.require_fresh(row, task)
        if preview:
            return
        if not row.get("task"):
            row.update(task=task, runtime=runtime_identity())
            atomic_text(file, "".join(f"{key}={value}\n" for key, value in row.items()))
        key = tool_key(payload)
        if key:
            pending = store.tools(file)
            from tool_recovery import remember_attempt
            remember_attempt(file, pending, key, row.get("generation", "legacy"), command)
            if key.startswith("anonymous:"):
                pending.setdefault(key, []).append(row.get("generation", "legacy"))
            else:
                pending[key] = row.get("generation", "legacy")
            atomic_text(file.with_suffix(".tools"), json.dumps(pending))
            native = native_tools(file)
            native.pop(key, None)
            if native_tool(payload) and isinstance(pending[key], str):
                native[key] = pending[key]
            remember_native_tools(file, pending, native)


def end_tool(store, provider: str, session: str, payload: dict) -> bool:
    from session_state import atomic_text
    file = store.route(provider, session)
    if not file.exists():
        return True
    with store.lock():
        row = store.read(file)
        task = row.get("task") or row.get("associated")
        pending = store.tools(file)
        native = native_tools(file)
        key = tool_key(payload)
        if key.startswith("agent:") and key not in pending:
            key = "agent:" + key.rsplit(":", 1)[1]  # Recorded before receipts named their agent.
        generation = pending.get(key)
        if isinstance(generation, list):
            generation = generation.pop(0)
            if not pending[key]:
                pending.pop(key)
        else:
            pending.pop(key, None)
        background, running = background_result(payload)
        if background:
            if running and generation is not None:
                pending[background] = generation
                if native.get(key) == generation:
                    native[background] = generation
            elif not running and generation is not None and pending.get(background) == generation:
                pending.pop(background, None)
        agent = launched_agent(payload)
        if agent and generation is not None:
            # Held until the host notifies that this subagent stopped.
            pending[agent_prefix(agent) + "running"] = generation
        if generation is not None or background:
            atomic_text(file.with_suffix(".tools"), json.dumps(pending))
            remember_native_tools(file, pending, native)
        if generation == row.get("generation", "legacy") and task:
            if resolve_plan_file(store.task_path(task, exists=False)).is_file():
                store.remember_read(file, task)
        return generation is None or generation == row.get("generation", "legacy")

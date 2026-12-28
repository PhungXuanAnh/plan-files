"""Execution leases end independently of persistent plan progress and association."""
import io
import json
import os
import shlex
from contextlib import redirect_stdout
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/plan-files/scripts"
sys.path.insert(0, str(SCRIPTS))
from session_state import SessionStore, SessionError, plan_transaction
from session_runtime import begin_tool, end_tool, host_identity, process_identity


class TurnLifecycle(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="turn-lifecycle-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.directory = self.root / "tmp/plan-files/task-a"
        self.directory.mkdir(parents=True)
        self.store = SessionStore(self.root)
        self.plan = self.directory / "plan.md"
        self.plan.write_text("""# Lifecycle
## Goal
Verify transferable task execution.
## Task Identity
- Deliverable: lifecycle fixture
- Anchors: task-a
- Non-goals: production changes
## Current Phase
Phase 1
## Active Item
P1.1
## Workflow Profile
**Profile:** C
## Resume Checkpoint
- **Next action:** Complete P1.1: verify the artifact
- **Blocker:** none
## Phases
### Phase 1: Work
- [ ] [P1.1] Artifact verified.
  - Evidence: pending
- **Status:** in_progress
## Verification
- Check the artifact.
""")
        (self.directory / "decisions.md").write_text("## Active Decisions\n- None.\n")
        (self.directory / "findings.md").write_text("## Current Summary\n- Artifact needs verification.\n")
        (self.root / ".plan-files").touch()

    def row(self, provider, session):
        return self.store.read(self.store.route(provider, session))

    def hook(self, provider, session, name, directory=None, **extra):
        adapter = ROOT / (".github/hooks/scripts" if provider == "copilot" else f".{provider}/hooks/plan-files/scripts")
        payload = {"session_id": session, "sessionId": session, "reason": "end_turn", **extra}
        if provider == "copilot" and name == "user-prompt-submit.sh":
            name = "user-prompt-transformed.py"
            payload["transformedPrompt"] = payload.get("prompt", "")
        env = {**os.environ, "PWF_PROJECT_ROOT": str(self.root), "PWF_SESSION_ADAPTER": provider,
               "PWF_SESSION_ID": session, "GROK_SESSION_ID": session, "CLAUDE_PROJECT_DIR": ""}
        env.pop("PLANNING_DISABLED", None)
        result = subprocess.run([sys.executable if name.endswith(".py") else "bash", str(adapter / name)], cwd=directory or self.root, env=env,
                                input=json.dumps(payload), text=True, capture_output=True, check=True)
        output = json.loads(result.stdout)
        return output.get("hookSpecificOutput", output)

    def pause(self):
        self.plan.write_text(self.plan.read_text().replace("## Active Item\nP1.1", "## Active Item\n")
                             .replace("Status:** in_progress", "Status:** deferred (user postponed)"))

    def test_stop_yield_reacquisition_and_stale_events(self):
        for provider in ("codex", "claude", "copilot", "grok"):
            with self.subTest(provider=provider):
                initial = self.plan.read_text()
                self.hook(provider, "a", "user-prompt-submit.sh", prompt=f"Continue {self.plan}.", turn_id="current")
                self.assertEqual(self.row(provider, "a")["candidate"], "task-a")
                self.store.bind(provider, "a", "task-a")
                self.assertEqual(self.hook(provider, "a", "agent-stop.sh", turn_id="previous"), {})
                self.assertEqual(self.row(provider, "a")["status"], "owned")
                self.assertEqual(self.hook(provider, "a", "agent-stop.sh")["decision"], "block")
                self.pause()
                preserved = self.plan.read_bytes()
                self.assertEqual(self.hook(provider, "a", "agent-stop.sh"), {})
                self.assertEqual(self.plan.read_bytes(), preserved)
                self.assertEqual(self.row(provider, "a")["status"], "idle")
                self.assertEqual(self.store.owners("task-a"), [])
                old_generation = self.row(provider, "a")["generation"]
                self.store.bind(provider, "b", "task-a")
                self.assertEqual(self.store.pending(provider, "a"), "task-a")
                with self.assertRaises(SessionError):
                    self.store.bind(provider, "a", "task-a")
                self.store.transition(provider, "b", "handoff", "task-a")
                bound = self.store.bind(provider, "a", "task-a")
                self.assertIn("deferred", bound)
                self.assertIn("SETTLED PLAN REOPEN REQUIRED", bound)
                current = self.row(provider, "a")
                self.store.yield_turn(provider, "a", old_generation, ending=True)
                self.assertEqual(self.row(provider, "a"), current)
                self.store.yield_turn(provider, "a", current["generation"], ending=True)
                self.assertEqual(self.store.owners("task-a"), [])
                self.plan.write_text(initial)

    def test_stop_without_progress_ends_the_turn_after_five_repeats(self):
        broken = self.plan.read_text().replace("- **Status:**", "  - **Status:**")
        for provider, plan in (("claude", self.plan.read_text()), ("copilot", broken)):
            with self.subTest(provider=provider):
                self.plan.write_text(plan)
                self.store.pending(provider, "a", "task-a")
                self.store.bind(provider, "a", "task-a")
                blocked = [self.hook(provider, "a", "agent-stop.sh") for _ in range(5)]
                self.assertEqual({stop.get("decision") for stop in blocked}, {"block"})
                self.assertEqual([("LAST ATTEMPT" in stop["reason"]) for stop in blocked], [False] * 4 + [True])
                self.assertEqual(self.hook(provider, "a", "agent-stop.sh"), {})
                self.assertEqual(self.plan.read_text(), plan)
                self.assertEqual(self.row(provider, "a")["status"], "idle")
                self.assertEqual(self.store.pending(provider, "a"), "task-a")

    def test_hook_failures_stop_only_sessions_that_hold_a_plan(self):
        write = {"tool_name": "Bash", "tool_use_id": "w", "tool_input": {"command": "python3 build.py"}}
        self.store.bind("claude", "writer", "task-a")
        self.store.pending("claude", "reader")
        self.store.sessions.joinpath(".routing.lock").unlink()
        self.store.sessions.joinpath(".routing.lock").mkdir()  # No hook can take the lock any more.
        self.assertEqual(self.hook("claude", "reader", "pre-tool-use.sh", **write), {})
        blocked = self.hook("claude", "writer", "pre-tool-use.sh", **write)
        self.assertEqual(blocked["decision"], "block")
        read = {**write, "tool_input": {"command": "git status"}}
        self.assertEqual(self.hook("claude", "writer", "pre-tool-use.sh", **read), {})

        import hook_lifecycle
        from hook_runtime import log_dir
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        bind_tool = str(ROOT / ".claude/hooks/plan-files/scripts/bind-session.sh")
        # The second error is raised by a script the policy runs.
        for failing, error in (("hook_lifecycle.run_policy", KeyError), ("session_state.main", RuntimeError)):
            with patch(failing, side_effect=error("private input")):
                self.assertEqual(json.loads(hook_lifecycle.lifecycle("pre", "claude", [bind_tool, "Claude"], "{}")), {})
        log = (log_dir() / "hook-failures.log").read_text()
        self.assertIn("event=pre provider=claude error=IsADirectoryError at=session_state.py", log)
        self.assertIn("error=KeyError", log)
        self.assertIn("error=RuntimeError", log)
        self.assertNotIn("private input", log)

    def test_task_without_a_plan_file_leaves_nothing_behind(self):
        from machine_state import hook_log_dir
        for provider in ("codex", "claude", "copilot", "grok"):
            with self.subTest(provider=provider):
                findings = self.store.plans / f"new-{provider}/findings.md"
                write = {"tool_name": "Write", "tool_use_id": "first", "tool_input": {"file_path": str(findings), "content": "x"}}
                self.hook(provider, "a", "pre-tool-use.sh", **write)
                findings.parent.mkdir()
                findings.write_text("x")
                self.hook(provider, "a", "post-tool-use.sh", **write)
                self.assertEqual(self.row(provider, "a")["status"], "creating")
                self.assertEqual(self.hook(provider, "a", "agent-stop.sh"), {})
                self.assertEqual(self.store.pending(provider, "a"), "")
        self.assertFalse((hook_log_dir(self.root) / "hook-failures.log").exists())
        self.store.claim("codex", "b", "other", creating=True)
        self.store.transition("codex", "b", "release", "other")
        self.assertEqual(self.store.owners("other"), [])

    def test_disabled_project_ignores_prompts_from_a_subfolder(self):
        nested = self.root / "src"
        nested.mkdir()
        skip = self.root / ".plan-files-skip"
        for provider in ("codex", "claude", "copilot", "grok"):
            with self.subTest(provider=provider):
                self.store.bind(provider, "a", "task-a")
                skip.touch()
                self.hook(provider, "a", "user-prompt-submit.sh", directory=nested, prompt="go on")
                self.assertEqual(self.row(provider, "a")["status"], "owned")
                skip.unlink()
                self.store.transition(provider, "a", "handoff", "task-a")

    def test_concurrent_discussion_freshness_and_inflight_writes(self):
        for provider in ("codex", "claude", "copilot", "grok"):
            with self.subTest(provider=provider):
                writer, reader = provider + "-writer", provider + "-reader"
                self.store.bind(provider, writer, "task-a")
                self.store.pending(provider, reader, "task-a")
                self.store.transition(provider, reader, "discuss", "task-a")
                self.assertEqual(self.store.resolve(provider, reader), str(self.directory))
                payload = {"tool_name": "Write", "tool_use_id": "write-1",
                           "tool_input": {"file_path": str(self.directory / "findings.md"), "content": "new"}}
                if provider == "claude":
                    payload["agent_id"] = "helper"  # Only a subagent call can still run at Claude's Stop.
                with self.assertRaises(SessionError):
                    begin_tool(self.store, provider, reader, payload)
                self.store.transition(provider, writer, "handoff", "task-a")
                begin_tool(self.store, provider, reader, payload)
                stop = self.hook(provider, reader, "agent-stop.sh")
                if provider == "claude":
                    # Claude notifies when its subagent stops, so Stop waits without yielding.
                    self.assertEqual(stop, {})
                    self.assertTrue(self.store.owners("task-a"))
                else:
                    self.assertEqual(stop["decision"], "block")
                end_tool(self.store, provider, reader, payload)
                self.assertEqual(self.hook(provider, reader, "agent-stop.sh"), {})
                with patch.dict(os.environ, {"PWF_PROJECT_ROOT": str(self.root), "PWF_SESSION_ADAPTER": provider, "PWF_SESSION_ID": reader}):
                    with self.assertRaises(SessionError):
                        with plan_transaction(self.plan):
                            self.fail("yielded authority allowed a write")
                self.store.bind(provider, reader, "task-a")
                findings = self.directory / "findings.md"
                findings.write_text(findings.read_text() + "Updated by another writer.\n")
                with self.assertRaisesRegex(SessionError, "changed since"):
                    begin_tool(self.store, provider, reader, payload)
                with self.store.lock():
                    self.store.remember_read(self.store.route(provider, reader), "task-a")
                begin_tool(self.store, provider, reader, payload)
                end_tool(self.store, provider, reader, payload)
                self.store.transition(provider, reader, "handoff", "task-a")

    def test_session_end_and_verified_dead_runtime_recovery(self):
        for provider in ("codex", "claude", "copilot", "grok"):
            with self.subTest(provider=provider):
                self.store.bind(provider, "closing", "task-a")
                before = self.plan.read_bytes()
                event = "agent-stop.sh" if provider == "grok" else "session-end.sh"
                if provider != "grok":
                    self.hook(provider, "closing", event, timestamp="2000-01-01T00:00:00Z")
                    self.assertTrue(self.store.owners("task-a"), "old SessionEnd released new authority")
                self.assertEqual(self.hook(provider, "closing", event, reason="shutdown"), {})
                self.assertEqual(self.store.owners("task-a"), [])
                self.assertEqual(self.plan.read_bytes(), before)
                self.assertEqual(self.store.pending(provider, "closing"), "task-a")
        machine, boot = host_identity()
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(lambda: child.poll() is None and child.kill())
        start, _ = process_identity(child.pid)
        self.store.bind("codex", "crashed", "task-a")
        file = self.store.route("codex", "crashed")
        with self.store.lock():
            self.store.write(file, "owned", task="task-a", runtime=f"{machine}:{boot}:{child.pid}:{start}")
        with self.assertRaises(SessionError):
            self.store.bind("claude", "receiver", "task-a")
        child.terminate(); child.wait()
        self.store.bind("claude", "receiver", "task-a")
        self.assertEqual(self.store.owners("task-a"), [self.store.route("claude", "receiver")])

    def test_anonymous_failures_legacy_age_and_orphan_reclaim(self):
        self.store.bind("copilot", "writer", "task-a")
        payload = {"tool_name": "Write", "timestamp": "2026-10-10T00:00:00Z",
                   "tool_input": {"file_path": str(self.directory / "findings.md"), "content": "record"}}
        for _ in range(2):
            begin_tool(self.store, "copilot", "writer", payload)
        self.pause()
        end_tool(self.store, "copilot", "writer", payload)
        self.assertEqual(self.hook("copilot", "writer", "agent-stop.sh")["decision"], "block")
        self.hook("copilot", "writer", "post-tool-use.sh", **payload, hook_event_name="PostToolUseFailure")
        self.assertEqual(self.hook("copilot", "writer", "agent-stop.sh"), {})
        self.store.bind("codex", "legacy", "task-a")
        legacy = self.store.route("codex", "legacy")
        legacy.write_text("schema=2\nstatus=owned\ntask=task-a\ngeneration=" + "a" * 32 + "\n")
        os.utime(legacy, (0, 0))
        with self.assertRaises(SessionError):
            self.store.bind("claude", "receiver", "task-a")
        self.store.reclaim("claude", "receiver", "task-a", "user confirmed writers stopped")
        payload.update(tool_use_id="orphan")
        begin_tool(self.store, "claude", "receiver", payload)
        generation = self.row("claude", "receiver")["generation"]
        self.store.reclaim("claude", "receiver", "task-a", "user confirmed orphan tool stopped")
        self.assertFalse(self.store.busy(self.store.route("claude", "receiver")))
        self.store.yield_turn("claude", "receiver", generation, ending=True)
        self.assertEqual(self.row("claude", "receiver")["status"], "owned")
        payload.update(tool_use_id="denied")
        begin_tool(self.store, "claude", "receiver", payload)
        self.assertEqual(self.hook("claude", "receiver", "post-tool-use.sh", **payload,
                                   hook_event_name="PermissionDenied"), {})
        self.assertFalse(self.store.busy(self.store.route("claude", "receiver")))

    def test_native_exit_drains_abandoned_receipts_before_releasing_execution(self):
        from hook_lifecycle import main
        from session_runtime import turn_id

        for provider, tool, reason in (("codex", "exec_command", "other"), ("claude", "Bash", "prompt_input_exit")):
            with self.subTest(provider=provider), patch("session_runtime.runtime_identity", return_value="native-runtime"):
                self.store.pending(provider, "writer", "task-a", turn=turn_id({"turn_id": "current"}))
                self.store.bind(provider, "writer", "task-a")
                file = self.store.route(provider, "writer")
                launch = {"tool_name": tool, "tool_use_id": "launch", "tool_input": {"command": "make test"}}
                begin_tool(self.store, provider, "writer", launch)
                end_tool(self.store, provider, "writer", {**launch, "tool_response": {
                    "backgroundTaskId" if provider == "claude" else "session_id": "job"}})
                begin_tool(self.store, provider, "writer", {**launch, "tool_use_id": "missing-result"})
                begin_tool(self.store, provider, "writer", {"tool_name": "Write", "tool_use_id": "write",
                                                           "tool_input": {"file_path": str(self.root / "output")}})
                self.assertEqual(len(self.store.tools(file)), 3)
                with self.assertRaises(SessionError):
                    self.store.bind("copilot", "receiver", "task-a")
                before = self.plan.read_bytes()
                row = self.row(provider, "writer")
                # Stale closes and another runtime must not drain any receipt.
                for fence in ({"observed": 0}, {"turn": "old"}, {"runtime": "other-runtime"}):
                    options = {"ending": True, "native_tools_stopped": True, "runtime": "native-runtime", **fence}
                    self.store.yield_turn(provider, "writer", row["generation"], **options)
                    self.assertEqual(len(self.store.tools(file)), 3)
                self.store.yield_turn(provider, "writer", "old-generation", ending=True,
                                      runtime="native-runtime", native_tools_stopped=True)
                self.assertEqual(len(self.store.tools(file)), 3)

                payload = {"session_id": "writer", "hook_event_name": "SessionEnd", "reason": reason}
                args = ["hook_lifecycle.py", "end", provider, "--native-tools-stopped-on", reason]
                # Claude may exit after cwd drift; the workspace marker still resolves its plan.
                nested = self.root / "subfolder"
                nested.mkdir(exist_ok=True)
                env = {"PWF_PROJECT_ROOT": str(nested), "CLAUDE_PROJECT_DIR": str(self.root), "PLANNING_DISABLED": "0"}
                with patch.dict(os.environ, env), \
                        patch.object(sys, "argv", args), patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
                        redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(main(), 0)
                self.assertEqual(json.loads(output.getvalue()), {})
                self.assertFalse(self.store.busy(file))
                self.assertEqual(self.row(provider, "writer")["status"], "idle")
                self.assertEqual(self.plan.read_bytes(), before)
                self.store.bind("copilot", "receiver", "task-a")
                self.store.transition("copilot", "receiver", "handoff", "task-a")

    def test_exit_preserves_unknown_tools_and_nonterminal_session_events(self):
        from hook_lifecycle import main
        with patch("session_runtime.runtime_identity", return_value="native-runtime"):
            self.store.bind("claude", "writer", "task-a")
            file = self.store.route("claude", "writer")
            for call, tool in (("shell", "Bash"), ("remote", "mcp__server__Write")):
                begin_tool(self.store, "claude", "writer", {"tool_name": tool, "tool_use_id": call,
                                                           "tool_input": {"command": "run work"}})
            # A legacy receipt has no native lifetime evidence.
            pending = self.store.tools(file)
            pending["legacy"] = self.row("claude", "writer")["generation"]
            file.with_suffix(".tools").write_text(json.dumps(pending))
            for reason in ("clear", "resume", "unknown"):
                args = ["hook_lifecycle.py", "end", "claude", "--native-tools-stopped-on", "prompt_input_exit,logout,other"]
                payload = {"session_id": "writer", "hook_event_name": "SessionEnd", "reason": reason,
                           "native_tools_stopped": True}  # An input field cannot grant a capability.
                env = {"PWF_PROJECT_ROOT": str(self.root), "CLAUDE_PROJECT_DIR": "", "PLANNING_DISABLED": "0"}
                with patch.dict(os.environ, env), \
                        patch.object(sys, "argv", args), patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
                        redirect_stdout(io.StringIO()):
                    with self.assertRaisesRegex(SessionError, "unfinished tools"):
                        main()
                self.assertEqual(self.store.tools(file), pending)
            row = self.row("claude", "writer")
            native_file = file.with_suffix(".native-tools")
            saved_native = native_file.read_text()
            for invalid in ("{}", "{broken", json.dumps({key: "old-generation" for key in pending})):
                native_file.write_text(invalid)
                with self.assertRaisesRegex(SessionError, "unfinished tools"):
                    self.store.yield_turn("claude", "writer", row["generation"], ending=True,
                                          runtime="native-runtime", native_tools_stopped=True)
                self.assertEqual(self.store.tools(file), pending)
            native_file.write_text(saved_native)
            with self.assertRaisesRegex(SessionError, "unfinished tools"):
                self.store.yield_turn("claude", "writer", row["generation"], ending=True,
                                      runtime="native-runtime", native_tools_stopped=True)
            self.assertEqual(len(self.store.tools(file)), 2)
            self.assertEqual(self.row("claude", "writer")["status"], "owned")

    def test_native_background_results_hold_authority_until_collected(self):
        self.store.bind("codex", "writer", "task-a")
        file = self.store.route("codex", "writer")
        command = {"tool_name": "exec_command", "tool_use_id": "launch",
                   "tool_input": {"cmd": "python3 build.py"}}
        poll = {"tool_name": "write_stdin", "tool_use_id": "poll", "tool_input": {"session_id": 42}}
        # The program prints a finished status itself while the host still reports it as running.
        for running, finished in (
                ({"session_id": 42, "output": "building; Exit code: 0"}, {"exit_code": 0, "output": "built"}),
                ("Process running with session ID 42\nOutput:\nstep 1 Exit code: 0\n",
                 "Process exited with code 0\nOutput:\nbuilt\n")):
            begin_tool(self.store, "codex", "writer", command)
            end_tool(self.store, "codex", "writer", {**command, "tool_response": running})
            self.assertTrue(self.store.busy(file))
            with self.assertRaises(SessionError):
                self.store.transition("codex", "writer", "handoff", "task-a")
            begin_tool(self.store, "codex", "writer", poll)
            end_tool(self.store, "codex", "writer", {**poll, "tool_response": finished})
            self.assertFalse(self.store.busy(file))

        with self.assertRaisesRegex(SessionError, "untracked shell detachment"):
            begin_tool(self.store, "codex", "writer", {**command, "tool_input": {"cmd": "python3 build.py &"}})
        command.update(tool_name="Bash", tool_use_id="claude-launch")
        begin_tool(self.store, "codex", "writer", command)
        end_tool(self.store, "codex", "writer", {**command, "tool_response": {"backgroundTaskId": "background-job"}})
        self.assertTrue(self.store.busy(file))
        poll = {"tool_name": "TaskOutput", "tool_use_id": "claude-poll", "tool_input": {"task_id": "background-job"}}
        begin_tool(self.store, "codex", "writer", poll)
        end_tool(self.store, "codex", "writer", {**poll, "tool_response": {"task": {"status": "completed", "exitCode": 0}}})
        self.assertFalse(self.store.busy(file))

        # Modern Claude sends automatic completion prompts instead of TaskOutput.
        self.store.transition("codex", "writer", "handoff", "task-a")
        self.store.bind("claude", "writer", "task-a")

        file = self.store.route("claude", "writer")
        begin_tool(self.store, "claude", "writer", command)
        end_tool(self.store, "claude", "writer", {**command, "tool_response": {"backgroundTaskId": "job"}})
        self.store.pending("claude", "writer", "task-a")
        # The session's own job continues under its next bind and still blocks handoff.
        self.store.bind("claude", "writer", "task-a")
        with self.assertRaisesRegex(SessionError, "unfinished"):
            self.store.transition("claude", "writer", "handoff", "task-a")
        for registry in (None, [{"id": "job", "type": "shell", "status": "running"}]):
            self.assertEqual(self.hook("claude", "writer", "agent-stop.sh", background_tasks=registry), {})
            self.assertTrue(self.store.busy(file))
        self.hook("claude", "writer", "agent-stop.sh", background_tasks=[])
        self.assertFalse(self.store.busy(file))

        # A new user prompt must not block collection of an already-running job.
        self.store.transition("claude", "writer", "handoff", "task-a")
        self.store.bind("copilot", "writer", "task-a")
        file = self.store.route("copilot", "writer")
        command.update(tool_name="Bash", tool_use_id="copilot-launch")
        begin_tool(self.store, "copilot", "writer", command)
        end_tool(self.store, "copilot", "writer", {**command, "tool_response": {"shellId": "job"}})
        self.store.pending("copilot", "writer", "task-a")
        poll = {"tool_name": "read_bash", "tool_use_id": "collect", "tool_input": {"shellId": "job"}}
        unknown = {**poll, "tool_input": {"shellId": "unknown"}}
        self.assertEqual(self.hook("copilot", "writer", "pre-tool-use.sh", **unknown).get("decision"), "block")
        stdin = {**poll, "tool_input": {"shellId": "job", "chars": "run work"}}
        self.assertEqual(self.hook("copilot", "writer", "pre-tool-use.sh", **stdin).get("decision"), "block")
        self.assertNotEqual(self.hook("copilot", "writer", "pre-tool-use.sh", **poll).get("decision"), "block")
        self.hook("copilot", "writer", "post-tool-use.sh", **poll, tool_response={"exitCode": 0})
        self.assertFalse(self.store.busy(file))
        self.assertEqual(self.row("copilot", "writer")["status"], "pending")
        self.store.bind("copilot", "writer", "task-a")

    def test_codex_stop_retires_calls_that_failed_without_post_tool_use(self):
        # Codex has no failure event: a failed apply_patch emits PreToolUse only,
        # and its nested exec-* id never reaches the rollout transcript.
        self.pause()
        self.hook("codex", "writer", "user-prompt-submit.sh", prompt=f"Continue {self.plan}.", turn_id="t1")
        self.store.bind("codex", "writer", "task-a")
        file = self.store.route("codex", "writer")
        failed = {"tool_name": "apply_patch", "tool_use_id": "exec-failed", "turn_id": "t1",
                  "tool_input": {"command": "*** Begin Patch\n*** Update File: notes.md\n@@\n-old\n+new\n*** End Patch"}}
        launch = {"tool_name": "exec_command", "tool_use_id": "exec-launch", "turn_id": "t1",
                  "tool_input": {"cmd": "python3 build.py"}}
        begin_tool(self.store, "codex", "writer", failed)
        begin_tool(self.store, "codex", "writer", launch)
        end_tool(self.store, "codex", "writer", {**launch, "tool_response": {"session_id": 7, "output": "building"}})
        # Only the current turn's Stop proves its synchronous calls ended;
        # the native background job keeps the reservation until collected.
        self.hook("codex", "writer", "agent-stop.sh", turn_id="t0")
        self.assertEqual(len(self.store.tools(file)), 2)
        self.assertEqual(self.hook("codex", "writer", "agent-stop.sh", turn_id="t1")["decision"], "block")
        self.assertEqual([key.split(":")[0] for key in self.store.tools(file)], ["background"])
        poll = {"tool_name": "write_stdin", "tool_use_id": "exec-poll", "turn_id": "t1", "tool_input": {"session_id": 7}}
        begin_tool(self.store, "codex", "writer", poll)
        end_tool(self.store, "codex", "writer", {**poll, "tool_response": {"exit_code": 0, "output": "built"}})
        self.hook("codex", "writer", "user-prompt-submit.sh", prompt=f"Continue {self.plan}.", turn_id="t2")
        self.assertIn("discussion only", self.store.transition("codex", "writer", "discuss", "task-a"))

    def test_codex_plan_created_mid_turn_still_retires_failed_calls_at_stop(self):
        # No UserPromptSubmit row exists when a turn creates the workspace's first
        # plan; the reservation records the creating call's turn instead.
        from session_runtime import turn_id
        self.pause()
        self.store.claim("codex", "legacy", "task-a")  # rows written before turns were recorded
        file = self.store.route("codex", "legacy")
        begin_tool(self.store, "codex", "legacy", {"tool_name": "apply_patch", "tool_use_id": "exec-failed",
                                                    "tool_input": {"command": "*** Begin Patch\n*** End Patch"}})
        self.hook("codex", "legacy", "agent-stop.sh", turn_id="t1")
        self.assertFalse(self.store.busy(file))
        self.assertEqual(self.row("codex", "legacy")["status"], "idle")
        self.store.claim("codex", "creator", "task-a", turn=turn_id({"turn_id": "t2"}))
        self.assertEqual(self.row("codex", "creator")["turn"], turn_id({"turn_id": "t2"}))

    def test_codex_subagent_turns_run_under_the_parent_lease(self):
        # A Codex subagent thread reports the parent's session_id with its own
        # turn_id and agent_id, including on the UserPromptSubmit of its task.
        self.hook("codex", "parent", "user-prompt-submit.sh", prompt=f"Continue {self.plan}.", turn_id="t1")
        self.store.bind("codex", "parent", "task-a")
        self.store.route("codex", "parent").with_suffix(".skill-loaded").touch()
        child = {"agent_id": "child", "turn_id": "s1"}
        self.assertEqual(self.hook("codex", "parent", "user-prompt-submit.sh", prompt="Run the check.", **child), {})
        self.assertEqual(self.row("codex", "parent")["status"], "owned")
        call = {"tool_name": "Bash", "tool_input": {"command": "touch child-output"}}
        self.assertEqual(self.hook("codex", "parent", "pre-tool-use.sh", tool_use_id="c1", **call, **child), {})
        self.assertEqual(self.hook("codex", "parent", "pre-tool-use.sh", tool_use_id="p1", turn_id="t1", **call), {})
        stale = self.hook("codex", "parent", "pre-tool-use.sh", tool_use_id="p0", turn_id="t0", **call)
        self.assertIn("earlier turn", stale["reason"])

    def test_grok_failure_and_denial_events_retire_their_receipts(self):
        # Grok runs PreToolUse before permission checks; dispatch/MCP failures and
        # denials then arrive only as these events, correlated by toolUseId.
        self.pause()
        self.store.bind("grok", "writer", "task-a")
        file = self.store.route("grok", "writer")
        for call, event in (("denied", "PermissionDenied"), ("failed", "PostToolUseFailure")):
            payload = {"toolName": "run_terminal_command", "toolUseId": call, "toolInput": {"command": "touch out"}}
            begin_tool(self.store, "grok", "writer", payload)
            self.assertTrue(self.store.busy(file))
            self.hook("grok", "writer", "post-tool-use.sh", **payload, hook_event_name=event,
                      hookEventName=event, error="tool failed")
            self.assertFalse(self.store.busy(file))
        self.assertEqual(self.hook("grok", "writer", "agent-stop.sh"), {})

    def test_claude_rejected_calls_reconcile_before_bind_without_clearing_live_work(self):
        import hashlib
        self.store.bind("claude", "writer", "task-a")
        file = self.store.route("claude", "writer")
        payload = {"tool_name": "Bash", "tool_use_id": "denied-by-sibling-hook",
                   "tool_input": {"command": "touch must-not-exist"}}
        begin_tool(self.store, "claude", "writer", payload)
        begin_tool(self.store, "claude", "writer", {**payload, "tool_use_id": "still-running"})
        transcript = self.root / "host.jsonl"
        def result(call, **extra):
            return {"type": "user", "sessionId": "writer", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": call, "is_error": True,
                 "content": "PreToolUse:Bash hook error: denied by another hook"}]}, **extra}
        # Wrong sessions, quoted JSON, incomplete records, and successful/background
        # responses cannot prove that the in-flight call was rejected.
        rejected = result(payload["tool_use_id"])
        background = result("still-running")
        background["message"]["content"][0].update(is_error=False, content="Background task ID: live-job")
        transcript.write_text(json.dumps(result("still-running", sessionId="someone-else")) + "\n" +
                              json.dumps(result("still-running", isSidechain=True)) + "\n" +
                              json.dumps(background) + "\n" +
                              json.dumps({"type": "user", "sessionId": "writer", "message": {
                                  "role": "user", "content": json.dumps(result("still-running"))}}) + "\n" +
                              json.dumps(rejected))
        self.store.pending("claude", "writer", "task-a")
        hook_args = {"transcript_path": str(transcript), "tool_name": "Bash", "tool_use_id": "bind",
                     "tool_input": {"command": f"PWF_PROJECT_ROOT={self.root} bash {ROOT}/.claude/hooks/plan-files/scripts/bind-session.sh bind task-a"}}
        self.hook("claude", "writer", "pre-tool-use.sh", **hook_args)
        self.assertEqual(len(self.store.tools(file)), 2)
        with transcript.open("a") as stream:
            stream.write("\n")
        self.hook("claude", "writer", "pre-tool-use.sh", **hook_args)
        self.assertEqual(set(self.store.tools(file)), {hashlib.sha256(b"still-running").hexdigest()})
        # The live call continues under this session's next bind and still blocks handoff.
        self.store.bind("claude", "writer", "task-a")
        with self.assertRaisesRegex(SessionError, "unfinished"):
            self.store.transition("claude", "writer", "handoff", "task-a")
        end_tool(self.store, "claude", "writer", {**payload, "tool_use_id": "still-running"})
        self.assertEqual(self.row("claude", "writer")["status"], "owned")

        # Main-thread Stop follows every synchronous result, so it retires a call the
        # host dropped without any record; subagent calls and background jobs stay.
        subagent = {**payload, "tool_use_id": "subagent-call", "agent_id": "helper"}
        begin_tool(self.store, "claude", "writer", {**payload, "tool_use_id": "dropped"})
        begin_tool(self.store, "claude", "writer", subagent)
        begin_tool(self.store, "claude", "writer", {**payload, "tool_use_id": "launched"})
        end_tool(self.store, "claude", "writer", {**payload, "tool_use_id": "launched",
                                                 "tool_response": {"backgroundTaskId": "live-job"}})
        self.pause()
        self.hook("claude", "writer", "agent-stop.sh", transcript_path=str(self.root / "missing.jsonl"), agent_id="helper")
        self.assertEqual(len(self.store.tools(file)), 3)
        self.hook("claude", "writer", "agent-stop.sh", transcript_path=str(self.root / "missing.jsonl"))
        self.assertEqual(sorted(key.split(":")[0] for key in self.store.tools(file)), ["agent", "background"])
        end_tool(self.store, "claude", "writer", subagent)
        self.assertEqual(len(self.store.tools(file)), 1)
        self.assertTrue(self.store.owners("task-a"))
        self.assertEqual(self.hook("claude", "writer", "agent-stop.sh", transcript_path=str(transcript),
                                  background_tasks=[]), {})
        self.assertFalse(self.store.owners("task-a"))

    def test_claude_task_notifications_keep_the_lease_only_with_host_provenance(self):
        self.store.bind("claude", "writer", "task-a")
        file = self.store.route("claude", "writer")
        transcript = self.root / "host.jsonl"
        transcript.write_text("")
        def notification(job):
            return (f"<task-notification>\n<task-id>{job}</task-id>\n<tool-use-id>launch-{job}</tool-use-id>\n"
                    f"<status>completed</status>\n</task-notification>")
        def append(record):
            with transcript.open("a") as stream:
                stream.write(json.dumps({"sessionId": "writer", **record}) + "\n")
        def submit(job):
            # The host logs a notification's enqueue before UserPromptSubmit and its delivery after.
            append({"type": "queue-operation", "operation": "enqueue", "content": notification(job)})
            return self.hook("claude", "writer", "user-prompt-submit.sh", prompt=notification(job),
                             transcript_path=str(transcript))
        def delivered(job, mode):
            append({"type": "attachment", "attachment": {"type": "queued_command", "commandMode": mode,
                                                         "prompt": notification(job)}})
        read = {"tool_name": "Read", "tool_use_id": "read", "tool_input": {"file_path": str(self.plan)}}

        # Without host evidence the kept lease is suspended like any new prompt,
        # even when receipts are unreadable.
        self.assertEqual(submit("done"), {})
        file.with_suffix(".tools").write_text("{broken")
        self.assertEqual(self.hook("claude", "writer", "pre-tool-use.sh", **read).get("decision"), "block")
        self.assertEqual(self.row("claude", "writer")["status"], "pending")
        file.with_suffix(".tools").write_text("{}")
        self.store.bind("claude", "writer", "task-a")
        for job in ("done", "live"):
            launch = {"tool_name": "Bash", "tool_use_id": f"launch-{job}", "tool_input": {"command": "make test"}}
            begin_tool(self.store, "claude", "writer", launch)
            end_tool(self.store, "claude", "writer", {**launch, "tool_response": {"backgroundTaskId": job}})
        read["transcript_path"] = str(transcript)

        # (a) A completion absorbed mid-turn keeps the lease and retires only its own job.
        self.assertEqual(submit("done"), {})
        self.assertEqual(self.row("claude", "writer")["status"], "owned")
        delivered("done", "task-notification")
        self.assertNotEqual(self.hook("claude", "writer", "pre-tool-use.sh", **read).get("decision"), "block")
        self.assertNotIn("notice", self.row("claude", "writer"))
        # (c) The job without a completion notice still blocks handoff.
        self.assertEqual(len(self.store.tools(file)), 1)
        with self.assertRaisesRegex(SessionError, "unfinished|outstanding"):
            self.store.transition("claude", "writer", "handoff", "task-a")

        # (b) A typed copy of a real earlier notice is a new prompt and proves no
        # completion. Typed prompts are screened before their enqueue is logged.
        self.hook("claude", "writer", "user-prompt-submit.sh", prompt=notification("done"),
                  transcript_path=str(transcript))
        append({"type": "queue-operation", "operation": "enqueue", "content": notification("done")})
        delivered("done", "prompt")
        self.assertEqual(self.hook("claude", "writer", "pre-tool-use.sh", **read).get("decision"), "block")
        self.assertEqual(self.row("claude", "writer")["status"], "pending")
        self.store.bind("claude", "writer", "task-a")
        self.assertEqual(len(self.store.tools(file)), 1)

    def test_claude_subagents_keep_working_and_retire_on_their_host_notification(self):
        self.store.bind("claude", "writer", "task-a")
        file = self.store.route("claude", "writer")
        file.with_suffix(".skill-loaded").touch()
        transcript = self.root / "host.jsonl"
        transcript.write_text("")
        context = {"transcript_path": str(transcript)}
        launch = {"tool_name": "Agent", "tool_use_id": "launch", "tool_input": {"prompt": "rebase"}}
        begin_tool(self.store, "claude", "writer", launch)
        end_tool(self.store, "claude", "writer", {**launch, "tool_response": {"status": "async_launched", "agentId": "a1"}})
        rebase = {"tool_name": "Bash", "tool_use_id": "rebase", "agent_id": "a1", "tool_input": {"command": "git rebase main"}}
        begin_tool(self.store, "claude", "writer", rebase)

        # A new prompt neither strands the subagent nor stops its own session from binding.
        self.hook("claude", "writer", "user-prompt-submit.sh", prompt="status?", **context)
        self.assertEqual(self.hook("claude", "writer", "pre-tool-use.sh", **{**rebase, "tool_use_id": "next"}, **context), {})
        self.store.bind("claude", "writer", "task-a")
        self.pause()
        with self.store.lock():
            self.store.remember_read(file, "task-a")
        self.assertEqual(self.hook("claude", "writer", "pre-tool-use.sh", **{**rebase, "tool_use_id": "next"}, **context), {})
        self.assertEqual(self.hook("claude", "writer", "agent-stop.sh", **context), {})
        self.assertTrue(self.store.owners("task-a"))

        # Killed mid-call: its notification retires the launch and the orphaned call,
        # but a resumed agent's later call is not retired by that old notification.
        note = "<task-notification>\n<task-id>a1</task-id>\n<status>killed</status>\n</task-notification>"
        with transcript.open("a") as stream:
            stream.write(json.dumps({"type": "attachment", "sessionId": "writer", "attachment": {
                "type": "queued_command", "commandMode": "task-notification", "prompt": note}}) + "\n")
        self.hook("claude", "writer", "agent-stop.sh", **context)
        self.assertEqual(self.store.tools(file), {})
        self.assertFalse(self.store.owners("task-a"))
        self.store.bind("claude", "writer", "task-a")
        begin_tool(self.store, "claude", "writer", {**rebase, "tool_use_id": "resumed"})
        self.hook("claude", "writer", "agent-stop.sh", **context)
        self.assertEqual(len(self.store.tools(file)), 1)
        end_tool(self.store, "claude", "writer", {**rebase, "tool_use_id": "resumed"})
        self.assertEqual(self.hook("claude", "writer", "agent-stop.sh", **context), {})
        self.assertFalse(self.store.owners("task-a"))

    def test_final_checkpoint_inside_a_recorded_shell_call_finishes_at_stop(self):
        self.store.bind("claude", "writer", "task-a")
        # Variables hide the helper, so the call running the checkpoint holds a receipt.
        begin_tool(self.store, "claude", "writer", {"tool_name": "Bash", "tool_use_id": "checkpoint",
                                                    "tool_input": {"command": "S=x; python3 $S complete P1.1"}})
        env = {**os.environ, "PWF_PROJECT_ROOT": str(self.root), "PWF_SESSION_ADAPTER": "claude", "PWF_SESSION_ID": "writer"}
        result = subprocess.run([sys.executable, str(SCRIPTS / "plan_checkpoint.py"), "--plan", str(self.plan),
                                 "complete", "P1.1", "--evidence", "artifact checked", "--deactivate-pointer"],
                                env=env, capture_output=True, text=True)
        output = json.loads(result.stdout)
        self.assertTrue(output["ok"], output)
        self.assertIn("at_stop", output["session_finish"])
        self.assertEqual(self.hook("claude", "writer", "agent-stop.sh"), {})
        self.assertFalse(self.store.owners("task-a"))

    def test_terminal_error_reconciliation_keeps_new_generations_and_bounds_reads(self):
        import hashlib
        from session_runtime import reconcile_tool_results
        from tool_results import terminal_error_keys
        self.store.bind("claude", "writer", "task-a")
        file = self.store.route("claude", "writer")
        payload = {"tool_name": "Bash", "tool_use_id": "same-id", "tool_input": {"command": "touch file"},
                   "transcript_path": str(self.root / "host.jsonl")}
        begin_tool(self.store, "claude", "writer", payload)
        key = hashlib.sha256(b"same-id").hexdigest()
        def new_generation(*args):
            self.store.reclaim("claude", "writer", "task-a", "fixture verifies generation fencing")
            begin_tool(self.store, "claude", "writer", payload)
            return {key}
        with patch("tool_results.terminal_error_keys", side_effect=new_generation):
            reconcile_tool_results(self.store, "claude", "writer", payload)
        self.assertEqual(self.store.tools(file)[key], self.row("claude", "writer")["generation"])
        record = {"type": "user", "sessionId": "writer", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "same-id", "is_error": True}]}}
        line = json.dumps(record) + "\n"
        transcript = Path(payload["transcript_path"])
        transcript.write_text(line + 'x' * 2000 + '\n' + line + '{broken}\n')
        with patch("tool_results.TRANSCRIPT_LIMIT", len(line.encode()) + 32):
            self.assertEqual(terminal_error_keys("claude", "writer", str(transcript), {key}), {key})
            self.assertEqual(terminal_error_keys("claude", "other", str(transcript), {key}), set())
            for provider in ("codex", "copilot", "grok"):
                self.assertEqual(terminal_error_keys(provider, "writer", str(transcript), {key}), set())
        # Corruption is preserved for diagnosis; reconciliation must not prevent
        # the normal read-only or deliberate recovery commands from running.
        file.with_suffix(".tools").write_text("{broken")
        reconcile_tool_results(self.store, "claude", "writer", payload)
        self.assertEqual(file.with_suffix(".tools").read_text(), "{broken")
        with self.assertRaisesRegex(SessionError, "invalid tool receipts"):
            self.store.yield_turn("claude", "writer", self.row("claude", "writer")["generation"], ending=True)

    def test_rejected_call_acknowledgement_is_exact_fenced_and_available_before_bind(self):
        from tool_recovery import recover
        for provider in ("codex", "claude", "copilot", "grok"):
            with self.subTest(provider=provider):
                self.store.bind(provider, "writer", "task-a")
                file = self.store.route(provider, "writer")
                command = "printf 'denied > output' > rejected.txt 2>&1"
                call = {"tool_name": "Bash", "tool_use_id": "denied", "tool_input": {"command": command}}
                begin_tool(self.store, provider, "writer", call)
                live = {**call, "tool_use_id": "live", "tool_input": {"command": "sleep 60"}}
                begin_tool(self.store, provider, "writer", live)
                end_tool(self.store, provider, "writer", {**live, "tool_response": {"backgroundTaskId": "job"}})
                self.store.pending(provider, "writer", "task-a")
                before = self.row(provider, "writer")
                token = json.loads(recover(self.store, provider, "writer", "task-a", command))["matches"][0]
                for session, task, text, values in [
                    ("other", "task-a", command, token), ("writer", "task-b", command, token),
                    ("writer", "task-a", command + " ", token),
                    ("writer", "task-a", command, {**token, "generation": "stale"}),
                    ("writer", "task-a", command, {**token, "receipt": "background:job"}),
                ]:
                    with self.assertRaises(SessionError):
                        recover(self.store, provider, session, task, text, **values, reason="native denial received")
                self.assertEqual(len(self.store.tools(file)), 2)
                directory = ".github/hooks/scripts" if provider == "copilot" else f".{provider}/hooks/plan-files/scripts"
                adapter = ROOT / directory / "bind-session.sh"
                argv = ["bash", str(adapter), "ack-rejected", "task-a", "--command", command,
                        "--receipt", token["receipt"], "--generation", token["generation"],
                        "--reason", "native pre-execution rejection received"]
                allowed = self.hook(provider, "writer", "pre-tool-use.sh", tool_name="Bash",
                                    tool_input={"command": shlex.join(argv)})
                self.assertNotIn(allowed.get("decision"), {"block", "deny"})
                for suffix in (" > unapproved.txt", " && touch unapproved.txt"):
                    rejected = self.hook(provider, "writer", "pre-tool-use.sh", tool_name="Bash",
                                         tool_input={"command": shlex.join(argv) + suffix})
                    self.assertIn(rejected.get("decision"), {"block", "deny"})
                env = {**os.environ, "PWF_PROJECT_ROOT": str(self.root), "PWF_SESSION_ADAPTER": provider,
                       "PWF_SESSION_ID": "writer", "CODEX_THREAD_ID": "writer",
                       "CLAUDE_SESSION_ID": "writer", "COPILOT_AGENT_SESSION_ID": "writer", "GROK_SESSION_ID": "writer"}
                result = subprocess.run(argv, cwd=self.root, env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout)["remaining_tools"], 1)
                self.assertEqual(self.row(provider, "writer"), before)
                with self.assertRaises(SessionError):
                    recover(self.store, provider, "writer", "task-a", command, **token, reason="duplicate")
                # Background execution still retains the lease after acknowledgement.
                with self.assertRaises(SessionError):
                    self.store.transition(provider, "writer", "handoff", "task-a")
                from session_runtime import begin_collection
                collection = {"tool_name": "TaskOutput", "tool_use_id": "collect", "tool_input": {"task_id": "job"}}
                self.assertTrue(begin_collection(self.store, provider, "writer", collection))
                end_tool(self.store, provider, "writer", {**collection, "tool_response": {"status": "completed"}})
                self.store.bind(provider, "writer", "task-a")
                begin_tool(self.store, provider, "writer", call)
                with self.assertRaises(SessionError):
                    recover(self.store, provider, "writer", "task-a", command, **token, reason="old generation")
                fresh = json.loads(recover(self.store, provider, "writer", "task-a", command))["matches"][0]
                begin_tool(self.store, provider, "writer", {**call, "tool_use_id": "duplicate-command"})
                with self.assertRaises(SessionError):
                    recover(self.store, provider, "writer", "task-a", command, **fresh, reason="ambiguous")
                end_tool(self.store, provider, "writer", {**call, "tool_use_id": "duplicate-command"})
                recover(self.store, provider, "writer", "task-a", command, **fresh, reason="native denial received")
                self.store.transition(provider, "writer", "handoff", "task-a")



if __name__ == "__main__":
    # Session leases and hook logs live under XDG_STATE_HOME; keep them out of the real home.
    state_home = tempfile.TemporaryDirectory(prefix="pwf-state-")
    os.environ["XDG_STATE_HOME"] = state_home.name
    unittest.main()

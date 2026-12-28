"""Session routing invariants, with real competing processes and isolated files."""
import concurrent.futures
import errno
import json
import multiprocessing
from multiprocessing.managers import SyncManager
import os
from pathlib import Path
import shutil
import sys
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/plan-files/scripts"
sys.path.insert(0, str(SCRIPTS))
from machine_state import hook_log_dir
from session_state import SessionError, SessionStore, identity, plan_transaction


def claim_together(root, provider, session, task, barrier):
    barrier.wait(timeout=10)
    try:
        return SessionStore(Path(root)).claim(provider, session, task)
    except SessionError:
        return "conflict"


def crash_before_rename(root, ready):
    import session_state
    def paused_replace(*args):
        ready.set()
        multiprocessing.Event().wait(30)
        raise RuntimeError("parent did not terminate the fixture")
    session_state.os.replace = paused_replace
    SessionStore(Path(root)).claim("codex", "crashing", "task-a")


def held_transaction(root, task, entered, release):
    with patch.dict(os.environ, {"PWF_PROJECT_ROOT": root, "PWF_SESSION_ADAPTER": "codex", "PWF_SESSION_ID": task}):
        with plan_transaction(Path(root) / "tmp/plan-files" / task / "plan.md"):
            entered.set()
            if not release.wait(10):
                raise RuntimeError("transaction barrier timed out")


class SessionIsolation(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="session-state-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "tmp/plan-files").mkdir(parents=True)
        self.store = SessionStore(self.root)
        for task in ("task-a", "task-b"):
            self.make_task(task)
        (self.root / ".plan-files").write_text("task-a\n")

    def make_task(self, task):
        path = self.store.plans / task
        path.mkdir(parents=True, exist_ok=True)
        (path / "plan.md").write_text(f"# {task}\n")

    def test_participation_prompt_and_handoff(self):
        self.assertEqual(self.store.pending("codex", "a"), "")
        self.assertEqual(self.store.resolve("codex", "a"), "")
        self.store.bind("codex", "a", "task-a")
        self.store.bind("claude", "b", "task-b")
        self.assertEqual(self.store.pending("claude", "reader"), "")
        self.assertEqual(self.store.pending("codex", "a"), "task-a")
        self.assertEqual(self.store.resolve("codex", "a"), "")
        with self.assertRaises(SessionError):
            self.store.bind("grok", "c", "task-a")
        self.store.transition("codex", "a", "clarify", "task-a")
        self.store.transition("codex", "a", "discuss", "task-a")
        with self.assertRaises(SessionError):
            self.store.bind("codex", "a", "task-a")
        self.store.bind("codex", "a", "task-a", "user approved execution")
        self.store.transition("codex", "a", "handoff", "task-a")
        self.store.bind("grok", "c", "task-a")
        with self.assertRaises(SessionError):
            self.store.claim("codex", "a", "task-a")
        with self.assertRaisesRegex(SessionError, "already relinquished"):
            self.store.transition("codex", "a", "release", "task-a")
        with self.assertRaises(SessionError):
            self.store.bind("codex", "a", "task-b")  # still owned by claude "b"
        self.assertTrue(self.store.resolve("claude", "b").endswith("task-b"))
        self.store.pending("claude", "b")
        self.store.transition("claude", "b", "release", "task-b")
        self.assertEqual(self.store.pending("claude", "b"), "")
        self.store.bind("codex", "a", "task-b")
        self.assertEqual((self.root / ".plan-files").read_text(), "task-a\n")
        # Owned work needs handoff unless every phase is settled, which undoes an unrelated bind.
        with self.assertRaisesRegex(SessionError, "not pending"):
            self.store.transition("codex", "a", "release", "task-b")
        (self.store.plans / "task-b/plan.md").write_text("## Phases\n### Phase 1: Done\n- **Status:** deferred (paused)\n")
        self.store.transition("codex", "a", "release", "task-b")
        self.assertEqual(self.store.resolve("codex", "a"), "")

    def test_creation_late_events_and_legacy_conflicts(self):
        self.store.claim("codex", "a", "new", creating=True, event="first")
        with self.assertRaises(SessionError):
            self.store.claim("claude", "b", "new", creating=True)
        self.make_task("new")
        with self.assertRaises(SessionError):
            self.store.claim("codex", "a", "new", finalize=True, event="late")
        self.store.claim("codex", "a", "new", finalize=True, event="first")
        self.store.pending("codex", "a")
        self.store.transition("codex", "a", "release", "new")
        with self.assertRaises(SessionError):
            self.store.claim("codex", "a", "new", finalize=True, event="first")
        first = self.store.route("codex", "legacy")
        second = self.store.route("claude", "legacy")
        for path in (first, second):
            path.parent.mkdir(exist_ok=True)
            path.write_text("status=owned\ntask=task-a\n")
        with self.assertRaises(SessionError):
            self.store.resolve("codex", "legacy")
        self.store.transition("claude", "legacy", "handoff", "task-a")
        self.assertTrue(self.store.resolve("codex", "legacy").endswith("task-a"))
        first.write_text("status=owned\ntask=../../escape\n")
        with self.assertRaises(SessionError):
            self.store.resolve("codex", "legacy")

    def test_abandoned_leases_need_authorized_reclaim(self):
        for n in range(2):
            stale = self.store.route("codex", f"closed-{n}")
            stale.parent.mkdir(parents=True, exist_ok=True)
            stale.write_text("status=owned\ntask=task-a\n")
        self.store.pending("codex", "new", "task-a")
        with self.assertRaisesRegex(SessionError, r"2 other session\(s\).*reclaim task-a --reason"):
            self.store.bind("codex", "new", "task-a")
        with self.assertRaises(SessionError):
            self.store.reclaim("codex", "new", "task-a", " ")
        self.assertIn("2 other lease(s)", self.store.reclaim("codex", "new", "task-a", "user confirmed closed"))
        self.assertEqual(self.store.owners("task-a"), [self.store.route("codex", "new")])
        self.assertEqual(self.store.read(stale).get("last_task"), "task-a")

    def test_process_claims_and_provider_namespaces(self):
        context = multiprocessing.get_context("fork")
        # A TCP manager avoids the Unix socket path limit for long workspace TMPDIRs.
        with SyncManager(address=("127.0.0.1", 0), ctx=context) as manager, concurrent.futures.ProcessPoolExecutor(2, mp_context=context) as pool:
            for n in range(20):
                task = f"race-{n}"
                self.make_task(task)
                barrier = manager.Barrier(2)
                futures = [pool.submit(claim_together, str(self.root), provider, f"race-{n}", task, barrier)
                           for provider in ("codex", "claude")]
                values = [future.result(timeout=15) for future in futures]
                self.assertEqual(values.count("conflict"), 1, values)
                self.assertEqual(len(self.store.owners(task)), 1)
            barrier = manager.Barrier(2)
            futures = [pool.submit(claim_together, str(self.root), provider, "same-id", task, barrier)
                       for provider, task in (("codex", "task-a"), ("claude", "task-b"))]
            self.assertTrue(all(f.result(timeout=15) != "conflict" for f in futures))
        self.assertNotEqual(self.store.route("codex", "same-id"), self.store.route("claude", "same-id"))

    def test_identity_and_preview(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(identity())
            os.environ["CODEX_THREAD_ID"] = "a"
            self.assertEqual(identity(), ("codex", "a"))
            os.environ["GROK_SESSION_ID"] = "b"
            with self.assertRaises(SessionError):
                identity()
            os.environ.update(PWF_SESSION_ADAPTER="grok", PWF_SESSION_ID="b")
            self.assertEqual(identity(), ("grok", "b"))
            # Claude's exported identity, inherited by a Codex it launched, is not Codex's.
            del os.environ["GROK_SESSION_ID"]
            os.environ.update(PWF_SESSION_ADAPTER="claude", PWF_SESSION_ID="c", PWF_SESSION_OWNER="1:c")
            with patch("session_runtime.host_agent", return_value=("codex", 2)):
                self.assertEqual(identity(), ("codex", "a"))
                os.environ["PWF_SESSION_ID"] = "set-by-a-hook"
                self.assertEqual(identity(), ("claude", "set-by-a-hook"))
            # A later resume of the same session by another process keeps the first process an owner.
            os.environ.update(PWF_SESSION_ID="c", PWF_SESSION_OWNER="1,3:c")
            with patch("session_runtime.host_agent", return_value=("claude", 1)):
                self.assertEqual(identity(), ("claude", "c"))
            # SessionStart timed out, so only Claude's own variable is left.
            os.environ.clear()
            os.environ.update(CLAUDE_CODE_SESSION_ID="c", CODEX_THREAD_ID="a")
            with patch("session_runtime.host_agent", return_value=("claude", 1)):
                self.assertEqual(identity(), ("claude", "c"))
            with patch("session_runtime.host_agent", return_value=("codex", 2)):
                self.assertEqual(identity(), ("codex", "a"))
        self.store.claim("codex", "preview", "task-a", preview=True)
        self.assertFalse(self.store.sessions.exists())

    def test_crash_releases_lock_and_independent_plans_do_not_serialize(self):
        context = multiprocessing.get_context("fork")
        ready = context.Event()
        worker = context.Process(target=crash_before_rename, args=(str(self.root), ready))
        worker.start()
        try:
            self.assertTrue(ready.wait(10))
            self.assertEqual(self.store.read(self.store.route("codex", "crashing")), {})
        finally:
            worker.terminate()
            worker.join(10)
        self.store.claim("codex", "task-a", "task-a")
        self.store.claim("codex", "task-b", "task-b")
        release = context.Event()
        entered = [context.Event(), context.Event()]
        workers = [context.Process(target=held_transaction, args=(str(self.root), task, event, release))
                   for task, event in zip(("task-a", "task-b"), entered)]
        try:
            for worker in workers:
                worker.start()
            # Both reach the inside of their transaction before either releases.
            self.assertTrue(all(event.wait(10) for event in entered))
        finally:
            release.set()
            for worker in workers:
                worker.join(10)
                if worker.is_alive():
                    worker.terminate()
                    worker.join()
                self.assertEqual(worker.exitcode, 0)

    def test_roots_disable_and_stop_lifecycle(self):
        other = SessionStore(self.root / "nested")
        path = other.plans / "task-a"
        path.mkdir(parents=True)
        (path / "plan.md").write_text("# independent")
        other.claim("codex", "same", "task-a")
        self.store.claim("codex", "same", "task-a")
        self.assertNotEqual(other.route("codex", "same"), self.store.route("codex", "same"))
        for flag in ("env", "file"):
            with self.subTest(disabled=flag), patch.dict(os.environ, {"PLANNING_DISABLED": "1" if flag == "env" else "0"}):
                if flag == "file":
                    (self.root / ".plan-files-skip").touch()
                with self.assertRaises(SessionError):
                    self.store.bind("claude", "disabled", "task-b")
                (self.root / ".plan-files-skip").unlink(missing_ok=True)
        self.store.transition("codex", "same", "handoff", "task-a")
        for provider in ("codex", "claude", "copilot", "grok"):
            task = f"settled-{provider}"
            self.make_task(task)
            tasks = self.store.plans / task / "plan.md"
            tasks.write_text("""## Task Identity
- Deliverable: lifecycle fixture
- Anchors: none
- Non-goals: none
## Goal
Verify completion preserves other sessions.
## Workflow Profile
**Profile:** C
## Current Phase
Phase 1
## Active Item
## Resume Checkpoint
- **Next action:** Report the verified artifact.
- **Blocker:** none
## Phases
### Phase 1: Verify
- [x] [P1.1] Verified artifact.
  - Evidence: fixture artifact checked
- **Status:** complete
## Verification
- Fixture checked.
""")
            (tasks.parent / "findings.md").write_text("## Current Summary\n- Artifact verified.\n")
            (tasks.parent / "decisions.md").write_text("## Active Decisions\n- None.\n")
            for status in ("deferred (user postponed)", "blocked (external service)", "complete"):
                content = tasks.read_text()
                import re
                content = re.sub(r"- \*\*Status:\*\* .*", f"- **Status:** {status}", content)
                tasks.write_text(content)
                self.store.bind(provider, "lifecycle", task)
                output = self.hook(provider, "lifecycle", "agent-stop.sh", task=task)
                self.assertEqual(output, {}, (provider, status, output))
                row = self.store.read(self.store.route(provider, "lifecycle"))
                self.assertEqual(row["status"], "inactive" if status == "complete" else "idle")
                self.assertEqual(self.store.owners(task), [])
            self.assertEqual((self.root / ".plan-files").read_text(), "task-a\n")

    def test_legacy_project_sessions_move_to_machine_store(self):
        self.store.bind("codex", "a", "task-a")
        self.store.bind("claude", "b", "task-b")
        legacy = self.store.plans / ".sessions"
        self.store.sessions.rename(legacy)
        # A record already in the machine store is newer than its legacy copy.
        newer = self.store.route("claude", "b")
        newer.parent.mkdir(parents=True)
        newer.write_text("schema=3\nstatus=idle\nassociated=task-a\n")
        explain = [sys.executable, str(SCRIPTS / "hook_explain.py"), "--provider", "codex", "--session-id", "a",
                   "--project-root", str(self.root), "--command", "ls"]
        self.assertIn("superseded session records", subprocess.run(explain, capture_output=True, text=True).stdout)
        skip = self.root / ".plan-files-skip"
        skip.touch()
        SessionStore(self.root)
        self.assertTrue(legacy.exists(), "a disabled project must keep its records as they are")
        skip.unlink()
        store = SessionStore(self.root)
        self.assertFalse(legacy.exists())
        self.assertEqual(store.pending("codex", "a"), "task-a")
        self.assertEqual(store.read(newer)["associated"], "task-a")

    def test_plan_behind_a_linked_tmp_stays_reserved(self):
        temp = tempfile.TemporaryDirectory(prefix="linked-tmp-")
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        storage = base / "storage"
        workspace = base / "workspace"
        (storage / "plan-files/shared").mkdir(parents=True)
        (storage / "plan-files/shared/plan.md").write_text("# shared\n")
        workspace.mkdir()
        (workspace / ".plan-files").touch()
        (workspace / "tmp").symlink_to(storage)
        SessionStore(workspace).claim("codex", "owner", "shared")
        (storage / "plan-files/alias").symlink_to("shared")
        with self.assertRaisesRegex(SessionError, "symbolic link"):
            SessionStore(workspace).claim("claude", "other", "alias")
        physical = storage / "plan-files/shared/plan.md"
        for start, refusal in ((workspace, "reserved by another session"), (storage, "cannot tell which workspace")):
            result = subprocess.run(
                [sys.executable, str(SCRIPTS / "plan_checkpoint.py"), "--plan", str(physical),
                 "progress", "P1.1", "--evidence", "x"], cwd=start, capture_output=True, text=True,
                env={**os.environ, "PWF_PROJECT_ROOT": "", "PWF_SESSION_ADAPTER": "codex", "PWF_SESSION_ID": "other"})
            self.assertIn(refusal, result.stdout)

    def test_workspaces_sharing_a_plan_directory_share_its_records(self):
        temp = tempfile.TemporaryDirectory(prefix="shared-plans-")
        self.addCleanup(temp.cleanup)
        first, second, storage = (Path(temp.name, name) for name in ("first", "second", "storage"))
        storage.mkdir()
        for root in (first, second):
            root.mkdir()
            (root / ".plan-files").touch()
            (root / "tmp").symlink_to(storage)
        early = SessionStore(second)
        early.pending("copilot", "early")
        # Neither workspace has a plan directory yet, so both still keep their own records.
        SessionStore(first).claim("codex", "owner", "shared", creating=True)
        for store in (early, SessionStore(second)):
            with self.assertRaisesRegex(SessionError, "reserved by"):
                store.claim("claude", "other", "shared", creating=True)
        self.assertEqual(early.read(early.route("copilot", "early"))["status"], "pending")
        plan = second / "tmp/plan-files/shared/plan.md"
        plan.parent.mkdir()
        plan.write_text("# shared\n")
        SessionStore(first).claim("codex", "owner", "shared", finalize=True)
        # The records belong to the directory, so they outlive the workspace that wrote them.
        first.rename(first.with_name("renamed"))
        with patch.dict(os.environ, {"PWF_PROJECT_ROOT": str(second), "PWF_SESSION_ADAPTER": "claude",
                                     "PWF_SESSION_ID": "other"}):
            with self.assertRaisesRegex(SessionError, "reserved by another session"):
                with plan_transaction(plan):
                    self.fail("a session of the other workspace wrote an owned plan")
        # A new directory may get the old inode number, but not the old records.
        shutil.rmtree(storage / "plan-files")
        (storage / "plan-files").mkdir()
        self.assertEqual(SessionStore(second).owners("shared"), [])

    def test_unreadable_directory_mark_grants_nothing(self):
        self.store.claim("codex", "owner", "task-a")
        with patch("os.getxattr", side_effect=OSError(errno.EIO, "Input/output error")):
            with self.assertRaises(OSError):
                SessionStore(self.root).claim("claude", "other", "task-a")
        self.assertEqual(self.store.owners("task-a"), [self.store.route("codex", "owner")])

    def test_obsolete_paths_are_ignored_and_current_state_remains_authoritative(self):
        import runpy
        from plan_state import plan_root, pointer_path
        from observe import _resolve_plan
        classifier = runpy.run_path(str(Path(__file__).resolve().parents[1]
                                       / "skills/plan-files/scripts/maintenance-tool-allowed.py"))
        root = self.root / "obsolete"
        old = root / "tmp/plan-with-files/task-a/plan.md"
        old.parent.mkdir(parents=True)
        old.write_text("# Obsolete plan\n")
        (root / ".plan-with-files").write_text("task-a\n")
        (root / ".plan-with-files-skip").touch()
        store = SessionStore(root)
        current = root / "tmp/plan-files"
        self.assertEqual((store.plans, plan_root(root), pointer_path(root)),
                         (current, current, root / ".plan-files"))
        self.assertFalse(store.accepts_state())
        with patch.dict(os.environ, {"PLANNING_DISABLED": "0"}):
            store.enabled()
        with self.assertRaises(SessionError):
            store.task_path("task-a")
        self.assertIsNone(classifier["plan_id_for_path"](str(old), root))
        self.assertEqual(list(classifier["_plan_file_arguments"]([str(old)])), [])
        self.assertTrue(classifier["outside_every_plan"]({"tool_name": "Write", "tool_input": {"file_path": str(old)}}, root))
        self.assertIsNone(_resolve_plan(root, None))
        tasks = current / "task-a/plan.md"
        tasks.parent.mkdir(parents=True)
        tasks.write_text("# Current plan\n")
        store.claim("codex", "current", "task-a")
        with patch.dict(os.environ, {"PWF_SESSION_ADAPTER": "codex", "PWF_SESSION_ID": "current"}):
            self.assertEqual(_resolve_plan(root, None), tasks.resolve())
        self.assertEqual(classifier["plan_id_for_path"](str(tasks), root), "task-a")
        self.assertFalse(classifier["outside_every_plan"]({"file_path": str(tasks)}, root))
        self.assertEqual(old.read_text(), "# Obsolete plan\n")

    def hook(self, provider, session, event, *, task="new", event_id="first", tool="Write", tool_input=None, disabled=False):
        repo = Path(__file__).resolve().parents[1]
        adapter = repo / (".github/hooks/scripts" if provider == "copilot"
                          else f".{provider}/hooks/plan-files/scripts")
        env = {**os.environ, "PWF_PROJECT_ROOT": str(self.root), "GROK_SESSION_ID": session}
        env.pop("PLANNING_DISABLED", None)
        if disabled:
            env["PLANNING_DISABLED"] = "1"
        target = self.store.plans / task / "plan.md"
        payload = {"session_id": session, "sessionId": session, "reason": "end_turn",
                   "tool_name": tool, "toolName": tool,
                   "tool_use_id": event_id, "toolUseId": event_id,
                   "tool_input": {"file_path": str(target), "content": "# plan"},
                   "toolInput": {"file_path": str(target), "content": "# plan"}}
        if tool_input is not None:
            payload["tool_input"] = payload["toolInput"] = tool_input
        result = subprocess.run(["bash", str(adapter / event)], input=json.dumps(payload),
                                env=env, cwd=self.root, text=True, capture_output=True, check=True)
        return json.loads(result.stdout)

    def test_health_recovery_and_generation_fences(self):
        for provider in ("codex", "claude", "copilot", "grok"):
            task = f"health-{provider}"
            self.make_task(task)
            self.store.bind(provider, "health", task)
            file = self.store.route(provider, "health")
            saved = file.read_bytes()
            self.assertEqual(self.hook(provider, "health", "agent-stop.sh", disabled=True), {})
            self.assertEqual(file.read_bytes(), saved)
            (self.root / ".plan-files-skip").touch()
            self.assertEqual(self.hook(provider, "health", "agent-stop.sh"), {})
            (self.root / ".plan-files-skip").unlink()
            self.assertEqual(file.read_bytes(), saved)
            stopped = self.hook(provider, "health", "agent-stop.sh")
            self.assertEqual(stopped.get("hookSpecificOutput", stopped).get("decision"), "block")
            generation = self.store.read(file)["generation"]
            self.store.event(provider, "health", "old-event", record=True)
            self.store.pending(provider, "health")
            self.store.bind(provider, "health", task)
            row = file.read_bytes()
            late = self.hook(provider, "health", "post-tool-use.sh", task=task, event_id="old-event")
            self.assertEqual(late, {})
            self.store.transition(provider, "health", "finish", task, generation)
            self.assertEqual(file.read_bytes(), row)
            foreign = self.store.route(provider, "duplicate")
            foreign.write_text(f"status=owned\ntask={task}\n")
            self.assertIn(self.hook(provider, "health", "pre-tool-use.sh", task=task).get("decision"), {"block", "deny"})
            self.assertEqual(foreign.read_text(), f"status=owned\ntask={task}\n")
            self.store.transition(provider, "duplicate", "handoff", task)
            self.assertTrue(self.store.resolve(provider, "health").endswith(task))
            file.write_text("invalid state\n")
            self.assertIn(self.hook(provider, "health", "pre-tool-use.sh", task=task).get("decision"), {"block", "deny"})
            allowed = self.hook(provider, "health", "pre-tool-use.sh", tool="Bash",
                                tool_input={"command": "git status --short"})
            self.assertNotIn(allowed.get("decision"), {"block", "deny"})
            file.write_bytes(row)

    def test_damaged_records_concern_only_the_task_they_may_reserve(self):
        self.store.bind("codex", "a", "task-a")
        damaged = self.store.route("claude", "damaged")
        damaged.parent.mkdir(exist_ok=True)
        damaged.write_text("status=owned\ntask=task-b\nnot a field\n")
        self.assertTrue(self.store.resolve("codex", "a").endswith("task-a"))
        with self.assertRaisesRegex(SessionError, damaged.name):
            self.store.bind("grok", "c", "task-b")

    def test_only_unused_records_expire(self):
        self.store.pending("codex", "unused")
        self.store.bind("claude", "owner", "task-a")
        self.store.pending("grok", "recent")
        old = time.time() - 100 * 86400
        for provider in ("codex", "claude"):
            for path in (self.store.sessions / provider).iterdir():
                os.utime(path, (old, old))
        self.store.pending("codex", "new")
        self.assertFalse(self.store.route("codex", "unused").exists())
        for provider, session in (("claude", "owner"), ("grok", "recent"), ("codex", "new")):
            self.assertTrue(self.store.route(provider, session).exists())

    def test_copilot_prompt_adapter_uses_the_shared_root(self):
        """An absolute plan path reaches the candidate even from a git repository nested in the workspace."""
        nested = self.root / "nested"
        subprocess.run(["git", "init", "-q", str(nested)], check=True)
        adapter = Path(__file__).resolve().parents[1] / ".github/hooks/scripts/user-prompt-transformed.py"
        prompt = f"continue {self.store.plans / 'task-a/plan.md'}"
        payload = {"sessionId": "nested", "cwd": str(nested), "prompt": prompt, "transformedPrompt": prompt}
        env = {key: value for key, value in os.environ.items() if key not in {"PWF_PROJECT_ROOT", "CLAUDE_PROJECT_DIR"}}
        result = subprocess.run([sys.executable, str(adapter)], input=json.dumps(payload), env=env, cwd="/",
                                text=True, capture_output=True, check=True)
        output = json.loads(result.stdout)["modifiedTransformedPrompt"]
        self.assertTrue(output.startswith(prompt))
        self.assertIn("Candidate task 'task-a'", output)

    def test_adapters_reserve_before_creation_and_ignore_delayed_post(self):
        for provider in ("codex", "claude", "copilot", "grok"):
            task = f"new-{provider}"
            with self.subTest(provider=provider):
                allowed = self.hook(provider, "creator", "pre-tool-use.sh", task=task)
                self.assertNotIn(allowed.get("decision"), {"block", "deny"})
                self.assertEqual(len(self.store.owners(task)), 1)
                rejected = self.hook(provider, "competitor", "pre-tool-use.sh", task=task)
                self.assertIn(rejected.get("decision"), {"block", "deny"})
                self.make_task(task)
                self.hook(provider, "creator", "post-tool-use.sh", task=task, event_id="old")
                self.assertEqual(self.store.resolve(provider, "creator"), "")
                self.hook(provider, "creator", "post-tool-use.sh", task=task)
                self.assertTrue(self.store.resolve(provider, "creator").endswith(task))
                self.store.pending(provider, "creator")
                self.hook(provider, "creator", "post-tool-use.sh", task=task)
                self.assertEqual(self.store.resolve(provider, "creator"), "")
                self.store.transition(provider, "creator", "release", task)
                self.hook(provider, "creator", "post-tool-use.sh", task=task)
                self.assertEqual(self.store.resolve(provider, "creator"), "")
                # Released separate work may start a new plan, but cannot take the released one back.
                with self.assertRaises(SessionError):
                    self.store.claim(provider, "creator", task, creating=True)
                allowed = self.hook(provider, "creator", "pre-tool-use.sh", task=f"{task}-next")
                self.assertNotIn(allowed.get("decision"), {"block", "deny"})
                self.assertEqual(len(self.store.owners(f"{task}-next")), 1)
                self.store.bind(provider, "competitor", task)
                rejected = self.hook(provider, "creator", "pre-tool-use.sh", task=task)
                self.assertIn(rejected.get("decision"), {"block", "deny"})

    def test_plan_path_mentions_in_shell_prose_reserve_no_new_task(self):
        mentions = ("cd /tmp/elsewhere && printf x > tmp/plan-files/{task}/plan.md",
                    "claude -p 'Continue tmp/plan-files/{task}/plan.md' > run.jsonl")
        for provider in ("codex", "claude", "copilot", "grok"):
            task = f"mention-{provider}"
            with self.subTest(provider=provider):
                for command in mentions:
                    command = command.format(task=task)
                    allowed = self.hook(provider, "creator", "pre-tool-use.sh", task=task, tool="Bash",
                                        tool_input={"command": command})
                    self.assertNotIn(allowed.get("decision"), {"block", "deny"})
                    self.assertEqual(self.store.owners(task), [])
                creations = (("creator", task, "cat > tmp/plan-files/{0}/plan.md <<'EOF'\n# plan\nEOF"),
                             ("redirector", f"{task}-r", "mkdir -p tmp/plan-files/{0} && cat > tmp/plan-files/{0}/plan.md <<EOF\n# plan\nEOF"))
                for session, created, creation in creations:
                    self.hook(provider, session, "pre-tool-use.sh", task=created, tool="Bash",
                              tool_input={"command": creation.format(created)})
                    self.assertEqual(len(self.store.owners(created)), 1)

    def test_nonparticipant_hooks_do_not_adopt_another_plan(self):
        self.store.claim("codex", "owner", "task-a")
        self.store.claim("claude", "second-owner", "task-b")
        saved = {path: path.read_bytes() for path in self.store.sessions.glob("*/*.state")}
        repo = Path(__file__).resolve().parents[1]
        for provider in ("codex", "claude", "copilot", "grok"):
            adapter = repo / (".github/hooks/scripts" if provider == "copilot"
                              else f".{provider}/hooks/plan-files/scripts")
            env = {**os.environ, "PWF_PROJECT_ROOT": str(self.root),
                   "PWF_SESSION_ADAPTER": provider, "PWF_SESSION_ID": "reader",
                   "GROK_SESSION_ID": "reader", "CODEX_THREAD_ID": "reader",
                   "COPILOT_AGENT_SESSION_ID": "reader"}
            env.pop("PLANNING_DISABLED", None)
            for event in ("user-prompt-submit.sh", "pre-tool-use.sh", "post-tool-use.sh", "agent-stop.sh"):
                if provider == "copilot" and event == "user-prompt-submit.sh":
                    event = "user-prompt-transformed.py"
                payload = {"session_id": "reader", "sessionId": "reader", "reason": "end_turn",
                           "prompt": "Read the repository status", "transformedPrompt": "Read the repository status",
                           "tool_name": "Bash", "toolName": "run_terminal_cmd",
                           "tool_input": {"command": "git status --short"},
                           "toolInput": {"command": "git status --short"}}
                result = subprocess.run(["python3" if event.endswith(".py") else "bash", str(adapter / event)],
                                        input=json.dumps(payload), text=True, capture_output=True,
                                        env=env, cwd=self.root, check=True)
                output = json.loads(result.stdout)
                if provider == "copilot" and event.endswith(".py"):
                    self.assertNotIn("Candidate task", result.stdout)
                else:
                    expected = {"decision": "allow"} if provider == "grok" and event == "pre-tool-use.sh" else {}
                    self.assertEqual(output, expected, (provider, event, result.stdout))
            # A third session can write ordinary files while both plans remain
            # owned, with hooks enabled and no release of either owner's task.
            for event in ("pre-tool-use.sh", "post-tool-use.sh", "agent-stop.sh"):
                payload["tool_input"] = payload["toolInput"] = {"command": "printf separate > standalone.txt"}
                result = subprocess.run(["bash", str(adapter / event)], input=json.dumps(payload),
                                        text=True, capture_output=True, env=env, cwd=self.root, check=True)
                self.assertNotIn(json.loads(result.stdout).get("decision"), {"block", "deny"})
                if event == "pre-tool-use.sh":
                    subprocess.run(["bash", "-c", "printf separate > standalone.txt"], env=env, cwd=self.root, check=True)
            self.assertEqual((self.root / "standalone.txt").read_text(), "separate")
            self.assertTrue(all(path.read_bytes() == content for path, content in saved.items()))
            self.assertEqual(self.store.read(self.store.route(provider, "reader")).get("task"), None)
            if provider == "copilot":
                result = subprocess.run(["bash", str(adapter / "error-occurred.sh")],
                                        input=json.dumps({"sessionId": "reader", "error": "fixture"}),
                                        text=True, capture_output=True, env=env, cwd=self.root, check=True)
                self.assertEqual(json.loads(result.stdout), {})
                self.make_task("error-task")
                self.store.bind("copilot", "reader", "error-task")
                result = subprocess.run(["bash", str(adapter / "error-occurred.sh")],
                                        input=json.dumps({"sessionId": "reader", "error": "fixture"}),
                                        text=True, capture_output=True, env=env, cwd=self.root, check=True)
                self.assertIn("error-task/plan.md", result.stdout)
                self.assertNotIn("error-task", (hook_log_dir(self.root) / "error-occurred.log").read_text())
                self.assertNotIn("task-a/plan.md", result.stdout)
        env_file = self.root / "claude-env"
        env_file.write_text("export PWF_SESSION_OWNER=1:verified\n")
        result = subprocess.run(["bash", str(repo / ".claude/hooks/plan-files/scripts/session-start.sh")],
                                input=json.dumps({"session_id": "verified"}), text=True, capture_output=True,
                                env={**os.environ, "CLAUDE_ENV_FILE": str(env_file)}, cwd=self.root, check=True)
        self.assertEqual(json.loads(result.stdout), {})
        exported = env_file.read_text().splitlines()[1:]
        self.assertEqual(exported[:2], ["export PWF_SESSION_ADAPTER=claude", "export PWF_SESSION_ID=verified"])
        # The owner line appears only when the test itself runs under an agent process,
        # and keeps the earlier process that started this session.
        self.assertRegex("\n".join(exported[2:]), r"^(export PWF_SESSION_OWNER=1,\d+:verified)?$")
        self.assertTrue(self.store.resolve("codex", "owner").endswith("task-a"))
        self.assertEqual((self.root / ".plan-files").read_text(), "task-a\n")


if __name__ == "__main__":
    # Session leases and hook logs live under XDG_STATE_HOME; keep them out of the real home.
    state_home = tempfile.TemporaryDirectory(prefix="pwf-state-")
    os.environ["XDG_STATE_HOME"] = state_home.name
    unittest.main()

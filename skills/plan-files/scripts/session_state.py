#!/usr/bin/env python3
# skill: internal (run by hooks and adapters, not by the agent)
"""Provider-neutral session routing and exclusive plan ownership.

The per-session .state files are authoritative. The workspace marker never
selects a task. Routing changes take an exclusive lock; plan transactions take
its shared side before the per-plan lock, so a handoff cannot overtake a write.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import fcntl
from functools import wraps
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

from feedback_transport import feedback_path, valid_file
from global_commands import bind_command, helper_command
from machine_state import mark_directory, own_sessions_dir, sessions_dir
from plan_paths import ARCHIVE_JOURNAL, conflicting_plan_files, resolve_plan_file

SCRIPTS = Path(__file__).resolve().parent
RECORD_LIFETIME_DAYS = 90
STATUSES = {"pending", "owned", "creating", "waiting", "discussing", "idle", "inactive", "disabled"}
TASK_RE = re.compile(r"[A-Za-z0-9._-]+\Z")
PROVIDER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
SESSION_RE = re.compile(r"[A-Za-z0-9._:-]{1,240}\Z")
# Calls that end without a post event are retired by the host's end-of-turn Stop.
CODEX_TURN_END_HINT = ("; Codex sends no PostToolUse for a call that failed (for example apply_patch verification): "
                       "end this reply so the current turn's Stop retires it, then follow the next routing guidance. "
                       "Collect any native background job first")
CLAUDE_TURN_END_HINT = ("; Claude can run PreToolUse for a call it then drops without a result, and reports background "
                        "completion through its Stop registry: end this reply so Stop retires them, then follow the "
                        "next routing guidance")
RECORDS_MOVED = "the session records of this workspace have just moved to its plan directory; run the command again"


class SessionError(ValueError):
    pass


class UnfinishedTools(SessionError):
    """Outstanding tool receipts prevent relinquishing execution."""


def damaged_record(file: Path, fault: str) -> SessionError:
    return SessionError(f"{fault} in {file}; diagnose that record before writing, and ask the user before moving it away")


def turn_end_hint(provider: str) -> str:
    return {"codex": CODEX_TURN_END_HINT, "claude": CLAUDE_TURN_END_HINT}.get(provider, "")


def valid_task(task: str) -> bool:
    return bool(TASK_RE.fullmatch(task)) and task not in {".", ".."}


def blocking_task(row: dict) -> str:
    """Task this session must release or hand off before binding another."""
    # Handoff and reclaim leave an inactive row; its association only nominates resumption.
    if row.get("status") == "inactive":
        return ""
    return row.get("task") or row.get("candidate") or row.get("associated", "")


_resolved_roots: dict[tuple[str, str], Path] | None = None


@contextmanager
def remembered_project_roots():
    """Resolve each start directory once while one hook event runs.

    The marker a session writes sits at a root that was already resolved, so it cannot
    change a resolution made earlier in the same event.
    """
    global _resolved_roots
    _resolved_roots = {}
    try:
        yield
    finally:
        _resolved_roots = None


def project_root(start: Path | None = None) -> Path:
    origin = start or Path(os.environ.get("PWF_PROJECT_ROOT", os.getcwd()))
    key = (str(origin), os.environ.get("CLAUDE_PROJECT_DIR", ""))
    if _resolved_roots is not None and key in _resolved_roots:
        return _resolved_roots[key]
    result = subprocess.run(["bash", str(SCRIPTS / "resolve-project-root.sh"), str(origin)],
                            text=True, capture_output=True, check=True)
    root = Path(result.stdout.strip() or origin).resolve()
    if _resolved_roots is not None:
        _resolved_roots[key] = root
    return root


def planning_disabled(root: Path) -> bool:
    return os.environ.get("PLANNING_DISABLED") == "1" or (root / ".plan-files-skip").exists()


def planning_root(root: Path) -> Path:
    return root / "tmp/plan-files"


def superseded_stores(root: Path) -> list[Path]:
    """Record directories of this workspace whose contents belong in sessions_dir(root)."""
    stores = [planning_root(root) / ".sessions"]  # an older version kept them in the project
    own = own_sessions_dir(root)  # used until the workspace has a plan directory
    if own != sessions_dir(root):
        stores.append(own)
    return [store for store in stores if store.is_dir()]


NATIVE_SESSION_VARIABLES = (("codex", "CODEX_THREAD_ID"), ("claude", "CLAUDE_SESSION_ID"),
                            ("copilot", "COPILOT_AGENT_SESSION_ID"), ("grok", "GROK_SESSION_ID"),
                            ("agy", "ANTIGRAVITY_CONVERSATION_ID"))


def inherited_identity() -> bool:
    """PWF_* exported for every shell of one agent process, seen under another agent it launched.

    PWF_SESSION_OWNER is "<agent pid>[,<agent pid>...]:<session id>", listing every
    process that started or resumed the session; a caller that sets its own
    PWF_SESSION_ID deliberately no longer matches it.
    """
    owner, _, session = os.environ.get("PWF_SESSION_OWNER", "").partition(":")
    if not owner or session != os.environ.get("PWF_SESSION_ID"):
        return False
    owners = set(owner.split(","))
    from session_runtime import ancestor_pids, host_agent
    _, pid = host_agent()
    if pid:
        return str(pid) not in owners
    # A sandbox with its own PID namespace (Codex workspace-write) hides every
    # agent above it, including the owner.
    return owners.isdisjoint(str(ancestor) for ancestor in ancestor_pids())


def native_identities() -> list[tuple[str, str]]:
    """Identities the hosts themselves export, without any SessionStart hook."""
    claude_session = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if claude_session:
        from session_runtime import host_agent
        # Agents launched from a Claude shell inherit this variable too.
        if host_agent()[0] == "claude":
            return [("claude", claude_session)]
    return [(name, os.environ[key]) for name, key in NATIVE_SESSION_VARIABLES if os.environ.get(key)]


def identity() -> tuple[str, str] | None:
    provider, session = os.environ.get("PWF_SESSION_ADAPTER"), os.environ.get("PWF_SESSION_ID")
    if (provider or session) and not inherited_identity():
        if not (provider and session):
            raise SessionError("incomplete planning session identity")
        candidates = [(provider, session)]
    else:
        candidates = native_identities()
    if not candidates:
        return None
    if len(candidates) != 1:
        raise SessionError("ambiguous host identity; use the provider's session adapter")
    provider, session = candidates[0]
    if not PROVIDER_RE.fullmatch(provider) or not SESSION_RE.fullmatch(session):
        raise SessionError("invalid planning session identity")
    return provider, session


def atomic_text(path: Path, text: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as output:
            output.write(text)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class SessionStore:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.plans = planning_root(self.root)
        if os.environ.get("PWF_READ_ONLY") != "1" and not planning_disabled(self.root):
            self.open_records()

    @property
    def sessions(self) -> Path:
        # Creating the first plan moves the records, also for stores that are already open.
        return sessions_dir(self.root)

    def open_records(self) -> None:
        if self.plans.is_dir():
            mark_directory(self.plans)
        for store in superseded_stores(self.root):
            self.adopt(store)

    def adopt(self, superseded: Path) -> None:
        """Move the records of a superseded store into this one."""
        with self.lock():
            try:
                superseded_lock = (superseded / ".routing.lock").open("a")
            except FileNotFoundError:
                return  # another process adopted it while this one waited
            with superseded_lock:
                fcntl.flock(superseded_lock.fileno(), fcntl.LOCK_EX)
                for source in superseded.rglob("*"):
                    target = self.sessions / source.relative_to(superseded)
                    if source.is_dir() or source.name == ".routing.lock":
                        continue
                    if target.exists() and target.stat().st_mtime >= source.stat().st_mtime:
                        continue
                    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    shutil.copy2(source, target)
                shutil.rmtree(superseded)

    def accepts_state(self) -> bool:
        return any(p.exists() for p in (self.root / ".plan-files", self.root / ".git", self.plans))

    def enabled(self) -> None:
        if planning_disabled(self.root):
            raise SessionError("plan-files is disabled for this project or session")

    def route(self, provider: str, session: str) -> Path:
        if not PROVIDER_RE.fullmatch(provider) or not SESSION_RE.fullmatch(session):
            raise SessionError("invalid planning session identity")
        key = hashlib.sha256(f"{provider}:{session}".encode()).hexdigest()
        return self.sessions / provider / f"{key}.state"

    def task_path(self, task: str, *, exists: bool = True) -> Path:
        if not valid_task(task):
            raise SessionError("invalid planning task id")
        path = self.plans / task
        if resolve_plan_file(path).resolve().parent != self.plans.resolve() / task:
            raise SessionError(f"planning task {task} is a symbolic link; use the task folder that holds its plan file")
        if exists and not resolve_plan_file(path).is_file():
            raise SessionError(f"invalid or missing planning task: {task}")
        return path

    def read(self, file: Path) -> dict[str, str]:
        try:
            text = file.read_text()
        except FileNotFoundError:
            return {}
        except UnicodeDecodeError as error:
            raise damaged_record(file, "invalid session state") from error
        row = {}
        for line in text.splitlines():
            key, separator, value = line.partition("=")
            if not separator or key in row:
                raise damaged_record(file, "invalid session state")
            row[key] = value
        if row.get("status") not in STATUSES or row.get("schema", "1") not in {"1", "2", "3"}:
            raise damaged_record(file, "invalid or unsupported session state")
        if row.get("generation") and not re.fullmatch(r"[0-9a-f]{32}", row["generation"]):
            raise damaged_record(file, "invalid session generation")
        for key in ("task", "candidate", "last_task", "associated"):
            if row.get(key) and not valid_task(row[key]):
                raise damaged_record(file, "invalid task in session state")
        if row["status"] in {"owned", "creating"} and not row.get("task"):
            raise damaged_record(file, "session state is missing its owned task")
        if row["status"] in {"discussing", "idle"} and not (row.get("task") or row.get("associated")):
            raise damaged_record(file, "session state is missing its associated task")
        return row

    @contextmanager
    def lock(self, *, shared: bool = False, preview: bool = False):
        sessions = self.sessions
        path = sessions / ".routing.lock"
        if preview and not path.exists():
            yield
            return
        if not preview:
            if not self.accepts_state():
                raise SessionError(f"{self.root} has no planning workspace marker; if it is the workspace root, create "
                                   "an empty .plan-files file there")
            sessions.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDONLY if preview else os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, "r" if preview else "r+") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_SH if shared or preview else fcntl.LOCK_EX)
            if self.sessions != sessions:
                raise SessionError(RECORDS_MOVED)
            yield

    def create_plan_directory(self) -> None:
        """Workspaces that share a plan directory share its records only once it exists."""
        if not self.plans.is_dir():
            with self.lock():
                self.plans.mkdir(parents=True, exist_ok=True)
        self.open_records()

    def excludes(self) -> None:
        if not (self.root / ".git").is_dir():
            return
        try:
            path = self.root / ".git/info/exclude"
            path.parent.mkdir(exist_ok=True)
            existing = path.read_text() if path.exists() else ""
            missing = [v for v in ("tmp/*", ".plan-files") if v not in existing.splitlines()]
            if missing:
                with path.open("a") as output:
                    output.write(("\n" if existing and not existing.endswith("\n") else "")
                                 + "\n".join(missing) + "\n")
        except OSError:
            pass

    def write(self, file: Path, status: str, **fields: str) -> None:
        if self.sessions not in file.parents:
            raise SessionError(RECORDS_MOVED)
        self.excludes()
        import uuid  # uuid imports platform; most hook events never create a row
        row = {"schema": "3", "status": status, "generation": uuid.uuid4().hex,
               "updated": str(time.time()),
               **{key: value for key, value in fields.items() if value}}
        atomic_text(file, "".join(f"{key}={value}\n" for key, value in row.items()))
        feedback = feedback_path(str(file))
        if valid_file(feedback):
            feedback.unlink(missing_ok=True)
        file.with_suffix(".routing-required").unlink(missing_ok=True)
        for suffix in (".hook-state", ".hook-state.stop"):
            file.with_suffix(suffix).unlink(missing_ok=True)
        for cache in file.parent.glob(file.stem + ".*.hook-state*"):
            if not cache.name.endswith(".lock"):
                cache.unlink(missing_ok=True)
        # Preserve existing legacy content; this file is only a root marker.
        marker = self.root / ".plan-files"
        if not marker.exists():
            marker.touch()

    def owners(self, task: str) -> list[Path]:
        owners = []
        for file in self.sessions.glob("*/*.state"):
            try:
                row = self.read(file)
            except SessionError:
                # A damaged record concerns only the task it may still reserve.
                if f"task={task}" in file.read_text(errors="replace").splitlines():
                    raise
                continue
            if row.get("task") == task:
                owners.append(file)
        return owners

    def tools(self, file: Path) -> dict:
        path = file.with_suffix(".tools")
        try:
            value = json.loads(path.read_text()) if path.exists() else {}
        except (OSError, ValueError) as error:
            raise SessionError("invalid tool receipts; diagnose outstanding writers before recovery") from error
        if not isinstance(value, dict) or any(not isinstance(item, (str, list)) for item in value.values()):
            raise SessionError("invalid tool receipts; diagnose outstanding writers before recovery")
        return value

    def busy(self, file: Path) -> bool:
        return bool(self.tools(file))

    def awaits_notification(self, provider: str, file: Path) -> bool:
        """Only background jobs or subagents remain, and the host wakes the session when they end."""
        pending = self.tools(file)
        if provider != "claude" or not pending:
            return False
        return all(key.startswith(("background:", "agent:")) for key in pending)

    def settled(self, task: str) -> bool:
        """Every phase of the task's plan is complete, blocked or deferred."""
        from plan_state import SETTLED, parse_plan
        state = parse_plan(resolve_plan_file(self.task_path(task)))
        return bool(state.phases) and all(phase.status in SETTLED for phase in state.phases)

    def snapshot(self, task: str) -> str:
        directory = self.task_path(task)
        digest = hashlib.sha256()
        for path in (resolve_plan_file(directory), directory / "decisions.md", directory / "findings.md"):
            digest.update(path.name.encode())
            digest.update(path.read_bytes() if path.is_file() else b"<missing>")
        return digest.hexdigest()

    def remember_read(self, file: Path, task: str) -> None:
        """Caller holds routing lock; updating a read receipt never changes authority."""
        row = self.read(file)
        if task not in {row.get("task"), row.get("associated")}:
            return
        row["seen"] = self.snapshot(task)
        atomic_text(file, "".join(f"{key}={value}\n" for key, value in row.items()))

    def require_fresh(self, row: dict, task: str) -> None:
        if row.get("seen") and row["seen"] != self.snapshot(task):
            plan = resolve_plan_file(self.task_path(task))
            state = helper_command("plan_state.py", str(SCRIPTS / "plan_state.py"))
            raise SessionError(f"plan changed since your last read; run {state} overview {plan} before writing")

    def current_view(self, task: str) -> str:
        # Acquiring authority always returns the bounded state it authorizes.
        # Invalid plans still need to be readable and repairable.
        from plan_state import overview_json, overview_payload
        return overview_json(overview_payload(resolve_plan_file(self.task_path(task)), 800, 4096))

    def recover_dead(self, task: str) -> None:
        """Only a verified dead local runtime with no unfinished tools is reclaimable."""
        from session_runtime import runtime_dead
        for other in self.owners(task):
            row = self.read(other)
            if runtime_dead(row) and not self.busy(other):
                self.write(other, "idle", associated=task, last_task=task)

    def event(self, provider: str, session: str, event: str, *, record: bool) -> bool:
        """Bounded receipts fence identifiable late PostTool events by generation."""
        if not event:
            return True  # Older hosts have no correlation id; creation still needs a reservation.
        file = self.route(provider, session)
        path = file.with_suffix(".events")
        key = hashlib.sha256(event.encode()).hexdigest()
        with self.lock(shared=not record):
            generation = self.read(file).get("generation", "legacy")
            receipts = json.loads(path.read_text()) if path.exists() else {}
            if record:
                receipts.pop(key, None)
                receipts[key] = generation
                atomic_text(path, json.dumps(dict(list(receipts.items())[-128:])))
                return True
            return receipts.get(key) == generation

    def holders(self, file: Path | None, task: str) -> list[Path]:
        return [other for other in self.owners(task) if other != file]

    def holder_summary(self, holders: list[Path]) -> str:
        """Count and newest activity only; holder identities stay private."""
        stamps = [max(path.stat().st_mtime for path in other.parent.glob(other.stem + ".*"))
                  for other in holders]
        hours = (time.time() - max(stamps)) / 3600
        return f"{len(holders)} other session(s), most recent activity {hours:.1f}h ago"

    def exclusive(self, file: Path, task: str) -> None:
        holders = self.holders(file, task)
        if holders:
            raise SessionError(
                f"task '{task}' is reserved by {self.holder_summary(holders)}; its owner must handoff first. "
                "Do not retry bind. If those sessions may be closed, ask the user; only with their "
                f"authorization run the bind adapter with: reclaim {task} --reason \"user confirmed the other sessions are closed\"")

    def pending(self, provider: str, session: str, preferred: str = "", turn: str = "", notice: str = "") -> str:
        file = self.route(provider, session)
        with self.lock():
            row = self.read(file)
            if notice and provider == "claude" and row.get("status") in {"owned", "discussing"}:
                # A task notification is not a user prompt. Claude records its origin
                # after this hook returns, so the next lifecycle event verifies it.
                calls = set(notice.split(","))
                if row.get("notice"):
                    calls |= set(row["notice"].split(","))
                row["notice"] = ",".join(sorted(calls))
                atomic_text(file, "".join(f"{key}={value}\n" for key, value in row.items()))
                return ""
            if not row:
                self.remove_expired_records()
            candidate = row.get("task") or row.get("candidate") or row.get("associated", "")
            if not candidate and preferred:
                self.task_path(preferred)
                candidate = preferred
            self.suspend(file, row, candidate, turn)
            return candidate

    def remove_expired_records(self) -> None:
        """Caller holds the routing lock; a record that holds a task or an unfinished tool never expires."""
        oldest = time.time() - RECORD_LIFETIME_DAYS * 86400
        for file in self.sessions.glob("*/*.state"):
            if file.stat().st_mtime > oldest:
                continue
            try:
                in_use = self.read(file).get("task") or self.busy(file)
            except SessionError:
                continue
            record_files = list(file.parent.glob(file.stem + ".*"))
            if in_use or any(path.stat().st_mtime > oldest for path in record_files):
                continue
            for path in record_files:
                path.unlink()

    def suspend(self, file: Path, row: dict, candidate: str, turn: str = "") -> None:
        """Caller holds the routing lock; a new prompt routes before it acts."""
        # Even an empty pending row identifies a prompt without opting in.
        self.write(file, "pending", task=row.get("task", ""), candidate=candidate,
                   associated=candidate, turn=turn or row.get("turn", ""),
                   **{key: row[key] for key in ("runtime", "seen") if key in row})

    def claim(self, provider: str, session: str, task: str, *, preview: bool = False,
              creating: bool = False, finalize: bool = False, event: str = "", turn: str = "") -> str:
        self.enabled()
        directory = self.task_path(task, exists=not creating)
        event = hashlib.sha256(event.encode()).hexdigest() if event else ""
        if creating and not preview:
            self.create_plan_directory()
        file = self.route(provider, session)
        with self.lock(preview=preview):
            row = self.read(file)
            if finalize:
                if row.get("status") != "creating" or row.get("task") != task:
                    raise SessionError("no matching creation reservation; delayed PostTool cannot claim a plan")
                if row.get("event") and row["event"] != event:
                    raise SessionError("creation event does not match this reservation")
            else:
                if row.get("status") in {"discussing", "waiting", "disabled", "idle"}:
                    raise SessionError("planning lease is not claimable; resolve the current prompt first")
                # After release or handoff the prompt may start a new plan, never take an existing one back.
                starts_new_plan = creating and not resolve_plan_file(directory).is_file()
                if row.get("status") == "inactive" and not starts_new_plan:
                    raise SessionError("planning lease was released for this prompt; create a new task id for separate work")
                current = row.get("task") or row.get("candidate")
                if current and current != task:
                    raise SessionError(f"planning lease conflicts with task: {current}")
                if row.get("status") == "pending" and current:
                    raise SessionError("this prompt has not been routed; bind the task before changing its plan")
            if not preview:
                self.recover_dead(task)
            self.exclusive(file, task)
            if not preview and not (row.get("status") == "owned" and row.get("task") == task):
                from session_runtime import runtime_identity
                self.write(file, "creating" if creating else "owned", task=task, associated=task,
                           event=event, runtime=runtime_identity(), turn=row.get("turn") or turn)
            return str(directory)

    def resolve(self, provider: str, session: str) -> str:
        file = self.route(provider, session)
        row = self.read(file)
        if row.get("status") not in {"owned", "discussing"}:
            return ""
        task = row.get("task") or row.get("associated")
        if not task:
            return ""
        if row.get("task"):
            self.exclusive(file, task)
        return str(self.task_path(task))

    def bind(self, provider: str, session: str, task: str, reason: str = "") -> str:
        self.enabled()
        self.task_path(task)
        file = self.route(provider, session)
        with self.lock():
            row = self.read(file)
            current = blocking_task(row)
            if current and current != task:
                raise SessionError("this session must release/handoff its existing task before binding another")
            if row.get("status") == "discussing" and not reason.strip():
                raise SessionError('planning lease is still "discussing": bind the same task with --reason "user authorization"')
            if row.get("status") in {"owned", "creating"}:
                raise SessionError("planning lease is already owned; use resolve instead of binding again")
            # Unfinished tools of the task this session still reserves continue under
            # the new generation; only another task needs them collected first.
            if self.busy(file) and row.get("task") != task:
                from tool_recovery import recovery_guidance
                raise SessionError("collect unfinished tools before binding a new execution generation"
                                   + turn_end_hint(provider) + recovery_guidance(self, provider, task))
            self.recover_dead(task)
            self.exclusive(file, task)
            from session_runtime import runtime_identity
            view = self.current_view(task)
            self.write(file, "owned", task=task, associated=task, seen=self.snapshot(task),
                       runtime=runtime_identity(), turn=row.get("turn", ""))
        from hook_plan_checks import settled_plan_warning
        reopen = settled_plan_warning(str(self.task_path(task)), str(self.root))
        next_step = f"\n{reopen}" if reopen else ""
        return f"planning task bound for this prompt: {task}\nCurrent plan (read before acting):\n{view}{next_step}"

    def reclaim(self, provider: str, session: str, task: str, reason: str) -> str:
        """User-authorized recovery of a task whose other owners are no longer running."""
        self.enabled()
        self.task_path(task)
        if not reason.strip():
            raise SessionError('reclaim requires --reason "<user authorization>"')
        file = self.route(provider, session)
        with self.lock():
            row = self.read(file)
            current = blocking_task(row)
            if current and current != task:
                raise SessionError("this session must release/handoff its existing task before reclaiming another")
            holders = self.holders(file, task)
            for other in holders:
                # Explicit recovery confirms the previous writers have stopped;
                # retire orphaned receipts as well as authority, fence late posts.
                atomic_text(other.with_suffix(".tools"), "{}")
                self.write(other, "inactive", last_task=task, associated=task)
            atomic_text(file.with_suffix(".tools"), "{}")
            from session_runtime import runtime_identity
            self.write(file, "owned", task=task, associated=task, seen=self.snapshot(task),
                       runtime=runtime_identity(), turn=row.get("turn", ""))
            view = self.current_view(task)
        return f"planning task reclaimed for this prompt: {task}; {len(holders)} other lease(s) made inactive\nCurrent plan:\n{view}"

    def transition(self, provider: str, session: str, verb: str, task: str,
                   generation: str | None = None) -> str:
        file = self.route(provider, session)
        if not valid_task(task):
            raise SessionError("invalid planning task id")
        with self.lock():
            row = self.read(file)
            current = row.get("task") or row.get("candidate") or row.get("associated")
            if generation is not None and row.get("generation", "legacy") != generation:
                return ""
            if verb == "finish" and (row.get("status") != "owned" or row.get("task") != task):
                return ""
            if verb == "finish":
                if generation is not None and row.get("generation", "legacy") != generation:
                    return ""
                # The exclusive routing lock waits for every helper transaction.
                # Revalidate here so a reopen cannot race the earlier Stop read.
                from plan_state import explain_issues, parse_plan, finalizability_issues
                state = parse_plan(resolve_plan_file(self.task_path(task)))
                if not state.phases or any(phase.status != "complete" for phase in state.phases):
                    raise SessionError("plan changed before finalization; restore its current state")
                issues = finalizability_issues(state)
                if issues:
                    raise SessionError("plan is not finalizable: " + explain_issues(issues, plan=state.path))
            if current != task:
                raise SessionError(f"session is not associated with task: {task}")
            if verb in {"release", "clarify"} and row.get("status") == "inactive":
                raise SessionError("planning lease was already relinquished; bind another task directly or start a new task id")
            # A discussion holds no execution reservation, so releasing it lets the prompt move on.
            releasable = {"pending", "waiting", "discussing", "creating"} if verb == "release" else {"pending", "waiting"}
            # A settled plan has no work in progress, so a bind that proved unrelated can be undone.
            if verb == "release" and row.get("status") == "owned" and self.settled(task):
                releasable.add("owned")
            if verb in {"release", "clarify"} and row.get("status") not in releasable:
                raise SessionError("planning lease is not pending; use handoff to relinquish owned work")
            if verb == "discuss":
                busy = self.busy(file)
                if busy and row.get("task") != task:
                    raise SessionError("unfinished tools must complete before entering discussion" + turn_end_hint(provider))
                view = self.current_view(task)
                # Unfinished tools keep the reservation they started under.
                self.write(file, "discussing", task=task if busy else "", associated=task,
                           seen=self.snapshot(task), turn=row.get("turn", ""))
                return f"planning discussion only: {task}; execution needs a new prompt bind or bind --reason\nCurrent plan:\n{view}"
            if verb == "clarify":
                self.write(file, "waiting", task=row.get("task", ""), candidate=task,
                           associated=task, turn=row.get("turn", ""))
                return f"planning candidate preserved: {task}; ask the user now, then wait for their answer."
            if verb == "handoff" and row.get("task") != task:
                raise SessionError("only the owning session can handoff a task")
            if self.busy(file):
                from tool_recovery import recovery_guidance
                raise UnfinishedTools("unfinished tools must complete before relinquishing this task"
                                   + turn_end_hint(provider) + recovery_guidance(self, provider, task))
            self.write(file, "inactive", last_task=task,
                       associated=task if verb == "handoff" else "")
            # Never unlink lock files; another process may still hold that inode.
            return f"planning session {verb}: {task}; other sessions and workspace marker unchanged"

    def yield_turn(self, provider: str, session: str, generation: str, *, ending: bool = False,
                   turn: str = "", observed: float | None = None, runtime: str = "",
                   native_tools_stopped: bool = False) -> None:
        """Release only the inspected generation; never edit plan progress."""
        file = self.route(provider, session)
        if not file.exists():
            return
        with self.lock():
            row = self.read(file)
            if not row or row.get("generation", "legacy") != generation:
                return
            if row.get("status") == "idle":
                return
            if turn and row.get("turn") and row["turn"] != turn:
                return
            if observed is not None and observed < float(row.get("updated", "0")):
                return  # A delayed event created before the current generation.
            if runtime and row.get("runtime") and runtime != row["runtime"]:
                return
            if ending and native_tools_stopped and runtime and runtime == row.get("runtime"):
                from session_runtime import native_tools, remember_native_tools
                pending = self.tools(file)
                native = native_tools(file)
                remaining = {key: value for key, value in pending.items() if native.get(key) != value}
                if remaining != pending:
                    atomic_text(file.with_suffix(".tools"), json.dumps(remaining))
                    remember_native_tools(file, remaining, native)
            if self.busy(file):
                from tool_recovery import recovery_guidance
                raise SessionError("unfinished tools still hold execution authority; collect their results before stopping"
                                   + recovery_guidance(self, provider, row.get("task", "")))
            task = row.get("task") or row.get("candidate") or row.get("associated")
            if not task:
                return
            if row.get("status") == "creating" and not resolve_plan_file(self.task_path(task, exists=False)).is_file():
                # A task whose plan was never written has no work to continue or to resume.
                self.write(file, "inactive", last_task=task)
                return
            if not ending and row.get("status") in {"owned", "creating"}:
                from plan_state import parse_plan
                state = parse_plan(resolve_plan_file(self.task_path(task)))
                unstarted = not state.current_phase and all(p.status == "pending" for p in state.phases)
                if state.issues or (not unstarted and any(p.status not in {"complete", "blocked", "deferred"} for p in state.phases)):
                    raise SessionError("plan changed before yielding; restore and continue its actionable work")
            self.write(file, "idle", associated=task, last_task=task)


_transactions: ContextVar[frozenset[Path]] = ContextVar("plan_transactions", default=frozenset())

RECORD_FILES = {"decisions.md", "findings.md", "history.md"}
EDIT_RECORD_OPS = {"decision-supersede", "decisions-compact", "decisions-consolidate", "archive-phase", "compact-oldest", "archive-entry"}
EDIT_FILE_OPS = {"entry-append", "entry-replace", "entry-remove", "section-replace"}
EDIT_ADVANCE_OPS = {"phase-add", "phase-update", "phase-move", "phase-remove",
                    "item-add", "item-update", "item-move", "item-remove",
                    "reopen", "resume", "pause", "handoff-write", "handoff-clear"}


def edit_operation_class(command: str, file: str = "", dry_run: bool = False) -> str:
    if dry_run:
        return "read"
    if command in EDIT_RECORD_OPS or (command in EDIT_FILE_OPS and file in RECORD_FILES):
        return "record"
    return "advance"


def authorize_edit(plan: Path, command: str, file: str = "", dry_run: bool = False) -> None:
    who = identity()
    if who and edit_operation_class(command, file, dry_run) == "advance":
        store = store_for_plan(plan)
        if store.read(store.route(*who)).get("status") == "discussing":
            raise SessionError("discussion does not authorize execution edits; bind with --reason")


def workspace_store(plan: Path) -> SessionStore | None:
    """The workspace whose tmp/plan-files holds this plan, also when its tmp links to storage elsewhere."""
    directory = plan.absolute().parent
    starts = [directory.parent.parent.parent, Path.cwd(), directory]
    declared = os.environ.get("PWF_PROJECT_ROOT")
    if declared:
        starts.insert(0, Path(declared))
    for start in starts:
        root = project_root(start)
        held = planning_root(root) / directory.name
        # A bind mount gives one directory two physical paths, so compare the directories themselves.
        if held.is_dir() and directory.is_dir() and held.samefile(directory):
            return SessionStore(root)
    return None


def store_for_plan(plan: Path) -> SessionStore:
    """The session records that decide who may write this plan."""
    store = workspace_store(plan)
    if store:
        return store
    directory = plan.absolute().parent
    if directory.parent.name == "plan-files":
        raise SessionError(f"cannot tell which workspace owns {plan}; run this from the workspace root whose "
                           "tmp/plan-files holds that task, or set PWF_PROJECT_ROOT to it")
    return SessionStore(project_root(directory))


@contextmanager
def plan_transaction(plan: Path):
    """Lock and authorize a complete read/modify/write, including direct callers."""
    held = _transactions.get()
    if plan.resolve() in held:
        yield
        return
    store = store_for_plan(plan)
    plan = plan.resolve()
    who = identity()
    file = store.route(*who) if who else None
    before = store.read(file) if file else {}
    with store.lock(shared=True):
        plan.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(plan.parent / ".plan-edit.lock", os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, "r+") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            if conflicting_plan_files(plan):
                raise SessionError("PLAN_FILENAME_CONFLICT: preserve and reconcile plan.md and tasks.md before writing")
            row = store.read(file) if file else {}
            if {k: v for k, v in before.items() if k != "seen"} != {k: v for k, v in row.items() if k != "seen"}:
                raise SessionError("session ownership changed while waiting; re-read the current prompt and plan")
            owners = store.owners(plan.parent.name)
            if owners and (file is None or owners != [file]):
                raise SessionError("plan is reserved by another session; explicit --plan does not grant ownership")
            if row.get("task") and (row.get("task") != plan.parent.name
                                    or row.get("status") not in {"owned", "discussing"}):
                raise SessionError("bind the current prompt before modifying its plan")
            if row.get("candidate") and not row.get("task"):
                raise SessionError("resolve the pending candidate before modifying a plan")
            if row.get("status") in {"inactive", "disabled"}:
                raise SessionError("this session relinquished its plan; explicitly bind before writing again")
            if row.get("status") == "idle":
                raise SessionError("execution authority was yielded; explicitly bind and read the current plan before writing")
            if row.get("associated") and row["associated"] != plan.parent.name:
                raise SessionError("this plan is outside the current discussion or execution scope")
            store.require_fresh(row, plan.parent.name)
            token = _transactions.set(held | {plan})
            try:
                yield
                if file:
                    store.remember_read(file, plan.parent.name)
            finally:
                _transactions.reset(token)


def guarded(operation):
    @wraps(operation)
    def wrapped(plan, *args, **kwargs):
        with plan_transaction(Path(plan)):
            who = identity()
            if who:
                store = store_for_plan(Path(plan))
                if store.read(store.route(*who)).get("status") == "discussing":
                    raise SessionError("discussion does not authorize execution checkpoints; bind with --reason")
            # Recovery compares the plan with the state the archive left, so it runs before this write.
            if (Path(plan).parent / ARCHIVE_JOURNAL).is_file():
                from plan_edit import EditError, recover_transaction
                try:
                    recover_transaction(Path(plan))
                except EditError as error:
                    raise SessionError(str(error)) from error
            return operation(plan, *args, **kwargs)
    return wrapped


def active_plan(root: Path | None = None) -> Path:
    who = identity()
    if who is None:
        raise SessionError("no planning session identity; pass an explicit --plan for an unowned offline plan")
    directory = SessionStore(root or project_root()).resolve(*who)
    if not directory:
        raise SessionError("this session owns no plan for this prompt; bind its task or pass an explicit --plan")
    return resolve_plan_file(Path(directory))


def candidate_context(store: SessionStore, task: str, adapter: str, compact: bool) -> str:
    plan = resolve_plan_file(store.task_path(task))
    from plan_state import section_or_empty
    goal, task_identity = section_or_empty(plan, "Goal")[:700], section_or_empty(plan, "Task Identity")[:700]
    from hook_runtime import shell_quote
    root_arg, adapter_arg = shell_quote(str(store.root)), shell_quote(adapter)
    skill, target = shell_quote(str(SCRIPTS.parent / "SKILL.md")), shell_quote(str(plan))
    state_path = shell_quote(str(SCRIPTS / "plan_state.py"))
    command = f"PWF_PROJECT_ROOT={root_arg} {bind_command(Path(adapter), adapter_arg)}"
    state = helper_command("plan_state.py", state_path)
    # Bind cannot succeed while another lease holds the task; say so up front
    # instead of offering a bind the agent would retry forever.
    who = identity()
    from session_runtime import runtime_dead
    holders = [holder for holder in store.holders(store.route(*who), task)
               if not (runtime_dead(store.read(holder)) and not store.busy(holder))] if who else []
    reserved = (f"RESERVED: task '{task}' is held by {store.holder_summary(holders)}, so bind will fail; do not retry it. "
                f"For SAME, run `{command} clarify {task}` and ask the user whether those sessions are closed. Only with their authorization run "
                f"`{command} reclaim {task} --reason \"user confirmed the other sessions are closed\"`, which makes the other leases inactive and binds this session.\n"
                if holders else "")
    settled = ("Every phase of this plan is settled: new work under it needs bind, then the reopen command that bind prints; "
               "unrelated work needs release.\n" if store.settled(task) else "")
    if compact:
        return (f"[plan-files] Candidate task '{task}'; text-only chat may yield without routing. Before tools, read {skill} and classify the request.\n{reserved}{settled}"
                f"Run {command} <verb> {task}: SAME=bind, DIFFERENT=release, AMBIGUOUS=clarify, DISCUSSION ONLY=discuss. "
                "Run it as its own call; only read-only commands may follow it. "
                f"Naming this plan without saying clearly which work is AMBIGUOUS. Never release continuing work.\nGoal: {goal[:180]}")
    return ("[plan-files] OWNERSHIP ACTION REQUIRED for this prompt (not an external blocker). Classify the latest request and run its command, as its own call, before other tools.\n"
            f"{reserved}{settled}"
            f"- SAME (this plan's own work: continue it, finish it, or its recorded next step; implementation counts even after research): `{command} bind {task}`.\n"
            f"- DIFFERENT (a separate goal; citing this plan as background is not continuing it): first `{command} release {task}`; it releases only your session.\n"
            f"- AMBIGUOUS (it names this plan but you cannot tell which work, e.g. something the plan does not record like \"what I said yesterday\", or it could be this plan or separate work): "
            f"`{command} clarify {task}`, then ask and wait. It keeps the candidate and blocks work; do not release it. Asking costs one turn; binding the wrong work changes code.\n"
            f"- DISCUSSION ONLY (a question about this plan, this workflow, or your own behavior, with no implementation): `{command} discuss {task}`; it answers and stops cleanly with execution still gated.\n"
            f"Read {skill} once this session before operational work, even if its rules are in your context: the gate observes tool calls, and loading the skill with the host's Skill tool counts. Reading it is allowed before bind.\n"
            f"After bind: `{state} overview {target}`, then only needed targeted reads; if restore.ok is false, `{state} restore-check {target}`. Reconcile user-authorized scope changes before implementation. After release, continue separately. Never release merely to bypass a gate.\n\n"
            f"Candidate '{task}' is not owned for this prompt: a previous prompt's bind does not carry forward. Non-goals still apply unless the user supersedes them.\n\n"
            f"## Task Identity\n{task_identity}\n\n## Goal\n{goal}")


ADAPTER_USAGE = """usage: <bind adapter> <verb> ...
  bind <task-id> [--reason "<user authorization>"]  this prompt continues that plan's work
  discuss <task-id>                                 answer about the plan; execution stays gated
  clarify <task-id>                                 keep the candidate, ask the user, wait
  release <task-id>                                 drop the pending candidate; the request is separate work
  handoff <task-id>                                 give owned work to another session
  reclaim <task-id> --reason "<user confirmation>"  take a task whose other sessions are closed
  resolve                                           print the plan directory this prompt owns
  tools <task-id> --command '<rejected command>'    rejected-call recovery
A new plan needs no verb: write its plan.md, findings.md and decisions.md; the first write reserves the task.
"""
ROUTING_VERBS = {"bind", "reclaim", "release", "clarify", "discuss", "handoff"}


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        raise SessionError("usage: session-state.sh <operation> [arguments]")
    op, *args = args
    if op in {"-h", "--help", "help"}:
        print(ADAPTER_USAGE, end="")
        return 0
    if op in ROUTING_VERBS and not args:
        raise SessionError(f"{op} needs a task id\n{ADAPTER_USAGE}")
    if op in {"session-id", "event-id"}:
        value = json.load(sys.stdin)
        keys = ("session_id", "sessionId") if op == "session-id" else ("tool_use_id", "toolUseId", "tool_call_id", "toolCallId")
        value = next((value[k] for k in keys if isinstance(value, dict) and value.get(k)), "")
        if not isinstance(value, str) or (op == "session-id" and not SESSION_RE.fullmatch(value)):
            return 1
        print(value, end="")
        return 0
    store = SessionStore(project_root())
    output = ""
    if op == "candidate-context":
        output = candidate_context(store, args[0], args[1], "--compact" in args)
    elif op in {"tools", "ack-rejected"}:
        import argparse
        from tool_recovery import recover
        parser = argparse.ArgumentParser(prog=op)
        parser.add_argument("task")
        parser.add_argument("--command", required=True)
        if op == "ack-rejected":
            for option in ("receipt", "generation", "reason"):
                parser.add_argument("--" + option, required=True)
        options = vars(parser.parse_args(args))
        who = identity()
        if who is None:
            raise SessionError("no verified planning session identity is available")
        output = recover(store, *who, **options)
    elif op == "resolve" and len(args) < 2:
        # Adapter form `resolve [task]`, which ownership errors recommend.
        who = identity()
        if who is None:
            raise SessionError("no verified planning session identity is available")
        output = store.resolve(*who)
        if not output:
            raise SessionError("this session owns no plan for this prompt; follow the routing guidance")
    elif op in ROUTING_VERBS:
        who = identity()
        if who is None:
            raise SessionError("no verified planning session identity is available")
        reason = args[2] if len(args) == 3 and args[1] == "--reason" else ""
        output = (store.bind(*who, args[0], reason) if op == "bind"
                  else store.reclaim(*who, args[0], reason) if op == "reclaim"
                  else store.transition(*who, op, args[0]))
    else:
        provider, session = args[:2]
        file = store.route(provider, session)
        if op == "pending":
            output = store.pending(provider, session, args[2] if len(args) > 2 else "", os.environ.get("PWF_TURN_ID", ""),
                                   os.environ.get("PWF_NOTICE", ""))
        elif op in {"claim", "reserve", "created"}:
            output = store.claim(provider, session, args[2], preview="--dry-run" in args,
                                 creating=op == "reserve", finalize=op == "created",
                                 event=args[args.index("--event") + 1] if "--event" in args else "",
                                 turn=os.environ.get("PWF_TURN_ID", ""))
        elif op == "resolve":
            output = store.resolve(provider, session)
        elif op == "finish":
            store.transition(provider, session, "finish", args[2], args[3] if len(args) > 3 else None)
        elif op in {"yield", "end-session"}:
            store.yield_turn(provider, session, args[2], ending=op == "end-session", turn=os.environ.get("PWF_TURN_ID", ""))
        elif op == "health":
            row = store.read(file)
            if row.get("task"):
                store.exclusive(file, row["task"])
                store.task_path(row["task"], exists=row["status"] in {"owned", "discussing"})
        elif op == "route-status":
            output = store.read(file).get("status", "")
        elif op == "generation":
            output = store.read(file).get("generation", "legacy")
        elif op == "event-current":
            row = store.read(file)
            turn = os.environ.get("PWF_TURN_ID", "")
            return 1 if turn and row.get("turn") and turn != row["turn"] else 0
        elif op == "owned-task":
            output = store.read(file).get("task", "")
        elif op == "repair-path":
            row = store.read(file)
            if row.get("task") and row["status"] in {"owned", "discussing", "creating"}:
                store.exclusive(file, row["task"])
                output = str(store.task_path(row["task"], exists=False))
        elif op == "pending-candidate":
            row = store.read(file)
            output = (row.get("candidate") or row.get("associated", "")) if row.get("status") in {"pending", "waiting", "idle"} else ""
        elif op == "cache":
            row = store.read(file)
            if row.get("status") == "owned":
                generation = row.get("generation")
                output = str(file.with_suffix(f".{generation}.hook-state" if generation else ".hook-state"))
        elif op == "stop-state":
            generation = store.read(file).get("generation")
            output = str(file.with_suffix(f".{generation}.hook-state.stop" if generation else ".hook-state.stop"))
        elif op == "awaits-notification":
            return 0 if store.awaits_notification(provider, file) else 1
        elif op in {"event-record", "event-check"}:
            return 0 if store.event(provider, session, args[2], record=op == "event-record") else 1
        elif op == "feedback-file":
            output = str(feedback_path(str(file)))
        elif op in {"skill-loaded", "routing-required"}:
            marker, mode = file.with_suffix(f".{op}"), args[2] if len(args) > 2 else "check"
            if mode == "check":
                return 0 if marker.is_file() else 1
            with store.lock():
                if mode == "mark":
                    if op == "routing-required" and not file.is_file():
                        return 1
                    marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    marker.touch(mode=0o600)
                elif mode == "clear":
                    marker.unlink(missing_ok=True)
                else:
                    raise SessionError("invalid marker operation")
        else:
            raise SessionError(f"unknown session operation: {op}")
    if output:
        print(output, end="")
    return 0


def cli() -> int:
    try:
        return main()
    except (SessionError, OSError, ValueError, IndexError, subprocess.SubprocessError) as error:
        print(f"plan-files: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(cli())

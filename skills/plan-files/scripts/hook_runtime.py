# skill: internal (run by hooks and adapters, not by the agent)
"""Process-level helpers shared by the in-process hook policies."""
from __future__ import annotations

from contextlib import contextmanager, redirect_stderr, redirect_stdout
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import time
import traceback
from typing import NamedTuple

SCRIPTS = Path(__file__).resolve().parent
SKILL_DIR = SCRIPTS.parent
LOG_MAX_BYTES = 2 * 1024 * 1024
LOG_KEEP_BYTES = 1024 * 1024


class CliResult(NamedTuple):
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    @property
    def output(self) -> str:
        """Stdout as a shell `$(...)` captures it."""
        return self.stdout.rstrip("\n")


def _module(name: str):
    """Import a skill script once, under the name other modules already use for it."""
    if name == "maintenance-tool-allowed":
        from session_runtime import classifier
        return classifier()
    if name not in sys.modules:
        __import__(name)
    return sys.modules[name]


def run_cli(name: str, *args: str, stdin: str = "") -> CliResult:
    """Run a skill script's command line in this process, with its exit code and output."""
    module = _module(name)
    stdout, stderr = io.StringIO(), io.StringIO()
    saved_argv, saved_stdin = sys.argv, sys.stdin
    sys.argv = [str(SCRIPTS / f"{name}.py"), *args]
    sys.stdin = io.StringIO(stdin)
    try:
        with redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                code = module.cli() if hasattr(module, "cli") else module.main()
            except SystemExit as exit_request:
                code = exit_request.code
                if isinstance(code, str):
                    print(code, file=sys.stderr)
                    code = 1
            except Exception as error:  # noqa: BLE001 - see "Failure policy" in references/routing-and-hooks.md
                log_failure(name, os.environ.get("PWF_SESSION_ADAPTER", "unknown"), error)
                traceback.print_exc()
                code = 1
    finally:
        sys.argv, sys.stdin = saved_argv, saved_stdin
    return CliResult(code or 0, stdout.getvalue(), stderr.getvalue())


def state(*args: str, stdin: str = "") -> CliResult:
    return run_cli("session_state", *args, stdin=stdin)


def classify(*args: str, stdin: str = "") -> CliResult:
    return run_cli("maintenance-tool-allowed", *args, stdin=stdin)


def plan_state(*args: str) -> CliResult:
    return run_cli("plan_state", *args)


@contextmanager
def preserved_process_state():
    """Keep a policy's chdir and environment changes out of the code that called it."""
    environment = dict(os.environ)
    directory = os.getcwd()
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(environment)
        os.chdir(directory)


def enter_project_root() -> None:
    """Make the resolved workspace root the cwd and every state call's project root."""
    from session_state import project_root
    try:
        os.chdir(project_root(Path(os.getcwd())))
    except OSError:
        pass
    os.environ["PWF_PROJECT_ROOT"] = os.getcwd()


def shell_cwd() -> str:
    """Bash's $PWD: the inherited logical path while it still names the cwd, else the physical cwd."""
    logical = os.environ.get("PWD", "")
    try:
        if os.path.isabs(logical) and os.path.samefile(logical, "."):
            return logical
    except OSError:
        pass
    return os.getcwd()


def planning_disabled() -> bool:
    from session_state import planning_disabled as disabled
    return disabled(Path.cwd())


def plan_file(plan_dir: str | Path) -> str:
    from plan_paths import resolve_plan_file
    return str(resolve_plan_file(Path(plan_dir)))


def script_path(name: str) -> str:
    return str(SKILL_DIR / "scripts" / name)


def doc_path(relative: str) -> str:
    return str(SKILL_DIR / relative)


def global_command(name: str, target: str) -> str:
    """NAME when PATH runs exactly TARGET through it, else an empty string."""
    found = shutil.which(name)
    if found and os.path.realpath(found) == os.path.realpath(target):
        return name
    return ""


def helper_command(name: str) -> str:
    path = script_path(name)
    return global_command(name, path) or f"python3 {shell_quote(path)}"


def bind_command(provider: str, bind_tool: str) -> str:
    return global_command(f"pwf-bind-{provider}", bind_tool) or f"bash {shell_quote(bind_tool)}"


SHELL_SPECIAL = set(" !\"$&'()*,;<>?[\\]^`{|}")
ANSI_C_ESCAPES = {"\x1b": "\\E", "\a": "\\a", "\v": "\\v", "\b": "\\b", "\f": "\\f", "\n": "\\n",
                  "\r": "\\r", "\t": "\\t", "\\": "\\\\", "'": "\\'"}


def unprintable(character: str) -> bool:
    if character.isascii():
        return not " " <= character <= "~"
    import unicodedata
    return unicodedata.category(character) in {"Cc", "Zl", "Zp", "Cs"}


def shell_quote(value: str) -> str:
    """Bash `printf %q` spelling in a UTF-8 locale, so copy-runnable commands in messages stay byte-identical."""
    if not value:
        return "''"
    if any(unprintable(character) for character in value):
        return ansi_c_quote(value)
    quoted = []
    for index, character in enumerate(value):
        previous = value[index - 1] if index else ""
        if (character in SHELL_SPECIAL or (index == 0 and character == "#")
                or (character == "~" and (index == 0 or previous in ":="))):
            quoted.append("\\")
        quoted.append(character)
    return "".join(quoted)


def ansi_c_quote(value: str) -> str:
    """Bash spells a word holding any unprintable character as one $'...' string."""
    quoted = ["$'"]
    for character in value:
        if character in ANSI_C_ESCAPES:
            quoted.append(ANSI_C_ESCAPES[character])
        elif unprintable(character):
            quoted.extend(f"\\{byte:03o}" for byte in character.encode("utf-8", "surrogatepass"))
        else:
            quoted.append(character)
    quoted.append("'")
    return "".join(quoted)


def privacy_key(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def utc_timestamp() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def log_dir() -> Path | None:
    """This machine's hook log directory for the root in cwd, when that root accepts state."""
    from machine_state import hook_log_dir
    root = Path(os.getcwd())
    if not (root / ".plan-files").exists() and not (root / "tmp/plan-files").is_dir() and not (root / ".git").exists():
        return None
    directory = hook_log_dir(root)
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    return directory


class LockedLog:
    """Append-only hook log shared by parallel hook processes; a run that finds it too long keeps its newest lines."""

    def __init__(self, name: str):
        directory = log_dir()
        self.path = directory / name if directory else None
        self.timestamp = utc_timestamp()
        if self.path is None:
            return
        # A log that cannot be rotated or written never changes a hook decision.
        try:
            if self.path.stat().st_size > LOG_MAX_BYTES:
                self.rotate()
        except OSError:
            pass

    def rotate(self) -> None:
        with self._locked():
            newest = self.path.read_bytes()[-LOG_KEEP_BYTES:]
            whole_lines = newest.partition(b"\n")[2]
            temporary = self.path.with_name(self.path.name + ".tmp")
            temporary.write_bytes(whole_lines)
            os.replace(temporary, self.path)

    @contextmanager
    def _locked(self):
        with open(f"{self.path}.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def raw(self, text: str) -> None:
        if self.path is None:
            return
        try:
            with self._locked(), open(self.path, "a") as log:
                log.write(text)
        except OSError:
            pass

    def __call__(self, message: str) -> None:
        self.raw(f"[{self.timestamp}] {message}\n")


def log_failure(event: str, provider: str, error: Exception) -> None:
    """Record a hook's own failure by type and place; its message could quote private input."""
    frame = traceback.extract_tb(error.__traceback__)[-1]
    with preserved_process_state():
        enter_project_root()
        LockedLog("hook-failures.log")(f"event={event} provider={provider} error={type(error).__name__} "
                                       f"at={os.path.basename(frame.filename)}:{frame.lineno}")


def json_text(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def context_output(event: str, context: str) -> str:
    return json_text({"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}})

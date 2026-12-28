#!/usr/bin/env python3
# skill: internal (run by hooks and adapters, not by the agent)
"""Classify planning tool calls and extract deterministic plan targets.

Read operations may inspect the project. Plan maintenance is recognized from
the tool input itself rather than from a particular mutation tool name. The
optional extraction modes support prompt candidate routing and mutation-time
session ownership without trusting incidental plan prose.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sys
from pathlib import Path
from typing import NamedTuple

from global_commands import BIND_COMMANDS, HELPER_COMMANDS, installed
from plan_paths import PLAN_FILENAMES, resolve_plan_file
from shell_commands import CHANGE, READ, command_effect, shell_text

from session_state import (RECORD_FILES as PLAN_RECORD_FILES, EDIT_RECORD_OPS,
                           EDIT_FILE_OPS, EDIT_ADVANCE_OPS, edit_operation_class)


QUESTION_TOOLS = {"askuserquestion", "ask_user_question", "ask_question", "request_user_input",
                  "request_user_input_async"}
# Host checklists shown to the user (Claude, Codex, agy, Copilot); they write no file or system state.
CHECKLIST_TOOLS = {"todowrite", "taskcreate", "taskupdate", "update_plan", "update_steps", "manage_todo_list"}
CONVERSATION_TOOLS = QUESTION_TOOLS | CHECKLIST_TOOLS
# Host tools that only load text into the conversation, under names that hold no read verb.
CONTEXT_TOOLS = {"lsp", "skill"}
BACKGROUND_FLAGS = ("background", "is_background", "run_in_background")
# Tools that start a subagent; the subagent's own calls are judged one by one.
DELEGATION_TOOLS = {"agent", "spawn_agent", "task"}


READ_TOOL_PREFIXES = (
    "read",
    "get_",
    "find_",
    "list_",
    "search_",
    "inspect_",
    "rg",
    "grep",
    "cat",
)
# Redirections that cannot write observable state.
DISCARD_REDIRECTS = ("2>/dev/null", "2>&1", "&>/dev/null", ">/dev/null", "2> /dev/null", "> /dev/null")
# Control operators that separate one command from the next, recognized only
# outside quotes.
SEGMENT_OPERATOR_CHARS = "&|;\n"
# Read intent anywhere in the name, not only at its start: `jira_search` and
# `get_pull_request` are reads that the prefix list alone classified as unknown
# writes, so every gated state refused them.
READ_TOOL_TOKENS = {
    "cat",
    "describe",
    "diff",
    "exists",
    "fetch",
    "find",
    "get",
    "glob",
    "grep",
    "inspect",
    "list",
    "load",
    "lookup",
    "ls",
    "peek",
    "query",
    "read",
    "rg",
    "search",
    "show",
    "stat",
    "summarize",
    "view",
}
MUTATION_TOOL_TOKENS = {
    "create",
    "delete",
    "edit",
    "insert",
    "move",
    "patch",
    "remove",
    "rename",
    "replace",
    "write",
}
# A write verb beside a read verb makes the call a write: `search_and_replace`
# and `create_from_search` must not read as reads. Kept separate from
# MUTATION_TOOL_TOKENS so widening the read veto cannot widen what the
# PostToolUse counters call an operational mutation.
READ_VETO_TOKENS = MUTATION_TOOL_TOKENS | {
    "add",
    "append",
    "apply",
    "close",
    "commit",
    "merge",
    "modify",
    "post",
    "publish",
    "push",
    "send",
    "set",
    "submit",
    "update",
    "upload",
}
SHELL_TOOL_NAMES = {
    "bash",
    "shell",
    "terminal",
    "exec",
    "exec_command",
    "run_command",
    "run_terminal_cmd",
    "run_terminal_command",
}
EVIDENCE_TOOL_TOKENS = {
    "check",
    "click",
    "monitor",
    "poll",
    "screenshot",
    "test",
    "verify",
    "wait",
}
EVIDENCE_COMMAND_RE = re.compile(
    r"(^|\s)(pytest|unittest|make\s+(?:test|check)|npm\s+(?:test|run\s+test)|"
    r"pnpm\s+(?:test|run\s+test)|yarn\s+test|cargo\s+test|go\s+test|"
    r"mvn\s+test|gradle\s+test)(\s|$)",
    re.IGNORECASE,
)
TASK_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
TEXT_PLAN_PATH_RE = re.compile(
    r"(?P<path>(?:[A-Za-z]:)?[^\s\"'`<>|]*?tmp[\\/]+plan(?:-with)?-files[\\/]"
    r"[A-Za-z0-9._-]+[\\/]+[^\s\"'`<>|]*?\.md)"
    r"(?=$|[\s\"'`<>|)\]},;:]|[.!?](?:\s|$))"
)


def name_tokens(name: str) -> set[str]:
    """Every word in a tool name, split on separators and on camelCase."""
    tokens: set[str] = set()
    for part in re.split(r"[^A-Za-z0-9]+", name):
        if not part:
            continue
        tokens.add(part.lower())
        for piece in re.findall(r"[A-Z]+(?![a-z])|[A-Z][a-z0-9]*|[a-z0-9]+", part):
            tokens.add(piece.lower())
    return tokens


def names_read_tool(simple_name: str) -> bool:
    """True when the tool's own name states that it reads.

    A read token anywhere in the name counts, not only at its start, unless a
    write verb sits beside it. The veto also applies to the historical prefix
    list, which read `search_and_replace` and `get_and_delete` as reads.
    """
    tokens = name_tokens(simple_name)
    if tokens & READ_VETO_TOKENS:
        return False
    if simple_name.lower().startswith(READ_TOOL_PREFIXES):
        return True
    return bool(tokens & READ_TOOL_TOKENS)


def simple_tool_name(payload: dict) -> str:
    """The tool's own name, without its MCP server or function namespace, in the host's spelling."""
    name = str(payload.get("tool_name") or payload.get("toolName") or "")
    return name.rsplit("__", 1)[-1].rsplit(".", 1)[-1]


def only_reads_or_converses(payload: dict) -> bool:
    """The tool's name shows that it reads, loads context or talks to the user."""
    name = simple_tool_name(payload)
    return name.lower() in CONVERSATION_TOOLS | CONTEXT_TOOLS or names_read_tool(name)


def strings(value: object):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)


def inside(path: str, plan_dir: Path) -> bool:
    candidate = path if os.path.isabs(path) else os.path.join(os.getcwd(), path)
    candidate = os.path.realpath(candidate)
    root = str(plan_dir)
    return candidate == root or candidate.startswith(root + os.sep)


PATH_KEYS = {
    "path",
    "file",
    "file_path",
    "filepath",
    "relative_path",
    "target",
    "target_path",
}
PATH_LIST_KEYS = {"paths", "files", "targets", "target_paths"}


def explicit_paths(value: object, directory: str) -> list[str]:
    """Return explicit path-like fields recursively, independent of tool name, as absolute paths."""
    paths: list[str] = []
    if isinstance(value, dict):
        for key, child in value.items():
            key_lower = str(key).lower()
            if key_lower in PATH_KEYS and isinstance(child, str):
                # Serena's relative_path starts at the project root, wherever the session's shell stands.
                base = os.getcwd() if key_lower == "relative_path" else directory
                paths.append(os.path.join(base, child))
            elif key_lower in PATH_LIST_KEYS and isinstance(child, list):
                paths.extend(os.path.join(directory, item) for item in child if isinstance(item, str))
            else:
                paths.extend(explicit_paths(child, directory))
    elif isinstance(value, list):
        for child in value:
            paths.extend(explicit_paths(child, directory))
    return paths


def patch_paths(tool_input: object) -> list[str]:
    """Find apply-patch target markers anywhere in the tool input strings."""
    paths: list[str] = []
    for text in strings(tool_input):
        paths.extend(
            path.strip()
            for path in re.findall(
                r"^\*\*\* (?:(?:Update|Add|Delete) File|Move to): (.+)$", text, re.MULTILINE
            )
        )
    return paths


def mutation_targets(tool_input: object, directory: str) -> list[str]:
    """Collect recognizable writable targets as absolute paths, without depending on tool identity."""
    patched = [os.path.join(directory, path) for path in patch_paths(tool_input)]
    return list(dict.fromkeys(explicit_paths(tool_input, directory) + patched))


def text_plan_paths(value: object) -> list[str]:
    """Extract exact plan Markdown path tokens from strings in a payload."""
    paths: list[str] = []
    for text in strings(value):
        normalized = text.replace("\\", "/")
        paths.extend(match.group("path") for match in TEXT_PLAN_PATH_RE.finditer(normalized))
    return list(dict.fromkeys(paths))


REQUIRED_PLAN_FILES = {*PLAN_FILENAMES, "findings.md", "decisions.md"}


def plan_id_for_path(path: str, project_root: Path, allow_new: bool = True) -> str | None:
    """Resolve a path under this project's plan root and return its task id."""
    cleaned = path.strip().lstrip("([{=:").rstrip(")]},;:")
    candidate = Path(cleaned)
    if not candidate.is_absolute():
        candidate = project_root / candidate
    candidate = Path(os.path.realpath(candidate))
    plan_root = project_root / "tmp" / "plan-files"
    plan_root = Path(os.path.realpath(plan_root))
    try:
        relative = candidate.relative_to(plan_root)
    except ValueError:
        return None
    if len(relative.parts) < 2 or candidate.suffix.lower() != ".md":
        return None
    task_id = relative.parts[0]
    if not TASK_ID_RE.fullmatch(task_id) or task_id in {".", "..", ".sessions"}:
        return None
    # A task is a recognized mutation target once its plan.md already
    # exists on disk, OR when this write is itself creating one of the three
    # required plan files for a brand-new task — plan.md necessarily doesn't
    # exist yet precisely because this very call is the one creating it.
    # Without this second branch, a new plan's very first Write is never
    # auto-claimed (plan.md can't already exist before it's written), so the
    # session stays unowned until some later edit happens to touch an
    # already-existing file — silently defeating auto-claim for exactly the
    # moment it matters most: task creation.
    if resolve_plan_file(plan_root / task_id).is_file():
        return task_id
    if allow_new and candidate.name.lower() in REQUIRED_PLAN_FILES:
        return task_id
    return None


def plan_ids(paths: list[str], project_root: Path, allow_new: bool = True) -> set[str]:
    return {
        task_id
        for path in paths
        if (task_id := plan_id_for_path(path, project_root, allow_new)) is not None
    }


def shell_changes_directory(tool_input: object) -> bool:
    return re.search(r"(^|[;&|(]\s*)(?:builtin\s+)?(cd|pushd)\b", shell_command_text(tool_input)) is not None


def shell_has_mutation_intent(tool_input: object) -> bool:
    command = ""
    if isinstance(tool_input, dict):
        command = tool_input.get("command") or tool_input.get("cmd") or ""
    elif isinstance(tool_input, str):
        command = tool_input
    if not isinstance(command, str):
        return False
    if patch_paths(tool_input):
        return True
    segments = shell_segments(command)
    if segments is not None:
        # Judge the programs each segment runs, so a quoted grep pattern such as
        # "rm -r\|x" is data, not a command.
        return any(_segment_has_mutation_intent(segment) for segment in segments)
    # Unlexable text: scan it raw, which errs toward reporting a write.
    # `FOO=1 rm -rf x` runs rm. Anchoring the verb to the start of a segment
    # without stepping over assignments let an env prefix hide it, the same
    # blind spot _command_start closes for the read-only test.
    prefix = r"(^|[;&|]\s*)(?:env\s+)?(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*"
    mutation_command = re.compile(
        prefix + r"(apply_patch|cp|install|mv|rm|touch|truncate|tee|chmod|chown)\b"
        r"|" + prefix + r"(sed|perl)\b[^\n;&|]*\s-[A-Za-z]*i[A-Za-z]*\b"
        r"|(^|[^<>])>{1,2}(?!=)",
        re.IGNORECASE,
    )
    return mutation_command.search(command) is not None


MUTATION_COMMANDS = {"apply_patch", "cp", "install", "mv", "rm", "touch", "truncate", "tee", "chmod", "chown"}


def _segment_has_mutation_intent(segment: Segment) -> bool:
    if re.search(r">{1,2}(?!=)", _unquoted_redirects(segment)):
        return True
    if any(shell_has_mutation_intent(command) for command in segment.substitutions):
        return True
    return _changes_named_files(_command_words(segment))


def _changes_named_files(words: list[str]) -> bool:
    """The command runs a program that changes the files it names, such as `mv` or `sed -i`."""
    start = _command_start(words)
    if start is None:
        return False
    executable = os.path.basename(words[start]).lower()
    if executable in MUTATION_COMMANDS:
        return True
    in_place = any(re.match(r"-[A-Za-z]*i", word) or word.startswith("--in-place") for word in words[start + 1:])
    return executable in {"sed", "perl"} and in_place


def is_mutation_tool(tool_name: str, tool_input: object) -> bool:
    simple_name = tool_name.lower().rsplit("__", 1)[-1]
    if simple_name in SHELL_TOOL_NAMES:
        return shell_has_mutation_intent(tool_input)
    tokens = set(re.split(r"[^a-z0-9]+", simple_name))
    return bool(tokens & MUTATION_TOOL_TOKENS)


def payload_tool_input(payload: dict) -> object:
    if "tool_input" in payload:
        return payload.get("tool_input")
    return payload.get("toolInput")


def print_single_plan_id(ids: set[str]) -> int:
    if len(ids) == 1:
        sys.stdout.write(next(iter(ids)))
        return 0
    return 2 if ids else 1


def extract_prompt_plan_id(payload: dict, project_root: Path) -> int:
    prompt_values = [
        payload.get("prompt"),
        payload.get("transformedPrompt"),
        payload.get("transformed_prompt"),
    ]
    paths = text_plan_paths([value for value in prompt_values if isinstance(value, str)])
    return print_single_plan_id(plan_ids(paths, project_root))


def extract_mutation_plan_id(payload: dict, project_root: Path) -> int:
    tool_name = str(payload.get("tool_name") or payload.get("toolName") or "")
    tool_input = payload_tool_input(payload)
    if not is_mutation_tool(tool_name, tool_input):
        return 1
    shell = tool_name.lower().rsplit("__", 1)[-1] in SHELL_TOOL_NAMES
    targets = write_targets(payload)
    if shell and not targets:
        directory = call_directory(payload)
        targets = [path for path in redirect_targets(tool_input, directory) if plan_id_for_path(path, project_root)]
        # Naming a file to `rm` or `sed -i` does not create a plan.
        targets += [path for path in changed_operands(tool_input, directory)
                    if plan_id_for_path(path, project_root, allow_new=False)]
    if shell and _cat_heredoc_header(tool_input):
        return print_single_plan_id(plan_ids(targets, project_root))
    if targets or not shell:
        return print_single_plan_id(plan_ids(targets or text_plan_paths(tool_input), project_root))
    # A plan path in a command's prose (a prompt argument, an echo) names a plan
    # without writing it, so a mention can only reach a plan that exists; after
    # `cd`, a relative mention cannot be placed in this project at all.
    paths = text_plan_paths(tool_input)
    if shell_changes_directory(tool_input):
        paths = [path for path in paths if os.path.isabs(path)]
    return print_single_plan_id(plan_ids(paths, project_root, allow_new=False))


def tool_class(payload: dict, plan_dir: Path) -> dict[str, object]:
    tool_name = str(payload.get("tool_name") or payload.get("toolName") or "")
    simple_name = tool_name.lower().rsplit("__", 1)[-1]
    tool_input = payload_tool_input(payload)
    mutation = is_mutation_tool(tool_name, tool_input)
    targets = write_targets(payload)
    # Python planning helpers need no shell write verb or redirection. Classify
    # their scoped maintenance independently of the shell-mutation heuristic,
    # or even overview/final checks accrue risk and demand reopening a done plan.
    scoped_helper = not targets and simple_name in SHELL_TOOL_NAMES and shell_runs_planning_helper(tool_input, plan_dir)
    plan_maintenance = scoped_helper or (mutation and (
        (bool(targets) and all(inside(path, plan_dir) for path in targets))
        or (simple_name not in SHELL_TOOL_NAMES and references_owned_plan(tool_input, plan_dir))
    ))
    if plan_maintenance:
        category = "plan_maintenance"
        semantic_weight = 0
    elif only_reads_or_converses(payload) or (
        simple_name in SHELL_TOOL_NAMES and bash_is_read_only(tool_input)
    ):
        category = "read_only_exploration"
        semantic_weight = 0
    else:
        command = ""
        if isinstance(tool_input, dict):
            command = tool_input.get("command") or tool_input.get("cmd") or ""
        elif isinstance(tool_input, str):
            command = tool_input
        tokens = set(re.split(r"[^a-z0-9]+", simple_name))
        if (isinstance(command, str) and EVIDENCE_COMMAND_RE.search(command)) or tokens & EVIDENCE_TOOL_TOKENS:
            category = "evidence_likely"
            semantic_weight = 2
        elif mutation:
            category = "operational_mutation"
            semantic_weight = 1
        else:
            category = "unknown"
            semantic_weight = 1
    return {
        "class": category,
        "semantic_weight": semantic_weight,
        "mutation": mutation,
        "plan_maintenance": plan_maintenance,
    }


def references_owned_plan(tool_input: object, plan_dir: Path) -> bool:
    """Fallback for unknown schemas: an argument that IS a path in the owned plan.

    A whole argument, never a path quoted inside a longer string. A tool whose
    arguments this gate cannot parse proves nothing by mentioning the plan: an
    unrelated call carrying `note: "see <plan>/tasks.md"` would otherwise read
    as plan maintenance and pass a closed gate on the strength of its prose.
    """
    roots = {str(plan_dir).replace("\\", "/")}
    try:
        relative = os.path.relpath(plan_dir, os.getcwd()).replace("\\", "/")
    except ValueError:
        relative = ""
    if relative and relative != ".":
        roots.add(relative.rstrip("/"))

    for value in strings(tool_input):
        normalized = value.strip().replace("\\", "/")
        for root in roots:
            if normalized == root or normalized.startswith(root + "/"):
                return True
    return False


def _is_redirect_ampersand(command: str, index: int) -> bool:
    """True for the `&` of `2>&1`, `>&2`, or `&>file`, which joins no commands."""
    previous = command[:index].rstrip()
    return previous.endswith(">") or command[index + 1 : index + 2] == ">"


SUBSTITUTION_MARK = "\x00substitution:%d\x00"
SUBSTITUTION_RE = re.compile(r"\x00substitution:(\d+)\x00")


def _strip_substitutions(command: str) -> tuple[str, list[str]] | None:
    """Replace every command substitution with a mark and return them separately.

    shlex cannot lex `"$(sha256sum 'a b' | cut -d' ' -f1)"`: quoting restarts
    inside a substitution, so read linearly the quotes never balance and the
    whole command looks malformed. A substitution is a command in its own right
    anyway -- lifting it out keeps the outer command lexable and lets the inner
    one be judged on its own terms. Nested substitutions stay inside the text
    they are lifted with; whoever reads that text judges it, or refuses to.

    Returns None when the command cannot be read at all, which callers must
    never treat as permission.
    """
    outer: list[str] = []
    inner: list[str] = []
    commands: list[str] = []
    quote: str | None = None
    stack: list[str | None] = []
    backtick = False
    index = 0
    while index < len(command):
        char = command[index]
        nested = bool(stack) or backtick
        if quote == "'":
            # Nothing is special inside single quotes, not even a backslash.
            (inner if nested else outer).append(char)
            if char == "'":
                quote = None
            index += 1
            continue
        if char == "\\" and index + 1 < len(command):
            (inner if nested else outer).extend(command[index : index + 2])
            index += 2
            continue
        if char in "\"'":
            if quote is None:
                quote = char
            elif quote == char:
                quote = None
            (inner if nested else outer).append(char)
            index += 1
            continue
        if command.startswith("$((", index):
            return None  # arithmetic expansion, not a command this can vet
        if command.startswith("$(", index):
            if nested:
                inner.append("$(")
            else:
                outer.append(SUBSTITUTION_MARK % len(commands))
            stack.append(quote)
            quote = None
            index += 2
            continue
        if char == ")" and stack:
            quote = stack.pop()
            if stack or backtick:
                inner.append(char)
            else:
                commands.append("".join(inner))
                inner = []
            index += 1
            continue
        if char == "`":
            if backtick:
                backtick = False
                commands.append("".join(inner))
                inner = []
            elif stack:
                inner.append(char)
            else:
                backtick = True
                outer.append(SUBSTITUTION_MARK % len(commands))
            index += 1
            continue
        (inner if nested else outer).append(char)
        index += 1
    if quote or stack or backtick:
        return None
    return "".join(outer), commands


class Segment(NamedTuple):
    """One command in a compound command, with what it substitutes lifted out."""

    argv: list[str]
    terminator: str
    text: str
    substitutions: list[str]


def shell_segments(command: str) -> list[Segment] | None:
    """Split a command into segments at the control operators that separate them.

    Quote-aware, and that is the whole point. Splitting the raw text with a
    plain regex shattered any command carrying an operator inside a quoted
    argument -- every decisions.md table row holds three `|` -- into fragments
    with unbalanced quotes. Every fragment then failed to lex, the command
    matched no recognized shape, and the gate blocked the exact
    `plan_edit.py entry-append` its own message had just prescribed.

    Returns None when the command cannot be read at all.
    """
    stripped = _strip_substitutions(command)
    if stripped is None:
        return None
    lexable, substituted = stripped
    pieces: list[tuple[str, str]] = []
    current: list[str] = []
    quote: str | None = None
    index = 0
    while index < len(lexable):
        char = lexable[index]
        if quote == "'":
            current.append(char)
            if char == "'":
                quote = None
            index += 1
            continue
        if char == "\\" and index + 1 < len(lexable):
            current.extend(lexable[index : index + 2])
            index += 2
            continue
        if char in "\"'":
            if quote is None:
                quote = char
            elif quote == char:
                quote = None
            current.append(char)
            index += 1
            continue
        if (quote is None and char in SEGMENT_OPERATOR_CHARS
                and not (char in "&|" and _is_redirect_ampersand(lexable, index))):
            operator = char
            while char in "&|" and index + 1 < len(lexable) and lexable[index + 1] == char:
                index += 1
                operator += char
            pieces.append(("".join(current), operator))
            current = []
            index += 1
            continue
        current.append(char)
        index += 1
    if quote:
        return None
    pieces.append(("".join(current), ""))

    segments: list[Segment] = []
    for text, terminator in pieces:
        if not text.strip():
            continue
        try:
            argv = shlex.split(text)
        except ValueError:
            return None
        if argv:
            segments.append(Segment(
                argv,
                terminator,
                text,
                # A forged mark in the original text indexes nothing real, so
                # bound the lookup rather than raising out of the gate.
                [substituted[index] for mark in SUBSTITUTION_RE.findall(text)
                 if (index := int(mark)) < len(substituted)],
            ))
    return segments


def bash_is_read_only(tool_input: object) -> bool:
    # A pipeline or a cd/echo prefix is still read-only when every segment is.
    # The previous all-or-nothing bail made ordinary exploration such as
    # `cd repo && grep -n foo bar.py` look like an operational mutation, which
    # inflated the post-tool stale-checkpoint counter with pure noise.
    if hook_diagnostic(tool_input):
        return True
    segments = shell_segments(shell_command_text(tool_input))
    if not segments:
        return False
    return all(_segment_is_read_only(segment) for segment in segments)


def hook_diagnostic(tool_input: object) -> bool:
    segments = shell_segments(shell_command_text(tool_input))
    if not segments or len(segments) != 1 or segments[0].substitutions or segments[0].terminator:
        return False
    try:
        lexer = shlex.shlex(segments[0].text, posix=True, punctuation_chars=";&|()<>")
        lexer.whitespace_split = True
        lexer.commenters = ""
        words = list(lexer)
    except ValueError:
        return False
    return (len(words) >= 2 and Path(words[0]).name in {"python", "python3"}
            and Path(words[1]).resolve() == Path(__file__).resolve().with_name("hook_explain.py")
            and not any(re.fullmatch(r"[;&|()<>]+", word) for word in words))


ENV_WRAPPERS = {"env", "nohup", "setsid"}
HELP_FLAGS = {"--help", "-h", "--version", "-V"}


def _command_start(words: list[str]) -> int | None:
    """Index of the program a segment actually runs, past env assignments.

    `PLANE_INSECURE=1 cat file` runs cat. Reading argv[0] as the executable made
    any leading assignment unclassifiable, so a read-only query carrying one
    looked like an unknown mutation to every gate that asks -- which is how a
    discussion turn ended up refusing the read-only API calls it exists to allow.
    """
    return next((index for index, word in enumerate(words)
                 if "=" not in word and Path(word).name not in ENV_WRAPPERS), None)


QUOTED_RE = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"")
# Keywords that open a compound command; the words after them run as a command.
OPENING_KEYWORDS = {"do", "then", "else", "elif", "if", "while", "until", "!", "{"}
CLOSING_KEYWORDS = {"done", "fi", "}"}


# `< file` and `<<< text` only feed a command; `<(...)`, `<<` and `<>` do more.
INPUT_REDIRECT_RE = re.compile(r"(?<!<)(?:<<<|<(?![<(>&]))")


def _unquoted_redirects(segment: Segment) -> str:
    """Segment text without quoted strings, input files or output-discarding redirections."""
    probe = QUOTED_RE.sub(" ", segment.text)
    for token in DISCARD_REDIRECTS:
        probe = probe.replace(token, " ")
    return INPUT_REDIRECT_RE.sub(" ", probe)


# One lexed redirection; an empty target means the next word is the target.
REDIRECT_WORD_RE = re.compile(r"(?:\d*|&)(?:>>?|<<<|<)(.*)", re.DOTALL)


def _without_redirections(words: list[str]) -> list[str]:
    kept = []
    target_follows = False
    for word in words:
        if target_follows:
            target_follows = False
            continue
        redirection = REDIRECT_WORD_RE.fullmatch(word)
        if redirection is None:
            kept.append(word)
        else:
            target_follows = not redirection.group(1)
    return kept


def _command_words(segment: Segment) -> list[str]:
    """The command a segment runs, without redirections, compound-command keywords or subshell parentheses."""
    words = _without_redirections(segment.argv)
    while words and (words[0] in OPENING_KEYWORDS or words[0].startswith("(")):
        if words[0] in OPENING_KEYWORDS or words[0] == "(":
            words = words[1:]
        else:
            words[0] = words[0][1:]
    if words and words[-1].endswith(")") and words[-1].count(")") > words[-1].count("("):
        words[-1] = words[-1][:-1]
        if not words[-1]:
            words = words[:-1]
    return words


def _segment_is_read_only(segment: Segment) -> bool:
    if not segment.argv:
        return False
    # Command substitution can hide arbitrary mutation behind a read-only shape,
    # so each substituted command faces the same read-only test.
    if not _substitutions_are_read_only(segment):
        return False
    # A surviving > or < outside quotes can write or consume real files.
    probe = _unquoted_redirects(segment)
    if ">" in probe or "<" in probe:
        return False
    words = _command_words(segment)
    if not words:
        return False
    if words[0] in CLOSING_KEYWORDS and len(words) == 1:
        return True
    # `for f in <words>` only expands words; the loop body is judged separately.
    if words[0] == "for" and len(words) >= 3 and words[2] == "in":
        return True
    if command_effect(words) == READ:
        return True
    start = _command_start(words)
    if start is None:
        return all("=" in word for word in words)  # Assignments only, e.g. `L=/var/log/x`.
    executable = os.path.basename(words[start])
    operands = words[start + 1:]
    # The documented telemetry reporter only reads local state. Match the
    # canonical file (including installation symlinks), not an arbitrary
    # project script with the same basename or inline Python mentioning it.
    if executable in {"python", "python3"} and operands and not operands[0].startswith("-"):
        if Path(operands[0]).resolve() == Path(__file__).resolve().with_name("observe.py"):
            return True
    # A help or version probe on a planning helper writes nothing: these are the
    # argparse programs this repo owns, and they print usage and exit. It is not
    # generalized to any executable on purpose -- a shell script that ignores its
    # arguments would run its real work, and reading the script is the safe way
    # to learn an unknown program.
    call = _planning_helper_call(segment.argv)
    if call is not None and any(word in HELP_FLAGS for word in call[1]):
        return True
    return False


def load_payload() -> dict | None:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


PLANNING_HELPERS = {"plan_state.py", "plan_edit.py", "plan_checkpoint.py", "session-state.sh", "session_state.py",
                    "resolve-project-root.sh", "bind-session.sh", *BIND_COMMANDS}


def shell_command_text(payload_or_input: object) -> str:
    args = payload_or_input
    command = (args.get("command") or args.get("cmd") or "") if isinstance(args, dict) else args
    return command if isinstance(command, str) else ""


def _cat_heredoc_header(tool_input: object) -> bool:
    return re.match(r"^\s*(?:/bin/|/usr/bin/)?cat\s+[^\n]*<<", shell_command_text(tool_input)) is not None


def write_targets(payload: dict) -> list[str]:
    """Absolute paths of the files the call recognizably writes, from the directory it runs in."""
    tool_input = payload_tool_input(payload)
    tool_name = str(payload.get("tool_name") or payload.get("toolName") or "")
    if tool_name.lower().rsplit("__", 1)[-1] in SHELL_TOOL_NAMES:
        return shell_write_targets(tool_input, call_directory(payload))
    return mutation_targets(tool_input, call_directory(payload))


def shell_write_targets(tool_input: object, directory: str) -> list[str]:
    target = literal_heredoc_target(tool_input) or literal_copy_target(tool_input, directory)
    if target is not None:
        return [os.path.join(directory, target)]
    # Even a rejected heredoc may contain patch markers as literal prose.
    # They cannot grant an invalid/mixed command the native-patch allowance.
    return [] if _cat_heredoc_header(tool_input) else mutation_targets(tool_input, directory)


def _placed_segments(tool_input: object, directory: str) -> list[tuple[Segment, str | None]]:
    """Each segment with the directory it runs in, or None after a change the text does not spell out."""
    command = shell_command_text(tool_input)
    if "<<" in command:
        # The lines after a heredoc header are its body, not commands.
        command = command.partition("\n")[0]
    placed = []
    current: str | None = directory
    for segment in shell_segments(command) or []:
        placed.append((segment, current))
        words = _command_words(segment)
        if words and Path(words[0]).name in DIRECTORY_CHANGERS | {"builtin"}:
            current = _directory_after(words, current)
        elif current != directory and ")" in _unquoted_redirects(segment):
            current = None  # A subshell may have ended here, and its directory with it.
    return placed


def _directory_after(words: list[str], current: str | None) -> str | None:
    """Where a `cd` or `pushd` leads from the current directory, or None when the text does not spell it out."""
    if words[0] not in {"cd", "pushd"} or len(words) != 2 or re.search(r"^[-+]|[$`*?~\[{\x00]", words[1]):
        return None
    if os.path.isabs(words[1]):
        return words[1]
    if current is None:
        return None
    return os.path.join(current, words[1])


def _absolute(paths: list[str], directory: str | None) -> list[str]:
    """These paths from the directory; in an unknown one only absolute paths have a place."""
    # The text does not tell what a substitution, marked by a null byte, expands to.
    spelled_out = [path for path in paths if "\x00" not in path]
    if directory is None:
        return [path for path in spelled_out if os.path.isabs(path)]
    return [os.path.join(directory, path) for path in spelled_out]


def changed_operands(tool_input: object, directory: str) -> list[str]:
    """Files a shell command names to a program that changes them, such as `mv` or `sed -i`."""
    targets: list[str] = []
    for segment, place in _placed_segments(tool_input, directory):
        words = _command_words(segment)
        if _changes_named_files(words):
            targets.extend(_absolute([word for word in words if not word.startswith("-")], place))
    return targets


def redirect_targets(tool_input: object, directory: str) -> list[str]:
    """Files a shell command writes through `>`, `>>` or `tee`."""
    targets: list[str] = []
    for segment, place in _placed_segments(tool_input, directory):
        try:
            lexer = shlex.shlex(segment.text, posix=True, punctuation_chars=";&|()<>")
            lexer.whitespace_split = True
            lexer.commenters = ""
            words = list(lexer)
        except ValueError:
            continue
        written = [words[index + 1] for index, word in enumerate(words[:-1]) if word in {">", ">>"}]
        start = _command_start(words)
        if start is not None and os.path.basename(words[start]) == "tee":
            written.extend(word for word in words[start + 1:] if not word.startswith("-"))
        targets.extend(_absolute(written, place))
    return targets


def literal_copy_target(tool_input: object, directory: str) -> str | None:
    segments = shell_segments(shell_command_text(tool_input))
    if not segments or len(segments) != 1 or segments[0].substitutions or segments[0].terminator:
        return None
    try:
        lexer = shlex.shlex(segments[0].text, posix=True, punctuation_chars=";&|()<>")
        lexer.whitespace_split = True
        lexer.commenters = ""
        words = list(lexer)
    except ValueError:
        return None
    if not words or any(any(char in word for char in "$`*?[{}\r\n~") for word in words):
        return None
    executable, operands = words[0], words[1:]
    if operands and operands[0] == "--":
        operands = operands[1:]
    if executable in {"cp", "/bin/cp", "/usr/bin/cp"} and len(operands) == 2:
        source, target = operands
        if source.startswith("-") or target.startswith("-") or not Path(directory, source).is_file():
            return None
        destination = Path(directory, target)
        if destination.is_dir():
            destination /= Path(source).name
        return str(destination)
    if executable in {"cat", "/bin/cat", "/usr/bin/cat"} and len(operands) == 3 and operands[1] in {">", ">>"}:
        source, _, target = operands
        if not source.startswith("-") and Path(directory, source).is_file() and target not in {">", ">>", "<"}:
            return target
    return None


def literal_heredoc_target(tool_input: object) -> str | None:
    """Recognize one literal cat write, followed only by read-only commands.

    Quoting the delimiter makes the entire body data. Do not interpret its
    contents as commands or targets, and never grant arbitrary Python/shell
    code the same allowance merely because it names a plan path.
    """
    header, newline, rest = shell_command_text(tool_input).partition("\n")
    delimiter = re.search(r"(?<!<)<<\s*(['\"])([A-Za-z_][A-Za-z0-9_]*)\1(?=\s|$)", header)
    if not newline or not delimiter or "\r" in header:
        return None
    try:
        lexer = shlex.shlex(header, posix=True, punctuation_chars=";&|()<>")
        lexer.whitespace_split = True
        lexer.commenters = ""
        words = list(lexer)
    except ValueError:
        return None
    if len(words) != 5 or words[0] not in {"cat", "/bin/cat", "/usr/bin/cat"}:
        return None
    if words[1] == "<<":
        words = [words[0], words[3], words[4], words[1], words[2]]
    if words[1] not in {">", ">>"} or words[3:] != ["<<", delimiter[2]]:
        return None
    target = words[2]
    if not target.endswith(".md") or any(c in target for c in "$`*?[{}\r\n"):
        return None
    lines = rest.splitlines(keepends=True)
    end = next((i for i, line in enumerate(lines) if line in {delimiter[2], delimiter[2] + "\n"}), None)
    if end is None:
        return None
    tail = "".join(lines[end + 1:])
    if tail.strip() and not bash_is_read_only(tail):
        return None
    if any(segment.terminator == "&" for segment in shell_segments(tail) or []):
        return None
    return target


def _planning_helper_call(words: list[str]) -> tuple[str, list[str]] | None:
    """The planning helper this segment runs and the operands it passes it.

    Inspects the program actually run, never an incidental argument: naming a
    helper or a plan path inside some other command grants nothing.
    """
    start = _command_start(words)
    if start is None:
        return None
    executable = Path(words[start]).name
    operands = words[start + 1:]
    if executable in {"python", "python3", "bash", "sh"}:
        if "-c" in operands or "-m" in operands:
            return None
        script = next((word for word in operands if not word.startswith("-")), "")
        name = Path(script).name
        if name not in PLANNING_HELPERS:
            return None
        return name, operands[operands.index(script) + 1:]
    if executable in PLANNING_HELPERS:
        # A bare short name is trusted only when PATH resolves it into this checkout.
        short_name = "/" not in words[start] and executable in BIND_COMMANDS | HELPER_COMMANDS
        if short_name and not installed(executable):
            return None
        return executable, operands
    return None


def _segment_runs_planning_helper(words: list[str]) -> bool:
    if _planning_helper_call(words) is not None:
        return True
    # Path discovery for a helper is read-only and counts as running one.
    start = _command_start(words)
    if start is None:
        return False
    if Path(words[start]).name in {"find", "rg", "ls", "readlink", "realpath"}:
        return any(Path(word).name in PLANNING_HELPERS for word in words[start + 1:])
    return False


def planning_helper_segments(command: str):
    """Yield the segments that run a planning helper.

    Each carries the control operator that ended it, so a caller can tell
    `helper &` from `helper && next` without lexing the text again.
    """
    for segment in shell_segments(command) or []:
        if _segment_runs_planning_helper(segment.argv):
            yield segment


PLAN_ROOT_MARKERS = ("tmp/plan-files/",)


def _plan_file_arguments(words: list[str]):
    """Yield the arguments that name a plan Markdown file.

    Tests each argument itself rather than scanning it for a path pattern: a
    lexed argument is already exact, while the prose scanner stops at the first
    space and would report a fragment of a path whose directory contains one.
    """
    for word in words:
        normalized = word.replace("\\", "/")
        if not normalized.endswith(".md"):
            continue
        if any(marker in normalized or normalized.startswith(marker) for marker in PLAN_ROOT_MARKERS):
            yield word


def _write_capable_substitution(segment: Segment) -> str:
    """The first substituted command that is not read-only, or "" when all are."""
    for command in segment.substitutions:
        inner = shell_segments(command)
        if not inner or not all(_segment_is_read_only(part) for part in inner):
            return command
    return ""


def _substitutions_are_read_only(segment: Segment) -> bool:
    """A substituted command runs too, so it faces the same read-only test as any segment.

    Tolerating a read-only substitution does not make it the way to fill
    `--expected-fingerprint`: a hash computed inside the edit call always matches
    and proves no read. plan-operations.md says to reuse `file_fingerprint`.
    """
    return not _write_capable_substitution(segment)


def _shown(text: str) -> str:
    """Command text as the agent wrote it, shortened for a block message."""
    shown = SUBSTITUTION_RE.sub("$(...)", text).strip()
    if len(shown) > 160:
        return shown[:157] + "..."
    return shown


def _planning_call_segments(tool_input: object) -> list[Segment] | None:
    """The command's segments when one of them runs a planning helper, else None."""
    segments = shell_segments(shell_command_text(tool_input))
    if not segments:
        return None
    for segment in segments:
        if _segment_runs_planning_helper(segment.argv):
            return segments
    return None


def _maintenance_refusal(segments: list[Segment], plan_dir: Path | None) -> str:
    """Why a planning call is not owned-plan maintenance, or "" when it is."""
    for segment in segments:
        substitution = _write_capable_substitution(segment)
        if substitution:
            reason = f"`$({_shown(substitution)})` is not read-only, and every substitution in a planning call must be."
            if "fingerprint" in substitution:
                reason += (" Reuse file_fingerprint from the state you read or the previous edit"
                           " instead of computing --expected-fingerprint inside the call.")
            return reason
        if _segment_runs_planning_helper(segment.argv):
            if plan_dir is None:
                continue
            for word in _plan_file_arguments(segment.argv):
                if not inside(word, plan_dir):
                    return f"`{_shown(segment.text)}` names {word}, outside the owned plan {plan_dir}."
        elif not _segment_is_read_only(segment):
            return (f"`{_shown(segment.text)}` is neither a planning helper nor read-only;"
                    " send it as its own call once the gate reopens.")
    return ""


def maintenance_refusal(tool_input: object, plan_dir: Path) -> str:
    """Block-message note naming the part that disqualified a planning call, or ""."""
    segments = _planning_call_segments(tool_input)
    if segments is None:
        return ""
    reason = _maintenance_refusal(segments, plan_dir)
    if not reason:
        return ""
    return f"Refused part of this planning call: {reason}"


def shell_runs_planning_helper(tool_input: object, plan_dir: Path | None = None) -> bool:
    """True when the whole command is owned-plan maintenance and nothing else.

    Every segment must run a planning helper or be demonstrably read-only. One
    qualifying segment used to be enough, which let any command launder itself
    through the allowance: `rm -rf src && plan_edit.py phase-add` passed a
    closed gate, and the rm ran. Chaining unrelated work onto a repair is not a
    capability the gate owes anyone -- send that work as its own call once the
    gate reopens.

    With a plan_dir, every plan path a helper names must also lie inside it: the
    allowance exists for maintaining the owned plan, so a helper aimed at a
    different task is not maintenance. A helper that names no plan path is still
    allowed; it resolves the owned plan from the pointer itself.
    """
    segments = _planning_call_segments(tool_input)
    if segments is None:
        return False
    return not _maintenance_refusal(segments, plan_dir)


ROUTING_VERBS = {"bind", "reclaim", "release", "clarify", "discuss", "handoff", "tools", "ack-rejected"}
# PWF_SESSION_ID would rewrite another session's lease and a foreign
# PWF_PROJECT_ROOT would route a different project, so the routing command
# carries at most the one assignment the gate's own message prescribes.
ROUTING_ENV_NAMES = {"PWF_PROJECT_ROOT"}
# Agents often retype the printed root as $PWD; it names the same directory
# while the call runs where the host says and nothing before it changed directory.
PWD_REFERENCES = {"$PWD", "${PWD}"}
DIRECTORY_CHANGERS = {"cd", "pushd", "popd"}
DETACH_COMMANDS = {"nohup", "setsid"}


def _routing_words(segment: Segment) -> list[str] | None:
    """Lex one segment with output-discarding redirections removed.

    `bind task-a 2>&1 | tail -3` runs the same routing action as the bare
    command: the redirection writes nothing, so it must not defeat recognition.
    A surviving > or < can write a real file, and a substitution can hide any
    command at all, so both refuse the segment instead.
    """
    if segment.substitutions:
        return None
    # Quoted commands passed to receipt diagnosis are data, including their
    # redirects. Reject only shell redirects outside quotes; never rewrite the
    # command being matched against the recorded input hash.
    parts, quote, index = [], None, 0
    while index < len(segment.text):
        char = segment.text[index]
        if char == "\\" and quote != "'" and index + 1 < len(segment.text):
            parts.append(segment.text[index:index + 2])
            index += 2
            continue
        if char in "\"'":
            quote = None if quote == char else char if quote is None else quote
        if quote is None:
            discard = next((token for token in DISCARD_REDIRECTS if segment.text.startswith(token, index)), "")
            if discard:
                parts.append(" ")
                index += len(discard)
                continue
            if char in "<>":
                return None
        parts.append(char)
        index += 1
    probe = "".join(parts)
    try:
        return shlex.split(probe)
    except ValueError:
        return None


def _segment_routing_verb(segment: Segment, bind_tool: Path, project_root: Path,
                          task_id: str, cwd: str) -> str | None:
    """The routing verb this segment runs, or None for anything else.

    Recognized from the program the segment actually runs -- the bind adapter
    resolved through symlinks, so the same script reached through
    ~/.claude/hooks counts -- followed by exactly the verb and task id the
    gate's message prescribes. Naming the adapter inside some other command,
    detaching it, or aiming it at another task authorizes nothing.
    """
    words = _routing_words(segment)
    if not words or segment.terminator == "&":
        return None
    if any(Path(word).name in DETACH_COMMANDS for word in words):
        return None
    index = 0
    while index < len(words):
        word = words[index]
        if Path(word).name == "env":
            index += 1
            continue
        if "=" not in word or word.startswith("="):
            break
        name, _, value = word.partition("=")
        if value in PWD_REFERENCES and cwd:
            value = cwd
        if name not in ROUTING_ENV_NAMES or os.path.realpath(value) != str(project_root):
            return None
        index += 1
    else:
        return None
    operands = words[index + 1:]
    executable = Path(words[index]).name
    if executable in {"bash", "sh"}:
        if not operands:
            return None
        script, operands = operands[0], operands[1:]
    elif executable == bind_tool.name:
        script = words[index]
    elif executable in BIND_COMMANDS:
        # The installed short name counts only when PATH resolves it to this adapter.
        script = shutil.which(words[index]) or ""
    else:
        return None
    if os.path.realpath(script) != str(bind_tool):
        return None
    if operands[:1] in (["tools"], ["ack-rejected"]):
        flags = operands[2:]
        required = {"--command"} if operands[0] == "tools" else {"--command", "--receipt", "--generation", "--reason"}
        if (len(flags) != 2 * len(required) or set(flags[::2]) != required
                or not all(value.strip() for value in flags[1::2])):
            return None
        operands = operands[:2]
    if len(operands) == 4 and operands[0] in {"bind", "reclaim"} and operands[2] == "--reason" and operands[3].strip():
        operands = operands[:2]
    elif operands[:1] == ["reclaim"]:
        return None  # Reclaim always carries the user's authorization.
    if len(operands) != 2 or operands[0] not in ROUTING_VERBS or operands[1] != task_id:
        return None
    return operands[0]


def _segment_reads_plan(segment: Segment) -> bool:
    """A planning helper call that only reads, such as the overview after bind.

    The skill tells the agent to bind and then restore, so `bind task-a &&
    plan_state.py overview` is the documented sequence in one call; refusing it
    answered with the very bind instruction the call already carried. Lease
    helpers are excluded so a second routing action cannot ride along.
    """
    call = _planning_helper_call(segment.argv)
    if call is None or call[0] in PLAN_LEASE_HELPERS:
        return False
    return _helper_op_class(*call) == "read" and _routing_words(segment) is not None


def routing_verb(tool_input: object, bind_tool: Path, project_root: Path, task_id: str, cwd: str = "") -> str:
    """The routing verb a whole command runs, or "" when it runs anything else.

    Read-only decoration around the routing command has to pass. The gate
    prescribes one command, and an agent that pipes it to `tail -3` or appends
    `; echo "pointer=$(cat .plan-files)"` to read the result is running that
    same command -- byte-exact comparison refused every such variant and
    re-emitted the identical instruction, a loop with no exit the agent could
    find. A read-only planning helper (the overview after bind) passes the same
    way. Chaining anything that is not read-only still refuses the whole
    command, so `rm -rf src && bind task-a` cannot launder itself through this
    allowance, and two routing segments are ambiguous rather than permitted.
    """
    if not TASK_ID_RE.match(task_id or ""):
        return ""
    segments = shell_segments(shell_command_text(tool_input))
    if not segments:
        return ""
    verb = ""
    for segment in segments:
        found = _segment_routing_verb(segment, bind_tool, project_root, task_id, cwd)
        if segment.argv and Path(segment.argv[0]).name in DIRECTORY_CHANGERS:
            cwd = ""
        if found:
            if verb:
                return ""
            verb = found
        elif not (_segment_is_read_only(segment)
                  or _segment_reads_plan(segment)):
            return ""
    return verb


# The plan's execution state lives in plan.md and handoff.md; a discussion turn
# may record into the other planning files. Subcommand names come from the
# helpers' own --help surfaces, so the classification follows the tools rather
# than a guess about what a call writes.
PLAN_LEASE_HELPERS = {"session-state.sh", "session_state.py", "bind-session.sh", "resolve-project-root.sh",
                      *BIND_COMMANDS}
CHECKPOINT_READ_OPS = {"assert-finalizable"}
# Most restrictive first: one advance anywhere in a command decides it.
OP_CLASS_ORDER = ("advance", "record", "unknown", "read")


def _named_file_operand(operands: list[str]) -> str:
    for index, word in enumerate(operands):
        if word == "--file" and index + 1 < len(operands):
            return operands[index + 1]
        if word.startswith("--file="):
            return word.split("=", 1)[1]
    return ""


def _plan_file_op_class(path: str, plan_dir: Path) -> str:
    """Which class a write to this path belongs to, by planning file."""
    if not inside(path, plan_dir):
        return "unknown"
    if Path(os.path.realpath(path)).name in PLAN_RECORD_FILES:
        return "record"
    if inside(path, plan_dir / "artifacts"):
        return "record"
    return "advance"


def _plan_mention_op_class(path: str, plan_dir: Path) -> str:
    """Classify a plan file named in text, by task id and planning filename.

    The absolute path cannot always be recovered from prose: a project root
    holding a space or a quote truncates the match, and a mention may be
    relative. The task id and the file are exactly what the classification
    needs, and both survive that truncation.
    """
    normalized = path.replace("\\", "/")
    for marker in PLAN_ROOT_MARKERS:
        _, separator, tail = normalized.partition(marker)
        if not separator:
            continue
        parts = [part for part in tail.split("/") if part]
        if len(parts) >= 2 and parts[0] == plan_dir.name:
            return "record" if parts[-1] in PLAN_RECORD_FILES else "advance"
    return "unknown"


def _helper_op_class(script: str, operands: list[str]) -> str:
    """Classify a planning helper call from the subcommand it actually runs."""
    if any(word in HELP_FLAGS for word in operands):
        return "read"
    if script == "plan_state.py" or script in PLAN_LEASE_HELPERS:
        return "read"
    if script == "plan_checkpoint.py":
        return "read" if any(word in CHECKPOINT_READ_OPS for word in operands) else "advance"
    if script == "plan_edit.py":
        command = next((word for word in operands if word in EDIT_ADVANCE_OPS | EDIT_RECORD_OPS | EDIT_FILE_OPS), "")
        return edit_operation_class(command, _named_file_operand(operands), "--dry-run" in operands)
    return "unknown"


def _resolve_op_class(classes: set[str]) -> str:
    for level in OP_CLASS_ORDER:
        if level in classes:
            return level
    return "unknown"


def _shell_plan_op_class(command: str, plan_dir: Path, directory: str) -> str:
    target = literal_heredoc_target(command) or literal_copy_target(command, directory)
    if target is not None:
        return _plan_file_op_class(os.path.join(directory, target), plan_dir)
    segments = shell_segments(command)
    if segments is None:
        return "unknown"
    classes: set[str] = set()
    for segment in segments:
        call = _planning_helper_call(segment.argv)
        if call is not None:
            classes.add(_helper_op_class(*call))
        elif _segment_is_read_only(segment):
            classes.add("read")
        else:
            # A command whose targets cannot be parsed still declares one when it
            # names a planning file -- as a whole argument (`sed -i … plan.md`)
            # or inside inline code (`python3 -c "…plan.md…"`). Naming the plan
            # cannot grant this call anything, so reading a mention as a reason
            # to refuse is the safe direction and the only one taken here.
            named = {_plan_file_op_class(word, plan_dir)
                     for word in _plan_file_arguments(segment.argv)}
            named |= {_plan_mention_op_class(path, plan_dir)
                      for path in text_plan_paths(segment.text)}
            classes.update(named or {"unknown"})
    return _resolve_op_class(classes)


def plan_op_class(payload: dict, plan_dir: Path) -> str:
    """read | record | advance | unknown for one call against the owned plan.

    The axis a discussion lease needs is not read versus write and not inside
    versus outside the plan directory. It is whether the call *records* -- a
    decision, a finding, a report, which is what a discussion turn produces --
    or *advances* execution state, which the lease defers to the next prompt's
    bind. That axis is decidable because the planning helpers are named by
    intent and the format contract fixes which file carries which state.
    """
    tool_input = payload_tool_input(payload)
    name = str(payload.get("tool_name") or payload.get("toolName") or "").lower()
    simple = name.rsplit("__", 1)[-1]
    if simple in SHELL_TOOL_NAMES:
        return _shell_plan_op_class(shell_command_text(tool_input), plan_dir, call_directory(payload))
    if only_reads_or_converses(payload):
        return "read"
    return _resolve_op_class({_plan_file_op_class(path, plan_dir)
                              for path in write_targets(payload)})


def non_mutating_shell(payload: dict) -> bool:
    """A shell command with no recognizable write, judged from its text.

    Shell only. A tool with a schema states what it is in its own name, so an
    unfamiliar name is not evidence of harmlessness: `mcp__deploy__ship` carries
    no write token and ships production. A command is different -- it names the
    programs it runs -- and refusing every command whose writes cannot be
    located is what left a discussion turn unable to read an API to answer the
    question it was asked. The caller refuses a known `system_change` first.
    """
    name = str(payload.get("tool_name") or payload.get("toolName") or "").lower()
    if name.rsplit("__", 1)[-1] not in SHELL_TOOL_NAMES:
        return False
    return not shell_has_mutation_intent(payload_tool_input(payload))


def system_change(command: str) -> str:
    """The first part of a shell command known to change files, a repository, a service or remote data.

    Only what the text shows: a script or program outside shell_commands.py is not reported.
    """
    segments = shell_segments(command)
    if segments is None:
        # Unlexable text: judge each line and pipeline part by its bare words.
        segments = [Segment(part.split(), "", part, []) for part in re.split(r"[;&|\n]+", command) if part.strip()]
    for segment in segments:
        words = _command_words(segment)
        if command_effect(words) == CHANGE:
            return _shown(segment.text)
        for nested in [shell_text(words), *segment.substitutions]:
            change = system_change(nested) if nested else ""
            if change:
                return change
    return ""


DETACHERS = DETACH_COMMANDS | {"disown"}


def leaves_detached_job(command: str) -> bool:
    """True when the command can end while a job it started still runs.

    A bare top-level `wait` joins every earlier job of the same shell, unless `&&`, `||` or a pipe can skip it
    or move it into another shell.
    """
    running = False
    subshells = 0
    previous = ""
    for segment in shell_segments(command) or []:
        if DETACHERS.intersection(segment.argv):
            return True
        always_runs = previous not in {"&&", "||", "|"} and segment.terminator not in {"&", "|"}
        if segment.argv == ["wait"] and subshells == 0 and always_runs:
            running = False
        unquoted = _unquoted_redirects(segment)
        subshells += unquoted.count("(") - unquoted.count(")")
        if segment.terminator == "&":
            if subshells > 0:
                return True  # Only the subshell itself could wait for this job.
            running = True
        previous = segment.terminator
    return running


def directory_change(payload: dict) -> bool:
    """A shell call that is only `cd [dir]`, with no expansion or redirection."""
    name = str(payload.get("tool_name") or payload.get("toolName") or "").lower()
    if name.rsplit("__", 1)[-1] not in SHELL_TOOL_NAMES:
        return False
    segments = shell_segments(shell_command_text(payload_tool_input(payload)))
    if not segments or len(segments) != 1:
        return False
    segment = segments[0]
    if segment.argv[0] != "cd" or len(segment.argv) > 2 or segment.substitutions:
        return False
    return not any(char in segment.text for char in "<>`$")


def planning_background_warning(payload: dict) -> str:
    """Recognize explicit detachment of short planning helpers, not arbitrary jobs."""
    name = str(payload.get("tool_name") or payload.get("toolName") or "")
    if name.lower().rsplit("__", 1)[-1].rsplit(".", 1)[-1] not in SHELL_TOOL_NAMES:
        return ""
    args = payload_tool_input(payload)
    if literal_heredoc_target(args) is not None:
        return ""  # Helper-looking text in a quoted body is data, not a launch.
    command = shell_command_text(args)
    if not command:
        return ""
    explicit = isinstance(args, dict) and any(
        args.get(key) is True for key in BACKGROUND_FLAGS
    )
    for segment in planning_helper_segments(command):
        # Only an unquoted trailing ampersand is detachment; `&&` chains a
        # second foreground command and must not read as one.
        detached = segment.terminator == "&" or any(
            word in {"nohup", "setsid"} for word in segment.argv
        )
        if explicit or detached:
            return ("[plan-files] FOREGROUND PLANNING COMMAND REQUIRED. Run planning helpers and their "
                    "path discovery with background/is_background/run_in_background=false and without "
                    "shell detachment. Resolve scripts relative to the loaded SKILL.md; avoid home-wide find. "
                    "If the harness already returned a task id, wait/get its output in this turn before "
                    "dependent work; do not launch a duplicate or end the turn just to poll.")
    return ""


def is_read_only_call(payload: dict) -> bool:
    """Same read-only recognition the maintenance gate applies, reusable alone."""
    name = str(payload.get("tool_name") or payload.get("toolName") or "").lower()
    simple = name.rsplit("__", 1)[-1]
    tool_input = payload_tool_input(payload)
    if only_reads_or_converses(payload):
        return True
    return simple in SHELL_TOOL_NAMES and bash_is_read_only(tool_input)


def payload_cwd(payload: dict) -> str:
    """The directory the tool call runs in, as the host reports it, or "" when unknown."""
    reported = [payload.get("cwd")]
    tool_input = payload_tool_input(payload)
    if isinstance(tool_input, dict):
        reported.append(tool_input.get("workdir") or tool_input.get("cwd"))
    directory = ""
    for place in reported:
        # Another tool may use these field names for something that is not a path.
        if isinstance(place, str):
            directory = os.path.join(directory, place)
    return directory


def call_directory(payload: dict) -> str:
    """Where the call's relative paths start: the reported directory, else the project root this process runs in."""
    return os.path.join(os.getcwd(), payload_cwd(payload))


def names_skill_document(payload: dict, skill_md: str) -> bool:
    """Recognize the entrypoint through canonical or installed symlink paths, or a skill tool that loads it by name."""
    if not skill_md or not is_read_only_call(payload):
        return False
    target = os.path.realpath(skill_md)
    tool_input = payload_tool_input(payload)
    tool_name = str(payload.get("tool_name") or payload.get("toolName") or "")
    if tool_name.lower() == "skill" and isinstance(tool_input, dict):
        return tool_input.get("skill") == Path(target).parent.name
    candidates = list(strings(tool_input))
    for segment in shell_segments(shell_command_text(tool_input)) or []:
        # A null byte marks a substitution, whose result the text does not tell.
        candidates.extend(word for word in segment.argv if "\x00" not in word)
    cwd = call_directory(payload)
    for candidate in candidates:
        path = os.path.expanduser(candidate)
        if not os.path.isabs(path):
            path = os.path.join(cwd, path)
        if os.path.realpath(path) == target:
            return True
    return False


def outside_every_plan(payload: dict, project_root: Path) -> bool:
    """True when every recognized write target lies outside the plan root.

    A discussion lease protects the plan, not the filesystem, so a report the
    user asked for may be written. Unrecognizable targets return False: a shell
    command's writes cannot be located, so it cannot be cleared this way.
    """
    targets = write_targets(payload)
    if not targets:
        return False
    root = Path(os.path.realpath(project_root / "tmp/plan-files"))
    return not any(inside(path, root) for path in targets)


def main() -> int:
    if len(sys.argv) == 6 and sys.argv[1] == "routing-skill-read":
        payload = load_payload()
        if payload is None:
            return 1
        value = payload_tool_input(payload)
        if not routing_verb(value, Path(sys.argv[3]).resolve(), Path(sys.argv[4]).resolve(), sys.argv[5],
                            payload_cwd(payload)):
            return 1
        target = os.path.realpath(sys.argv[2])
        segments = shell_segments(shell_command_text(value)) or []
        return 0 if any(_segment_is_read_only(segment)
                        and any(os.path.realpath(word) == target for word in segment.argv)
                        for segment in segments) else 1
    if len(sys.argv) == 2 and sys.argv[1] == "subagent-call":
        payload = load_payload()
        return 0 if payload is not None and payload.get("agent_id") else 1
    if len(sys.argv) == 2 and sys.argv[1] == "read-only":
        payload = load_payload()
        return 0 if payload is not None and is_read_only_call(payload) else 1
    if len(sys.argv) == 2 and sys.argv[1] == "hook-diagnostic":
        payload = load_payload()
        if payload is None:
            return 1
        name = str(payload.get("tool_name") or payload.get("toolName") or "").lower()
        return 0 if name.rsplit("__", 1)[-1] in SHELL_TOOL_NAMES and hook_diagnostic(payload_tool_input(payload)) else 1
    if len(sys.argv) == 3 and sys.argv[1] == "outside-every-plan":
        payload = load_payload()
        if payload is None:
            return 1
        return 0 if outside_every_plan(payload, Path(os.path.realpath(sys.argv[2]))) else 1
    if len(sys.argv) == 3 and sys.argv[1] == "names-skill-doc":
        payload = load_payload()
        print("1" if payload is not None and names_skill_document(payload, sys.argv[2]) else "", end="")
        return 0
    if len(sys.argv) == 2 and sys.argv[1] == "planning-background-warning":
        payload = load_payload()
        if payload is not None:
            print(planning_background_warning(payload), end="")
        return 0
    if len(sys.argv) == 2 and sys.argv[1] == "question-tool":
        payload = load_payload()
        if payload is None:
            return 1
        return 0 if simple_tool_name(payload).lower() in QUESTION_TOOLS else 1
    if len(sys.argv) == 2 and sys.argv[1] == "delegation-tool":
        payload = load_payload()
        return 0 if payload is not None and simple_tool_name(payload).lower() in DELEGATION_TOOLS else 1
    if len(sys.argv) == 3 and sys.argv[1] == "tool-class":
        payload = load_payload()
        if payload is None:
            return 1
        plan_dir = Path(os.path.realpath(sys.argv[2]))
        print(json.dumps(tool_class(payload, plan_dir), separators=(",", ":")))
        return 0
    if len(sys.argv) == 3 and sys.argv[1] == "maintenance-refusal":
        payload = load_payload()
        if payload is not None:
            print(maintenance_refusal(payload_tool_input(payload), Path(os.path.realpath(sys.argv[2]))), end="")
        return 0
    if len(sys.argv) == 3 and sys.argv[1] == "plan-op-class":
        payload = load_payload()
        if payload is None:
            return 1
        print(plan_op_class(payload, Path(os.path.realpath(sys.argv[2]))), end="")
        return 0
    if len(sys.argv) == 2 and sys.argv[1] == "directory-change":
        payload = load_payload()
        return 0 if payload is not None and directory_change(payload) else 1
    if len(sys.argv) == 2 and sys.argv[1] == "non-mutating-shell":
        payload = load_payload()
        if payload is None:
            return 1
        return 0 if non_mutating_shell(payload) else 1
    if len(sys.argv) == 2 and sys.argv[1] == "system-change":
        payload = load_payload()
        if payload is not None and simple_tool_name(payload).lower() in SHELL_TOOL_NAMES:
            print(system_change(shell_command_text(payload_tool_input(payload))), end="")
        return 0
    if len(sys.argv) == 5 and sys.argv[1] == "routing-verb":
        payload = load_payload()
        if payload is None:
            return 1
        verb = routing_verb(payload_tool_input(payload),
                            Path(os.path.realpath(sys.argv[2])),
                            Path(os.path.realpath(sys.argv[3])), sys.argv[4], payload_cwd(payload))
        print(verb, end="")
        return 0 if verb else 1
    if len(sys.argv) == 3 and sys.argv[1] in {"prompt-plan-id", "mutation-plan-id"}:
        payload = load_payload()
        if payload is None:
            return 1
        project_root = Path(os.path.realpath(sys.argv[2]))
        if sys.argv[1] == "prompt-plan-id":
            return extract_prompt_plan_id(payload, project_root)
        return extract_mutation_plan_id(payload, project_root)

    if len(sys.argv) != 2:
        return 1
    plan_dir = Path(os.path.realpath(sys.argv[1]))
    payload = load_payload()
    if payload is None:
        return 1
    tool_name = str(payload.get("tool_name") or payload.get("toolName") or "").lower()
    simple_name = tool_name.rsplit("__", 1)[-1]
    tool_input = payload_tool_input(payload)

    if only_reads_or_converses(payload):
        return 0
    if simple_name in SHELL_TOOL_NAMES:
        if bash_is_read_only(tool_input):
            return 0

    targets = write_targets(payload)
    if targets:
        return 0 if all(inside(path, plan_dir) for path in targets) else 1
    # Other shell commands' write targets are not parseable, so a plan path appearing
    # somewhere in it proves nothing about what it writes. Authorize it only when
    # it actually runs a planning helper; otherwise `<mutation>; cat <plan>/x.md`
    # would launder any mutation through the owned-plan allowance.
    if simple_name in SHELL_TOOL_NAMES:
        return 0 if shell_runs_planning_helper(tool_input, plan_dir) else 1
    if references_owned_plan(tool_input, plan_dir):
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

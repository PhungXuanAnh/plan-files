# skill: internal (run by hooks and adapters, not by the agent)
"""What one lexed shell command does: only read, change a system, or unknown.

`command_effect` answers READ or CHANGE only when the program and its operands say so. A
command missing here is UNKNOWN: a gate must not treat that as a read, nor report it as a change.
"""
from __future__ import annotations

import os
import re
from typing import NamedTuple

READ, CHANGE, UNKNOWN = "read", "change", ""

# Programs with no option that writes or runs something, so even operands from xargs are safe.
# `sleep` is not here: a wait can outlive its call, and only a call that is not a read is tracked until it ends.
PLAIN_READERS = {
    "[", "[[", "arch", "b2sum", "base64", "basename", "cat", "cksum", "cmp", "column", "comm", "cut", "df", "diff",
    "dirname", "du", "echo", "egrep", "expr", "false", "fgrep", "fold", "free", "grep", "groups", "head", "hexdump",
    "id", "join", "jq", "locate", "ls", "lsblk", "lscpu", "lsof", "md5sum", "netstat", "nl", "nproc", "od", "paste",
    "pgrep", "printenv", "printf", "ps", "pwd", "readlink", "realpath", "rev", "seq", "sha1sum", "sha256sum",
    "sha512sum", "stat", "strings", "sum", "tac", "tail", "test", "tr", "true", "type", "uname", "uptime",
    "wc", "whereis", "which", "whoami", "zcat", "zgrep",
}
# Builtins that change only the shell that runs them.
SHELL_BUILTINS = {":", "break", "cd", "continue", "declare", "exit", "export", "local", "read", "return", "set",
                  "shopt", "unset", "wait"}
# Read-only unless an option matches: that option writes a file, sets state or runs a program.
GUARDED_READERS = {
    "date": r"-[uR]*s|--s",
    "fd": r"-[A-Za-z]*[xX]|--exec",
    "file": r"-[A-Za-z]*C|--c",
    "journalctl": r"--(flush|relinquish|rotate|setup|sync|update|vacuum)",
    "rg": r"--pre(=|$)|--hostname-bin",
    "sort": r"-[A-Za-z]*o|--o|--co",
    "ss": r"-[A-Za-z]*K|--kill",
    "tree": r"-[A-Za-z]*o",
    "yq": r"-[A-Za-z]*[is]|--in-?p|--split",
}
FILE_WRITERS = {"apply_patch", "chgrp", "chmod", "chown", "cp", "dd", "install", "ln", "mv", "rm", "rmdir", "shred",
                "tee", "touch", "truncate", "unlink"}
SYSTEM_WRITERS = {"createdb", "dropdb", "halt", "killall", "mount", "pkill", "poweroff", "reboot", "shutdown", "umount",
                  "useradd", "userdel", "usermod"}


class Subcommands(NamedTuple):
    reads: set[str]
    changes: set[str]
    # What follows these is another program's command line, not this program's subcommand.
    runners: frozenset[str] = frozenset()


PACKAGES = Subcommands(
    {"freeze", "info", "list", "ls", "outdated", "policy", "search", "show", "view", "why"},
    {"add", "autoremove", "ci", "deprecate", "dist-upgrade", "full-upgrade", "i", "install", "link", "publish", "purge",
     "remove", "rm", "sync", "uninstall", "unlink", "unpublish", "update", "upgrade"},
    frozenset({"dlx", "exec", "run", "start", "test", "x"}))
CONTAINERS = Subcommands(
    {"config", "diff", "events", "history", "images", "info", "inspect", "list", "logs", "ls", "port", "ps", "search",
     "stats", "top", "version"},
    {"build", "commit", "cp", "create", "down", "import", "kill", "load", "pause", "prune", "push", "rename", "restart",
     "rm", "rmi", "start", "stop", "tag", "unpause", "up", "update"},
    frozenset({"exec", "run"}))
CLOUD = Subcommands(
    {"describe", "get-iam-policy", "get-value", "info", "list", "read", "show", "tail"},
    {"add-iam-policy-binding", "create", "delete", "deploy", "disable", "enable", "import", "patch", "promote",
     "remove", "remove-iam-policy-binding", "reset", "resize", "restart", "rollback", "set", "set-iam-policy", "start", "stop",
     "submit", "update"})
FORGE = Subcommands(
    {"checks", "diff", "list", "ls", "status", "view"},
    {"add", "archive", "cancel", "checkout", "clone", "close", "comment", "create", "delete", "develop", "disable",
     "edit", "enable", "fork", "lock", "merge", "pin", "ready", "remove", "rename", "reopen", "rerun", "review", "run",
     "set", "sync", "transfer", "unlock", "unpin", "upload"})
INFRASTRUCTURE = Subcommands(
    {"graph", "list", "output", "providers", "show", "validate", "version"},
    {"apply", "destroy", "force-unlock", "import", "mv", "push", "replace-provider", "rm", "taint", "untaint"})
SUBCOMMANDS = {
    "apt": PACKAGES, "apt-get": PACKAGES, "brew": PACKAGES, "bun": PACKAGES, "cargo": PACKAGES, "composer": PACKAGES,
    "dnf": PACKAGES, "gem": PACKAGES, "npm": PACKAGES, "pip": PACKAGES, "pip3": PACKAGES, "pipx": PACKAGES,
    "pnpm": PACKAGES, "poetry": PACKAGES, "snap": PACKAGES, "uv": PACKAGES, "yarn": PACKAGES, "yum": PACKAGES,
    "docker": CONTAINERS, "docker-compose": CONTAINERS, "podman": CONTAINERS,
    "az": CLOUD, "gcloud": CLOUD,
    "gh": FORGE, "glab": FORGE,
    "terraform": INFRASTRUCTURE, "tofu": INFRASTRUCTURE,
    "helm": Subcommands(
        {"get", "history", "lint", "list", "ls", "search", "show", "status", "template", "version"},
        {"add", "delete", "install", "push", "remove", "rollback", "uninstall", "update", "upgrade"}),
    "kubectl": Subcommands(
        {"api-resources", "api-versions", "can-i", "cluster-info", "current-context", "describe", "diff", "events",
         "explain", "get", "get-contexts", "history", "logs", "status", "top", "version", "view"},
        {"annotate", "apply", "approve", "autoscale", "cordon", "cp", "create", "delete", "deny", "drain", "edit",
         "expose", "label", "patch", "pause", "replace", "restart", "resume", "run", "scale", "set", "set-context",
         "taint", "uncordon", "undo", "use-context"},
        frozenset({"debug", "exec"})),
    "redis-cli": Subcommands(
        {"dbsize", "exists", "get", "hget", "hgetall", "info", "keys", "llen", "lrange", "mget", "ping", "scan",
         "smembers", "ttl", "type", "zrange"},
        {"append", "decr", "del", "expire", "flushall", "flushdb", "hdel", "hset", "incr", "lpop", "lpush", "publish",
         "rename", "rpop", "rpush", "sadd", "set", "setex", "shutdown", "srem", "unlink", "xadd", "zadd", "zrem"}),
    "service": Subcommands({"status"}, {"force-reload", "reload", "restart", "start", "stop"}),
    "systemctl": Subcommands(
        {"cat", "get-default", "is-active", "is-enabled", "is-failed", "list-dependencies", "list-timers",
         "list-unit-files", "list-units", "show", "status"},
        {"daemon-reload", "disable", "edit", "enable", "halt", "hibernate", "isolate", "kill", "link", "mask",
         "poweroff", "preset", "reboot", "reenable", "reload", "reload-or-restart", "reset-failed", "restart", "revert",
         "set-default", "set-property", "start", "stop", "suspend", "try-restart", "unmask"}),
}
# The first word names a group, never a verb: `gh run view` reads a workflow run.
GROUPED = {"gh", "glab"}
AWS = Subcommands(
    {"describe", "filter", "get", "head", "list", "lookup", "ls", "search"},
    {"add", "allocate", "associate", "attach", "authorize", "cancel", "copy", "cp", "create", "delete", "deregister",
     "detach", "disable", "disassociate", "enable", "import", "invoke", "mb", "modify", "mv", "promote", "publish",
     "purge", "put", "rb", "reboot", "register", "release", "remove", "reset", "restore", "revoke", "rm", "run", "send",
     "set", "start", "stop", "sync", "tag", "terminate", "untag", "update"})
# `start-query` only reads, and `get-object` writes a local file.
AWS_EXCEPTIONS = ("start-query", "get-object")

GIT = Subcommands(
    {"annotate", "blame", "cat-file", "check-ignore", "count-objects", "describe", "diff", "diff-tree", "for-each-ref",
     "grep", "log", "ls-files", "ls-remote", "ls-tree", "merge-base", "name-rev", "rev-list", "rev-parse", "shortlog",
     "show", "show-ref", "status", "whatchanged"},
    {"add", "am", "apply", "bisect", "checkout", "cherry-pick", "clean", "clone", "commit", "filter-branch",
     "filter-repo", "gc", "init", "merge", "mv", "prune", "pull", "push", "rebase", "reset", "restore", "revert", "rm",
     "sparse-checkout", "switch", "update-index", "update-ref"})
GIT_VALUE_OPTIONS = {"-C", "-c", "--config-env", "--git-dir", "--namespace", "--work-tree"}
GIT_WRITING_OPTION = re.compile(r"--output|--open-files-in-pager|-O|--upload-pack|--exec")
# Subcommands with their own verbs: the verbs that only read, with "" for no verb at all.
GIT_READING_VERBS = {
    "reflog": {"", "exists", "list", "show"},
    "remote": {"", "get-url", "show"},
    "stash": {"list", "show"},
    "submodule": {"", "status", "summary"},
    "worktree": {"list"},
}
# `git branch NAME` and `git tag NAME` create a ref unless one of these turns NAME into a filter.
GIT_REF_FILTER = {
    "branch": re.compile(r"-l$|--(list|(no-)?contains|(no-)?merged|points-at)\b"),
    "tag": re.compile(r"-[lv]$|-n\d*$|--(list|verify|(no-)?contains|(no-)?merged|points-at)\b"),
}
GIT_REF_CHANGE = re.compile(r"-[a-z]*[dDmMcCfu]$|--(delete|move|copy|force|(un)?set-upstream|edit-description)")
GIT_CONFIG_READ = re.compile(r"-l$|--(list|get)")
GIT_CONFIG_CHANGE = re.compile(r"-e$|--(add|edit|remove-section|rename-section|replace-all|unset)")

SQL_CLIENTS = {"clickhouse-client", "duckdb", "mariadb", "mysql", "psql", "sqlite3"}
SQL_CHANGE = re.compile(r"(?:^(?:-[ce])?|;)\s*(?:alter|create|delete|drop|grant|insert|merge|reindex|replace|revoke"
                        r"|truncate|update|vacuum)\b", re.IGNORECASE)
HTTP_CLIENTS = {"curl", "http", "https", "wget"}
# POST stays unknown: GraphQL, search and RPC endpoints are read through it.
HTTP_CHANGE = re.compile(r"(?:-X|--request=|--method=)?(?:DELETE|PATCH|PUT)$")
UPLOADERS = {"rsync", "scp"}
PREVIEW_OPTIONS = {"--dry-run", "--dry-run=client", "--dry-run=server", "--help"}

SHELLS = {"bash", "sh", "zsh"}
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")
# Programs that run the command after them, with their options that take a value.
WRAPPERS = {
    "command": set(), "doas": {"-u"}, "env": {"-u", "-C"}, "nice": {"-n"}, "nohup": set(), "setsid": set(),
    "sudo": {"-u", "-g", "-h", "-p", "-C", "-T"}, "time": {"-f"}, "timeout": {"-k", "-s"},
    "xargs": {"-a", "-d", "-E", "-I", "-L", "-n", "-P", "-s", "--max-args", "--max-procs", "--replace", "--delimiter"},
}
SSH_VALUE_OPTIONS = {"-b", "-c", "-D", "-E", "-F", "-i", "-J", "-l", "-L", "-m", "-o", "-p", "-R", "-W"}


def without_options(words: list[str], value_options: set[str]) -> list[str]:
    """The words after a program's leading options and their values."""
    index = 0
    while index < len(words) and words[index].startswith("-"):
        if words[index] == "--":
            return words[index + 1:]
        index += 2 if words[index] in value_options else 1
    return words[index:]


def unwrap(words: list[str]) -> tuple[list[str], list[str]]:
    """The wrappers around a command, such as `sudo`, and the wrapped program with its operands."""
    wrappers = []
    while words:
        if ASSIGNMENT.match(words[0]):
            words = words[1:]
            continue
        program = os.path.basename(words[0])
        if program not in WRAPPERS or (program == "command" and words[1:2] in (["-v"], ["-V"])):
            return wrappers, [program, *words[1:]]
        wrappers.append(program)
        words = without_options(words[1:], WRAPPERS[program])
        if program == "timeout":
            words = words[1:]
    return wrappers, []


def shell_text(words: list[str]) -> str:
    """Command text that a shell or ssh receives as an argument, or an empty string."""
    _, words = unwrap(words)
    if not words:
        return ""
    if words[0] in SHELLS:
        for index, word in enumerate(words[1:-1], 1):
            if re.fullmatch(r"-[a-z]*c", word):
                return words[index + 1]
    if words[0] == "ssh":
        return " ".join(without_options(words[1:], SSH_VALUE_OPTIONS)[1:])
    return ""


def executed_by_find(operands: list[str]) -> list[list[str]]:
    """Every command a `find` runs through -exec, -execdir, -ok or -okdir."""
    commands = []
    command = None
    for word in operands:
        if word in {"-exec", "-execdir", "-ok", "-okdir"}:
            command = []
            commands.append(command)
        elif word in {";", "+"}:
            command = None
        elif command is not None:
            command.append(word)
    return commands


def find_effect(operands: list[str]) -> str:
    if "-delete" in operands:
        return CHANGE
    effects = {command_effect(command) for command in executed_by_find(operands)}
    if CHANGE in effects:
        return CHANGE
    if UNKNOWN in effects or any(word.startswith(("-fls", "-fprint")) for word in operands):
        return UNKNOWN
    return READ


# awk code that writes a file, pipes to a command or runs one.
AWK_WRITE = re.compile(r"system\s*\(|print[^;}]*[>|]|\|&?\s*getline|@load")
# Options that run code from a file or write one.
AWK_FILE_OPTION = re.compile(r"-[dDEfilop]|--(debug|dump|exec|file|include|load|pretty|profile)")
AWK_STRING = re.compile(r'"(?:\\.|[^"\\])*"')


def awk_effect(operands: list[str]) -> str:
    for word in operands:
        # A slash can open a regular expression whose quotes would pair up wrongly.
        code = word if "/" in word else AWK_STRING.sub("", word)
        if AWK_FILE_OPTION.match(word) or AWK_WRITE.search(code):
            return UNKNOWN
    return READ


# One sed command or address at a time; `w`, `W` and `e` are left out because they write or execute.
SED_TOKEN = re.compile(
    r"\$\{\w+\}"
    r"|[\s;{}!,$~+=0-9]"
    r"|/(?:\\.|[^/\\])*/[IM]*"
    r"|[sy]([^\w\s\\])(?:\\.|(?!\1).)*\1(?:\\.|(?!\1).)*\1[gpiIm0-9]*"
    r"|[aicr][^\n]*"
    r"|[btT:]\s*\w*"
    r"|[pdDgGhHnNPxlqQFz]", re.DOTALL)


def sed_only_prints(script: str) -> bool:
    position = 0
    while position < len(script):
        token = SED_TOKEN.match(script, position)
        if token is None:
            return False
        position = token.end()
    return True


def sed_effect(operands: list[str]) -> str:
    scripts = []
    plain = []
    takes_script = False
    for word in operands:
        if takes_script:
            scripts.append(word)
            takes_script = False
        elif word.startswith("--expression="):
            scripts.append(word.partition("=")[2])
        elif word == "--expression" or re.fullmatch(r"-[nErsuz]*e", word):
            takes_script = True
        elif not word.startswith("-"):
            plain.append(word)
        elif not re.fullmatch(r"-[nErsuz]+|--(quiet|silent|regexp-extended|null-data|separate|unbuffered)", word):
            return UNKNOWN
    if not scripts:
        scripts = plain[:1]
    if scripts and all(sed_only_prints(script) for script in scripts):
        return READ
    return UNKNOWN


def git_effect(operands: list[str]) -> str:
    configured = False
    while operands and operands[0].startswith("-"):
        if operands[0] in {"-c", "--config-env"}:
            configured = True
        operands = operands[2:] if operands[0] in GIT_VALUE_OPTIONS else operands[1:]
    if not operands:
        return UNKNOWN
    effect = git_subcommand_effect(operands[0], operands[1:])
    # Inline configuration can name a pager or an alias that runs another program.
    return UNKNOWN if configured and effect == READ else effect


def git_subcommand_effect(subcommand: str, rest: list[str]) -> str:
    if subcommand == "clean" and any(re.match(r"-[a-z]*n", word) for word in rest):
        return UNKNOWN  # A preview.
    if subcommand in GIT.changes:
        return CHANGE
    if subcommand in GIT.reads:
        writes = any(GIT_WRITING_OPTION.match(word) for word in rest)
        return UNKNOWN if writes else READ
    options = [word for word in rest if word.startswith("-")]
    names = [word for word in rest if not word.startswith("-")]
    verb = names[0] if names else ""
    if subcommand == "config":
        return git_config_effect(options, names)
    if subcommand in GIT_REF_FILTER:
        if any(GIT_REF_CHANGE.match(word) for word in options):
            return CHANGE
        filters = any(GIT_REF_FILTER[subcommand].match(word) for word in options)
        return READ if filters or not names else CHANGE
    if subcommand not in GIT_READING_VERBS or (subcommand == "submodule" and verb == "foreach"):
        return UNKNOWN
    return READ if verb in GIT_READING_VERBS[subcommand] else CHANGE


def git_config_effect(options: list[str], names: list[str]) -> str:
    if any(GIT_CONFIG_CHANGE.match(word) for word in options):
        return CHANGE
    if any(GIT_CONFIG_READ.match(word) for word in options) or names[:1] in (["get"], ["list"]):
        return READ
    # One name prints its value; a second one sets it.
    return READ if len(names) == 1 else CHANGE


def subcommand_effect(known: Subcommands, words: list[str]) -> str:
    """The effect of the first known subcommand; an earlier word can be a group or an option's value."""
    for word in words:
        if word in known.changes:
            return CHANGE
        if word in known.reads:
            # A change verb further on makes the reading doubtful.
            return UNKNOWN if known.changes.intersection(words) else READ
        if word in known.runners:
            return UNKNOWN
    return UNKNOWN


def forge_api_effect(operands: list[str]) -> str:
    """`gh api`: GET unless a method or a field is given."""
    for index, word in enumerate(operands):
        if word in {"-X", "--method"}:
            method = operands[index + 1] if index + 1 < len(operands) else ""
            return {"GET": READ, "POST": UNKNOWN}.get(method.upper(), CHANGE)
        if HTTP_CHANGE.match(word):
            return CHANGE
        if re.match(r"-[fF]|--(raw-)?field|--input", word):
            return UNKNOWN
    return READ


def command_effect(words: list[str]) -> str:
    """READ, CHANGE or UNKNOWN for one command, judged from its program and operands."""
    if words == ["env"]:
        return READ
    wrappers, words = unwrap(words)
    if not words:
        return UNKNOWN
    program, operands = words[0], words[1:]
    # xargs appends operands this cannot see, and a detached read never reports its end.
    unseen_operands = "xargs" in wrappers and program not in PLAIN_READERS
    if unseen_operands or {"nohup", "setsid"}.intersection(wrappers):
        return CHANGE if command_effect(words) == CHANGE else UNKNOWN
    if PREVIEW_OPTIONS.intersection(operands):
        return UNKNOWN
    if words == ["mount"]:
        return READ
    if program in FILE_WRITERS or program in SYSTEM_WRITERS:
        return CHANGE
    if program in PLAIN_READERS or program in SHELL_BUILTINS or program == "command":
        return READ
    if program in GUARDED_READERS:
        guarded = any(re.match(GUARDED_READERS[program], word) for word in operands)
        return UNKNOWN if guarded else READ
    if program == "find":
        return find_effect(operands)
    if program in {"awk", "gawk", "mawk"}:
        return awk_effect(operands)
    if program == "sed":
        return sed_effect(operands)
    if program in {"uniq", "xxd"}:
        # Their second file operand is the output.
        files = [word for word in operands if not word.startswith("-")]
        return READ if len(files) < 2 and "-r" not in operands else UNKNOWN
    if program == "hostname":
        return UNKNOWN if operands else READ
    if program == "kill":
        return UNKNOWN if operands[:1] in (["-0"], ["-l"]) else CHANGE
    if program == "crontab":
        return READ if "-l" in operands else CHANGE
    if program in SHELLS:
        return READ if operands[:1] == ["-n"] else UNKNOWN
    if program == "git":
        return git_effect(operands)
    if program in GROUPED and operands[:1] == ["api"]:
        return forge_api_effect(operands[1:])
    if program in SUBCOMMANDS:
        named = operands[1:] if program in GROUPED else operands
        return subcommand_effect(SUBCOMMANDS[program], [word.lower() for word in named])
    if program == "aws":
        # `terminate-instances` is known by its verb.
        verbs = [word.partition("-")[0] for word in operands if not word.startswith(AWS_EXCEPTIONS)]
        return subcommand_effect(AWS, verbs)
    if program in SQL_CLIENTS:
        statements = [word.partition("=")[2] if word.startswith("--") else word for word in operands]
        return CHANGE if any(SQL_CHANGE.search(statement) for statement in statements) else UNKNOWN
    if program in HTTP_CLIENTS:
        return CHANGE if any(HTTP_CHANGE.match(word) for word in operands) else UNKNOWN
    if program in UPLOADERS:
        return CHANGE if operands and ":" in operands[-1] else UNKNOWN
    if re.fullmatch(r"python[\d.]*", program) and operands[:1] == ["-m"]:
        return CHANGE if command_effect(operands[1:]) == CHANGE else UNKNOWN
    return UNKNOWN

#!/usr/bin/env python3
# skill: internal (run by hooks and adapters, not by the agent)
"""Per-machine planning state kept outside the project tree.

Session leases and hook logs describe processes on this machine, so they must
not travel with a project folder that is synced or committed to other machines.
"""
from __future__ import annotations

import errno
import hashlib
import os
from pathlib import Path

DIRECTORY_MARK = "user.plan-files.id"
# No plan directory, no mark on it, or a file system that keeps none.
UNMARKED = {errno.ENOENT, errno.ENOTDIR, errno.ENODATA, errno.ENOTSUP}
# Marked already, or a directory this user cannot mark.
UNMARKABLE = {errno.EEXIST, errno.ENOTSUP, errno.EROFS, errno.EACCES, errno.EPERM}


def state_home() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    return Path(base) / "plan-files"


def project_state_dir(root: Path) -> Path:
    root = root.resolve()
    digest = hashlib.sha256(str(root).encode()).hexdigest()[:16]
    return state_home() / f"{root.name}-{digest}"


def mark_directory(plans: Path) -> None:
    """Tell this plan directory from a later one that reuses its inode number.

    The mark is an extended attribute: it survives a rename and never reaches a synced or committed copy.
    """
    try:
        os.setxattr(plans, DIRECTORY_MARK, os.urandom(16).hex().encode(), os.XATTR_CREATE)
    except OSError as error:
        if error.errno not in UNMARKABLE:
            raise


def directory_mark(plans: Path) -> bytes:
    """The mark, or nothing for an unmarked directory; any other failure leaves its owners unknown and is raised."""
    try:
        return os.getxattr(plans, DIRECTORY_MARK)
    except OSError as error:
        if error.errno in UNMARKED:
            return b""
        raise


def own_sessions_dir(root: Path) -> Path:
    return project_state_dir(root) / "sessions"


def sessions_dir(root: Path) -> Path:
    """The session records of root's plan directory, the same ones for every workspace that reaches it."""
    plans = root / "tmp/plan-files"
    mark = directory_mark(plans)
    if not mark:
        return own_sessions_dir(root)
    digest = hashlib.sha256(mark).hexdigest()[:16]
    return state_home() / "plan-directories" / f"{plans.stat().st_ino}-{digest}" / "sessions"


def hook_log_dir(root: Path) -> Path:
    return project_state_dir(root) / "hook-logs"


def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(description="Print this machine's planning state directory for a project root.")
    parser.add_argument("kind", choices=("hook-logs", "sessions"))
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    if args.kind == "hook-logs":
        print(hook_log_dir(args.root))
    else:
        print(sessions_dir(args.root))


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
# skill: internal (run by hooks and adapters, not by the agent)
"""Per-machine planning state kept outside the project tree.

Session leases and hook logs describe processes on this machine, so they must
not travel with a project folder that is synced or committed to other machines.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path


def state_home() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    return Path(base) / "plan-files"


def project_state_dir(root: Path) -> Path:
    root = root.resolve()
    digest = hashlib.sha256(str(root).encode()).hexdigest()[:16]
    return state_home() / f"{root.name}-{digest}"


def record_keeper_file(plans: Path) -> Path:
    """Names the workspace that keeps the session records of one physical plan directory."""
    directory = plans.stat()
    return state_home() / "plan-directories" / f"{directory.st_dev}-{directory.st_ino}"


def record_keeper(root: Path) -> Path | None:
    """The workspace that keeps the session records of root's plan directory, once one is registered.

    Links and bind mounts let several workspaces reach one plan directory, and its tasks need one set of owners.
    """
    plans = root / "tmp/plan-files"
    if not plans.is_dir():
        return None
    file = record_keeper_file(plans)
    if not file.is_file():
        return None
    keeper = Path(file.read_text())
    kept = keeper / "tmp/plan-files"
    # An inode number is reused after its directory is deleted.
    if kept.is_dir() and kept.samefile(plans):
        return keeper
    return None


def own_sessions_dir(root: Path) -> Path:
    return project_state_dir(root) / "sessions"


def sessions_dir(root: Path) -> Path:
    return own_sessions_dir(record_keeper(root) or root)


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

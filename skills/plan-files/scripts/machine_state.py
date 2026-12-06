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


def project_state_dir(root: Path) -> Path:
    root = root.resolve()
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    digest = hashlib.sha256(str(root).encode()).hexdigest()[:16]
    return Path(base) / "plan-files" / f"{root.name}-{digest}"


def sessions_dir(root: Path) -> Path:
    return project_state_dir(root) / "sessions"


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

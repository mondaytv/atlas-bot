"""Retry publishing one existing checkpoint; never rerun or merge engine state."""
from __future__ import annotations

import subprocess
import sys
import time


def safe_push(branch: str, *, runner=subprocess.run, sleep=time.sleep, attempts=3) -> int:
    """Push only when the remote is the checkpoint parent or already this HEAD."""
    if branch not in {"main", "data"}:
        print("Unsupported checkpoint branch")
        return 2

    def git(arguments):
        try:
            result = runner(["git", *arguments], capture_output=True, text=True, timeout=45)
            return result if result.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            return None

    head = git(["rev-parse", "--verify", "HEAD"])
    parent = git(["rev-parse", "--verify", "HEAD^"])
    if head is None or parent is None:
        print("Cannot identify the committed checkpoint and its parent; publication stopped")
        return 1
    local_sha, parent_sha = head.stdout.strip(), parent.stdout.strip()
    for attempt in range(1, attempts + 1):
        remote = git(["ls-remote", "--exit-code", "origin", "refs/heads/" + branch])
        if remote is not None:
            columns = remote.stdout.strip().split()
            remote_sha = columns[0] if columns else None
            if remote_sha == local_sha:
                print("Checkpoint already present on remote; no repeated engine run needed")
                return 0
            if remote_sha != parent_sha:
                print("Remote branch changed independently; publication stopped without merging or overwriting state")
                return 1
            if git(["push", "origin", "HEAD:" + branch]) is not None:
                print("Checkpoint published successfully")
                return 0
        print(f"Checkpoint publication attempt {attempt}/{attempts} was not confirmed")
        if attempt < attempts:
            sleep(2)
    # Do not print captured Git stderr: remote URLs can contain credentials.
    print("Checkpoint publication failed safely; inspect the workflow before any manual recovery")
    return 1


if __name__ == "__main__":
    raise SystemExit(safe_push(sys.argv[1]) if len(sys.argv) == 2 else 2)

"""Publish a committed research checkpoint only; never merge/reset trading state."""
import argparse
import subprocess
import time


def publish(branch, attempts=3):
    if branch not in {"research-state", "research"}:
        raise ValueError("Only isolated research branches may be published")

    def git(*args):
        return subprocess.run(["git", *args], capture_output=True, text=True, timeout=45)

    head = git("rev-parse", "HEAD").stdout.strip()
    parent = git("rev-parse", "HEAD^")
    expected = parent.stdout.strip() if parent.returncode == 0 else None
    if not head:
        return 1
    for attempt in range(attempts):
        try:
            remote = git("ls-remote", "--exit-code", "origin", "refs/heads/" + branch)
            if remote.returncode == 0:
                remote_sha = remote.stdout.split()[0]
                if remote_sha == head:
                    return 0
                if remote_sha != expected:
                    print("Independent research update detected; no merge/force/re-run")
                    return 1
            elif remote.returncode != 2 or expected is not None:
                raise OSError("Cannot confirm research branch")
            if git("push", "origin", "HEAD:refs/heads/" + branch).returncode == 0:
                print("Research checkpoint published")
                return 0
        except (OSError, subprocess.TimeoutExpired):
            pass
        if attempt < attempts - 1:
            time.sleep(2)
    print("Research publication not confirmed; checkpoint preserved, never regenerated")
    return 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("branch", choices=("research-state", "research"))
    raise SystemExit(publish(parser.parse_args().branch))

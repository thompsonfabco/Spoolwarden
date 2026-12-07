#!/usr/bin/env python3
"""Carry a worker branch across the W package move.

  python tools/rename/port_branch.py BRANCH [--repo DIR] [--onto REV] [--name NAME] [--keep-patch FILE]

  1. Finds the merge base of BRANCH and the W commit (--onto, default HEAD).
  2. Runs tools/rename/move_package.py (this checkout's copy, `--skip-guard`) on the merge base and on the tip of BRANCH,
     each in a temporary worktree, and takes the difference of the two moved trees.
  3. Applies that difference with `git apply --3way --index` onto the W commit in a third temporary worktree, on a new
     branch `<BRANCH>-ported` (or --name), and commits it there.
  4. Removes the worktrees, and the new branch when the apply failed, whatever the outcome (success, conflict, error,
     signal). On a conflict the files in conflict are listed and --keep-patch keeps the difference.

Exit status: 0 ported (or nothing to port); 1 the apply conflicted; 2 the run could not complete.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent  # the folder holding this script and move_package.py
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import move_package as mp  # noqa: E402  # the W script, run on both trees


def rev(repo: Path, name: str) -> str:
    """The commit id a revision names; MoveError when it names none."""
    return mp.git(repo, "rev-parse", "--verify", "-q", f"{name}^{{commit}}").stdout.decode().strip()


def moved_tree(repo: Path, commit: str, scratch: Path, label: str, cleanup: mp.Cleanup) -> str:
    """Check `commit` out in a temporary worktree, run the W script on it, return the tree id of the result."""
    wt = scratch / label
    mp.git(repo, "worktree", "add", "--detach", "-q", str(wt), commit)
    cleanup.add(lambda: mp.git(repo, "worktree", "remove", "--force", str(wt), check=False))
    status, _summary, _plan = mp.run(wt, guard=False, sync=True)
    if status not in (0, 1):
        raise mp.MoveError(f"the move script failed on {label}")
    mp.git(wt, "add", "-A")
    return mp.git(wt, "write-tree").stdout.decode().strip()


def port(repo: Path, branch: str, onto: str, name: str | None, keep_patch: Path | None) -> int:
    """Do the port; return the exit status."""
    target_commit = rev(repo, onto)
    tip = rev(repo, branch)
    base = mp.git(repo, "merge-base", tip, target_commit).stdout.decode().strip()
    new_branch = name or f"{branch}-ported"
    if mp.git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{new_branch}", check=False).returncode == 0:
        raise mp.MoveError(f"the branch {new_branch} exists already")
    if base == tip:
        print(f"{branch} has nothing beyond the merge base; nothing to port")
        return 0
    with mp.Cleanup() as cleanup:
        scratch = Path(tempfile.mkdtemp(prefix="w-port-"))
        cleanup.remove_tree(scratch)
        cleanup.add(lambda: mp.git(repo, "worktree", "prune", check=False))
        base_tree = moved_tree(repo, base, scratch, "base", cleanup)
        tip_tree = moved_tree(repo, tip, scratch, "tip", cleanup)
        patch = mp.git(repo, "diff", "--binary", "-M", base_tree, tip_tree).stdout
        if keep_patch is not None:
            keep_patch.write_bytes(patch)
        if not patch.strip():
            print(f"{branch} changes nothing after the move; nothing to port")
            return 0
        patch_file = scratch / "port.patch"
        patch_file.write_bytes(patch)
        onto_wt = scratch / "onto"
        mp.git(repo, "worktree", "add", "-q", "-b", new_branch, str(onto_wt), target_commit)
        done = {"ok": False}  # set once the commit is made, so a failed port leaves no branch behind
        cleanup.add(lambda: None if done["ok"] else mp.git(repo, "branch", "-D", new_branch, check=False))
        cleanup.add(lambda: mp.git(repo, "worktree", "remove", "--force", str(onto_wt), check=False))
        applied = mp.git(onto_wt, "apply", "--3way", "--index", str(patch_file), check=False)
        if applied.returncode != 0:
            conflicted = mp.git(onto_wt, "diff", "--name-only", "--diff-filter=U", check=False).stdout.decode().split()
            print(f"the port of {branch} conflicts:\n" + "\n".join(f"  {path}" for path in conflicted or ["(see below)"]))
            print(applied.stderr.decode("utf-8", "replace").strip())
            return 1
        mp.git(onto_wt, "commit", "-q", "-m", f"chore: port {branch} onto the package move")
        done["ok"] = True
        print(f"ported {branch} as {new_branch}")
        return 0


def main(argv: list[str] | None = None) -> int:
    """Entry point."""
    parser = argparse.ArgumentParser(description="Port a branch across the W package move.")
    parser.add_argument("branch", help="the branch to port")
    parser.add_argument("--repo", default=".", help="a checkout of the repository (default: the current folder)")
    parser.add_argument("--onto", default="HEAD", help="the W commit (default: HEAD)")
    parser.add_argument("--name", help="name of the new branch (default: <branch>-ported)")
    parser.add_argument("--keep-patch", help="also write the difference to this file")
    args = parser.parse_args(argv)
    try:
        repo = Path(mp.git(Path(args.repo), "rev-parse", "--show-toplevel").stdout.decode().strip())
        return port(repo, args.branch, args.onto, args.name, Path(args.keep_patch) if args.keep_patch else None)
    except (mp.MoveError, subprocess.SubprocessError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Checks for the rename sweep. Today: `--wp-files`, the work-package ownership check.

  --wp-files [--rev COMMIT]   read every tests/rename_wp/*.files and fail when two work packages whose state is `open`
                              list the same path. Without --rev the files come from the working tree; with --rev they
                              come from that commit (`git show`), so a gate checks the commit it is judging.

Ownership file format (tests/rename_wp/<WP>.files):
  line 1       `STATE | open` or `STATE | merged`
  other lines  one path per line, repository-relative, forward slashes; a path in a sibling repository is written
               `<repo>:<path>` so it can never equal a path of this repository; blank lines and lines starting with `#`
               are ignored.

Exit status: 0 and no output when no two open lists share a path; 1 and one line per shared path naming the packages;
2 when a file is malformed (bad line 1, unknown state, duplicate path in one file, absolute or backslash path) or git
cannot supply the commit's files.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent  # repository root
WP_DIR = "tests/rename_wp"  # repository-relative folder holding the ownership files
STATES = ("open", "merged")  # the two states line 1 may name


class WpFilesError(Exception):
    """A work-package ownership file is malformed or cannot be read."""


def parse_wp_file(name: str, text: str) -> tuple[str, list[str]]:
    """Return (state, paths) of one ownership file's text; raise WpFilesError when it is malformed."""
    lines = text.splitlines()
    first = [part.strip() for part in lines[0].split("|")] if lines else []
    if len(first) != 2 or first[0] != "STATE":
        raise WpFilesError(f"{name}: line 1 must be `STATE | open` or `STATE | merged`")
    state = first[1]
    if state not in STATES:
        raise WpFilesError(f"{name}: unknown state {state!r} on line 1")
    paths: list[str] = []
    for number, raw in enumerate(lines[1:], start=2):
        path = raw.strip()
        if not path or path.startswith("#"):
            continue
        body = path.split(":", 1)[1] if ":" in path else path
        if "\\" in path or path.startswith("/") or body.startswith("/") or (len(path) > 1 and path[1] == ":"):
            raise WpFilesError(f"{name}:{number}: path must be relative with forward slashes: {path}")
        if path in paths:
            raise WpFilesError(f"{name}:{number}: duplicate path {path}")
        paths.append(path)
    return state, paths


def _git(root: Path, *args: str) -> str:
    """Run git in root and return its stdout; raise WpFilesError on failure."""
    done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, encoding="utf-8")
    if done.returncode != 0:
        raise WpFilesError(f"git {' '.join(args)}: {done.stderr.strip()}")
    return done.stdout


def read_wp_files(root: Path, rev: str | None) -> dict[str, tuple[str, list[str]]]:
    """Return {WP id: (state, paths)} read from the working tree, or from commit `rev` when given."""
    texts: dict[str, str] = {}
    if rev is None:
        for file in sorted((root / WP_DIR).glob("*.files")):
            texts[file.stem] = file.read_text(encoding="utf-8")
    else:
        names = _git(root, "ls-tree", "-r", "--name-only", rev, "--", WP_DIR + "/").splitlines()
        for name in sorted(n for n in names if n.endswith(".files")):
            texts[Path(name).stem] = _git(root, "show", f"{rev}:{name}")
    return {wp: parse_wp_file(f"{WP_DIR}/{wp}.files", text) for wp, text in texts.items()}


def open_overlaps(lists: dict[str, tuple[str, list[str]]]) -> dict[str, list[str]]:
    """Return {path: [WP ids]} for every path listed by two or more open packages."""
    owners: dict[str, list[str]] = {}
    for wp, (state, paths) in sorted(lists.items()):
        if state != "open":
            continue
        for path in paths:
            owners.setdefault(path, []).append(wp)
    return {path: wps for path, wps in sorted(owners.items()) if len(wps) > 1}


def check_wp_files(root: Path, rev: str | None) -> int:
    """Run the --wp-files check; print each shared path and return the exit status."""
    try:
        lists = read_wp_files(root, rev)
    except (WpFilesError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    overlaps = open_overlaps(lists)
    for path, wps in overlaps.items():
        print(f"{path}: listed by open packages {', '.join(wps)}")
    return 1 if overlaps else 0


def main(argv: list[str] | None = None, root: Path = ROOT) -> int:
    """Entry point; `root` is the repository to check (tests pass a temporary one)."""
    parser = argparse.ArgumentParser(description="Rename sweep checks.")
    parser.add_argument("--wp-files", action="store_true", help="fail when two open work packages share a path")
    parser.add_argument("--rev", help="with --wp-files: read the ownership files from this commit")
    args = parser.parse_args(argv)
    if args.rev and not args.wp_files:
        parser.error("--rev needs --wp-files")
    if args.wp_files:
        return check_wp_files(root, args.rev)
    parser.error("no check selected (use --wp-files)")
    return 2


if __name__ == "__main__":
    sys.exit(main())

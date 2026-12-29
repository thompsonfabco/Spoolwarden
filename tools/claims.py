#!/usr/bin/env python3
"""The list of release claims, docs/claims.json: its rules, the rows of one release and their proofs.

  claims.py check --release X.Y.Z [--ref REF] [--require-history]   the list, and the proofs of that release's rows
  claims.py confirm --release X.Y.Z --ref REF                       mark rows whose proof files did not change

A release that has its tag is proved in the tag; the coming one in REF (default: the files on disk).
`confirm` changes only rows whose proof files are identical to those of the release they were checked for;
their tests must be green as well. Every other row is read by a person.
"""
from __future__ import annotations

import argparse
from fnmatch import fnmatchcase
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]  # the repository this file is in
CLAIMS = ROOT / "docs" / "claims.json"  # the only source of the claims
NEEDED = ("id", "from", "until", "checked_for", "state", "sentence", "platforms", "scope", "proof", "result",
          "test_result", "limit", "wording", "places", "date")  # the fields every row has
PROOF_KEYS = {"file", "has", "lacks", "only_here"}  # what a proof may say
PLACE_KEYS = {"repo", "file", "has", "lacks", "heading"}  # what a place may say
REPOS = {"hub", "site"}  # the repositories a place may be in
DOCUMENTS = ("*.md", "docs/*.md", "docs/architecture/*.md", "docs/diagrams/*.html", "release-notes/*.md",
             "station/*.md", "station/panel/*.md", "services/vision/*.md", "services/vision/docs/*.md", "tokens/*.md",
             "server/spoolwarden/cli/help_text.py", "**/README.md")  # guides, papers, release notes and command help
NOT_DOCUMENTS = {"AGENTS.md", "CLAUDE.md"}  # instructions for helpers, not guides
NOT_SEARCHED = {"tests", "node_modules", "build", "dist", "venv"}  # folders, as are the hidden ones


def version(text: str) -> tuple[int, int, int]:
    """'0.10.0' as numbers, so that it comes after '0.9.0'."""
    parts = text.split(".")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        raise ValueError(f"not a release number: {text!r}")
    return int(parts[0]), int(parts[1]), int(parts[2])


def valid(row: dict, release: str) -> bool:
    return version(row["from"]) <= version(release) and (not row["until"] or version(release) <= version(row["until"]))


def rows_for(data: dict, release: str) -> list[dict]:
    return [row for row in data["claims"] if valid(row, release)]


def shape(data: dict) -> list[str]:
    """What is wrong with the list itself."""
    wrong = []
    seen: list[dict] = []  # the rows before this one, for the overlap check
    for row in data["claims"]:
        name = f"{row.get('id')} from {row.get('from')}"
        missing = [key for key in NEEDED if key not in row]
        if missing:
            wrong.append(f"{name}: no {', '.join(missing)}")
            continue
        if not row["proof"]:
            wrong.append(f"{name}: no proof")
        for kind, keys in (("proof", PROOF_KEYS), ("places", PLACE_KEYS)):
            wrong += [f"{name}: {kind} entry without a file or with an unknown key: {entry}" for entry in row[kind]
                      if "file" not in entry or set(entry) - keys]
            wrong += [f"{name}: an empty text in {kind}: {entry}" for entry in row[kind]
                      if any(value == "" for value in entry.values())]
        wrong += [f"{name}: a place in an unknown repository: {entry}" for entry in row["places"]
                  if entry.get("repo") not in REPOS]
        wrong += [f"{name}: the place {entry['file']} names no heading and no text" for entry in row["places"]
                  if entry.get("repo") == "hub" and not {"heading", "has", "lacks"} & set(entry)]
        if row["state"] not in data["states"]:
            wrong.append(f"{name}: unknown state {row['state']}")
        if row["until"] and version(row["until"]) < version(row["from"]):
            wrong.append(f"{name}: until is before from")
        for other in seen:
            if other["id"] != row["id"]:
                continue
            first = max(other["from"], row["from"], key=version)  # the only release where an overlap must start
            if valid(other, first) and valid(row, first):
                wrong.append(f"{row['id']}: two rows are true for {first}")
        seen.append(row)
    wrong += [f"no_claim entry without a file and a reason: {entry}" for entry in data["no_claim"]
              if not (entry.get("file") and entry.get("reason"))]
    return wrong


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, encoding="utf-8")


def has_ref(root: Path, ref: str) -> bool:
    return _git(root, "rev-parse", "--verify", "--quiet", ref + "^{commit}").returncode == 0


def _text(root: Path, ref: str | None, file: str) -> str | None:
    """The file in `ref`, or on disk when `ref` is None; None when it is not there."""
    if ref is None:
        path = root / file
        return path.read_text(encoding="utf-8").replace("\r\n", "\n") if path.is_file() else None
    found = _git(root, "show", f"{ref}:{file}")
    return found.stdout.replace("\r\n", "\n") if found.returncode == 0 else None


def _users(root: Path, ref: str | None, name: str) -> list[str]:
    """The Hub program files that use `name`."""
    if ref is None:
        files = (root / "server" / "spoolwarden").rglob("*.py")
        return sorted(p.relative_to(root).as_posix() for p in files if name in p.read_text(encoding="utf-8"))
    found = _git(root, "grep", "-l", "-w", "-F", name, ref, "--", "server/spoolwarden/*.py")
    return sorted(line.split(":", 1)[1] for line in found.stdout.splitlines())


def proofs(rows: list[dict], ref: str | None, root: Path = ROOT) -> list[str]:
    """What the proofs of `rows` do not show in `ref` (None: the files on disk)."""
    wrong = []
    for row in rows:
        for proof in row["proof"]:
            where = f"{row['id']}: {proof['file']} in {ref or 'the files here'}"
            text = _text(root, ref, proof["file"])
            if text is None:
                wrong.append(f"{where}: not there")
                continue
            if "has" in proof and proof["has"] not in text:
                wrong.append(f"{where}: does not hold {proof['has']!r}")
            if "lacks" in proof and proof["lacks"] in text:
                wrong.append(f"{where}: holds {proof['lacks']!r}")
            if "only_here" in proof and _users(root, ref, proof["only_here"]) != [proof["file"]]:
                wrong.append(f"{where}: {proof['only_here']} is used elsewhere")
    return wrong


def headings(text: str) -> set[str]:
    """The headings of a guide; a '#' line inside a code block is not one."""
    found, fenced = set(), False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif not fenced and line.startswith("#"):
            found.add(line.lstrip("#").strip())
    return found


def places(rows: list[dict], root: Path = ROOT) -> list[str]:
    """Places of the rows in this repository that are not there or do not say what the row says."""
    wrong = []
    for row in rows:
        for place in (p for p in row["places"] if p["repo"] == "hub"):
            text = _text(root, None, place["file"])
            if text is None:
                wrong.append(f"{row['id']}: {place['file']} is not there")
            elif "heading" in place and place["heading"] not in headings(text):
                wrong.append(f"{row['id']}: {place['file']} has no heading {place['heading']!r}")
            elif place.get("has", "") not in text or ("lacks" in place and place["lacks"] in text):
                wrong.append(f"{row['id']}: {place['file']} does not say what the row says")
    return wrong


def documents(root: Path = ROOT) -> list[str]:
    """The documents of the repository that must have a row or a reason for having none."""
    found = set()
    for pattern in DOCUMENTS:
        for path in root.glob(pattern):
            parts = path.relative_to(root).parts
            if path.name not in NOT_DOCUMENTS and not any(p.startswith(".") or p in NOT_SEARCHED for p in parts[:-1]):
                found.add("/".join(parts))
    return sorted(found)


def unlisted(data: dict, found: list[str]) -> list[str]:
    """The documents that are neither the place of a row nor listed as making no claim."""
    placed = {p["file"] for row in data["claims"] for p in row["places"] if p["repo"] == "hub"}
    return [name for name in found if name not in placed
            and not any(fnmatchcase(name, entry["file"]) for entry in data["no_claim"])]


def coverage(data: dict, found: list[str]) -> list[str]:
    """What is wrong between the documents, the places and `no_claim`."""
    placed = {p["file"] for row in data["claims"] for p in row["places"] if p["repo"] == "hub"}
    wrong = [f"{name}: no row names it and no_claim does not list it" for name in unlisted(data, found)]
    for entry in data["no_claim"]:
        matched = [name for name in found if fnmatchcase(name, entry["file"])]
        if not matched:
            wrong.append(f"no_claim {entry['file']}: no such document")
        wrong += [f"{name}: a row's place and listed in no_claim" for name in matched if name in placed]
    return wrong


def check(data: dict, release: str, ref: str | None = None, require_history: bool = False,
          root: Path = ROOT) -> tuple[list[str], list[str]]:
    """(wrong, skipped) for the rows of `release`."""
    wrong, skipped = shape(data), []
    if wrong:
        return wrong, skipped
    tag = "v" + release
    where = tag if has_ref(root, tag) else ref
    for row in rows_for(data, release):
        if row["checked_for"] != release:
            wrong.append(f"{row['id']}: checked for {row['checked_for']}, not for {release}")
        elif where is not None and not has_ref(root, where):
            skipped.append(f"{row['id']}: no history for {where}")
        else:
            wrong += proofs([row], where, root)
    if require_history:
        wrong += skipped
    return wrong, skipped


def confirm(data: dict, release: str, ref: str, root: Path = ROOT) -> tuple[list[str], list[str]]:
    """Set `checked_for` on the rows whose proof files are unchanged; (confirmed ids, ids to read)."""
    done, read = [], []
    for row in rows_for(data, release):
        if row["checked_for"] == release:
            continue
        old = "v" + row["checked_for"]
        files = {p["file"] for p in row["proof"]}
        same = has_ref(root, old) and all(
            _text(root, ref, f) is not None and _text(root, old, f) == _text(root, ref, f) for f in files)
        if same and not proofs([row], ref, root):
            row["checked_for"] = release
            done.append(row["id"])
        else:
            read.append(row["id"])
    return done, read


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("command", choices=("check", "confirm"))
    parser.add_argument("--release", required=True)
    parser.add_argument("--ref")
    parser.add_argument("--require-history", action="store_true")
    args = parser.parse_args(argv)
    data = json.loads(CLAIMS.read_text(encoding="utf-8"))
    if args.command == "confirm":
        if not args.ref:
            parser.error("confirm needs --ref")
        done, read = confirm(data, args.release, args.ref)
        CLAIMS.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
        print("confirmed: " + (", ".join(done) or "none"))
        print("to be read: " + (", ".join(read) or "none"))
        return 0
    wrong, skipped = check(data, args.release, args.ref, args.require_history)
    if not shape(data):  # the guides of the files here: the release job has the tag checked out
        wrong += places(rows_for(data, args.release), ROOT) + coverage(data, documents(ROOT))
    for line in skipped:
        print("SKIPPED " + line)
    for line in wrong:
        print("WRONG " + line)
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())

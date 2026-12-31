"""Offline ownership checks. CI also runs guard() from the trusted base."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path("tools/architecture")
OWNERS = ("hub", "surfaces")
EXCEPTIONS = tuple(f"{ROOT.as_posix()}/{name}/exceptions.json" for name in OWNERS)
WORKFLOW = ".github/workflows/server.yml"
REQUIRED = (
    WORKFLOW, *EXCEPTIONS,
    "tools/architecture/references.py", "tools/architecture/test_references.py",
    *(f"tools/architecture/{owner}/references.json" for owner in OWNERS),
    "tools/architecture/hub/policy.json",
    "tools/architecture/surfaces/policy.json",
    "tools/architecture/surfaces/contracts.json",
    "tools/architecture/surfaces/vendor.json",
    *(f"tools/architecture/{name}.py"
      for owner in ("check", *OWNERS) for name in (owner, "test_" + owner)),
)


def reject_fraction(token):
    raise ValueError(f"expected integer numeric field, got {token}")


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def records(data):
    values = json.loads(data.decode("utf-8"), object_pairs_hook=unique_keys,
                        parse_float=reject_fraction, parse_constant=reject_fraction)
    if not isinstance(values, list):
        raise ValueError("expected an exception array")
    entries = set()
    for value in values:
        if not isinstance(value, dict) or not value:
            raise ValueError("expected a nonempty exception object")
        entry = json.dumps(value, sort_keys=True, allow_nan=False)
        if entry in entries:
            raise ValueError("duplicate exception")
        entries.add(entry)
    return entries


def git(*args):
    return subprocess.check_output(["git", *args])


def commitments(revision, path):
    # The trusted guard runs on stdin under -I. Never import candidate helpers.
    data = git("show", f"{revision}:{path}")
    table = json.loads(data.decode("utf-8-sig"), object_pairs_hook=unique_keys)
    if not isinstance(table, dict):
        raise ValueError(f"{path}: expected role dictionary")
    result = {}
    for role, anchor in table.items():
        digest = anchor.get("sha256") if isinstance(anchor, dict) else None
        if (not re.fullmatch("[a-z][a-z0-9-]*", role) or not isinstance(digest, str)
                or not re.fullmatch("[0-9a-f]{64}", digest)):
            raise ValueError(f"{path}: invalid commitment for {role}")
        result[role] = digest
    return result


def guard(base, approval):
    """Compare committed objects before running code from the candidate."""
    if not re.fullmatch("[0-9a-f]{40}", base) or base == "0" * 40:
        raise ValueError("missing trusted commit")
    if git("cat-file", "-t", base).strip() != b"commit":
        raise ValueError("base must be a commit")
    for path in EXCEPTIONS:
        before = records(git("show", f"{base}:{path}"))
        after = records(git("show", f"HEAD:{path}"))
        if after - before:
            raise ValueError(f"{path}: new or changed legacy exception")
        dictionary = path.removesuffix("exceptions.json") + "references.json"
        old = commitments(base, dictionary)
        new = commitments("HEAD", dictionary)
        for role in old.keys() & new.keys():
            if old[role] != new[role]:
                raise ValueError(f"{dictionary}: rebound role {role}")
        for entry in after:
            for role in re.findall(r"\[\[ref:([a-z][a-z0-9-]*)\]\]", entry):
                if role not in old or role not in new:
                    raise ValueError(f"{path}: missing retained binding {role}")
    changed = git("diff", "--no-renames", "--name-only", "-z", base, "HEAD",
                  "--", WORKFLOW, ROOT.as_posix()).split(b"\0")
    sensitive = set(changed) - {b"", *(path.encode() for path in EXCEPTIONS)}
    if sensitive:
        tree = git("rev-parse", "HEAD^{tree}").decode().strip()
        if approval != f"{base}:{tree}":
            raise ValueError(f"independent architecture review required for {base}:{tree}")


def validate():
    for name in REQUIRED:
        path = Path(name)
        if not path.is_file() or any(p.is_symlink() for p in (path, *path.parents)):
            raise ValueError(f"missing or redirected file: {name}")
    for name in EXCEPTIONS:
        records(Path(name).read_bytes())
    from references import inventory
    for owner in OWNERS:
        inventory(ROOT / owner)


def main():
    failed = False
    try:
        validate()
    except (ValueError, OSError) as exc:
        print(f"architecture: {exc}", file=sys.stderr)
        failed = True
    commands = [[str(ROOT / f"{owner}.py")] for owner in OWNERS]
    commands.append(["-m", "unittest", "discover", "-s", str(ROOT), "-p", "test_*.py"])
    for args in commands:
        try:
            status = subprocess.run([sys.executable, "-B", *args], check=False).returncode
        except OSError as exc:
            print(exc, file=sys.stderr)
            status = 1
        if status:
            print(f"architecture: {args} exited {status}", file=sys.stderr)
            failed = True
    return int(failed)


if __name__ == "__main__":
    if sys.argv[1:] == ["--guard"]:
        guard(os.environ["ARCH_BASE"], os.environ.get("ARCH_REVIEW", ""))
    elif sys.argv[1:]:
        raise SystemExit("unexpected arguments")
    else:
        raise SystemExit(main())

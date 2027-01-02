"""Resolve reviewed source quotations in ownership declarations, offline."""
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import re
import sys

ROLE = r"[a-z][a-z0-9-]*"
SLOT = re.compile(r"\[\[ref:(" + ROLE + r")\]\]")
FIELDS = {"path", "line", "column", "length", "sha256"}


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key!r}")
        result[key] = value
    return result


def read(path):
    if any(p.is_symlink() or getattr(p, "is_junction", lambda: False)()
           for p in (*reversed(path.parents), path)) or not path.is_file():
        raise ValueError(f"missing or redirected file: {path}")
    try:
        return path.read_bytes().decode("utf-8-sig")
    except OSError as exc:
        raise ValueError(f"unreadable file: {path}") from exc


def load(path):
    return json.loads(read(path), object_pairs_hook=unique)


def literal(root, role, anchor):
    if not isinstance(anchor, dict) or set(anchor) != FIELDS:
        raise ValueError(f"{role}: invalid anchor fields")
    path = anchor["path"]
    if (not isinstance(path, str) or not path.isprintable()
            or "\\" in path or ":" in path or ".git" in path.casefold().split("/")
            or path.casefold().startswith("tools/architecture/")
            or any(not part or part.endswith((" ", ".")) for part in path.split("/"))):
        raise ValueError(f"{role}: invalid source path")
    line, column, length = (anchor[key] for key in ("line", "column", "length"))
    if any(type(n) is not int or n < 1 for n in (line, column, length)):
        raise ValueError(f"{role}: invalid coordinates")
    digest = anchor["sha256"]
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError(f"{role}: invalid digest")
    lines = read(root / path).split("\n")
    if line > len(lines):
        raise ValueError(f"{role}: missing line in {path}")
    value = lines[line - 1][column - 1:column - 1 + length]
    if (len(value) != length or not value.strip() or "[[ref" in value
            or sha256(value.encode("utf-8")).hexdigest() != digest):
        raise ValueError(f"{role}: source mismatch at {path}:{line}:{column}")
    return value


def bindings(folder):
    folder = folder.absolute()
    if folder.parent.parts[-2:] != ("tools", "architecture") or folder.name not in ("hub", "surfaces"):
        raise ValueError(f"invalid policy directory {folder}")
    anchors = load(folder / "references.json")
    if not isinstance(anchors, dict) or any(not re.fullmatch(ROLE, key) for key in anchors):
        raise ValueError("invalid reference dictionary")
    table = {}
    for role, anchor in anchors.items():
        value = literal(folder.parents[2], role, anchor)
        table[role] = {**anchor, "value": value}
    return table


def resolve(value, table, uses):
    if isinstance(value, str) and '[[ref' not in value:
        return value

    def replace(match):
        role = match[1]
        if role not in table:
            raise ValueError(f"unknown reference {role}")
        uses[role] += 1
        return table[role]["value"]

    if isinstance(value, str):
        result = SLOT.sub(replace, value)
        if "[[ref" in result:
            raise ValueError("malformed or nested reference")
        return result
    if isinstance(value, list):
        return [resolve(item, table, uses) for item in value]
    if isinstance(value, dict):
        pairs = ((resolve(k, table, uses), resolve(v, table, uses)) for k, v in value.items())
        return unique(pairs)
    return value


def expand(value, folder):
    """Expand one parsed JSON value. The caller must reject duplicate raw keys."""
    return resolve(value, bindings(folder), Counter())


def inventory(folder):
    table = bindings(folder)
    uses = Counter()
    declarations = {}
    for path in sorted(folder.glob("*.json")):
        if path.name != "references.json":
            declarations[path.name] = resolve(load(path), table, uses)
    for role, entry in table.items():
        if not uses[role]:
            raise ValueError(f"{folder.name}: unused reference {role}")
        entry["uses"] = uses[role]
    return {"references": table, "declarations": declarations}


if __name__ == "__main__":
    if sys.argv[1:] != ["--show"]:
        raise SystemExit("usage: python -B tools/architecture/references.py --show")
    root = Path(__file__).parent
    print(json.dumps({name: inventory(root / name) for name in ("hub", "surfaces")},
                     ensure_ascii=False, indent=2, allow_nan=False))

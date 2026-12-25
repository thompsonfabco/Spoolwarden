#!/usr/bin/env python3
"""Checks for the rename sweep and the native install: the old-name guard and the work-package ownership check.

  (no option)                 the guard: scan the repository for old names and compare with tests/old_names.txt; in
                              RUNTIME_AREAS also refuse Python that builds an old name while it runs
  --wp-files [--rev COMMIT]   read every tests/rename_wp/*.files and fail when two work packages whose state is `open`
                              list the same path. Without --rev the files come from the working tree; with --rev they
                              come from that commit (`git show`), so a gate checks the commit it is judging.
  --gate BASE [--branch B] [--rev COMMIT]
                              the merge gate: compare the guard file and the ownership files of COMMIT (default HEAD;
                              `WORKTREE` reads the working tree) with those of BASE. A raised COUNT, or a new or changed
                              KEEP, BRIDGE or PENDING line, is refused unless the branch (B, else the current branch) is
                              `rename/<WP>` or `native/<WP>`, <WP> owns something in BASE, an OWNS line of BASE gives
                              <WP> the class and area (a COUNT raise: that of the COUNT; a KEEP/BRIDGE line: the area of
                              its glob's literal prefix among the areas of its row family, for every class of that family
                              on the lines it takes, or its regex matches when it takes none), and every new KEEP/BRIDGE
                              line cites a ROW of BASE. A KEEP/BRIDGE line whose only change is a lower <max> is free,
                              like a lowered COUNT. Any change to an OWNS or ROW line is refused unless the branch is
                              `rename/A4`, `rename/W` or `native/NI-0`; a PATHS change unless it is `rename/W`. On those
                              three branches a new or changed KEEP/BRIDGE line needs no OWNS line (it must still cite a
                              ROW of BASE and match something). On `native/NI-0` only, COUNT lines of a class that has
                              no COUNT line in BASE are that class's baseline, not a raise. Any other branch may only lower counts. When BASE
                              has no guard file the gate passes (bootstrap: the guard's own merge is judged by its test
                              alone).
  --tighten                   rewrite every COUNT line down to the current count (never up)
  --baseline [--fit-keep]     rewrite all COUNT lines from the current tree (a COUNT line for every baseline area, so
                              each is a known area); with --fit-keep also set every KEEP/BRIDGE <max> to its current
                              count. Hand-written lines of any other kind are kept as they are.

The guard. Classes (a hit is one line of a file for one class, or, with `PATHS | on`, a tracked path):
  N1 filament-kit in any spelling   N2 the `fkit` word   N3 `fksync`/`fkpack`/`FKSYNC_`   N4 `FK_X`, `fk-x`, `fk_x`, `fkX`
  N5 `KitApi` `KitCap` `KitRoute` `KitProxy` `KitWire`   N6 the prose "the kit" and "Kit API"
  N7 Spoolman: `spoolman` in any case, `7912`, `/api/v1/` (a content class only, never checked on paths)
Row families: N1-N6 belong to the K/H/R rows, N7 to the S rows. A KEEP/BRIDGE line takes only the classes of its row's
family, and each family has its own areas (the prefixes of its classes' COUNT and OWNS lines).
Scanned: `git ls-files` (a walk of the tree when there is no .git), minus ITSELF (the guard's own files), SKIP_DIRS and
SKIP_SUFFIXES (as tests/test_no_absent_references.py). Release notes are scanned.

Data file tests/old_names.txt, one line each, fields separated by `|` (KEEP and BRIDGE: by ` | ` with spaces, so a regex
may hold a bare `|`; the regex and glob may not hold ` | `, the reason may). Blank lines and `#` lines are ignored.
  ROW | <id>                                  a row id of the plan that KEEP/BRIDGE lines may cite (`[KHRS]<n>`)
  KEEP | <glob> | <regex> | <max> | <ROW> | <reason>     (the row is a K row, H1 or an S row)
  BRIDGE | <glob> | <regex> | <max> | <ROW> | <retire at version or never>     (the row is an R row or an S row)
  PENDING | <path glob> | <WP>               covers paths while tests/rename_wp/<WP>.files says `open`; fails once `merged`
  COUNT | <class> | <area> | <n>             lines allowed per class and area (a missing line is 0)
  PATHS | on|off                              `on`: a tracked path matching N1-N4 and covered by no KEEP/BRIDGE/PENDING fails
  OWNS | <WP> | <class> | <area>             the gate lets <WP> raise that class in that area; an empty area is a grant
                                              for every area (it does not compete in the longest-prefix choice)

Hit model. Areas are the path prefixes named in COUNT and OWNS lines of a family's classes, plus the empty prefix; the
longest prefix wins. For each line of a file with at least one hit, and for each family with a class on that line, the
KEEP/BRIDGE lines of that family whose glob matches the path are tried in file order; the first whose regex matches the
line text takes the line for every class of its family and counts one toward its <max>. The classes of a family nobody
takes count one each toward COUNT of the path's area in that family (so a line kept under H1 still counts its N7 hit). The check fails when a KEEP/BRIDGE line has
more taken lines than <max>, when a COUNT is exceeded, when a KEEP/BRIDGE line is dead (no scanned path matches its glob,
or its regex matches neither a line of a matching file nor the path of one; path matches count while PATHS is off, so
host-layout path globs stay alive), when a PENDING glob matches no path or names a merged (or unknown) package, and, with
PATHS on, for every uncovered N1-N4 path. A path hit is never counted, only covered or failed.

Ownership file format (tests/rename_wp/<WP>.files):
  line 1       `STATE | open` or `STATE | merged`
  other lines  one path per line, repository-relative, forward slashes; a path in a sibling repository is written
               `<repo>:<path>` so it can never equal a path of this repository; blank lines and lines starting with `#`
               are ignored.

Exit status: 0 when the check passes; 1 and one line per finding when it fails; 2 when an input is malformed (an
ownership file or the guard file) or git cannot supply what was asked.
"""
from __future__ import annotations

import argparse
import ast
import bisect
import fnmatch
import io
import os
import re
import subprocess
import sys
import tarfile
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent  # repository root
WP_DIR = "tests/rename_wp"  # repository-relative folder holding the ownership files
STATES = ("open", "merged")  # the two states line 1 may name
GUARD_PATH = "tests/old_names.txt"  # repository-relative guard data file
ITSELF = {GUARD_PATH, "tests/test_old_names.py", "tests/test_check_old_names.py", "tools/check_old_names.py",
          "tools/rename/move_package.py", "tools/rename/port_branch.py", "tests/test_rename_move.py"}  # the guard's own files and the W move script with its tests, never scanned
ITSELF_PREFIX = WP_DIR + "/"  # the ownership files are the guard's own files too
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".pytest_cache", "pytest-tmp", "_vendor", ".gradle", ".venv", "venv"}  # as tests/test_no_absent_references.py
SKIP_SUFFIXES = {".lock", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".icns", ".svg", ".woff", ".woff2",
                 ".ttf", ".otf", ".eot", ".tiff"}  # binary and generated files, as tests/test_no_absent_references.py
CLASSES = {  # class id -> pattern of one old-name form
    "N1": r"(?i)filament[-_ ]?kit",
    "N2": r"(?<![A-Za-z0-9])fkit(?![A-Za-z0-9])",
    "N3": r"(?<![A-Za-z0-9])(?:fk(?:sync|pack)|FKSYNC_)",
    "N4": r"(?<![A-Za-z0-9])(?:FK_[A-Z]|fk[-_][a-z]|fk[A-Z])",
    "N5": r"\bKit(?:Api|Cap|Route|Proxy|Wire)\b",
    "N6": r"(?i)\bthe kit\b|\bKit API\b",
    "N7": r"(?i)spoolman|7912|/api/v1/",
}
CLASS_RX = {name: re.compile(pattern) for name, pattern in CLASSES.items()}  # compiled CLASSES
PATH_CLASSES = ("N1", "N2", "N3", "N4")  # classes checked on tracked paths when PATHS is on
RUNTIME_AREAS = ("tools/at02/", "server/tests/at02/")  # Python here may not build an old name while it runs
STEM_RX = re.compile("(?:FK_|fk[-_]|filament[-_])(?=\0)")  # an old prefix with a part the check cannot know after it
FAMILY = {"N1": "K", "N2": "K", "N3": "K", "N4": "K", "N5": "K", "N6": "K", "N7": "S"}  # class -> row family that may take it
FAMILY_CLASS = {"K": "N1", "S": "N7"}  # the class a family's placeholder COUNT lines name (a known area with no hits)
BASELINE_AREAS = ["server/tests/", "server/spoolwarden/", "server/spoolwarden/bridge/klipper/", "server/", "android/",
                  "pc-sync/", "install/", "get.sh", "tools/make_release.sh", "tools/", ".github/", "station/",
                  "printer-pack/", "tests/allowlists/", "tests/", "docs/", "release-notes/", ""]  # areas of a new baseline
OWNS_BRANCHES = ("rename/A4", "rename/W", "native/NI-0")  # the only branches that may change OWNS or ROW lines
WP_PREFIXES = ("rename/", "native/")  # branch prefixes followed by a work-package id
CLASS_BRANCH = "native/NI-0"  # the only branch whose first COUNT lines of a class new to BASE are a baseline, not a raise
PATHS_BRANCH = "rename/W"  # the only branch that may change the PATHS line
MAX_EXAMPLES = 3  # how many `path:line` examples a failing COUNT line prints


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


class GuardError(Exception):
    """The guard data file is malformed, or git cannot supply a file or commit."""


@dataclass
class Entry:
    """One KEEP or BRIDGE line."""

    kind: str  # `KEEP` or `BRIDGE`
    glob: str  # path glob (fnmatch, `*` crosses `/`)
    pattern: str  # regex text, matched against line text and against the path
    maximum: int  # most lines this entry may take
    row: str  # plan row it cites
    note: str  # reason, or the version at which a bridge retires
    number: int  # line number in the guard file
    regex: re.Pattern = field(init=False)  # compiled pattern

    def __post_init__(self) -> None:
        self.regex = re.compile(self.pattern, re.MULTILINE)

    @property
    def family(self) -> str:
        """The row family of the cited row: `S` for an S row, `K` for K, H and R rows."""
        return row_family(self.row)


def row_family(row: str) -> str:
    """`S` for an S row id, `K` for every other (K, H and R rows take the same classes)."""
    return "S" if row.startswith("S") else "K"


def family_classes(family: str) -> list[str]:
    """The classes a row family takes, in CLASSES order."""
    return [name for name in CLASSES if FAMILY[name] == family]


@dataclass
class Guard:
    """The parsed tests/old_names.txt."""

    paths_on: bool = False  # `PATHS | on`
    rows: set[str] = field(default_factory=set)  # ROW ids
    entries: list[Entry] = field(default_factory=list)  # KEEP and BRIDGE lines in file order
    pending: list[tuple[str, str, int]] = field(default_factory=list)  # PENDING (glob, WP, line number)
    counts: dict[tuple[str, str], int] = field(default_factory=dict)  # COUNT (class, area) -> n
    owns: list[tuple[str, str, str]] = field(default_factory=list)  # OWNS (WP, class, area)
    lines: list[str] = field(default_factory=list)  # the file's lines as read, comments included

    def areas(self, family: str = "K") -> list[str]:
        """Every area named by a COUNT or OWNS line of the family's classes, plus the root, longest first."""
        names = ({area for name, area in self.counts if FAMILY[name] == family}
                 | {area for _, name, area in self.owns if FAMILY[name] == family} | {""})
        return sorted(names, key=len, reverse=True)


def parse_guard(text: str, name: str = GUARD_PATH) -> Guard:
    """Parse the guard file's text; raise GuardError naming the line on any malformed or inconsistent line."""
    guard = Guard(lines=text.splitlines())
    seen_paths = False
    for number, raw in enumerate(guard.lines, start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        where = f"{name}:{number}"
        kind = line.split("|", 1)[0].strip()
        if kind in ("KEEP", "BRIDGE"):
            parts = line.split(" | ", 5)
            if len(parts) != 6 or not parts[3].strip().isdigit():
                raise GuardError(f"{where}: {kind} needs `{kind} | glob | regex | max | row | reason`")
            try:
                guard.entries.append(Entry(kind, parts[1].strip(), parts[2].strip(), int(parts[3]), parts[4].strip(),
                                           parts[5].strip(), number))
            except re.error as exc:
                raise GuardError(f"{where}: bad regex: {exc}") from exc
            continue
        parts = [part.strip() for part in line.split("|")]
        if kind == "ROW" and len(parts) == 2 and re.fullmatch(r"[KHRS]\d+", parts[1]):
            guard.rows.add(parts[1])
        elif kind == "PATHS" and len(parts) == 2 and parts[1] in ("on", "off") and not seen_paths:
            guard.paths_on, seen_paths = parts[1] == "on", True
        elif kind == "PENDING" and len(parts) == 3 and parts[1] and parts[2]:
            guard.pending.append((parts[1], parts[2], number))
        elif kind == "COUNT" and len(parts) == 4 and parts[1] in CLASSES and parts[3].isdigit():
            if (parts[1], parts[2]) in guard.counts:
                raise GuardError(f"{where}: duplicate COUNT for {parts[1]} in {parts[2]!r}")
            guard.counts[(parts[1], parts[2])] = int(parts[3])
        elif kind == "OWNS" and len(parts) == 4 and parts[1] and parts[2] in CLASSES:
            guard.owns.append((parts[1], parts[2], parts[3]))
        else:
            raise GuardError(f"{where}: unrecognised or malformed line: {line}")
    for entry in guard.entries:
        if entry.kind == "KEEP":
            fits, wanted = entry.row[:1] in ("K", "S") or entry.row == "H1", "K, H1 or S"
        else:
            fits, wanted = entry.row[:1] in ("R", "S"), "R or S"
        if entry.row not in guard.rows or not fits:
            raise GuardError(f"{name}:{entry.number}: {entry.kind} cites {entry.row!r}, which is not a {wanted} ROW of this file")
    return guard


def list_files(root: Path) -> list[str]:
    """Repository-relative paths to scan: `git ls-files` in a checkout, a walk of the tree otherwise; ITSELF and the
    skip lists removed."""
    names: list[str] | None = None
    if (root / ".git").exists():
        done = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True)
        if done.returncode == 0:
            names = [n for n in done.stdout.decode("utf-8").split("\0") if n and (root / n).is_file()]
    if names is None:
        names = []
        for folder, dirs, files in os.walk(root):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
            rel_dir = Path(folder).relative_to(root).as_posix()
            names.extend(f if rel_dir == "." else f"{rel_dir}/{f}" for f in sorted(files))
    return sorted(n for n in names if not (set(n.split("/")[:-1]) & SKIP_DIRS or n in ITSELF or n.startswith(ITSELF_PREFIX)
                                           or Path(n).suffix.lower() in SKIP_SUFFIXES))


def area_of(path: str, areas: list[str]) -> str:
    """The longest area (areas are sorted longest first) that is a prefix of path."""
    return next(area for area in areas if path.startswith(area))


def _read_text(path: Path) -> str | None:
    """The file's text, or None for a binary or non-UTF-8 file."""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if b"\0" in data[:8192]:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


@dataclass
class Result:
    """What one scan found."""

    problems: list[str] = field(default_factory=list)  # one line per failure
    counts: dict[tuple[str, str], int] = field(default_factory=dict)  # untaken lines per (class, area)
    examples: dict[tuple[str, str], list[str]] = field(default_factory=dict)  # first `path:line` per (class, area)
    taken: list[int] = field(default_factory=list)  # lines taken per guard entry, index as Guard.entries
    alive: list[bool] = field(default_factory=list)  # whether each entry matched something
    classes: list[set[str]] = field(default_factory=list)  # classes found on the lines each entry took, index as Guard.entries


def _fold(node: ast.AST, names: dict[str, str]) -> str | None:
    """The string `node` builds, with NUL for a part that cannot be known; None when nothing of it is known."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.Name):
        return names.get(node.id)
    if isinstance(node, ast.JoinedStr):
        return "".join(_fold(part.value if isinstance(part, ast.FormattedValue) else part, names) or "\0" for part in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Div)):
        left, right = _fold(node.left, names), _fold(node.right, names)
        if left is None and right is None:
            return None
        return ("/" if isinstance(node.op, ast.Div) else "").join((left or "\0", right or "\0"))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        args = iter(node.right.elts if isinstance(node.right, ast.Tuple) else [node.right])
        base = _fold(node.left, names)
        return base and re.sub("%[sdr]", lambda m: _fold(next(args, m), names) or "\0", base)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        base = _fold(node.func.value, names)
        if base is not None and node.func.attr == "join" and node.args and isinstance(node.args[0], (ast.List, ast.Tuple)):
            return base.join(_fold(item, names) or "\0" for item in node.args[0].elts)
        if base is not None and node.func.attr == "format":
            args = iter(node.args)
            return re.sub(r"\{[^{}]*\}", lambda m: _fold(next(args, m.string), names) or "\0", base)
    return None


def _old_names(text: str) -> set[str]:
    """The old names (path classes) and unfinished old prefixes `text` holds, in lower case."""
    found = {m.group(0).lower() for name in PATH_CLASSES for m in CLASS_RX[name].finditer(text)}
    return found | {m.group(0).lower() for m in STEM_RX.finditer(text)}


def runtime_names(text: str) -> list[int]:
    """Line numbers of expressions that build an old name their own source lines do not show. Follows the strings the
    file itself assigns or loops over; a value that already shows an old name is seen where it is written."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    values: dict[str, set[str]] = {}  # variable name -> the strings it can hold without showing an old name
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets, sources = node.targets, [node.value]
        elif isinstance(node, (ast.For, ast.comprehension)) and isinstance(node.iter, (ast.Tuple, ast.List)):
            targets, sources = [node.target], node.iter.elts
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                known = (_fold(source, {}) for source in sources)
                values.setdefault(target.id, set()).update(v for v in known if v and not _old_names(v))
    lines = text.split("\n")
    hits: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.BinOp, ast.JoinedStr, ast.Call)):
            continue
        used = {part.id for part in ast.walk(node) if isinstance(part, ast.Name) and values.get(part.id)}
        choices = [{}]
        for name in used:
            choices = [{**c, name: v} for c in choices for v in values[name]]
        shown = _old_names("\n".join(lines[node.lineno - 1:node.end_lineno]))
        if any(_old_names(_fold(node, c) or "") - shown for c in choices):
            hits.add(node.lineno)
    return sorted(hits)


def scan(root: Path, guard: Guard, wp_states: dict[str, str]) -> Result:
    """Scan the repository and apply the hit model; `wp_states` maps a WP id to `open` or `merged`."""
    result = Result(taken=[0] * len(guard.entries), alive=[False] * len(guard.entries),
                    classes=[set() for _ in guard.entries])
    areas = {family: guard.areas(family) for family in FAMILY_CLASS}
    files = list_files(root)
    globbed = [[fnmatch.fnmatchcase(path, entry.glob) for entry in guard.entries] for path in files]
    for path, flags in zip(files, globbed):
        mine = [i for i, flag in enumerate(flags) if flag]
        text = _read_text(root / path)
        for i in mine:
            if not result.alive[i] and guard.entries[i].regex.search(path):
                result.alive[i] = True
        if text is None:
            continue
        if path.endswith(".py") and path.startswith(RUNTIME_AREAS):
            result.problems += [f"{path}:{number}: old name built at run time; write it in full" for number in runtime_names(text)]
        for i in mine:
            if not result.alive[i] and guard.entries[i].regex.search(text):
                result.alive[i] = True
        found: dict[int, set[str]] = {}
        starts: list[int] | None = None
        for name, rx in CLASS_RX.items():
            for match in rx.finditer(text):
                if starts is None:
                    starts = [0] + [m.end() for m in re.finditer("\n", text)]
                found.setdefault(bisect.bisect_right(starts, match.start()), set()).add(name)
        for number, names in sorted(found.items()):
            end = starts[number] - 1 if number < len(starts) else len(text)
            line = text[starts[number - 1]:end].rstrip("\r")
            for family in sorted({FAMILY[name] for name in names}):
                mine_names = {name for name in names if FAMILY[name] == family}
                taker = next((i for i in mine if guard.entries[i].family == family
                              and guard.entries[i].regex.search(line)), None)
                if taker is not None:
                    result.taken[taker] += 1
                    result.classes[taker] |= mine_names
                    continue
                area = area_of(path, areas[family])
                for name in sorted(mine_names):
                    result.counts[(name, area)] = result.counts.get((name, area), 0) + 1
                    result.examples.setdefault((name, area), []).append(f"{path}:{number}")
    _judge(guard, wp_states, files, globbed, result, areas)
    return result


def _judge(guard: Guard, wp_states: dict[str, str], files: list[str], globbed: list[list[bool]], result: Result,
           areas: dict[str, list[str]]) -> None:
    """Turn the scan into problems: dead or over-full entries, exceeded counts, pending lines, uncovered paths."""
    for i, entry in enumerate(guard.entries):
        where = f"{GUARD_PATH}:{entry.number}"
        if not result.alive[i]:
            result.problems.append(f"{where}: {entry.kind} line matches nothing ({entry.glob} | {entry.pattern})")
        elif result.taken[i] > entry.maximum:
            result.problems.append(f"{where}: {entry.kind} {entry.row} takes {result.taken[i]} lines, more than its max "
                                   f"{entry.maximum} ({entry.glob})")
    for (name, area), found in sorted(result.counts.items()):
        allowed = guard.counts.get((name, area), 0)
        if found > allowed:
            sample = ", ".join(result.examples[(name, area)][:MAX_EXAMPLES])
            result.problems.append(f"COUNT {name} in {area!r}: {found} lines, allowed {allowed} (e.g. {sample})")
    pending_live = [False] * len(guard.pending)
    for path, flags in zip(files, globbed):
        covered = False
        for n, (glob, _, _) in enumerate(guard.pending):
            if fnmatch.fnmatchcase(path, glob):
                pending_live[n] = covered = True
        if not guard.paths_on or covered:
            continue
        hit = [name for name in PATH_CLASSES if CLASS_RX[name].search(path)]
        if hit and not any(flag and guard.entries[i].regex.search(path) for i, flag in enumerate(flags)):
            result.problems.append(f"path {path}: old name ({', '.join(hit)}) not covered by KEEP, BRIDGE or PENDING")
    for n, (glob, wp, number) in enumerate(guard.pending):
        where = f"{GUARD_PATH}:{number}"
        if not pending_live[n]:
            result.problems.append(f"{where}: PENDING line matches nothing ({glob})")
        elif wp_states.get(wp) != "open":
            result.problems.append(f"{where}: PENDING {glob} names package {wp}, whose state is "
                                   f"{wp_states.get(wp, 'unknown')} (must be open)")


def _wp_states(root: Path, rev: str | None) -> dict[str, str]:
    """{WP id: state} from the ownership files in the working tree, or in commit `rev`."""
    try:
        return {wp: state for wp, (state, _) in read_wp_files(root, rev).items()}
    except WpFilesError as exc:
        raise GuardError(str(exc)) from exc


def read_guard(root: Path, rev: str | None) -> Guard:
    """Parse the guard file from the working tree, or from commit `rev`; GuardError when it cannot be read."""
    try:
        text = (root / GUARD_PATH).read_text(encoding="utf-8") if rev is None else _git(root, "show", f"{rev}:{GUARD_PATH}")
    except (OSError, WpFilesError) as exc:
        raise GuardError(f"cannot read {GUARD_PATH}: {exc}") from exc
    return parse_guard(text)


def check_guard(root: Path) -> int:
    """The default check: print each problem and return the exit status."""
    try:
        guard = read_guard(root, None)
        result = scan(root, guard, _wp_states(root, None))
    except GuardError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for problem in result.problems:
        print(problem)
    return 1 if result.problems else 0


def _rewrite(root: Path, guard: Guard, counts: dict[tuple[str, str], int], maxima: dict[int, int] | None) -> None:
    """Write the guard file with COUNT lines replaced by `counts` and, when `maxima` is given, new KEEP/BRIDGE maxima."""
    out: list[str] = []
    for number, raw in enumerate(guard.lines, start=1):
        if raw.startswith("COUNT |") or raw.strip() == COUNT_MARK:
            continue
        entry = next((e for e in guard.entries if e.number == number), None)
        if entry is not None and maxima is not None:
            parts = raw.split(" | ", 5)
            parts[3] = str(maxima[number])
            raw = " | ".join(parts)
        out.append(raw)
    while out and not out[-1].strip():
        out.pop()
    out += ["", COUNT_MARK]
    out += [f"COUNT | {name} | {area} | {n}" for (name, area), n in sorted(counts.items(), key=lambda kv: (kv[0][1], kv[0][0]))]
    (root / GUARD_PATH).write_text("\n".join(out) + "\n", encoding="utf-8", newline="\n")


COUNT_MARK = "# COUNT lines: generated by `tools/check_old_names.py --baseline`, lowered by `--tighten`"  # separates hand-written lines from the generated counts


def tighten(root: Path) -> int:
    """Lower every COUNT line to the current count; never raise one."""
    try:
        guard = read_guard(root, None)
        result = scan(root, guard, _wp_states(root, None))
    except GuardError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    counts = {key: min(n, result.counts.get(key, 0)) for key, n in guard.counts.items()}
    _rewrite(root, guard, counts, None)
    return 0


def baseline(root: Path, fit_keep: bool) -> int:
    """Regenerate the COUNT lines from the tree (and with fit_keep, the KEEP/BRIDGE maxima)."""
    try:
        guard = read_guard(root, None)
        for family, placeholder in FAMILY_CLASS.items():  # every known area gets a COUNT line so it stays a known area
            for area in BASELINE_AREAS + [a for a in guard.areas(family) if a]:
                if not any(a == area and FAMILY[n] == family for n, a in guard.counts):
                    guard.counts[(placeholder, area)] = 0
        result = scan(root, guard, _wp_states(root, None))
    except GuardError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    counts = {key: n for key, n in result.counts.items() if n}
    for name, area in list(guard.counts):
        family = FAMILY[name]
        if not any(a == area and FAMILY[n] == family for n, a in counts):
            counts[(FAMILY_CLASS[family], area)] = 0
    maxima = {e.number: result.taken[i] for i, e in enumerate(guard.entries)} if fit_keep else None
    _rewrite(root, guard, counts, maxima)
    return 0


def owner_may(guard: Guard, wp: str, name: str, area: str) -> bool:
    """Whether `wp` may raise class `name` in `area`: it holds a grant for every area, or it is among the owners at the
    longest OWNS prefix of `area` for that class."""
    if any(w == wp and c == name and a == "" for w, c, a in guard.owns):
        return True
    prefixes = [a for _, c, a in guard.owns if c == name and a and area.startswith(a)]
    if not prefixes:
        return False
    best = max(prefixes, key=len)
    return any(w == wp and c == name and a == best for w, c, a in guard.owns)


def _entry_key(entry: Entry) -> tuple[str, str, str, str, str]:
    """A KEEP/BRIDGE line as the gate compares it: everything but its max."""
    return entry.kind, entry.glob, entry.pattern, entry.row, entry.note


def _head_scan(root: Path, head_rev: str | None, head: Guard, head_states: dict[str, str]) -> Result:
    """Scan the checked tree: the working tree when `head_rev` is None, else that commit exported to a temporary folder."""
    if head_rev is None:
        return scan(root, head, head_states)
    done = subprocess.run(["git", "-C", str(root), "archive", "--format=tar", head_rev], capture_output=True)
    if done.returncode != 0:
        raise WpFilesError(f"git archive {head_rev}: {done.stderr.decode('utf-8', 'replace').strip()}")
    with tempfile.TemporaryDirectory() as tmp, tarfile.open(fileobj=io.BytesIO(done.stdout)) as tar:
        tar.extractall(tmp, filter="data") if hasattr(tarfile, "data_filter") else tar.extractall(tmp)
        return scan(Path(tmp), head, head_states)


def gate(root: Path, base: str, branch: str | None, rev: str | None) -> int:
    """The merge gate; see the module docstring. `rev` None means HEAD, `WORKTREE` the working tree."""
    try:
        _git(root, "rev-parse", "--verify", f"{base}^{{commit}}")
        head_rev = None if rev == "WORKTREE" else (rev or "HEAD")
        if branch is None:
            branch = _git(root, "rev-parse", "--abbrev-ref", "HEAD").strip()
        if not _git(root, "ls-tree", "--name-only", base, "--", GUARD_PATH).strip():
            print(f"gate: {base} has no {GUARD_PATH}; bootstrap, nothing to compare")
            return 0
        head = read_guard(root, head_rev)
        head_states = _wp_states(root, head_rev)
        old = read_guard(root, base)
        old_states = _wp_states(root, base)
    except (GuardError, WpFilesError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    wp = next((branch[len(p):] for p in WP_PREFIXES if branch.startswith(p) and branch[len(p):]
               and "/" not in branch[len(p):]), None)
    problems: list[str] = []
    old_classes = {name for name, _ in old.counts}  # classes with a baseline in BASE
    raised = [(key, old.counts.get(key, 0), n) for key, n in sorted(head.counts.items()) if n > old.counts.get(key, 0)
              and not (branch == CLASS_BRANCH and key[0] not in old_classes)]
    old_maxima: dict[tuple[str, str, str, str, str], list[int]] = {}  # old KEEP/BRIDGE line without its max -> the maxima
    for e in old.entries:
        old_maxima.setdefault(_entry_key(e), []).append(e.maximum)
    # a line is new when no old line equals it and it is not the same line with a lower max (a pure decrease is free)
    new_idx = [i for i, e in enumerate(head.entries)
               if e.maximum not in old_maxima.get(_entry_key(e), []) and not any(m > e.maximum for m in old_maxima.get(_entry_key(e), []))]
    new_entries = [head.entries[i] for i in new_idx]
    new_pending = [p for p in head.pending if p[:2] not in {q[:2] for q in old.pending}]
    changes = bool(raised or new_entries or new_pending)
    for (name, area), before, after in raised:
        if wp is None or not owner_may(old, wp, name, area):
            problems.append(f"COUNT {name} in {area!r} raised {before} -> {after}: branch {branch!r} does not own it")
    if changes and wp is None:
        problems.append(f"branch {branch!r} is not rename/<WP> or native/<WP>: it may only lower counts")
    elif changes and not (branch in OWNS_BRANCHES) and not any(w == wp for w, _, _ in old.owns):
        problems.append(f"package {wp} owns nothing in {GUARD_PATH} of {base}")
    if set(head.owns) != set(old.owns) or head.rows != old.rows:
        if branch not in OWNS_BRANCHES:
            problems.append(f"OWNS or ROW lines changed: only {', '.join(OWNS_BRANCHES)} may change them, not {branch!r}")
    if head.paths_on != old.paths_on and branch != PATHS_BRANCH:
        problems.append(f"PATHS changed: only {PATHS_BRANCH} may change it, not {branch!r}")
    if wp is not None:
        problems += [f"{e.kind} line {e.number} ({e.glob}) cites {e.row!r}, which is no ROW of {base}"
                     for e in new_entries if e.row not in old.rows]
        problems += [f"PENDING {glob} names package {name}, which is not open" for glob, name, _ in new_pending
                     if head_states.get(name) != "open"]
        if new_idx:
            try:
                scanned = _head_scan(root, head_rev, head, head_states)
                taken, alive = scanned.classes, scanned.alive
            except (GuardError, WpFilesError, OSError, tarfile.TarError) as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
            for i in new_idx:
                e = head.entries[i]
                if branch in OWNS_BRANCHES:  # the guard's own branches fix its data: no OWNS line needed, but the line must match something
                    if not alive[i]:
                        problems.append(f"{e.kind} line {e.number} ({e.glob}) matches nothing")
                    continue
                area = area_of(re.split(r"[*?\[]", e.glob, maxsplit=1)[0], old.areas(e.family))
                classes = taken[i] or {name for name in family_classes(e.family) if CLASS_RX[name].search(e.pattern)}
                problems += [f"{e.kind} line {e.number} ({e.glob}) takes {name} in {area!r}: package {wp} does not own it"
                             for name in sorted(classes) if not owner_may(old, wp, name, area)]
    problems += [f"package {name}: state went from merged to open" for name, state in old_states.items()
                 if state == "merged" and head_states.get(name) == "open"]
    for problem in problems:
        print(problem)
    return 1 if problems else 0


def main(argv: list[str] | None = None, root: Path = ROOT) -> int:
    """Entry point; `root` is the repository to check (tests pass a temporary one)."""
    parser = argparse.ArgumentParser(description="Rename sweep checks.")
    parser.add_argument("--wp-files", action="store_true", help="fail when two open work packages share a path")
    parser.add_argument("--rev", help="with --wp-files or --gate: read the files from this commit (--gate: WORKTREE = working tree)")
    parser.add_argument("--gate", metavar="BASE", help="compare the guard file of the checked commit with BASE's")
    parser.add_argument("--branch", help="with --gate: the branch name (default: the current branch)")
    parser.add_argument("--tighten", action="store_true", help="lower every COUNT line to the current count")
    parser.add_argument("--baseline", action="store_true", help="regenerate the COUNT lines from the tree")
    parser.add_argument("--fit-keep", action="store_true", help="with --baseline: also set every KEEP/BRIDGE max")
    args = parser.parse_args(argv)
    modes = [bool(args.wp_files), bool(args.gate), args.tighten, args.baseline]
    if sum(modes) > 1:
        parser.error("choose one of --wp-files, --gate, --tighten, --baseline")
    if args.rev and not (args.wp_files or args.gate):
        parser.error("--rev needs --wp-files or --gate")
    if args.branch and not args.gate:
        parser.error("--branch needs --gate")
    if args.fit_keep and not args.baseline:
        parser.error("--fit-keep needs --baseline")
    if args.wp_files:
        return check_wp_files(root, args.rev)
    if args.gate:
        return gate(root, args.gate, args.branch, args.rev)
    if args.tighten:
        return tighten(root)
    if args.baseline:
        return baseline(root, args.fit_keep)
    return check_guard(root)


if __name__ == "__main__":
    sys.exit(main())

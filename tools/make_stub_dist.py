"""Stub dist generator. Standard library only. Subcommands:

  build  --pkg-src DIR --old-pkg NAME --new-pkg NAME --old-dist NAME --new-dist NAME --version V --out DIR
         [--schema-rel PATH] [--requires-python SPEC] [--script NAME=MODULE:FUNC ...]
         Writes <old-dist with _>-<V>-py3-none-any.whl into --out and prints its path.
  check  (--stub-tree DIR | --wheel FILE) --pkg-src DIR --old-pkg NAME --new-pkg NAME [--schema-rel PATH]
         Fails (exit 1) when a stub is missing or lacks the branch its source needs.

--pkg-src is the program package's source folder (server/spoolwarden at the package move). The stub tree mirrors it
under --old-pkg: every package __init__ forwards attributes, every other module aliases itself to the program's
module, and every module that can be run with -m (a __main__.py, or a module with an `if __name__ == "__main__"`
guard, found by reading the source) also runs the program's module when it is itself run as __main__.

Stub rules: (a) each package __init__ keeps its own __path__ and forwards other attributes to the program's package
with a module __getattr__; (b) each other module replaces itself in sys.modules with the program's module; (c) each
module that can be run with -m, derived from the source at build time, runs the program's module with
runpy.run_module(..., alter_sys=True) when it is itself __main__, and is an alias otherwise.

Both package names are arguments, so the tests run it on a made-up pair. Until the package move the release build does
not call it (the program is still the old name); at the move, server/pyproject.toml names the new dist and
tools/make_release.sh starts building the stub with --old-pkg set to the old package and --new-pkg to the new one.
"""
from __future__ import annotations

import argparse
import ast
import base64
import hashlib
import sys
import zipfile
from pathlib import Path

# A package's __init__: keeps its own __path__ (the stub folder, so stub modules are found) and forwards every other
# name to the program's package.
INIT_STUB = '''"""Forwarding stub: a name this package lacks is read from {new}."""
import importlib as _importlib


def __getattr__(name):
    if name.startswith("__") and name != "__version__":     # the import system's own probes are not forwarded
        raise AttributeError(name)
    return getattr(_importlib.import_module("{new}"), name)
'''

# A module that cannot be run with -m: importing it hands back the program's module.
LEAF_STUB = '''"""Forwarding stub: this module is {new}."""
import importlib
import sys

sys.modules[__name__] = importlib.import_module("{new}")
'''

# A module that can be run with -m: run as __main__ it runs the program's module; imported it is an alias.
RUN_STUB = '''"""Forwarding stub: this module is {new}; run with -m it runs that module."""
import importlib
import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("{new}", run_name="__main__", alter_sys=True)
else:
    sys.modules[__name__] = importlib.import_module("{new}")
'''

# The two lines of RUN_STUB that make a stub runnable; `check` looks for them.
MAIN_BRANCH = 'if __name__ == "__main__":'   # the test that opens the -m branch
RUN_CALL = 'runpy.run_module("{new}", run_name="__main__", alter_sys=True)'   # the call inside the -m branch


class StubError(Exception):
    """The stub tree cannot be built, or fails its check; the message says what."""


def _is_main_test(test: ast.expr) -> bool:
    """True for `__name__ == "__main__"` (either order)."""
    if not (isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], ast.Eq)):
        return False
    sides = [test.left, *test.comparators]
    return (any(isinstance(s, ast.Name) and s.id == "__name__" for s in sides)
            and any(isinstance(s, ast.Constant) and s.value == "__main__" for s in sides))


def has_main_guard(source: str, name: str) -> bool:
    """True when the module has an `if __name__ == "__main__"` test (a docstring that mentions one does not count)."""
    try:
        tree = ast.parse(source, filename=name)
    except SyntaxError as e:
        raise StubError(f"{name}: cannot read the source: {e}") from None
    return any(isinstance(n, ast.If) and _is_main_test(n.test) for n in ast.walk(tree))


def scan(pkg_src: Path) -> list[tuple[str, bool, bool]]:
    """(path under the package, is an __init__.py, can be run with -m) for every module of the program's package."""
    if not pkg_src.is_dir():
        raise StubError(f"{pkg_src}: no such package folder")
    found = []
    for path in sorted(pkg_src.rglob("*.py")):
        rel = path.relative_to(pkg_src)
        if "__pycache__" in rel.parts:
            continue
        is_init = path.name == "__init__.py"
        runnable = not is_init and (path.name == "__main__.py"
                                    or has_main_guard(path.read_text(encoding="utf-8"), rel.as_posix()))
        found.append((rel.as_posix(), is_init, runnable))
    if not found:
        raise StubError(f"{pkg_src}: no modules found")
    return found


def module_name(new_pkg: str, rel: str) -> str:
    """The program's dotted name for the module at `rel` (an __init__.py names its package)."""
    parts = rel[:-3].split("/")
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join([new_pkg, *parts])


def stub_text(new_pkg: str, rel: str, is_init: bool, runnable: bool) -> str:
    """The stub file for the module at `rel`."""
    new = module_name(new_pkg, rel)
    return (INIT_STUB if is_init else RUN_STUB if runnable else LEAF_STUB).format(new=new)


def build_files(pkg_src: Path, old_pkg: str, new_pkg: str, schema_rel: str | None) -> dict[str, bytes]:
    """The stub tree as {path inside the wheel: bytes}: one stub per module, plus the schema file when named."""
    files = {}
    for rel, is_init, runnable in scan(pkg_src):
        files[f"{old_pkg}/{rel}"] = stub_text(new_pkg, rel, is_init, runnable).encode("utf-8")
    if schema_rel:
        src = pkg_src / schema_rel
        if not src.is_file():
            raise StubError(f"{src}: the schema file the stub must carry is missing")
        files[f"{old_pkg}/{schema_rel}"] = src.read_bytes()
    return files


def check_files(files: dict[str, bytes], pkg_src: Path, old_pkg: str, new_pkg: str,
                schema_rel: str | None) -> list[str]:
    """Problems found in a stub tree, read against the program's source: a missing stub, a package without the
    forwarding `__getattr__`, a module that can be run with -m whose stub lacks the branch, a missing schema file."""
    problems = []
    for rel, is_init, runnable in scan(pkg_src):
        key = f"{old_pkg}/{rel}"
        if key not in files:
            problems.append(f"{key}: no stub")
            continue
        text = files[key].decode("utf-8", "replace")
        new = module_name(new_pkg, rel)
        if is_init:
            if "def __getattr__(name):" not in text or f'import_module("{new}")' not in text:
                problems.append(f"{key}: does not forward attributes to {new}")
            if "__path__" in text:
                problems.append(f"{key}: sets its own __path__ (a stub package keeps the one the importer gives it)")
        elif runnable:
            if MAIN_BRANCH not in text or RUN_CALL.format(new=new) not in text:
                problems.append(f"{key}: can be run with -m but its stub lacks the __main__ branch for {new}")
        if not is_init and f'sys.modules[__name__] = importlib.import_module("{new}")' not in text:
            problems.append(f"{key}: does not alias {new}")
    if schema_rel and f"{old_pkg}/{schema_rel}" not in files:
        problems.append(f"{old_pkg}/{schema_rel}: the schema file is missing")
    return problems


def read_tree(root: Path) -> dict[str, bytes]:
    """The files under `root` as {posix path: bytes}, skipping __pycache__."""
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*"))
            if p.is_file() and "__pycache__" not in p.parts}


def read_wheel(path: Path) -> dict[str, bytes]:
    """The package files of a wheel as {path: bytes} (the .dist-info folder left out)."""
    with zipfile.ZipFile(path) as z:
        return {n: z.read(n) for n in z.namelist() if ".dist-info/" not in n}


def _record_line(name: str, data: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
    return f"{name},sha256={digest},{len(data)}"


def write_wheel(out_dir: Path, dist: str, version: str, files: dict[str, bytes], requires: list[str],
                scripts: dict[str, str], top_level: str, requires_python: str | None = None,
                summary: str = "") -> Path:
    """Write a pure-Python wheel by hand (no build backend, no network) and return its path. The zip entries carry a
    fixed date, so the same inputs give the same bytes."""
    norm = dist.replace("-", "_").replace(".", "_")
    info = f"{norm}-{version}.dist-info"
    meta = ["Metadata-Version: 2.1", f"Name: {dist}", f"Version: {version}"]
    if summary:
        meta.append(f"Summary: {summary}")
    if requires_python:
        meta.append(f"Requires-Python: {requires_python}")
    meta.append("License: GPL-3.0-or-later")
    meta.extend(f"Requires-Dist: {r}" for r in requires)
    extra = {
        f"{info}/METADATA": ("\n".join(meta) + "\n").encode("utf-8"),
        f"{info}/WHEEL": b"Wheel-Version: 1.0\nGenerator: make_release.sh\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        f"{info}/top_level.txt": (top_level + "\n").encode("utf-8"),
    }
    if scripts:
        lines = ["[console_scripts]", *(f"{n} = {t}" for n, t in sorted(scripts.items()))]
        extra[f"{info}/entry_points.txt"] = ("\n".join(lines) + "\n").encode("utf-8")
    everything = {**files, **extra}
    record = "".join(_record_line(n, d) + "\n" for n, d in everything.items()) + f"{info}/RECORD,,\n"
    everything[f"{info}/RECORD"] = record.encode("utf-8")
    out_dir.mkdir(parents=True, exist_ok=True)
    wheel = out_dir / f"{norm}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in everything.items():
            zi = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            zi.external_attr = 0o644 << 16
            zi.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(zi, data)
    return wheel


def _scripts(items: list[str]) -> dict[str, str]:
    out = {}
    for item in items:
        name, sep, target = item.partition("=")
        if not sep or not name or ":" not in target:
            raise StubError(f"--script takes NAME=MODULE:FUNC (got {item!r})")
        out[name] = target
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build or check the stub dist.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("build", "check"):
        p = sub.add_parser(name)
        p.add_argument("--pkg-src", required=True, type=Path)
        p.add_argument("--old-pkg", required=True)
        p.add_argument("--new-pkg", required=True)
        p.add_argument("--schema-rel", default=None)
        if name == "build":
            p.add_argument("--old-dist", required=True)
            p.add_argument("--new-dist", required=True)
            p.add_argument("--version", required=True)
            p.add_argument("--out", required=True, type=Path)
            p.add_argument("--requires-python", default=None)
            p.add_argument("--script", action="append", default=[])
        else:
            src = p.add_mutually_exclusive_group(required=True)
            src.add_argument("--stub-tree", type=Path)
            src.add_argument("--wheel", type=Path)
    args = ap.parse_args(argv)
    try:
        if args.cmd == "build":
            files = build_files(args.pkg_src, args.old_pkg, args.new_pkg, args.schema_rel)
            problems = check_files(files, args.pkg_src, args.old_pkg, args.new_pkg, args.schema_rel)
            if problems:
                raise StubError("; ".join(problems))
            wheel = write_wheel(
                args.out, args.old_dist, args.version, files, [f"{args.new_dist}=={args.version}"],
                _scripts(args.script), args.old_pkg, args.requires_python,
                f"Compatibility stub for the earlier name of {args.new_dist}; the program is {args.new_dist}")
            problems = check_files(read_wheel(wheel), args.pkg_src, args.old_pkg, args.new_pkg, args.schema_rel)
            if problems:
                raise StubError("the built wheel fails its check: " + "; ".join(problems))
            print(wheel)
            return 0
        files = read_wheel(args.wheel) if args.wheel else read_tree(args.stub_tree)
        problems = check_files(files, args.pkg_src, args.old_pkg, args.new_pkg, args.schema_rel)
        for line in problems:
            print(f"error: {line}", file=sys.stderr)
        return 1 if problems else 0
    except StubError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

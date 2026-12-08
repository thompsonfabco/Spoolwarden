"""The stub dist generator in tools/make_release.sh: the old package folder becomes thin forwarding stubs of the
program's package, so an old updater that is still running (and the old `-m` commands in the unit files) keep working
after the package move.

The generator takes the old and the new package name as arguments, so these tests build the stubs from a tiny made-up
pair of packages (`oldpkg` -> `newpkg`) in a temp folder, and one test reads the real source tree. Child interpreters
run the imports, so nothing in the test process changes. Every folder a test makes is removed when it ends."""
import base64
import hashlib
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]       # the repository root
SCRIPT = ROOT / "tools" / "make_release.sh"        # the release build, which calls the generator
GENERATOR = ROOT / "tools" / "make_stub_dist.py"   # the stub dist generator under test
REAL_PKG = ROOT / "server" / "spoolwarden"        # the real program's source, for the one test that reads it

# Modules the real source tree must report as runnable with -m (every `__main__.py`, and modules with a guard).
REAL_RUNNABLE = {"__main__.py", "backup/__main__.py", "helper/__main__.py", "station/__main__.py", "web/__main__.py",
                 "firstrun.py", "hubport.py", "release.py", "native_inventory_service.py", "station/voice.py",
                 "station/pair_apply.py", "_vendor/segno/cli.py"}


@pytest.fixture
def work(tmp_path):
    """A scratch folder that is removed when the test ends, also when it fails."""
    root = tmp_path / "work"
    root.mkdir()
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
def gen(work):
    """The generator module, imported by path from tools/make_stub_dist.py."""
    spec = importlib.util.spec_from_file_location("stub_dist_gen", GENERATOR)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["stub_dist_gen"] = mod
    try:
        spec.loader.exec_module(mod)
        yield mod
    finally:
        sys.modules.pop("stub_dist_gen", None)


def _write_pkg(root: Path, name: str, tag: str) -> Path:
    """A small package `name` under `root`: a plain module, a subpackage with a leaf and a `__main__.py`, a module with
    a `__main__` guard, a module that only mentions the guard, and the Enterprise schema file. `tag` shows in each
    answer, so a test sees which copy it reached."""
    pkg = root / name
    files = {
        "__init__.py": f'__version__ = "{tag}"\nVALUE = "{tag}-value"\n',
        "__main__.py": f'print("top-main:" + __name__ + ":{tag}")\n',
        "core.py": f'def where():\n    return "{tag}-core"\n',
        "lazy.py": f'def where():\n    return "{tag}-lazy"\n',
        "tool.py": ('import sys\n\n\ndef where():\n    return "' + tag + '-tool"\n\n\n'
                    'if __name__ == "__main__":\n'
                    '    print("tool-main:" + __name__ + ":" + ",".join(sys.argv[1:]) + ":' + tag + '")\n'
                    '    sys.exit(3 if "fail" in sys.argv else 0)\n'),
        "reversed_guard.py": 'if "__main__" == __name__:\n    print("reversed-main")\n',
        "docs_only.py": '"""Run it as `if __name__ == "__main__":` is NOT what this module does."""\nX = 1\n',
        "sub/__init__.py": f'SUBVALUE = "{tag}-sub"\n',
        "sub/leaf.py": f'def where():\n    return "{tag}-leaf"\n',
        "sub/__main__.py": f'print("sub-main:" + __name__ + ":{tag}")\n',
        "enterprise/__init__.py": "",
        "enterprise/store/__init__.py": "",
        "enterprise/store/schema.xml": f'<schema version="{tag}"/>\n',
    }
    for rel, text in files.items():
        path = pkg / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    return pkg


def _py(work: Path, roots: list[Path], code: str, *args: str) -> subprocess.CompletedProcess:
    """Run `code` (or `-m` args when `code` is empty) in a child interpreter whose import path is `roots`."""
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONSAFEPATH", "PYTHONHOME")}
    env["PYTHONPATH"] = os.pathsep.join(str(r) for r in roots)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    argv = [sys.executable, "-c", code, *args] if code else [sys.executable, *args]
    return subprocess.run(argv, cwd=work, env=env, capture_output=True, text=True, timeout=120)


def _build_tree(gen, work: Path):
    """newpkg (the program) under work/new, its stub tree under work/stubs, as `oldpkg`."""
    new_root, stub_root = work / "new", work / "stubs"
    pkg = _write_pkg(new_root, "newpkg", "new")
    files = gen.build_files(pkg, "oldpkg", "newpkg", "enterprise/store/schema.xml")
    for rel, data in files.items():
        path = stub_root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return pkg, new_root, stub_root, files


def test_make_release_calls_the_generator_module_and_holds_no_copy_of_it():
    compile(GENERATOR.read_text(encoding="utf-8"), str(GENERATOR), "exec")
    text = SCRIPT.read_text(encoding="utf-8")
    assert "make_stub_dist build" in text and '"$zpy" -I tools/make_stub_dist.py "$@"' in text
    assert "<<'STUB_PY'" not in text and "def build_files" not in text


def test_the_runnable_set_is_derived_from_the_source(gen, work):
    pkg = _write_pkg(work / "new", "newpkg", "new")
    found = {rel: (is_init, runnable) for rel, is_init, runnable in gen.scan(pkg)}
    runnable = {rel for rel, (_, r) in found.items() if r}
    assert runnable == {"__main__.py", "tool.py", "reversed_guard.py", "sub/__main__.py"}
    assert "docs_only.py" in found and not found["docs_only.py"][1]        # a docstring is not a guard
    assert all(found[rel][0] for rel in found if rel.endswith("__init__.py"))
    assert gen.module_name("newpkg", "sub/leaf.py") == "newpkg.sub.leaf"
    assert gen.module_name("newpkg", "sub/__init__.py") == "newpkg.sub"
    assert gen.module_name("newpkg", "sub/__main__.py") == "newpkg.sub.__main__"


def test_the_real_tree_gets_a_stub_for_every_module_and_every_stub_compiles(gen):
    found = gen.scan(REAL_PKG)
    runnable = {rel for rel, _, r in found if r}
    assert REAL_RUNNABLE <= runnable, sorted(REAL_RUNNABLE - runnable)
    files = gen.build_files(REAL_PKG, "filament_kit", "spoolwarden", "enterprise/store/schema.xml")
    assert gen.check_files(files, REAL_PKG, "filament_kit", "spoolwarden", "enterprise/store/schema.xml") == []
    assert len([n for n in files if n.endswith(".py")]) == len(found)
    for name, data in files.items():
        if name.endswith(".py"):
            compile(data.decode("utf-8"), name, "exec")
    assert files["filament_kit/enterprise/store/schema.xml"] == (REAL_PKG / "enterprise/store/schema.xml").read_bytes()


def test_import_through_the_stubs_from_an_already_imported_old_package(gen, work):
    """The old updater process has imported `oldpkg` before the install replaces its files, then imports more of it
    lazily. Those imports find the stub files and reach the new program's modules; what was already imported stays."""
    pkg, new_root, stub_root, files = _build_tree(gen, work)
    live = work / "live"
    _write_pkg(live, "oldpkg", "old")
    code = f'''
import importlib, shutil, sys
import oldpkg, oldpkg.core
assert oldpkg.VALUE == "old-value" and oldpkg.core.where() == "old-core"
shutil.rmtree({str(live / "oldpkg")!r})                  # the install: the dist's files are replaced by the stubs
shutil.copytree({str(stub_root / "oldpkg")!r}, {str(live / "oldpkg")!r})
sys.path.append({str(new_root)!r})
importlib.invalidate_caches()
import oldpkg.lazy
import newpkg.lazy
assert oldpkg.lazy is newpkg.lazy and oldpkg.lazy.where() == "new-lazy", oldpkg.lazy
from oldpkg.sub import leaf
import newpkg.sub.leaf
assert leaf is newpkg.sub.leaf and leaf.where() == "new-leaf"
assert oldpkg.core.where() == "old-core"                 # already imported: the running process keeps its own copy
print("ok")
'''
    r = _py(work, [live], code)
    assert r.returncode == 0 and r.stdout.strip() == "ok", r.stdout + r.stderr


def test_a_fresh_process_reaches_the_program_through_every_stub(gen, work):
    pkg, new_root, stub_root, files = _build_tree(gen, work)
    code = '''
import oldpkg, oldpkg.core, oldpkg.sub, oldpkg.sub.leaf, oldpkg.tool, newpkg.core, newpkg.tool
from oldpkg.enterprise import store
assert oldpkg.__version__ == "new" and oldpkg.VALUE == "new-value"        # forwarded by the package's __getattr__
assert oldpkg.sub.SUBVALUE == "new-sub"
assert oldpkg.core is newpkg.core and oldpkg.tool is newpkg.tool
assert sys_modules_same("oldpkg.sub.leaf", "newpkg.sub.leaf")
assert oldpkg.__path__[0].replace("\\\\", "/").endswith("stubs/oldpkg"), oldpkg.__path__   # the stub keeps its own __path__
assert not hasattr(oldpkg, "__nothing__") and not hasattr(oldpkg, "no_such_name")
try:
    oldpkg.no_such_name
except AttributeError:
    pass
else:
    raise SystemExit("an unknown name must raise AttributeError")
print("ok")
'''
    code = "import sys\ndef sys_modules_same(a, b):\n    return sys.modules[a] is sys.modules[b]\n" + code
    r = _py(work, [stub_root, new_root], code)
    assert r.returncode == 0 and r.stdout.strip() == "ok", r.stdout + r.stderr


def test_m_stubs_run_the_real_main_and_importing_them_does_not(gen, work):
    pkg, new_root, stub_root, files = _build_tree(gen, work)
    roots = [stub_root, new_root]
    imported = _py(work, roots, "import oldpkg.tool, oldpkg.sub.__main__, oldpkg.reversed_guard")
    assert imported.returncode == 0 and "tool-main" not in imported.stdout and "reversed-main" not in imported.stdout
    assert "sub-main:newpkg.sub.__main__:new" in imported.stdout        # a plain import of a __main__ module runs it, as the real one does
    tool = _py(work, roots, "", "-m", "oldpkg.tool", "a", "b")
    assert tool.returncode == 0 and tool.stdout.strip() == "tool-main:__main__:a,b:new", tool.stdout + tool.stderr
    assert _py(work, roots, "", "-m", "oldpkg.tool", "fail").returncode == 3        # the exit code comes through
    guard = _py(work, roots, "", "-m", "oldpkg.reversed_guard")
    assert guard.returncode == 0 and guard.stdout.strip() == "reversed-main"
    sub = _py(work, roots, "", "-m", "oldpkg.sub")
    assert sub.returncode == 0 and sub.stdout.strip() == "sub-main:__main__:new", sub.stdout + sub.stderr
    top = _py(work, roots, "", "-m", "oldpkg")
    assert top.returncode == 0 and top.stdout.strip() == "top-main:__main__:new", top.stdout + top.stderr


def test_a_stub_without_the_main_branch_fails_the_check(gen, work):
    pkg, new_root, stub_root, files = _build_tree(gen, work)
    args = ("oldpkg", "newpkg", "enterprise/store/schema.xml")
    assert gen.check_files(files, pkg, *args) == []
    leaf_only = dict(files)
    leaf_only["oldpkg/tool.py"] = gen.LEAF_STUB.format(new="newpkg.tool").encode("utf-8")      # no -m branch
    problems = gen.check_files(leaf_only, pkg, *args)
    assert len(problems) == 1 and "oldpkg/tool.py" in problems[0] and "__main__ branch" in problems[0]
    # the same through the command line, on the stub tree written to disk
    (stub_root / "oldpkg" / "tool.py").write_bytes(leaf_only["oldpkg/tool.py"])
    cli = ["check", "--pkg-src", str(pkg), "--old-pkg", "oldpkg", "--new-pkg", "newpkg",
           "--schema-rel", "enterprise/store/schema.xml", "--stub-tree", str(stub_root)]
    assert gen.main(cli) == 1


def test_a_module_that_gains_a_guard_after_the_stubs_were_built_fails_the_check(gen, work):
    """The -m set comes from the source at check time, not from a list somebody keeps."""
    pkg, new_root, stub_root, files = _build_tree(gen, work)
    args = ("oldpkg", "newpkg", "enterprise/store/schema.xml")
    with open(pkg / "core.py", "a", encoding="utf-8", newline="\n") as fh:
        fh.write('\nif __name__ == "__main__":\n    print(where())\n')
    problems = gen.check_files(files, pkg, *args)
    assert [p for p in problems if "oldpkg/core.py" in p and "__main__ branch" in p]


def test_a_missing_stub_or_schema_fails_the_check(gen, work):
    pkg, new_root, stub_root, files = _build_tree(gen, work)
    args = ("oldpkg", "newpkg", "enterprise/store/schema.xml")
    fewer = {n: d for n, d in files.items() if n not in ("oldpkg/sub/leaf.py", "oldpkg/enterprise/store/schema.xml")}
    problems = gen.check_files(fewer, pkg, *args)
    assert any("oldpkg/sub/leaf.py: no stub" in p for p in problems)
    assert any("schema file is missing" in p for p in problems)
    # a package that sets its own __path__ would hide the stub folder from the importer
    own_path = dict(files)
    own_path["oldpkg/sub/__init__.py"] = files["oldpkg/sub/__init__.py"] + b"__path__ = []\n"
    assert any("sets its own __path__" in p for p in gen.check_files(own_path, pkg, *args))


def test_the_stub_wheel_layout_and_metadata(gen, work):
    pkg = _write_pkg(work / "new", "newpkg", "new")
    out = work / "out"
    cli = ["build", "--pkg-src", str(pkg), "--old-pkg", "oldpkg", "--new-pkg", "newpkg", "--old-dist", "old-kit",
           "--new-dist", "new-prog", "--version", "2.0.0", "--out", str(out), "--schema-rel",
           "enterprise/store/schema.xml", "--requires-python", ">=3.12",
           "--script", "old-kit=newpkg.cli:main", "--script", "new-prog=newpkg.cli:main"]
    assert gen.main(cli) == 0
    wheels = sorted(out.glob("*.whl"))
    assert [w.name for w in wheels] == ["old_kit-2.0.0-py3-none-any.whl"]
    with zipfile.ZipFile(wheels[0]) as z:
        assert z.testzip() is None
        names = z.namelist()
        info = "old_kit-2.0.0.dist-info"
        meta = z.read(f"{info}/METADATA").decode()
        assert "Name: old-kit" in meta and "Version: 2.0.0" in meta
        assert "Requires-Dist: new-prog==2.0.0" in meta and "Requires-Python: >=3.12" in meta
        entry = z.read(f"{info}/entry_points.txt").decode()
        assert "[console_scripts]" in entry
        assert "old-kit = newpkg.cli:main" in entry and "new-prog = newpkg.cli:main" in entry
        # data files and code only under the old package folder: nothing the program's own dist would also own
        others = [n for n in names if not n.startswith(("oldpkg/", info + "/"))]
        assert others == [], others
        assert z.read("oldpkg/enterprise/store/schema.xml") == (pkg / "enterprise/store/schema.xml").read_bytes()
        record = z.read(f"{info}/RECORD").decode().splitlines()
        listed = {line.split(",")[0] for line in record}
        assert listed == set(names)
        for line in record:
            name, digest, size = line.split(",")
            if name.endswith("/RECORD"):
                continue
            data = z.read(name)
            want = "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
            assert (digest, int(size)) == (want, len(data)), name
    first = wheels[0].read_bytes()
    wheels[0].unlink()
    assert gen.main(cli) == 0
    assert (out / "old_kit-2.0.0-py3-none-any.whl").read_bytes() == first        # same inputs, same bytes
    assert gen.main(["check", "--pkg-src", str(pkg), "--old-pkg", "oldpkg", "--new-pkg", "newpkg",
                     "--schema-rel", "enterprise/store/schema.xml", "--wheel", str(wheels[0])]) == 0


def test_build_refuses_a_missing_schema_file_and_a_bad_script(gen, work, capsys):
    pkg = _write_pkg(work / "new", "newpkg", "new")
    (pkg / "enterprise/store/schema.xml").unlink()
    base = ["build", "--pkg-src", str(pkg), "--old-pkg", "oldpkg", "--new-pkg", "newpkg", "--old-dist", "old-kit",
            "--new-dist", "new-prog", "--version", "2.0.0", "--out", str(work / "out")]
    assert gen.main(base + ["--schema-rel", "enterprise/store/schema.xml"]) == 1
    assert "schema file the stub must carry is missing" in capsys.readouterr().err
    assert gen.main(base + ["--script", "no-colon"]) == 1
    assert "--script takes NAME=MODULE:FUNC" in capsys.readouterr().err
    assert not (work / "out").exists() or not list((work / "out").glob("*.whl"))


def test_make_release_builds_the_stub_only_when_the_program_dist_changes():
    text = SCRIPT.read_text(encoding="utf-8")
    assert 'if [ "$prog_dist" != "$OLD_DIST" ]; then' in text
    assert '--script "$OLD_DIST=$pkg.cli:main" --script "$prog_dist=$pkg.cli:main"' in text
    assert '--version "$version"' in text and '--schema-rel "$schema_rel"' in text
    assert 'cp "server/$pkg/enterprise/store/schema.xml" "$stage/schema.xml"' in text       # the top-level copy
    bash = shutil.which("bash")
    if bash and os.name != "nt":
        assert subprocess.run([bash, "-n", str(SCRIPT)], capture_output=True).returncode == 0

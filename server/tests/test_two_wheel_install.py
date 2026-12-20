"""install.sh's two-wheel install: the program wheel and the stub wheel go to pip in ONE command, both console scripts
exist afterwards (forward install, rollback to the old install.sh's pip steps, forward again), and a pip failure leaves
the old dist and its files. Linux only: real venvs and real pip, offline (`PIP_NO_INDEX`, wheels by path).

The wheels are made up: the old release is the dist `filament-kit` (package `oldpkg`, both scripts), the new program
is the dist `spoolwarden` (package `newpkg`, no scripts) plus a stub dist `filament-kit` built by the generator in
tools/make_release.sh. Every folder and venv a test makes is removed when it ends."""
import importlib.util
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]       # the repository root
INSTALL_SH = ROOT / "install" / "install.sh"         # the script under test
GENERATOR = ROOT / "tools" / "make_stub_dist.py"     # the stub dist generator
BASH = shutil.which("bash")                           # the shell that runs install.sh's functions

linux_only = pytest.mark.skipif(os.name == "nt" or not BASH, reason="real venvs and bash: Linux only")  # marks the venv and bash tests


@pytest.fixture
def work(tmp_path):
    """A scratch folder (wheels, venvs, scripts) removed when the test ends, also when it fails."""
    root = tmp_path / "work"
    root.mkdir()
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
def gen(work):
    """The stub generator, imported by path from tools/make_stub_dist.py."""
    spec = importlib.util.spec_from_file_location("stub_dist_gen_install", GENERATOR)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["stub_dist_gen_install"] = mod
    try:
        spec.loader.exec_module(mod)
        yield mod
    finally:
        sys.modules.pop("stub_dist_gen_install", None)


def _function(name: str) -> str:
    """The shell function `name` of install.sh, as text."""
    text = INSTALL_SH.read_text(encoding="utf-8")
    m = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", text, re.S | re.M)
    assert m, f"install.sh has no function {name}"
    return m.group(0)


def _wheels(gen, work: Path, program_requires=(), stub_scripts=("filament-kit", "spoolwarden"), program_extra=None):
    """(old wheel 1.0.0, program wheel 2.0.0, stub wheel 2.0.0) written under work/house. `program_requires` are extra
    requirements of the program wheel (an unmeetable one makes pip fail); `stub_scripts` are the scripts the stub owns;
    `program_extra` are more files of the program wheel (path in the wheel -> bytes)."""
    house = work / "house"
    src = work / "newsrc" / "newpkg"
    (src / "enterprise" / "store").mkdir(parents=True)
    (src / "__init__.py").write_text('VERSION = "2.0.0"\n', encoding="utf-8")
    (src / "core.py").write_text('def where():\n    return "new-core"\n', encoding="utf-8")
    (src / "cli.py").write_text('def main():\n    print("new-cli")\n', encoding="utf-8")
    (src / "enterprise" / "__init__.py").write_text("", encoding="utf-8")
    (src / "enterprise" / "store" / "__init__.py").write_text("", encoding="utf-8")
    (src / "enterprise" / "store" / "schema.xml").write_text('<schema version="1" compatible_from="1"/>\n',
                                                              encoding="utf-8")
    old = gen.write_wheel(
        house, "filament-kit", "1.0.0",
        {"oldpkg/__init__.py": b'VERSION = "1.0.0"\n', "oldpkg/cli.py": b'def main():\n    print("old-cli")\n'},
        [], {"filament-kit": "oldpkg.cli:main", "spoolwarden": "oldpkg.cli:main"}, "oldpkg")
    program_files = {f"newpkg/{p.relative_to(src).as_posix()}": p.read_bytes()
                     for p in sorted(src.rglob("*")) if p.is_file()}
    program_files.update(program_extra or {})
    program =gen.write_wheel(house, "spoolwarden", "2.0.0", program_files, list(program_requires), {}, "newpkg")
    stub_files = gen.build_files(src, "oldpkg", "newpkg", "enterprise/store/schema.xml")
    stub = gen.write_wheel(house, "filament-kit", "2.0.0", stub_files, ["spoolwarden==2.0.0"],
                           {n: "newpkg.cli:main" for n in stub_scripts}, "oldpkg")
    return old, program, stub


def _env(work: Path) -> dict:
    """The environment for pip: no index, no cache, no user configuration, nothing from the test process's path."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PIP_", "PYTHON"))}
    env.update(PIP_NO_INDEX="1", PIP_FIND_LINKS=str(work / "house"), PIP_DISABLE_PIP_VERSION_CHECK="1",
               PIP_NO_CACHE_DIR="1", PIP_CONFIG_FILE=os.devnull)
    return env


def _venv(work: Path) -> Path:
    venv = work / "venv"
    # A cached venv's bin directory may not identify the stdlib for another nested venv.
    base = Path(sys.base_exec_prefix) / "bin" / f"python{sys.version_info.major}.{sys.version_info.minor}"
    if not base.is_file():
        pytest.fail(f"Missing base Python interpreter: {base}")
    # Use the same CLI entry point before venv.__main__ discards ensurepip's captured output.
    bootstrap = """
import subprocess
import sys
import sysconfig
import venv
expected_version, expected_prefix = sys.argv[1:3]
del sys.argv[1:3]
if sys.version.split()[0] != expected_version or sys.base_exec_prefix != expected_prefix:
    sys.exit(f"Unexpected base Python: {sys.executable} {sys.version.split()[0]} {sys.base_exec_prefix}")
print(f"Python {sys.version.split()[0]} {sys.executable} stdlib={sysconfig.get_path('stdlib')}")
try:
    venv.main()
except subprocess.CalledProcessError as exc:
    sys.stderr.buffer.write((exc.output or b"")[-4096:] + b"\\n")
    sys.exit(str(exc))
"""
    result = subprocess.run([str(base), "-c", bootstrap, sys.version.split()[0], sys.base_exec_prefix, str(venv)],
                            capture_output=True, timeout=300)
    print(result.stdout[:1024].decode("utf-8", "replace").strip())
    cfg = venv / "pyvenv.cfg"
    if cfg.is_file():
        print(next((line[:512] for line in cfg.read_text(encoding="utf-8").splitlines() if line.startswith("home =")), ""))
    if result.returncode:
        detail = result.stderr[-4608:].decode("utf-8", "replace")
        pytest.fail(f"venv bootstrap failed ({result.returncode}): {detail}")
    return venv


def _pip(work: Path, venv: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([str(venv / "bin" / "python"), "-m", "pip", *args], env=_env(work), capture_output=True,
                          text=True, timeout=300)


def _old_install_sh_steps(work: Path, venv: Path, wheel: Path) -> None:
    """The pip steps of the earlier install.sh (0.6.12 and 0.7.6 have this shape): one wheel, upgrade, then force."""
    for args in (("install", "-q", "--upgrade", f"{wheel}[station,web]"),
                 ("install", "-q", "--force-reinstall", "--no-deps", str(wheel))):
        r = _pip(work, venv, *args)
        assert r.returncode == 0, r.stdout + r.stderr


def _install_program(work: Path, venv: Path, wheel: Path, stub: Path | None,
                     custom: str = "") -> subprocess.CompletedProcess:
    """Run install.sh's own install_program function against `venv`; `custom` is the --modules list ("" when none)."""
    script = work / "run_install_program.sh"
    script.write_text(
        "set -euo pipefail\n"
        'die() { echo "error: $*" >&2; exit 1; }\n'
        "AGAIN=run-the-install-command-again\n"
        + _function("program_pins") + _function("install_program") +
        f"VENV={shlex.quote(str(venv))}\nWHEEL={shlex.quote(str(wheel))}\n"
        f"STUB_WHEEL={shlex.quote(str(stub)) if stub else ''}\nCUSTOM={shlex.quote(custom)}\n"
        "install_program\n", encoding="utf-8", newline="\n")
    return subprocess.run([BASH, str(script)], env=_env(work), capture_output=True, text=True, timeout=600)


def _says(venv: Path, script: str) -> str:
    """What the console script `script` prints (the made-up programs print which copy they are)."""
    path = venv / "bin" / script
    assert path.exists() and os.access(path, os.X_OK), f"{path} is missing or not executable"
    r = subprocess.run([str(path)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout.strip()


def _dists(venv: Path) -> str:
    """`filament-kit=<version> spoolwarden=<version or none>` as the venv's metadata reports them."""
    code = ("import importlib.metadata as m\n"
            "def v(n):\n"
            "    try:\n        return m.version(n)\n    except m.PackageNotFoundError:\n        return 'none'\n"
            "print('filament-kit=' + v('filament-kit'), 'spoolwarden=' + v('spoolwarden'))\n")
    r = subprocess.run([str(venv / "bin" / "python"), "-I", "-c", code], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


@linux_only
def test_forward_rollback_and_forward_again_leave_both_scripts(gen, work):
    old, program, stub = _wheels(gen, work)
    venv = _venv(work)
    _old_install_sh_steps(work, venv, old)                                   # a host on the earlier release
    assert (_says(venv, "filament-kit"), _says(venv, "spoolwarden")) == ("old-cli", "old-cli")
    assert _dists(venv) == "filament-kit=1.0.0 spoolwarden=none"

    r = _install_program(work, venv, program, stub)                          # forward: one pip transaction
    assert r.returncode == 0, r.stdout + r.stderr
    assert _dists(venv) == "filament-kit=2.0.0 spoolwarden=2.0.0"
    assert (_says(venv, "filament-kit"), _says(venv, "spoolwarden")) == ("new-cli", "new-cli")
    probe = "import oldpkg.core, newpkg.core\nassert oldpkg.core is newpkg.core\nprint(oldpkg.core.where())"
    seen = subprocess.run([str(venv / "bin" / "python"), "-I", "-c", probe], capture_output=True, text=True)
    assert seen.returncode == 0 and seen.stdout.strip() == "new-core", seen.stdout + seen.stderr   # the stub forwards

    _old_install_sh_steps(work, venv, old)                                   # rollback: the old install.sh's steps
    assert _dists(venv) == "filament-kit=1.0.0 spoolwarden=2.0.0"            # the program dist is left inert
    assert (_says(venv, "filament-kit"), _says(venv, "spoolwarden")) == ("old-cli", "old-cli")

    r = _install_program(work, venv, program, stub)                          # forward again
    assert r.returncode == 0, r.stdout + r.stderr
    assert _dists(venv) == "filament-kit=2.0.0 spoolwarden=2.0.0"
    assert (_says(venv, "filament-kit"), _says(venv, "spoolwarden")) == ("new-cli", "new-cli")


@linux_only
def test_a_pip_failure_leaves_the_old_dist_and_its_files(gen, work):
    """The program wheel needs something pip cannot get (no network): pip stops while resolving, before it removes
    anything, so the old dist, its files and both scripts are all still there."""
    old, program, stub = _wheels(gen, work, program_requires=["no-such-dependency-xyz>=1"])
    venv = _venv(work)
    _old_install_sh_steps(work, venv, old)
    before = sorted(p.relative_to(venv).as_posix() for p in (venv / "lib").rglob("oldpkg/*") if p.is_file())
    assert before, "the old package files are in the venv"

    r = _install_program(work, venv, program, stub)
    assert r.returncode != 0
    assert "no-such-dependency-xyz" in r.stdout + r.stderr
    assert _dists(venv) == "filament-kit=1.0.0 spoolwarden=none"
    assert sorted(p.relative_to(venv).as_posix() for p in (venv / "lib").rglob("oldpkg/*") if p.is_file()) == before
    assert (_says(venv, "filament-kit"), _says(venv, "spoolwarden")) == ("old-cli", "old-cli")


@linux_only
def test_the_install_fails_loudly_when_a_console_script_is_missing(gen, work):
    old, program, stub = _wheels(gen, work, stub_scripts=("filament-kit",))      # a stub that forgot `spoolwarden`
    venv = _venv(work)
    r = _install_program(work, venv, program, stub)
    assert r.returncode != 0
    assert f"{venv}/bin/spoolwarden" in r.stderr and "run-the-install-command-again" in r.stderr


@linux_only
def test_one_wheel_release_still_installs_and_checks_both_scripts(gen, work):
    """Before the package move the release has one wheel (STUB_WHEEL empty): the same function installs it and still
    checks both scripts."""
    old, program, stub = _wheels(gen, work)
    venv = _venv(work)
    r = _install_program(work, venv, old, None)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (_says(venv, "filament-kit"), _says(venv, "spoolwarden")) == ("old-cli", "old-cli")


def _offer_sharedlib(gen, work: Path) -> None:
    """Put sharedlib 1.0 and 2.0 on offer in the offline wheel folder."""
    for version in ("1.0", "2.0"):
        gen.write_wheel(work / "house", "sharedlib", version, {"sharedlib/__init__.py": f'V = "{version}"\n'.encode()},
                        [], {}, "sharedlib")


def _sharedlib_version(venv: Path) -> str:
    """The version of `sharedlib` installed in `venv`, or 'none'."""
    code = ("import importlib.metadata as m\ntry:\n    print(m.version('sharedlib'))\n"
            "except m.PackageNotFoundError:\n    print('none')\n")
    seen = subprocess.run([str(venv / "bin" / "python"), "-I", "-c", code], capture_output=True, text=True, timeout=60)
    assert seen.returncode == 0, seen.stderr
    return seen.stdout.strip()


def _shared_lib_installed(gen, work: Path, lock: bytes | None) -> str:
    """The version of the shared library `sharedlib` (1.0 and 2.0 both on offer) after install_program of a program
    wheel that needs it, whose Enterprise lock is `lock` (None: the wheel carries no lock)."""
    _offer_sharedlib(gen, work)
    extra = {"newpkg/enterprise-requirements.txt": lock} if lock is not None else None
    old, program, stub = _wheels(gen, work, program_requires=["sharedlib>=1"], program_extra=extra)
    venv = _venv(work)
    r = _install_program(work, venv, program, stub)
    assert r.returncode == 0, r.stdout + r.stderr
    code = "import importlib.metadata as m\nprint(m.version('sharedlib'))\n"
    seen = subprocess.run([str(venv / "bin" / "python"), "-I", "-c", code], capture_output=True, text=True, timeout=60)
    assert seen.returncode == 0, seen.stderr
    return seen.stdout.strip()


@linux_only
def test_the_base_install_takes_the_versions_the_enterprise_lock_pins(gen, work):
    """`modules apply` refuses to downgrade, so a base install that took the newest copy of a package the lock pins
    (cryptography 51.0.1 against the pin 50.0.2) made every fresh Enterprise install fail. With the lock in the wheel
    the base install stays on the pin; without one it takes the newest (the control)."""
    lock = (b"sharedlib==1.0 ; python_version >= '3.8' \\\n    --hash=sha256:" + b"0" * 64 + b"\n"
            b"other==9.9 \\\n    --hash=sha256:" + b"1" * 64 + b"\n")
    assert _shared_lib_installed(gen, work, lock) == "1.0"


@linux_only
def test_a_wheel_without_an_enterprise_lock_installs_the_newest(gen, work):
    assert _shared_lib_installed(gen, work, None) == "2.0"


LOCK_PINS_SHAREDLIB_1 = b"sharedlib==1.0 \\\n    --hash=sha256:" + b"0" * 64 + b"\n"   # a lock that holds sharedlib at 1.0
LOCK_NOT_TEXT = b"\xff\xfe\x00 not utf-8"                                              # a lock the pin reader cannot decode


@linux_only
def test_an_update_moves_a_newer_installed_copy_down_to_the_pin(gen, work):
    """A Hub that already took the newest copy (sharedlib 2.0, as cryptography 51.0.1 was) is moved to the pin by the
    update, without an error: pip's --upgrade with the constraint downgrades it."""
    _offer_sharedlib(gen, work)
    old, program, stub = _wheels(gen, work, program_requires=["sharedlib>=1"],
                                 program_extra={"newpkg/enterprise-requirements.txt": LOCK_PINS_SHAREDLIB_1})
    venv = _venv(work)
    first = _pip(work, venv, "install", "-q", "sharedlib==2.0")
    assert first.returncode == 0, first.stdout + first.stderr
    assert _sharedlib_version(venv) == "2.0"
    r = _install_program(work, venv, program, stub)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _sharedlib_version(venv) == "1.0"


@linux_only
def test_a_pin_the_program_does_not_allow_fails_the_install(gen, work):
    """The lock pins sharedlib 1.0 but the program needs 2.0 or newer: pip cannot resolve, the install stops with
    pip's message (a pin outside a base range must never pass silently)."""
    _offer_sharedlib(gen, work)
    old, program, stub = _wheels(gen, work, program_requires=["sharedlib>=2"],
                                 program_extra={"newpkg/enterprise-requirements.txt": LOCK_PINS_SHAREDLIB_1})
    venv = _venv(work)
    r = _install_program(work, venv, program, stub)
    assert r.returncode != 0
    assert "ResolutionImpossible" in r.stdout + r.stderr          # pip -q still prints the conflict
    assert _sharedlib_version(venv) == "none"


@linux_only
def test_a_lock_that_cannot_be_read_warns_and_installs_without_pins(gen, work):
    """B-EP1: the reader fails (the lock is not text); outside the Enterprise module the install goes on, takes the
    newest copy and says so on stderr."""
    _offer_sharedlib(gen, work)
    old, program, stub = _wheels(gen, work, program_requires=["sharedlib>=1"],
                                 program_extra={"newpkg/enterprise-requirements.txt": LOCK_NOT_TEXT})
    venv = _venv(work)
    r = _install_program(work, venv, program, stub, custom="server,printers")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "warning: could not read the Enterprise dependency pins" in r.stderr
    assert _sharedlib_version(venv) == "2.0"


@linux_only
def test_a_lock_that_cannot_be_read_stops_an_enterprise_install_before_pip(gen, work):
    """B-EP1: with the Enterprise module in --modules the same failure is an error, and nothing is installed."""
    _offer_sharedlib(gen, work)
    old, program, stub = _wheels(gen, work, program_requires=["sharedlib>=1"],
                                 program_extra={"newpkg/enterprise-requirements.txt": LOCK_NOT_TEXT})
    venv = _venv(work)
    r = _install_program(work, venv, program, stub, custom="server,enterprise")
    assert r.returncode != 0
    assert "error: could not read the Enterprise dependency pins" in r.stderr
    assert _sharedlib_version(venv) == "none"


@linux_only
def test_a_wheel_without_a_lock_installs_quietly_even_for_enterprise(gen, work):
    """A release that carries no lock is not a read failure: no warning, no pins, `modules apply` reports the file."""
    _offer_sharedlib(gen, work)
    old, program, stub = _wheels(gen, work, program_requires=["sharedlib>=1"])
    venv = _venv(work)
    r = _install_program(work, venv, program, stub, custom="server,enterprise")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "warning:" not in r.stderr and _sharedlib_version(venv) == "2.0"


def _discovery(work: Path, names: list[str]) -> subprocess.CompletedProcess:
    """install.sh's wheel discovery and its first check, run in a folder holding empty files called `names`."""
    here = work / "release"
    here.mkdir()
    for n in names:
        (here / n).write_bytes(b"")
    text = INSTALL_SH.read_text(encoding="utf-8")
    find = text[text.index('WHEEL=""   '):text.index("# ---------- 0. checks")]
    checks = text[text.index('[ -n "$WHEEL" ] || die'):text.index("[ -r /etc/os-release ]")]
    script = work / "discover.sh"
    script.write_text('set -euo pipefail\ndie() { echo "error: $*" >&2; exit 1; }\n'
                      f"HERE={shlex.quote(str(here))}\n{find}{checks}"
                      'echo "WHEEL=${WHEEL##*/} STUB=${STUB_WHEEL##*/}"\n', encoding="utf-8", newline="\n")
    return subprocess.run([BASH, str(script)], capture_output=True, text=True, timeout=60)


@linux_only
def test_wheel_discovery_picks_the_program_and_the_stub(work):
    one = _discovery(work, ["filament_kit-0.9.0-py3-none-any.whl"])
    assert one.returncode == 0 and one.stdout.strip() == "WHEEL=filament_kit-0.9.0-py3-none-any.whl STUB=", one.stderr
    shutil.rmtree(work / "release")
    two = _discovery(work, ["filament_kit-0.9.0-py3-none-any.whl", "spoolwarden-0.9.0-py3-none-any.whl"])
    assert two.returncode == 0, two.stderr
    assert two.stdout.strip() == "WHEEL=spoolwarden-0.9.0-py3-none-any.whl STUB=filament_kit-0.9.0-py3-none-any.whl"
    shutil.rmtree(work / "release")
    lone = _discovery(work, ["spoolwarden-0.9.0-py3-none-any.whl"])
    assert lone.returncode == 1 and "needs the stub" in lone.stderr
    shutil.rmtree(work / "release")
    none = _discovery(work, [])
    assert none.returncode == 1 and "no spoolwarden-*.whl or filament_kit-*.whl" in none.stderr


def test_install_sh_has_the_one_command_shape_and_no_pip_uninstall():
    text = INSTALL_SH.read_text(encoding="utf-8")
    body = _function("install_program")
    assert '"$py" -m pip install -q --upgrade -c "$cons" "${WHEEL}[station,web]" "$STUB_WHEEL"' in body
    assert '"$py" -m pip install -q --force-reinstall --no-deps "$WHEEL" "$STUB_WHEEL"' in body
    assert "for script in filament-kit spoolwarden; do" in body and '[ -x "$VENV/bin/$script" ] || die' in body
    assert "pip uninstall" not in re.sub(r"(?m)^\s*#.*$", "", text)             # no separate uninstall step
    assert "\ninstall_program\n" in text                                        # called in step 3
    first_pip = text.index("-m pip install -q --upgrade pip")
    assert first_pip < text.index("\ninstall_program\n") < text.index("-m compileall")
    if BASH and os.name != "nt":
        assert subprocess.run([BASH, "-n", str(INSTALL_SH)], capture_output=True).returncode == 0

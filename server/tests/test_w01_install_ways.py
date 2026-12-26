"""After a hard reset the named command works: the states a cut install or apply leaves (no marker, empty files, a
disarmed port, a mark nobody holds) are built here and the mends run over them."""
from __future__ import annotations

import base64
import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import test_ni6_console as console
import test_w01_install_durable as durable
from test_apply_exec import Recorder, _res
from spoolwarden import apply, config, secret_input, status, updates
from spoolwarden.apply import Action
from spoolwarden.apply import executor as apply_executor

env = console.env    # the Hub's folders, for the status rows
host = durable.host    # the fixture that skips where install.sh cannot run in a namespace

ROOT = durable.ROOT    # the checkout
POSIX = pytest.mark.skipif(os.name == "nt", reason="bash, file locks and a venv of a Linux Hub")    # not Windows


def _minimum_check(script: str) -> str:
    text = (ROOT / script).read_text(encoding="utf-8")
    return re.search(r"<<'SW_MINIMUM_PY'\n(.*?)\nSW_MINIMUM_PY\n", text, re.S).group(1)


@POSIX
@pytest.mark.parametrize("script", ["get.sh", "install/install.sh"])
@pytest.mark.parametrize(("target", "refused"), [("0.8.1", False), ("0.7.0", True)])
def test_the_oldest_release_is_known_without_running_a_half_written_program(tmp_path, script, target, refused):
    opt = tmp_path / "opt"
    (opt / "venv" / "bin").mkdir(parents=True)
    (opt / "venv" / "bin" / "python").write_bytes(b"")    # half written: it cannot be run
    (opt / "oldest-release").write_text("0.8.0\n")
    record = tmp_path / "datastore-mode.xml"
    record.write_text("<datastore-mode><mode>ENTERPRISE_PG</mode></datastore-mode>")
    done = subprocess.run([sys.executable, "-I", "-c", _minimum_check(script), str(record), str(opt / "venv"), target],
                          capture_output=True, text=True)
    assert (done.returncode != 0) is refused, done.stderr
    if refused:
        assert "cannot read" not in done.stderr and "0.8.0" in done.stderr


@POSIX
@pytest.mark.parametrize(("before", "repair"), [("new", "1"), ("old", "0")])    # "old": a marked program is there
def test_install_names_what_it_puts_in_place_and_holds_the_update_lock_through_the_setup(host, tmp_path, monkeypatch,
                                                                                        before, repair):
    # the releases folder is there on a Hub; the commands pip leaves say whether an install is seen as at work
    monkeypatch.setattr(durable, "PRIVATE", durable.PRIVATE.replace(
        "mkdir -p /run/systemd/system", f"mkdir -p {durable.OPT}/releases /run/systemd/system"))
    ask = (f"'#!/bin/bash\\nflock -n -x {durable.OPT}/releases/.lock true && s=free || s=held\\n"
           'echo "- $s setup ${{SPOOLWARDEN_REPAIR:-0}} $*" >> "$TRACE"\\n\'')
    python = durable.VENV_PYTHON.replace("'#!/bin/bash\\nexit 0\\n'", ask)
    assert python != durable.VENV_PYTHON
    python = python.replace('echo "$m pip $*" >> "$TRACE"\n', 'echo "$m pip $*" >> "$TRACE"\n'
                            f'        echo "$m half $(cat {durable.OPT}/installing-release)" >> "$TRACE"\n')
    monkeypatch.setattr(durable, "VENV_PYTHON", python)
    done, trace = durable._install(tmp_path, before)
    assert done.returncode == 0, done.stdout + done.stderr
    commands = [command for _marker, command in trace]
    assert "half 0.8.0" in commands, trace
    gone = [i for i, c in enumerate(commands) if c == f"rm -f {durable.OPT}/installing-release"]
    named = [i for i, c in enumerate(commands) if c.startswith(f"mv -f {durable.MARKER}.tmp")]
    assert gone and named and named[0] < gone[0], trace
    setup = [c for c in commands if " setup " in c and "modules" in c]
    assert setup and all(c.startswith(f"held setup {repair} ") for c in setup), (trace, done.stdout)


@POSIX
def test_the_repair_names_the_release_that_is_half_in_place(tmp_path, monkeypatch):
    opt = tmp_path / "opt"
    (opt / "venv").mkdir(parents=True)
    (opt / "releases").mkdir()
    monkeypatch.setenv("SPOOLWARDEN_OPT", str(opt))
    updates._write_state(previous="0.7.0")
    (opt / "installing-release").write_text("0.8.1\n")
    assert updates.half_install().endswith(" --version 0.8.1")
    wrapper = (ROOT / "install" / "spoolwarden-cli.sh").read_text(encoding="utf-8")
    script = tmp_path / "spoolwarden"
    script.write_text(wrapper.replace("KIT_OPT=/opt/filament-kit", f"KIT_OPT={opt}"), newline="\n")
    for name in ("pgrep", "systemctl"):    # no install runs, whatever other tests do on this machine meanwhile
        (tmp_path / name).write_text("#!/bin/sh\nexit 1\n", newline="\n")
        (tmp_path / name).chmod(0o755)
    done = subprocess.run(["bash", str(script), "status"], capture_output=True, text=True, timeout=60,
                          env={**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"})
    assert "--version 0.8.1" in done.stderr, done.stdout + done.stderr


def test_a_whole_apply_ends_what_a_cut_install_left_recorded(tmp_path, monkeypatch):
    from spoolwarden.cli import context
    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(context, "_plan_after_migration", lambda: (config.load(), []))
    monkeypatch.setattr(apply, "execute", lambda *a, **k: None)
    monkeypatch.setattr(apply, "finish", lambda *a, **k: None)
    monkeypatch.setattr(context, "_remember_network_lkg", lambda: None)
    updates.store().mkdir(parents=True, exist_ok=True)
    updates._write_state(failed=updates.current_version())
    monkeypatch.setenv("SPOOLWARDEN_REPAIR", "1")
    assert context._run_apply(pairing=False) == 0
    assert not updates.cut_short()


@pytest.mark.parametrize("how", ["install.sh", "cut update"])
def test_an_update_never_asks_for_the_key(tmp_path, monkeypatch, how):
    from spoolwarden import cli
    monkeypatch.setattr(cli, "cmd_cert", lambda: 0)
    monkeypatch.setattr(apply, "_tty", lambda: True)
    config.paths().etc.mkdir(parents=True, exist_ok=True)
    config.save({**config.load(), "server_name": "x"})
    if how == "install.sh":
        monkeypatch.setenv("SPOOLWARDEN_UPDATE", "1")
    else:
        updates.store().mkdir(parents=True, exist_ok=True)
        updates._write_state(failed=updates.current_version())
    asked: list = []
    monkeypatch.setattr(secret_input, "ask", lambda prompt: asked.append(prompt) or "")
    apply.execute([Action("server_setup", "key")], run=Recorder(), resources=_res(tmp_path), root=tmp_path / "r")
    assert asked == []


def _fake_package(site: Path, name: str, version: str) -> Path:
    code = site / f"{name}.py"
    code.write_text("x = 1\n", newline="\n")
    info = site / f"{name}-{version}.dist-info"
    info.mkdir()
    digest = base64.urlsafe_b64encode(hashlib.sha256(code.read_bytes()).digest()).rstrip(b"=").decode()
    (info / "RECORD").write_text(f"{name}.py,sha256={digest},6\n{info.name}/RECORD,,\n", newline="\n")
    return code


@POSIX
@pytest.mark.parametrize("cut", ["empty", "other", "no record"])
def test_a_package_cut_in_two_is_laid_new_and_a_pinned_one_by_its_hashes(tmp_path, cut):
    from spoolwarden.apply import packages
    for name in ("plain", "locked", "whole", "spoolwarden"):
        _fake_package(tmp_path, name, "1.0")
    for name in ("plain", "locked", "spoolwarden"):
        if cut == "no record":
            (tmp_path / f"{name}-1.0.dist-info" / "RECORD").write_bytes(b"")
        else:
            (tmp_path / f"{name}.py").write_bytes(b"" if cut == "empty" else b"x = 2\n")
    lock = tmp_path / "lock.txt"
    lock.write_text("locked==1.0 \\\n    --hash=sha256:abc\n", newline="\n")
    ran: list = []

    def run(cmd, check):
        ran.append((cmd, Path(cmd[-1]).read_text() if "-r" in cmd else ""))
    assert packages.repair(tmp_path, lock, run) == ["locked", "plain"]
    assert [c for c, _ in ran if "--require-hashes" in c] and "--hash=sha256:abc" in ran[0][1]
    assert ran[1][0][-1] == "plain==1.0" and all("--no-cache-dir" in c and "--no-deps" in c for c, _ in ran)


@POSIX
def test_real_pip_makes_an_emptied_package_whole_again(tmp_path, monkeypatch):
    """A venv of its own: the package's module and its METADATA are emptied, as a reset leaves them."""
    import zipfile
    wheels, venv = tmp_path / "wheels", tmp_path / "venv"
    wheels.mkdir()
    files = {"cutpkg.py": "x = 1\n",
             "cutpkg-1.0.dist-info/METADATA": "Metadata-Version: 2.1\nName: cutpkg\nVersion: 1.0\n",
             "cutpkg-1.0.dist-info/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"}
    record = "".join(f"{name},sha256={base64.urlsafe_b64encode(hashlib.sha256(body.encode()).digest()).decode().rstrip('=')},"
                     f"{len(body)}\n" for name, body in files.items())    # pip takes a wheel's hashes over
    with zipfile.ZipFile(wheels / "cutpkg-1.0-py3-none-any.whl", "w") as z:
        for name, body in files.items():
            z.writestr(name, body)
        z.writestr("cutpkg-1.0.dist-info/RECORD", record + "cutpkg-1.0.dist-info/RECORD,,\n")
    system = shutil.which("python3", path="/usr/bin:/bin")    # the system's: it can give a venv its pip
    subprocess.run([system, "-m", "venv", str(venv)], check=True, timeout=180)
    python = str(venv / "bin" / "python")
    env = {**os.environ, "PIP_NO_INDEX": "1", "PIP_FIND_LINKS": str(wheels)}
    subprocess.run([python, "-m", "pip", "install", "-q", "cutpkg==1.0"], check=True, env=env, timeout=180)
    site = next((venv / "lib").glob("python*/site-packages"))
    (site / "cutpkg.py").write_bytes(b"")
    (site / "cutpkg-1.0.dist-info" / "METADATA").write_bytes(b"")
    from spoolwarden.apply import packages
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    monkeypatch.setenv("PIP_FIND_LINKS", str(wheels))
    monkeypatch.setattr(sys, "executable", python)    # the Hub's pip is the venv's own
    assert packages.repair(site) == ["cutpkg"]
    assert (site / "cutpkg.py").read_text() == "x = 1\n" and (site / "cutpkg-1.0.dist-info" / "METADATA").stat().st_size


@POSIX
def test_a_run_that_does_not_finish_leaves_the_mark_and_status_names_the_command(tmp_path, monkeypatch):
    from spoolwarden.apply import packages
    root = tmp_path / "root"
    monkeypatch.delenv("SPOOLWARDEN_NO_SYSTEMD", raising=False)
    monkeypatch.delenv("FK_NO_SYSTEMD", raising=False)
    monkeypatch.setattr(updates, "_installer_runs", lambda: False)
    mark = packages.mark_path(root)
    mark.parent.mkdir(parents=True)
    during: list = []

    def run(cmd):
        during.append((mark.exists(), packages.left_open(mark)))
    apply.execute([Action("daemon_reload")], run=run, resources=tmp_path, root=root)
    assert during == [(True, False)] and not mark.exists()

    def cut(cmd):
        raise OSError("cut")
    with pytest.raises(apply.ApplyError):
        apply.execute([Action("daemon_reload")], run=cut, resources=tmp_path, root=root)
    assert packages.left_open(mark)
    monkeypatch.setattr(packages, "mark_path", lambda *a: mark)
    rows = list(status._cut_apply_rows())
    assert [r.fix for r in rows] == ["finish it: sudo spoolwarden features apply"]
    updates._write_state(failed=updates.current_version())    # the cut run was an update's: `update` ends both
    assert not list(status._cut_apply_rows())


@POSIX
def test_the_next_apply_looks_at_the_packages_before_it_reads_anything(tmp_path, monkeypatch):
    from spoolwarden.apply import packages
    from spoolwarden.cli import context
    mark = packages.mark_path()
    mark.parent.mkdir(parents=True, exist_ok=True)
    mark.write_bytes(b"")
    order: list = []
    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(packages, "repair", lambda: order.append("repair") or [])
    monkeypatch.setattr(context, "_plan_after_migration", lambda: order.append("read") or (config.load(), []))
    monkeypatch.setattr(apply, "execute", lambda *a, **k: None)
    monkeypatch.setattr(apply, "finish", lambda *a, **k: None)
    monkeypatch.setattr(context, "_remember_network_lkg", lambda: None)
    assert context._run_apply(pairing=False) == 0 and order == ["repair", "read"]


@pytest.mark.parametrize("empty", [True, False])
def test_an_empty_system_certificate_is_made_again_by_the_systems_tool(tmp_path, empty):
    ran: list = []
    ex = apply._Exec(ran.append, tmp_path, tmp_path)
    ex.dry = False
    for f in apply_executor.SNAKEOIL:
        path = tmp_path / f.lstrip("/")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"" if empty else b"cert")
    apply_executor._remake_empty_certificate(ex)
    assert ran == ([["make-ssl-cert", "generate-default-snakeoil", "--force-overwrite"]] if empty else [])


def test_a_port_that_is_on_but_not_armed_is_named_also_with_enterprise_on(env, monkeypatch, tmp_path):  # noqa: F811
    state = SimpleNamespace(**{**vars(console.ON), "armed": False})
    rows = console._rows(monkeypatch, tmp_path, enterprise=True, listener=state)
    assert rows["printers.klipper-port"].action == "apply"
    assert rows["printers.klipper-port"].fix.endswith(" features apply")

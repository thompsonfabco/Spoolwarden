"""STAB-05 (EI-5): an update that cannot work is refused while the Hub still runs. Real pip, a local folder or port."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import http.server
import io
import os
import re
import shutil
import signal
import socket
import subprocess
import tarfile
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import datastore_mode, release, update_preflight, updates
from spoolwarden.enterprise.store import migrate
from spoolwarden.enterprise.store.repos import capacity
from test_updates import Runner, Servers, _cfg, env, key, srv, systemd  # noqa: F401 - fixtures

posix = pytest.mark.skipif(os.name != "posix", reason="a scratch venv and bash of a Unix host")  # real pip runs


def _wheel(name: str, version: str, requires: str = "", python: str = "", lock: str = "") -> bytes:
    """A real pure-Python wheel; `requires` is the dependency of its `station` extra, `python` its Requires-Python,
    `lock` the release's pins file."""
    dist = f"{name}-{version}.dist-info"
    meta = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
    if python:
        meta += f"Requires-Python: {python}\n"
    if requires:
        meta += f"Provides-Extra: station\nRequires-Dist: {requires} ; extra == 'station'\n"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(f"{dist}/METADATA", meta)
        z.writestr(f"{dist}/WHEEL", "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        z.writestr(f"{dist}/RECORD", "")
        z.writestr(f"{name}/__init__.py", "")
        if lock:
            z.writestr(f"{name}-{version}/enterprise-requirements.txt", lock)
    return buf.getvalue()


STUB = "filament" + "_kit"  # the stub dist's name


def _tarball(version: str, script: str = "#!/bin/bash\n", program: bytes | None = None) -> bytes:
    """A release with a program wheel that needs `probedep`, and the stub wheel."""
    top = f"spoolwarden-{version}"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in (("install.sh", script.encode()),
                           (f"spoolwarden-{version}-py3-none-any.whl", program or _wheel("spoolwarden", version, "probedep")),
                           (f"{STUB}-{version}-py3-none-any.whl", _wheel(STUB, version))):
            info = tarfile.TarInfo(f"{top}/{name}")
            info.size, info.mode = len(data), 0o755
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def index(tmp_path, monkeypatch):
    """pip's package index, chosen by the test: `.full()`, `.empty()`, `.away()`, `.at(port)`."""
    for name in list(os.environ):
        if name.startswith("PIP_"):
            monkeypatch.delenv(name)
    for name, value in (("PIP_CONFIG_FILE", os.devnull), ("PIP_CACHE_DIR", str(tmp_path / "pipcache")),
                        ("PIP_RETRIES", "0"), ("PIP_TIMEOUT", "10")):
        monkeypatch.setenv(name, value)
    links = tmp_path / "links"
    links.mkdir()

    def local(with_package: bool):
        monkeypatch.delenv("PIP_INDEX_URL", raising=False)
        monkeypatch.setenv("PIP_NO_INDEX", "1")
        monkeypatch.setenv("PIP_FIND_LINKS", str(links))
        if with_package:
            (links / "probedep-1.0-py3-none-any.whl").write_bytes(_wheel("probedep", "1.0"))

    def at(port: int):
        monkeypatch.delenv("PIP_NO_INDEX", raising=False)
        monkeypatch.delenv("PIP_FIND_LINKS", raising=False)
        monkeypatch.setenv("PIP_INDEX_URL", f"http://127.0.0.1:{port}/simple/")

    return SimpleNamespace(full=lambda: local(True), empty=lambda: local(False), at=at,
                           away=lambda: at(_closed_port()))


def _releases(srv, script: str = "#!/bin/bash\n"):
    srv.add("1.0.0", tarball=_tarball("1.0.0"))
    srv.add("1.1.0", tarball=_tarball("1.1.0", script))


def _refused(env, srv, capsys) -> str:
    """One scheduled update that must be refused with nothing touched, then a later one that tries again."""
    _releases(srv)
    cfg = _cfg(env)
    updates._write_state(failed="0.9.0", previous="0.9.0")
    run = Runner()
    errors = []
    for now in (1_000_000.0, 2_000_000.0):
        assert updates.update(cfg, scheduled=True, fetcher=srv.fetcher(), run=run, now=now) == 1
        state = updates._read_state()
        assert state["failed"] == "0.9.0" and state["previous"] == "0.9.0"
        errors.append(capsys.readouterr().err)
    assert run.cmds == [] and not (env / "opt/releases/.work").exists()
    assert errors[0] == errors[1] and "nothing was changed" in errors[0] and "http" not in errors[0]
    return errors[0]


@posix
def test_a_missing_package_is_named_and_nothing_is_stopped(env, srv, systemd, index, capsys):
    index.empty()
    assert "needs the package probedep" in _refused(env, srv, capsys)


@posix
def test_a_package_the_index_does_not_have_is_named(env, srv, systemd, index, capsys):
    """An index that answers 404 is not an index that is away."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_error(404)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        index.at(server.server_address[1])
        assert "needs the package probedep" in _refused(env, srv, capsys)
    finally:
        server.shutdown()
        server.server_close()


@posix
@pytest.mark.parametrize("status", [500, 502, 503, 401, 403, 407, 429])
def test_an_index_that_refuses_is_not_a_missing_package(env, srv, systemd, index, capsys, status):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_error(status)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        index.at(server.server_address[1])
        err = _refused(env, srv, capsys)
        assert "did not answer or refused" in err and "probedep" not in err
    finally:
        server.shutdown()
        server.server_close()


@posix
@pytest.mark.parametrize("program, said", [
    ({"requires": "probedep", "python": ">=99"}, "requires a different Python"),
    ({"requires": "probedep==1.0", "lock": "probedep==2.0\n"}, "ResolutionImpossible")])
def test_another_pip_failure_quotes_its_last_error(env, srv, systemd, index, tmp_path, capsys, program, said):
    index.full()
    (tmp_path / "links" / "probedep-2.0-py3-none-any.whl").write_bytes(_wheel("probedep", "2.0"))
    srv.add("1.0.0", tarball=_tarball("1.0.0"))
    srv.add("1.1.0", tarball=_tarball("1.1.0", program=_wheel("spoolwarden", "1.1.0", **program)))
    assert updates.update(_cfg(env), fetcher=srv.fetcher(), run=Runner()) == 1
    err = capsys.readouterr().err
    assert "pip's last error: " in err and said in err and "nothing was changed" in err
    assert "did not answer" not in err and "http" not in err


def _installed(env, tmp_path, *, dependency: bool = True, python: str = ""):
    """The installed program: a real venv with release 1.0.0 and, with `dependency`, its package, and the marker
    install.sh leaves; `python` overrides the system Python the marker names."""
    venv = env / "opt" / "venv"
    subprocess.run(["python3", "-m", "venv", str(venv)], check=True)
    wheels = []
    for name, data in ((("probedep-1.0", _wheel("probedep", "1.0")),) if dependency else ()) + (
            ("spoolwarden-1.0.0", _wheel("spoolwarden", "1.0.0")), (f"{STUB}-1.0.0", _wheel(STUB, "1.0.0"))):
        wheels.append(tmp_path / f"{name}-py3-none-any.whl")
        wheels[-1].write_bytes(data)
    subprocess.run([str(venv / "bin" / "python"), "-m", "pip", "install", "-q", "--no-index", "--no-deps",
                    *map(str, wheels)], check=True)
    made_by = python or subprocess.run(["python3", "--version"], capture_output=True, text=True, check=True).stdout
    (env / "opt" / (".fk" + "-installed")).write_text(f"spoolwarden-1.0.0.whl\n{made_by.strip()}\n")


@posix
def test_update_and_rollback_with_the_index_closed_and_every_package_installed(env, srv, systemd, index, tmp_path,
                                                                              capsys, monkeypatch):
    _installed(env, tmp_path)
    index.away()
    _releases(srv)
    cfg = _cfg(env)
    run = Runner()
    assert updates.update(cfg, fetcher=srv.fetcher(), run=run) == 0
    assert "already installed" in capsys.readouterr().out
    monkeypatch.setattr(updates, "current_version", lambda: "1.1.0")
    assert updates.rollback(cfg, run=run) == 0
    assert run.installed == ["spoolwarden-1.1.0", "spoolwarden-1.0.0"]
    assert "already installed" in capsys.readouterr().out


@posix
@pytest.mark.parametrize("state", [{"dependency": False}, {"python": "Python 2.7.0"}])
def test_the_index_is_still_needed_for_a_missing_package_or_a_new_python(env, srv, systemd, index, tmp_path, capsys,
                                                                         state):
    _installed(env, tmp_path, **state)
    index.away()
    assert "did not answer" in _refused(env, srv, capsys)


@posix
def test_an_index_out_of_reach_is_said(env, srv, systemd, index, capsys):
    index.away()
    err = _refused(env, srv, capsys)
    assert "package index did not answer" in err and "probedep" not in err


def test_a_program_disk_too_small_is_refused_before_any_download(env, srv, systemd, index, capsys, monkeypatch):
    venv = env / "opt" / "venv"
    venv.mkdir()
    (venv / "program").write_bytes(b"x" * (3 << 20))
    real = shutil.disk_usage
    monkeypatch.setattr(update_preflight.shutil, "disk_usage",
                        lambda p: SimpleNamespace(free=10 << 20) if Path(p) == venv else real(p))
    monkeypatch.setattr(update_preflight, "_child", lambda *a: pytest.fail("a download was started"))
    err = _refused(env, srv, capsys)
    numbers = re.search(r"10 MB free, (\d+) MB needed", err)
    assert numbers and 67 <= int(numbers[1]) <= 70 and str(venv) in err


@posix
@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_with_everything_there_the_installer_is_told_it_was_checked(env, srv, index, tmp_path, capsys, monkeypatch):
    monkeypatch.delenv(updates.PROGRAM_CHECKED, raising=False)
    index.full()
    seen = tmp_path / "seen"
    _releases(srv, f'#!/bin/bash\necho "${updates.PROGRAM_CHECKED}" > {seen}\n')
    assert updates.update(_cfg(env), fetcher=srv.fetcher()) == 0          # default_run: bash install.sh
    assert seen.read_text() == "1\n"
    assert "checking that the update's packages can be downloaded" in capsys.readouterr().out
    assert not (env / "opt/releases/.work").exists()


@posix
def test_putting_the_old_version_back_runs_no_check(env, srv, systemd, index, capsys):
    index.full()
    _releases(srv)

    def fail():
        index.away()
        return 3

    run = Runner({"spoolwarden-1.1.0": fail})
    assert updates.update(_cfg(env), fetcher=srv.fetcher(), run=run) == 1
    assert run.installed == ["spoolwarden-1.1.0", "spoolwarden-1.0.0"]
    captured = capsys.readouterr()
    assert captured.out.count("checking that the update's packages") == 1
    assert "is back in place" in captured.err


@posix
def test_a_rollback_with_the_index_away_is_refused_with_the_hub_running(env, srv, systemd, index, capsys, monkeypatch):
    index.full()
    _releases(srv)
    cfg = _cfg(env)
    assert updates.update(cfg, fetcher=srv.fetcher(), run=Runner()) == 0
    monkeypatch.setattr(updates, "current_version", lambda: "1.1.0")
    index.away()
    shutil.rmtree(env.parent / "pipcache", ignore_errors=True)
    capsys.readouterr()
    run = Runner()
    assert updates.rollback(cfg, run=run) == 1
    assert run.cmds == [] and updates._read_state()["previous"] == "1.0.0"
    assert "package index did not answer" in capsys.readouterr().err


def _processes(mark: str) -> list[str]:
    """The command lines of running processes that name `mark`."""
    found = []
    for proc in Path("/proc").glob("[0-9]*"):
        with contextlib.suppress(OSError):
            line = (proc / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            if mark in line:
                found.append(line)
    return found


@posix
@pytest.mark.skipif(not Path("/proc/self/cmdline").exists(), reason="reads /proc")
def test_sigterm_during_the_download_leaves_nothing_behind(env, srv, systemd, index):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    listener.settimeout(120)
    index.at(listener.getsockname()[1])
    os.environ["PIP_TIMEOUT"] = "90"        # the fixture's monkeypatch restores it
    seen, held = [], []

    def stop():
        with contextlib.suppress(OSError):
            held.append(listener.accept()[0])       # pip is downloading now and gets no answer
            seen.extend(_processes(str(env / "opt")))
            os.kill(os.getpid(), signal.SIGTERM)

    old = signal.signal(signal.SIGTERM, lambda *a: None)    # a signal outside the guarded part must not end pytest
    thread = threading.Thread(target=stop, daemon=True)
    try:
        _releases(srv)
        run = Runner()
        thread.start()
        with pytest.raises(SystemExit) as stopped:
            updates.update(_cfg(env), fetcher=srv.fetcher(), run=run)
        assert stopped.value.code == 128 + signal.SIGTERM
    finally:
        signal.signal(signal.SIGTERM, old)
        listener.close()
        for conn in held:
            conn.close()
        thread.join(timeout=10)
    assert seen and run.cmds == [] and not (env / "opt/releases/.work").exists()
    assert _processes(str(env / "opt")) == []
    assert not updates._read_state().get("failed")


def _database(monkeypatch, *, free, current=(5, 4), target=(6, 4), attribute: str | None = None):
    """A Hub whose data is in a database, and a release whose schema.xml is `target`; returns the questions asked."""
    asked = []
    extra = "" if attribute is None else f' working_space_mb="{attribute}"'
    xml = f'<schema version="{target[0]}" compatible_from="{target[1]}"{extra}/>'.encode()

    def snapshot():
        asked.append("space")
        if isinstance(free, BaseException):
            raise free
        return {"source": "s", "pg_bytes": 1, "pg_free": free}

    monkeypatch.setattr(datastore_mode, "database_authoritative", lambda: True)
    monkeypatch.setattr(migrate, "read_schema_state", lambda conn=None: current)
    monkeypatch.setattr(updates, "_target_schema_requirement", lambda v: target)
    monkeypatch.setattr(updates, "_target_schema_xml", lambda v: xml)
    monkeypatch.setattr(capacity, "snapshot", snapshot)
    return asked


@pytest.mark.parametrize("attribute, need", [(None, 256), ("900", 900), ("1048576", 1048576), ("abc", 256),
                                             ("0", 256), ("-5", 256), ("1048577", 256), ("9" * 40, 256)])
def test_the_database_needs_the_room_the_release_declares(monkeypatch, attribute, need):
    _database(monkeypatch, free=(need << 20) - 1, attribute=attribute)
    with pytest.raises(update_preflight.Unready, match=f"{need - 1} MB free .* {need} MB needed.*nothing was changed"):
        update_preflight.database_space("1.1.0")
    _database(monkeypatch, free=need << 20, attribute=attribute)
    update_preflight.database_space("1.1.0")


@pytest.mark.parametrize("free", [None, OSError("cluster folder"), KeyError("database")])
def test_unknown_database_space_is_one_line_and_no_refusal(monkeypatch, capsys, free):
    _database(monkeypatch, free=free)
    update_preflight.database_space("1.1.0")
    out = capsys.readouterr().out
    assert out.count("\n") == 1 and "not checked" in out


@pytest.mark.parametrize("current, target", [((5, 4), (5, 4)), ((6, 4), (5, 4)), (None, (6, 4))])
def test_the_database_is_not_asked_without_a_migration(monkeypatch, capsys, current, target):
    asked = _database(monkeypatch, free=0, current=current, target=target)
    update_preflight.database_space("1.1.0")
    assert asked == [] and capsys.readouterr().out == ""


def test_too_little_database_room_refuses_the_update_before_anything(env, srv, systemd, capsys, monkeypatch):
    srv.add("1.0.0")
    srv.add("1.1.0")
    cfg = _cfg(env)
    updates._write_state(failed="0.9.0")
    _database(monkeypatch, free=1 << 20)
    run = Runner()
    assert updates.update(cfg, fetcher=srv.fetcher(), run=run) == 1
    assert run.cmds == [] and updates._read_state()["failed"] == "0.9.0"
    assert "database migration" in capsys.readouterr().err


# `parse_schema_xml` as released in 0.8.2 (tag v0.8.2, enterprise/store/migrate.py): the updater that reads a newer
# release's schema.xml on such a Hub
PARSE_0_8_2 = '''def parse_schema_xml(data: bytes | str) -> tuple[int, int]:
    """Parse `<schema version="N" compatible_from="M"/>` using defusedxml; return (version, compatible_from)."""
    raw = data.encode("utf-8") if isinstance(data, str) else data
    try:
        root = DET.fromstring(raw)
    except Exception as exc:
        raise ValueError(f"invalid schema.xml: {exc}") from None
    if root.tag != "schema":
        raise ValueError(f"invalid schema.xml root element {root.tag!r}; expected 'schema'")
    ver_s = root.attrib.get("version", "")
    compat_s = root.attrib.get("compatible_from", "")
    if not _POS_INT_RE.fullmatch(ver_s) or not _POS_INT_RE.fullmatch(compat_s):
        raise ValueError(f"invalid schema.xml version={ver_s!r} compatible_from={compat_s!r}")
    version = int(ver_s)
    compatible_from = int(compat_s)
    if compatible_from > version:
        raise ValueError(f"schema.xml compatible_from ({compatible_from}) exceeds version ({version})")
    return version, compatible_from
'''


def test_the_parser_of_0_8_2_reads_a_schema_with_the_new_attribute():
    scope = {"DET": migrate.DET, "_POS_INT_RE": re.compile(r"^[1-9][0-9]{0,8}$")}
    exec(compile(PARSE_0_8_2, "v0.8.2", "exec"), scope)  # noqa: S102 - the released text above
    data = b'<schema version="90" compatible_from="4" working_space_mb="900"/>'
    assert scope["parse_schema_xml"](data) == (90, 4)
    assert migrate.parse_working_space_mb(data) == 900
    root = Path(__file__).resolve().parents[2]
    if shutil.which("git") and (root / ".git").exists():       # a checkout: the text above is the tag's
        shown = subprocess.run(["git", "-C", str(root), "show",
                                "v0.8.2:server/spoolwarden/enterprise/store/migrate.py"],
                               capture_output=True, text=True, encoding="utf-8")
        if not shown.returncode:
            assert PARSE_0_8_2 in shown.stdout

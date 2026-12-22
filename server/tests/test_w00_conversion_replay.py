"""D562: root never replays a journal it was handed, and every wait for a unit ordered after the datastore check is
longer than that unit's limit, a timeout meaning "still starting"."""
from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import cli, hostlayout, inventory_migration as mig, safe_fs
from spoolwarden.enterprise.store import admin_ops
from spoolwarden.enterprise.store import conversion_freeze as freezer
from spoolwarden.enterprise.store import conversion_recovery as recovery
from spoolwarden.enterprise.store import conversion_replay as replay
from spoolwarden.import_adapters import core

ROOT = Path(__file__).resolve().parents[2]      # the repository
_NOBODY = 65534                                 # the service user of the root-only tests
posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX: users and descriptors")   # fake-root tests
needs_root = pytest.mark.skipif(not (os.name == "posix" and os.geteuid() == 0), reason="needs root")    # real users


def _source(root: Path) -> core.Source:
    folders = [root / name for name in ("etc", "state", "web", "inventory")]    # the source folders
    for folder in folders:
        folder.mkdir(parents=True)
    return core.Source(*folders)


def _name_super(journal: Path, target: Path) -> None:
    """Append a super-journal record (pager.c writeSuperJournal): page, name, length, checksum, magic."""
    name = os.fsencode(target)
    with open(journal, "ab") as out:
        out.write(b"\0" * (-out.tell() % 512))
        out.write((0x40000000 // 1024 + 1).to_bytes(4, "big") + name + len(name).to_bytes(4, "big")
                  + (sum(name) & 0xffffffff).to_bytes(4, "big") + bytes.fromhex("d9d505f920a163d7"))


def _planted(db: Path, victim: Path) -> None:
    """A database and its hot journal, copied in mid-transaction, the journal naming `victim`."""
    seed = db.with_name("seed.db")
    with closing(sqlite3.connect(seed, isolation_level=None)) as conn:
        conn.execute("PRAGMA page_size=1024")
        conn.execute("PRAGMA cache_size=2")
        conn.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, v TEXT)")
        conn.execute("BEGIN")
        conn.executemany("INSERT INTO t(v) VALUES(?)", [("q" * 60,)] * 600)
        conn.execute("COMMIT")
        conn.execute("BEGIN")
        conn.execute("UPDATE t SET v = v || 'x'")
        for suffix in ("", "-journal"):
            shutil.copyfile(f"{seed}{suffix}", f"{db}{suffix}")
    seed.unlink()
    _name_super(Path(f"{db}-journal"), victim)


def _give(live: core.Source) -> None:
    for folder in (live.etc, live.state, live.web, live.inventory):
        for path in (folder, *folder.iterdir()):
            os.chown(path, _NOBODY, _NOBODY)


@pytest.fixture
def victim() -> Iterator[Path]:
    """A root-owned file in a folder the service user can read but not write."""
    folder = Path(tempfile.mkdtemp(dir="/var/tmp"))
    folder.chmod(0o755)
    target = folder / "outside.txt"
    target.write_text("precious\n")
    target.chmod(0o644)
    yield target
    shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture
def child_python() -> None:
    try:
        subprocess.run([sys.executable, "-I", "-c", "import sqlite3"], user=_NOBODY, group=_NOBODY, extra_groups=[],
                       cwd="/", check=True, capture_output=True,
                       env={"LD_LIBRARY_PATH": os.path.join(sys.base_prefix, "lib")})
    except (OSError, subprocess.SubprocessError):
        pytest.skip("this Python cannot be run by the unprivileged user")


@needs_root
def test_the_planted_journal_does_delete_when_root_replays_it(tmp_path: Path, victim: Path) -> None:
    """The control for the three tests below."""
    db = tmp_path / "j.db"
    _planted(db, victim)
    recovery._readable(db, True)
    assert not victim.exists()


@needs_root
def test_the_check_leaves_a_file_a_journal_names(tmp_path: Path, victim: Path, child_python) -> None:
    live = _source(tmp_path / "live")
    _planted(live.state / "j.db", victim)
    _give(live)
    (tmp_path / "run").mkdir(mode=0o700)
    try:
        recovery._source_readable(tmp_path / "run", live, live.state / "j.db", True)
    except (OSError, sqlite3.Error):
        pass                    # the child may not delete it: the file was not checked
    assert victim.read_text() == "precious\n"


@needs_root
def test_the_freeze_leaves_a_file_a_journal_names(tmp_path: Path, victim: Path, child_python) -> None:
    live = _source(tmp_path / "live")
    _planted(live.state / "j.db", victim)
    _give(live)
    (tmp_path / "run").mkdir(mode=0o700)
    try:
        freezer._checkpoint(live, live.state / "j.db", tmp_path / "run")
    except safe_fs.Refused as exc:
        assert "j.db" in str(exc)
    assert victim.read_text() == "precious\n"


@needs_root
def test_abandon_leaves_a_file_a_journal_names(tmp_path: Path, victim: Path, child_python) -> None:
    live = _source(tmp_path / "live")
    _planted(live.state / "j.db", victim)
    _give(live)
    run = tmp_path / "run"
    run.mkdir(mode=0o700)
    root = ET.Element("snapshot", version="1")
    ET.SubElement(root, "entry", name="state/j.db", source=str(live.state / "j.db"), kind="database")
    ET.ElementTree(root).write(run / freezer.MANIFEST)
    unchecked: list[str] = []       # what abandon leaves as it is
    recovery._lost(run, ["state/j.db"], live, unchecked)
    assert victim.read_text() == "precious\n"


@needs_root
def test_the_child_has_no_root_rights(tmp_path: Path, monkeypatch, child_python) -> None:
    live = _source(tmp_path / "live")
    (live.state / "j.db").write_bytes(b"")
    (live.state / "j.db-wal").write_bytes(b"x")
    _give(live)
    monkeypatch.setattr(replay, "_CHILD", f"""
import json, os
ids = os.getresuid() + os.getresgid()
extra = [fd for fd in range(3, 256) if os.path.exists(f"/proc/self/fd/{{fd}}")]
print(json.dumps({{"ok": set(ids) == {{{_NOBODY}}} and os.getgroups() == [] and not extra}}))
""")
    (tmp_path / "run").mkdir(mode=0o700)
    assert recovery._source_readable(tmp_path / "run", live, live.state / "j.db", True) is True


@needs_root
def test_a_root_folder_others_can_write_is_refused_by_name(tmp_path: Path) -> None:
    live = _source(tmp_path / "live")
    for suffix in ("", "-wal"):
        (live.state / f"j.db{suffix}").write_bytes(b"x")
    live.state.chmod(0o777)
    with pytest.raises(safe_fs.Refused, match="j.db"):
        recovery._source_readable(tmp_path, live, live.state / "j.db", True)


@posix_only
@pytest.mark.parametrize("call", ["check", "freeze"])
def test_as_root_sqlite_runs_only_in_the_owners_child(tmp_path: Path, monkeypatch, call: str) -> None:
    """Without root: root is faked, so the hand-over is to the test's own user and the child is recorded, not run."""
    if os.getuid() == 0:
        pytest.skip("covered by the root tests")
    live = _source(tmp_path / "live")
    for suffix in ("", "-journal"):
        (live.state / f"j.db{suffix}").write_bytes(b"x")
    (tmp_path / "run").mkdir()
    seen: list[dict] = []       # the arguments of each child
    monkeypatch.setattr(safe_fs, "really_root", lambda: True)
    monkeypatch.setattr(replay.subprocess, "run", lambda cmd, **kw: seen.append(kw)
                        or SimpleNamespace(returncode=1, stdout=""))
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("this process opened the database"))
    with pytest.raises(safe_fs.Refused, match="j.db"):
        if call == "check":
            recovery._source_readable(tmp_path / "run", live, live.state / "j.db", True)
        else:
            freezer._checkpoint(live, live.state / "j.db", tmp_path / "run")
    assert [(k["user"], k["extra_groups"]) for k in seen] == [(os.getuid(), [])]
    assert seen[0]["group"] != 0 and "pass_fds" not in seen[0]
    assert not list((tmp_path / "run").iterdir())


def _limit() -> int:
    text = (ROOT / "install" / "systemd" / hostlayout.DATASTORE_CHECK_UNIT).read_text(encoding="utf-8")
    return int(next(ln.split("=")[1] for ln in text.splitlines() if ln.startswith("TimeoutStartSec=")))


def _timing_out(waits: list[float]):
    """A subprocess.run that records the wait and lets it run out."""
    def run(command, **kwargs):
        waits.append(kwargs["timeout"])
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])
    return run


def test_the_freeze_outwaits_the_check_and_says_still_starting(monkeypatch, capsys) -> None:
    waits: list[float] = []     # the timeout of each call
    monkeypatch.setattr(freezer.subprocess, "run", _timing_out(waits))
    freezer._systemctl(["systemctl", "start", "a.service"])
    assert waits[0] > _limit() and "a.service is still starting" in capsys.readouterr().out


def test_the_upgrade_outwaits_the_check_and_starts_every_unit() -> None:
    waits: list[float] = []     # the timeout of each call
    said: list[str] = []        # the lines to the owner
    admin_ops._start_hub_units(["filament-kit.service", "filament-kit-web.service"], _timing_out(waits), said.append)
    assert len(waits) == 2 and min(waits) > _limit()
    assert sum("is still starting" in line for line in said) == 2


def test_a_restart_after_a_setting_outwaits_the_check(monkeypatch, capsys) -> None:
    waits: list[float] = []     # the timeout of each call
    monkeypatch.setattr(cli.context, "_no_systemd", lambda: False)
    monkeypatch.setattr(cli.context.subprocess, "run", _timing_out(waits))
    assert cli.context._restart_service() is True
    said = capsys.readouterr()      # a note, not an error
    assert waits[0] > _limit() and "still starting" in said.out + said.err and "could not" not in said.out + said.err


@pytest.mark.parametrize("args", [("start", "a.service"), ("restart", "a.service"), ("enable", "--now", "a.service")])
def test_a_migration_start_outwaits_the_check(monkeypatch, args: tuple) -> None:
    waits: list[float] = []     # the timeout of each call
    monkeypatch.setattr(mig.subprocess, "run", _timing_out(waits))
    with pytest.raises(mig.StillStarting, match="a.service is still starting"):
        mig._systemctl(*args)
    assert waits[0] > _limit()


def test_a_slow_native_start_is_not_reverted(monkeypatch, capsys) -> None:
    calls: list[tuple] = []     # the systemctl calls

    def systemctl(*args: str) -> str:
        calls.append(args)
        if args[0] in ("enable", "start"):
            raise mig.StillStarting(hostlayout.still_starting(args[-1]))
        return ""

    def not_yet() -> None:
        raise mig.MigrationError("no answer")

    monkeypatch.setattr(mig, "_systemctl", systemctl)
    monkeypatch.setattr(mig, "_wait_native", not_yet)
    monkeypatch.setattr(mig, "_revert", lambda *a, **kw: pytest.fail("reverted"))
    mig.finish({}, ["filament-kit.service"], None, lambda text: None)
    assert [c[0] for c in calls] == ["enable", "start"]
    assert "still starting" in capsys.readouterr().out


def test_a_slow_start_of_the_hub_units_is_not_a_failure(monkeypatch, capsys) -> None:
    def systemctl(*args: str) -> str:
        if args[0] == "start":
            raise mig.StillStarting(hostlayout.still_starting(args[-1]))
        return ""

    monkeypatch.setattr(mig, "_systemctl", systemctl)
    monkeypatch.setattr(mig, "_wait_native", lambda: None)
    mig.finish({}, ["filament-kit.service"], None, lambda text: None)
    mig._revert({}, ["filament-kit.service"], saved=False, moved=[], stopped=True, source_stopped=False,
                reenable_source=False)
    assert capsys.readouterr().out.count("still starting") == 2

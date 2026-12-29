"""A reset during a switch-on: dpkg is finished before apt, a finished switch loses its mark, status says the switch."""
import errno
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
from test_setup_page import env  # noqa: F401

from spoolwarden import acl, config, datastore_mode as dm, status, web_access
from spoolwarden.apply import dpkg, executor, systemd_units

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the Windows Hub has no dpkg and no switch")  # Linux only


@pytest.fixture(autouse=True)
def no_mark():
    """The record's folder may be shared with a test before this one."""
    dm.clear_switch_on()
    yield
    dm.clear_switch_on()


def _cut(root):
    """A root whose package install was cut: dpkg's journal holds an entry."""
    journal = root / "var/lib/dpkg/updates"    # where dpkg keeps what it has not finished
    journal.mkdir(parents=True)
    (journal / "0000").write_text("Package: x\n", encoding="ascii")
    return journal


def _apply(tmp_path, monkeypatch, fail=False):
    """Run one apt action; the commands it ran."""
    ran: list[list[str]] = []    # every command, in order

    def run(cmd):
        ran.append(cmd)
        if fail and cmd == dpkg.CONFIGURE:
            raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(systemd_units, "_no_systemd", lambda: False)
    monkeypatch.setattr(executor, "_write_out_system", lambda ex: None)
    executor.execute([executor.Action("apt", "nginx")], run=run, resources=tmp_path, root=tmp_path / "root")
    return ran


def test_an_interrupted_dpkg_is_finished_before_apt(tmp_path, monkeypatch):
    _cut(tmp_path / "root")
    ran = _apply(tmp_path, monkeypatch)
    assert ran[0] == dpkg.CONFIGURE and "--force-confold" in ran[0]
    assert ran[1][0] == "apt-get" and ran.count(dpkg.CONFIGURE) == 1


def test_a_whole_dpkg_is_left_alone(tmp_path, monkeypatch):
    assert [c[0] for c in _apply(tmp_path, monkeypatch)] == ["apt-get"]


def test_a_dpkg_that_cannot_finish_is_told_as_that(tmp_path, monkeypatch, capsys):
    _cut(tmp_path / "root")
    with pytest.raises(executor.ApplyError, match="dpkg --configure -a"):
        _apply(tmp_path, monkeypatch, fail=True)
    said = capsys.readouterr().out
    assert "sudo dpkg --configure -a" in said and "network" not in said


def test_a_program_that_holds_the_lock_is_named_and_left(tmp_path, monkeypatch):
    root = tmp_path / "root"
    _cut(root)
    lock = root / "var/lib/dpkg/lock-frontend"    # held by another program
    lock.write_bytes(b"")
    code = "import fcntl,sys; f=open(sys.argv[1],'r+'); fcntl.lockf(f,fcntl.LOCK_EX); print(1,flush=True); sys.stdin.read()"
    other = subprocess.Popen([sys.executable, "-c", code, str(lock)], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        other.stdout.readline()
        monkeypatch.setattr(dpkg, "WAIT_S", 0)
        with pytest.raises(executor.ApplyError, match=rf"\(process {other.pid}\) still holds"):
            _apply(tmp_path, monkeypatch)
        assert other.poll() is None
        monkeypatch.setattr(dpkg, "WAIT_S", 30)
        ends = SimpleNamespace(monotonic=time.monotonic, sleep=lambda s: (other.stdin.close(), other.wait(10)))
        monkeypatch.setattr(dpkg, "time", ends)    # the other program ends while it is waited for
        assert _apply(tmp_path, monkeypatch)[0] == dpkg.CONFIGURE
    finally:
        other.kill()
        other.wait(10)


def _dropin(tmp_path, monkeypatch, content):
    for name in ("ENTERPRISE_DB_DROPIN", "ENTERPRISE_DB_REMOTE_DROPIN"):
        monkeypatch.setattr(systemd_units, name, str(tmp_path / name) + "-{unit}")
    for unit in systemd_units.ENTERPRISE_DB_UNITS:
        path = systemd_units._under(executor.Path("/"), systemd_units.ENTERPRISE_DB_DROPIN.format(unit=unit))
        path.write_text(content, encoding="ascii")
    return path


def _cut_mark():
    dm.record_path().with_name(dm.SWITCH_ON_MARK).write_text("an-earlier-boot running", encoding="ascii")


def _mark_there() -> bool:
    return dm.record_path().with_name(dm.SWITCH_ON_MARK).exists()


@pytest.mark.datastore_legacy_split
@pytest.mark.parametrize("content, gone", [("[Service]\n", True), ("", False), (None, False)])
def test_a_finished_switch_loses_its_mark(env, tmp_path, monkeypatch, content, gone):  # noqa: F811
    _dropin(tmp_path, monkeypatch, content or "")
    if content is None:
        monkeypatch.setattr(systemd_units, "ENTERPRISE_DB_DROPIN", str(tmp_path / "none-{unit}"))
    _cut_mark()
    assert dm.settle_switch_on() is gone
    assert _mark_there() is not gone


@pytest.mark.datastore_legacy_split
def test_a_switch_cut_while_the_dropins_were_written_keeps_its_mark(env, tmp_path, monkeypatch):  # noqa: F811
    _dropin(tmp_path, monkeypatch, "[Service]\n").unlink()    # the last unit's was not written yet
    _cut_mark()
    assert not dm.settle_switch_on() and _mark_there()


def test_a_switch_whose_record_has_not_followed_keeps_its_mark(env, tmp_path, monkeypatch):  # noqa: F811
    _dropin(tmp_path, monkeypatch, "[Service]\n")
    _cut_mark()
    assert not dm.settle_switch_on() and _mark_there()


@pytest.mark.datastore_legacy_split
def test_a_running_switch_keeps_its_mark_and_status_says_it(env, tmp_path, monkeypatch):  # noqa: F811
    _dropin(tmp_path, monkeypatch, "[Service]\n")
    assert dm.claim_switch_on(True)
    try:
        assert not dm.settle_switch_on() and _mark_there()
        rows = [*status.enterprise_db_rows({"modules": {"enterprise": True}}), status._unread_row("SIEM forwarding", "hub.siem-forwarding", "Hub")]
        assert [r.text for r in rows] == [dm.REASONS["enterprise_starting"]] * 2
        assert not any("database service" in r.fix for r in rows)
    finally:
        dm.end_switch_on(True)


@pytest.mark.datastore_legacy_split
@pytest.mark.parametrize("answer, gone", [(dm.DB_NO_ROW, True), (dm.DB_NO_ANSWER, False)])
def test_the_boot_check_ends_a_finished_switch(env, tmp_path, monkeypatch, answer, gone):  # noqa: F811
    _dropin(tmp_path, monkeypatch, "[Service]\n")
    _cut_mark()
    state = dm.read_mode()
    monkeypatch.setattr(dm, "establish", lambda **kw: dm.Outcome(state, message="checked"))
    _, line = dm.check_start(probe=lambda path: (answer, ""))
    assert _mark_there() is not gone, line


WEB = "nobody"    # an account that is not the tests' own, in the web user's place


def _lost_right(tmp_path, monkeypatch):
    """A finished switch whose database settings the web user cannot read; its (name, uid, gid)."""
    pwd = pytest.importorskip("pwd")
    monkeypatch.setattr(config, "WEB_USER", WEB)
    _dropin(tmp_path, monkeypatch, "[Service]\n")
    folder = config.paths().etc / "enterprise"
    folder.mkdir(exist_ok=True)
    (folder / "database.xml").write_text("<database/>", encoding="ascii")
    (folder / "database.xml").chmod(0o640)
    folder.chmod(0o750)
    _cut_mark()
    web = pwd.getpwnam(WEB)
    return web.pw_name, web.pw_uid, web.pw_gid


@pytest.mark.datastore_legacy_split
def test_the_start_gives_the_web_user_its_right_back(env, tmp_path, monkeypatch):  # noqa: F811
    web = _lost_right(tmp_path, monkeypatch)
    state = dm.read_mode()
    monkeypatch.setattr(dm, "establish", lambda **kw: dm.Outcome(state, message="checked"))
    assert not web_access.reads_database(*web)
    _, line = dm.check_start(probe=lambda path: (dm.DB_NO_ROW, ""))
    assert web_access.reads_database(*web) and not _mark_there(), line


@pytest.mark.datastore_legacy_split
def test_a_right_that_cannot_be_written_keeps_the_mark(env, tmp_path, monkeypatch):  # noqa: F811
    _lost_right(tmp_path, monkeypatch)

    def read_only(*a, **kw):
        raise OSError(errno.EROFS, "Read-only file system")    # what a unit's read-only mount answers

    monkeypatch.setattr(os, "setxattr", read_only)
    assert not dm.settle_switch_on() and _mark_there()


@pytest.mark.datastore_legacy_split
def test_a_right_the_mode_shuts_out_keeps_the_mark(env, tmp_path, monkeypatch):  # noqa: F811
    web = _lost_right(tmp_path, monkeypatch)
    folder = config.paths().etc / "enterprise"
    acl.grant(folder, {web[1]: acl.X})
    folder.chmod(0o700)    # the mask now shuts the web user out, and no grant widens it
    assert not dm.settle_switch_on() and _mark_there()

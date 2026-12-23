"""A root process has the webhook queue written by a child with the database owner's rights; the rows are the same."""
from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace

import pytest

from spoolwarden import event_sink, webhooks

EVENT = {"id": 7, "at": "2026-01-02T03:04:05Z", "kind": "backup.finished", "data": {}, "subject": {"type": "hub"},
         "actor": {"type": "cli"}}  # a public event


@pytest.fixture
def queue(tmp_path, monkeypatch):
    """A queue with one rule that wants the event and one that does not."""
    for name in ("etc", "state"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setattr(webhooks, "_public_event", lambda event: True)
    with closing(webhooks._db()) as db, db:
        for ident, kind in (("r1", "backup.finished"), ("r2", "backup.failed")):
            db.execute("INSERT INTO rules VALUES (?,1,'','',?,1,'',0,NULL)", (ident, f'["{kind}"]'))


def _rows():
    with closing(sqlite3.connect(webhooks._path())) as db:
        return db.execute("SELECT id, rule, version, event_id, kind, stamp, fingerprint, state, attempts "
                          "FROM deliveries").fetchall()


@pytest.mark.skipif(os.name != "posix" or os.getuid() == 0, reason="Linux, not root: the child is this user")
def test_the_child_writes_the_rows_the_hub_writes(queue, monkeypatch):
    webhooks.enqueue(EVENT)
    direct = _rows()
    assert [row[1] for row in direct] == ["r1"]
    with closing(sqlite3.connect(webhooks._path())) as db, db:
        db.execute("DELETE FROM deliveries")
    webhooks._enqueue_as_owner(EVENT, webhooks._signature_facts(EVENT))
    assert _rows() == direct


def test_a_root_process_does_not_open_the_queue_itself(queue, monkeypatch):
    handed = []  # events handed to the child
    monkeypatch.setattr(webhooks.safe_fs, "really_root", lambda: True)
    monkeypatch.setattr(webhooks, "_enqueue_as_owner", lambda event, fp: handed.append(event["id"]))
    monkeypatch.setattr(webhooks, "_db", lambda: pytest.fail("opened in this process"))
    webhooks.enqueue(EVENT)
    assert handed == [7]


SERVICE = 1234  # the uid and gid that stand for the Hub's service account
OTHER = 4321  # the uid and gid of neither root nor the service account
USER = webhooks.hostlayout.HUB_USER  # the service account's name

_watched: list | None = None  # the queue files this process opened, while a test watches
_hooked = False  # True once the audit hook is in place (it cannot be removed)


def _watch(monkeypatch):
    """Collect every open of a queue file (SQLite's included) that this process itself makes."""
    global _hooked
    if not _hooked:
        def hook(name, args):
            if _watched is not None and name in ("open", "sqlite3.connect") and not isinstance(args[0], int):
                if os.path.basename(os.fsdecode(args[0])).startswith(("queue.sqlite3", "webhook-delivery.sqlite3")):
                    _watched.append(args[0])

        sys.addaudithook(hook)
        _hooked = True
    opened = []  # what was opened from here on
    monkeypatch.setattr(sys.modules[__name__], "_watched", opened)
    return opened


def _command(path, *sides):
    """The correcting command the log must name."""
    files = " ".join(shlex.quote(str(p)) for p in (path.parent, path, *sides))  # folder, queue, side files
    return f"sudo chown -h {USER}:{USER} {files} && sudo -u {USER} chmod u+rwX {files}"


def test_the_watch_sees_this_process_open_the_queue(queue, monkeypatch):
    opened = _watch(monkeypatch)
    with closing(webhooks._db()):
        pass
    assert opened


def _service(monkeypatch, uid=SERVICE, gid=SERVICE):
    """Make the Hub's service account `uid` and `gid`, whether or not this machine has one."""
    import pwd

    monkeypatch.setattr(pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=uid, pw_gid=gid))


def _made_up_owner(monkeypatch, owner, group):
    """Let the queue's own name answer with this owner and group."""
    real = Path.stat  # the real look

    def stat(self, *args, **kwargs):
        if self == webhooks._path() and kwargs.get("follow_symlinks") is False:
            return SimpleNamespace(st_uid=owner, st_gid=group)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)


@pytest.mark.skipif(os.name != "posix", reason="POSIX accounts")
@pytest.mark.parametrize("owner,group", [(SERVICE, SERVICE), (SERVICE, 0), (SERVICE, OTHER), (OTHER, 0),
                                         (OTHER, SERVICE), (0, 0), (0, OTHER)])
def test_the_child_gets_the_service_accounts_rights_and_no_others(queue, monkeypatch, owner, group):
    _service(monkeypatch)
    monkeypatch.setattr(webhooks.safe_fs, "really_root", lambda: True)
    _made_up_owner(monkeypatch, owner, group)
    calls = []  # what `subprocess.run` was asked for
    monkeypatch.setattr(webhooks.subprocess, "run", lambda args, **kwargs: calls.append(kwargs))
    webhooks.enqueue(EVENT)
    [kw] = calls
    assert (kw["user"], kw["group"], kw["extra_groups"]) == (SERVICE, SERVICE, [])
    assert set(kw["env"]) == {"LD_LIBRARY_PATH"} and kw["start_new_session"] is True
    assert kw["timeout"] == webhooks._ENQUEUE_TIMEOUT_S and 0 < kw["timeout"] <= 60 and kw["check"] is True


@pytest.mark.skipif(os.name != "posix", reason="POSIX accounts")
@pytest.mark.parametrize("failure,reason", [
    (subprocess.CalledProcessError(1, ["x"], stderr="Traceback\nsqlite3.OperationalError: database is locked\n"),
     "sqlite3.OperationalError: database is locked"),
    (subprocess.CalledProcessError(3, ["x"], stderr=""), "the queue writer ended with status 3"),
    (subprocess.TimeoutExpired(["x"], 30), "the queue writer did not finish within 30 s"),
    (PermissionError("Operation not permitted"), "Operation not permitted")])
def test_a_child_that_fails_gives_its_reason_and_the_command(queue, monkeypatch, failure, reason):
    _service(monkeypatch)  # not the queue's owner: it lacks rights on it
    monkeypatch.setattr(webhooks, "_as_owner", lambda: {})

    def run(*args, **kwargs):
        raise failure

    monkeypatch.setattr(webhooks.subprocess, "run", run)
    opened = _watch(monkeypatch)
    with pytest.raises(RuntimeError) as err:
        webhooks._enqueue_as_owner(EVENT, "fp")
    assert opened == []
    assert str(err.value).startswith(f"{reason}. The event was not queued")
    assert str(err.value).endswith(_command(webhooks._path())) and _rows() == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX accounts")
@pytest.mark.parametrize("account,reason", [(None, f"there is no account {USER}"),
                                            (0, f"the account {USER} has root's rights")])
def test_without_a_usable_service_account_the_queue_is_not_opened(queue, monkeypatch, account, reason):
    import pwd

    def getpwnam(name):
        if account is None:
            raise KeyError(name)
        return SimpleNamespace(pw_uid=account, pw_gid=account)

    monkeypatch.setattr(pwd, "getpwnam", getpwnam)
    monkeypatch.setattr(webhooks.safe_fs, "really_root", lambda: True)
    monkeypatch.setattr(webhooks.subprocess, "run", lambda *args, **kwargs: pytest.fail("a child was started"))
    opened = _watch(monkeypatch)
    with pytest.raises(RuntimeError) as err:
        webhooks.enqueue(EVENT)
    assert opened == [] and str(err.value).startswith(reason) and "sudo" not in str(err.value)
    assert str(err.value).endswith("Run the installer again.") is (account is None)


@pytest.mark.skipif(os.name != "posix", reason="POSIX accounts")
def test_the_logged_reason_is_one_printable_line_of_limited_length(queue, monkeypatch):
    _service(monkeypatch)
    monkeypatch.setattr(webhooks, "_as_owner", lambda: {})
    for failure in (subprocess.CalledProcessError(1, ["x"], stderr="Trace\nbad \x1b[31m\x00\tvalue " + "v" * 999),
                    OSError("bad\r\n\x1b[31m\x00 value " + "v" * 999)):
        def run(*args, **kwargs):
            raise failure

        monkeypatch.setattr(webhooks.subprocess, "run", run)
        with pytest.raises(RuntimeError) as err:
            webhooks._enqueue_as_owner(EVENT, "fp")
        reason = str(err.value).split(". The event was not queued")[0]  # what the child or the system said
        assert reason.isprintable() and len(reason) == webhooks._REASON_LIMIT and reason.startswith("bad ")


@pytest.mark.skipif(os.name != "posix" or os.getuid() == 0, reason="Linux, not root: the child is this user")
@pytest.mark.parametrize("fault", ["locked", "no-database", "no-table", "queue-link", "folder-link"])
def test_a_fault_that_is_not_of_the_rights_prints_no_command(queue, monkeypatch, tmp_path, fault):
    path = webhooks._path()
    # for a link, an account that lacks rights on what is there; else one that has them all
    _service(monkeypatch, *((SERVICE, SERVICE) if fault.endswith("link") else (os.getuid(), os.getgid())))
    monkeypatch.setattr(webhooks, "_as_owner", lambda: {})
    holder = sqlite3.connect(path)  # holds the lock for "locked"
    if fault == "locked":
        holder.execute("BEGIN EXCLUSIVE")
    elif fault == "no-table":
        holder.execute("DROP TABLE deliveries")
        holder.commit()
    elif fault == "queue-link":
        (tmp_path / "wrong").write_bytes(b"x" * 200)
        path.unlink()
        path.symlink_to(tmp_path / "wrong")
    else:
        path.write_bytes(b"x" * 200)
        if fault == "folder-link":
            path.parent.rename(tmp_path / "moved")
            path.parent.symlink_to(tmp_path / "moved")
    try:
        with pytest.raises(RuntimeError) as err:
            webhooks._enqueue_as_owner(EVENT, "fp")
    finally:
        holder.close()
    assert str(err.value).endswith("The event was not queued for delivery.") and "sqlite3." in str(err.value)


@pytest.mark.skipif(os.name != "posix" or os.getuid() == 0, reason="Linux, not root: file modes")
@pytest.mark.parametrize("end", ["", "-journal", "-wal", "-shm", "folder"])
def test_a_rights_fault_prints_the_command_with_the_side_files(queue, monkeypatch, end):
    path = webhooks._path()
    _service(monkeypatch, os.getuid(), os.getgid())
    assert webhooks._repair_command(path) == ""
    sides = [path.with_name(path.name + end)] if end.startswith("-") else []  # the side file that is there
    for side in sides:
        side.touch()
    wrong = path.parent if end == "folder" else path.with_name(path.name + end)
    mode = wrong.stat().st_mode  # put back afterwards
    wrong.chmod(0o500 if end == "folder" else 0o400)
    try:
        assert webhooks._repair_command(path) == _command(path, *sides)
    finally:
        wrong.chmod(mode)


def test_a_lost_event_is_logged_with_its_reason(monkeypatch, caplog):
    def fail(event):
        raise RuntimeError("the queue writer ended with status 3")

    monkeypatch.setattr(webhooks, "enqueue", fail)
    monkeypatch.setattr(event_sink, "_should_audit", lambda kind: True)
    sink = SimpleNamespace(write=lambda *args, **kwargs: dict(EVENT))  # stands for the event journal
    event_sink._write("backup.finished", None, None, {}, {}, to=sink)
    assert "backup.finished: the queue writer ended with status 3" in caplog.text


def _may(st_uid, st_gid, mode, gid, need):
    """True when the service account, with group `gid` and no others, has the rights `need` on such a file."""
    shift = 6 if st_uid == SERVICE else 3 if st_gid == gid else 0  # which three bits of the mode count
    return (mode >> shift) & need == need


@pytest.mark.skipif(getattr(os, "getuid", lambda: -1)() != 0, reason="needs root")
@pytest.mark.parametrize("folder", [(SERVICE, SERVICE, 0o700), (0, 0, 0o755), (0, 0, 0o700), (0, SERVICE, 0o770)],
                         ids=["own", "root-755", "root-700", "group-770"])
@pytest.mark.parametrize("mode", [0o600, 0o660, 0o666, 0o400])
@pytest.mark.parametrize("group", [0, SERVICE, OTHER])
@pytest.mark.parametrize("owner", [0, SERVICE, OTHER])
def test_as_root_the_queue_is_never_opened_here_and_the_row_is_there_or_named(monkeypatch, caplog, owner, group, mode,
                                                                              folder):
    _service(monkeypatch)
    monkeypatch.setattr(webhooks.sys, "executable", "/usr/bin/python3")
    monkeypatch.setattr(webhooks, "_public_event", lambda event: True)
    monkeypatch.setattr(event_sink, "_should_audit", lambda kind: True)
    top = Path(tempfile.mkdtemp(dir="/var/tmp"))
    try:
        for name in ("etc", "state"):
            (top / name).mkdir()
            monkeypatch.setenv(f"FK_{name.upper()}", str(top / name))
            monkeypatch.setenv(f"SPOOLWARDEN_{name.upper()}", str(top / name))
        top.chmod(0o755)
        path = top / "state" / "queue.sqlite3"
        monkeypatch.setattr(webhooks, "_path", lambda: path)
        with closing(sqlite3.connect(path)) as db, db:
            webhooks._schema(db)
            db.execute("INSERT INTO rules VALUES ('r1',1,'','',?,1,'',0,NULL)", ('["backup.finished"]',))
        os.chown(path, owner, group)
        path.chmod(mode)
        os.chown(top / "state", folder[0], folder[1])
        (top / "state").chmod(folder[2])
        expected = _may(owner, group, mode, SERVICE, 6) and _may(*folder, SERVICE, 3)
        sink = SimpleNamespace(write=lambda *args, **kwargs: dict(EVENT))  # stands for the event journal
        opened = _watch(monkeypatch)
        event_sink._write("backup.finished", None, None, {}, {}, to=sink)
        assert opened == []
        monkeypatch.setattr(sys.modules[__name__], "_watched", None)
        assert [row[1] for row in _rows()] == (["r1"] if expected else [])
        assert (path.stat().st_uid, path.stat().st_gid) == (owner, group)
        if expected:
            assert "Webhook queue unavailable" not in caplog.text
        else:
            assert "The event was not queued" in caplog.text and _command(path) in caplog.text
            assert "sqlite3." in caplog.text  # the reason
    finally:
        shutil.rmtree(top, ignore_errors=True)


@pytest.mark.skipif(getattr(os, "getuid", lambda: -1)() != 0, reason="needs root")
def test_as_root_the_queue_is_written_with_the_owners_rights(monkeypatch):
    # the test venv lies in a private home
    monkeypatch.setattr(webhooks.sys, "executable", "/usr/bin/python3")
    monkeypatch.setattr(webhooks, "_public_event", lambda event: True)
    _service(monkeypatch)
    top = Path(tempfile.mkdtemp(dir="/var/tmp"))
    try:
        top.chmod(0o755)
        path = top / "queue.sqlite3"
        monkeypatch.setattr(webhooks, "_path", lambda: path)
        with closing(sqlite3.connect(path)) as db, db:
            webhooks._schema(db)
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("INSERT INTO rules VALUES ('r1',1,'','',?,1,'',0,NULL)", ('["backup.finished"]',))
        for item in (top, path):
            os.chown(item, 1234, 1234)
        reader = sqlite3.connect(path)  # keeps the -wal file in place to look at
        try:
            reader.execute("SELECT count(*) FROM rules").fetchone()
            for item in top.iterdir():
                os.chown(item, 1234, 1234)
            webhooks.enqueue(EVENT)
            assert {item.stat().st_uid for item in top.iterdir()} == {1234}
            assert reader.execute("SELECT event_id FROM deliveries").fetchall() == [(7,)]
        finally:
            reader.close()
    finally:
        shutil.rmtree(top, ignore_errors=True)


def _root_queue(monkeypatch, top):
    """A queue of the service account under `top`, for the tests that run as root."""
    _service(monkeypatch)
    monkeypatch.setattr(webhooks.sys, "executable", "/usr/bin/python3")
    monkeypatch.setattr(webhooks, "_public_event", lambda event: True)
    monkeypatch.setattr(event_sink, "_should_audit", lambda kind: True)
    for name in ("etc", "state"):
        (top / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(top / name))
        monkeypatch.setenv(f"SPOOLWARDEN_{name.upper()}", str(top / name))
    top.chmod(0o755)
    path = top / "state" / "queue.sqlite3"
    monkeypatch.setattr(webhooks, "_path", lambda: path)
    with closing(sqlite3.connect(path)) as db, db:
        webhooks._schema(db)
        db.execute("INSERT INTO rules VALUES ('r1',1,'','',?,1,'',0,NULL)", ('["backup.finished"]',))
    for name in (path.parent, path):
        os.chown(name, SERVICE, SERVICE)
    return path


def _emit():
    sink = SimpleNamespace(write=lambda *args, **kwargs: dict(EVENT))  # stands for the event journal
    event_sink._write("backup.finished", None, None, {}, {}, to=sink)


def _run_printed(command, top):
    """Run the printed command as it stands; `sudo` is a stand-in and the account is given by number."""
    sudo = top / "bin" / "sudo"  # runs its arguments, with `-u` as the service account
    sudo.parent.mkdir()
    sudo.write_text('#!/bin/sh\nif [ "$1" = -u ]; then shift 2\n'
                    f'exec setpriv --reuid={SERVICE} --regid={SERVICE} --clear-groups "$@"; fi\nexec "$@"\n')
    for name in (sudo.parent, sudo):
        name.chmod(0o755)
    env = {**os.environ, "PATH": f"{sudo.parent}{os.pathsep}{os.environ['PATH']}"}
    subprocess.run(["sh", "-c", command.replace(f"{USER}:{USER}", f"{SERVICE}:{SERVICE}")], env=env, check=False)


@pytest.fixture
def top():
    """A folder the service account can enter (pytest's own is closed to it)."""
    made = Path(tempfile.mkdtemp(dir="/var/tmp"))
    yield made
    shutil.rmtree(made, ignore_errors=True)


@pytest.mark.skipif(getattr(os, "getuid", lambda: -1)() != 0, reason="needs root")
@pytest.mark.parametrize("state", ["all-root", "side-files"])
def test_the_printed_command_run_as_it_stands_leads_on(monkeypatch, caplog, top, state):
    path = _root_queue(monkeypatch, top)
    sides = []  # root's side files
    if state == "all-root":
        for name, mode in ((path, 0o400), (path.parent, 0o500)):
            os.chown(name, 0, 0)
            name.chmod(mode)
    else:
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
        sides = [path.with_name(path.name + end) for end in ("-wal", "-shm")]
        for side in sides:
            side.touch()
            side.chmod(0o600)
    _emit()
    command = _command(path, *sides)
    assert f"run: {command}" in caplog.text and _rows() == []
    for side in sides:  # the look at the rows may have removed them
        side.touch()
        side.chmod(0o600)
    _run_printed(command, top)
    caplog.clear()
    _emit()
    assert [row[1] for row in _rows()] == ["r1"] and "Webhook queue unavailable" not in caplog.text


@pytest.mark.skipif(getattr(os, "getuid", lambda: -1)() != 0, reason="needs root")
def test_the_printed_command_changes_no_mode_through_a_link_with_roots_rights(monkeypatch, top):
    path = _root_queue(monkeypatch, top)
    path.chmod(0o400)
    command = webhooks._repair_command(path)  # printed, then the queue is swapped for a link
    other = top / "other"  # a third account's file
    other.touch()
    os.chown(other, OTHER, OTHER)
    other.chmod(0o040)
    path.unlink()
    path.symlink_to(other)
    _run_printed(command, top)
    assert command and other.stat().st_mode & 0o777 == 0o040


@pytest.mark.skipif(getattr(os, "getuid", lambda: -1)() != 0, reason="needs root")
def test_a_folder_above_that_cannot_be_entered_prints_no_command(monkeypatch, caplog, top):
    _root_queue(monkeypatch, top)
    top.chmod(0o700)
    _emit()
    assert "The event was not queued" in caplog.text and "sudo" not in caplog.text

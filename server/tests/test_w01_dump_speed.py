"""F60, D656: the database dump is fast (zstd level 1, gzip level 6 with a client without zstd), a dump or a restore
load is ended only when it stands still, and a backup stores the dump without compressing it again.

The stand-ins for pg_dump and pg_restore are shell scripts around the real programs."""
from __future__ import annotations

import gzip
import hashlib
import io
import os
import signal
import subprocess
import sys
import tarfile
import threading
import time
import zipfile
import zlib
from pathlib import Path

import pytest

from test_backup import kit  # noqa: F401 - fixture
from test_enterprise_pg_backup_restore import _conninfo, _seed_local_user, _seed_policy
from spoolwarden import backup, backup_crypt, backup_io
from spoolwarden.enterprise.store import restore
from spoolwarden.enterprise.store.errors import StoreError
from spoolwarden.enterprise.store.restore import stall
from spoolwarden.enterprise.store.types import ChainHeadRecord, DumpManifest

pytestmark = pytest.mark.datastore_legacy_split  # the PostgreSQL tests read a LEGACY_SPLIT record
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="shell stand-ins and POSIX signals")  # not on Windows
_LIMIT = 2.0  # the set time without progress, in these tests
_MODULE = restore.pg_dump_restore  # the module that runs pg_dump and pg_restore
_REAL_FIND = _MODULE.find_pg_binary  # the real program finder


@pytest.fixture
def short_limit(monkeypatch):
    monkeypatch.setattr(stall, "LIMIT_S", _LIMIT)
    monkeypatch.setattr(stall, "_CANCEL_WAIT_S", 2.0)


@pytest.fixture
def seeded(pg_role_conn):
    conn = pg_role_conn("sw_owner")
    _seed_policy(conn, toggles_on=["multiuser_login", "local_accounts"])
    _seed_local_user(conn, user_id="usr_speed000000001", username="alice", role_id="administrator")
    conn.close()


@pytest.fixture
def backup_conn(pg_role_conn, seeded):
    return pg_role_conn("sw_backup")


@pytest.fixture
def admin(pg_role_conn):
    return pg_role_conn("postgres", autocommit=True)


def _stand_in(monkeypatch, tmp_path: Path, program: str, body: str, *, only: str = "") -> None:
    """Have the product run `body` (a shell script; `$real` is the real program) in place of `program`, for the calls
    whose arguments hold `only`."""
    def find(name, **kw):
        real = _REAL_FIND(name, **kw)
        if name != program:
            return real
        script = tmp_path / f"stand-in-{program}"
        script.write_text(
            f'#!/bin/sh\nreal="{real}"\ncase " $* " in *"{only}"*) ;; *) exec "$real" "$@";; esac\n{body}\n'
        )
        script.chmod(0o700)
        return script

    monkeypatch.setattr(_MODULE, "find_pg_binary", find)


def _listing(dump: Path) -> str:
    return subprocess.run([str(_REAL_FIND("pg_restore")), "--list", str(dump)], capture_output=True, text=True,
                          check=True).stdout


def _sessions(admin) -> list[int]:
    return [r[0] for r in admin.execute(
        "SELECT pid FROM pg_catalog.pg_stat_activity WHERE application_name LIKE 'sw-dump-%'").fetchall()]


def _wait_gone(admin) -> None:
    deadline = time.monotonic() + 20
    while _sessions(admin):
        assert time.monotonic() < deadline, "a server process of the dump is left"
        time.sleep(0.1)


def _nothing_kept(folder: Path) -> None:
    assert [p.name for p in folder.iterdir()] == []


def _ended(tmp_path: Path, backup_conn, match: str, *, within: float = 30.0) -> None:
    out = tmp_path / "out"
    out.mkdir()
    started = time.monotonic()
    with pytest.raises(StoreError, match=match):
        restore.dump_to_file(out / "x.dump", conn=backup_conn)
    assert time.monotonic() - started < within
    _nothing_kept(out)


# ---------------------------------------------------------------- the setting


def test_the_dump_is_zstd_and_restores(pg_cluster, pg_db, backup_conn, tmp_path):
    dump = tmp_path / "x.dump"
    restore.dump_to_file(dump, conn=backup_conn)
    assert "Compression: zstd" in _listing(dump)
    backup_conn.close()
    _restores(pg_cluster, pg_db, dump, tmp_path)


@posix_only
def test_a_client_without_zstd_dumps_as_before_and_no_dump_fails_first(
        pg_cluster, pg_db, backup_conn, tmp_path, monkeypatch):
    log = tmp_path / "calls"
    _stand_in(monkeypatch, tmp_path, "pg_dump", f'''echo "$*" >> "{log}"
case " $* " in *"compress=zstd"*) echo "pg_dump: error: this build does not support compression with ZSTD" >&2; exit 1;; esac
exec "$real" "$@"''')
    dump = tmp_path / "x.dump"
    restore.dump_to_file(dump, conn=backup_conn)
    assert "Compression: gzip" in _listing(dump)
    real_dumps = [line for line in log.read_text().splitlines() if "--snapshot=" in line]
    assert len(real_dumps) == 1 and "--compress=6" in real_dumps[0]
    monkeypatch.setattr(_MODULE, "find_pg_binary", _REAL_FIND)
    backup_conn.close()
    _restores(pg_cluster, pg_db, dump, tmp_path)


def _restores(pg_cluster, pg_db, dump: Path, tmp_path: Path) -> None:
    time.sleep(0.5)      # the closed connection's server process leaves sw_backup's count
    target = _conninfo(pg_cluster, pg_db, "sw_owner")
    done = restore.run(dump, target_conninfo=target, live_conninfo=target, marker_path=tmp_path / "marker",
                       work_dir=tmp_path / "work")
    assert done.ok is True


# ---------------------------------------------------------------- the dump: slow is not stalled


@posix_only
def test_a_dump_whose_file_grows_past_the_limit_is_not_ended(backup_conn, tmp_path, monkeypatch, short_limit):
    _stand_in(monkeypatch, tmp_path, "pg_dump", '''for a in "$@"; do [ "$p" = --file ] && f="$a"; p="$a"; done
i=0; while [ $i -lt 12 ]; do printf x >> "$f"; sleep 0.5; i=$((i+1)); done
exec "$real" "$@"''', only="--snapshot=")
    restore.dump_to_file(tmp_path / "x.dump", conn=backup_conn)
    assert (tmp_path / "x.dump").is_file()


@posix_only
def test_a_dump_whose_connection_moves_past_the_limit_is_not_ended(backup_conn, tmp_path, monkeypatch, short_limit):
    psql = _REAL_FIND("psql")
    _stand_in(monkeypatch, tmp_path, "pg_dump", f'''(i=0; while [ $i -lt 12 ]; do echo "select $i;"; sleep 0.5
i=$((i+1)); done) | "{psql}" -X -q -o /dev/null || exit 3
sleep 1
exec "$real" "$@"''', only="--snapshot=")
    restore.dump_to_file(tmp_path / "x.dump", conn=backup_conn)
    assert (tmp_path / "x.dump").is_file()


# ---------------------------------------------------------------- the dump: standing still is ended


class _LockAtPgDump:
    """A lock queued when the dump looks for pg_dump: after its digests, before pg_dump reads. It waits behind the
    snapshot's share lock, and pg_dump's own share lock then waits behind it."""

    def __init__(self, monkeypatch, pg_role_conn, admin) -> None:
        self.holder = pg_role_conn("postgres")  # the connection that asks for the lock
        self.admin = admin  # sees that the request is queued
        self.thread = threading.Thread(  # waits for the lock until the dump lets go
            target=self.holder.execute, args=("LOCK TABLE identity.app_user IN ACCESS EXCLUSIVE MODE",), daemon=True)
        standing = _MODULE.find_pg_binary

        def find(name, **kw):
            if name == "pg_dump":
                self._queue()
            return standing(name, **kw)

        monkeypatch.setattr(_MODULE, "find_pg_binary", find)

    def _queue(self) -> None:
        self.thread.start()
        deadline = time.monotonic() + 20
        while not self.admin.execute("SELECT 1 FROM pg_catalog.pg_locks WHERE NOT granted").fetchone():
            assert time.monotonic() < deadline, "the lock request did not queue"
            time.sleep(0.05)

    def release(self) -> None:
        self.thread.join(20)
        assert not self.thread.is_alive()
        self.holder.rollback()


def test_a_dump_held_by_a_lock_is_ended(backup_conn, admin, pg_role_conn, tmp_path, monkeypatch, short_limit):
    lock = _LockAtPgDump(monkeypatch, pg_role_conn, admin)
    _ended(tmp_path, backup_conn, "the database dump made no progress for 2 seconds and was ended", within=15.0)
    _wait_gone(admin)
    lock.release()


@posix_only
def test_a_stopped_server_process_is_ended(backup_conn, admin, pg_role_conn, tmp_path, monkeypatch, short_limit):
    lock = _LockAtPgDump(monkeypatch, pg_role_conn, admin)     # keeps pg_dump there until its process is stopped
    stopped: list[int] = []

    def stop() -> None:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not stopped:
            for pid in _sessions(admin):
                os.kill(pid, signal.SIGSTOP)
                stopped.append(pid)
            time.sleep(0.02)

    thread = threading.Thread(target=stop)
    thread.start()
    try:
        _ended(tmp_path, backup_conn, "made no progress")
    finally:
        thread.join()
        for pid in stopped:
            os.kill(pid, signal.SIGCONT)
    assert stopped
    lock.release()
    _wait_gone(admin)       # the end asked of it while it stood is taken once it runs again


@posix_only
def test_a_full_disk_keeps_no_half_file(backup_conn, admin, tmp_path, monkeypatch):
    _stand_in(monkeypatch, tmp_path, "pg_dump", '''trap '' XFSZ; ulimit -f 1
exec "$real" "$@"''', only="--snapshot=")
    _ended(tmp_path, backup_conn, "pg_dump failed")
    _wait_gone(admin)


@posix_only
def test_a_killed_client_leaves_no_process(backup_conn, admin, pg_role_conn, tmp_path, monkeypatch):
    pid_file = tmp_path / "pid"
    _stand_in(monkeypatch, tmp_path, "pg_dump", f'echo $$ > "{pid_file}"\nexec "$real" "$@"', only="--snapshot=")
    lock = _LockAtPgDump(monkeypatch, pg_role_conn, admin)

    def kill() -> None:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if _sessions(admin):
                os.kill(int(pid_file.read_text()), signal.SIGKILL)
                return
            time.sleep(0.05)

    thread = threading.Thread(target=kill)
    thread.start()
    _ended(tmp_path, backup_conn, r"it was killed \(signal 9\) before it finished")
    thread.join()
    _wait_gone(admin)       # the process that waited on the lock was ended, not left
    lock.release()


# ---------------------------------------------------------------- the restore's load


@pytest.fixture
def load(backup_conn, pg_role_conn, admin, tmp_path):
    """A dump's `identity.app_user` rows and an emptied table to load them into."""
    dump = tmp_path / "x.dump"
    restore.dump_to_file(dump, conn=backup_conn)
    pg_restore = _REAL_FIND("pg_restore")
    toc = [line for line in _MODULE._verify_dump_toc(pg_restore, dump) if "TABLE DATA identity app_user " in line]
    list_path = tmp_path / "list"
    tables = _MODULE._select_restore_toc(toc, list_path)
    assert tables == {("identity", "app_user")}
    admin.execute("TRUNCATE identity.app_user CASCADE")
    admin.execute("ALTER TABLE identity.app_user NO FORCE ROW LEVEL SECURITY")     # a restore loads before it is forced
    admin.execute("ALTER TABLE identity.app_user DISABLE TRIGGER USER")           # and before its triggers run

    class Load:
        conn = pg_role_conn("sw_owner")

        def run(self) -> None:
            _MODULE._load_restore_data(self.conn, _MODULE.find_pg_binary("pg_restore"), dump, list_path, tables)

        def rows(self) -> int:
            return self.conn.execute("SELECT count(*) FROM identity.app_user").fetchone()[0]

    return Load()


def _alive(admin, pid: int) -> bool:
    return admin.execute("SELECT 1 FROM pg_catalog.pg_stat_activity WHERE pid = %s AND state = 'active'",
                         (pid,)).fetchone() is not None


def test_a_load_held_by_a_lock_is_ended(load, admin, pg_role_conn, short_limit):
    holder = pg_role_conn("postgres")
    holder.execute("LOCK TABLE identity.app_user IN ACCESS EXCLUSIVE MODE")
    started = time.monotonic()
    with pytest.raises(StoreError, match="the restore's load made no progress for 2 seconds and was ended"):
        load.run()
    assert time.monotonic() - started < 12
    assert not _alive(admin, load.conn.info.backend_pid)
    holder.rollback()


@posix_only
def test_a_load_on_a_stopped_server_process_is_ended(load, pg_role_conn, short_limit):
    holder = pg_role_conn("postgres")
    holder.execute("LOCK TABLE identity.app_user IN ACCESS EXCLUSIVE MODE")
    pid = load.conn.info.backend_pid
    timer = threading.Timer(0.7, os.kill, (pid, signal.SIGSTOP))
    timer.start()
    try:
        with pytest.raises(StoreError, match="made no progress"):
            load.run()
        assert load.conn.closed or load.conn.broken
    finally:
        timer.cancel()
        os.kill(pid, signal.SIGCONT)
        holder.rollback()


def test_a_load_the_server_works_on_past_the_limit_is_not_ended(load, admin, short_limit):
    if not Path("/proc").is_dir():
        pytest.skip("the server process's work is read from /proc")
    admin.execute(
        "CREATE FUNCTION identity.slow_load() RETURNS trigger LANGUAGE plpgsql AS $$ DECLARE until timestamptz := "
        "clock_timestamp() + interval '6 seconds'; BEGIN WHILE clock_timestamp() < until LOOP END LOOP; "
        "RETURN NULL; END $$")
    admin.execute("CREATE TRIGGER slow_load AFTER INSERT ON identity.app_user FOR EACH STATEMENT "
                  "EXECUTE FUNCTION identity.slow_load()")
    load.run()
    assert load.rows() == 1


@posix_only
def test_a_load_whose_rows_come_slowly_past_the_limit_is_not_ended(load, tmp_path, monkeypatch, short_limit):
    _stand_in(monkeypatch, tmp_path, "pg_restore", '''"$real" "$@" | while IFS= read -r line; do
printf '%s\\n' "$line"; sleep 0.3; done''')
    started = time.monotonic()
    load.run()
    assert time.monotonic() - started > _LIMIT
    assert load.rows() == 1


@posix_only
@pytest.mark.parametrize("body, match", [
    ("exec sleep 60", "made no progress"),
    ("kill -9 $$", "load script could not be read"),
], ids=["stopped", "killed"])
def test_a_load_whose_client_stops_is_ended(load, tmp_path, monkeypatch, short_limit, body, match):
    _stand_in(monkeypatch, tmp_path, "pg_restore", body)
    started = time.monotonic()
    with pytest.raises(StoreError, match=match):
        load.run()
    assert time.monotonic() - started < 20


@posix_only
def test_reading_a_dumps_artifacts_is_ended_when_it_stands(tmp_path, monkeypatch, short_limit):
    _stand_in(monkeypatch, tmp_path, "pg_restore", "exec sleep 60")
    started = time.monotonic()
    with pytest.raises(StoreError, match="reading the dump's artifacts made no progress"):
        _MODULE.inspect_dumped_blobs(tmp_path / "x.dump", [("a" * 64, 1)], pg_major=18)
    assert time.monotonic() - started < 20


# ---------------------------------------------------------------- the backup stores the dump

_DUMP = bytes(range(256)) * 4096  # 1 MiB that compresses well: stored means it keeps its size


def _manifest() -> DumpManifest:
    return DumpManifest(sha256=hashlib.sha256(_DUMP).hexdigest(), pg_major=18, schema_version=1, compatible_from=1,
                        row_counts={}, chain_head=ChainHeadRecord(0, 0, bytes(32), 0, None), partition_ranges={})


def _with_dump(monkeypatch) -> None:
    def enterprise_dump(writer, scratch):
        source = scratch / "spoolwarden.dump"
        source.write_bytes(_DUMP)
        with source.open("rb") as fh:
            writer.enterprise_db(fh, _manifest())

    monkeypatch.setattr(backup.archive, "_enterprise_dump", enterprise_dump)


@pytest.mark.parametrize("password", [None, "a-long-backup-password"], ids=["plain", "encrypted"])
def test_the_zip_stores_the_dump_and_checks_as_before(kit, monkeypatch, password):  # noqa: F811
    _with_dump(monkeypatch)
    if password:
        backup.write_password(password)
    made = backup.create()
    assert backup_crypt.is_encrypted(made) is bool(password)
    plain = made
    if password:
        plain = kit / "plain.zip"
        backup_crypt.decrypt_file(made, plain, password)
    with zipfile.ZipFile(plain) as zf:
        info = zf.getinfo("enterprise/spoolwarden.dump")
        assert info.compress_type == zipfile.ZIP_STORED and info.compress_size == len(_DUMP)
        assert zf.getinfo("manifest.xml").compress_type == zipfile.ZIP_DEFLATED
    assert backup.verify(plain).enterprise_db.sha256 == _manifest().sha256


def test_the_nightly_archive_stores_the_dump(kit, tmp_path, monkeypatch):  # noqa: F811
    _with_dump(monkeypatch)
    nightly, scratch = tmp_path / "n.tar.gz", tmp_path / "scratch"
    scratch.mkdir()
    nightly.touch()
    backup.archive.nightly_tar(nightly, scratch)
    assert nightly.stat().st_size > len(_DUMP)      # stored: it compresses to nearly nothing otherwise
    with tarfile.open(nightly, "r:gz") as tf:
        assert tf.extractfile("enterprise/spoolwarden.dump").read() == _DUMP
        assert "enterprise/spoolwarden.dump.manifest.xml" in tf.getnames()
    subprocess.run(["tar", "-tzf", str(nightly)], check=True, capture_output=True)
    out = io.BytesIO()
    backup.from_daily(nightly, out)
    with zipfile.ZipFile(out) as zf:
        assert zf.getinfo("enterprise/spoolwarden.dump").compress_type == zipfile.ZIP_STORED
        assert zf.read("enterprise/spoolwarden.dump") == _DUMP


def test_a_gzip_stream_of_two_levels_reads_as_one():
    sink = io.BytesIO()
    stream = backup_io.Gzip(sink)
    stream.write(b"a" * 100)
    stream.level(0)
    stream.write(b"b" * 100)
    stream.close()
    assert stream.tell() == 200
    assert gzip.decompress(sink.getvalue()) == b"a" * 100 + b"b" * 100


# ---------------------------------------------------------------- the finished file's flush


@posix_only
def test_a_dump_that_would_flush_past_the_limit_is_flushed_by_the_product(
        backup_conn, tmp_path, monkeypatch, short_limit):
    # without --no-sync this pg_dump returns only long after its file is whole, as one on a slow disk does
    _stand_in(monkeypatch, tmp_path, "pg_dump", '''"$real" "$@" || exit
case " $* " in *" --no-sync "*) ;; *) exec sleep 30;; esac''', only="--snapshot=")
    synced: list[str] = []
    real_sync = backup_io.sync_file
    monkeypatch.setattr(backup_io, "sync_file", lambda path: (synced.append(Path(path).name), real_sync(path)))
    restore.dump_to_file(tmp_path / "x.dump", conn=backup_conn)
    assert len(synced) == 1 and synced[0].startswith(".x.dump.")


def test_a_dump_that_cannot_be_saved_to_the_disk_says_so_and_keeps_nothing(backup_conn, tmp_path, monkeypatch):
    def fail(path):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(backup_io, "sync_file", fail)
    _ended(tmp_path, backup_conn, "could not be saved to the disk: .*Input/output error")


@posix_only
def test_a_dump_whose_server_works_without_a_row_or_byte_is_not_ended(backup_conn, tmp_path, monkeypatch,
                                                                     short_limit):
    if not Path("/proc").is_dir():
        pytest.skip("the server process's work is read from /proc")
    psql = _REAL_FIND("psql")
    _stand_in(monkeypatch, tmp_path, "pg_dump", f'''"{psql}" -X -q -o /dev/null -c "DO 'DECLARE u timestamptz := \\
clock_timestamp() + interval ''6 seconds''; BEGIN WHILE clock_timestamp() < u LOOP END LOOP; END'" || exit 3
exec "$real" "$@"''', only="--snapshot=")
    restore.dump_to_file(tmp_path / "x.dump", conn=backup_conn)
    assert (tmp_path / "x.dump").is_file()


# ---------------------------------------------------------------- a given connection that dies


def _kill_when(flag: Path, admin, pid: int) -> threading.Thread:
    """End the server process `pid` once `flag` is there."""
    def kill() -> None:
        deadline = time.monotonic() + 20
        while not flag.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        admin.execute("SELECT pg_catalog.pg_terminate_backend(%s, 5000)", (pid,))

    thread = threading.Thread(target=kill)
    thread.start()
    return thread


@posix_only
@pytest.mark.parametrize("body, match", [
    ('touch "{flag}"; exec sleep 60', "the database dump made no progress"),
    ('touch "{flag}"; sleep 1.5; exec "$real" "$@"', "snapshot was lost; pg_dump failed"),
], ids=["stalled", "snapshot gone"])
def test_a_given_connection_that_dies_leaves_the_plain_message(
        backup_conn, admin, tmp_path, monkeypatch, short_limit, body, match):
    flag = tmp_path / "flag"
    _stand_in(monkeypatch, tmp_path, "pg_dump", body.replace("{flag}", str(flag)), only="--snapshot=")
    thread = _kill_when(flag, admin, backup_conn.info.backend_pid)
    _ended(tmp_path, backup_conn, match)
    thread.join()


@posix_only
def test_a_dump_that_ended_well_is_kept_when_the_given_connection_dies(backup_conn, admin, tmp_path, monkeypatch):
    flag = tmp_path / "flag"
    _stand_in(monkeypatch, tmp_path, "pg_dump", f'"$real" "$@" || exit\ntouch "{flag}"; sleep 2',
              only="--snapshot=")
    thread = _kill_when(flag, admin, backup_conn.info.backend_pid)
    restore.dump_to_file(tmp_path / "x.dump", conn=backup_conn)
    thread.join()
    assert backup_conn.broken or backup_conn.closed
    assert "identity app_user" in _listing(tmp_path / "x.dump")


# ---------------------------------------------------------------- a load on a remote server


@pytest.fixture
def remote(monkeypatch, short_limit):
    """The server taken as another machine's: nothing of its processes is read here."""
    monkeypatch.setattr(stall, "_local", lambda conn: False)
    monkeypatch.setattr(stall, "_server_work", lambda pid: None)


def _slow_load(admin) -> None:
    admin.execute(
        "CREATE FUNCTION identity.slow_load() RETURNS trigger LANGUAGE plpgsql AS $$ DECLARE until timestamptz := "
        "clock_timestamp() + interval '6 seconds'; BEGIN WHILE clock_timestamp() < until LOOP END LOOP; "
        "RETURN NULL; END $$")
    admin.execute("CREATE TRIGGER slow_load AFTER INSERT ON identity.app_user FOR EACH STATEMENT "
                  "EXECUTE FUNCTION identity.slow_load()")


def test_a_remote_load_the_server_works_on_past_the_limit_is_not_ended(load, admin, remote):
    _slow_load(admin)
    load.run()
    assert load.rows() == 1


def test_a_remote_load_that_waits_for_a_lock_is_ended(load, pg_role_conn, remote):
    holder = pg_role_conn("postgres")
    holder.execute("LOCK TABLE identity.app_user IN ACCESS EXCLUSIVE MODE")
    started = time.monotonic()
    with pytest.raises(StoreError, match="made no progress for 2 seconds and was ended$"):
        load.run()
    assert time.monotonic() - started < 12
    holder.rollback()


def test_a_remote_server_that_stops_answering_no_longer_counts_as_working(load, admin, monkeypatch, remote):
    _slow_load(admin)       # the load itself would be working, but no answer says so
    monkeypatch.setattr(stall, "_LOAD_STATE", "SELECT true, 0, 0 FROM pg_catalog.pg_sleep(60) WHERE %s > 0")
    started = time.monotonic()
    with pytest.raises(StoreError, match="made no progress for 2 seconds"):
        load.run()
    assert time.monotonic() - started < 15


def test_a_remote_server_that_cannot_be_asked_gets_the_long_limit_and_says_so(
        load, pg_role_conn, monkeypatch, remote):
    def refuse(conn):
        raise OSError("refused")

    monkeypatch.setattr(stall, "_ask_connection", refuse)
    monkeypatch.setattr(stall, "UNASKED_LIMIT_S", 6.0)
    holder = pg_role_conn("postgres")
    holder.execute("LOCK TABLE identity.app_user IN ACCESS EXCLUSIVE MODE")
    started = time.monotonic()
    with pytest.raises(StoreError, match=r"for 6 seconds and was ended; the server could not be asked .*\(OSError\)"):
        load.run()
    assert 6 <= time.monotonic() - started < 16
    holder.rollback()


# ---------------------------------------------------------------- a nightly cut short


def _member_ends(data: bytes) -> list[int]:
    """The offsets at which a gzip member of `data` ends."""
    ends, offset = [], 0
    while offset < len(data):
        member = zlib.decompressobj(31)
        member.decompress(data[offset:])
        offset = len(data) - len(member.unused_data)
        ends.append(offset)
    return ends


def _nightly(tmp_path: Path) -> Path:
    nightly, scratch = tmp_path / "n.tar.gz", tmp_path / "scratch"
    scratch.mkdir()
    nightly.touch()
    backup.archive.nightly_tar(nightly, scratch)
    return nightly


def test_a_nightly_cut_where_a_gzip_member_ends_is_refused(kit, tmp_path, monkeypatch):  # noqa: F811
    _with_dump(monkeypatch)
    data = _nightly(tmp_path).read_bytes()
    ends = _member_ends(data)
    assert len(ends) == 3
    cut = tmp_path / "cut.tar.gz"
    for end in ends[:-1]:
        cut.write_bytes(data[:end])
        with pytest.raises(backup.BackupError, match="cut short"):
            backup.from_daily(cut, io.BytesIO())
    backup.from_daily(tmp_path / "n.tar.gz", io.BytesIO())


def test_a_nightly_of_an_older_release_still_reads(kit, tmp_path, monkeypatch):  # noqa: F811
    _with_dump(monkeypatch)
    old = tmp_path / "old.tar.gz"
    with tarfile.open(_nightly(tmp_path), "r:gz") as new, tarfile.open(old, "w:gz", format=tarfile.PAX_FORMAT) as tf:
        for m in new:
            if m.name != "spoolwarden-end":
                m.pax_headers.pop("comment", None)
                tf.addfile(m, new.extractfile(m) if m.isfile() else None)
    out = io.BytesIO()
    backup.from_daily(old, out)
    with zipfile.ZipFile(out) as zf:
        assert zf.read("enterprise/spoolwarden.dump") == _DUMP

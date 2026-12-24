"""The database mode reader, the record and its root writer, the root rules, seals, the transition
and record locks, the freeze helpers, check-start, the amended StorageProvider contract and the `datastore` CLI.

Each test uses a temporary mode record. The record writer, locks and check-start are POSIX-only.
Windows tests check the fixed HOME mode."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from spoolwarden import apply, config, datastore_mode as dm
from spoolwarden.apply import executor as apply_executor
from spoolwarden.apply.plan import Action

pytestmark = pytest.mark.datastore_record   # these tests point record_path() at their own folders
POSIX = os.name != "nt"     # the record writer, the locks and check-start exist only on the Linux Hub
posix_only = pytest.mark.skipif(not POSIX, reason="the Windows Hub has no record writer (HOME is fixed in code)")  # marks the POSIX-only tests
SERVER = Path(__file__).resolve().parents[1]    # the folder that holds the spoolwarden package, for child processes


@pytest.fixture
def rec_dir(tmp_path, monkeypatch):
    """A temporary authority folder; record_path() points into it, the settings and seal roots are temporary too."""
    d = tmp_path / "authority"
    monkeypatch.setattr(dm, "record_path", lambda: d / dm.RECORD_NAME)
    etc = tmp_path / "etc"
    etc.mkdir()
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(etc))
    monkeypatch.setenv("SPOOLWARDEN_NATIVE_INVENTORY_DB", str(tmp_path / "inv" / "inventory.db"))
    monkeypatch.setattr(dm, "seal_roots", lambda: (etc, config.paths().state, tmp_path / "inv"))
    dm.forget_cache()
    yield d
    dm.forget_cache()


def _write(rec: dm.Record) -> None:
    dm.ensure_folder()
    with dm.record_lock():
        dm.write_record(rec)


def _db_xml(tmp_path) -> Path:
    p = tmp_path / "etc" / "enterprise" / "database.xml"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("<database/>", encoding="utf-8")
    return p


# ---------------------------------------------------------------- the record: format, round trip, damage

def test_record_round_trip_through_bytes():
    rec = dm.Record(mode=dm.ENTERPRISE_PG, generation=7, cutover_id="c-1", system_identifier="7311",
                    database_name="spoolwarden", epoch=42, changed_at="2026-12-14T00:00:00Z", release="0.8.2")
    assert dm.parse(dm.render(rec)) == rec


@posix_only
def test_record_round_trip_on_disk_with_modes(rec_dir):
    rec = dm.transition(None, dm.LEGACY_SPLIT)
    _write(rec)
    state = dm.read_mode()
    assert state.ok and state.mode == dm.LEGACY_SPLIT and state.record == rec and rec.generation == 1
    assert oct(os.stat(dm.record_path()).st_mode & 0o777) == oct(dm.RECORD_MODE)
    assert oct(os.stat(rec_dir).st_mode & 0o777) == oct(dm.DIR_MODE)
    assert not [p for p in rec_dir.iterdir() if p.name.endswith(".tmp")]


@pytest.mark.parametrize("damage", ["bad_checksum", "unknown_mode", "unknown_version", "cut_short", "doctype",
                                    "extra_field", "not_xml", "migrating_without_earlier"])
def test_a_damaged_record_is_refused(damage):
    good = dm.render(dm.Record(mode=dm.HOME))
    text = good.decode()
    bad = {
        "bad_checksum": text.replace("<mode>HOME</mode>", "<mode>LEGACY_SPLIT</mode>"),
        "unknown_mode": dm.render(dm.Record(mode=dm.HOME)).decode().replace("HOME", "CLOUD"),
        "unknown_version": text.replace('version="1"', 'version="2"'),
        "cut_short": text[: len(text) // 2],
        "doctype": '<!DOCTYPE d [<!ENTITY x "HOME">]>' + text.split("\n", 1)[1],
        "extra_field": text.replace("<mode>", "<owner>x</owner><mode>"),
        "not_xml": "HOME",
        "migrating_without_earlier": text.replace("<mode>HOME</mode>", "<mode>MIGRATING</mode>"),
    }[damage]
    with pytest.raises(dm.RecordDamaged):
        dm.parse(bad.encode())


@posix_only
@pytest.mark.parametrize("damage", ["bad_checksum", "unknown_mode", "unknown_version"])
def test_a_damaged_record_reads_as_recovery_required(rec_dir, damage):
    _write(dm.transition(None, dm.HOME))
    text = dm.record_path().read_text(encoding="utf-8")
    text = {"bad_checksum": text.replace("<generation>1<", "<generation>2<"),
            "unknown_mode": text.replace(">HOME<", ">SOMETHING<"),
            "unknown_version": text.replace('version="1"', 'version="9"')}[damage]
    dm.record_path().write_text(text, encoding="utf-8")
    state = dm.read_mode()
    assert (state.mode, state.reason) == (dm.RECOVERY_REQUIRED, "record_unreadable")
    assert not state.ok and isinstance(state.refusal(), dm.DatastoreRefused)


@posix_only
def test_an_interrupted_write_before_the_rename_leaves_the_old_record(rec_dir, monkeypatch):
    old = dm.transition(None, dm.HOME)
    _write(old)
    real = os.replace

    def cut(src, dst, *a, **k):
        if str(dst) == str(dm.record_path()):
            raise OSError(5, "Input/output error")      # the power went between the write and the rename
        return real(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", cut)
    with pytest.raises(dm.RecordWriteError, match="not written"):
        _write(dm.transition(old, dm.LEGACY_SPLIT))
    dm.forget_cache()
    assert dm.read_mode().record == old
    assert not [p for p in rec_dir.iterdir() if p.name.endswith(".tmp")]


@posix_only
def test_a_temporary_file_left_by_a_killed_writer_does_not_change_the_record(rec_dir):
    old = dm.transition(None, dm.HOME)
    _write(old)
    (rec_dir / f".{dm.RECORD_NAME}.99999.tmp").write_bytes(dm.render(dm.transition(old, dm.ENTERPRISE_PG)))
    dm.forget_cache()
    assert dm.read_mode().record == old


@posix_only
def test_a_temporary_file_with_the_writers_process_id_does_not_block_it(rec_dir):
    """A file left at a power loss under the old name (pid only) never blocks a later writer."""
    dm.ensure_folder()
    p = dm.record_path()
    (p.parent / f".{p.name}.{os.getpid()}.tmp").write_bytes(b"left")
    _write(dm.transition(None, dm.HOME))
    _write(dm.transition(dm.read_mode().record, dm.LEGACY_SPLIT))
    assert dm.read_mode().mode == dm.LEGACY_SPLIT
    assert [f.name for f in p.parent.iterdir() if f.name.endswith(".tmp")] == [f".{p.name}.{os.getpid()}.tmp"]


@posix_only
def test_a_failed_folder_fsync_is_a_failed_record_write(rec_dir, monkeypatch):
    from spoolwarden import safe_fs
    dm.ensure_folder()

    def no_sync(path):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(safe_fs, "fsync_dir", no_sync)
    with pytest.raises(dm.RecordWriteError, match="folder was not synced"):
        _write(dm.transition(None, dm.HOME))
    os.unlink(dm.record_path())                         # renamed in place, but reported as not durably written
    with pytest.raises(dm.RecordWriteError):           # the shared root function reports it, never success
        dm.establish(probe=lambda p: (dm.DB_NO_ROW, ""))


@posix_only
def test_the_folder_is_fsynced_after_the_rename(rec_dir, monkeypatch):
    from spoolwarden import safe_fs
    order = []
    real_replace, real_sync = os.replace, safe_fs.fsync_dir
    monkeypatch.setattr(os, "replace", lambda s, d, *a, **k: (order.append("rename"), real_replace(s, d, *a, **k))[1])
    monkeypatch.setattr(safe_fs, "fsync_dir", lambda p: (order.append(("fsync_dir", Path(p))), real_sync(p))[1])
    _write(dm.transition(None, dm.HOME))
    assert order == ["rename", ("fsync_dir", rec_dir)]


# ---------------------------------------------------------------- the non-root table

@posix_only
def test_an_absent_record_is_recovery_required_record_missing(rec_dir):
    state = dm.read_mode()
    assert (state.mode, state.reason) == (dm.RECOVERY_REQUIRED, "record_missing")
    assert "modules apply" in state.action


@posix_only
@pytest.mark.skipif(POSIX and os.geteuid() == 0, reason="root reads a 0000 file; the case is for service accounts")
def test_permission_denied_is_recovery_required_never_home(rec_dir):
    _write(dm.transition(None, dm.HOME))
    os.chmod(dm.record_path(), 0)
    try:
        dm.forget_cache()
        state = dm.read_mode()
        assert (state.mode, state.reason) == (dm.RECOVERY_REQUIRED, "record_unreadable")
        assert "Permission denied" in state.detail or "permission" in state.detail.lower()
    finally:
        os.chmod(dm.record_path(), 0o644)


@posix_only
def test_a_record_that_is_a_link_or_a_folder_is_unreadable(rec_dir, tmp_path):
    dm.ensure_folder()
    target = tmp_path / "elsewhere.xml"
    target.write_bytes(dm.render(dm.transition(None, dm.HOME)))
    dm.record_path().symlink_to(target)
    assert dm.read_mode().reason == "record_unreadable"
    dm.record_path().unlink()
    dm.record_path().mkdir()
    dm.forget_cache()
    assert dm.read_mode().reason == "record_unreadable"


@posix_only
@pytest.mark.parametrize("mode", dm.MODES)
def test_a_valid_record_reads_as_recorded(rec_dir, mode):
    rec = dm.Record(mode=mode, earlier_mode=dm.HOME if mode == dm.MIGRATING else "")
    _write(rec)
    state = dm.read_mode()
    assert state.mode == mode and state.record == rec
    assert state.ok == (mode in (dm.HOME, dm.LEGACY_SPLIT, dm.ENTERPRISE_PG))
    assert state.reason == {dm.MIGRATING: "migrating", dm.RECOVERY_REQUIRED: "recovery_required"}.get(mode, "")


@posix_only
def test_the_reader_sees_a_new_record_at_the_next_read(rec_dir):
    first = dm.transition(None, dm.HOME)
    _write(first)
    assert dm.read_mode().mode == dm.HOME
    _write(dm.transition(first, dm.MIGRATING, earlier_mode=dm.HOME))     # without clearing the parse cache
    assert dm.read_mode().mode == dm.MIGRATING
    os.unlink(dm.record_path())
    assert dm.read_mode().reason == "record_missing"


@posix_only
def test_the_reader_does_not_reparse_an_unchanged_record(rec_dir, monkeypatch):
    _write(dm.Record(dm.HOME, generation=1))
    path = dm.record_path()
    before = path.stat()
    calls = []
    real = dm.parse
    monkeypatch.setattr(dm, "parse", lambda raw: (calls.append(raw), real(raw))[1])
    for _ in range(5):
        assert dm.read_mode().record.generation == 1
    assert len(calls) == 1
    path.write_bytes(dm.render(dm.Record(dm.HOME, generation=2)))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert path.stat().st_size == before.st_size
    assert dm.read_mode().record.generation == 2
    assert len(calls) == 2


@posix_only
@pytest.mark.skipif(POSIX and os.geteuid() == 0, reason="root can read a 0000 file")
def test_reader_follows_permission_loss_and_return_without_cache_reset(rec_dir):
    _write(dm.Record(dm.HOME))
    path = dm.record_path()
    assert dm.read_mode().ok
    try:
        path.chmod(0)
        with pytest.raises(PermissionError):
            path.read_bytes()
        assert dm.read_mode().reason == "record_unreadable"
        with pytest.raises(dm.DatastoreRefused) as failure:
            dm.guard_store("O25", rec_dir / "unused")
        assert failure.value.reason == "record_unreadable"
    finally:
        path.chmod(dm.RECORD_MODE)
    assert dm.read_mode().mode == dm.HOME


@posix_only
@pytest.mark.parametrize("replacements", [0, 1, 2])
def test_reader_retries_only_one_replacement(rec_dir, monkeypatch, replacements):
    _write(dm.Record(dm.HOME))
    path = dm.record_path()
    opens = []
    original_open, original_read = os.open, os.read

    def observe(name, flags, *args, **kwargs):
        fd = original_open(name, flags, *args, **kwargs)
        if name == path:
            assert flags & os.O_NONBLOCK
            opens.append(fd)
        return fd

    def fragmented(fd, size):
        data = original_read(fd, min(size, 31))
        if opens and fd == opens[-1] and len(opens) <= replacements and os.path.samestat(os.fstat(fd), path.stat()):
            new = path.with_suffix(".new")
            new.write_bytes(dm.render(dm.Record(dm.HOME, generation=len(opens) + 1)))
            new.replace(path)
        return data

    monkeypatch.setattr(os, "open", observe)
    monkeypatch.setattr(os, "read", fragmented)
    state = dm.read_mode()
    assert len(opens) == 1 + min(1, replacements)
    if replacements == 2:
        assert state.reason == "record_unreadable"
    else:
        assert state.record.generation == replacements + 1
    assert dm.read_mode().record.generation == replacements + 1


@posix_only
def test_reader_rejects_fifo_and_oversize_record(rec_dir):
    rec_dir.mkdir()
    path = dm.record_path()
    os.mkfifo(path)
    assert dm.read_mode().reason == "record_unreadable"
    path.unlink()
    path.write_bytes(dm.render(dm.Record(dm.HOME)).ljust(dm.MAX_RECORD_BYTES + 1))
    assert dm.read_mode().reason == "record_unreadable"


# ---------------------------------------------------------------- the root table

ROOT_ROWS = [    # the rows of the root table, one case each
    # (case, seal, unreadable settings, database.xml, probe answer, expected mode or None = nothing written)
    ("seal found", True, False, False, None, dm.RECOVERY_REQUIRED),
    ("seal found, Enterprise installed", True, False, True, dm.DB_NO_ROW, dm.RECOVERY_REQUIRED),
    ("enterprise not installed", False, False, False, None, dm.HOME),
    ("cutover row found", False, False, True, dm.DB_ROW, dm.RECOVERY_REQUIRED),
    ("no cutover row", False, False, True, dm.DB_NO_ROW, dm.LEGACY_SPLIT),
    ("cutover table missing", False, False, True, dm.DB_NO_ROW, dm.LEGACY_SPLIT),
    ("database does not answer", False, False, True, dm.DB_NO_ANSWER, dm.LEGACY_SPLIT),
    ("cutover table unreadable", False, False, True, dm.DB_UNREADABLE, dm.RECOVERY_REQUIRED),
]


@pytest.mark.parametrize("case,seal,unreadable,installed,answer,want", ROOT_ROWS, ids=[r[0] for r in ROOT_ROWS])
def test_decide_root_mode_rows(case, seal, unreadable, installed, answer, want):
    f = dm.Facts(seals=(Path("x.moved-to-postgresql"),) if seal else (), unreadable="denied" if unreadable else "",
                 enterprise_installed=installed, database=answer or "")
    assert dm.decide_root_mode(f) == want
    assert dm.decide_root_mode(dm.Facts(unreadable="denied", enterprise_installed=installed)) is None


@posix_only
@pytest.mark.parametrize("case,seal,unreadable,installed,answer,want", ROOT_ROWS, ids=[r[0] for r in ROOT_ROWS])
def test_establish_writes_the_root_rules_mode_when_absent(rec_dir, tmp_path, case, seal, unreadable, installed,
                                                          answer, want):
    if seal:
        store = tmp_path / "inv" / "inventory.db"
        store.parent.mkdir(parents=True)
        dm.seal_path(store).write_text("cutover-1", encoding="utf-8")
    if installed:
        _db_xml(tmp_path)
    asked = []
    out = dm.establish(probe=lambda p: (asked.append(p), (answer, case))[1])
    assert out.written and dm.read_mode().mode == want
    assert bool(asked) == (installed and not seal)          # no database check where a seal already decides


@posix_only
@pytest.mark.skipif(POSIX and os.geteuid() == 0, reason="root reads a 0000 file")
@pytest.mark.parametrize("what", ["config.xml", "enterprise"])
def test_unreadable_settings_write_nothing_and_report(rec_dir, tmp_path, what):
    p = tmp_path / "etc" / what
    if what == "enterprise":
        p.mkdir()
    else:
        p.write_text("<config/>", encoding="utf-8")
    os.chmod(p, 0)
    try:
        out = dm.establish(probe=lambda p: (dm.DB_NO_ROW, ""))
    finally:
        os.chmod(p, 0o755 if what == "enterprise" else 0o644)
    assert not out.written and "nothing was written" in out.message
    assert not dm.record_path().exists() and dm.read_mode().reason == "record_missing"


def _local_database_xml(tmp_path) -> Path:
    """A local database.xml the real conninfo.load_config parses (the shape of the Enterprise plugin's file)."""
    p = tmp_path / "etc" / "enterprise" / "database.xml"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('<enterprise-database version="1">\n  <server mode="local" cluster="spoolwarden" major="18" '
                 'socket_dir="/nonexistent/spoolwarden-db" port="5999" dbname="spoolwarden"/>\n'
                 "</enterprise-database>\n", encoding="utf-8")
    return p


def _fake_psycopg(seen, *, table_exists=True, has_row=False, connect_fails=None, lookup_fails=None, read_fails=None):
    """A stand-in psycopg module: the real error class tree (Error > OperationalError, ProgrammingError), a `sql`
    module that records the identifiers it composes, and a connection that records what it was asked."""
    import types

    class Error(Exception):
        pass

    class OperationalError(Error):
        pass

    class ProgrammingError(Error):
        pass

    class Composed:
        def __init__(self, template, idents):
            self.template, self.idents = template, idents

    class SQL:
        def __init__(self, template):
            self.template = template

        def format(self, *idents):
            return Composed(self.template, idents)

    class Identifier:
        def __init__(self, *names):
            self.names = names

    class Cur:
        q = None

        def execute(self, q, params=None):
            seen.setdefault("queries", []).append((q, params))
            self.q = q
            if isinstance(q, str) and "to_regclass" in q and lookup_fails is not None:
                raise lookup_fails(OperationalError, ProgrammingError)
            if not isinstance(q, str) and read_fails is not None:
                raise read_fails(OperationalError, ProgrammingError)

        def fetchone(self):
            return (table_exists,) if isinstance(self.q, str) else (has_row,)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class Conn:
        read_only = False

        def cursor(self):
            return Cur()

        def rollback(self):
            seen["rolled_back"] = True

        def close(self):
            seen["closed"] = True
            seen["read_only"] = self.read_only

    def connect(**kw):
        seen["kw"] = kw
        if connect_fails is not None:
            raise connect_fails(OperationalError, ProgrammingError)
        return Conn()

    sql = types.SimpleNamespace(SQL=SQL, Identifier=Identifier)
    mod = types.SimpleNamespace(connect=connect, Error=Error, OperationalError=OperationalError,
                                ProgrammingError=ProgrammingError, sql=sql)
    return mod, sql


@posix_only
def test_the_real_probe_uses_the_real_connection_settings_and_the_contract_table(rec_dir, tmp_path, monkeypatch):
    """probe_database with the real conninfo.load_config and build_conninfo_params on a local database.xml,
    with server-side limits and all outcomes of probing sw_meta.datastore_singleton."""
    xml = _local_database_xml(tmp_path)
    from spoolwarden.enterprise.store import conninfo
    real = conninfo.build_conninfo_params(conninfo.load_config(xml), "helper_r")
    assert "connect_timeout" in real                     # required by the real connection settings

    def run(**kw):
        seen: dict = {}
        mod, sql = _fake_psycopg(seen, **kw)
        monkeypatch.setitem(sys.modules, "psycopg", mod)
        monkeypatch.setitem(sys.modules, "psycopg.sql", sql)
        return dm.probe_database(xml), seen

    (answer, note), seen = run(table_exists=True, has_row=True)
    assert answer == dm.DB_ROW
    kw = seen["kw"]
    assert {k: kw[k] for k in real if k != "connect_timeout"} == {k: v for k, v in real.items() if k != "connect_timeout"}
    assert kw["user"] == real["user"] and kw["connect_timeout"] == str(dm.DB_PROBE_TIMEOUT_S)
    assert "statement_timeout=5000" in kw["options"] and "lock_timeout=2000" in kw["options"]
    assert kw["keepalives"] == "1" and kw["autocommit"] is False
    (lookup_q, lookup_args), (read_q, _none) = seen["queries"]
    assert lookup_args == ("sw_meta.datastore_singleton",)
    assert read_q.idents[0].names == ("sw_meta", "datastore_singleton")
    assert seen["read_only"] is True and seen["closed"] and seen["rolled_back"]
    assert not any(isinstance(q, str) and q.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "CREATE"))
                   for q, _a in seen["queries"])

    op = lambda O, P: O("canceling statement due to lock timeout")        # noqa: E731
    denied = lambda O, P: P("permission denied for schema sw_meta")      # noqa: E731
    for kw_, want in (({"table_exists": False}, dm.DB_NO_ROW),
                      ({"table_exists": True, "has_row": False}, dm.DB_NO_ROW),
                      ({"connect_fails": lambda O, P: O("connection refused")}, dm.DB_NO_ANSWER),
                      ({"connect_fails": lambda O, P: TimeoutError("timeout")}, dm.DB_NO_ANSWER),
                      ({"connect_fails": lambda O, P: OSError("unreachable")}, dm.DB_NO_ANSWER),
                      ({"lookup_fails": op}, dm.DB_NO_ANSWER),                 # a lock wait cancelled: no answer
                      ({"lookup_fails": denied}, dm.DB_UNREADABLE),            # F6: answered, schema denied
                      ({"read_fails": op}, dm.DB_NO_ANSWER),
                      ({"read_fails": denied}, dm.DB_UNREADABLE),              # the table is there, not read
                      ({"table_exists": False, "read_fails": denied}, dm.DB_NO_ROW)):
        (answer, note), seen = run(**kw_)
        assert answer == want, (kw_, note)
        if "connect_fails" not in kw_:
            assert seen["closed"]
    # A programming error must propagate instead of looking like a database outage.
    with pytest.raises(RuntimeError):
        run(lookup_fails=lambda O, P: RuntimeError("bug"))
    # no settings and no client stay "does not answer"
    assert dm.probe_database(tmp_path / "missing.xml")[0] == dm.DB_NO_ANSWER
    monkeypatch.setitem(sys.modules, "psycopg", None)
    assert dm.probe_database(xml)[0] == dm.DB_NO_ANSWER


def test_a_remote_database_is_probed_on_the_primary_without_libpq_read_write_check(rec_dir, tmp_path, monkeypatch):
    """A remote layout's settings carry target_session_attrs=read-write, which libpq answers by refusing any
    session whose default_transaction_read_only is on (the probe's own option and sw_helper_r's role default). The
    probe asks for the primary instead; a local layout (no such key) is unchanged."""
    from spoolwarden.enterprise.store import conninfo
    xml = _local_database_xml(tmp_path)
    remote = {"host": "db.example.test", "port": "5432", "dbname": "sw", "user": "sw_helper_r", "sslmode": "verify-full",
              "target_session_attrs": "read-write", "connect_timeout": "5"}    # the shape conninfo gives a remote layout
    monkeypatch.setattr(conninfo, "build_conninfo_params", lambda cfg, role: dict(remote))
    seen: dict = {}
    mod, sql = _fake_psycopg(seen, table_exists=True, has_row=False)
    monkeypatch.setitem(sys.modules, "psycopg", mod)
    monkeypatch.setitem(sys.modules, "psycopg.sql", sql)
    assert dm.probe_database(xml)[0] == dm.DB_NO_ROW
    assert seen["kw"]["target_session_attrs"] == "primary" and "default_transaction_read_only=on" in seen["kw"]["options"]
    assert seen["kw"]["host"] == "db.example.test" and seen["read_only"] is True
    monkeypatch.setattr(conninfo, "build_conninfo_params", lambda cfg, role: {k: v for k, v in remote.items()
                                                                              if k != "target_session_attrs"})
    seen.clear()
    dm.probe_database(xml)
    assert "target_session_attrs" not in seen["kw"]


def test_the_cutover_query_composes_with_the_real_psycopg_sql():
    """With the real psycopg (where installed), the read query is built from the qualified identifier."""
    sql = pytest.importorskip("psycopg.sql")
    q = sql.SQL("SELECT EXISTS (SELECT 1 FROM {})").format(sql.Identifier(dm.SINGLETON_SCHEMA, dm.SINGLETON_NAME))
    assert dm.SINGLETON_TABLE == "sw_meta.datastore_singleton"
    assert "sw_meta" in repr(q) and "datastore_singleton" in repr(q)


@posix_only
def test_recompute_follows_database_xml_both_ways_and_never_leaves_the_three(rec_dir, tmp_path):
    no_row = lambda p: (dm.DB_NO_ROW, "no cutover table")    # noqa: E731
    assert dm.establish(probe=no_row).state.mode == dm.HOME
    xml = _db_xml(tmp_path)
    assert dm.establish(probe=no_row).state.mode == dm.HOME            # the first Action only writes an absent record
    out = dm.establish(recompute=True, probe=no_row)
    assert out.written and out.state.mode == dm.LEGACY_SPLIT and out.state.record.generation == 2
    xml.unlink()
    assert dm.establish(recompute=True, probe=no_row).state.mode == dm.HOME
    _db_xml(tmp_path)
    for mode in (dm.MIGRATING, dm.ENTERPRISE_PG, dm.RECOVERY_REQUIRED):
        rec = dm.Record(mode=mode, generation=9, earlier_mode=dm.LEGACY_SPLIT if mode == dm.MIGRATING else "")
        _write(rec)
        out = dm.establish(recompute=True, probe=no_row)
        assert not out.written and dm.read_mode().record == rec


def _record_lock_is_free() -> bool:
    import fcntl
    fd = os.open(dm.record_path().parent / dm.RECORD_LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


@posix_only
def test_the_facts_are_read_without_holding_the_record_lock(rec_dir, tmp_path):
    """A slow probe never holds the record lock, so other record writers do not time out."""
    _db_xml(tmp_path)
    free = []

    def probe(p):
        free.append(_record_lock_is_free())
        return dm.DB_NO_ROW, "no cutover row"
    out = dm.establish(probe=probe)
    assert free == [True] and out.written and out.state.mode == dm.LEGACY_SPLIT


@posix_only
def test_a_record_written_while_the_facts_were_read_is_respected(rec_dir, tmp_path):
    _db_xml(tmp_path)

    def probe(p):
        _write(dm.transition(None, dm.HOME))            # another writer, while the facts are read
        return dm.DB_ROW, "cutover row found"
    out = dm.establish(probe=probe)
    assert not out.written and dm.read_mode().mode == dm.HOME   # read again: a record exists, kept


@posix_only
def test_a_damaged_record_is_never_overwritten_by_root(rec_dir):
    dm.ensure_folder()
    dm.record_path().write_text("garbage", encoding="utf-8")
    out = dm.establish(recompute=True, probe=lambda p: (dm.DB_NO_ROW, ""))
    assert not out.written and dm.record_path().read_text(encoding="utf-8") == "garbage"


@posix_only
def test_verify_names_an_unfinished_restore_of_a_postgresql_hub(rec_dir, monkeypatch):
    _write(dm.Record(mode=dm.ENTERPRISE_PG, generation=4, system_identifier="7311", database_name="spoolwarden"))
    assert dm.verify()[0]
    held = f"{dm.REASONS[dm.RESTORE_INTERRUPTED]} The only way on is `sudo spoolwarden restore --resume`."
    monkeypatch.setattr(dm, "restore_held_text", lambda: held)
    ok, lines = dm.verify()
    assert not ok and f"restore: {held}" in lines, lines


# ---------------------------------------------------------------- lifecycle lines

@posix_only
@pytest.mark.parametrize("mode", [dm.ENTERPRISE_PG, dm.MIGRATING, dm.RECOVERY_REQUIRED])
def test_install_refuses_a_leftover_record_without_enterprise(rec_dir, tmp_path, monkeypatch, mode):
    rec = dm.Record(mode=mode, generation=4, earlier_mode=dm.HOME if mode == dm.MIGRATING else "")
    _write(rec)
    with pytest.raises(dm.LeftoverRecord, match="earlier installation"):
        dm.establish(probe=lambda p: (dm.DB_NO_ROW, ""))
    # modules apply: the first Action stops the apply with the reason and the command that clears it
    for prefix in ("FK_", "SPOOLWARDEN_"):
        monkeypatch.delenv(prefix + "NO_SYSTEMD", raising=False)
    monkeypatch.setattr(dm, "record_path", lambda: Path("/etc/spoolwarden-authority") / dm.RECORD_NAME)
    root = tmp_path / "sysroot"
    target = root / "etc" / "spoolwarden-authority"
    target.mkdir(parents=True)
    (target / dm.RECORD_NAME).write_bytes(dm.render(rec))
    with pytest.raises(apply.ApplyError, match="datastore clear"):
        apply.execute([Action("datastore_record"), Action("daemon_reload")], run=lambda c: None,
                      resources=tmp_path, root=root)
    assert (target / dm.RECORD_NAME).read_bytes() == dm.render(rec)        # untouched


@posix_only
def test_a_leftover_record_with_enterprise_installed_is_kept_not_refused(rec_dir, tmp_path):
    rec = dm.Record(mode=dm.ENTERPRISE_PG, generation=3)
    _write(rec)
    _db_xml(tmp_path)
    out = dm.establish(recompute=True, probe=lambda p: (dm.DB_ROW, ""))
    assert not out.written and out.state.record == rec


@posix_only
def test_clear_removes_only_a_leftover(rec_dir, tmp_path):
    _write(dm.Record(mode=dm.HOME))
    with pytest.raises(dm.DatastoreRefused):
        dm.clear_leftover()
    _write(dm.Record(mode=dm.ENTERPRISE_PG, generation=2))
    _db_xml(tmp_path)
    with pytest.raises(dm.DatastoreRefused, match="Enterprise is installed"):
        dm.clear_leftover()
    (tmp_path / "etc" / "enterprise" / "database.xml").unlink()
    assert dm.clear_leftover().mode == dm.ENTERPRISE_PG
    assert not dm.record_path().exists()


def _purge_line() -> str:
    """The authority line of uninstall.sh, checked to sit right after the purge's main `rm -rf` (inside the branch)."""
    lines = (SERVER.parent / "install" / "uninstall.sh").read_text(encoding="utf-8").splitlines()
    (i,) = [n for n, ln in enumerate(lines)
            if "spoolwarden-authority" in ln and "spoolwarden-authority-archive" not in ln
            and ln.strip().startswith("rm ")]
    from spoolwarden import hostlayout
    assert lines[i - 1].strip().startswith(f"rm -rf {hostlayout.ETC_DIR} {hostlayout.STATION_ETC_DIR}")
    opener = max(n for n, ln in enumerate(lines[:i]) if ln.startswith("if "))
    assert lines[opener] == 'if [ "$PURGE" -eq 1 ]; then'
    return lines[i].strip()


def test_purge_removes_the_authority_folder_inside_the_purge_branch_only():
    text = (SERVER.parent / "install" / "uninstall.sh").read_text(encoding="utf-8")
    removals = [ln for ln in text.splitlines()                   # the check before the purge only reads the folder
                if "spoolwarden-authority" in ln and "spoolwarden-authority-archive" not in ln
                and ln.strip().startswith("rm ")]
    assert len(removals) == 1
    assert _purge_line().startswith('rm -rf "${AUTHORITY_DIR:-/etc/spoolwarden-authority}"')


@posix_only
def test_purge_line_removes_the_folder_with_its_record_and_locks(tmp_path):
    import shutil
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("no bash")
    d = tmp_path / "spoolwarden-authority"
    d.mkdir()
    for name in (dm.RECORD_NAME, dm.TRANSITION_LOCK_NAME, dm.RECORD_LOCK_NAME):
        (d / name).write_text("x", encoding="utf-8")
    r = subprocess.run([bash, "-c", _purge_line()], env={**os.environ, "AUTHORITY_DIR": str(d)}, timeout=30)
    assert r.returncode == 0 and not d.exists()


# ---------------------------------------------------------------- modules apply wiring

def test_the_record_action_is_first_and_the_recompute_follows_enterprise_db():
    from fakes.hub_settings import NATIVE
    from spoolwarden import config, modules
    for mode in modules.MODES:
        cfg = modules.set_mode(config._merge(config.DEFAULTS, dict(NATIVE)), mode)
        if mode == "station":
            cfg["station"]["allow"] = ["inventory.example.lan"]      # station-only needs the server's address
        acts = apply.plan(cfg, resolve=lambda h: [h])
        kinds = [a.kind for a in acts]
        assert kinds[0] == "datastore_record" and kinds.count("datastore_record") == 1
        assert kinds.count("datastore_recompute") == 1
        r = kinds.index("datastore_recompute")
        assert r < kinds.index("daemon_reload") < kinds.index("enable")
        if "native_init" in kinds:
            assert kinds.index("native_init") > 0
        if "enterprise_db" in kinds:
            assert kinds.index("enterprise_db") < r


def test_enterprise_on_plan_keeps_the_recompute_after_enterprise_db():
    from fakes.hub_settings import NATIVE
    from spoolwarden import config, modules
    cfg = config._merge(config.DEFAULTS, {**NATIVE, "modules": {n: n in ("server", "enterprise") for n in modules.MODULES}})
    try:
        acts = apply.plan(cfg, resolve=lambda h: [h])
    except modules.ModuleError as e:
        pytest.skip(f"this module set is not valid here: {e}")
    kinds = [a.kind for a in acts]
    assert kinds[0] == "datastore_record" and kinds.index("native_init") > 0
    assert kinds.index("enterprise_db") < kinds.index("datastore_recompute") < kinds.index("daemon_reload")


@posix_only
def test_apply_writes_home_then_legacy_split_after_enterprise_appears(tmp_path, monkeypatch):
    for prefix in ("FK_", "SPOOLWARDEN_"):
        monkeypatch.delenv(prefix + "NO_SYSTEMD", raising=False)
    etc = tmp_path / "etc-fk"
    etc.mkdir()
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(etc))
    monkeypatch.setattr(dm, "seal_roots", lambda: (etc,))
    monkeypatch.setattr(dm, "probe_database", lambda p: (dm.DB_NO_ROW, "no cutover table"))
    root = tmp_path / "sysroot"
    rec = root / "etc" / "spoolwarden-authority" / dm.RECORD_NAME
    dm.forget_cache()
    apply.execute([Action("datastore_record")], run=lambda c: None, resources=tmp_path, root=root)
    assert dm.read_mode(rec).mode == dm.HOME
    (etc / "enterprise").mkdir()
    (etc / "enterprise" / "database.xml").write_text("<database/>", encoding="utf-8")
    apply.execute([Action("datastore_record"), Action("datastore_recompute")], run=lambda c: None,
                  resources=tmp_path, root=root)
    assert dm.read_mode(rec).mode == dm.LEGACY_SPLIT and dm.read_mode(rec).record.generation == 2


@posix_only
def test_the_recompute_never_refuses_and_only_the_first_action_does(tmp_path, monkeypatch):
    """The leftover refusal belongs to the first Action, before anything ran; the recompute late in
    the plan keeps the record. Both Actions have a hint that matches what to do."""
    from spoolwarden.apply import systemd_units
    calls = []
    monkeypatch.setattr(dm, "establish", lambda **kw: calls.append(kw) or dm.Outcome(dm.ModeState(dm.HOME)))
    ex = apply._Exec(lambda cmd: None, tmp_path, tmp_path / "root")
    ex.dry = False
    apply_executor._step(ex, Action("datastore_record", None))
    apply_executor._step(ex, Action("datastore_recompute", None))
    assert [(c["recompute"], c["refuse_leftover"]) for c in calls] == [(False, True), (True, False)]
    assert "datastore clear" in systemd_units._HINTS["datastore_record"]
    assert "datastore verify" in systemd_units._HINTS["datastore_recompute"]


@posix_only
def test_a_seal_on_this_machine_is_not_a_leftover_record(rec_dir, tmp_path):
    """A HOME machine with a seal: the first Action writes RECOVERY_REQUIRED (sealed_source); later applies keep it
    and do not call it a record from an earlier installation (so `clear` is not offered for it)."""
    store = tmp_path / "inv" / "inventory.db"
    store.parent.mkdir(parents=True)
    dm.seal_path(store).write_text("cutover-1", encoding="utf-8")
    out = dm.establish()
    assert out.state.mode == dm.RECOVERY_REQUIRED and out.state.reason == "sealed_source"
    assert not dm.establish().written                   # refuse_leftover=True: kept, no LeftoverRecord
    assert dm.establish(recompute=True, refuse_leftover=False).state.reason == "sealed_source"


def test_a_dry_run_writes_no_record(tmp_path, monkeypatch):
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    root = tmp_path / "sysroot"
    apply.execute([Action("datastore_record"), Action("datastore_recompute")], run=lambda c: None,
                  resources=tmp_path, root=root)
    assert not (root / "etc" / "spoolwarden-authority").exists()


@posix_only
def test_a_failed_record_write_stops_the_apply_with_its_reason(tmp_path, monkeypatch):
    from spoolwarden import safe_fs
    for prefix in ("FK_", "SPOOLWARDEN_"):
        monkeypatch.delenv(prefix + "NO_SYSTEMD", raising=False)
    etc = tmp_path / "etc-fk"
    etc.mkdir()
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(etc))
    monkeypatch.setattr(dm, "seal_roots", lambda: (etc,))
    monkeypatch.setattr(safe_fs, "fsync_dir", lambda p: (_ for _ in ()).throw(OSError(5, "Input/output error")))
    ran = []
    with pytest.raises(apply.ApplyError, match="database mode record"):
        apply.execute([Action("datastore_record"), Action("daemon_reload")], run=ran.append, resources=tmp_path,
                      root=tmp_path / "sysroot")
    assert ran == []                                    # nothing after the failed write ran


# ---------------------------------------------------------------- the transition lock

# a child process that tries the transition lock and prints what it got
CHILD = r"""
import os, sys, json
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from spoolwarden import datastore_mode as dm
d = Path(sys.argv[2])
dm.record_path = lambda: d / dm.RECORD_NAME
try:
    lock = dm.take_transition_lock()
    print(json.dumps({"got": True, "inherited": lock.inherited}))
except dm.TransitionBusy:
    print(json.dumps({"got": False}))
"""


def _child(rec_dir, *, env=None, pass_fds=(), close_fds=True):
    import json
    r = subprocess.run([sys.executable, "-c", CHILD, str(SERVER), str(rec_dir)], capture_output=True, text=True,
                       env=env if env is not None else {k: v for k, v in os.environ.items()
                                                        if k != dm.TRANSITION_FD_ENV},
                       pass_fds=pass_fds, close_fds=close_fds, timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1])


@posix_only
def test_the_transition_lock_is_taken_without_waiting(rec_dir):
    with dm.transition_lock() as held:
        assert held.fd >= 0 and not os.get_inheritable(held.fd)
        t = time.monotonic()
        assert _child(rec_dir) == {"got": False}        # another process: refused at once, never waits
        assert time.monotonic() - t < 30
        assert dm.TRANSITION_FD_ENV not in os.environ
        with pytest.raises(dm.TransitionBusy):
            dm.take_transition_lock()                   # a second open in this process is refused too
    assert _child(rec_dir)["got"] is True               # free again once released
    assert oct(os.stat(dm.transition_lock_path()).st_mode & 0o777) == oct(dm.LOCK_MODE)


@posix_only
def test_a_named_root_child_inherits_the_lock(rec_dir):
    with dm.transition_lock() as held:
        env, fds = held.child_args()
        assert _child(rec_dir, env=env, pass_fds=fds) == {"got": True, "inherited": True}
        # the parent still holds it afterwards: a third process is refused
        assert _child(rec_dir) == {"got": False}


@posix_only
def test_the_lock_is_closed_for_every_other_child(rec_dir):
    with dm.transition_lock() as held:
        env, _fds = held.child_args()
        # the environment names the descriptor, but the child was not given it: it does not hold the lock
        assert _child(rec_dir, env=env) == {"got": False}
        # a child that keeps every inheritable descriptor (close_fds=False) still does not get it: O_CLOEXEC
        assert _child(rec_dir, env=env, close_fds=False) == {"got": False}
        # a shell child with the descriptor closed explicitly (`{fd}>&-`) holds nothing either
        import shutil
        bash = shutil.which("bash")
        if bash:
            script = (f'exec {held.shell_close()}; '
                      f'[ -e /proc/$$/fd/{held.fd} ] && echo OPEN || echo CLOSED')
            r = subprocess.run([bash, "-c", script], capture_output=True, text=True, pass_fds=(held.fd,), timeout=30)
            assert r.stdout.strip() == "CLOSED"


@posix_only
def test_a_forged_descriptor_is_not_taken_for_the_lock(rec_dir, tmp_path):
    other = os.open(tmp_path / "not-the-lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        env = {**os.environ, dm.TRANSITION_FD_ENV: str(other)}
        with dm.transition_lock():
            assert _child(rec_dir, env=env, pass_fds=(other,)) == {"got": False}
    finally:
        os.close(other)


# ---------------------------------------------------------------- the freeze helpers

def test_the_freeze_lists_its_own_units_with_both_inventory_units():
    from spoolwarden import hostlayout as h
    units = dm.freeze_units()
    for u in (h.HUB_UNIT, h.WEB_UNIT, h.INVENTORY_UNIT, h.MOONRAKER_INVENTORY_UNIT, h.STATION_UNIT,
              h.SETUP_SOCKET_UNIT, h.BUILD_PATH, h.STATION_PAIR_PATH, h.STATION_OTA_PATH):
        assert u in units
    assert all(t in units for t in h.UNIT_FILES if t.endswith(".timer"))


def test_stop_units_reports_what_is_still_active():
    ran = []
    left = dm.stop_units(["a.service", "b.timer"], ran.append, lambda u: u == "b.timer")
    assert ran == [["systemctl", "stop", "a.service"], ["systemctl", "stop", "b.timer"]] and left == ["b.timer"]


@posix_only
def test_open_handles_inside_finds_a_descriptor_in_a_store_folder(tmp_path):
    proc = tmp_path / "proc"
    store = tmp_path / "state"
    store.mkdir()
    fd_dir = proc / "4242" / "fd"
    fd_dir.mkdir(parents=True)
    (fd_dir / "3").symlink_to(store / ".inventory.db.tmp")      # a temporary file before its rename is caught
    (fd_dir / "4").symlink_to(tmp_path / "elsewhere.log")
    (proc / "self").mkdir()
    assert dm.open_handles_inside([store], proc_root=proc) == [(4242, str(store / ".inventory.db.tmp"))]


@posix_only
def test_enter_migrating_needs_the_held_lock_and_keeps_the_earlier_mode(rec_dir):
    _write(dm.transition(None, dm.LEGACY_SPLIT))
    with dm.transition_lock() as lock:
        rec = dm.enter_migrating(lock)
    assert (rec.mode, rec.earlier_mode, rec.generation) == (dm.MIGRATING, dm.LEGACY_SPLIT, 2)
    released = dm.TransitionLock(-1)
    with pytest.raises(dm.TransitionBusy):
        dm.enter_migrating(released)


def test_no_command_moves_an_installation_to_migrating_or_enterprise_pg():
    """enter_migrating has one caller, the conversion's freeze (D474.1), and nothing but it writes MIGRATING or
    ENTERPRISE_PG."""
    root = SERVER / "spoolwarden"
    callers = [p for p in root.rglob("*.py") if "enter_migrating(" in p.read_text(encoding="utf-8", errors="replace")
               and p.name != "datastore_mode.py"]
    assert callers == [root / "enterprise" / "store" / "conversion_freeze.py"]
    text = (root / "datastore_mode.py").read_text(encoding="utf-8")
    assert "transition(rec, MIGRATING" in text and text.count("transition(rec, MIGRATING") == 1
    assert "transition(rec, ENTERPRISE_PG" not in text and "transition(cur, ENTERPRISE_PG" not in text


# ---------------------------------------------------------------- check-start

@posix_only
def test_check_start_with_migrating_and_a_free_lock_restores_the_earlier_mode(rec_dir):
    _write(dm.Record(mode=dm.MIGRATING, earlier_mode=dm.LEGACY_SPLIT, generation=5))
    status, line = dm.check_start(probe=lambda p: (dm.DB_NO_ROW, ""))
    assert status == 0 and "LEGACY_SPLIT restored" in line
    state = dm.read_mode()
    assert (state.mode, state.record.generation, state.record.earlier_mode) == (dm.LEGACY_SPLIT, 6, "")


@posix_only
def test_check_start_leaves_migrating_while_the_migration_holds_the_lock(rec_dir):
    rec = dm.Record(mode=dm.MIGRATING, earlier_mode=dm.HOME, generation=5)
    _write(rec)
    with dm.transition_lock():
        status, line = dm.check_start()
    assert status == 0 and "left as it is" in line and dm.read_mode().record == rec


@posix_only
def test_check_start_past_the_point_of_no_return_leaves_recovery_required(rec_dir, monkeypatch):
    _write(dm.Record(mode=dm.MIGRATING, earlier_mode=dm.LEGACY_SPLIT, generation=5))
    monkeypatch.setattr(dm, "past_point_of_no_return", lambda rec: True)
    dm.check_start()
    assert dm.read_mode().mode == dm.RECOVERY_REQUIRED


@posix_only
def test_check_start_writes_an_absent_record_and_never_fails(rec_dir, monkeypatch):
    assert dm.check_start(probe=lambda p: (dm.DB_NO_ROW, ""))[0] == 0
    assert dm.read_mode().mode == dm.HOME
    os.unlink(dm.record_path())
    monkeypatch.setattr(dm, "gather_facts", lambda **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    status, line = dm.check_start()
    assert status == 0 and "boom" in line and not dm.record_path().exists()


@posix_only
def test_check_start_keeps_a_leftover_record_instead_of_refusing(rec_dir):
    rec = dm.Record(mode=dm.ENTERPRISE_PG, generation=2)
    _write(rec)
    assert dm.check_start()[0] == 0 and dm.read_mode().record == rec


# ---------------------------------------------------------------- seals

def test_a_seal_sits_beside_its_store(tmp_path):
    store = tmp_path / "state" / "inventory.db"
    assert dm.seal_path(store) == tmp_path / "state" / "inventory.db.moved-to-postgresql"
    assert not dm.is_sealed(store)
    store.parent.mkdir()
    dm.seal_path(store).write_text("cutover-7\n", encoding="utf-8")
    assert dm.is_sealed(store) and dm.read_seal(store) == "cutover-7"


def test_find_seals_counts_a_seal_that_is_a_folder_or_a_link(tmp_path):
    """Anything at a seal's name counts, a folder and a link to a folder included."""
    state = tmp_path / "state"
    (state / "a.db.moved-to-postgresql").mkdir(parents=True)
    target = tmp_path / "elsewhere"
    target.mkdir()
    found = [state / "a.db.moved-to-postgresql"]
    try:
        os.symlink(target, state / "b.db.moved-to-postgresql", target_is_directory=True)
        found.append(state / "b.db.moved-to-postgresql")
    except (OSError, NotImplementedError):
        pass                                            # no links here (Windows without the right): the folder case
    assert dm.find_seals([state]) == sorted(found)


def test_find_seals_walks_below_the_roots_without_following_links(tmp_path):
    deep = tmp_path / "state" / "printers" / "SER1"
    deep.mkdir(parents=True)
    (deep / "mapping.xml.moved-to-postgresql").write_text("c", encoding="utf-8")
    assert dm.find_seals([tmp_path / "state", tmp_path / "missing"]) == [deep / "mapping.xml.moved-to-postgresql"]


# ---------------------------------------------------------------- the amended port and the refusal class

def test_the_storage_backend_must_agree_with_the_mode():
    allowed = {(m, b) for m in dm.MODES for b in ("sqlite", "postgresql") if dm.storage_backend_allowed(m, b)}
    assert allowed == {(dm.HOME, "sqlite"), (dm.LEGACY_SPLIT, "sqlite"), (dm.LEGACY_SPLIT, "postgresql"),
                       (dm.ENTERPRISE_PG, "postgresql")}
    from spoolwarden.core.hooks import DefaultStorageProvider, StorageProvider
    assert "datastore_mode" in (StorageProvider.__doc__ or "")
    assert isinstance(DefaultStorageProvider(), StorageProvider)        # the port's shape is unchanged


def test_datastore_refused_is_its_own_class_outside_the_store_package():
    from spoolwarden.storage import StorageError
    e = dm.DatastoreRefused("migrating", "generation 3", mode=dm.MIGRATING)
    assert not isinstance(e, (RuntimeError, ValueError, StorageError, OSError))
    assert e.reason == "migrating" and "maintenance" in str(e) and e.action
    assert not dm.DatastoreRefused.__module__.startswith("spoolwarden.enterprise.store")
    assert set(dm.REASONS) >= {"record_missing", "record_unreadable", "identity_mismatch", "stale_dataset",
                               "sealed_source", "migrating"}


# ---------------------------------------------------------------- Windows: HOME fixed in code

@pytest.mark.skipif(POSIX, reason="the Windows Hub only")
def test_windows_reads_home_and_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(dm, "record_path", lambda: tmp_path / "authority" / dm.RECORD_NAME)
    state = dm.read_mode()
    assert state.ok and state.mode == dm.HOME
    assert dm.establish(recompute=True).state.mode == dm.HOME
    assert dm.check_start() == (0, "Windows: HOME is fixed in code")
    assert not (tmp_path / "authority").exists()
    apply.execute([Action("datastore_record"), Action("datastore_recompute")], run=lambda c: None,
                  resources=tmp_path, root=tmp_path / "sysroot")
    assert not (tmp_path / "sysroot" / "etc").exists()


def test_windows_mode_is_fixed_whatever_the_record_says(tmp_path, monkeypatch):
    monkeypatch.setattr(dm, "windows", lambda: True)
    monkeypatch.setattr(dm, "record_path", lambda: tmp_path / "nothing-here.xml")
    assert dm.read_mode().mode == dm.HOME and dm.read_mode().ok


# ---------------------------------------------------------------- the `datastore` CLI

@posix_only
def test_datastore_show_prints_the_mode_and_the_reason(rec_dir, capsys):
    from spoolwarden import cli
    assert cli.main(["datastore", "show"]) == 1
    out = capsys.readouterr().out
    assert "RECOVERY_REQUIRED" in out and "record_missing" in out and "modules apply" in out
    _write(dm.transition(None, dm.LEGACY_SPLIT))
    assert cli.main(["datastore", "show"]) == 0
    assert "LEGACY_SPLIT" in capsys.readouterr().out


@posix_only
def test_datastore_verify_and_check_start_need_root(rec_dir, monkeypatch, capsys):
    from spoolwarden import cli, output
    from spoolwarden.cli import context
    monkeypatch.setattr(context, "_require_root", lambda: False)
    assert cli.main(["datastore", "verify"]) == output.NEEDS_SUDO
    assert cli.main(["datastore", "check-start"]) == 0                  # never fails the boot, writes nothing
    assert not dm.record_path().exists()


@posix_only
def test_datastore_verify_reports_a_record_the_root_rules_disagree_with(rec_dir, tmp_path, monkeypatch, capsys):
    from spoolwarden import cli
    from spoolwarden.cli import context
    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(dm, "probe_database", lambda p: (dm.DB_NO_ROW, ""))
    _write(dm.transition(None, dm.HOME))
    assert cli.main(["datastore", "verify"]) == 0
    _db_xml(tmp_path)
    assert cli.main(["datastore", "verify"]) == 1
    assert "the root rules give LEGACY_SPLIT" in capsys.readouterr().out
    assert dm.read_mode().mode == dm.HOME                               # verify writes nothing


@posix_only
def test_datastore_check_start_command_restores_a_dead_migration(rec_dir, monkeypatch, capsys):
    from spoolwarden import cli
    from spoolwarden.cli import context
    monkeypatch.setattr(context, "_require_root", lambda: True)
    _write(dm.Record(mode=dm.MIGRATING, earlier_mode=dm.HOME, generation=2))
    assert cli.main(["datastore", "check-start"]) == 0
    assert dm.read_mode().mode == dm.HOME and "HOME restored" in capsys.readouterr().out


@posix_only
def test_the_wrapper_runs_datastore_as_root(tmp_path):
    import shutil
    if shutil.which("bash") is None:
        pytest.skip("no bash")
    from test_cli_wrapper_routing import _route
    for args in (["datastore", "show"], ["datastore", "verify"], ["datastore", "check-start"],
                 ["datastore", "revalidate"], ["datastore", "clear", "--yes"]):
        assert _route(tmp_path, args) == "AS-ROOT " + " ".join(args)


# ---------------------------------------------------------------- readable by every account

@posix_only
def test_the_record_and_its_folder_are_readable_by_any_account_and_hold_no_secret(rec_dir):
    """The five accounts (Hub, web, inventory, the printer inventory listener, station) are "other" to a root-owned
    0755 folder and 0644 file: read and search bits for others are what each of them uses. The run as each real
    account needs an installed fixture with those users."""
    _write(dm.transition(None, dm.HOME))
    assert os.stat(rec_dir).st_mode & 0o005 == 0o005
    assert os.stat(dm.record_path()).st_mode & 0o004 == 0o004
    assert os.stat(dm.record_path()).st_mode & 0o022 == 0                 # nobody but the owner writes it
    text = dm.record_path().read_text(encoding="utf-8").lower()
    assert "password" not in text and "secret" not in text and "key" not in text


@posix_only
@pytest.mark.skipif(not (POSIX and os.geteuid() == 0), reason="needs root and the five service accounts")
def test_each_service_account_reads_the_record(rec_dir):
    import pwd
    import shutil
    from spoolwarden import hostlayout
    accounts = [config.KIT_USER, config.WEB_USER, hostlayout.INVENTORY_USER, hostlayout.STATION_USER]
    present = [a for a in accounts if _has_user(pwd, a)]
    if len(present) < len(accounts) or shutil.which("runuser") is None:
        pytest.skip("the service accounts are not installed here")
    _write(dm.transition(None, dm.HOME))
    for a in present:
        r = subprocess.run(["runuser", "-u", a, "--", "cat", str(dm.record_path())], capture_output=True, timeout=30)
        assert r.returncode == 0 and b"<mode>HOME</mode>" in r.stdout, a


def _has_user(pwd, name: str) -> bool:
    try:
        pwd.getpwnam(name)
        return True
    except KeyError:
        return False


@posix_only
def test_a_cutover_table_root_cannot_read_writes_recovery_required_with_its_reason(rec_dir, tmp_path):
    """The database answers and has the cutover table, but reading it fails: RECOVERY_REQUIRED, reason
    cutover_unreadable; a refused connection or a timeout stays "does not answer" (LEGACY_SPLIT)."""
    _db_xml(tmp_path)
    out = dm.establish(probe=lambda p: (dm.DB_UNREADABLE, "cutover_unreadable: the cutover table exists but was not "
                                                             "read (PermissionError)"))
    assert out.written and out.state.mode == dm.RECOVERY_REQUIRED and "reason cutover_unreadable" in out.message
    assert "cutover_unreadable" in dm.REASONS and dm.ACTIONS["cutover_unreadable"]
    os.unlink(dm.record_path())
    out = dm.establish(probe=lambda p: (dm.DB_NO_ANSWER, "the database did not answer (TimeoutError)"))
    assert out.state.mode == dm.LEGACY_SPLIT and "cutover_unreadable" not in out.message
    # the recompute of a LEGACY_SPLIT record moves to RECOVERY_REQUIRED when the table turns unreadable
    out = dm.establish(recompute=True, probe=lambda p: (dm.DB_UNREADABLE, "cutover_unreadable"))
    assert out.written and out.state.mode == dm.RECOVERY_REQUIRED


# ---------------------------------------------------------------- the reason field, revalidate, verify

def test_the_reason_field_is_checksummed_and_only_with_recovery_required():
    rec = dm.Record(mode=dm.RECOVERY_REQUIRED, reason="cutover_row", generation=3)
    assert dm.parse(dm.render(rec)) == rec and b"<reason>cutover_row</reason>" in dm.render(rec)
    tampered = dm.render(rec).replace(b"cutover_row", b"sealed_source")
    with pytest.raises(dm.RecordDamaged, match="checksum"):
        dm.parse(tampered)
    for bad in (dm.Record(mode=dm.HOME, reason="cutover_row"), dm.Record(mode=dm.RECOVERY_REQUIRED, reason="other")):
        data = dm.render(bad)
        with pytest.raises(dm.RecordDamaged, match="reason"):
            dm.parse(data)
    assert dm.transition(rec, dm.LEGACY_SPLIT).reason == ""


@pytest.mark.parametrize("facts,want", [
    (dm.Facts(seals=(Path("x.moved-to-postgresql"),)), (dm.RECOVERY_REQUIRED, "sealed_source")),
    (dm.Facts(enterprise_installed=True, database=dm.DB_ROW), (dm.RECOVERY_REQUIRED, "cutover_row")),
    (dm.Facts(enterprise_installed=True, database=dm.DB_UNREADABLE), (dm.RECOVERY_REQUIRED, "cutover_unreadable")),
    (dm.Facts(enterprise_installed=True, database=dm.DB_NO_ANSWER), (dm.LEGACY_SPLIT, "")),
    (dm.Facts(), (dm.HOME, "")),
    (dm.Facts(unreadable="denied"), (None, "")),
])
def test_decide_root_gives_the_reason_with_recovery_required(facts, want):
    assert dm.decide_root(facts) == want


@posix_only
@pytest.mark.parametrize("answer,reason", [(dm.DB_ROW, "cutover_row"), (dm.DB_UNREADABLE, "cutover_unreadable")])
def test_readers_report_the_reason_root_wrote(rec_dir, tmp_path, answer, reason):
    _db_xml(tmp_path)
    out = dm.establish(probe=lambda p: (answer, "note"))
    assert out.written and f"reason {reason}" in out.message
    dm.forget_cache()
    state = dm.read_mode()
    assert state.mode == dm.RECOVERY_REQUIRED and state.reason == reason and state.record.reason == reason
    assert "revalidate" in state.action or "verify" in state.action
    assert any(reason in ln for ln in dm.show_lines(state))


@posix_only
def test_revalidate_leaves_recovery_required_only_for_a_file_mode(rec_dir, tmp_path):
    _db_xml(tmp_path)
    dm.establish(probe=lambda p: (dm.DB_UNREADABLE, "cutover_unreadable: denied"))
    assert dm.read_mode().mode == dm.RECOVERY_REQUIRED
    with pytest.raises(dm.DatastoreRefused, match="still give RECOVERY_REQUIRED"):
        dm.revalidate(probe=lambda p: (dm.DB_UNREADABLE, "denied"))
    with pytest.raises(dm.DatastoreRefused, match="still give RECOVERY_REQUIRED"):
        dm.revalidate(probe=lambda p: (dm.DB_ROW, "cutover row found"))
    assert dm.read_mode().record.generation == 1                      # refused: nothing written
    out = dm.revalidate(probe=lambda p: (dm.DB_NO_ROW, "no cutover row"))
    assert out.written and out.state.mode == dm.LEGACY_SPLIT and out.state.record.generation == 2
    assert out.state.record.reason == ""
    with pytest.raises(dm.DatastoreRefused, match="only RECOVERY_REQUIRED"):
        dm.revalidate(probe=lambda p: (dm.DB_NO_ROW, ""))             # LEGACY_SPLIT is not re-validated


@posix_only
def test_revalidate_refuses_while_a_seal_exists_and_never_writes_the_database_modes(rec_dir, tmp_path):
    store = tmp_path / "inv" / "inventory.db"
    store.parent.mkdir(parents=True)
    seal = dm.seal_path(store)
    seal.write_text("cutover-1", encoding="utf-8")
    dm.establish()
    with pytest.raises(dm.DatastoreRefused, match="still give RECOVERY_REQUIRED"):
        dm.revalidate()
    seal.unlink()
    assert dm.revalidate().state.mode == dm.HOME
    for mode in (dm.MIGRATING, dm.ENTERPRISE_PG):
        _write(dm.Record(mode=mode, generation=5, earlier_mode=dm.HOME if mode == dm.MIGRATING else ""))
        with pytest.raises(dm.DatastoreRefused):
            dm.revalidate()
        assert dm.read_mode().mode == mode


@posix_only
def test_revalidate_a_damaged_record_and_refuse_a_missing_one(rec_dir):
    with pytest.raises(dm.DatastoreRefused, match="no record"):
        dm.revalidate()
    dm.ensure_folder()
    dm.record_path().write_text("garbage", encoding="utf-8")
    assert dm.revalidate().state.mode == dm.HOME


@posix_only
def test_verify_prints_the_facts_for_recovery_required_and_names_revalidate(rec_dir, tmp_path, monkeypatch, capsys):
    from spoolwarden import cli
    from spoolwarden.cli import context
    monkeypatch.setattr(context, "_require_root", lambda: True)
    _db_xml(tmp_path)
    monkeypatch.setattr(dm, "probe_database", lambda p: (dm.DB_UNREADABLE, "cutover_unreadable: denied"))
    dm.establish()
    assert cli.main(["datastore", "verify"]) == 1
    out = capsys.readouterr().out
    assert "seals: none" in out and "database: cutover_unreadable (cutover_unreadable: denied)" in out
    assert "the root rules give RECOVERY_REQUIRED (cutover_unreadable)" in out
    assert "sudo spoolwarden datastore verify` shows" not in out.split("the root rules give")[1]
    monkeypatch.setattr(dm, "probe_database", lambda p: (dm.DB_NO_ROW, "no cutover row"))
    assert cli.main(["datastore", "verify"]) == 1
    out = capsys.readouterr().out
    assert "database: no_row (no cutover row)" in out and "fix: sudo spoolwarden datastore revalidate" in out
    assert dm.read_mode().mode == dm.RECOVERY_REQUIRED                 # verify writes nothing
    assert cli.main(["datastore", "revalidate"]) == 0
    assert dm.read_mode().mode == dm.LEGACY_SPLIT and "LEGACY_SPLIT written" in capsys.readouterr().out
    assert cli.main(["datastore", "revalidate"]) == 1                  # nothing left to re-validate


@posix_only
def test_check_start_with_the_demo_on_exits_0_and_writes_nothing(rec_dir, monkeypatch, capsys):
    """With the demo on, check-start prints one line, exits 0 and writes no host record."""
    from spoolwarden import cli, demo
    from spoolwarden.cli import context
    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(demo, "is_on", lambda: True)
    assert cli.main(["datastore", "check-start"]) == 0
    assert "the demo is on" in capsys.readouterr().out and not dm.record_path().exists()
    status, line = dm.check_start(probe=lambda p: (dm.DB_NO_ROW, ""))
    assert status == 0 and "demo" in line and not dm.record_path().exists()
    _write(dm.Record(mode=dm.MIGRATING, earlier_mode=dm.HOME, generation=2))
    assert cli.main(["datastore", "check-start"]) == 0 and dm.read_mode().mode == dm.MIGRATING


# ---------------------------------------------------------------- recovery and seal handling

@posix_only
@pytest.mark.parametrize("answer", [dm.DB_ROW, dm.DB_UNREADABLE])
def test_revalidate_refuses_when_the_database_does_not_answer(rec_dir, tmp_path, monkeypatch, capsys, answer):
    """A cutover_row or cutover_unreadable record is never left while the database does not answer: the
    fallback (LEGACY_SPLIT) is for the boot, never for the manual way out. verify says why, not `revalidate`."""
    from spoolwarden import cli
    from spoolwarden.cli import context
    _db_xml(tmp_path)
    dm.establish(probe=lambda p: (answer, "note"))
    rec = dm.read_mode().record
    with pytest.raises(dm.DatastoreRefused, match="the database must answer"):
        dm.revalidate(probe=lambda p: (dm.DB_NO_ANSWER, "the database did not answer (OperationalError)"))
    dm.forget_cache()
    assert dm.read_mode().record == rec                                  # nothing written
    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(dm, "probe_database", lambda p: (dm.DB_NO_ANSWER, "the database did not answer"))
    assert cli.main(["datastore", "verify"]) == 1
    out = capsys.readouterr().out
    assert "revalidate refuses: the database must answer" in out and "fix: sudo spoolwarden datastore revalidate" not in out
    assert cli.main(["datastore", "revalidate"]) == 1 and dm.read_mode().record == rec


@posix_only
def test_a_damaged_record_with_enterprise_is_not_revalidated_without_an_answer(rec_dir, tmp_path):
    _db_xml(tmp_path)
    dm.ensure_folder()
    dm.record_path().write_text("garbage", encoding="utf-8")
    with pytest.raises(dm.DatastoreRefused, match="the database must answer"):
        dm.revalidate(probe=lambda p: (dm.DB_NO_ANSWER, "down"))
    assert dm.record_path().read_text(encoding="utf-8") == "garbage"
    assert dm.revalidate(probe=lambda p: (dm.DB_NO_ROW, "no cutover row")).state.mode == dm.LEGACY_SPLIT


@posix_only
def test_a_sealed_store_shows_the_contract_action_and_a_sealed_record_its_own(rec_dir, tmp_path, monkeypatch,
                                                                                capsys):
    """The store guard's sealed_source action is the contract's; the record's state, its refusal, `revalidate`
    and verify name verify and revalidate, never the store-guard text."""
    guard = dm.ACTIONS["sealed_source"]
    assert "verified target" in dm.ModeState(dm.HOME, "sealed_source").action
    assert dm.DatastoreRefused("sealed_source").action == guard
    rec = dm.Record(mode=dm.RECOVERY_REQUIRED, reason="sealed_source")
    state = dm._state_of(rec)
    assert state.reason == "sealed_source" and "datastore verify" in state.action and "revalidate" in state.action
    assert state.refusal().action == state.action == dm.RECORD_ACTIONS["sealed_source"]
    # a HOME machine with a seal: the record, revalidate's refusal and verify's fix line
    from spoolwarden import cli
    from spoolwarden.cli import context
    store = tmp_path / "inv" / "inventory.db"
    store.parent.mkdir(parents=True)
    dm.seal_path(store).write_text("cutover-1", encoding="utf-8")
    dm.establish()
    assert dm.read_mode().refusal().action == dm.RECORD_ACTIONS["sealed_source"]
    with pytest.raises(dm.DatastoreRefused) as e:
        dm.revalidate()
    assert e.value.action == dm.RECORD_ACTIONS["sealed_source"]
    monkeypatch.setattr(context, "_require_root", lambda: True)
    assert cli.main(["datastore", "verify"]) == 1
    assert cli.main(["datastore", "revalidate"]) == 1
    cap = capsys.readouterr()
    text = cap.out + cap.err
    assert f"fix: {dm.RECORD_ACTIONS['sealed_source']}" in text and guard not in text


@posix_only
def test_clear_refuses_a_sealed_source_record_and_the_cli_agrees(rec_dir, tmp_path, monkeypatch, capsys):
    """`clear` uses the apply's leftover test: a record written for a seal on this machine is not removed."""
    from spoolwarden import cli
    from spoolwarden.cli import context
    _write(dm.Record(mode=dm.RECOVERY_REQUIRED, reason="sealed_source", generation=2))
    with pytest.raises(dm.DatastoreRefused, match="seal on this machine"):
        dm.clear_leftover()
    monkeypatch.setattr(context, "_require_root", lambda: True)
    assert cli.main(["datastore", "clear", "--yes"]) == 1
    cap = capsys.readouterr()
    assert "nothing to clear" in cap.err + cap.out
    assert dm.record_path().exists()
    _write(dm.Record(mode=dm.RECOVERY_REQUIRED, generation=3))
    assert cli.main(["datastore", "clear", "--yes"]) == 0 and not dm.record_path().exists()


@posix_only
def test_an_interrupted_migration_writes_its_reason_and_revalidate_refuses_it(rec_dir, monkeypatch):
    """Past the point of no return check-start writes RECOVERY_REQUIRED (migration_interrupted), which only the
    migration's recovery leaves."""
    monkeypatch.setattr(dm, "past_point_of_no_return", lambda rec: True)
    _write(dm.Record(mode=dm.MIGRATING, earlier_mode=dm.LEGACY_SPLIT, generation=4))
    assert dm.check_start()[0] == 0
    state = dm.read_mode()
    assert state.mode == dm.RECOVERY_REQUIRED and state.reason == "migration_interrupted"
    assert "migration_interrupted" in dm.RECORD_REASONS and "migration" in state.action
    with pytest.raises(dm.DatastoreRefused, match="point of no return"):
        dm.revalidate(probe=lambda p: (dm.DB_NO_ROW, ""))
    assert dm.read_mode().record == state.record


def test_a_folder_seal_at_the_deepest_level_is_found(tmp_path):
    """A folder seal exactly at the scan's depth limit is found, like a file seal there."""
    deep = tmp_path.joinpath(*[f"d{i}" for i in range(dm.SEAL_SCAN_MAX_DEPTH)])
    (deep / "f.db.moved-to-postgresql").mkdir(parents=True)
    (deep / "g.db.moved-to-postgresql").write_text("c", encoding="utf-8")
    (deep / "below" / "h.db.moved-to-postgresql").mkdir(parents=True)
    assert dm.find_seals([tmp_path]) == [deep / "f.db.moved-to-postgresql", deep / "g.db.moved-to-postgresql"]


@posix_only
def test_check_start_names_restore_resume_while_a_restore_is_open(rec_dir, monkeypatch):
    from spoolwarden.enterprise.store.restore import journal, situation

    # as root finds a restore that both words go on with: which word does is asked of the databases
    both = situation.Verdict((situation.RESUME, situation.ABANDON))
    monkeypatch.setattr(situation, "decide_now", lambda *_a: both)

    assert dm._RESTORE_JOURNAL_NAME == journal.NAME
    _write(dm.Record(mode=dm.HOME, generation=1))
    assert "restore --resume" not in dm.check_start()[1]
    (rec_dir / journal.NAME).write_text("open", encoding="utf-8")
    status, line = dm.check_start()
    assert status == 0 and "restore --resume" in line

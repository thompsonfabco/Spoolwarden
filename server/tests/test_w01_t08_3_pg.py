"""Refusal and recovery of the restore of a Hub on PostgreSQL (T08-3, AT08-4 and AT08-5): real archives, the real
restore of the command line, real databases and files. The stand-ins are the root account, the stopped services, the
closed command and the moment a failure happens."""
from __future__ import annotations

import contextlib
import dataclasses
import os
import socket
import uuid
import zipfile
from types import SimpleNamespace

import pytest

from spoolwarden import backup as backup_mod, backup_crypt, config, datastore_mode as dm, perms, safe_fs
from spoolwarden.backup import archive, policy
from spoolwarden.cli import cmd_backup
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import conninfo
from spoolwarden.enterprise.store.restore import bound_live, bound_run, command, files, key_check, swap, target
from spoolwarden.enterprise.store.restore import journal as restore_journal
from spoolwarden.enterprise.store import datastore_rebind
from spoolwarden.import_adapters import core
from spoolwarden.plugins.print_management import admission_anchor

pytestmark = [pytest.mark.datastore_record,     # the epg fixture binds a record of its own
              pytest.mark.skipif(not safe_fs.supported(), reason="the files are restored on a Linux Hub only")]

ETC, STATE, WEB, STATION = (name for name, _folder in policy.roots())    # the four folders as an archive names them
PASSWORD = "Backup passphrase of the test 1!"    # opens every archive made here
OTHER_KEY = "B" * 43 + "="    # a master key that is not the one the Hub sealed with
OLD_PAIR = {"cert.pem": b"old-cert", "key.pem": b"old-key"}    # what the backup holds
NEW_PAIR = {"cert.pem": b"new-cert", "key.pem": b"new-key"}    # what the Hub has had since
DATABASE_XML = "enterprise/database.xml"    # the destination's settings, below etc
# marks the database from before a restore: made after the backup, so no restored database has it
_SINCE = "CREATE SCHEMA since_backup"


@pytest.fixture
def hub(epg, tmp_path, monkeypatch):
    """A bound Hub with host files, ready to be backed up with `make()` and restored with `restore()`."""
    psycopg = pytest.importorskip("psycopg")

    def raw(name, autocommit=True, user="postgres"):
        return psycopg.connect(epg.cluster.conninfo(dbname=name, user=user), autocommit=autocommit)

    monkeypatch.setattr(helper_client, "root_process", lambda: True)
    monkeypatch.setattr(admission_anchor, "_trusted_owner", os.geteuid)
    monkeypatch.setattr(perms, "apply", lambda name, fd, *a, **k: os.fchmod(fd, 0o640))
    etc = config.paths().etc
    etc.mkdir(parents=True, exist_ok=True)
    etc.chmod(0o755)
    roots = {ETC: etc, **{name: tmp_path / "host" / name for name in (STATE, WEB, STATION)}}
    for folder in roots.values():
        folder.mkdir(parents=True, exist_ok=True)
    source = core.Source(etc, roots[STATE], roots[WEB], tmp_path / "inventory", tmp_path / "backups")
    monkeypatch.setattr(policy, "roots", lambda: list(roots.items()))
    monkeypatch.setattr(core.Source, "installed", classmethod(lambda cls: source))
    monkeypatch.setenv("SPOOLWARDEN_BACKUPS", str(tmp_path / "backups"))
    monkeypatch.setattr(command, "RESTORE_COMMAND_OPEN", True)
    monkeypatch.setattr(command, "_as_superuser_account", contextlib.nullcontext)
    monkeypatch.setattr(command.dm, "stop_units", lambda *a, **k: [])
    monkeypatch.setattr(policy, "default_run", lambda argv: 0)
    monkeypatch.setattr(bound_run, "_services_stopped", lambda: None)
    said: list[str] = []    # what the owner was shown
    monkeypatch.setattr(cmd_backup, "_restore_out", said.append)
    password_file = tmp_path / "password"
    password_file.write_text(PASSWORD + "\n", encoding="utf-8")
    password_file.chmod(0o600)
    (tmp_path / "cases").mkdir()

    def run(*statements):
        with contextlib.closing(raw(epg.dbname)) as conn:
            for statement in statements:
                conn.execute(statement)

    def read(query, database=None):
        with contextlib.closing(raw(database or epg.dbname)) as conn:
            return conn.execute(query).fetchall()

    def databases() -> list[str]:
        return sorted(row[0] for row in read("SELECT datname FROM pg_database", "postgres")
                      if row[0].startswith(epg.dbname))

    def rows(database=None) -> dict:
        """Every row and sequence of one database."""
        with contextlib.closing(raw(database or epg.dbname)) as conn:
            tables = conn.execute("SELECT format('%I.%I', schemaname, tablename) FROM pg_tables WHERE schemaname NOT IN "
                                  "('pg_catalog', 'information_schema') ORDER BY 1").fetchall()
            out = {name: conn.execute(f"SELECT t::text FROM {name} t ORDER BY 1").fetchall() for name, in tables}
            out["sequences"] = conn.execute("SELECT schemaname, sequencename, last_value FROM pg_sequences "
                                            "ORDER BY 1, 2").fetchall()
        return out

    def host_files() -> dict:
        """Every file of the four roots and beside the mode record, lock files apart."""
        found = {}
        for folder in (*roots.values(), dm.record_path().parent):
            for path in sorted(folder.rglob("*")):
                if path.is_file() and not path.name.endswith(".lock"):
                    found[str(path)] = (path.read_bytes(), path.stat().st_mode & 0o777)
        return found

    def state() -> SimpleNamespace:
        return SimpleNamespace(databases=databases(), rows=rows(), files=host_files())

    def make(name="made"):
        """A real encrypted backup of the Hub as it stands."""
        with monkeypatch.context() as patch:
            load = config.load
            patch.setattr(config, "load", lambda *a, **k: {**load(*a, **k), "inventory_backend": "none"})
            return archive.create(tmp_path / name, actor="", password=PASSWORD, database=True)

    def restore(path, **how) -> tuple[int, str]:
        del said[:]
        how = {"password_file": str(password_file), "with_host_files": False, **how}
        rc = cmd_backup._run_restore(path, backup_mod, yes=True, **how)
        return rc, "\n".join(said)

    def word(action) -> tuple[int, str]:
        del said[:]
        return action(out=said.append), "\n".join(said)

    for name, data in OLD_PAIR.items():
        (etc / name).write_bytes(data)
    run("DELETE FROM sw_meta.import_pending", "DELETE FROM ops.inventory_outbox", "DELETE FROM inventory.save_intent",
        r"UPDATE ops.schema_migration SET name = regexp_replace(name, '^\d+_(.*)\.sql$', '\1')")

    def change_since():
        run(_SINCE, "DELETE FROM ops.inventory_outbox")
        for name, data in NEW_PAIR.items():
            (etc / name).write_bytes(data)

    def pair() -> dict:
        return {name: (etc / name).read_bytes() for name in OLD_PAIR}

    yield SimpleNamespace(epg=epg, raw=raw, run=run, read=read, rows=rows, databases=databases, state=state, make=make,
                          restore=restore, word=word, change_since=change_since, pair=pair, etc=etc, tmp=tmp_path,
                          cases=tmp_path / "cases", password_file=password_file)
    if not epg.cluster.is_running():
        epg.cluster.start()
    with contextlib.closing(raw("postgres")) as admin:
        for suffix in ("_restore", "_before_restore"):
            admin.execute(f'DROP DATABASE IF EXISTS "{epg.dbname}{suffix}" WITH (FORCE)')


def _unchanged(hub, before) -> None:
    """The Hub as a whole is as it was, and nothing of a restore is left."""
    after = hub.state()
    assert restore_journal.load() is None and after.databases == before.databases
    assert after.files == before.files
    assert {t for t in before.rows.keys() | after.rows.keys() if before.rows.get(t) != after.rows.get(t)} == set()
    assert not [p for p in (hub.tmp / "backups").glob("*") if p.is_dir()]      # no decrypted copy stays


def _nothing_written(monkeypatch) -> list:
    """The scratch databases a restore made: none, when it stopped before its first database write."""
    made: list[str] = []
    real = swap.create_scratch
    monkeypatch.setattr(swap, "create_scratch", lambda admin, name: made.append(name) or real(admin, name))
    return made


# ---------------------------------------------------------------- AT08-4: archives that are refused

def _plain(hub, source):
    out = hub.cases / "plain.zip"
    backup_crypt.decrypt_file(source, out, PASSWORD)
    return out


def _rewritten(hub, source, member: str, change):
    """The archive decrypted, with `change` applied to one member's bytes."""
    out = hub.cases / "rewritten.zip"
    with zipfile.ZipFile(_plain(hub, source)) as old, zipfile.ZipFile(out, "w") as new:
        for info in old.infolist():
            data = old.read(info)
            if info.filename == member:
                changed = change(data)
                assert changed != data
                data = changed
            new.writestr(info.filename, data)
    return out


def _cut(hub, source):
    out = hub.cases / source.name
    out.write_bytes(source.read_bytes()[:source.stat().st_size // 2])
    return out


def _flipped(hub, source):
    data = bytearray(source.read_bytes())
    data[len(data) // 2] ^= 1
    out = hub.cases / source.name
    out.write_bytes(bytes(data))
    return out


# what is done to the archive, and what the owner is told
_BAD = {
    "damaged": (_flipped, "damaged"),
    "cut off": (_cut, "damaged"),
    "cut off, not encrypted": (lambda hub, made: _cut(hub, _plain(hub, made)), "not a zip"),
    "another dump": (lambda hub, made: _rewritten(hub, made, "enterprise/spoolwarden.dump",
                                                  lambda data: data[:-1] + bytes([data[-1] ^ 1])), "damaged"),
    "old format": (lambda hub, made: _rewritten(hub, made, "manifest.xml",
                                                lambda data: data.replace(b'format="', b'format="0', 1)), "format"),
}


@pytest.mark.parametrize("case", _BAD)
def test_a_bad_archive_is_refused_and_nothing_changes(hub, monkeypatch, case):
    change, told = _BAD[case]
    path = change(hub, hub.make())
    hub.change_since()
    before, made = hub.state(), _nothing_written(monkeypatch)
    rc, said = hub.restore(path)
    assert rc == 1 and told in said.lower(), said
    assert not made
    _unchanged(hub, before)


def test_a_wrong_password_is_refused(hub, monkeypatch):
    path = hub.make()
    hub.password_file.write_text("not the passphrase\n", encoding="utf-8")
    hub.change_since()
    before, made = hub.state(), _nothing_written(monkeypatch)
    rc, said = hub.restore(path)
    assert rc == 1 and "password" in said.lower(), said
    assert not made
    _unchanged(hub, before)


def test_another_master_key_is_refused(hub, monkeypatch):
    path = hub.make()
    hub.change_since()
    monkeypatch.setenv("SPOOLWARDEN_SECRETS_KEY", OTHER_KEY)
    before, made = hub.state(), _nothing_written(monkeypatch)
    rc, said = hub.restore(path)
    assert rc == 1 and "master key" in said, said
    assert not made
    _unchanged(hub, before)


def test_a_modeless_archive_is_refused(hub, monkeypatch):
    """Its dump names no mode, so it is taken for a file backup, which a Hub on PostgreSQL does not restore."""
    path = _rewritten(hub, hub.make(), "manifest.xml",
                      lambda data: data.replace(f' mode="{dm.ENTERPRISE_PG}"'.encode(), b"", 1))
    hub.change_since()
    before, made = hub.state(), _nothing_written(monkeypatch)
    rc, said = hub.restore(path)
    assert rc == 1 and "Nothing was changed" in said, said
    assert not made
    _unchanged(hub, before)


@pytest.mark.parametrize("host", [False, True], ids=["default", "with host files"])
def test_an_archive_from_before_this_cutover_is_refused(hub, monkeypatch, host):
    """An old dump of another cutover, also when its host files are asked for."""
    path = hub.make()
    hub.change_since()
    other = str(uuid.uuid4())
    record = dm.read_mode().record
    hub.run(f"UPDATE sw_meta.datastore_singleton SET cutover_id = '{other}'")
    with dm.record_lock():
        dm.write_record(dataclasses.replace(record, cutover_id=other.replace("-", "")))
    before, made = hub.state(), _nothing_written(monkeypatch)
    rc, said = hub.restore(path, with_host_files=host)
    assert rc == 1 and "another installation" in said, said
    assert not made and hub.pair() == NEW_PAIR
    _unchanged(hub, before)


# ---------------------------------------------------------------- AT08-4: the database goes away before the swap

def _gone(hub):
    """The database server shutting down, every connection with it. Not a crash: that moves sequences on by itself."""
    return lambda: hub.epg.cluster.stop(mode="fast")

# each step before the first rename, as the function the restore calls for it, and which of its calls
_STEPS = {
    "admit": (bound_run, "_admit", 1),
    "live state": (bound_live, "capture", 1),
    "live devices": (bound_live, "read_devices", 1),
    "create": (swap, "create_scratch", 1),
    "lock down": (swap, "lock_down_scratch", 1),
    "load": (bound_run.restore_load, "load", 1),
    "narrow": (bound_live, "apply", 1),
    "key": (key_check, "check_key_opens", 1),
    "inert": (target, "make_inert", 1),
    "audit": (bound_run.verifier, "verify_audit_chain", 1),
    "admit again": (bound_run, "_admit", 2),
    "read again": (bound_live, "unchanged", 1),
    "first rename": (swap, "_rename", 1),
}


def _at_call(monkeypatch, owner, name: str, number: int, event) -> list:
    """`event()` just before call `number` of `owner.name`, which then runs for real; the list is filled once it ran."""
    real = getattr(owner, name)
    calls, happened = [], []

    def hooked(*args, **kwargs):
        calls.append(None)
        if len(calls) == number:
            happened.append(True)
            event()
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, hooked)
    return happened


@pytest.mark.parametrize("step", _STEPS)
def test_the_database_going_away_before_the_swap_changes_nothing(hub, monkeypatch, step):
    path = hub.make()
    hub.change_since()
    before = hub.state()
    owner, name, number = _STEPS[step]
    happened = _at_call(monkeypatch, owner, name, number, _gone(hub))
    rc, said = hub.restore(path, with_host_files=True)     # so that a file placed too early shows
    assert happened and rc == 1, said
    hub.epg.cluster.start()
    assert hub.rows() == before.rows and hub.pair() == NEW_PAIR       # before anything is cleared up
    if restore_journal.load() is not None:      # the scratch database could not be dropped
        rc, said = hub.word(command.abandon)
        assert rc == 0, said
    _unchanged(hub, before)


# ---------------------------------------------------------------- AT08-4: failures from the first rename on

def _fail_once(monkeypatch, owner, name: str, number: int, error: BaseException, *, after: bool = False) -> None:
    """Call `number` of `owner.name` raises `error`, before or `after` doing its work; every other call is real."""
    real = getattr(owner, name)
    calls = []

    def failing(*args, **kwargs):
        calls.append(None)
        if len(calls) != number:
            return real(*args, **kwargs)
        if after:
            real(*args, **kwargs)
        raise error

    monkeypatch.setattr(owner, name, failing)


# where the restore breaks off; "between the renames" is the database server going away
_BREAKS = {
    "between the renames": lambda hub, patch: _at_call(patch, swap, "_rename", 2, _gone(hub)),
    "after the swap": lambda hub, patch: _fail_once(patch, files, "apply", 1, OSError(5, "stand-in"), after=True),
    "before the re-bind": lambda hub, patch: _fail_once(patch, datastore_rebind, "bind_above", 1,
                                                        restore_journal.Refused("binding", "stand-in")),
    "after the re-bind": lambda hub, patch: _fail_once(patch, bound_live, "fence", 1,
                                                       restore_journal.Refused("binding", "stand-in")),
}


def _broken(hub, monkeypatch, where: str) -> SimpleNamespace:
    """A restore with the host files that broke off at `where`; the Hub as it was before is `before`."""
    path = hub.make()
    hub.change_since()
    before = hub.state()
    _BREAKS[where](hub, monkeypatch)
    rc, said = hub.restore(path, with_host_files=True)
    if not hub.epg.cluster.is_running():
        hub.epg.cluster.start()
    assert rc == 1 and restore_journal.load() is not None and "--resume" in said, said
    return before


def _prior(hub) -> str:
    """The database that holds the data from before the restore; there is exactly one."""
    found = [name for name in hub.databases()
             if hub.read("SELECT to_regnamespace('since_backup') IS NOT NULL", name)[0][0]]
    assert len(found) == 1, found
    return found[0]


def _open(hub) -> None:
    """A rename leaves a database closed to connections until it is taken up: open them all, to look inside."""
    with contextlib.closing(hub.raw("postgres")) as admin:
        for name in hub.databases():
            admin.execute(f'ALTER DATABASE "{name}" WITH ALLOW_CONNECTIONS true')


@pytest.mark.parametrize("where", _BREAKS)
def test_the_data_from_before_is_kept_and_a_resume_finishes(hub, monkeypatch, where):
    before = _broken(hub, monkeypatch, where)
    _open(hub)
    assert hub.rows(_prior(hub)) == before.rows
    rc, said = hub.word(command.resume)
    live = hub.epg.dbname
    assert rc == 0 and restore_journal.load() is None, said
    _open(hub)
    assert hub.databases() == [live, f"{live}_before_restore"] and _prior(hub) == f"{live}_before_restore"
    assert hub.rows(f"{live}_before_restore") == before.rows and hub.pair() == OLD_PAIR
    record = dm.read_mode().record
    assert record.mode == dm.ENTERPRISE_PG and record.database_name == live


@pytest.mark.parametrize("where", [name for name in _BREAKS if name != "after the re-bind"])
def test_an_abandon_brings_the_whole_hub_back(hub, monkeypatch, where):
    before = _broken(hub, monkeypatch, where)
    rc, said = hub.word(command.abandon)
    assert rc == 0, said
    _unchanged(hub, before)


def test_a_re_bound_restore_is_not_abandoned(hub, monkeypatch):
    before = _broken(hub, monkeypatch, "after the re-bind")
    rc, said = hub.word(command.abandon)
    assert rc == 1 and restore_journal.load() is not None, said
    _open(hub)
    assert hub.rows(f"{hub.epg.dbname}_before_restore") == before.rows


@pytest.mark.xfail(strict=True, reason="product fault: a restore that breaks off after a rename leaves the record "
                   "ENTERPRISE_PG and so does check-start; DB-01-T08 section 8 wants RECOVERY_REQUIRED")
@pytest.mark.parametrize("where", [name for name in _BREAKS if name != "after the re-bind"])
def test_a_broken_off_swap_reads_recovery_required(hub, monkeypatch, where):
    _broken(hub, monkeypatch, where)
    dm.check_start()     # the boot check, as after a restart
    assert dm.read_mode().mode == dm.RECOVERY_REQUIRED


# ---------------------------------------------------------------- AT08-5: the destination

def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _settings(hub, old: str, new: str) -> None:
    """The destination's database.xml with `old` replaced by `new`."""
    path = hub.etc / DATABASE_XML
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")


# what changes about the destination while the backup loads
_CHANGES = {
    "another cutover row": lambda hub: hub.run(f"UPDATE sw_meta.datastore_singleton SET cutover_id = "
                                               f"'{uuid.uuid4()}'"),
    "a remote server": lambda hub: _settings(hub, 'mode="local"', 'mode="remote"'),
    "another server": lambda hub: _settings(hub, str(conninfo.load_config().port), str(_free_port())),
}


@pytest.mark.parametrize("change", _CHANGES)
def test_a_destination_changed_while_loading_stops_before_the_swap(hub, monkeypatch, change):
    path = hub.make()
    hub.change_since()
    settings = (hub.etc / DATABASE_XML).read_bytes()
    before = hub.state()
    load = bound_run.restore_load.load
    renamed = []
    monkeypatch.setattr(swap, "_rename", lambda *a: renamed.append(a))

    def changing(*args, **kwargs):
        load(*args, **kwargs)
        _CHANGES[change](hub)

    monkeypatch.setattr(bound_run.restore_load, "load", changing)
    rc, said = hub.restore(path)
    assert rc == 1 and not renamed, said
    (hub.etc / DATABASE_XML).write_bytes(settings)
    if change == "another cutover row":     # the change itself is all that differs
        before.rows.pop("sw_meta.datastore_singleton")
        now = hub.state()
        now.rows.pop("sw_meta.datastore_singleton")
        assert (now.databases, now.rows, now.files) == (before.databases, before.rows, before.files)
    else:
        _unchanged(hub, before)


def test_a_database_that_is_not_the_records_is_refused_before_any_write(hub, monkeypatch):
    path = hub.make()
    hub.change_since()
    hub.run(f"UPDATE sw_meta.datastore_singleton SET cutover_id = '{uuid.uuid4()}'")
    before, made = hub.state(), _nothing_written(monkeypatch)
    rc, said = hub.restore(path)
    assert rc == 1 and "not the one the record names" in said, said
    assert not made
    _unchanged(hub, before)


def test_host_files_come_back_only_when_asked(hub):
    path = hub.make()
    hub.change_since()
    settings = (hub.etc / DATABASE_XML).read_bytes()
    rc, said = hub.restore(path)
    assert rc == 0 and hub.pair() == NEW_PAIR, said
    assert (hub.etc / DATABASE_XML).read_bytes() == settings


def test_host_files_the_backup_does_not_hold_are_refused_before_any_write(hub, monkeypatch):
    (hub.etc / "key.pem").unlink()
    path = hub.make()
    hub.change_since()
    before, made = hub.state(), _nothing_written(monkeypatch)
    rc, said = hub.restore(path, with_host_files=True)
    assert rc == 1 and "key.pem" in said, said
    assert not made
    _unchanged(hub, before)


def test_the_credentials_in_an_archive_are_never_used(hub, tmp_path, monkeypatch):
    psycopg = pytest.importorskip("psycopg")
    live = hub.etc / DATABASE_XML
    destination = live.read_bytes()
    folder = tmp_path / "credentials"       # the dump reads its settings here, so the file in etc can be another
    folder.mkdir()
    (folder / conninfo.DATABASE_XML_CREDENTIAL).write_bytes(destination)
    port = str(_free_port())
    foreign = destination.replace(str(conninfo.load_config().port).encode(), port.encode())
    foreign = foreign.replace(b"sw_", b"archived_")
    assert foreign != destination and b"archived_" in foreign
    live.write_bytes(foreign)
    with monkeypatch.context() as patch:
        patch.setenv("CREDENTIALS_DIRECTORY", str(folder))
        path = hub.make()
    live.write_bytes(destination)
    with zipfile.ZipFile(_plain(hub, path)) as zf:
        assert zf.read(f"files/{ETC}/{DATABASE_XML}") == foreign
    hub.change_since()
    used: list[str] = []      # every connection the restore asks for
    connect = psycopg.connect

    def logged(*args, **kwargs):
        used.append(repr((args, kwargs)))
        return connect(*args, **kwargs)

    monkeypatch.setattr(psycopg, "connect", logged)
    rc, said = hub.restore(path, with_host_files=True)
    assert rc == 0, said
    assert used and not [line for line in used if "archived_" in line or port in line]
    assert live.read_bytes() == destination and hub.pair() == OLD_PAIR
